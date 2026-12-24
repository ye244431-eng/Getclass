from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import sys

from hnfnu_monitor.config import MonitorConfig, config_to_dict, load_config
from hnfnu_monitor.http_client import CoursePageNotReadyError, EamsHttpSession
from hnfnu_monitor.monitor import CourseMonitor
from hnfnu_monitor.storage import StatusStore

IS_FROZEN = getattr(sys, "frozen", False)
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def _default_data_root() -> Path:
    if not IS_FROZEN:
        return Path(__file__).resolve().parent
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "hnfnu-monitor"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "hnfnu-monitor"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base_dir = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
    return base_dir / "hnfnu-monitor"


ROOT = _default_data_root()
DEFAULT_CONFIG = ROOT / "courses.json"
EXAMPLE_CONFIG = BUNDLE_ROOT / "courses.example.json"


def _ensure_default_config(config_path: Path) -> None:
    if config_path.exists():
        return
    config_path.parent.mkdir(parents=True, exist_ok=True)
    default_payload = config_to_dict(MonitorConfig(poll_interval_seconds=1, courses=()))
    config_path.write_text(json.dumps(default_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _pick_available_port(host: str, preferred: int) -> int:
    for candidate in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sys.platform != "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    return preferred


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HNFNU EAMS 直接 HTTP 课程监控工具（含本地网页界面）")
    parser.add_argument(
        "command",
        nargs="?",
        default="web" if IS_FROZEN else None,
        choices=("init", "run", "check", "web"),
        help="init creates a config; run polls; check performs one poll; web starts the local Web UI",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="课程配置 JSON 文件路径")
    parser.add_argument("--profile-dir", type=Path, default=ROOT / ".hnfnu-edge-profile", help="仅用于登录 Cookie 的 Edge 专用配置目录")
    parser.add_argument("--database", type=Path, default=ROOT / "course_status.sqlite3", help="SQLite 历史记录数据库")
    parser.add_argument("--host", default="127.0.0.1", help="网页界面监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=None, help="网页界面端口（默认 8765）")
    parser.add_argument("--allow-remote-web", action="store_true", help="明确允许 Web UI 监听非本机地址；将要求访问令牌")
    parser.add_argument("--web-token", default="", help="非本机 Web UI 的访问令牌；省略时启动时生成")
    parser.add_argument("--open-browser", action="store_true", help="启动 Web UI 后自动打开默认浏览器")
    parser.add_argument("--no-browser", action="store_true", help="禁用启动 Web UI 后自动打开浏览器")
    args = parser.parse_args()
    if not args.command:
        parser.error("the following arguments are required: command")
    return args


async def monitor(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    session = EamsHttpSession(config, args.profile_dir)
    store = StatusStore(args.database)
    course_monitor: CourseMonitor | None = None
    try:
        await session.start()
        cookie_header = os.environ.get("HNFNU_EAMS_COOKIE", "").strip()
        if cookie_header:
            await session.set_cookie_header(cookie_header, source="environment")
            try:
                await session.capture_course_page()
                cookie_ready = True
            except CoursePageNotReadyError as error:
                print(f"环境变量 Cookie 尚未就绪：{error}")
                cookie_ready = False
        else:
            cookie_ready = False
        if not cookie_ready:
            await session.open_login_browser()
            print("Edge 已打开，请完成正常 EAMS 登录；轮询和选课将使用直接 HTTP 请求。")
            while True:
                await asyncio.to_thread(input, "登录完成后按回车同步 HTTP 会话：")
                try:
                    if cookie_header:
                        await session.set_cookie_header(cookie_header, source="environment")
                    else:
                        await session.sync_edge_cookies()
                    await session.capture_course_page()
                    break
                except CoursePageNotReadyError as error:
                    print(f"页面尚未准备好：{error}")
        course_monitor = CourseMonitor(config, session, store, interactive=True)
        await course_monitor.run(once=args.command == "check")
    finally:
        if course_monitor is not None:
            await course_monitor.close()
        store.close()
        await session.close()
    return 0


def _pause_on_frozen_error() -> None:
    if IS_FROZEN and sys.stdin and sys.stdin.isatty():
        try:
            input("\n按回车键退出...")
        except EOFError:
            pass


def main() -> int:
    args = parse_args()
    if args.command == "init":
        if args.config.exists():
            print(f"配置文件已存在：{args.config}", file=sys.stderr)
            return 2
        args.config.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(EXAMPLE_CONFIG, args.config)
        print(f"已创建 {args.config}，运行前请替换示例课程序号。")
        return 0
    if args.command == "web":
        from hnfnu_monitor.web import run_web_app

        if IS_FROZEN:
            args.config.parent.mkdir(parents=True, exist_ok=True)
            args.profile_dir.mkdir(parents=True, exist_ok=True)
            args.database.parent.mkdir(parents=True, exist_ok=True)
            if args.config == DEFAULT_CONFIG:
                _ensure_default_config(args.config)
            print(f"数据目录: {args.config.parent}")

        port = args.port if args.port is not None else (
            _pick_available_port(args.host, 8765) if IS_FROZEN else 8765
        )
        should_open = (IS_FROZEN and not args.no_browser) or args.open_browser

        try:
            return run_web_app(
                args.config,
                args.profile_dir,
                args.database,
                args.host,
                port,
                allow_remote=args.allow_remote_web,
                access_token=args.web_token,
                open_browser=should_open,
            )
        except (RuntimeError, ValueError, OSError) as error:
            print(f"错误：{error}", file=sys.stderr)
            _pause_on_frozen_error()
            return 1
        except KeyboardInterrupt:
            print("\nStopped.")
            return 0
    try:
        return asyncio.run(monitor(args))
    except (RuntimeError, ValueError) as error:
        print(f"错误：{error}", file=sys.stderr)
        _pause_on_frozen_error()
        return 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
