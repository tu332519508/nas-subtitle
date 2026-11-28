"""SRT 字幕工具：时间戳格式化与文件读写。"""


def format_timestamp(seconds: float) -> str:
    """把秒数转成 SRT 时间戳 HH:MM:SS,mmm。"""
    if seconds is None:
        seconds = 0.0
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds % 1) * 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def segments_to_srt(segments: list[dict]) -> str:
    """把带 start/end/text 的片段列表转成 SRT 文本。"""
    lines = []
    for idx, seg in enumerate(segments, 1):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        lines.append(str(idx))
        lines.append(f"{format_timestamp(seg['start'])} --> {format_timestamp(seg['end'])}")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


def write_srt(segments: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(segments_to_srt(segments))


def parse_srt_lines(text: str) -> list[str]:
    """把 LLM 返回的编号译文解析成纯文本行列表。"""
    results = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # 去掉可能的序号前缀，如 "1. xxx" / "1、xxx" / "1 xxx"
        import re
        line = re.sub(r"^\s*\d+[\.、\)）]?\s*", "", line)
        if line:
            results.append(line)
    return results


def merge_adjacent_duplicates(segments: list[dict], gap: float = 0.8) -> list[dict]:
    """合并相邻且文本完全相同的片段。

    whisper 常把同一句话切成多个等长时间片（如片头字幕重复 3 次），
    不合并会让字幕看起来重复冗余。
    """
    out: list[dict] = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        if out and out[-1]["text"] == text and (seg["start"] - out[-1]["end"]) <= gap:
            out[-1]["end"] = max(out[-1]["end"], seg["end"])
        else:
            out.append({"start": seg["start"], "end": seg["end"], "text": text})
    return out


import re as _re

# 水印/署名类幻觉（译文层面，中英俄都覆盖）
_WATERMARK = [
    _re.compile(r"字幕\s*(由|為|为|by).{0,30}(制作|提供|翻译|出品|压制)", _re.I),
    _re.compile(r"本字幕.{0,20}(制作|提供|翻译)", _re.I),
    _re.compile(r"subtitle[s]?\s*(by|made)", _re.I),
    _re.compile(r"субтитр", _re.I),
    _re.compile(r"(请|记得)?(订阅|点赞|关注|分享)(一下)?(频道|我们)?\s*$", _re.I),
    _re.compile(r"amara\.org", _re.I),
    _re.compile(r"(翻译|校对|时间轴|压制)\s*[:：]", _re.I),
]

# 只有拟声/无意义字符
_PUNCT_ONLY = _re.compile(r"^[\s\.。,，、…!！?？~～\-—_]*$")
_SOUND_CHARS = _re.compile(r"^[嗯啊哦呃唉噢唔嘿哈呜呀呦mhuyo]+$")


def _is_noise(text: str) -> bool:
    """判断是否为纯拟声/无意义碎片（如「嗯mmm...」「。。。」）。"""
    if _PUNCT_ONLY.match(text):
        return True
    core = _re.sub(r"[\s\.。,，、…!！?？~～\-—_]", "", text).lower()
    if not core:
        return True
    return len(core) <= 6 and bool(_SOUND_CHARS.match(core))

# 单条过短且持续时间过久 → 多为静音段幻觉
_LONG_SILENT_MIN_DUR = 20.0
_LONG_SILENT_MAX_CHARS = 6


def clean_segments(segments: list[dict]) -> list[dict]:
    """最终清理：去掉水印署名、纯拟声、以及长静音段的幻觉。"""
    out = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        if any(p.search(text) for p in _WATERMARK):
            continue
        if _is_noise(text):
            continue
        dur = float(seg.get("end", 0)) - float(seg.get("start", 0))
        if dur >= _LONG_SILENT_MIN_DUR and len(text) <= _LONG_SILENT_MAX_CHARS:
            continue
        out.append(seg)
    return out
