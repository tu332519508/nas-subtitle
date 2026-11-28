#!/usr/bin/env python3
"""Mac 端字幕消费者：从 NAS 容器领取音轨，本地转录翻译，回传字幕。

用法：
  python3 mac_client.py            # 常驻轮询领取任务
  python3 mac_client.py --once     # 只处理一个任务
"""
import argparse
import logging
import os
import sys
import time

import requests

from transcriber import transcribe, to_segments
from translator import Translator
from subtitle import write_srt
import yaml

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.yaml")


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def setup_logging(config: dict) -> logging.Logger:
    log_path = config["workdir"]["log"]
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    logger = logging.getLogger("mac-client")
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


class MacWorker:
    def __init__(self, config: dict, logger: logging.Logger):
        self.config = config
        self.log = logger
        hub = config.get("hub", {})
        self.base = hub.get("url", "http://127.0.0.1:8899").rstrip("/")
        self.temp = config["workdir"]["temp"]
        os.makedirs(self.temp, exist_ok=True)
        self.translator = Translator(config)

    def _check_hub(self):
        r = requests.get(f"{self.base}/api/stats", timeout=10)
        r.raise_for_status()
        return r.json()

    def claim(self):
        r = requests.get(f"{self.base}/api/claim", timeout=15)
        r.raise_for_status()
        return r.json().get("task")

    def download_audio(self, task: dict) -> str:
        tid = task["id"]
        audio_name = task["audio"]
        path = os.path.join(self.temp, audio_name)
        r = requests.get(f"{self.base}/api/audio", params={"id": tid}, stream=True, timeout=120)
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
        self.log.info(f"音轨已下载: {task['name']} ({os.path.getsize(path)//1024} KB)")
        return path

    def fail(self, tid: str, error: str):
        try:
            requests.post(f"{self.base}/api/fail", json={"id": tid, "error": error}, timeout=15)
        except Exception:
            pass

    def process(self, task: dict) -> bool:
        tid = task["id"]
        name = task["name"]
        audio_path = None
        local_srt = None
        try:
            audio_path = self.download_audio(task)

            # 1. 转录（自动检测语言）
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
            self.log.info(f"转录完成，语言={lang}，共 {len(segments)} 条")

            # 2. 翻译成中文
            self.log.info("本地翻译中（Ollama）...")
            translated = self.translator.translate_segments(segments, lang)

            # 3. 生成 SRT
            suffix = self.config["subtitle"].get("suffix", ".zh.srt")
            sub_name = os.path.splitext(name)[0] + suffix
            local_srt = os.path.join(self.temp, sub_name)
            write_srt(translated, local_srt)

            # 4. 回传字幕
            with open(local_srt, "rb") as f:
                files = {"subtitle": (sub_name, f, "application/x-subrip")}
                data = {"id": tid, "language": lang or ""}
                r = requests.post(f"{self.base}/api/subtitle", files=files, data=data, timeout=120)
            r.raise_for_status()
            self.log.info(f"字幕已回传 NAS: {sub_name}")
            return True
        except Exception as e:
            self.log.exception(f"处理失败 {name}: {e}")
            self.fail(tid, str(e))
            return False
        finally:
            for p in (audio_path, local_srt):
                if p and p.startswith(self.temp) and os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def run(self, once: bool = False):
        try:
            stats = self._check_hub()
            self.log.info(f"已连接 NAS 调度服务: {stats}")
        except Exception as e:
            self.log.error(f"无法连接 NAS 调度服务 {self.base}: {e}")
            return
        idle = int(self.config["fnos"].get("poll_interval", 30))
        while True:
            task = self.claim()
            if not task:
                if once:
                    self.log.info("没有待处理任务")
                    return
                time.sleep(idle)
                continue
            self.process(task)
            if once:
                return


def main():
    parser = argparse.ArgumentParser(description="Mac 端本地字幕消费者")
    parser.add_argument("--once", action="store_true", help="只处理一个任务后退出")
    args = parser.parse_args()
    config = load_config()
    logger = setup_logging(config)
    MacWorker(config, logger).run(once=args.once)


if __name__ == "__main__":
    main()
