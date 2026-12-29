from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hnfnu_monitor.config import MonitorConfig
from hnfnu_monitor.eams import CourseRow
from hnfnu_monitor.http_client import EamsHttpSession
from hnfnu_monitor.web import CONTROLLER_KEY, create_app


class WorkbenchUiTests(unittest.IsolatedAsyncioTestCase):
    async def test_workbench_routes_and_system_metrics_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3", access_token="wb-tok")
            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            headers = {"X-HNFNU-Monitor-Token": "wb-tok"}
            try:
                page = await client.get("/")
                self.assertEqual(page.status, 200)
                html = await page.text()
                self.assertIn("/workbench.css", html)
                self.assertIn("/workbench.js", html)
                self.assertIn("部署实例监控", html)
                self.assertIn("核实后重试", html)
                self.assertNotIn("header-view-jump", html)
                self.assertIn("session-quick-bar", html)
                self.assertNotIn('data-login-tab="password"', html)
                self.assertNotIn("login-panel-password", html)
                self.assertIn('data-login-tab="wechat"', html)
                self.assertIn('data-login-tab="app"', html)
                self.assertIn('id="login-panel-qr" class="qr-login-panel"', html)
                self.assertIn('id="qr-user-card"', html)
                self.assertIn('<span id="qr-user-name" class="qr-user-val is-empty">-</span>', html)
                self.assertIn('<span id="qr-user-id" class="qr-user-val is-empty">-</span>', html)
                self.assertIn('<span id="qr-user-college" class="qr-user-val is-empty">-</span>', html)
                self.assertIn('<span id="qr-user-class" class="qr-user-val is-empty">-</span>', html)
                self.assertIn('<div id="qr-user-extra-row" class="qr-user-field">', html)
                self.assertIn('<span id="qr-user-extra" class="qr-user-val is-empty">-</span>', html)
                self.assertIn('id="refresh-profile-btn"', html)
                self.assertIn("no-store", page.headers.get("Cache-Control", ""))

                css = await client.get("/workbench.css")
                self.assertEqual(css.status, 200)
                css_text = await css.text()
                self.assertIn(".sidebar", css_text)
                self.assertIn(".qr-user-card", css_text)
                self.assertIn("no-store", css.headers.get("Cache-Control", ""))

                js = await client.get("/workbench.js")
                self.assertEqual(js.status, 200)
                js_text = await js.text()
                self.assertIn("/api/system/metrics", js_text)
                self.assertIn("/api/auth/profile/refresh", js_text)
                self.assertIn("renderUserProfile", js_text)
                self.assertIn("setField('qr-user-name', name, '未获取到', '-')", js_text)
                self.assertIn("setField('qr-user-college', college, '未获取到', '-')", js_text)
                self.assertIn("setField('qr-user-extra', extra, '未获取到', '-')", js_text)
                self.assertIn("AbortController", js_text)
                self.assertIn("已登录 · 待选课地址", js_text)
                self.assertIn("canSyncSession", js_text)
                self.assertNotIn("header-view-jump", js_text)
                self.assertIn("no-store", js.headers.get("Cache-Control", ""))

                denied = await client.get("/api/system/metrics")
                self.assertEqual(denied.status, 401)

                metrics_resp = await client.get("/api/system/metrics?window=15", headers=headers)
                self.assertEqual(metrics_resp.status, 200)
                payload = await metrics_resp.json()
                self.assertIn("host", payload)
                self.assertIn("cpu", payload)
                self.assertIn("memory", payload)
                self.assertIn("eams", payload)
                self.assertGreaterEqual(len(payload["series"]), 1)
                self.assertEqual(payload["window_minutes"], 15)

                metrics_1h = await client.get("/api/system/metrics?window=60", headers=headers)
                self.assertEqual(metrics_1h.status, 200)
                self.assertEqual((await metrics_1h.json())["window_minutes"], 60)
            finally:
                await client.close()

    async def test_capture_course_page_resyncs_when_ready_updates_catalog_and_times_out_cleanly(self) -> None:
        class FakeBrowser:
            def __init__(self) -> None:
                self.ready = True
                self._cookie_source = "edge"
                self.sync_calls = 0
                self.reset_calls = 0
                self.hang = False

            def reset_backoff(self) -> None:
                self.reset_calls += 1

            async def sync_edge_cookies(self) -> int:
                self.sync_calls += 1
                self.ready = True
                return 2

            async def capture_course_page(self) -> list[CourseRow]:
                if self.hang:
                    await asyncio.sleep(30)
                return [CourseRow("CS101.01", "CS101", "计算机导论", 10, 40)]

            def request_metrics(self) -> dict[str, object]:
                return {}

            async def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3", access_token="wb-tok")
            controller = app[CONTROLLER_KEY]
            fake = FakeBrowser()
            controller._browser = fake  # type: ignore[assignment]
            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            headers = {"X-HNFNU-Monitor-Token": "wb-tok"}
            try:
                resp = await client.post("/api/course-page/capture", headers=headers)
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertEqual(fake.sync_calls, 1)
                self.assertEqual(fake.reset_calls, 1)
                self.assertEqual(len(data["state"]["catalog"]), 1)
                self.assertEqual(data["state"]["catalog"][0]["course_serial"], "CS101.01")

                # When Edge/EAMS stalls, endpoint must return a clear timeout error rather than hanging.
                fake.hang = True
                real_wait_for = asyncio.wait_for

                async def fast_wait_for(coro, timeout=None):
                    return await real_wait_for(coro, timeout=0.05)

                with patch("hnfnu_monitor.web.asyncio.wait_for", side_effect=fast_wait_for):
                    timeout_resp = await client.post("/api/course-page/capture", headers=headers)
                self.assertEqual(timeout_resp.status, 400)
                err = await timeout_resp.json()
                self.assertIn("超时", err["error"])
            finally:
                await client.close()

    async def test_edge_debugger_websocket_timeout_and_direct_http_client(self) -> None:
        # Mock Edge DevTools server whose WebSocket accepts connection but never replies to Storage.getCookies.
        ws_app = web.Application()

        async def version_handler(request: web.Request) -> web.Response:
            return web.json_response({"webSocketDebuggerUrl": f"ws://127.0.0.1:{request.url.port}/devtools/browser"})

        async def ws_handler(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for _ in ws:
                await asyncio.sleep(5)
            return ws

        ws_app.router.add_get("/json/version", version_handler)
        ws_app.router.add_get("/devtools/browser", ws_handler)
        server = TestServer(ws_app)
        await server.start_server()
        session = EamsHttpSession(MonitorConfig(1, ()), Path("profile"))
        try:
            await session.start()
            self.assertFalse(session._client._trust_env)  # type: ignore[union-attr]
            with patch("hnfnu_monitor.http_client.EDGE_DEBUG_PORT", server.port):
                with self.assertRaises((TimeoutError, asyncio.TimeoutError)):
                    await session._cookies_from_edge_debugger(timeout_seconds=0.5)
        finally:
            await session.close()
            await server.close()


if __name__ == "__main__":
    unittest.main()
