#!/bin/sh
# 容器启动脚本：安装依赖（首次）并启动服务
set -e
if ! python -c "import imageio_ffmpeg" 2>/dev/null; then
  echo "==> 安装 imageio-ffmpeg（清华镜像）"
  pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple imageio-ffmpeg \
    || pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ imageio-ffmpeg \
    || pip install --no-cache-dir imageio-ffmpeg
fi
echo "==> 启动字幕调度服务"
exec python /app/server.py
