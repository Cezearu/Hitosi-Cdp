"""曜石黑现代深色主题引擎与零依赖 Tkinter 现代控件库。

特性：
  - 曜石纯黑多层级表面 + 贴合新纹章图标的薄荷青点缀色（零第三方依赖）；
  - Win10/11 原生深黑标题栏与深色边框（dwmapi DwmSetWindowAttribute）；
  - 深色 ttk.Combobox（含下拉弹出列表）与深色极简滚动条；
  - 圆角拟态按钮 ModernButton（平滑圆角 + 悬停/按压反馈 + 语义预设）；
  - 现代药丸滑动拨动开关 ToggleButton（保持与旧版完全兼容的接口）。
"""

from __future__ import annotations

import ctypes
import re
import sys
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk
from typing import Callable

__all__ = [
    "COLORS",
    "BUTTON_PRESETS",
    "FONT_UI",
    "FONT_MONO",
    "ModernButton",
    "ToggleButton",
    "VectorIcon",
    "ScrollableFrame",
    "HoverBubble",
    "apply_dark_titlebar",
    "place_window_near_parent",
    "configure_ttk_theme",
    "make_card",
    "style_entry",
    "parse_quest_id",
]

if sys.platform == "darwin":
    FONT_UI = "PingFang SC"
    FONT_MONO = "Menlo"
elif sys.platform == "win32":
    FONT_UI = "Microsoft YaHei UI"
    FONT_MONO = "Consolas"
else:
    FONT_UI = "Noto Sans CJK SC"
    FONT_MONO = "DejaVu Sans Mono"

# 曜石纯黑 + 薄荷青点缀（与 assets/app_icon.png 主色 #77C7AF 呼应）
COLORS: dict[str, str] = {
    # 多层级纯黑 / 碳灰表面
    "bg": "#090a0d",
    "nav_bg": "#050608",
    "nav_hover": "#11141b",
    "nav_active": "#0f201c",
    "card": "#111318",
    "card_alt": "#161922",
    "surface": "#0c0e13",
    "surface_hover": "#161a24",
    "input_bg": "#0a0c10",
    "log_bg": "#06070a",
    "float_bg": "#090a0e",
    "float_box": "#13161e",
    # 细腻发丝线边框
    "border": "#1e232d",
    "border_strong": "#2d3545",
    "input_border": "#262c38",
    # 文本层级（深色对比度强化至 WCAG AA >= 4.5:1）
    "fg": "#f1f5f9",
    "fg_sub": "#cbd5e1",
    "muted": "#8b97ad",
    "muted_dim": "#647087",
    # 品牌薄荷青强调色
    "accent": "#4ec7a5",
    "accent_hover": "#64d8b7",
    "accent_active": "#38ad8d",
    "accent_soft": "#102822",
    "accent_border": "#286958",
    "accent_fg": "#041a13",
    "accent_text": "#6fe2c1",
    # FullAuto 专属天青蓝点缀
    "cyan": "#38bdf8",
    "cyan_hover": "#7dd3fc",
    "cyan_soft": "#0e2230",
    "cyan_border": "#1d5478",
    "cyan_fg": "#7dd3fc",
    # 悬浮条中性闲置态（去红警态）
    "pill_off_bg": "#141822",
    "pill_off_hover": "#1d2331",
    "pill_off_active": "#10131b",
    "pill_off_fg": "#8b97ad",
    "pill_off_border": "#2a3242",
    # 肝度月历热力底色与出货监控
    "heat_1": "#0f1e1b",
    "heat_2": "#132c26",
    "heat_3": "#183d33",
    "watch_bg": "#231b0b",
    # 语义色
    "green": "#22c55e",
    "green_hover": "#34d399",
    "green_soft": "#0e291b",
    "green_fg": "#4ade80",
    "red": "#ef4444",
    "red_hover": "#f87171",
    "red_soft": "#2b1216",
    "red_fg": "#f87171",
    "blue": "#3b82f6",
    "blue_hover": "#60a5fa",
    "blue_soft": "#12213b",
    "blue_fg": "#93c5fd",
    "yellow": "#fbbf24",
    "yellow_soft": "#2a200c",
    "yellow_fg": "#fde047",
    "orange": "#f97316",
}

# 现代按钮语义预设：(bg, hover, active, fg, border)
BUTTON_PRESETS: dict[str, tuple[str, str, str, str, str]] = {
    "primary": ("#3db896", "#4ecaa7", "#2e9e7e", "#041a13", "#58d6b2"),
    "secondary": ("#181c24", "#232936", "#12151c", "#e4e9f2", "#2d3444"),
    "ghost": ("#11141b", "#1b202b", "#0d0f15", "#cbd5e1", "#222836"),
    "teal": ("#102c25", "#173d34", "#0c221c", "#6fe2c1", "#286e5c"),
    "cyan": ("#0e2536", "#14354d", "#0a1c29", "#7dd3fc", "#23648e"),
    "success": ("#178a4e", "#1fa35d", "#12703f", "#ffffff", "#2bc273"),
    "danger": ("#cc3344", "#e04354", "#a82635", "#ffffff", "#eb5b6b"),
    "danger_soft": ("#241115", "#34171d", "#1b0c0f", "#f87171", "#4a1e26"),
    "blue": ("#2563eb", "#3b82f6", "#1d4ed8", "#ffffff", "#528bf8"),
    "disabled": ("#13161d", "#13161d", "#13161d", "#647087", "#202530"),
}

_QUEST_ID_RE = re.compile(r"quest_id=(\d+)")


def parse_quest_id(url: str) -> str:
    if not url:
        return "未设定"
    if "skip_count" in url or "is_event_hell_skip" in url:
        return "Hell扫荡"
    m = _QUEST_ID_RE.search(url)
    if m:
        return m.group(1)
    parts = url.rstrip("/").split("/")
    if len(parts) >= 2 and parts[-2]:
        return parts[-2]
    return "未知"


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    c = (color or "").strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) != 6:
        return (30, 35, 45)
    try:
        return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
    except ValueError:
        return (30, 35, 45)


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02x}{max(0, min(255, g)):02x}{max(0, min(255, b)):02x}"


def _adjust_hex(color: str, delta: int) -> str:
    r, g, b = _hex_to_rgb(color)
    return _rgb_to_hex(r + delta, g + delta, b + delta)


def _hex_to_colorref(color: str) -> int:
    """将 #RRGGBB 转为 Win32 COLORREF (0x00BBGGRR)。"""
    r, g, b = _hex_to_rgb(color)
    return (b << 16) | (g << 8) | r


def _widget_bg(widget: tk.Misc, fallback: str = COLORS["card"]) -> str:
    try:
        bg = str(widget.cget("bg"))
        if bg:
            return bg
    except Exception:  # noqa: BLE001
        pass
    return fallback


def _dpi_scale(widget: tk.Misc) -> float:
    try:
        return max(1.0, float(widget.winfo_fpixels("1i")) / 96.0)
    except Exception:  # noqa: BLE001
        return 1.0


def apply_dark_titlebar(
    window: tk.Misc,
    *,
    caption_hex: str = COLORS["bg"],
    border_hex: str = COLORS["border_strong"],
    text_hex: str = COLORS["fg"],
) -> bool:
    """启用 Windows 10/11 原生深色标题栏与自定义纯黑标题栏底色（零依赖）。"""
    if sys.platform != "win32":
        return False
    try:
        window.update_idletasks()
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = int(window.winfo_id())
        parent = int(user32.GetParent(hwnd) or 0)
        target_hwnd = parent or hwnd
        if not target_hwnd:
            return False

        dark_val = ctypes.c_int(1)
        ok = False
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10 1903+)
            res = dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(target_hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(dark_val),
                ctypes.sizeof(dark_val),
            )
            if res == 0:
                ok = True
                break

        # Win11 专属：标题栏背景、边框、文字精确配色（旧版 Win10 自动静默忽略）
        for attr, hx in ((35, caption_hex), (34, border_hex), (36, text_hex)):
            cref = ctypes.c_uint(_hex_to_colorref(hx))
            dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(target_hwnd),
                ctypes.c_uint(attr),
                ctypes.byref(cref),
                ctypes.sizeof(cref),
            )
        return ok
    except Exception:  # noqa: BLE001
        return False


def _monitor_work_area_for_widget(widget: tk.Misc) -> tuple[int, int, int, int] | None:
    """Windows 多屏工作区查询（零依赖 Win32 API），返回 (left, top, right, bottom)。"""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        user32 = ctypes.windll.user32
        hwnd = int(widget.winfo_id())
        parent = int(user32.GetParent(hwnd) or 0)
        target_hwnd = parent or hwnd
        if not target_hwnd:
            return None
        hmon = user32.MonitorFromWindow(ctypes.c_void_p(target_hwnd), 2)
        if not hmon:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(info)):
            return None
        r = info.rcWork
        return int(r.left), int(r.top), int(r.right), int(r.bottom)
    except Exception:  # noqa: BLE001
        return None


def place_window_near_parent(
    win: tk.Toplevel,
    parent: tk.Misc | None,
    *,
    width: int | None = None,
    height: int | None = None,
) -> tuple[int, int]:
    """将弹窗居中定位在主窗口/父窗口附近，并钳制在对应显示器工作区内，避免出现在屏幕左上角。"""
    win.update_idletasks()
    w = max(1, int(width) if width is not None else int(win.winfo_reqwidth()))
    h = max(1, int(height) if height is not None else int(win.winfo_reqheight()))

    anchor: tk.Misc | None = None
    if parent is not None:
        try:
            anchor = parent.winfo_toplevel()
            anchor.update_idletasks()
        except tk.TclError:
            anchor = None

    work = _monitor_work_area_for_widget(anchor or win)
    if work is not None:
        mon_l, mon_t, mon_r, mon_b = work
    else:
        mon_l, mon_t = 0, 0
        mon_r = max(w + 40, int(win.winfo_screenwidth()))
        mon_b = max(h + 40, int(win.winfo_screenheight()))

    max_w = max(240, mon_r - mon_l - 24)
    max_h = max(180, mon_b - mon_t - 24)
    w = min(w, max_w)
    h = min(h, max_h)

    px: int | None = None
    py: int | None = None
    if anchor is not None:
        try:
            aw = int(anchor.winfo_width())
            ah = int(anchor.winfo_height())
            ax = int(anchor.winfo_rootx())
            ay = int(anchor.winfo_rooty())
            if aw > 40 and ah > 40:
                px = ax + (aw - w) // 2
                py = ay + (ah - h) // 2
        except tk.TclError:
            pass

    if px is None or py is None:
        px = mon_l + (mon_r - mon_l - w) // 2
        py = mon_t + (mon_b - mon_t - h) // 2

    margin = 12
    px = max(mon_l + margin, min(mon_r - w - margin, px))
    py = max(mon_t + margin, min(mon_b - h - margin, py))

    if width is not None and height is not None:
        win.geometry(f"{w}x{h}+{px}+{py}")
    else:
        win.geometry(f"+{px}+{py}")
    return px, py


def configure_ttk_theme(root: tk.Misc, scale: float = 1.0) -> None:
    """将 ttk 控件（Combobox、Scrollbar 等）统一配置为曜石纯黑风格。"""
    top = root.winfo_toplevel()
    if getattr(top, "_hitosi_ttk_ready", False):
        return
    setattr(top, "_hitosi_ttk_ready", True)
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    pad_x = max(4, int(round(6 * scale)))
    pad_y = max(3, int(round(4 * scale)))
    sb_w = max(8, int(round(10 * scale)))

    # 深色 Combobox（含只读态、焦点态与下拉菜单列表）
    style.configure(
        "TCombobox",
        fieldbackground=COLORS["input_bg"],
        background=COLORS["card_alt"],
        foreground=COLORS["fg"],
        arrowcolor=COLORS["muted"],
        bordercolor=COLORS["input_border"],
        darkcolor=COLORS["input_border"],
        lightcolor=COLORS["input_border"],
        insertcolor=COLORS["fg"],
        selectbackground=COLORS["accent_soft"],
        selectforeground=COLORS["accent_text"],
        padding=(pad_x, pad_y),
    )
    style.map(
        "TCombobox",
        fieldbackground=[
            ("readonly", COLORS["input_bg"]),
            ("disabled", COLORS["surface"]),
        ],
        foreground=[
            ("readonly", COLORS["fg"]),
            ("disabled", COLORS["muted"]),
        ],
        background=[
            ("active", COLORS["surface_hover"]),
            ("pressed", COLORS["accent_soft"]),
        ],
        arrowcolor=[
            ("active", COLORS["accent_text"]),
            ("focus", COLORS["accent"]),
        ],
        bordercolor=[
            ("focus", COLORS["accent"]),
            ("hover", COLORS["border_strong"]),
        ],
        lightcolor=[("focus", COLORS["accent"])],
        darkcolor=[("focus", COLORS["accent"])],
    )

    # Combobox 弹出列表（Tk 原生 Listbox）深色配色
    try:
        top = root.winfo_toplevel()
        top.option_add("*TCombobox*Listbox*Background", COLORS["card"])
        top.option_add("*TCombobox*Listbox*Foreground", COLORS["fg"])
        top.option_add("*TCombobox*Listbox*selectBackground", COLORS["accent_soft"])
        top.option_add("*TCombobox*Listbox*selectForeground", COLORS["accent_text"])
        top.option_add("*TCombobox*Listbox*Font", (FONT_UI, 9))
    except tk.TclError:
        pass

    # 极简无箭头深色垂直滚动条
    style.layout(
        "Dark.Vertical.TScrollbar",
        [
            (
                "Vertical.Scrollbar.trough",
                {
                    "sticky": "ns",
                    "children": [
                        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"}),
                    ],
                },
            )
        ],
    )
    style.configure(
        "Dark.Vertical.TScrollbar",
        troughcolor=COLORS["bg"],
        background="#232834",
        bordercolor=COLORS["bg"],
        darkcolor="#232834",
        lightcolor="#232834",
        troughrelief="flat",
        relief="flat",
        borderwidth=0,
        width=sb_w,
    )
    style.map(
        "Dark.Vertical.TScrollbar",
        background=[
            ("pressed", COLORS["accent"]),
            ("active", "#363f52"),
        ],
    )

    # 日志区纯黑背景滚动条变体
    style.layout(
        "Log.Vertical.TScrollbar",
        style.layout("Dark.Vertical.TScrollbar"),
    )
    style.configure(
        "Log.Vertical.TScrollbar",
        troughcolor=COLORS["log_bg"],
        background="#202531",
        bordercolor=COLORS["log_bg"],
        darkcolor="#202531",
        lightcolor="#202531",
        troughrelief="flat",
        relief="flat",
        borderwidth=0,
        width=sb_w,
    )
    style.map(
        "Log.Vertical.TScrollbar",
        background=[
            ("pressed", COLORS["accent"]),
            ("active", "#343d50"),
        ],
    )


def make_card(
    parent: tk.Misc,
    *,
    padx: int = 12,
    pady: int = 10,
    bg: str = COLORS["card"],
    border: str = COLORS["border"],
) -> tk.Frame:
    """创建带 1px 精致边框的现代碳黑卡片容器。"""
    return tk.Frame(
        parent,
        bg=bg,
        padx=padx,
        pady=pady,
        highlightthickness=1,
        highlightbackground=border,
        highlightcolor=border,
    )


def style_entry(entry: tk.Widget, *, focus_color: str = COLORS["accent"]) -> tk.Widget:
    """为 Entry / Spinbox 统一添加深黑底、细腻边框与薄荷青聚焦高亮。"""
    try:
        entry.configure(
            bg=COLORS["input_bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["accent"],
            selectbackground=COLORS["accent_soft"],
            selectforeground=COLORS["accent_text"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=COLORS["input_border"],
            highlightcolor=focus_color,
        )
    except tk.TclError:
        pass
    return entry


def _rounded_rect_points(x1: float, y1: float, x2: float, y2: float, r: float) -> list[float]:
    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    return [
        x1 + r, y1,
        x1 + r, y1,
        x2 - r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1 + r,
        x1, y1,
    ]


class ModernButton(tk.Canvas):
    """圆角拟态现代按钮（纯 Canvas 绘制，自动适配 DPI、支持悬停/按压/禁用与语义预设）。"""

    def __init__(
        self,
        parent: tk.Misc,
        text: str = "",
        command: Callable[[], None] | None = None,
        *,
        variant: str = "secondary",
        bg: str | None = None,
        hover_bg: str | None = None,
        active_bg: str | None = None,
        fg: str | None = None,
        border: str | None = None,
        font: tuple = (FONT_UI, 9, "bold"),
        padx: int = 12,
        pady: int = 5,
        radius: int = 7,
        min_width: int = 0,
        expand_width: bool = False,
        state: str = "normal",
    ) -> None:
        self._scale = _dpi_scale(parent)
        self._text = text
        self._command = command
        self._font = font
        self._padx = padx
        self._pady = pady
        self._radius = radius
        self._min_width = min_width
        self._expand_width = expand_width
        self._state = state
        self._hovered = False
        self._pressed = False
        self._parent_bg = _widget_bg(parent, COLORS["card"])

        self._resolve_palette(variant, bg=bg, hover_bg=hover_bg, active_bg=active_bg, fg=fg, border=border)
        w, h = self._measure_size()
        super().__init__(
            parent,
            width=w,
            height=h,
            bg=self._parent_bg,
            highlightthickness=0,
            borderwidth=0,
            cursor="hand2" if state == "normal" else "arrow",
        )

        self._draw()
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)

    def _resolve_palette(
        self,
        variant: str,
        *,
        bg: str | None = None,
        hover_bg: str | None = None,
        active_bg: str | None = None,
        fg: str | None = None,
        border: str | None = None,
    ) -> None:
        if bg is not None and variant == "secondary" and bg.startswith("#"):
            # 允许直接传入十六进制色（兼容旧调用），自动推导悬停与按压色
            base = bg
            self._bg = base
            self._hover_bg = hover_bg or _adjust_hex(base, 18)
            self._active_bg = active_bg or _adjust_hex(base, -18)
            r, g, b = _hex_to_rgb(base)
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            self._fg = fg or ("#041a13" if lum > 160 else "#ffffff")
            self._border = border or _adjust_hex(base, 26)
            return

        preset = BUTTON_PRESETS.get(variant, BUTTON_PRESETS["secondary"])
        self._bg = bg or preset[0]
        self._hover_bg = hover_bg or (preset[1] if bg is None else _adjust_hex(self._bg, 18))
        self._active_bg = active_bg or (preset[2] if bg is None else _adjust_hex(self._bg, -18))
        self._fg = fg or preset[3]
        self._border = border or (preset[4] if bg is None else _adjust_hex(self._bg, 26))

    def _measure_size(self) -> tuple[int, int]:
        try:
            f = tkfont.Font(font=self._font)
            tw = f.measure(self._text)
            th = f.metrics("linespace")
        except Exception:  # noqa: BLE001
            tw = len(self._text) * 10
            th = 16
        w = max(self._min_width, int(tw + self._padx * 2 + 2))
        h = max(int(round(24 * self._scale)), int(th + self._pady * 2 + 2))
        return w, h

    def _draw(self) -> None:
        try:
            cw = int(self.winfo_width())
            ch = int(self.winfo_height())
        except tk.TclError:
            return
        req_w, req_h = self._measure_size()
        if cw <= 1:
            cw = req_w
        if ch <= 1:
            ch = req_h

        if self._state != "normal":
            fill, _, _, text_fg, bdr = BUTTON_PRESETS["disabled"]
        elif self._pressed:
            fill, text_fg, bdr = self._active_bg, self._fg, self._border
        elif self._hovered:
            fill, text_fg, bdr = self._hover_bg, self._fg, self._border
        else:
            fill, text_fg, bdr = self._bg, self._fg, self._border

        self.delete("all")
        # Tk smooth=True 贝塞尔曲线会将拐点内收，按 1.45 倍补偿即可呈现真实的现代圆角弧度
        vis_r = min(self._radius * 1.45, (ch - 2) / 2.0)
        pts = _rounded_rect_points(1, 1, cw - 1, ch - 1, vis_r)
        self.create_polygon(pts, smooth=True, splinesteps=20, fill=fill, outline=bdr, width=1)
        self.create_text(cw / 2.0, ch / 2.0, text=self._text, fill=text_fg, font=self._font, anchor="center")

    def _on_enter(self, _e=None) -> None:
        if self._state != "normal":
            return
        self._hovered = True
        self._draw()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._pressed = False
        self._draw()

    def _on_press(self, _e=None) -> None:
        if self._state != "normal":
            return
        self._pressed = True
        self._draw()

    def _on_release(self, event=None) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._draw()
        if not was_pressed or self._state != "normal":
            return
        if event is not None:
            if not (0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height()):
                return
        if self._command is not None:
            self._command()

    def set_variant(self, variant: str) -> None:
        self._resolve_palette(variant)
        self._draw()

    def cget(self, key: str):  # type: ignore[override]
        if key == "text":
            return self._text
        if key == "state":
            return self._state
        return super().cget(key)

    def configure(self, cnf=None, **kw):  # type: ignore[override]
        if cnf:
            kw.update(cnf)
        need_resize = False
        need_redraw = False
        if "text" in kw:
            self._text = str(kw.pop("text"))
            need_resize = True
            need_redraw = True
        if "command" in kw:
            self._command = kw.pop("command")
        if "state" in kw:
            self._state = str(kw.pop("state"))
            kw["cursor"] = "hand2" if self._state == "normal" else "arrow"
            need_redraw = True
        if "variant" in kw:
            v = str(kw.pop("variant"))
            self._resolve_palette(
                v,
                bg=kw.pop("bg", None),
                hover_bg=kw.pop("hover_bg", None),
                active_bg=kw.pop("active_bg", None),
                fg=kw.pop("fg", None),
                border=kw.pop("border", None),
            )
            need_redraw = True
        elif any(k in kw for k in ("bg", "fg", "border", "hover_bg", "active_bg")):
            bg = kw.pop("bg", None)
            fg = kw.pop("fg", None)
            bdr = kw.pop("border", None)
            hbg = kw.pop("hover_bg", None)
            abg = kw.pop("active_bg", None)
            if bg is not None:
                self._bg = bg
                self._hover_bg = hbg or _adjust_hex(bg, 18)
                self._active_bg = abg or _adjust_hex(bg, -18)
                self._border = bdr or _adjust_hex(bg, 26)
                if fg is None:
                    r, g, b = _hex_to_rgb(bg)
                    lum = 0.299 * r + 0.587 * g + 0.114 * b
                    self._fg = "#041a13" if lum > 160 else "#ffffff"
            if fg is not None:
                self._fg = fg
            if bdr is not None:
                self._border = bdr
            if hbg is not None:
                self._hover_bg = hbg
            if abg is not None:
                self._active_bg = abg
            need_redraw = True
        if "parent_bg" in kw:
            self._parent_bg = str(kw.pop("parent_bg"))
            kw["bg"] = self._parent_bg
            need_redraw = True
        if need_resize and not self._expand_width:
            w, h = self._measure_size()
            kw.setdefault("width", w)
            kw.setdefault("height", h)
        res = super().configure(**kw) if kw else None
        if need_redraw:
            self._draw()
        return res

    config = configure  # type: ignore[assignment]


class ToggleButton(tk.Canvas):
    """现代药丸滑动拨动开关（保持原 ToggleButton 接口完全兼容）。"""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        value: bool = False,
        on_toggle: Callable[[bool], None] | None = None,
        width: int = 5,
        font: tuple = (FONT_UI, 9, "bold"),
    ) -> None:
        self._scale = _dpi_scale(parent)
        self._value = bool(value)
        self._on_toggle = on_toggle
        self._hovered = False
        self._font = font  # 保留参数签名兼容

        compact = width <= 4
        self._tw = max(32, int(round((36 if compact else 42) * self._scale)))
        self._th = max(18, int(round((20 if compact else 22) * self._scale)))
        parent_bg = _widget_bg(parent, COLORS["card"])

        super().__init__(
            parent,
            width=self._tw,
            height=self._th,
            bg=parent_bg,
            highlightthickness=0,
            borderwidth=0,
            cursor="hand2",
        )
        self._draw()
        self.bind("<Button-1>", self._clicked)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    @property
    def value(self) -> bool:
        return self._value

    def set_value(self, val: bool) -> None:
        val = bool(val)
        if val != self._value:
            self._value = val
            self._draw()

    def _on_enter(self, _e=None) -> None:
        self._hovered = True
        self._draw()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._draw()

    def _draw(self) -> None:
        w, h = self._tw, self._th
        self.delete("all")

        if self._value:
            track_fill = "#50d2ab" if self._hovered else "#3bc09a"
            track_outline = "#6ee0bf" if self._hovered else "#4ec7a5"
            knob_fill = "#ffffff"
        else:
            track_fill = "#282e3c" if self._hovered else "#1d212c"
            track_outline = "#424c61" if self._hovered else "#313847"
            knob_fill = "#cfd6e3" if self._hovered else "#8c96aa"

        # 药丸轨道（左右半圆 + 中间矩形，边缘比纯 polygon 更圆润）
        pad = 1
        d = h - pad * 2
        self.create_oval(pad, pad, pad + d, h - pad, fill=track_fill, outline=track_outline, width=1)
        self.create_oval(w - pad - d, pad, w - pad, h - pad, fill=track_fill, outline=track_outline, width=1)
        self.create_rectangle(pad + d / 2, pad, w - pad - d / 2, h - pad, fill=track_fill, outline="")
        self.create_line(pad + d / 2, pad, w - pad - d / 2, pad, fill=track_outline, width=1)
        self.create_line(pad + d / 2, h - pad, w - pad - d / 2, h - pad, fill=track_outline, width=1)

        # 圆形滑块
        margin = max(2, int(round(3 * self._scale)))
        knob_d = h - margin * 2
        kx = (w - margin - knob_d) if self._value else margin
        self.create_oval(kx, margin, kx + knob_d, margin + knob_d, fill=knob_fill, outline="")

    def _clicked(self, _event=None) -> None:
        self._value = not self._value
        self._draw()
        if self._on_toggle is not None:
            self._on_toggle(self._value)


class HoverBubble:
    """轻量悬浮气泡提示（曜石黑卡片质感，零闪烁、容器内移动稳定、防顶部遮挡）。"""

    _HIDE_DELAY_MS = 45

    def __init__(self, master: tk.Misc) -> None:
        self._master = master
        self._win: tk.Toplevel | None = None
        self._lbl: tk.Label | None = None
        self._active_widget: tk.Misc | None = None
        self._active_text: str = ""
        self._visible: bool = False
        self._hide_after_id: str | None = None
        self._last_pos: tuple[int, int] | None = None

    @property
    def active_widget(self) -> tk.Misc | None:
        return self._active_widget

    @property
    def visible(self) -> bool:
        return self._visible

    def _cancel_pending_hide(self) -> None:
        if self._hide_after_id is not None:
            try:
                self._master.after_cancel(self._hide_after_id)
            except tk.TclError:
                pass
            self._hide_after_id = None

    def _hide_now(self) -> None:
        self._cancel_pending_hide()
        self._active_widget = None
        self._active_text = ""
        self._visible = False
        self._last_pos = None
        if self._win is not None:
            try:
                self._win.withdraw()
            except tk.TclError:
                pass

    def _is_pointer_inside(self, widget: tk.Misc) -> bool:
        try:
            if not widget.winfo_exists() or not widget.winfo_ismapped():
                return False
            px, py = widget.winfo_pointerxy()
            rx = widget.winfo_rootx()
            ry = widget.winfo_rooty()
            rw = widget.winfo_width()
            rh = widget.winfo_height()
            if not (rx <= px < rx + rw and ry <= py < ry + rh):
                return False
            hit = self._master.winfo_containing(px, py)
        except tk.TclError:
            return False
        cur = hit
        while cur is not None:
            if cur == widget:
                return True
            cur = getattr(cur, "master", None)
        return False

    def _deferred_hide_check(self) -> None:
        self._hide_after_id = None
        target = self._active_widget
        if target is None:
            return
        if self._is_pointer_inside(target):
            return
        self._hide_now()

    def show(self, widget: tk.Misc, text: str, *, x_root: int | None = None, y_root: int | None = None) -> None:
        self._cancel_pending_hide()
        if not text:
            self._hide_now()
            return
        if (
            self._visible
            and self._active_widget == widget
            and self._active_text == text
            and self._win is not None
            and self._win.winfo_exists()
        ):
            return

        self._active_widget = widget
        if self._win is None or not self._win.winfo_exists():
            win = tk.Toplevel(self._master)
            win.withdraw()
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=COLORS["border_strong"])
            inner = tk.Frame(win, bg="#141821", padx=10, pady=6)
            inner.pack(padx=1, pady=1)
            lbl = tk.Label(
                inner, text="", bg="#141821", fg=COLORS["fg"],
                font=(FONT_UI, 9), justify="left",
            )
            lbl.pack()
            self._win = win
            self._lbl = lbl
            self._visible = False
            self._last_pos = None

        assert self._lbl is not None and self._win is not None
        if text != self._active_text:
            self._lbl.configure(text=text)
            self._active_text = text
            self._win.update_idletasks()
        elif not self._visible:
            self._win.update_idletasks()

        try:
            w_rootx = widget.winfo_rootx()
            w_rooty = widget.winfo_rooty()
            w_w = widget.winfo_width()
            w_h = widget.winfo_height()
        except tk.TclError:
            return
        if x_root is None or y_root is None:
            x_root = w_rootx + w_w // 2
            y_root = w_rooty
        bw = self._win.winfo_reqwidth()
        bh = self._win.winfo_reqheight()
        sw = self._master.winfo_screenwidth()
        sh = self._master.winfo_screenheight()
        px = max(6, min(sw - bw - 6, x_root - bw // 2))
        py = y_root - bh - 10
        if py < 6:
            py = min(sh - bh - 6, w_rooty + w_h + 8)
        pos = (px, py)
        if pos != self._last_pos or not self._visible:
            self._win.geometry(f"+{px}+{py}")
            self._last_pos = pos
        if not self._visible:
            self._win.deiconify()
            self._visible = True

    def hide(self, widget: tk.Misc | None = None, *, immediate: bool = False) -> None:
        if widget is None or immediate:
            self._hide_now()
            return
        if self._active_widget is not None and widget != self._active_widget:
            return
        if self._hide_after_id is not None:
            return
        try:
            self._hide_after_id = self._master.after(self._HIDE_DELAY_MS, self._deferred_hide_check)
        except tk.TclError:
            self._hide_now()

    def destroy(self) -> None:
        self._cancel_pending_hide()
        self._active_widget = None
        self._active_text = ""
        self._visible = False
        self._last_pos = None
        if self._win is not None:
            try:
                self._win.destroy()
            except tk.TclError:
                pass
            self._win = None
            self._lbl = None


_WHEEL_INSTALLED_ROOTS: set[int] = set()


def _install_global_wheel(root: tk.Misc) -> None:
    top = root.winfo_toplevel()
    rid = id(top)
    if rid in _WHEEL_INSTALLED_ROOTS:
        return
    _WHEEL_INSTALLED_ROOTS.add(rid)

    def _dispatch_wheel(event) -> None:
        try:
            w = top.winfo_containing(event.x_root, event.y_root)
        except tk.TclError:
            return
        cur = w
        while cur is not None:
            # 若光标在独立可滚动文本框内，交由 Text 原生滚动，不劫持
            if isinstance(cur, tk.Text):
                return
            if isinstance(cur, ScrollableFrame):
                try:
                    if cur.winfo_ismapped():
                        step = int(-1 * (event.delta / 120))
                        if step == 0:
                            step = -1 if event.delta > 0 else 1
                        cur.canvas.yview_scroll(step, "units")
                except tk.TclError:
                    pass
                return
            cur = getattr(cur, "master", None)

    top.bind_all("<MouseWheel>", _dispatch_wheel, add="+")


class ScrollableFrame(tk.Frame):
    """带深色极简垂直滚动条与全自动鼠标滚轮支持（无需先点击聚焦）的纯黑滚动容器。"""

    def __init__(self, parent: tk.Misc, bg: str = COLORS["bg"]) -> None:
        super().__init__(parent, bg=bg)
        configure_ttk_theme(self, _dpi_scale(self))
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, borderwidth=0)
        self.scrollbar = ttk.Scrollbar(
            self,
            orient="vertical",
            command=self.canvas.yview,
            style="Dark.Vertical.TScrollbar",
        )
        self.inner = tk.Frame(self.canvas, bg=bg)

        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y", padx=(2, 0))

        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        _install_global_wheel(self)

    def _on_inner_configure(self, _e=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._win_id, width=event.width)


class VectorIcon(tk.Canvas):
    """零依赖 1.5px 线型矢量图标组件（基于 24x24 标准化坐标映射）。"""

    def __init__(
        self,
        parent: tk.Misc,
        name: str,
        *,
        size: int = 16,
        fg: str = COLORS["muted"],
        bg: str | None = None,
        stroke: float = 1.5,
        cursor: str = "",
    ) -> None:
        self._icon_name = name
        self._size = max(10, int(size))
        self._fg = fg
        self._bg = bg if bg is not None else _widget_bg(parent, COLORS["nav_bg"])
        self._stroke = max(1.0, float(stroke))
        self._used_fallback = False
        kw: dict[str, object] = {
            "width": self._size,
            "height": self._size,
            "bg": self._bg,
            "highlightthickness": 0,
            "borderwidth": 0,
        }
        if cursor:
            kw["cursor"] = cursor
        super().__init__(parent, **kw)  # type: ignore[arg-type]
        self._draw()

    @property
    def icon_name(self) -> str:
        return self._icon_name

    def set_color(self, fg: str) -> None:
        if fg != self._fg:
            self._fg = fg
            self._draw()

    def set_bg(self, bg: str) -> None:
        if bg != self._bg:
            self._bg = bg
            self.configure(bg=bg)
            self._draw()

    def _p(self, x: float, y: float) -> tuple[float, float]:
        pad = 1.0
        span = max(4.0, self._size - pad * 2)
        return pad + (x / 24.0) * span, pad + (y / 24.0) * span

    def _line(self, *pts: tuple[float, float], close: bool = False) -> None:
        flat: list[float] = []
        for x, y in pts:
            px, py = self._p(x, y)
            flat.extend((px, py))
        if close and pts:
            px, py = self._p(pts[0][0], pts[0][1])
            flat.extend((px, py))
        self.create_line(
            *flat,
            fill=self._fg,
            width=self._stroke,
            capstyle="round",
            joinstyle="round",
        )

    def _oval(self, x1: float, y1: float, x2: float, y2: float, *, fill: str = "") -> None:
        px1, py1 = self._p(x1, y1)
        px2, py2 = self._p(x2, y2)
        self.create_oval(px1, py1, px2, py2, outline=self._fg, fill=fill, width=self._stroke)

    def _draw(self) -> None:
        self.delete("all")
        self._used_fallback = False
        n = self._icon_name
        if n == "zap":
            self._line((13, 2), (3, 14), (12, 14), (11, 22), (21, 10), (12, 10), close=True)
        elif n == "repeat":
            self._line((4, 8), (20, 8))
            self._line((17, 5), (20, 8), (17, 11))
            self._line((20, 16), (4, 16))
            self._line((7, 13), (4, 16), (7, 19))
        elif n == "swords":
            self._line((4, 20), (19, 5))
            self._line((16, 4), (20, 4), (20, 8))
            self._line((6, 14), (10, 18))
            self._line((20, 20), (5, 5))
            self._line((4, 8), (4, 4), (8, 4))
            self._line((14, 18), (18, 14))
        elif n == "sparkles":
            self._line((12, 2), (14, 9), (21, 11), (14, 13), (12, 20), (10, 13), (3, 11), (10, 9), close=True)
            self._line((19, 16), (19, 21))
            self._line((16.5, 18.5), (21.5, 18.5))
        elif n == "inbox":
            self._line((3, 13), (9, 13), (10.5, 16), (13.5, 16), (15, 13), (21, 13))
            self._line((5.5, 5), (18.5, 5), (21, 13), (21, 19), (3, 19), (3, 13), close=True)
        elif n == "chart":
            self._line((6, 20), (6, 13))
            self._line((12, 20), (12, 5))
            self._line((18, 20), (18, 9))
            self._line((3, 20), (21, 20))
        elif n == "sliders":
            self._line((4, 6), (20, 6))
            self._line((4, 12), (20, 12))
            self._line((4, 18), (20, 18))
            self._oval(7, 4, 11, 8, fill=self._bg)
            self._oval(13, 10, 17, 14, fill=self._bg)
            self._oval(8, 16, 12, 20, fill=self._bg)
        elif n == "terminal":
            self._line((4, 6), (10, 12), (4, 18))
            self._line((12, 18), (20, 18))
        elif n == "mail":
            self._line((3, 5), (21, 5), (21, 19), (3, 19), close=True)
            self._line((3, 6), (12, 13), (21, 6))
        elif n == "alert":
            self._line((12, 3), (22, 20), (2, 20), close=True)
            self._line((12, 9), (12, 14))
            self._oval(11.3, 16.3, 12.7, 17.7, fill=self._fg)
        elif n == "search":
            self._oval(4, 4, 16, 16)
            self._line((15, 15), (20, 20))
        elif n == "collapse":
            self._line((5, 12), (19, 12))
        elif n == "expand":
            self._line((5, 12), (19, 12))
            self._line((12, 5), (12, 19))
        elif n == "close":
            self._line((6, 6), (18, 18))
            self._line((18, 6), (6, 18))
        elif n == "book":
            self._line((4, 4.5), (10, 4.5), (12, 6.5), (12, 19.5), (10, 18), (4, 18), close=True)
            self._line((20, 4.5), (14, 4.5), (12, 6.5), (12, 19.5), (14, 18), (20, 18), close=True)
        elif n == "gem":
            self._line((6, 4), (18, 4), (22, 10), (12, 21), (2, 10), close=True)
            self._line((2, 10), (22, 10))
            self._line((6, 4), (9, 10), (12, 21))
            self._line((18, 4), (15, 10), (12, 21))
        elif n == "flag":
            self._line((6, 3), (6, 21))
            self._line((6, 4), (19, 4), (16, 9), (19, 14), (6, 14), close=True)
        elif n == "disc":
            self._oval(3, 3, 21, 21)
            self._oval(9.2, 9.2, 14.8, 14.8, fill=self._fg)
        else:
            self._used_fallback = True
            self._oval(4, 4, 20, 20)
            self._line((12, 10), (12, 16))
            self._oval(11.3, 7.3, 12.7, 8.7, fill=self._fg)
