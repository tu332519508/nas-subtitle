"""本地 LLM 翻译：MLX 版 Qwen（Apple Silicon 原生，无需 Ollama）。

模型从 HuggingFace 下载（走国内镜像），支持在配置里自由更换。
"""
import os
import re

LANG_NAMES = {
    "en": "英语", "ja": "日语", "ko": "韩语", "zh": "中文",
    "fr": "法语", "de": "德语", "es": "西班牙语", "ru": "俄语",
    "it": "意大利语", "pt": "葡萄牙语", "th": "泰语",
}

# 应用里「快速下载」提供的模型（均已在 ModelScope 验证可下载）
RECOMMENDED_MODELS = [
    "mlx-community/Qwen2.5-7B-Instruct-4bit",    # 4.0 GB，快，入门首选
    "mlx-community/Qwen2.5-14B-Instruct-4bit",   # 7.7 GB，质量明显更好
    "mlx-community/Qwen2.5-32B-Instruct-4bit",   # 17.2 GB，最好，需 32GB+ 内存
    "mlx-community/Qwen3-8B-4bit",               # 4.3 GB，新一代
    "mlx-community/Qwen3-14B-4bit",              # 7.8 GB，新一代，中文更强
]


class Translator:
    """用 mlx-lm 加载 Qwen，把字幕原文翻译成中文。"""

    def __init__(self, config: dict):
        self.apply_config(config)

    def apply_config(self, config: dict):
        """重新读取翻译参数（设置面板改动后热生效）。"""
        t = config["translate"]
        self.model_id = t.get("model", RECOMMENDED_MODELS[0])
        self.batch_size = int(t.get("batch_size", 15))
        # 上文参考条数：>0 时把上一批的原文+译文作为语境喂给模型，
        # 让相邻字幕的称呼、语气保持连贯（长片效果明显）
        self.context_size = int(t.get("context_size", 0))
        self.temperature = float(t.get("temperature", 0.2))
        self.max_tokens = int(t.get("max_tokens", 2048))
        self.target = t.get("target_language", "简体中文")
        if not hasattr(self, "_model"):
            self._model = None
            self._tokenizer = None

    # ---- 模型生命周期 ----
    def is_loaded(self) -> bool:
        return self._model is not None

    def loaded_model(self) -> str | None:
        return self._loaded_id if self.is_loaded() else None

    def unload(self):
        """释放模型占用的内存（下次翻译会自动重新加载）。"""
        self._model = None
        self._tokenizer = None
        self._loaded_id = None
        import gc
        gc.collect()
        try:
            import mlx.core as mx
            mx.clear_cache()
        except Exception:
            pass
        print("[翻译] 模型已释放", flush=True)

    def _load(self):
        if self._model is not None:
            return
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        from model_utils import resolve_model
        import mlx_lm
        path = resolve_model(self.model_id)
        is_local = os.path.isdir(path)
        print(f"[翻译] 加载模型 {path}" + ("" if is_local else "（本地未找到，将从镜像下载）") + " ...", flush=True)
        self._model, self._tokenizer = mlx_lm.load(path)
        self._loaded_id = self.model_id
        print("[翻译] 模型加载完成", flush=True)

    def _chat(self, system: str, user: str) -> str:
        self._load()
        import mlx_lm
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        try:
            # Qwen3 默认开启思考模式，会把推理过程混进正文——
            # 字幕里出现 <think> 垃圾就是这个原因。能关就关。
            prompt = self._tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True,
                enable_thinking=False,
            )
        except TypeError:
            prompt = self._tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
        kwargs = {"max_tokens": self.max_tokens, "verbose": False}
        # mlx-lm >= 0.20 用 sampler 对象；旧版支持 temperature
        try:
            from mlx_lm.sample_utils import make_sampler
            kwargs["sampler"] = make_sampler(temp=self.temperature)
        except Exception:
            kwargs["temperature"] = self.temperature
        out = mlx_lm.generate(
            self._model, self._tokenizer,
            prompt=prompt, **kwargs,
        )
        if out.startswith(prompt):
            out = out[len(prompt):]
        return _strip_thinking(out.strip())


    def translate_segments(self, segments: list[dict], src_lang: str | None,
                           progress_cb=None) -> list[dict]:
        from subtitle import parse_srt_lines

        src_name = LANG_NAMES.get((src_lang or "")[:2], src_lang or "原文")
        system = (
            f"你是专业字幕翻译。把{src_name}字幕翻译成{self.target}。\n"
            "规则：\n"
            "1. 原文每行以「序号. 文本」给出，你必须逐行翻译，保持行数完全一致。\n"
            "2. 每行只输出该行的译文，不要输出序号、不要解释、不要加引号。\n"
            "3. 译文简洁口语化，符合字幕习惯，保留人名/专有名词。\n"
            "4. 保持原文顺序，一行对应一行。\n"
            f"5. 译文必须是{self.target}，不要混入原文单词（人名、专有名词、必要时保留的术语除外）。"
        )
        total = max(len(segments), 1)
        result = []
        prev_pairs: list[tuple[str, str]] = []   # 上一批的 (原文, 译文)，作为下文语境
        for i in range(0, len(segments), self.batch_size):
            batch = segments[i:i + self.batch_size]
            prompt = "\n".join(f"{j+1}. {seg['text']}" for j, seg in enumerate(batch))

            user = prompt
            if self.context_size > 0 and prev_pairs:
                ctx = "\n".join(
                    f"{o} → {t}" for o, t in prev_pairs[-self.context_size:]
                )
                user = (
                    "【上文参考·已翻译，仅供理解语境和保持称呼/语气一致，不要再输出】\n"
                    f"{ctx}\n\n"
                    "【现在要翻译的内容】\n"
                    f"{prompt}"
                )

            reply = self._chat(system, user)
            lines = parse_srt_lines(reply)
            batch_pairs = []
            for j, seg in enumerate(batch):
                new_seg = dict(seg)
                if j < len(lines) and lines[j]:
                    new_seg["text"] = lines[j]
                    new_seg["original"] = seg["text"]
                batch_pairs.append((seg["text"], new_seg["text"]))
                result.append(new_seg)
            if batch_pairs:
                prev_pairs = batch_pairs
            if progress_cb:
                try:
                    progress_cb(min(i + len(batch), total), total)
                except Exception:
                    pass
        return result


def _strip_thinking(text: str) -> str:
    """去掉 Qwen3 等思考模型泄漏出来的 <think>...</think> 段落。

    模型不一定老实闭合标签（可能只出前半截），所以三种情况都要处理。
    """
    if not text:
        return text
    if "<think" in text:
        # 闭合完整的：整段删除
        text = re.sub(r"<think[^>]*>.*?</think\s*>", "", text, flags=re.S)
        # 没闭合的：从 <think 起全部丢弃（后面也不会有正经内容）
        text = re.sub(r"<think[^>]*>.*$", "", text, flags=re.S)
    if "</think" in text:
        # 只剩收尾标签：把它和前面的残留思考一并切掉
        text = re.sub(r"^.*?</think\s*>", "", text, flags=re.S)
        text = re.sub(r"</think\s*>", "", text)
    return text.strip()
