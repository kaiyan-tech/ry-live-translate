from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import WebSocket

from .archive_manager import ArchiveSession, list_archived_sessions
from .audio_io import CatchupAudioPlayer, FileAudioSource, MicAudioSource
from .bailian_client import BailianLiveTranslateClient
from .config import (
    LANG_LABELS,
    AppSettings,
    ChannelConfig,
    load_env_config,
    load_glossary,
    load_settings,
    resolve_archive_root,
    save_settings,
)
from .obs_controller import ObsWebSocketClient
from .srt_writer import SrtWriter

logger = logging.getLogger("ry.session")


@dataclass
class ChannelRuntime:
    config: ChannelConfig
    player: CatchupAudioPlayer
    client: BailianLiveTranslateClient
    srt_writer: SrtWriter | None = None
    work_paths: dict[str, Path] = field(default_factory=dict)
    dispatch_queue: asyncio.Queue[tuple[float, dict[str, Any]]] | None = None
    dispatch_task: asyncio.Task[None] | None = None
    recent_subtitles: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=40))
    active_subtitle: dict[str, Any] | None = None


class LiveSessionManager:
    """
    多平台双通道实时同传总控：
    - 共享 1 路物理麦克风（或 1 份离线试跑录像），并发扇出给 1~2 个独立语言通道
      （例如：微信视频号=中文原声/英语，TikTok=越南语/英语）
    - 每个通道拥有独立的百炼连接、印染词库、虚拟声卡防积压播放与对齐透明字幕页
    """

    def __init__(self) -> None:
        self.settings: AppSettings = load_settings()
        self.state: str = "idle"
        self.mode: str = "live"
        self.status_message: str = "准备就绪"
        self.last_error: str | None = None

        self._lock = asyncio.Lock()
        self._channels: dict[str, ChannelRuntime] = {}
        self._primary_channel_id: str | None = None
        self._mic_source: MicAudioSource | None = None
        self._file_source: FileAudioSource | None = None
        self._sim_media_path: Path | None = None
        self._archive: ArchiveSession | None = None
        self._obs_active: bool = False
        self._obs_detected_record_dir: str = ""
        self._telemetry_task: asyncio.Task[None] | None = None
        self._started_at: float | None = None
        self._last_manifest: dict[str, Any] | None = None

        # key = channel_id ("ch1" / "ch2" / "default")
        self._subtitle_clients: dict[str, set[WebSocket]] = {}
        self._dashboard_clients: set[WebSocket] = set()
        self._all_recent_subtitles: deque[dict[str, Any]] = deque(maxlen=60)

    # ---------- WebSocket 广播 ----------

    async def register_subtitle_ws(self, ws: WebSocket, channel_id: str | None = None) -> str:
        await ws.accept()
        key = (channel_id or "").strip() or "default"
        self._subtitle_clients.setdefault(key, set()).add(ws)

        rt = self._resolve_channel_runtime(key)
        await ws.send_json(
            {
                "type": "init",
                "channel_id": key,
                "channel_name": rt.config.name if rt else self._channel_name_for(key),
                "language": rt.config.language if rt else self._channel_lang_for(key),
                "subtitle_settings": self.settings.subtitle.model_dump(),
                "recent": list(rt.recent_subtitles)[-3:] if rt else [],
                "active": rt.active_subtitle if rt else None,
            }
        )
        return key

    def unregister_subtitle_ws(self, ws: WebSocket, channel_key: str) -> None:
        bucket = self._subtitle_clients.get(channel_key)
        if bucket is not None:
            bucket.discard(ws)

    def _resolve_channel_runtime(self, key: str) -> ChannelRuntime | None:
        if key in self._channels:
            return self._channels[key]
        if key == "default" and self._primary_channel_id:
            return self._channels.get(self._primary_channel_id)
        return None

    def _channel_name_for(self, key: str) -> str:
        for c in self.settings.channels:
            if c.id == key:
                return c.name
        active = self.settings.active_translation_channels()
        return active[0].name if active else "直播通道"

    def _channel_lang_for(self, key: str) -> str:
        for c in self.settings.channels:
            if c.id == key:
                return c.language
        active = self.settings.active_translation_channels()
        return active[0].language if active else "vi"

    async def register_dashboard_ws(self, ws: WebSocket) -> None:
        await ws.accept()
        self._dashboard_clients.add(ws)
        await ws.send_json({"type": "status", "data": self.get_status_snapshot()})

    def unregister_dashboard_ws(self, ws: WebSocket) -> None:
        self._dashboard_clients.discard(ws)

    async def _broadcast(self, clients: set[WebSocket], payload: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for ws in list(clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            clients.discard(ws)

    async def _broadcast_to_channel(self, channel_id: str, payload: dict[str, Any]) -> None:
        targets = set(self._subtitle_clients.get(channel_id) or set())
        if channel_id == self._primary_channel_id:
            targets |= set(self._subtitle_clients.get("default") or set())
        if targets:
            await self._broadcast(targets, payload)

    async def _broadcast_all_subtitles(self, payload: dict[str, Any]) -> None:
        all_ws: set[WebSocket] = set()
        for s in self._subtitle_clients.values():
            all_ws |= s
        if all_ws:
            await self._broadcast(all_ws, payload)

    async def update_settings(self, new_settings: AppSettings) -> AppSettings:
        self.settings = save_settings(new_settings)
        await self._broadcast_all_subtitles(
            {"type": "style_update", "subtitle_settings": self.settings.subtitle.model_dump()}
        )
        await self._broadcast(
            self._dashboard_clients,
            {"type": "status", "data": self.get_status_snapshot()},
        )
        return self.settings

    # ---------- 状态快照 ----------

    def _aggregate_usage(self) -> dict[str, Any]:
        in_a = in_t = out_a = out_t = 0
        cost = 0.0
        for rt in self._channels.values():
            u = rt.client.usage
            in_a += u.input_audio_tokens
            in_t += u.input_text_tokens
            out_a += u.output_audio_tokens
            out_t += u.output_text_tokens
            cost += u.estimated_cost_cny
        return {
            "input_audio_tokens": in_a,
            "input_text_tokens": in_t,
            "output_audio_tokens": out_a,
            "output_text_tokens": out_t,
            "estimated_cost_cny": round(cost, 4),
        }

    def get_status_snapshot(self) -> dict[str, Any]:
        env = load_env_config()
        in_level = 0.0
        if self._mic_source is not None:
            in_level = self._mic_source.input_level
        elif self._file_source is not None:
            in_level = self._file_source.input_level

        channels_status = []
        max_out_level = 0.0
        max_queue_ms = 0.0
        total_subs = 0
        any_connected = False
        active_subs_by_ch: dict[str, Any] = {}

        for cfg in self.settings.channels:
            rt = self._channels.get(cfg.id)
            if rt is not None:
                out_lv = rt.player.output_level
                q_ms = rt.player.queued_ms
                sub_cnt = len(rt.srt_writer.entries) if rt.srt_writer else len(rt.recent_subtitles)
                max_out_level = max(max_out_level, out_lv)
                max_queue_ms = max(max_queue_ms, q_ms)
                total_subs += sub_cnt
                if rt.client.connected:
                    any_connected = True
                if rt.active_subtitle:
                    active_subs_by_ch[cfg.id] = rt.active_subtitle
                channels_status.append(
                    {
                        "id": cfg.id,
                        "name": cfg.name,
                        "language": cfg.language,
                        "language_label": LANG_LABELS.get(cfg.language, cfg.language),
                        "active": True,
                        "connected": rt.client.connected,
                        "output_level": round(out_lv, 3),
                        "audio_queue_ms": q_ms,
                        "subtitle_count": sub_cnt,
                        "last_error": rt.client.last_error,
                    }
                )
            else:
                channels_status.append(
                    {
                        "id": cfg.id,
                        "name": cfg.name,
                        "language": cfg.language,
                        "language_label": LANG_LABELS.get(cfg.language, cfg.language),
                        "active": False,
                        "connected": False,
                        "output_level": 0.0,
                        "audio_queue_ms": 0.0,
                        "subtitle_count": 0,
                        "last_error": None,
                    }
                )

        duration_s = (
            round(time.time() - self._started_at, 1)
            if (self._started_at and self.state == "running")
            else 0.0
        )
        primary_rt = self._channels.get(self._primary_channel_id or "")

        return {
            "state": self.state,
            "mode": self.mode,
            "status_message": self.status_message,
            "last_error": self.last_error,
            "api_configured": bool(env.resolve_api_key(self.settings.network)),
            "model": env.model,
            "bailian_connected": any_connected,
            "input_level": round(in_level, 3),
            "output_level": round(max_out_level, 3),
            "audio_queue_ms": max_queue_ms,
            "duration_seconds": duration_s,
            "subtitle_count": total_subs or len(self._all_recent_subtitles),
            "usage": self._aggregate_usage(),
            "obs_recording_active": self._obs_active,
            "archive_dir": str(self._archive.session_dir) if self._archive else None,
            "last_manifest": self._last_manifest,
            "channels": channels_status,
            "recent_subtitles": list(self._all_recent_subtitles)[-25:],
            "active_subtitles": active_subs_by_ch,
            "active_subtitle": primary_rt.active_subtitle if primary_rt else None,
        }

    # ---------- 启停流程 ----------

    def _fanout_audio(self, pcm_bytes: bytes) -> None:
        for rt in self._channels.values():
            rt.client.enqueue_audio(pcm_bytes)

    async def start_session(
        self,
        title: str = "瑞鹰多平台直播同传",
        mode: str = "live",
        sim_file_path: str | None = None,
        sim_max_seconds: float | None = None,
        play_audio_to_device: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            if self.state in ("starting", "running"):
                raise RuntimeError("当前已有同传正在运行，请先点「结束直播」。")

            active_cfgs = self.settings.active_translation_channels()
            if not active_cfgs:
                raise RuntimeError("请至少为一个直播通道选择需要翻译的目标语言（如越南语或英语）。")

            env = load_env_config()
            if not env.resolve_api_key(self.settings.network):
                self.state = "error"
                self.last_error = "未配置服务密钥 (API-Key)，请先在页面顶部粘贴并保存。"
                raise RuntimeError(self.last_error)

            self.state = "starting"
            self.mode = mode
            self.last_error = None
            self.status_message = "正在准备同传通道..."
            self._channels.clear()
            self._all_recent_subtitles.clear()
            self._obs_active = False
            self._obs_detected_record_dir = ""
            self._sim_media_path = None
            self._primary_channel_id = active_cfgs[0].id

            if mode != "rehearsal":
                archive_root = resolve_archive_root(self.settings)
                self._archive = ArchiveSession(
                    archive_root,
                    title=title,
                    mode=mode,
                    save_srt_files=self.settings.archive.save_srt_files,
                    save_audio_backup_wav=self.settings.archive.save_audio_backup_wav,
                )
            else:
                self._archive = None

            multi_channel = len(active_cfgs) > 1
            need_out_wav = (mode == "file_sim") or (
                self._archive is not None and self.settings.archive.save_audio_backup_wav
            )
            need_zh_wav = self._archive is not None and self.settings.archive.save_audio_backup_wav

            # 为每个开启翻译的通道创建独立并发实例
            for cfg in active_cfgs:
                glossary_phrases = load_glossary(cfg.language).get("phrases") or {}
                work_paths: dict[str, Path] = {}
                srt_writer: SrtWriter | None = None
                if self._archive is not None:
                    work_paths = self._archive.channel_work_paths(
                        cfg.id, cfg.name, cfg.language, multi_channel=multi_channel
                    )
                    srt_writer = SrtWriter(
                        bilingual_path=work_paths["bilingual_srt"],
                        vi_only_path=work_paths["target_srt"],
                    )

                # 当双通道在试跑/试音且共用同一默认扬声器时，避免两个语种同时从默认喇叭叠放吵闹：
                # 若两个通道显式选了不同声卡，则两路都正常播放；若都未选（默认扬声器）且多通道，只外放第一路，两路成片均完整录制。
                should_play = play_audio_to_device
                if multi_channel and cfg.output_device is None and cfg.id != self._primary_channel_id:
                    other_devs = [c.output_device for c in active_cfgs if c.id != cfg.id]
                    if None in other_devs:
                        should_play = False

                player = CatchupAudioPlayer(
                    device_index=cfg.output_device,
                    catchup_enabled=self.settings.audio_catchup_enabled,
                    max_queue_ms_before_trim=self.settings.max_queue_ms_before_trim,
                    max_queue_ms_before_speedup=self.settings.max_queue_ms_before_speedup,
                    play_to_device=should_play,
                    wav_path=(work_paths["audio_wav"] if (work_paths and need_out_wav) else None),
                )
                player.start()

                ch_id = cfg.id
                client = BailianLiveTranslateClient(
                    env=env,
                    settings=self.settings,
                    glossary_phrases=glossary_phrases,
                    on_audio_delta=player.push_pcm,
                    on_subtitle_event=lambda evt, cid=ch_id: self._on_subtitle_event(cid, evt),
                    on_status_change=lambda st, detail, cid=ch_id: self._on_channel_status(cid, st, detail),
                    get_audio_cursor_s=lambda p=player: p.processed_seconds,
                    target_language=cfg.language,
                    channel_id=ch_id,
                )
                client.start()

                q: asyncio.Queue[tuple[float, dict[str, Any]]] = asyncio.Queue(maxsize=300)
                rt = ChannelRuntime(
                    config=cfg,
                    player=player,
                    client=client,
                    srt_writer=srt_writer,
                    work_paths=work_paths,
                    dispatch_queue=q,
                )
                rt.dispatch_task = asyncio.create_task(self._channel_dispatch_loop(rt))
                self._channels[ch_id] = rt

            # 正式直播模式：OBS 双录联动
            if mode == "live":
                if self.settings.obs.enabled:
                    obs_cli = ObsWebSocketClient(
                        host=self.settings.obs.host,
                        port=self.settings.obs.port,
                        password=self.settings.obs.password,
                    )
                    try:
                        obs_res = await obs_cli.start_record(also_stream=self.settings.obs.control_stream)
                        self._obs_active = True
                        self._obs_detected_record_dir = obs_res.get("record_directory", "")
                    except Exception as exc:
                        logger.warning("OBS 启动录制失败: %s", exc)
                        self.last_error = "未检测到 OBS 运行，本次仅运行实时字幕与配音，不会自动生成录像视频。"
                else:
                    self.last_error = "当前未开启 OBS 双录联动，本次仅运行实时字幕与配音；如需自动保存双份视频，请在「录像与设置」中开启 OBS 联动。"

            loop = asyncio.get_running_loop()
            try:
                if mode == "file_sim":
                    if not sim_file_path:
                        raise ValueError("请先提供本机音视频文件路径。")
                    self._sim_media_path = Path(sim_file_path).expanduser()
                    self._file_source = FileAudioSource(
                        media_path=self._sim_media_path,
                        on_chunk=self._fanout_audio,
                        max_seconds=sim_max_seconds,
                        realtime_pacing=True,
                        wav_path=(self._archive.zh_wav_path if (self._archive and need_zh_wav) else None),
                        on_eof=lambda: asyncio.create_task(self._on_file_eof()),
                    )
                    self._file_source.start()
                else:
                    self._mic_source = MicAudioSource(
                        device_index=self.settings.input_device,
                        on_chunk=self._fanout_audio,
                        loop=loop,
                        wav_path=(self._archive.zh_wav_path if (self._archive and need_zh_wav) else None),
                    )
                    self._mic_source.start()
            except Exception as exc:
                self.last_error = str(exc)
                await self._abort_cleanup()
                self.state = "error"
                raise

            self._started_at = time.time()
            self.state = "running"
            desc = " + ".join(f"{c.name}({LANG_LABELS.get(c.language, c.language)})" for c in active_cfgs)
            self.status_message = f"{'试音中' if mode == 'rehearsal' else '同传运行中'}：{desc}"
            self._telemetry_task = asyncio.create_task(self._telemetry_loop())
            await self._broadcast_all_subtitles(
                {"type": "clear", "subtitle_settings": self.settings.subtitle.model_dump()}
            )
            await self._broadcast(
                self._dashboard_clients,
                {"type": "status", "data": self.get_status_snapshot()},
            )
            return self.get_status_snapshot()

    async def _on_file_eof(self) -> None:
        logger.info("试跑录像播放完毕，正在合成成品视频...")
        try:
            await self.stop_session()
        except Exception as exc:
            logger.error("试跑自动收尾失败: %s", exc)

    async def stop_session(self) -> dict[str, Any]:
        async with self._lock:
            if self.state not in ("running", "starting"):
                return self.get_status_snapshot()

            self.state = "stopping"
            self.status_message = (
                "正在结束试音..." if self.mode == "rehearsal" else "正在结束并生成成品视频..."
            )
            await self._broadcast(
                self._dashboard_clients,
                {"type": "status", "data": self.get_status_snapshot()},
            )

            if self._telemetry_task is not None:
                self._telemetry_task.cancel()
                self._telemetry_task = None

            sent_seconds = 0.0
            if self._mic_source is not None:
                self._mic_source.stop()
                self._mic_source = None
            if self._file_source is not None:
                sent_seconds = self._file_source.sent_seconds
                await self._file_source.stop()
                self._file_source = None

            # 并行通知所有通道收尾，保证尾部译文与配音完整落盘
            if self._channels:
                await asyncio.gather(
                    *(rt.client.finish_and_stop(wait_timeout=12.0) for rt in self._channels.values()),
                    return_exceptions=True,
                )

            usage_dict = self._aggregate_usage()
            sub_count = sum(len(rt.srt_writer.entries) for rt in self._channels.values() if rt.srt_writer)
            channel_outputs = [rt.work_paths for rt in self._channels.values() if rt.work_paths]

            for rt in self._channels.values():
                if rt.dispatch_task is not None:
                    rt.dispatch_task.cancel()
                rt.player.stop()
            self._channels.clear()

            obs_main_output = ""
            if self._obs_active:
                obs_cli = ObsWebSocketClient(
                    host=self.settings.obs.host,
                    port=self.settings.obs.port,
                    password=self.settings.obs.password,
                )
                try:
                    stop_res = await obs_cli.stop_record(also_stream=self.settings.obs.control_stream)
                    obs_main_output = stop_res.get("main_output_path", "")
                except Exception as exc:
                    logger.error("停止 OBS 录制失败: %s", exc)
                    self.last_error = f"停止 OBS 录制异常: {exc}"
                self._obs_active = False

            manifest: dict[str, Any] | None = None
            if self._archive is not None:
                video_res: dict[str, Any] = {"dubbed_video": None, "raw_video": None, "notes": []}
                if self.mode == "file_sim" and self._sim_media_path is not None:
                    try:
                        video_res = await self._archive.finalize_sim_videos(
                            self._sim_media_path,
                            sent_seconds,
                            channel_outputs=channel_outputs,
                        )
                    except Exception as exc:
                        logger.error("合成试跑视频失败: %s", exc)
                        self.last_error = f"生成视频失败: {exc}"
                        video_res["notes"].append(str(exc))
                elif (
                    obs_main_output
                    or self.settings.obs.main_record_dir
                    or self._obs_detected_record_dir
                    or self.settings.obs.source_record_dir
                ):
                    main_dir = self.settings.obs.main_record_dir or self._obs_detected_record_dir
                    source_dir = self.settings.obs.source_record_dir
                    try:
                        video_res = await self._archive.finalize_videos(
                            obs_main_output=obs_main_output,
                            obs_main_dir=main_dir,
                            obs_source_dir=source_dir,
                            auto_remux=self.settings.obs.auto_remux_to_mp4,
                            delete_mkv_after_remux=self.settings.obs.delete_mkv_after_remux,
                        )
                    except Exception as exc:
                        logger.error("视频无损转封装失败: %s", exc)
                        video_res["notes"].append(f"转封装异常: {exc}")

                manifest = self._archive.commit_and_cleanup(
                    usage=usage_dict,
                    subtitle_count=sub_count,
                    video_result=video_res,
                )
                if manifest is not None:
                    self._last_manifest = manifest

            self._archive = None
            self._sim_media_path = None
            self._started_at = None
            self.state = "idle"
            if self.mode == "rehearsal":
                self.status_message = "试音已结束"
            elif manifest is not None:
                self.status_message = f"已结束，共 {len(manifest.get('files', []))} 份成品视频已保存到本机录像目录"
            else:
                self.status_message = "已结束（本次未连接 OBS 录像，未生成视频文件）"

            snapshot = self.get_status_snapshot()
            await self._broadcast(self._dashboard_clients, {"type": "status", "data": snapshot})
            return snapshot

    async def _abort_cleanup(self) -> None:
        if self._mic_source is not None:
            self._mic_source.stop()
            self._mic_source = None
        if self._file_source is not None:
            await self._file_source.stop()
            self._file_source = None
        for rt in self._channels.values():
            if rt.dispatch_task is not None:
                rt.dispatch_task.cancel()
            await rt.client.stop_immediately()
            rt.player.stop()
        self._channels.clear()
        if self._archive is not None:
            self._archive.cleanup_temp()
            self._archive = None
        self._obs_active = False
        self._sim_media_path = None

    async def _on_channel_status(self, channel_id: str, state: str, detail: str | None) -> None:
        rt = self._channels.get(channel_id)
        if detail and rt:
            if state in ("reconnecting", "connecting"):
                self.status_message = f"[{rt.config.name}] {detail}"
        await self._broadcast(
            self._dashboard_clients,
            {"type": "status", "data": self.get_status_snapshot()},
        )

    async def _enqueue_channel_overlay(self, rt: ChannelRuntime, payload: dict[str, Any]) -> None:
        q_ms = rt.player.queued_ms
        delay_s = min(6.0, max(0.0, (q_ms - 250.0) / 1000.0))
        if rt.dispatch_queue is None or delay_s <= 0.05:
            await self._broadcast_to_channel(rt.config.id, payload)
            return
        due_ts = time.monotonic() + delay_s
        try:
            rt.dispatch_queue.put_nowait((due_ts, payload))
        except asyncio.QueueFull:
            try:
                rt.dispatch_queue.get_nowait()
                rt.dispatch_queue.put_nowait((due_ts, payload))
            except Exception:
                pass

    async def _channel_dispatch_loop(self, rt: ChannelRuntime) -> None:
        try:
            assert rt.dispatch_queue is not None
            while True:
                due_ts, payload = await rt.dispatch_queue.get()
                wait_s = due_ts - time.monotonic()
                if wait_s > 0.01:
                    await asyncio.sleep(wait_s)
                await self._broadcast_to_channel(rt.config.id, payload)
        except asyncio.CancelledError:
            pass

    async def _on_subtitle_event(self, channel_id: str, evt: dict[str, Any]) -> None:
        rt = self._channels.get(channel_id)
        if rt is None:
            return
        enriched = {
            **evt,
            "channel_id": rt.config.id,
            "channel_name": rt.config.name,
            "language": rt.config.language,
            "language_label": LANG_LABELS.get(rt.config.language, rt.config.language),
        }
        kind = evt.get("kind")
        if kind == "delta":
            rt.active_subtitle = enriched
            await self._enqueue_channel_overlay(rt, {"type": "delta", "data": enriched})
            await self._broadcast(self._dashboard_clients, {"type": "subtitle_delta", "data": enriched})
        elif kind == "final":
            rt.active_subtitle = None
            if rt.srt_writer is not None:
                entry = rt.srt_writer.append(
                    start_s=float(evt.get("start_s", 0.0)),
                    end_s=float(evt.get("end_s", 0.0)),
                    vi=str(evt.get("vi", "")),
                    zh=str(evt.get("zh", "")),
                    speaker_id=int(evt.get("speaker_id", 1)),
                )
                enriched["index"] = entry.index
            rt.recent_subtitles.append(enriched)
            self._all_recent_subtitles.append(enriched)
            await self._enqueue_channel_overlay(rt, {"type": "final", "data": enriched})
            await self._broadcast(self._dashboard_clients, {"type": "subtitle_final", "data": enriched})

    async def _telemetry_loop(self) -> None:
        try:
            while self.state == "running":
                await asyncio.sleep(0.25)
                await self._broadcast(
                    self._dashboard_clients,
                    {"type": "status", "data": self.get_status_snapshot()},
                )
        except asyncio.CancelledError:
            pass

    def get_archives(self) -> list[dict[str, Any]]:
        return list_archived_sessions(resolve_archive_root(self.settings))
