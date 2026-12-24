from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from hnfnu_monitor.config import (
    CourseTarget,
    MonitorConfig,
    NotificationConfig,
    config_to_dict,
    parse_config,
)
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import EamsHttpSession, LoginRequiredError, SelectionResult, parse_course_page
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.notifications import NotificationEvent, Notifier
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import _write_config_atomic


class ReliableFakeSession:
    def __init__(self, rows: list[CourseRow], verification: list[bool | None]) -> None:
        self.rows = rows
        self.verification = verification
        self.selections: list[str] = []

    async def read_course_rows(self) -> list[CourseRow]:
        return self.rows

    async def select_course(self, course_serial: str) -> SelectionResult:
        self.selections.append(course_serial)
        return SelectionResult("SELECTION_SUCCESS", "Server response said success.")

    async def verify_course_selected(self, course_serial: str) -> bool | None:
        return self.verification.pop(0) if self.verification else None

    async def focus_course(self, course_serial: str) -> None:
        return None


class RecoveringHttpSession(EamsHttpSession):
    def __init__(self, config: MonitorConfig, source: str) -> None:
        super().__init__(config, Path("profile"))
        self._cookies_loaded = True
        self._cookie_source = source
        self.read_attempts = 0
        self.sync_attempts = 0

    async def _read_course_rows_once(self) -> list[CourseRow]:
        self.read_attempts += 1
        if self.read_attempts == 1:
            raise LoginRequiredError("expired")
        return [CourseRow("A.1", "A", "Target", 0, 40)]

    async def sync_edge_cookies(self) -> int:
        self.sync_attempts += 1
        self._cookie_source = "edge"
        return 1


def quiet_config(courses: tuple[CourseTarget, ...]) -> MonitorConfig:
    return MonitorConfig(30, courses, notifications=NotificationConfig(False, False))


class ReliabilityTests(unittest.TestCase):
    def test_fast_polling_uses_absolute_timezone_aware_windows(self) -> None:
        start = datetime(2026, 9, 1, 9, 50, tzinfo=timezone(timedelta(hours=8)))
        config = parse_config(
            {
                "poll_interval_seconds": 30,
                "fast_poll_interval_seconds": 10,
                "fast_poll_windows": [
                    {"start_at": start.isoformat(), "end_at": (start + timedelta(minutes=40)).isoformat()}
                ],
                "courses": [{"course_serial": "A.1"}],
            }
        )
        self.assertEqual(config.poll_delay(start + timedelta(minutes=1)), 10)
        self.assertEqual(config.poll_delay(start - timedelta(seconds=5)), 5)
        self.assertEqual(parse_config(config_to_dict(config)), config)
        with self.assertRaises(ValueError):
            parse_config(
                {
                    "fast_poll_windows": [{"start_at": "2026-09-01T09:00:00", "end_at": "2026-09-01T10:00:00"}],
                    "courses": [{"course_serial": "A.1"}],
                }
            )

    def test_parser_marks_a_lesson_from_elected_ids(self) -> None:
        html = """
        <script>electedIds["l12345"] = true;</script>
        <table>
          <tr><th>课程序号</th><th>课程代码</th><th>课程名称</th><th>已选/上限</th><th>操作</th></tr>
          <tr><td>A.1</td><td>A</td><td>Target</td><td>1/40</td><td><a onclick="electCourse(12345)">选课</a></td></tr>
        </table>
        """
        rows, actions = parse_course_page(
            html,
            "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=7",
        )
        self.assertTrue(rows[0].elected)
        self.assertEqual(rows[0].lesson_id, "12345")
        self.assertEqual(actions["A.1"].lesson_id, "12345")

    def test_success_requires_verification_and_priority_controls_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "status.sqlite3")
            rows = [CourseRow("LOW.1", "LOW", "Low", 0, 40), CourseRow("HIGH.1", "HIGH", "High", 0, 40)]
            session = ReliableFakeSession(rows, [True, True])
            config = quiet_config(
                (
                    CourseTarget("LOW.1", priority=5, auto_click=True),
                    CourseTarget("HIGH.1", priority=1, auto_click=True),
                )
            )
            monitor = CourseMonitor(config, session, store, verification_delays=(0,))
            asyncio.run(monitor.check_once(trigger_actions=True))
            self.assertEqual(session.selections, ["HIGH.1", "LOW.1"])
            attempts = store.recent_selection_attempts()
            self.assertTrue(all(attempt["status"] == "SELECTION_SUCCESS" for attempt in attempts))
            store.close()

    def test_unverified_attempt_blocks_duplicate_submission_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "status.sqlite3")
            session = ReliableFakeSession([CourseRow("A.1", "A", "Target", 0, 40)], [None])
            config = quiet_config((CourseTarget("A.1", auto_click=True),))
            first = CourseMonitor(config, session, store, verification_delays=(0,))
            asyncio.run(first.check_once(trigger_actions=True))
            self.assertEqual(store.latest_selection_attempt("A.1").status, "SELECTION_UNVERIFIED")
            second = CourseMonitor(config, session, store, verification_delays=(0,))
            asyncio.run(second.check_once(trigger_actions=True))
            self.assertEqual(session.selections, ["A.1"])
            store.close()

    def test_confirmed_success_cannot_be_explicitly_retried(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "status.sqlite3")
            session = ReliableFakeSession([CourseRow("A.1", "A", "Target", 0, 40)], [True])
            config = quiet_config((CourseTarget("A.1", auto_click=True),))
            monitor = CourseMonitor(config, session, store, verification_delays=(0,))
            asyncio.run(monitor.check_once(trigger_actions=True))
            with self.assertRaises(ValueError):
                asyncio.run(monitor.retry_selection("A.1"))
            self.assertEqual(session.selections, ["A.1"])
            store.close()

    def test_missing_webhook_environment_is_reported_without_raising(self) -> None:
        async def scenario() -> None:
            notifier = Notifier(NotificationConfig(False, True))
            with patch.dict("os.environ", {"HNFNU_MONITOR_WEBHOOK_URL": ""}, clear=False):
                await notifier.emit(NotificationEvent("monitor_error", "", "ERROR", "test"))
                await notifier._queue.join()
                self.assertIn("HNFNU_MONITOR_WEBHOOK_URL", notifier.last_error)
                await notifier.close()

        asyncio.run(scenario())

    def test_non_open_observation_rearms_a_failed_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "status.sqlite3")
            attempt = store.begin_selection_attempt("A.1")
            store.update_selection_attempt(attempt.id, "SELECTION_FAILED", "failed")
            self.assertTrue(store.auto_attempt_blocked("A.1"))
            store.record_check((CourseTarget("A.1"),), [CourseRow("A.1", "A", "Target", 40, 40)])
            self.assertFalse(store.auto_attempt_blocked("A.1"))
            store.close()

    def test_get_retries_but_post_does_not_and_redirect_is_checked_before_following(self) -> None:
        async def scenario() -> None:
            calls: list[str] = []

            def retry_handler(request: httpx.Request) -> httpx.Response:
                calls.append(request.method)
                return httpx.Response(500 if len(calls) == 1 else 200, request=request, text="ok")

            session = EamsHttpSession(quiet_config((CourseTarget("A.1"),)), Path("profile"))
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(retry_handler), follow_redirects=False)
            url = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action"
            with patch("hnfnu_monitor.http_client.asyncio.sleep", new=AsyncMock()), patch("hnfnu_monitor.http_client.random.uniform", return_value=0):
                response = await session._request("GET", url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(calls, ["GET", "GET"])
            calls.clear()
            response = await session._request("POST", url)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(calls, ["POST"])
            calls.clear()
            response = await session._request("GET", url, retry=False)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(calls, ["GET"])
            await session.close()

            redirect_calls = 0

            def redirect_handler(request: httpx.Request) -> httpx.Response:
                nonlocal redirect_calls
                redirect_calls += 1
                return httpx.Response(302, request=request, headers={"Location": "https://example.com/login"})

            session = EamsHttpSession(quiet_config((CourseTarget("A.1"),)), Path("profile"))
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(redirect_handler), follow_redirects=False)
            with self.assertRaises(RuntimeError):
                await session._request("GET", url)
            self.assertEqual(redirect_calls, 1)
            await session.close()

        asyncio.run(scenario())

    def test_only_edge_backed_sessions_are_recovered_automatically(self) -> None:
        config = quiet_config((CourseTarget("A.1"),))
        config = MonitorConfig(
            config.poll_interval_seconds,
            config.courses,
            course_list_url="https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action",
            notifications=config.notifications,
        )
        edge = RecoveringHttpSession(config, "edge")
        self.assertEqual(asyncio.run(edge.read_course_rows())[0].course_serial, "A.1")
        self.assertEqual(edge.sync_attempts, 1)
        pasted = RecoveringHttpSession(config, "pasted")
        with self.assertRaises(LoginRequiredError):
            asyncio.run(pasted.read_course_rows())
        self.assertEqual(pasted.sync_attempts, 0)

    def test_atomic_config_write_keeps_a_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "courses.json"
            path.write_text('{"old":true}\n', encoding="utf-8")
            _write_config_atomic(path, {"courses": [{"course_serial": "A.1"}]})
            self.assertIn('"course_serial": "A.1"', path.read_text(encoding="utf-8"))
            self.assertEqual(path.with_suffix(".json.bak").read_text(encoding="utf-8"), '{"old":true}\n')


if __name__ == "__main__":
    unittest.main()
