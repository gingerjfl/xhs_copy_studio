#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

PORT="${XHS_STUDIO_PORT:-8765}"
HOST="${XHS_STUDIO_HOST:-127.0.0.1}"

# 优先寻找可用 Python 3
if command -v /opt/homebrew/bin/python3 >/dev/null 2>&1; then
  SYS_PY="/opt/homebrew/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  SYS_PY="$(command -v python3)"
else
  echo "❌ 未检测到 Python 3，请先安装 Python 3.9+ (macOS 可执行: brew install python)"
  exit 1
fi

# 若当前 Python 已装齐核心依赖则直接运行；否则自动创建 .venv 安装依赖
if "$SYS_PY" -c "import starlette, uvicorn, httpx, multipart" >/dev/null 2>&1; then
  RUN_PY="$SYS_PY"
else
  if [ ! -d "$SCRIPT_DIR/.venv" ]; then
    echo "📦 首次运行，正在自动创建虚拟环境 (.venv)..."
    "$SYS_PY" -m venv "$SCRIPT_DIR/.venv"
  fi
  RUN_PY="$SCRIPT_DIR/.venv/bin/python"
  if ! "$RUN_PY" -c "import starlette, uvicorn, httpx, multipart" >/dev/null 2>&1; then
    echo "⬇️ 正在自动安装依赖 (requirements.txt)..."
    "$RUN_PY" -m pip install --upgrade pip -q
    "$RUN_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple || \
    "$RUN_PY" -m pip install -r "$SCRIPT_DIR/requirements.txt"
  fi
fi

echo "🚀 正在启动小红书隐晦文案 & 实拍图防封工作台 -> http://${HOST}:${PORT}"
exec "$RUN_PY" "$SCRIPT_DIR/app.py"
