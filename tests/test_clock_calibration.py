from __future__ import annotations

from email.utils import formatdate
from pathlib import Path
import tempfile
import unittest

import httpx
from aiohttp.test_utils import TestClient, TestServer

from hnfnu_monitor.config import EAMS_HOME_URL, MonitorConfig, load_config
from hnfnu_monitor.http_client import ClockSample, EamsHttpSession, PUBLIC_CLOCK_URL, summarize_clock_samples
from hnfnu_monitor.web import CONTROLLER_KEY, create_app


class ClockCalibrationAlgorithmTests(unittest.TestCase):
    def test_interval_intersection_narrows_integer_date_headers_across_second_boundary(self) -> None:
        # True offset = +140ms (server ahead of local by 0.140s), RTT = 20ms.
        true_offset = 0.140
        samples: list[ClockSample] = []
        for index, t_start in enumerate([1000.10, 1000.35, 1000.60, 1000.82, 1000.90, 1001.08], start=1):
            t_end = t_start + 0.020
            t_gen = (t_start + t_end) / 2.0
            server_epoch = float(int(t_gen + true_offset))
            low_ms = (server_epoch - t_end) * 1000.0
            high_ms = (server_epoch + 1.0 - t_start) * 1000.0
            samples.append(
                ClockSample(
                    index=index,
                    method="HEAD",
                    url=EAMS_HOME_URL,
                    status_code=200,
                    local_start=t_start,
                    local_end=t_end,
                    rtt_ms=20.0,
                    server_date_header=formatdate(server_epoch, usegmt=True),
                    server_epoch=server_epoch,
                    offset_low_ms=low_ms,
                    offset_high_ms=high_ms,
                    midpoint_offset_ms=(low_ms + high_ms) / 2.0,
                )
            )
        summary, annotated = summarize_clock_samples(samples)
        self.assertTrue(summary["calibrated"])
        self.assertTrue(summary["second_boundary_crossed"])
        self.assertEqual(summary["algorithm"], "interval_intersection")
        self.assertEqual(len(annotated), 6)
        self.assertLess(summary["uncertainty_ms"], 80.0)
        self.assertAlmostEqual(summary["offset_ms"], 140.0, delta=60.0)
        self.assertEqual(summary["recommended_lead_ms"], 10.0)

    def test_non_overlapping_intervals_trim_high_rtt_outlier_or_fallback(self) -> None:
        # 3 tight consistent samples + 1 broken shifted high-RTT outlier.
        samples = [
            ClockSample(1, "HEAD", EAMS_HOME_URL, 200, 100.10, 100.12, 20.0, "d", 100.0, -120.0, 900.0, 390.0),
            ClockSample(2, "HEAD", EAMS_HOME_URL, 200, 100.85, 100.87, 20.0, "d", 100.0, -870.0, 150.0, -360.0),
            ClockSample(3, "HEAD", EAMS_HOME_URL, 200, 100.92, 100.94, 20.0, "d", 101.0, 60.0, 1080.0, 570.0),
            ClockSample(4, "HEAD", EAMS_HOME_URL, 200, 101.00, 101.80, 800.0, "d", 103.0, 1200.0, 3000.0, 2100.0),
        ]
        summary, annotated = summarize_clock_samples(samples)
        self.assertEqual(summary["algorithm"], "interval_intersection_trimmed")
        self.assertEqual(summary["used_count"], 3)
        self.assertFalse(annotated[3].used)
        self.assertAlmostEqual(summary["offset_ms"], 105.0, delta=1.0)


class ClockCalibrationSessionAndApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_calibrate_falls_back_from_head_405_to_get_and_rejects_external_url(self) -> None:
        config = MonitorConfig(1, ())
        session = EamsHttpSession(config, Path("profile"))
        methods: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            if request.method == "HEAD":
                return httpx.Response(405, request=request)
            return httpx.Response(200, request=request, headers={"Date": formatdate(usegmt=True)})

        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        try:
            with self.assertRaises(ValueError):
                await session.calibrate_server_clock("https://example.com/", samples=1)

            status = await session.calibrate_server_clock(EAMS_HOME_URL, samples=2, spacing_ms=100)
            self.assertEqual(methods, ["HEAD", "GET", "GET"])
            self.assertTrue(status["calibrated"])
            self.assertEqual(status["sample_count"], 2)
            self.assertEqual(len(status["samples"]), 2)
            self.assertTrue(all(item["method"] == "GET" for item in status["samples"]))

            cleared = session.clear_clock_calibration()
            self.assertFalse(cleared["calibrated"])
            self.assertEqual(cleared["sample_count"], 0)
        finally:
            await session.close()

    async def test_calibrate_tolerates_transient_timeout_and_allows_public_reference_whitelist(self) -> None:
        config = MonitorConfig(1, ())
        session = EamsHttpSession(config, Path("profile"))
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] in {2, 3}:
                raise httpx.ReadTimeout("transient spike", request=request)
            return httpx.Response(200, request=request, headers={"Date": formatdate(usegmt=True)})

        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        try:
            status = await session.calibrate_server_clock(EAMS_HOME_URL, samples=3, spacing_ms=100)
            self.assertTrue(status["calibrated"])
            self.assertEqual(status["sample_count"], 2)
            self.assertEqual(status["failed_count"], 1)
            self.assertEqual(status["source_kind"], "eams")

            ref_status = await session.calibrate_server_clock(PUBLIC_CLOCK_URL, samples=2, spacing_ms=100)
            self.assertTrue(ref_status["calibrated"])
            self.assertEqual(ref_status["source_kind"], "reference")
        finally:
            await session.close()

    async def test_calibrate_error_message_falls_back_when_timeout_exception_has_empty_text(self) -> None:
        config = MonitorConfig(1, ())
        session = EamsHttpSession(config, Path("profile"))

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("", request=request)

        session._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
        try:
            with self.assertRaises(RuntimeError) as ctx:
                await session.calibrate_server_clock(EAMS_HOME_URL, samples=2, spacing_ms=100)
            message = str(ctx.exception)
            self.assertIn("均失败：连接超时 (ConnectTimeout)", message)
            self.assertNotIn("均失败：）", message)

            with self.assertRaises(RuntimeError) as ref_ctx:
                await session.calibrate_server_clock(PUBLIC_CLOCK_URL, samples=1, spacing_ms=100)
            self.assertIn("连接超时 (ConnectTimeout)", str(ref_ctx.exception))
        finally:
            await session.close()

    async def test_clock_page_and_api_endpoints_with_auth_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config_path = root / "courses.json"
            config_path.write_text('{"notifications":{"desktop":false},"courses":[]}', encoding="utf-8")
            app = create_app(config_path, root / "profile", root / "status.sqlite3", access_token="tok123")
            controller = app[CONTROLLER_KEY]

            # Pre-wire mock transport on the HTTP session so calibration does not touch the network.
            session = await controller._ensure_session()
            await session._client.aclose()
            session._client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        302,
                        request=request,
                        headers={"Date": formatdate(usegmt=True), "Location": "/eams/login.action"},
                    )
                ),
                follow_redirects=False,
            )

            server = TestServer(app)
            client = TestClient(server)
            await client.start_server()
            headers = {"X-HNFNU-Monitor-Token": "tok123"}
            try:
                page = await client.get("/clock")
                self.assertEqual(page.status, 200)
                body_html = await page.text()
                self.assertIn("服务端时钟校准", body_html)
                self.assertIn("/api/clock/calibrate", body_html)

                unauthorized = await client.get("/api/clock/state")
                self.assertEqual(unauthorized.status, 401)

                initial = await client.get("/api/clock/state", headers=headers)
                self.assertEqual(initial.status, 200)
                initial_json = await initial.json()
                self.assertFalse(initial_json["clock"]["calibrated"])
                self.assertFalse(initial_json["server_clock_enabled"])
                self.assertGreaterEqual(len(initial_json["targets"]), 1)

                calibrated = await client.post(
                    "/api/clock/calibrate",
                    headers=headers,
                    json={"url": EAMS_HOME_URL, "samples": 3, "spacing_ms": 100},
                )
                self.assertEqual(calibrated.status, 200)
                cal_json = await calibrated.json()
                self.assertTrue(cal_json["clock"]["calibrated"])
                self.assertEqual(cal_json["clock"]["sample_count"], 3)

                saved = await client.put(
                    "/api/clock/settings",
                    headers=headers,
                    json={"server_clock_enabled": True, "scheduled_lead_ms": 25.5},
                )
                self.assertEqual(saved.status, 200)
                saved_json = await saved.json()
                self.assertTrue(saved_json["server_clock_enabled"])
                self.assertEqual(saved_json["scheduled_lead_ms"], 25.5)

                reloaded = load_config(config_path)
                self.assertTrue(reloaded.server_clock_enabled)
                self.assertEqual(reloaded.scheduled_lead_ms, 25.5)

                cleared = await client.post("/api/clock/clear", headers=headers)
                self.assertEqual(cleared.status, 200)
                self.assertFalse((await cleared.json())["clock"]["calibrated"])
            finally:
                await client.close()


if __name__ == "__main__":
    unittest.main()
