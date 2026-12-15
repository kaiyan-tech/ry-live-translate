from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import WebSocket

from .archive_manager import ArchiveSession, list_archived_sessions
from .audio_io import CatchupAudioPlayer, FileAudioSource, MicAudioSource
from .bailian_client import BailianLiveTranslateClient
from .config import (
    AppSettings,
    load_env_config,
    load_glossary,
    load_settings,
    resolve_archive_root,
    save_settings,
)
from .obs_controller import ObsWebSocketClient
from .srt_writer import SrtWriter

logger = logging.getLogger("ry.session")


class LiveSessionManager:
    """
    核心总控：
    - 管理直播(live) / 试音(rehearsal) / 本地视频试跑(file_sim)三种运行模式
    - 试音模式不写任何归档文件；直播和视频试跑归档目录只保留成品 .mp4 视频
    """

    def __init__(self) -> None:
        self.settings: AppSettings = load_settings()
        self.state: str = "idle"
        self.mode: str = "live"
        self.status_message: str = "准备就绪"
        self.last_error: str | None = None

        self._lock = asyncio.Lock()
        self._client: BailianLiveTranslateClient | None = None
        self._mic_source: MicAudioSource | None = None
        self._file_source: FileAudioSource | None = None
        self._sim_media_path: Path | None = None
        self._player: CatchupAudioPlayer | None = None
        self._srt_writer: SrtWriter | None = None
        self._archive: ArchiveSession | None = None
        self._obs_active: bool = False
        self._obs_detected_record_dir: str = ""
        self._telemetry_task: asyncio.Task[None] | None = None
        self._subtitle_dispatch_queue: asyncio.Queue[tuple[float, dict[str, Any]]] | None = None
        self._subtitle_dispatch_task: asyncio.Task[None] | None = None
        self._started_at: float | None = None
        self._last_manifest: dict[str, Any] | None = None

        self._subtitle_clients: set[WebSocket] = set()
        self._dashboard_clients: set[WebSocket] = set()
        self._recent_subtitles: deque[dict[str, Any]] = deque(maxlen=50)
        self._active_subtitle: dict[str, Any] | None = None

    # ---------- WebSocket 广播 ----------

    async def register_subtitle_ws(self, ws: WebSocket) -> None:
        await ws.accept()
        self._subtitle_clients.add(ws)
        await ws.send_json(
            {
                "type": "init",
                "subtitle_settings": self.settings.subtitle.model_dump(),
                "recent": list(self._recent_subtitles)[-3:],
                "active": self._active_subtitle,
            }
        )

    def unregister_subtitle_ws(self, ws: WebSocket) -> None:
        self._subtitle_clients.discard(ws)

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

    async def update_settings(self, new_settings: AppSettings) -> AppSettings:
        self.settings = save_settings(new_settings)
        await self._broadcast(
            self._subtitle_clients,
            {"type": "style_update", "subtitle_settings": self.settings.subtitle.model_dump()},
        )
        await self._broadcast(
            self._dashboard_clients,
            {"type": "status", "data": self.get_status_snapshot()},
        )
        return self.settings

    # ---------- 状态快照 ----------

    def get_status_snapshot(self) -> dict[str, Any]:
        env = load_env_config()
        glossary = load_glossary()
        in_level = 0.0
        if self._mic_source is not None:
            in_level = self._mic_source.input_level
        elif self._file_source is not None:
            in_level = self._file_source.input_level

        out_level = self._player.output_level if self._player else 0.0
        queue_ms = self._player.queued_ms if self._player else 0.0
        usage = self._client.usage.to_dict() if self._client else {}
        duration_s = (
            round(time.time() - self._started_at, 1)
            if (self._started_at and self.state == "running")
            else 0.0
        )

        return {
            "state": self.state,
            "mode": self.mode,
            "status_message": self.status_message,
            "last_error": self.last_error,
            "api_configured": bool(env.api_key),
            "model": env.model,
            "glossary_count": len(glossary.get("phrases") or {}),
            "bailian_connected": bool(self._client and self._client.connected),
            "input_level": round(in_level, 3),
            "output_level": round(out_level, 3),
            "audio_queue_ms": queue_ms,
            "duration_seconds": duration_s,
            "subtitle_count": len(self._srt_writer.entries) if self._srt_writer else len(self._recent_subtitles),
            "usage": usage,
            "obs_recording_active": self._obs_active,
            "archive_dir": str(self._archive.session_dir) if self._archive else None,
            "last_manifest": self._last_manifest,
            "recent_subtitles": list(self._recent_subtitles)[-15:],
            "active_subtitle": self._active_subtitle,
        }

    # ---------- 启停流程 ----------

    async def start_session(
        self,
        title: str = "瑞鹰越南语同传直播",
        mode: str = "live",
        sim_file_path: str | None = None,
        sim_max_seconds: float | None = None,
        play_audio_to_device: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            if self.state in ("starting", "running"):
                raise RuntimeError("当前已有同传正在运行，请先点「结束直播」。")

            self.state = "starting"
            self.mode = mode
            self.last_error = None
            self.status_message = "正在准备同传服务..."
            self._recent_subtitles.clear()
            self._active_subtitle = None
            self._obs_active = False
            self._obs_detected_record_dir = ""
            self._sim_media_path = None

            env = load_env_config()
            if not env.api_key:
                self.state = "error"
                self.last_error = "未配置云端同传密钥，请检查 .env 文件。"
                raise RuntimeError(self.last_error)

            glossary_phrases = load_glossary().get("phrases") or {}

            # 试音模式不创建任何本地归档文件
            if mode != "rehearsal":
                archive_root = resolve_archive_root(self.settings)
                self._archive = ArchiveSession(
                    archive_root,
                    title=title,
                    mode=mode,
                    save_srt_files=self.settings.archive.save_srt_files,
                    save_audio_backup_wav=self.settings.archive.save_audio_backup_wav,
                )
                self._srt_writer = SrtWriter(
                    bilingual_path=self._archive.bilingual_srt_path,
                    vi_only_path=self._archive.vi_srt_path,
                )
            else:
                self._archive = None
                self._srt_writer = None

            # 仅在视频试跑（需要合成越南语配音版 .mp4）或显式开启备份时写入临时 .wav
            need_vi_wav = (mode == "file_sim") or (
                self._archive is not None and self.settings.archive.save_audio_backup_wav
            )
            need_zh_wav = self._archive is not None and self.settings.archive.save_audio_backup_wav

            self._player = CatchupAudioPlayer(
                device_index=self.settings.output_device,
                catchup_enabled=self.settings.audio_catchup_enabled,
                max_queue_ms_before_trim=self.settings.max_queue_ms_before_trim,
                max_queue_ms_before_speedup=self.settings.max_queue_ms_before_speedup,
                play_to_device=play_audio_to_device,
                wav_path=(self._archive.vi_wav_path if (self._archive and need_vi_wav) else None),
            )
            self._player.start()

            self._client = BailianLiveTranslateClient(
                env=env,
                settings=self.settings,
                glossary_phrases=glossary_phrases,
                on_audio_delta=self._player.push_pcm,
                on_subtitle_event=self._on_subtitle_event,
                on_status_change=self._on_bailian_status,
                get_audio_cursor_s=lambda: self._player.processed_seconds if self._player else 0.0,
            )
            self._client.start()

            self._subtitle_dispatch_queue = asyncio.Queue(maxsize=300)
            self._subtitle_dispatch_task = asyncio.create_task(self._subtitle_dispatch_loop())

            # 正式直播模式：检查并启动 OBS 双录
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
                    self.last_error = "当前未开启 OBS 双录联动，本次仅运行实时字幕与配音；如需自动保存双份视频，请在「录像与归档」中开启 OBS 联动。"

            loop = asyncio.get_running_loop()
            try:
                if mode == "file_sim":
                    if not sim_file_path:
                        raise ValueError("请先提供本机音视频文件路径。")
                    self._sim_media_path = Path(sim_file_path).expanduser()
                    self._file_source = FileAudioSource(
                        media_path=self._sim_media_path,
                        on_chunk=self._client.enqueue_audio,
                        max_seconds=sim_max_seconds,
                        realtime_pacing=True,
                        wav_path=(self._archive.zh_wav_path if (self._archive and need_zh_wav) else None),
                        on_eof=lambda: asyncio.create_task(self._on_file_eof()),
                    )
                    self._file_source.start()
                else:
                    self._mic_source = MicAudioSource(
                        device_index=self.settings.input_device,
                        on_chunk=self._client.enqueue_audio,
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
            self.status_message = "试音测试中" if mode == "rehearsal" else "实时同传运行中"
            self._telemetry_task = asyncio.create_task(self._telemetry_loop())
            await self._broadcast(
                self._subtitle_clients,
                {"type": "clear", "subtitle_settings": self.settings.subtitle.model_dump()},
            )
            await self._broadcast(
                self._dashboard_clients,
                {"type": "status", "data": self.get_status_snapshot()},
            )
            return self.get_status_snapshot()

    async def _on_file_eof(self) -> None:
        logger.info("试跑录像播放完毕，正在合成双份视频...")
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
            if self._subtitle_dispatch_task is not None:
                self._subtitle_dispatch_task.cancel()
                self._subtitle_dispatch_task = None
            self._subtitle_dispatch_queue = None

            sent_seconds = 0.0
            if self._mic_source is not None:
                self._mic_source.stop()
                self._mic_source = None
            if self._file_source is not None:
                sent_seconds = self._file_source.sent_seconds
                await self._file_source.stop()
                self._file_source = None

            usage_dict: dict[str, Any] = {}
            if self._client is not None:
                await self._client.finish_and_stop(wait_timeout=12.0)
                usage_dict = self._client.usage.to_dict()
                self._client = None

            if self._player is not None:
                self._player.stop()
                self._player = None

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
                            self._sim_media_path, sent_seconds
                        )
                    except Exception as exc:
                        logger.error("合成试跑双视频失败: %s", exc)
                        self.last_error = f"生成视频失败: {exc}"
                        video_res["notes"].append(str(exc))
                elif obs_main_output or self.settings.obs.main_record_dir or self._obs_detected_record_dir or self.settings.obs.source_record_dir:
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

                sub_count = len(self._srt_writer.entries) if self._srt_writer else 0
                manifest = self._archive.commit_and_cleanup(
                    usage=usage_dict,
                    subtitle_count=sub_count,
                    video_result=video_res,
                )
                if manifest is not None:
                    self._last_manifest = manifest

            self._srt_writer = None
            self._archive = None
            self._sim_media_path = None
            self._started_at = None
            self.state = "idle"
            if self.mode == "rehearsal":
                self.status_message = "试音已结束"
            elif manifest is not None:
                self.status_message = "已结束，两份成品视频已保存到本机录像目录"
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
        if self._client is not None:
            await self._client.stop_immediately()
            self._client = None
        if self._player is not None:
            self._player.stop()
            self._player = None
        if self._subtitle_dispatch_task is not None:
            self._subtitle_dispatch_task.cancel()
            self._subtitle_dispatch_task = None
        self._subtitle_dispatch_queue = None
        if self._archive is not None:
            self._archive.cleanup_temp()
            self._archive = None
        self._obs_active = False
        self._srt_writer = None
        self._sim_media_path = None

    async def _on_bailian_status(self, state: str, detail: str | None) -> None:
        if detail:
            self.status_message = detail
        await self._broadcast(
            self._dashboard_clients,
            {"type": "status", "data": self.get_status_snapshot()},
        )

    async def _enqueue_subtitle_overlay(self, payload: dict[str, Any]) -> None:
        """
        根据当前越语配音队列积压时长动态对齐字幕上屏时机：
        避免百炼文本先于 TTS 语音到达导致“字幕跑在声音前面”。
        """
        q_ms = self._player.queued_ms if self._player else 0.0
        delay_s = min(6.0, max(0.0, (q_ms - 250.0) / 1000.0))
        if self._subtitle_dispatch_queue is None or delay_s <= 0.05:
            await self._broadcast(self._subtitle_clients, payload)
            return
        due_ts = time.monotonic() + delay_s
        try:
            self._subtitle_dispatch_queue.put_nowait((due_ts, payload))
        except asyncio.QueueFull:
            try:
                self._subtitle_dispatch_queue.get_nowait()
                self._subtitle_dispatch_queue.put_nowait((due_ts, payload))
            except Exception:
                pass

    async def _subtitle_dispatch_loop(self) -> None:
        try:
            assert self._subtitle_dispatch_queue is not None
            while True:
                due_ts, payload = await self._subtitle_dispatch_queue.get()
                wait_s = due_ts - time.monotonic()
                if wait_s > 0.01:
                    await asyncio.sleep(wait_s)
                await self._broadcast(self._subtitle_clients, payload)
        except asyncio.CancelledError:
            pass

    async def _on_subtitle_event(self, evt: dict[str, Any]) -> None:
        kind = evt.get("kind")
        if kind == "delta":
            self._active_subtitle = evt
            await self._enqueue_subtitle_overlay({"type": "delta", "data": evt})
            await self._broadcast(self._dashboard_clients, {"type": "subtitle_delta", "data": evt})
        elif kind == "final":
            self._active_subtitle = None
            if self._srt_writer is not None:
                entry = self._srt_writer.append(
                    start_s=float(evt.get("start_s", 0.0)),
                    end_s=float(evt.get("end_s", 0.0)),
                    vi=str(evt.get("vi", "")),
                    zh=str(evt.get("zh", "")),
                    speaker_id=int(evt.get("speaker_id", 1)),
                )
                evt = {**evt, "index": entry.index}
            self._recent_subtitles.append(evt)
            await self._enqueue_subtitle_overlay({"type": "final", "data": evt})
            await self._broadcast(self._dashboard_clients, {"type": "subtitle_final", "data": evt})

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
