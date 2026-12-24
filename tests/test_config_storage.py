from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from hnfnu_monitor.config import CourseTarget, is_course_selection_url, load_config, parse_config
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import WebMonitorController


class ConfigAndStorageTests(unittest.TestCase):
    def test_recognizes_only_hnfnu_course_selection_urls(self) -> None:
        self.assertTrue(is_course_selection_url("https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!defaultPage.action?electionProfile.id=1"))
        self.assertFalse(is_course_selection_url("https://jwgl.hnfnu.edu.cn:9080/eams/home.action"))
        self.assertFalse(is_course_selection_url("https://example.com/eams/stdElectCourse!defaultPage.action"))

    def test_limits_poll_interval_and_records_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "courses.json"
            config.write_text(
                '{"poll_interval_seconds":1,"courses":[{"course_serial":"A.1"}]}',
                encoding="utf-8",
            )
            loaded = load_config(config)
            self.assertEqual(loaded.poll_interval_seconds, 1)
            store = StatusStore(root / "status.sqlite3")
            records = store.record_check(loaded.courses, [CourseRow("A.1", "A", "Test", 1, 2)])
            store.close()
            self.assertEqual(records[0].status, "OPEN")

    def test_records_a_login_requirement_without_claiming_course_absence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "status.sqlite3")
            records = store.record_unavailable((CourseTarget("A.1"),), "LOGIN_REQUIRED", "Log in first.")
            store.close()
            self.assertEqual(records[0].status, "LOGIN_REQUIRED")

    def test_reads_the_per_course_auto_click_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "courses.json"
            config.write_text('{"courses":[{"course_serial":"A.1","auto_click":true}]}', encoding="utf-8")
            loaded = load_config(config)
            self.assertTrue(loaded.courses[0].auto_click)

    def test_parses_web_configuration_before_it_is_saved(self) -> None:
        loaded = parse_config({"poll_interval_seconds": 45, "courses": [{"course_serial": "A.1", "priority": 2}]})
        self.assertEqual(loaded.poll_interval_seconds, 45)
        self.assertEqual(loaded.courses[0].priority, 2)

    def test_reads_recent_history_for_the_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "status.sqlite3")
            store.record_event("A.1", "ROW_FOCUSED", "Shown in Edge.")
            history = store.recent_history()
            store.close()
            self.assertEqual(history[0]["course_serial"], "A.1")
            self.assertEqual(history[0]["status"], "ROW_FOCUSED")

    def test_adds_selected_catalog_classes_to_monitoring(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "courses.json"
            config.write_text('{"courses":[{"course_serial":"A.1"}]}', encoding="utf-8")
            controller = WebMonitorController(config, root / "profile", root / "status.sqlite3")
            controller._course_catalog = [CourseRow("B.2", "B", "Selected class", 0, 40)]
            message = controller.add_targets(["B.2"], auto_click=True)
            self.assertIn("Added 1", message)
            self.assertEqual(controller.state()["config"]["courses"][1]["course_serial"], "B.2")
            self.assertTrue(controller.state()["config"]["courses"][1]["auto_click"])
            controller._store.close()
