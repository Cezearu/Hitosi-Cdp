#!/usr/bin/env bash
# Hitosi CDP macOS 启动脚本（双击可直接运行，始终读取当前目录最新源码，支持热改）
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$APP_DIR"

# 优先使用项目内虚拟环境，其次 Homebrew / 系统 python3
if [[ -x "$APP_DIR/.venv/bin/python3" ]]; then
  PY="$APP_DIR/.venv/bin/python3"
elif [[ -x "/opt/homebrew/bin/python3" ]]; then
  PY="/opt/homebrew/bin/python3"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  osascript -e 'display alert "Hitosi CDP 启动失败" message "未找到 python3，请先通过 Homebrew 或 python.org 安装 Python 3（需包含 Tk 支持）。" as critical'
  exit 1
fi

nohup "$PY" "$APP_DIR/main.py" "$@" >/dev/null 2>&1 &
disown
