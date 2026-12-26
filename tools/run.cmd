@echo off
cd /d "%~dp0.."
if exist "HitosiCDP.exe" (
    start "" "HitosiCDP.exe" %*
) else (
    start "" pythonw main.py %*
)
