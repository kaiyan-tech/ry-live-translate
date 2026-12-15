@echo off
chcp 65001 >nul
cd /d "%~dp0\.."

echo ============================================================
echo   瑞鹰直播实时越南语同传与本地双录系统 (Windows 启动器)
echo ============================================================

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+ 并勾选 "Add Python to PATH"。
    pause
    exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo [提示] 未检测到 ffmpeg，离线模拟与停播无损转 MP4 将不可用。
    echo        建议运行: winget install Gyan.FFmpeg
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [提示] 已自动生成 .env，请先用记事本打开 .env 填写 DASHSCOPE_API_KEY 后重新双击本脚本。
    notepad ".env"
    exit /b 0
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 正在首次创建 Python 虚拟环境...
    python -m venv .venv
)

echo [2/3] 正在检查并安装依赖包...
.venv\Scripts\pip.exe install -q -r requirements.txt

echo [3/3] 正在启动本地同传控制台 (http://127.0.0.1:8088) ...
start "" http://127.0.0.1:8088
.venv\Scripts\python.exe -m src.server
pause
