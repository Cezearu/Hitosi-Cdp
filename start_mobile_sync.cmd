@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === HitosiCDP 手机端 SkyLeap 录像 HTTPS 同步服务 ===
echo 默认监听: https://0.0.0.0:8098/api/hitosi/upload
echo 公网转发示例: 路由器将外网 44498 转发至本机 8098 -> 手机填 https://cezearu.top:44498
echo.
python tools\mobile_sync_daemon.py
pause
