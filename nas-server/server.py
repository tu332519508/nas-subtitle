#!/usr/bin/env python3
"""NAS 端字幕调度服务（运行在飞牛 OS 的 Docker 容器内）。

手动触发模式：**不自动扫描**，由 Mac 桌面应用显式指定要处理哪些视频。

职责：
1. 列出视频目录中的影片（供 Mac 应用显示清单）
2. 收到指令后，用 ffmpeg 提取指定视频的音轨（16kHz 单声道 mp3）
3. 维护任务状态（extracting / pending / processing / done / failed）
4. 提供 HTTP API：Mac 领取音轨、回传字幕
"""
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

APP_DIR = os.environ.get("APP_DIR", "/app")
WORK_DIR = os.environ.get("WORK_DIR", "/work")
# 宿主机 /vol1/1000 整个挂到这里，容器内可自由浏览/切换影片目录
MEDIA_ROOT = os.environ.get("MEDIA_ROOT", "/media")
# 默认配置随镜像走（只读）；实际生效的配置放可写的 work 目录，便于运行时修改
CONFIG_DEFAULT = os.path.join(APP_DIR, "config.json")
CONFIG_PATH = os.path.join(WORK_DIR, "config.json")
TASKS_PATH = os.path.join(WORK_DIR, "tasks.json")
AUDIO_DIR = os.path.join(WORK_DIR, "audio")
SUB_DIR = os.path.join(WORK_DIR, "subtitles")
LOG_PATH = os.path.join(WORK_DIR, "server.log")
PORT = int(os.environ.get("PORT", "8899"))
STALE_SECONDS = int(os.environ.get("STALE_SECONDS", "1800"))

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".ts", ".webm", ".m4v", ".rmvb", ".wmv", ".flv", ".mpeg", ".mpg"}

_lock = threading.Lock()
_tasks: dict = {}
_ffmpeg = None
_config: dict = {}


_log_writes = [0]


def log(msg: str):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)
    # 简易日志轮转，避免长期运行把磁盘写满
    _log_writes[0] += 1
    if _log_writes[0] % 200 == 0:
        try:
            if os.path.getsize(LOG_PATH) > 5 * 1024 * 1024:
                os.replace(LOG_PATH, LOG_PATH + ".1")
        except Exception:
            pass


def load_config():
    global _config
    # 首次启动：把只读的默认配置复制到可写目录
    if not os.path.exists(CONFIG_PATH) and os.path.exists(CONFIG_DEFAULT):
        try:
            with open(CONFIG_DEFAULT, "r", encoding="utf-8") as src:
                data = json.load(src)
            with open(CONFIG_PATH, "w", encoding="utf-8") as dst:
                json.dump(data, dst, ensure_ascii=False, indent=2)
        except Exception as e:
            log(f"初始化配置失败: {e}")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        _config = json.load(f)
    # 老配置缺字段时补默认值
    _config.setdefault("dir_languages", {})      # 目录 -> 默认源语言
    _config.setdefault("video_languages", {})    # 单个影片 -> 指定源语言
    log(f"配置加载: 目录 {_config.get('watch_dirs', [])}")


def save_config():
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_config, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def safe_media_path(p: str) -> str | None:
    """规范化并校验路径必须在 MEDIA_ROOT 内，返回 None 表示越界。"""
    real_root = os.path.realpath(MEDIA_ROOT)
    real = os.path.realpath(p or MEDIA_ROOT)
    if real == real_root or real.startswith(real_root + os.sep):
        return real
    return None


def load_tasks():
    global _tasks
    if os.path.exists(TASKS_PATH):
        try:
            with open(TASKS_PATH, "r", encoding="utf-8") as f:
                _tasks = json.load(f)
        except Exception:
            _tasks = {}


def migrate_task_paths():
    """挂载点或目录变化后，按文件名把失效的任务路径映射到当前 watch_dirs。"""
    global _tasks
    dirs = _config.get("watch_dirs", [])
    if not dirs or not _tasks:
        return
    changed = False
    rebuilt = {}
    for tid, t in _tasks.items():
        vp = t.get("video", "")
        if vp and not os.path.isfile(vp):
            base = os.path.basename(vp)
            for d in dirs:
                cand = os.path.join(d, base)
                if os.path.isfile(cand):
                    t["video"] = cand
                    new_tid = task_id(cand)
                    t["id"] = new_tid
                    if new_tid != tid:
                        changed = True
                    tid = new_tid
                    break
        rebuilt[tid] = t
    if changed:
        _tasks = rebuilt
        save_tasks()
        log("已按文件名重新映射失效的任务路径")


def save_tasks():
    tmp = TASKS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_tasks, f, ensure_ascii=False, indent=2)
    os.replace(tmp, TASKS_PATH)


def get_ffmpeg() -> str:
    global _ffmpeg
    if _ffmpeg:
        return _ffmpeg
    try:
        import imageio_ffmpeg
        _ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        return _ffmpeg
    except Exception:
        pass
    _ffmpeg = "ffmpeg"
    return _ffmpeg


def task_id(path: str) -> str:
    return hashlib.md5(path.encode("utf-8")).hexdigest()[:16]


def is_video(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


def list_videos() -> list[dict]:
    """列出所有视频目录里的影片（供 Mac 应用显示）。"""
    result = []
    for d in _config.get("watch_dirs", []):
        try:
            for name in os.listdir(d):
                if not is_video(name):
                    continue
                full = os.path.join(d, name)
                if not os.path.isfile(full):
                    continue
                st = os.stat(full)
                result.append({
                    "name": name, "path": full, "size": st.st_size,
                    "mtime": st.st_mtime,
                    # 创建时间：macOS/APFS 有 birthtime，ext4 退化为 ctime
                    "ctime": getattr(st, "st_birthtime", None) or st.st_ctime,
                    "id": task_id(full),
                })
        except Exception as e:
            log(f"读取目录失败 {d}: {e}")
    result.sort(key=lambda x: x.get("mtime", 0), reverse=True)
    return result


_videos_cache = {"ts": 0.0, "dirs": None, "data": None}


def list_videos_cached(ttl: float = 3.0) -> list[dict]:
    """带缓存的影片清单。Mac 端每 2 秒轮询一次，避免反复扫几千个文件。"""
    now = time.time()
    dirs = tuple(_config.get("watch_dirs", []))
    if (_videos_cache["data"] is not None
            and _videos_cache["dirs"] == dirs
            and now - _videos_cache["ts"] < ttl):
        return [dict(v) for v in _videos_cache["data"]]
    data = list_videos()
    _videos_cache["ts"] = now
    _videos_cache["dirs"] = dirs
    _videos_cache["data"] = data
    return [dict(v) for v in data]


def video_duration(path: str) -> float:
    """用 ffmpeg -i 读取媒体时长（秒），拿不到返回 0。"""
    try:
        p = subprocess.run(
            [get_ffmpeg(), "-hide_banner", "-i", path],
            capture_output=True, text=True, timeout=60,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
        if m:
            h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return h * 3600 + mi * 60 + s
    except Exception:
        pass
    return 0.0


def extract_audio(video_path: str, audio_path: str, on_progress=None) -> bool:
    """提取 16kHz 单声道 mp3。on_progress(ratio) 用于上报 0-1 进度。"""
    cmd = [
        get_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
        "-i", video_path, "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "libmp3lame", "-b:a", "64k",
        "-progress", "pipe:1", "-nostats",
        audio_path,
    ]
    try:
        if not on_progress:
            subprocess.run(cmd, check=True, timeout=7200)
            return os.path.exists(audio_path) and os.path.getsize(audio_path) > 0

        duration = video_duration(video_path)
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1,
        )
        if duration > 0:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_us="):
                    raw = line.split("=", 1)[1]
                    if raw.isdigit():
                        ratio = int(raw) / 1_000_000 / duration
                        on_progress(max(0.0, min(ratio, 1.0)))
        else:
            proc.stdout.read()
        proc.wait(timeout=7200)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 退出码 {proc.returncode}")
        return os.path.exists(audio_path) and os.path.getsize(audio_path) > 0
    except Exception as e:
        log(f"音轨提取失败 {video_path}: {e}")
        return False


def do_extract(tid: str, video_path: str, name: str):
    audio_name = tid + ".mp3"
    audio_path = os.path.join(AUDIO_DIR, audio_name)

    def _upd(ratio: float):
        with _lock:
            t = _tasks.get(tid)
            if t:
                t["extract_percent"] = round(ratio * 100, 1)

    ok = extract_audio(video_path, audio_path, _upd)
    with _lock:
        t = _tasks.get(tid)
        if not t:
            return
        if ok:
            t["status"] = "pending"
            t["audio"] = audio_name
            t["extract_percent"] = 100.0
            log(f"音轨就绪: {name} ({os.path.getsize(audio_path)//1024} KB)")
        else:
            t["status"] = "failed"
            t["error"] = "音轨提取失败"
        t["updated"] = time.time()
        save_tasks()


def drop_audio(t: dict | None):
    """删除任务关联的音轨文件（字幕回传成功/取消后不再需要）。"""
    if not t:
        return
    name = t.get("audio")
    if not name:
        return
    p = os.path.join(AUDIO_DIR, name)
    try:
        if os.path.isfile(p):
            os.remove(p)
    except Exception:
        pass
    t.pop("audio", None)


def cleanup_once() -> tuple[int, int]:
    """删除不再需要的音轨文件，返回 (删除数, 释放字节数)。"""
    with _lock:
        # 已经结束的任务不再需要音轨（重跑会重新提取）
        for t in _tasks.values():
            if t.get("status") in ("done", "failed") and t.get("audio"):
                drop_audio(t)
        alive = {t.get("audio") for t in _tasks.values() if t.get("audio")}
    removed = freed = 0
    if os.path.isdir(AUDIO_DIR):
        for fn in os.listdir(AUDIO_DIR):
            if fn in alive:
                continue
            p = os.path.join(AUDIO_DIR, fn)
            try:
                freed += os.path.getsize(p)
                os.remove(p)
                removed += 1
            except Exception:
                pass
    return removed, freed


def cleanup_loop():
    """定时清理：避免处理过的影片留下大量音轨把 NAS 撑爆。"""
    while True:
        time.sleep(1800)   # 每 30 分钟
        try:
            removed, freed = cleanup_once()
            if removed:
                log(f"清理孤儿音轨 {removed} 个，释放 {freed // 1024 // 1024} MB")
        except Exception as e:
            log(f"清理任务异常: {e}")


def stale_loop():
    """回收僵尸任务：容器重启/进程被杀后，状态会永远停在中间态。"""
    while True:
        time.sleep(60)
        now = time.time()
        changed = False
        with _lock:
            for t in _tasks.values():
                st = t["status"]
                age = now - t.get("updated", 0)
                if age <= STALE_SECONDS:
                    continue
                if st == "processing":
                    # 音轨已就绪，放回队列让 Mac 端重新领取
                    t["status"] = "pending"
                    t["updated"] = now
                    changed = True
                elif st == "extracting":
                    # 抽音轨的线程已经不存在了，重试也不会自己好，标失败让用户重跑
                    t["status"] = "failed"
                    t["error"] = "音轨提取中断（服务重启或超时），请重试"
                    t["updated"] = now
                    changed = True
            if changed:
                save_tasks()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, html: str):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_file(self, path: str, content_type: str, filename: str = ""):
        if not os.path.exists(path):
            self._json({"error": "not found"}, 404)
            return
        size = os.path.getsize(path)

        # 支持 Range：浏览器播放视频时必须，否则拖不动进度条
        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and size > 0:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                g1, g2 = m.group(1), m.group(2)
                if g1:
                    start = int(g1)
                    end = int(g2) if g2 else size - 1
                elif g2:
                    start = max(0, size - int(g2))       # bytes=-N 取末尾
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206

        length = max(end - start + 1, 0)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if filename:
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass        # 播放器拖动/关闭会主动断开，属正常

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            self._html("<html><body><h2>字幕调度服务运行中</h2><p>请使用 Mac 桌面应用操作。</p></body></html>")
        elif path == "/api/stats":
            with _lock:
                stats = stats_of(_tasks)
            self._json(stats)
        elif path == "/api/browse":
            # 浏览 MEDIA_ROOT 下的子目录，供 Mac 应用选择影片目录
            req = qs.get("path", [""])[0] or MEDIA_ROOT
            target = safe_media_path(req)
            if target is None:
                self._json({"error": "路径越界"}, 400)
                return
            if not os.path.isdir(target):
                self._json({"error": "目录不存在"}, 404)
                return
            dirs = []
            try:
                for name in sorted(os.listdir(target), key=str.lower):
                    if name.startswith("."):
                        continue
                    full = os.path.join(target, name)
                    if not os.path.isdir(full):
                        continue
                    try:
                        nv = sum(1 for f in os.listdir(full) if is_video(f))
                        nsub = sum(1 for f in os.listdir(full) if os.path.isdir(os.path.join(full, f)))
                    except Exception:
                        nv = nsub = 0
                    dirs.append({"name": name, "path": full, "videos": nv, "subdirs": nsub})
            except Exception as e:
                self._json({"error": str(e)}, 500)
                return
            parent = None if target == os.path.realpath(MEDIA_ROOT) else os.path.dirname(target)
            try:
                videos_here = sum(1 for f in os.listdir(target) if is_video(f))
            except Exception:
                videos_here = 0
            self._json({
                "root": os.path.realpath(MEDIA_ROOT),
                "path": target,
                "parent": parent,
                "videos_here": videos_here,
                "dirs": dirs,
                "watched": _config.get("watch_dirs", []),
                "dir_languages": _config.get("dir_languages", {}),
            })
        elif path == "/api/config":
            self._json({
                "watch_dirs": _config.get("watch_dirs", []),
                "media_root": os.path.realpath(MEDIA_ROOT),
                "subtitle_suffix": _config.get("subtitle_suffix", ".zh.srt"),
                "dir_languages": _config.get("dir_languages", {}),
            })
        elif path == "/api/videos":
            videos = list_videos_cached()
            with _lock:
                task_map = {t["video"]: t for t in _tasks.values()}
            for v in videos:
                t = task_map.get(v["path"])
                v["task_status"] = t["status"] if t else None
                v["has_subtitle"] = bool(t and t.get("status") == "done")
                if t:
                    v["extract_percent"] = t.get("extract_percent")
                    v["error"] = t.get("error")
                    v["task_created"] = t.get("created")
                    v["task_updated"] = t.get("updated")   # 已完成即翻译完成时间
                    v["transcribe_model"] = t.get("transcribe_model")
                    v["translate_model"] = t.get("translate_model")
                    v["elapsed"] = t.get("elapsed")
                    v["detected_language"] = t.get("detected_language")

                # 语种：影片单独设置 > 任务里记下的 > 目录默认 > 自动识别
                d = os.path.dirname(v["path"])
                if v["path"] in _config["video_languages"]:
                    v["lang"], v["lang_source"] = _config["video_languages"][v["path"]], "video"
                elif t and t.get("want_language"):
                    v["lang"], v["lang_source"] = t["want_language"], "task"
                elif d in _config["dir_languages"]:
                    v["lang"], v["lang_source"] = _config["dir_languages"][d], "dir"
                else:
                    v["lang"], v["lang_source"] = "", "auto"
            self._json({"dirs": _config.get("watch_dirs", []), "videos": videos})
        elif path == "/api/tasks":
            with _lock:
                items = sorted(_tasks.values(), key=lambda t: t.get("created", 0), reverse=True)
            self._json({"tasks": items})
        elif path == "/api/claim":
            with _lock:
                cand = [t for t in _tasks.values() if t["status"] == "pending"]
                if not cand:
                    self._json({"task": None})
                    return
                t = cand[0]
                t["status"] = "processing"
                t["updated"] = time.time()
                save_tasks()
                info = dict(t)
            self._json({"task": info})
        elif path == "/api/audio":
            tid = qs.get("id", [""])[0]
            with _lock:
                t = _tasks.get(tid)
            if not t or not t.get("audio"):
                self._json({"error": "not found"}, 404)
                return
            self._serve_file(os.path.join(AUDIO_DIR, t["audio"]), "audio/mpeg")
        elif path == "/api/stream":
            # 浏览器在线播放：支持 Range，可拖动进度条
            p = qs.get("path", [""])[0]
            real = safe_media_path(p)
            if not real or not os.path.isfile(real):
                self._json({"error": "视频不存在"}, 404)
                return
            ext = os.path.splitext(real)[1].lower()
            ctype = {
                ".mp4": "video/mp4", ".m4v": "video/mp4",
                ".webm": "video/webm", ".mkv": "video/x-matroska",
                ".mov": "video/quicktime", ".avi": "video/x-msvideo",
            }.get(ext, "application/octet-stream")
            self._serve_file(real, ctype)

        elif path == "/api/task":
            tid = qs.get("id", [""])[0]
            with _lock:
                t = _tasks.get(tid)
            self._json({"task": t} if t else {"error": "not found"}, 200 if t else 404)
        elif path == "/api/subtitle-content":
            tid = qs.get("id", [""])[0]
            with _lock:
                t = _tasks.get(tid)
            if not t:
                self._json({"error": "not found"}, 404)
                return
            suffix = _config.get("subtitle_suffix", ".zh.srt")
            sub = os.path.join(
                os.path.dirname(t["video"]),
                os.path.splitext(os.path.basename(t["video"]))[0] + suffix,
            )
            if not os.path.isfile(sub):
                self._json({"error": "字幕文件不存在"}, 404)
                return
            with open(sub, "rb") as f:
                text = f.read().decode("utf-8", "replace")
            self._json({"content": text, "path": sub})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)

        if path == "/api/config":
            data = json.loads(body.decode("utf-8") or "{}")
            dirs = data.get("watch_dirs")
            if dirs is not None:
                cleaned = []
                for d in dirs:
                    p = safe_media_path(d)
                    if p and os.path.isdir(p):
                        cleaned.append(p)
                if not cleaned:
                    self._json({"error": "没有可用的目录"}, 400)
                    return
                with _lock:
                    _config["watch_dirs"] = cleaned
                    save_config()
                log(f"监视目录已切换: {cleaned}")
            self._json({"ok": True, "watch_dirs": _config.get("watch_dirs", [])})
        elif path == "/api/lang":
            # 设置影片或目录的源语言；language 为空表示恢复「自动识别」
            data = json.loads(body.decode("utf-8") or "{}")
            lang = (data.get("language") or "").strip().lower()
            if lang and not re.fullmatch(r"[a-z]{2,3}", lang):
                self._json({"error": "语种代码不合法"}, 400)
                return
            if "dir" in data:
                d = safe_media_path(data["dir"])
                if not d or not os.path.isdir(d):
                    self._json({"error": "目录不存在"}, 400)
                    return
                if lang:
                    _config["dir_languages"][d] = lang
                else:
                    _config["dir_languages"].pop(d, None)
                save_config()
                # 同步到该目录下还没开始转录的任务，改完立即生效
                n = 0
                with _lock:
                    for t in _tasks.values():
                        if t["status"] in ("pending", "extracting") \
                                and os.path.dirname(t["video"]) == d \
                                and t["video"] not in _config["video_languages"]:
                            t["want_language"] = lang or None
                            n += 1
                    if n:
                        save_tasks()
                log(f"目录默认语种: {d} -> {lang or '自动'}" + (f"（同步 {n} 个待处理任务）" if n else ""))
                self._json({"ok": True, "dir": d, "language": lang, "updated_tasks": n})
                return
            p = safe_media_path(data.get("path", ""))
            if not p or not os.path.isfile(p):
                self._json({"error": "影片不存在"}, 400)
                return
            if lang:
                _config["video_languages"][p] = lang
            else:
                _config["video_languages"].pop(p, None)
            save_config()
            # 同一部影片若在排队中，也一并更新
            tid = task_id(p)
            with _lock:
                t = _tasks.get(tid)
                if t and t["status"] in ("pending", "extracting"):
                    t["want_language"] = lang or _config["dir_languages"].get(os.path.dirname(p))
                    save_tasks()
            self._json({"ok": True, "path": p, "language": lang})

        elif path == "/api/subtitle/delete":
            # 删除已生成的 .srt，并把任务记录清掉（回到「未处理」）
            data = json.loads(body.decode("utf-8") or "{}")
            tid = data.get("id", "")
            with _lock:
                t = _tasks.get(tid)
                if not t:
                    self._json({"error": "任务不存在"}, 404)
                    return
                suffix = _config.get("subtitle_suffix", ".zh.srt")
                sp = t.get("subtitle_path") or os.path.join(
                    os.path.dirname(t["video"]),
                    os.path.splitext(os.path.basename(t["video"]))[0] + suffix)
                real = os.path.realpath(sp)
                if not real.startswith(os.path.realpath(MEDIA_ROOT) + os.sep):
                    self._json({"error": "路径越界"}, 400)
                    return
                removed = False
                if os.path.isfile(real):
                    try:
                        os.remove(real)
                        removed = True
                    except Exception as e:
                        self._json({"error": f"删除失败: {e}"}, 500)
                        return
                name = t.get("name", "")
                _tasks.pop(tid, None)
                save_tasks()
                log(f"删除字幕: {name}" + ("" if removed else "（文件不存在，仅清理记录）"))
            self._json({"ok": True, "removed": removed, "path": real})

        elif path == "/api/extract":
            data = json.loads(body.decode("utf-8") or "{}")
            paths = data.get("paths", [])
            lang_map = data.get("languages") or {}    # 可选：{路径: 语种}，前端直接指定
            created = []
            for video_path in paths:
                # 只允许操作 MEDIA_ROOT 内的文件，防止被诱导读取系统文件
                safe = safe_media_path(video_path)
                if not safe or not os.path.isfile(safe):
                    log(f"拒绝越界或不存在路径: {video_path}")
                    continue
                video_path = safe
                tid = task_id(video_path)
                # 语种优先级：本次指定 > 影片单独设置 > 目录默认 > 自动识别
                want = (lang_map.get(video_path)
                        or _config["video_languages"].get(video_path)
                        or _config["dir_languages"].get(os.path.dirname(video_path))
                        or None)
                with _lock:
                    # 只有正在进行的任务才跳过；已完成/失败的都允许重跑
                    if tid in _tasks and _tasks[tid]["status"] in ("extracting", "pending", "processing"):
                        continue
                    drop_audio(_tasks.get(tid))     # 重跑前先清掉旧音轨
                    name = os.path.basename(video_path)
                    _tasks[tid] = {
                        "id": tid, "video": video_path, "name": name,
                        "status": "extracting", "created": time.time(),
                        "updated": time.time(), "language": None, "error": None,
                        "want_language": want,
                        "detected_language": None,
                        "transcribe_model": None,
                        "translate_model": None,
                        "elapsed": None,
                    }
                    save_tasks()
                log(f"开始提取音轨: {name}" + (f"（指定语种 {want}）" if want else "（自动识别语种）"))
                threading.Thread(target=do_extract, args=(tid, video_path, name), daemon=True).start()
                created.append(tid)
            self._json({"ok": True, "created": created})
        elif path == "/api/cancel":
            data = json.loads(body.decode("utf-8") or "{}")
            tid = data.get("id")
            with _lock:
                if tid in _tasks and _tasks[tid]["status"] in ("extracting", "pending", "processing"):
                    _tasks[tid]["status"] = "failed"
                    _tasks[tid]["error"] = "已取消"
                    drop_audio(_tasks[tid])
                    save_tasks()
            self._json({"ok": True})
        elif path == "/api/reset-processing":
            # Mac 端启动时调用：把上次异常退出遗留的 processing 放回队列。
            # 只重置"已经卡住 min_age 秒以上"的，避免误伤另一个客户端正在跑的任务。
            try:
                min_age = float(qs.get("min_age", ["120"])[0])
            except (ValueError, IndexError):
                min_age = 120.0
            now = time.time()
            n = 0
            with _lock:
                for t in _tasks.values():
                    if t["status"] == "processing" and now - t.get("updated", 0) >= min_age:
                        t["status"] = "pending"
                        t["updated"] = now
                        n += 1
                if n:
                    save_tasks()
            if n:
                log(f"重置 {n} 个残留的 processing 任务")
            self._json({"ok": True, "reset": n})
        elif path == "/api/subtitle":
            tid, language, content, meta = parse_multipart(body, self.headers.get("Content-Type", ""))
            if not tid or not content:
                self._json({"error": "missing fields"}, 400)
                return
            with _lock:
                t = _tasks.get(tid)
                if not t:
                    self._json({"error": "unknown task"}, 404)
                    return
                suffix = _config.get("subtitle_suffix", ".zh.srt")
                sub_name = os.path.splitext(os.path.basename(t["video"]))[0] + suffix
                remote_sub = os.path.join(os.path.dirname(t["video"]), sub_name)
                try:
                    with open(remote_sub, "wb") as f:
                        f.write(content)
                    t["status"] = "done"
                    t["error"] = None
                    drop_audio(t)      # 字幕已落盘，音轨不再需要
                except Exception as e:
                    t["status"] = "failed"
                    t["error"] = f"写入字幕失败: {e}"
                t["language"] = language
                # 本次使用的模型 / 识别语种 / 总耗时（供清单展示和排序）
                t["detected_language"] = meta.get("detected_language") or language or None
                t["transcribe_model"] = meta.get("transcribe_model")
                t["translate_model"] = meta.get("translate_model")
                t["elapsed"] = meta.get("elapsed")
                t["subtitle_file"] = sub_name
                t["subtitle_path"] = remote_sub
                t["updated"] = time.time()
                save_tasks()
                log(f"字幕已回传: {t['name']} -> {remote_sub}")
            self._json({"ok": True})
        elif path == "/api/fail":
            data = json.loads(body.decode("utf-8") or "{}")
            tid = data.get("id")
            with _lock:
                if tid in _tasks:
                    t = _tasks[tid]
                    t["status"] = "failed"
                    t["error"] = data.get("error", "处理失败")
                    t["updated"] = time.time()
                    save_tasks()
            self._json({"ok": True})
        else:
            self._json({"error": "not found"}, 404)


def parse_multipart(body: bytes, content_type: str):
    m = re.search(r"boundary=(.+)", content_type)
    if not m:
        return None, None, None
    boundary = m.group(1).strip().strip('"').encode()
    parts = body.split(b"--" + boundary)
    fields = {}
    for part in parts:
        if b"Content-Disposition" not in part:
            continue
        header, _, data = part.partition(b"\r\n\r\n")
        if not data:
            continue
        data = data.rstrip(b"\r\n")
        nm = re.search(rb'name="([^"]+)"', header)
        if not nm:
            continue
        fields[nm.group(1).decode()] = data
    tid = fields.get("id", b"").decode("utf-8", "ignore")
    language = fields.get("language", b"").decode("utf-8", "ignore")
    # 附加元信息（用的什么模型、耗时多久），由 Mac 端以 JSON 字符串附带
    meta = {}
    raw_meta = fields.get("meta")
    if raw_meta:
        try:
            meta = json.loads(raw_meta.decode("utf-8", "ignore"))
        except Exception:
            meta = {}
    return tid, language, fields.get("subtitle"), meta


def stats_of(tasks: dict) -> dict:
    result = {"total": len(tasks), "extracting": 0, "pending": 0, "processing": 0, "done": 0, "failed": 0}
    for t in tasks.values():
        s = t.get("status")
        if s in result:
            result[s] += 1
    return result


def main():
    os.makedirs(WORK_DIR, exist_ok=True)
    os.makedirs(AUDIO_DIR, exist_ok=True)
    os.makedirs(SUB_DIR, exist_ok=True)
    load_config()
    load_tasks()
    migrate_task_paths()
    # 启动时先清一次历史遗留的音轨
    try:
        removed, freed = cleanup_once()
        if removed:
            log(f"启动清理：删除 {removed} 个残留音轨，释放 {freed // 1024 // 1024} MB")
    except Exception:
        pass
    log(f"服务启动，监听端口 {PORT}（手动触发模式）")
    threading.Thread(target=stale_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
