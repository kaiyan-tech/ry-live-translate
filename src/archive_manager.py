from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import LANG_LABELS, find_ffmpeg

logger = logging.getLogger("ry.archive")

VIDEO_EXTS = {".mkv", ".mp4", ".flv", ".ts", ".mov", ".avi", ".webm"}


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "").strip())
    return cleaned[:60] or "瑞鹰直播"


def remux_to_mp4(src_path: Path, dst_path: Path) -> Path:
    """使用 FFmpeg 执行无损转封装 (.mkv/.ts/.flv -> .mp4)，不重编码，通常 1~5 秒完成。"""
    ffmpeg_bin = find_ffmpeg()
    if ffmpeg_bin is None:
        raise RuntimeError("未检测到 ffmpeg，无法执行无损转封装。")
    if not src_path.exists():
        raise FileNotFoundError(f"待转封装文件不存在: {src_path}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src_path),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(dst_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg 转封装失败 ({src_path.name}): {proc.stderr.strip()}")
    return dst_path


def _escape_ffmpeg_filter_path(path: Path) -> str:
    """转义 FFmpeg subtitles 滤镜路径（兼容 Windows 盘符冒号与反斜杠）。"""
    s = str(path.resolve()).replace("\\", "/")
    s = s.replace(":", r"\:").replace("'", r"\'")
    return s


def compose_sim_videos(
    source_video: Path,
    vi_wav_path: Path,
    srt_path: Path | None,
    raw_out_mp4: Path,
    dubbed_out_mp4: Path,
    duration_seconds: float | None = None,
) -> dict[str, Any]:
    """
    离线视频试跑结束时，直接合成两份可直接播放的成品 .mp4：
    1. 直播原视频.mp4（原画面 + 中文原声）
    2. 越南语配音版.mp4（原画面 + 越南语配音 + 可选越语字幕烧录）
    """
    ffmpeg_bin = find_ffmpeg()
    if ffmpeg_bin is None:
        raise RuntimeError("未检测到 ffmpeg，无法合成试跑视频。")

    raw_out_mp4.parent.mkdir(parents=True, exist_ok=True)

    # 1) 直播原视频.mp4（无损截取对应时长）
    raw_cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source_video)]
    if duration_seconds and duration_seconds > 0:
        raw_cmd.extend(["-t", f"{duration_seconds:.2f}"])
    raw_cmd.extend(["-c", "copy", "-movflags", "+faststart", str(raw_out_mp4)])
    p1 = subprocess.run(raw_cmd, capture_output=True, text=True)
    if p1.returncode != 0:
        raise RuntimeError(f"生成原视频失败: {p1.stderr.strip()}")

    # 2) 越南语配音版.mp4（替换音轨为生成的越南语配音 + 若有字幕则烧录）
    has_vi_audio = vi_wav_path.exists() and vi_wav_path.stat().st_size > 100
    has_srt = srt_path is not None and srt_path.exists() and srt_path.stat().st_size > 10

    dub_cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source_video)]
    if has_vi_audio:
        dub_cmd.extend(["-i", str(vi_wav_path)])
    if duration_seconds and duration_seconds > 0:
        dub_cmd.extend(["-t", f"{duration_seconds:.2f}"])

    if has_srt and srt_path is not None:
        escaped_srt = _escape_ffmpeg_filter_path(srt_path)
        style = "Fontsize=9,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BackColour=&H90000000,BorderStyle=4,Outline=1,MarginL=16,MarginR=16,MarginV=48,Alignment=2"
        dub_cmd.extend(["-vf", f"subtitles=filename='{escaped_srt}':force_style='{style}'"])
        dub_cmd.extend(["-c:v", "libx264", "-preset", "veryfast", "-crf", "22"])
    else:
        dub_cmd.extend(["-c:v", "copy"])

    if has_vi_audio:
        dub_cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "128k", "-shortest"])
    else:
        dub_cmd.extend(["-c:a", "copy"])

    dub_cmd.extend(["-movflags", "+faststart", str(dubbed_out_mp4)])
    p2 = subprocess.run(dub_cmd, capture_output=True, text=True)
    if p2.returncode != 0:
        # 若环境 ffmpeg 未编译 libass (subtitles 滤镜不可用)，回退到无字幕烧录仅合越语配音
        logger.warning("字幕烧录失败，回退为纯净换配音轨合成: %s", p2.stderr.strip())
        fallback_cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source_video)]
        if has_vi_audio:
            fallback_cmd.extend(["-i", str(vi_wav_path)])
        if duration_seconds and duration_seconds > 0:
            fallback_cmd.extend(["-t", f"{duration_seconds:.2f}"])
        fallback_cmd.extend(["-c:v", "copy"])
        if has_vi_audio:
            fallback_cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "128k", "-shortest"])
        else:
            fallback_cmd.extend(["-c:a", "copy"])
        fallback_cmd.extend(["-movflags", "+faststart", str(dubbed_out_mp4)])
        p3 = subprocess.run(fallback_cmd, capture_output=True, text=True)
        if p3.returncode != 0:
            raise RuntimeError(f"合成越南语配音版视频失败: {p3.stderr.strip()}")

    return {
        "raw_video": str(raw_out_mp4),
        "dubbed_video": str(dubbed_out_mp4),
        "notes": [],
    }


async def wait_file_stable(path: Path, timeout_s: float = 15.0) -> bool:
    """等待 OBS 写完尾部元数据且文件大小稳定。"""
    deadline = time.time() + timeout_s
    last_size = -1
    stable_ticks = 0
    while time.time() < deadline:
        if path.exists():
            size = path.stat().st_size
            if size > 0 and size == last_size:
                stable_ticks += 1
                if stable_ticks >= 2:
                    return True
            else:
                stable_ticks = 0
            last_size = size
        await asyncio.sleep(0.5)
    return path.exists() and path.stat().st_size > 0


def find_newest_video_since(
    directory: Path, since_ts: float, exclude_paths: set[Path] | None = None
) -> Path | None:
    if not directory or not directory.exists():
        return None
    exclude_resolved = {p.resolve() for p in (exclude_paths or set()) if p}
    candidates: list[tuple[float, Path]] = []
    for p in directory.iterdir():
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
            continue
        if p.resolve() in exclude_resolved:
            continue
        stat = p.stat()
        if stat.st_mtime >= since_ts - 5.0 and stat.st_size > 1024:
            candidates.append((stat.st_mtime, p))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def open_folder_in_os(folder: Path) -> None:
    if not folder.exists():
        raise FileNotFoundError(f"目录不存在: {folder}")
    sys_name = platform.system()
    if sys_name == "Windows":
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys_name == "Darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


def _index_file(root_dir: Path) -> Path:
    return root_dir / ".archive_index.json"


def _append_archive_index(root_dir: Path, entry: dict[str, Any]) -> None:
    idx_path = _index_file(root_dir)
    records: list[dict[str, Any]] = []
    if idx_path.exists():
        try:
            records = json.loads(idx_path.read_text(encoding="utf-8"))
        except Exception:
            records = []
    records.insert(0, entry)
    idx_path.write_text(
        json.dumps(records[:100], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


class ArchiveSession:
    """
    管理单场直播的本地视频归档：
    - 用户可见的归档目录内默认只放成品视频 (.mp4)
    - 过程临时文件（如字幕/音频中间态）统一放到系统临时目录，归档完成后自动清理
    """

    def __init__(
        self,
        root_dir: Path,
        title: str,
        mode: str,
        save_srt_files: bool = False,
        save_audio_backup_wav: bool = False,
    ) -> None:
        self.root_dir = root_dir
        self.started_dt = datetime.now()
        self.started_ts = time.time()
        self.prefix = self.started_dt.strftime("%Y%m%d_%H%M")
        self.title = title.strip() or "瑞鹰越南语同传直播"
        self.mode = mode
        self.save_srt_files = save_srt_files
        self.save_audio_backup_wav = save_audio_backup_wav

        safe_title = sanitize_filename(self.title)
        self.session_dir = root_dir / f"{self.prefix}_{safe_title}"
        self._temp_dir = Path(tempfile.mkdtemp(prefix="ry_live_work_"))

        self.bilingual_srt_path = (
            self.session_dir / f"{self.prefix}_中越字幕.srt"
            if save_srt_files
            else self._temp_dir / "bilingual.srt"
        )
        self.vi_srt_path = (
            self.session_dir / f"{self.prefix}_纯越南语字幕.srt"
            if save_srt_files
            else self._temp_dir / "vi_only.srt"
        )
        self.zh_wav_path = (
            self.session_dir / f"{self.prefix}_中文原声备份.wav"
            if save_audio_backup_wav
            else self._temp_dir / "zh_audio.wav"
        )
        self.vi_wav_path = (
            self.session_dir / f"{self.prefix}_越南语配音备份.wav"
            if save_audio_backup_wav
            else self._temp_dir / "vi_audio.wav"
        )

        self.raw_video_mp4_path = self.session_dir / f"{self.prefix}_直播原视频.mp4"
        self.dubbed_video_mp4_path = self.session_dir / f"{self.prefix}_越南语配音版.mp4"

    def channel_work_paths(self, channel_id: str, channel_name: str, lang: str, multi_channel: bool) -> dict[str, Path]:
        lang_label = LANG_LABELS.get(lang, lang)
        safe_ch = sanitize_filename(channel_name)
        tag = f"{safe_ch}_{lang_label}" if multi_channel else lang_label
        srt_bi = (
            self.session_dir / f"{self.prefix}_{tag}_双语字幕.srt"
            if self.save_srt_files
            else self._temp_dir / f"{channel_id}_bilingual.srt"
        )
        srt_only = (
            self.session_dir / f"{self.prefix}_{tag}_字幕.srt"
            if self.save_srt_files
            else self._temp_dir / f"{channel_id}_only.srt"
        )
        wav_out = (
            self.session_dir / f"{self.prefix}_{tag}_配音备份.wav"
            if self.save_audio_backup_wav
            else self._temp_dir / f"{channel_id}_audio.wav"
        )
        mp4_out = self.session_dir / f"{self.prefix}_{tag}配音版.mp4"
        return {
            "bilingual_srt": srt_bi,
            "target_srt": srt_only,
            "audio_wav": wav_out,
            "dubbed_mp4": mp4_out,
        }

    async def finalize_videos(
        self,
        obs_main_output: str = "",
        obs_main_dir: str = "",
        obs_source_dir: str = "",
        auto_remux: bool = True,
        delete_mkv_after_remux: bool = False,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "dubbed_video": None,
            "raw_video": None,
            "notes": [],
        }

        main_src: Path | None = Path(obs_main_output) if obs_main_output else None
        if (main_src is None or not main_src.exists()) and obs_main_dir:
            main_src = find_newest_video_since(Path(obs_main_dir), self.started_ts)

        raw_src: Path | None = None
        if obs_source_dir:
            raw_src = find_newest_video_since(
                Path(obs_source_dir),
                self.started_ts,
                exclude_paths={main_src} if main_src else None,
            )

        if main_src and main_src.exists():
            await wait_file_stable(main_src)
            self.session_dir.mkdir(parents=True, exist_ok=True)
            if auto_remux:
                await asyncio.to_thread(remux_to_mp4, main_src, self.dubbed_video_mp4_path)
                result["dubbed_video"] = str(self.dubbed_video_mp4_path)
                if delete_mkv_after_remux and main_src.suffix.lower() != ".mp4":
                    try:
                        main_src.unlink()
                    except Exception as exc:
                        result["notes"].append(f"清理临时文件失败({main_src.name}): {exc}")
            else:
                target = self.session_dir / f"{self.prefix}_越南语配音版{main_src.suffix}"
                shutil.copy2(main_src, target)
                result["dubbed_video"] = str(target)
        elif obs_main_output or obs_main_dir:
            result["notes"].append("未找到 OBS 主录制视频文件，请检查 OBS 录像路径配置。")

        if raw_src and raw_src.exists():
            await wait_file_stable(raw_src)
            self.session_dir.mkdir(parents=True, exist_ok=True)
            if auto_remux:
                await asyncio.to_thread(remux_to_mp4, raw_src, self.raw_video_mp4_path)
                result["raw_video"] = str(self.raw_video_mp4_path)
                if delete_mkv_after_remux and raw_src.suffix.lower() != ".mp4":
                    try:
                        raw_src.unlink()
                    except Exception as exc:
                        result["notes"].append(f"清理临时文件失败({raw_src.name}): {exc}")
            else:
                target = self.session_dir / f"{self.prefix}_直播原视频{raw_src.suffix}"
                shutil.copy2(raw_src, target)
                result["raw_video"] = str(target)
        elif obs_source_dir:
            result["notes"].append("未检测到 OBS 原视频录像，请确认已启用 Source Record 插件。")

        return result

    async def finalize_sim_videos(
        self,
        source_media_path: Path,
        sent_seconds: float,
        channel_outputs: list[dict[str, Path]] | None = None,
    ) -> dict[str, Any]:
        if source_media_path.suffix.lower() not in VIDEO_EXTS:
            return {"raw_video": None, "dubbed_videos": [], "notes": []}
        self.session_dir.mkdir(parents=True, exist_ok=True)
        dur = sent_seconds if sent_seconds > 1.0 else None

        if not channel_outputs:
            return await asyncio.to_thread(
                compose_sim_videos,
                source_media_path,
                self.vi_wav_path,
                self.vi_srt_path,
                self.raw_video_mp4_path,
                self.dubbed_video_mp4_path,
                dur,
            )

        dubbed_list: list[str] = []
        raw_done = False
        for ch_paths in channel_outputs:
            res = await asyncio.to_thread(
                compose_sim_videos,
                source_media_path,
                ch_paths["audio_wav"],
                ch_paths["target_srt"],
                self.raw_video_mp4_path if not raw_done else (self._temp_dir / "skip_raw.mp4"),
                ch_paths["dubbed_mp4"],
                dur,
            )
            raw_done = True
            if res.get("dubbed_video"):
                dubbed_list.append(str(res["dubbed_video"]))
        return {
            "raw_video": str(self.raw_video_mp4_path),
            "dubbed_video": dubbed_list[0] if dubbed_list else None,
            "dubbed_videos": dubbed_list,
            "notes": [],
        }

    def commit_and_cleanup(
        self,
        usage: dict[str, Any],
        subtitle_count: int,
        video_result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """
        清理过程临时文件；如果本场确实产出了视频（或用户开启的归档文件），登记到隐藏索引中；
        如果目录为空（例如未接 OBS 的纯直播/测试），不留空文件夹。
        """
        shutil.rmtree(self._temp_dir, ignore_errors=True)

        if not self.session_dir.exists():
            return None

        files = [
            {"name": p.name, "path": str(p), "size_bytes": p.stat().st_size}
            for p in sorted(self.session_dir.iterdir())
            if p.is_file() and not p.name.startswith(".")
        ]
        if not files:
            try:
                self.session_dir.rmdir()
            except Exception:
                pass
            return None

        entry = {
            "title": self.title,
            "mode": self.mode,
            "prefix": self.prefix,
            "session_dir": str(self.session_dir),
            "started_at": self.started_dt.isoformat(timespec="seconds"),
            "ended_at": datetime.now().isoformat(timespec="seconds"),
            "duration_seconds": round(time.time() - self.started_ts, 1),
            "subtitle_count": subtitle_count,
            "usage": usage,
            "video_archive": video_result,
            "files": files,
        }
        _append_archive_index(self.root_dir, entry)
        return entry

    def cleanup_temp(self) -> None:
        shutil.rmtree(self._temp_dir, ignore_errors=True)


def list_archived_sessions(root_dir: Path, limit: int = 30) -> list[dict[str, Any]]:
    if not root_dir.exists():
        return []

    indexed_map: dict[str, dict[str, Any]] = {}
    idx_path = _index_file(root_dir)
    if idx_path.exists():
        try:
            for item in json.loads(idx_path.read_text(encoding="utf-8")):
                sdir = item.get("session_dir")
                if sdir:
                    indexed_map[str(Path(sdir).resolve())] = item
        except Exception:
            pass

    items: list[dict[str, Any]] = []
    for d in sorted(root_dir.iterdir(), reverse=True):
        if not d.is_dir() or d.name.startswith("."):
            continue
        files = [
            {"name": p.name, "path": str(p), "size_bytes": p.stat().st_size}
            for p in sorted(d.iterdir())
            if p.is_file() and not p.name.startswith(".")
        ]
        if not files:
            continue
        meta = indexed_map.get(str(d.resolve()))
        if meta:
            items.append({**meta, "files": files})
        else:
            items.append(
                {
                    "title": d.name,
                    "mode": "live",
                    "session_dir": str(d),
                    "started_at": "",
                    "ended_at": "",
                    "duration_seconds": 0,
                    "subtitle_count": 0,
                    "usage": {},
                    "files": files,
                }
            )
        if len(items) >= limit:
            break
    return items
