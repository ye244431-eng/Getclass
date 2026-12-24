# -*- mode: python ; coding: utf-8 -*-
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

project_root = Path(SPECPATH).resolve().parent
is_windows = sys.platform == "win32"

datas = [
    (str(project_root / "hnfnu_monitor" / "static"), "hnfnu_monitor/static"),
    (str(project_root / "courses.example.json"), "."),
]
datas += collect_data_files("certifi")
if is_windows:
    datas += collect_data_files("winotify")

hiddenimports = [
    "browser_cookie3",
    "bs4",
    "aiohttp",
    "httpx",
    "certifi",
]
if is_windows:
    hiddenimports.append("winotify")
hiddenimports += collect_submodules("hnfnu_monitor")

icon_path = str(project_root / "packaging" / "app.ico") if is_windows else None

a = Analysis(
    [str(project_root / "main.py")],
    pathex=[str(project_root)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "matplotlib",
        "numpy",
        "scipy",
        "pandas",
        "torch",
        "tensorflow",
        "PIL",
        "pytest",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="hnfnu-monitor",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=icon_path,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="hnfnu-monitor",
)
