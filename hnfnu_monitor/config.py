from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime
from pathlib import Path
import json
import math
from urllib.parse import urlparse

SCHOOL_HOST = "jwgl.hnfnu.edu.cn"
SCHOOL_DOMAIN_SUFFIX = ".hnfnu.edu.cn"
SCHOOL_PORT = 9080
WECHAT_QR_HOSTS = frozenset(
    {
        "open.weixin.qq.com",
        "lp.open.weixin.qq.com",
        "open.work.weixin.qq.com",
        "login.work.weixin.qq.com",
    }
)
ELECT_COURSE_PATH = "/eams/stdElectCourse"
EAMS_HOME_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/home.action"
EAMS_HOME_EXT_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/homeExt.action"
EAMS_STD_DETAIL_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdDetail.action"
EAMS_STD_DETAIL_INNER_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/stdDetail!innerIndex.action"
EAMS_SECURITY_MY_URL = "https://jwgl.hnfnu.edu.cn:9080/eams/security/my.action"
MIN_POLL_INTERVAL_SECONDS = 1
MIN_FAST_POLL_INTERVAL_SECONDS = 1
FIXED_REQUEST_INTERVAL_SECONDS = 1.5
MIN_SUBMISSION_INTERVAL_SECONDS = 3.0
MAX_SUBMISSION_ATTEMPTS = 5
MAX_SUCCESSFUL_SELECTIONS = 2


@dataclass(frozen=True)
class CourseTarget:
    course_serial: str
    note: str = ""
    enabled: bool = True
    priority: int = 1
    auto_click: bool = False


@dataclass(frozen=True)
class FastPollWindow:
    start_at: datetime
    end_at: datetime

    def contains(self, value: datetime) -> bool:
        return self.start_at <= value < self.end_at


@dataclass(frozen=True)
class NotificationConfig:
    desktop: bool = True
    webhook: bool = False
    sound: bool = False
    critical_repeat_seconds: float = 15
    event_dedup_window_seconds: float = 300


@dataclass(frozen=True)
class MonitorConfig:
    poll_interval_seconds: int
    courses: tuple[CourseTarget, ...]
    course_list_url: str = ""
    course_count_url: str = ""
    selection_url: str = ""
    fast_poll_interval_seconds: int = MIN_FAST_POLL_INTERVAL_SECONDS
    request_interval_seconds: float = FIXED_REQUEST_INTERVAL_SECONDS
    fast_poll_windows: tuple[FastPollWindow, ...] = ()
    history_retention_days: int = 30
    notifications: NotificationConfig = NotificationConfig()
    queue_mode: bool = False
    submission_attempts: int = 1
    submission_interval_seconds: float = MIN_SUBMISSION_INTERVAL_SECONDS
    scheduled_start_at: datetime | None = None
    scheduled_preflight_seconds: int = 60
    max_successful_selections: int = MAX_SUCCESSFUL_SELECTIONS
    monitor_request_interval_seconds: float = 1.5
    submission_max_attempts: int = 1
    submission_retry_backoff_seconds: tuple[float, ...] = (0.25, 0.6, 1.2)
    submission_retry_on_transport_error: bool = False
    submission_retry_on_5xx: bool = False
    submission_retry_on_unparsed_response: int = 0
    throttle_retry_cap_seconds: float = 2
    idempotency_verified: bool = False
    optimistic_dual_shot: bool = False
    optimistic_dual_shot_delay_ms: float = 120
    max_concurrent_submissions: int = 1
    burst_enabled: bool = False
    burst_poll_interval_seconds: float = 0.2
    burst_duration_seconds: float = 20
    hot_seat_margin: int = 2
    hot_window_seconds: float = 120
    hot_lead_seconds: float = 90
    max_requests_per_minute: int = 180
    max_burst_requests: int = 40
    error_circuit_threshold: int = 3
    circuit_open_seconds: float = 30
    verification_delays: tuple[float, ...] = (1, 2, 4)
    verification_deadline_seconds: float = 30
    trust_selection_response: bool = False
    reverify_after_seconds: tuple[float, ...] = ()
    quota_policy: str = "conservative"
    unverified_quota_grace_seconds: float = 30
    unverified_reconcile_delay_seconds: float = 12
    reconcile_interval_seconds: float = 10
    unverified_max_reconcile_attempts: int = 6
    conflict_check_enabled: bool = True
    max_credits: float = 0
    action_ttl_seconds: float = 300
    preflight_retry_interval_seconds: float = 5
    preflight_max_attempts: int = 3
    preflight_final_grace_seconds: float = 2
    degrade_mode: str = "monitor_only"
    session_recovery_attempts: int = 1
    scheduled_lead_ms: float = 0
    server_clock_enabled: bool = False
    replacement_mode: str = "manual"
    catalog_ttl_seconds: float = 300.0
    poll_timeout_seconds: float = 3.5
    submit_timeout_seconds: float = 8.0
    session_keepalive_interval_seconds: float = 300.0
    scheduled_direct_submit: bool = False
    camping_poll_interval_seconds: float | None = None

    def is_fast_polling(self, now: datetime) -> bool:
        return any(window.contains(now) for window in self.fast_poll_windows)

    def poll_delay(self, now: datetime) -> float:
        interval = self.fast_poll_interval_seconds if self.is_fast_polling(now) else self.poll_interval_seconds
        future_boundaries = [
            boundary
            for window in self.fast_poll_windows
            for boundary in (window.start_at, window.end_at)
            if boundary > now
        ]
        if future_boundaries:
            interval = min(interval, max(0.1, (min(future_boundaries) - now).total_seconds()))
        return float(interval)


def is_course_selection_url(value: str) -> bool:
    parsed = urlparse(value)
    return (
        parsed.scheme == "https"
        and parsed.hostname == SCHOOL_HOST
        and parsed.port == SCHOOL_PORT
        and parsed.path.startswith(ELECT_COURSE_PATH)
    )


def is_school_eams_url(value: str) -> bool:
    parsed = urlparse(value)
    return (
        parsed.scheme == "https"
        and parsed.hostname == SCHOOL_HOST
        and parsed.port == SCHOOL_PORT
        and parsed.path.startswith("/eams/")
    )


def is_school_auth_url(value: str) -> bool:
    """Allow HNFNU EAMS and campus SSO/CAS hosts strictly within *.hnfnu.edu.cn during login."""
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"https", "http"} or not host:
        return False
    if host == SCHOOL_HOST:
        return parsed.scheme == "https" and (parsed.port in {None, SCHOOL_PORT, 443})
    return host.endswith(SCHOOL_DOMAIN_SUFFIX) and parsed.scheme == "https"


def is_qr_provider_url(value: str) -> bool:
    """Allow school auth hosts plus official WeChat/WeCom QR login hosts strictly during QR login."""
    if is_school_auth_url(value):
        return True
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and host in WECHAT_QR_HOSTS


def _course_target(value: object) -> CourseTarget:
    if not isinstance(value, dict):
        raise ValueError("Each course entry must be an object.")
    course_serial = str(value.get("course_serial", "")).strip()
    if not course_serial:
        raise ValueError("Each course entry needs a course_serial.")
    priority = _strict_int(value.get("priority", 1), "priority", 1, 9)
    return CourseTarget(
        course_serial=course_serial,
        note=str(value.get("note", "")).strip()[:200],
        enabled=value.get("enabled", True) is not False,
        priority=priority,
        auto_click=value.get("auto_click", False) is True,
    )


def _aware_datetime(value: object, field: str) -> datetime:
    text = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{field} must be an ISO 8601 date-time with a timezone.") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone offset.")
    return parsed


def _fast_poll_windows(value: object) -> tuple[FastPollWindow, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("fast_poll_windows must be an array.")
    windows: list[FastPollWindow] = []
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise ValueError("Each fast polling window must be an object.")
        start_at = _aware_datetime(raw.get("start_at"), f"fast_poll_windows[{index}].start_at")
        end_at = _aware_datetime(raw.get("end_at"), f"fast_poll_windows[{index}].end_at")
        if start_at >= end_at:
            raise ValueError("Each fast polling window must end after it starts.")
        windows.append(FastPollWindow(start_at, end_at))
    windows.sort(key=lambda window: window.start_at)
    for previous, current in zip(windows, windows[1:]):
        if current.start_at < previous.end_at:
            raise ValueError("fast_poll_windows must not overlap.")
    return tuple(windows)


def _notification_config(value: object) -> NotificationConfig:
    if value is None:
        return NotificationConfig()
    if not isinstance(value, dict):
        raise ValueError("notifications must be an object.")
    return NotificationConfig(
        desktop=value.get("desktop", True) is not False,
        webhook=value.get("webhook", False) is True,
        sound=value.get("sound", False) is True,
        critical_repeat_seconds=_number(value.get("critical_repeat_seconds", 15), "critical_repeat_seconds", 1, 3600),
        event_dedup_window_seconds=_number(value.get("event_dedup_window_seconds", 300), "event_dedup_window_seconds", 0, 86400),
    )


def _number(value: object, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric.")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be numeric.") from error
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return number


def _strict_int(value: object, name: str, minimum: int, maximum: int) -> int:
    number = _number(value, name, float(minimum), float(maximum))
    if not number.is_integer():
        raise ValueError(f"{name} must be an integer.")
    return int(number)


def _clamped_int(value: object, name: str, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer.")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be an integer.") from error
    if not math.isfinite(number) or not number.is_integer():
        raise ValueError(f"{name} must be an integer.")
    result = max(minimum, int(number))
    return min(result, maximum) if maximum is not None else result


def _clamped_float(value: object, name: str, minimum: float, maximum: float = 86400.0) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be numeric.")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} must be numeric.") from error
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite.")
    return min(max(minimum, number), maximum)


def _strategy_options(raw: dict) -> dict:
    defaults = MonitorConfig(1, ())
    names = [field.name for field in fields(MonitorConfig)]
    types = {field.name: field.type for field in fields(MonitorConfig)}
    # Explicit boundary rather than the dataclass's field order.
    names = names[names.index("monitor_request_interval_seconds"):]
    options = {}
    enums = {"quota_policy": {"conservative", "hybrid", "optimistic"},
             "degrade_mode": {"none", "monitor_only"}, "replacement_mode": {"manual", "safe_swap"}}
    for name in names:
        default = getattr(defaults, name)
        value = raw.get(name, default)
        if name == "monitor_request_interval_seconds":
            value = raw.get(name, raw.get("request_interval_seconds", default))
        if name == "camping_poll_interval_seconds":
            options[name] = None if value in (None, "") else _number(value, name, 0.2, 60)
            continue
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be boolean.")
        elif isinstance(default, str):
            if value not in enums[name]:
                raise ValueError(f"Invalid {name}: {value}")
        elif isinstance(default, tuple):
            if not isinstance(value, (tuple, list)) or len(value) > 20:
                raise ValueError(f"{name} must be an array of at most 20 delays.")
            value = tuple(_number(item, name, 0, 3600) for item in value)
        else:
            lower = 0 if name in {"max_credits", "hot_seat_margin", "submission_retry_on_unparsed_response", "scheduled_lead_ms", "session_keepalive_interval_seconds"} else (
                5 if name == "catalog_ttl_seconds" else (
                    0.5 if name == "poll_timeout_seconds" else (
                        1.0 if name == "submit_timeout_seconds" else 0.05
                    )
                )
            )
            upper = 5 if name == "submission_max_attempts" else (
                2 if name == "max_concurrent_submissions" else (
                    5000 if name == "scheduled_lead_ms" else (
                        60 if name in {"poll_timeout_seconds", "submit_timeout_seconds"} else (
                            3600 if name == "session_keepalive_interval_seconds" else 86400
                        )
                    )
                )
            )
            value = _number(value, name, lower, upper)
            if types[name] == "int":
                if not value.is_integer():
                    raise ValueError(f"{name} must be an integer.")
                value = int(value)
        options[name] = value
    if options["optimistic_dual_shot"] and not options["idempotency_verified"]:
        raise ValueError("optimistic_dual_shot requires idempotency_verified=true after endpoint validation.")
    if options["optimistic_dual_shot"] and (options["submission_max_attempts"] < 2 or options["max_concurrent_submissions"] < 2):
        raise ValueError("Dual shot requires submission_max_attempts>=2 and max_concurrent_submissions=2.")
    return options


def load_config(path: Path) -> MonitorConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError(f"Configuration file not found: {path}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON in {path}: {error.msg}") from error
    return parse_config(raw)


def parse_config(raw: object) -> MonitorConfig:
    """Validate configuration data that came from a file or the local Web UI."""
    if not isinstance(raw, dict):
        raise ValueError("Configuration root must be an object.")

    interval = _clamped_int(raw.get("poll_interval_seconds", MIN_POLL_INTERVAL_SECONDS), "poll_interval_seconds", MIN_POLL_INTERVAL_SECONDS, 86400)
    fast_interval = _clamped_int(raw.get("fast_poll_interval_seconds", MIN_FAST_POLL_INTERVAL_SECONDS), "fast_poll_interval_seconds", MIN_FAST_POLL_INTERVAL_SECONDS, 86400)
    request_interval = _clamped_float(raw.get("request_interval_seconds", FIXED_REQUEST_INTERVAL_SECONDS), "request_interval_seconds", FIXED_REQUEST_INTERVAL_SECONDS)
    max_successful_selections = _clamped_int(raw.get("max_successful_selections", MAX_SUCCESSFUL_SELECTIONS), "max_successful_selections", 1, 99)
    if fast_interval > interval:
        raise ValueError("fast_poll_interval_seconds must not exceed poll_interval_seconds.")
    courses_raw = raw.get("courses", [])
    if not isinstance(courses_raw, list):
        raise ValueError("courses must be an array.")
    courses = tuple(_course_target(value) for value in courses_raw)
    serials = [course.course_serial for course in courses]
    if len(serials) != len(set(serials)):
        raise ValueError("course_serial values must be unique.")
    course_list_url = str(raw.get("course_list_url", "")).strip()
    course_count_url = str(raw.get("course_count_url", "")).strip()
    selection_url = str(raw.get("selection_url", "")).strip()
    scheduled_raw = raw.get("scheduled_start_at")
    scheduled_start_at = None if not scheduled_raw else _aware_datetime(scheduled_raw, "scheduled_start_at")
    if course_list_url and not is_course_selection_url(course_list_url):
        raise ValueError("course_list_url must be an HNFNU EAMS course-selection URL.")
    if course_count_url and not is_course_selection_url(course_count_url):
        raise ValueError("course_count_url must be an HNFNU EAMS course-selection URL.")
    if selection_url and not is_course_selection_url(selection_url):
        raise ValueError("selection_url must be an HNFNU EAMS course-selection URL.")
    scheduled_preflight_seconds = _clamped_int(raw.get("scheduled_preflight_seconds", 60), "scheduled_preflight_seconds", 30, 300)
    strategy = _strategy_options(raw)
    if strategy["action_ttl_seconds"] < scheduled_preflight_seconds:
        raise ValueError("action_ttl_seconds must be at least scheduled_preflight_seconds.")
    return MonitorConfig(
        poll_interval_seconds=interval,
        courses=courses,
        course_list_url=course_list_url,
        course_count_url=course_count_url,
        selection_url=selection_url,
        fast_poll_interval_seconds=fast_interval,
        request_interval_seconds=request_interval,
        fast_poll_windows=_fast_poll_windows(raw.get("fast_poll_windows", [])),
        history_retention_days=_clamped_int(raw.get("history_retention_days", 30), "history_retention_days", 1, 365),
        notifications=_notification_config(raw.get("notifications")),
        queue_mode=raw.get("queue_mode", False) is True,
        submission_attempts=_clamped_int(raw.get("submission_attempts", 1), "submission_attempts", 1, MAX_SUBMISSION_ATTEMPTS),
        submission_interval_seconds=_clamped_float(
            raw.get("submission_interval_seconds", MIN_SUBMISSION_INTERVAL_SECONDS),
            "submission_interval_seconds",
            MIN_SUBMISSION_INTERVAL_SECONDS,
        ),
        scheduled_start_at=scheduled_start_at,
        scheduled_preflight_seconds=scheduled_preflight_seconds,
        max_successful_selections=max_successful_selections,
        **strategy,
    )


def config_to_dict(config: MonitorConfig) -> dict[str, object]:
    result = {
        "poll_interval_seconds": config.poll_interval_seconds,
        "fast_poll_interval_seconds": config.fast_poll_interval_seconds,
        "request_interval_seconds": config.request_interval_seconds,
        "fast_poll_windows": [
            {"start_at": window.start_at.isoformat(), "end_at": window.end_at.isoformat()}
            for window in config.fast_poll_windows
        ],
        "history_retention_days": config.history_retention_days,
        "notifications": {
            "desktop": config.notifications.desktop,
            "webhook": config.notifications.webhook,
            "sound": config.notifications.sound,
            "critical_repeat_seconds": config.notifications.critical_repeat_seconds,
            "event_dedup_window_seconds": config.notifications.event_dedup_window_seconds,
        },
        "queue_mode": config.queue_mode,
        "submission_attempts": config.submission_attempts,
        "submission_interval_seconds": config.submission_interval_seconds,
        "scheduled_start_at": config.scheduled_start_at.isoformat() if config.scheduled_start_at else None,
        "scheduled_preflight_seconds": config.scheduled_preflight_seconds,
        "max_successful_selections": config.max_successful_selections,
        "course_list_url": config.course_list_url,
        "course_count_url": config.course_count_url,
        "selection_url": config.selection_url,
        "courses": [
            {
                "course_serial": course.course_serial,
                "note": course.note,
                "enabled": course.enabled,
                "priority": course.priority,
                "auto_click": course.auto_click,
            }
            for course in config.courses
        ],
    }
    for field in fields(MonitorConfig):
        if field.name not in result:
            value = getattr(config, field.name)
            result[field.name] = list(value) if isinstance(value, tuple) else value
    return result
