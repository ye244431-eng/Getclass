from __future__ import annotations

import asyncio
import ast
import base64
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import ssl
import subprocess
import time
import statistics
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import certifi
import aiohttp
import httpx
from bs4 import BeautifulSoup, Tag

from .config import (
    EAMS_HOME_EXT_URL,
    EAMS_HOME_URL,
    EAMS_SECURITY_MY_URL,
    EAMS_STD_DETAIL_INNER_URL,
    EAMS_STD_DETAIL_URL,
    ELECT_COURSE_PATH,
    MonitorConfig,
    SCHOOL_HOST,
    is_course_selection_url,
    is_qr_provider_url,
    is_school_auth_url,
    is_school_eams_url,
)
from .eams import CourseRow, parse_course_rows
from .pacing import RequestScheduler
from .performance import Performance

COURSE_SERIAL_HEADER = "\u8bfe\u7a0b\u5e8f\u53f7"
COURSE_CODE_HEADER = "\u8bfe\u7a0b\u4ee3\u7801"
COURSE_NAME_HEADER = "\u8bfe\u7a0b\u540d\u79f0"
CAPACITY_HEADER = "\u5df2\u9009/\u4e0a\u9650"
SELECT_TEXT = "\u9009\u8bfe"
WITHDRAW_TEXT = "\u9000\u9009"
EDGE_DEBUG_PORT = 9223
PUBLIC_CLOCK_URL = "https://www.baidu.com/"
PUBLIC_CLOCK_URLS = frozenset(
    {
        "https://www.baidu.com/",
        "https://www.taobao.com/",
        "https://www.qq.com/",
    }
)
SUCCESS_TEXTS = ("\u9009\u8bfe\u6210\u529f", "\u64cd\u4f5c\u6210\u529f", "\u9009\u4e2d\u6210\u529f", "\u5df2\u9009\u4e0a")
FAILURE_TEXTS = (
    "\u9009\u8bfe\u5931\u8d25",
    "\u4eba\u6570\u5df2\u6ee1",
    "\u8bfe\u7a0b\u5df2\u6ee1",
    "\u540d\u989d\u5df2\u6ee1",
    "\u65f6\u95f4\u51b2\u7a81",
    "\u4e0d\u53ef\u9009",
    "\u4e0d\u5728\u9009\u8bfe\u65f6\u95f4",
    "\u5c1a\u672a\u5f00\u653e",
    "\u672a\u5230\u9009\u8bfe\u65f6\u95f4",
    "\u9009\u8bfe\u672a\u5f00\u59cb",
    "\u672a\u8bc4\u6559",
    "\u64cd\u4f5c\u8fc7\u5feb",
    "\u70b9\u51fb\u8fc7\u5feb",
    "\u8bf7\u52ff\u9891\u7e41",
    "\u64cd\u4f5c\u8fc7\u4e8e\u9891\u7e41",
    "\u5df2\u9009\u8fc7",
    "\u5df2\u7ecf\u9009",
)
VERIFICATION_TEXTS = ("\u9a8c\u8bc1\u7801", "\u6ed1\u5757", "\u4eba\u673a\u9a8c\u8bc1", "\u8bf7\u5b8c\u6210\u9a8c\u8bc1")
LOGIN_TEXTS = ("\u7528\u6237\u540d", "\u5bc6\u7801", "\u767b\u5f55")
_LESSON_PATTERNS = (
    re.compile(r"(?:lesson(?:\.id|Id|_id)?|lessonId|lesson_id)\D{0,20}(\d{1,15})", re.IGNORECASE),
    re.compile(r"(?:electCourse|selectCourse|courseSelect)\s*\(\s*['\"]?(\d{1,15})", re.IGNORECASE),
    re.compile(r"operator\d*\D{0,10}(\d{1,15}):(?:true|false):\d", re.IGNORECASE),
)


class LoginRequiredError(RuntimeError):
    pass


class CoursePageNotReadyError(RuntimeError):
    pass


class SubmissionStoppedError(RuntimeError):
    pass


class _AuthTimeoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class SelectionResult:
    status: str
    detail: str
    http_status: int | None = None
    retry_after_seconds: float | None = None
    failure_code: str = ""
    request_count: int = 1


def classify_failure_reason(value: str) -> str:
    lowered = value.lower()
    for code, words in (
        ("ALREADY_ELECTED", ("已经选", "已选过", "重复选课", "已选此课", "不能重复选课", "already selected")),
        ("TIME_CONFLICT", ("时间冲突", "上课冲突", "课表冲突", "time conflict")),
        ("CREDIT_LIMIT", ("学分上限", "学分已满", "学分超", "超过学分", "学分不足", "学分限制", "学分不能超过", "credit limit")),
        ("SEAT_FULL", ("人数已满", "课程已满", "名额已满", "人数上限", "人数超过上限", "seat full")),
        ("WINDOW_CLOSED", ("选课已结束", "选课时间已过", "选课已经结束", "选课已截止")),
        ("NOT_OPEN_YET", ("不在选课时间", "尚未开放", "未到选课时间", "选课未开始", "未开放", "not open")),
        ("RATE_LIMITED", ("操作过快", "点击过快", "请勿频繁", "操作过于频繁", "too fast", "rate limit")),
        ("NOT_ELIGIBLE", ("不可选", "无权限", "不符合", "未评教", "专业限制", "年级限制", "修读类别", "重修限制", "not eligible")),
        ("TRANSIENT", ("系统错误", "稍后再试", "服务繁忙", "系统繁忙", "服务器忙", "系统忙", "system error", "server busy")),
    ):
        if any(word in lowered for word in words):
            return code
    return "UNKNOWN"


@dataclass(frozen=True)
class SelectionAction:
    method: str
    url: str
    data: tuple[tuple[str, str], ...] = ()
    lesson_id: str = ""


@dataclass(frozen=True)
class LoginChallenge:
    authenticated: bool
    login_url: str
    action_url: str
    method: str
    username_field: str
    password_field: str
    captcha_field: str
    captcha_url: str
    hidden_fields: tuple[tuple[str, str], ...] = ()
    salt_prefix: str = ""
    auth_kind: str = "eams"
    message: str = ""
    unsupported_reason: str = ""

    def public_dict(self, captcha_data_url: str = "") -> dict[str, object]:
        return {
            "authenticated": self.authenticated,
            "login_url": self.login_url,
            "auth_kind": self.auth_kind,
            "captcha_required": bool(self.captcha_field or self.captcha_url),
            "captcha_data_url": captcha_data_url,
            "message": self.message,
            "unsupported_reason": self.unsupported_reason,
        }


def _looks_like_js_login_redirect(html_text: str) -> bool:
    return bool(
        re.search(
            r"(?:location(?:\.href)?\s*=|location\.replace\s*\(|window\.open\s*\()\s*['\"][^'\"]*(?:login|authserver|cas)",
            html_text,
            re.IGNORECASE,
        )
    )


def parse_login_page(content: bytes | str, page_url: str, status_code: int = 200) -> LoginChallenge:
    """Inspect an EAMS or campus CAS login HTML page and extract form fields, SHA1 salt, and CAPTCHA URL."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    soup = BeautifulSoup(text, "html.parser")
    plain = " ".join(soup.get_text(" ", strip=True).split())
    if status_code >= 400:
        return LoginChallenge(
            authenticated=False,
            login_url=page_url,
            action_url=page_url,
            method="POST",
            username_field="username",
            password_field="password",
            captcha_field="",
            captcha_url="",
            auth_kind="eams",
            message=f"教务登录页返回异常状态 HTTP {status_code}，请稍后重试。",
        )
    forms = soup.find_all("form")
    chosen_form: Tag | None = None
    has_password_input = False
    for form in forms:
        if form.find("input", attrs={"type": re.compile(r"^password$", re.IGNORECASE)}):
            chosen_form = form
            has_password_input = True
            break
    if (
        200 <= status_code < 300
        and is_school_eams_url(page_url)
        and not has_password_input
        and bool(plain)
        and not _looks_like_login(page_url, plain)
        and not _looks_like_js_login_redirect(text)
    ):
        return LoginChallenge(
            authenticated=True,
            login_url=page_url,
            action_url="",
            method="GET",
            username_field="",
            password_field="",
            captcha_field="",
            captcha_url="",
            auth_kind="eams",
            message="当前会话已处于 EAMS 登录状态。",
        )
    if chosen_form is None and forms:
        chosen_form = forms[0]

    raw_action = str(chosen_form.get("action", "")).strip() if chosen_form is not None else ""
    action_url = urljoin(page_url, raw_action) if raw_action else page_url
    method = str(chosen_form.get("method", "POST")).strip().upper() if chosen_form is not None else "POST"
    if method not in {"GET", "POST"}:
        method = "POST"

    hidden_fields: list[tuple[str, str]] = []
    username_field = ""
    password_field = ""
    captcha_field = ""
    if chosen_form is not None:
        for inp in chosen_form.find_all("input"):
            name = str(inp.get("name", "")).strip()
            if not name:
                continue
            inp_type = str(inp.get("type", "text")).strip().lower()
            value = str(inp.get("value", ""))
            lowered = name.lower()
            if inp_type == "hidden":
                hidden_fields.append((name, value))
            elif inp_type == "password":
                if not password_field:
                    password_field = name
            elif inp_type in {"text", "email", "tel", ""}:
                if any(k in lowered for k in ("captcha", "checkcode", "validate", "vercode", "kaptcha", "code")):
                    if not captcha_field:
                        captcha_field = name
                elif any(k in lowered for k in ("user", "account", "login", "student", "id", "name")):
                    if not username_field:
                        username_field = name
                elif not username_field:
                    username_field = name

    username_field = username_field or "username"
    password_field = password_field or "password"

    captcha_url = ""
    for img in soup.find_all("img"):
        src = str(img.get("src", "") or img.get("data-src", "")).strip()
        if not src or src.lower().startswith("data:"):
            continue
        marker = " ".join(
            [src, str(img.get("id", "")), " ".join(img.get("class") or []), str(img.get("alt", "")), str(img.get("title", ""))]
        ).lower()
        if any(k in marker for k in ("captcha", "kaptcha", "checkcode", "validate", "vercode", "verify", "验证码")):
            candidate = urljoin(page_url, src)
            if is_school_auth_url(candidate):
                captcha_url = candidate
                break

    salt_match = re.search(
        r"CryptoJS\.SHA1\s*\(\s*['\"]([^'\"]+)['\"]\s*\+",
        text,
        re.IGNORECASE,
    )
    salt_prefix = salt_match.group(1) if salt_match else ""

    hidden_dict = dict(hidden_fields)
    is_cas = (
        "lt" in hidden_dict
        or "execution" in hidden_dict
        or "pwdEncryptSalt" in hidden_dict
        or "authserver" in urlparse(page_url).netloc.lower()
        or "cas" in urlparse(page_url).path.lower()
    )
    auth_kind = "cas" if is_cas else "eams"

    unsupported_reason = ""
    if any(k in plain for k in ("滑块", "人机验证", "请完成拼图")) or re.search(r"pwdEncryptSalt|pwdDefaultEncryptSalt", text):
        if re.search(r"pwdEncryptSalt|pwdDefaultEncryptSalt", text):
            unsupported_reason = "检测到统一身份认证前端加密脚本，建议使用桌面版「教务内嵌」标签页直接登录（零外部浏览器）。"
        else:
            unsupported_reason = "检测到交互式人机验证，请使用桌面版「教务内嵌」标签页或专用 Edge 完成登录。"

    error_message = _extract_login_error(soup)
    return LoginChallenge(
        authenticated=False,
        login_url=page_url,
        action_url=action_url,
        method=method,
        username_field=username_field,
        password_field=password_field,
        captcha_field=captcha_field,
        captcha_url=captcha_url,
        hidden_fields=tuple(hidden_fields),
        salt_prefix=salt_prefix,
        auth_kind=auth_kind,
        message=error_message,
        unsupported_reason=unsupported_reason,
    )


def _extract_login_error(soup: BeautifulSoup) -> str:
    selectors = (
        ".actionError",
        ".errorMessage",
        ".error",
        "#msg",
        "#showErrorTip",
        ".ui-state-error",
        ".alert-danger",
    )
    for selector in selectors:
        node = soup.select_one(selector)
        if node is not None:
            msg = _text(node)
            if msg:
                return msg[:200]
    return ""


@dataclass(frozen=True)
class QrLoginSession:
    provider: str           # "wechat" | "app"
    protocol: str           # "wechat_open" | "wecom" | "cas_qr" | "lyuap_wx_open" | "lyuap_wx_qr" | "lyuap_app_qr"
    login_url: str
    qr_image_url: str
    poll_url: str
    callback_url: str = ""
    submit_url: str = ""
    uuid: str = ""
    state: str = ""
    hidden_fields: tuple[tuple[str, str], ...] = ()
    qr_data_url: str = ""
    created_at: float = 0.0
    service_url: str = ""
    login_type: str = ""
    last_code: str = ""

    def public_dict(self, status: str, message: str) -> dict[str, object]:
        return {
            "provider": self.provider,
            "protocol": self.protocol,
            "status": status,
            "message": message,
            "qr_data_url": self.qr_data_url,
            "login_url": self.login_url,
            "authenticated": status == "confirmed",
        }


_LYUAP_RSA_EXPONENT = "010001"
_LYUAP_RSA_MODULUS = (
    "00b5eeb166e069920e80bebd1fea4829d3d1f3216f2aabe79b6c47a3c18dcee5"
    "fd22c2e7ac519cab59198ece036dcf289ea8201e2a0b9ded307f8fb704136eae"
    "b670286f5ad44e691005ba9ea5af04ada5367cd724b5a26fdb5120cc95b64316"
    "04bd219c6b7d83a6f8f24b43918ea988a76f93c333aa5a20991493d4eb1117e7b1"
)
_LYUAP_TAG = "lyasp"


def _lyuap_rsa_encrypt(
    plaintext: str,
    exponent_hex: str = _LYUAP_RSA_EXPONENT,
    modulus_hex: str = _LYUAP_RSA_MODULUS,
) -> str:
    """Replicate the OhDave RSA encryptedString routine used by lyuapServer."""
    e = int(exponent_hex, 16)
    m = int(modulus_hex, 16)
    high_index = (m.bit_length() - 1) // 16
    chunk_size = 2 * high_index
    raw = [ord(ch) for ch in plaintext]
    while len(raw) % chunk_size != 0 or not raw:
        raw.append(0)
    out_chunks: list[str] = []
    for i in range(0, len(raw), chunk_size):
        chunk = raw[i : i + chunk_size]
        val = 0
        for r in range(0, len(chunk), 2):
            val |= (chunk[r] + (chunk[r + 1] << 8)) << (16 * (r // 2))
        enc = pow(val, e, m)
        enc_high = (enc.bit_length() - 1) // 16 if enc > 0 else 0
        out_chunks.append("".join(f"{(enc >> (16 * idx)) & 0xFFFF:04x}" for idx in range(enc_high, -1, -1)))
    return " ".join(out_chunks)


def _lyuap_headers(referer: str, *, json_body: bool = False) -> dict[str, str]:
    token_plain = f"{_LYUAP_TAG}{int(time.time() * 1000)}"
    headers = {
        "Referer": referer,
        "X-Requested-With": "XMLHttpRequest",
        "loginToken": "loginToken",
        "loginUserToken": _lyuap_rsa_encrypt(token_plain),
    }
    if json_body:
        headers["Content-Type"] = "application/json;charset=utf-8"
    return headers


def _normalize_qr_data_url(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value.lower().startswith("data:image/"):
        return value
    if re.fullmatch(r"[A-Za-z0-9+/=\r\n]{64,}", value):
        compact = re.sub(r"\s+", "", value)
        return f"data:image/png;base64,{compact}"
    return ""


def parse_lyuap_scan_response(text: str) -> tuple[str, dict[str, str]]:
    """Parse lyuapServer /CheckScan or /weChat/wx/CheckScan JSON into (status, user_payload)."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return "waiting", {}
    if not isinstance(parsed, dict):
        return "waiting", {}
    meta = parsed.get("meta") if isinstance(parsed.get("meta"), dict) else {}
    data = parsed.get("data")
    if meta.get("success") and isinstance(data, dict):
        username = str(data.get("userName") or data.get("username") or "").strip()
        password = str(data.get("passWord") or data.get("password") or "").strip()
        service = str(data.get("service") or "").strip()
        if username:
            result = {"userName": username, "passWord": password, "service": service}
            for extra_key in ("realName", "trueName", "name", "xm", "className", "adminClass", "bj", "deptName", "college", "major", "grade"):
                extra_val = data.get(extra_key)
                if isinstance(extra_val, str) and extra_val.strip():
                    result[extra_key] = extra_val.strip()
            return "confirmed", result
    msg = str(meta.get("message") or parsed.get("message") or "").strip().lower()
    if any(k in msg for k in ("过期", "失效", "超时", "expired", "timeout")):
        return "expired", {}
    return "waiting", {}


_PROFILE_FIELDS = ("name", "student_id", "class_name", "college", "major", "grade")
_PROFILE_PLACEHOLDERS = frozenset({"", "-", "--", "—", "无", "暂无", "未知", "null", "none", "undefined", "n/a"})
_PROFILE_PRIMARY_LABELS: dict[str, tuple[str, ...]] = {
    "student_id": ("学号", "学生学号", "学工号"),
    "name": ("姓名", "学生姓名", "真实姓名", "中文姓名", "用户姓名"),
    "class_name": ("所属班级", "行政班级", "行政班", "班级", "所在班级", "班级名称", "自然班"),
    "college": ("院系", "所属院系", "学院", "所属学院", "所在学院", "所在院系", "所属部门", "部门"),
    "major": ("专业", "所属专业", "主修专业", "所在专业", "专业名称"),
    "grade": ("年级", "所在年级", "当前年级", "入学年级"),
}
_PROFILE_SECONDARY_LABELS: dict[str, tuple[str, ...]] = {
    "student_id": ("账号", "用户名", "登录名", "帐号"),
}
_ALL_PROFILE_LABELS = frozenset(
    label
    for group in (*_PROFILE_PRIMARY_LABELS.values(), *_PROFILE_SECONDARY_LABELS.values())
    for label in group
)
_LABEL_TO_PRIMARY_FIELD = {
    label: field
    for field, labels in _PROFILE_PRIMARY_LABELS.items()
    for label in labels
}
_LABEL_TO_SECONDARY_FIELD = {
    label: field
    for field, labels in _PROFILE_SECONDARY_LABELS.items()
    for label in labels
}
_MULTI_KV_LABEL_RE = re.compile(
    r"(?<![\u4e00-\u9fffA-Za-z0-9])("
    + "|".join(re.escape(lbl) for lbl in sorted(_ALL_PROFILE_LABELS, key=len, reverse=True))
    + r")\s*[:：]\s*"
)


def _normalize_profile_label(raw: str) -> str:
    return re.sub(r"[\s\u00a0\u3000]+", "", raw).strip(":：")


def _clean_profile_value(field: str, value: object) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = re.sub(r"[\s\u00a0\u3000]+", " ", str(value)).strip()
    if not text or text.lower() in _PROFILE_PLACEHOLDERS:
        return ""
    if len(text) > 64 or any(ch in text for ch in "<>{};"):
        return ""
    lowered = text.lower()
    if lowered.startswith(("http://", "https://", "javascript:")):
        return ""
    normalized = _normalize_profile_label(text)
    if normalized in _ALL_PROFILE_LABELS:
        return ""
    if field == "student_id":
        compact = text.replace(" ", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", compact):
            return ""
        return compact
    if field == "name":
        if len(text) > 30 or text.isdigit():
            return ""
        if any(bad in text for bad in ("退出", "登录", "密码", "修改", "首页", "教务", "系统", "菜单")):
            return ""
        return text
    if field == "grade":
        if len(text) > 20:
            return ""
        return text
    return text


def _profile_from_payload(payload: object) -> dict[str, str]:
    """Extract clean student profile fields from a JSON dict (CAS/EAMS API payload)."""
    if not isinstance(payload, dict):
        return {}
    mapping: dict[str, tuple[str, ...]] = {
        "student_id": ("student_id", "studentId", "stdCode", "xh", "userName", "username", "userId", "code", "account"),
        "name": ("name", "realName", "trueName", "studentName", "stdName", "xm", "fullName", "nickName"),
        "class_name": ("class_name", "className", "adminClassName", "adminClass", "bjmc", "bj", "clazzName", "clazz"),
        "college": ("college", "collegeName", "department", "deptName", "yxmc", "academy"),
        "major": ("major", "majorName", "zymc", "specialty"),
        "grade": ("grade", "gradeName", "nj"),
    }
    extracted: dict[str, str] = {}
    for field, keys in mapping.items():
        for key in keys:
            val = _clean_profile_value(field, payload.get(key))
            if val:
                extracted[field] = val
                break
    if extracted.get("name") and extracted.get("name") == extracted.get("student_id"):
        extracted.pop("name", None)
    return extracted


def _merge_student_profile(
    base: dict[str, str],
    incoming: dict[str, str],
    *,
    prefer_incoming: bool = False,
) -> dict[str, str]:
    merged = {field: base.get(field, "") for field in _PROFILE_FIELDS if base.get(field)}
    for field in _PROFILE_FIELDS:
        val = _clean_profile_value(field, incoming.get(field, ""))
        if not val:
            continue
        if prefer_incoming or not merged.get(field):
            merged[field] = val
    return merged


def _format_student_profile(profile: dict[str, str], fetched_at: str = "") -> dict[str, str] | None:
    cleaned = {field: _clean_profile_value(field, profile.get(field, "")) for field in _PROFILE_FIELDS}
    if not any(cleaned.values()):
        return None
    if fetched_at:
        cleaned["fetched_at"] = fetched_at
    elif profile.get("fetched_at"):
        cleaned["fetched_at"] = str(profile["fetched_at"])
    return cleaned


def _extract_name_id_pair(text: str) -> tuple[str, str]:
    compact = re.sub(r"[\s\u00a0\u3000]+", " ", text).strip()
    compact = re.sub(r"^(?:欢迎您?|您好|你好|当前用户|登录用户|学生)\s*[,，:：]?\s*", "", compact)
    if not compact or len(compact) > 64:
        return "", ""
    # Common EAMS header formats: "张三(2023010101)", "张三（2023010101）", "欢迎您，张三(2023010101)"
    m1 = re.search(r"([\u4e00-\u9fff·•]{2,20}|[A-Za-z][A-Za-z\s·]{1,24})\s*[（(]\s*([A-Za-z0-9_-]{5,24})\s*[）)]", compact)
    if m1:
        name = _clean_profile_value("name", m1.group(1))
        sid = _clean_profile_value("student_id", m1.group(2))
        if name and sid:
            return name, sid
    m2 = re.search(r"([A-Za-z0-9_-]{5,24})\s*[（(]\s*([\u4e00-\u9fff·•]{2,20})\s*[）)]", compact)
    if m2:
        sid = _clean_profile_value("student_id", m2.group(1))
        name = _clean_profile_value("name", m2.group(2))
        if name and sid:
            return name, sid
    return "", ""


def _is_label_cell(cell: Tag) -> bool:
    classes = {c.lower() for c in (cell.get("class") or [])}
    if "title" in classes or "label" in classes:
        return True
    raw = _text(cell)
    if raw.endswith((":", "：")):
        return True
    return _normalize_profile_label(raw) in _ALL_PROFILE_LABELS


def parse_student_profile(content: bytes | str, page_url: str = "") -> dict[str, str]:
    """Extract student personal info (name, student_id, class_name, college, major, grade) from EAMS HTML/JSON."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content or "")
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            nested = parsed.get("data") if isinstance(parsed.get("data"), dict) else None
            merged = _profile_from_payload(parsed)
            if nested:
                merged = _merge_student_profile(merged, _profile_from_payload(nested), prefer_incoming=True)
            return merged

    soup = BeautifulSoup(text, "html.parser")
    if soup.find("input", attrs={"type": re.compile(r"^password$", re.IGNORECASE)}):
        return {}
    plain = " ".join(soup.get_text(" ", strip=True).split())
    if not plain or (page_url and _looks_like_login(page_url, plain)):
        return {}

    primary: dict[str, str] = {}
    secondary: dict[str, str] = {}

    def record_pair(raw_label: str, raw_value: str) -> None:
        norm_label = _normalize_profile_label(raw_label)
        if norm_label in _LABEL_TO_PRIMARY_FIELD:
            field = _LABEL_TO_PRIMARY_FIELD[norm_label]
            val = _clean_profile_value(field, raw_value)
            if val and not primary.get(field):
                primary[field] = val
        elif norm_label in _LABEL_TO_SECONDARY_FIELD:
            field = _LABEL_TO_SECONDARY_FIELD[norm_label]
            val = _clean_profile_value(field, raw_value)
            if val and not secondary.get(field):
                secondary[field] = val

    def try_inline_kv(cell_text: str) -> bool:
        multi = list(_MULTI_KV_LABEL_RE.finditer(cell_text))
        if len(multi) >= 2:
            matched_any = False
            for idx_m, m in enumerate(multi):
                end_pos = multi[idx_m + 1].start() if idx_m + 1 < len(multi) else len(cell_text)
                val_slice = cell_text[m.end() : end_pos].strip(" \t\r\n,，;；|/")
                if val_slice:
                    record_pair(m.group(1), val_slice)
                    matched_any = True
            return matched_any
        match = re.match(r"^\s*([^\s:：]{1,12}(?:[\s\u00a0\u3000]+[^\s:：]{1,6})?)\s*[:：]\s*(.+?)\s*$", cell_text)
        if not match:
            return False
        norm = _normalize_profile_label(match.group(1))
        if norm in _ALL_PROFILE_LABELS:
            record_pair(match.group(1), match.group(2))
            return True
        return False

    # 1. HTML tables (e.g. Supwisdom EAMS stdDetail.action <table id="studentInfoTb" class="infoTable">)
    for row in soup.find_all("tr"):
        cells = row.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        idx = 0
        while idx < len(cells):
            cell_text = _text(cells[idx])
            if try_inline_kv(cell_text):
                idx += 1
                continue
            norm = _normalize_profile_label(cell_text)
            if norm in _ALL_PROFILE_LABELS and idx + 1 < len(cells):
                next_cell = cells[idx + 1]
                if not _is_label_cell(next_cell):
                    record_pair(cell_text, _text(next_cell))
                    idx += 2
                    continue
            idx += 1

    # 2. Definition lists (<dl><dt>...</dt><dd>...</dd></dl>)
    for dt in soup.find_all("dt"):
        dd = dt.find_next_sibling("dd")
        if dd is not None:
            record_pair(_text(dt), _text(dd))

    # 3. Short leaf elements with "Label：Value" (e.g. homeExt info cards)
    for tag in soup.find_all(["li", "p", "span", "div"]):
        if tag.find(["table", "ul", "ol", "dl", "form"]):
            continue
        tag_text = _text(tag)
        if not tag_text or len(tag_text) > 90:
            continue
        if ":" in tag_text or "：" in tag_text:
            try_inline_kv(tag_text)

    # 4. EAMS header personal-name / security/my.action / welcome elements: "张三(2023010101)"
    for tag in soup.find_all(["a", "span", "div", "strong", "em", "p", "li"]):
        if tag.find(["table", "form"]):
            continue
        href = str(tag.get("href", "")).lower()
        marker = " ".join(
            [str(tag.get("id", "")), " ".join(tag.get("class") or []), str(tag.get("title", "")), href]
        ).lower()
        if not any(
            k in marker
            for k in (
                "personal-name",
                "person_title",
                "user-name",
                "user_name",
                "username",
                "student-name",
                "std-info",
                "user-info",
                "user_info",
                "person_info",
                "welcome",
                "security/my.action",
                "stddetail.action",
            )
        ):
            continue
        tag_text = _text(tag)
        name_val, sid_val = _extract_name_id_pair(tag_text)
        if name_val and not primary.get("name"):
            primary["name"] = name_val
        if sid_val and not primary.get("student_id"):
            primary["student_id"] = sid_val
        elif "person_title_1" in marker and not primary.get("name"):
            cleaned_name = _clean_profile_value("name", tag_text)
            if cleaned_name:
                primary["name"] = cleaned_name
        elif "person_title_2" in marker and not primary.get("student_id"):
            cleaned_sid = _clean_profile_value("student_id", tag_text)
            if cleaned_sid:
                primary["student_id"] = cleaned_sid

    # 5. Conservative plain-text fallback for inline header strings like "欢迎您，张三(2023010101)"
    if not primary.get("name") or not primary.get("student_id"):
        for match in re.finditer(r"(?:欢迎您?|当前用户|登录用户|学生)\s*[,，:：]?\s*([^\s,，。;；]{2,40})", plain):
            name_val, sid_val = _extract_name_id_pair(match.group(1))
            if name_val and not primary.get("name"):
                primary["name"] = name_val
            if sid_val and not primary.get("student_id"):
                primary["student_id"] = sid_val

    return _merge_student_profile(secondary, primary, prefer_incoming=True)


def _extract_std_detail_suburls(content: bytes | str, page_url: str) -> list[str]:
    """Find EAMS stdDetail sub-action URLs (e.g. stdDetail!innerIndex.action) referenced in HTML/JS."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content or "")
    candidates: list[str] = []
    seen: set[str] = set()
    skip_words = ("picture", "photo", "image", "export", "print", "download", "alter", "punish", "reward", "contact", "family")
    for match in re.finditer(r"['\"]([^'\"\s<>]*stdDetail![A-Za-z0-9_]+\.action(?:\?[^'\"\s<>]*)?)['\"]", text, re.IGNORECASE):
        raw = match.group(1).replace("&amp;", "&")
        lowered = raw.lower()
        if any(word in lowered for word in skip_words):
            continue
        full = urljoin(page_url, raw)
        if is_school_eams_url(full) and full not in seen:
            seen.add(full)
            candidates.append(full)
    # Prioritize innerIndex / info / baseInfo sub-pages.
    candidates.sort(key=lambda u: 0 if any(k in u.lower() for k in ("innerindex", "baseinfo", "!info", "stdinfo")) else 1)
    return candidates[:3]


def _extract_lyuap_ticket(payload: object) -> tuple[str, str, str, str]:
    """Extract (ticket, tgt, error_code, error_detail) from lyuapServer /v1/tickets response."""
    if isinstance(payload, dict):
        nested = payload.get("data")
        if isinstance(nested, dict) and nested.get("code"):
            code = str(nested.get("code") or "").strip()
            detail = str(nested.get("data") or nested.get("tips") or "").strip()
            return "", "", code, detail
        ticket = str(
            payload.get("ticket")
            or (nested.get("ticket") if isinstance(nested, dict) else "")
            or ""
        ).strip()
        tgt = str(
            payload.get("tgt")
            or (nested.get("tgt") if isinstance(nested, dict) else "")
            or (nested if isinstance(nested, str) else "")
            or ""
        ).strip()
        return (ticket or tgt), tgt, "", ""
    if isinstance(payload, str):
        cleaned = payload.strip().strip('"').strip("'")
        return cleaned, cleaned, "", ""
    return "", "", "", ""


def _describe_lyuap_ticket_error(code: str, detail: str = "") -> str:
    upper = code.strip().upper()
    mapping = {
        "NOUSER": "扫码认证未通过（未匹配到有效校园账号），请刷新二维码重试。",
        "PASSERROR": "扫码认证凭证校验失败，请刷新二维码重试。",
        "USERDISABLED": "该校园账号已被停用，请联系学校信息中心处理。",
        "USERLOCK": "该校园账号当前处于锁定状态，请稍后重试或联系管理员。",
        "TWOVERIFY": "该账号已开启二次验证，请先在内置教务页或专用浏览器完成登录。",
        "ISMODIFYPASS": "统一身份认证要求先修改密码，请先在内置教务页或浏览器完成修改。",
        "ISBINDOTP": "统一身份认证要求先绑定动态口令，请先在内置教务页或浏览器完成绑定。",
        "ISPHONEOREMAILORANSWER": "统一身份认证要求补充安全校验信息，请先在内置教务页或浏览器登录一次。",
        "ISBINDWX": "该账号尚未完成微信绑定，请先在内置教务页或浏览器中扫码绑定。",
        "ISBINDDING": "统一身份认证要求完成账号绑定，请先在内置教务页或浏览器中操作。",
        "NETWORKCOMMITMENT": "统一身份认证要求确认网络行为承诺书，请先在内置教务页或浏览器完成确认。",
        "PENDINGACTIVATE": "该校园账号尚未激活，请先在浏览器完成账号激活。",
        "NOREGISTER": "当前账号尚未开通教务系统访问权限，请联系管理员。",
        "NOAUTHORIZATION": "当前账号无权访问教务系统，请确认账号权限。",
        "PEOPLEMOREACCOUNT": "检测到该扫码账号关联了多个校园身份，请使用内置教务页或专用浏览器登录并选择对应身份。",
    }
    if upper in mapping:
        return mapping[upper]
    return f"统一身份认证返回状态 {code}（{detail or '请使用内置教务页完成登录'}）。"


def parse_qr_entry(content: bytes | str, page_url: str, provider: str) -> dict[str, object]:
    """Discover WeChat / WeCom / Campus App QR login endpoints from an EAMS or CAS login page."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    soup = BeautifulSoup(text, "html.parser")
    normalized_provider = "wechat" if provider == "wechat" else "app"

    hidden_fields: list[tuple[str, str]] = []
    submit_url = ""
    for form in soup.find_all("form"):
        action = str(form.get("action", "")).strip()
        if action and not submit_url:
            submit_url = urljoin(page_url, action)
        for inp in form.find_all("input", attrs={"type": re.compile(r"^hidden$", re.IGNORECASE)}):
            name = str(inp.get("name", "")).strip()
            if name:
                hidden_fields.append((name, str(inp.get("value", ""))))

    if normalized_provider == "wechat":
        # 1. Direct WeChat Open / WeCom OAuth URL or iframe on the SSO page.
        wx_patterns = (
            r"https://open\.weixin\.qq\.com/connect/qrconnect[^\s'\"<>]+",
            r"https://open\.work\.weixin\.qq\.com/wwopen/sso/qrConnect[^\s'\"<>]+",
            r"https://login\.work\.weixin\.qq\.com/wwlogin/sso/login[^\s'\"<>]+",
        )
        for pattern in wx_patterns:
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                candidate = m.group(0).replace("&amp;", "&")
                if is_qr_provider_url(candidate):
                    return {"kind": "oauth_page", "url": candidate, "hidden_fields": tuple(hidden_fields), "submit_url": submit_url}

        # 2. School SSO WeChat link / button (e.g. /authserver/combinedLogin.do?type=weixin, wxLogin, wechat).
        for tag in soup.find_all(["a", "button", "div", "li", "iframe"]):
            attrs = " ".join(str(tag.get(a, "")) for a in ("href", "src", "onclick", "data-url", "id", "class", "title"))
            label = _text(tag) if isinstance(tag, Tag) else ""
            marker = f"{attrs} {label}".lower()
            if not any(k in marker for k in ("weixin", "wechat", "wxlogin", "微信", "企业微信", "wwopen")):
                continue
            raw_href = str(tag.get("href", "") or tag.get("src", "") or tag.get("data-url", "")).strip()
            if not raw_href or raw_href.lower().startswith("javascript:"):
                raw_href = _embedded_url(str(tag.get("onclick", "")))
            if raw_href:
                candidate = urljoin(page_url, raw_href.replace("&amp;", "&"))
                if is_qr_provider_url(candidate):
                    return {"kind": "oauth_page", "url": candidate, "hidden_fields": tuple(hidden_fields), "submit_url": submit_url}

    # 3. Campus CAS / Authserver QR API (金智 authserver/qrCode/* or campus app / unified QR).
    token_match = re.search(r"['\"]([^'\"\s]*(?:qrCode/getToken|getQrToken|qrcode/token)[^'\"\s]*)['\"]", text, re.IGNORECASE)
    code_match = re.search(r"['\"]([^'\"\s]*(?:qrCode/getCode|getQrCode|qrcode/image|qr/code)[^'\"\s]*)['\"]", text, re.IGNORECASE)
    status_match = re.search(r"['\"]([^'\"\s]*(?:qrCode/getStatus|getQrStatus|qrcode/status|qr/status|checkQr)[^'\"\s]*)['\"]", text, re.IGNORECASE)
    if token_match or (code_match and status_match):
        token_url = urljoin(page_url, token_match.group(1).replace("&amp;", "&")) if token_match else ""
        code_url = urljoin(page_url, code_match.group(1).replace("&amp;", "&")) if code_match else ""
        status_url = urljoin(page_url, status_match.group(1).replace("&amp;", "&")) if status_match else ""
        if (not token_url or is_qr_provider_url(token_url)) and (not code_url or is_qr_provider_url(code_url)):
            return {
                "kind": "cas_qr",
                "token_url": token_url,
                "code_url": code_url,
                "status_url": status_url,
                "submit_url": submit_url or page_url,
                "hidden_fields": tuple(hidden_fields),
            }

    # 4. Standard 金智 authserver convention when page URL contains /authserver/.
    parsed_page = urlparse(page_url)
    if "/authserver/" in parsed_page.path.lower() and is_school_auth_url(page_url):
        base = f"{parsed_page.scheme}://{parsed_page.netloc}/authserver/"
        return {
            "kind": "cas_qr",
            "token_url": urljoin(base, "qrCode/getToken"),
            "code_url": urljoin(base, "qrCode/getCode"),
            "status_url": urljoin(base, "qrCode/getStatus.htl"),
            "submit_url": submit_url or page_url,
            "hidden_fields": tuple(hidden_fields),
        }

    # 4b. 联奕统一身份认证 SPA (/lyuapServer/login?service=...).
    if is_school_auth_url(page_url):
        lyuap_match = re.search(r"(/[^/?#]*lyuapServer)(?:/|$)", parsed_page.path, re.IGNORECASE)
        lyuap_prefix = lyuap_match.group(1) if lyuap_match else ""
        if not lyuap_prefix and re.search(r"/lyuapServer(?:/|['\"])", text, re.IGNORECASE):
            lyuap_prefix = "/lyuapServer"
        elif not lyuap_prefix and ("id=root" in text or 'id="root"' in text) and "wxlogin.js" in text.lower():
            lyuap_prefix = "/lyuapServer"
        if lyuap_prefix:
            parsed_q = parse_qs(parsed_page.query)
            service_url = parsed_q.get("service", [""])[0].strip() or EAMS_HOME_URL
            return {
                "kind": "lyuap_qr",
                "cas_base": f"{parsed_page.scheme}://{parsed_page.netloc}{lyuap_prefix}",
                "service_url": service_url,
                "hidden_fields": tuple(hidden_fields),
                "submit_url": submit_url or page_url,
            }

    # 5. Direct QR <img> element on login page (e.g. 第一师范 APP 扫码 tab).
    for img in soup.find_all("img"):
        src = str(img.get("src", "") or img.get("data-src", "")).strip()
        marker = " ".join([src, str(img.get("id", "")), " ".join(img.get("class") or []), str(img.get("alt", ""))]).lower()
        if src and any(k in marker for k in ("qrcode", "qr_code", "qr-code", "qrimg", "扫码", "二维码")):
            candidate = urljoin(page_url, src.replace("&amp;", "&"))
            if is_qr_provider_url(candidate):
                return {
                    "kind": "cas_qr",
                    "token_url": "",
                    "code_url": candidate,
                    "status_url": urljoin(page_url, status_match.group(1).replace("&amp;", "&")) if status_match else "",
                    "submit_url": submit_url or page_url,
                    "hidden_fields": tuple(hidden_fields),
                }

    return {"kind": "none", "hidden_fields": tuple(hidden_fields), "submit_url": submit_url}


def parse_wechat_poll_response(text: str) -> tuple[str, str]:
    """Parse WeChat Open lp.open.weixin.qq.com poll JS snippet into (status, code)."""
    code_match = re.search(r"wx_errcode\s*=\s*(\d+)", text)
    if not code_match:
        return "waiting", ""
    errcode = int(code_match.group(1))
    if errcode == 405:
        wx_code_match = re.search(r"wx_code\s*=\s*['\"]([^'\"]+)['\"]", text)
        return "confirmed", (wx_code_match.group(1) if wx_code_match else "")
    if errcode == 404:
        return "scanned", ""
    if errcode in {402, 403, 500}:
        return "expired", ""
    return "waiting", ""


def parse_wecom_poll_response(text: str) -> tuple[str, str]:
    """Parse WeCom QR poll JSON/JSONP response into (status, auth_code)."""
    status_match = re.search(r"['\"]?status['\"]?\s*:\s*['\"]([A-Z_]+)['\"]", text)
    status_raw = status_match.group(1) if status_match else ""
    if status_raw == "QRCODE_SCAN_SUCC":
        code_match = re.search(r"['\"]?auth_code['\"]?\s*:\s*['\"]([^'\"]+)['\"]", text)
        return "confirmed", (code_match.group(1) if code_match else "")
    if status_raw == "QRCODE_SCAN_ING":
        return "scanned", ""
    if status_raw in {"QRCODE_SCAN_ERR", "QRCODE_SCAN_FAIL", "QRCODE_SCAN_TIMEOUT"}:
        return "expired", ""
    return "waiting", ""


def parse_cas_qr_status_response(text: str) -> tuple[str, str]:
    """Parse JinZhi / Campus CAS QR status response ('0'|'1'|'2'|'3' or JSON) into (status, detail_url)."""
    stripped = text.strip().strip('"').strip("'")
    if stripped == "0":
        return "waiting", ""
    if stripped == "1":
        return "scanned", ""
    if stripped == "2":
        return "confirmed", ""
    if stripped in {"3", "-1", "4"}:
        return "expired", ""
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        nested = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        redirect_url = ""
        for container in (parsed, nested):
            for key in ("url", "redirectUrl", "redirect_url", "location"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    redirect_url = val.strip()
                    break
            if redirect_url:
                break
        candidates = []
        for container in (parsed, nested):
            for key in ("status", "code", "state"):
                if key in container and container[key] is not None:
                    candidates.append(container[key])
        for raw_val in candidates:
            if isinstance(raw_val, bool):
                continue
            val_str = str(raw_val).strip().lower()
            if val_str in {"2", "confirmed", "success", "ok"}:
                return "confirmed", redirect_url
            if val_str in {"1", "scanned"}:
                return "scanned", ""
            if val_str in {"3", "-1", "4", "expired", "timeout"}:
                return "expired", ""
            if val_str in {"0", "waiting"}:
                return "waiting", ""
        return "waiting", ""
    url_match = re.search(r"['\"]?(?:url|redirectUrl|redirect_url|location)['\"]?\s*:\s*['\"]([^'\"]+)['\"]", text, re.IGNORECASE)
    redirect_url = url_match.group(1) if url_match else ""
    if re.search(r"['\"]?(?:status|code)['\"]?\s*:\s*(?:2(?![0-9])|['\"](?:2|confirmed|success|ok)['\"])", text, re.IGNORECASE):
        return "confirmed", redirect_url
    if re.search(r"['\"]?(?:status|code)['\"]?\s*:\s*(?:1(?![0-9])|['\"](?:1|scanned)['\"])", text, re.IGNORECASE):
        return "scanned", ""
    if re.search(r"['\"]?(?:status|code)['\"]?\s*:\s*(?:(?:3|-1|4)(?![0-9])|['\"](?:3|-1|4|expired|timeout)['\"])", text, re.IGNORECASE):
        return "expired", ""
    return "waiting", ""


@dataclass(frozen=True)
class _CachedLesson:
    course_serial: str
    course_code: str
    course_name: str
    lesson_id: str
    elected: bool | None
    credits: object
    time_slots: object
    default_selected_limit: str
    action: SelectionAction | None


@dataclass(frozen=True)
class ClockSample:
    index: int
    method: str
    url: str
    status_code: int
    local_start: float
    local_end: float
    rtt_ms: float
    server_date_header: str
    server_epoch: float
    offset_low_ms: float
    offset_high_ms: float
    midpoint_offset_ms: float
    used: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "method": self.method,
            "url": self.url,
            "status_code": self.status_code,
            "local_start": self.local_start,
            "local_end": self.local_end,
            "rtt_ms": round(self.rtt_ms, 2),
            "server_date_header": self.server_date_header,
            "server_epoch": self.server_epoch,
            "offset_low_ms": round(self.offset_low_ms, 2),
            "offset_high_ms": round(self.offset_high_ms, 2),
            "midpoint_offset_ms": round(self.midpoint_offset_ms, 2),
            "used": self.used,
        }


def summarize_clock_samples(samples: list[ClockSample]) -> tuple[dict[str, object], list[ClockSample]]:
    """Compute a high-precision clock offset estimate from HTTP Date header intervals.

    Each HTTP Date header represents a truncated integer second D, meaning the true
    server time at response generation satisfied D <= T_server < D + 1. Combined with
    the local request window [t_start, t_end], every sample constrains the true clock
    offset (T_server - T_local) to [D - t_end, D + 1 - t_start]. Intersecting multiple
    samples taken across a 1-second boundary narrows uncertainty well below 1 second.
    """
    if not samples:
        return {
            "calibrated": False,
            "sample_count": 0,
            "used_count": 0,
            "offset_seconds": 0.0,
            "offset_ms": 0.0,
            "uncertainty_ms": None,
            "interval_low_ms": None,
            "interval_high_ms": None,
            "rtt_min_ms": None,
            "rtt_median_ms": None,
            "rtt_max_ms": None,
            "recommended_lead_ms": 0.0,
            "algorithm": "none",
            "second_boundary_crossed": False,
        }, []

    rtts = [sample.rtt_ms for sample in samples]
    rtt_min = min(rtts)
    rtt_median = statistics.median(rtts)
    rtt_max = max(rtts)
    unique_seconds = {int(sample.server_epoch) for sample in samples}
    boundary_crossed = len(unique_seconds) >= 2

    def _intersect(candidates: list[ClockSample]) -> tuple[float, float]:
        return max(s.offset_low_ms for s in candidates), min(s.offset_high_ms for s in candidates)

    used_indices = {sample.index for sample in samples}
    low, high = _intersect(samples)
    algorithm = "interval_intersection"

    if low > high and len(samples) >= 3:
        # Retry intersection with the lowest-RTT 75% subset to drop transient network spikes.
        ranked = sorted(samples, key=lambda item: item.rtt_ms)
        keep_count = max(2, (len(ranked) * 3) // 4)
        trimmed = ranked[:keep_count]
        t_low, t_high = _intersect(trimmed)
        if t_low <= t_high:
            low, high = t_low, t_high
            used_indices = {sample.index for sample in trimmed}
            algorithm = "interval_intersection_trimmed"

    annotated = [
        ClockSample(
            index=s.index,
            method=s.method,
            url=s.url,
            status_code=s.status_code,
            local_start=s.local_start,
            local_end=s.local_end,
            rtt_ms=s.rtt_ms,
            server_date_header=s.server_date_header,
            server_epoch=s.server_epoch,
            offset_low_ms=s.offset_low_ms,
            offset_high_ms=s.offset_high_ms,
            midpoint_offset_ms=s.midpoint_offset_ms,
            used=s.index in used_indices,
        )
        for s in samples
    ]

    if low <= high:
        offset_ms = (low + high) / 2.0
        uncertainty_ms = (high - low) / 2.0
        interval_low_ms: float | None = low
        interval_high_ms: float | None = high
    else:
        midpoints = [s.midpoint_offset_ms for s in samples]
        offset_ms = statistics.median(midpoints)
        uncertainty_ms = max(50.0, (max(midpoints) - min(midpoints)) / 2.0)
        interval_low_ms = None
        interval_high_ms = None
        algorithm = "median_midpoint"

    # One-way network transit estimate as a practical default lead time for scheduled start.
    recommended_lead_ms = round(max(0.0, min(rtt_min, rtt_median) / 2.0), 1)
    return {
        "calibrated": True,
        "sample_count": len(annotated),
        "used_count": sum(1 for item in annotated if item.used),
        "offset_seconds": round(offset_ms / 1000.0, 4),
        "offset_ms": round(offset_ms, 2),
        "uncertainty_ms": round(uncertainty_ms, 2),
        "interval_low_ms": round(interval_low_ms, 2) if interval_low_ms is not None else None,
        "interval_high_ms": round(interval_high_ms, 2) if interval_high_ms is not None else None,
        "rtt_min_ms": round(rtt_min, 2),
        "rtt_median_ms": round(rtt_median, 2),
        "rtt_max_ms": round(rtt_max, 2),
        "recommended_lead_ms": recommended_lead_ms,
        "algorithm": algorithm,
        "second_boundary_crossed": boundary_crossed,
    }, annotated


def classify_selection_text(value: str) -> str | None:
    normalized = " ".join(value.split())
    if any(text in normalized for text in VERIFICATION_TEXTS):
        return "VERIFICATION_REQUIRED"
    if any(text in normalized for text in FAILURE_TEXTS) or classify_failure_reason(normalized) != "UNKNOWN":
        return "SELECTION_FAILED"
    if any(text in normalized for text in SUCCESS_TEXTS):
        return "SELECTION_SUCCESS"
    return None


def parse_course_page(
    content: bytes | str,
    page_url: str,
    configured_selection_url: str = "",
    count_content: bytes | str = "",
) -> tuple[list[CourseRow], dict[str, SelectionAction]]:
    """Parse a server-rendered EAMS table and retain the HTTP action for each row."""
    data_rows, data_actions = _parse_data_action_payload(
        content,
        page_url,
        configured_selection_url,
        count_content,
    )
    if data_rows:
        return data_rows, data_actions

    soup = BeautifulSoup(content, "html.parser")
    token_fields = _csrf_fields(soup)
    elected_lesson_ids = _elected_lesson_ids(str(soup))
    rows: list[CourseRow] = []
    actions: dict[str, SelectionAction] = {}
    for table in soup.find_all("table"):
        table_rows = table.find_all("tr")
        header_index = -1
        labels: list[str] = []
        for index, table_row in enumerate(table_rows):
            candidate = [_text(cell) for cell in table_row.find_all(["th", "td"], recursive=False)]
            if COURSE_SERIAL_HEADER in candidate and COURSE_CODE_HEADER in candidate and CAPACITY_HEADER in candidate:
                header_index = index
                labels = candidate
                break
        if header_index < 0:
            continue
        serial_index = labels.index(COURSE_SERIAL_HEADER)
        code_index = labels.index(COURSE_CODE_HEADER)
        name_index = labels.index(COURSE_NAME_HEADER) if COURSE_NAME_HEADER in labels else -1
        capacity_index = labels.index(CAPACITY_HEADER)
        for table_row in table_rows[header_index + 1 :]:
            cells = table_row.find_all(["th", "td"], recursive=False)
            required = max(serial_index, code_index, capacity_index, name_index)
            if len(cells) <= required:
                continue
            row_source = str(table_row)
            lesson_id = _lesson_id(row_source)
            action = _selection_action(table_row, page_url, configured_selection_url, token_fields, lesson_id)
            row_text = _text(table_row)
            elected: bool | None = None
            if lesson_id and lesson_id in elected_lesson_ids:
                elected = True
            elif WITHDRAW_TEXT in row_text or re.search(r"\belected\s*:\s*true\b", row_source, re.IGNORECASE):
                elected = True
            elif action is not None:
                elected = False
            raw = {
                "course_serial": _text(cells[serial_index]),
                "course_code": _text(cells[code_index]),
                "course_name": _text(cells[name_index]) if name_index >= 0 else "",
                "selected_limit": _text(cells[capacity_index]),
                "lesson_id": lesson_id or (action.lesson_id if action is not None else ""),
                "elected": elected,
            }
            parsed = parse_course_rows([raw])
            if not parsed:
                continue
            course = parsed[0]
            rows.append(course)
            if action is not None:
                actions[course.course_serial] = action
        if rows:
            break
    return rows, actions


def _parse_data_action_payload(
    content: bytes | str,
    page_url: str,
    configured_selection_url: str = "",
    count_content: bytes | str = "",
) -> tuple[list[CourseRow], dict[str, SelectionAction]]:
    lessons, inline_counts = _parse_data_action_catalog(
        content,
        page_url,
        configured_selection_url,
    )
    if not lessons:
        return [], {}
    count_maps = dict(inline_counts)
    if count_content:
        count_text = count_content.decode("utf-8", errors="replace") if isinstance(count_content, bytes) else count_content
        live_counts = _parse_lesson_count_maps(count_text)
        return _materialize_catalog_rows(lessons, live_counts, require_live=True)
    return _materialize_catalog_rows(lessons, count_maps)


def _parse_data_action_catalog(
    content: bytes | str,
    page_url: str,
    configured_selection_url: str = "",
    token_fields: dict[str, str] | None = None,
) -> tuple[list[_CachedLesson], dict[str, tuple[int, int]]]:
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    lessons_source = _extract_js_assigned_value(text, "lessonJSONs")
    if not lessons_source:
        return [], {}

    inline_counts = _parse_lesson_count_maps(text)
    selection_url = configured_selection_url or _derive_selection_url(page_url)
    selection_url_allowed = bool(selection_url and is_course_selection_url(selection_url))
    lessons: list[_CachedLesson] = []
    for object_source in _iter_js_array_objects(lessons_source):
        fields = _parse_js_object_fields(object_source)
        lesson_id = _field_text(fields, "id", "lessonId", "lesson_id")
        course_serial = _field_text(fields, "no", "courseSerial", "course_serial", "courseNo", "lessonNo")
        if not course_serial:
            continue
        raw_time_slots = fields.get("timeSlots", fields.get("time_slots"))
        if raw_time_slots in (None, "", "[]"):
            parsed_arrange = _parse_arrange_info(object_source)
            if parsed_arrange:
                raw_time_slots = parsed_arrange
        group_id = _default_lesson_group(object_source)
        action: SelectionAction | None = None
        if lesson_id and selection_url_allowed:
            action_data = dict(token_fields or {})
            action_data.update(dict(_native_selection_fields(lesson_id, group_id)))
            action = SelectionAction(
                "POST",
                selection_url,
                tuple(action_data.items()),
                lesson_id,
            )
        lessons.append(
            _CachedLesson(
                course_serial=course_serial,
                course_code=_field_text(fields, "code", "courseCode", "course_code"),
                course_name=_field_text(fields, "name", "courseName", "course_name"),
                lesson_id=lesson_id,
                elected=_field_bool(fields, "elected", "isElected", "hasSelected", "selected"),
                credits=fields.get("credits", fields.get("credit")),
                time_slots=raw_time_slots,
                default_selected_limit=_selected_limit(fields, None),
                action=action,
            )
        )
    return lessons, inline_counts


def _materialize_catalog_rows(
    lessons: list[_CachedLesson],
    count_maps: dict[str, tuple[int, int]],
    token_fields: dict[str, str] | None = None,
    *, require_live: bool = False,
) -> tuple[list[CourseRow], dict[str, SelectionAction]]:
    raw_rows: list[dict[str, object]] = []
    actions: dict[str, SelectionAction] = {}
    for lesson in lessons:
        count_pair = count_maps.get(lesson.lesson_id)
        if count_pair is not None:
            selected_limit = f"{count_pair[0]}/{count_pair[1]}"
        elif require_live:
            selected_limit = "0/0"  # Parsed below with counts_known=False.
        else:
            selected_limit = lesson.default_selected_limit
        if not selected_limit:
            continue
        raw_rows.append(
            {
                "course_serial": lesson.course_serial,
                "counts_known": not require_live or count_pair is not None,
                "course_code": lesson.course_code,
                "course_name": lesson.course_name,
                "selected_limit": selected_limit,
                "lesson_id": lesson.lesson_id,
                "elected": lesson.elected,
                "credits": lesson.credits,
                "time_slots": lesson.time_slots,
            }
        )
        if lesson.action is not None:
            if token_fields:
                merged = dict(lesson.action.data)
                merged.update(token_fields)
                actions[lesson.course_serial] = SelectionAction(
                    lesson.action.method,
                    lesson.action.url,
                    tuple(merged.items()),
                    lesson.action.lesson_id,
                )
            else:
                actions[lesson.course_serial] = lesson.action
    return parse_course_rows(raw_rows), actions


def _expand_weeks_text(raw_weeks: str) -> list[int]:
    """Expand EAMS week expressions such as '1-16', '1-8,10-16', '1-15单', '2-16双'."""
    weeks: list[int] = []
    seen: set[int] = set()
    for part in re.split(r"[,，;；\s]+", raw_weeks.strip()):
        if not part:
            continue
        odd_only = "单" in part
        even_only = "双" in part
        range_match = re.search(r"(\d+)\s*[-~至到]\s*(\d+)", part)
        if range_match:
            start_w, end_w = int(range_match.group(1)), int(range_match.group(2))
            if start_w > end_w:
                start_w, end_w = end_w, start_w
            for w in range(max(1, start_w), min(60, end_w) + 1):
                if odd_only and w % 2 == 0:
                    continue
                if even_only and w % 2 == 1:
                    continue
                if w not in seen:
                    seen.add(w)
                    weeks.append(w)
        else:
            for token in re.findall(r"\d+", part):
                w = int(token)
                if 1 <= w <= 60 and w not in seen:
                    if odd_only and w % 2 == 0:
                        continue
                    if even_only and w % 2 == 1:
                        continue
                    seen.add(w)
                    weeks.append(w)
    return weeks


def _parse_arrange_info(object_source: str) -> list[list[int]]:
    """Parse EAMS lessonJSONs `arrangeInfo` items into [week, weekday, first, last] slots."""
    arrange_source = _extract_js_assigned_value(object_source, "arrangeInfo")
    if not arrange_source:
        return []
    slots: list[list[int]] = []
    for item_source in _iter_js_array_objects(arrange_source):
        fields = _parse_js_object_fields(item_source)
        day = _field_int(fields, "weekDay", "weekday", "day")
        start = _field_int(fields, "startUnit", "startSection", "start")
        end = _field_int(fields, "endUnit", "endSection", "end")
        if day is None or start is None or end is None:
            continue
        if not (1 <= day <= 7 and 1 <= start <= end <= 30):
            continue
        week_state = _field_text(fields, "weekState", "weekstate")
        weeks: list[int] = []
        if week_state and set(week_state) <= {"0", "1"}:
            # EAMS weekState reserves index 0 as a leading '0' (week 1 is index 1, length >= 20 or 53).
            if len(week_state) >= 20 and week_state[0] == "0":
                weeks = [idx for idx, ch in enumerate(week_state) if ch == "1" and 1 <= idx <= 60]
            elif week_state[0] == "0" and len(week_state) > 1 and not _field_text(fields, "weeks"):
                # Short bitstring starting with '0': prefer 1-indexed only if odd length (e.g. 17/21), else 0-indexed.
                if len(week_state) % 2 == 1:
                    weeks = [idx for idx, ch in enumerate(week_state) if ch == "1" and 1 <= idx <= 60]
                else:
                    weeks = [idx + 1 for idx, ch in enumerate(week_state) if ch == "1" and 1 <= idx + 1 <= 60]
            else:
                weeks = [idx + 1 for idx, ch in enumerate(week_state) if ch == "1" and 1 <= idx + 1 <= 60]
        if not weeks:
            raw_weeks = _field_text(fields, "weeks")
            if raw_weeks:
                weeks = _expand_weeks_text(raw_weeks)
        if not weeks:
            weeks = [1]
        for week in weeks:
            slots.append([week, day, start, end])
    return slots


def _default_lesson_group(object_source: str) -> str:
    groups_source = _extract_js_assigned_value(object_source, "schLessonGroups")
    if not groups_source:
        return "0"
    for item_source in _iter_js_array_objects(groups_source):
        fields = _parse_js_object_fields(item_source)
        group_id = _field_text(fields, "id", "groupId", "lessonGroupId")
        if group_id and group_id.isdigit():
            return group_id
    return "0"


def _extract_js_assigned_value(source: str, name: str) -> str:
    pattern = re.compile(rf"(?<![\w$])['\"]?{re.escape(name)}['\"]?\s*(?::|=)\s*", re.IGNORECASE)
    match = pattern.search(source)
    if match is None:
        return ""
    index = match.end()
    while index < len(source) and source[index].isspace():
        index += 1
    if index >= len(source) or source[index] not in "[{":
        return ""
    end = _balanced_end(source, index)
    return source[index:end] if end > index else ""


def parse_selected_course_serials(content: bytes | str) -> tuple[set[str], bool]:
    """Read the authoritative selected-course list from EAMS defaultPage."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    source = _extract_js_assigned_value(text, "takedLessonsStr")
    if not source:
        return set(), False
    serials: set[str] = set()
    for object_source in _iter_js_array_objects(source):
        fields = _parse_js_object_fields(object_source)
        serial = _field_text(fields, "no", "courseSerial", "course_serial", "courseNo", "lessonNo")
        if serial:
            serials.add(serial)
    return serials, True


def _balanced_end(source: str, start: int) -> int:
    pairs = {"[": "]", "{": "}"}
    opening = source[start]
    closing = pairs.get(opening)
    if closing is None:
        return -1
    depth = 0
    quote = ""
    escaped = False
    for index in range(start, len(source)):
        char = source[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index + 1
    return -1


def _iter_js_array_objects(array_source: str) -> list[str]:
    source = array_source.strip()
    if not source.startswith("[") or not source.endswith("]"):
        return []
    objects: list[str] = []
    index = 1
    while index < len(source) - 1:
        if source[index] != "{":
            index += 1
            continue
        end = _balanced_end(source, index)
        if end <= index:
            break
        objects.append(source[index:end])
        index = end
    return objects


def _parse_js_object_fields(object_source: str) -> dict[str, object]:
    source = object_source.strip()
    if source.startswith("{") and source.endswith("}"):
        source = source[1:-1]
    fields: dict[str, object] = {}
    for item in _split_js_top_level(source):
        key, value = _split_js_key_value(item)
        if key:
            fields[key] = _parse_js_scalar(value)
    return fields


def _split_js_top_level(source: str) -> list[str]:
    items: list[str] = []
    start = 0
    depth = 0
    quote = ""
    escaped = False
    for index, char in enumerate(source):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
            continue
        if char in "[{(":
            depth += 1
        elif char in "]})":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            items.append(source[start:index].strip())
            start = index + 1
    tail = source[start:].strip()
    if tail:
        items.append(tail)
    return items


def _split_js_key_value(item: str) -> tuple[str, str]:
    depth = 0
    quote = ""
    escaped = False
    for index, char in enumerate(item):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
            continue
        if char in "[{(":
            depth += 1
        elif char in "]})":
            depth = max(0, depth - 1)
        elif char == ":" and depth == 0:
            return _normalize_js_key(item[:index]), item[index + 1 :].strip()
    return "", ""


def _normalize_js_key(value: str) -> str:
    key = value.strip().strip("'\"")
    return key.strip()


def _parse_js_scalar(value: str) -> object:
    raw = value.strip().rstrip(";")
    if not raw:
        return ""
    if raw[0] in "'\"" and raw[-1:] == raw[0]:
        try:
            return ast.literal_eval(raw)
        except (SyntaxError, ValueError):
            return raw[1:-1]
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"null", "undefined"}:
        return ""
    try:
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError:
            return raw


def _field_text(fields: dict[str, object], *names: str) -> str:
    for name in names:
        value = fields.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _field_int(fields: dict[str, object], *names: str) -> int | None:
    for name in names:
        value = fields.get(name)
        if isinstance(value, bool) or value in (None, ""):
            continue
        match = re.search(r"\d+", str(value))
        if match:
            return int(match.group(0))
    return None


def _field_bool(fields: dict[str, object], *names: str) -> bool | None:
    for name in names:
        value = fields.get(name)
        if isinstance(value, bool):
            return value
        lowered = str(value).strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def _selected_limit(fields: dict[str, object], count_pair: tuple[int, int] | None) -> str:
    if count_pair is not None:
        return f"{count_pair[0]}/{count_pair[1]}"
    direct = _field_text(fields, "selected_limit", "selectedLimit", "selectedAndLimit", "capacityText")
    if re.match(r"^\s*\d+\s*/\s*\d+\s*$", direct):
        return direct
    selected = _field_int(fields, "selectedCount", "stdCount", "electedCount", "electCount", "currentCount", "curCount")
    capacity = _field_int(fields, "capacity", "limitCount", "maxStdCount", "maxCount", "upperLimit", "stdLimit", "planLimit")
    if selected is not None and capacity is not None:
        return f"{selected}/{capacity}"
    return ""


_FAST_COUNT_ENTRY_RE = re.compile(
    r"""['"]?(\d{1,15})['"]?\s*:\s*(?:"""
    r"""\{\s*['"]?(?:sc|stdCount|selectedCount|electedCount)['"]?\s*:\s*(\d+)\s*,\s*['"]?(?:lc|limitCount|capacity)['"]?\s*:\s*(\d+)[^}]*\}|"""
    r"""\{\s*['"]?(?:lc|limitCount|capacity)['"]?\s*:\s*(\d+)\s*,\s*['"]?(?:sc|stdCount|selectedCount|electedCount)['"]?\s*:\s*(\d+)[^}]*\}|"""
    r"""\[\s*(\d+)\s*,\s*(\d+)\s*\])""",
    re.IGNORECASE,
)


def _parse_lesson_count_maps(source: str) -> dict[str, tuple[int, int]]:
    counts: dict[str, tuple[int, int]] = {}
    for name in ("lessonId2Counts", "lessonId2StdCount", "lessonId2Count", "lessonId2LimitCount", "lessonId2CourseCounts"):
        value = _extract_js_assigned_value(source, name)
        if value:
            counts.update(_count_pairs_from_object(value))
    return counts


def _count_pairs_from_object(object_source: str) -> dict[str, tuple[int, int]]:
    pairs: dict[str, tuple[int, int]] = {}
    for match in _FAST_COUNT_ENTRY_RE.finditer(object_source):
        lesson_id = match.group(1)
        if match.group(2) is not None:
            pairs[lesson_id] = (int(match.group(2)), int(match.group(3)))
        elif match.group(4) is not None:
            pairs[lesson_id] = (int(match.group(5)), int(match.group(4)))
        elif match.group(6) is not None:
            pairs[lesson_id] = (int(match.group(6)), int(match.group(7)))
    source = object_source.strip()
    inner_source = source[1:-1] if source.startswith("{") and source.endswith("}") else source
    entries = _split_js_top_level(inner_source)
    if pairs and len(pairs) >= len(entries):
        return pairs
    for item in entries:
        key, raw_value = _split_js_key_value(item)
        if not key or key in pairs:
            continue
        val = raw_value.strip()
        if val.startswith("{") and val.endswith("}"):
            nested = _parse_js_object_fields(val)
            selected = _field_int(nested, "sc", "stdCount", "selectedCount", "electedCount", "currentCount", "curCount")
            limit = _field_int(nested, "lc", "limitCount", "capacity", "maxStdCount", "maxCount", "upperLimit")
            if selected is not None and limit is not None:
                pairs[key] = (selected, limit)
                continue
        if val.startswith("[") and val.endswith("]"):
            numbers = [int(m) for m in re.findall(r"\d+", val)]
            if len(numbers) >= 2:
                pairs[key] = (numbers[0], numbers[1])
                continue
        numbers = [int(m) for m in re.findall(r"\d+", val)]
        if len(numbers) >= 2:
            pairs[key] = (numbers[0], numbers[1])
    return pairs


def _text(tag: Tag) -> str:
    return " ".join(tag.get_text(" ", strip=True).split())


def _csrf_fields(soup: BeautifulSoup) -> dict[str, str]:
    values: dict[str, str] = {}
    for field in soup.find_all("input", attrs={"type": "hidden"}):
        name = str(field.get("name", ""))
        value = str(field.get("value", ""))
        lowered = name.lower()
        if name and ("csrf" in lowered or "token" in lowered):
            values[name] = value
    return values


def _elected_lesson_ids(value: str) -> set[str]:
    ids = set(re.findall(r"electedIds\s*\[\s*['\"]l?(\d{1,15})", value, re.IGNORECASE))
    ids.update(re.findall(r"lesson(?:Id|\.id)?\s*[:=]\s*['\"]?(\d{1,15}).{0,80}?elected\s*:\s*true", value, re.IGNORECASE | re.DOTALL))
    return ids


def _selection_action(
    row: Tag,
    page_url: str,
    configured_selection_url: str,
    token_fields: dict[str, str],
    known_lesson_id: str = "",
) -> SelectionAction | None:
    control = None
    for candidate in row.find_all(["a", "button", "input"]):
        label = _text(candidate) or str(candidate.get("value", ""))
        if SELECT_TEXT in label:
            control = candidate
            break
    if control is None:
        return None
    href = str(control.get("href", "")).strip()
    onclick = str(control.get("onclick", "")).strip()
    if href and not href.lower().startswith("javascript:"):
        target = urljoin(page_url, href)
        if is_course_selection_url(target):
            return SelectionAction("GET", target, lesson_id=known_lesson_id or _lesson_id(target))
    embedded_url = _embedded_url(onclick)
    if embedded_url:
        target = urljoin(page_url, embedded_url)
        if is_course_selection_url(target):
            return SelectionAction("GET", target, lesson_id=known_lesson_id or _lesson_id(target))
    source = " ".join([href, onclick, str(control), str(row)])
    lesson_id = known_lesson_id or _lesson_id(source)
    if not lesson_id:
        return None
    selection_url = configured_selection_url or _derive_selection_url(page_url)
    if not is_course_selection_url(selection_url):
        return None
    data = dict(token_fields)
    data.update(dict(_native_selection_fields(lesson_id)))
    return SelectionAction("POST", selection_url, tuple(data.items()), lesson_id)


def _native_selection_fields(lesson_id: str, group_id: str = "0") -> tuple[tuple[str, str], ...]:
    """Match the fields produced by EAMS electCart.submit()."""
    normalized_group = group_id if group_id else "0"
    return (
        ("optype", "true"),
        ("operator0", f"{lesson_id}:true:0"),
        ("lesson0", lesson_id),
        (f"schLessonGroup_{lesson_id}", normalized_group),
    )


def _lesson_id(value: str) -> str:
    for pattern in _LESSON_PATTERNS:
        match = pattern.search(value)
        if match:
            return match.group(1)
    return ""


def _embedded_url(value: str) -> str:
    match = re.search(r"(?:location(?:\.href)?\s*=|window\.open\s*\()\s*['\"]([^'\"]+)", value, re.IGNORECASE)
    return match.group(1) if match else ""


def _derive_selection_url(page_url: str) -> str:
    parsed = urlparse(page_url)
    query = parse_qs(parsed.query)
    profile_id = next((query[key][0] for key in ("profileId", "electionProfile.id", "electionProfileId") if query.get(key)), "")
    action_path = f"{ELECT_COURSE_PATH}!batchOperator.action"
    action_query = urlencode({"profileId": profile_id}) if profile_id else ""
    return urlunparse((parsed.scheme, parsed.netloc, action_path, "", action_query, ""))


def _derive_default_page_url(page_url: str) -> str:
    parsed = urlparse(page_url)
    query = parse_qs(parsed.query)
    profile_id = next((query[key][0] for key in ("profileId", "electionProfile.id", "electionProfileId") if query.get(key)), "")
    action_path = f"{ELECT_COURSE_PATH}!defaultPage.action"
    action_query = urlencode({"electionProfile.id": profile_id}) if profile_id else ""
    return urlunparse((parsed.scheme, parsed.netloc, action_path, "", action_query, ""))


def parse_election_profiles(content: bytes | str, base_url: str) -> list[dict[str, str]]:
    """Extract available EAMS election round profileIds and defaultPage URLs from stdElectCourse index HTML."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    soup = BeautifulSoup(text, "html.parser")
    seen: set[str] = set()
    profiles: list[dict[str, str]] = []

    def add_profile(profile_id: str, raw_url: str, title: str = "") -> None:
        pid = profile_id.strip()
        if not pid or not pid.isdigit() or pid in seen:
            return
        candidate = urljoin(base_url, raw_url) if raw_url else _derive_default_page_url(
            f"https://{SCHOOL_HOST}:9080{ELECT_COURSE_PATH}!data.action?profileId={pid}"
        )
        if not is_course_selection_url(candidate):
            candidate = f"https://{SCHOOL_HOST}:9080{ELECT_COURSE_PATH}!defaultPage.action?electionProfile.id={pid}"
        seen.add(pid)
        profiles.append({"profile_id": pid, "title": title.strip() or f"轮次 {pid}", "default_page_url": candidate})

    for tag in soup.find_all(["a", "button", "input", "form"]):
        attrs = " ".join(str(tag.get(attr, "")) for attr in ("href", "onclick", "action"))
        match = re.search(r"(?:electionProfile\.id|profileId|electionProfileId)\s*=\s*(\d{1,12})", attrs, re.IGNORECASE)
        if not match:
            continue
        href = str(tag.get("href", "") or tag.get("action", "")).strip()
        if href.lower().startswith("javascript:"):
            href = _embedded_url(attrs)
        label = _text(tag) if isinstance(tag, Tag) else ""
        if not label or label in {"进入选课", "进入", "选课"}:
            parent_row = tag.find_parent(["tr", "div", "li"])
            if parent_row is not None:
                label = _text(parent_row)[:80]
        add_profile(match.group(1), href, label)

    for match in re.finditer(r"defaultPage\.action\?[^'\"\s<>]*(?:electionProfile\.id|profileId)=(\d{1,12})", text, re.IGNORECASE):
        add_profile(match.group(1), match.group(0))

    return profiles


def parse_election_endpoints(content: bytes | str, default_page_url: str) -> dict[str, str]:
    """Extract stdElectCourse!data.action and queryStdCount.action URLs from EAMS defaultPage HTML."""
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content
    parsed_default = urlparse(default_page_url)
    default_query = parse_qs(parsed_default.query)
    profile_id = next(
        (default_query[key][0] for key in ("electionProfile.id", "profileId", "electionProfileId") if default_query.get(key)),
        "",
    )

    course_list_url = ""
    data_match = re.search(r"['\"]([^'\"\s]*stdElectCourse!data\.action[^'\"\s]*)['\"]", text, re.IGNORECASE)
    if data_match:
        candidate = urljoin(default_page_url, data_match.group(1).replace("&amp;", "&"))
        if is_course_selection_url(candidate):
            course_list_url = candidate
    if not course_list_url and profile_id:
        candidate = f"https://{SCHOOL_HOST}:9080{ELECT_COURSE_PATH}!data.action?profileId={profile_id}"
        if is_course_selection_url(candidate):
            course_list_url = candidate

    course_count_url = ""
    count_match = re.search(r"['\"]([^'\"\s]*stdElectCourse!queryStdCount\.action[^'\"\s]*)['\"]", text, re.IGNORECASE)
    if count_match:
        candidate = urljoin(default_page_url, count_match.group(1).replace("&amp;", "&"))
        if is_course_selection_url(candidate):
            course_count_url = candidate
    if not course_count_url:
        proj = re.search(r"projectId\s*[:=]\s*['\"]?(\d+)", text)
        sem = re.search(r"semesterId\s*[:=]\s*['\"]?(\d+)", text)
        if proj and sem:
            candidate = f"https://{SCHOOL_HOST}:9080{ELECT_COURSE_PATH}!queryStdCount.action?projectId={proj.group(1)}&semesterId={sem.group(1)}"
            if is_course_selection_url(candidate):
                course_count_url = candidate

    return {
        "profile_id": profile_id,
        "default_page_url": default_page_url,
        "course_list_url": course_list_url,
        "course_count_url": course_count_url,
    }


class EamsHttpSession:
    def __init__(self, config: MonitorConfig, profile_dir: Path) -> None:
        self._config = config
        self._profile_dir = profile_dir
        self._client: httpx.AsyncClient | None = None
        self._actions: dict[str, SelectionAction] = {}
        self.performance = Performance()
        self._row_index: dict[str, CourseRow] = {}
        self._lesson_ids: dict[str, str] = {}
        self._context_version = 0
        self._missing_since: float | None = None
        self._observation_times: dict[str, float] = {}
        self.selected_list_known = False
        self._cookies_loaded = False
        self._cookie_source = ""
        self._edge_opened = False
        self._lock = asyncio.Lock()
        self._scheduler = RequestScheduler(self._effective_request_interval(config), config.max_requests_per_minute)
        self._actions_at = 0.0
        self._consecutive_errors = 0
        self._focused_at: dict[str, float] = {}
        self._use_env_proxy = False
        self._auth_tls12_fallback = False
        self._qr_third_party_use_env_proxy: bool | None = None
        self.http_metrics = {
            "429_count": 0,
            "transport_errors": 0,
            "request_errors": 0,
            "last_request_ms": 0.0,
            "bytes_sent": 0,
            "bytes_received": 0,
        }
        self.submission_allowed = lambda serial: True
        self._submit_semaphore = asyncio.Semaphore(config.max_concurrent_submissions)
        self._clock_samples: list[float] = []
        self._calibration_samples: list[ClockSample] = []
        self._calibration_summary: dict[str, object] = summarize_clock_samples([])[0]
        self._calibration_updated_at: str | None = None
        self._calibration_target_url: str = ""
        self._calibration_failed_count: int = 0
        self._calibration_source_kind: str = ""
        self.known_selected_serials: set[str] = set()
        self._catalog_cache: list[_CachedLesson] = []
        self._catalog_url: str = ""
        self._catalog_cached_at: float = 0.0
        self._token_fields: dict[str, str] = {}
        self._context_warmed: bool = False
        self._context_warmed_at: float = 0.0
        self._login_challenge: LoginChallenge | None = None
        self._login_captcha_data_url: str = ""
        self._qr_session: QrLoginSession | None = None
        self._user_profile: dict[str, str] = {}
        self._profile_attempted: bool = False

    @property
    def authenticated(self) -> bool:
        return self._client is not None and self._cookies_loaded

    @property
    def user_profile(self) -> dict[str, str] | None:
        if not self.authenticated:
            return None
        return _format_student_profile(self._user_profile)

    @property
    def ready(self) -> bool:
        return self._client is not None and self._cookies_loaded and bool(self._config.course_list_url)

    def has_cached_action(self, course_serial: str) -> bool:
        return course_serial in self._actions and (
            not self._actions_at or time.monotonic() - self._actions_at <= self._config.action_ttl_seconds
        )

    def note_observation(self, serial: str, observed_at: float) -> None:
        self._observation_times[serial] = observed_at

    def _reset_catalog(self) -> None:
        self._context_version += 1
        self._missing_since = None
        self._actions.clear()
        self._observation_times.clear()
        self._row_index.clear()
        self._lesson_ids.clear()
        self._actions_at = self._catalog_cached_at = self._context_warmed_at = 0.0
        self._catalog_cache = []
        self._catalog_url = ""
        self._token_fields.clear()
        self._context_warmed = self.selected_list_known = False
        self.known_selected_serials.clear()

    def _build_http_client(self, *, trust_env: bool, tls12: bool = False) -> httpx.AsyncClient:
        ssl_context = ssl.create_default_context(cafile=certifi.where())
        if tls12:
            ssl_context.maximum_version = ssl.TLSVersion.TLSv1_2
        return httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(15.0, connect=3.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=60.0),
            verify=ssl_context,
            trust_env=trust_env,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
        )

    async def start(self) -> None:
        if self._client is not None:
            return
        self._client = self._build_http_client(trust_env=self._use_env_proxy, tls12=self._auth_tls12_fallback)

    async def _reconfigure_client(self, *, trust_env: bool, tls12: bool) -> None:
        if self._use_env_proxy == trust_env and self._auth_tls12_fallback == tls12:
            return
        old_client = self._client
        if old_client is not None and not isinstance(getattr(old_client, "_transport", None), httpx.AsyncHTTPTransport):
            return
        self._use_env_proxy = trust_env
        self._auth_tls12_fallback = tls12
        if old_client is None:
            return
        new_client = self._build_http_client(trust_env=trust_env, tls12=tls12)
        for cookie in old_client.cookies.jar:
            new_client.cookies.jar.set_cookie(cookie)
        self._client = new_client
        await old_client.aclose()

    async def _enable_env_proxy(self) -> None:
        await self._reconfigure_client(trust_env=True, tls12=self._auth_tls12_fallback)

    async def close(self) -> None:
        await self._scheduler.close()
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def _effective_request_interval(config: MonitorConfig) -> float:
        interval = config.monitor_request_interval_seconds
        if interval == 1.5:
            return config.request_interval_seconds
        return interval

    def update_config(self, config: MonitorConfig) -> None:
        if config.max_concurrent_submissions != self._config.max_concurrent_submissions:
            # Existing in-flight requests retain their original gate.
            self._submit_semaphore = asyncio.Semaphore(config.max_concurrent_submissions)
        urls_changed = (
            config.course_list_url != self._config.course_list_url
            or config.course_count_url != self._config.course_count_url
            or config.selection_url != self._config.selection_url
        )
        self._config = config
        if urls_changed:
            self._reset_catalog()
        self._scheduler.interval = self._effective_request_interval(config)
        self._scheduler.budget = config.max_requests_per_minute

    async def open_login_browser(self) -> None:
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        executable = _edge_executable()
        subprocess.Popen(
            [
                executable,
                f"--user-data-dir={self._profile_dir}",
                f"--remote-debugging-port={EDGE_DEBUG_PORT}",
                "--remote-debugging-address=127.0.0.1",
                EAMS_HOME_URL,
            ]
        )
        self._edge_opened = True

    async def set_cookie_header(self, value: str, source: str = "pasted") -> None:
        await self.start()
        if "\r" in value or "\n" in value:
            raise ValueError("Cookie header contains invalid line breaks.")
        pairs = _parse_cookie_header(value)
        if not pairs:
            raise ValueError("Cookie header did not contain any cookies.")
        client = self._require_client()
        self._reset_catalog()
        self._user_profile = {}
        self._profile_attempted = False
        client.cookies.clear()
        for name, cookie_val in pairs:
            client.cookies.set(name, cookie_val, domain=SCHOOL_HOST, path="/")
        self._cookies_loaded = True
        self._cookie_source = source

    async def set_cookies(self, cookies: list[dict[str, str]], source: str = "electron_embedded") -> int:
        await self.start()
        cleaned: list[tuple[str, str, str, str]] = []
        for item in cookies:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            val = str(item.get("value", ""))
            domain = str(item.get("domain", "") or SCHOOL_HOST).strip()
            cookie_path = str(item.get("path", "") or "/").strip() or "/"
            if not name or "\r" in name or "\n" in name or "\r" in val or "\n" in val:
                continue
            cleaned.append((name, val, domain, cookie_path))
        if not cleaned:
            raise ValueError("Cookie list did not contain any valid cookies.")
        client = self._require_client()
        self._reset_catalog()
        self._user_profile = {}
        self._profile_attempted = False
        client.cookies.clear()
        for name, val, domain, cookie_path in cleaned:
            client.cookies.set(name, val, domain=domain, path=cookie_path)
        self._cookies_loaded = True
        self._cookie_source = source
        return len(cleaned)

    async def _auth_request(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, str] | None = None,
        json_data: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        allow_qr_hosts: bool = False,
        timeout_seconds: float = 15.0,
    ) -> httpx.Response:
        validator = is_qr_provider_url if allow_qr_hosts else is_school_auth_url
        if not validator(url):
            raise RuntimeError("登录请求地址不在允许域名范围内。")
        client = self._require_client()
        is_mock = not isinstance(getattr(client, "_transport", None), httpx.AsyncHTTPTransport)
        current_method = method.upper()
        current_url = url
        current_data = data
        current_json = json_data
        current_headers = dict(headers or {})
        timeout = httpx.Timeout(timeout_seconds, connect=min(8.0, timeout_seconds))

        async def _send_hop(
            active_client: httpx.AsyncClient,
            m: str,
            u: str,
            d: dict[str, str] | None,
            j: dict[str, object] | None,
            h: dict[str, str],
        ) -> httpx.Response:
            kwargs: dict[str, object] = {"headers": h, "timeout": timeout}
            if j is not None and m in {"POST", "PUT", "PATCH"}:
                kwargs["json"] = j
            elif d is not None:
                if m == "POST":
                    kwargs["data"] = d
                elif m == "GET":
                    kwargs["params"] = d
            return await active_client.request(m, u, **kwargs)

        def _make_temp_client(trust_env: bool, tls12: bool) -> httpx.AsyncClient:
            ssl_context = ssl.create_default_context(cafile=certifi.where())
            if tls12:
                ssl_context.maximum_version = ssl.TLSVersion.TLSv1_2
            return httpx.AsyncClient(
                follow_redirects=False,
                timeout=timeout,
                verify=ssl_context,
                trust_env=trust_env,
                headers=dict(client.headers),
                cookies=client.cookies,
            )

        for _ in range(10):
            if is_mock:
                try:
                    response = await _send_hop(client, current_method, current_url, current_data, current_json, current_headers)
                except (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError) as err:
                    raise RuntimeError(
                        f"无法连接学校登录服务器（{_format_probe_error(err)}）。"
                        "请确认已连接校园网或学校 VPN 后重试。"
                    ) from err
                except httpx.TimeoutException as err:
                    raise _AuthTimeoutError(f"连接学校登录服务器超时（{_format_probe_error(err)}），请稍后重试。") from err
            else:
                is_school_hop = is_school_auth_url(current_url)
                if is_school_hop:
                    pref_env = self._use_env_proxy
                    pref_tls12 = self._auth_tls12_fallback
                else:
                    pref_env = (
                        self._qr_third_party_use_env_proxy
                        if self._qr_third_party_use_env_proxy is not None
                        else False
                    )
                    pref_tls12 = False

                attempts: list[tuple[bool, bool]] = [(pref_env, pref_tls12)]
                for cand in (
                    (not pref_env, True),
                    (pref_env, True),
                    (not pref_env, False),
                ):
                    if cand not in attempts:
                        attempts.append(cand)

                response = None
                last_connect_err: Exception | None = None
                for attempt_idx, (use_env, use_tls12) in enumerate(attempts):
                    hop_connect = (
                        min(4.0, timeout_seconds)
                        if attempt_idx == 0 and not use_env and is_school_hop
                        else min(8.0, timeout_seconds)
                    )
                    hop_timeout = httpx.Timeout(timeout_seconds, connect=hop_connect)
                    reuse_main = (use_env == self._use_env_proxy and use_tls12 == self._auth_tls12_fallback)
                    temp_client: httpx.AsyncClient | None = None
                    active_client = client if reuse_main else _make_temp_client(use_env, use_tls12)
                    if not reuse_main:
                        temp_client = active_client
                    try:
                        kwargs: dict[str, object] = {"headers": current_headers, "timeout": hop_timeout}
                        if current_json is not None and current_method in {"POST", "PUT", "PATCH"}:
                            kwargs["json"] = current_json
                        elif current_data is not None:
                            if current_method == "POST":
                                kwargs["data"] = current_data
                            elif current_method == "GET":
                                kwargs["params"] = current_data
                        response = await active_client.request(current_method, current_url, **kwargs)
                        if temp_client is not None:
                            for cookie in temp_client.cookies.jar:
                                client.cookies.jar.set_cookie(cookie)
                            if is_school_hop:
                                await self._reconfigure_client(trust_env=use_env, tls12=use_tls12)
                                client = self._require_client()
                            else:
                                self._qr_third_party_use_env_proxy = use_env
                        break
                    except (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError) as err:
                        last_connect_err = err
                        continue
                    except httpx.TimeoutException as err:
                        raise _AuthTimeoutError(
                            f"连接学校登录服务器超时（{_format_probe_error(err)}），请稍后重试。"
                        ) from err
                    finally:
                        if temp_client is not None:
                            await temp_client.aclose()

                if response is None:
                    err_text = _format_probe_error(last_connect_err) if last_connect_err else "连接失败"
                    raise RuntimeError(
                        f"无法连接学校登录服务器（直连与系统代理均失败：{err_text}）。"
                        "请确认已连接校园网或学校 VPN，且本地网络可访问教务系统。"
                    ) from last_connect_err

            if not response.is_redirect:
                return response
            location = response.headers.get("Location", "").strip()
            if not location:
                return response
            target = urljoin(str(response.url), location)
            if not validator(target):
                await response.aclose()
                raise RuntimeError(f"登录重定向目标超出允许域名范围：{urlparse(target).hostname or target}")
            if response.status_code == 303 or (response.status_code in {301, 302} and current_method == "POST"):
                current_method = "GET"
                current_data = None
                current_json = None
            if urlparse(target).hostname != urlparse(current_url).hostname:
                current_headers.pop("Referer", None)
                current_headers.pop("loginUserToken", None)
                current_headers.pop("loginToken", None)
            await response.aclose()
            current_url = target
        raise RuntimeError("登录重定向次数过多，请稍后重试。")

    async def _fetch_image_data_url(self, image_url: str, referer: str, *, allow_qr_hosts: bool = False) -> str:
        validator = is_qr_provider_url if allow_qr_hosts else is_school_auth_url
        if not image_url or not validator(image_url):
            return ""
        response = await self._auth_request("GET", image_url, headers={"Referer": referer}, allow_qr_hosts=allow_qr_hosts)
        if response.status_code >= 400 or not response.content:
            return ""
        content_type = response.headers.get("Content-Type", "image/png").split(";")[0].strip().lower()
        if not content_type.startswith("image/"):
            return ""
        encoded = base64.b64encode(response.content).decode("ascii")
        return f"data:{content_type};base64,{encoded}"

    async def _fetch_captcha_data_url(self, captcha_url: str, referer: str) -> str:
        if not captcha_url or not is_school_auth_url(captcha_url):
            return ""
        sep = "&" if "?" in captcha_url else "?"
        busted = f"{captcha_url}{sep}_t={int(time.time() * 1000)}"
        return await self._fetch_image_data_url(busted, referer, allow_qr_hosts=False)

    def cancel_qr_login(self) -> None:
        self._qr_session = None

    async def fetch_user_profile(
        self,
        *,
        seed: dict[str, str] | None = None,
        initial_html: bytes | str = "",
        initial_url: str = "",
        force: bool = False,
    ) -> dict[str, str] | None:
        """Best-effort fetch of logged-in student's name, student_id, class_name, college, major, and grade."""
        if not self.authenticated:
            return None
        profile: dict[str, str] = {} if force else dict(self._user_profile)
        if seed:
            profile = _merge_student_profile(profile, seed, prefer_incoming=False)
        if initial_html:
            profile = _merge_student_profile(
                profile,
                parse_student_profile(initial_html, initial_url or EAMS_HOME_URL),
                prefer_incoming=True,
            )

        def _core_complete(data: dict[str, str]) -> bool:
            return bool(data.get("name") and data.get("student_id") and data.get("college") and data.get("class_name"))

        visited: set[str] = set()
        if initial_url:
            visited.add(initial_url)

        async def _probe_page(url: str, *, prefer: bool = True) -> tuple[int, bytes, str]:
            if not is_school_eams_url(url) or url in visited:
                return 0, b"", ""
            visited.add(url)
            try:
                resp = await self._auth_request(
                    "GET",
                    url,
                    headers={"Referer": EAMS_HOME_URL},
                    timeout_seconds=4.5,
                )
            except Exception:
                return 0, b"", ""
            final_url = str(resp.url)
            visited.add(final_url)
            if resp.status_code != 200 or not is_school_eams_url(final_url):
                return resp.status_code, b"", final_url
            parsed = parse_student_profile(resp.content, final_url)
            nonlocal profile
            if parsed:
                profile = _merge_student_profile(profile, parsed, prefer_incoming=prefer)
            return resp.status_code, resp.content, final_url

        if not _core_complete(profile):
            status_code, detail_html, detail_url = await _probe_page(EAMS_STD_DETAIL_URL, prefer=True)
            if status_code == 200 and not _core_complete(profile):
                sub_urls = _extract_std_detail_suburls(detail_html, detail_url or EAMS_STD_DETAIL_URL)
                if EAMS_STD_DETAIL_INNER_URL not in sub_urls and EAMS_STD_DETAIL_INNER_URL not in visited:
                    sub_urls.append(EAMS_STD_DETAIL_INNER_URL)
                for sub_url in sub_urls:
                    await _probe_page(sub_url, prefer=True)
                    if _core_complete(profile):
                        break

        if not _core_complete(profile):
            await _probe_page(EAMS_HOME_EXT_URL, prefer=False)

        if not (profile.get("name") and profile.get("student_id")):
            await _probe_page(EAMS_HOME_URL, prefer=False)

        if not (profile.get("name") and profile.get("student_id")):
            await _probe_page(EAMS_SECURITY_MY_URL, prefer=False)

        formatted = _format_student_profile(profile, fetched_at=datetime.now(timezone.utc).isoformat())
        self._profile_attempted = True
        if formatted is not None:
            self._user_profile = formatted
        elif force:
            self._user_profile = {}
        return self.user_profile

    async def start_qr_login(self, provider: str = "wechat", login_url: str = "") -> dict[str, object]:
        """Start a WeChat or HNFNU App QR login session and return a base64 QR image for the Web UI."""
        normalized = provider.strip().lower()
        if normalized not in {"wechat", "app"}:
            raise ValueError("扫码方式仅支持 wechat（微信扫码）或 app（第一师范 APP 扫码）。")
        await self.start()
        self._qr_session = None
        target = (login_url or EAMS_HOME_URL).strip()
        if not is_qr_provider_url(target):
            raise ValueError("扫码登录入口地址必须属于本校域名或官方微信扫码域名。")

        response = await self._auth_request("GET", target, allow_qr_hosts=True)
        page_url = str(response.url)
        challenge = parse_login_page(response.content, page_url, status_code=response.status_code)
        if challenge.authenticated:
            self._cookies_loaded = True
            self._cookie_source = self._cookie_source or f"qr_{normalized}"
            profile = await self.fetch_user_profile(initial_html=response.content, initial_url=page_url)
            return {
                "provider": normalized,
                "protocol": "already_authenticated",
                "status": "confirmed",
                "authenticated": True,
                "message": "当前会话已处于 EAMS 登录状态。",
                "qr_data_url": "",
                "login_url": page_url,
                "user_profile": profile,
            }

        entry = parse_qr_entry(response.content, page_url, normalized)
        kind = str(entry.get("kind", "none"))
        hidden_fields = tuple(entry.get("hidden_fields") or ())
        submit_url = str(entry.get("submit_url") or page_url)

        if kind == "oauth_page":
            oauth_url = str(entry["url"])
            oauth_resp = await self._auth_request("GET", oauth_url, headers={"Referer": page_url}, allow_qr_hosts=True)
            oauth_final_url = str(oauth_resp.url)
            oauth_text = oauth_resp.content.decode("utf-8", errors="replace")

            # Check if WeChat Open QR page (open.weixin.qq.com/connect/qrconnect).
            uuid_match = re.search(r"/connect/qrcode/([A-Za-z0-9_-]+)", oauth_text)
            if uuid_match:
                uuid = uuid_match.group(1)
                qr_img_url = f"https://open.weixin.qq.com/connect/qrcode/{uuid}"
                qr_data = await self._fetch_image_data_url(qr_img_url, oauth_final_url, allow_qr_hosts=True)
                if not qr_data:
                    raise RuntimeError("未能拉取微信扫码二维码图片，请稍后重试。")
                parsed_q = parse_qs(urlparse(oauth_final_url).query)
                callback_url = parsed_q.get("redirect_uri", [""])[0]
                state_val = parsed_q.get("state", [""])[0]
                poll_url = f"https://lp.open.weixin.qq.com/connect/l/qrconnect?uuid={uuid}"
                qr_session = QrLoginSession(
                    provider=normalized,
                    protocol="wechat_open",
                    login_url=oauth_final_url,
                    qr_image_url=qr_img_url,
                    poll_url=poll_url,
                    callback_url=callback_url,
                    uuid=uuid,
                    state=state_val,
                    qr_data_url=qr_data,
                    created_at=time.monotonic(),
                )
                self._qr_session = qr_session
                return qr_session.public_dict("waiting", "请使用微信扫一扫下方二维码完成登录。")

            # Check if WeCom QR page (open.work.weixin.qq.com / login.work.weixin.qq.com).
            wecom_key = re.search(r"['\"]?(?:key|qrcode_key)['\"]?\s*[:=]\s*['\"]([A-Za-z0-9_-]{8,})['\"]", oauth_text)
            wecom_img = re.search(r"['\"]([^'\"]*(?:qrImg|qrcode)[^'\"]*)['\"]", oauth_text, re.IGNORECASE)
            if wecom_key:
                key = wecom_key.group(1)
                parsed_o = urlparse(oauth_final_url)
                qr_img_url = urljoin(oauth_final_url, wecom_img.group(1)) if wecom_img else f"{parsed_o.scheme}://{parsed_o.netloc}/wwopen/sso/qrImg?key={key}"
                qr_data = await self._fetch_image_data_url(qr_img_url, oauth_final_url, allow_qr_hosts=True)
                if not qr_data:
                    raise RuntimeError("未能拉取企业微信扫码二维码图片，请稍后重试。")
                parsed_q = parse_qs(parsed_o.query)
                callback_url = parsed_q.get("redirect_uri", [""])[0]
                state_val = parsed_q.get("state", [""])[0]
                poll_url = f"{parsed_o.scheme}://{parsed_o.netloc}/wwopen/sso/l/qrConnect?key={key}"
                qr_session = QrLoginSession(
                    provider=normalized,
                    protocol="wecom",
                    login_url=oauth_final_url,
                    qr_image_url=qr_img_url,
                    poll_url=poll_url,
                    callback_url=callback_url,
                    uuid=key,
                    state=state_val,
                    qr_data_url=qr_data,
                    created_at=time.monotonic(),
                )
                self._qr_session = qr_session
                return qr_session.public_dict("waiting", "请使用微信 / 企业微信扫描下方二维码完成登录。")

            # Fallback: the oauth_page might itself be a school CAS QR page.
            entry = parse_qr_entry(oauth_resp.content, oauth_final_url, normalized)
            kind = str(entry.get("kind", "none"))
            page_url = oauth_final_url
            hidden_fields = tuple(entry.get("hidden_fields") or hidden_fields)
            submit_url = str(entry.get("submit_url") or submit_url)

        if kind == "lyuap_qr":
            cas_base = str(entry.get("cas_base") or "").rstrip("/")
            service_url = str(entry.get("service_url") or EAMS_HOME_URL).strip() or EAMS_HOME_URL
            ticket_submit_url = f"{cas_base}/v1/tickets"

            if normalized == "wechat":
                # Query loginType to see whether school uses WeChat Open OAuth or direct WeChat QR.
                is_wx_open = True
                is_wx_direct = True
                try:
                    lt_resp = await self._auth_request(
                        "GET",
                        f"{cas_base}/loginType",
                        headers=_lyuap_headers(page_url),
                        allow_qr_hosts=True,
                    )
                    lt_json = lt_resp.json()
                    lt_data = lt_json.get("data") if isinstance(lt_json, dict) else None
                    if isinstance(lt_data, dict):
                        is_wx_open = str(lt_data.get("isWeChatOpenLogin", "")).strip() == "1"
                        is_wx_direct = str(lt_data.get("isWeChat", "")).strip() == "1"
                except Exception:
                    pass

                if is_wx_open:
                    info_url = f"{cas_base}/weChat/openLoginInfo?{urlencode({'service': service_url})}"
                    info_resp = await self._auth_request(
                        "GET",
                        info_url,
                        headers=_lyuap_headers(page_url),
                        allow_qr_hosts=True,
                    )
                    try:
                        info_json = info_resp.json()
                    except ValueError:
                        info_json = None
                    info_meta = info_json.get("meta") if isinstance(info_json, dict) and isinstance(info_json.get("meta"), dict) else {}
                    info_data = info_json.get("data") if isinstance(info_json, dict) and isinstance(info_json.get("data"), dict) else {}
                    app_id = str(info_data.get("appId") or "").strip()
                    state_val = str(info_data.get("state") or "").strip()
                    redirect_url = str(info_data.get("redirectUrl") or "").strip()
                    if info_meta.get("success") and app_id and state_val and redirect_url:
                        wx_params = urlencode(
                            {
                                "appid": app_id,
                                "scope": "snsapi_login",
                                "redirect_uri": redirect_url,
                                "state": state_val,
                                "login_type": "jssdk",
                                "self_redirect": "false",
                                "style": "black",
                                "fast_login": "1",
                                "ts": str(int(time.time() * 1000)),
                            }
                        )
                        oauth_url = f"https://open.weixin.qq.com/connect/qrconnect?{wx_params}"
                        oauth_resp = await self._auth_request(
                            "GET",
                            oauth_url,
                            headers={"Referer": page_url},
                            allow_qr_hosts=True,
                        )
                        oauth_final_url = str(oauth_resp.url)
                        oauth_text = oauth_resp.content.decode("utf-8", errors="replace")
                        uuid_match = re.search(r"/connect/qrcode/([A-Za-z0-9_-]+)", oauth_text)
                        if not uuid_match:
                            raise RuntimeError("未能解析微信开放平台扫码二维码标识，请稍后重试。")
                        wx_uuid = uuid_match.group(1)
                        qr_img_url = f"https://open.weixin.qq.com/connect/qrcode/{wx_uuid}"
                        qr_data = await self._fetch_image_data_url(qr_img_url, oauth_final_url, allow_qr_hosts=True)
                        if not qr_data:
                            raise RuntimeError("未能拉取微信扫码二维码图片，请稍后重试。")
                        qr_session = QrLoginSession(
                            provider=normalized,
                            protocol="lyuap_wx_open",
                            login_url=page_url,
                            qr_image_url=qr_img_url,
                            poll_url=f"https://lp.open.weixin.qq.com/connect/l/qrconnect?uuid={wx_uuid}",
                            callback_url=f"{cas_base}/weChat/openLogin",
                            submit_url=ticket_submit_url,
                            uuid=wx_uuid,
                            state=state_val,
                            qr_data_url=qr_data,
                            created_at=time.monotonic(),
                            service_url=service_url,
                            login_type="13",
                        )
                        self._qr_session = qr_session
                        return qr_session.public_dict("waiting", "请使用微信扫一扫下方二维码完成登录。")

                if is_wx_direct:
                    wx_qr_url = f"{cas_base}/weChat/CreateQRcode?businessType=login&platformType=wx"
                    wx_resp = await self._auth_request(
                        "GET",
                        wx_qr_url,
                        headers=_lyuap_headers(page_url),
                        allow_qr_hosts=True,
                    )
                    try:
                        wx_json = wx_resp.json()
                    except ValueError:
                        wx_json = None
                    if isinstance(wx_json, dict):
                        nested = wx_json.get("data") if isinstance(wx_json.get("data"), dict) else {}
                        wx_uuid = str(wx_json.get("uuid") or nested.get("uuid") or "").strip()
                        raw_content = str(wx_json.get("content") or nested.get("content") or "").strip()
                        qr_data = _normalize_qr_data_url(raw_content)
                        if not qr_data and raw_content and is_qr_provider_url(urljoin(page_url, raw_content)):
                            qr_data = await self._fetch_image_data_url(urljoin(page_url, raw_content), page_url, allow_qr_hosts=True)
                        if wx_uuid and qr_data:
                            qr_session = QrLoginSession(
                                provider=normalized,
                                protocol="lyuap_wx_qr",
                                login_url=page_url,
                                qr_image_url=wx_qr_url,
                                poll_url=f"{cas_base}/weChat/wx/CheckScan",
                                submit_url=ticket_submit_url,
                                uuid=wx_uuid,
                                qr_data_url=qr_data,
                                created_at=time.monotonic(),
                                service_url=service_url,
                                login_type="3",
                            )
                            self._qr_session = qr_session
                            return qr_session.public_dict("waiting", "请使用微信扫一扫下方二维码完成登录。")
            else:
                app_qr_url = f"{cas_base}/QrCode?cmd=getQr"
                app_resp = await self._auth_request(
                    "GET",
                    app_qr_url,
                    headers=_lyuap_headers(page_url),
                    allow_qr_hosts=True,
                )
                try:
                    app_json = app_resp.json()
                except ValueError:
                    app_json = None
                if isinstance(app_json, dict):
                    nested = app_json.get("data") if isinstance(app_json.get("data"), dict) else {}
                    app_uuid = str(app_json.get("uuid") or nested.get("uuid") or "").strip()
                    raw_content = str(app_json.get("content") or nested.get("content") or "").strip()
                    qr_data = _normalize_qr_data_url(raw_content)
                    if not qr_data and raw_content and is_qr_provider_url(urljoin(page_url, raw_content)):
                        qr_data = await self._fetch_image_data_url(urljoin(page_url, raw_content), page_url, allow_qr_hosts=True)
                    if app_uuid and qr_data:
                        qr_session = QrLoginSession(
                            provider=normalized,
                            protocol="lyuap_app_qr",
                            login_url=page_url,
                            qr_image_url=app_qr_url,
                            poll_url=f"{cas_base}/CheckScan",
                            submit_url=ticket_submit_url,
                            uuid=app_uuid,
                            qr_data_url=qr_data,
                            created_at=time.monotonic(),
                            service_url=service_url,
                            login_type="4",
                        )
                        self._qr_session = qr_session
                        return qr_session.public_dict("waiting", "请使用「第一师范」APP 扫一扫下方二维码完成登录。")

        if kind == "cas_qr":
            token_url = str(entry.get("token_url") or "")
            code_url = str(entry.get("code_url") or "")
            status_url = str(entry.get("status_url") or "")
            uuid = ""
            if token_url:
                sep = "&" if "?" in token_url else "?"
                tok_resp = await self._auth_request(
                    "GET",
                    f"{token_url}{sep}ts={int(time.time() * 1000)}",
                    headers={"Referer": page_url, "X-Requested-With": "XMLHttpRequest"},
                    allow_qr_hosts=True,
                )
                tok_text = tok_resp.content.decode("utf-8", errors="replace").strip()
                try:
                    tok_json = tok_resp.json()
                    if isinstance(tok_json, dict):
                        uuid = str(tok_json.get("uuid") or tok_json.get("token") or tok_json.get("data") or "").strip()
                except ValueError:
                    uuid = tok_text.strip('"').strip("'")
            qr_img_url = code_url
            if qr_img_url and uuid and "uuid=" not in qr_img_url:
                sep = "&" if "?" in qr_img_url else "?"
                qr_img_url = f"{qr_img_url}{sep}uuid={uuid}"
            qr_data = await self._fetch_image_data_url(qr_img_url, page_url, allow_qr_hosts=True) if qr_img_url else ""
            if qr_data:
                poll_url = status_url
                if poll_url and uuid and "uuid=" not in poll_url:
                    sep = "&" if "?" in poll_url else "?"
                    poll_url = f"{poll_url}{sep}uuid={uuid}"
                qr_session = QrLoginSession(
                    provider=normalized,
                    protocol="cas_qr",
                    login_url=page_url,
                    qr_image_url=qr_img_url,
                    poll_url=poll_url,
                    submit_url=submit_url,
                    uuid=uuid,
                    hidden_fields=hidden_fields,
                    qr_data_url=qr_data,
                    created_at=time.monotonic(),
                )
                self._qr_session = qr_session
                label = "微信" if normalized == "wechat" else "第一师范 APP"
                return qr_session.public_dict("waiting", f"请使用「{label}」扫一扫下方二维码完成登录。")

        label = "微信扫码" if normalized == "wechat" else "第一师范 APP 扫码"
        return {
            "provider": normalized,
            "protocol": "embedded_fallback",
            "status": "unsupported",
            "authenticated": False,
            "fallback_embedded": True,
            "login_url": page_url,
            "qr_data_url": "",
            "message": f"当前登录页（{urlparse(page_url).hostname or page_url}）未暴露可直接代理的{label}二维码接口；桌面版可直接点击「在内置教务页扫码」，或使用下方浏览器登录并同步状态。",
        }

    async def _complete_lyuap_ticket_login(
        self,
        qr: QrLoginSession,
        username: str,
        password: str,
        service_url: str,
        login_type: str,
        *,
        _retried_multi: bool = False,
        profile_seed: dict[str, str] | None = None,
    ) -> dict[str, object]:
        """Exchange lyuapServer QR scan credentials for a CAS ticket and establish EAMS session."""
        target_service = (service_url or qr.service_url or EAMS_HOME_URL).strip() or EAMS_HOME_URL
        if not is_school_auth_url(target_service):
            target_service = EAMS_HOME_URL
        form_data = {
            "username": username.strip(),
            "password": password.strip(),
            "service": target_service,
            "loginType": login_type,
        }
        resp = await self._auth_request(
            "POST",
            qr.submit_url,
            data=form_data,
            headers=_lyuap_headers(qr.login_url),
            allow_qr_hosts=True,
        )
        if resp.status_code not in {200, 201}:
            self._qr_session = None
            return qr.public_dict("failed", f"统一身份认证票据接口返回 HTTP {resp.status_code}，请刷新二维码重试。")
        try:
            payload: object = resp.json()
        except ValueError:
            payload = resp.content.decode("utf-8", errors="replace")

        ticket, tgt, err_code, err_detail = _extract_lyuap_ticket(payload)
        if err_code:
            if err_code.upper() == "PEOPLEMOREACCOUNT" and not _retried_multi:
                try:
                    multi = json.loads(err_detail)
                except ValueError:
                    multi = None
                users = multi.get("users") if isinstance(multi, dict) else None
                if isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict):
                    uid = str(users[0].get("userId") or "").strip()
                    pwd = str(users[0].get("passWord") or "").strip()
                    if uid:
                        merged_seed = _merge_student_profile(profile_seed or {}, _profile_from_payload(users[0]), prefer_incoming=True)
                        return await self._complete_lyuap_ticket_login(
                            qr,
                            uid,
                            pwd,
                            target_service,
                            "15",
                            _retried_multi=True,
                            profile_seed=merged_seed,
                        )
            self._qr_session = None
            return qr.public_dict("failed", _describe_lyuap_ticket_error(err_code, err_detail))

        if not ticket:
            self._qr_session = None
            return qr.public_dict("failed", "统一身份认证未返回登录票据，请刷新二维码重试。")

        client = self._require_client()
        sfrz_host = urlparse(qr.submit_url or qr.login_url).hostname
        if tgt and sfrz_host:
            client.cookies.set("CASTGC", tgt, domain=sfrz_host, path="/lyuapServer")
            client.cookies.set("CASTGC", tgt, domain=sfrz_host, path="/")

        sep = "&" if "?" in target_service else "?"
        ticket_url = f"{target_service}{sep}{urlencode({'ticket': ticket})}"
        ticket_resp = await self._auth_request(
            "GET",
            ticket_url,
            headers={"Referer": qr.login_url},
            allow_qr_hosts=True,
        )
        home_resp = ticket_resp
        home_check = parse_login_page(
            ticket_resp.content,
            str(ticket_resp.url),
            status_code=ticket_resp.status_code,
        )
        if not home_check.authenticated:
            home_resp = await self._auth_request("GET", EAMS_HOME_URL, allow_qr_hosts=True)
            home_check = parse_login_page(home_resp.content, str(home_resp.url), status_code=home_resp.status_code)
        if not home_check.authenticated:
            self._qr_session = None
            return qr.public_dict("failed", "扫码已确认，但未能完成教务系统会话跳转（可能需要先在学校统一认证绑定微信/APP）。")

        self._qr_session = None
        self._reset_catalog()
        self._user_profile = {}
        self._cookies_loaded = True
        self._cookie_source = f"qr_{qr.provider}"
        seed = _merge_student_profile({"student_id": username.strip()}, profile_seed or {}, prefer_incoming=False)
        profile = await self.fetch_user_profile(
            seed=seed,
            initial_html=home_resp.content,
            initial_url=str(home_resp.url),
            force=True,
        )
        result = qr.public_dict("confirmed", "扫码登录成功！正在自动识别选课轮次并加载课程表。")
        result["user_profile"] = profile
        return result

    async def poll_qr_login(self) -> dict[str, object]:
        """Poll active QR login session and finalize EAMS cookies once confirmed."""
        qr = self._qr_session
        if qr is None:
            return {"status": "idle", "authenticated": False, "message": "当前没有进行中的扫码任务。"}
        if time.monotonic() - qr.created_at > 240:
            self._qr_session = None
            return qr.public_dict("expired", "二维码已超时过期，请点击刷新重新获取。")

        if qr.protocol in {"lyuap_app_qr", "lyuap_wx_qr"}:
            label = "微信" if qr.provider == "wechat" else "第一师范 APP"
            try:
                if qr.protocol == "lyuap_app_qr":
                    resp = await self._auth_request(
                        "POST",
                        qr.poll_url,
                        data={"ticket": qr.uuid},
                        headers=_lyuap_headers(qr.login_url),
                        allow_qr_hosts=True,
                        timeout_seconds=10.0,
                    )
                else:
                    resp = await self._auth_request(
                        "POST",
                        qr.poll_url,
                        json_data={"state": qr.uuid},
                        headers=_lyuap_headers(qr.login_url, json_body=True),
                        allow_qr_hosts=True,
                        timeout_seconds=10.0,
                    )
            except _AuthTimeoutError:
                return qr.public_dict("waiting", f"等待「{label}」扫码...")
            status, scan_data = parse_lyuap_scan_response(resp.content.decode("utf-8", errors="replace"))
            if status == "waiting":
                return qr.public_dict("waiting", f"等待「{label}」扫码...")
            if status == "expired":
                self._qr_session = None
                return qr.public_dict("expired", "二维码已过期或已取消，请刷新重新获取。")
            return await self._complete_lyuap_ticket_login(
                qr,
                scan_data.get("userName", ""),
                scan_data.get("passWord", ""),
                qr.service_url or scan_data.get("service", "") or EAMS_HOME_URL,
                qr.login_type or ("4" if qr.protocol == "lyuap_app_qr" else "3"),
                profile_seed=_profile_from_payload(scan_data),
            )

        status = "waiting"
        code_or_url = ""
        if qr.poll_url:
            sep = "&" if "?" in qr.poll_url else "?"
            last_part = f"last={qr.last_code}&" if qr.last_code and qr.protocol in {"wechat_open", "lyuap_wx_open"} else ""
            poll_target = f"{qr.poll_url}{sep}{last_part}_={int(time.time() * 1000)}"
            is_long_poll = qr.protocol in {"wechat_open", "wecom", "lyuap_wx_open"}
            poll_referer = "https://open.weixin.qq.com/" if qr.protocol == "lyuap_wx_open" else qr.login_url
            try:
                resp = await self._auth_request(
                    "GET",
                    poll_target,
                    headers={"Referer": poll_referer, "X-Requested-With": "XMLHttpRequest"},
                    allow_qr_hosts=True,
                    timeout_seconds=10.0 if is_long_poll else 8.0,
                )
            except _AuthTimeoutError:
                if is_long_poll:
                    if qr.last_code == "404":
                        return qr.public_dict("scanned", "已扫码，请在手机端点击确认登录...")
                    label = "微信" if qr.provider == "wechat" else "第一师范 APP"
                    return qr.public_dict("waiting", f"等待「{label}」扫码...")
                raise
            body = resp.content.decode("utf-8", errors="replace")
            if qr.protocol in {"wechat_open", "lyuap_wx_open"}:
                status, code_or_url = parse_wechat_poll_response(body)
            elif qr.protocol == "wecom":
                status, code_or_url = parse_wecom_poll_response(body)
            else:
                status, code_or_url = parse_cas_qr_status_response(body)

        if status == "waiting":
            label = "微信" if qr.provider == "wechat" else "第一师范 APP"
            return qr.public_dict("waiting", f"等待「{label}」扫码...")
        if status == "scanned":
            if qr.protocol in {"wechat_open", "lyuap_wx_open"} and qr.last_code != "404":
                self._qr_session = replace(qr, last_code="404")
            return qr.public_dict("scanned", "已扫码，请在手机端点击确认登录...")
        if status == "expired":
            self._qr_session = None
            return qr.public_dict("expired", "二维码已过期或已取消，请刷新重新获取。")

        # Confirmed: complete callback / CAS submit to obtain authenticated EAMS JSESSIONID.
        if qr.protocol == "lyuap_wx_open":
            if not code_or_url:
                self._qr_session = None
                return qr.public_dict("failed", "微信扫码确认后未返回授权码，请刷新二维码重试。")
            open_resp = await self._auth_request(
                "POST",
                qr.callback_url,
                json_data={"code": code_or_url, "state": qr.state},
                headers=_lyuap_headers(qr.login_url, json_body=True),
                allow_qr_hosts=True,
            )
            try:
                open_json = open_resp.json()
            except ValueError:
                open_json = None
            open_meta = open_json.get("meta") if isinstance(open_json, dict) and isinstance(open_json.get("meta"), dict) else {}
            open_data = open_json.get("data") if isinstance(open_json, dict) and isinstance(open_json.get("data"), dict) else None
            if not open_meta.get("success") or not open_data:
                self._qr_session = None
                reason = str(open_meta.get("message") or "微信授权校验失败，请刷新二维码重试。")
                return qr.public_dict("failed", reason)
            if str(open_data.get("type", "")).strip() == "0":
                self._qr_session = None
                return qr.public_dict(
                    "failed",
                    "当前微信尚未绑定学校统一身份认证账号，请先在内置教务页或浏览器中用微信扫码并完成一次账号绑定。",
                )
            user_name = str(open_data.get("userName") or "").strip()
            pass_word = str(open_data.get("passWord") or "").strip()
            svc = qr.service_url or str(open_data.get("service") or "").strip() or EAMS_HOME_URL
            if not user_name:
                self._qr_session = None
                return qr.public_dict("failed", "微信扫码确认成功，但统一身份认证未返回账号信息，请刷新重试。")
            return await self._complete_lyuap_ticket_login(
                qr,
                user_name,
                pass_word,
                svc,
                qr.login_type or "13",
                profile_seed=_profile_from_payload(open_data),
            )

        if qr.protocol in {"wechat_open", "wecom"} and qr.callback_url and code_or_url:
            sep = "&" if "?" in qr.callback_url else "?"
            params = {"code": code_or_url}
            if qr.state:
                params["state"] = qr.state
            callback_target = f"{qr.callback_url}{sep}{urlencode(params)}"
            await self._auth_request("GET", callback_target, headers={"Referer": qr.login_url}, allow_qr_hosts=True)
        elif qr.protocol == "cas_qr":
            if code_or_url and is_qr_provider_url(code_or_url):
                await self._auth_request("GET", code_or_url, headers={"Referer": qr.login_url}, allow_qr_hosts=True)
            else:
                form_data = dict(qr.hidden_fields)
                form_data.setdefault("_eventId", "submit")
                form_data["cllt"] = "qrLogin"
                form_data["dllt"] = "generalLogin"
                if qr.uuid:
                    form_data["uuid"] = qr.uuid
                await self._auth_request(
                    "POST",
                    qr.submit_url or qr.login_url,
                    data=form_data,
                    headers={"Referer": qr.login_url},
                    allow_qr_hosts=True,
                )

        # Verify final EAMS session.
        home_resp = await self._auth_request("GET", EAMS_HOME_URL, allow_qr_hosts=True)
        home_check = parse_login_page(home_resp.content, str(home_resp.url), status_code=home_resp.status_code)
        if not home_check.authenticated:
            self._qr_session = None
            return qr.public_dict("failed", "扫码已确认，但未能完成教务系统会话跳转（可能需要先在学校统一认证绑定微信/APP）。")

        self._qr_session = None
        self._reset_catalog()
        self._user_profile = {}
        self._cookies_loaded = True
        self._cookie_source = f"qr_{qr.provider}"
        profile = await self.fetch_user_profile(
            initial_html=home_resp.content,
            initial_url=str(home_resp.url),
            force=True,
        )
        result = qr.public_dict("confirmed", "扫码登录成功！正在自动识别选课轮次并加载课程表。")
        result["user_profile"] = profile
        return result

    async def init_direct_login(self, login_url: str = "") -> dict[str, object]:
        """Fetch the EAMS/CAS login page and optional CAPTCHA image for in-Web-UI authentication."""
        await self.start()
        target = (login_url or EAMS_HOME_URL).strip()
        if not is_school_auth_url(target):
            raise ValueError("登录地址必须属于本校域名（*.hnfnu.edu.cn）。")
        response = await self._auth_request("GET", target)
        challenge = parse_login_page(response.content, str(response.url), status_code=response.status_code)
        captcha_data_url = ""
        if not challenge.authenticated and challenge.captcha_url:
            captcha_data_url = await self._fetch_captcha_data_url(challenge.captcha_url, challenge.login_url)
        self._login_challenge = challenge
        self._login_captcha_data_url = captcha_data_url
        if challenge.authenticated:
            self._cookies_loaded = True
            if not self._cookie_source:
                self._cookie_source = "direct_login"
            await self.fetch_user_profile(initial_html=response.content, initial_url=str(response.url))
        return challenge.public_dict(captcha_data_url)

    async def refresh_login_captcha(self) -> dict[str, object]:
        await self.start()
        challenge = self._login_challenge
        if challenge is None or not challenge.captcha_url:
            return await self.init_direct_login()
        captcha_data_url = await self._fetch_captcha_data_url(challenge.captcha_url, challenge.login_url)
        self._login_captcha_data_url = captcha_data_url
        return challenge.public_dict(captcha_data_url)

    async def submit_direct_login(self, username: str, password: str, captcha: str = "") -> dict[str, object]:
        """Submit EAMS/CAS login credentials strictly in memory without persisting passwords."""
        user = username.strip()
        if not user or not password:
            raise ValueError("请输入学号和密码。")
        await self.start()
        if self._login_challenge is None or self._login_challenge.authenticated:
            await self.init_direct_login()
        challenge = self._login_challenge
        assert challenge is not None
        if challenge.authenticated:
            self._cookies_loaded = True
            self._cookie_source = self._cookie_source or "direct_login"
            return challenge.public_dict("")
        if challenge.unsupported_reason:
            raise RuntimeError(challenge.unsupported_reason)
        if not is_school_auth_url(challenge.action_url):
            raise RuntimeError("登录表单提交地址不在本校允许域名范围内。")

        form_data = dict(challenge.hidden_fields)
        form_data[challenge.username_field] = user
        if challenge.salt_prefix:
            form_data[challenge.password_field] = hashlib.sha1(
                f"{challenge.salt_prefix}{password}".encode("utf-8")
            ).hexdigest()
        else:
            form_data[challenge.password_field] = password
        if challenge.captcha_field:
            code = captcha.strip()
            if not code:
                return {
                    **challenge.public_dict(self._login_captcha_data_url),
                    "error": "请输入图形验证码。",
                }
            form_data[challenge.captcha_field] = code

        response = await self._auth_request(
            challenge.method,
            challenge.action_url,
            data=form_data,
            headers={"Referer": challenge.login_url},
        )
        profile_resp = response
        next_challenge = parse_login_page(response.content, str(response.url), status_code=response.status_code)
        if not next_challenge.authenticated:
            # Double check EAMS home in case login returned an intermediate redirect/script page.
            check_resp = await self._auth_request("GET", EAMS_HOME_URL)
            check_check = parse_login_page(check_resp.content, str(check_resp.url), status_code=check_resp.status_code)
            if check_check.authenticated:
                profile_resp = check_resp
                next_challenge = LoginChallenge(
                    authenticated=True,
                    login_url=str(check_resp.url),
                    action_url="",
                    method="GET",
                    username_field="",
                    password_field="",
                    captcha_field="",
                    captcha_url="",
                    auth_kind=challenge.auth_kind,
                    message="登录成功。",
                )
        if not next_challenge.authenticated:
            captcha_data_url = ""
            if next_challenge.captcha_url:
                captcha_data_url = await self._fetch_captcha_data_url(next_challenge.captcha_url, next_challenge.login_url)
            self._login_challenge = next_challenge
            self._login_captcha_data_url = captcha_data_url
            reason = next_challenge.message or "账号、密码或验证码错误，请重试。"
            return {**next_challenge.public_dict(captcha_data_url), "error": reason}

        self._login_challenge = None
        self._login_captcha_data_url = ""
        self._reset_catalog()
        self._user_profile = {}
        self._cookies_loaded = True
        self._cookie_source = "direct_login"
        await self.fetch_user_profile(
            seed={"student_id": user},
            initial_html=profile_resp.content,
            initial_url=str(profile_resp.url),
            force=True,
        )
        return next_challenge.public_dict("")

    async def sync_edge_cookies(self) -> int:
        await self.start()

        try:
            cookies = await self._cookies_from_edge_debugger()
        except Exception as debugger_error:
            cookies = await self._cookies_from_edge_database(debugger_error)
        client = self._require_client()
        if not cookies:
            raise LoginRequiredError("No HNFNU EAMS cookies were found. Log in in the dedicated Edge window first.")
        self._reset_catalog()
        self._user_profile = {}
        self._profile_attempted = False
        client.cookies.clear()
        for cookie in cookies:
            client.cookies.set(cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie.get("path") or "/")
        self._cookies_loaded = True
        self._cookie_source = "edge"
        return len(cookies)

    async def _cookies_from_edge_debugger(self, timeout_seconds: float = 5.0) -> list[dict[str, str]]:
        endpoint = f"http://127.0.0.1:{EDGE_DEBUG_PORT}/json/version"
        deadline = time.monotonic() + max(0.5, float(timeout_seconds))
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as client:
            async with client.get(endpoint) as response:
                response.raise_for_status()
                websocket_url = (await response.json()).get("webSocketDebuggerUrl", "")
            if not websocket_url:
                raise RuntimeError("Edge did not expose a DevTools browser endpoint.")
            remaining = max(0.2, deadline - time.monotonic())
            ws_kwargs: dict[str, object] = (
                {"timeout": aiohttp.ClientWSTimeout(ws_receive=remaining, ws_close=remaining)}
                if hasattr(aiohttp, "ClientWSTimeout")
                else {"timeout": remaining, "receive_timeout": remaining}
            )
            async with client.ws_connect(websocket_url, **ws_kwargs) as websocket:
                await websocket.send_json({"id": 1, "method": "Storage.getCookies"})
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out waiting for Edge DevTools cookies.")
                    message = await websocket.receive(timeout=remaining)
                    if message.type != aiohttp.WSMsgType.TEXT:
                        raise RuntimeError("Edge closed the DevTools cookie request.")
                    payload = message.json()
                    if payload.get("id") != 1:
                        continue
                    if "error" in payload:
                        raise RuntimeError(str(payload["error"]))
                    raw = payload.get("result", {}).get("cookies", [])
                    return [
                        {
                            "name": str(cookie.get("name", "")),
                            "value": str(cookie.get("value", "")),
                            "domain": str(cookie.get("domain", "")),
                            "path": str(cookie.get("path", "/")),
                        }
                        for cookie in raw
                        if _cookie_domain_matches(str(cookie.get("domain", "")), SCHOOL_HOST)
                    ]

    async def _cookies_from_edge_database(self, debugger_error: Exception) -> list[dict[str, str]]:

        def load() -> list:
            try:
                import browser_cookie3
            except ImportError as error:
                raise RuntimeError("Install browser-cookie3 or paste the EAMS Cookie header in the Web UI.") from error
            candidates = [
                self._profile_dir / "Default" / "Network" / "Cookies",
                self._profile_dir / "Default" / "Cookies",
            ]
            errors: list[str] = []
            for cookie_file in candidates:
                if not cookie_file.exists():
                    continue
                try:
                    return [
                        {"name": cookie.name, "value": cookie.value, "domain": cookie.domain, "path": cookie.path or "/"}
                        for cookie in browser_cookie3.edge(cookie_file=str(cookie_file), domain_name=SCHOOL_HOST)
                    ]
                except Exception as error:
                    errors.append(str(error))
            detail = errors[-1] if errors else "No Edge cookie database was found in the dedicated profile."
            raise RuntimeError(
                f"Could not synchronize Edge cookies. DevTools: {debugger_error}. Cookie database: {detail}. "
                "Close the dedicated Edge window and reopen it from the Web UI, or paste the Cookie header."
            )

        try:
            return await asyncio.wait_for(asyncio.to_thread(load), timeout=8.0)
        except (TimeoutError, asyncio.TimeoutError) as timeout_error:
            raise RuntimeError(
                f"Timed out reading Edge cookies. DevTools: {debugger_error}. "
                "Close the dedicated Edge window and reopen it from the Web UI, or paste the Cookie header."
            ) from timeout_error

    def reset_backoff(self) -> None:
        self._consecutive_errors = 0
        self._scheduler.clear_defer()

    async def capture_course_page(self) -> list[CourseRow]:
        warm_timeout = min(6.0, max(3.0, self._config.poll_timeout_seconds * 1.5))
        try:
            await asyncio.wait_for(self.warm_selection_context(), timeout=warm_timeout)
        except LoginRequiredError:
            raise
        except Exception:
            pass
        return await self.read_course_rows(force_catalog_refresh=True)

    async def warm_selection_context(self, *, allow_recovery: bool = True, _locked: bool = False) -> bool:
        """Visit EAMS defaultPage to initialize server session state, known selected courses, and hidden tokens."""
        if _locked:
            return await self._warm_selection_context_unlocked(allow_recovery=allow_recovery)
        async with self._lock:
            return await self._warm_selection_context_unlocked(allow_recovery=allow_recovery)

    async def _warm_selection_context_unlocked(self, *, allow_recovery: bool = True) -> bool:
        default_page_url = _derive_default_page_url(self._config.course_list_url)
        if not is_course_selection_url(default_page_url) or not self._cookies_loaded:
            return False
        poll_timeout = httpx.Timeout(self._config.poll_timeout_seconds, connect=min(2.0, self._config.poll_timeout_seconds))
        response = await self._request("GET", default_page_url, priority=1, timeout=poll_timeout)
        if _looks_like_login(str(response.url), _response_text(response)):
            if allow_recovery and self._cookie_source == "edge":
                for _ in range(self._config.session_recovery_attempts):
                    try:
                        await self.sync_edge_cookies()
                    except LoginRequiredError:
                        raise
                    except Exception as sync_error:
                        raise LoginRequiredError(f"The EAMS session expired and cookie sync failed: {sync_error}") from sync_error
                    response = await self._request("GET", default_page_url, priority=1, timeout=poll_timeout)
                    if not _looks_like_login(str(response.url), _response_text(response)):
                        break
                else:
                    raise LoginRequiredError("The EAMS session expired while warming selection context.")
            else:
                raise LoginRequiredError("The EAMS session expired while warming selection context.")
        selected_serials, definitive = parse_selected_course_serials(response.content)
        self.selected_list_known = definitive
        self.known_selected_serials = selected_serials if definitive else set()
        soup = BeautifulSoup(response.content, "html.parser")
        self._token_fields = _csrf_fields(soup)
        self._context_version += 1
        self._catalog_cache = []
        self._actions.clear()
        self._context_warmed = True
        self._context_warmed_at = time.monotonic()
        return True

    async def keepalive(self) -> bool:
        """Send a lightweight EAMS request to keep JSESSIONID alive during long scheduled waits."""
        if not self._cookies_loaded:
            raise LoginRequiredError("The EAMS session is not connected.")
        default_page_url = _derive_default_page_url(self._config.course_list_url)
        if is_course_selection_url(default_page_url):
            return await self.warm_selection_context()
        poll_timeout = httpx.Timeout(self._config.poll_timeout_seconds, connect=min(2.0, self._config.poll_timeout_seconds))
        response = await self._request("GET", EAMS_HOME_URL, priority=2, timeout=poll_timeout)
        if _looks_like_login(str(response.url), _response_text(response)):
            if self._cookie_source == "edge":
                for _ in range(self._config.session_recovery_attempts):
                    await self.sync_edge_cookies()
                    response = await self._request("GET", EAMS_HOME_URL, priority=2, timeout=poll_timeout)
                    if not _looks_like_login(str(response.url), _response_text(response)):
                        return True
            raise LoginRequiredError("The EAMS session expired during scheduled wait keepalive.")
        return True

    async def discover_election_urls(self, profile_id: str = "") -> dict[str, object]:
        """Auto-discover active EAMS course_list_url and course_count_url using current cookies."""
        await self.start()
        if not self._cookies_loaded:
            await self.sync_edge_cookies()
        poll_timeout = httpx.Timeout(max(5.0, self._config.poll_timeout_seconds), connect=3.0)
        profiles: list[dict[str, str]] = []
        chosen_pid = profile_id.strip()
        default_page_url = ""
        if chosen_pid:
            default_page_url = f"https://{SCHOOL_HOST}:9080{ELECT_COURSE_PATH}!defaultPage.action?electionProfile.id={chosen_pid}"
        else:
            index_url = f"https://{SCHOOL_HOST}:9080{ELECT_COURSE_PATH}.action"
            response = await self._request("GET", index_url, priority=1, timeout=poll_timeout)
            text = _response_text(response)
            if _looks_like_login(str(response.url), text):
                self._cookies_loaded = False
                self._user_profile = {}
                self._profile_attempted = False
                raise LoginRequiredError("EAMS 登录状态已失效，请重新登录后再自动识别。")
            profiles = parse_election_profiles(response.content, str(response.url))
            if not profiles:
                index_alt = f"https://{SCHOOL_HOST}:9080{ELECT_COURSE_PATH}!index.action"
                alt_resp = await self._request("GET", index_alt, priority=1, timeout=poll_timeout)
                if _looks_like_login(str(alt_resp.url), _response_text(alt_resp)):
                    self._cookies_loaded = False
                    self._user_profile = {}
                    self._profile_attempted = False
                    raise LoginRequiredError("EAMS 登录状态已失效，请重新登录后再自动识别。")
                profiles = parse_election_profiles(alt_resp.content, str(alt_resp.url))
            if not profiles:
                raise CoursePageNotReadyError("当前未在 EAMS 选课入口页面发现开放的选课轮次，请确认是否已到选课开放时间。")
            chosen_pid = profiles[0]["profile_id"]
            default_page_url = profiles[0]["default_page_url"]

        page_resp = await self._request("GET", default_page_url, priority=1, timeout=poll_timeout)
        if _looks_like_login(str(page_resp.url), _response_text(page_resp)):
            self._cookies_loaded = False
            self._user_profile = {}
            self._profile_attempted = False
            raise LoginRequiredError("EAMS 登录状态已失效，请重新登录后再试。")
        endpoints = parse_election_endpoints(page_resp.content, str(page_resp.url))
        selected_serials, definitive = parse_selected_course_serials(page_resp.content)
        if definitive:
            self.selected_list_known = True
            self.known_selected_serials = selected_serials
        tokens = _csrf_fields(BeautifulSoup(page_resp.content, "html.parser"))
        if tokens:
            self._token_fields = tokens
        self._context_warmed = True
        self._context_warmed_at = time.monotonic()
        if not endpoints["course_list_url"]:
            raise CoursePageNotReadyError("未能从选课页面解析出课程列表地址（data.action），请手动复制 Network 地址。")
        return {
            **endpoints,
            "profiles": profiles,
        }

    async def read_course_rows(self, *, force_catalog_refresh: bool = False) -> list[CourseRow]:
        if not self._config.course_list_url:
            raise CoursePageNotReadyError("Set the current EAMS course-list or data URL in the Web UI first.")
        if not self._cookies_loaded:
            raise LoginRequiredError("Connect the EAMS HTTP session or synchronize Edge cookies first.")
        if force_catalog_refresh:
            self._catalog_cache = []
        try:
            return await self._read_course_rows_once()
        except LoginRequiredError:
            if self._cookie_source != "edge":
                raise
            for _ in range(self._config.session_recovery_attempts):
                try:
                    await self.sync_edge_cookies()
                except LoginRequiredError:
                    continue
                except Exception as sync_error:
                    raise LoginRequiredError(f"The EAMS session expired and cookie sync failed: {sync_error}") from sync_error
                try:
                    if self.ready:
                        await self.warm_selection_context(allow_recovery=False)
                    return await self._read_course_rows_once()
                except LoginRequiredError:
                    continue
            raise

    @staticmethod
    def _read_live_counts(response: httpx.Response) -> dict[str, tuple[int, int]]:
        text = response.content.decode("utf-8", errors="replace")
        if _looks_like_login(str(response.url), text):
            raise LoginRequiredError("The EAMS session expired. Log in again and synchronize cookies.")
        return _parse_lesson_count_maps(text)

    async def _read_course_rows_once(self) -> list[CourseRow]:
        async with self._lock:
            config = self._config
            poll_timeout = httpx.Timeout(config.poll_timeout_seconds, connect=min(2.0, config.poll_timeout_seconds))
            if self._context_warmed and time.monotonic() - self._context_warmed_at >= config.action_ttl_seconds:
                await self.warm_selection_context(_locked=True)
            version = self._context_version
            now = time.monotonic()
            cache_valid = (
                bool(config.course_count_url)
                and bool(self._catalog_cache)
                and self._catalog_url == config.course_list_url
                and (now - self._catalog_cached_at) < config.catalog_ttl_seconds
                and (now - self._actions_at) < config.action_ttl_seconds
                and (self._missing_since is None or now - self._missing_since < 30)
            )
            if cache_valid:
                count_response = await self._request("GET", config.course_count_url, timeout=poll_timeout)
                started = time.monotonic()
                counts = self._read_live_counts(count_response)
                if self._context_version != version or not self._row_index:
                    raise CoursePageNotReadyError("Course configuration changed during the request.")
                # Reuse immutable metadata and actions. Only changed seat counters allocate rows.
                for lesson_id, row in self._row_index.items():
                    pair = counts.get(lesson_id)
                    if pair is None:
                        if row.counts_known:
                            self._row_index[lesson_id] = replace(row, counts_known=False, selected=0, capacity=0)
                    elif not row.counts_known or pair != (row.selected, row.capacity):
                        self._row_index[lesson_id] = replace(row, selected=pair[0], capacity=pair[1], counts_known=True)
                rows = list(self._row_index.values())
                self._track_missing_targets()
                self.performance.elapsed("parse", started)
                return rows

            response = await self._request("GET", config.course_list_url, timeout=poll_timeout)
            started = time.monotonic()
            lessons, inline_counts = _parse_data_action_catalog(
                response.content,
                str(response.url),
                config.selection_url,
                self._token_fields,
            )
            parse_time = time.monotonic() - started
            count_response = None
            if config.course_count_url:
                count_response = await self._request("GET", config.course_count_url, timeout=poll_timeout)
            started = time.monotonic()
            live_counts = self._read_live_counts(count_response) if count_response is not None else None
            if lessons:
                rows, actions = _materialize_catalog_rows(
                    lessons, live_counts if live_counts is not None else inline_counts,
                    self._token_fields, require_live=live_counts is not None,
                )
            else:
                rows, actions = parse_course_page(response.content, str(response.url), config.selection_url)
                if live_counts is not None:
                    rows = [
                        replace(row, selected=live_counts[row.lesson_id][0], capacity=live_counts[row.lesson_id][1])
                        if row.lesson_id in live_counts else replace(row, selected=0, capacity=0, counts_known=False)
                        for row in rows
                    ]
            self.performance.add("parse", (parse_time + time.monotonic() - started) * 1000)
            if not rows:
                text = _response_text(response)
                if _looks_like_login(str(response.url), text):
                    raise LoginRequiredError("The EAMS session expired. Log in again and synchronize cookies.")
                if count_response is not None:
                    count_text = _response_text(count_response)
                    if _looks_like_login(str(count_response.url), count_text):
                        raise LoginRequiredError("The EAMS session expired. Log in again and synchronize cookies.")
                raise CoursePageNotReadyError("The HTTP responses did not contain matching EAMS course and seat-count data. Check both Network request URLs.")
            if (
                self._context_version != version
                or self._config.course_list_url != config.course_list_url
                or self._config.course_count_url != config.course_count_url
                or self._config.selection_url != config.selection_url
            ):
                raise CoursePageNotReadyError("Course-page configuration changed during the request; check the current page again.")
            self._row_index = {row.lesson_id: row for row in rows}
            self._lesson_ids = {row.course_serial: row.lesson_id for row in rows}
            self._catalog_cache = []
            if lessons and "" not in self._row_index and len(self._row_index) == len(rows):
                self._catalog_cache = lessons
                self._catalog_url = config.course_list_url
                self._catalog_cached_at = time.monotonic()
            self._actions = actions
            self._actions_at = time.monotonic()
            self._missing_since = None
            self._track_missing_targets()
            return rows

    def _track_missing_targets(self) -> None:
        """Keep polling live counts. Re-fetch a stale catalog at most once per 30s for missing targets."""
        for target in self._config.courses:
            if not target.enabled:
                continue
            row = self._row_index.get(self._lesson_ids.get(target.course_serial, ""))
            if not row or not row.counts_known or (target.auto_click and not self.has_cached_action(target.course_serial)):
                self._missing_since = self._missing_since or time.monotonic()
                return
        self._missing_since = None

    def target_rows(self, rows: list[CourseRow]) -> list[CourseRow]:
        """Resolve enabled targets without rebuilding a full serial index on hot polls."""
        if not self._catalog_cache:
            return rows
        return [self._row_index[self._lesson_ids[t.course_serial]] for t in self._config.courses
                if t.enabled and t.course_serial in self._lesson_ids]

    async def verify_course_selected(self, course_serial: str) -> bool | None:
        # HNFNU's data.action payload does not expose an `elected` flag. Its
        # default page publishes the authoritative selected list as
        # `takedLessonsStr`, so verify against that list first.
        default_page_url = _derive_default_page_url(self._config.course_list_url)
        if is_course_selection_url(default_page_url):
            config = self._config
            version = self._context_version
            poll_timeout = httpx.Timeout(config.poll_timeout_seconds, connect=min(2.0, config.poll_timeout_seconds))
            response = await self._request("GET", default_page_url, priority=1, timeout=poll_timeout)
            if self._context_version != version:
                return None
            if _looks_like_login(str(response.url), _response_text(response)):
                raise LoginRequiredError("Log in again before verifying selection.")
            selected_serials, definitive = parse_selected_course_serials(response.content)
            if definitive:
                self.selected_list_known = True
                self.known_selected_serials = selected_serials
                return course_serial in selected_serials
        rows = await self.read_course_rows()
        row = next((candidate for candidate in rows if candidate.course_serial == course_serial), None)
        return row.elected if row is not None else None

    async def focus_course(self, course_serial: str) -> None:
        if not self._config.course_list_url:
            raise CoursePageNotReadyError("Set the current EAMS course-list URL first.")
        url = self._config.course_list_url
        if "!data.action" in url.lower() or "!querystdcount.action" in url.lower():
            derived = _derive_default_page_url(url)
            if is_course_selection_url(derived):
                url = derived
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2), trust_env=False) as client:
                async with client.get(f"http://127.0.0.1:{EDGE_DEBUG_PORT}/json") as response:
                    tabs = await response.json()
                tab = next((tab for tab in tabs if tab.get("url") == url), None)
                if tab:
                    async with client.get(f"http://127.0.0.1:{EDGE_DEBUG_PORT}/json/activate/{tab['id']}") as response:
                        response.raise_for_status()
                    return
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError, ValueError, KeyError):
            pass
        now = time.monotonic()
        if now - self._focused_at.get(url, 0.0) >= 5.0:
            executable = _edge_executable()
            subprocess.Popen(
                [
                    executable,
                    f"--user-data-dir={self._profile_dir}",
                    f"--remote-debugging-port={EDGE_DEBUG_PORT}",
                    "--remote-debugging-address=127.0.0.1",
                    url,
                ]
            )
            self._focused_at[url] = now

    async def select_course(self, course_serial: str) -> SelectionResult:
        if course_serial not in self._actions or (self._actions_at and time.monotonic() - self._actions_at > self._config.action_ttl_seconds):
            await self.read_course_rows(force_catalog_refresh=True)
        action = self._actions.get(course_serial)
        version = self._context_version
        if action is None:
            return SelectionResult("SELECTION_FAILED", f"No HTTP selection action was found for {course_serial}; use the EAMS data response URL or configure selection_url.")
        if not is_course_selection_url(action.url):
            raise RuntimeError("The derived selection endpoint is outside the allowed HNFNU EAMS path.")
        default_page_url = _derive_default_page_url(self._config.course_list_url)
        referer = default_page_url if is_course_selection_url(default_page_url) else self._config.course_list_url
        headers = {
            "Referer": referer,
            "Origin": "https://jwgl.hnfnu.edu.cn:9080",
            "X-Requested-With": "XMLHttpRequest",
        }
        form_data = dict(action.data)
        form_data.update(self._token_fields)
        submit_timeout = httpx.Timeout(self._config.submit_timeout_seconds, connect=min(3.0, self._config.submit_timeout_seconds))
        queued = time.monotonic()
        method_upper = action.method.upper()
        req_kwargs: dict[str, object] = {"headers": headers, "timeout": submit_timeout}
        if method_upper == "GET":
            if form_data:
                req_kwargs["params"] = form_data
        else:
            req_kwargs["data"] = form_data
        async with self._submit_semaphore:
            response = await self._request(
                method_upper,
                action.url,
                retry=False,
                urgent=True,
                should_send=lambda: (
                    self.submission_allowed(course_serial) and self._context_version == version
                    and self.has_cached_action(course_serial) and self._actions.get(course_serial) == action
                ),
                submission=(course_serial, queued),
                **req_kwargs,
            )
        text = _response_text(response)
        retry_after_seconds = _retry_after_seconds(response.headers.get("Retry-After", ""))
        if retry_after_seconds is not None:
            await self._defer_requests(retry_after_seconds)
        if response.status_code in {429, 500, 502, 503, 504}:
            return SelectionResult(
                "SELECTION_OUTCOME_UNKNOWN",
                f"EAMS returned temporary HTTP {response.status_code}; verify before retrying.",
                response.status_code,
                retry_after_seconds,
            )
        if _looks_like_login(str(response.url), text):
            raise LoginRequiredError("The EAMS session expired before the selection request completed.")
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            success = payload.get("success")
            status = str(payload.get("status", "")).lower()
            message = str(payload.get("message", payload.get("msg", ""))).strip()
            if success is True or status in {"success", "ok"}:
                return SelectionResult("SELECTION_SUCCESS", message or f"EAMS reported that {course_serial} was selected successfully.")
            if success is False or status in {"failed", "failure", "error"}:
                if classify_selection_text(message) == "VERIFICATION_REQUIRED":
                    return SelectionResult("VERIFICATION_REQUIRED", "EAMS requires manual verification.")
                return SelectionResult("SELECTION_FAILED", message or f"EAMS rejected {course_serial}.",
                                       retry_after_seconds=retry_after_seconds, failure_code=classify_failure_reason(message))
        classification = classify_selection_text(text)
        if classification == "VERIFICATION_REQUIRED":
            return SelectionResult(classification, f"EAMS requires manual verification for {course_serial}.")
        if classification == "SELECTION_FAILED" or response.status_code >= 400:
            excerpt = " ".join(text.split())[:240]
            return SelectionResult("SELECTION_FAILED", f"EAMS rejected {course_serial}: {excerpt or response.status_code}", response.status_code, retry_after_seconds, failure_code=classify_failure_reason(text))
        if classification == "SELECTION_SUCCESS":
            return SelectionResult(classification, f"EAMS reported that {course_serial} was selected successfully.")
        return SelectionResult("SELECTION_SUBMITTED", f"Submitted the EAMS HTTP selection request for {course_serial}; the response did not contain a definitive result message.")

    async def _request(
        self,
        method: str,
        url: str,
        retry: bool | None = None,
        urgent: bool = False,
        priority: int = 2,
        should_send=None,
        submission: tuple[str, float] | None = None,
        **kwargs,
    ) -> httpx.Response:
        if not is_school_eams_url(url):
            raise RuntimeError("Refused an HTTP request outside the HNFNU EAMS domain.")
        retryable = method.upper() in {"GET", "HEAD"} if retry is None else retry
        attempts = 3 if retryable else 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            await self._wait_for_request_slot(urgent=urgent, priority=0 if urgent else priority)
            if should_send is not None and not should_send():
                raise SubmissionStoppedError("Selection stopped before sending the request.")
            started = time.monotonic()
            wall_started = time.time()
            if submission:
                serial, queued = submission
                self.performance.add("queue", (started - queued) * 1000)
                observed = self._observation_times.pop(serial, None)
                if observed is not None:
                    self.performance.add("dispatch", (started - observed) * 1000)
            try:
                try:
                    response = await self._request_with_allowed_redirects(
                        method, url, urgent=urgent, priority=priority, **kwargs
                    )
                finally:
                    if submission:
                        self.performance.elapsed("submit", started)
                    elif url == (self._config.course_count_url or self._config.course_list_url):
                        self.performance.elapsed("poll", started)
            except httpx.TransportError as error:
                if (
                    retryable
                    and not self._use_env_proxy
                    and isinstance(error, (httpx.ConnectTimeout, httpx.ConnectError, httpx.ProxyError))
                    and isinstance(getattr(self._client, "_transport", None), httpx.AsyncHTTPTransport)
                ):
                    await self._enable_env_proxy()
                self.http_metrics["transport_errors"] += 1
                self._request_failed()
                last_error = error
                if attempt + 1 >= attempts:
                    raise
            else:
                self.http_metrics["last_request_ms"] = round((time.monotonic() - started) * 1000, 2)
                date_header = response.headers.get("Date")
                if date_header:
                    try:
                        parsed_dt = parsedate_to_datetime(date_header)
                        if parsed_dt.tzinfo is None:
                            parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                        # HTTP Date is truncated down to whole seconds [D, D+1), so its midpoint is D + 0.5.
                        server_time = parsed_dt.timestamp() + 0.5
                        offset = server_time - (wall_started + time.time()) / 2
                        if abs(offset) <= 300:
                            self._clock_samples = (self._clock_samples + [offset])[-9:]
                    except (ValueError, TypeError, OverflowError):
                        pass
                if response.status_code in {429, 500, 502, 503, 504}:
                    self._request_failed()
                    delay = _retry_after_seconds(response.headers.get("Retry-After", ""))
                    if response.status_code == 429:
                        self.http_metrics["429_count"] += 1
                        self._scheduler.defer(delay if delay is not None else 2 ** min(self._consecutive_errors, 5))
                else:
                    self._consecutive_errors = 0
                delay = _retry_after_seconds(response.headers.get("Retry-After", "")) if response.status_code in {429, 500, 502, 503, 504} else None
                effective_delay = delay if delay is not None else (2.0**attempt)
                # Never sleep long backoffs while holding caller locks; defer scheduler and fail fast on 429 / long Retry-After.
                should_retry_now = (
                    response.status_code in {500, 502, 503, 504}
                    and attempt + 1 < attempts
                    and effective_delay <= 2.5
                )
                if not should_retry_now:
                    if response.status_code in {429, 500, 502, 503, 504} and delay is not None:
                        await self._defer_requests(delay)
                    if retryable:
                        response.raise_for_status()
                    return response
                await self._defer_requests(effective_delay)
                await response.aclose()
                await asyncio.sleep(effective_delay + random.uniform(0.0, 0.25))
                continue
            await asyncio.sleep(2.0**attempt + random.uniform(0.0, 0.25))
        if last_error is not None:
            raise last_error
        raise RuntimeError("The EAMS request failed without a response.")

    async def _wait_for_request_slot(self, urgent: bool = False, priority: int = 2) -> None:
        await self._scheduler.acquire(priority, urgent)

    def _request_failed(self) -> None:
        self.http_metrics["request_errors"] += 1
        self._consecutive_errors += 1
        if self._consecutive_errors >= self._config.error_circuit_threshold:
            self._scheduler.defer(self._config.circuit_open_seconds)

    def request_metrics(self) -> dict:
        return {
            **self.http_metrics,
            **self._scheduler.snapshot(),
            "server_offset_seconds": self.server_offset_seconds,
            "clock_calibrated": bool(self._calibration_summary.get("calibrated") or self._clock_samples),
            "catalog_cached": bool(self._catalog_cache),
            "context_warmed": self._context_warmed,
        }

    @property
    def server_offset_seconds(self) -> float:
        if self._calibration_summary.get("calibrated") and self._calibration_source_kind == "eams":
            return float(self._calibration_summary["offset_seconds"])
        if self._clock_samples:
            return statistics.median(self._clock_samples)
        if self._calibration_summary.get("calibrated"):
            return float(self._calibration_summary["offset_seconds"])
        return 0.0

    def clear_clock_calibration(self) -> dict[str, object]:
        self._clock_samples.clear()
        self._calibration_samples = []
        self._calibration_summary = summarize_clock_samples([])[0]
        self._calibration_updated_at = None
        self._calibration_target_url = ""
        self._calibration_failed_count = 0
        self._calibration_source_kind = ""
        return self.clock_status()

    def clock_status(self) -> dict[str, object]:
        passive_offset_ms = round(statistics.median(self._clock_samples) * 1000.0, 2) if self._clock_samples else None
        return {
            **self._calibration_summary,
            "active_offset_seconds": round(self.server_offset_seconds, 4),
            "active_offset_ms": round(self.server_offset_seconds * 1000.0, 2),
            "passive_sample_count": len(self._clock_samples),
            "passive_offset_ms": passive_offset_ms,
            "updated_at": self._calibration_updated_at,
            "target_url": self._calibration_target_url,
            "failed_count": self._calibration_failed_count,
            "source_kind": self._calibration_source_kind,
            "samples": [sample.to_dict() for sample in self._calibration_samples],
        }

    async def calibrate_server_clock(
        self,
        url: str = "",
        samples: int = 8,
        spacing_ms: int = 220,
    ) -> dict[str, object]:
        """Probe the HNFNU EAMS server (or built-in Beijing time reference) Date header precisely."""
        target = (url or self._config.course_count_url or self._config.course_list_url or EAMS_HOME_URL).strip()
        is_public_ref = target in PUBLIC_CLOCK_URLS
        if not is_school_eams_url(target) and not is_public_ref:
            raise ValueError("校准地址必须属于本校 EAMS 域名（https://jwgl.hnfnu.edu.cn:9080/eams/...）或内置标准北京时间参考源。")
        count = max(1, min(int(samples), 15))
        spacing = max(100, min(int(spacing_ms), 2000)) / 1000.0
        await self.start()
        client = self._require_client()

        is_mock_transport = not isinstance(getattr(client, "_transport", None), httpx.AsyncHTTPTransport)
        probe_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        probe_timeout = httpx.Timeout(6.0, connect=4.0)

        async def _probe_once(probe_client: httpx.AsyncClient, method: str) -> tuple[float, float, float, int, str, str]:
            wall_started = time.time()
            mono_started = time.monotonic()
            async with probe_client.stream(method, target, timeout=probe_timeout) as response:
                mono_ended = time.monotonic()
                wall_ended = time.time()
                date_header = response.headers.get("Date", "").strip()
                status_code = response.status_code
                retry_after = response.headers.get("Retry-After", "")
                if method == "GET":
                    await response.aread()
            rtt_ms = (mono_ended - mono_started) * 1000.0
            return wall_started, wall_ended, rtt_ms, status_code, date_header, retry_after

        # Reuse the actual EAMS connection pool for direct probes, and prepare a proxy-aware fallback client.
        # Public time sources never receive session cookies.
        owned_clients: list[httpx.AsyncClient] = []
        active_client = client
        fallback_client: httpx.AsyncClient | None = None
        if not is_mock_transport:
            ssl_context = ssl.create_default_context(cafile=certifi.where())
            if is_public_ref:
                for use_env in (False, True):
                    owned_clients.append(httpx.AsyncClient(
                        follow_redirects=False, timeout=probe_timeout, verify=ssl_context,
                        trust_env=use_env, headers=probe_headers,
                    ))
                active_client, fallback_client = owned_clients
            else:
                fallback_client = httpx.AsyncClient(
                    follow_redirects=False, timeout=probe_timeout, verify=ssl_context,
                    trust_env=True, headers=probe_headers, cookies=client.cookies,
                )
                owned_clients.append(fallback_client)

        collected: list[ClockSample] = []
        failed_count = 0
        last_error: Exception | None = None
        probe_method = "HEAD"
        switched_to_fallback = False

        try:
            for index in range(1, count + 1):
                if not is_public_ref:
                    await self._scheduler.acquire(priority=1, urgent=True)
                try:
                    wall_started, wall_ended, rtt_ms, status_code, date_header, retry_after = await _probe_once(active_client, probe_method)
                except httpx.HTTPError as err:
                    if not switched_to_fallback and fallback_client is not None and isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError)):
                        switched_to_fallback = True
                        active_client = fallback_client
                        if not is_public_ref:
                            await self._scheduler.acquire(priority=1, urgent=True)
                        try:
                            wall_started, wall_ended, rtt_ms, status_code, date_header, retry_after = await _probe_once(active_client, probe_method)
                            if not is_public_ref:
                                await self._enable_env_proxy()
                        except httpx.HTTPError as fallback_err:
                            last_error = fallback_err
                            failed_count += 1
                            if not collected and failed_count >= 1:
                                break
                            if index < count:
                                await asyncio.sleep(spacing)
                            continue
                    elif probe_method == "HEAD":
                        probe_method = "GET"
                        if not is_public_ref:
                            await self._scheduler.acquire(priority=1, urgent=True)
                        try:
                            wall_started, wall_ended, rtt_ms, status_code, date_header, retry_after = await _probe_once(active_client, probe_method)
                        except httpx.HTTPError as get_err:
                            last_error = get_err
                            failed_count += 1
                            if not collected and failed_count >= 2:
                                break
                            if index < count:
                                await asyncio.sleep(spacing)
                            continue
                    else:
                        last_error = err
                        failed_count += 1
                        if not collected and failed_count >= 2:
                            break
                        if index < count:
                            await asyncio.sleep(spacing)
                        continue

                if probe_method == "HEAD" and status_code != 429 and (status_code in {400, 403, 404, 405, 501} or not date_header):
                    probe_method = "GET"
                    if not is_public_ref:
                        await self._scheduler.acquire(priority=1, urgent=True)
                    try:
                        wall_started, wall_ended, rtt_ms, status_code, date_header, retry_after = await _probe_once(active_client, probe_method)
                    except httpx.HTTPError as get_err:
                        last_error = get_err
                        failed_count += 1
                        if index < count:
                            await asyncio.sleep(spacing)
                        continue

                if not is_public_ref:
                    self.http_metrics["last_request_ms"] = round(rtt_ms, 2)
                if status_code == 429:
                    if not is_public_ref:
                        self.http_metrics["429_count"] += 1
                        delay = _retry_after_seconds(retry_after)
                        self._scheduler.defer(delay if delay is not None else 2.0)
                    raise RuntimeError("服务器返回 429 限流，已暂停时钟校准，请稍后再试。")
                if not date_header:
                    last_error = RuntimeError(f"响应（HTTP {status_code}）未包含 Date 响应头，无法计算服务端时间。")
                    failed_count += 1
                    if index < count:
                        await asyncio.sleep(spacing)
                    continue

                try:
                    parsed_dt = parsedate_to_datetime(date_header)
                except (TypeError, ValueError) as parse_err:
                    last_error = RuntimeError(f"无法解析 Date 响应头（{date_header}）：{parse_err}")
                    failed_count += 1
                    if index < count:
                        await asyncio.sleep(spacing)
                    continue
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                server_epoch = parsed_dt.timestamp()
                offset_low_ms = (server_epoch - wall_ended) * 1000.0
                offset_high_ms = (server_epoch + 1.0 - wall_started) * 1000.0
                midpoint_offset_ms = (offset_low_ms + offset_high_ms) / 2.0
                if abs(midpoint_offset_ms) > 300_000:
                    diff_sec = midpoint_offset_ms / 1000.0
                    raise RuntimeError(
                        f"本机与服务端时间偏差过大（约 {diff_sec:+.1f} 秒，超过 5 分钟上限），请先在 Windows 设置中同步系统时间。"
                    )

                collected.append(
                    ClockSample(
                        index=len(collected) + 1,
                        method=probe_method,
                        url=target,
                        status_code=status_code,
                        local_start=wall_started,
                        local_end=wall_ended,
                        rtt_ms=rtt_ms,
                        server_date_header=date_header,
                        server_epoch=server_epoch,
                        offset_low_ms=offset_low_ms,
                        offset_high_ms=offset_high_ms,
                        midpoint_offset_ms=midpoint_offset_ms,
                    )
                )
                if index < count:
                    await asyncio.sleep(spacing)
        finally:
            for extra in owned_clients:
                await extra.aclose()

        if not collected:
            if isinstance(last_error, RuntimeError):
                raise last_error
            error_detail = _format_probe_error(last_error)
            if is_public_ref:
                raise RuntimeError(f"无法连接公网时间参考源（{target}）：{error_detail}。请检查本机网络连接。")
            raise RuntimeError(
                f"无法连接 EAMS 服务器（{SCHOOL_HOST}:9080，已自动尝试绕过系统代理直连与代理回退，均失败：{error_detail}）。"
                "请确认当前已连接校园网/学校 VPN 且教务系统处于开放状态；若仅需先校准本机时间偏差，可将探测目标切换为「标准北京时间（公网参考）」。"
            )

        summary, annotated = summarize_clock_samples(collected)
        self._calibration_samples = annotated
        self._calibration_summary = summary
        self._calibration_updated_at = datetime.now(timezone.utc).isoformat()
        self._calibration_target_url = target
        self._calibration_failed_count = failed_count
        self._calibration_source_kind = "reference" if is_public_ref else "eams"
        if is_public_ref:
            self._clock_samples.clear()
        else:
            self._clock_samples = [round(item.midpoint_offset_ms / 1000.0, 4) for item in annotated[-9:]]
        return self.clock_status()

    async def _defer_requests(self, delay: float) -> None:
        self._scheduler.defer(delay)

    async def _request_with_allowed_redirects(
        self,
        method: str,
        url: str,
        *,
        urgent: bool = False,
        priority: int = 2,
        **kwargs,
    ) -> httpx.Response:
        current_method = method.upper()
        current_url = url
        current_kwargs = dict(kwargs)
        for _ in range(6):
            response = await self._require_client().request(current_method, current_url, **current_kwargs)
            try:
                req_content = getattr(response.request, "content", b"") if getattr(response, "request", None) is not None else b""
                self.http_metrics["bytes_sent"] += len(req_content) if isinstance(req_content, (bytes, bytearray)) else 0
                resp_content = getattr(response, "content", b"")
                self.http_metrics["bytes_received"] += len(resp_content) if isinstance(resp_content, (bytes, bytearray)) else 0
            except Exception:
                pass
            if not response.is_redirect:
                return response
            location = response.headers.get("Location", "").strip()
            if not location:
                return response
            target = urljoin(str(response.url), location)
            if not is_school_eams_url(target):
                await response.aclose()
                raise RuntimeError("Refused an HTTP redirect outside the HNFNU EAMS domain.")
            if response.status_code == 303 or (response.status_code in {301, 302} and current_method == "POST"):
                current_method = "GET"
                for key in ("data", "json", "content", "files"):
                    current_kwargs.pop(key, None)
            await response.aclose()
            current_url = target
            await self._scheduler.acquire(priority=0 if urgent else priority, urgent=urgent)
        raise RuntimeError("The EAMS request exceeded the redirect limit.")

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("The EAMS HTTP client has not started.")
        return self._client


def _cookie_domain_matches(cookie_domain: str, target_host: str) -> bool:
    domain = cookie_domain.strip().lstrip(".").lower()
    host = target_host.strip().lstrip(".").lower()
    if not domain or not host:
        return False
    return domain == host or domain.endswith(f".{host}")


def _parse_cookie_header(value: str) -> list[tuple[str, str]]:
    """Parse a raw Cookie header robustly, tolerating a leading 'Cookie:' prefix and keeping first-seen duplicates."""
    raw = value.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    reserved = {"path", "domain", "expires", "max-age", "secure", "httponly", "samesite", "version", "comment"}
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for chunk in raw.split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        name, cookie_val = part.split("=", 1)
        name = name.strip()
        cookie_val = cookie_val.strip()
        if not name or name.lower() in reserved or any(ch.isspace() or ch in ":/" for ch in name):
            continue
        if name in seen:
            continue
        seen.add(name)
        pairs.append((name, cookie_val))
    return pairs


def _format_probe_error(error: Exception | None) -> str:
    if error is None:
        return "连接超时"
    detail = str(error).strip()
    if not detail and error.__cause__ is not None:
        detail = str(error.__cause__).strip()
    if detail:
        return detail
    if isinstance(error, httpx.ConnectTimeout):
        return "连接超时 (ConnectTimeout)"
    if isinstance(error, httpx.ReadTimeout):
        return "响应超时 (ReadTimeout)"
    if isinstance(error, httpx.TimeoutException):
        return f"请求超时 ({type(error).__name__})"
    return type(error).__name__


def _retry_after_seconds(value: str) -> float | None:
    text = value.strip()
    if not text:
        return None
    try:
        return min(300.0, max(0.0, float(text)))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return min(300.0, max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds()))


def _response_text(response: httpx.Response) -> str:
    soup = BeautifulSoup(response.content, "html.parser")
    return " ".join(soup.get_text(" ", strip=True).split())


def _looks_like_login(url: str, text: str) -> bool:
    parsed = urlparse(url)
    if re.search(r"/login[^/]*\.action$", parsed.path, re.IGNORECASE):
        return True
    return all(marker in text for marker in LOGIN_TEXTS)


def _edge_executable() -> str:
    for binary in ("msedge", "microsoft-edge", "microsoft-edge-stable", "google-chrome", "chromium"):
        discovered = shutil.which(binary)
        if discovered:
            return discovered
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("Microsoft Edge was not found. Open EAMS manually or install Edge.")
