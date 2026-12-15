from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import threading
import wave
from collections import deque
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .config import find_ffmpeg

logger = logging.getLogger("ry.audio")

try:
    import sounddevice as sd
except Exception as exc:  # pragma: no cover - headless fallback
    sd = None
    logger.warning("sounddevice 不可用，音频设备采集/播放将回退到静音模式: %s", exc)

INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
CHUNK_MS = 100
INPUT_CHUNK_SAMPLES = INPUT_SAMPLE_RATE * CHUNK_MS // 1000  # 1600 samples = 3200 bytes


def list_audio_devices() -> dict[str, Any]:
    if sd is None:
        return {"inputs": [], "outputs": [], "default_input": None, "default_output": None}
    try:
        devices = sd.query_devices()
        default_in, default_out = sd.default.device
    except Exception as exc:
        logger.warning("枚举音频设备失败: %s", exc)
        return {"inputs": [], "outputs": [], "default_input": None, "default_output": None}

    inputs = []
    outputs = []
    virtual_keywords = ("cable", "vb-audio", "voicemeeter", "blackhole", "virtual")

    for idx, dev in enumerate(devices):
        name = str(dev.get("name", ""))
        lower = name.lower()
        is_virtual = any(kw in lower for kw in virtual_keywords)
        if dev.get("max_input_channels", 0) > 0:
            inputs.append(
                {
                    "index": idx,
                    "name": name,
                    "channels": int(dev["max_input_channels"]),
                    "default_samplerate": int(dev.get("default_samplerate", 48000)),
                    "is_default": idx == default_in,
                    "is_virtual": is_virtual,
                }
            )
        if dev.get("max_output_channels", 0) > 0:
            outputs.append(
                {
                    "index": idx,
                    "name": name,
                    "channels": int(dev["max_output_channels"]),
                    "default_samplerate": int(dev.get("default_samplerate", 48000)),
                    "is_default": idx == default_out,
                    "is_virtual": is_virtual,
                }
            )

    return {
        "inputs": inputs,
        "outputs": outputs,
        "default_input": int(default_in) if isinstance(default_in, (int, np.integer)) and default_in >= 0 else None,
        "default_output": int(default_out) if isinstance(default_out, (int, np.integer)) and default_out >= 0 else None,
    }


def compute_pcm_level(pcm_bytes: bytes) -> float:
    """计算 16-bit PCM 归一化音量电平 (0.0 ~ 1.0)，用于控制台试音表。"""
    if not pcm_bytes:
        return 0.0
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    if samples.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(samples * samples)))
    return min(1.0, rms / 10000.0)


def _resample_int16(samples: np.ndarray, target_len: int) -> np.ndarray:
    if target_len <= 0 or samples.size == 0:
        return np.zeros(0, dtype=np.int16)
    if samples.size == target_len:
        return samples
    old_idx = np.linspace(0.0, samples.size - 1, num=samples.size, dtype=np.float32)
    new_idx = np.linspace(0.0, samples.size - 1, num=target_len, dtype=np.float32)
    resampled = np.interp(new_idx, old_idx, samples.astype(np.float32))
    return np.clip(resampled, -32768, 32767).astype(np.int16)


class WavSink:
    """线程安全的 WAV 实时落盘器（用于本地备份中文原声和越语配音）。"""

    def __init__(self, path: Path, sample_rate: int) -> None:
        self.path = path
        self.sample_rate = sample_rate
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._wf = wave.open(str(self.path), "wb")
        self._wf.setnchannels(1)
        self._wf.setsampwidth(2)
        self._wf.setframerate(sample_rate)
        self._closed = False
        self.bytes_written = 0

    def write(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        with self._lock:
            if not self._closed:
                self._wf.writeframes(pcm_bytes)
                self.bytes_written += len(pcm_bytes)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._wf.close()
                self._closed = True


class CatchupAudioPlayer:
    """
    24kHz 越南语实时配音输出引擎：
    - 持续向虚拟声卡 / 扬声器输出平滑 PCM，无数据时补静音防爆音；
    - 缓冲区积压时自动裁掉句间静音，重度积压时温和提速追赶，避免长直播延迟滚雪球；
    - 同步支持将越语配音落盘为 .wav 备份。
    """

    def __init__(
        self,
        device_index: int | None = None,
        sample_rate: int = OUTPUT_SAMPLE_RATE,
        catchup_enabled: bool = True,
        max_queue_ms_before_trim: int = 1200,
        max_queue_ms_before_speedup: int = 3200,
        play_to_device: bool = True,
        wav_path: Path | None = None,
    ) -> None:
        self.device_index = device_index
        self.sample_rate = sample_rate
        self.catchup_enabled = catchup_enabled
        self.max_queue_ms_before_trim = max_queue_ms_before_trim
        self.max_queue_ms_before_speedup = max_queue_ms_before_speedup
        self.play_to_device = play_to_device

        self._lock = threading.Lock()
        self._chunks: deque[np.ndarray] = deque()
        self._queued_samples = 0
        self._stream: Any = None
        self._running = False
        self._wav = WavSink(wav_path, sample_rate) if wav_path else None
        self.output_level: float = 0.0
        self.trimmed_ms_total: float = 0.0
        self.total_received_samples: int = 0
        self.total_emitted_samples: int = 0
        self._device_error: str | None = None

    @property
    def processed_seconds(self) -> float:
        """已送入最终越语配音流（含 .wav 归档）的精确累计秒数，用作字幕对齐时钟。"""
        with self._lock:
            return round(self.total_emitted_samples / self.sample_rate, 3)

    @property
    def queued_ms(self) -> float:
        with self._lock:
            return round(self._queued_samples * 1000.0 / self.sample_rate, 1)

    @property
    def device_error(self) -> str | None:
        return self._device_error

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        if not self.play_to_device or sd is None:
            return
        try:
            self._stream = sd.OutputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=960,  # 40ms
                device=self.device_index,
                callback=self._audio_callback,
            )
            self._stream.start()
            logger.info("越语音频输出已启动 (device=%s, %dHz)", self.device_index, self.sample_rate)
        except Exception as exc:
            self._device_error = str(exc)
            logger.error("打开音频输出设备失败 (device=%s): %s", self.device_index, exc)

    def push_pcm(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        valid_len = (len(pcm_bytes) // 2) * 2
        if valid_len == 0:
            return
        arr = np.frombuffer(pcm_bytes[:valid_len], dtype=np.int16).copy()
        self.total_received_samples += arr.size

        with self._lock:
            # 统一裁掉超过 160ms 的多余句间死静音，避免越语配音越拖越慢、滞后画面
            if self.catchup_enabled:
                arr = self._compress_silence(arr)
            q_ms = self._queued_samples * 1000.0 / self.sample_rate
            if self.catchup_enabled and q_ms > self.max_queue_ms_before_speedup and arr.size > 480:
                target = int(arr.size / 1.12)
                arr = _resample_int16(arr, target)

            if arr.size == 0:
                return

            self.total_emitted_samples += arr.size
            if self._wav is not None:
                self._wav.write(arr.tobytes())

            if not self.play_to_device or self._stream is None:
                self.output_level = compute_pcm_level(arr.tobytes())
                return

            self._chunks.append(arr)
            self._queued_samples += arr.size

    def _compress_silence(self, arr: np.ndarray) -> np.ndarray:
        """按 40ms 帧检测并裁掉连续死静音（最多保留 160ms 自然停顿），保持语速紧凑不拖延。"""
        frame = int(self.sample_rate * 0.04)  # 960 samples
        if arr.size < frame * 2:
            return arr
        kept = []
        silent_streak = 0
        dropped_samples = 0
        for start in range(0, arr.size, frame):
            seg = arr[start : start + frame]
            rms = float(np.sqrt(np.mean(seg.astype(np.float32) ** 2))) if seg.size else 0.0
            if rms < 180.0:
                silent_streak += 1
                if silent_streak <= 4:
                    kept.append(seg)
                else:
                    dropped_samples += seg.size
            else:
                silent_streak = 0
                kept.append(seg)
        if dropped_samples > 0:
            self.trimmed_ms_total += dropped_samples * 1000.0 / self.sample_rate
        return np.concatenate(kept) if kept else np.zeros(0, dtype=np.int16)

    def _audio_callback(self, outdata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        if status:
            logger.debug("输出声卡状态提示: %s", status)
        buf = np.zeros(frames, dtype=np.int16)
        filled = 0
        with self._lock:
            while filled < frames and self._chunks:
                head = self._chunks[0]
                need = frames - filled
                if head.size <= need:
                    buf[filled : filled + head.size] = head
                    filled += head.size
                    self._queued_samples -= head.size
                    self._chunks.popleft()
                else:
                    buf[filled:] = head[:need]
                    self._chunks[0] = head[need:]
                    self._queued_samples -= need
                    filled = frames
        outdata[:, 0] = buf
        self.output_level = compute_pcm_level(buf.tobytes())

    def stop(self) -> None:
        self._running = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        with self._lock:
            self._chunks.clear()
            self._queued_samples = 0
        if self._wav is not None:
            self._wav.close()
            self._wav = None
        self.output_level = 0.0


class MicAudioSource:
    """物理麦克风 16kHz 16-bit 单声道实时采集器。"""

    def __init__(
        self,
        device_index: int | None,
        on_chunk: Callable[[bytes], None],
        loop: asyncio.AbstractEventLoop,
        wav_path: Path | None = None,
    ) -> None:
        self.device_index = device_index
        self.on_chunk = on_chunk
        self.loop = loop
        self._stream: Any = None
        self._wav = WavSink(wav_path, INPUT_SAMPLE_RATE) if wav_path else None
        self.input_level: float = 0.0
        self._running = False

    def start(self) -> None:
        if sd is None:
            raise RuntimeError("当前环境未安装或无法加载 sounddevice 音频库。")
        if self._running:
            return
        self._running = True
        self._stream = sd.InputStream(
            samplerate=INPUT_SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=INPUT_CHUNK_SAMPLES,
            device=self.device_index,
            callback=self._callback,
        )
        self._stream.start()
        logger.info("麦克风实时采集已启动 (device=%s, 16kHz)", self.device_index)

    def _callback(self, indata: np.ndarray, frames: int, time_info: Any, status: Any) -> None:
        if not self._running:
            return
        pcm_bytes = indata[:, 0].astype(np.int16).tobytes()
        self.input_level = compute_pcm_level(pcm_bytes)
        if self._wav is not None:
            self._wav.write(pcm_bytes)
        self.loop.call_soon_threadsafe(self.on_chunk, pcm_bytes)

    def stop(self) -> None:
        self._running = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._wav is not None:
            self._wav.close()
            self._wav = None
        self.input_level = 0.0


class FileAudioSource:
    """
    离线音视频文件模拟推流器：
    通过 FFmpeg 解码任意 .mp4/.wav/.mp3/.m4a 为 16kHz PCM，
    按实时 1x 节奏推送给同传引擎，用于离线术语校准与闭环演练。
    """

    def __init__(
        self,
        media_path: Path,
        on_chunk: Callable[[bytes], None],
        max_seconds: float | None = None,
        realtime_pacing: bool = True,
        wav_path: Path | None = None,
        on_eof: Callable[[], None] | None = None,
    ) -> None:
        self.media_path = media_path
        self.on_chunk = on_chunk
        self.max_seconds = max_seconds
        self.realtime_pacing = realtime_pacing
        self.on_eof = on_eof
        self._wav = WavSink(wav_path, INPUT_SAMPLE_RATE) if wav_path else None
        self._task: asyncio.Task[None] | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._stop_event = asyncio.Event()
        self.input_level: float = 0.0
        self.sent_seconds: float = 0.0

    def start(self) -> None:
        if not self.media_path.exists():
            raise FileNotFoundError(f"测试音视频文件不存在: {self.media_path}")
        if find_ffmpeg() is None:
            raise RuntimeError("未找到内置或系统 ffmpeg，无法解码离线音视频文件。")
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        ffmpeg_bin = find_ffmpeg() or "ffmpeg"
        cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-i", str(self.media_path)]
        if self.max_seconds and self.max_seconds > 0:
            cmd.extend(["-t", str(self.max_seconds)])
        cmd.extend(["-ar", str(INPUT_SAMPLE_RATE), "-ac", "1", "-f", "s16le", "pipe:1"])

        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        chunk_bytes = INPUT_CHUNK_SAMPLES * 2  # 3200 bytes = 100ms
        try:
            assert self._proc.stdout is not None
            while not self._stop_event.is_set():
                data = await asyncio.to_thread(self._proc.stdout.read, chunk_bytes)
                if not data:
                    break
                self.input_level = compute_pcm_level(data)
                self.sent_seconds += len(data) / (INPUT_SAMPLE_RATE * 2)
                if self._wav is not None:
                    self._wav.write(data)
                self.on_chunk(data)
                if self.realtime_pacing:
                    await asyncio.sleep(CHUNK_MS / 1000.0)

            # 文件结束补 2 秒静音让服务端 VAD 干净收尾
            if not self._stop_event.is_set():
                silence = b"\x00" * chunk_bytes
                for _ in range(20):
                    if self._stop_event.is_set():
                        break
                    self.input_level = 0.0
                    self.on_chunk(silence)
                    if self.realtime_pacing:
                        await asyncio.sleep(CHUNK_MS / 1000.0)
                if self.on_eof is not None:
                    self.on_eof()
        finally:
            self._cleanup_proc()

    def _cleanup_proc(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._wav is not None:
            self._wav.close()
            self._wav = None
        self.input_level = 0.0

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3)
            except Exception:
                self._task.cancel()
            self._task = None
        self._cleanup_proc()
