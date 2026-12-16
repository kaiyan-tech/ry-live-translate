from __future__ import annotations

import asyncio
import json
import os
import socket
import ssl
import time
from typing import Any
from urllib.parse import urlparse

import websockets

from .config import EnvConfig, NetworkSettings


def resolve_ws_connect_kwargs(network: NetworkSettings) -> dict[str, Any]:
    """根据越南专线/普通宽带设置构造 websockets.connect 参数。"""
    kwargs: dict[str, Any] = {
        "max_size": 16 * 1024 * 1024,
        "open_timeout": float(network.connect_timeout_s or 20),
        "ping_interval": 20,
        "ping_timeout": 20,
    }
    if network.prefer_ipv4:
        kwargs["family"] = socket.AF_INET

    if network.proxy_mode == "direct":
        kwargs["proxy"] = None
    elif network.proxy_mode == "manual" and network.proxy_url.strip():
        kwargs["proxy"] = network.proxy_url.strip()
    else:
        kwargs["proxy"] = True

    return kwargs


async def _probe_tcp_tls(host: str, port: int = 443, prefer_ipv4: bool = True, timeout_s: float = 5.0) -> dict[str, Any]:
    start = time.monotonic()
    family = socket.AF_INET if prefer_ipv4 else 0
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM),
            timeout=timeout_s,
        )
        ip = infos[0][4][0] if infos else ""
        ssl_ctx = ssl.create_default_context()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl_ctx, family=family),
            timeout=timeout_s,
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        ms = int((time.monotonic() - start) * 1000)
        return {"ok": True, "host": host, "ip": ip, "latency_ms": ms, "error": None}
    except Exception as exc:
        return {"ok": False, "host": host, "ip": "", "latency_ms": None, "error": str(exc)}


async def _probe_ws_handshake(
    ws_url: str,
    api_key: str,
    network: NetworkSettings,
) -> dict[str, Any]:
    if not api_key:
        return {"ok": False, "latency_ms": None, "error": "尚未填写服务密钥 (API-Key)"}

    start = time.monotonic()
    kwargs = resolve_ws_connect_kwargs(network)
    kwargs["open_timeout"] = min(10.0, float(network.connect_timeout_s or 15))
    try:
        async with websockets.connect(
            ws_url,
            additional_headers={"Authorization": f"Bearer {api_key}"},
            **kwargs,
        ) as ws:
            raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
            evt = json.loads(raw)
            ms = int((time.monotonic() - start) * 1000)
            if evt.get("type") == "error":
                return {"ok": False, "latency_ms": ms, "error": json.dumps(evt.get("error") or evt, ensure_ascii=False)}
            return {"ok": True, "latency_ms": ms, "error": None}
    except Exception as exc:
        return {"ok": False, "latency_ms": None, "error": str(exc)}


async def run_network_diagnostics(env: EnvConfig, network: NetworkSettings) -> dict[str, Any]:
    """
    一键网络诊断（适配国内宽带、双平台推流电脑与越南专线电脑）：
    并发检测国内北京节点、东南亚新加坡节点以及当前配置的真实同传握手连通性。
    """
    beijing_host = (
        f"{env.workspace_id}.cn-beijing.maas.aliyuncs.com"
        if env.workspace_id
        else "dashscope.aliyuncs.com"
    )
    sg_host = "dashscope-intl.aliyuncs.com"

    active_url = env.resolve_ws_url(network)
    active_key = env.resolve_api_key(network)

    bj_res, sg_res, ws_res = await asyncio.gather(
        _probe_tcp_tls(beijing_host, 443, prefer_ipv4=network.prefer_ipv4),
        _probe_tcp_tls(sg_host, 443, prefer_ipv4=network.prefer_ipv4),
        _probe_ws_handshake(active_url, active_key, network),
    )

    sys_proxies = {
        k: os.environ.get(k, "")
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
        if os.environ.get(k)
    }

    # 生成面向现场运营/网管的直白中文建议
    if ws_res["ok"]:
        advice = f"当前同传线路连接正常（握手延迟 {ws_res['latency_ms']} ms），可以直接开播。"
        if network.region == "cn-beijing" and sg_res["ok"] and bj_res["ok"]:
            if (bj_res["latency_ms"] or 999) > 350 and (sg_res["latency_ms"] or 999) < 150:
                advice += f" 提示：检测到新加坡节点更近（{sg_res['latency_ms']} ms），如在越南专线上感觉得稍慢，可切换为新加坡节点。"
    else:
        if not active_key:
            advice = "尚未填写 API-Key，请先在页面顶部粘贴授权密钥后再测试。"
        elif network.region == "cn-beijing" and not bj_res["ok"] and sg_res["ok"]:
            advice = (
                f"当前网络无法直连国内北京节点，但新加坡节点通畅（{sg_res['latency_ms']} ms）。"
                "建议：切换接入线路为「东南亚（新加坡）」并填入新加坡节点密钥，或在代理模式里尝试切换「跟随系统代理」。"
            )
        elif network.proxy_mode == "direct" and sys_proxies:
            advice = "直连失败，检测到系统存在代理配置，建议将代理模式切换为「跟随系统代理」后重测。"
        elif network.proxy_mode != "direct" and (bj_res["ok"] or sg_res["ok"]):
            advice = "当前代理模式下握手失败，但直连端口可达，建议将代理模式切换为「直连（忽略系统代理）」后重测。"
        else:
            advice = f"同传握手失败（{ws_res['error']}）。请检查网络、密钥权限，或联系网管放行 {urlparse(active_url).hostname}:443。"

    return {
        "ok": ws_res["ok"],
        "active_region": network.region,
        "proxy_mode": network.proxy_mode,
        "prefer_ipv4": network.prefer_ipv4,
        "system_proxy_detected": bool(sys_proxies),
        "beijing_probe": bj_res,
        "singapore_probe": sg_res,
        "handshake": ws_res,
        "advice": advice,
    }
