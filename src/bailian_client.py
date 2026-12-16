from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import websockets

from .config import AppSettings, EnvConfig, NetworkSettings
from .network_diag import resolve_ws_connect_kwargs

logger = logging.getLogger("ry.bailian")

# 阿里云百炼 qwen3.8-livetranslate-flash-realtime 华北2(北京)官方原价 (元 / 百万 Token)
PRICE_AUDIO_IN_PER_M = 40.0
PRICE_AUDIO_OUT_PER_M = 160.0
PRICE_TEXT_OUT_PER_M = 100.0


@dataclass
class UsageStats:
    input_audio_tokens: int = 0
    input_text_tokens: int = 0
    output_audio_tokens: int = 0
    output_text_tokens: int = 0
    _prev_session_totals: dict[str, int] = field(
        default_factory=lambda: {"in_a": 0, "in_t": 0, "out_a": 0, "out_t": 0}
    )
    _current_session_totals: dict[str, int] = field(
        default_factory=lambda: {"in_a": 0, "in_t": 0, "out_a": 0, "out_t": 0}
    )

    def on_reconnect(self) -> None:
        """重连后把上一条 WebSocket 会话的累计值冻结，防止重置归零。"""
        for k in self._prev_session_totals:
            self._prev_session_totals[k] += self._current_session_totals[k]
            self._current_session_totals[k] = 0

    def update_from_response_usage(self, usage: dict[str, Any]) -> None:
        in_d = usage.get("input_tokens_details") or {}
        out_d = usage.get("output_tokens_details") or {}
        # 服务端 response.done 的 usage 在单会话内递增，取最大值避免乱序回退
        self._current_session_totals["in_a"] = max(
            self._current_session_totals["in_a"], int(in_d.get("audio_tokens", 0))
        )
        self._current_session_totals["in_t"] = max(
            self._current_session_totals["in_t"], int(in_d.get("text_tokens", 0))
        )
        self._current_session_totals["out_a"] = max(
            self._current_session_totals["out_a"], int(out_d.get("audio_tokens", 0))
        )
        self._current_session_totals["out_t"] = max(
            self._current_session_totals["out_t"], int(out_d.get("text_tokens", 0))
        )
        self.input_audio_tokens = self._prev_session_totals["in_a"] + self._current_session_totals["in_a"]
        self.input_text_tokens = self._prev_session_totals["in_t"] + self._current_session_totals["in_t"]
        self.output_audio_tokens = self._prev_session_totals["out_a"] + self._current_session_totals["out_a"]
        self.output_text_tokens = self._prev_session_totals["out_t"] + self._current_session_totals["out_t"]

    @property
    def estimated_cost_cny(self) -> float:
        cost = (
            self.input_audio_tokens * PRICE_AUDIO_IN_PER_M
            + self.output_audio_tokens * PRICE_AUDIO_OUT_PER_M
            + self.output_text_tokens * PRICE_TEXT_OUT_PER_M
        ) / 1_000_000.0
        return round(cost, 4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_audio_tokens": self.input_audio_tokens,
            "input_text_tokens": self.input_text_tokens,
            "output_audio_tokens": self.output_audio_tokens,
            "output_text_tokens": self.output_text_tokens,
            "estimated_cost_cny": self.estimated_cost_cny,
        }


def build_session_update_payload(
    settings: AppSettings,
    glossary_phrases: dict[str, str],
    target_language: str | None = None,
) -> dict[str, Any]:
    lang = (target_language or settings.target_language or "vi").strip()
    translation_cfg: dict[str, Any] = {"language": lang}
    if glossary_phrases:
        translation_cfg["corpus"] = {"phrases": dict(list(glossary_phrases.items())[:1000])}

    session_body: dict[str, Any] = {
        "output_modalities": ["text", "audio"],
        "audio": {
            "input": {
                "turn_detection": {
                    "type": "speaker_detection",
                    "threshold": settings.speaker_detection_threshold,
                    "silence_duration_ms": settings.silence_duration_ms,
                }
            },
            "output": {},
        },
        "translation": translation_cfg,
    }

    if settings.voice_mode in ("clone_always", "clone_once"):
        freq = "always" if settings.voice_mode == "clone_always" else "once"
        session_body["voice"] = "default"
        session_body["audio"]["output"]["voice"] = "default"
        session_body["enable_voice_clone"] = True
        session_body["voice_clone_options"] = {"frequency": freq}
    else:
        fixed = settings.fixed_voice or "Tina"
        session_body["voice"] = fixed
        session_body["audio"]["output"]["voice"] = fixed
        session_body["enable_voice_clone"] = False

    return {"type": "session.update", "session": session_body}


class BailianLiveTranslateClient:
    """
    阿里云百炼 Qwen-LiveTranslate WebSocket 实时同传客户端：
    - 支持自动断线重连（不中断上游录制）
    - 支持双人说话人分离 (speaker_id)
    - 流式回调：中文原文增量/完成、越南语译文增量/完成、24kHz 越语 PCM 音频增量
    """

    def __init__(
        self,
        env: EnvConfig,
        settings: AppSettings,
        glossary_phrases: dict[str, str],
        on_audio_delta: Callable[[bytes], None],
        on_subtitle_event: Callable[[dict[str, Any]], Awaitable[None]],
        on_status_change: Callable[[str, str | None], Awaitable[None]] | None = None,
        get_audio_cursor_s: Callable[[], float] | None = None,
        target_language: str | None = None,
        channel_id: str = "ch1",
    ) -> None:
        self.env = env
        self.settings = settings
        self.network: NetworkSettings = settings.network
        self.target_language = (target_language or settings.target_language or "vi").strip()
        self.channel_id = channel_id
        self.glossary_phrases = glossary_phrases
        self.on_audio_delta = on_audio_delta
        self.on_subtitle_event = on_subtitle_event
        self.on_status_change = on_status_change
        self.get_audio_cursor_s = get_audio_cursor_s

        self._audio_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=200)
        self._stop_event = asyncio.Event()
        self._finish_requested = False
        self._runner_task: asyncio.Task[None] | None = None

        self.connected = False
        self.session_id: str | None = None
        self.last_error: str | None = None
        self.reconnect_count = 0
        self.usage = UsageStats()
        self.started_at: float | None = None
        self.first_text_latency_ms: int | None = None
        self.first_audio_latency_ms: int | None = None
        self._first_audio_sent_at: float | None = None

        # 追踪当前轮次的说话人、文本与越语音频时钟区间
        self._current_speaker_id: int = 1
        self._item_speaker_map: dict[str, int] = {}
        self._active_zh_text: str = ""
        self._active_vi_text: str = ""
        self._turn_start_offset_s: float = 0.0
        self._turn_audio_start_s: float | None = None
        self._pending_final_vi: str = ""
        self._pending_final_zh: str = ""
        self._has_pending_final: bool = False

    def start(self) -> None:
        if not self.env.resolve_api_key(self.network):
            raise RuntimeError("未配置服务密钥 (API-Key)，请先在页面顶部粘贴保存。")
        self._stop_event.clear()
        self._finish_requested = False
        self.started_at = time.time()
        self._runner_task = asyncio.create_task(self._run_loop())

    def enqueue_audio(self, pcm_bytes: bytes) -> None:
        if self._stop_event.is_set():
            return
        if self._first_audio_sent_at is None:
            self._first_audio_sent_at = time.time()
        try:
            self._audio_queue.put_nowait(pcm_bytes)
        except asyncio.QueueFull:
            # 丢弃最旧一帧避免内存增长
            try:
                self._audio_queue.get_nowait()
                self._audio_queue.put_nowait(pcm_bytes)
            except Exception:
                pass

    async def finish_and_stop(self, wait_timeout: float = 12.0) -> None:
        self._finish_requested = True
        try:
            await self._audio_queue.put(None)
        except Exception:
            pass
        if self._runner_task is not None:
            try:
                await asyncio.wait_for(self._runner_task, timeout=wait_timeout)
            except asyncio.TimeoutError:
                logger.warning("等待百炼 session.finished 超时，主动关闭连接。")
                self._stop_event.set()
                self._runner_task.cancel()
            except Exception:
                pass
            self._runner_task = None
        self.connected = False

    async def stop_immediately(self) -> None:
        self._stop_event.set()
        self._finish_requested = True
        try:
            self._audio_queue.put_nowait(None)
        except Exception:
            pass
        if self._runner_task is not None:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except BaseException:
                pass
            self._runner_task = None
        self.connected = False

    async def _emit_status(self, state: str, detail: str | None = None) -> None:
        if self.on_status_change is not None:
            await self.on_status_change(state, detail)

    async def _run_loop(self) -> None:
        backoff = 1.0
        api_key = self.env.resolve_api_key(self.network)
        ws_url = self.env.resolve_ws_url(self.network)
        headers = {"Authorization": f"Bearer {api_key}"}
        connect_kwargs = resolve_ws_connect_kwargs(self.network)

        while not self._stop_event.is_set():
            try:
                await self._emit_status("connecting", "正在连接同传服务...")
                async with websockets.connect(
                    ws_url,
                    additional_headers=headers,
                    **connect_kwargs,
                ) as ws:
                    backoff = 1.0
                    await self._handle_session(ws)
                if self._finish_requested or self._stop_event.is_set():
                    break
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                logger.error("百炼 WebSocket 异常: %s", exc)
                if self._finish_requested or self._stop_event.is_set():
                    break
                self.reconnect_count += 1
                self.usage.on_reconnect()
                await self._emit_status("reconnecting", f"连接断开，{backoff:.0f}秒后重连 ({exc})")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 10.0)

        self.connected = False
        await self._emit_status("stopped", None)

    async def _handle_session(self, ws: Any) -> None:
        # 1. 等待 session.created
        raw = await asyncio.wait_for(ws.recv(), timeout=15)
        init_evt = json.loads(raw)
        if init_evt.get("type") == "error":
            raise RuntimeError(json.dumps(init_evt, ensure_ascii=False))
        self.session_id = (init_evt.get("session") or {}).get("id")
        logger.info("百炼会话已建立: %s", self.session_id)

        # 2. 发送 session.update
        update_evt = build_session_update_payload(
            self.settings, self.glossary_phrases, target_language=self.target_language
        )
        await ws.send(json.dumps(update_evt, ensure_ascii=False))

        session_ready = asyncio.Event()
        session_finished = asyncio.Event()

        async def receiver() -> None:
            async for msg in ws:
                evt = json.loads(msg)
                t = evt.get("type", "")

                if t == "session.updated":
                    self.connected = True
                    self.last_error = None
                    session_ready.set()
                    await self._emit_status("running", "同传服务已就绪")

                elif t == "error":
                    err_msg = json.dumps(evt.get("error") or evt, ensure_ascii=False)
                    self.last_error = err_msg
                    logger.error("百炼返回错误事件: %s", err_msg)
                    session_ready.set()
                    session_finished.set()
                    raise RuntimeError(err_msg)

                elif t == "input_audio_buffer.speech_started":
                    spk = int(evt.get("speaker_id") or 1)
                    item_id = evt.get("item_id") or ""
                    self._current_speaker_id = spk
                    if item_id:
                        self._item_speaker_map[item_id] = spk
                    self._turn_start_offset_s = max(0.0, time.time() - (self.started_at or time.time()))
                    self._active_zh_text = ""
                    self._active_vi_text = ""

                elif t == "response.created":
                    # 新一轮越语译音开始：锚定当前越语音频输出时钟作为本轮起点
                    if self.get_audio_cursor_s is not None:
                        self._turn_audio_start_s = self.get_audio_cursor_s()
                    else:
                        self._turn_audio_start_s = None
                    self._pending_final_vi = ""
                    self._pending_final_zh = ""
                    self._has_pending_final = False

                elif t == "conversation.item.input_audio_transcription.delta":
                    delta = evt.get("delta") or ""
                    if delta:
                        self._active_zh_text += delta
                        spk = self._item_speaker_map.get(evt.get("item_id", ""), self._current_speaker_id)
                        await self.on_subtitle_event(
                            {
                                "kind": "delta",
                                "speaker_id": spk,
                                "zh": self._active_zh_text.strip(),
                                "vi": self._active_vi_text.strip(),
                                "offset_s": round(time.time() - (self.started_at or time.time()), 2),
                            }
                        )

                elif t == "conversation.item.input_audio_transcription.completed":
                    transcript = (evt.get("transcript") or "").strip()
                    if transcript:
                        self._active_zh_text = transcript

                elif t in ("response.audio_transcript.delta", "response.text.delta"):
                    delta = evt.get("delta") or ""
                    if delta:
                        if self.first_text_latency_ms is None and self._first_audio_sent_at is not None:
                            self.first_text_latency_ms = int((time.time() - self._first_audio_sent_at) * 1000)
                        self._active_vi_text += delta
                        await self.on_subtitle_event(
                            {
                                "kind": "delta",
                                "speaker_id": self._current_speaker_id,
                                "zh": self._active_zh_text.strip(),
                                "vi": self._active_vi_text.strip(),
                                "offset_s": round(time.time() - (self.started_at or time.time()), 2),
                            }
                        )

                elif t in ("response.audio_transcript.done", "response.text.done"):
                    self._pending_final_vi = (evt.get("transcript") or evt.get("text") or self._active_vi_text).strip()
                    self._pending_final_zh = self._active_zh_text.strip()
                    self._has_pending_final = bool(self._pending_final_vi or self._pending_final_zh)
                    self._active_zh_text = ""
                    self._active_vi_text = ""

                elif t == "response.audio.delta":
                    b64 = evt.get("delta") or ""
                    if b64:
                        if self.first_audio_latency_ms is None and self._first_audio_sent_at is not None:
                            self.first_audio_latency_ms = int((time.time() - self._first_audio_sent_at) * 1000)
                        if self._turn_audio_start_s is None and self.get_audio_cursor_s is not None:
                            self._turn_audio_start_s = self.get_audio_cursor_s()
                        self.on_audio_delta(base64.b64decode(b64))

                elif t in ("response.audio.done", "response.done"):
                    if t == "response.done":
                        usage = (evt.get("response") or {}).get("usage")
                        if isinstance(usage, dict):
                            self.usage.update_from_response_usage(usage)
                    # 在该轮全部越语音频 delta 落盘完毕后，用精确的越语音频时间区间 [start_s, end_s] 落盘字幕
                    if self._has_pending_final:
                        if self.get_audio_cursor_s is not None:
                            audio_end_s = self.get_audio_cursor_s()
                            audio_start_s = (
                                self._turn_audio_start_s
                                if self._turn_audio_start_s is not None
                                else max(0.0, audio_end_s - 2.0)
                            )
                            start_s = round(audio_start_s, 2)
                            end_s = round(max(audio_start_s + 0.6, audio_end_s), 2)
                        else:
                            start_s = round(self._turn_start_offset_s, 2)
                            end_s = round(time.time() - (self.started_at or time.time()), 2)

                        await self.on_subtitle_event(
                            {
                                "kind": "final",
                                "speaker_id": self._current_speaker_id,
                                "zh": self._pending_final_zh,
                                "vi": self._pending_final_vi,
                                "start_s": start_s,
                                "end_s": end_s,
                            }
                        )
                        self._has_pending_final = False
                        self._pending_final_vi = ""
                        self._pending_final_zh = ""
                        self._turn_audio_start_s = None

                elif t == "session.finished":
                    session_finished.set()
                    return

        async def sender() -> None:
            await asyncio.wait_for(session_ready.wait(), timeout=15)
            while not self._stop_event.is_set():
                chunk = await self._audio_queue.get()
                if chunk is None:
                    await ws.send(json.dumps({"type": "session.finish"}))
                    return
                await ws.send(
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                )

        recv_task = asyncio.create_task(receiver())
        send_task = asyncio.create_task(sender())
        try:
            done, pending = await asyncio.wait(
                [recv_task, send_task], return_when=asyncio.FIRST_EXCEPTION
            )
            for d in done:
                exc = d.exception()
                if exc is not None:
                    raise exc
            if send_task in done and not recv_task.done():
                try:
                    await asyncio.wait_for(session_finished.wait(), timeout=10)
                except asyncio.TimeoutError:
                    pass
        finally:
            for t_obj in (recv_task, send_task):
                if not t_obj.done():
                    t_obj.cancel()
                    try:
                        await t_obj
                    except BaseException:
                        pass
