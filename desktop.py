#!/usr/bin/env python3
"""Mac 桌面应用入口：pywebview 原生窗口 + Flask 后端。"""
import socket
import subprocess
import threading
import time

import webview

from app import app, start_backend_thread, LAN_ACCESS

PORT = 8787


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def is_our_backend(port: int = PORT) -> bool:
    """区分「本应用已在运行」和「端口被别的程序占了」。"""
    try:
        import requests
        r = requests.get(f"http://127.0.0.1:{port}/api/stats", timeout=2)
        return r.status_code == 200 and "total" in (r.json() or {})
    except Exception:
        return False


def notify(msg: str):
    """macOS 通知中心弹一条提示（失败就算了，不影响主流程）。"""
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{msg}" with title "NAS 中文字幕"'],
            capture_output=True, timeout=5,
        )
    except Exception:
        pass


def run_flask():
    # 开启局域网访问时监听所有网卡，否则只给本机的内嵌窗口用
    host = "0.0.0.0" if LAN_ACCESS else "127.0.0.1"
    app.run(host=host, port=PORT, threaded=True, use_reloader=False)


def wait_ready(port: int = PORT, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_our_backend(port):
            return True
        time.sleep(0.25)
    return False


def main():
    if port_in_use(PORT):
        if is_our_backend(PORT):
            # 已经有一个实例在跑：不再启动第二个后台线程，避免两个 worker 抢任务
            notify("应用已经在运行，本次只打开窗口，不会重复处理任务")
            print("检测到已有实例，跳过后端启动")
        else:
            notify(f"端口 {PORT} 被其他程序占用，应用可能无法正常工作")
            print(f"端口 {PORT} 被占用且不是本应用")
    else:
        start_backend_thread()
        threading.Thread(target=run_flask, daemon=True).start()
        if not wait_ready(PORT):
            notify("后端启动超时，请检查是否被防火墙拦截")
            print("后端启动超时")

    webview.create_window(
        "NAS 中文字幕",
        f"http://127.0.0.1:{PORT}",
        width=1120, height=800,
        min_size=(360, 480),
        resizable=True,
    )
    webview.start(debug=False)


if __name__ == "__main__":
    main()
