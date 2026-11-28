# NAS 端字幕调度服务
#
# 只做三件事：列文件、用 ffmpeg 抽音轨、收发任务状态。
# 不含任何 AI 模型，体积小、内存占用低，任何能跑 Docker 的 NAS 都行。
FROM python:3.11-slim

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    APP_DIR=/app \
    WORK_DIR=/work \
    MEDIA_ROOT=/media \
    PORT=8899

WORKDIR /app

# 时区数据 + 唯一运行时依赖（自带静态 ffmpeg，NAS 上不用装 ffmpeg）
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple imageio-ffmpeg \
    && python -c "import imageio_ffmpeg as f; print('ffmpeg:', f.get_ffmpeg_exe())"

COPY server.py start.sh config.json ./

EXPOSE 8899
VOLUME ["/work"]

# 容器级健康检查
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8899/api/stats', timeout=4).status==200 else 1)"

CMD ["sh", "/app/start.sh"]
