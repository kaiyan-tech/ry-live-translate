from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import uuid
from typing import Any

import websockets

logger = logging.getLogger("ry.obs")


def compute_obs_v5_auth(password: str, salt: str, challenge: str) -> str:
    secret_hash = hashlib.sha256((password + salt).encode("utf-8")).digest()
    secret_b64 = base64.b64encode(secret_hash).decode("ascii")
    auth_hash = hashlib.sha256((secret_b64 + challenge).encode("utf-8")).digest()
    return base64.b64encode(auth_hash).decode("ascii")


class ObsWebSocketClient:
    """
    轻量零额外依赖的 OBS Studio WebSocket v5 客户端（兼容 OBS 28+ 内置 WebSocket）。
    每次按需短连接调用，避免长连接中断导致状态错乱。
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 4455, password: str = "") -> None:
        self.host = host
        self.port = port
        self.password = password

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}"

    async def call(
        self, request_type: str, request_data: dict[str, Any] | None = None, timeout: float = 5.0
    ) -> dict[str, Any]:
        async with websockets.connect(self.url, open_timeout=timeout, close_timeout=2) as ws:
            # 1. Hello (op=0)
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
            if hello.get("op") != 0:
                raise RuntimeError(f"OBS 握手异常: {hello}")

            d = hello.get("d") or {}
            identify_d: dict[str, Any] = {"rpcVersion": 1}
            auth_info = d.get("authentication")
            if auth_info:
                if not self.password:
                    raise RuntimeError("OBS 已开启 WebSocket 密码认证，请在设置中填写 OBS 密码。")
                identify_d["authentication"] = compute_obs_v5_auth(
                    self.password, auth_info["salt"], auth_info["challenge"]
                )

            # 2. Identify (op=1)
            await ws.send(json.dumps({"op": 1, "d": identify_d}))
            identified = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
            if identified.get("op") != 2:
                raise RuntimeError(f"OBS 认证失败: {identified}")

            # 3. Request (op=6)
            req_id = str(uuid.uuid4())
            req_payload: dict[str, Any] = {
                "op": 6,
                "d": {"requestType": request_type, "requestId": req_id},
            }
            if request_data:
                req_payload["d"]["requestData"] = request_data
            await ws.send(json.dumps(req_payload))

            # 4. 等待匹配的 RequestResponse (op=7)
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
                if msg.get("op") == 7 and (msg.get("d") or {}).get("requestId") == req_id:
                    resp = msg["d"]
                    status = resp.get("requestStatus") or {}
                    if not status.get("result"):
                        raise RuntimeError(
                            f"OBS 请求 {request_type} 失败: {status.get('comment') or status}"
                        )
                    return resp.get("responseData") or {}

    async def probe(self) -> dict[str, Any]:
        try:
            ver = await self.call("GetVersion")
            rec = await self.call("GetRecordStatus")
            rec_dir = await self.call("GetRecordDirectory")
            return {
                "connected": True,
                "obs_version": ver.get("obsVersion"),
                "obs_websocket_version": ver.get("obsWebSocketVersion"),
                "recording": bool(rec.get("outputActive", False)),
                "record_directory": rec_dir.get("recordDirectory", ""),
                "error": None,
            }
        except Exception as exc:
            return {
                "connected": False,
                "obs_version": None,
                "obs_websocket_version": None,
                "recording": False,
                "record_directory": "",
                "error": str(exc),
            }

    async def start_record(self, also_stream: bool = False) -> dict[str, Any]:
        rec = await self.call("GetRecordStatus")
        if not rec.get("outputActive"):
            await self.call("StartRecord")
        if also_stream:
            st = await self.call("GetStreamStatus")
            if not st.get("outputActive"):
                await self.call("StartStream")
        rec_dir = await self.call("GetRecordDirectory")
        return {"started": True, "record_directory": rec_dir.get("recordDirectory", "")}

    async def stop_record(self, also_stream: bool = False) -> dict[str, Any]:
        output_path = ""
        rec = await self.call("GetRecordStatus")
        if rec.get("outputActive"):
            res = await self.call("StopRecord")
            output_path = res.get("outputPath", "")
        if also_stream:
            st = await self.call("GetStreamStatus")
            if st.get("outputActive"):
                await self.call("StopStream")
        return {"stopped": True, "main_output_path": output_path}
