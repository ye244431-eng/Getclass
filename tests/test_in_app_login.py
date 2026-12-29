from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

import httpx
from aiohttp.test_utils import TestClient, TestServer

from hnfnu_monitor.config import EAMS_HOME_URL, is_qr_provider_url, is_school_auth_url
from hnfnu_monitor.http_client import (
    _lyuap_rsa_encrypt,
    parse_cas_qr_status_response,
    parse_login_page,
    parse_lyuap_scan_response,
    parse_qr_entry,
    parse_student_profile,
    parse_wechat_poll_response,
    parse_wecom_poll_response,
)
from hnfnu_monitor.web import CONTROLLER_KEY, WebMonitorController, create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOGIN_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/loginExt.action"
CAPTCHA_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/captcha/image.action"
INDEX_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse.action"
DEFAULT_PAGE_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!defaultPage.action?electionProfile.id=42"
DATA_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!data.action?profileId=42"
COUNT_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdElectCourse!queryStdCount.action?projectId=1&semesterId=9"

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class InAppLoginAndEmbeddedModeTests(unittest.IsolatedAsyncioTestCase):
    def test_school_auth_url_allowlist(self) -> None:
        self.assertTrue(is_school_auth_url(EAMS_HOME_URL))
        self.assertTrue(is_school_auth_url("https://authserver.hnfnu.edu.cn/authserver/login"))
        self.assertTrue(is_school_auth_url("https://sfrz.hnfnu.edu.cn/authserver/login"))
        self.assertFalse(is_school_auth_url("https://evil.example.com/login"))
        self.assertFalse(is_school_auth_url("http://authserver.hnfnu.edu.cn/login"))
        self.assertTrue(is_qr_provider_url("https://open.weixin.qq.com/connect/qrconnect?appid=1"))
        self.assertTrue(is_qr_provider_url("https://lp.open.weixin.qq.com/connect/l/qrconnect?uuid=abc"))
        self.assertTrue(is_qr_provider_url("https://open.work.weixin.qq.com/wwopen/sso/qrConnect"))
        self.assertFalse(is_qr_provider_url("https://evil.example.com/qr"))

    def test_qr_poll_response_parsers(self) -> None:
        self.assertEqual(parse_wechat_poll_response("window.wx_errcode=408;window.wx_code='';"), ("waiting", ""))
        self.assertEqual(parse_wechat_poll_response("window.wx_errcode=404;window.wx_code='';"), ("scanned", ""))
        self.assertEqual(parse_wechat_poll_response("window.wx_errcode=405;window.wx_code='WX_CODE_9';"), ("confirmed", "WX_CODE_9"))
        self.assertEqual(parse_wechat_poll_response("window.wx_errcode=402;"), ("expired", ""))

        self.assertEqual(parse_wecom_poll_response('{"status":"QRCODE_SCAN_NEVER"}'), ("waiting", ""))
        self.assertEqual(parse_wecom_poll_response('{"status":"QRCODE_SCAN_ING"}'), ("scanned", ""))
        self.assertEqual(parse_wecom_poll_response('{"status":"QRCODE_SCAN_SUCC","auth_code":"WC_1"}'), ("confirmed", "WC_1"))

        self.assertEqual(parse_cas_qr_status_response("0"), ("waiting", ""))
        self.assertEqual(parse_cas_qr_status_response("1"), ("scanned", ""))
        self.assertEqual(parse_cas_qr_status_response("2"), ("confirmed", ""))
        self.assertEqual(parse_cas_qr_status_response("3"), ("expired", ""))

    async def test_wechat_qr_login_end_to_end_waiting_scanned_confirmed(self) -> None:
        sfrz_login = "https://sfrz.hnfnu.edu.cn/authserver/login?service=eams"
        wx_oauth = "https://open.weixin.qq.com/connect/qrconnect?appid=wx123&redirect_uri=https%3A%2F%2Fsfrz.hnfnu.edu.cn%2Fauthserver%2FwxCallback&state=ST9"
        poll_steps = iter([
            "window.wx_errcode=408;window.wx_code='';",
            "window.wx_errcode=404;window.wx_code='';",
            "window.wx_errcode=405;window.wx_code='OKCODE77';",
        ])
        box = {"authed": False}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "home.action" in url:
                if not box["authed"]:
                    return httpx.Response(302, request=request, headers={"Location": sfrz_login})
                return httpx.Response(200, request=request, text="<html><body>欢迎进入教务系统首页</body></html>")
            if url == sfrz_login:
                return httpx.Response(200, request=request, text=f'<a class="wechat-login" href="{wx_oauth}">微信登录</a>')
            if url.startswith("https://open.weixin.qq.com/connect/qrconnect"):
                return httpx.Response(200, request=request, text='<img src="/connect/qrcode/UUID_WX_1">')
            if url == "https://open.weixin.qq.com/connect/qrcode/UUID_WX_1":
                return httpx.Response(200, request=request, content=TINY_PNG, headers={"Content-Type": "image/png"})
            if url.startswith("https://lp.open.weixin.qq.com/connect/l/qrconnect"):
                return httpx.Response(200, request=request, text=next(poll_steps))
            if "wxCallback" in url and "code=OKCODE77" in url:
                box["authed"] = True
                return httpx.Response(302, request=request, headers={"Location": EAMS_HOME_URL, "Set-Cookie": "JSESSIONID=wx_ok; Path=/"})
            if "stdElectCourse.action" in url:
                return httpx.Response(200, request=request, text='<a href="/eams/stdElectCourse!defaultPage.action?electionProfile.id=42">选课</a>')
            if "defaultPage.action" in url:
                return httpx.Response(200, request=request, text=f"var takedLessonsStr=[]; var u1='{DATA_URL}'; var u2='{COUNT_URL}';")
            if "data.action" in url:
                return httpx.Response(200, request=request, text="var lessonJSONs=[{id:801,no:'WX101.01',code:'WX101',name:'微信扫码课程'}];")
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="var lessonId2Counts={'801':{sc:1,lc:40}};")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"monitor_request_interval_seconds":0.05,"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                start_resp = await client.post("/api/auth/qr/start", json={"provider": "wechat"})
                self.assertEqual(start_resp.status, 200)
                start_json = await start_resp.json()
                self.assertEqual(start_json["qr"]["protocol"], "wechat_open")
                self.assertEqual(start_json["qr"]["status"], "waiting")
                self.assertTrue(start_json["qr"]["qr_data_url"].startswith("data:image/png;base64,"))

                s1 = await (await client.get("/api/auth/qr/status")).json()
                self.assertEqual(s1["qr"]["status"], "waiting")
                s2 = await (await client.get("/api/auth/qr/status")).json()
                self.assertEqual(s2["qr"]["status"], "scanned")
                s3 = await (await client.get("/api/auth/qr/status")).json()
                self.assertEqual(s3["qr"]["status"], "confirmed")
                self.assertTrue(s3["state"]["session_ready"])
                self.assertEqual(s3["state"]["cookie_source"], "qr_wechat")
                self.assertEqual(s3["state"]["catalog"][0]["course_serial"], "WX101.01")
            finally:
                await client.close()

    async def test_hnfnu_app_cas_qr_login_end_to_end_and_cancel(self) -> None:
        sfrz_login = "https://sfrz.hnfnu.edu.cn/authserver/login"
        status_steps = iter(["0", "1", "2"])
        box = {"authed": False}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "home.action" in url:
                if not box["authed"]:
                    return httpx.Response(302, request=request, headers={"Location": sfrz_login})
                return httpx.Response(200, request=request, text="<html><body>教务首页</body></html>")
            if url == sfrz_login and request.method == "GET":
                return httpx.Response(
                    200,
                    request=request,
                    text='<form action="/authserver/login" method="post"><input type="hidden" name="execution" value="e2s1"><input type="password" name="password"></form>',
                )
            if "qrCode/getToken" in url:
                return httpx.Response(200, request=request, text="APP_UUID_88")
            if "qrCode/getCode" in url and "uuid=APP_UUID_88" in url:
                return httpx.Response(200, request=request, content=TINY_PNG, headers={"Content-Type": "image/png"})
            if "qrCode/getStatus.htl" in url and "uuid=APP_UUID_88" in url:
                return httpx.Response(200, request=request, text=next(status_steps))
            if url == sfrz_login and request.method == "POST":
                body = request.content.decode("utf-8")
                if "uuid=APP_UUID_88" in body and "cllt=qrLogin" in body:
                    box["authed"] = True
                    return httpx.Response(302, request=request, headers={"Location": EAMS_HOME_URL, "Set-Cookie": "JSESSIONID=app_ok; Path=/"})
                return httpx.Response(400, request=request)
            if "stdElectCourse.action" in url:
                return httpx.Response(200, request=request, text='<a href="/eams/stdElectCourse!defaultPage.action?electionProfile.id=42">选课</a>')
            if "defaultPage.action" in url:
                return httpx.Response(200, request=request, text=f"var takedLessonsStr=[]; var u1='{DATA_URL}'; var u2='{COUNT_URL}';")
            if "data.action" in url:
                return httpx.Response(200, request=request, text="var lessonJSONs=[{id:901,no:'APP101.01',code:'APP101',name:'一师APP扫码课程'}];")
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="var lessonId2Counts={'901':{sc:3,lc:40}};")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"monitor_request_interval_seconds":0.05,"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                start_resp = await client.post("/api/auth/qr/start", json={"provider": "app"})
                self.assertEqual(start_resp.status, 200)
                start_json = await start_resp.json()
                self.assertEqual(start_json["qr"]["protocol"], "cas_qr")
                self.assertTrue(start_json["qr"]["qr_data_url"].startswith("data:image/png;base64,"))

                self.assertEqual((await (await client.get("/api/auth/qr/status")).json())["qr"]["status"], "waiting")
                self.assertEqual((await (await client.get("/api/auth/qr/status")).json())["qr"]["status"], "scanned")
                done = await (await client.get("/api/auth/qr/status")).json()
                self.assertEqual(done["qr"]["status"], "confirmed")
                self.assertEqual(done["state"]["cookie_source"], "qr_app")
                self.assertEqual(done["state"]["catalog"][0]["course_serial"], "APP101.01")

                cancel_resp = await client.post("/api/auth/qr/cancel")
                self.assertEqual(cancel_resp.status, 200)
                self.assertEqual((await cancel_resp.json())["qr"]["status"], "idle")
            finally:
                await client.close()

    def test_lyuap_entry_detection_scan_parser_and_rsa(self) -> None:
        spa_html = (
            '<!DOCTYPE html><html><head><title>统一身份认证平台</title>'
            '<script src=/assets/js/wxLogin.js></script></head>'
            '<body><div id=root></div><script src=/assets/js/app.js></script></body></html>'
        )
        lyuap_url = "https://sfrz.hnfnu.edu.cn/lyuapServer/login?service=https%3A%2F%2Fjwgl.hnfnu.edu.cn%3A9080%2Feams%2Fhome.action"
        for provider in ("wechat", "app"):
            entry = parse_qr_entry(spa_html, lyuap_url, provider)
            self.assertEqual(entry["kind"], "lyuap_qr")
            self.assertEqual(entry["cas_base"], "https://sfrz.hnfnu.edu.cn/lyuapServer")
            self.assertEqual(entry["service_url"], EAMS_HOME_URL)

        self.assertEqual(
            parse_lyuap_scan_response('{"meta":{"success":false,"statusCode":500,"message":"获取不到用户信息"},"data":null}'),
            ("waiting", {}),
        )
        self.assertEqual(
            parse_lyuap_scan_response('{"meta":{"success":false,"statusCode":500,"message":"二维码已过期"},"data":null}'),
            ("expired", {}),
        )
        self.assertEqual(
            parse_lyuap_scan_response(
                '{"meta":{"success":true,"statusCode":200,"message":"ok"},"data":{"userName":"20260001","passWord":"tok","service":"https://jwgl.hnfnu.edu.cn:9080/eams/home.action"}}'
            ),
            ("confirmed", {"userName": "20260001", "passWord": "tok", "service": EAMS_HOME_URL}),
        )
        self.assertEqual(
            _lyuap_rsa_encrypt("lyasp1700000000000"),
            "26ec86dc6283c51c99566b413b132259139a15010d72353aa489f6df6429cd54"
            "a077cc3983726a631c3eaa8c1e5bd0533205c45545cee9deb85fbbcdd5db2461"
            "9b20173f370fad100ddcbe40e8b9fb4b5ec10b52610a361e642d83fb17978948"
            "5fa562ad5c6aa535b3ed5b6d44b8c7b556219d3c6d8353524941bc6065693d40",
        )

    async def test_lyuap_wechat_open_qr_login_end_to_end_and_unbound(self) -> None:
        lyuap_login = (
            "https://sfrz.hnfnu.edu.cn/lyuapServer/login"
            "?service=https%3A%2F%2Fjwgl.hnfnu.edu.cn%3A9080%2Feams%2Fhome.action"
        )
        spa_html = '<!DOCTYPE html><html><head><script src=/assets/js/wxLogin.js></script></head><body><div id=root></div></body></html>'
        poll_steps = iter([
            "window.wx_errcode=408;window.wx_code='';",
            "window.wx_errcode=404;window.wx_code='';",
            "window.wx_errcode=405;window.wx_code='WX_OPEN_CODE_77';",
        ])
        box = {"authed": False, "saw_last_404": False, "open_login_type": "1"}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.startswith(EAMS_HOME_URL):
                if "ticket=ST-LYUAP-WX-1" in url:
                    box["authed"] = True
                    return httpx.Response(
                        302,
                        request=request,
                        headers={"Location": EAMS_HOME_URL, "Set-Cookie": "JSESSIONID=lyuap_wx_ok; Path=/"},
                    )
                if not box["authed"]:
                    return httpx.Response(302, request=request, headers={"Location": lyuap_login})
                return httpx.Response(200, request=request, text="<html><body>欢迎进入教务系统首页</body></html>")
            if url == lyuap_login:
                return httpx.Response(200, request=request, text=spa_html)
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/loginType":
                return httpx.Response(
                    200,
                    request=request,
                    json={"meta": {"success": True, "statusCode": 200}, "data": {"isApp": "1", "isWeChat": "0", "isWeChatOpenLogin": "1"}},
                )
            if url.startswith("https://sfrz.hnfnu.edu.cn/lyuapServer/weChat/openLoginInfo"):
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "meta": {"success": True, "statusCode": 200},
                        "data": {
                            "appId": "wxdc5a6fdf17e4de05",
                            "state": "wxOpen_login_STATE1",
                            "redirectUrl": "https://sfrz.hnfnu.edu.cn/loginBindWXOpen",
                        },
                    },
                )
            if url.startswith("https://open.weixin.qq.com/connect/qrconnect"):
                return httpx.Response(200, request=request, text='<img src="/connect/qrcode/WX_OPEN_UUID_1">')
            if url == "https://open.weixin.qq.com/connect/qrcode/WX_OPEN_UUID_1":
                return httpx.Response(200, request=request, content=TINY_PNG, headers={"Content-Type": "image/jpeg"})
            if url.startswith("https://lp.open.weixin.qq.com/connect/l/qrconnect"):
                if "last=404" in url:
                    box["saw_last_404"] = True
                return httpx.Response(200, request=request, text=next(poll_steps))
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/weChat/openLogin":
                payload = json.loads(request.content.decode("utf-8"))
                self.assertEqual(payload["code"], "WX_OPEN_CODE_77")
                self.assertEqual(payload["state"], "wxOpen_login_STATE1")
                if box["open_login_type"] == "0":
                    return httpx.Response(
                        200,
                        request=request,
                        json={"meta": {"success": True, "statusCode": 200}, "data": {"type": "0", "userName": None, "passWord": None, "service": EAMS_HOME_URL}},
                    )
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "meta": {"success": True, "statusCode": 200},
                        "data": {"type": "1", "userName": "20260001", "passWord": "WX_ENC_TOKEN", "service": EAMS_HOME_URL},
                    },
                )
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/v1/tickets":
                fields = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
                self.assertEqual(fields["username"], "20260001")
                self.assertEqual(fields["password"], "WX_ENC_TOKEN")
                self.assertEqual(fields["loginType"], "13")
                self.assertEqual(fields["service"], EAMS_HOME_URL)
                return httpx.Response(201, request=request, json={"tgt": "TGT-WX-1", "ticket": "ST-LYUAP-WX-1"})
            if "stdElectCourse.action" in url:
                return httpx.Response(200, request=request, text='<a href="/eams/stdElectCourse!defaultPage.action?electionProfile.id=42">选课</a>')
            if "defaultPage.action" in url:
                return httpx.Response(200, request=request, text=f"var takedLessonsStr=[]; var u1='{DATA_URL}'; var u2='{COUNT_URL}';")
            if "data.action" in url:
                return httpx.Response(200, request=request, text="var lessonJSONs=[{id:802,no:'LYWX.01',code:'LYWX',name:'联奕微信扫码课'}];")
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="var lessonId2Counts={'802':{sc:2,lc:30}};")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"monitor_request_interval_seconds":0.05,"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                start_resp = await client.post("/api/auth/qr/start", json={"provider": "wechat"})
                self.assertEqual(start_resp.status, 200)
                start_json = await start_resp.json()
                self.assertEqual(start_json["qr"]["protocol"], "lyuap_wx_open")
                self.assertEqual(start_json["qr"]["status"], "waiting")
                self.assertTrue(start_json["qr"]["qr_data_url"].startswith("data:image/jpeg;base64,"))

                self.assertEqual((await (await client.post("/api/auth/qr/status")).json())["qr"]["status"], "waiting")
                self.assertEqual((await (await client.post("/api/auth/qr/status")).json())["qr"]["status"], "scanned")
                done = await (await client.post("/api/auth/qr/status")).json()
                self.assertTrue(box["saw_last_404"])
                self.assertEqual(done["qr"]["status"], "confirmed")
                self.assertTrue(done["state"]["session_ready"])
                self.assertEqual(done["state"]["cookie_source"], "qr_wechat")
                self.assertEqual(done["state"]["catalog"][0]["course_serial"], "LYWX.01")

                # Verify unbound WeChat account (type == "0") produces clear guidance.
                box["authed"] = False
                box["open_login_type"] = "0"
                poll_steps = iter(["window.wx_errcode=405;window.wx_code='WX_OPEN_CODE_77';"])
                r2 = await client.post("/api/auth/qr/start", json={"provider": "wechat"})
                self.assertEqual((await r2.json())["qr"]["status"], "waiting")
                fail_res = await (await client.post("/api/auth/qr/status")).json()
                self.assertEqual(fail_res["qr"]["status"], "failed")
                self.assertIn("尚未绑定", fail_res["qr"]["message"])
            finally:
                await client.close()

    async def test_lyuap_hnfnu_app_qr_login_end_to_end_and_direct_wx_fallback(self) -> None:
        lyuap_login = (
            "https://sfrz.hnfnu.edu.cn/lyuapServer/login"
            "?service=https%3A%2F%2Fjwgl.hnfnu.edu.cn%3A9080%2Feams%2Fhome.action"
        )
        spa_html = '<!DOCTYPE html><html><head><script src=/assets/js/wxLogin.js></script></head><body><div id=root></div></body></html>'
        qr_b64 = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
        app_scan_steps = iter([
            {"meta": {"success": False, "statusCode": 500, "message": "获取不到用户信息"}, "data": None},
            {
                "meta": {"success": True, "statusCode": 200, "message": "ok"},
                "data": {"userName": "20260002", "passWord": "APP_SCAN_TOKEN", "service": EAMS_HOME_URL},
            },
        ])
        wx_scan_steps = iter([
            {"meta": {"success": False, "statusCode": 500, "message": "未检测到用户登录"}, "data": None},
            {
                "meta": {"success": True, "statusCode": 200, "message": "ok"},
                "data": {"userName": "20260003", "passWord": "WX_DIRECT_TOK", "service": EAMS_HOME_URL},
            },
        ])
        box = {"authed": False, "ticket_calls": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.startswith(EAMS_HOME_URL):
                if "ticket=ST-LYUAP-APP-1" in url or "ticket=ST-LYUAP-WXDIR-1" in url:
                    box["authed"] = True
                    return httpx.Response(
                        302,
                        request=request,
                        headers={"Location": EAMS_HOME_URL, "Set-Cookie": "JSESSIONID=lyuap_app_ok; Path=/"},
                    )
                if not box["authed"]:
                    return httpx.Response(302, request=request, headers={"Location": lyuap_login})
                return httpx.Response(200, request=request, text="<html><body>教务系统首页</body></html>")
            if url == lyuap_login:
                return httpx.Response(200, request=request, text=spa_html)
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/QrCode?cmd=getQr":
                return httpx.Response(200, request=request, json={"uuid": "APP_UUID_LY_1", "content": qr_b64})
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/CheckScan":
                fields = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
                self.assertEqual(fields["ticket"], "APP_UUID_LY_1")
                return httpx.Response(200, request=request, json=next(app_scan_steps))
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/loginType":
                return httpx.Response(
                    200,
                    request=request,
                    json={"meta": {"success": True, "statusCode": 200}, "data": {"isApp": "1", "isWeChat": "1", "isWeChatOpenLogin": "0"}},
                )
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/weChat/CreateQRcode?businessType=login&platformType=wx":
                return httpx.Response(200, request=request, json={"uuid": "wx_login_DIR_1", "content": qr_b64})
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/weChat/wx/CheckScan":
                payload = json.loads(request.content.decode("utf-8"))
                self.assertEqual(payload["state"], "wx_login_DIR_1")
                return httpx.Response(200, request=request, json=next(wx_scan_steps))
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/v1/tickets":
                box["ticket_calls"] += 1
                fields = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
                if fields["loginType"] == "4":
                    # Simulate PEOPLEMOREACCOUNT with a single account -> auto-retry with loginType=15.
                    return httpx.Response(
                        200,
                        request=request,
                        json={
                            "meta": {"success": True, "statusCode": 200},
                            "data": {
                                "code": "PEOPLEMOREACCOUNT",
                                "data": json.dumps({"users": [{"userId": "20260002", "passWord": "APP_SINGLE_PW"}]}),
                            },
                        },
                    )
                if fields["loginType"] == "15":
                    self.assertEqual(fields["password"], "APP_SINGLE_PW")
                    return httpx.Response(201, request=request, json={"tgt": "TGT-APP-1", "ticket": "ST-LYUAP-APP-1"})
                if fields["loginType"] == "3":
                    self.assertEqual(fields["username"], "20260003")
                    return httpx.Response(201, request=request, json={"tgt": "TGT-WXDIR-1", "ticket": "ST-LYUAP-WXDIR-1"})
                return httpx.Response(400, request=request)
            if "stdElectCourse.action" in url:
                return httpx.Response(200, request=request, text='<a href="/eams/stdElectCourse!defaultPage.action?electionProfile.id=42">选课</a>')
            if "defaultPage.action" in url:
                return httpx.Response(200, request=request, text=f"var takedLessonsStr=[]; var u1='{DATA_URL}'; var u2='{COUNT_URL}';")
            if "data.action" in url:
                return httpx.Response(200, request=request, text="var lessonJSONs=[{id:902,no:'LYAPP.01',code:'LYAPP',name:'联奕APP扫码课'}];")
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="var lessonId2Counts={'902':{sc:5,lc:40}};")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"monitor_request_interval_seconds":0.05,"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                # 1. 第一师范 APP 扫码
                start_resp = await client.post("/api/auth/qr/start", json={"provider": "app"})
                self.assertEqual(start_resp.status, 200)
                start_json = await start_resp.json()
                self.assertEqual(start_json["qr"]["protocol"], "lyuap_app_qr")
                self.assertEqual(start_json["qr"]["status"], "waiting")
                self.assertEqual(start_json["qr"]["qr_data_url"], qr_b64)

                self.assertEqual((await (await client.post("/api/auth/qr/status")).json())["qr"]["status"], "waiting")
                done = await (await client.post("/api/auth/qr/status")).json()
                self.assertEqual(done["qr"]["status"], "confirmed")
                self.assertEqual(done["state"]["cookie_source"], "qr_app")
                self.assertEqual(done["state"]["catalog"][0]["course_serial"], "LYAPP.01")
                self.assertEqual(box["ticket_calls"], 2)

                # 2. Direct WeChat QR fallback (isWeChat="1", isWeChatOpenLogin="0")
                box["authed"] = False
                start_wx = await client.post("/api/auth/qr/start", json={"provider": "wechat"})
                wx_json = await start_wx.json()
                self.assertEqual(wx_json["qr"]["protocol"], "lyuap_wx_qr")
                self.assertEqual(wx_json["qr"]["status"], "waiting")
                self.assertEqual((await (await client.post("/api/auth/qr/status")).json())["qr"]["status"], "waiting")
                wx_done = await (await client.post("/api/auth/qr/status")).json()
                self.assertEqual(wx_done["qr"]["status"], "confirmed")
                self.assertEqual(wx_done["state"]["cookie_source"], "qr_wechat")
            finally:
                await client.close()

    def test_parse_login_page_extracts_eams_sha1_salt_captcha_and_cas_warning(self) -> None:
        eams_html = """
        <form action="/eams/loginExt.action" method="post">
          <input type="hidden" name="session_locale" value="zh_CN">
          <input type="text" name="username">
          <input type="password" name="password">
          <input type="text" name="captcha_response">
          <img id="captcha_img" src="/eams/captcha/image.action">
        </form>
        <script>form['password'].value = CryptoJS.SHA1('SALT123-' + form['password'].value);</script>
        """
        parsed = parse_login_page(eams_html, LOGIN_URL)
        self.assertFalse(parsed.authenticated)
        self.assertEqual(parsed.auth_kind, "eams")
        self.assertEqual(parsed.salt_prefix, "SALT123-")
        self.assertEqual(parsed.username_field, "username")
        self.assertEqual(parsed.password_field, "password")
        self.assertEqual(parsed.captcha_field, "captcha_response")
        self.assertEqual(parsed.captcha_url, CAPTCHA_URL)
        self.assertEqual(parsed.unsupported_reason, "")

        cas_html = """
        <form action="/authserver/login" method="post">
          <input type="hidden" name="execution" value="e1s1">
          <input type="hidden" name="pwdEncryptSalt" value="abcdef1234567890">
          <input type="text" name="username">
          <input type="password" name="password">
        </form>
        """
        cas = parse_login_page(cas_html, "https://authserver.hnfnu.edu.cn/authserver/login")
        self.assertEqual(cas.auth_kind, "cas")
        self.assertIn("教务内嵌", cas.unsupported_reason)

    async def test_direct_web_ui_login_with_sha1_captcha_and_auto_discover(self) -> None:
        expected_hash = hashlib.sha1(b"SALT99-secretPass!").hexdigest()
        state_box = {"logged_in": False, "posted_password": "", "posted_captcha": ""}

        login_html = """
        <html><body>
          <form action="/eams/loginExt.action" method="post">
            <input type="hidden" name="session_locale" value="zh_CN">
            <input type="text" name="username">
            <input type="password" name="password">
            <input type="text" name="captcha_response">
            <img id="captcha_img" src="/eams/captcha/image.action">
          </form>
          <script>form['password'].value = CryptoJS.SHA1('SALT99-' + form['password'].value);</script>
        </body></html>
        """

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "captcha/image.action" in url:
                return httpx.Response(200, request=request, content=TINY_PNG, headers={"Content-Type": "image/png"})
            if "home.action" in url:
                if not state_box["logged_in"]:
                    return httpx.Response(302, request=request, headers={"Location": LOGIN_URL})
                return httpx.Response(200, request=request, text="<html><body>欢迎进入教务系统首页</body></html>")
            if "loginExt.action" in url:
                if request.method == "GET":
                    return httpx.Response(200, request=request, text=login_html)
                body = request.content.decode("utf-8")
                from urllib.parse import parse_qs

                fields = {k: v[0] for k, v in parse_qs(body).items()}
                state_box["posted_password"] = fields.get("password", "")
                state_box["posted_captcha"] = fields.get("captcha_response", "")
                if fields.get("username") == "20260001" and fields.get("password") == expected_hash and fields.get("captcha_response") == "AB12":
                    state_box["logged_in"] = True
                    return httpx.Response(
                        302,
                        request=request,
                        headers={"Location": EAMS_HOME_URL, "Set-Cookie": "JSESSIONID=direct_tok; Path=/"},
                    )
                err_html = login_html.replace("</body>", '<div class="actionError">验证码错误</div></body>')
                return httpx.Response(200, request=request, text=err_html)
            if "stdElectCourse.action" in url:
                return httpx.Response(
                    200,
                    request=request,
                    text='<a href="/eams/stdElectCourse!defaultPage.action?electionProfile.id=42">2026秋通识选课</a>',
                )
            if "defaultPage.action" in url:
                return httpx.Response(
                    200,
                    request=request,
                    text=(
                        "var takedLessonsStr=[];"
                        f"var u1='{DATA_URL}'; var u2='{COUNT_URL}';"
                    ),
                )
            if "data.action" in url:
                return httpx.Response(
                    200,
                    request=request,
                    text="var lessonJSONs=[{id:501,no:'CS202.01',code:'CS202',name:'算法设计',credits:3}];",
                )
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="var lessonId2Counts={'501':{sc:18,lc:40}};")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3", access_token="sec-tok")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            headers = {"X-HNFNU-Monitor-Token": "sec-tok"}
            try:
                # Token guard applies to new auth routes.
                denied = await client.post("/api/auth/login/init")
                self.assertEqual(denied.status, 401)

                # Step 1: Init direct login -> gets captcha as base64 data URI.
                init_resp = await client.post("/api/auth/login/init", headers=headers)
                self.assertEqual(init_resp.status, 200)
                init_data = await init_resp.json()
                self.assertFalse(init_data["login"]["authenticated"])
                self.assertTrue(init_data["login"]["captcha_required"])
                self.assertTrue(init_data["login"]["captcha_data_url"].startswith("data:image/png;base64,"))

                # Step 2: Refresh captcha.
                cap_resp = await client.post("/api/auth/login/captcha", headers=headers)
                self.assertEqual(cap_resp.status, 200)
                self.assertTrue((await cap_resp.json())["login"]["captcha_data_url"].startswith("data:image/png;base64,"))

                # Step 3: Wrong captcha returns 400 with refreshed captcha & server error message.
                wrong_resp = await client.post(
                    "/api/auth/login/submit",
                    headers=headers,
                    json={"username": "20260001", "password": "secretPass!", "captcha": "XXXX"},
                )
                self.assertEqual(wrong_resp.status, 400)
                wrong_data = await wrong_resp.json()
                self.assertIn("验证码错误", wrong_data["error"])
                self.assertTrue(wrong_data["login"]["captcha_data_url"].startswith("data:image/png;base64,"))

                # Step 4: Correct credentials -> SHA1 submitted, auto-discovers URLs, loads catalog, password never stored!
                ok_resp = await client.post(
                    "/api/auth/login/submit",
                    headers=headers,
                    json={"username": "20260001", "password": "secretPass!", "captcha": "AB12"},
                )
                self.assertEqual(ok_resp.status, 200)
                ok_data = await ok_resp.json()
                self.assertEqual(state_box["posted_password"], expected_hash)
                self.assertTrue(ok_data["state"]["session_ready"])
                self.assertEqual(ok_data["state"]["cookie_source"], "direct_login")
                self.assertEqual(ok_data["state"]["config"]["course_list_url"], DATA_URL)
                self.assertEqual(ok_data["state"]["config"]["course_count_url"], COUNT_URL)
                self.assertEqual(len(ok_data["state"]["catalog"]), 1)
                self.assertEqual(ok_data["state"]["catalog"][0]["course_serial"], "CS202.01")
                # Password must never appear in persisted config or state.
                self.assertNotIn("secretPass!", config_path.read_text(encoding="utf-8"))
                self.assertNotIn("secretPass!", str(ok_data))
            finally:
                await client.close()

    async def test_electron_embedded_session_sync_endpoint_and_assets(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "defaultPage.action" in url:
                return httpx.Response(200, request=request, text="var takedLessonsStr=[];")
            if "data.action" in url:
                return httpx.Response(200, request=request, text="var lessonJSONs=[{id:701,no:'PE101.02',code:'PE101',name:'羽毛球'}];")
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="var lessonId2Counts={'701':{sc:5,lc:30}};")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                sync_resp = await client.post(
                    "/api/auth/embedded/sync",
                    json={
                        "cookie_header": "JSESSIONID=embed_cookie_1; GSESSIONID=g1",
                        "course_list_url": DATA_URL,
                        "course_count_url": COUNT_URL,
                    },
                )
                self.assertEqual(sync_resp.status, 200)
                data = await sync_resp.json()
                self.assertTrue(data["state"]["session_ready"])
                self.assertEqual(data["state"]["cookie_source"], "electron_embedded")
                self.assertEqual(data["state"]["catalog"][0]["course_serial"], "PE101.02")

                # Verify Electron preload & packager wiring.
                preload_path = PROJECT_ROOT / "electron" / "preload.js"
                self.assertTrue(preload_path.is_file())
                self.assertIn("hnfnuDesktop", preload_path.read_text(encoding="utf-8"))
                self.assertIn("WebContentsView", (PROJECT_ROOT / "electron" / "main.js").read_text(encoding="utf-8"))
                self.assertIn("preload.js", (PROJECT_ROOT / "electron" / "package-electron.mjs").read_text(encoding="utf-8"))
            finally:
                await client.close()

    async def test_authenticated_without_open_round_distinguishes_state_and_allows_sync_and_connect(self) -> None:
        round_state = {"open": False}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "stdElectCourse.action" in url or "stdElectCourse!index.action" in url:
                if round_state["open"]:
                    return httpx.Response(
                        200,
                        request=request,
                        text='<a href="/eams/stdElectCourse!defaultPage.action?electionProfile.id=42">进入选课</a>',
                    )
                return httpx.Response(200, request=request, text="<html><body>暂无开放选课轮次</body></html>")
            if "defaultPage.action" in url:
                return httpx.Response(
                    200,
                    request=request,
                    text=(
                        f'<script src="{DATA_URL}"></script>'
                        f'<script>var u="{COUNT_URL}"; var takedLessonsStr=[];</script>'
                    ),
                )
            if "data.action" in url:
                return httpx.Response(200, request=request, text="var lessonJSONs=[{id:801,no:'CS303.01',code:'CS303',name:'操作系统'}];")
            if "queryStdCount.action" in url:
                return httpx.Response(200, request=request, text="var lessonId2Counts={'801':{sc:12,lc:45}};")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
            await session.set_cookie_header("JSESSIONID=qr_cookie_ok", source="qr_wechat")

            edge_sync_calls = 0

            async def fail_if_edge_synced() -> int:
                nonlocal edge_sync_calls
                edge_sync_calls += 1
                raise AssertionError("Should not overwrite qr_wechat session with Edge cookies")

            session.sync_edge_cookies = fail_if_edge_synced  # type: ignore[method-assign]

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            try:
                # QR login succeeded without opening Edge and without an open election round.
                st_resp = await client.get("/api/state")
                self.assertEqual(st_resp.status, 200)
                st = await st_resp.json()
                self.assertTrue(st["authenticated"])
                self.assertFalse(st["session_ready"])
                self.assertFalse(st["browser_started"])
                self.assertEqual(st["cookie_source"], "qr_wechat")

                # Clicking "同步登录状态" before election opens succeeds cleanly and keeps qr_wechat cookies.
                cap1 = await client.post("/api/course-page/capture")
                self.assertEqual(cap1.status, 200)
                cap1_data = await cap1.json()
                self.assertIn("当前 EAMS 登录态有效", cap1_data["message"])
                self.assertTrue(cap1_data["state"]["authenticated"])
                self.assertFalse(cap1_data["state"]["session_ready"])
                self.assertEqual(edge_sync_calls, 0)

                # Once an election round opens, clicking "同步登录状态" auto-discovers URLs and connects.
                round_state["open"] = True
                cap2 = await client.post("/api/course-page/capture")
                self.assertEqual(cap2.status, 200)
                cap2_data = await cap2.json()
                self.assertTrue(cap2_data["state"]["authenticated"])
                self.assertTrue(cap2_data["state"]["session_ready"])
                self.assertEqual(cap2_data["state"]["config"]["course_list_url"], DATA_URL)
                self.assertEqual(cap2_data["state"]["catalog"][0]["course_serial"], "CS303.01")
                self.assertEqual(edge_sync_calls, 0)

                # Clicking "连接会话" with blank Cookie input reuses existing qr_wechat session instead of Edge sync.
                conn = await client.post(
                    "/api/http/connect",
                    json={"course_list_url": DATA_URL, "course_count_url": COUNT_URL, "cookie_header": ""},
                )
                self.assertEqual(conn.status, 200)
                conn_data = await conn.json()
                self.assertIn("微信扫码会话", conn_data["message"])
                self.assertTrue(conn_data["state"]["session_ready"])
                self.assertEqual(edge_sync_calls, 0)
            finally:
                await client.close()

    def test_parse_student_profile_handles_stddetail_home_inline_and_rejects_login(self) -> None:
        std_detail_html = """
        <html><body>
          <table id="studentInfoTb" class="infoTable">
            <tr><td class="title" colspan="5">学籍信息</td></tr>
            <tr>
              <td class="title">学　号：</td><td>2023010203</td>
              <td class="title">姓 名：</td><td>李明</td>
              <td rowspan="5"><img src="/eams/showPicture.action?id=1" /></td>
            </tr>
            <tr><td class="title">英文名：</td><td>Li Ming</td><td class="title">年级：</td><td>2023</td></tr>
            <tr><td class="title">院系：</td><td>计算机学院</td><td class="title">专业：</td><td>计算机科学与技术</td></tr>
            <tr><td class="title">所属班级：</td><td>2023级计科1班</td><td class="title">教学班：</td><td>不应该匹配</td></tr>
          </table>
        </body></html>
        """
        parsed = parse_student_profile(std_detail_html, "https://jwgl.hnfnu.edu.cn:9080/eams/stdDetail.action")
        self.assertEqual(parsed["name"], "李明")
        self.assertEqual(parsed["student_id"], "2023010203")
        self.assertEqual(parsed["class_name"], "2023级计科1班")
        self.assertEqual(parsed["college"], "计算机学院")
        self.assertEqual(parsed["major"], "计算机科学与技术")
        self.assertEqual(parsed["grade"], "2023")

        home_html = """
        <html><body>
          <div class="header">
            <a href="/eams/security/my.action" class="personal-name">王芳(2024050607)</a>
          </div>
          <div class="bar">学号：2024050607 姓名：王芳 所属班级：2024级软件工程2班</div>
        </body></html>
        """
        home_parsed = parse_student_profile(home_html, EAMS_HOME_URL)
        self.assertEqual(home_parsed["name"], "王芳")
        self.assertEqual(home_parsed["student_id"], "2024050607")
        self.assertEqual(home_parsed["class_name"], "2024级软件工程2班")

        login_html = '<form><input type="text" name="username"><input type="password" name="password"><td>姓名：</td><td>假数据</td></form>'
        self.assertEqual(parse_student_profile(login_html, LOGIN_URL), {})

    async def test_qr_login_populates_user_profile_via_stddetail_subpage_and_refresh_endpoint(self) -> None:
        lyuap_login = (
            "https://sfrz.hnfnu.edu.cn/lyuapServer/login"
            "?service=https%3A%2F%2Fjwgl.hnfnu.edu.cn%3A9080%2Feams%2Fhome.action"
        )
        spa_html = '<!DOCTYPE html><html><head><script src=/assets/js/wxLogin.js></script></head><body><div id=root></div></body></html>'
        qr_b64 = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
        box = {"authed": False, "class_name": "2023级小学教育1班"}

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.startswith(EAMS_HOME_URL):
                if "ticket=ST-PROFILE-1" in url:
                    box["authed"] = True
                    return httpx.Response(
                        302,
                        request=request,
                        headers={"Location": EAMS_HOME_URL, "Set-Cookie": "JSESSIONID=prof_ok; Path=/"},
                    )
                if not box["authed"]:
                    return httpx.Response(302, request=request, headers={"Location": lyuap_login})
                return httpx.Response(
                    200,
                    request=request,
                    text='<html><body><a class="personal-name" href="/eams/security/my.action">陈晓(2023080109)</a></body></html>',
                )
            if url == lyuap_login:
                return httpx.Response(200, request=request, text=spa_html)
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/QrCode?cmd=getQr":
                return httpx.Response(200, request=request, json={"uuid": "APP_PROF_1", "content": qr_b64})
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/CheckScan":
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "meta": {"success": True, "statusCode": 200, "message": "ok"},
                        "data": {"userName": "2023080109", "passWord": "TOK", "service": EAMS_HOME_URL},
                    },
                )
            if url == "https://sfrz.hnfnu.edu.cn/lyuapServer/v1/tickets":
                return httpx.Response(201, request=request, json={"tgt": "TGT-P1", "ticket": "ST-PROFILE-1"})
            if url == "https://jwgl.hnfnu.edu.cn:9080/eams/stdDetail.action":
                return httpx.Response(
                    200,
                    request=request,
                    text='<html><body><script>bg.go("/eams/stdDetail!innerIndex.action", "main");</script></body></html>',
                )
            if url == "https://jwgl.hnfnu.edu.cn:9080/eams/stdDetail!innerIndex.action":
                return httpx.Response(
                    200,
                    request=request,
                    text=(
                        '<table id="studentInfoTb" class="infoTable">'
                        '<tr><td class="title">学号：</td><td>2023080109</td><td class="title">姓名：</td><td>陈晓</td></tr>'
                        f'<tr><td class="title">院系：</td><td>教育学院</td><td class="title">所属班级：</td><td>{box["class_name"]}</td></tr>'
                        '<tr><td class="title">专业：</td><td>小学教育</td><td class="title">年级：</td><td>2023</td></tr>'
                        '</table>'
                    ),
                )
            if "stdElectCourse.action" in url:
                return httpx.Response(200, request=request, text="<html><body>暂无开放选课轮次</body></html>")
            return httpx.Response(404, request=request)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3")
            controller: WebMonitorController = app[CONTROLLER_KEY]
            session = await controller._ensure_session()
            await session._client.aclose()  # type: ignore[union-attr]
            session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)

            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                # Before login, profile refresh is rejected and state.user_profile is None.
                unauth_ref = await client.post("/api/auth/profile/refresh")
                self.assertEqual(unauth_ref.status, 400)
                st0 = await (await client.get("/api/state")).json()
                self.assertIsNone(st0["user_profile"])

                # Complete QR login -> user_profile populated via stdDetail -> innerIndex.
                await client.post("/api/auth/qr/start", json={"provider": "app"})
                done = await (await client.post("/api/auth/qr/status")).json()
                self.assertEqual(done["qr"]["status"], "confirmed")
                profile = done["state"]["user_profile"]
                self.assertIsNotNone(profile)
                self.assertEqual(profile["name"], "陈晓")
                self.assertEqual(profile["student_id"], "2023080109")
                self.assertEqual(profile["class_name"], "2023级小学教育1班")
                self.assertEqual(profile["college"], "教育学院")
                self.assertEqual(profile["major"], "小学教育")
                self.assertEqual(profile["grade"], "2023")

                # Lite state also includes user_profile.
                cat_v = done["state"]["catalog_version"]
                lite = await (await client.get(f"/api/state?lite=1&catalog_version={cat_v}")).json()
                self.assertEqual(lite["user_profile"]["class_name"], "2023级小学教育1班")

                # Manual refresh re-fetches updated profile from EAMS.
                box["class_name"] = "2023级小学教育2班"
                ref_resp = await client.post("/api/auth/profile/refresh")
                self.assertEqual(ref_resp.status, 200)
                ref_json = await ref_resp.json()
                self.assertEqual(ref_json["user_profile"]["class_name"], "2023级小学教育2班")
                self.assertEqual(ref_json["state"]["user_profile"]["class_name"], "2023级小学教育2班")
            finally:
                await client.close()


if __name__ == "__main__":
    unittest.main()
