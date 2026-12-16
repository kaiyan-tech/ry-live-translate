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

LANG_LABELS: dict[str, str] = {
    "none": "中文原声（不翻译）",
    "vi": "越南语",
    "en": "英语",
    "th": "泰语",
    "id": "印尼语",
}


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """只读资源目录：源码态为项目根目录，PyInstaller 打包态为 _MEIPASS。"""
    if is_frozen() and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """
    可写数据目录（保存 .env、settings.json、glossary*.json、recordings/、logs/）：
    - 源码态：项目根目录
    - Windows 绿色包：.exe 同级目录（若无写权限回退用户文档目录）
    - macOS .app：统一使用 ~/Documents/瑞鹰直播越南语同传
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
PROJECT_ROOT = BUNDLE_DIR
CONFIG_DIR = DATA_DIR / "config"
SETTINGS_PATH = CONFIG_DIR / "settings.json"
GLOSSARY_PATH = CONFIG_DIR / "glossary.json"
ENV_PATH = DATA_DIR / ".env"
LOGS_DIR = DATA_DIR / "logs"

DEFAULT_CONFIG_DIR = BUNDLE_DIR / "config"


def _bootstrap_data_files() -> None:
    """首次运行绿色包/安装包时，将内置默认词库和配置复制到可写数据目录。"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    for fname in ("glossary.json", "glossary_en.json", "settings.json"):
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


class ChannelConfig(BaseModel):
    id: str = "ch1"
    name: str = "微信视频号"
    enabled: bool = True
    language: Literal["none", "vi", "en", "th", "id"] = "none"
    output_device: int | None = None


def default_channels() -> list[ChannelConfig]:
    return [
        ChannelConfig(id="ch1", name="微信视频号", enabled=True, language="none", output_device=None),
        ChannelConfig(id="ch2", name="TikTok", enabled=True, language="vi", output_device=None),
    ]


class NetworkSettings(BaseModel):
    region: Literal["cn-beijing", "ap-southeast-1", "custom"] = "cn-beijing"
    custom_ws_url: str = ""
    proxy_mode: Literal["direct", "system", "manual"] = "direct"
    proxy_url: str = ""
    prefer_ipv4: bool = True
    connect_timeout_s: int = Field(default=20, ge=5, le=60)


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
    # 保留旧单通道字段用于自动迁移与向下兼容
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
    channels: list[ChannelConfig] = Field(default_factory=default_channels)
    network: NetworkSettings = Field(default_factory=NetworkSettings)
    subtitle: SubtitleSettings = Field(default_factory=SubtitleSettings)
    obs: ObsSettings = Field(default_factory=ObsSettings)
    archive: ArchiveSettings = Field(default_factory=ArchiveSettings)

    def active_translation_channels(self) -> list[ChannelConfig]:
        return [c for c in self.channels if c.enabled and c.language != "none"]


class EnvConfig(BaseModel):
    api_key: str
    intl_api_key: str = ""
    workspace_id: str
    model: str
    region: str
    app_host: str
    app_port: int
    archive_root: str
    obs_host: str
    obs_port: int
    obs_password: str

    def resolve_ws_url(self, network: NetworkSettings | None = None) -> str:
        region = (network.region if network else self.region) or "cn-beijing"
        if region == "custom" and network and network.custom_ws_url.strip():
            return network.custom_ws_url.strip()
        if region == "ap-southeast-1":
            if self.workspace_id:
                return f"wss://{self.workspace_id}.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/realtime?model={self.model}"
            return f"wss://dashscope-intl.aliyuncs.com/api-ws/v1/realtime?model={self.model}"
        if self.workspace_id:
            return f"wss://{self.workspace_id}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model={self.model}"
        return f"wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model={self.model}"

    def resolve_api_key(self, network: NetworkSettings | None = None) -> str:
        region = (network.region if network else self.region) or "cn-beijing"
        if region == "ap-southeast-1" and self.intl_api_key:
            return self.intl_api_key
        return self.api_key

    @property
    def ws_url(self) -> str:
        return self.resolve_ws_url(None)

    @staticmethod
    def _mask(key: str) -> str:
        if not key:
            return ""
        if len(key) <= 10:
            return "***"
        return f"{key[:6]}****{key[-4:]}"

    @property
    def api_key_masked(self) -> str:
        return self._mask(self.api_key)

    @property
    def intl_api_key_masked(self) -> str:
        return self._mask(self.intl_api_key)


def load_env_config() -> EnvConfig:
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH, override=True)
    return EnvConfig(
        api_key=os.getenv("DASHSCOPE_API_KEY", "").strip(),
        intl_api_key=os.getenv("DASHSCOPE_INTL_API_KEY", "").strip(),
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


def save_api_credentials(
    api_key: str = "",
    workspace_id: str | None = None,
    intl_api_key: str | None = None,
) -> EnvConfig:
    """在页面手填 API-Key 时安全写入 DATA_DIR/.env 并热生效。"""
    current = load_env_config()
    new_key = api_key.strip() if api_key.strip() else current.api_key
    new_intl = intl_api_key.strip() if (intl_api_key is not None and intl_api_key.strip()) else current.intl_api_key
    new_ws = workspace_id.strip() if workspace_id is not None else current.workspace_id
    lines = [
        f"DASHSCOPE_API_KEY={new_key}",
        f"DASHSCOPE_INTL_API_KEY={new_intl}",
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
    os.environ["DASHSCOPE_INTL_API_KEY"] = new_intl
    os.environ["DASHSCOPE_WORKSPACE_ID"] = new_ws
    return load_env_config()


def load_settings() -> AppSettings:
    if not SETTINGS_PATH.exists():
        settings = AppSettings()
        save_settings(settings)
        return settings
    data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    had_channels = "channels" in data and bool(data["channels"])
    settings = AppSettings.model_validate(data)
    # 兼容旧版 v1.0.x 升级：保留旧单通道选好的输出声卡与目标语种到 ch2 (TikTok)
    if not had_channels:
        legacy_lang = settings.target_language if settings.target_language in ("vi", "en", "th", "id") else "vi"
        settings.channels = [
            ChannelConfig(id="ch1", name="微信视频号", enabled=True, language="none", output_device=None),
            ChannelConfig(
                id="ch2",
                name="TikTok",
                enabled=True,
                language=legacy_lang,  # type: ignore[arg-type]
                output_device=settings.output_device,
            ),
        ]
    env = load_env_config()
    if not settings.obs.password and env.obs_password:
        settings.obs.password = env.obs_password
    return settings


def save_settings(settings: AppSettings) -> AppSettings:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # 同步旧字段以便外部兼容
    active = settings.active_translation_channels()
    if active:
        settings.target_language = active[0].language
        settings.output_device = active[0].output_device
    SETTINGS_PATH.write_text(
        json.dumps(settings.model_dump(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return settings


def _glossary_path_for(lang: str = "vi") -> Path:
    code = (lang or "vi").strip().lower()
    if code == "vi":
        return GLOSSARY_PATH
    return CONFIG_DIR / f"glossary_{code}.json"


def load_glossary(lang: str = "vi") -> dict[str, Any]:
    path = _glossary_path_for(lang)
    if not path.exists():
        default_src = DEFAULT_CONFIG_DIR / path.name
        if default_src.exists():
            return json.loads(default_src.read_text(encoding="utf-8"))
        return {"version": "1.0", "language": lang, "description": "", "phrases": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("language", lang)
    return data


def save_glossary(
    phrases: dict[str, str],
    description: str | None = None,
    lang: str = "vi",
) -> dict[str, Any]:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = _glossary_path_for(lang)
    current = load_glossary(lang)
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
        "language": lang,
        "description": description if description is not None else current.get("description", ""),
        "phrases": cleaned,
    }
    path.write_text(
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
