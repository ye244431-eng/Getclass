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

from hnfnu_monitor.config import CourseTarget, EAMS_HOME_URL, MonitorConfig, NotificationConfig, SCHOOL_HOST
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import (
    EamsHttpSession,
    LoginRequiredError,
    PUBLIC_CLOCK_URL,
    SelectionAction,
    SelectionResult,
    _cookie_domain_matches,
    _parse_cookie_header,
    parse_cas_qr_status_response,
    parse_login_page,
)
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.notifications import NotificationEvent, Notifier
from hnfnu_monitor.storage import StatusStore
from hnfnu_monitor.web import CONTROLLER_KEY, WebMonitorController, create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=42"
DEFAULT_PAGE_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!defaultPage.action?electionProfile.id=42"
COUNT_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!queryStdCount.action?projectId=1&semesterId=9"
LOGIN_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/loginExt.action"
CAPTCHA_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/captcha/image.action"

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class AuditDefectRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_readonly_monitor_emits_course_available_and_sound_without_submitting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StatusStore(Path(tmp) / "status.sqlite3")
            emitted: list[NotificationEvent] = []
            sound_calls: list[str] = []

            class DummySession:
                def __init__(self) -> None:
                    self.selected: list[str] = []
                    self.focused: list[str] = []

                async def read_course_rows(self) -> list[CourseRow]:
                    return [CourseRow("A.1", "A", "Target", 10, 40)]

                async def select_course(self, serial: str) -> SelectionResult:
                    self.selected.append(serial)
                    return SelectionResult("SELECTION_SUCCESS", "ok")

                async def verify_course_selected(self, _: str) -> bool:
                    return False

                async def focus_course(self, serial: str) -> None:
                    self.focused.append(serial)

            notifier = Notifier(NotificationConfig(desktop=False, webhook=False, sound=True))
            orig_emit = notifier.emit

            async def spy_emit(event: NotificationEvent) -> None:
                emitted.append(event)
                await orig_emit(event)

            notifier.emit = spy_emit  # type: ignore[method-assign]
            cfg = MonitorConfig(
                1,
                (CourseTarget("A.1", auto_click=True),),
                notifications=NotificationConfig(desktop=False, webhook=False, sound=True),
            )
            session = DummySession()
            monitor = CourseMonitor(cfg, session, store, notifier=notifier)  # type: ignore[arg-type]
            monitor.pause_automatic_submissions()
            try:
                with patch.object(Notifier, "_sound", side_effect=lambda: sound_calls.append("beep")):
                    await monitor.check_once(trigger_actions=False)
                    await notifier._queue.join()
                self.assertEqual(session.selected, [])
                self.assertEqual(session.focused, [])
                self.assertEqual([e.event for e in emitted], ["course_available"])
                self.assertEqual(sound_calls, ["beep"])
            finally:
                await monitor.close()
                await notifier.close()
                store.close()

    async def test_wechat_qr_long_poll_timeout_stays_waiting_and_cas_json_parser_handles_spaces(self) -> None:
        # CAS JSON with spaces and non-matching 200 status codes.
        self.assertEqual(
            parse_cas_qr_status_response('{"status": 2, "url": "https://jwgl.hnfnu.edu.cn:9080/eams/home.action"}'),
            ("confirmed", "https://jwgl.hnfnu.edu.cn:9080/eams/home.action"),
        )
        self.assertEqual(parse_cas_qr_status_response('{"status": 1}'), ("scanned", ""))
        self.assertEqual(parse_cas_qr_status_response('{"status": 3}'), ("expired", ""))
        self.assertEqual(parse_cas_qr_status_response('{"code":200,"status":0}'), ("waiting", ""))
        self.assertEqual(parse_cas_qr_status_response('{"status":200}'), ("waiting", ""))

        # WeChat long-poll ReadTimeout returns waiting instead of failing.
        sfrz_login = "https://sfrz.hnfnu.edu.cn/authserver/login?service=eams"
        wx_oauth = "https://open.weixin.qq.com/connect/qrconnect?appid=wx1&redirect_uri=https%3A%2F%2Fsfrz.hnfnu.edu.cn%2Fcb&state=S1"

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "home.action" in url:
                return httpx.Response(302, request=request, headers={"Location": sfrz_login})
            if url == sfrz_login:
                return httpx.Response(200, request=request, text=f'<a href="{wx_oauth}">微信登录</a>')
            if url.startswith("https://open.weixin.qq.com/connect/qrconnect"):
                return httpx.Response(200, request=request, text='<img src="/connect/qrcode/UUID99">')
            if url == "https://open.weixin.qq.com/connect/qrcode/UUID99":
                return httpx.Response(200, request=request, content=TINY_PNG, headers={"Content-Type": "image/png"})
            if url.startswith("https://lp.open.weixin.qq.com/connect/l/qrconnect"):
                raise httpx.ReadTimeout("long poll timeout", request=request)
            return httpx.Response(404, request=request)

        session = EamsHttpSession(MonitorConfig(1, ()), Path("profile"))
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        try:
            started = await session.start_qr_login("wechat")
            self.assertEqual(started["status"], "waiting")
            polled = await session.poll_qr_login()
            self.assertEqual(polled["status"], "waiting")
            self.assertIsNotNone(session._qr_session)
        finally:
            await session.close()

    async def test_direct_login_without_init_returns_captcha_payload_and_rejects_502_or_js_redirect(self) -> None:
        # HTTP 502 or JS-redirect page must NOT be misclassified as authenticated.
        err_page = parse_login_page("<html><body>502 Bad Gateway</body></html>", EAMS_HOME_URL, status_code=502)
        self.assertFalse(err_page.authenticated)
        js_redir = parse_login_page(
            "<html><script>window.location.href='https://authserver.hnfnu.edu.cn/authserver/login';</script></html>",
            EAMS_HOME_URL,
            status_code=200,
        )
        self.assertFalse(js_redir.authenticated)

        login_html = """
        <form action="/eams/loginExt.action" method="post">
          <input type="text" name="username">
          <input type="password" name="password">
          <input type="text" name="captcha_response">
          <img id="captcha_img" src="/eams/captcha/image.action">
        </form>
        """

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "captcha/image.action" in url:
                return httpx.Response(200, request=request, content=TINY_PNG, headers={"Content-Type": "image/png"})
            if "home.action" in url:
                return httpx.Response(302, request=request, headers={"Location": LOGIN_URL})
            if "loginExt.action" in url:
                return httpx.Response(200, request=request, text=login_html)
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "courses.json"
            cfg_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(cfg_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                # Submit directly without calling /api/auth/login/init first.
                resp = await client.post(
                    "/api/auth/login/submit",
                    json={"username": "20260001", "password": "pw", "captcha": ""},
                )
                self.assertEqual(resp.status, 400)
                body = await resp.json()
                self.assertIn("验证码", body["error"])
                self.assertTrue(body["login"]["captcha_required"])
                self.assertTrue(body["login"]["captcha_data_url"].startswith("data:image/png;base64,"))
            finally:
                await client.close()

    async def test_capture_course_page_preserves_direct_and_qr_sessions(self) -> None:
        class DirectSession:
            def __init__(self, source: str) -> None:
                self.ready = True
                self._cookies_loaded = True
                self._cookie_source = source
                self.sync_calls = 0

            def reset_backoff(self) -> None:
                return None

            async def sync_edge_cookies(self) -> int:
                self.sync_calls += 1
                return 0

            async def capture_course_page(self) -> list[CourseRow]:
                return [CourseRow("CS1.01", "CS1", "Course", 1, 40)]

            def request_metrics(self) -> dict[str, object]:
                return {}

            async def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "courses.json"
            cfg_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            for source in ("direct_login", "qr_wechat", "qr_app", "electron_embedded", "pasted"):
                controller = WebMonitorController(cfg_path, root / "profile", root / f"{source}.sqlite3")
                fake = DirectSession(source)
                controller._browser = fake  # type: ignore[assignment]
                try:
                    await controller.capture_course_page()
                    self.assertEqual(fake.sync_calls, 0, msg=f"Should not overwrite {source} via Edge sync")
                finally:
                    await controller.close()

    async def test_cookie_header_parser_structured_cookies_and_domain_matching(self) -> None:
        # Prefix + duplicate JSESSIONID (first-seen wins) + reserved attrs ignored.
        parsed = _parse_cookie_header("Cookie: JSESSIONID=eams_first; Path=/eams; JSESSIONID=root_second; route=node1")
        self.assertEqual(parsed, [("JSESSIONID", "eams_first"), ("route", "node1")])

        # Domain matching rejects suffix spoofing.
        self.assertTrue(_cookie_domain_matches("jwgl.hnfnu.edu.cn", SCHOOL_HOST))
        self.assertTrue(_cookie_domain_matches(".jwgl.hnfnu.edu.cn", SCHOOL_HOST))
        self.assertFalse(_cookie_domain_matches("eviljwgl.hnfnu.edu.cn", SCHOOL_HOST))

        # Structured cookies preserve both .hnfnu.edu.cn and per-path JSESSIONIDs.
        session = EamsHttpSession(MonitorConfig(1, ()), Path("profile"))
        try:
            count = await session.set_cookies(
                [
                    {"name": "JSESSIONID", "value": "eams_val", "domain": SCHOOL_HOST, "path": "/eams"},
                    {"name": "JSESSIONID", "value": "root_val", "domain": SCHOOL_HOST, "path": "/"},
                    {"name": "CASTGC", "value": "sso_tok", "domain": ".hnfnu.edu.cn", "path": "/"},
                ],
                source="electron_embedded",
            )
            self.assertEqual(count, 3)
            jar_entries = {(c.name, c.value, c.domain, c.path) for c in session._client.cookies.jar}  # type: ignore[union-attr]
            self.assertIn(("JSESSIONID", "eams_val", SCHOOL_HOST, "/eams"), jar_entries)
            self.assertIn(("JSESSIONID", "root_val", SCHOOL_HOST, "/"), jar_entries)
            self.assertIn(("CASTGC", "sso_tok", ".hnfnu.edu.cn", "/"), jar_entries)
        finally:
            await session.close()

    async def test_focus_course_opens_default_page_instead_of_data_action(self) -> None:
        session = EamsHttpSession(MonitorConfig(1, (), course_list_url=DATA_URL), Path("profile"))
        launched: list[list[str]] = []
        try:
            with (
                patch("hnfnu_monitor.http_client._edge_executable", return_value="msedge.exe"),
                patch("hnfnu_monitor.http_client.subprocess.Popen", side_effect=lambda cmd: launched.append(cmd)),
                patch("hnfnu_monitor.http_client.EDGE_DEBUG_PORT", 1),
            ):
                await session.focus_course("A.1")
            self.assertEqual(len(launched), 1)
            self.assertEqual(launched[0][-1], DEFAULT_PAGE_URL)
        finally:
            await session.close()

    async def test_dns_rebinding_host_guard_sec_fetch_site_and_post_qr_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "courses.json"
            cfg_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(cfg_path, root / "profile", root / "status.sqlite3")
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                # DNS rebinding attempt against local unauthenticated server must be rejected with 403.
                rebind_get = await client.get("/api/state", headers={"Host": "evil.example:8765"})
                self.assertEqual(rebind_get.status, 403)
                rebind_post = await client.post(
                    "/api/monitor/stop",
                    headers={"Host": "evil.example:8765", "Origin": "http://evil.example:8765"},
                )
                self.assertEqual(rebind_post.status, 403)

                # Cross-site browser API fetch (Sec-Fetch-Site: cross-site) must be rejected even on GET.
                cross_site = await client.get("/api/auth/qr/status", headers={"Sec-Fetch-Site": "cross-site"})
                self.assertEqual(cross_site.status, 403)

                # POST /api/auth/qr/status works on same-origin loopback.
                post_qr = await client.post("/api/auth/qr/status")
                self.assertEqual(post_qr.status, 200)
                self.assertEqual((await post_qr.json())["qr"]["status"], "idle")
            finally:
                await client.close()

    async def test_retry_selection_returns_unverified_not_limit_reached_and_recovers_after_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StatusStore(Path(tmp) / "status.sqlite3")

            class UnverifiedSession:
                def __init__(self) -> None:
                    self.verify_result: bool | None = None
                    self.submits = 0

                async def read_course_rows(self) -> list[CourseRow]:
                    return [CourseRow("A.1", "A", "Target", 0, 40)]

                async def select_course(self, _: str) -> SelectionResult:
                    self.submits += 1
                    return SelectionResult("SELECTION_SUCCESS", "ok")

                async def verify_course_selected(self, _: str) -> bool | None:
                    return self.verify_result

                async def focus_course(self, _: str) -> None:
                    return None

            session = UnverifiedSession()
            cfg = MonitorConfig(
                1,
                (CourseTarget("A.1", auto_click=True), CourseTarget("B.1", auto_click=False)),
                notifications=NotificationConfig(False, False),
                verification_delays=(0,),
            )
            monitor = CourseMonitor(cfg, session, store)  # type: ignore[arg-type]
            try:
                await monitor.check_once()
                attempt = store.begin_selection_attempt("A.1")
                store.update_selection_attempt(attempt.id, "SELECTION_UNVERIFIED", "pending")
                # When verification stays unresolved (None), retry must return SELECTION_UNVERIFIED, not SELECTION_LIMIT_REACHED.
                res = await monitor.retry_selection("A.1")
                self.assertEqual(res.status, "SELECTION_UNVERIFIED")
                self.assertEqual(session.submits, 0)

                # Retrying a non-auto_click target fails cleanly before reserving an attempt.
                with self.assertRaises(ValueError):
                    await monitor.retry_selection("B.1")

                # Clearing stale unavailable status allows retry to proceed cleanly.
                monitor._last_unavailable_status = "LOGIN_REQUIRED"
                monitor.clear_unavailable_status()
                session.verify_result = False
                store.update_selection_attempt(attempt.id, "SELECTION_FAILED", "not selected")
                session.verify_result = True
                res2 = await monitor.retry_selection("A.1")
                self.assertEqual(res2.status, "SELECTION_SUCCESS")
                self.assertEqual(session.submits, 1)
            finally:
                await monitor.close()
                store.close()

    async def test_background_reconcile_skips_count_on_error_and_storage_recovers_inflight_and_preserves_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "status.sqlite3"
            store = StatusStore(db)
            inflight = store.begin_selection_attempt("A.1")
            store.update_selection_attempt(inflight.id, "SELECTION_SUBMITTING", "crash mid-flight")
            recovered = store.recover_inflight_attempts()
            self.assertEqual(recovered, 1)
            self.assertEqual(store.latest_selection_attempt("A.1").status, "SELECTION_UNVERIFIED")  # type: ignore[union-attr]

            # cleanup_history(1) must NOT delete old SELECTION_SUCCESS records.
            ok_attempt = store.begin_selection_attempt("B.1")
            store.update_selection_attempt(ok_attempt.id, "SELECTION_SUCCESS", "done")
            old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
            store._connection.execute("UPDATE selection_attempts SET updated_at = ? WHERE id = ?", (old_ts, ok_attempt.id))
            store._connection.commit()
            store.cleanup_history(1)
            self.assertEqual(store.successful_selection_count(), 1)

            # Background reconciliation should not burn attempts while verify raises LoginRequiredError.
            class OfflineThenReady:
                def __init__(self) -> None:
                    self.calls = 0

                async def verify_course_selected(self, _: str) -> bool:
                    self.calls += 1
                    if self.calls <= 3:
                        raise LoginRequiredError("offline")
                    return True

            cfg = MonitorConfig(
                1,
                (CourseTarget("A.1", auto_click=True),),
                notifications=NotificationConfig(False, False),
                reconcile_interval_seconds=0.05,
                unverified_reconcile_delay_seconds=0.05,
                unverified_max_reconcile_attempts=2,
            )
            store._connection.execute("UPDATE selection_attempts SET attempted_at = ? WHERE id = ?", (old_ts, inflight.id))
            store._connection.commit()
            offline_session = OfflineThenReady()
            monitor = CourseMonitor(cfg, offline_session, store)  # type: ignore[arg-type]
            try:
                monitor.start_background_tasks()
                await asyncio.sleep(0.32)
                self.assertGreaterEqual(offline_session.calls, 4)
                self.assertEqual(store.latest_selection_attempt("A.1").status, "SELECTION_SUCCESS")  # type: ignore[union-attr]
            finally:
                await monitor.close()
                store.close()

    async def test_select_course_get_uses_params_and_public_clock_does_not_spend_eams_budget(self) -> None:
        recorded: list[tuple[str, str, bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            recorded.append((request.method, str(request.url), request.content))
            if str(request.url) == PUBLIC_CLOCK_URL:
                return httpx.Response(200, request=request, headers={"Date": formatdate(time.time() + 10.0, usegmt=True)})
            if "batchOperator" in str(request.url):
                return httpx.Response(200, request=request, json={"success": True, "message": "ok"})
            return httpx.Response(200, request=request, headers={"Date": formatdate(time.time(), usegmt=True)})

        session = EamsHttpSession(MonitorConfig(1, (), course_list_url=DATA_URL), Path("profile"))
        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        session._cookies_loaded = True
        session._actions["A.1"] = SelectionAction(
            "GET",
            "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!batchOperator.action?profileId=42",
            data=(("lesson0", "99"),),
            lesson_id="99",
        )
        session._actions_at = time.monotonic()
        try:
            # Public reference calibration must NOT consume EAMS scheduler total_requests.
            ref = await session.calibrate_server_clock(PUBLIC_CLOCK_URL, samples=2, spacing_ms=100)
            self.assertEqual(ref["source_kind"], "reference")
            self.assertEqual(session._scheduler.total_sent, 0)

            # Subsequent passive EAMS Date sample overrides public reference offset.
            await session._request("GET", DATA_URL)
            self.assertAlmostEqual(session.server_offset_seconds, 0.0, delta=1.5)

            # GET selection action puts data in query string, not body.
            res = await session.select_course("A.1")
            self.assertEqual(res.status, "SELECTION_SUCCESS")
            sel_req = [r for r in recorded if "batchOperator" in r[1]][0]
            self.assertEqual(sel_req[0], "GET")
            self.assertIn("lesson0=99", sel_req[1])
            self.assertEqual(sel_req[2], b"")
        finally:
            await session.close()

    def test_frontend_electron_and_packaging_audit_fixes(self) -> None:
        wb_js = (PROJECT_ROOT / "hnfnu_monitor" / "static" / "workbench.js").read_text(encoding="utf-8")
        self.assertIn("catalog, history, ...snapshot", wb_js)
        self.assertIn("'/api/auth/qr/status', { method: 'POST'", wb_js)

        ps1 = (PROJECT_ROOT / "packaging" / "build_installer.ps1").read_text(encoding="utf-8")
        self.assertNotIn(r"D:\PYCfile\GetClasses", ps1)
        self.assertIn("/DInstallSubDir=hnfnu-monitor-electron", ps1)
        self.assertIn("9C2F1E4B-5A78-4D22-B390-3E8F64A1D729", ps1)
        self.assertIn("--version $AppVersion", ps1)

        pkg_mjs = (PROJECT_ROOT / "electron" / "package-electron.mjs").read_text(encoding="utf-8")
        self.assertIn("const appVersion = args.version || pkg.version", pkg_mjs)

        wf = (PROJECT_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn('--version "${{ steps.meta.outputs.version }}"', wf)
        self.assertIn('gh release download "$TAG" -R "$REPO" -p "SHA256SUMS.txt"', wf)


if __name__ == "__main__":
    unittest.main()
