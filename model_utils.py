"""模型路径解析：支持本地目录、ModelScope/HF 仓库名。

配置里可以三种写法：
  1. "models/qwen2.5-7b-instruct-4bit"      相对项目根目录
  2. "/abs/path/to/model"                   绝对路径
  3. "mlx-community/Qwen2.5-7B-Instruct-4bit"  在线仓库名（未下载时自动兜底）
"""
import os

BASE_DIR = os.environ.get("NAS_SUBTITLE_HOME") or os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(BASE_DIR, "models")


def resolve_model(name: str, models_dir: str | None = None) -> str:
    """把配置里的模型标识解析成本地绝对路径；找不到则原样返回（按仓库名处理）。"""
    if not name:
        return name
    name = os.path.expanduser(name.strip())

    # 绝对路径
    if os.path.isabs(name):
        return name if os.path.isdir(name) else name

    # 相对项目根目录
    cand = os.path.join(BASE_DIR, name)
    if os.path.isdir(cand):
        return cand

    # 只给目录名：到 models/ 下找
    root = models_dir or MODELS_DIR
    cand = os.path.join(root, name)
    if os.path.isdir(cand):
        return cand

    # 兜底：目录名做归一化匹配（忽略大小写与分隔符差异）
    if os.path.isdir(root):
        want = name.replace("/", "-").replace("_", "-").lower()
        for d in os.listdir(root):
            if d.replace("_", "-").lower() == want:
                return os.path.join(root, d)

    return name


def local_model_exists(name: str) -> bool:
    p = resolve_model(name)
    return os.path.isdir(p)
