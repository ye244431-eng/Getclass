from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import time
import unittest

import httpx
from aiohttp.test_utils import TestClient, TestServer

from hnfnu_monitor.config import CourseTarget, MonitorConfig, NotificationConfig
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import EamsHttpSession, SelectionAction, SelectionResult
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import _is_loopback_host, create_app


class SlowSelectionSession:
    def __init__(self, rows: list[CourseRow] | None = None, elected: set[str] | None = None) -> None:
        self.selections: list[str] = []
        self.rows = rows or [CourseRow("A.1", "A", "Target", 0, 40, elected=False)]
        self.elected = elected or set()

    async def read_course_rows(self) -> list[CourseRow]:
        return self.rows

    async def select_course(self, course_serial: str) -> SelectionResult:
        self.selections.append(course_serial)
        await asyncio.sleep(0.02)
        return SelectionResult("SELECTION_SUCCESS", "selected")

    async def verify_course_selected(self, course_serial: str) -> bool:
        return course_serial in self.elected or course_serial == "A.1"

    async def focus_course(self, _: str) -> None:
        return None


def config(courses: tuple[CourseTarget, ...] = (CourseTarget("A.1", auto_click=True),)) -> MonitorConfig:
    return MonitorConfig(30, courses, notifications=NotificationConfig(False, False), request_interval_seconds=0.03)


class HardeningTests(unittest.TestCase):
    def test_loopback_detection_rejects_remote_hosts(self) -> None:
        self.assertTrue(_is_loopback_host("127.0.0.1"))
        self.assertTrue(_is_loopback_host("::1"))
        self.assertTrue(_is_loopback_host("localhost"))
        self.assertFalse(_is_loopback_host("0.0.0.0"))
        self.assertFalse(_is_loopback_host("192.168.1.10"))

    def test_remote_access_token_is_required(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config_path = root / "courses.json"
                config_path.write_text('{"courses":[]}', encoding="utf-8")
                app = create_app(config_path, root / "profile", root / "status.sqlite3", "secret")
                server = TestServer(app)
                client = TestClient(server)
                await client.start_server()
                try:
                    denied = await client.get("/api/state")
                    self.assertEqual(denied.status, 401)
                    api_query = await client.get("/api/state?token=secret")
                    self.assertEqual(api_query.status, 401)
                    initial_page = await client.get("/?token=secret")
                    self.assertEqual(initial_page.status, 200)
                    allowed = await client.get("/api/state", headers={"X-HNFNU-Monitor-Token": "secret"})
                    self.assertEqual(allowed.status, 200)
                    legacy = await client.get("/index.html", headers={"X-HNFNU-Monitor-Token": "secret"}, allow_redirects=False)
                    self.assertEqual(legacy.status, 302)
                    self.assertEqual(legacy.headers["Location"], "/")
                finally:
                    await client.close()

        asyncio.run(scenario())

    def test_same_course_concurrent_selection_submits_once(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                store = StatusStore(Path(temporary) / "status.sqlite3")
                session = SlowSelectionSession()
                monitor = CourseMonitor(config(), session, store, verification_delays=(0,))
                await monitor.check_once()
                first, second = await asyncio.gather(
                    monitor.select_and_verify("A.1"),
                    monitor.select_and_verify("A.1"),
                )
                self.assertEqual(session.selections, ["A.1"])
                self.assertEqual(first.status, "SELECTION_SUCCESS")
                self.assertIn(second.status, {"SELECTION_LIMIT_REACHED", "SELECTION_UNVERIFIED"})
                await monitor.close()
                store.close()

    def test_cross_course_reservation_never_exceeds_limit(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                store = StatusStore(Path(temporary) / "status.sqlite3")
                rows = [CourseRow("A.1", "A", "First", 0, 40), CourseRow("B.1", "B", "Second", 0, 40)]
                session = SlowSelectionSession(rows, {"A.1", "B.1"})
                monitor = CourseMonitor(
                    MonitorConfig(30, (CourseTarget("A.1", auto_click=True), CourseTarget("B.1", auto_click=True)), max_successful_selections=1, notifications=NotificationConfig(False, False)),
                    session,
                    store,
                    verification_delays=(0,),
                )
                await monitor.check_once()
                results = await asyncio.gather(monitor.select_and_verify("A.1"), monitor.select_and_verify("B.1"))
                self.assertEqual(len(session.selections), 1)
                self.assertEqual(sum(result.status == "SELECTION_SUCCESS" for result in results), 1)
                self.assertEqual(store.selection_reservation_summary(1), {"successful": 1, "reserved": 0, "available": 0})
                await monitor.close()
                store.close()

        asyncio.run(scenario())

    def test_manual_selection_endpoint_is_removed(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config_path = root / "courses.json"
                config_path.write_text('{"courses":[]}', encoding="utf-8")
                app = create_app(config_path, root / "profile", root / "status.sqlite3")
                server = TestServer(app)
                client = TestClient(server)
                await client.start_server()
                try:
                    response = await client.post("/api/courses/A.1/select")
                    self.assertIn(response.status, {404, 405})
                finally:
                    await client.close()

        asyncio.run(scenario())

    def test_old_unrelated_attempt_does_not_block_current_camping_targets(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                store = StatusStore(Path(temporary) / "status.sqlite3")
                old = store.begin_selection_attempt("OLD.1")
                store.update_selection_attempt(old.id, "SELECTION_UNVERIFIED", "legacy target")
                session = SlowSelectionSession()
                monitor = CourseMonitor(
                    MonitorConfig(
                        30,
                        (CourseTarget("A.1", auto_click=True),),
                        max_successful_selections=1,
                        notifications=NotificationConfig(False, False),
                    ),
                    session,
                    store,
                    verification_delays=(0,),
                )
                monitor.arm_camping()
                await monitor.check_once(trigger_actions=True)
                self.assertEqual(session.selections, ["A.1"])
                self.assertEqual(
                    store.selection_reservation_summary(1, ("A.1",)),
                    {"successful": 1, "reserved": 0, "available": 0},
                )
                await monitor.close()
                store.close()

        asyncio.run(scenario())

    def test_reconciliation_is_read_only_and_confirms_pending_attempt(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                store = StatusStore(Path(temporary) / "status.sqlite3")
                attempt = store.begin_selection_attempt("A.1")
                store.update_selection_attempt(attempt.id, "SELECTION_UNVERIFIED", "unknown")
                session = SlowSelectionSession(elected={"A.1"})
                monitor = CourseMonitor(config(), session, store, verification_delays=(0,))
                await monitor.reconcile_incomplete_attempts()
                self.assertEqual(session.selections, [])
                self.assertEqual(store.latest_selection_attempt("A.1").status, "SELECTION_SUCCESS")
                await monitor.close()
                store.close()

        asyncio.run(scenario())

    def test_temporary_post_result_is_unknown_and_not_replayed(self) -> None:
        async def scenario() -> None:
            calls: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                calls.append(request.method)
                return httpx.Response(429, request=request, headers={"Retry-After": "15"}, text="temporarily unavailable")

            session = EamsHttpSession(config(), Path("profile"))
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
            session._actions["A.1"] = SelectionAction("POST", "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!batchOperator.action")
            try:
                result = await session.select_course("A.1")
            finally:
                await session.close()
            self.assertEqual(calls, ["POST"])
            self.assertEqual(result.status, "SELECTION_OUTCOME_UNKNOWN")
            self.assertEqual(result.retry_after_seconds, 15.0)

        asyncio.run(scenario())

    def test_http_requests_share_the_configured_minimum_interval(self) -> None:
        async def scenario() -> None:
            observed: list[float] = []

            def handler(request: httpx.Request) -> httpx.Response:
                observed.append(time.monotonic())
                return httpx.Response(200, request=request)

            session = EamsHttpSession(config(), Path("profile"))
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
            url = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action"
            try:
                await asyncio.gather(session._request("GET", url), session._request("GET", url))
            finally:
                await session.close()
            self.assertEqual(len(observed), 2)
            self.assertGreaterEqual(observed[1] - observed[0], 0.025)

        asyncio.run(scenario())

    def test_newly_open_seat_submission_bypasses_read_poll_delay(self) -> None:
        async def scenario() -> None:
            observed: list[tuple[str, float]] = []

            def handler(request: httpx.Request) -> httpx.Response:
                observed.append((request.method, time.monotonic()))
                return httpx.Response(200, request=request)

            session = EamsHttpSession(config(), Path("profile"))
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
            url = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action"
            try:
                await session._request("GET", url)
                await session._request("POST", url, retry=False, urgent=True)
            finally:
                await session.close()
            self.assertEqual([method for method, _ in observed], ["GET", "POST"])
            self.assertLess(observed[1][1] - observed[0][1], 0.02)

        asyncio.run(scenario())

    def test_stable_observations_are_not_repeated_in_history(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "status.sqlite3")
            targets = (CourseTarget("A.1"),)
            store.record_check(targets, [CourseRow("A.1", "A", "Target", 1, 40)])
            store.record_check(targets, [CourseRow("A.1", "A", "Target", 1, 40)])
            self.assertEqual(len(store.recent_history()), 1)
            store.record_check(targets, [CourseRow("A.1", "A", "Target", 2, 40)])
            self.assertEqual(len(store.recent_history()), 2)
            store.close()
