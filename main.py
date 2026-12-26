#!/usr/bin/env python3
"""Hitosi CDP · GBF 一体化助手入口。"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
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


def _acquire_single_instance_lock(*, wait_timeout_s: float = 0.0):
    """在 Windows 上获取单实例互斥锁；若已有实例运行则唤起已有窗口并返回 None。"""
    if sys.platform != "win32":
        return object()
    deadline = time.monotonic() + max(0.0, float(wait_timeout_s))
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        while True:
            handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX)
            if not handle:
                return object()
            if kernel32.GetLastError() != _ERROR_ALREADY_EXISTS:
                return handle
            kernel32.CloseHandle(handle)
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)
    except Exception:  # noqa: BLE001
        return object()


def build_restart_command(
    base_dir: Path,
    raw_argv: list[str] | None = None,
    *,
    executable: str | None = None,
) -> list[str]:
    """构造安全重启命令行（复用当前解释器与启动参数，附带 --wait-restart 等待旧锁释放）。"""
    exe = executable or sys.executable
    entry = str(Path(base_dir) / "main.py")
    src_args = list(sys.argv[1:] if raw_argv is None else raw_argv)
    forwarded = [a for a in src_args if a != "--wait-restart"]
    forwarded.append("--wait-restart")
    return [exe, entry, *forwarded]


def spawn_restart_process(
    base_dir: Path,
    raw_argv: list[str] | None = None,
    *,
    executable: str | None = None,
) -> bool:
    """在单实例锁释放后脱离父进程拉起新的 Hitosi CDP 实例。"""
    cmd = build_restart_command(base_dir, raw_argv, executable=executable)
    popen_kw: dict[str, object] = {
        "cwd": str(base_dir),
        "close_fds": True,
    }
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if Path(cmd[0]).name.lower() == "pythonw.exe":
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            popen_kw["creationflags"] = flags
    else:
        popen_kw["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **popen_kw)  # type: ignore[arg-type]
        return True
    except Exception as exc:  # noqa: BLE001
        _show_fatal_startup_error(f"{APP_NAME} 重启失败", f"无法重新启动程序：\n\n{exc}")
        return False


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
    p.add_argument("--wait-restart", action="store_true", help=argparse.SUPPRESS)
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
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(raw_argv)
    default_cfg = str(BASE_DIR / "data" / "config.json")
    instance_lock = None
    if not args.allow_multi and os.path.abspath(args.config) == os.path.abspath(default_cfg):
        wait_s = 5.0 if getattr(args, "wait_restart", False) else 0.0
        instance_lock = _acquire_single_instance_lock(wait_timeout_s=wait_s)
        if instance_lock is None:
            from core.tray import wake_existing_instance

            wake_existing_instance()
            return 0
    logger = None
    restart_requested = False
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
        restart_requested = bool(getattr(app, "restart_requested", False))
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
    if restart_requested:
        spawn_restart_process(BASE_DIR, raw_argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
