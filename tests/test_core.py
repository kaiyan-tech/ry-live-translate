from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from src.archive_manager import ArchiveSession, remux_to_mp4, sanitize_filename
from src.bailian_client import UsageStats, build_session_update_payload
from src.config import AppSettings, ChannelConfig, NetworkSettings, load_glossary
from src.network_diag import resolve_ws_connect_kwargs
from src.obs_controller import compute_obs_v5_auth
from src.server import app
from src.srt_writer import SrtWriter, format_srt_timestamp


def test_srt_writer_and_timestamps(tmp_path: Path) -> None:
    assert format_srt_timestamp(0.0) == "00:00:00,000"
    assert format_srt_timestamp(65.432) == "00:01:05,432"
    assert format_srt_timestamp(3661.005) == "01:01:01,005"

    bi = tmp_path / "bi.srt"
    vi = tmp_path / "vi.srt"
    writer = SrtWriter(bi, vi)
    e1 = writer.append(0.5, 4.2, "Xin chào nhà máy nhuộm", "各位染厂老板大家好", speaker_id=1)
    e2 = writer.append(4.5, 8.0, "Nhựa silicone hữu cơ", "有机硅树脂", speaker_id=2)
    assert e1.index == 1 and e2.index == 2

    bi_text = bi.read_text(encoding="utf-8-sig")
    vi_text = vi.read_text(encoding="utf-8-sig")
    assert "00:00:00,500 --> 00:00:04,200" in bi_text
    assert "各位染厂老板大家好" in bi_text
    assert "各位染厂老板大家好" not in vi_text
    assert "Nhựa silicone hữu cơ" in vi_text


def test_session_update_payload_voice_modes() -> None:
    settings = AppSettings(voice_mode="clone_always", target_language="vi")
    payload = build_session_update_payload(settings, {"有机硅树脂": "nhựa silicone hữu cơ"})
    s = payload["session"]
    assert s["enable_voice_clone"] is True
    assert s["voice_clone_options"]["frequency"] == "always"
    assert s["voice"] == "default"
    assert s["translation"]["language"] == "vi"
    assert s["translation"]["corpus"]["phrases"]["有机硅树脂"] == "nhựa silicone hữu cơ"

    fixed_settings = AppSettings(voice_mode="fixed", fixed_voice="Tina")
    payload2 = build_session_update_payload(fixed_settings, {})
    assert payload2["session"]["enable_voice_clone"] is False
    assert payload2["session"]["voice"] == "Tina"


def test_usage_stats_across_reconnects() -> None:
    u = UsageStats()
    u.update_from_response_usage(
        {"input_tokens_details": {"audio_tokens": 1000, "text_tokens": 200}, "output_tokens_details": {"audio_tokens": 2000, "text_tokens": 500}}
    )
    assert u.input_audio_tokens == 1000
    assert u.output_audio_tokens == 2000
    u.on_reconnect()
    u.update_from_response_usage(
        {"input_tokens_details": {"audio_tokens": 500, "text_tokens": 200}, "output_tokens_details": {"audio_tokens": 1000, "text_tokens": 300}}
    )
    assert u.input_audio_tokens == 1500
    assert u.output_audio_tokens == 3000
    assert u.output_text_tokens == 800
    assert u.estimated_cost_cny > 0


def test_obs_auth_hash() -> None:
    token = compute_obs_v5_auth("supersecretpassword", "lM1G2345", "challenge123")
    assert isinstance(token, str) and len(token) == 44


def test_ffmpeg_lossless_remux_mkv_to_mp4(tmp_path: Path) -> None:
    src_mkv = tmp_path / "sample.mkv"
    dst_mp4 = tmp_path / "out.mp4"
    # 用 ffmpeg 生成一个 1 秒的测试 .mkv
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=blue:s=360x640:d=1",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
            "-t", "1", "-c:v", "libx264", "-c:a", "aac", str(src_mkv),
        ],
        check=True,
    )
    out = remux_to_mp4(src_mkv, dst_mp4)
    assert out.exists() and out.stat().st_size > 1000
    assert sanitize_filename("测试/直播:名称*") == "测试_直播_名称_"


def test_fastapi_routes_and_archive_session(tmp_path: Path) -> None:
    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True

    r_sub = client.get("/subtitle")
    assert r_sub.status_code == 200
    assert "瑞鹰实时翻译字幕层" in r_sub.text

    r_dash = client.get("/")
    assert r_dash.status_code == 200
    assert "瑞鹰多平台直播实时同传" in r_dash.text

    r_gloss_vi = client.get("/api/glossary?lang=vi")
    assert r_gloss_vi.status_code == 200
    assert "有机硅树脂" in r_gloss_vi.json()["phrases"]

    r_gloss_en = client.get("/api/glossary?lang=en")
    assert r_gloss_en.status_code == 200
    assert r_gloss_en.json()["phrases"]["有机硅树脂"] == "organic silicone resin"

    arch = ArchiveSession(tmp_path, title="测试场次", mode="live")
    # 未产生视频文件时，commit_and_cleanup 应自动清理不留空文件夹
    assert arch.commit_and_cleanup(usage={}, subtitle_count=0, video_result={}) is None
    assert not arch.session_dir.exists()

    # 产生视频文件时，目录里只保留成品 .mp4，不留任何 wav/srt/json
    arch2 = ArchiveSession(tmp_path, title="双视频测试", mode="live")
    arch2.session_dir.mkdir(parents=True, exist_ok=True)
    arch2.raw_video_mp4_path.write_bytes(b"fake-mp4-raw")
    arch2.dubbed_video_mp4_path.write_bytes(b"fake-mp4-dub")
    entry = arch2.commit_and_cleanup(usage={"estimated_cost_cny": 0.12}, subtitle_count=3, video_result={})
    assert entry is not None and len(entry["files"]) == 2
    names = sorted(p.name for p in arch2.session_dir.iterdir())
    assert all(n.endswith(".mp4") for n in names)


def test_dual_channel_and_network_proxy_kwargs() -> None:
    s = AppSettings(
        channels=[
            ChannelConfig(id="ch1", name="微信视频号", enabled=True, language="en"),
            ChannelConfig(id="ch2", name="TikTok", enabled=True, language="vi"),
        ]
    )
    active = s.active_translation_channels()
    assert len(active) == 2
    assert active[0].language == "en" and active[1].language == "vi"
    assert len(load_glossary("en")["phrases"]) >= 70
    assert len(load_glossary("vi")["phrases"]) >= 70

    kw_direct = resolve_ws_connect_kwargs(NetworkSettings(proxy_mode="direct", prefer_ipv4=True))
    assert kw_direct["proxy"] is None
    assert "family" in kw_direct

    kw_manual = resolve_ws_connect_kwargs(
        NetworkSettings(proxy_mode="manual", proxy_url="socks5://127.0.0.1:1080", prefer_ipv4=False)
    )
    assert kw_manual["proxy"] == "socks5://127.0.0.1:1080"
    assert "family" not in kw_manual
