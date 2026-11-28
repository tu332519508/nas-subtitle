#!/usr/bin/env python3
"""生成应用图标：深蓝圆角方块 + 白色字幕条。

不依赖 Pillow，直接用 numpy 画图并手写 PNG 编码。
输出 build/AppIcon.icns
"""
import os
import shutil
import struct
import subprocess
import zlib

import numpy as np

W = H = 1024
PAD = 88                    # 图标四周留白（macOS 规范）
RADIUS = int((W - 2 * PAD) * 0.2237)
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build")


def rounded_rect_mask(w, h, radius):
    """生成圆角矩形遮罩（1 = 内部）。"""
    y, x = np.ogrid[:h, :w]
    r = radius
    # 四角圆心
    cx = np.clip(x, r, w - r)
    cy = np.clip(y, r, h - r)
    dist = np.sqrt((x - cx) ** 2 + (y - cy) ** 2)
    return (dist <= r).astype(np.float32)


def bar_mask(w, h, radius):
    return rounded_rect_mask(w, h, min(radius, h // 2))


def build_image():
    img = np.zeros((H, W, 4), dtype=np.uint8)

    inner = W - 2 * PAD
    # 背景圆角方块
    bg_mask = np.zeros((H, W), dtype=np.float32)
    bg_mask[PAD:PAD + inner, PAD:PAD + inner] = rounded_rect_mask(inner, inner, RADIUS)

    # 对角渐变：#1E6FB8 -> #0E3F6B
    yy, xx = np.mgrid[0:H, 0:W]
    t = ((xx - PAD) + (yy - PAD)) / (2.0 * inner)
    t = np.clip(t, 0, 1)[..., None]
    c1 = np.array([30, 111, 184], dtype=np.float32)
    c2 = np.array([14, 63, 107], dtype=np.float32)
    grad = c1 * (1 - t) + c2 * t

    img[..., :3] = grad.astype(np.uint8)
    img[..., 3] = (bg_mask * 255).astype(np.uint8)

    # 白色字幕条（三条，模拟字幕行）
    bars = [
        (0.30, 0.62, 0.075),   # (y 位置比例, 宽度比例, 高度比例)
        (0.47, 0.50, 0.075),
        (0.64, 0.58, 0.075),
    ]
    for ypos, wratio, hratio in bars:
        bh = int(inner * hratio)
        bw = int(inner * wratio)
        bx = PAD + (inner - bw) // 2
        by = PAD + int(inner * ypos)
        m = bar_mask(bw, bh, bh // 2)
        region = img[by:by + bh, bx:bx + bw]
        a = region[..., 3].astype(np.float32) / 255.0
        white = np.array([255, 255, 255], dtype=np.float32)
        for ch in range(3):
            region[..., ch] = (
                region[..., ch].astype(np.float32) * (1 - m) + white[ch] * m
            ).astype(np.uint8)
        region[..., 3] = np.maximum(region[..., 3], (m * 255).astype(np.uint8))
        img[by:by + bh, bx:bx + bw] = region

    return img


def write_png(path, img):
    h, w, _ = img.shape
    raw = b"".join(b"\x00" + img[y].tobytes() for y in range(h))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    base = os.path.join(OUT_DIR, "icon_1024.png")
    write_png(base, build_image())
    print("生成:", base)

    # 生成 iconset
    iconset = os.path.join(OUT_DIR, "AppIcon.iconset")
    shutil.rmtree(iconset, ignore_errors=True)
    os.makedirs(iconset, exist_ok=True)
    for size in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            px = size * scale
            name = f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png"
            subprocess.run(
                ["sips", "-z", str(px), str(px), base, "--out",
                 os.path.join(iconset, name)],
                check=True, capture_output=True,
            )
    icns = os.path.join(OUT_DIR, "AppIcon.icns")
    subprocess.run(["iconutil", "-c", "icns", iconset, "-o", icns], check=True)
    print("生成:", icns)
    shutil.rmtree(iconset, ignore_errors=True)


if __name__ == "__main__":
    main()
