#!/usr/bin/env python3
"""从 ModelScope 下载 MLX 格式模型到本地 models/ 目录。

用法:
    python3 download-models.py                # 下载全部
    python3 download-models.py qwen           # 只下翻译模型
    python3 download-models.py whisper        # 只下转录模型
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = os.environ.get("NAS_SUBTITLE_HOME") or os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(BASE, "models")

# ModelScope 上的 MLX 格式模型
MODELS = {
    "qwen": {
        "repo": "mlx-community/Qwen2.5-7B-Instruct-4bit",
        "local": "qwen2.5-7b-instruct-4bit",
        "need": [
            "config.json", "model.safetensors", "tokenizer.json",
            "tokenizer_config.json", "vocab.json", "merges.txt",
            "special_tokens_map.json", "added_tokens.json",
            "model.safetensors.index.json",
        ],
    },
    "whisper": {
        "repo": "mlx-community/whisper-large-v3-turbo",
        "local": "whisper-large-v3-turbo",
        "need": ["config.json", "weights.safetensors"],
    },
}

MS_URL = "https://modelscope.cn/api/v1/models/{repo}/repo?Revision=master&FilePath={path}"
HF_URL = "https://hf-mirror.com/{repo}/resolve/main/{path}"

CHUNK = 1 << 20  # 1MB


def dl_one(repo: str, path: str, dst: str, label: str = "",
           base_done: int = 0, total_all: int = 0) -> bool:
    """下载单个文件，支持断点续传与双源回退。

    base_done / total_all 用于换算整体进度（多文件时才知道总百分比）。
    """
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    have = os.path.getsize(dst) if os.path.exists(dst) else 0

    for tag, url_tpl in (("ModelScope", MS_URL), ("hf-mirror", HF_URL)):
        url = url_tpl.format(repo=repo, path=path)
        req = urllib.request.Request(url, headers={"User-Agent": "model-downloader/1.0"})
        if have:
            req.add_header("Range", f"bytes={have}-")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                total = int(resp.headers.get("Content-Length", 0)) + (have if resp.status == 206 else 0)
                mode = "ab" if (have and resp.status == 206) else "wb"
                if mode == "wb":
                    have = 0
                done = have
                t0 = time.time()
                last = 0.0
                with open(dst, mode) as f:
                    while True:
                        buf = resp.read(CHUNK)
                        if not buf:
                            break
                        f.write(buf)
                        done += len(buf)
                        now = time.time()
                        if now - last > 3:
                            last = now
                            spd = (done - have) / max(now - t0, 0.01) / 1024 / 1024
                            pct = done / total * 100 if total else 0
                            overall = ""
                            if total_all:
                                ov = min((base_done + done) / total_all * 100, 100.0)
                                overall = f"  | 总体 {ov:5.1f}%"
                            print(f"    [{label}] {pct:5.1f}%  {done/1024/1024:7.0f}/{total/1024/1024:.0f} MB  {spd:5.1f} MB/s{overall}", flush=True)
            size = os.path.getsize(dst)
            if total and size < total * 0.99:
                print(f"    [{label}] 大小不足 {size}/{total}，换源重试", flush=True)
                have = size
                continue
            print(f"    [{label}] 完成 {size/1024/1024:.1f} MB", flush=True)
            return True
        except Exception as e:
            print(f"    [{label}] {tag} 失败: {e}", flush=True)
            have = os.path.getsize(dst) if os.path.exists(dst) else 0
    return False


def fetch_manifest(repo: str):
    """取仓库文件清单（文件名 -> 字节数）。"""
    url = f"https://modelscope.cn/api/v1/models/{repo}/repo/files?Revision=master&Root="
    req = urllib.request.Request(url, headers={"User-Agent": "model-downloader/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    out = {}
    for f in (d.get("Data") or {}).get("Files") or []:
        if f.get("Type") == "blob":
            out[f["Name"]] = f.get("Size", 0)
    return out


def _resolve_files(cfg: dict) -> list:
    """按需顺序推导文件列表：排在前面的小文件先下。"""
    try:
        manifest = fetch_manifest(cfg["repo"])
    except Exception as e:
        print(f"  获取清单失败({e})，用内置列表", flush=True)
        manifest = {n: 0 for n in (cfg.get("need") or [])}
    names = [n for n in (cfg.get("need") or []) if n in manifest]
    names += [n for n in manifest if n not in names]
    # 小文件优先，权重文件最后
    names.sort(key=lambda n: (0 if not n.endswith(".safetensors") else 1, manifest.get(n, 0)))
    return [(n, manifest.get(n, 0)) for n in names]


def download(key: str) -> bool:
    cfg = MODELS[key]
    return _download_repo(cfg["repo"], cfg["local"], cfg.get("need"))


def _download_repo(repo: str, local_name: str, need=None) -> bool:
    out_dir = os.path.join(MODELS_DIR, local_name)
    print(f"\n>>> {repo} -> {out_dir}", flush=True)
    cfg = {"repo": repo, "local": local_name, "need": need}
    files = _resolve_files(cfg)
    total_all = sum(s for _, s in files)
    print(f"  共 {len(files)} 个文件，总计 {total_all/1024/1024/1024:.2f} GB", flush=True)
    ok = True
    done_all = 0
    for name, size in files:
        dst = os.path.join(out_dir, name)
        if name in (".gitattributes",):
            continue
        if os.path.exists(dst) and size and os.path.getsize(dst) == size:
            print(f"  已存在，跳过: {name}", flush=True)
            done_all += size
            continue
        print(f"  下载 {name} ({size/1024/1024:.1f} MB)", flush=True)
        if not dl_one(repo, name, dst, name[:22], done_all, total_all):
            ok = False
        done_all += size
    return ok


def main():
    targets = sys.argv[1:] or list(MODELS)
    os.makedirs(MODELS_DIR, exist_ok=True)
    results = {}
    for k in targets:
        if k not in MODELS:
            print(f"未知模型: {k}（可选: {', '.join(MODELS)}）")
            continue
        results[k] = download(k)
    print("\n=== 下载结果 ===", flush=True)
    for k, v in results.items():
        path = os.path.join(MODELS_DIR, MODELS[k]["local"])
        sz = sum(
            os.path.getsize(os.path.join(path, f))
            for f in os.listdir(path) if os.path.isfile(os.path.join(path, f))
        ) if os.path.isdir(path) else 0
        print(f"  {k:<8} {'成功' if v else '失败'}  {path}  {sz/1024/1024/1024:.2f} GB", flush=True)
    sys.exit(0 if all(results.values()) else 1)


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--repo" in argv:
        repo = argv[argv.index("--repo") + 1]
        name = argv[argv.index("--name") + 1] if "--name" in argv else repo.split("/")[-1].lower()
        os.makedirs(MODELS_DIR, exist_ok=True)
        sys.exit(0 if _download_repo(repo, name) else 1)
    main()
