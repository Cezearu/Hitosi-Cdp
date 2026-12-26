@echo off
chcp 65001 >nul
cd /d "%~dp0.."
if /i "%~1"=="desktop" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_shortcut.ps1" -Desktop
) else (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0create_shortcut.ps1"
)
if errorlevel 1 (
    echo 创建快捷方式失败，请检查 Python 环境或先运行 tools\build_win_launcher.cmd。
    pause
)
