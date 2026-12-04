#!/usr/bin/env python3
"""Hitosi CDP · GBF 一体化助手入口。"""

from __future__ import annotations

import argparse
import ctypes
import sys
import time
from pathlib import Path

# 必须在创建任何 Tk 窗口之前开启 Windows 高 DPI 感知，彻底解决高分屏字体模糊
def _enable_high_dpi() -> None:
    if sys.platform != "win32":
        return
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
from core.version import __version__
from ui.hub_window import HubApp


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=f"Hitosi CDP v{__version__} · GBF 一体化助手")
    p.add_argument("-V", "--version", action="version", version=f"Hitosi CDP v{__version__}")
    p.add_argument("--debug", action="store_true", help="启动时开启 Debug 日志与控制台输出")
    p.add_argument("--config", default=str(BASE_DIR / "data" / "config.json"), help="配置文件路径")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = ConfigStore(args.config)
    if args.debug:
        config.set("debug_mode", True, persist=False)
    log_path = BASE_DIR / "data" / "logs" / f"hitosi_{time.strftime('%Y%m%d')}.log"
    logger = LogBus(max_entries=1500, console=bool(args.debug), log_file=log_path)
    engine = UnifiedEngine(config, logger)
    app = HubApp(engine, config, logger, base_dir=BASE_DIR)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
