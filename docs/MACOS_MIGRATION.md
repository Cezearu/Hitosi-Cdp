# Hitosi CDP · macOS 迁移指南

项目本身**零第三方 Python 依赖**（纯标准库 + `tkinter`），核心 CDP 通信、战斗解析、周回/河道/自发/收菜/圣遗物与肝度统计逻辑均与操作系统无关。代码已完成跨平台安全降级，可直接迁移至 macOS 运行。

## 1. 环境准备

1. **安装带 Tk 支持的 Python 3**（推荐 python.org 官方安装包或 Homebrew）：
   ```bash
   brew install python-tk@3.13   # 若使用 Homebrew Python，必须安装 python-tk
   python3 -c "import tkinter; print(tkinter.TkVersion)"
   ```
2. **以远程调试端口启动 Chrome**（macOS 路径与 Windows 不同）：
   ```bash
   /Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
     --remote-debugging-port=9222 \
     --user-data-dir="$HOME/Library/Application Support/HitosiChromeProfile"
   ```
   > 注意：Chrome 新版要求指定非默认 `--user-data-dir` 才能开放远程调试端口。

## 2. 启动方式（同样支持热改源码）

- **直接双击脚本**：首次迁移后执行 `chmod +x HitosiCDP.command`，即可双击运行。
- **生成原生 `Hitosi CDP.app`（推荐，可拖进 Dock）**：
  ```bash
  chmod +x tools/build_macos_app.sh HitosiCDP.command
  ./tools/build_macos_app.sh
  ```
  生成的 `Hitosi CDP.app` 仅作为轻量启动壳调用当前目录的 `main.py`，修改 `.py` 源码后重启即生效，并自动利用系统内置 `sips` + `iconutil` 生成高清 `.icns` 图标。

## 3. 迁移数据文件

只需复制 `data/` 下的 JSON 配置与统计文件即可保留全部历史：
- `data/config.json`（个人参数与规则）
- `data/farm_stats.json`（历史肝度统计）
- `data/special_drops.json`（出货记录）
- `data/raid_catalog.json` / `data/autohost_state.json`
- `secrets.toml`（Telegram Bot 凭据，如启用）

`data/img_cache/` 与 `data/logs/` 无需搬迁，会自动重建。

## 4. 平台差异说明

| 能力 | Windows | macOS 现状 |
| :--- | :--- | :--- |
| CDP 自动化 / 网络监听 / UI | 完整支持 | 完整支持（已自动切换 `PingFang SC` / `Menlo` 字体） |
| 图标缓存与 JPG→PNG 缩放 | 系统 `gdiplus.dll` | 已适配系统内置 `/usr/bin/sips`（零依赖） |
| 打开日志目录按钮 | `os.startfile` | 已适配 `open` 命令（Finder 打开） |
| 日志自动按天切分与 7 天清理 | 完整支持 | 完整支持 |
| 系统托盘图标 | Win32 `Shell_NotifyIconW` | 自动跳过（保留主窗口与 Dock 图标） |
| 全局热键（F8/F9/F10） | Win32 `RegisterHotKey` | 自动跳过（macOS 全局监听需「辅助功能」权限；先用面板/悬浮条按钮，后续如需可按需接入 Quartz EventTap） |
| 单实例互斥锁 | Win32 `CreateMutexW` | 暂跳过（macOS 可后续加 `fcntl` 文件锁） |
| Windows 系统弹窗通知 | Win32 托盘气泡 | 可通过 PushDeer / Telegram 正常推送（后续可补 `osascript display notification`） |
