# -*- mode: python ; coding: utf-8 -*-

import os
from pathlib import Path

ROOT = Path(SPECPATH)
version_file = Path(workpath) / "ddtracker-version.txt"
version_file.write_text(os.environ.get("DDTRACKER_BUILD_TAG") or "v1.2.3", encoding="ascii")

a = Analysis(
    [str(ROOT / "bili_client.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[(str(version_file), ".")],
    hiddenimports=[
        "bili_live",
        "bili_live_ui",
        "bili_watchdog",
        "bili_login",
        "local_security",
        "danmaku_history_sync",
        "qrcode",
        "live_report_view",
        "bili_pb",
        "brotli",
        "websockets",
        "tkinter",
        "tkinter.ttk",
        "tkinter.messagebox",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="DD轨迹",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[str(ROOT / "assets" / "app-icon.ico")],
)

