# NAS 端部署

NAS 端是一个纯 Python 标准库写的 HTTP 服务，跑在 Docker 里。
它不含任何 AI 模型，只负责列文件、用 ffmpeg 抽音轨、收发任务状态。

镜像约 200MB，运行时内存占用 100–300MB。

## 通用方式（任何 Linux / NAS）

```bash
git clone <this-repo> && cd nas-subtitle
cp .env.example .env
vi .env          # 改 MEDIA_ROOT 为你的影片根目录
docker compose up -d --build
```

启动后验证：

```bash
curl http://127.0.0.1:8899/api/stats
# {"total": 0, "extracting": 0, "pending": 0, "processing": 0, "done": 0, "failed": 0}
```

也可以不用 compose，直接跑：

```bash
docker build -t nas-subtitle-hub ./nas-server
docker run -d --name subtitle-hub --restart unless-stopped \
  -p 8899:8899 \
  -v /volume1:/media \
  -v "$(pwd)/data:/work" \
  -e TZ=Asia/Shanghai \
  nas-subtitle-hub
```

## 两个挂载点

| 宿主机 | 容器内 | 权限 | 作用 |
|---|---|---|---|
| 你的影片根目录 | `/media` | 读写 | 字幕要写回视频同目录，必须 rw |
| 任意空目录 | `/work` | 读写 | 任务状态、日志、临时音轨 |

`/media` 建议挂**影片的上级目录**（比如整块存储池 `/volume1`），
这样应用里能浏览切换任意子目录，不用改容器。

> 别只挂某一个小文件夹，那样以后想换目录就得重建容器。

## 各平台注意点

### 群晖 Synology

Container Manager → 项目 → 新增 → 选「创建 docker-compose.yml」，
把仓库里的 `docker-compose.yml` 内容粘进去，或用 SSH 执行 `docker compose up -d`。

路径通常是 `/volume1`。DSM 的防火墙要放行 8899。

### 威联通 QNAP

Container Station → 应用程序 → 建立 → 粘贴 compose 内容。

路径通常是 `/share`。注意 QNAP 的共享文件夹可能挂载为 `/share/CACHEDEV1_DATA`，
用 `df` 确认实际路径。

### 飞牛 fnOS

SSH 登录后直接 `docker compose up -d --build`。

路径通常是 `/vol1/1000`（`1000` 是用户 UID 目录）。

### 绿联 / 极空间

两家都提供 Docker 图形界面，选「compose / 编排」粘贴 yml。
路径一般是 `/你创建的存储池名称`，在文件管理里能看到。

### UNRAID

用 Docker 页面的「Compose Manager」插件，或 SSH 执行 compose。

路径用 `/mnt/user`（含所有共享文件夹）或 `/mnt/user/media`。

### TrueNAS SCALE

Apps → Custom App，或用 SSH 跑 compose（需先开启 Docker 服务）。

路径通常是 `/mnt/主存储池名`。

### 普通 Linux 主机

直接 compose 即可。如果影片在移动硬盘上，注意挂载点要在容器启动前就绪，
否则用 `restart: unless-stopped` 可能会失败一次。

## 端口冲突

默认 8899 被占用时，改 `.env` 里的 `HUB_PORT`，比如 `HUB_PORT=18899`。
改完记得在 Mac 应用里填新端口。

## 配置项

`/work/config.json`（容器内），首次启动会从 `nas-server/config.json` 复制：

```json
{
  "watch_dirs": ["/media/test"],
  "subtitle_suffix": ".zh.srt"
}
```

- `watch_dirs`：要列出的影片目录（容器内路径）。**不用手改**，
  在 Mac 应用里「切换目录」会自动写这里。
- `subtitle_suffix`：字幕文件名后缀，默认 `.zh.srt`。

## 数据与清理

`/work` 下：

```
work/
├── config.json      # 配置
├── tasks.json       # 任务记录
├── server.log       # 日志（超过 5MB 自动轮转）
├── audio/           # 临时音轨 —— 自动清理
└── subtitles/       # 备用目录
```

**音轨文件会自动删除**：字幕回传成功后立即删；被取消的任务立即删；
每 30 分钟还会清理一次没有被任务引用的孤儿文件，容器启动时也会清一次。
所以不用担心处理上千部片子后塞满磁盘。

## 安全

服务没有任何身份验证，设计前提是**只在局域网内使用**。
不要把它暴露到公网。如果确实需要外网访问，用 VPN 或反代加认证。

## 升级

```bash
git pull
docker compose up -d --build
```

`/work` 里的任务记录和配置不会丢。
