from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from aiohttp.test_utils import TestClient, TestServer

from hnfnu_monitor.config import CourseTarget, MonitorConfig, NotificationConfig, parse_config
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import (
    EamsHttpSession,
    LoginRequiredError,
    SelectionAction,
    SelectionResult,
    _count_pairs_from_object,
    _parse_arrange_info,
)
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.notifications import NotificationEvent, Notifier
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import CONTROLLER_KEY, SECURITY_HEADERS, WebMonitorController, create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=12"
COUNT_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!queryStdCount.action?semesterId=1"


class DefectRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_passive_clock_sampling_includes_half_second_truncation_correction(self) -> None:
        session = EamsHttpSession(MonitorConfig(1, ()), Path("profile"))
        now = time.time()
        truncated = float(int(now))
        # Simulate local midpoint exactly at truncated + 0.50 so true server-local offset is ~0.0s.
        fixed_wall = truncated + 0.50

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, request=request, headers={"Date": formatdate(truncated, usegmt=True)})

        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        try:
            with patch("hnfnu_monitor.http_client.time.time", return_value=fixed_wall):
                await session._request("GET", DATA_URL)
            self.assertAlmostEqual(session.server_offset_seconds, 0.0, delta=0.05)
            self.assertTrue(session.request_metrics()["clock_calibrated"])
        finally:
            await session.close()

    async def test_sync_edge_cookies_empty_result_does_not_wipe_active_session(self) -> None:
        config = MonitorConfig(1, (), course_list_url=DATA_URL)
        session = EamsHttpSession(config, Path("profile"))
        await session.set_cookie_header("JSESSIONID=valid123")
        session._actions["A.1"] = SelectionAction("POST", DATA_URL)
        session._actions_at = time.monotonic()
        try:
            with patch.object(session, "_cookies_from_edge_debugger", new=AsyncMock(return_value=[])):
                with self.assertRaises(LoginRequiredError):
                    await session.sync_edge_cookies()
            self.assertTrue(session.ready)
            self.assertEqual(session._client.cookies.get("JSESSIONID"), "valid123")  # type: ignore[union-attr]
            self.assertTrue(session.has_cached_action("A.1"))
        finally:
            await session.close()

    async def test_notifier_acknowledge_allows_new_critical_alert_and_distinct_errors(self) -> None:
        notifier = Notifier(NotificationConfig(desktop=False, webhook=False, sound=False, event_dedup_window_seconds=300))
        try:
            first = NotificationEvent("verification_required", "A.1", "VERIFICATION_REQUIRED", "captcha 1")
            await notifier.emit(first)
            self.assertEqual(len(notifier.pending_critical), 1)
            notifier.acknowledge("A.1")
            self.assertEqual(notifier.pending_critical, [])

            # Re-occurring critical alert within 300s must NOT be swallowed after acknowledge.
            second = NotificationEvent("verification_required", "A.1", "VERIFICATION_REQUIRED", "captcha 1")
            await notifier.emit(second)
            self.assertEqual(len(notifier.pending_critical), 1)

            # Distinct error details should have distinct dedup keys.
            err1 = NotificationEvent("monitor_error", "", "ERROR", "network timeout")
            err2 = NotificationEvent("monitor_error", "", "ERROR", "http 502 bad gateway")
            await notifier.emit(err1)
            await notifier.emit(err2)
            self.assertEqual(
                len([k for k in notifier._last_event if k[0] == "monitor_error"]),
                2,
            )
        finally:
            await notifier.close()

    def test_parse_arrange_info_expands_week_ranges_and_handles_bitmaps(self) -> None:
        range_obj = '{arrangeInfo:[{weekDay:2,startUnit:3,endUnit:4,weeks:"1-4,6-8单"}]}'
        slots = _parse_arrange_info(range_obj)
        weeks = sorted({slot[0] for slot in slots})
        self.assertEqual(weeks, [1, 2, 3, 4, 7])

        # 16-char 0-indexed bitmap starting with '0' (weeks 9..16) should not shift to 8..15.
        short_bitmap = '{arrangeInfo:[{weekDay:1,startUnit:1,endUnit:2,weekState:"0000000011111111"}]}'
        short_weeks = sorted({slot[0] for slot in _parse_arrange_info(short_bitmap)})
        self.assertEqual(short_weeks, list(range(9, 17)))

        # EAMS 20-char 1-indexed bitmap (index 0 unused '0', weeks 1..4).
        eams_bitmap = '{arrangeInfo:[{weekDay:1,startUnit:1,endUnit:2,weekState:"01111000000000000000"}]}'
        eams_weeks = sorted({slot[0] for slot in _parse_arrange_info(eams_bitmap)})
        self.assertEqual(eams_weeks, [1, 2, 3, 4])

    def test_count_pairs_handles_extra_fields_and_mixed_entries(self) -> None:
        raw = '{101:{sc:10,lc:40}, 102:{id:999,lc:50,sc:12}, 103:{sc:5,tc:1,lc:30}}'
        parsed = _count_pairs_from_object(raw)
        self.assertEqual(parsed["101"], (10, 40))
        self.assertEqual(parsed["102"], (12, 50))
        self.assertEqual(parsed["103"], (5, 30))

    async def test_429_long_retry_after_fails_fast_without_blocking_sleep(self) -> None:
        session = EamsHttpSession(MonitorConfig(1, (), monitor_request_interval_seconds=0.05), Path("profile"))
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(429, request=request, headers={"Retry-After": "120"}, text="too many requests")

        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        try:
            started = time.monotonic()
            with self.assertRaises(httpx.HTTPStatusError):
                await session._request("GET", DATA_URL)
            elapsed = time.monotonic() - started
            self.assertEqual(calls, 1)
            self.assertLess(elapsed, 1.0)
            self.assertGreater(session.request_metrics()["cooldown_seconds"], 100.0)
        finally:
            await session.close()

    async def test_trust_selection_response_treats_already_elected_as_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StatusStore(Path(tmp) / "status.sqlite3")

            class AlreadyElectedSession:
                async def read_course_rows(self) -> list[CourseRow]:
                    return [CourseRow("A.1", "A", "Target", 1, 40)]

                async def select_course(self, _: str) -> SelectionResult:
                    return SelectionResult("SELECTION_FAILED", "已选过该课程", failure_code="ALREADY_ELECTED")

                async def verify_course_selected(self, _: str) -> bool:
                    return True

                async def focus_course(self, _: str) -> None:
                    return None

            cfg = MonitorConfig(
                1,
                (CourseTarget("A.1", auto_click=True),),
                notifications=NotificationConfig(False, False),
                trust_selection_response=True,
            )
            monitor = CourseMonitor(cfg, AlreadyElectedSession(), store, verification_delays=(0,))  # type: ignore[arg-type]
            try:
                await monitor.check_once()
                res = await monitor.select_and_verify("A.1")
                self.assertEqual(res.status, "SELECTION_SUCCESS")
                self.assertEqual(store.latest_selection_attempt("A.1").status, "SELECTION_SUCCESS")
            finally:
                await monitor.close()
                store.close()

    async def test_retry_selection_refreshes_expired_action_and_manual_verify_unlocks_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StatusStore(Path(tmp) / "status.sqlite3")
            calls = {"data": 0, "submit": 0, "elected": True}

            def handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "defaultPage" in url:
                    lessons = "[{no:'A.1'}]" if calls["elected"] else "[]"
                    return httpx.Response(200, request=request, text=f"var takedLessonsStr={lessons};")
                if "data.action" in url:
                    calls["data"] += 1
                    return httpx.Response(200, request=request, text="var lessonJSONs=[{id:1,no:'A.1',selectedCount:1,limitCount:40}];")
                calls["submit"] += 1
                return httpx.Response(200, request=request, json={"success": True, "message": "ok"})

            cfg = MonitorConfig(
                1,
                (CourseTarget("A.1", auto_click=True),),
                course_list_url=DATA_URL,
                notifications=NotificationConfig(False, False),
                monitor_request_interval_seconds=0.05,
            )
            session = EamsHttpSession(cfg, Path(tmp) / "profile")
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
            session._cookies_loaded = True
            monitor = CourseMonitor(cfg, session, store, verification_delays=(0,))
            try:
                await monitor.check_once()
                first = await monitor.select_and_verify("A.1")
                self.assertEqual(first.status, "SELECTION_SUCCESS")

                # Simulate server rollback: user manually verifies -> status becomes SELECTION_FAILED -> retry works even after action TTL expired.
                calls["elected"] = False
                verified = await monitor.verify_selection("A.1")
                self.assertEqual(verified.status, "SELECTION_FAILED")

                session._actions_at -= 500
                self.assertFalse(session.has_cached_action("A.1"))
                calls["elected"] = True
                retried = await monitor.retry_selection("A.1")
                self.assertEqual(retried.status, "SELECTION_SUCCESS")
                self.assertGreaterEqual(calls["data"], 2)
                self.assertEqual(calls["submit"], 2)
            finally:
                await monitor.close()
                await session.close()
                store.close()

    async def test_config_validation_rejects_null_bool_inf_and_invalid_bounds(self) -> None:
        for bad in (
            {"poll_interval_seconds": None},
            {"poll_interval_seconds": True},
            {"request_interval_seconds": float("inf")},
            {"scheduled_lead_ms": 6000},
            {"scheduled_preflight_seconds": 60, "action_ttl_seconds": 30},
            {"courses": [{"course_serial": "A.1", "priority": None}]},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                parse_config(bad)

    async def test_web_config_syncs_schedule_bumps_version_handles_bad_json_and_abandons_without_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[{"course_serial":"A.1","auto_click":true}]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            # Seed unresolved attempt before any browser/monitor is started.
            attempt = controller._store.begin_selection_attempt("A.1")
            controller._store.update_selection_attempt(attempt.id, "SELECTION_UNVERIFIED", "legacy")

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                # 1. Abandon works without starting monitor/session.
                abandon_resp = await client.post("/api/courses/A.1/abandon", json={"confirmed": True})
                self.assertEqual(abandon_resp.status, 200)

                # 2. Invalid null config field returns clean 400 (not 500).
                bad_cfg = await client.put("/api/config", json={"poll_interval_seconds": None, "courses": []})
                self.assertEqual(bad_cfg.status, 400)

                # 3. Updating clock settings bumps catalog_version so lite poll gets full updated config.
                v1 = controller.catalog_version
                save_clock = await client.put(
                    "/api/clock/settings",
                    json={"server_clock_enabled": True, "scheduled_lead_ms": 15},
                )
                self.assertEqual(save_clock.status, 200)
                self.assertGreater(controller.catalog_version, v1)
                lite_after = await client.get(f"/api/state?lite=1&catalog_version={v1}")
                lite_json = await lite_after.json()
                self.assertTrue(lite_json["config"]["server_clock_enabled"])
                self.assertEqual(lite_json["config"]["scheduled_lead_ms"], 15.0)

                # 4. PUT /api/config cancels an active schedule task when scheduled_start_at is cleared.
                session = await controller._ensure_session()
                session._cookies_loaded = True
                controller._config = parse_config({
                    **controller.state()["config"],
                    "course_list_url": DATA_URL,
                })
                session.update_config(controller._config)
                future = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
                await controller.schedule_monitoring(future)
                old_task = controller._schedule_task
                self.assertIsNotNone(old_task)
                cleared_cfg = {**controller.state()["config"], "scheduled_start_at": None}
                put_resp = await client.put("/api/config", json=cleared_cfg)
                self.assertEqual(put_resp.status, 200)
                await asyncio.sleep(0)
                self.assertIsNone(controller._schedule_task)
                self.assertTrue(old_task.cancelled() or old_task.done())  # type: ignore[union-attr]

                # 5. Strict CSP and static clock assets served cleanly without inline scripts/styles.
                self.assertNotIn("unsafe-inline", SECURITY_HEADERS["Content-Security-Policy"])
                for route in ("/", "/clock", "/clock.css", "/clock.js"):
                    resp = await client.get(route)
                    self.assertEqual(resp.status, 200)
                    self.assertNotIn("unsafe-inline", resp.headers.get("Content-Security-Policy", ""))
                index_html = await (await client.get("/")).text()
                clock_html = await (await client.get("/clock")).text()
                self.assertNotIn("style=", index_html)
                self.assertNotIn("style=", clock_html)
                self.assertNotIn("<style>", clock_html)
                self.assertNotIn("<script>", clock_html)
            finally:
                await client.close()

    def test_packaging_and_repo_hygiene(self) -> None:
        iss_text = (PROJECT_ROOT / "packaging" / "hnfnu-monitor.iss").read_text(encoding="utf-8")
        self.assertNotIn(r"D:\PYCfile\GetClasses", iss_text)
        self.assertIn("AppId={#AppId}", iss_text)
        self.assertIn(r"DefaultDirName={autopf}\{#InstallSubDir}", iss_text)

        req_text = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertNotIn("certifi==", req_text)
        self.assertIn("certifi>=", req_text)

        workflow_text = (PROJECT_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("npm ci", workflow_text)
        self.assertIn("/DInstallSubDir=hnfnu-monitor-electron", workflow_text)
        self.assertFalse((PROJECT_ROOT / "ROLLBACK.sh").exists())


if __name__ == "__main__":
    unittest.main()
