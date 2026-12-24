from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import httpx
from aiohttp.test_utils import TestClient, TestServer

from hnfnu_monitor.config import (
    CourseTarget,
    MonitorConfig,
    NotificationConfig,
    config_to_dict,
    parse_config,
)
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import (
    EamsHttpSession,
    LoginRequiredError,
    SelectionResult,
    classify_failure_reason,
    parse_course_page,
    parse_election_endpoints,
    parse_election_profiles,
)
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import CONTROLLER_KEY, WebMonitorController, create_app

DATA_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=1872"
COUNT_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!queryStdCount.action?projectId=1&semesterId=349"
DEFAULT_PAGE_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!defaultPage.action?electionProfile.id=1872"

REPLAY_INDEX_HTML = """
<html><body>
<table>
  <tr>
    <td>2026-2027 第一学期通识选修课</td>
    <td><a href="/eams/stdElectCourse!defaultPage.action?electionProfile.id=1872">进入选课</a></td>
  </tr>
</table>
</body></html>
"""

REPLAY_DEFAULT_PAGE_HTML = """
<html><body>
<form id="electForm">
  <input type="hidden" name="csrfToken" value="tok-hnfnu-99" />
</form>
<script>
  var takedLessonsStr = [
    {id: 233900, no: "EXIST.01", name: "已选冲突课"}
  ];
  var dataUrl = "/eams/stdElectCourse!data.action?profileId=1872";
  var countUrl = "/eams/stdElectCourse!queryStdCount.action?projectId=1&semesterId=349";
</script>
</body></html>
"""

REPLAY_DATA_JS = """
var lessonJSONs = [
  {
    id: 233854,
    no: 'TSWL2305.01',
    name: '中华诗词之美',
    code: 'TSWL2305',
    credits: 2.0,
    selectedCount: 40,
    limitCount: 40,
    arrangeInfo: [
      {weekDay: 2, startUnit: 3, endUnit: 4, weekState: "01111000000000000000"}
    ],
    schLessonGroups: [
      {id: 77, name: "实验A组"}
    ]
  },
  {
    id: 233900,
    no: 'EXIST.01',
    name: '已选冲突课',
    code: 'EXIST',
    credits: 2.0,
    arrangeInfo: [
      {weekDay: 1, startUnit: 1, endUnit: 2, weekState: "01111000000000000000"}
    ],
    schLessonGroups: []
  },
  {
    id: 233901,
    no: 'CONFLICT.01',
    name: '时间冲突课',
    code: 'CONFLICT',
    credits: 2.0,
    arrangeInfo: [
      {weekDay: 1, startUnit: 2, endUnit: 3, weekState: "01111000000000000000"}
    ],
    schLessonGroups: []
  }
];
"""


class EamsReplayAndOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_hot_polling_caches_catalog_and_only_fetches_live_counts(self) -> None:
        requests: list[str] = []
        poll_round = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            requests.append(url)
            if "data.action" in url:
                return httpx.Response(200, request=request, text=REPLAY_DATA_JS)
            if "queryStdCount.action" in url:
                poll_round["n"] += 1
                sc = 40 if poll_round["n"] == 1 else 39
                body = f"window.lessonId2Counts = {{'233854':{{sc:{sc},lc:40}}, '233900':{{sc:20,lc:40}}, '233901':{{sc:10,lc:40}}}};"
                return httpx.Response(200, request=request, text=body)
            return httpx.Response(404, request=request)

        config = MonitorConfig(
            1,
            (CourseTarget("TSWL2305.01", auto_click=True),),
            course_list_url=DATA_URL,
            course_count_url=COUNT_URL,
            monitor_request_interval_seconds=0.05,
            catalog_ttl_seconds=300.0,
            notifications=NotificationConfig(False, False),
        )
        session = EamsHttpSession(config, Path("profile"))
        session._cookies_loaded = True
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            # First poll fetches data.action + queryStdCount.action
            rows1 = await session.read_course_rows()
            target1 = next(r for r in rows1 if r.course_serial == "TSWL2305.01")
            self.assertEqual((target1.selected, target1.capacity), (40, 40))
            self.assertEqual(len(requests), 2)

            # Second poll MUST only hit queryStdCount.action and override stale inline 40/40 with live 39/40
            rows2 = await session.read_course_rows()
            target2 = next(r for r in rows2 if r.course_serial == "TSWL2305.01")
            self.assertEqual((target2.selected, target2.capacity), (39, 40))
            self.assertTrue(target2.available)
            self.assertEqual(len(requests), 3)
            self.assertIn("queryStdCount.action", requests[-1])
            self.assertEqual(sum("data.action" in u for u in requests), 1)

            # Forced catalog refresh fetches data.action again
            await session.read_course_rows(force_catalog_refresh=True)
            self.assertEqual(sum("data.action" in u for u in requests), 2)
        finally:
            await session.close()

    async def test_warmup_sets_referer_csrf_token_and_lesson_group_on_submit(self) -> None:
        captured_post: dict[str, object] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "defaultPage.action" in url:
                return httpx.Response(200, request=request, text=REPLAY_DEFAULT_PAGE_HTML)
            if "data.action" in url:
                return httpx.Response(200, request=request, text=REPLAY_DATA_JS)
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="window.lessonId2Counts={'233854':{sc:10,lc:40}};")
            if "batchOperator.action" in url:
                captured_post["referer"] = request.headers.get("referer")
                captured_post["body"] = request.content.decode("utf-8")
                return httpx.Response(200, request=request, text="<div>选课成功</div>")
            return httpx.Response(404, request=request)

        config = MonitorConfig(
            1,
            (CourseTarget("TSWL2305.01", auto_click=True),),
            course_list_url=DATA_URL,
            course_count_url=COUNT_URL,
            monitor_request_interval_seconds=0.05,
            notifications=NotificationConfig(False, False),
        )
        session = EamsHttpSession(config, Path("profile"))
        session._cookies_loaded = True
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            self.assertTrue(await session.warm_selection_context())
            self.assertEqual(session.known_selected_serials, {"EXIST.01"})
            await session.read_course_rows()
            result = await session.select_course("TSWL2305.01")
            self.assertEqual(result.status, "SELECTION_SUCCESS")
            self.assertEqual(captured_post["referer"], DEFAULT_PAGE_URL)
            body = str(captured_post["body"])
            self.assertIn("csrfToken=tok-hnfnu-99", body)
            self.assertIn("schLessonGroup_233854=77", body)
            self.assertIn("operator0=233854%3Atrue%3A0", body)
        finally:
            await session.close()

    async def test_arrange_info_parses_and_blocks_time_conflict(self) -> None:
        counts = "window.lessonId2Counts={'233854':{sc:10,lc:40},'233900':{sc:20,lc:40},'233901':{sc:10,lc:40}};"
        rows, _ = parse_course_page(REPLAY_DATA_JS, DATA_URL, count_content=counts)
        conflict_row = next(r for r in rows if r.course_serial == "CONFLICT.01")
        self.assertEqual(conflict_row.time_slots, ((1, 1, 2, 3), (2, 1, 2, 3), (3, 1, 2, 3), (4, 1, 2, 3)))

        class ConflictSession:
            known_selected_serials = {"EXIST.01"}

            def __init__(self) -> None:
                self.submitted: list[str] = []

            async def read_course_rows(self) -> list[CourseRow]:
                return rows

            async def select_course(self, serial: str) -> SelectionResult:
                self.submitted.append(serial)
                return SelectionResult("SELECTION_SUCCESS", "ok")

            async def verify_course_selected(self, serial: str) -> bool:
                return True

            async def focus_course(self, serial: str) -> None:
                return None

        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "conflict.sqlite3")
            session = ConflictSession()
            config = MonitorConfig(
                1,
                (CourseTarget("CONFLICT.01", auto_click=True), CourseTarget("TSWL2305.01", auto_click=True)),
                conflict_check_enabled=True,
                notifications=NotificationConfig(False, False),
            )
            monitor = CourseMonitor(config, session, store, verification_delays=(0,))
            await monitor.check_once(trigger_actions=False)
            blocked = await monitor.select_and_verify("CONFLICT.01")
            self.assertEqual(blocked.status, "TIME_CONFLICT_LOCAL")
            self.assertEqual(session.submitted, [])
            ok = await monitor.select_and_verify("TSWL2305.01")
            self.assertEqual(ok.status, "SELECTION_SUCCESS")
            self.assertEqual(session.submitted, ["TSWL2305.01"])
            await monitor.close()
            store.close()

    async def test_definitive_rejection_skips_verification_loop_and_direct_submit_retries_not_open(self) -> None:
        class DirectSession:
            def __init__(self) -> None:
                self.submits: list[str] = []
                self.verifies: list[str] = []
                self.outcomes = [
                    SelectionResult("SELECTION_FAILED", "人数已满", failure_code="SEAT_FULL"),
                    SelectionResult("SELECTION_FAILED", "不在选课时间内", failure_code="NOT_OPEN_YET"),
                    SelectionResult("SELECTION_SUCCESS", "选课成功"),
                ]

            async def read_course_rows(self) -> list[CourseRow]:
                return [
                    CourseRow("A.1", "A", "Full", 40, 40),
                    CourseRow("B.1", "B", "SoonOpen", 40, 40),
                ]

            async def select_course(self, serial: str) -> SelectionResult:
                self.submits.append(serial)
                return self.outcomes.pop(0)

            async def verify_course_selected(self, serial: str) -> bool:
                self.verifies.append(serial)
                return serial == "B.1"

            async def focus_course(self, serial: str) -> None:
                return None

        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "direct.sqlite3")
            session = DirectSession()
            config = MonitorConfig(
                1,
                (CourseTarget("A.1", priority=1, auto_click=True), CourseTarget("B.1", priority=2, auto_click=True)),
                submission_max_attempts=3,
                submission_retry_backoff_seconds=(0.0, 0.0),
                scheduled_direct_submit=True,
                notifications=NotificationConfig(False, False),
            )
            monitor = CourseMonitor(config, session, store, verification_delays=(0,))
            monitor.arm_camping()
            results = await monitor.trigger_direct_submissions()
            self.assertEqual([r.status for r in results], ["SELECTION_FAILED", "SELECTION_SUCCESS"])
            self.assertEqual(session.submits, ["A.1", "B.1", "B.1"])
            # A.1 failed with definitive SEAT_FULL -> skipped verification completely!
            self.assertEqual(session.verifies, ["B.1"])
            await monitor.close()
            store.close()

    def test_extended_failure_classification_and_config_roundtrip(self) -> None:
        self.assertEqual(classify_failure_reason("当前不在选课时间内"), "NOT_OPEN_YET")
        self.assertEqual(classify_failure_reason("操作过快，请稍后再试"), "RATE_LIMITED")
        self.assertEqual(classify_failure_reason("您尚未完成评教，未评教不可选课"), "NOT_ELIGIBLE")
        self.assertEqual(classify_failure_reason("您已选此课，不能重复选课"), "ALREADY_ELECTED")

        cfg = parse_config(
            {
                "poll_interval_seconds": 2,
                "catalog_ttl_seconds": 180,
                "poll_timeout_seconds": 2.5,
                "submit_timeout_seconds": 6.0,
                "session_keepalive_interval_seconds": 120,
                "scheduled_direct_submit": True,
                "camping_poll_interval_seconds": 0.3,
                "courses": [{"course_serial": "A.1", "auto_click": True}],
            }
        )
        self.assertEqual(parse_config(config_to_dict(cfg)), cfg)
        self.assertEqual(cfg.camping_poll_interval_seconds, 0.3)
        self.assertTrue(cfg.scheduled_direct_submit)

        with self.assertRaises(ValueError):
            parse_config({"camping_poll_interval_seconds": 0.05})
        with self.assertRaises(ValueError):
            parse_config({"poll_timeout_seconds": 0.1})

    async def test_camping_poll_interval_only_applies_while_camping(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StatusStore(Path(temporary) / "camp.sqlite3")
            config = MonitorConfig(
                5,
                (CourseTarget("A.1", auto_click=True),),
                camping_poll_interval_seconds=0.35,
                notifications=NotificationConfig(False, False),
            )
            session = EamsHttpSession(config, Path(temporary) / "profile")
            monitor = CourseMonitor(config, session, store)
            try:
                self.assertEqual(monitor.effective_poll_interval_seconds, 5.0)
                monitor.arm_camping()
                self.assertEqual(monitor.effective_poll_interval_seconds, 0.35)
                monitor.pause_automatic_submissions()
                self.assertEqual(monitor.effective_poll_interval_seconds, 5.0)
            finally:
                await monitor.close()
                await session.close()
                store.close()

    async def test_discover_election_urls_and_api_route(self) -> None:
        profiles = parse_election_profiles(REPLAY_INDEX_HTML, "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse.action")
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0]["profile_id"], "1872")
        endpoints = parse_election_endpoints(REPLAY_DEFAULT_PAGE_HTML, DEFAULT_PAGE_URL)
        self.assertEqual(endpoints["course_list_url"], DATA_URL)
        self.assertEqual(endpoints["course_count_url"], COUNT_URL)

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.endswith("stdElectCourse.action"):
                return httpx.Response(200, request=request, text=REPLAY_INDEX_HTML)
            if "defaultPage.action" in url:
                return httpx.Response(200, request=request, text=REPLAY_DEFAULT_PAGE_HTML)
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cfg_path = root / "courses.json"
            cfg_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(cfg_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session.close()
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            session._cookies_loaded = True
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                resp = await client.post("/api/http/discover", json={})
                self.assertEqual(resp.status, 200)
                body = await resp.json()
                self.assertEqual(body["discovered"]["course_list_url"], DATA_URL)
                self.assertEqual(body["discovered"]["course_count_url"], COUNT_URL)
            finally:
                await client.close()

    async def test_scheduled_wait_runs_keepalive_and_alerts_on_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cfg_path = root / "courses.json"
            cfg_path.write_text(
                '{"notifications":{"desktop":false},"session_keepalive_interval_seconds":0.05,"scheduled_preflight_seconds":30,"courses":[{"course_serial":"A.1","auto_click":true}]}',
                encoding="utf-8",
            )
            controller = WebMonitorController(cfg_path, root / "profile", root / "status.sqlite3")
            session = await controller._ensure_session()
            keepalive_calls = 0

            async def fake_keepalive() -> bool:
                nonlocal keepalive_calls
                keepalive_calls += 1
                raise LoginRequiredError("expired during wait")

            session._cookies_loaded = True
            session._config = parse_config({**config_to_dict(controller._config), "course_list_url": DATA_URL})
            session.keepalive = fake_keepalive  # type: ignore[method-assign]
            when = datetime.now(timezone.utc) + timedelta(seconds=120)
            task = asyncio.create_task(controller._scheduled_start(when))
            try:
                await asyncio.sleep(0.12)
                self.assertGreaterEqual(keepalive_calls, 1)
                self.assertIn("会话保活失败", controller._last_action)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await controller.close()
