#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

ARCH="$(uname -m)"
APP_NAME="瑞鹰直播越南语同传"
OUT_ZIP="dist/ry-live-translate-macOS-${ARCH}-portable.zip"
OUT_DMG="dist/ry-live-translate-macOS-${ARCH}-installer.dmg"

echo "=== [1/4] 准备 Python 构建环境 (${ARCH}) ==="
if [ ! -x ".venv/bin/python" ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt pyinstaller imageio-ffmpeg

echo "=== [2/4] 提取零依赖静态内置 ffmpeg (${ARCH}) ==="
mkdir -p packaging/bin
FF_SRC="$(.venv/bin/python -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())")"
cp "$FF_SRC" packaging/bin/ffmpeg
chmod +x packaging/bin/ffmpeg
echo "已内置静态 ffmpeg: $(packaging/bin/ffmpeg -version | head -n 1)"

echo "=== [3/4] 执行 PyInstaller 打包 (.app) ==="
rm -rf build dist/"${APP_NAME}" dist/"${APP_NAME}.app"
.venv/bin/pyinstaller --noconfirm --clean packaging/ry-live-translate.spec

# Ad-hoc 签名，减少 macOS 本地启动拦截问题
codesign --force --deep --sign - "dist/${APP_NAME}.app" >/dev/null 2>&1 || true

echo "=== [4/4] 生成绿色压缩包 (.zip) 与拖拽安装包 (.dmg) ==="
rm -f "$OUT_ZIP" "$OUT_DMG"
(cd dist && ditto -c -k --sequesterRsrc --keepParent "${APP_NAME}.app" "$(basename "$OUT_ZIP")")

DMG_STAGE="$(mktemp -d)"
cp -R "dist/${APP_NAME}.app" "$DMG_STAGE/"
ln -s /Applications "$DMG_STAGE/Applications"
cp docs/现场部署与日常操作手册.md "$DMG_STAGE/使用说明.md" 2>/dev/null || true
hdiutil create -volname "${APP_NAME}" -srcfolder "$DMG_STAGE" -ov -format UDZO "$OUT_DMG" >/dev/null
rm -rf "$DMG_STAGE"

echo ""
echo "✅ macOS 打包完成："
ls -lh "$OUT_ZIP" "$OUT_DMG"
