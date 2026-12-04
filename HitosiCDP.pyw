#!/usr/bin/env pythonw
"""Hitosi CDP 无控制台静默启动入口（双击零黑框闪烁，始终运行最新源码）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from main import main

if __name__ == "__main__":
    sys.exit(main())
