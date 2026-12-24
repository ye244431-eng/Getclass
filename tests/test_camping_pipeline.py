"""Offline replay of seat changes, delayed responses and scheduled starts."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from hnfnu_monitor.config import CourseTarget, MonitorConfig, NotificationConfig, config_to_dict
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import EamsHttpSession, LoginRequiredError, SelectionResult
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import WebMonitorController
from hnfnu_monitor.performance import Performance

BASE = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!"
A = CourseTarget("A.1", auto_click=True)
B = CourseTarget("B.1", auto_click=True, priority=2)
OPEN = [CourseRow(t.course_serial, "CS", "Course", 9, 10) for t in (A, B)]


class Replay:
    ready = True

    def __init__(self):
        self.rows = OPEN
        self.sent = []
        self.results = []
        self.hold = asyncio.Event()
        self.hold.set()

    async def read_course_rows(self):
        return self.rows

    async def select_course(self, serial):
        self.sent.append(serial)
        return self.results.pop(0) if self.results else SelectionResult("SELECTION_SUCCESS", "ok")

    async def verify_course_selected(self, serial):
        if serial == A.course_serial:
            await self.hold.wait()
        return True

    def request_metrics(self):
        return {}

    async def close(self):
        pass


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StatusStore(self.root / "test.db")
        self.addCleanup(self.store.close)
        self.cfg = MonitorConfig(1, (A, B), notifications=NotificationConfig(False, False),
                                 verification_delays=(0,), monitor_request_interval_seconds=0)
        self.session = Replay()

    def monitor(self, **options):
        monitor = CourseMonitor(replace(self.cfg, **options), self.session, self.store)
        self.addAsyncCleanup(monitor.close)
        return monitor

    async def test_open_after_early_rejection_bounded_across_restarts(self):
        self.session.results = [SelectionResult("SELECTION_FAILED", "not open", failure_code="NOT_OPEN_YET")] * 5
        monitor = self.monitor(courses=(A,))
        await monitor.check_once(True)
        await monitor.check_once(True)
        self.assertEqual(len(self.session.sent), 1)
        for _ in range(3):
            self.store._connection.execute("UPDATE selection_attempts SET cooldown_until='2000-01-01'")
            self.store._connection.commit()
            await self.monitor(courses=(A,)).check_once(True)
        self.assertEqual(len(self.session.sent), 2)
        self.session.rows = [replace(OPEN[0], selected=10)]
        await monitor.check_once(True)
        self.session.rows = OPEN
        await monitor.check_once(True)
        self.assertEqual(len(self.session.sent), 3)

    async def test_release_quota_while_still_open(self):
        first = self.store.begin_selection_attempt(A.course_serial)
        self.store.update_selection_attempt(first.id, "SELECTION_UNVERIFIED", "unknown")
        monitor = self.monitor(max_successful_selections=1, queue_mode=True)
        await monitor.check_once(True)
        self.assertEqual(self.session.sent, [])
        self.store.abandon_attempt(A.course_serial)
        await monitor.check_once(True)
        self.assertEqual(self.session.sent, [B.course_serial])

    async def test_slow_verification_does_not_hold_other_course_or_duplicate(self):
        self.session.hold.clear()
        monitor = self.monitor()
        await asyncio.wait_for(monitor.check_once(True, background_verify=True), 1)
        await monitor.check_once(True, background_verify=True)
        self.assertEqual(self.session.sent, ["A.1", "B.1"])
        self.assertEqual(self.store.selection_reservation_summary(2)["available"], 0)
        self.session.hold.set()
        await monitor.wait_for_verifications()
        self.assertEqual(self.store.successful_selection_count(), 2)

    async def test_inflight_course_blocks_conflicting_target_until_resolved(self):
        self.session.hold.clear()
        self.session.rows = [replace(row, time_slots=((1, 2, 3, 4),)) for row in OPEN]
        monitor = self.monitor()
        await monitor.check_once(True, background_verify=True)
        self.assertEqual(self.session.sent, ["A.1"])
        await monitor.close()
        self.assertEqual(self.store.latest_selection_attempt("A.1").status, "SELECTION_UNVERIFIED")

    def http_session(self, handler):
        config = replace(self.cfg, course_list_url=BASE + "data.action?profileId=12",
                         course_count_url=BASE + "queryStdCount.action?semesterId=1")
        session = EamsHttpSession(config, self.root)
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        session._cookies_loaded = True
        self.addAsyncCleanup(session.close)
        return session

    async def test_missing_live_count_never_uses_old_open_seat(self):
        counts = iter(["{'2':[9,10]}", "{}", "{'1':[8,10]}"])
        def handler(request):
            if "data.action" in str(request.url):
                return httpx.Response(200, text="var lessonJSONs=[{id:1,no:'A.1',selectedCount:1,limitCount:10},{id:2,no:'B.1'}];")
            return httpx.Response(200, text="var lessonId2Counts=" + next(counts) + ";")
        self.session = self.http_session(handler)
        monitor = self.monitor()
        for expected in (["UNKNOWN", "OPEN"], ["UNKNOWN", "UNKNOWN"], ["OPEN", "UNKNOWN"]):
            records = await monitor.check_once()
            self.assertEqual([r.status for r in records], expected)
            self.assertTrue(all(r.selected is None for r in records if r.status == "UNKNOWN"))

    async def test_temporary_limit_and_full_have_different_recovery_rules(self):
        self.session.results = [
            SelectionResult("SELECTION_FAILED", "too fast", retry_after_seconds=40, failure_code="RATE_LIMITED"),
            SelectionResult("SELECTION_FAILED", "seat full", failure_code="SEAT_FULL"),
        ]
        monitor = self.monitor()
        await monitor.check_once(True)
        first = self.store.latest_selection_attempt("A.1")
        self.assertGreater(datetime.fromisoformat(first.cooldown_until), datetime.now(timezone.utc) + timedelta(seconds=35))
        await monitor.check_once(True)
        self.assertEqual(len(self.session.sent), 2)
        self.store._connection.execute("UPDATE selection_attempts SET cooldown_until='2000' WHERE id=?", (first.id,))
        self.store._connection.commit()
        await monitor.check_once(True)
        self.assertEqual(self.session.sent, ["A.1", "B.1", "A.1"])
        self.assertEqual(self.store.successful_selection_count(), 1)

    async def test_queue_preserves_priority_but_never_waits_for_slow_previous_verification(self):
        self.session.hold.clear()
        monitor = self.monitor(courses=(B, A), queue_mode=True)
        await monitor.check_once(True, background_verify=True)
        self.assertEqual(self.session.sent, ["A.1"])
        await monitor.check_once(True, background_verify=True)
        self.assertEqual(self.session.sent, ["A.1", "B.1"])
        self.session.hold.set()
        await monitor.wait_for_verifications()

    async def test_verification_deadline_includes_io(self):
        self.session.hold.clear()
        monitor = self.monitor(courses=(A,), verification_deadline_seconds=0.03)
        await asyncio.wait_for(monitor.check_once(True), 1)
        self.assertEqual(self.store.latest_selection_attempt("A.1").status, "SELECTION_UNVERIFIED")
        await monitor.check_once(True)
        self.assertEqual(self.session.sent, ["A.1"])

    async def test_direct_preflight_uses_current_timetable_and_honors_missing_actions(self):
        self.session.rows = [
            replace(OPEN[0], time_slots=((1, 2, 3, 4),)),
            replace(OPEN[1], elected=True, time_slots=((1, 2, 3, 4),)),
        ]
        monitor = self.monitor(courses=(A, B, CourseTarget("C.1", auto_click=True)))
        checks = monitor.preflight_targets(self.session.rows)
        self.assertIn("TIME_CONFLICT_LOCAL", checks[0]["reasons"])
        self.assertIn("ALREADY_ELECTED", checks[1]["reasons"])
        self.assertFalse(checks[2]["ready"])
        await monitor.trigger_direct_submissions(eligible={item["course_serial"] for item in checks if item["ready"]})
        self.assertFalse(self.session.sent)

    def controller(self, session, **options):
        cfg = replace(session._config, monitor_request_interval_seconds=0.05, **options)
        path = self.root / "courses.json"
        path.write_text(json.dumps(config_to_dict(cfg)), encoding="utf-8")
        controller = WebMonitorController(path, self.root, self.root / "web.db")
        controller._browser = session
        session.update_config(controller._config)
        controller._monitor = CourseMonitor(controller._config, session, controller._store, notifier=controller._notifier)
        self.addAsyncCleanup(controller.close)
        return controller

    async def test_scheduled_direct_skips_missing_target_and_writes_config_after_submission(self):
        events = []
        def handler(request):
            if "defaultPage" in str(request.url):
                return httpx.Response(200, text="var takedLessonsStr=[];")
            if "data.action" in str(request.url):
                return httpx.Response(200, text="var lessonJSONs=[{id:1,no:'A.1'},{no:'B.1'}];")
            if "queryStdCount" in str(request.url):
                return httpx.Response(200, text="var lessonId2Counts={'1':[10,10]};")
            self.assertEqual(request.method, "POST")
            events.append("submit")
            return httpx.Response(200, json={"success":False,"message":"seat full"})
        session = self.http_session(handler)
        c = self.controller(session, scheduled_direct_submit=True, preflight_final_grace_seconds=0.05)
        await c.preflight_now()
        self.assertEqual(events, [])
        report = c.state(lite=True)["scheduled_preflight"]
        self.assertTrue(report["ready"])
        self.assertEqual([item["ready"] for item in report["targets"]], [True, False])
        when = datetime.now(timezone.utc) + timedelta(seconds=0.6)
        await c.schedule_monitoring(when.isoformat(), True)
        with patch("hnfnu_monitor.web._write_config_atomic", side_effect=lambda *_: events.append("write")):
            await asyncio.wait_for(c._schedule_task, 2)
            for _ in range(60):
                if "write" in events:
                    break
                await asyncio.sleep(.01)
            await c.stop_monitoring()
        self.assertEqual(events, ["submit", "write"])
        perf = c.state(lite=True)["performance"]
        self.assertTrue({"poll", "parse", "dispatch", "queue", "trigger", "submit"} <= set(perf["timings"]))
        self.assertEqual(perf["outcomes"], {"SEAT_FULL": 1})

    async def test_schedule_timeout_never_sends(self):
        session = self.http_session(lambda request: self.fail("No EAMS requests expected"))
        c = self.controller(session, degrade_mode="none")
        async def hang():
            await asyncio.sleep(30)
        session.warm_selection_context = hang
        when = datetime.now(timezone.utc) + timedelta(seconds=.15)
        await c.schedule_monitoring(when.isoformat(), True)
        await asyncio.wait_for(c._schedule_task, 1)
        self.assertFalse(c.monitoring)
        self.assertFalse(c.state()["scheduled_preflight"]["ready"])
        self.assertIsNone(c._config.scheduled_start_at)

    async def test_calibration_budget_and_disabled_clock(self):
        session = self.http_session(lambda request: self.fail("No live calls expected"))
        c = self.controller(session, server_clock_enabled=True)
        async def slow_probe(**kwargs):
            await asyncio.sleep(60)
        session.calibrate_server_clock = AsyncMock(side_effect=slow_probe)
        c._preflight_ready = True
        await asyncio.wait_for(c._warm_before_start(session, .03), .5)
        self.assertIn("预热未完成", c._preflight_detail)
        self.assertTrue(c._preflight_ready)
        c._config = replace(c._config, server_clock_enabled=False)
        session.read_course_rows = AsyncMock(side_effect=LoginRequiredError("expired"))
        await c._warm_before_start(session, .1)
        session.calibrate_server_clock.assert_awaited_once()
        self.assertFalse(c._preflight_ready)

    async def test_recovery_after_original_retry_budget_has_only_one_send(self):
        self.session.results = [SelectionResult("SELECTION_FAILED", "not open", failure_code="NOT_OPEN_YET")] * 8
        monitor = self.monitor(courses=(A,), submission_max_attempts=3, submission_retry_backoff_seconds=(0,))
        await monitor.check_once(True)
        self.assertEqual(len(self.session.sent), 3)
        self.store._connection.execute("UPDATE selection_attempts SET cooldown_until='2000'")
        self.store._connection.commit()
        for _ in range(4):
            await monitor.check_once(True)
        self.assertEqual(len(self.session.sent), 4)

    async def test_missing_target_refreshes_catalog_after_grace(self):
        calls = []
        def handler(request):
            if "data.action" in request.url.path:
                calls.append("catalog")
                ident = len(calls)
                return httpx.Response(200, text="var lessonJSONs=[{id:%d,no:'A.1'}];" % ident)
            return httpx.Response(200, text="var lessonId2Counts={'2':[8,10]};")
        session = self.http_session(handler)
        self.assertFalse((await session.read_course_rows())[0].counts_known)
        self.assertFalse((await session.read_course_rows())[0].available)
        self.assertEqual(len(calls), 1)
        session._missing_since -= 31
        self.assertTrue((await session.read_course_rows())[0].available)
        self.assertEqual(len(calls), 2)

    async def test_stopped_camping_keeps_read_only_verification(self):
        monitor = self.monitor(courses=(A,))
        self.session.hold.clear()
        await monitor.check_once(True, background_verify=True)
        monitor.pause_automatic_submissions()
        self.session.hold.set()
        await monitor.wait_for_verifications()
        await monitor.check_once(False)
        self.assertEqual(self.session.sent, ["A.1"])
        self.assertEqual(self.store.successful_selection_count(), 1)

    async def test_captcha_in_json_cannot_become_automatic_retry(self):
        def handler(request):
            if "data.action" in request.url.path:
                return httpx.Response(200, text="var lessonJSONs=[{id:1,no:'A.1'}];")
            if "queryStdCount" in request.url.path:
                return httpx.Response(200, text="var lessonId2Counts={'1':[8,10]};")
            return httpx.Response(200, json={"success":False, "message":"请完成验证，稍后再试"})
        self.session = self.http_session(handler)
        self.session.focus_course = AsyncMock()
        monitor = self.monitor(courses=(A,), submission_max_attempts=3)
        await monitor.check_once(True)
        await monitor.check_once(True)
        latest = self.store.latest_selection_attempt("A.1")
        self.assertEqual(latest.status, "VERIFICATION_REQUIRED")
        self.assertEqual(latest.attempt_count, 1)
        self.session.focus_course.assert_awaited_once()

    async def test_action_expiry_and_cookie_change_invalidate_cache(self):
        calls = []
        def handler(request):
            calls.append(request.url.path)
            if "data.action" in request.url.path:
                return httpx.Response(200, text="var lessonJSONs=[{id:1,no:'A.1'}];")
            return httpx.Response(200, text="var lessonId2Counts={'1':[8,10]};")
        session = self.http_session(handler)
        first = await session.read_course_rows()
        self.assertIs(first[0], (await session.read_course_rows())[0])
        self.assertEqual(len(calls), 3)
        session._actions_at -= 400
        self.assertFalse(session.has_cached_action("A.1"))
        await session.read_course_rows()
        self.assertEqual(len(calls), 5)
        await session.set_cookie_header("session=dummy")
        self.assertFalse(session.has_cached_action("A.1"))

    async def test_metrics_include_actual_scheduler_wait(self):
        def handler(request):
            if "data.action" in request.url.path:
                return httpx.Response(200, text="var lessonJSONs=[{id:1,no:'A.1'}];")
            if "queryStdCount" in request.url.path:
                return httpx.Response(200, text="var lessonId2Counts={'1':[8,10]};")
            return httpx.Response(200, json={"success":False,"message":"seat full"})
        self.session = self.http_session(handler)
        monitor = self.monitor(courses=(A,))
        await monitor.check_once()
        self.session._scheduler.defer(.05)
        await monitor.select_and_verify("A.1")
        times = monitor.performance.snapshot()["timings"]
        self.assertGreater(times["queue"]["last"], 25)
        self.assertGreaterEqual(times["dispatch"]["last"], times["queue"]["last"])

    def test_bounded_metrics_and_percentiles(self):
        perf = Performance(limit=100)
        for value in range(101):
            perf.add("poll", value)
            perf.outcomes.append("ok")
        sample = perf.snapshot()
        self.assertEqual(sample["timings"]["poll"], dict(last=100, count=100, p50=50, p95=95, p99=99))
        self.assertEqual(sample["outcomes"], {"ok":100})
