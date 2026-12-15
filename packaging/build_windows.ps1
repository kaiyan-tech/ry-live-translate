$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

$AppName = "瑞鹰直播越南语同传"
$OutZip = "dist\ry-live-translate-Windows-x64-portable.zip"

Write-Host "=== [1/4] 准备 Python 构建环境 ==="
if (!(Test-Path ".venv\Scripts\python.exe")) {
    python -m venv .venv
}
.\.venv\Scripts\pip.exe install -q -r requirements.txt pyinstaller imageio-ffmpeg

Write-Host "=== [2/4] 提取零依赖静态内置 ffmpeg.exe ==="
New-Item -ItemType Directory -Force -Path "packaging\bin" | Out-Null
$FfSrc = & .\.venv\Scripts\python.exe -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"
Copy-Item $FfSrc "packaging\bin\ffmpeg.exe" -Force
Write-Host "已内置静态 ffmpeg.exe: $FfSrc"

Write-Host "=== [3/4] 执行 PyInstaller 绿色目录打包 ==="
if (Test-Path "build") { Remove-Item "build" -Recurse -Force }
if (Test-Path "dist\$AppName") { Remove-Item "dist\$AppName" -Recurse -Force }
.\.venv\Scripts\pyinstaller.exe --noconfirm --clean packaging\ry-live-translate.spec

if (Test-Path "docs\现场部署与日常操作手册.md") {
    Copy-Item "docs\现场部署与日常操作手册.md" "dist\$AppName\使用说明.md" -Force
}

Write-Host "=== [4/4] 生成 Windows 绿色压缩包 (.zip) 与安装版 (.exe) ==="
if (Test-Path $OutZip) { Remove-Item $OutZip -Force }
Compress-Archive -Path "dist\$AppName" -DestinationPath $OutZip -Force

$Iscc = Get-Command "iscc.exe" -ErrorAction SilentlyContinue
if (!$Iscc -and (Test-Path "C:\Program Files (x86)\Inno Setup 6\ISCC.exe")) {
    $Iscc = "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
}
if ($Iscc) {
    Write-Host "检测到 Inno Setup，正在构建 Windows 安装版向导..."
    & $Iscc "packaging\installer_windows.iss"
} else {
    Write-Host "[提示] 本机未安装 Inno Setup，已生成免安装绿色包：$OutZip"
}

Write-Host ""
Write-Host "✅ Windows 构建完成："
Get-ChildItem dist\*.zip, dist\*.exe -ErrorAction SilentlyContinue | Format-Table Name, Length
