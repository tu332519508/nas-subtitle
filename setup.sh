#!/bin/bash
# Mac 端一键安装（macOS / Apple Silicon）
#
#   ./setup.sh              # 装依赖 + 下载默认模型
#   ./setup.sh --no-models  # 只装依赖，模型稍后在应用里下
set -e
cd "$(dirname "$0")"

PY_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
echo "==> Python $PY_VER"

if ! python3 -c 'import platform,sys; sys.exit(0 if platform.machine()=="arm64" else 1)'; then
  echo "!!  当前不是 Apple Silicon Mac，MLX 无法运行"
  exit 1
fi

echo "==> 创建虚拟环境 .venv"
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

echo "==> 安装依赖"
pip install -q --upgrade pip
pip install -q -r requirements.txt

if [ "$1" != "--no-models" ]; then
  echo "==> 下载默认模型（约 5.5 GB，走 ModelScope 国内源）"
  python download-models.py
else
  echo "==> 跳过模型下载（可在应用「设置 → 快速下载」里选）"
fi

echo ""
echo "==> 完成。启动应用："
echo "    ./启动.command"
echo ""
echo "首次使用请先在应用设置里填写 NAS 地址。"
