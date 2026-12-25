from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import os
import platform
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable


def _cpu_model_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                text = " ".join(str(value).split())
                if text:
                    return text
        except OSError:
            pass
    elif os.path.exists("/proc/cpuinfo"):
        try:
            with open("/proc/cpuinfo", encoding="utf-8", errors="ignore") as stream:
                for line in stream:
                    if line.lower().startswith("model name"):
                        _, _, value = line.partition(":")
                        text = " ".join(value.split())
                        if text:
                            return text
        except OSError:
            pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def _arch_label() -> str:
    machine = (platform.machine() or "").lower()
    if machine in {"amd64", "x86_64"}:
        return "amd64"
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    return machine or "unknown"


if sys.platform == "win32":

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.GetSystemTimes.argtypes = [
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetSystemTimes.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    _kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL

    _get_process_memory_info = None
    try:
        _psapi = ctypes.WinDLL("psapi", use_last_error=True)
        _psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        _get_process_memory_info = _psapi.GetProcessMemoryInfo
    except Exception:
        try:
            _kernel32.K32GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            _kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
            _get_process_memory_info = _kernel32.K32GetProcessMemoryInfo
        except Exception:
            _get_process_memory_info = None

    def _filetime_to_int(ft: _FILETIME) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

    def _win_system_cpu_times() -> tuple[int, int] | None:
        idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
        if not _kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None
        idle_ticks = _filetime_to_int(idle)
        total_ticks = _filetime_to_int(kernel) + _filetime_to_int(user)
        return idle_ticks, total_ticks

    def _win_process_cpu_ticks() -> int | None:
        created, exited, kernel, user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        handle = _kernel32.GetCurrentProcess()
        if not _kernel32.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None
        return _filetime_to_int(kernel) + _filetime_to_int(user)

    def _win_memory_info() -> tuple[int, int, int, float]:
        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0, 0, 0, 0.0
        total = int(status.ullTotalPhys)
        avail = int(status.ullAvailPhys)
        used = max(0, total - avail)
        pct = (used / total * 100.0) if total > 0 else float(status.dwMemoryLoad)
        return total, used, avail, pct

    def _win_process_rss_bytes() -> int:
        if _get_process_memory_info is None:
            return 0
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        handle = _kernel32.GetCurrentProcess()
        if _get_process_memory_info(handle, ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return 0
else:
    def _linux_system_cpu_times() -> tuple[int, int] | None:
        try:
            with open("/proc/stat", encoding="utf-8") as stream:
                first = stream.readline().strip().split()
            if not first or first[0] != "cpu":
                return None
            values = [int(item) for item in first[1:]]
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            return idle, sum(values)
        except (OSError, ValueError, IndexError):
            return None

    def _linux_memory_info() -> tuple[int, int, int, float]:
        info: dict[str, int] = {}
        try:
            with open("/proc/meminfo", encoding="utf-8") as stream:
                for line in stream:
                    key, _, rest = line.partition(":")
                    parts = rest.split()
                    if parts and parts[0].isdigit():
                        info[key] = int(parts[0]) * 1024
        except OSError:
            return 0, 0, 0, 0.0
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        used = max(0, total - avail)
        pct = (used / total * 100.0) if total > 0 else 0.0
        return total, used, avail, pct

    def _linux_process_rss_bytes() -> int:
        try:
            with open("/proc/self/statm", encoding="utf-8") as stream:
                parts = stream.read().split()
            if len(parts) >= 2:
                return int(parts[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, AttributeError):
            pass
        return 0

    def _darwin_memory_info() -> tuple[int, int, int, float]:
        try:
            total_out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2).strip()
            total = int(total_out)
            vm_out = subprocess.check_output(["vm_stat"], text=True, timeout=2)
            page_match = re.search(r"page size of (\d+) bytes", vm_out)
            page_size = int(page_match.group(1)) if page_match else 4096
            counts: dict[str, int] = {}
            for line in vm_out.splitlines():
                m = re.match(r"^Pages\s+([^:]+):\s+(\d+)", line.strip())
                if m:
                    counts[m.group(1).strip().lower()] = int(m.group(2))
            free_pages = counts.get("free", 0) + counts.get("speculative", 0) + counts.get("inactive", 0)
            avail = min(total, free_pages * page_size)
            used = max(0, total - avail)
            pct = (used / total * 100.0) if total > 0 else 0.0
            return total, used, avail, pct
        except Exception:
            return 0, 0, 0, 0.0

    def _posix_process_rss_bytes() -> int:
        try:
            import resource

            rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            return rss if sys.platform == "darwin" else rss * 1024
        except Exception:
            return 0


class SystemMetricsCollector:
    """Zero-dependency host + process + EAMS traffic sampler for the Overview workbench."""

    SAMPLE_INTERVAL_SECONDS = 2.0
    MAX_HISTORY_POINTS = 1800  # 1 hour at 2s cadence

    def __init__(self, http_stats_provider: Callable[[], dict[str, Any]]) -> None:
        self._http_stats_provider = http_stats_provider
        self._started_at = datetime.now(timezone.utc)
        self._started_mono = time.monotonic()
        self._cpu_count = max(1, os.cpu_count() or 1)
        self._host_info = {
            "os": platform.system() or sys.platform,
            "arch": _arch_label(),
            "cpu_cores": self._cpu_count,
            "cpu_model": _cpu_model_name(),
        }
        self._points: deque[dict[str, float]] = deque(maxlen=self.MAX_HISTORY_POINTS)
        self._prev_sys_times: tuple[int, int] | None = None
        self._prev_proc_ticks: int | None = None
        self._prev_mono: float | None = None
        self._prev_proc_cpu_sec: float | None = None
        self._prev_req_total = 0
        self._prev_bytes_up = 0
        self._prev_bytes_down = 0
        self._last_sample_mono = 0.0
        self._latest_snapshot: dict[str, Any] = {}
        self._lock = threading.Lock()
        self.sample(force=True)

    @property
    def started_at_iso(self) -> str:
        return self._started_at.isoformat()

    def _read_cpu_and_memory(self) -> tuple[float, float, int, int, int, float, int]:
        now_mono = time.monotonic()
        sys_cpu_pct = 0.0
        proc_cpu_pct = 0.0
        mem_total = 0
        mem_used = 0
        mem_avail = 0
        mem_pct = 0.0
        proc_rss = 0

        if sys.platform == "win32":
            sys_times = _win_system_cpu_times()
            proc_ticks = _win_process_cpu_ticks()
            if sys_times is not None and self._prev_sys_times is not None:
                idle_delta = sys_times[0] - self._prev_sys_times[0]
                total_delta = sys_times[1] - self._prev_sys_times[1]
                if total_delta > 0:
                    sys_cpu_pct = max(0.0, min(100.0, (1.0 - idle_delta / total_delta) * 100.0))
                    if proc_ticks is not None and self._prev_proc_ticks is not None:
                        proc_delta = max(0, proc_ticks - self._prev_proc_ticks)
                        proc_cpu_pct = max(0.0, min(100.0, (proc_delta / total_delta) * 100.0))
            if sys_times is not None:
                self._prev_sys_times = sys_times
            if proc_ticks is not None:
                self._prev_proc_ticks = proc_ticks
            mem_total, mem_used, mem_avail, mem_pct = _win_memory_info()
            proc_rss = _win_process_rss_bytes()
        else:
            proc_sec = time.process_time()
            if self._prev_mono is not None and self._prev_proc_cpu_sec is not None:
                wall_delta = max(0.001, now_mono - self._prev_mono)
                proc_cpu_pct = max(
                    0.0,
                    min(100.0, ((proc_sec - self._prev_proc_cpu_sec) / (wall_delta * self._cpu_count)) * 100.0),
                )
            self._prev_proc_cpu_sec = proc_sec
            if sys.platform.startswith("linux"):
                sys_times = _linux_system_cpu_times()
                if sys_times is not None and self._prev_sys_times is not None:
                    idle_delta = sys_times[0] - self._prev_sys_times[0]
                    total_delta = sys_times[1] - self._prev_sys_times[1]
                    if total_delta > 0:
                        sys_cpu_pct = max(0.0, min(100.0, (1.0 - idle_delta / total_delta) * 100.0))
                if sys_times is not None:
                    self._prev_sys_times = sys_times
                mem_total, mem_used, mem_avail, mem_pct = _linux_memory_info()
                proc_rss = _linux_process_rss_bytes() or _posix_process_rss_bytes()
            elif sys.platform == "darwin":
                try:
                    load1 = os.getloadavg()[0]
                    sys_cpu_pct = max(0.0, min(100.0, (load1 / self._cpu_count) * 100.0))
                except OSError:
                    sys_cpu_pct = proc_cpu_pct
                mem_total, mem_used, mem_avail, mem_pct = _darwin_memory_info()
                proc_rss = _posix_process_rss_bytes()

        self._prev_mono = now_mono
        return sys_cpu_pct, proc_cpu_pct, mem_total, mem_used, mem_avail, mem_pct, proc_rss

    def sample(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            elapsed = now_mono - self._last_sample_mono
            if not force and self._latest_snapshot and elapsed < 1.5:
                return self._latest_snapshot

            sys_cpu_pct, proc_cpu_pct, mem_total, mem_used, mem_avail, mem_pct, proc_rss = self._read_cpu_and_memory()
            http_stats = self._http_stats_provider() or {}
            req_total = int(http_stats.get("total_requests", 0) or 0)
            bytes_up = int(http_stats.get("bytes_sent", 0) or 0)
            bytes_down = int(http_stats.get("bytes_received", 0) or 0)

            dt = max(1.0, elapsed) if self._last_sample_mono > 0 else self.SAMPLE_INTERVAL_SECONDS
            req_rate = max(0.0, (req_total - self._prev_req_total) / dt) if self._last_sample_mono > 0 else 0.0
            up_rate = max(0.0, (bytes_up - self._prev_bytes_up) / dt) if self._last_sample_mono > 0 else 0.0
            down_rate = max(0.0, (bytes_down - self._prev_bytes_down) / dt) if self._last_sample_mono > 0 else 0.0

            self._prev_req_total = req_total
            self._prev_bytes_up = bytes_up
            self._prev_bytes_down = bytes_down
            self._last_sample_mono = now_mono

            now_epoch = time.time()
            point = {
                "ts": round(now_epoch, 2),
                "sys_cpu": round(sys_cpu_pct, 2),
                "proc_cpu": round(proc_cpu_pct, 2),
                "sys_mem_pct": round(mem_pct, 2),
                "proc_mem_pct": round((proc_rss / mem_total * 100.0) if mem_total > 0 else 0.0, 2),
                "proc_mem_bytes": float(proc_rss),
                "req_rate": round(req_rate, 3),
                "bytes_rate": round(up_rate + down_rate, 2),
                "bytes_up_rate": round(up_rate, 2),
                "bytes_down_rate": round(down_rate, 2),
            }
            self._points.append(point)

            self._latest_snapshot = {
                "host": self._host_info,
                "started_at": self._started_at.isoformat(),
                "uptime_seconds": round(max(0.0, now_mono - self._started_mono), 1),
                "sample_interval_seconds": self.SAMPLE_INTERVAL_SECONDS,
                "cpu": {
                    "system_percent": round(sys_cpu_pct, 1),
                    "process_percent": round(proc_cpu_pct, 1),
                },
                "memory": {
                    "system_percent": round(mem_pct, 1),
                    "total_bytes": mem_total,
                    "used_bytes": mem_used,
                    "available_bytes": mem_avail,
                    "process_rss_bytes": proc_rss,
                },
                "eams": {
                    "total_requests": req_total,
                    "request_rate": round(req_rate, 2),
                    "bytes_sent": bytes_up,
                    "bytes_received": bytes_down,
                    "total_bytes": bytes_up + bytes_down,
                    "bytes_rate": round(up_rate + down_rate, 1),
                },
            }
            return self._latest_snapshot

    def payload(self, window_minutes: int = 15) -> dict[str, Any]:
        clamped = max(1, min(window_minutes, 60))
        snapshot = self.sample()
        with self._lock:
            cutoff = time.time() - clamped * 60
            series = [point for point in self._points if point["ts"] >= cutoff]
            if not series and self._points:
                series = [self._points[-1]]
        return {
            **snapshot,
            "window_minutes": clamped,
            "series": series,
        }
