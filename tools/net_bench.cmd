@echo off
cd /d "%~dp0.."
start "" pythonw tools\net_bench_probe.py %*
