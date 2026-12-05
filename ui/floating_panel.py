"""左侧高频迷你置顶悬浮条（零 DOM 注入，曜石纯黑 + 现代圆角胶囊质感）。"""

from __future__ import annotations

import tkinter as tk
from typing import Callable

from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.version import APP_NAME
from ui.theme import COLORS, FONT_MONO, FONT_UI, ModernButton, parse_quest_id

__all__ = ["FloatingPanel"]


class FloatingPanel(tk.Toplevel):
    def __init__(
        self,
        master: tk.Misc,
        engine: UnifiedEngine,
        config: ConfigStore,
        *,
        on_open_hub: Callable[[], None],
        on_toggle_superkey: Callable[[str], None],
        on_stop_superkey: Callable[[], None],
        scale: float = 1.0,
    ) -> None:
        super().__init__(master)
        self.engine = engine
        self.config = config
        self._on_open_hub = on_open_hub
        self._on_toggle_superkey = on_toggle_superkey
        self._on_stop_superkey = on_stop_superkey
        self._scale = max(1.0, scale)

        self._drag_ox = 0
        self._drag_oy = 0
        self._dragging = False
        self._last_render_key: tuple | None = None

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg=COLORS["border_strong"])

        x = int(self.config.get("floating_x", 30))
        y = int(self.config.get("floating_y", 150))
        self.geometry(f"+{x}+{y}")

        self._build_ui()
        if not bool(self.config.get("floating_visible", True)):
            self.withdraw()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _build_ui(self) -> None:
        bg = COLORS["float_bg"]
        outer = tk.Frame(self, bg=bg, padx=self._s(5), pady=self._s(5))
        outer.pack(padx=1, pady=1, fill="both", expand=True)

        # ---- 顶部纯标题拖拽栏 ----
        self.header_frame = tk.Frame(outer, bg=bg, cursor="fleur")
        self.header_frame.pack(fill="x", pady=(0, self._s(3)))

        self.title_lbl = tk.Label(
            self.header_frame, text=APP_NAME, bg=bg, fg=COLORS["fg"],
            font=(FONT_UI, 8, "bold"), cursor="fleur", anchor="center", padx=0, pady=0, bd=0,
        )
        self.title_lbl.pack(fill="x")

        for w in (self.header_frame, self.title_lbl):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)

        self.body_frame = tk.Frame(outer, bg=bg)
        self.body_frame.pack(fill="x")

        tk.Frame(self.body_frame, bg=COLORS["border"], height=1).pack(fill="x", pady=(self._s(1), self._s(4)))

        min_w = self._s(90)

        # ---- 超级按键快捷块 ----
        tk.Label(self.body_frame, text="超级按键", bg=bg, fg=COLORS["muted"], font=(FONT_UI, 7)).pack()
        self.sk_btn = ModernButton(
            self.body_frame,
            text="OFF",
            command=self._click_sk_left,
            bg=COLORS["pill_off_bg"],
            hover_bg=COLORS["pill_off_hover"],
            active_bg=COLORS["pill_off_active"],
            fg=COLORS["pill_off_fg"],
            border=COLORS["pill_off_border"],
            font=(FONT_UI, 9, "bold"),
            padx=self._s(4),
            pady=self._s(2),
            radius=self._s(6),
            min_width=min_w,
            expand_width=True,
        )
        self.sk_btn.pack(fill="x", pady=(self._s(1), self._s(1)))
        self.sk_btn.bind("<Button-3>", self._click_sk_right)
        tk.Label(
            self.body_frame, text="左:Auto 右:Full", bg=bg, fg=COLORS["muted_dim"], font=(FONT_UI, 7),
        ).pack(pady=(0, self._s(4)))

        # ---- 自动刷新（周回） ----
        tk.Label(self.body_frame, text="自动刷新", bg=bg, fg=COLORS["muted"], font=(FONT_UI, 7)).pack()
        self.loop_btn = ModernButton(
            self.body_frame,
            text="OFF",
            command=self._toggle_loop,
            bg=COLORS["pill_off_bg"],
            hover_bg=COLORS["pill_off_hover"],
            active_bg=COLORS["pill_off_active"],
            fg=COLORS["pill_off_fg"],
            border=COLORS["pill_off_border"],
            font=(FONT_UI, 9, "bold"),
            padx=self._s(4),
            pady=self._s(2),
            radius=self._s(6),
            min_width=min_w,
            expand_width=True,
        )
        self.loop_btn.pack(fill="x", pady=(self._s(1), self._s(4)))

        # ---- 目标 ID（点击跳转） ----
        target_box = tk.Frame(
            self.body_frame, bg=COLORS["float_box"], padx=self._s(4), pady=self._s(3), cursor="hand2",
            highlightthickness=1, highlightbackground=COLORS["border_strong"],
        )
        target_box.pack(fill="x", pady=(0, self._s(4)))
        t_lbl = tk.Label(target_box, text="目标 ID", bg=COLORS["float_box"], fg=COLORS["muted"], font=(FONT_UI, 7), cursor="hand2")
        t_lbl.pack()
        self.target_id_lbl = tk.Label(
            target_box, text="未设定", bg=COLORS["float_box"], fg=COLORS["yellow"],
            font=(FONT_MONO, 8, "bold"), wraplength=self._s(78), cursor="hand2",
        )
        self.target_id_lbl.pack()
        for w in (target_box, t_lbl, self.target_id_lbl):
            w.bind("<Button-1>", lambda _e: self.engine.jump_to_locked_url())
            w.bind("<Enter>", lambda _e: target_box.configure(highlightbackground=COLORS["accent"]))
            w.bind("<Leave>", lambda _e: target_box.configure(highlightbackground=COLORS["border_strong"]))

        # ---- 锁定副本按钮（单击锁定，双击清除） ----
        self.lock_btn = ModernButton(
            self.body_frame,
            text="请进选人页",
            command=self._click_lock,
            variant="disabled",
            font=(FONT_UI, 8, "bold"),
            padx=self._s(3),
            pady=self._s(3),
            radius=self._s(6),
            min_width=min_w,
            expand_width=True,
            state="disabled",
        )
        self.lock_btn.pack(fill="x", pady=(0, self._s(4)))
        self.lock_btn.bind("<Double-Button-1>", self._dblclick_lock)

        # ---- 河道加入区（受 autojoin_visible 控制显隐） ----
        self.aj_frame = tk.Frame(self.body_frame, bg=bg)
        self.aj_frame.pack(fill="x")
        tk.Frame(self.aj_frame, bg=COLORS["border"], height=1).pack(fill="x", pady=(self._s(1), self._s(4)))
        tk.Label(self.aj_frame, text="河道加入", bg=bg, fg=COLORS["muted"], font=(FONT_UI, 7)).pack()
        self.aj_btn = ModernButton(
            self.aj_frame,
            text="OFF",
            command=self._toggle_aj,
            bg=COLORS["pill_off_bg"],
            hover_bg=COLORS["pill_off_hover"],
            active_bg=COLORS["pill_off_active"],
            fg=COLORS["pill_off_fg"],
            border=COLORS["pill_off_border"],
            font=(FONT_UI, 9, "bold"),
            padx=self._s(4),
            pady=self._s(2),
            radius=self._s(6),
            min_width=min_w,
            expand_width=True,
        )
        self.aj_btn.pack(fill="x", pady=(self._s(1), self._s(4)))

        # ---- 打开主设置中心 ----
        self.hub_btn = ModernButton(
            self.body_frame,
            text="设置中心",
            command=self._on_open_hub,
            variant="secondary",
            font=(FONT_UI, 8, "bold"),
            padx=self._s(4),
            pady=self._s(3),
            radius=self._s(6),
            min_width=min_w,
            expand_width=True,
        )
        self.hub_btn.pack(fill="x", pady=(self._s(1), 0))

    # ---------------- drag ----------------

    def _drag_start(self, event) -> None:
        self._dragging = True
        self._drag_ox = event.x_root - self.winfo_x()
        self._drag_oy = event.y_root - self.winfo_y()

    def _drag_move(self, event) -> None:
        nx = event.x_root - self._drag_ox
        ny = event.y_root - self._drag_oy
        self.geometry(f"+{nx}+{ny}")

    def _drag_end(self, _event) -> None:
        self._dragging = False
        self.config.set("floating_x", self.winfo_x())
        self.config.set("floating_y", self.winfo_y())

    # ---------------- visibility ----------------

    def show_panel(self) -> None:
        self.deiconify()
        self.attributes("-topmost", True)
        self.config.set("floating_visible", True)

    def hide_panel(self) -> None:
        self.withdraw()
        self.config.set("floating_visible", False)

    # ---------------- actions ----------------

    def _click_sk_left(self, _e=None) -> None:
        if self.engine.superkey.enabled:
            self._on_stop_superkey()
        else:
            self._on_toggle_superkey("attack")

    def _click_sk_right(self, _e=None) -> None:
        if self.engine.superkey.enabled and self.engine.superkey.mode == "full":
            self._on_stop_superkey()
        else:
            self._on_toggle_superkey("full")

    def _toggle_loop(self, _e=None) -> None:
        cur = bool(self.config.get("loop_enabled", False))
        self.config.set("loop_enabled", not cur)
        self.refresh()

    def _toggle_aj(self, _e=None) -> None:
        cur = bool(self.config.get("autojoin_enabled", False))
        self.config.set("autojoin_enabled", not cur)
        self.refresh()

    def _click_lock(self, _e=None) -> None:
        if "supporter" not in (self.engine.last_hash or ""):
            return
        self.engine.lock_current_url()
        self.refresh()

    def _dblclick_lock(self, _e=None) -> None:
        if self.lock_btn.cget("text") == "已锁定":
            self.engine.clear_locked_url()
            self.refresh()

    # ---------------- periodic refresh ----------------

    @staticmethod
    def _apply_pill_state(btn: ModernButton, style_or_active: str | bool, text: str) -> None:
        mode = style_or_active if isinstance(style_or_active, str) else ("teal" if style_or_active else "off")
        if mode == "teal":
            btn.configure(
                text=text,
                bg="#0f2920",
                hover_bg="#163b2f",
                active_bg="#0b1f18",
                fg=COLORS["accent_text"],
                border=COLORS["accent"],
            )
        elif mode == "cyan":
            btn.configure(
                text=text,
                bg=COLORS["cyan_soft"],
                hover_bg="#14354d",
                active_bg="#0a1c29",
                fg=COLORS["cyan_fg"],
                border=COLORS["cyan"],
            )
        elif mode == "amber":
            btn.configure(
                text=text,
                bg=COLORS["yellow_soft"],
                hover_bg="#3b2d10",
                active_bg="#211808",
                fg=COLORS["yellow_fg"],
                border=COLORS["yellow"],
            )
        else:
            btn.configure(
                text=text,
                bg=COLORS["pill_off_bg"],
                hover_bg=COLORS["pill_off_hover"],
                active_bg=COLORS["pill_off_active"],
                fg=COLORS["pill_off_fg"],
                border=COLORS["pill_off_border"],
            )

    def refresh(self) -> None:
        if self._dragging:
            return
        captcha_on = self.engine.captcha.is_active
        connected = self.engine.session.connected
        sk_on = self.engine.superkey.enabled
        sk_mode = self.engine.superkey.mode
        draining = self.engine.superkey.is_draining
        loop_on = bool(self.config.get("loop_enabled", False))
        target_url = str(self.config.get("loop_target_url", "") or "")
        in_supporter = "supporter" in (self.engine.last_hash or "")
        is_same = bool(in_supporter and target_url and self.engine.last_url == target_url)
        aj_vis = bool(self.config.get("autojoin_visible", True))
        aj_on = bool(self.config.get("autojoin_enabled", False))

        render_key = (
            sk_on, sk_mode, draining,
            loop_on, target_url, in_supporter, is_same, aj_vis, aj_on,
        )
        if render_key == self._last_render_key:
            return
        self._last_render_key = render_key

        if sk_on and draining:
            sk_lbl, sk_style = "收尾中", "amber"
        elif sk_on and sk_mode == "full":
            sk_lbl, sk_style = "FullAuto", "cyan"
        elif sk_on:
            sk_lbl, sk_style = "仅Auto", "teal"
        else:
            sk_lbl, sk_style = "OFF", "off"

        self._apply_pill_state(self.sk_btn, sk_style, sk_lbl)
        self._apply_pill_state(self.loop_btn, loop_on, "ON" if loop_on else "OFF")

        self.target_id_lbl.configure(text=parse_quest_id(target_url))

        if in_supporter:
            self.lock_btn.configure(
                text="已锁定" if is_same else "锁定副本",
                variant="success" if is_same else "primary",
                state="normal",
            )
        else:
            self.lock_btn.configure(text="请进选人页", variant="disabled", state="disabled")

        if aj_vis and not self.aj_frame.winfo_ismapped():
            self.aj_frame.pack(fill="x", before=self.hub_btn)
        elif not aj_vis and self.aj_frame.winfo_ismapped():
            self.aj_frame.pack_forget()

        self._apply_pill_state(self.aj_btn, aj_on, "ON" if aj_on else "OFF")
