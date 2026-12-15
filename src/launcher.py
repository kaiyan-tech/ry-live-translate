from __future__ import annotations

import logging
import multiprocessing
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn

from src.config import DATA_DIR, LOGS_DIR, load_env_config
from src.server import app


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
    - 若 preferred 端口上已是本程序在运行，直接复用并打开页面；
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


def _open_browser_when_ready(host: str, port: int) -> None:
    url = f"http://{host}:{port}"
    deadline = time.time() + 15.0
    while time.time() < deadline:
        if _is_our_app_running(host, port):
            webbrowser.open(url)
            return
        time.sleep(0.2)
    webbrowser.open(url)


def main() -> None:
    multiprocessing.freeze_support()
    log_file = _setup_logging()
    logger = logging.getLogger("ry.launcher")

    env = load_env_config()
    host = env.app_host or "127.0.0.1"
    port, already_running = _pick_port(host, env.app_port)

    if already_running:
        logger.info("检测到服务已在 http://%s:%d 运行，直接打开控制台。", host, port)
        webbrowser.open(f"http://{host}:{port}")
        return

    logger.info("启动瑞鹰直播越南语同传服务: http://%s:%d (数据目录: %s, 日志: %s)", host, port, DATA_DIR, log_file)
    threading.Thread(target=_open_browser_when_ready, args=(host, port), daemon=True).start()

    # log_config=None 避免 Windows --noconsole 模式下 uvicorn 访问 sys.stdout.isatty() 异常
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_config=None,
        access_log=False,
    )


if __name__ == "__main__":
    main()
