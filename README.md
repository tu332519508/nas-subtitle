# NAS Subtitle · NAS 中文字幕

> [!IMPORTANT]
> **本项目代码全部由 AI 生成**，功能实现纯为个人喜好，不追求工程完美。
> 如果你感兴趣，**不需要逐行读代码**——直接把项目地址丢给任意 AI 助手，让它照你的需求改就行。
> 开源这份代码的初心只有一个：**给大家省点 token**。

给 NAS 里的外语影片自动生成中文字幕。**转录和翻译全部在你自己的 Mac 上完成**，
影片不出局域网，不调用任何云端 AI。

```
NAS（Docker，只抽音轨）  →  Mac（本地 AI 转录 + 翻译）  →  字幕写回 NAS
```

[![Platform](https://img.shields.io/badge/platform-macOS%20Apple%20Silicon-black)]()
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)]()
[![License](https://img.shields.io/badge/license-MIT-green)]()
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)]()

## 为什么

NAS 里存了一堆没字幕的外语片，在线字幕站要么没有、要么时间轴对不上。
现成方案通常要求把影片上传到云端识别，几十 GB 的片子不现实。

这个项目把流程拆成两半：

- **NAS 端只做一件事**：用 ffmpeg 抽出一条 16kHz 单声道 mp3（通常是原片的 3%），
  一个 380MB 的视频只产生 11MB 音轨。
- **Mac 端拿音轨做全部 AI 工作**：Whisper 转录 + Qwen 翻译，都是本地 MLX 模型。
  干完把 `.srt` 写回视频同目录。

所以 Mac 从头到尾没碰过视频本体，NAS 也不需要显卡。

## 目录

- [特性](#特性)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [使用教程](#使用教程)
- [手机 / 平板访问](#手机--平板访问)
- [工作原理](#工作原理)
- [模型选择](#模型选择)
- [文档](#文档)
- [开发](#开发)
- [已知限制](#已知限制)
- [License](#license)

## 特性

**核心能力**

- **全程本地 AI**：mlx-whisper 转录，MLX Qwen 翻译，无 API Key、无云端调用
- **只传输音轨**：Mac 带宽占用约为原片的 3%
- **自由换模型**：应用内一键下载 4GB～17GB 的模型，按内存挑
- **上下文连贯翻译**：把前几条的译文作为语境，让称呼和语气前后一致
- **幻觉抑制**：whisper 在纯音乐/水印段会输出重复假文本，这里做了三层过滤
- **Qwen3 思考泄漏过滤**：自动剥离 `<think>…</think>` 推理内容，字幕不会混入模型思考过程

**影片清单与操作**

- **在线播放**：点「播放」调用浏览器原生播放器，视频流支持拖动进度条，
  已完成字幕自动挂到播放器上预览
- **字幕一键删除**：点「删除」同时清除 NAS 上的 `.srt` 文件和任务记录，影片本体不受影响；
  删除接口是开放的 HTTP API，任何前端或脚本都能调用
- **语种三级继承**：单部指定 > 文件夹默认 > 自动识别。给文件夹设一次默认语种，
  整目录影片自动继承；改语种时连排队中的任务同步更新
- **处理记录可追溯**：每部片记下转录模型、翻译模型、识别语种和总耗时，
  语种/模型/耗时/完成时间/大小等列都能点排序
- **点表头排序**：升序/降序/默认三态切换，进行中的任务自动置顶
- **进度可见**：提取、转录、翻译各阶段都有百分比
- **长文件名**：桌面上鼠标悬停显示全文，手机上点文件名弹出全文并可复制
- **目录随时切换**：不用重建容器，在应用里浏览 NAS 目录树直接选
- **模型内存可控**：常驻加速，或每个任务用完就释放
- **断点自愈**：应用被强杀后重启，会把卡住的任务自动放回队列

## 环境要求

| | 要求 |
|---|---|
| NAS | 任何支持 Docker 的型号，2GB 可用内存 |
| Mac | Apple Silicon（M1 及以上），macOS 12+，建议 16GB 内存 |

**支持的 NAS**：群晖、威联通、绿联、极空间、UNRAID、TrueNAS、飞牛 fnOS，
以及任何能跑 Docker 的 Linux 主机。判定标准只有一条——能挂载影片目录、能开一个端口。

> Intel Mac 不支持，因为 MLX 框架只跑 Apple Silicon。

## 快速开始

### 第一步：NAS 端

```bash
git clone <this-repo> && cd nas-subtitle
cp .env.example .env
```

编辑 `.env`，把 `MEDIA_ROOT` 改成你的影片根目录：

```bash
MEDIA_ROOT=/volume1        # 群晖
MEDIA_ROOT=/share          # 威联通
MEDIA_ROOT=/vol1/1000      # 飞牛
```

启动：

```bash
docker compose up -d --build
curl http://<你的NAS地址>:8899/api/stats   # 应返回 JSON
```

NAS 端不需要显卡、不需要装 ffmpeg（镜像自带静态二进制），镜像约 200MB。
各平台图形界面部署方式见 [docs/DEPLOY.md](docs/DEPLOY.md)。

### 第二步：Mac 端

```bash
cd nas-subtitle
./setup.sh          # 建虚拟环境 + 装依赖 + 下载默认模型（约 5.5GB）
./启动.command
```

只想先装依赖、模型稍后再选：`./setup.sh --no-models`

首次打开：

1. 设置面板里填 **NAS 地址**（如 `http://192.168.1.10:8899`），点「保存并连接」
2. 点「切换目录」，选 NAS 上放影片的文件夹；需要的话给这个目录设默认语种
3. 还没有模型？点「快速下载」里的 `Qwen2.5-7B-Instruct-4bit`（4GB，约 3 分钟）
4. 回到列表，勾选影片 →「开始翻译选中项」

打包成独立 `.app`：

```bash
./build-app.sh
ditto "dist/NAS中文字幕.app" "/Applications/NAS中文字幕.app"
```

> **配置安全**：`config.yaml` 是公开模板，里面不含真实地址和令牌。
> 请把你的私有改动另存为 `config.local.yaml`（已加入 `.gitignore`），避免提交时泄露。

## 使用教程

完整用法见 [docs/USAGE.md](docs/USAGE.md)，涵盖：批量翻译、语种三级继承、
在线播放与字幕预览、字幕查看/删除/重译、排序搜索、模型管理、
翻译质量与速度调整、手机网页端操作。

## 手机 / 平板访问

Mac 应用可以开一个局域网 Web 界面，手机用浏览器直接控制任务、调参数，界面和桌面端一致——
包括**在线播放**和**一键删除字幕**。

打开方式：设置面板 →「手机访问」勾选「允许局域网访问」→ **重启应用** →
点「二维码」，手机扫一下即可（也可以复制链接手动打开）。

- 首次开启会自动生成一个 8 位访问令牌，扫码链接里已带上
- 只监听局域网，令牌校验通过后记住 365 天，不用每次输
- 手机上列表自动变成卡片布局，顶部有横向滚动的排序按钮
- 已完成卡片的四个操作按钮（播放 / 字幕 / 重译 / 删除）在 390px 视口下完整可见
- 支持「添加到主屏幕」，图标和全屏体验接近原生 App（PWA）

> **前提**：AI 转录和翻译跑在 Mac 上（MLX 只支持 Apple Silicon），
> 所以 Mac 必须开机在线。Mac 睡眠后手机就打不开了。

安全说明：服务没有账号体系，**只在局域网内使用**。
不要在路由器上做端口映射把它暴露到公网；需要外网访问请走 VPN。

## 工作原理

```
┌──────────────── Mac 桌面应用（pywebview + Flask） ────────────────┐
│  影片清单 / 勾选 / 进度 / 设置                                     │
│         │                                                          │
│         ▼                                                          │
│  后台线程：领取任务 → 下载音轨 → mlx-whisper → MLX Qwen → 回传      │
└─────────┬──────────────────────────────────────────────┬──────────┘
          │ HTTP（只传音轨，几 MB）                       │ 字幕
          ▼                                              ▼
┌──────────────── NAS Docker 容器（Python 标准库） ─────────────────┐
│  /api/videos  列影片    /api/extract  ffmpeg 抽音轨                │
│  /api/audio   发音轨    /api/subtitle 收字幕并写入视频目录          │
│  /api/stream  视频流(支持 Range)  /api/subtitle/delete 删字幕       │
│  挂载：MEDIA_ROOT → /media（可浏览切换）, work → /work（状态）      │
└───────────────────────────────────────────────────────────────────┘
```

任务状态机：`extracting → pending → processing → done / failed`

## 模型选择

应用内「快速下载」列表（均已验证可下载）：

| 模型 | 大小 | 适合 |
|---|---|---|
| `Qwen2.5-7B-Instruct-4bit` | 4.0 GB | 入门，16GB 内存够 |
| `Qwen2.5-14B-Instruct-4bit` | 7.7 GB | **推荐**，32GB+ 内存 |
| `Qwen2.5-32B-Instruct-4bit` | 17.2 GB | 质量最好，64GB 内存 |
| `Qwen3-8B-4bit` | 4.3 GB | 新一代 |
| `Qwen3-14B-4bit` | 7.8 GB | 新一代，中文更强 |

模型走 ModelScope 国内源下载，实测 30–40 MB/s，自动断点续传。

### 模型管理

设置面板里能看到所有已下载的模型，每个都有：

| 操作 | 说明 |
|---|---|
| **定位** | 在访达里高亮这个模型目录，方便手动清理或备份 |
| **删除** | 直接删掉目录并释放空间；删的正好是当前模型时会自动切到其他可用模型 |
| **在访达中打开** | 打开整个 `models/` 目录 |

下载时显示**实时进度条**（百分比、已下载/总大小、速度、耗时），旁边有「停止」。
停止后已下载的分片会保留，重新下载会续传，不会从头开始。

列表里会标记状态：

- `当前` —— 配置里正在用的翻译模型
- `已加载` —— 正驻留在内存里
- `不完整` —— 下载没完成。项目会按 `model.safetensors.index.json` 核对分片是否齐全

底部显示模型目录剩余空间，磁盘快满时下载会被直接拒绝，避免下到一半把系统撑爆。

## 文档

| 文档 | 内容 |
|---|---|
| [快速开始](#快速开始) | 两端部署与首次使用 |
| [使用教程](docs/USAGE.md) | 日常操作：翻译、语种、播放、删除、模型、手机端 |
| [部署指南](docs/DEPLOY.md) | 各 NAS 平台部署、挂载点、端口、升级 |
| [API 参考](docs/API.md) | NAS 与 Mac 两层 HTTP 接口、鉴权、调用示例 |
| [故障排查](docs/TROUBLESHOOTING.md) | 连接、转录质量、性能、磁盘问题 |
| [更新日志](CHANGELOG.md) | 版本变更记录 |
| [贡献指南](CONTRIBUTING.md) | 开发环境、约定、提交流程 |

## 项目结构

```
nas-subtitle/
├── docker-compose.yml        # NAS 端一键部署
├── .env.example              # 部署变量模板
├── config.yaml               # Mac 端配置模板（不含真实地址/令牌）
├── nas-server/               # NAS 容器内运行的服务（仅 Python 标准库）
│   ├── Dockerfile
│   ├── server.py             # HTTP API + ffmpeg 抽音轨 + 任务状态
│   ├── start.sh
│   └── config.json
├── desktop.py                # Mac 应用入口（pywebview 窗口）
├── app.py                    # Flask 后端 + 后台处理线程 + Web API
├── web/index.html            # 应用界面（单文件，无构建步骤）
├── transcriber.py            # mlx-whisper 转录 + 幻觉过滤
├── translator.py             # MLX Qwen 翻译 + 上下文 + 思考标签过滤
├── subtitle.py               # SRT 生成 + 字幕清理
├── model_utils.py            # 模型路径解析
├── download-models.py        # 模型下载器（ModelScope）
├── setup.sh                  # Mac 端一键安装
├── build-app.sh              # 打包成 .app
├── gen-icon.py               # 生成应用图标
├── docs/                     # 部署 / 使用 / API / 故障排查
│   ├── DEPLOY.md
│   ├── USAGE.md
│   ├── API.md
│   └── TROUBLESHOOTING.md
├── README.md                 # 项目门面
├── CHANGELOG.md              # 更新日志
├── CONTRIBUTING.md           # 贡献指南
├── legacy/                   # 早期实验版本（存档，不参与运行）
└── 启动.command               # 双击启动桌面应用
```

## 开发

```bash
python3 app.py          # 只跑后端（浏览器打开 http://127.0.0.1:8787）
./启动.command           # 启动桌面窗口
./build-app.sh          # 打包 .app
```

前端是单个 `index.html`，改完刷新即可，不需要构建工具。
Python 代码或 `web/` 改动要重新 `build-app.sh` 才会进到 `.app` 里。

详细约定见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 已知限制

- 仅支持 Apple Silicon（MLX 框架限制）
- 一次只处理一个任务（本地模型顺序执行更稳）
- 中文影片会跳过翻译，直接出中文字幕
- 不做字幕时间轴校对，依赖 whisper 的分段
- 局域网 Web 服务无账号体系，仅限内网使用

## License

[MIT](LICENSE)
