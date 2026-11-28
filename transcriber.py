"""本地语音转录：mlx-whisper（Apple Silicon MLX 加速）。

支持自动检测源语言（英语/日语/多语种混合），输出带时间戳的片段。
针对无对白/BGM 音轨做了幻觉抑制（whisper 在静音上容易输出重复的无意义内容）。
"""
import contextlib
import io
import os
import re
from collections import Counter

import mlx_whisper

# 判定"水印式幻觉"：同一段文字反复出现
_HALLU_MIN_COUNT = 3        # 至少出现 3 次
_HALLU_RATIO = 0.25        # 且占比超过 25%

# whisper 训练集里常见的水印/署名幻觉（字幕组署名、订阅引导等）
_HALLU_PATTERNS = [
    re.compile(r"субтитры\s+(сделал|подготовил|перев[её]л)", re.I),
    re.compile(r"(字幕|本字幕)\s*(由|為|为).{0,30}(制作|提供|翻译)", re.I),
    re.compile(r"字幕\s*by\s*", re.I),
    re.compile(r"^(please\s+)?(subscribe|like\s+and\s+subscribe)", re.I),
    re.compile(r"^(thanks?\s+for\s+watching|thank\s+you\s+for\s+watching)", re.I),
    re.compile(r"^amara\.org$", re.I),
]


def _is_watermark(text: str) -> bool:
    return any(p.search(text) for p in _HALLU_PATTERNS)


def extract_audio(video_path: str, audio_path: str) -> None:
    """用 ffmpeg 从视频提取 16kHz 单声道 wav，whisper 识别更稳。"""
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", video_path,
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        audio_path,
    ]
    import subprocess
    subprocess.run(cmd, check=True)


@contextlib.contextmanager
def _tqdm_progress(cb):
    """把 whisper 内部的 tqdm 进度接到回调上（并抑制终端输出）。

    mlx_whisper 在 verbose=False 时用 tqdm 遍历音频帧，这里替换掉它的类，
    每次 update 就把 (已完成, 总数) 抛给调用方。
    """
    import tqdm as _tqdm

    orig = _tqdm.tqdm

    class _Hooked(orig):
        def __init__(self, *a, **kw):
            kw["file"] = io.StringIO()   # 不往 stderr 画进度条
            super().__init__(*a, **kw)

        def update(self, n=1):
            ret = super().update(n)
            try:
                if self.total:
                    cb(self.n, self.total)
            except Exception:
                pass
            return ret

    _tqdm.tqdm = _Hooked
    try:
        yield
    finally:
        _tqdm.tqdm = orig


def transcribe(
    media_path: str,
    model: str = "models/whisper-large-v3-turbo",
    language: str | None = None,
    initial_prompt: str = "",
    progress_cb=None,
) -> dict:
    """转录音频/视频，返回 whisper 结果（含 segments 与 language）。

    progress_cb(done, total) 可选，用于上报转录进度。
    """
    from model_utils import resolve_model
    kwargs = {
        "path_or_hf_repo": resolve_model(model),
        # verbose=False 才会启用内部 tqdm（progress_cb 依赖它）
        "verbose": False if progress_cb else None,
        "word_timestamps": False,
        # 关键：关闭上下文继承，避免错误自我强化成无限重复
        "condition_on_previous_text": False,
        # 静音判定更严格，减少在无人声段落的幻觉
        "no_speech_threshold": 0.65,
        "compression_ratio_threshold": 2.2,
        "hallucination_silence_threshold": 2.0,
        "temperature": (0.0, 0.2, 0.4),
    }
    if language:
        kwargs["language"] = language
    if initial_prompt:
        kwargs["initial_prompt"] = initial_prompt

    if progress_cb:
        with _tqdm_progress(progress_cb):
            return mlx_whisper.transcribe(media_path, **kwargs)
    return mlx_whisper.transcribe(media_path, **kwargs)


def to_segments(result: dict) -> list[dict]:
    """规范化为 [{start, end, text}]，剔除水印式幻觉片段。

    只删掉反复出现的幻觉行（如字幕组署名），保留真实对白；
    若清理后为空，说明整条音轨没有有效人声。
    """
    raw = []
    for seg in result.get("segments", []):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        # 过滤 whisper 判定的静音段
        if seg.get("no_speech_prob", 0) > 0.6:
            continue
        # 过滤明显低置信度的段
        if seg.get("avg_logprob", 0) is not None and seg.get("avg_logprob", 0) < -1.2:
            continue
        raw.append({
            "start": float(seg.get("start", 0) or 0),
            "end": float(seg.get("end", 0) or 0),
            "text": text,
        })

    if not raw:
        return []

    # 统计重复文本，找出水印式幻觉
    counter = Counter(s["text"] for s in raw)
    total = len(raw)
    ban = {
        t for t, n in counter.items()
        if n >= _HALLU_MIN_COUNT and n / total > _HALLU_RATIO
    }
    cleaned = [
        s for s in raw
        if s["text"] not in ban and not _is_watermark(s["text"])
    ]

    if not cleaned:
        return []

    # 二次检查：清理后若仍有单句占比过半，视为无有效对白
    c2 = Counter(s["text"] for s in cleaned)
    top_text, top_n = c2.most_common(1)[0]
    if len(cleaned) > 2 and top_n / len(cleaned) > 0.5:
        return []

    return cleaned


def looks_empty(segments: list[dict]) -> bool:
    """判断是否为"无有效语音"（用于给用户明确提示）。"""
    return not segments
