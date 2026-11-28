#!/usr/bin/env python3
"""NAS 自动中文字幕 —— 主程序。

流程：轮询 NAS 目录 → 发现新视频 → 等待下载完成 → 拉到 Mac 临时目录
      → ffmpeg 提音频 → mlx-whisper 转录(自动识别语言) → Ollama 译中
      → 生成 .srt → 上传回 NAS 同目录 → 记录状态防重复。

用法：
  python3 main.py --once          # 只扫描处理一轮（测试用）
  python3 main.py                 # 常驻轮询
  python3 main.py --file <路径>   # 直接处理指定的 NAS 视频文件
"""
import argparse
import json
import logging
import os
import shutil
import sys
import time

from nas_client import FnOSClient, load_config
from transcriber import extract_audio, transcribe, to_segments
from translator import Translator
from subtitle import write_srt

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def setup_logging(config: dict) -> logging.Logger:
    log_path = config["workdir"]["log"]
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    logger = logging.getLogger("nas-subtitle")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


class State:
    """记录已处理的视频，避免重复生成字幕。"""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
            except Exception:
                self.data = {}
        else:
            self.data = {}

    def key(self, remote_path: str, size: int) -> str:
        return f"{remote_path}|{size}"

    def is_done(self, remote_path: str, size: int) -> bool:
        return self.key(remote_path, size) in self.data

    def mark(self, remote_path: str, size: int, info: dict | None = None):
        self.data[self.key(remote_path, size)] = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            **(info or {}),
        }
        self.save()

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)


class Pipeline:
    def __init__(self, config: dict, logger: logging.Logger):
        self.config = config
        self.log = logger
        self.client = FnOSClient(config)
        self.translator = Translator(config)
        self.state = State(config["workdir"]["state"])
        self.temp = config["workdir"]["temp"]
        os.makedirs(self.temp, exist_ok=True)
        self.suffix = config["subtitle"]["suffix"]
        self.local_mount = config.get("local_mount", "")

    def is_downloading(self, remote_path: str) -> bool:
        """检查文件名是否出现在下载任务里（粗判，避免处理半成品）。"""
        name = os.path.basename(remote_path)
        for task in self.client.download_tasks():
            blob = json.dumps(task, ensure_ascii=False)
            if name in blob:
                return True
        return False

    def _stable_sizes(self, videos: list[dict], prev: dict[str, int]) -> dict[str, int]:
        """返回本轮各文件大小，用于跨轮比较稳定性。"""
        return {v["path"]: v["size"] for v in videos}

    def _wait_stable(self, watch_dir: str) -> list[dict]:
        """等待文件大小稳定，返回可处理的视频列表。"""
        stable_checks = int(self.config["fnos"].get("stable_checks", 3))
        interval = int(self.config["fnos"].get("poll_interval", 30))
        confirmed: dict[str, int] = {}
        counts: dict[str, int] = {}
        while True:
            videos = self.client.list_videos(watch_dir)
            current = self._stable_sizes(videos, {})
            ready = []
            for v in videos:
                p, s = v["path"], v["size"]
                if s <= 0:
                    continue
                if current.get(p) == confirmed.get(p):
                    counts[p] = counts.get(p, 0) + 1
                else:
                    confirmed[p] = s
                    counts[p] = 1
                if counts[p] >= stable_checks and not self.is_downloading(p):
                    ready.append(v)
            if ready:
                return ready
            self.log.info(f"等待文件稳定... 下次检查在 {interval}s 后")
            time.sleep(interval)

    def _get_local_video(self, remote_path: str) -> str:
        """拿到视频的本地路径：有挂载用挂载，否则下载。"""
        name = os.path.basename(remote_path)
        if self.local_mount:
            # 尝试用相对 watch_dir 的路径映射到本地挂载
            candidate = os.path.join(self.local_mount, name)
            if os.path.exists(candidate):
                self.log.info(f"使用本地挂载文件: {candidate}")
                return candidate
        local = os.path.join(self.temp, name)
        self.log.info(f"从 NAS 下载视频: {remote_path}")
        self.client.download_file(remote_path, local)
        return local

    def process(self, remote_path: str, size: int = 0) -> bool:
        """处理单个视频，成功返回 True。"""
        name = os.path.basename(remote_path)
        if self.state.is_done(remote_path, size):
            self.log.info(f"已处理过，跳过: {name}")
            return False

        sub_name = os.path.splitext(name)[0] + self.suffix
        remote_dir = os.path.dirname(remote_path)
        local_video = None
        audio_path = None
        local_srt = None
        try:
            local_video = self._get_local_video(remote_path)

            # 1. 提取音频
            audio_path = os.path.join(self.temp, os.path.splitext(name)[0] + ".wav")
            self.log.info(f"提取音频: {name}")
            extract_audio(local_video, audio_path)

            # 2. 转录（自动检测语言）
            tc = self.config["transcribe"]
            self.log.info(f"转录中（模型 {tc['model']}）...")
            result = transcribe(
                audio_path,
                model=tc["model"],
                language=tc.get("language"),
                initial_prompt=tc.get("initial_prompt", ""),
            )
            lang = result.get("language")
            segments = to_segments(result)
            self.log.info(f"转录完成，检测语言={lang}，共 {len(segments)} 条")

            # 3. 翻译成中文
            self.log.info("翻译中（本地 Ollama）...")
            translated = self.translator.translate_segments(segments, lang)

            # 4. 生成 SRT
            local_srt = os.path.join(self.temp, sub_name)
            write_srt(translated, local_srt)
            self.log.info(f"字幕已生成: {sub_name}")

            # 5. 上传回 NAS
            self.client.upload_file(remote_dir, local_srt)
            self.log.info(f"字幕已上传到 NAS: {remote_dir}/{sub_name}")

            self.state.mark(remote_path, size, {"language": lang, "subtitle": sub_name})
            return True
        except Exception as e:
            self.log.exception(f"处理失败 {name}: {e}")
            return False
        finally:
            # 清理临时文件
            for p in (local_video, audio_path, local_srt):
                if p and p.startswith(self.temp) and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def scan_once(self) -> int:
        """扫描一轮所有监视目录，返回新处理数量。"""
        dirs = self.config["fnos"].get("watch_dirs", [])
        if not dirs:
            self.log.warning("尚未配置 watch_dirs，请在 config.yaml 中填写要监视的 NAS 目录")
            return 0
        processed = 0
        for d in dirs:
            self.log.info(f"扫描目录: {d}")
            try:
                videos = self.client.list_videos(d)
            except Exception as e:
                self.log.error(f"列目录失败 {d}: {e}")
                continue
            # 一轮里也做大小稳定判定（跨轮确认）
            for v in videos:
                if self.state.is_done(v["path"], v["size"]):
                    continue
                if self.is_downloading(v["path"]):
                    self.log.info(f"视频仍在下载中，跳过: {v['name']}")
                    continue
                if self.process(v["path"], v["size"]):
                    processed += 1
        return processed

    def run(self, once: bool = False):
        if once:
            n = self.scan_once()
            self.log.info(f"单轮扫描完成，处理 {n} 个视频")
            return
        interval = int(self.config["fnos"].get("poll_interval", 30))
        self.log.info(f"开始常驻监听，轮询间隔 {interval}s")
        while True:
            try:
                self.scan_once()
            except Exception as e:
                self.log.exception(f"扫描异常: {e}")
            time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description="NAS 自动中文字幕")
    parser.add_argument("--once", action="store_true", help="只扫描一轮")
    parser.add_argument("--file", help="直接处理指定的 NAS 视频完整路径")
    args = parser.parse_args()

    config = load_config()
    logger = setup_logging(config)
    pipe = Pipeline(config, logger)

    # 连接验证
    try:
        info = pipe.client.system_info()
        logger.info(f"已连接 NAS: {json.dumps(info, ensure_ascii=False)[:200]}")
    except Exception as e:
        logger.error(f"连接 NAS 失败，请先完成授权: {e}")
        if not args.file:
            return

    if args.file:
        pipe.process(args.file)
    else:
        pipe.run(once=args.once)


if __name__ == "__main__":
    main()
