from __future__ import annotations

import unittest

from hnfnu_monitor.eams import parse_course_rows
from hnfnu_monitor.http_client import (
    CAPACITY_HEADER,
    COURSE_CODE_HEADER,
    COURSE_NAME_HEADER,
    COURSE_SERIAL_HEADER,
    classify_selection_text,
    parse_course_page,
    parse_selected_course_serials,
)


RAW_ROWS = [
    {"course_serial": "TSTY1011.83", "course_code": "TSTY1011", "course_name": "PE 3", "selected_limit": "0/40"},
    {"course_serial": "TSTY1011.L1", "course_code": "TSTY1011", "course_name": "PE 3", "selected_limit": "38 / 38"},
]


class EamsParserTests(unittest.TestCase):
    def test_reads_normalized_rows_and_capacity(self) -> None:
        rows = parse_course_rows(RAW_ROWS)
        self.assertEqual([row.course_serial for row in rows], ["TSTY1011.83", "TSTY1011.L1"])
        self.assertTrue(rows[0].available)
        self.assertFalse(rows[1].available)

    def test_ignores_rows_without_a_valid_capacity(self) -> None:
        self.assertEqual(parse_course_rows([{"course_serial": "A.1", "selected_limit": "not available"}]), [])

    def test_parses_server_html_and_builds_the_eams_http_action(self) -> None:
        html = f"""
        <table>
          <tr><th>{COURSE_SERIAL_HEADER}</th><th>{COURSE_CODE_HEADER}</th><th>{COURSE_NAME_HEADER}</th><th>{CAPACITY_HEADER}</th><th>Action</th></tr>
          <tr><td>TSTY1011.L8</td><td>TSTY1011</td><td>Target</td><td>0/40</td><td><a href="javascript:void(0)" onclick="electCourse(12345)">\u9009\u8bfe</a></td></tr>
        </table>
        """
        page_url = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=77"
        rows, actions = parse_course_page(html, page_url)
        self.assertEqual(rows[0].course_serial, "TSTY1011.L8")
        self.assertEqual(actions["TSTY1011.L8"].method, "POST")
        self.assertIn("profileId=77", actions["TSTY1011.L8"].url)
        self.assertEqual(dict(actions["TSTY1011.L8"].data)["operator0"], "12345:true:0")
        self.assertEqual(dict(actions["TSTY1011.L8"].data)["lesson0"], "12345")
        self.assertEqual(dict(actions["TSTY1011.L8"].data)["schLessonGroup_12345"], "0")

    def test_parses_data_action_lesson_jsons_and_builds_selection_action(self) -> None:
        payload = """
        var lessonJSONs = [
          {
            id: 233854,
            no: 'TSWL2305.01',
            name: '\u4e2d\u534e\u8bd7\u8bcd\u4e4b\u7f8e\uff08\u7ebf\u4e0a\uff09',
            code: 'TSWL2305',
            arrangeInfo: [],
            schLessonGroups: []
          },
          {
            id: 233833,
            no: 'TSWL2306.01',
            name: '\u820c\u5c16\u4e0a\u7684\u690d\u7269\u5b66\uff08\u7ebf\u4e0a\uff09',
            code: 'TSWL2306',
            arrangeInfo: []
          }
        ];
        var lessonId2Counts = {'233854': [0, 32], '233833': [32, 32]};
        """
        rows, actions = parse_course_page(
            payload,
            "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=1871",
        )
        self.assertEqual([row.course_serial for row in rows], ["TSWL2305.01", "TSWL2306.01"])
        self.assertEqual(rows[0].selected, 0)
        self.assertEqual(rows[0].capacity, 32)
        self.assertTrue(rows[0].available)
        self.assertFalse(rows[1].available)
        self.assertEqual(actions["TSWL2305.01"].method, "POST")
        self.assertIn("profileId=1871", actions["TSWL2305.01"].url)
        self.assertEqual(dict(actions["TSWL2305.01"].data)["operator0"], "233854:true:0")
        self.assertEqual(dict(actions["TSWL2305.01"].data)["lesson0"], "233854")

    def test_parses_hnfnu_selected_courses_from_default_page(self) -> None:
        html = '''<script>
        var takedLessonsStr = [
          {id: 1, no: "A.1", name: "Selected A"},
          {id: 2, no: "B.1", name: "Selected B"}
        ];
        </script>'''
        serials, definitive = parse_selected_course_serials(html)
        self.assertTrue(definitive)
        self.assertEqual(serials, {"A.1", "B.1"})
        self.assertEqual(parse_selected_course_serials("<html></html>"), (set(), False))

    def test_merges_separate_lesson_count_response(self) -> None:
        lessons = """
        var lessonJSONs = [{
          id: 233886,
          no: 'TSZJ2213.01',
          name: 'Target',
          code: 'TSZJ2213'
        }];
        """
        counts = """
        window.lessonId2Counts = {
          '233886': {sc: 0, lc: 50}
        };
        """
        rows, _ = parse_course_page(
            lessons,
            "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=1871",
            count_content=counts,
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].selected, 0)
        self.assertEqual(rows[0].capacity, 50)

    def test_classifies_automatic_selection_results(self) -> None:
        self.assertEqual(classify_selection_text("\u9009\u8bfe\u6210\u529f"), "SELECTION_SUCCESS")
        self.assertEqual(classify_selection_text("\u8be5\u8bfe\u7a0b\u4eba\u6570\u5df2\u6ee1"), "SELECTION_FAILED")
        self.assertEqual(classify_selection_text("\u8bf7\u8f93\u5165\u9a8c\u8bc1\u7801"), "VERIFICATION_REQUIRED")
