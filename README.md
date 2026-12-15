# 瑞鹰直播实时越南语同传与本地双录系统 (`ry-live-translate`)

基于阿里云百炼实时音视频同传大模型（`qwen3.8-livetranslate-flash-realtime`），面向**微信视频号直播**（支持 `OBS Studio + 视频号直播伴侣` 完整双录模式，也支持纯 `视频号直播伴侣` 兼容模式），实现：

- **中文口播 → 实时越南语配音**（支持双人说话人分离与实时原声音色复刻，内置防长直播延迟积压引擎）；
- **实时透明字幕上屏**（`http://127.0.0.1:8088/subtitle`，默认适配瑞鹰 9:16 竖屏视频号评论区避让安全区，支持中越双语 / 纯越语秒级切换）；
- **印染行业中越术语词库在线维护**（内置 75 条瑞鹰印染核心术语，开播自动注入 `corpus.phrases`）；
- **下播纯本机自动归档**（无需上传 OSS）：自动整理到直播电脑本地按场次命名的目录，输出 `直播原视频.mp4`、`越南语配音版.mp4`、`中越字幕.srt`、`纯越南语字幕.srt` 及双轨音频 `.wav` 备份。

---

## 快速启动

### Windows 11（直播现场主机）
1. 安装 Python 3.10+（勾选 `Add Python to PATH`）和 FFmpeg（`winget install Gyan.FFmpeg`）。
2. 复制 `.env.example` 为 `.env`，填入阿里云百炼 `DASHSCOPE_API_KEY` 与 `DASHSCOPE_WORKSPACE_ID`。
3. 双击运行 `scripts\start_windows.bat`，浏览器将自动打开控制台 `http://127.0.0.1:8088`。

### macOS（开发 / 演练测试）
```bash
chmod +x scripts/start_mac.sh
./scripts/start_mac.sh
```

---

## 打包 Windows / macOS 绿色包与安装包（免装 Python & FFmpeg）

- **macOS 本地一键打包**（产出 `.app`、绿色 `.zip` 和拖拽 `.dmg`）：
  ```bash
  ./packaging/build_mac.sh
  ```
- **Windows 本地一键打包**（在 Windows 10/11 PowerShell 执行，产出绿色 `.zip` 与 Inno Setup 安装版 `.exe`）：
  ```powershell
  .\packaging\build_windows.ps1
  ```
- **GitHub Actions 一键全平台构建**：推送仓库后在 GitHub Actions 运行 `Build Cross-Platform Releases`（或打 `v*` 标签），自动并行产出：
  - Windows 10/11 64位（绿色版 `.zip` + 安装版 `.exe`）
  - macOS Apple Silicon M 系列（绿色版 `.zip` + 安装包 `.dmg`）
  - macOS Intel（绿色版 `.zip` + 安装包 `.dmg`）

> 绿色包/安装包自带 Python 运行环境与独立静态 FFmpeg，客户电脑无需任何命令行；首次打开浏览器后直接在页面顶部输入框粘贴 API-Key 即可立即使用。

---

## 目录结构

- `src/bailian_client.py`：阿里云百炼 WebSocket 实时同传客户端（说话人分离、动态音色复刻、断线自动重连、Token 费用实时核算）
- `src/audio_io.py`：物理麦 16kHz 采集、离线视频模拟推流、24kHz 防延迟积压虚拟声卡输出与 `.wav` 备份
- `src/srt_writer.py`：实时落盘中越双语 `.srt` 与纯越南语 `.srt`（UTF-8 BOM）
- `src/obs_controller.py`：OBS WebSocket v5 轻量客户端
- `src/archive_manager.py`：按场次本机目录管理与 FFmpeg 无损转封装（`.mkv → .mp4`）
- `src/session_manager.py`：会话总控与实时 WebSocket 状态/字幕广播
- `src/server.py`：FastAPI 本地服务入口
- `web/index.html`：运营可视化控制台
- `web/subtitle.html`：透明实时字幕层（供 OBS 浏览器源 / 视频号直播伴侣叠加）
- `config/glossary.json`：瑞鹰印染行业中越专业术语词库
- `config/settings.json`：声卡、字幕样式、OBS 与本地归档持久化配置
- `docs/现场部署与日常操作手册.md`：Windows 直播电脑完整安装配置与日常开播指南
