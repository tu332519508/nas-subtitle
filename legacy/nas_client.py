"""fnOS CLI 封装：列目录、判断下载完成、下载视频、上传字幕。

所有远端读写都通过 Skill 提供的 fnos-cli，会话凭据留在 CLI 受控存储中，
本模块不接触 token。
"""
import json
import os
import subprocess
from typing import Any

import yaml

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.yaml")

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".ts", ".webm",
    ".m4v", ".rmvb", ".wmv", ".flv", ".mpeg", ".mpg",
}


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


class FnOSClient:
    def __init__(self, config: dict):
        fnos = config["fnos"]
        self.cli = fnos["cli_path"]
        self.profile = fnos.get("profile", "home")
        host = fnos.get("host", "")
        port = fnos.get("port", "")
        tls_insecure = fnos.get("tls_insecure", True)  # 内网自签证书
        self.global_args = [self.cli, "--profile", self.profile]
        if host:
            self.global_args += ["--host", host]
        if port:
            self.global_args += ["--port", str(port)]
        if tls_insecure and host and not host.startswith("localhost"):
            self.global_args += ["--tls-insecure"]
        self.config = config

    def _run(self, args: list[str], timeout: int = 120) -> str:
        cmd = self.global_args + args
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"CLI 失败: {' '.join(cmd)}\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
            )
        return proc.stdout.strip()

    @staticmethod
    def _parse_json(output: str) -> Any:
        """CLI 输出可能是纯 JSON，也可能带提示行，逐个尝试解析。"""
        output = output.strip()
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            pass
        # 从输出里找第一个 JSON 对象/数组
        for i, ch in enumerate(output):
            if ch in "[{":
                try:
                    return json.loads(output[i:])
                except json.JSONDecodeError:
                    continue
        raise ValueError(f"无法解析 CLI 输出为 JSON: {output[:500]}")

    # ---------- 只读 ----------
    def system_info(self) -> dict:
        return self._parse_json(self._run(["system", "info"]))

    def ls(self, path: str) -> list[dict]:
        """列出目录，返回文件条目列表。"""
        out = self._run(["file", "ls", path])
        data = self._parse_json(out)
        # 兼容 {"files": [...]} 与直接 [...]
        if isinstance(data, dict):
            data = data.get("files", [])
        return data or []

    def list_videos(self, path: str) -> list[dict]:
        """列出目录下的视频文件（含大小）。"""
        videos = []
        for entry in self.ls(path):
            name = entry.get("name", "")
            if entry.get("dir") in (1, True, "1"):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in VIDEO_EXTENSIONS:
                videos.append({
                    "path": f"{path.rstrip('/')}/{name}",
                    "name": name,
                    "size": int(entry.get("size", 0) or 0),
                })
        return videos

    def download_tasks(self) -> list[dict]:
        """当前下载任务，用于判断文件是否还在下载中。"""
        try:
            out = self._run(["download", "ls"], timeout=60)
            data = self._parse_json(out)
            if isinstance(data, dict):
                # 常见结构 {"tasks": [...]} 或 {"data": [...]}
                data = data.get("tasks") or data.get("data") or []
            return data or []
        except Exception:
            return []

    # ---------- 下载 ----------
    def download_url(self, remote_path: str) -> str:
        """获取文件下载 URL（含鉴权）。"""
        out = self._run(["file", "download-url", remote_path])
        data = self._parse_json(out)
        if isinstance(data, dict):
            for key in ("url", "downloadUrl", "download_url", "link"):
                if data.get(key):
                    return data[key]
        if isinstance(data, str) and data.startswith("http"):
            return data
        raise ValueError(f"未找到下载 URL: {out[:500]}")

    def download_file(self, remote_path: str, local_path: str) -> None:
        """下载远端文件到本地。

        优先用 CLI download-url + curl 带 Bearer 下载；若返回的是无需鉴权的
        直链则直接下载。凭据由 CLI 管理，这里只使用返回的 URL。
        """
        import requests

        url = self.download_url(remote_path)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with requests.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(local_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

    # ---------- 上传 ----------
    def upload_file(self, remote_dir: str, local_path: str) -> None:
        """把本地字幕上传到远端目录（远端参数是目录，CLI 自动拼文件名）。"""
        self._run(
            ["file", "upload", remote_dir, local_path, "--overwrite", "replace", "--yes"],
            timeout=180,
        )
