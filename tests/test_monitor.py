from __future__ import annotations

import asyncio
from contextlib import redirect_stderr
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest

import main as app_main
from hnfnu_monitor.config import CourseTarget, MonitorConfig, NotificationConfig
from hnfnu_monitor.http_client import SelectionResult
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.storage import StatusStore


class FakeBrowser:
    def __init__(self) -> None:
        self.clicks: list[str] = []

    async def read_course_rows(self) -> list[CourseRow]:
        return [
            CourseRow("TSTY1011.83", "TSTY1011", "Other class", 0, 40),
            CourseRow("TSTY1011.L8", "TSTY1011", "Target class", 0, 40),
        ]

    async def select_course(self, course_serial: str) -> SelectionResult:
        self.clicks.append(course_serial)
        return SelectionResult("SELECTION_SUCCESS", "selected")

    async def verify_course_selected(self, course_serial: str) -> bool:
        return course_serial == "TSTY1011.L8"

    async def focus_course(self, course_serial: str) -> None:
        raise AssertionError("The auto-click target should not use manual focus.")


class CourseMonitorTests(unittest.TestCase):
    def test_effective_poll_interval_uses_monitor_interval(self) -> None:
        config = MonitorConfig(30, (CourseTarget("A.1"),), notifications=NotificationConfig(False, False))
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "interval.sqlite3")
            monitor = CourseMonitor(config, FakeBrowser(), store)
            self.assertGreaterEqual(monitor.effective_poll_interval_seconds, 30)
            asyncio.run(monitor.close())
            store.close()

    def test_read_only_check_does_not_auto_click(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "status.sqlite3"
            store = StatusStore(database)
            browser = FakeBrowser()
            config = MonitorConfig(
                30,
                (CourseTarget("TSTY1011.L8", auto_click=True),),
                notifications=NotificationConfig(False, False),
            )
            monitor = CourseMonitor(config, browser, store, verification_delays=(0,))
            asyncio.run(monitor.check_once(trigger_actions=False))
            asyncio.run(monitor.check_once(trigger_actions=False))
            asyncio.run(monitor.close())
            store.close()
            self.assertEqual(browser.clicks, [])
            connection = sqlite3.connect(database)
            events = connection.execute("SELECT status FROM status_history WHERE status = 'SELECTION_SUCCESS'").fetchall()
            connection.close()
            self.assertEqual(events, [])

    def test_cli_terminal_modes_removed(self) -> None:
        project_root = Path(__file__).resolve().parent.parent
        self.assertFalse((project_root / "hnfnu_monitor" / "legacy_terminal.py").exists())
        self.assertFalse(hasattr(CourseMonitor, "run"))
        self.assertFalse(hasattr(CourseMonitor, "print_records"))

        default_args = app_main.parse_args([])
        self.assertEqual(default_args.command, "web")
        electron_args = app_main.parse_args(["web", "--no-browser", "--host", "127.0.0.1", "--port", "8765"])
        self.assertEqual(electron_args.command, "web")
        self.assertTrue(electron_args.no_browser)
        self.assertEqual(electron_args.port, 8765)

        for removed in ("run", "check", "init"):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    app_main.parse_args([removed])
