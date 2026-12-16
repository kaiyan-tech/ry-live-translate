from __future__ import annotations

import logging
import multiprocessing
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

# 防止越南专线/全局代理把本机 127.0.0.1 劫持导致桌面窗口白屏打不开
def _ensure_loopback_bypass() -> None:
    existing = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for item in ("127.0.0.1", "localhost", "::1"):
        if item not in parts:
            parts.append(item)
    merged = ",".join(parts)
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged


_ensure_loopback_bypass()

from src.config import DATA_DIR, LOGS_DIR, load_env_config
from src.server import app

APP_TITLE = "瑞鹰多平台直播实时同传"


def _setup_logging() -> Path:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOGS_DIR / "app.log"
    handlers: list[logging.Handler] = [
        RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
    ]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    return log_file


def _is_our_app_running(host: str, port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/health", timeout=0.6) as resp:
            return resp.status == 200 and b'"ok":true' in resp.read().replace(b" ", b"")
    except Exception:
        return False


def _pick_port(host: str, preferred: int) -> tuple[int, bool]:
    """
    返回 (port, already_running)。
    - 若 preferred 端口上已是本程序在运行，直接复用（避免破坏 OBS 已填好的字幕端口）；
    - 否则顺延查找第一个空闲端口，避免端口冲突闪退。
    """
    if _is_our_app_running(host, preferred):
        return preferred, True

    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port, False
            except OSError:
                continue
    raise RuntimeError(f"端口 {preferred}~{preferred + 19} 均被占用，请关闭占用端口的程序后重试。")


def _wait_server_ready(host: str, port: int, timeout_s: float = 15.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _is_our_app_running(host, port):
            return True
        time.sleep(0.15)
    return False


class _DesktopApi:
    """暴露给前端的桌面窗口原生桥接（字幕预览小窗、最小化、彻底退出）。"""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.main_window: object | None = None
        self.allow_close: bool = False

    def open_subtitle_preview(self, channel_id: str = "") -> bool:
        suffix = f"?channel={channel_id}&preview=1" if channel_id else "?preview=1"
        title = f"字幕效果预览 ({channel_id})" if channel_id else "字幕效果预览（9:16 竖屏）"
        try:
            import webview

            webview.create_window(
                title,
                url=f"{self.base_url}/subtitle{suffix}",
                width=430,
                height=760,
                resizable=True,
            )
            return True
        except Exception:
            webbrowser.open(f"{self.base_url}/subtitle{suffix}")
            return False

    def quit_app(self) -> bool:
        """由页面「退出软件」按钮触发，允许窗口关闭并安全停服。"""
        self.allow_close = True
        if self.main_window is not None:
            try:
                self.main_window.destroy()  # type: ignore[attr-defined]
            except Exception:
                pass
        return True


def main() -> None:
    multiprocessing.freeze_support()
    log_file = _setup_logging()
    logger = logging.getLogger("ry.launcher")

    env = load_env_config()
    host = env.app_host or "127.0.0.1"
    port, already_running = _pick_port(host, env.app_port)
    base_url = f"http://{host}:{port}"

    server: uvicorn.Server | None = None
    srv_thread: threading.Thread | None = None

    if not already_running:
        logger.info(
            "启动瑞鹰直播越南语同传后台服务: %s (数据目录: %s, 日志: %s)",
            base_url,
            DATA_DIR,
            log_file,
        )
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_config=None,
            access_log=False,
        )
        server = uvicorn.Server(config)
        # 在子线程运行 Uvicorn 时必须禁用信号处理器，主线程交由原生桌面窗口事件循环
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def _serve() -> None:
            try:
                server.run()
            except Exception as exc:
                logger.exception("后台服务运行异常: %s", exc)

        srv_thread = threading.Thread(target=_serve, name="uvicorn-server", daemon=True)
        srv_thread.start()

        if not _wait_server_ready(host, port, timeout_s=15.0):
            logger.error("本地服务启动超时，退出。")
            return
    else:
        logger.info("复用已在运行的本地服务: %s", base_url)

    # 无头自动化测试可通过环境变量 RY_HEADLESS=1 跳过 GUI 窗口
    if os.getenv("RY_HEADLESS") == "1":
        logger.info("无头模式运行中: %s", base_url)
        try:
            while srv_thread is not None and srv_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    else:
        try:
            import webview

            api_bridge = _DesktopApi(base_url)
            main_win = webview.create_window(
                APP_TITLE,
                url=base_url,
                width=1180,
                height=800,
                min_size=(960, 640),
                js_api=api_bridge,
            )
            api_bridge.main_window = main_win

            def _on_closing() -> bool:
                # 点击窗口关闭按钮时默认最小化到任务栏/程序坞，防止直播中途误关断播
                if not api_bridge.allow_close:
                    logger.info("拦截窗口关闭，自动最小化到后台继续运行。")
                    try:
                        main_win.minimize()
                    except Exception:
                        pass
                    return False
                return True

            main_win.events.closing += _on_closing
            logger.info("正在打开原生桌面窗口: %s", base_url)
            webview.start(debug=False)
            logger.info("桌面窗口已退出，正在安全停止后台服务...")
        except Exception as exc:
            logger.warning("无法打开原生桌面窗口，自动回退到系统浏览器: %s", exc)
            webbrowser.open(base_url)
            try:
                while srv_thread is not None and srv_thread.is_alive():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass

    if server is not None:
        server.should_exit = True
    if srv_thread is not None:
        srv_thread.join(timeout=5.0)
    logger.info("瑞鹰直播越南语同传已安全退出。")


if __name__ == "__main__":
    main()
