"""全局热键管理（Windows: RegisterHotKey / 轮询；非 Windows 平台安全降级）。"""

from __future__ import annotations

import ctypes
import queue
import sys
import threading
import time
from typing import Callable

__all__ = ["HotkeyManager", "VK_F8", "VK_F9", "VK_F10"]

WM_HOTKEY = 0x0312
MOD_NOREPEAT = 0x4000
ID_START = 1
ID_STOP = 2
ID_FULL = 3

VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79

if sys.platform == "win32":
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
else:
    wintypes = None  # type: ignore[assignment]
    _user32 = None
    _kernel32 = None


class HotkeyManager(threading.Thread):
    def __init__(self, events: queue.Queue[str], log_fn: Callable[[str], None]) -> None:
        super().__init__(name="hotkeys", daemon=True)
        self.events = events
        self._log = log_fn
        self._running = True
        self._registered = False
        self._thread_id = 0

    def stop(self) -> None:
        self._running = False
        if _user32 is not None and self._thread_id:
            _user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)  # WM_QUIT

    def run(self) -> None:
        if sys.platform != "win32" or _user32 is None or _kernel32 is None or wintypes is None:
            self._log("当前平台非 Windows，已跳过 Win32 全局热键（可在主控台或悬浮条直接操作）")
            return
        self._thread_id = _kernel32.GetCurrentThreadId()
        ok_start = _user32.RegisterHotKey(None, ID_START, MOD_NOREPEAT, VK_F10)
        ok_stop = _user32.RegisterHotKey(None, ID_STOP, MOD_NOREPEAT, VK_F8)
        ok_full = _user32.RegisterHotKey(None, ID_FULL, MOD_NOREPEAT, VK_F9)
        self._registered = bool(ok_start and ok_stop and ok_full)

        if self._registered:
            self._log("全局热键已注册：F10(攻擊) / F9(FULL) / F8(停止)")
            msg = wintypes.MSG()
            while self._running:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret in (0, -1):
                    break
                if msg.message == WM_HOTKEY:
                    if msg.wParam == ID_START:
                        self.events.put("start")
                    elif msg.wParam == ID_FULL:
                        self.events.put("full")
                    elif msg.wParam == ID_STOP:
                        self.events.put("stop")
        else:
            self._log("RegisterHotKey 被占用，自动退化为 10ms 轮询监听")
            prev = {VK_F10: False, VK_F9: False, VK_F8: False}
            while self._running:
                for vk in (VK_F10, VK_F9, VK_F8):
                    down = bool(_user32.GetAsyncKeyState(vk) & 0x8000)
                    if down and not prev[vk]:
                        self.events.put({VK_F10: "start", VK_F9: "full", VK_F8: "stop"}[vk])
                    prev[vk] = down
                time.sleep(0.01)

        if self._registered:
            _user32.UnregisterHotKey(None, ID_START)
            _user32.UnregisterHotKey(None, ID_STOP)
            _user32.UnregisterHotKey(None, ID_FULL)
