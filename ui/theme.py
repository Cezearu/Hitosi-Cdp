"""深色主题常量与通用 Tkinter 控件（高 DPI 锐利字体 + 复刻原 HitosiScript 配色）。"""

from __future__ import annotations

import re
import tkinter as tk
from typing import Callable

__all__ = [
    "COLORS",
    "FONT_UI",
    "FONT_MONO",
    "ToggleButton",
    "ScrollableFrame",
    "HoverBubble",
    "parse_quest_id",
]

FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"

COLORS = {
    "bg": "#1a1a2e",
    "nav_bg": "#0f3460",
    "nav_active": "#1e4b85",
    "card": "#16213e",
    "input_bg": "#0f3460",
    "border": "#33334d",
    "fg": "#e0e0e0",
    "muted": "#8e96ab",
    "green": "#4CAF50",
    "red": "#F44336",
    "blue": "#2196F3",
    "blue_hover": "#1976D2",
    "yellow": "#ffeb3b",
    "orange": "#ff9800",
    "float_bg": "#11131b",
    "float_box": "#222533",
    "log_bg": "#0e1017",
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


class ToggleButton(tk.Label):
    """仿 HitosiScript 原版红/绿 ON/OFF 切换按钮。"""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        value: bool = False,
        on_toggle: Callable[[bool], None] | None = None,
        width: int = 5,
        font: tuple = (FONT_UI, 9, "bold"),
    ) -> None:
        super().__init__(
            parent,
            width=width,
            font=font,
            fg="#ffffff",
            cursor="hand2",
            padx=6,
            pady=2,
            relief="flat",
        )
        self._value = bool(value)
        self._on_toggle = on_toggle
        self._apply()
        self.bind("<Button-1>", self._clicked)

    @property
    def value(self) -> bool:
        return self._value

    def set_value(self, val: bool) -> None:
        val = bool(val)
        if val != self._value:
            self._value = val
            self._apply()

    def _apply(self) -> None:
        self.configure(
            text="ON" if self._value else "OFF",
            bg=COLORS["green"] if self._value else COLORS["red"],
        )

    def _clicked(self, _event=None) -> None:
        self._value = not self._value
        self._apply()
        if self._on_toggle is not None:
            self._on_toggle(self._value)


class HoverBubble:
    """轻量悬浮气泡提示（类似对话气泡，悬停显示 Boss 名称/等级或掉落物名称，零闪烁）。"""

    def __init__(self, master: tk.Misc) -> None:
        self._master = master
        self._win: tk.Toplevel | None = None
        self._lbl: tk.Label | None = None
        self._active_widget: tk.Misc | None = None

    def show(self, widget: tk.Misc, text: str, *, x_root: int | None = None, y_root: int | None = None) -> None:
        if not text:
            self.hide()
            return
        self._active_widget = widget
        if self._win is None or not self._win.winfo_exists():
            win = tk.Toplevel(self._master)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg="#4a6fa5")
            inner = tk.Frame(win, bg="#131c31", padx=9, pady=5)
            inner.pack(padx=1, pady=1)
            lbl = tk.Label(
                inner, text="", bg="#131c31", fg="#f3f6ff",
                font=(FONT_UI, 9), justify="left",
            )
            lbl.pack()
            self._win = win
            self._lbl = lbl
        assert self._lbl is not None and self._win is not None
        self._lbl.configure(text=text)
        self._win.update_idletasks()
        if x_root is None or y_root is None:
            try:
                x_root = widget.winfo_rootx() + widget.winfo_width() // 2
                y_root = widget.winfo_rooty()
            except tk.TclError:
                return
        bw = self._win.winfo_reqwidth()
        bh = self._win.winfo_reqheight()
        sw = self._master.winfo_screenwidth()
        px = max(6, min(sw - bw - 6, x_root - bw // 2))
        py = max(6, y_root - bh - 10)
        self._win.geometry(f"+{px}+{py}")
        self._win.deiconify()

    def hide(self, widget: tk.Misc | None = None) -> None:
        if widget is not None and self._active_widget is not None and widget != self._active_widget:
            return
        self._active_widget = None
        if self._win is not None:
            try:
                self._win.withdraw()
            except tk.TclError:
                pass

    def destroy(self) -> None:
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
    """带垂直滚动条与全自动鼠标滚轮支持（无需先点击聚焦）的深色滚动容器。"""

    def __init__(self, parent: tk.Misc, bg: str = COLORS["bg"]) -> None:
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, borderwidth=0)
        self.scrollbar = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = tk.Frame(self.canvas, bg=bg)

        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")

        self.inner.bind("<Configure>", self._on_inner_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        _install_global_wheel(self)

    def _on_inner_configure(self, _e=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._win_id, width=event.width)
