from __future__ import annotations

import json
import os
import platform
import shutil
import sys
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """只读资源目录：源码态为项目根目录，PyInstaller 打包态为 _MEIPASS。"""
    if is_frozen() and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """
    可写数据目录（保存 .env、settings.json、glossary.json、recordings/、logs/）：
    - 源码态：项目根目录
    - Windows 绿色包：.exe 同级目录（真正便携，拷走即用；若无写权限则回退到用户文档目录）
    - macOS .app：统一使用 ~/Documents/瑞鹰直播越南语同传（兼容拖入 /Applications 只读目录与 Gatekeeper Translocation）
    """
    override = os.getenv("RY_DATA_DIR", "").strip()
    if override:
        p = Path(override).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    if not is_frozen():
        return Path(__file__).resolve().parent.parent

    if platform.system() == "Darwin":
        p = Path.home() / "Documents" / "瑞鹰直播越南语同传"
        p.mkdir(parents=True, exist_ok=True)
        return p

    # Windows / Linux 绿色包优先使用可执行文件同级目录
    exe_dir = Path(sys.executable).resolve().parent
    try:
        probe = exe_dir / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return exe_dir
    except Exception:
        p = Path.home() / "Documents" / "瑞鹰直播越南语同传"
        p.mkdir(parents=True, exist_ok=True)
        return p


BUNDLE_DIR = get_bundle_dir()
DATA_DIR = get_data_dir()
PROJECT_ROOT = BUNDLE_DIR  # 兼容既有引用
CONFIG_DIR = DATA_DIR / "config"
SETTINGS_PATH = CONFIG_DIR / "settings.json"
GLOSSARY_PATH = CONFIG_DIR / "glossary.json"
ENV_PATH = DATA_DIR / ".env"
LOGS_DIR = DATA_DIR / "logs"

DEFAULT_CONFIG_DIR = BUNDLE_DIR / "config"


def _bootstrap_data_files() -> None:
    """首次运行绿色包/安装包时，将内置默认词库和配置复制到可写数据目录。"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    for fname in ("glossary.json", "settings.json"):
        target = CONFIG_DIR / fname
        default_src = DEFAULT_CONFIG_DIR / fname
        if not target.exists() and default_src.exists():
            shutil.copy2(default_src, target)


_bootstrap_data_files()
load_dotenv(ENV_PATH, override=False)


def find_ffmpeg() -> str | None:
    """优先使用随绿包/安装包内置的 ffmpeg，其次回退到系统 PATH。"""
    exe_name = "ffmpeg.exe" if platform.system() == "Windows" else "ffmpeg"
    candidates = [
        BUNDLE_DIR / "bin" / exe_name,
        DATA_DIR / "bin" / exe_name,
        Path(sys.executable).resolve().parent / "bin" / exe_name,
    ]
    for c in candidates:
        if c.exists() and c.is_file():
            return str(c)
    return shutil.which("ffmpeg")


class SubtitleSettings(BaseModel):
    mode: Literal["bilingual", "vi_only"] = "bilingual"
    layout: Literal["vertical_9_16", "horizontal_16_9"] = "vertical_9_16"
    show_speaker_badge: bool = True
    font_size_vi: int = Field(default=34, ge=16, le=72)
    font_size_zh: int = Field(default=22, ge=12, le=54)
    bottom_margin_px: int = Field(default=240, ge=0, le=900)
    max_lines: int = Field(default=3, ge=1, le=6)
    bg_opacity: float = Field(default=0.72, ge=0.0, le=1.0)
    text_color_vi: str = "#FFFFFF"
    text_color_zh: str = "#FFE082"


class ObsSettings(BaseModel):
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=4455, ge=1, le=65535)
    password: str = ""
    control_stream: bool = False
    source_record_dir: str = ""
    main_record_dir: str = ""
    auto_remux_to_mp4: bool = True
    delete_mkv_after_remux: bool = False


class ArchiveSettings(BaseModel):
    root_dir: str = "./recordings"
    save_srt_files: bool = False
    save_audio_backup_wav: bool = False


class AppSettings(BaseModel):
    target_language: str = "vi"
    voice_mode: Literal["clone_always", "clone_once", "fixed"] = "clone_always"
    fixed_voice: str = "Tina"
    speaker_detection_threshold: float = Field(default=0.5, ge=0.1, le=0.95)
    silence_duration_ms: int = Field(default=1500, ge=400, le=5000)
    input_device: int | None = None
    output_device: int | None = None
    audio_catchup_enabled: bool = True
    max_queue_ms_before_trim: int = Field(default=1200, ge=300, le=10000)
    max_queue_ms_before_speedup: int = Field(default=3200, ge=800, le=20000)
    subtitle: SubtitleSettings = Field(default_factory=SubtitleSettings)
    obs: ObsSettings = Field(default_factory=ObsSettings)
    archive: ArchiveSettings = Field(default_factory=ArchiveSettings)


class EnvConfig(BaseModel):
    api_key: str
    workspace_id: str
    model: str
    region: str
    app_host: str
    app_port: int
    archive_root: str
    obs_host: str
    obs_port: int
    obs_password: str

    @property
    def ws_url(self) -> str:
        if self.workspace_id:
            if self.region == "ap-southeast-1":
                host = f"{self.workspace_id}.ap-southeast-1.maas.aliyuncs.com"
            else:
                host = f"{self.workspace_id}.cn-beijing.maas.aliyuncs.com"
            return f"wss://{host}/api-ws/v1/realtime?model={self.model}"
        return f"wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={self.model}"

    @property
    def api_key_masked(self) -> str:
        if not self.api_key:
            return ""
        if len(self.api_key) <= 10:
            return "***"
        return f"{self.api_key[:6]}****{self.api_key[-4:]}"


def load_env_config() -> EnvConfig:
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=True)
    return EnvConfig(
        api_key=os.getenv("DASHSCOPE_API_KEY", "").strip(),
        workspace_id=os.getenv("DASHSCOPE_WORKSPACE_ID", "").strip(),
        model=os.getenv("BAILIAN_MODEL", "qwen3.8-livetranslate-flash-realtime").strip(),
        region=os.getenv("BAILIAN_REGION", "cn-beijing").strip(),
        app_host=os.getenv("APP_HOST", "127.0.0.1").strip(),
        app_port=int(os.getenv("APP_PORT", "8088")),
        archive_root=os.getenv("ARCHIVE_ROOT", "./recordings").strip(),
        obs_host=os.getenv("OBS_HOST", "127.0.0.1").strip(),
        obs_port=int(os.getenv("OBS_PORT", "4455")),
        obs_password=os.getenv("OBS_PASSWORD", "").strip(),
    )


def save_api_credentials(api_key: str, workspace_id: str | None = None) -> EnvConfig:
    """在页面手填 API-Key 时安全写入 DATA_DIR/.env 并热生效。"""
    current = load_env_config()
    new_key = api_key.strip() if api_key.strip() else current.api_key
    new_ws = workspace_id.strip() if workspace_id is not None else current.workspace_id
    lines = [
        f"DASHSCOPE_API_KEY={new_key}",
        f"DASHSCOPE_WORKSPACE_ID={new_ws}",
        f"BAILIAN_MODEL={current.model}",
        f"BAILIAN_REGION={current.region}",
        f"APP_HOST={current.app_host}",
        f"APP_PORT={current.app_port}",
        f"ARCHIVE_ROOT={current.archive_root}",
        f"OBS_HOST={current.obs_host}",
        f"OBS_PORT={current.obs_port}",
        f"OBS_PASSWORD={current.obs_password}",
    ]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(ENV_PATH, 0o600)
    except Exception:
        pass
    os.environ["DASHSCOPE_API_KEY"] = new_key
    os.environ["DASHSCOPE_WORKSPACE_ID"] = new_ws
    return load_env_config()


def load_settings() -> AppSettings:
    if not SETTINGS_PATH.exists():
        settings = AppSettings()
        save_settings(settings)
        return settings
    data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    settings = AppSettings.model_validate(data)
    env = load_env_config()
    if not settings.obs.password and env.obs_password:
        settings.obs.password = env.obs_password
    return settings


def save_settings(settings: AppSettings) -> AppSettings:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(
        json.dumps(settings.model_dump(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return settings


def load_glossary() -> dict[str, Any]:
    if not GLOSSARY_PATH.exists():
        default_src = DEFAULT_CONFIG_DIR / "glossary.json"
        if default_src.exists():
            return json.loads(default_src.read_text(encoding="utf-8"))
        return {"version": "1.0", "description": "", "phrases": {}}
    return json.loads(GLOSSARY_PATH.read_text(encoding="utf-8"))


def save_glossary(phrases: dict[str, str], description: str | None = None) -> dict[str, Any]:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    current = load_glossary()
    cleaned: dict[str, str] = {}
    for k, v in phrases.items():
        ks = str(k).strip()
        vs = str(v).strip()
        if ks and vs:
            cleaned[ks] = vs
    if len(cleaned) > 1000:
        raise ValueError("术语词库最多支持 1000 条，请精简后再保存。")
    payload = {
        "version": current.get("version", "1.0"),
        "description": description if description is not None else current.get("description", ""),
        "phrases": cleaned,
    }
    GLOSSARY_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def resolve_archive_root(settings: AppSettings) -> Path:
    raw = settings.archive.root_dir or load_env_config().archive_root or "./recordings"
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (DATA_DIR / p).resolve()
    p.mkdir(parents=True, exist_ok=True)
    return p
