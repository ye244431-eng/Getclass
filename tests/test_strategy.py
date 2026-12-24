from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
import unittest

import httpx
from aiohttp.test_utils import TestClient, TestServer

from hnfnu_monitor.config import MonitorConfig, CourseTarget, NotificationConfig, parse_config, config_to_dict
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import EamsHttpSession, SelectionAction, SelectionResult, classify_failure_reason, parse_course_page
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.notifications import NotificationEvent, Notifier
from hnfnu_monitor.pacing import RequestScheduler
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import WebMonitorController, create_app, CONTROLLER_KEY


class Session:
    def __init__(self, outcomes=None, verified=None):
        self.outcomes = list(outcomes or [SelectionResult("SELECTION_SUCCESS", "ok")])
        self.verified = list(verified or [True])
        self.rows = [CourseRow("A.1", "A", "Target", 0, 40)]
        self.calls = []
        self.ready = True

    async def read_course_rows(self):
        self.calls.append("read")
        return self.rows

    async def select_course(self, serial):
        self.calls.append("submit")
        return self.outcomes.pop(0) if self.outcomes else SelectionResult("SELECTION_FAILED", "system error", failure_code="TRANSIENT")

    async def verify_course_selected(self, serial):
        self.calls.append("verify")
        return self.verified.pop(0) if self.verified else False

    async def focus_course(self, serial):
        self.calls.append("focus")

    def request_metrics(self):
        return {}

    async def close(self):
        pass


class StrategyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = StatusStore(self.root / "status.sqlite3")
        self.config = MonitorConfig(1, (CourseTarget("A.1", auto_click=True),), notifications=NotificationConfig(False, False), verification_delays=(0,), submission_retry_backoff_seconds=(0, 0))
        self.monitors = []

    async def asyncTearDown(self):
        for monitor in self.monitors:
            await monitor.close()
        self.store.close()
        self.temporary.cleanup()

    async def monitor(self, session, **options):
        monitor = CourseMonitor(replace(self.config, **options), session, self.store)
        self.monitors.append(monitor)
        await monitor.check_once()
        return monitor

    async def test_validated_503_retries_only_after_verification(self):
        session = Session([SelectionResult("SELECTION_OUTCOME_UNKNOWN", "503", 503), SelectionResult("SELECTION_SUCCESS", "ok")], [False, True])
        monitor = await self.monitor(session, submission_max_attempts=2, idempotency_verified=True, submission_retry_on_5xx=True)
        result = await monitor.select_and_verify("A.1")
        self.assertEqual(result.status, "SELECTION_SUCCESS")
        self.assertEqual(session.calls, ["read", "submit", "verify", "read", "submit", "verify"])
        self.assertEqual(self.store.latest_selection_attempt("A.1").attempt_count, 2)

    async def test_unknown_without_idempotency_is_never_replayed(self):
        session = Session([SelectionResult("SELECTION_OUTCOME_UNKNOWN", "503", 503)], [False, False])
        monitor = await self.monitor(session, submission_max_attempts=3, submission_retry_on_5xx=True)
        self.assertEqual((await monitor.select_and_verify("A.1")).status, "SELECTION_UNVERIFIED")
        await monitor.reconcile_incomplete_attempts()
        self.assertEqual(session.calls.count("submit"), 1)
        self.assertEqual(self.store.latest_selection_attempt("A.1").status, "SELECTION_UNVERIFIED")
        self.assertEqual(self.store.selection_reservation_summary(1)["available"], 0)

    async def test_retry_exhaustion_is_bounded(self):
        session = Session([SelectionResult("SELECTION_OUTCOME_UNKNOWN", "503", 503)] * 8, [False] * 10)
        monitor = await self.monitor(session, submission_max_attempts=3, idempotency_verified=True, submission_retry_on_5xx=True)
        result = await monitor.select_and_verify("A.1")
        self.assertEqual(result.status, "SELECTION_UNVERIFIED")
        self.assertEqual(session.calls.count("submit"), 3)

    async def test_large_retry_after_is_not_replayed(self):
        session = Session([SelectionResult("SELECTION_OUTCOME_UNKNOWN", "429", 429, 30)], [False])
        monitor = await self.monitor(session, submission_max_attempts=3, idempotency_verified=True)
        await monitor.select_and_verify("A.1")
        self.assertEqual(session.calls.count("submit"), 1)

    async def test_verify_success_before_retry_avoids_second_submission(self):
        session = Session([SelectionResult("SELECTION_OUTCOME_UNKNOWN", "503", 503)], [True, True])
        monitor = await self.monitor(session, submission_max_attempts=3, idempotency_verified=True, submission_retry_on_5xx=True)
        self.assertEqual((await monitor.select_and_verify("A.1")).status, "SELECTION_SUCCESS")
        self.assertEqual(session.calls.count("submit"), 1)

    async def test_stop_during_retry_prevents_new_submission(self):
        session = Session([SelectionResult("SELECTION_FAILED", "system error", failure_code="TRANSIENT")], [False, False])
        monitor = await self.monitor(session, submission_max_attempts=3)
        original = session.verify_course_selected
        async def verify(serial):
            monitor.pause_automatic_submissions()
            return await original(serial)
        session.verify_course_selected = verify
        await monitor.select_and_verify("A.1")
        self.assertEqual(session.calls.count("submit"), 1)

    async def test_manual_verification_focuses_course(self):
        session = Session([SelectionResult("VERIFICATION_REQUIRED", "captcha")])
        monitor = await self.monitor(session)
        self.assertEqual((await monitor.select_and_verify("A.1")).status, "VERIFICATION_REQUIRED")
        self.assertIn("focus", session.calls)

    async def test_disabled_target_during_check_does_not_raise(self):
        session = Session()
        monitor = await self.monitor(session)
        records = monitor.last_records
        monitor.update_config(replace(self.config, courses=()))
        await monitor._handle_open_records(records)
        self.assertNotIn("submit", session.calls)

    async def test_failed_target_rearms_from_realtime_without_history_insert(self):
        attempt = self.store.begin_selection_attempt("A.1")
        self.store.update_selection_attempt(attempt.id, "SELECTION_FAILED", "full")
        self.store.record_check(self.config.courses, [CourseRow("A.1", "A", "T", 40, 40)])
        self.store._connection.execute("DELETE FROM status_history")
        self.store._connection.commit()
        self.assertFalse(self.store.auto_attempt_blocked("A.1"))

    async def test_optimistic_quota_retains_inflight_but_releases_unknown(self):
        self.store.quota_policy = "optimistic"
        attempt = self.store.begin_selection_attempt("A.1")
        self.assertIsNone(self.store.reserve_selection_attempt("B.1", 1))
        self.store.update_selection_attempt(attempt.id, "SELECTION_UNVERIFIED", "unknown")
        self.assertIsNotNone(self.store.reserve_selection_attempt("B.1", 1))
        self.assertIsNone(self.store.reserve_selection_attempt("A.1", 2))

    async def test_hybrid_quota_releases_only_after_grace(self):
        self.store.quota_policy = "hybrid"
        self.store.quota_grace_seconds = 30
        attempt = self.store.begin_selection_attempt("A.1")
        self.store.update_selection_attempt(attempt.id, "SELECTION_UNVERIFIED", "unknown")
        self.assertEqual(self.store.selection_reservation_summary(1)["available"], 0)
        old = (datetime.now(timezone.utc) - timedelta(seconds=31)).isoformat()
        self.store._connection.execute("UPDATE selection_attempts SET attempted_at=?", (old,))
        self.store._connection.commit()
        self.assertEqual(self.store.selection_reservation_summary(1)["available"], 1)

    async def test_abandon_cannot_release_inflight(self):
        attempt = self.store.begin_selection_attempt("A.1")
        with self.assertRaises(ValueError):
            self.store.abandon_attempt("A.1")
        self.store.update_selection_attempt(attempt.id, "SELECTION_UNVERIFIED", "unknown")
        self.assertEqual(self.store.abandon_attempt("A.1").status, "SELECTION_ABANDONED")
        self.assertEqual(self.store.selection_reservation_summary(1)["available"], 1)

    async def test_unknown_success_is_reconciled_in_background(self):
        session = Session([SelectionResult("SELECTION_OUTCOME_UNKNOWN", "timeout")], [None, True])
        monitor = await self.monitor(session, reconcile_interval_seconds=.01, unverified_reconcile_delay_seconds=0)
        await monitor.select_and_verify("A.1")
        monitor.start_background_tasks()
        await asyncio.sleep(.04)
        self.assertEqual(self.store.latest_selection_attempt("A.1").status, "SELECTION_SUCCESS")
        self.assertEqual(session.calls.count("submit"), 1)

    async def test_credit_and_time_constraints_block_before_submission(self):
        session = Session()
        session.rows = [CourseRow("A.1", "A", "T", 0, 40, credits=3, time_slots=((1, 1, 1, 2),)), CourseRow("B.1", "B", "Existing", 1, 40, elected=True, credits=3, time_slots=((1, 1, 2, 3),))]
        monitor = await self.monitor(session, max_credits=5)
        self.assertEqual((await monitor.select_and_verify("A.1")).status, "CREDIT_LIMIT")
        monitor.update_config(replace(monitor._config, max_credits=0))
        self.assertEqual((await monitor.select_and_verify("A.1")).status, "TIME_CONFLICT_LOCAL")
        self.assertNotIn("submit", session.calls)

    async def test_success_reverification_does_not_resubmit_on_missing_row(self):
        session = Session(verified=[True, False])
        monitor = await self.monitor(session, reverify_after_seconds=(0,))
        await monitor.select_and_verify("A.1")
        await monitor._reverify_successes()
        self.assertEqual(session.calls.count("submit"), 1)
        self.assertEqual(self.store.latest_selection_attempt("A.1").status, "SELECTION_SUCCESS")

    async def test_full_course_does_not_trigger_hot_burst(self):
        session = Session()
        session.rows = [CourseRow("A.1", "A", "T", 40, 40)]
        monitor = await self.monitor(session, burst_enabled=True)
        self.assertFalse(monitor.burst_active)
        session.rows = [CourseRow("A.1", "A", "T", 39, 40)]
        await monitor.check_once()
        self.assertTrue(monitor.burst_active)

    async def test_dual_shot_counts_actual_sends_once_per_course(self):
        class SlowSession(Session):
            async def select_course(self, serial):
                self.calls.append("submit")
                await asyncio.sleep(.02)
                return SelectionResult("SELECTION_SUCCESS", "ok")
        session = SlowSession()
        monitor = await self.monitor(session, optimistic_dual_shot=True, idempotency_verified=True, optimistic_dual_shot_delay_ms=1, submission_max_attempts=2, max_concurrent_submissions=2)
        self.assertEqual((await monitor.select_and_verify("A.1")).status, "SELECTION_SUCCESS")
        self.assertEqual(session.calls.count("submit"), 2)
        self.assertEqual(self.store.successful_selection_count(), 1)
        self.assertEqual(self.store.latest_selection_attempt("A.1").attempt_count, 2)

    async def test_dual_shot_does_not_exceed_odd_retry_cap(self):
        class SlowSession(Session):
            async def select_course(self, serial):
                self.calls.append("submit")
                await asyncio.sleep(.01)
                return SelectionResult("SELECTION_OUTCOME_UNKNOWN", "503", 503)
        session = SlowSession(verified=[False] * 10)
        monitor = await self.monitor(session, optimistic_dual_shot=True, idempotency_verified=True, optimistic_dual_shot_delay_ms=1, submission_max_attempts=3, max_concurrent_submissions=2, submission_retry_on_5xx=True)
        await monitor.select_and_verify("A.1")
        self.assertEqual(session.calls.count("submit"), 3)
        self.assertEqual(self.store.latest_selection_attempt("A.1").attempt_count, 3)

    async def test_explicit_retry_works_after_monitor_was_stopped(self):
        session = Session(verified=[True])
        monitor = await self.monitor(session)
        monitor.pause_automatic_submissions()
        self.assertEqual((await monitor.retry_selection("A.1")).status, "SELECTION_SUCCESS")
        self.assertFalse(monitor._automatic_submissions_enabled)

    async def test_notification_dedup_survives_restart(self):
        self.assertTrue(self.store.notification_due("course_available", "A.1", 300))
        other = StatusStore(self.root / "status.sqlite3")
        try:
            self.assertFalse(other.notification_due("course_available", "A.1", 300))
        finally:
            other.close()

    async def test_preflight_retry_recovers_transient_read_error(self):
        config_path = self.root / "courses.json"
        config_path.write_text('{"courses":[],"preflight_retry_interval_seconds":0.05,"preflight_max_attempts":2}', encoding="utf-8")
        controller = WebMonitorController(config_path, self.root / "profile", self.root / "web.sqlite3")
        session = Session()
        calls = 0
        async def read():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary")
            return session.rows
        session.read_course_rows = read
        controller._browser = session
        controller._monitor = CourseMonitor(controller._config, session, controller._store, notifier=controller._notifier)
        try:
            await controller._scheduled_preflight()
            self.assertTrue(controller._preflight_ready)
            self.assertEqual(calls, 2)
        finally:
            await controller._monitor.close()
            await controller._notifier.close()
            controller._store.close()


class PacingTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_verification_overtakes_a_waiting_course_list_read(self):
        config = MonitorConfig(1, (), course_list_url="https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=1", request_interval_seconds=.01)
        session = EamsHttpSession(config, Path("profile"))
        session._cookies_loaded = True
        order = []
        def handler(request):
            order.append(request.url.path)
            body = 'var takedLessonsStr="A.1";' if "defaultPage" in request.url.path else 'var lessonJSONs=[{id:1,no:"A.1",code:"A",name:"T",selectedLimit:"0/40"}];'
            return httpx.Response(200, request=request, text=body)
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        session._scheduler.next_read_at = time.monotonic() + .03
        try:
            read = asyncio.create_task(session.read_course_rows())
            await asyncio.sleep(.001)
            verify = asyncio.create_task(session.verify_course_selected("A.1"))
            await asyncio.gather(read, verify)
            self.assertIn("defaultPage", order[0])
            self.assertIn("data.action", order[1])
        finally:
            await session.close()

    async def test_config_change_cannot_publish_stale_selection_actions(self):
        config = MonitorConfig(1, (), course_list_url="https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=1")
        session = EamsHttpSession(config, Path("profile"))
        session._cookies_loaded = True
        def handler(request):
            session.update_config(replace(config, course_list_url=config.course_list_url.replace("profileId=1", "profileId=2")))
            return httpx.Response(200, request=request, text='var lessonJSONs=[{id:1,no:"A.1",code:"A",name:"T",selectedLimit:"0/40"}];')
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            with self.assertRaises(RuntimeError):
                await session.read_course_rows()
            self.assertEqual(session._actions, {})
        finally:
            await session.close()

    async def test_critical_alerts_are_visible_and_acknowledgeable_without_external_sinks(self):
        notifier = Notifier(NotificationConfig(False, False))
        try:
            event = NotificationEvent("verification_required", "A.1", "VERIFICATION_REQUIRED", "captcha")
            await notifier.emit(event)
            await notifier.emit(event)
            self.assertEqual(len(notifier.pending_critical), 1)
            notifier.acknowledge("A.1")
            self.assertEqual(notifier.pending_critical, [])
        finally:
            await notifier.close()

    async def test_circuit_breaker_defers_requests_after_repeated_errors(self):
        session = EamsHttpSession(MonitorConfig(1, (), circuit_open_seconds=.02, error_circuit_threshold=2), Path("profile"))
        try:
            session._request_failed()
            self.assertEqual(session.request_metrics()["cooldown_seconds"], 0)
            session._request_failed()
            self.assertGreater(session.request_metrics()["cooldown_seconds"], 0)
        finally:
            await session.close()

    async def test_urgent_request_respects_retry_after(self):
        scheduler = RequestScheduler(.05, 20)
        scheduler.defer(.03)
        started = time.monotonic()
        try:
            await scheduler.acquire(0, True)
            self.assertGreaterEqual(time.monotonic() - started, .025)
        finally:
            await scheduler.close()

    async def test_budget_applies_even_to_urgent_submission(self):
        scheduler = RequestScheduler(0, 1)
        scheduler.sent.append(time.monotonic() - 59.97)
        started = time.monotonic()
        try:
            await scheduler.acquire(0, True)
            self.assertGreaterEqual(time.monotonic() - started, .025)
            self.assertEqual(scheduler.snapshot()["requests_last_minute"], 1)
        finally:
            await scheduler.close()

    async def test_submission_and_verification_overtake_pending_monitor(self):
        scheduler = RequestScheduler(.01, 20)
        scheduler.next_read_at = time.monotonic() + .1
        order = []
        async def request(name, priority, urgent=False):
            await scheduler.acquire(priority, urgent)
            order.append(name)
        try:
            read = asyncio.create_task(request("monitor", 2))
            await asyncio.sleep(.001)
            verify = asyncio.create_task(request("verify", 1))
            submit = asyncio.create_task(request("submit", 0, True))
            await asyncio.gather(read, verify, submit)
            self.assertEqual(order, ["submit", "verify", "monitor"])
        finally:
            await scheduler.close()

    async def test_cancelled_waiter_does_not_block_queue(self):
        scheduler = RequestScheduler(.01, 10)
        scheduler.defer(.02)
        pending = asyncio.create_task(scheduler.acquire())
        await asyncio.sleep(.001)
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await scheduler.acquire(0, True)
        await scheduler.close()

    async def test_stopped_submission_is_not_sent_after_wait(self):
        config = MonitorConfig(1, (), request_interval_seconds=.01)
        session = EamsHttpSession(config, Path("profile"))
        calls = []
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: (calls.append(request), httpx.Response(200, request=request))[1]))
        session._actions["A.1"] = SelectionAction("POST", "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!batchOperator.action")
        allowed = True
        session.submission_allowed = lambda serial: allowed
        session._scheduler.defer(.03)
        try:
            task = asyncio.create_task(session.select_course("A.1"))
            await asyncio.sleep(.001)
            allowed = False
            with self.assertRaises(RuntimeError):
                await task
            self.assertEqual(calls, [])
        finally:
            await session.close()


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_release_api_requires_confirmation_and_updates_dashboard(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "courses.json"
            path.write_text('{"notifications":{"desktop":false},"courses":[{"course_serial":"A.1","auto_click":true}]}', encoding="utf-8")
            app = create_app(path, root / "profile", root / "status.sqlite3")
            controller = app[CONTROLLER_KEY]
            session = Session()
            controller._browser = session
            controller._monitor = CourseMonitor(controller._config, session, controller._store, notifier=controller._notifier)
            attempt = controller._store.begin_selection_attempt("A.1")
            controller._store.update_selection_attempt(attempt.id, "SELECTION_UNVERIFIED", "unknown")
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                response = await client.post("/api/courses/A.1/abandon", json={})
                self.assertEqual(response.status, 400)
                response = await client.post("/api/courses/A.1/abandon", json={"confirmed": True})
                self.assertEqual(response.status, 200)
                body = await response.json()
                self.assertEqual(body["state"]["selection_attempts"][0]["status"], "SELECTION_ABANDONED")
                self.assertEqual(body["state"]["selection_reservations"]["available"], 2)
                response = await client.get("/")
                self.assertIn("核实后重试", await response.text())
                response = await client.post("/api/alerts/acknowledge")
                self.assertEqual(response.status, 200)
            finally:
                await client.close()


class ConfigurationTests(unittest.TestCase):
    def test_strategy_config_roundtrip_and_guards(self):
        config = parse_config({"submission_max_attempts": 3, "verification_delays": [0, .3, .8], "quota_policy": "hybrid", "monitor_request_interval_seconds": .35, "notifications": {"sound": True}})
        self.assertEqual(parse_config(config_to_dict(config)), config)
        for raw in [{"quota_policy": "invalid"}, {"monitor_request_interval_seconds": float("nan")}, {"optimistic_dual_shot": True}, {"max_requests_per_minute": 0}, {"replacement_mode": "verify_first"}]:
            with self.assertRaises(ValueError):
                parse_config(raw)

    def test_business_metadata_parser(self):
        source = 'var lessonJSONs=[{id:1,no:"A.1",code:"A",name:"T",credits:3,timeSlots:[[1,1,1,2]],selectedCount:0,capacity:40}];'
        rows, _ = parse_course_page(source, "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=1")
        self.assertEqual(rows[0].credits, 3)
        self.assertEqual(rows[0].time_slots, ((1, 1, 1, 2),))

    def test_failure_classification(self):
        for text, expected in [("人数已满", "SEAT_FULL"), ("时间冲突", "TIME_CONFLICT"), ("学分超限", "CREDIT_LIMIT"), ("不可选", "NOT_ELIGIBLE"), ("重复选课", "ALREADY_ELECTED"), ("系统错误", "TRANSIENT"), ("unknown", "UNKNOWN")]:
            self.assertEqual(classify_failure_reason(text), expected)
