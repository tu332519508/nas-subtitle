#!/bin/bash
# 切换本地翻译模型：拉取模型 + 更新 config.yaml
# 用法: bash switch-model.sh qwen2.5:14b-instruct
set -e

MODEL="$1"
if [ -z "$MODEL" ]; then
  echo "用法: bash switch-model.sh <模型名>"
  echo "示例: bash switch-model.sh qwen2.5:14b-instruct"
  echo "当前已安装模型:"
  ollama list 2>/dev/null || true
  exit 1
fi

CONFIG="$(dirname "$0")/config.yaml"
echo "==> 拉取模型 $MODEL"
ollama pull "$MODEL"

echo "==> 更新 config.yaml"
python3 - "$MODEL" "$CONFIG" <<'PY'
import sys, re
model, path = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as f:
    text = f.read()
# 替换 translate 段里的 model 行（保留缩进与注释）
new, n = re.subn(r'(\n  model: )"[^\"]+"', r'\1"' + model + '"', text, count=1)
if n == 0:
    sys.exit("未找到 translate.model 配置行")
with open(path, "w", encoding="utf-8") as f:
    f.write(new)
print(f"已将 translate.model 设为 {model}")
PY

echo "==> 完成。当前配置:"
grep -A3 '^translate:' "$CONFIG" | head -5
