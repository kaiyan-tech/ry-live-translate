# -*- mode: python ; coding: utf-8 -*-
from __future__ import annotations

import platform
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
IS_MAC = platform.system() == "Darwin"
IS_WIN = platform.system() == "Windows"
APP_NAME = "瑞鹰直播越南语同传"

datas = [
    (str(ROOT / "web"), "web"),
    (str(ROOT / "config" / "glossary.json"), "config"),
    (str(ROOT / "config" / "glossary_en.json"), "config"),
    (str(ROOT / "config" / "settings.json"), "config"),
]
binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "websockets.legacy",
    "websockets.asyncio",
    "sounddevice",
    "_sounddevice_data",
    "numpy",
    "webview",
    "python_socks",
    "python_socks.async_.asyncio",
]

if IS_MAC:
    hiddenimports += ["objc", "Cocoa", "WebKit", "Foundation", "AppKit", "webview.platforms.cocoa"]
elif IS_WIN:
    hiddenimports += ["webview.platforms.edgechromium", "webview.platforms.winforms", "clr", "pythonnet"]

# 收集 sounddevice、pywebview 及平台 WebView 后端所需动态库与数据文件
collect_pkgs = ["sounddevice", "_sounddevice_data", "webview"]
if IS_WIN:
    collect_pkgs += ["clr_loader", "pythonnet"]
for pkg in collect_pkgs:
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

hiddenimports += collect_submodules("uvicorn")
hiddenimports += collect_submodules("websockets")

# 若 packaging/bin 下已准备独立 ffmpeg，则自动打入包内 bin/ 目录
ffmpeg_name = "ffmpeg.exe" if IS_WIN else "ffmpeg"
bundled_ffmpeg = ROOT / "packaging" / "bin" / ffmpeg_name
if bundled_ffmpeg.exists():
    binaries.append((str(bundled_ffmpeg), "bin"))

a = Analysis(
    [str(ROOT / "src" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tkinter", "matplotlib", "PIL", "IPython"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # 隐藏黑框，日志自动写入 logs/app.log
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)

if IS_MAC:
    app = BUNDLE(
        coll,
        name=f"{APP_NAME}.app",
        icon=None,
        bundle_identifier="com.rhyln.live-translate",
        info_plist={
            "CFBundleName": APP_NAME,
            "CFBundleDisplayName": APP_NAME,
            "CFBundleShortVersionString": "1.1.0",
            "CFBundleVersion": "1.1.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "12.0",
            "NSMicrophoneUsageDescription": "瑞鹰直播越南语同传需要访问麦克风，用于采集主播中文声音并实时翻译为越南语。",
        },
    )
