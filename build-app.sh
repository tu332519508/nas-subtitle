#!/bin/bash
# 把 Mac 端打包成可双击的 .app
#   ./build-app.sh
# 产物：dist/NAS中文字幕.app
#
# 依赖用「下载 wheel + 解压」方式装进 app 内，避开 pip --target 在沙箱下的
# 目录移动问题；同时跳过 mlx-whisper 声明但其实用不到的 torch（省 600MB）。
set -e

PROJ="$(cd "$(dirname "$0")" && pwd)"
APP_NAME="NAS中文字幕"
APP="$PROJ/dist/$APP_NAME.app"

# 自动定位 Python 运行时（在 venv 里执行也能拿到真实安装目录）
PYSRC="${PYSRC:-$(python3 -c 'import sys; print(sys.base_prefix)' 2>/dev/null)}"
if [ -z "$PYSRC" ] || [ ! -x "$PYSRC/bin/python3" ]; then
  echo "找不到 Python 运行时。请先 ./setup.sh，或手动指定："
  echo "  PYSRC=/path/to/python ./build-app.sh"
  exit 1
fi
SRCPY="$PYSRC/bin/python3"
PYVER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"

MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"
WHEELS="${WHEELS:-/tmp/ns-wheels}"
PYSITE="lib/python${PYVER}/site-packages"

echo "==> 清理旧产物"
# 沙箱会拦截批量删除，改为移动到临时目录（系统重启自动清理）
if [ -e "$APP" ]; then
  mkdir -p /tmp/nas-subtitle-old
  mv "$APP" "/tmp/nas-subtitle-old/app_$(date +%s).app" 2>/dev/null || true
fi
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/bin" "$APP/Contents/Resources/app"

echo "==> 复制 Python 运行时（排除 site-packages）"
rsync -a \
  --exclude 'site-packages' --exclude '__pycache__' --exclude '*.pyc' \
  "$PYSRC/" "$APP/Contents/Resources/python/"

PY="$APP/Contents/Resources/python/bin/python3"
DST_SITE="$APP/Contents/Resources/python/$PYSITE"
chmod +x "$PY" 2>/dev/null || true
mkdir -p "$DST_SITE"

echo "==> 准备依赖 wheel（缓存于 $WHEELS）"
mkdir -p "$WHEELS"
# 主包用 --no-deps，避免被 mlx-whisper 的 torch 声明拖入 600MB
"$SRCPY" -m pip download -q -d "$WHEELS" -i "$MIRROR" --no-deps \
  mlx-whisper mlx-lm flask pywebview requests PyYAML imageio-ffmpeg qrcode \
  numba more-itertools tiktoken scipy 2>&1 | grep -viE "notice|warning" || true
# 其余依赖交给 pip 解析（此时不会引入 torch）
"$SRCPY" -m pip download -q -d "$WHEELS" -i "$MIRROR" \
  mlx-lm flask pywebview requests PyYAML imageio-ffmpeg qrcode \
  numba more-itertools tiktoken scipy 2>&1 | grep -viE "notice|warning" || true

echo "==> 解压 wheel 到 app"
python3 - "$WHEELS" "$DST_SITE" <<'PYUNZIP'
import os, sys, zipfile, glob
wheels, dst = sys.argv[1], sys.argv[2]
n = 0
for w in sorted(glob.glob(os.path.join(wheels, "*.whl"))):
    with zipfile.ZipFile(w) as z:
        z.extractall(dst)
    n += 1
print(f"   解压 {n} 个 wheel")
PYUNZIP

# proxy_tools 只发布源码包（tar.gz），从源环境直接复制现成安装
SRC_SITE="$PYSRC/$PYSITE"
for pkg in proxy_tools proxy_tools-0.1.0.dist-info; do
  if [ -e "$SRC_SITE/$pkg" ] && [ ! -e "$DST_SITE/$pkg" ]; then
    cp -R "$SRC_SITE/$pkg" "$DST_SITE/" 2>/dev/null || true
  fi
done

echo "==> 校验依赖可导入"
"$PY" -c "import mlx.core, mlx_lm, mlx_whisper, flask, webview, requests, yaml; print('   依赖校验通过')"

echo "==> 复制应用代码"
cp "$PROJ"/app.py "$PROJ"/desktop.py "$PROJ"/transcriber.py \
   "$PROJ"/translator.py "$PROJ"/subtitle.py "$PROJ"/model_utils.py \
   "$PROJ"/download-models.py "$PROJ"/config.yaml \
   "$APP/Contents/Resources/app/"
cp -R "$PROJ/web" "$APP/Contents/Resources/app/web"
cp "$PROJ/bin/ffmpeg" "$APP/Contents/Resources/bin/ffmpeg"
chmod +x "$APP/Contents/Resources/bin/ffmpeg"

echo "==> 写入 Info.plist"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>$APP_NAME</string>
  <key>CFBundleDisplayName</key><string>$APP_NAME</string>
  <key>CFBundleIdentifier</key><string>local.nassubtitle.app</string>
  <key>CFBundleVersion</key><string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleExecutable</key><string>NASSubtitle</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key>
  <dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict>
</plist>
PLIST

echo "==> 写入启动脚本"
cat > "$APP/Contents/MacOS/NASSubtitle" <<LAUNCH
#!/bin/bash
HERE="\$(cd "\$(dirname "\$0")/../Resources" && pwd)"

# 配置与模型所在的项目目录（改 config.yaml / 换模型后无需重新打包）
export NAS_SUBTITLE_HOME="$PROJ"
# 自带 ffmpeg 优先（mlx-whisper 解码音频要用）
export PATH="\$HERE/bin:\$PATH"
# 不在启动时联网查模型更新
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1

cd "\$HERE/app" || exit 1
exec "\$HERE/python/bin/python3" desktop.py
LAUNCH
chmod +x "$APP/Contents/MacOS/NASSubtitle"

# 图标
if [ -f "$PROJ/build/AppIcon.icns" ]; then
  echo "==> 打包图标"
  cp "$PROJ/build/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
fi

xattr -cr "$APP" 2>/dev/null || true

echo ""
echo "==> 完成：$APP"
du -sh "$APP"
