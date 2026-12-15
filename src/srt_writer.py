from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


def format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


@dataclass
class SrtEntry:
    index: int
    start_s: float
    end_s: float
    vi: str
    zh: str
    speaker_id: int = 1


class SrtWriter:
    """
    实时追加写入两份标准 .srt 文件（UTF-8 with BOM，兼容 Windows 剪映/Premiere/记事本）：
    1. 中越双语字幕.srt
    2. 纯越南语字幕.srt
    """

    def __init__(self, bilingual_path: Path, vi_only_path: Path) -> None:
        self.bilingual_path = bilingual_path
        self.vi_only_path = vi_only_path
        self.entries: list[SrtEntry] = []
        self.bilingual_path.parent.mkdir(parents=True, exist_ok=True)
        # 写入 UTF-8 BOM 头部，确保 Windows 下双击打开不乱码
        self.bilingual_path.write_text("\ufeff", encoding="utf-8")
        self.vi_only_path.write_text("\ufeff", encoding="utf-8")

    def append(self, start_s: float, end_s: float, vi: str, zh: str, speaker_id: int = 1) -> SrtEntry:
        vi_clean = (vi or "").strip()
        zh_clean = (zh or "").strip()
        if end_s <= start_s:
            end_s = start_s + 1.5
        entry = SrtEntry(
            index=len(self.entries) + 1,
            start_s=start_s,
            end_s=end_s,
            vi=vi_clean,
            zh=zh_clean,
            speaker_id=speaker_id,
        )
        self.entries.append(entry)

        ts_line = f"{format_srt_timestamp(entry.start_s)} --> {format_srt_timestamp(entry.end_s)}"
        bi_lines = [str(entry.index), ts_line]
        if entry.vi:
            bi_lines.append(entry.vi)
        if entry.zh:
            bi_lines.append(entry.zh)
        bi_block = "\n".join(bi_lines) + "\n\n"

        with self.bilingual_path.open("a", encoding="utf-8") as f:
            f.write(bi_block)

        vi_text = entry.vi or entry.zh
        vi_block = f"{entry.index}\n{ts_line}\n{vi_text}\n\n"
        with self.vi_only_path.open("a", encoding="utf-8") as f:
            f.write(vi_block)

        return entry
