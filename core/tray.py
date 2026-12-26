"""纯 Win32 ctypes 系统托盘图标与右键菜单（零第三方依赖）。

支持：
  - 左键单击/双击托盘图标 → 呼出主窗口；
  - 右键弹出原生系统菜单：打开主面板、显示/隐藏悬浮条、超级按键启停、退出程序；
  - 退出时自动注销托盘图标，不残留幽灵图标。
"""

from __future__ import annotations

import ctypes
import os
import queue
import struct
import sys
import threading
import zlib
from pathlib import Path

from core.version import APP_NAME, APP_SUBTITLE

__all__ = ["TrayIcon", "ensure_default_ico", "wake_existing_instance", "TRAY_WINDOW_TITLE"]

TRAY_WINDOW_TITLE = "HitosiCdpTrayHost"
SM_CXSMICON = 49
SM_CYSMICON = 50

WM_USER = 0x0400
WM_TRAY = WM_USER + 20
WM_COMMAND = 0x0111
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

CMD_OPEN = 1001
CMD_TOGGLE_FLOAT = 1002
CMD_SK_ATTACK = 1003
CMD_SK_FULL = 1004
CMD_SK_STOP = 1005
CMD_RESTART = 1098
CMD_QUIT = 1099

if sys.platform == "win32":
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    shell32 = ctypes.windll.shell32

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]
else:
    wintypes = None  # type: ignore[assignment]
    user32 = None
    kernel32 = None
    shell32 = None
    WNDPROC = None
    WNDCLASSW = None  # type: ignore[assignment,misc]
    GUID = None  # type: ignore[assignment,misc]
    NOTIFYICONDATAW = None  # type: ignore[assignment,misc]


def wake_existing_instance() -> bool:
    """若已有实例驻留托盘，向其隐藏消息窗投递唤起指令并返回 True。"""
    if sys.platform != "win32" or user32 is None:
        return False
    try:
        hwnd = user32.FindWindowW(None, TRAY_WINDOW_TITLE)
        if hwnd:
            user32.PostMessageW(hwnd, WM_COMMAND, CMD_OPEN, 0)
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _make_png_32x32() -> bytes:
    """用纯标准库生成一张 32x32 蓝底圆角白色 H 字母 PNG（用于内嵌 ICO）。"""
    w = h = 32
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # filter type 0
        for x in range(w):
            # 简单圆角裁剪
            dx = min(x, w - 1 - x)
            dy = min(y, h - 1 - y)
            if dx + dy < 4:
                raw.extend((0, 0, 0, 0))
                continue
            # 白色 'H' 笔画
            is_h = (
                (7 <= x <= 11 and 6 <= y <= 25)
                or (20 <= x <= 24 and 6 <= y <= 25)
                or (11 <= x <= 20 and 14 <= y <= 17)
            )
            if is_h:
                raw.extend((255, 255, 255, 255))
            elif x == 0 or y == 0 or x == w - 1 or y == h - 1:
                raw.extend((33, 150, 243, 255))
            else:
                # 深蓝渐变底
                raw.extend((15, 52, 96 + y * 2, 255))

    def chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), 9)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def ensure_default_ico(path: Path) -> Path:
    """若目标 .ico 不存在，自动生成一枚 32x32 PNG-in-ICO 图标（Windows Vista+ 原生支持）。"""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        png = _make_png_32x32()
        # ICONDIR (6B) + ICONDIRENTRY (16B) + PNG data
        ico = (
            struct.pack("<HHH", 0, 1, 1)
            + struct.pack("<BBBBHHII", 32, 32, 0, 0, 1, 32, len(png), 22)
            + png
        )
        path.write_bytes(ico)
    return path


class TrayIcon(threading.Thread):
    """独立消息循环线程运行 Windows 托盘图标，所有操作以事件名投递到 GUI 队列。"""

    def __init__(
        self,
        events: queue.Queue[str],
        ico_path: Path,
        tooltip: str = f"{APP_NAME} · {APP_SUBTITLE}",
    ) -> None:
        super().__init__(name="tray-icon", daemon=True)
        self.events = events
        self.ico_path = ico_path
        self.tooltip = tooltip[:127]
        self._hwnd: int = 0
        self._hicon: int = 0
        self._nid: NOTIFYICONDATAW | None = None
        self._wndproc_ref = None
        self._ready = threading.Event()

    def show_notification(self, title: str, message: str) -> bool:
        """通过托盘图标弹出原生 Windows 10/11 系统通知（不抢焦点、零第三方依赖）。"""
        hwnd = self._hwnd
        if not hwnd:
            return False
        try:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = NIF_INFO
            nid.szInfoTitle = str(title or APP_NAME)[:63]
            nid.szInfo = str(message or "")[:255]
            nid.dwInfoFlags = NIIF_INFO
            return bool(shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))
        except Exception:  # noqa: BLE001
            return False

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001
                pass

    def _show_menu(self, hwnd: int) -> None:
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            user32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN, "打开主面板")
            user32.AppendMenuW(hmenu, MF_STRING, CMD_TOGGLE_FLOAT, "显示 / 隐藏 左侧悬浮条")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, CMD_SK_ATTACK, "启动超级按键 (F10 · 仅Auto)")
            user32.AppendMenuW(hmenu, MF_STRING, CMD_SK_FULL, "启动超级按键 (F9 · FullAuto)")
            user32.AppendMenuW(hmenu, MF_STRING, CMD_SK_STOP, "停止超级按键 (F8)")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, CMD_RESTART, "重启程序")
            user32.AppendMenuW(hmenu, MF_STRING, CMD_QUIT, "退出程序")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            user32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            user32.PostMessageW(hwnd, 0, 0, 0)
        finally:
            user32.DestroyMenu(hmenu)

    def run(self) -> None:
        if sys.platform != "win32" or user32 is None or kernel32 is None or shell32 is None:
            self._ready.set()
            return
        hinst = kernel32.GetModuleHandleW(None)
        class_name = f"HitosiCdpTrayClass_{os.getpid()}_{id(self)}"

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAY:
                ev = lparam & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.events.put("tray_open")
                elif ev == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                mapping = {
                    CMD_OPEN: "tray_open",
                    CMD_TOGGLE_FLOAT: "tray_toggle_float",
                    CMD_SK_ATTACK: "start",
                    CMD_SK_FULL: "full",
                    CMD_SK_STOP: "stop",
                    CMD_RESTART: "tray_restart",
                    CMD_QUIT: "tray_quit",
                }
                if cmd in mapping:
                    self.events.put(mapping[cmd])
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                if self._nid is not None:
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                    self._nid = None
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(wndproc)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(0, class_name, TRAY_WINDOW_TITLE, 0, 0, 0, 0, 0, 0, 0, hinst, None)
        self._hwnd = hwnd
        if not hwnd:
            self._ready.set()
            return

        hicon = 0
        if self.ico_path.exists():
            # 按当前系统 DPI 的原生托盘小图标像素尺寸加载，避免缩放发虚
            cx = int(user32.GetSystemMetrics(SM_CXSMICON) or 0) or 32
            cy = int(user32.GetSystemMetrics(SM_CYSMICON) or 0) or 32
            hicon = user32.LoadImageW(
                None, str(self.ico_path), IMAGE_ICON, cx, cy, LR_LOADFROMFILE
            )
            if not hicon:
                hicon = user32.LoadImageW(
                    None, str(self.ico_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE | LR_DEFAULTSIZE
                )
        if not hicon:
            hicon = user32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR))
        self._hicon = hicon

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = hicon
        nid.szTip = self.tooltip
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        self._nid = nid
        self._ready.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._nid is not None:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            self._nid = None
        if self._hicon:
            try:
                user32.DestroyIcon(self._hicon)
            except Exception:  # noqa: BLE001
                pass
        try:
            user32.UnregisterClassW(class_name, hinst)
        except Exception:  # noqa: BLE001
            pass
