# API 参考

项目有两层 HTTP 服务，都是 JSON 接口，方便你写自己的前端或脚本接入。

| 服务 | 端口 | 职责 |
|---|---|---|
| NAS Hub（`nas-server/server.py`） | 8899 | 列影片、抽音轨、收发任务、写字幕回 NAS |
| Mac 应用（`app.py`） | 8787 | 界面 + AI 处理 + 转发 NAS 接口给浏览器 |

Mac 端大部分接口是**透传/代理** NAS 的，浏览器只连 8787。直接调 NAS 的 8899 也行——
只要你能接受绕开 Mac 端的令牌鉴权。

## NAS Hub API（:8899）

基础地址 `http://<NAS地址>:8899`。

### 查询类

| 方法 | 路径 | 参数 | 返回 |
|---|---|---|---|
| GET | `/api/stats` | — | `{"total":…, "pending":…, "done":…, "failed":…}` |
| GET | `/api/videos` | — | `{"videos":[{path, name, size, ctime, task_status, …}]}` |
| GET | `/api/tasks` | — | `{"tasks":[{id, video, name, status, subtitle_path, want_language, elapsed, …}]}` |
| GET | `/api/task` | `id` | 单个任务详情 |
| GET | `/api/browse` | `path`（可选） | 目录列表 + `dir_languages` 配置 |
| GET | `/api/subtitle-content` | `id` | `{"path":…, "content":"SRT 文本"}` |
| GET | `/api/lang` | — | 当前语言配置 |
| GET | `/api/audio` | `id` | 发音轨 mp3 给 Mac 下载 |
| GET | `/api/stream` | `path` | 视频流，**支持 Range**（可拖进度条） |

### 操作类（POST，JSON body）

| 路径 | body | 说明 |
|---|---|---|
| `/api/extract` | `{"paths":[...]}` | 把影片加入队列（抽音轨） |
| `/api/subtitle` | `{"id":…, "content":"SRT"}` | 回传字幕，写入视频同目录 |
| `/api/subtitle/delete` | `{"id":…}` | 删除 `.srt` 文件 + 任务记录 |
| `/api/lang` | `{"path":…, "language":"ja"}` 或 `{"dir":…, "language":"ja"}` | 设置单部 / 文件夹默认语种 |
| `/api/config` | `{"watch_dirs":[...]}` | 设置监视目录 |
| `/api/cancel` | `{"id":…}` | 取消任务 |
| `/api/claim` | `{"mac_id":…}` | Mac 领取下一个待处理任务（重试也是把它放回队列后重新领取） |
| `/api/fail` | `{"id":…, "error":…}` | 上报任务失败 |
| `/api/reset-processing` | — | 把卡住的任务放回队列（应用启动时调用） |

### 任务状态机

```
extracting → pending → processing → done
                     ↘ failed
```

## Mac 应用 API（:8787）

浏览器实际访问这套接口。**开启局域网访问后**，除白名单路径（`/`、`/manifest.json`、图标等）外，
所有请求需要带令牌：`?t=<token>` 或 cookie `ns_token=<token>`。
扫码链接会自动带上令牌并种 cookie，之后同源请求无需再带。

### 影片与任务

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/videos` | 影片列表（含任务状态、模型、耗时、语种来源） |
| GET | `/api/stats` | 统计 |
| GET | `/api/logs` | 最近 50 条日志 |
| GET | `/api/dirs?path=` | 浏览 NAS 目录 |
| POST | `/api/extract` | 同 NAS `/api/extract` |
| POST | `/api/lang` | 设置语种（单部或文件夹） |
| POST | `/api/cancel` | 取消任务 |
| POST | `/api/extract` | 重译 / 重试也走这里（把影片重新入队） |

### 字幕与播放

| 方法 | 路径 | 参数 | 说明 |
|---|---|---|---|
| GET | `/api/stream` | `path` | 视频流代理，透传 Range 头 |
| GET | `/api/subtitle/vtt` | `id` | 把 SRT 转成 WebVTT（供 `<track>` 使用） |
| POST | `/api/download` | `{"id":…}` | 取字幕内容预览 |
| POST | `/api/subtitle/delete` | `{"id":…, "name":…}` | 删除 NAS 字幕，成功记日志 |

### 设置与模型

| 方法 | 路径 | 说明 |
|---|---|---|
| GET / POST | `/api/settings` | 读 / 写设置 |
| GET / POST | `/api/network` | 读地址二维码 / 开关局域网访问 |
| GET | `/api/models` | 已下载模型及状态（当前 / 已加载 / 不完整） |
| POST | `/api/model/pull` / `/api/model/cancel` | 下载 / 停止下载模型 |
| POST | `/api/models/delete` | 删除模型目录 |
| GET | `/api/model/progress` | 下载进度 |
| POST | `/api/model/switch` / `/api/model/unload` | 切换 / 释放模型 |
| POST | `/api/models/reveal` | 在访达中定位模型目录 |

> 接口列表以源码为准：`app.py` 里的 `@app.route` 和 `nas-server/server.py` 里的路由分支。

## 调用示例

```bash
# 查看 NAS 是否在线
curl http://192.168.1.10:8899/api/stats

# 把一部片加入队列（先设成日语再跑）
curl -X POST http://192.168.1.10:8899/api/lang \
  -H 'Content-Type: application/json' \
  -d '{"path":"/media/movies/SONE-218.mp4","language":"ja"}'
curl -X POST http://192.168.1.10:8899/api/extract \
  -H 'Content-Type: application/json' \
  -d '{"paths":["/media/movies/SONE-218.mp4"]}'

# 手机网页端带令牌访问（token 从「手机访问」面板复制）
curl 'http://192.168.1.10:8787/api/videos?t=<你的令牌>'

# 在线播放：拖进度条时浏览器会带 Range 头
curl -H 'Range: bytes=0-1023' \
  'http://192.168.1.10:8787/api/stream?path=/media/movies/SONE-218.mp4' \
  -o /dev/null -D -     # 应返回 206 + Content-Range
```
