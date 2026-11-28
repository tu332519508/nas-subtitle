#!/bin/bash
# 启动 NAS 中文字幕桌面应用
cd "$(dirname "$0")" || exit 1

# 使用项目自带 ffmpeg（mlx-whisper 从 PATH 里找）
export PATH="$PWD/bin:$PATH"

if [ -x "./.venv/bin/python" ]; then
  PY="./.venv/bin/python"
else
  PY="$(command -v python3)"
fi

echo "启动中... 窗口马上出现"
exec "$PY" desktop.py
