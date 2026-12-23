#!/usr/bin/env python3
"""Hitosi CDP · GBF 一体化助手入口。"""

from __future__ import annotations

import argparse
import ctypes
import os
import sys
import time
import traceback
from pathlib import Path

_APP_USER_MODEL_ID = "Cezearu.HitosiCDP.App"
_SINGLE_INSTANCE_MUTEX = "Local\\HitosiCdpSingleInstanceMutex_v1"
_ERROR_ALREADY_EXISTS = 183


# 必须在创建任何 Tk 窗口之前开启 Windows 高 DPI 感知与独立 AppUserModelID，
# 既解决高分屏字体模糊，也让任务栏显示独立专属图标而非通用 Python 图标。
def _enable_high_dpi() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(_APP_USER_MODEL_ID)
    except Exception:  # noqa: BLE001
        pass
    for fn in (
        lambda: ctypes.windll.shcore.SetProcessDpiAwareness(2),  # Per-Monitor DPI Aware
        lambda: ctypes.windll.shcore.SetProcessDpiAwareness(1),  # System DPI Aware
        lambda: ctypes.windll.user32.SetProcessDPIAware(),
    ):
        try:
            fn()
            return
        except Exception:  # noqa: BLE001
            continue


def _acquire_single_instance_lock():
    """在 Windows 上获取单实例互斥锁；若已有实例运行则唤起已有窗口并返回 None。"""
    if sys.platform != "win32":
        return object()
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX)
        if not handle:
            return object()
        if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return handle
    except Exception:  # noqa: BLE001
        return object()


_enable_high_dpi()

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream and (_stream.encoding or "").lower().replace("-", "") != "utf8":
            _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.version import APP_NAME, APP_SUBTITLE, __version__
from ui.hub_window import HubApp


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=f"{APP_NAME} · {APP_SUBTITLE} v{__version__}")
    p.add_argument("-V", "--version", action="version", version=f"{APP_NAME} v{__version__}")
    p.add_argument("--debug", action="store_true", help="启动时开启 Debug 日志与控制台输出")
    p.add_argument("--config", default=str(BASE_DIR / "data" / "config.json"), help="配置文件路径")
    p.add_argument("--allow-multi", action="store_true", help="允许同时启动多个实例")
    return p


def _show_fatal_startup_error(title: str, detail: str) -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(None, detail[:1200], title, 0x10)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        sys.stderr.write(f"{title}: {detail}\n")
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    default_cfg = str(BASE_DIR / "data" / "config.json")
    instance_lock = None
    if not args.allow_multi and os.path.abspath(args.config) == os.path.abspath(default_cfg):
        instance_lock = _acquire_single_instance_lock()
        if instance_lock is None:
            from core.tray import wake_existing_instance

            wake_existing_instance()
            return 0
    logger = None
    try:
        config = ConfigStore(args.config)
        if args.debug:
            config.set("debug_mode", True, persist=False)
        log_path = BASE_DIR / "data" / "logs" / f"hitosi_{time.strftime('%Y%m%d')}.log"
        logger = LogBus(max_entries=1500, console=bool(args.debug), log_file=log_path)
        if config.last_load_warning:
            logger.warn("Config", config.last_load_warning)
        engine = UnifiedEngine(config, logger)
        app = HubApp(engine, config, logger, base_dir=BASE_DIR)
        app.run()
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        if logger is not None:
            logger.error("Core", f"启动或运行期间发生致命错误: {exc}\n{tb}")
        _show_fatal_startup_error(
            f"{APP_NAME} 启动失败",
            f"程序启动时发生异常，请检查日志（data/logs/）：\n\n{exc}",
        )
        return 1
    finally:
        if isinstance(instance_lock, int) and instance_lock and sys.platform == "win32":
            try:
                kernel32 = ctypes.windll.kernel32
                kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                kernel32.CloseHandle.restype = ctypes.c_bool
                kernel32.CloseHandle(instance_lock)
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
