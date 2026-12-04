@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   Hitosi CDP - 阶段 0 只读战斗探针（绝不点击、绝不刷新、绝不跳转）
echo   按 Ctrl+C 结束测试并输出汇总，日志自动保存到 data\logs\probe_battle_*.log
echo ============================================================
python tools\probe_battle_cdp.py %*
pause
