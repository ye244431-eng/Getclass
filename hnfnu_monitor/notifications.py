from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
from urllib.parse import urlparse

import httpx
import certifi

from .config import NotificationConfig

CRITICAL_EVENTS = {"selection_success", "verification_required", "selection_stuck", "selection_rolled_back", "scheduled_preflight_failed"}


@dataclass(frozen=True)
class NotificationEvent:
    event: str
    course_serial: str
    status: str
    detail: str
    selected: int | None = None
    capacity: int | None = None
    observed_at: str = ""

    def payload(self) -> dict[str, object]:
        return {
            "event": self.event,
            "observed_at": self.observed_at or datetime.now(timezone.utc).isoformat(),
            "course_serial": self.course_serial,
            "status": self.status,
            "detail": self.detail,
            "priority": "critical" if self.event in CRITICAL_EVENTS else "info",
            "selected": self.selected,
            "capacity": self.capacity,
        }


class Notifier:
    def __init__(self, config: NotificationConfig) -> None:
        self._config = config
        self._queue: asyncio.Queue[NotificationEvent | None] = asyncio.Queue(maxsize=100)
        self._worker: asyncio.Task[None] | None = None
        self.last_error = ""
        self._last_event: dict[tuple[str, str, str], float] = {}
        self._critical: dict[tuple[str, str], NotificationEvent] = {}
        self._repeat_task: asyncio.Task | None = None

    @property
    def webhook_configured(self) -> bool:
        return bool(os.environ.get("HNFNU_MONITOR_WEBHOOK_URL", "").strip())

    def update_config(self, config: NotificationConfig) -> None:
        self._config = config

    async def emit(self, event: NotificationEvent) -> None:
        critical_key = (event.event, event.course_serial)
        is_critical = event.event in CRITICAL_EVENTS
        # For errors and critical alerts include detail in dedup key so distinct failures are not silently suppressed;
        # for repeated identical events, keep the configured deduplication window.
        detail_key = "" if event.event == "course_available" else event.detail[:160]
        dedup_key = (event.event, event.course_serial, detail_key)
        now = time.monotonic()
        if is_critical:
            already_pending = critical_key in self._critical
            self._critical[critical_key] = event
            if already_pending and now - self._last_event.get(dedup_key, float("-inf")) < self._config.event_dedup_window_seconds:
                return
        elif now - self._last_event.get(dedup_key, float("-inf")) < self._config.event_dedup_window_seconds:
            return
        self._last_event[dedup_key] = now
        if len(self._last_event) > 2000:
            self._last_event = {key: at for key, at in self._last_event.items() if now - at < self._config.event_dedup_window_seconds}
        if not self._config.desktop and not self._config.webhook and not self._config.sound:
            return
        if is_critical:
            if self._repeat_task is None or self._repeat_task.done():
                self._repeat_task = asyncio.create_task(self._repeat_critical())
        self._enqueue(event)

    def _enqueue(self, event: NotificationEvent) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name="hnfnu-notifications")
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.last_error = "Notification queue is full; the newest event was dropped."

    async def _repeat_critical(self) -> None:
        while self._critical:
            await asyncio.sleep(self._config.critical_repeat_seconds)
            for event in list(self._critical.values()):
                self._enqueue(event)

    def acknowledge(self, course_serial: str = "") -> None:
        for key in list(self._critical):
            if not course_serial or key[1] == course_serial:
                self._critical.pop(key)
        for dedup_key in list(self._last_event):
            if dedup_key[0] in CRITICAL_EVENTS and (not course_serial or dedup_key[1] == course_serial):
                self._last_event.pop(dedup_key, None)

    @property
    def pending_critical(self) -> list[dict]:
        return [event.payload() for event in self._critical.values()]

    async def close(self) -> None:
        if self._repeat_task is not None:
            self._repeat_task.cancel()
            await asyncio.gather(self._repeat_task, return_exceptions=True)
        self._critical.clear()
        worker = self._worker
        if worker is None or worker.done():
            return
        while self._queue.full():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except asyncio.QueueEmpty:
                break
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        try:
            await asyncio.wait_for(worker, timeout=10)
        except (TimeoutError, asyncio.TimeoutError):
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        self._worker = None

    async def _run(self) -> None:
        client: httpx.AsyncClient | None = None
        try:
            while True:
                event = await self._queue.get()
                try:
                    if event is None:
                        return
                    errors: list[str] = []
                    if self._config.sound and (event.event in CRITICAL_EVENTS or event.event == "course_available"):
                        try:
                            await asyncio.to_thread(self._sound)
                        except Exception as error:
                            errors.append(str(error))
                    if self._config.desktop:
                        try:
                            await asyncio.to_thread(self._desktop, event)
                        except Exception as error:
                            errors.append(f"Desktop notification failed: {error}")
                    if self._config.webhook:
                        try:
                            url = self._webhook_url()
                            if client is None:
                                client = httpx.AsyncClient(timeout=5.0, verify=certifi.where(), trust_env=False)
                            await self._webhook(client, event, url)
                        except Exception as error:
                            errors.append(str(error))
                    self.last_error = "; ".join(errors)
                finally:
                    self._queue.task_done()
        finally:
            if client is not None:
                await client.aclose()

    @staticmethod
    def _sound() -> None:
        if os.name == "nt":
            import winsound

            winsound.MessageBeep()
            return
        if sys.platform == "darwin":
            afplay = shutil.which("afplay")
            sound_file = "/System/Library/Sounds/Glass.aiff"
            if afplay and os.path.exists(sound_file):
                subprocess.run([afplay, sound_file], check=False, timeout=5)
                return
        elif sys.platform.startswith("linux"):
            for cmd in (("paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"), ("canberra-gtk-play", "-i", "complete")):
                exe = shutil.which(cmd[0])
                if exe and (len(cmd) < 2 or cmd[1].startswith("-") or os.path.exists(cmd[1])):
                    subprocess.run([exe, *cmd[1:]], check=False, timeout=5)
                    return
        print("\a", end="", flush=True)

    @staticmethod
    def _desktop(event: NotificationEvent) -> None:
        title = event.status.replace("_", " ").title()
        msg = f"{event.course_serial}: {event.detail}" if event.course_serial else event.detail
        if os.name == "nt":
            try:
                from winotify import Notification

                Notification(
                    app_id="HNFNU Course Monitor",
                    title=title,
                    msg=msg,
                ).show()
                return
            except ImportError:
                pass
        elif sys.platform == "darwin":
            osascript = shutil.which("osascript")
            if osascript:
                safe_title = title.replace("\r", " ").replace("\n", " ").replace("\\", "\\\\").replace('"', '\\"')
                safe_msg = msg.replace("\r", " ").replace("\n", " ").replace("\\", "\\\\").replace('"', '\\"')
                subprocess.run(
                    [osascript, "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
                    check=False,
                    timeout=5,
                )
                return
        elif sys.platform.startswith("linux"):
            notify_send = shutil.which("notify-send")
            if notify_send:
                subprocess.run([notify_send, "--", title, msg], check=False, timeout=5)
                return
        print("\a", end="", flush=True)

    @staticmethod
    def _webhook_url() -> str:
        url = os.environ.get("HNFNU_MONITOR_WEBHOOK_URL", "").strip()
        if not url:
            raise RuntimeError("Webhook notifications are enabled but HNFNU_MONITOR_WEBHOOK_URL is not set.")
        parsed = urlparse(url)
        loopback_http = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if parsed.scheme != "https" and not loopback_http:
            raise RuntimeError("Webhook URL must use HTTPS, except for loopback development URLs.")
        return url

    async def _webhook(self, client: httpx.AsyncClient, event: NotificationEvent, url: str) -> None:
        headers = {"User-Agent": "HNFNU-Course-Monitor/1"}
        token = os.environ.get("HNFNU_MONITOR_WEBHOOK_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = json.dumps(event.payload(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
        key = os.environ.get("HNFNU_MONITOR_WEBHOOK_SIGNING_KEY", "")
        if key:
            headers["X-HNFNU-Signature"] = hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest()
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                response = await client.post(url, content=body, headers=headers)
                response.raise_for_status()
                return
            except (httpx.HTTPError, ValueError) as error:
                last_error = error
                if attempt < 2:
                    await asyncio.sleep(2 ** attempt)
        raise RuntimeError(f"Webhook delivery failed: {last_error}")
