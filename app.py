#!/usr/bin/env python3
"""Mac 桌面应用后端：提供本地 API 供内嵌网页调用。

职责：
- 代理 NAS 调度服务的请求（列出视频、触发提取、查状态）
- 后台线程：领取音轨 → 本地转录翻译 → 回传字幕
- 提供本地翻译模型管理（切换模型）
"""
import os
import shutil
import sys
import threading
import time

# mlx-whisper 依赖 PATH 中的 ffmpeg；把 imageio-ffmpeg 提供的静态二进制链接出来
def _ensure_ffmpeg():
    link_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
    local_ffmpeg = os.path.join(link_dir, "ffmpeg")
    if os.path.exists(local_ffmpeg):
        os.environ["PATH"] = link_dir + os.pathsep + os.environ.get("PATH", "")
        return
    try:
        import imageio_ffmpeg
        import shutil
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        os.makedirs(link_dir, exist_ok=True)
        shutil.copy2(exe, local_ffmpeg)
        os.chmod(local_ffmpeg, 0o755)
        os.environ["PATH"] = link_dir + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass

_ensure_ffmpeg()

import requests
from flask import Flask, jsonify, request, Response, stream_with_context
import json
import re
import secrets
import socket
import subprocess

from model_utils import MODELS_DIR

from transcriber import transcribe, to_segments
from translator import Translator
from subtitle import write_srt, merge_adjacent_duplicates, clean_segments
import yaml

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 打包成 .app 后，代码在 app 包内，配置与 models 仍在项目目录，用环境变量指定
DATA_HOME = os.environ.get("NAS_SUBTITLE_HOME") or BASE_DIR
WEB_DIR = os.path.join(BASE_DIR, "web")
CONFIG_PATH = os.path.join(DATA_HOME, "config.yaml")

with open(CONFIG_PATH, "r", encoding="utf-8") as f:
    CONFIG = yaml.safe_load(f)

HUB = CONFIG.get("hub", {}).get("url", "http://127.0.0.1:8899").rstrip("/")
# 临时目录：配置留空时自动用项目下的 .cache，方便别人直接跑
_TEMP_CFG = (CONFIG.get("workdir") or {}).get("temp") or ""
TEMP = os.path.expanduser(_TEMP_CFG) if _TEMP_CFG else os.path.join(DATA_HOME, ".cache")
os.makedirs(TEMP, exist_ok=True)
os.makedirs(MODELS_DIR, exist_ok=True)


def _clean_temp():
    """启动时清掉上次异常退出残留的音轨/字幕临时文件。"""
    try:
        for fn in os.listdir(TEMP):
            if fn.lower().endswith((".mp3", ".srt", ".wav", ".m4a")):
                try:
                    os.remove(os.path.join(TEMP, fn))
                except OSError:
                    pass
    except Exception:
        pass


_clean_temp()


# ---------------- 局域网 Web 访问 ----------------
# 关闭时只监听 127.0.0.1（只有桌面应用自己能连）；
# 打开后监听 0.0.0.0，同一局域网的手机/平板用「地址 + 令牌」访问。
_SERVER_CFG = CONFIG.setdefault("server", {})
LAN_ACCESS = bool(_SERVER_CFG.get("lan_access", False))
TOKEN = _SERVER_CFG.get("token") or ""


def lan_ips() -> list[str]:
    """列出本机的局域网 IPv4 地址。

    不能只用 UDP 出口地址——开了 VPN/代理时那会返回虚拟网关，
    手机根本连不上。这里枚举所有网卡，并让私有网段优先。
    """
    found: list[str] = []
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
        found = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out)
    except Exception:
        found = []
    if not found:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            found = [s.getsockname()[0]]
        except Exception:
            pass
        finally:
            s.close()

    uniq, seen = [], set()
    for ip in found:
        if ip.startswith("127.") or ip in seen:
            continue
        seen.add(ip)
        uniq.append(ip)

    def rank(ip: str) -> int:
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip):
            return 2
        return 3

    return sorted(uniq, key=rank)


def lan_ip() -> str:
    ips = lan_ips()
    return ips[0] if ips else "127.0.0.1"


def ensure_token() -> str:
    """首次开启局域网访问时生成一个短令牌，方便手机上手动输入。"""
    global TOKEN
    if not TOKEN:
        TOKEN = secrets.token_hex(4)
        CONFIG.setdefault("server", {})["token"] = TOKEN
        try:
            _write_yaml_section("server")
        except Exception:
            pass
    return TOKEN


app = Flask(__name__, static_folder=WEB_DIR, static_url_path="")

# 页面与静态图标允许加载（不含数据），数据接口靠令牌保护
_PUBLIC_PATHS = {
    "/", "/index.html", "/manifest.json",
    "/apple-touch-icon.png", "/icon-192.png", "/icon-512.png", "/favicon.ico",
}


@app.before_request
def _auth_guard():
    if not LAN_ACCESS:
        return None
    if request.remote_addr in ("127.0.0.1", "::1"):
        return None                      # 桌面应用内嵌窗口免令牌
    if request.path in _PUBLIC_PATHS or request.path.startswith("/static/"):
        return None
    if request.args.get("t") == TOKEN or request.cookies.get("ns_token") == TOKEN:
        return None
    return jsonify({
        "error": "unauthorized",
        "hint": "需要访问令牌。请在 Mac 应用「设置 → 局域网访问」里扫码，或复制完整链接",
    }), 401


@app.after_request
def _remember_token(resp):
    # 扫码进来的链接带 ?t=xxx，校验通过后记住，后续请求不再需要
    if LAN_ACCESS and request.args.get("t") == TOKEN and not request.cookies.get("ns_token"):
        resp.set_cookie("ns_token", TOKEN, max_age=365 * 86400,
                        httponly=True, samesite="Lax")
    return resp


# 处理中标志，避免并发领取
_processing = False
_logs: list[str] = []

# 实时进度：{task_id: {"stage": 阶段名, "percent": 0-100, "detail": 细节}}
_progress: dict[str, dict] = {}
_progress_lock = threading.Lock()

# 全局翻译器引用（供设置面板查询/释放模型）
_translator: "Translator | None" = None
_translator_lock = threading.Lock()

# 模型下载状态（供前端轮询显示进度条 / 取消）
_dl = {
    "active": False, "repo": "", "name": "", "percent": 0.0,
    "file": "", "done_mb": 0.0, "total_mb": 0.0, "speed": 0.0,
    "preparing": False, "error": "", "cancelled": False,
    "started": 0.0, "elapsed": 0.0, "total_gb": 0.0,
}
_dl_lock = threading.Lock()
_dl_proc = None

# 解析 download-models.py 的输出
_RE_PROG = re.compile(
    r"\[([^\]]+)\]\s+([\d.]+)%\s+(\d+)/(\d+) MB\s+([\d.]+) MB/s(?:\s+\|\s+总体\s+([\d.]+)%)?"
)
_RE_FILE = re.compile(r"^\s+下载 (\S+) \(([\d.]+) MB\)")
_RE_TOTAL = re.compile(r"总计 ([\d.]+) GB")


def _dl_reset(**kw):
    with _dl_lock:
        _dl.update({
            "active": False, "repo": "", "name": "", "percent": 0.0,
            "file": "", "done_mb": 0.0, "total_mb": 0.0, "speed": 0.0,
            "preparing": False, "error": "", "cancelled": False,
            "started": 0.0, "elapsed": 0.0, "total_gb": 0.0,
        })
        _dl.update(kw)


def _dl_feed(line: str):
    """从下载器的一行输出里提取进度信息。"""
    line = line.rstrip()
    with _dl_lock:
        m = _RE_TOTAL.search(line)
        if m:
            _dl["total_gb"] = float(m.group(1))
            _dl["preparing"] = False
            return
        m = _RE_FILE.search(line)
        if m:
            _dl["file"] = m.group(1)
            _dl["preparing"] = False
            return
        m = _RE_PROG.search(line)
        if m:
            _dl["preparing"] = False
            _dl["file"] = m.group(1)
            _dl["done_mb"] = float(m.group(3))
            _dl["total_mb"] = float(m.group(4))
            _dl["speed"] = float(m.group(5))
            per_file = float(m.group(2))
            _dl["percent"] = float(m.group(6)) if m.group(6) else per_file
            return


def _dl_actual_size(name: str) -> int:
    """模型目录当前占用的字节数（用来算真实进度）。"""
    p = os.path.join(MODELS_DIR, name)
    total = 0
    try:
        for r, _d, fs in os.walk(p):
            for f in fs:
                try:
                    total += os.path.getsize(os.path.join(r, f))
                except OSError:
                    pass
    except Exception:
        pass
    return total

# 各阶段在整个流程里占的进度区间
_STAGE_DOWNLOAD = (0, 8)
_STAGE_TRANSCRIBE = (8, 68)
_STAGE_TRANSLATE = (68, 95)
_STAGE_UPLOAD = (95, 100)


def set_progress(tid: str, stage: str, ratio: float, detail: str = ""):
    """ratio 为该阶段内部的完成比例 0-1。"""
    r = max(0.0, min(1.0, ratio))
    with _progress_lock:
        _progress[tid] = {
            "stage": stage,
            "percent": round(r * 100, 1),
            "detail": detail,
        }


def clear_progress(tid: str):
    with _progress_lock:
        _progress.pop(tid, None)


def add_log(msg: str):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    _logs.append(line)
    if len(_logs) > 200:
        _logs.pop(0)


def hub_get(path: str, **kwargs):
    r = requests.get(f"{HUB}{path}", timeout=kwargs.pop("timeout", 20), **kwargs)
    r.raise_for_status()
    return r.json()


def hub_post(path: str, **kwargs):
    r = requests.post(f"{HUB}{path}", timeout=kwargs.pop("timeout", 20), **kwargs)
    r.raise_for_status()
    return r.json()


def _span(stage_span: tuple[int, int], inner: float) -> float:
    """把阶段内部比例（0-1）映射成全局比例（0-1）。"""
    lo, hi = stage_span
    i = max(0.0, min(1.0, inner))
    return (lo + (hi - lo) * i) / 100.0


def worker_loop():
    """后台线程：循环领取音轨任务并处理。"""
    global _processing, _translator
    with _translator_lock:
        _translator = Translator(CONFIG)
        translator = _translator
    idle = int((CONFIG.get("hub") or {}).get("poll_interval", 4))

    # 上次异常退出（强杀/断电）会把任务卡在 processing，启动时先放回队列。
    # 只重置卡住超过 2 分钟的，避免误伤另一个正在跑的客户端。
    try:
        n = hub_post("/api/reset-processing?min_age=120").get("reset", 0)
        if n:
            add_log(f"已重置 {n} 个上次中断的任务")
    except Exception:
        pass

    while True:
        if _processing:
            time.sleep(2)
            continue
        try:
            task = hub_get("/api/claim", timeout=15).get("task")
        except Exception as e:
            time.sleep(idle)
            continue
        if not task:
            time.sleep(idle)
            continue

        _processing = True
        tid, name = task["id"], task["name"]
        audio_path = local_srt = None
        t0 = time.time()          # 用于统计整片处理耗时
        try:
            add_log(f"领取任务：{name}")

            # ---- 下载音轨（0-8%）----
            audio_name = task.get("audio", tid + ".mp3")
            audio_path = os.path.join(TEMP, audio_name)
            with requests.get(f"{HUB}/api/audio", params={"id": tid}, stream=True, timeout=300) as r:
                r.raise_for_status()
                total_bytes = int(r.headers.get("Content-Length") or 0)
                got = 0
                with open(audio_path, "wb") as f:
                    for chunk in r.iter_content(1024 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        got += len(chunk)
                        if total_bytes:
                            set_progress(tid, "下载音轨", _span(_STAGE_DOWNLOAD, got / total_bytes),
                                         f"{got // 1024}/{total_bytes // 1024} KB")
            add_log(f"音轨已下载 ({os.path.getsize(audio_path)//1024} KB)")

            # ---- 转录（8-68%）----
            tc = CONFIG["transcribe"]
            # 语种优先级：任务指定（影片/目录级）> 全局配置 > 自动识别
            want_lang = task.get("want_language") or tc.get("language")
            if want_lang:
                add_log(f"转录中（{tc['model']}，指定语种 {want_lang}）...")
            else:
                add_log(f"转录中（{tc['model']}，自动识别语种）...")
            set_progress(tid, "转录", _span(_STAGE_TRANSCRIBE, 0))
            _last = [0.0]

            def _tc_cb(done, total):
                now = time.time()
                if total and done < total and now - _last[0] < 0.3:
                    return
                _last[0] = now
                set_progress(tid, "转录", _span(_STAGE_TRANSCRIBE, done / total if total else 0))

            result = transcribe(
                audio_path, model=tc["model"],
                language=want_lang, initial_prompt=tc.get("initial_prompt", ""),
                progress_cb=_tc_cb,
            )
            lang = result.get("language")
            segments = to_segments(result)
            segments = merge_adjacent_duplicates(segments)
            if not segments:
                raise RuntimeError("未检测到有效人声对白（可能是纯音乐/无人声影片）")
            add_log(f"转录完成，语言={lang}，{len(segments)} 条")

            # ---- 翻译（68-95%）----
            if (lang or "").lower().startswith("zh"):
                add_log("原片为中文，跳过翻译")
                translated = segments
                set_progress(tid, "翻译", _span(_STAGE_TRANSLATE, 1))
            else:
                add_log("本地翻译中...")
                set_progress(tid, "翻译", _span(_STAGE_TRANSLATE, 0))

                def _tr_cb(done, total):
                    set_progress(tid, "翻译", _span(_STAGE_TRANSLATE, done / total if total else 0))

                translated = translator.translate_segments(segments, lang, progress_cb=_tr_cb)

            # 生成字幕（最后一道清理：水印署名、拟声幻觉、长静音段）
            translated = clean_segments(translated)
            if not translated:
                raise RuntimeError("清理幻觉后无有效字幕内容（可能整片无对白）")
            suffix = CONFIG["subtitle"].get("suffix", ".zh.srt")
            sub_name = os.path.splitext(name)[0] + suffix
            local_srt = os.path.join(TEMP, sub_name)
            write_srt(translated, local_srt)

            # ---- 回传（95-100%）----
            elapsed = round(time.time() - t0, 1)
            meta = {
                "detected_language": lang,
                "transcribe_model": os.path.basename(str(tc["model"]).rstrip("/")),
                "translate_model": os.path.basename(
                    str(CONFIG["translate"].get("model", "")).rstrip("/")),
                "elapsed": elapsed,
            }
            set_progress(tid, "回传字幕", _span(_STAGE_UPLOAD, 0.3))
            with open(local_srt, "rb") as f:
                files = {"subtitle": (sub_name, f, "application/x-subrip")}
                requests.post(f"{HUB}/api/subtitle", files=files,
                              data={"id": tid, "language": lang or "",
                                    "meta": json.dumps(meta, ensure_ascii=False)},
                              timeout=180)
            add_log(f"✓ 完成：{sub_name}（耗时 {elapsed}s）")
        except Exception as e:
            add_log(f"✗ 失败：{name} - {e}")
            try:
                requests.post(f"{HUB}/api/fail", json={"id": tid, "error": str(e)}, timeout=15)
            except Exception:
                pass
        finally:
            clear_progress(tid)
            for p in (audio_path, local_srt):
                if p and p.startswith(TEMP) and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            # 按设置决定任务结束后是否保留模型（释放内存 / 常驻加速）
            if not CONFIG["translate"].get("keep_loaded", True):
                try:
                    translator.unload()
                    add_log("已释放翻译模型内存")
                except Exception:
                    pass
            _processing = False


@app.route("/")
def index():
    return app.send_static_file("index.html")


@app.route("/api/videos")
def videos():
    try:
        data = hub_get("/api/videos")
    except Exception as e:
        return jsonify({"error": str(e), "dirs": [], "videos": []}), 500
    # 并入本机的实时处理进度
    with _progress_lock:
        snap = dict(_progress)
    for v in data.get("videos", []):
        p = snap.get(v.get("id"))
        if p:
            v["progress"] = p
    return jsonify(data)


@app.route("/api/tasks")
def tasks():
    try:
        return jsonify(hub_get("/api/tasks"))
    except Exception as e:
        return jsonify({"error": str(e), "tasks": []}), 500


@app.route("/api/stats")
def stats():
    try:
        return jsonify(hub_get("/api/stats"))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/extract", methods=["POST"])
def extract():
    data = request.json or {}
    paths = data.get("paths", [])
    try:
        payload = {"paths": paths}
        if data.get("languages"):
            payload["languages"] = data["languages"]
        return jsonify(hub_post("/api/extract", json=payload))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/lang", methods=["POST"])
def set_language():
    """设置影片或目录的源语言（转发给 NAS 保存）。"""
    data = request.json or {}
    try:
        r = hub_post("/api/lang", json=data)
        if data.get("language"):
            target = data.get("dir") or data.get("path", "")
            add_log(f"语种设为 {data['language']}：{os.path.basename(target) or target}")
        return jsonify(r)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/cancel", methods=["POST"])
def cancel():
    tid = request.json.get("id")
    try:
        return jsonify(hub_post("/api/cancel", json={"id": tid}))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/download", methods=["POST"])
def download_subtitle():
    """取字幕内容（用于应用内预览）。"""
    tid = request.json.get("id")
    try:
        d = hub_get("/api/subtitle-content", params={"id": tid})
        return jsonify({"path": d.get("path"), "content": d.get("content", "")})
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return jsonify({"error": "字幕文件不存在或尚未生成"}), 404
        return jsonify({"error": str(e)}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _srt_to_vtt(srt: str) -> str:
    """SRT 转 WebVTT：丢掉序号行，时间戳逗号换点。"""
    out = ["WEBVTT", ""]
    for ln in (srt or "").replace("\r\n", "\n").split("\n"):
        s = ln.rstrip()
        if not s.strip():
            out.append("")
            continue
        if re.fullmatch(r"\d+", s.strip()):
            continue
        out.append(re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", s))
    return "\n".join(out)


@app.route("/api/stream")
def stream_video():
    """把 NAS 上的视频以流的形式转给浏览器（支持 Range 拖动）。"""
    path = request.args.get("path", "")
    fwd = {}
    if request.headers.get("Range"):
        fwd["Range"] = request.headers["Range"]
    try:
        r = requests.get(f"{HUB}/api/stream", params={"path": path},
                         headers=fwd, stream=True, timeout=60)
    except Exception as e:
        return jsonify({"error": f"无法连接 NAS：{e}"}), 502

    resp = Response(
        stream_with_context(r.iter_content(chunk_size=256 * 1024)),
        status=r.status_code,
        content_type=r.headers.get("Content-Type", "video/mp4"),
    )
    for h in ("Content-Range", "Accept-Ranges", "Content-Length"):
        if h in r.headers:
            resp.headers[h] = r.headers[h]
    return resp


@app.route("/api/subtitle/vtt")
def subtitle_vtt():
    """把已生成的 SRT 转成浏览器 <track> 能用的 VTT。"""
    tid = request.args.get("id", "")
    try:
        d = hub_get("/api/subtitle-content", params={"id": tid})
        vtt = _srt_to_vtt(d.get("content", ""))
    except Exception:
        vtt = "WEBVTT\n"
    return Response(vtt, content_type="text/vtt; charset=utf-8")


@app.route("/api/subtitle/delete", methods=["POST"])
def delete_subtitle():
    """删除 NAS 上的字幕文件。"""
    data = request.json or {}
    try:
        r = hub_post("/api/subtitle/delete", json={"id": data.get("id", "")})
        if r.get("ok"):
            add_log(f"已删除字幕：{data.get('name', '')}")
        return jsonify(r)
    except requests.HTTPError as e:
        # 多端同时操作：字幕可能刚在另一端被删掉，给友好提示而不是原始报错
        code = e.response.status_code if e.response is not None else 0
        msg = ("字幕不存在或已被删除（可能在其他端刚删过）"
               if code == 404 else f"删除失败：NAS 返回 {code}")
        return jsonify({"error": msg}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/logs")
def logs():
    return jsonify({"logs": _logs[-50:]})


def _model_stat(name: str) -> dict:
    """统计单个模型目录：大小、文件数、是否完整。

    完整性不能只看「有 config.json + 一个权重文件」——
    分片下载中断时这两样都在，但模型根本加载不了。
    有 model.safetensors.index.json 就按它核对分片是否齐全。
    """
    p = os.path.join(MODELS_DIR, name)
    size = files = 0
    has_cfg = has_w = bad = has_index = False
    for root, _dirs, fs in os.walk(p):
        for f in fs:
            try:
                size += os.path.getsize(os.path.join(root, f))
                files += 1
            except OSError:
                continue
            if f == "config.json":
                has_cfg = True
            if f.endswith((".safetensors", ".npz", ".bin")):
                has_w = True
            if f.endswith((".tmp", ".incomplete", ".part")):
                bad = True
            if f == "model.safetensors.index.json":
                has_index = True

    missing = []
    if has_index:
        try:
            with open(os.path.join(p, "model.safetensors.index.json"), encoding="utf-8") as f:
                want = set((json.load(f) or {}).get("weight_map", {}).values())
            missing = sorted(want - set(os.listdir(p)))
        except Exception:
            pass

    complete = has_cfg and has_w and not bad and not missing
    return {
        "id": name,
        "path": p,
        "size_gb": round(size / 1024 ** 3, 2),
        "files": files,
        "ready": complete,
        "missing": missing[:5],
        "partial": (not complete) and size > 0,
    }


@app.route("/api/models")
def models():
    """列出本地 models/ 目录里的所有模型（含未下载完的）+ 推荐可下载的模型。"""
    from translator import RECOMMENDED_MODELS
    from model_utils import resolve_model

    with _dl_lock:
        dl_name = _dl["name"] if _dl["active"] else ""
    with _translator_lock:
        loaded = _translator.loaded_model() if _translator else None
    loaded_name = os.path.basename(loaded.rstrip("/")) if loaded else ""

    local = []
    if os.path.isdir(MODELS_DIR):
        for d in sorted(os.listdir(MODELS_DIR)):
            if not os.path.isdir(os.path.join(MODELS_DIR, d)):
                continue
            st = _model_stat(d)
            st["in_use"] = (d == loaded_name)
            st["downloading"] = (d == dl_name)
            local.append(st)

    ready = [m["id"] for m in local if m["ready"]]
    cur = CONFIG["translate"]["model"]
    cur_name = os.path.basename(cur.rstrip("/")) if cur else ""
    return jsonify({
        "models": ready,
        "current": cur_name,
        "current_config": cur,
        "current_resolved": resolve_model(cur),
        "local": local,
        "recommended": RECOMMENDED_MODELS,
        "models_dir": MODELS_DIR,
        "disk_free_gb": round(shutil.disk_usage(MODELS_DIR).free / 1024 ** 3, 1)
        if os.path.isdir(MODELS_DIR) else 0,
    })


@app.route("/api/models/reveal", methods=["POST"])
def reveal_model():
    """在访达里定位模型目录；name 为空时打开整个 models 目录。"""
    name = (request.json or {}).get("name", "")
    if name:
        p = _safe_model_path(name)
        if not p:
            return jsonify({"error": "模型名不合法"}), 400
        if not os.path.isdir(p):
            return jsonify({"error": "模型目录不存在"}), 404
    else:
        p = MODELS_DIR
    try:
        subprocess.run(["open", "-R", p] if os.path.isdir(p) else ["open", MODELS_DIR],
                       check=False)
        return jsonify({"ok": True, "path": p})
    except Exception as e:
        return jsonify({"error": f"无法打开访达：{e}"}), 500


@app.route("/api/models/delete", methods=["POST"])
def delete_model():
    """删除模型目录。

    会先卸掉内存里的这个模型；如果配置正指向它，自动切到另一个可用模型，
    避免"删完应用找不到模型"。
    """
    global CONFIG
    name = (request.json or {}).get("name", "")
    p = _safe_model_path(name)
    if not p:
        return jsonify({"error": "模型名不合法"}), 400
    if not os.path.isdir(p):
        return jsonify({"error": "模型不存在"}), 404

    with _dl_lock:
        if _dl["active"] and _dl["name"] == name:
            return jsonify({"error": "这个模型正在下载，请先取消下载"}), 409

    # 回收磁盘
    try:
        freed = sum(
            os.path.getsize(os.path.join(r, f))
            for r, _d, fs in os.walk(p) for f in fs
            if os.path.exists(os.path.join(r, f))
        )
    except Exception:
        freed = 0

    # 如果内存里正加载着它，先卸载
    with _translator_lock:
        if _translator and _translator.is_loaded():
            cur_loaded = os.path.basename((_translator.loaded_model() or "").rstrip("/"))
            if cur_loaded == name:
                _translator.unload()

    try:
        shutil.rmtree(p)
    except Exception as e:
        return jsonify({"error": f"删除失败：{e}"}), 500

    # 配置还指向它的话，换一个
    cur = CONFIG["translate"]["model"]
    if os.path.basename((cur or "").rstrip("/")) == name:
        remain = [d for d in os.listdir(MODELS_DIR)
                  if os.path.isdir(os.path.join(MODELS_DIR, d)) and _model_stat(d)["ready"]]
        CONFIG["translate"]["model"] = f"models/{remain[0]}" if remain else ""
        try:
            _write_translate_section()
        except Exception:
            pass
        with _translator_lock:
            if _translator:
                _translator.apply_config(CONFIG)
        add_log(f"已删除当前模型，自动切换到：{CONFIG['translate']['model'] or '（无可用模型）'}")

    add_log(f"已删除模型：{name}（释放 {freed / 1024 ** 3:.2f} GB）")
    return jsonify({"ok": True, "freed_gb": round(freed / 1024 ** 3, 2)})


def _safe_model_path(name: str) -> str | None:
    """把模型名解析成 models/ 下的路径，拒绝任何越界写法。"""
    if not name or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name) or ".." in name:
        return None
    base = os.path.realpath(MODELS_DIR)
    p = os.path.realpath(os.path.join(base, name))
    return p if p.startswith(base + os.sep) else None


@app.route("/api/model/pull", methods=["POST"])
def pull_model():
    """下载模型：流式读取下载器输出，实时上报进度，可随时取消。"""
    global _dl_proc
    data = request.json or {}
    repo = (data.get("repo") or "").strip()
    name = (data.get("name") or repo.split("/")[-1]).strip().lower()
    if not repo:
        return jsonify({"error": "缺少模型仓库名，例如 mlx-community/Qwen2.5-14B-Instruct-4bit"}), 400
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
        return jsonify({"error": "模型名只能包含字母、数字和 . _ -"}), 400

    with _dl_lock:
        if _dl["active"]:
            return jsonify({"error": f"已有下载在进行：{_dl['name']}，请先取消"}), 409

    try:
        free = shutil.disk_usage(MODELS_DIR).free
        if free < 3 * 1024 ** 3:
            return jsonify({
                "error": f"磁盘剩余 {free / 1024 ** 3:.1f} GB，空间不足（至少留 3 GB 余量）"
            }), 400
    except Exception:
        pass

    script = os.path.join(BASE_DIR, "download-models.py")
    if not os.path.exists(script):
        return jsonify({"error": "找不到 download-models.py"}), 500

    def run():
        global _dl_proc
        _dl_reset(active=True, repo=repo, name=name, preparing=True, started=time.time())
        add_log(f"开始下载模型：{repo}")
        code = -1
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", script, "--repo", repo, "--name", name],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
            )
            _dl_proc = proc
            assert proc.stdout is not None
            for line in proc.stdout:
                _dl_feed(line)
            code = proc.wait()
        except Exception as e:
            with _dl_lock:
                _dl["active"] = False
                _dl["error"] = str(e)
            add_log(f"✗ 模型下载异常：{e}")
            return
        finally:
            _dl_proc = None

        with _dl_lock:
            cancelled = _dl["cancelled"]
            _dl["active"] = False
            _dl["speed"] = 0.0
            _dl["elapsed"] = time.time() - (_dl["started"] or time.time())
            if cancelled:
                _dl["error"] = "已停止"
            elif code != 0:
                _dl["error"] = "下载未完成（详见日志）"
            else:
                _dl["percent"] = 100.0

        if cancelled:
            add_log(f"模型下载已停止：{name}（已下载的部分保留，重新下载会续传）")
        elif code == 0:
            add_log(f"✓ 模型下载完成：{name}")
        else:
            add_log(f"✗ 模型下载失败：{name}")

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"ok": True, "repo": repo, "name": name})


@app.route("/api/model/progress")
def model_progress():
    """前端轮询：当前下载进度。

    百分比优先按「磁盘实际占用 / 预期总大小」算——
    下载器只在每 3 秒打印一次，小文件秒下完时根本来不及输出，
    只看输出会一直停在 0%。
    """
    with _dl_lock:
        d = dict(_dl)
    if d.get("active"):
        if d.get("total_gb"):
            size = _dl_actual_size(d["name"])
            d["percent"] = round(min(size / (d["total_gb"] * 1024 ** 3) * 100, 99.9), 1)
            d["done_mb"] = round(size / 1024 ** 2, 1)
            d["total_mb"] = round(d["total_gb"] * 1024, 1)
        if d.get("started"):
            d["elapsed"] = round(time.time() - d["started"], 1)
    return jsonify(d)


@app.route("/api/model/cancel", methods=["POST"])
def cancel_pull():
    """停止下载。已下载的分片保留，下次续传。"""
    global _dl_proc
    with _dl_lock:
        if not _dl["active"]:
            return jsonify({"ok": True, "note": "当前没有下载任务"})
        _dl["cancelled"] = True
        proc = _dl_proc
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return jsonify({"ok": True})


@app.route("/api/model/switch", methods=["POST"])
def switch_model():
    """切换翻译模型：更新配置并释放旧模型（下次翻译自动加载新模型）。"""
    global CONFIG
    model = request.json.get("model", "")
    if not model:
        return jsonify({"error": "缺少模型名"}), 400
    from model_utils import MODELS_DIR
    # 本地目录名 -> models/xxx；绝对路径 / 仓库名原样
    if os.path.isdir(os.path.join(MODELS_DIR, model)):
        model = "models/" + model
    CONFIG["translate"]["model"] = model
    try:
        _write_translate_section()
        with _translator_lock:
            if _translator:
                _translator.unload()          # 换模型必须重新加载
                _translator.apply_config(CONFIG)
        add_log(f"切换翻译模型：{model}（下次翻译时加载）")
        return jsonify({"ok": True, "model": model, "loaded": False})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/browse")
def browse():
    """浏览 NAS 上的目录（代理到 NAS 服务）。"""
    p = request.args.get("path", "")
    try:
        return jsonify(hub_get("/api/browse", params={"path": p} if p else {}))
    except Exception as e:
        return jsonify({"error": str(e), "dirs": []}), 500


@app.route("/api/dirs", methods=["GET", "POST"])
def dirs():
    """读取/切换 NAS 上的监视目录。"""
    try:
        if request.method == "GET":
            return jsonify(hub_get("/api/config"))
        data = request.json or {}
        r = hub_post("/api/config", json={"watch_dirs": data.get("watch_dirs", [])})
        add_log(f"切换监视目录：{'、'.join(r.get('watch_dirs') or [])}")
        return jsonify(r)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _write_yaml_section(section: str):
    """把 CONFIG[section] 写回 config.yaml（只替换该段，保留其余内容）。"""
    import re as _re
    block = yaml.dump(
        {section: CONFIG[section]},
        allow_unicode=True, sort_keys=False, default_flow_style=False,
    )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        text = f.read()
    pattern = rf"^{section}:\n(?:[ \t]+[^\n]*\n|\s*\n)*"
    new_text, n = _re.subn(pattern, block, text, flags=_re.M)
    if not n:
        new_text = text.rstrip() + "\n\n" + block
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write(new_text)


def _write_translate_section():
    _write_yaml_section("translate")


def _ping_hub(timeout: float = 4.0) -> bool:
    """探测 NAS 端服务是否可达。"""
    try:
        return requests.get(f"{HUB}/api/stats", timeout=timeout).status_code == 200
    except Exception:
        return False


@app.route("/api/hub", methods=["GET", "POST"])
def hub_config():
    """查看/设置 NAS 端地址（首次使用时引导用户填写）。"""
    global HUB
    if request.method == "GET":
        return jsonify({"url": HUB, "alive": _ping_hub()})

    data = request.json or {}
    url = (data.get("url") or "").strip().rstrip("/")
    if not url:
        return jsonify({"error": "请填写 NAS 地址"}), 400
    if not url.startswith(("http://", "https://")):
        url = "http://" + url

    old = HUB
    HUB = url
    alive = _ping_hub()
    if not alive and not data.get("force"):
        HUB = old
        return jsonify({
            "error": f"连不上 {url}\n\n请确认：\n1. NAS 端 Docker 服务已启动\n"
                     f"2. 端口正确（默认 8899）\n3. Mac 与 NAS 在同一局域网",
            "alive": False,
        }), 400

    CONFIG["hub"]["url"] = url
    try:
        _write_yaml_section("hub")
    except Exception as e:
        add_log(f"写入 NAS 地址失败：{e}")
    add_log(f"NAS 地址已设置为 {url}")
    return jsonify({"ok": True, "url": url, "alive": alive})


@app.route("/api/network", methods=["GET", "POST"])
def network_config():
    """局域网 Web 访问：查看地址/二维码，或开关该功能。"""
    global LAN_ACCESS
    if request.method == "POST":
        data = request.json or {}
        if "lan_access" in data:
            LAN_ACCESS = bool(data["lan_access"])
            CONFIG.setdefault("server", {})["lan_access"] = LAN_ACCESS
            if LAN_ACCESS:
                ensure_token()
            try:
                _write_yaml_section("server")
            except Exception as e:
                add_log(f"写入网络配置失败：{e}")
            add_log(f"局域网访问已{'开启' if LAN_ACCESS else '关闭'}，重启应用后生效")
        return jsonify({"ok": True, "lan_access": LAN_ACCESS, "restart_required": True})

    ips = lan_ips()
    ip = ips[0] if ips else "127.0.0.1"
    enabled = LAN_ACCESS
    token = TOKEN if enabled else ""
    url = f"http://{ip}:8787/?t={token}" if (enabled and token) else ""
    alt_urls = [f"http://{x}:8787/?t={token}" for x in ips[1:4]] if (enabled and token) else []

    qr_svg = ""
    if url:
        try:
            import io as _io
            import qrcode
            import qrcode.image.svg
            q = qrcode.QRCode(box_size=8, border=2,
                              image_factory=qrcode.image.svg.SvgPathImage)
            q.add_data(url)
            q.make(fit=True)
            buf = _io.BytesIO()
            q.make_image().save(buf)
            raw = buf.getvalue().decode("utf-8")
            qr_svg = raw.split("?>", 1)[-1].strip()      # 去掉 XML 声明，方便内联
        except Exception:
            qr_svg = ""

    return jsonify({
        "lan_access": enabled,
        "ip": ip,
        "ips": ips,
        "port": 8787,
        "token": token,
        "url": url,
        "alt_urls": alt_urls,
        "qr_svg": qr_svg,
        "has_qr": bool(qr_svg),
    })


@app.route("/api/settings", methods=["GET", "POST"])
def settings():
    """翻译参数与模型生命周期设置。"""
    global CONFIG
    tr = CONFIG["translate"]
    if request.method == "GET":
        with _translator_lock:
            loaded = bool(_translator and _translator.is_loaded())
            loaded_id = _translator.loaded_model() if _translator else None
        return jsonify({
            "translate": {
                "model": tr.get("model"),
                "batch_size": tr.get("batch_size", 15),
                "context_size": tr.get("context_size", 0),
                "max_tokens": tr.get("max_tokens", 2048),
                "temperature": tr.get("temperature", 0.2),
                "keep_loaded": tr.get("keep_loaded", True),
                "target_language": tr.get("target_language", "简体中文"),
            },
            "model_loaded": loaded,
            "model_loaded_id": loaded_id,
        })

    data = request.json or {}
    casts = {
        "batch_size": int, "context_size": int, "max_tokens": int,
        "temperature": float, "keep_loaded": bool, "target_language": str,
    }
    for k, cast in casts.items():
        if k in data:
            try:
                CONFIG["translate"][k] = cast(data[k])
            except (TypeError, ValueError):
                pass
    # 参数收紧要夹住合理范围
    CONFIG["translate"]["batch_size"] = max(1, min(80, int(CONFIG["translate"]["batch_size"])))
    CONFIG["translate"]["context_size"] = max(0, min(40, int(CONFIG["translate"]["context_size"])))
    CONFIG["translate"]["max_tokens"] = max(256, min(8192, int(CONFIG["translate"]["max_tokens"])))
    CONFIG["translate"]["temperature"] = max(0.0, min(1.5, float(CONFIG["translate"]["temperature"])))

    try:
        _write_translate_section()
    except Exception as e:
        add_log(f"写入配置失败：{e}")
    with _translator_lock:
        if _translator:
            _translator.apply_config(CONFIG)
    add_log("翻译设置已更新")
    return jsonify({"ok": True, "translate": CONFIG["translate"]})


@app.route("/api/model/unload", methods=["POST"])
def unload_model():
    """立即释放模型占用的内存。"""
    with _translator_lock:
        if _translator and _translator.is_loaded():
            _translator.unload()
            add_log("已手动释放翻译模型内存")
    return jsonify({"ok": True, "loaded": False})


def start_backend_thread():
    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    start_backend_thread()
    app.run(host="127.0.0.1", port=8787, threaded=True, use_reloader=False)
