from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from .archive_manager import open_folder_in_os, remux_to_mp4
from .audio_io import list_audio_devices
from .config import (
    BUNDLE_DIR,
    DATA_DIR,
    AppSettings,
    find_ffmpeg,
    load_env_config,
    load_glossary,
    resolve_archive_root,
    save_api_credentials,
    save_glossary,
)
from .network_diag import run_network_diagnostics
from .obs_controller import ObsWebSocketClient
from .session_manager import LiveSessionManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

WEB_DIR = BUNDLE_DIR / "web"

app = FastAPI(title="瑞鹰多平台直播实时同传与本地归档系统", version="1.1.0")
manager = LiveSessionManager()


class StartSessionRequest(BaseModel):
    title: str = "瑞鹰多平台直播同传"
    mode: str = "live"  # live | rehearsal | file_sim
    sim_file_path: str | None = None
    sim_max_seconds: float | None = None
    play_audio_to_device: bool = True


class GlossaryUpdateRequest(BaseModel):
    phrases: dict[str, str]
    description: str | None = None
    language: str = "vi"


class OpenFolderRequest(BaseModel):
    path: str | None = None


class CredentialsUpdateRequest(BaseModel):
    api_key: str = ""
    intl_api_key: str | None = None
    workspace_id: str | None = None


class ManualRemuxRequest(BaseModel):
    src_path: str
    dst_path: str | None = None


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/subtitle", response_class=HTMLResponse)
async def serve_subtitle() -> FileResponse:
    return FileResponse(WEB_DIR / "subtitle.html")


@app.get("/api/health")
async def health() -> dict[str, Any]:
    env = load_env_config()
    return {
        "ok": True,
        "version": "1.1.0",
        "state": manager.state,
        "api_configured": bool(env.resolve_api_key(manager.settings.network)),
        "model": env.model,
        "ffmpeg_available": find_ffmpeg() is not None,
        "data_dir": str(DATA_DIR),
    }


@app.get("/api/credentials")
async def get_credentials() -> dict[str, Any]:
    env = load_env_config()
    return {
        "configured": bool(env.resolve_api_key(manager.settings.network)),
        "beijing_configured": bool(env.api_key),
        "api_key_masked": env.api_key_masked,
        "intl_configured": bool(env.intl_api_key),
        "intl_api_key_masked": env.intl_api_key_masked,
        "workspace_id": env.workspace_id,
    }


@app.put("/api/credentials")
async def put_credentials(req: CredentialsUpdateRequest) -> dict[str, Any]:
    env = save_api_credentials(
        api_key=req.api_key,
        workspace_id=req.workspace_id,
        intl_api_key=req.intl_api_key,
    )
    return {
        "configured": bool(env.resolve_api_key(manager.settings.network)),
        "beijing_configured": bool(env.api_key),
        "api_key_masked": env.api_key_masked,
        "intl_configured": bool(env.intl_api_key),
        "intl_api_key_masked": env.intl_api_key_masked,
        "workspace_id": env.workspace_id,
    }


@app.post("/api/network/diagnose")
async def network_diagnose() -> dict[str, Any]:
    env = load_env_config()
    return await run_network_diagnostics(env, manager.settings.network)


@app.get("/api/status")
async def get_status() -> dict[str, Any]:
    return manager.get_status_snapshot()


@app.get("/api/devices")
async def get_devices() -> dict[str, Any]:
    return list_audio_devices()


@app.get("/api/settings")
async def get_settings() -> dict[str, Any]:
    return manager.settings.model_dump()


@app.put("/api/settings")
async def put_settings(payload: AppSettings) -> dict[str, Any]:
    updated = await manager.update_settings(payload)
    return updated.model_dump()


@app.get("/api/glossary")
async def get_glossary(lang: str = Query(default="vi")) -> dict[str, Any]:
    return load_glossary(lang)


@app.put("/api/glossary")
async def put_glossary(payload: GlossaryUpdateRequest, lang: str | None = Query(default=None)) -> dict[str, Any]:
    target_lang = (lang or payload.language or "vi").strip().lower()
    try:
        return save_glossary(payload.phrases, payload.description, lang=target_lang)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/session/start")
async def start_session(req: StartSessionRequest) -> dict[str, Any]:
    try:
        return await manager.start_session(
            title=req.title,
            mode=req.mode,
            sim_file_path=req.sim_file_path,
            sim_max_seconds=req.sim_max_seconds,
            play_audio_to_device=req.play_audio_to_device,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/session/stop")
async def stop_session() -> dict[str, Any]:
    return await manager.stop_session()


@app.post("/api/obs/test")
async def test_obs() -> dict[str, Any]:
    obs_cfg = manager.settings.obs
    client = ObsWebSocketClient(host=obs_cfg.host, port=obs_cfg.port, password=obs_cfg.password)
    return await client.probe()


@app.get("/api/archives")
async def get_archives() -> dict[str, Any]:
    root = resolve_archive_root(manager.settings)
    return {"root_dir": str(root), "sessions": manager.get_archives()}


@app.post("/api/archives/open-folder")
async def open_archive_folder(req: OpenFolderRequest) -> dict[str, Any]:
    target = Path(req.path).expanduser() if req.path else resolve_archive_root(manager.settings)
    try:
        open_folder_in_os(target)
        return {"ok": True, "path": str(target)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/archives/remux")
async def manual_remux(req: ManualRemuxRequest) -> dict[str, Any]:
    src = Path(req.src_path).expanduser()
    dst = Path(req.dst_path).expanduser() if req.dst_path else src.with_suffix(".mp4")
    try:
        out = remux_to_mp4(src, dst)
        return {"ok": True, "output_path": str(out), "size_bytes": out.stat().st_size}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.websocket("/ws/subtitle")
async def ws_subtitle(websocket: WebSocket, channel: str | None = Query(default=None)) -> None:
    ch_key = await manager.register_subtitle_ws(websocket, channel_id=channel)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.unregister_subtitle_ws(websocket, ch_key)
    except Exception:
        manager.unregister_subtitle_ws(websocket, ch_key)


@app.websocket("/ws/dashboard")
async def ws_dashboard(websocket: WebSocket) -> None:
    await manager.register_dashboard_ws(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.unregister_dashboard_ws(websocket)
    except Exception:
        manager.unregister_dashboard_ws(websocket)


def main() -> None:
    env = load_env_config()
    uvicorn.run(
        "src.server:app",
        host=env.app_host,
        port=env.app_port,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
