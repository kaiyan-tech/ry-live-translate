from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


def _split_caption_chunks(text: str, max_chars: int = 58) -> list[str]:
    """将长句按标点/词边界拆分为适合直播屏显的短句（每条约 1~2 行）。"""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]
    # 先按句末标点切分
    sentences = [s.strip() for s in re.split(r"(?<=[.!?。！？])\s+", clean) if s.strip()]
    chunks: list[str] = []
    for sent in sentences:
        if len(sent) <= max_chars:
            chunks.append(sent)
            continue
        words = sent.split(" ")
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip() if cur else w
            if len(cand) <= max_chars:
                cur = cand
            else:
                if cur:
                    chunks.append(cur)
                cur = w
        if cur:
            chunks.append(cur)
    return chunks or [clean]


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

        vi_chunks = _split_caption_chunks(vi_clean, max_chars=56) or [zh_clean]
        zh_chunks = _split_caption_chunks(zh_clean, max_chars=28) if zh_clean else []
        total_span = max(1.0, end_s - start_s)
        total_chars = sum(max(1, len(c)) for c in vi_chunks)

        cur_t = start_s
        last_entry: SrtEntry | None = None
        for idx_c, v_part in enumerate(vi_chunks):
            frac = max(1, len(v_part)) / total_chars
            next_t = end_s if idx_c == len(vi_chunks) - 1 else min(end_s, cur_t + total_span * frac)
            z_part = zh_chunks[idx_c] if idx_c < len(zh_chunks) else (zh_clean if len(vi_chunks) == 1 else "")

            entry = SrtEntry(
                index=len(self.entries) + 1,
                start_s=cur_t,
                end_s=max(cur_t + 0.4, next_t),
                vi=v_part,
                zh=z_part,
                speaker_id=speaker_id,
            )
            self.entries.append(entry)
            last_entry = entry
            cur_t = next_t

            ts_line = f"{format_srt_timestamp(entry.start_s)} --> {format_srt_timestamp(entry.end_s)}"
            bi_lines = [str(entry.index), ts_line]
            if entry.vi:
                bi_lines.append(entry.vi)
            if entry.zh:
                bi_lines.append(entry.zh)
            with self.bilingual_path.open("a", encoding="utf-8") as f:
                f.write("\n".join(bi_lines) + "\n\n")

            vi_text = entry.vi or entry.zh
            with self.vi_only_path.open("a", encoding="utf-8") as f:
                f.write(f"{entry.index}\n{ts_line}\n{vi_text}\n\n")

        assert last_entry is not None
        return last_entry
