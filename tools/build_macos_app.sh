#!/usr/bin/env bash
# 在 macOS 上生成一个原生 "Hitosi CDP.app" 启动器（指向当前源码目录，支持热改源码，可直接拖进 Dock / 应用程序）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT_APP="${1:-$APP_DIR/Hitosi CDP.app}"

rm -rf "$OUT_APP"
mkdir -p "$OUT_APP/Contents/MacOS" "$OUT_APP/Contents/Resources"

# 1. 利用 macOS 内置 sips + iconutil 将 assets/app_icon.png 转为原生 .icns
SRC_PNG="$APP_DIR/assets/app_icon.png"
if [[ -f "$SRC_PNG" ]] && command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  ICONSET="$(mktemp -d)/AppIcon.iconset"
  mkdir -p "$ICONSET"
  for sz in 16 32 64 128 256 512; do
    sips -z "$sz" "$sz" "$SRC_PNG" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z "$sz2" "$sz2" "$SRC_PNG" --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o "$OUT_APP/Contents/Resources/AppIcon.icns"
  rm -rf "$(dirname "$ICONSET")"
fi

# 2. Info.plist
cat > "$OUT_APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Hitosi CDP</string>
  <key>CFBundleDisplayName</key>
  <string>Hitosi CDP</string>
  <key>CFBundleIdentifier</key>
  <string>top.cezearu.hitosicdp</string>
  <key>CFBundleVersion</key>
  <string>1.0</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleExecutable</key>
  <string>HitosiCDP</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST

# 3. 可执行壳（动态读取源码目录，支持热改）
cat > "$OUT_APP/Contents/MacOS/HitosiCDP" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:\$PATH"
APP_DIR="$APP_DIR"
cd "\$APP_DIR"
if [[ -x "\$APP_DIR/.venv/bin/python3" ]]; then
  PY="\$APP_DIR/.venv/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY="\$(command -v python3)"
else
  osascript -e 'display alert "Hitosi CDP 启动失败" message "未找到 python3。" as critical'
  exit 1
fi
exec "\$PY" "\$APP_DIR/main.py" "\$@"
EOF
chmod +x "$OUT_APP/Contents/MacOS/HitosiCDP"
echo "已生成 macOS 应用包: $OUT_APP"
