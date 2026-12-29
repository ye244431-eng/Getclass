from __future__ import annotations

import asyncio

from dataclasses import replace

from datetime import datetime, timedelta, timezone

import json

import os
import secrets
import sys
import time
import webbrowser
from ipaddress import ip_address
from urllib.parse import quote, urlsplit

from pathlib import Path

import shutil

import tempfile

from typing import Any, Awaitable, Callable

from aiohttp import web

from .config import CourseTarget, EAMS_HOME_URL, MonitorConfig, config_to_dict, load_config, parse_config

from .eams import CourseRow

from .http_client import CoursePageNotReadyError, EamsHttpSession, LoginRequiredError, PUBLIC_CLOCK_URL, summarize_clock_samples

from .monitor import CourseMonitor

from .notifications import Notifier, NotificationEvent

from .storage import StatusRecord, StatusStore
from .sysmetrics import SystemMetricsCollector

def _resolve_static_root() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidate = Path(meipass) / "hnfnu_monitor" / "static"
            if candidate.is_dir():
                return candidate
    return Path(__file__).with_name("static")


STATIC_ROOT = _resolve_static_root()

class WebMonitorController:

    """Coordinates the local browser, polling loop, and dashboard state."""

    def __init__(self, config_path: Path, profile_dir: Path, database: Path) -> None:

        self._config_path = config_path

        self._profile_dir = profile_dir

        self._config: MonitorConfig = load_config(config_path)

        self._store = StatusStore(database)

        self._store.recover_inflight_attempts()
        self._store.cleanup_history(self._config.history_retention_days)

        self._notifier = Notifier(self._config.notifications)

        self._browser: EamsHttpSession | None = None
        self._edge_started = False

        self._monitor: CourseMonitor | None = None

        self._poll_task: asyncio.Task[None] | None = None
        self._snatching = False
        self._poll_wake = asyncio.Event()
        self._direct_targets: set[str] | None = None
        self._consumed_schedule: datetime | None = None
        self._preflight_targets: list[dict] = []
        self._latest: list[StatusRecord] = []

        self._course_catalog: list[CourseRow] = []

        # 目录版本号用于 state 瘦身：只有目录内容真的变了，前端才需要重新拉完整目录。
        # 以时间戳起步，避免浏览器里残留的上一次运行的版本号与本次重启撞号。
        self._catalog_version = int(time.time())
        self._catalog_signature: list[tuple[object, ...]] = []

        self._last_checked_at: str | None = None

        self._last_action = ""

        self._operation_lock = asyncio.Lock()
        self._schedule_task: asyncio.Task[None] | None = None
        self._preflight_ready = False
        self._preflight_checked_at: str | None = None
        self._preflight_detail = "No scheduled preflight has run."
        self._sys_metrics = SystemMetricsCollector(self._http_traffic_stats)
        self._metrics_task: asyncio.Task[None] | None = None

    def start_metrics_sampler(self) -> None:
        if self._metrics_task is None or self._metrics_task.done():
            self._metrics_task = asyncio.create_task(self._metrics_loop(), name="hnfnu-system-metrics")

    async def _metrics_loop(self) -> None:
        try:
            while True:
                try:
                    await asyncio.to_thread(self._sys_metrics.sample, True)
                except Exception:
                    pass
                await asyncio.sleep(self._sys_metrics.SAMPLE_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise

    def _http_traffic_stats(self) -> dict[str, Any]:
        if self._browser is None:
            return {"total_requests": 0, "bytes_sent": 0, "bytes_received": 0}
        return self._browser.request_metrics()

    def system_metrics(self, window_minutes: int = 15) -> dict[str, Any]:
        return self._sys_metrics.payload(window_minutes=window_minutes)

    @property

    def browser_started(self) -> bool:

        if self._edge_started:
            return True
        if self._browser is None:
            return False
        return bool(getattr(self._browser, "_edge_opened", False))

    @property

    def authenticated(self) -> bool:

        if self._browser is None:
            return False
        if hasattr(self._browser, "authenticated"):
            return bool(self._browser.authenticated)
        return bool(getattr(self._browser, "_cookies_loaded", self._browser.ready))

    @property

    def user_profile(self) -> dict[str, str] | None:

        if not self.authenticated or self._browser is None:
            return None
        profile = getattr(self._browser, "user_profile", None)
        return dict(profile) if isinstance(profile, dict) and profile else None

    async def _ensure_user_profile(self, session: object, *, force: bool = False) -> dict[str, str] | None:
        if not hasattr(session, "fetch_user_profile"):
            return None
        existing = getattr(session, "user_profile", None)
        if not force and getattr(session, "_profile_attempted", False):
            return existing
        if (
            not force
            and isinstance(existing, dict)
            and existing.get("name")
            and existing.get("student_id")
            and existing.get("college")
            and existing.get("class_name")
        ):
            return existing
        try:
            return await asyncio.wait_for(session.fetch_user_profile(force=force), timeout=6.0)
        except Exception:
            return getattr(session, "user_profile", None)

    @property

    def session_ready(self) -> bool:

        return self._browser is not None and self._browser.ready

    @property

    def monitoring(self) -> bool:

        return self._poll_task is not None and not self._poll_task.done()

    @property
    def catalog_version(self) -> int:
        return self._catalog_version

    async def start_browser(self) -> str:

        async with self._operation_lock:

            browser = await self._ensure_session()

            await browser.open_login_browser()
            self._edge_started = True

            self._last_action = "Edge 已打开，请完成 EAMS 登录；轮询和选课使用直接 HTTP 请求。"

            return self._last_action

    async def capture_course_page(self) -> str:

        async with self._operation_lock:
            browser = self._require_browser()

            if hasattr(browser, "reset_backoff"):
                browser.reset_backoff()

            synced_from_edge = False
            discovered_note = ""
            discovered_url = False

            async def _sync_and_capture() -> list[CourseRow]:
                nonlocal synced_from_edge, discovered_note, discovered_url
                cookie_source = getattr(browser, "_cookie_source", "")
                cookies_loaded = getattr(browser, "_cookies_loaded", browser.ready)
                if not cookies_loaded or cookie_source in {"", "edge"}:
                    await browser.sync_edge_cookies()
                    synced_from_edge = True
                await self._ensure_user_profile(browser, force=synced_from_edge)
                if not self._config.course_list_url and hasattr(browser, "discover_election_urls"):
                    try:
                        discovered = await browser.discover_election_urls()
                    except CoursePageNotReadyError as discover_err:
                        discovered_note = str(discover_err)
                        return []
                    next_list = str(discovered.get("course_list_url") or "").strip()
                    next_count = str(discovered.get("course_count_url") or "").strip()
                    if next_list:
                        updated = parse_config(
                            config_to_dict(
                                replace(
                                    self._config,
                                    course_list_url=next_list,
                                    course_count_url=next_count or self._config.course_count_url,
                                )
                            )
                        )
                        self._apply_config(updated)
                        discovered_url = True
                rows = await browser.capture_course_page()
                return list(rows) if rows is not None else []

            try:
                rows = await asyncio.wait_for(_sync_and_capture(), timeout=20.0)
            except (TimeoutError, asyncio.TimeoutError) as error:
                raise RuntimeError("同步 EAMS 登录状态超时，请确认已连接校园网并在专用 Edge 中完成登录后重试。") from error

            if discovered_note:
                prefix = "已同步 Edge 登录状态" if synced_from_edge else "当前 EAMS 登录态有效"
                self._last_action = f"{prefix}；{discovered_note}"
            elif rows:
                self._set_catalog(rows)
                if discovered_url:
                    self._last_action = f"已同步 EAMS 登录状态并自动识别选课轮次，已加载 {len(self._course_catalog)} 个教学班。"
                else:
                    self._last_action = f"已同步 EAMS 登录状态并加载 {len(self._course_catalog)} 个教学班。"
            else:
                self._last_action = "EAMS HTTP 会话已连接，现在可以读取课程表或开始监控。"
            if self._monitor is not None:
                self._monitor.clear_unavailable_status()

            self._maybe_restore_schedule_task()
            return self._last_action

    async def connect_http(self, course_list_url: object, course_count_url: object, cookie_header: object) -> str:
        async with self._operation_lock:
            self._clear_preflight()
            config = replace(
                self._config,
                course_list_url=str(course_list_url or "").strip(),
                course_count_url=str(course_count_url or "").strip(),
            )
            validated = parse_config(config_to_dict(config))

            self._apply_config(validated)

            session = await self._ensure_session()
            if hasattr(session, "reset_backoff"):
                session.reset_backoff()

            header = str(cookie_header or "").strip()
            cookie_source = getattr(session, "_cookie_source", "")
            cookies_loaded = getattr(session, "_cookies_loaded", False)

            if header:

                await session.set_cookie_header(header)

                source = "手动粘贴的 Cookie"

            elif cookies_loaded and cookie_source not in {"", "edge"}:

                source_labels = {
                    "direct_login": "网页直登会话",
                    "qr_wechat": "微信扫码会话",
                    "qr_app": "第一师范 APP 扫码会话",
                    "electron_embedded": "内置教务会话",
                    "pasted": "已加载的手动 Cookie 会话",
                }
                source = source_labels.get(cookie_source, f"{cookie_source} 会话")

            else:

                source = f"{await session.sync_edge_cookies()} Edge cookies"

            await self._ensure_user_profile(session)

            if hasattr(session, "warm_selection_context"):
                try:
                    await asyncio.wait_for(
                        session.warm_selection_context(),
                        timeout=min(6.0, max(3.0, self._config.poll_timeout_seconds * 1.5)),
                    )
                except Exception:
                    pass
            if isinstance(session, EamsHttpSession):
                self._set_catalog(await session.read_course_rows(force_catalog_refresh=True))
            else:
                self._set_catalog(await session.read_course_rows())
            if self._monitor is not None:
                self._monitor.clear_unavailable_status()
            self._maybe_restore_schedule_task()
            self._last_action = f"Connected to EAMS over HTTP with {source}; loaded {len(self._course_catalog)} classes."

            return self._last_action

    async def init_direct_login(self, login_url: object = "") -> dict[str, object]:
        async with self._operation_lock:
            session = await self._ensure_session()
            if hasattr(session, "reset_backoff"):
                session.reset_backoff()
            result = await session.init_direct_login(str(login_url or "").strip())
            if result.get("authenticated"):
                self._last_action = "当前 EAMS 会话已处于登录状态。"
            else:
                self._last_action = "已获取 EAMS 登录页，请在当前界面输入账号密码完成登录。"
            return result

    async def refresh_login_captcha(self) -> dict[str, object]:
        async with self._operation_lock:
            session = await self._ensure_session()
            return await session.refresh_login_captcha()

    async def _post_login_bootstrap(
        self,
        session: EamsHttpSession,
        *,
        course_list_url: str = "",
        course_count_url: str = "",
        auto_discover: bool = True,
    ) -> dict[str, object]:
        await self._ensure_user_profile(session)
        discovered: dict[str, object] = {}
        next_list = course_list_url.strip() or self._config.course_list_url
        next_count = course_count_url.strip() or self._config.course_count_url
        if auto_discover and not next_list:
            try:
                discovered = await session.discover_election_urls()
                next_list = str(discovered.get("course_list_url") or "")
                next_count = str(discovered.get("course_count_url") or "")
            except Exception as discover_err:
                discovered = {"discover_note": str(discover_err)}
        if next_list and (next_list != self._config.course_list_url or next_count != self._config.course_count_url):
            updated = parse_config(
                config_to_dict(
                    replace(self._config, course_list_url=next_list, course_count_url=next_count)
                )
            )
            self._apply_config(updated)
        if self._config.course_list_url:
            try:
                await asyncio.wait_for(
                    session.warm_selection_context(),
                    timeout=min(6.0, max(3.0, self._config.poll_timeout_seconds * 1.5)),
                )
            except Exception:
                pass
            try:
                rows = await session.read_course_rows(force_catalog_refresh=True)
                self._set_catalog(rows)
            except Exception as load_err:
                discovered["catalog_note"] = str(load_err)
        if self._monitor is not None:
            self._monitor.clear_unavailable_status()
        self._maybe_restore_schedule_task()
        return discovered

    async def submit_direct_login(
        self,
        username: object,
        password: object,
        captcha: object = "",
        auto_discover: bool = True,
    ) -> dict[str, object]:
        async with self._operation_lock:
            session = await self._ensure_session()
            if hasattr(session, "reset_backoff"):
                session.reset_backoff()
            result = await session.submit_direct_login(
                str(username or ""),
                str(password or ""),
                str(captcha or ""),
            )
            if not result.get("authenticated"):
                return result
            discovered = await self._post_login_bootstrap(session, auto_discover=auto_discover)
            if self._course_catalog:
                self._last_action = f"网页直登 EAMS 成功，已加载 {len(self._course_catalog)} 个教学班。"
            elif discovered.get("discover_note"):
                self._last_action = f"网页直登 EAMS 成功；{discovered['discover_note']}"
            else:
                self._last_action = "网页直登 EAMS 成功，请确认选课列表地址后加载课程表。"
            return {**result, "discovered": discovered}

    async def start_qr_login(self, provider: object = "wechat", login_url: object = "") -> dict[str, object]:
        async with self._operation_lock:
            session = await self._ensure_session()
            if hasattr(session, "reset_backoff"):
                session.reset_backoff()
            result = await session.start_qr_login(str(provider or "wechat"), str(login_url or ""))
            discovered: dict[str, object] = {}
            if result.get("authenticated"):
                discovered = await self._post_login_bootstrap(session, auto_discover=True)
                self._last_action = f"当前已处于 EAMS 登录态，已加载 {len(self._course_catalog)} 个教学班。"
            else:
                self._last_action = str(result.get("message") or "二维码已生成，请扫码登录。")
            return {**result, "discovered": discovered}

    async def poll_qr_login(self) -> dict[str, object]:
        async with self._operation_lock:
            session = await self._ensure_session()
            result = await session.poll_qr_login()
            discovered: dict[str, object] = {}
            if result.get("status") == "confirmed" and result.get("authenticated"):
                discovered = await self._post_login_bootstrap(session, auto_discover=True)
                if self._course_catalog:
                    self._last_action = f"扫码登录 EAMS 成功，已加载 {len(self._course_catalog)} 个教学班。"
                elif discovered.get("discover_note"):
                    self._last_action = f"扫码登录 EAMS 成功；{discovered['discover_note']}"
                else:
                    self._last_action = "扫码登录 EAMS 成功。"
            return {**result, "discovered": discovered}

    async def cancel_qr_login(self) -> dict[str, object]:
        if self._browser is not None and hasattr(self._browser, "cancel_qr_login"):
            self._browser.cancel_qr_login()
        return {"status": "idle", "message": "已取消扫码登录。"}

    async def refresh_user_profile(self) -> dict[str, object]:
        async with self._operation_lock:
            if not self.authenticated or self._browser is None:
                raise RuntimeError("请先登录 EAMS 后再刷新个人信息。")
            profile = await self._ensure_user_profile(self._browser, force=True)
            if profile:
                parts = [profile.get("name", ""), profile.get("student_id", ""), profile.get("college", ""), profile.get("class_name", "")]
                summary = " · ".join(item for item in parts if item)
                self._last_action = f"已刷新个人信息：{summary}" if summary else "已刷新个人信息。"
            else:
                self._last_action = "当前未能从教务系统读取到学籍详细信息，请确认会话有效后重试。"
            return {"user_profile": profile, "message": self._last_action}

    async def sync_embedded_session(
        self,
        cookie_header: object,
        course_list_url: object = "",
        course_count_url: object = "",
        auto_discover: bool = True,
        cookies: object = None,
    ) -> dict[str, object]:
        async with self._operation_lock:
            session = await self._ensure_session()
            if hasattr(session, "reset_backoff"):
                session.reset_backoff()
            cookie_list = cookies if isinstance(cookies, list) and cookies else None
            header = str(cookie_header or "").strip()
            if not cookie_list and not header:
                raise ValueError("内置教务页面尚未检测到 EAMS 登录 Cookie，请先在内置页面完成登录。")
            if cookie_list is not None and hasattr(session, "set_cookies"):
                await session.set_cookies(cookie_list, source="electron_embedded")
            else:
                await session.set_cookie_header(header, source="electron_embedded")
            discovered = await self._post_login_bootstrap(
                session,
                course_list_url=str(course_list_url or ""),
                course_count_url=str(course_count_url or ""),
                auto_discover=auto_discover,
            )
            if self._course_catalog:
                self._last_action = f"已从内置教务页同步登录态，并加载 {len(self._course_catalog)} 个教学班。"
            elif discovered.get("discover_note"):
                self._last_action = f"已从内置教务页同步登录态；{discovered['discover_note']}"
            else:
                self._last_action = "已从内置教务页同步 EAMS 会话，现在可自动识别轮次或读取课程表。"
            return {"discovered": discovered}

    async def discover_http_urls(self, profile_id: object = "", cookie_header: object = "") -> dict[str, object]:
        async with self._operation_lock:
            session = await self._ensure_session()
            header = str(cookie_header or "").strip()
            if header:
                await session.set_cookie_header(header)
            elif not session._cookies_loaded:
                await session.sync_edge_cookies()
            discovered = await session.discover_election_urls(profile_id=str(profile_id or "").strip())
            self._last_action = (
                f"已自动识别选课轮次（profileId={discovered.get('profile_id') or '-'}），"
                "已填入课程列表与人数查询地址，请点击「连接会话」。"
            )
            return discovered

    async def check_once(self, trigger_actions: bool = False) -> list[StatusRecord]:

        self._require_browser()

        async with self._operation_lock:

            monitor = self._require_monitor()

            records = await monitor.check_once(trigger_actions=trigger_actions, background_verify=trigger_actions)

            self._set_catalog(monitor.last_rows)

            self._latest = records

            self._last_checked_at = datetime.now(timezone.utc).isoformat()

            return records

    async def refresh_course_catalog(self) -> str:

        browser = self._require_browser()

        async with self._operation_lock:

            if isinstance(browser, EamsHttpSession):
                self._set_catalog(await browser.read_course_rows(force_catalog_refresh=True))
            else:
                self._set_catalog(await browser.read_course_rows())

        self._last_action = f"已从当前 EAMS 课程表读取 {len(self._course_catalog)} 个教学班。"

        print(self._last_action)

        return self._last_action

    async def start_monitoring(self) -> str:
        if not self.session_ready:
            raise RuntimeError("Connect the EAMS HTTP session before starting monitoring.")
        if self.monitoring:
            self._snatching = False
            self._direct_targets = None
            self._require_monitor().pause_automatic_submissions()
            self._restore_scheduler_interval()
            self._last_action = "已切换为仅监控空位，不会自动提交选课。"
            return self._last_action
        self._snatching = False
        self._restore_scheduler_interval()
        self._require_monitor().start_background_tasks()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="hnfnu-course-monitor")
        self._last_action = "空位监控已开始；只检查余量，不会自动提交选课。"
        return self._last_action

    async def start_snatching(self, require_preflight: bool = False, direct_submit: bool = False) -> str:
        if not self.session_ready:
            raise RuntimeError("请先连接 EAMS HTTP 会话，再开始抢课。")
        if not any(course.enabled and course.auto_click for course in self._config.courses):
            raise ValueError("没有已授权自动选课的课程；请勾选“允许自动选课”后加入监控。")
        if require_preflight and not self._preflight_ready:
            raise RuntimeError("定时预检未通过；请重新连接 EAMS 后再安排抢课。")
        monitor = self._require_monitor()
        eligible = tuple(course.course_serial for course in self._config.courses if course.enabled)
        if not require_preflight:
            await monitor.reconcile_incomplete_attempts(eligible)
        monitor.arm_camping()
        self._snatching = True
        self._sync_scheduler_interval(monitor)
        if direct_submit:
            self._direct_targets = {t["course_serial"] for t in self._preflight_targets if t["ready"]}
        self._poll_wake.set()
        if not self.monitoring:
            self._poll_task = asyncio.create_task(self._poll_loop(), name="hnfnu-course-snatcher")
        self._last_action = (
            "已启动正点直打和持续蹲课。"
            if direct_submit
            else "蹲课已开始，持续检查余量并按优先级处理已授权课程。"
        )
        return self._last_action

    def _sync_scheduler_interval(self, monitor: CourseMonitor) -> None:
        if isinstance(self._browser, EamsHttpSession):
            target_interval = self._browser._effective_request_interval(self._config)
            if self._snatching and self._config.camping_poll_interval_seconds is not None:
                target_interval = min(target_interval, self._config.camping_poll_interval_seconds)
            if monitor.burst_active:
                target_interval = min(target_interval, self._config.burst_poll_interval_seconds)
            self._browser._scheduler.interval = target_interval

    def _restore_scheduler_interval(self) -> None:
        if isinstance(self._browser, EamsHttpSession):
            self._browser._scheduler.interval = self._browser._effective_request_interval(self._config)

    def _maybe_restore_schedule_task(self) -> None:
        when = self._config.scheduled_start_at
        if when and when > datetime.now(timezone.utc) and self.session_ready and (self._schedule_task is None or self._schedule_task.done()):
            self._schedule_task = asyncio.create_task(self._scheduled_start(when), name="hnfnu-course-schedule")

    async def schedule_monitoring(self, start_at: object, direct_submit: object = None) -> str:
        from .config import _aware_datetime
        if not self.session_ready:
            raise RuntimeError("请先连接 EAMS HTTP 会话，再设置定时抢课。")
        when = _aware_datetime(start_at, "scheduled_start_at")
        if when <= datetime.now(timezone.utc):
            raise ValueError("定时开始时间必须晚于当前时间。")
        await self.cancel_schedule()
        updated = replace(self._config, scheduled_start_at=when)
        if isinstance(direct_submit, bool):
            updated = replace(updated, scheduled_direct_submit=direct_submit)
        self._apply_config(updated)
        self._clear_preflight()
        self._schedule_task = asyncio.create_task(self._scheduled_start(when), name="hnfnu-course-schedule")
        mode_note = "（正点直打模式）" if self._config.scheduled_direct_submit else ""
        self._last_action = f"已安排在 {when.astimezone().isoformat(timespec='minutes')} 自动开始抢课{mode_note}。"
        return self._last_action

    async def cancel_schedule(self) -> str:
        task = self._schedule_task
        self._schedule_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._config.scheduled_start_at is not None:
            self._apply_config(replace(self._config, scheduled_start_at=None))
        self._last_action = "定时抢课已取消。"
        return self._last_action

    def _clear_preflight(self) -> None:
        self._preflight_ready = False
        self._preflight_targets = []
        self._preflight_checked_at = None
        self._preflight_detail = "No scheduled preflight has run."

    def _seconds_to_fire(self, when: datetime) -> float:
        offset = self._require_browser().server_offset_seconds if self._config.server_clock_enabled else 0.0
        return (when - datetime.now(when.tzinfo)).total_seconds() - offset - self._config.scheduled_lead_ms / 1000

    def _finish_schedule(self) -> None:
        when = self._consumed_schedule
        if when is not None and when == self._config.scheduled_start_at:
            self._apply_config(replace(self._config, scheduled_start_at=None))
        self._consumed_schedule = None

    async def _warm_before_start(self, browser: EamsHttpSession, budget: float) -> None:
        if budget <= 0:
            return
        try:
            if self._config.server_clock_enabled:
                await asyncio.wait_for(browser.calibrate_server_clock(samples=5, spacing_ms=180), budget)
            else:
                rows = await asyncio.wait_for(browser.read_course_rows(), budget)
                if self._preflight_ready:
                    self._set_catalog(rows)
                    self._preflight_targets = self._require_monitor().preflight_targets(rows)
        except LoginRequiredError:
            self._preflight_ready = False
            self._preflight_detail = "预热时会话已失效，请重新登录。"
        except Exception as error:
            self._preflight_detail += f" 预热未完成（{type(error).__name__}）。"

    async def _scheduled_start(self, when: datetime) -> None:
        try:
            keepalive_interval = self._config.session_keepalive_interval_seconds
            while True:
                remaining_to_preflight = self._seconds_to_fire(when) - self._config.scheduled_preflight_seconds
                if remaining_to_preflight <= 0:
                    break
                if keepalive_interval > 0 and remaining_to_preflight > keepalive_interval:
                    await asyncio.sleep(keepalive_interval)
                    browser = self._browser
                    if isinstance(browser, EamsHttpSession) and browser.ready:
                        try:
                            await asyncio.wait_for(browser.keepalive(), max(0.1, self._seconds_to_fire(when) - self._config.scheduled_preflight_seconds))
                        except Exception as error:
                            self._last_action = f"定时等待期间会话保活失败：{error}"
                            await self._notifier.emit(NotificationEvent("session_lost", "", "LOGIN_REQUIRED", self._last_action))
                else:
                    await asyncio.sleep(remaining_to_preflight)
                    break

            self._clear_preflight()
            grace = self._config.preflight_final_grace_seconds
            remaining = self._seconds_to_fire(when)
            try:
                await asyncio.wait_for(self._scheduled_preflight(), max(0, remaining - min(grace, remaining / 2)))
            except asyncio.TimeoutError:
                self._preflight_checked_at = datetime.now(timezone.utc).isoformat()
                self._preflight_detail = "预检超时，已取消自动提交。"
                self._preflight_ready = False

            browser = self._require_browser()
            remaining = self._seconds_to_fire(when)
            if self._preflight_ready and isinstance(browser, EamsHttpSession) and remaining > 12:
                await asyncio.sleep(remaining - 10)
                await self._warm_before_start(browser, self._seconds_to_fire(when) - grace)

            await asyncio.sleep(max(0, self._seconds_to_fire(when)))
            self._require_monitor().performance.add("trigger", -1000 * self._seconds_to_fire(when))
            self._schedule_task = None
            self._consumed_schedule = when
            if not self._preflight_ready:
                self._finish_schedule()
                self._last_action = f"定时抢课未启动，{self._preflight_detail}"
                await self._notifier.emit(NotificationEvent("scheduled_preflight_failed", "", "ERROR", self._last_action))
                if self._config.degrade_mode == "monitor_only" and self.session_ready:
                    await self.start_monitoring()
                return
            await self.start_snatching(require_preflight=True, direct_submit=self._config.scheduled_direct_submit)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._schedule_task = None
            self._finish_schedule()
            self._last_action = f"定时启动失败，{error}"
            await self._notifier.emit(NotificationEvent("scheduled_preflight_failed", "", "ERROR", self._last_action))

    async def _scheduled_preflight(self) -> None:
        for number in range(self._config.preflight_max_attempts):
            await self._scheduled_preflight_once()
            if self._preflight_ready:
                return
            when = self._config.scheduled_start_at
            if when and self._seconds_to_fire(when) <= self._config.preflight_retry_interval_seconds + self._config.preflight_final_grace_seconds:
                return
            if number + 1 < self._config.preflight_max_attempts:
                await asyncio.sleep(self._config.preflight_retry_interval_seconds)

    async def preflight_now(self) -> str:
        if not self.session_ready:
            raise RuntimeError("请先连接会话。")
        if self._schedule_task or self._snatching:
            raise RuntimeError("定时任务或蹲课运行中，请查看自动预检结果。")
        await self._scheduled_preflight_once()
        return self._preflight_detail

    async def _scheduled_preflight_once(self) -> None:
        self._clear_preflight()
        self._preflight_checked_at = datetime.now(timezone.utc).isoformat()
        try:
            async with self._operation_lock:
                config = self._config
                browser = self._require_browser()
                if not browser.ready and getattr(browser, "_cookie_source", "") in {"", "edge"}:
                    await browser.sync_edge_cookies()
                if isinstance(browser, EamsHttpSession):
                    if not await browser.warm_selection_context():
                        raise RuntimeError("无法初始化选课会话。")
                    rows = await browser.read_course_rows(force_catalog_refresh=True)
                else:
                    rows = await browser.read_course_rows()
                monitor = self._require_monitor()
                await monitor.reconcile_incomplete_attempts(tuple(t.course_serial for t in config.courses if t.enabled))
                if config is not self._config:
                    raise RuntimeError("预检期间配置已变更。")
                self._set_catalog(rows)
                self._preflight_targets = monitor.preflight_targets(rows)
                authorized = [t for t in self._preflight_targets if t["authorized"]]
                ready = sum(t["ready"] for t in authorized)
                if not authorized and config.scheduled_start_at:
                    raise RuntimeError("没有授权自动提交的目标。")
                if config.scheduled_direct_submit and not ready:
                    raise RuntimeError("没有可直接提交的目标，请检查下方逐门预检结果。")
                self._preflight_ready = True
                self._preflight_detail = f"会话和目录正常，{ready}/{len(authorized)} 门授权课程可直接提交。"
        except Exception as error:
            self._preflight_detail = f"预检失败，{error}"
        self._last_action = self._preflight_detail

    async def _poll_loop(self) -> None:

        try:

            while True:
                started = time.monotonic()
                self._poll_wake.clear()
                monitor = self._require_monitor()
                scheduled = self._consumed_schedule
                direct = self._direct_targets
                self._direct_targets = None
                try:
                    if self._snatching and direct is not None:
                        async with self._operation_lock:
                            await monitor.trigger_direct_submissions(eligible=direct, background_verify=True)
                    else:
                        await self.check_once(trigger_actions=self._snatching)
                finally:
                    if scheduled is not None and scheduled == self._consumed_schedule:
                        self._finish_schedule()
                if direct is not None:
                    continue

                delay = monitor.effective_poll_interval_seconds
                delay = max(0.0, delay - (time.monotonic() - started))
                self._sync_scheduler_interval(monitor)

                monitor.next_check_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()

                try:
                    await asyncio.wait_for(self._poll_wake.wait(), delay)
                except asyncio.TimeoutError:
                    pass

        except asyncio.CancelledError:

            raise

        except Exception as error:

            self._snatching = False
            self._require_monitor().pause_automatic_submissions()
            self._last_action = f"Monitoring stopped after an error: {error}"

            print(self._last_action)

    async def stop_monitoring(self) -> str:

        task = self._poll_task

        if task is None or task.done():

            return "Monitoring is not running."

        self._snatching = False
        self._direct_targets = None
        self._require_monitor().pause_automatic_submissions()
        task.cancel()

        try:

            await task

        except asyncio.CancelledError:

            pass

        self._poll_task = None
        self._finish_schedule()
        self._snatching = False
        self._restore_scheduler_interval()
        self._last_action = "监控已停止。"

        return self._last_action

    async def focus_course(self, course_serial: str) -> str:

        await self._require_browser().focus_course(course_serial)

        self._last_action = f"Opened the EAMS course list for {course_serial}."

        self._store.record_event(course_serial, "ROW_OPENED", self._last_action)

        return self._last_action

    async def verify_course(self, course_serial: str) -> str:

        result = await self._require_monitor().verify_selection(course_serial)
        self._notifier.acknowledge(course_serial)

        self._last_action = result.detail

        return result.detail

    async def retry_course(self, course_serial: str) -> str:

        result = await self._require_monitor().retry_selection(course_serial)

        self._last_action = result.detail

        return result.detail

    async def abandon_course(self, course_serial: str) -> str:
        if self._monitor is not None:
            async with self._monitor._selection_lock(course_serial):
                attempt = self._store.abandon_attempt(course_serial)
        else:
            async with self._operation_lock:
                attempt = self._store.abandon_attempt(course_serial)
        self._notifier.acknowledge(course_serial)
        self._last_action = attempt.detail
        return attempt.detail

    async def acknowledge_alerts(self) -> str:
        self._notifier.acknowledge()
        return "已确认提醒。"

    def _clock_targets(self) -> list[dict[str, str]]:
        targets: list[dict[str, str]] = [
            {"id": "home", "label": "EAMS 首页（免登录探测）", "url": EAMS_HOME_URL},
        ]
        if self._config.course_count_url:
            targets.append({"id": "count", "label": "人数查询接口（queryStdCount）", "url": self._config.course_count_url})
        if self._config.course_list_url:
            targets.append({"id": "list", "label": "课程列表接口（data.action）", "url": self._config.course_list_url})
        targets.append({"id": "public_bj", "label": "标准北京时间（公网参考，教务网不可达时可用）", "url": PUBLIC_CLOCK_URL})
        return targets

    def clock_state(self) -> dict[str, Any]:
        if self._browser is not None:
            clock = self._browser.clock_status()
        else:
            empty = summarize_clock_samples([])[0]
            clock = {
                **empty,
                "active_offset_seconds": 0.0,
                "active_offset_ms": 0.0,
                "passive_sample_count": 0,
                "passive_offset_ms": None,
                "updated_at": None,
                "target_url": "",
                "samples": [],
            }
        return {
            "clock": clock,
            "server_clock_enabled": self._config.server_clock_enabled,
            "scheduled_lead_ms": self._config.scheduled_lead_ms,
            "scheduled_start_at": self._config.scheduled_start_at.isoformat() if self._config.scheduled_start_at else None,
            "session_ready": self.session_ready,
            "monitoring": self.monitoring,
            "snatching": self.monitoring and self._snatching,
            "targets": self._clock_targets(),
            "local_now_ms": int(time.time() * 1000),
            "request_metrics": self._browser.request_metrics() if self._browser else {},
        }

    async def calibrate_clock(
        self,
        url: object = "",
        samples: object = 8,
        spacing_ms: object = 220,
    ) -> dict[str, Any]:
        session = await self._ensure_session()
        target_url = str(url or "").strip()
        try:
            sample_count = int(samples) if samples is not None else 8
            spacing = int(spacing_ms) if spacing_ms is not None else 220
        except (TypeError, ValueError) as error:
            raise ValueError("采样次数和间隔必须是整数。") from error
        if not 1 <= sample_count <= 15:
            raise ValueError("采样次数需在 1 到 15 之间。")
        if not 100 <= spacing <= 2000:
            raise ValueError("采样间隔需在 100 到 2000 毫秒之间。")
        result = await session.calibrate_server_clock(target_url, samples=sample_count, spacing_ms=spacing)
        offset_ms = result["offset_ms"]
        uncertainty_ms = result["uncertainty_ms"]
        source_label = "标准北京时间参考" if result.get("source_kind") == "reference" else "EAMS 服务端"
        failed_note = f"（跳过 {result['failed_count']} 次超时样本）" if result.get("failed_count") else ""
        self._last_action = f"{source_label}时钟校准完成：偏差 {offset_ms:+.1f} ms（±{uncertainty_ms:.1f} ms）{failed_note}。"
        return self.clock_state()

    async def clear_clock(self) -> dict[str, Any]:
        if self._browser is not None:
            self._browser.clear_clock_calibration()
        self._last_action = "已清空服务端时钟校准样本。"
        return self.clock_state()

    def save_clock_settings(self, server_clock_enabled: object, scheduled_lead_ms: object) -> dict[str, Any]:
        if not isinstance(server_clock_enabled, bool):
            raise ValueError("server_clock_enabled 必须是布尔值。")
        try:
            lead = float(scheduled_lead_ms)
        except (TypeError, ValueError) as error:
            raise ValueError("scheduled_lead_ms 必须是数字。") from error
        if lead < 0 or lead > 5000:
            raise ValueError("提前触发毫秒数需在 0 到 5000 之间。")
        updated = parse_config(
            {
                **config_to_dict(self._config),
                "server_clock_enabled": server_clock_enabled,
                "scheduled_lead_ms": round(lead, 1),
            }
        )
        self._apply_config(updated)
        mode_text = "已开启" if server_clock_enabled else "已关闭"
        self._last_action = f"时钟校准配置已保存：{mode_text}服务端时钟校准，提前量 {updated.scheduled_lead_ms:.1f} ms。"
        return self.clock_state()

    def state(self, lite: bool = False) -> dict[str, Any]:
        """Build the dashboard payload.

        ``lite`` responses omit the course catalog, the full config and the history
        timeline so that the 2s refresh loop used while camping stays small; the
        frontend keeps its last known copy of those fields and only re-reads them
        when ``catalog_version`` changes.
        """

        latest = {record.course_serial: _record_json(record) for record in self._latest}

        monitor = self._monitor

        enabled_serials = tuple(course.course_serial for course in self._config.courses if course.enabled)

        payload: dict[str, Any] = {

            "browser_started": self.browser_started,

            "authenticated": self.authenticated,

            "session_ready": self.session_ready,

            "monitoring": self.monitoring,
            "snatching": self.monitoring and self._snatching,
            "camping": self.monitoring and self._snatching,
            "scheduled_start_at": self._config.scheduled_start_at.isoformat() if self._config.scheduled_start_at else None,
            "last_checked_at": self._last_checked_at,

            "last_action": self._last_action,

            "catalog_version": self._catalog_version,

            "target_count": len(enabled_serials),

            "latest": latest,

            "selection_attempts": self._store.recent_selection_attempts(),
            "selection_reservations": self._store.selection_reservation_summary(
                self._config.max_successful_selections,
                enabled_serials,
            ),
            "successful_selection_count": self._store.successful_selection_count(enabled_serials),
            "max_successful_selections": self._config.max_successful_selections,
            "scheduled_preflight": {
                "ready": self._preflight_ready,
                "checked_at": self._preflight_checked_at,
                "detail": self._preflight_detail,
                "targets": self._preflight_targets,
            },
            "fast_polling": monitor.fast_polling if monitor is not None else self._config.is_fast_polling(datetime.now(timezone.utc)),

            "effective_poll_interval_seconds": monitor.effective_poll_interval_seconds if monitor is not None else self._config.poll_delay(datetime.now(timezone.utc)),

            "next_check_at": monitor.next_check_at if monitor is not None else None,

            "webhook_configured": self._notifier.webhook_configured,

            "last_notification_error": self._notifier.last_error,
            "critical_alerts": self._notifier.pending_critical,
            "quota_policy": self._config.quota_policy,
            "burst_active": monitor.burst_active if monitor else False,
            "request_metrics": self._browser.request_metrics() if self._browser else {},
            "selection_metrics": monitor.metrics if monitor else {},
            "performance": monitor.performance.snapshot() if monitor else {},
            "waiting": monitor.waiting if monitor else {},
            "started_at": self._sys_metrics.started_at_iso,
            "cookie_source": getattr(self._browser, "_cookie_source", "") if self._browser else "",
            "user_profile": self.user_profile,

        }

        if lite:
            # 只带渲染监控表格必需的配置片段，完整配置仍由全量响应下发。
            payload["config"] = {
                "courses": [
                    {
                        "course_serial": course.course_serial,
                        "note": course.note,
                        "enabled": course.enabled,
                        "priority": course.priority,
                        "auto_click": course.auto_click,
                    }
                    for course in self._config.courses
                ],
                "course_list_url": self._config.course_list_url,
                "course_count_url": self._config.course_count_url,
            }
            return payload

        payload["config"] = config_to_dict(self._config)
        payload["catalog"] = [_course_row_json(row) for row in self._course_catalog]
        payload["history"] = self.history(limit=12)
        payload["history_total"] = self.history_count()
        return payload

    def _set_catalog(self, rows: list[CourseRow]) -> None:
        """Store the course catalog and bump its version when the catalog identity changes.

        Seat counters move on every poll, so they are intentionally excluded from the
        signature: including them would invalidate the lite state on every tick.
        """

        catalog = list(rows or [])
        signature = [(row.course_serial, row.course_code, row.course_name, row.capacity, row.elected) for row in catalog]
        if signature != self._catalog_signature:
            self._catalog_signature = signature
            self._catalog_version += 1
        self._course_catalog = catalog

    def history(self, limit: int = 12, offset: int = 0, course_serial: str | None = None) -> list[dict[str, object]]:
        return self._store.recent_history(limit=limit, offset=offset, course_serial=course_serial)

    def history_count(self, course_serial: str | None = None) -> int:
        return self._store.count_history(course_serial)

    def save_config(self, raw: object) -> MonitorConfig:
        previous_schedule = self._config.scheduled_start_at
        config = parse_config(raw)

        self._apply_config(config)

        if config.scheduled_start_at != previous_schedule:
            task = self._schedule_task
            self._schedule_task = None
            if task is not None and not task.done():
                task.cancel()
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                self._maybe_restore_schedule_task()

        self._last_action = "课程配置已保存。"

        return config

    def add_targets(self, raw_serials: object, auto_click: object) -> str:
        if not isinstance(raw_serials, list):

            raise ValueError("course_serials must be an array.")

        serials = list(dict.fromkeys(str(value).strip() for value in raw_serials if str(value).strip()))

        if not serials:

            raise ValueError("请至少选择一个教学班。")

        catalog = {row.course_serial: row for row in self._course_catalog}

        unknown = [serial for serial in serials if serial not in catalog]

        if unknown:

            raise ValueError("请先刷新当前课程表，再添加选中的教学班。")

        existing = {course.course_serial for course in self._config.courses}

        additions = [serial for serial in serials if serial not in existing]

        if not additions:

            return "选中的教学班都已在监控中。"

        next_priority = max((course.priority for course in self._config.courses), default=0)

        courses = list(self._config.courses)

        for serial in additions:

            row = catalog[serial]

            next_priority = min(next_priority + 1, 9)

            courses.append(

                CourseTarget(

                    course_serial=serial,

                    note=row.course_name[:200],

                    enabled=True,

                    priority=next_priority,

                    auto_click=auto_click is True,

                )

            )

        self._apply_config(replace(self._config, courses=tuple(courses)))

        mode = "已启用自动选课" if auto_click is True else "用于监控"

        self._last_action = f"Added {len(additions)} teaching class(es) {mode}."

        return self._last_action

    async def remove_target(self, course_serial: str) -> str:
        serial = str(course_serial or "").strip()
        courses = [course for course in self._config.courses if course.course_serial != serial]
        if len(courses) == len(self._config.courses):
            raise ValueError("监控列表中没有该教学班。")
        # 删除后压缩优先级，保持剩余课程的相对顺序，避免出现 6、7、8 这样的断档。
        courses.sort(key=lambda course: course.priority)
        courses = [replace(course, priority=min(index + 1, 9)) for index, course in enumerate(courses)]
        self._apply_config(replace(self._config, courses=tuple(courses)))
        self._last_action = f"已从监控列表删除 {serial}。"
        return self._last_action

    def _apply_config(self, config: MonitorConfig) -> None:

        _write_config_atomic(self._config_path, config_to_dict(config))
        if replace(config, scheduled_start_at=None) != replace(self._config, scheduled_start_at=None):
            self._clear_preflight()
        self._config = config
        self._catalog_version += 1

        self._notifier.update_config(config.notifications)

        if self._browser is not None:

            self._browser.update_config(config)

        if self._monitor is not None:

            self._monitor.update_config(config)

    async def close(self) -> None:
        if self._metrics_task is not None and not self._metrics_task.done():
            self._metrics_task.cancel()
            try:
                await self._metrics_task
            except asyncio.CancelledError:
                pass
        self._metrics_task = None
        await self.stop_monitoring()
        await self.cancel_schedule()
        if self._monitor is not None:
            await self._monitor.close()
        if self._browser is not None:

            await self._browser.close()

            self._browser = None
        self._edge_started = False

        await self._notifier.close()

        self._store.close()

    async def _ensure_session(self) -> EamsHttpSession:

        if self._browser is None:

            self._browser = EamsHttpSession(self._config, self._profile_dir)

            await self._browser.start()

            self._monitor = CourseMonitor(self._config, self._browser, self._store, notifier=self._notifier)

        return self._browser

    def _require_browser(self) -> EamsHttpSession:

        if self._browser is None:

            raise RuntimeError("请先打开 EAMS 或连接 HTTP 会话。")

        return self._browser

    def _require_monitor(self) -> CourseMonitor:

        if self._monitor is None:

            raise RuntimeError("请先打开 EAMS 或连接 HTTP 会话。")

        return self._monitor

CONTROLLER_KEY = web.AppKey("controller", WebMonitorController)


def _record_json(record: StatusRecord) -> dict[str, object]:

    return {"course_serial": record.course_serial, "status": record.status, "selected": record.selected, "capacity": record.capacity, "detail": record.detail}

def _course_row_json(row: CourseRow) -> dict[str, object]:

    return {

        "course_serial": row.course_serial,

        "course_code": row.course_code,

        "course_name": row.course_name,

        "selected": row.selected if row.counts_known else None,
        "capacity": row.capacity if row.counts_known else None,
        "counts_known": row.counts_known,

        "available": row.available,

        "lesson_id": row.lesson_id,

        "elected": row.elected,
        "credits": row.credits,
        "time_slots": row.time_slots,

    }

def _write_config_atomic(path: Path, serialized: dict[str, object]) -> None:

    path.parent.mkdir(parents=True, exist_ok=True)

    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)

    temporary = Path(temporary_name)

    try:

        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:

            json.dump(serialized, stream, ensure_ascii=False, indent=2)

            stream.write("\n")

            stream.flush()

            os.fsync(stream.fileno())

        if path.exists():

            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))

        os.replace(temporary, path)

    finally:

        if temporary.exists():

            temporary.unlink()

async def _json_action(request: web.Request, action: Callable[[], Awaitable[str]]) -> web.Response:

    try:

        message = await action()

        return web.json_response({"message": message, "state": request.app[CONTROLLER_KEY].state()})

    except (ValueError, RuntimeError, LookupError, TypeError) as error:

        return web.json_response({"error": str(error)}, status=400)

    except Exception as error:

        return web.json_response({"error": f"服务器内部错误：{error}"}, status=500)

async def get_state(request: web.Request) -> web.Response:

    controller: WebMonitorController = request.app[CONTROLLER_KEY]

    if request.query.get("lite") not in {"1", "true", "yes"}:
        return web.json_response(controller.state())

    # 前端带上它已知的目录版本号；版本一致就只回变动字段，目录与配置不必重传。
    try:
        known_version = int(request.query.get("catalog_version", ""))
    except (TypeError, ValueError):
        known_version = None
    if known_version is not None and known_version == controller.catalog_version:
        return web.json_response(controller.state(lite=True))
    return web.json_response(controller.state())


async def get_history(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        limit = max(1, min(int(request.query.get("limit", 12)), 200))
        offset = max(0, int(request.query.get("offset", 0)))
    except (TypeError, ValueError):
        return web.json_response({"error": "limit and offset must be integers."}, status=400)
    course_serial = (request.query.get("course_serial") or "").strip() or None
    items = controller.history(limit=limit, offset=offset, course_serial=course_serial)
    total = controller.history_count(course_serial=course_serial)
    return web.json_response(
        {"items": items, "total": total, "offset": offset, "has_more": offset + len(items) < total}
    )

async def index(_: web.Request) -> web.FileResponse:

    return web.FileResponse(STATIC_ROOT / "index_utf8.html")

async def clock_page(_: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_ROOT / "clock.html")

async def legacy_index(_: web.Request) -> web.Response:
    raise web.HTTPFound("/")

def _is_loopback_host(host: str) -> bool:
    normalized = host.strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ip_address(normalized).is_loopback
    except ValueError:
        return False

def _access_control(token: str) -> web.middleware:
    @web.middleware
    async def middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        if not token:
            return await handler(request)
        # 页面骨架与静态资源不含任何数据，且 fragment 形式的令牌（#token=...）根本不会
        # 发送到服务端，因此这里放行；所有 /api/ 接口仍然强制校验请求头里的令牌。
        # 旧的 ?token=... 链接仍可用：前端脚本会从查询串读取并转存到 sessionStorage。
        if request.method in {"GET", "HEAD"} and not request.path.startswith("/api/"):
            return await handler(request)
        supplied = request.headers.get("X-HNFNU-Monitor-Token", "")
        if not secrets.compare_digest(supplied, token):
            raise web.HTTPUnauthorized(text="A valid X-HNFNU-Monitor-Token is required.")
        return await handler(request)

    return middleware


SECURITY_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; "
        "form-action 'self'"
    ),
}

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _security_headers() -> web.middleware:
    @web.middleware
    async def middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        try:
            response = await handler(request)
        except web.HTTPException as error:
            # 让 401/404/重定向等响应也带上安全头，避免"出错时裸奔"。
            for name, value in SECURITY_HEADERS.items():
                error.headers.setdefault(name, value)
            raise
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    return middleware


def _origin_allowed(request: web.Request) -> bool:
    """Same-origin check for state-changing requests (CSRF guard).

    Browsers always attach ``Origin`` to cross-site POST/PUT/DELETE, so rejecting a
    mismatching or ``null`` origin closes the "any web page drives the local
    curriculum picker" hole. Requests without the header (curl, unit tests, same
    origin GETs) are left alone: they cannot be issued by a victim's browser.
    """

    origin = request.headers.get("Origin")
    if origin is None:
        return True
    if origin in {"", "null"}:
        return False
    try:
        parsed_origin = urlsplit(origin)
        parsed_host = urlsplit(f"//{request.host}")
        origin_port = parsed_origin.port or (443 if parsed_origin.scheme == "https" else 80)
        host_port = parsed_host.port or 80
    except ValueError:
        return False
    if parsed_origin.scheme not in {"http", "https"} or not parsed_origin.hostname:
        return False
    if origin_port != host_port:
        return False
    origin_name = parsed_origin.hostname.lower()
    host_name = (parsed_host.hostname or "").lower()
    if _is_loopback_host(origin_name) and _is_loopback_host(host_name):
        return True
    return origin_name == host_name


def _host_is_loopback(request: web.Request) -> bool:
    try:
        parsed_host = urlsplit(f"//{request.host}")
    except ValueError:
        return False
    host_name = (parsed_host.hostname or "").lower()
    return bool(host_name) and _is_loopback_host(host_name)


def _origin_guard(enforce_loopback_host: bool = False) -> web.middleware:
    @web.middleware
    async def middleware(request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        if enforce_loopback_host and not _host_is_loopback(request):
            return web.json_response({"error": "Invalid Host header for local server."}, status=403)
        if request.path.startswith("/api/") and request.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
            return web.json_response({"error": "Cross-site API request rejected."}, status=403)
        if request.method not in SAFE_METHODS and not _origin_allowed(request):
            return web.json_response({"error": "Cross-origin request rejected."}, status=403)
        return await handler(request)

    return middleware

async def start_browser(request: web.Request) -> web.Response:

    return await _json_action(request, request.app[CONTROLLER_KEY].start_browser)

async def capture_course_page(request: web.Request) -> web.Response:

    return await _json_action(request, request.app[CONTROLLER_KEY].capture_course_page)

async def connect_http(request: web.Request) -> web.Response:

    controller: WebMonitorController = request.app[CONTROLLER_KEY]

    try:

        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")

        message = await controller.connect_http(
            payload.get("course_list_url"),
            payload.get("course_count_url"),
            payload.get("cookie_header"),
        )
        return web.json_response({"message": message, "state": controller.state()})

    except (ValueError, RuntimeError, TypeError, json.JSONDecodeError) as error:

        return web.json_response({"error": str(error)}, status=400)

    except Exception as error:

        return web.json_response({"error": f"连接失败：{error}"}, status=500)


async def auth_login_init(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json() if request.can_read_body else {}
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        result = await controller.init_direct_login(payload.get("login_url", ""))
        return web.json_response({"message": controller._last_action, "login": result, "state": controller.state()})
    except (ValueError, RuntimeError, TypeError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"获取登录页失败：{error}"}, status=500)


async def auth_login_captcha(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        result = await controller.refresh_login_captcha()
        return web.json_response({"login": result})
    except (ValueError, RuntimeError, TypeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"刷新验证码失败：{error}"}, status=500)


async def auth_login_submit(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        result = await controller.submit_direct_login(
            payload.get("username", ""),
            payload.get("password", ""),
            payload.get("captcha", ""),
            auto_discover=payload.get("auto_discover", True) is not False,
        )
        if not result.get("authenticated"):
            return web.json_response(
                {"error": result.get("error") or "登录失败，请检查账号、密码或验证码。", "login": result},
                status=400,
            )
        return web.json_response(
            {
                "message": controller._last_action,
                "login": result,
                "discovered": result.get("discovered") or {},
                "state": controller.state(),
            }
        )
    except (ValueError, RuntimeError, TypeError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"登录请求失败：{error}"}, status=500)


async def auth_qr_start(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json() if request.can_read_body else {}
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        result = await controller.start_qr_login(
            payload.get("provider", "wechat"),
            payload.get("login_url", ""),
        )
        return web.json_response(
            {
                "message": result.get("message") or controller._last_action,
                "qr": result,
                "discovered": result.get("discovered") or {},
                "state": controller.state(),
            }
        )
    except (ValueError, RuntimeError, TypeError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"获取扫码二维码失败：{error}"}, status=500)


async def auth_qr_status(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        result = await controller.poll_qr_login()
        body: dict[str, object] = {
            "qr": result,
            "discovered": result.get("discovered") or {},
        }
        if result.get("authenticated"):
            body["message"] = controller._last_action
            body["state"] = controller.state()
        return web.json_response(body)
    except (ValueError, RuntimeError, TypeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"查询扫码状态失败：{error}"}, status=500)


async def auth_qr_cancel(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    result = await controller.cancel_qr_login()
    return web.json_response({"qr": result, "message": result["message"]})


async def auth_profile_refresh(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        result = await controller.refresh_user_profile()
        return web.json_response(
            {
                "message": result["message"],
                "user_profile": result["user_profile"],
                "state": controller.state(),
            }
        )
    except (ValueError, RuntimeError, TypeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"刷新个人信息失败：{error}"}, status=500)


async def auth_embedded_sync(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        result = await controller.sync_embedded_session(
            payload.get("cookie_header", ""),
            payload.get("course_list_url", ""),
            payload.get("course_count_url", ""),
            auto_discover=payload.get("auto_discover", True) is not False,
            cookies=payload.get("cookies"),
        )
        return web.json_response(
            {
                "message": controller._last_action,
                "discovered": result.get("discovered") or {},
                "state": controller.state(),
            }
        )
    except (ValueError, RuntimeError, TypeError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"内置会话同步失败：{error}"}, status=500)


async def discover_http(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json() if request.can_read_body else {}
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        discovered = await controller.discover_http_urls(
            payload.get("profile_id", ""),
            payload.get("cookie_header", ""),
        )
        return web.json_response({"message": controller._last_action, "discovered": discovered, "state": controller.state()})
    except Exception as error:
        return web.json_response({"error": str(error)}, status=400)

async def check_once(request: web.Request) -> web.Response:

    controller: WebMonitorController = request.app[CONTROLLER_KEY]

    try:

        records = await controller.check_once()

        return web.json_response({"records": [_record_json(record) for record in records], "state": controller.state()})

    except Exception as error:

        return web.json_response({"error": str(error)}, status=400)

async def refresh_course_catalog(request: web.Request) -> web.Response:

    return await _json_action(request, request.app[CONTROLLER_KEY].refresh_course_catalog)

async def start_monitoring(request: web.Request) -> web.Response:
    return await _json_action(request, request.app[CONTROLLER_KEY].start_monitoring)

async def start_snatching(request: web.Request) -> web.Response:
    return await _json_action(request, request.app[CONTROLLER_KEY].start_snatching)

async def stop_monitoring(request: web.Request) -> web.Response:
    return await _json_action(request, request.app[CONTROLLER_KEY].stop_monitoring)

async def schedule_monitoring(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        return web.json_response(
            {
                "message": await controller.schedule_monitoring(
                    payload.get("start_at"),
                    payload.get("direct_submit"),
                ),
                "state": controller.state(),
            }
        )
    except (ValueError, RuntimeError, TypeError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    except Exception as error:
        return web.json_response({"error": f"定时安排失败：{error}"}, status=500)

async def preflight_now(request: web.Request) -> web.Response:
    return await _json_action(request, request.app[CONTROLLER_KEY].preflight_now)


async def cancel_schedule(request: web.Request) -> web.Response:
    return await _json_action(request, request.app[CONTROLLER_KEY].cancel_schedule)

async def focus_course(request: web.Request) -> web.Response:

    serial = request.match_info["course_serial"]

    return await _json_action(request, lambda: request.app[CONTROLLER_KEY].focus_course(serial))

async def verify_course(request: web.Request) -> web.Response:

    serial = request.match_info["course_serial"]

    return await _json_action(request, lambda: request.app[CONTROLLER_KEY].verify_course(serial))

async def retry_course(request: web.Request) -> web.Response:

    serial = request.match_info["course_serial"]

    return await _json_action(request, lambda: request.app[CONTROLLER_KEY].retry_course(serial))


async def abandon_course(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        if not isinstance(payload, dict) or payload.get("confirmed") is not True:
            raise ValueError("Confirm the unresolved result in EAMS before releasing its local reservation.")
    except (ValueError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)
    return await _json_action(request, lambda: request.app[CONTROLLER_KEY].abandon_course(request.match_info["course_serial"]))


async def acknowledge_alerts(request: web.Request) -> web.Response:
    return await _json_action(request, request.app[CONTROLLER_KEY].acknowledge_alerts)

async def get_clock_state(request: web.Request) -> web.Response:
    return web.json_response(request.app[CONTROLLER_KEY].clock_state())

async def get_system_metrics(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    raw_window = (request.query.get("window") or "15").strip().lower()
    window = 60 if raw_window in {"60", "1h", "60m"} else 15
    return web.json_response(controller.system_metrics(window_minutes=window))

async def post_clock_calibrate(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json() if request.can_read_body else {}
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        state = await controller.calibrate_clock(
            payload.get("url", ""),
            payload.get("samples", 8),
            payload.get("spacing_ms", 220),
        )
        return web.json_response({"message": controller._last_action, **state})
    except Exception as error:
        return web.json_response({"error": str(error)}, status=400)

async def post_clock_clear(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        state = await controller.clear_clock()
        return web.json_response({"message": controller._last_action, **state})
    except Exception as error:
        return web.json_response({"error": str(error)}, status=400)

async def put_clock_settings(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        state = controller.save_clock_settings(
            payload.get("server_clock_enabled"),
            payload.get("scheduled_lead_ms", 0),
        )
        return web.json_response({"message": controller._last_action, **state})
    except (ValueError, json.JSONDecodeError) as error:
        return web.json_response({"error": str(error)}, status=400)

async def save_config(request: web.Request) -> web.Response:

    controller: WebMonitorController = request.app[CONTROLLER_KEY]

    try:

        config = controller.save_config(await request.json())

        return web.json_response({"config": config_to_dict(config), "state": controller.state()})

    except (TypeError, ValueError, json.JSONDecodeError) as error:

        return web.json_response({"error": str(error)}, status=400)

    except OSError as error:

        return web.json_response({"error": f"写入配置文件失败：{error}"}, status=500)

async def add_targets(request: web.Request) -> web.Response:
    controller: WebMonitorController = request.app[CONTROLLER_KEY]

    try:

        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象。")

        message = controller.add_targets(payload.get("course_serials"), payload.get("auto_click", False))

        return web.json_response({"message": message, "state": controller.state()})

    except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as error:

        return web.json_response({"error": str(error)}, status=400)

    except OSError as error:

        return web.json_response({"error": f"保存监控目标失败：{error}"}, status=500)

async def remove_target(request: web.Request) -> web.Response:
    return await _json_action(request, lambda: request.app[CONTROLLER_KEY].remove_target(request.match_info["course_serial"]))

async def startup_app(app: web.Application) -> None:
    app[CONTROLLER_KEY].start_metrics_sampler()

async def close_app(app: web.Application) -> None:

    await app[CONTROLLER_KEY].close()

def create_app(config_path: Path, profile_dir: Path, database: Path, access_token: str = "") -> web.Application:

    app = web.Application(
        middlewares=[
            _security_headers(),
            _origin_guard(enforce_loopback_host=not bool(access_token)),
            _access_control(access_token),
        ]
    )

    app[CONTROLLER_KEY] = WebMonitorController(config_path, profile_dir, database)

    app.router.add_get("/", index)

    app.router.add_get("/clock", clock_page)

    app.router.add_get("/index.html", legacy_index)

    app.router.add_get("/api/state", get_state)

    app.router.add_get("/api/history", get_history)

    app.router.add_get("/api/clock/state", get_clock_state)
    app.router.add_get("/api/system/metrics", get_system_metrics)
    app.router.add_post("/api/clock/calibrate", post_clock_calibrate)
    app.router.add_post("/api/clock/clear", post_clock_clear)
    app.router.add_put("/api/clock/settings", put_clock_settings)

    app.router.add_post("/api/browser/start", start_browser)

    app.router.add_post("/api/course-page/capture", capture_course_page)

    app.router.add_post("/api/http/connect", connect_http)
    app.router.add_post("/api/http/discover", discover_http)
    app.router.add_post("/api/auth/login/init", auth_login_init)
    app.router.add_post("/api/auth/login/captcha", auth_login_captcha)
    app.router.add_post("/api/auth/login/submit", auth_login_submit)
    app.router.add_post("/api/auth/qr/start", auth_qr_start)
    app.router.add_post("/api/auth/qr/status", auth_qr_status)
    app.router.add_get("/api/auth/qr/status", auth_qr_status)
    app.router.add_post("/api/auth/qr/cancel", auth_qr_cancel)
    app.router.add_post("/api/auth/profile/refresh", auth_profile_refresh)
    app.router.add_post("/api/auth/embedded/sync", auth_embedded_sync)

    app.router.add_post("/api/check", check_once)

    app.router.add_post("/api/catalog/refresh", refresh_course_catalog)

    app.router.add_post("/api/monitor/start", start_monitoring)
    app.router.add_post("/api/snatch/start", start_snatching)
    app.router.add_post("/api/camping/start", start_snatching)
    app.router.add_post("/api/monitor/stop", stop_monitoring)
    app.router.add_post("/api/monitor/preflight", preflight_now)
    app.router.add_post("/api/monitor/schedule", schedule_monitoring)
    app.router.add_post("/api/monitor/schedule/cancel", cancel_schedule)
    app.router.add_post("/api/courses/{course_serial}/focus", focus_course)

    app.router.add_post("/api/courses/{course_serial}/open", focus_course)

    app.router.add_post("/api/courses/{course_serial}/verify", verify_course)

    app.router.add_post("/api/courses/{course_serial}/retry", retry_course)
    app.router.add_post("/api/courses/{course_serial}/abandon", abandon_course)
    app.router.add_post("/api/alerts/acknowledge", acknowledge_alerts)

    app.router.add_put("/api/config", save_config)

    app.router.add_post("/api/targets/add", add_targets)
    app.router.add_delete("/api/targets/{course_serial}", remove_target)
    app.router.add_static("/", STATIC_ROOT, show_index=False)

    app.on_startup.append(startup_app)
    app.on_cleanup.append(close_app)

    return app

def run_web_app(
    config_path: Path,
    profile_dir: Path,
    database: Path,
    host: str,
    port: int,
    allow_remote: bool = False,
    access_token: str = "",
    open_browser: bool = False,
) -> int:
    remote = not _is_loopback_host(host)
    if remote and not allow_remote:
        raise ValueError("Refusing non-loopback Web UI binding without --allow-remote-web.")
    token = access_token.strip()
    if remote and not token:
        token = secrets.token_urlsafe(32)
    address = f"http://{host}:{port}"
    launch_url = f"{address}/#token={quote(token, safe='')}" if token else address
    if token:
        # 令牌放在 fragment 里：不会进入服务端访问日志与 Referer；
        # 前端脚本将 fragment/query 令牌转存到 sessionStorage 并通过 X-HNFNU-Monitor-Token 请求头调用 /api/。
        print(f"Web UI: {launch_url}")
        if remote:
            print("Warning: the Web UI is remotely reachable; keep the access token private.")
    else:
        print(f"Web UI: {address}")
    app = create_app(config_path, profile_dir, database, token)
    if open_browser:
        async def _open_browser_on_start(_: web.Application) -> None:
            loop = asyncio.get_running_loop()
            loop.call_later(0.6, webbrowser.open, launch_url)

        app.on_startup.append(_open_browser_on_start)
    web.run_app(app, host=host, port=port, print=None)
    return 0
