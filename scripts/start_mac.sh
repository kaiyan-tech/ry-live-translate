#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo "[提示] 已创建 .env，请先填入 DASHSCOPE_API_KEY 后重新运行。"
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "[1/3] 正在首次创建 Python 虚拟环境..."
  python3 -m venv .venv
fi

echo "[2/3] 正在检查依赖..."
.venv/bin/pip install -q -r requirements.txt

echo "[3/3] 启动服务：http://127.0.0.1:8088"
(sleep 1.5 && open "http://127.0.0.1:8088") >/dev/null 2>&1 &
exec .venv/bin/python -m src.server
