from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import tempfile
import unittest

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

    def test_monitor_run_only_checks_seats_without_auto_clicking(self) -> None:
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
            asyncio.run(monitor.run(once=True))
            asyncio.run(monitor.run(once=True))
            asyncio.run(monitor.close())
            store.close()
            self.assertEqual(browser.clicks, [])
            connection = sqlite3.connect(database)
            events = connection.execute("SELECT status FROM status_history WHERE status = 'SELECTION_SUCCESS'").fetchall()
            connection.close()
            self.assertEqual(events, [])
