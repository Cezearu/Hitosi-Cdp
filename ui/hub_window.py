"""主控制中心（HubWindow）— 高 DPI 锐利字体、点击空白失焦自动保存、关闭默认最小化到系统托盘。"""

from __future__ import annotations

import base64
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import messagebox, ttk

from core.config import ARTIFACT_STRATEGIES, ConfigStore, LOOP_JUMP_MODES, PARAM_DEFS, PARAM_MAP, ParamDef
from core.engine import UnifiedEngine
from core.hotkeys import HotkeyManager
from core.image_cache import convert_to_png_gdiplus
from core.logger import LogBus, LogEntry
from core.tray import TrayIcon, ensure_default_ico
from core.version import APP_NAME, APP_SUBTITLE, __version__
from ui.autohost_panel import AutoHostPanel
from ui.battle_record_panel import BattleRecordPanel
from ui.farm_panel import FarmPanel
from ui.floating_panel import FloatingPanel
from ui.raid_catalog_panel import RaidCatalogPanel
from ui.raid_picker import open_raid_picker
from ui.special_drops_panel import SpecialDropsPanel
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    HoverBubble,
    ModernButton,
    ScrollableFrame,
    ToggleButton,
    VectorIcon,
    apply_dark_titlebar,
    configure_ttk_theme,
    make_card,
    parse_quest_id,
    place_window_near_parent,
    style_entry,
)

__all__ = ["HubApp"]

_INPUT_WIDGET_TYPES = (tk.Entry, tk.Spinbox, tk.Text, ttk.Entry, ttk.Spinbox, ttk.Combobox)

_TAB_GROUPS: dict[str, str] = {
    "superkey": "战斗控制",
    "artifact": "后台与养成",
    "settings": "系统",
}


class HubApp:
    TABS = [
        ("superkey", "zap", "超级按键"),
        ("loop", "repeat", "周回助手"),
        ("autojoin", "swords", "河道加入"),
        ("autohost", "flag", "自动自发"),
        ("battle_record", "disc", "高难录像"),
        ("artifact", "sparkles", "圣遗物强化"),
        ("autocollect", "inbox", "自动收菜"),
        ("farm", "chart", "肝度统计"),
        ("special_drops", "gem", "特殊掉落"),
        ("raid_catalog", "book", "副本库"),
        ("settings", "sliders", "全局设定"),
        ("logs", "terminal", "运行日志"),
    ]

    def __init__(
        self,
        engine: UnifiedEngine,
        config: ConfigStore,
        logger: LogBus,
        *,
        base_dir: Path | None = None,
        enable_tray: bool = True,
        enable_hotkeys: bool = True,
        start_engine: bool = True,
    ) -> None:
        self.engine = engine
        self.config = config
        self.log = logger
        self._base_dir = base_dir or Path(__file__).resolve().parent.parent

        self.root = tk.Tk()
        self._scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self._running = True
        self.restart_requested = False
        self._last_pump_err_at = 0.0
        self._last_sk_countdown_text = ""
        self.root.report_callback_exception = self._on_tk_exception
        self.root.title(f"{APP_SUBTITLE} v{__version__}")

        # DPI 适配初始窗口尺寸（支持自由缩放至接近 Chrome 宽度，及一键紧凑模式）
        min_w, min_h = self._s(480), self._s(460)
        def_w, def_h = self._s(880), self._s(640)
        self._compact_target_w = self._s(580)
        self._compact_breakpoint_w = self._s(680)
        self._is_compact = False
        self._nav_compact = False
        self._last_layout_w = 0
        self._resize_after_id: str | None = None
        self._nav_bubble = HoverBubble(self.root)
        saved_geo = str(self.config.get("hub_geometry", "") or "")
        geo_ok = False
        if "x" in saved_geo:
            try:
                sz = saved_geo.split("+", 1)[0]
                gw, gh = (int(x) for x in sz.split("x", 1))
                if gw >= min_w and gh >= min_h:
                    self.root.geometry(saved_geo)
                    geo_ok = True
            except ValueError:
                pass
        if not geo_ok:
            if bool(self.config.get("hub_compact_mode", False)):
                self.root.geometry(f"{self._compact_target_w}x{def_h}")
            else:
                self.root.geometry(f"{def_w}x{def_h}")
        self.root.minsize(min_w, min_h)
        self.root.configure(bg=COLORS["bg"])
        configure_ttk_theme(self.root, self._scale)

        # 应用图标（托盘、窗口标题栏、任务栏与侧边栏共用）
        ico_path = ensure_default_ico(self._base_dir / "assets" / "app.ico")
        self._app_icon_photo: tk.PhotoImage | None = None
        self._brand_icon_photo: tk.PhotoImage | None = None
        try:
            self.root.iconbitmap(default=str(ico_path))
        except Exception:  # noqa: BLE001
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:  # noqa: BLE001
                pass
        icon_png = self._base_dir / "assets" / "app_icon.png"
        if icon_png.exists():
            try:
                self._app_icon_photo = tk.PhotoImage(file=str(icon_png))
                self.root.iconphoto(True, self._app_icon_photo)
            except Exception:  # noqa: BLE001
                self._app_icon_photo = None
        brand_png = self._base_dir / "assets" / "app_brand.png"
        if brand_png.exists():
            try:
                self._brand_icon_photo = tk.PhotoImage(file=str(brand_png))
            except Exception:  # noqa: BLE001
                self._brand_icon_photo = None

        apply_dark_titlebar(self.root)

        self._log_q = self.log.subscribe()
        self._ev_q: queue.Queue[str] = queue.Queue()
        self._active_tab = "superkey"
        self._nav_items: dict[str, tuple[tk.Frame, tk.Frame, VectorIcon, tk.Label, tk.Canvas]] = {}
        self._panels: dict[str, tk.Frame] = {}
        self._setting_widgets: dict[str, object] = {}
        self._settings_built = False
        self._settings_search_var = tk.StringVar(value="")
        self._settings_group_filter = "全部"
        self._settings_group_refs: list[tuple[str, tk.Frame, list[tuple[ParamDef, tk.Frame]]]] = []
        self._settings_cat_btns: dict[str, ModernButton] = {}
        self._settings_sf: ScrollableFrame | None = None
        self._settings_empty_lbl: tk.Label | None = None
        self._last_ui_key: tuple | None = None
        self._tray_hint_logged = False
        self._boss_photo_refs: dict[str, tk.PhotoImage] = {}
        self._aj_photo_refs: dict[str, tk.PhotoImage] = {}
        self._aj_row_refs: list[dict[str, object]] = []
        self._aj_pending_quest_id: str = ""
        self._last_raid_db_ver: int = -1
        self._last_boss_list_sig: tuple | None = None
        self._last_aj_list_sig: tuple | None = None

        # SuperKey 定时停止状态
        self._sk_deadline: float | None = None
        self._sk_timer_enabled = tk.BooleanVar(value=bool(self.config.get("sk_timer_enabled", False)))
        init_timer_mins = max(1, min(360, int(self.config.get("sk_timer_minutes", 10))))
        self._sk_timer_minutes = tk.StringVar(value=str(init_timer_mins))

        # 主战页手动重绑与 10s 截图确认弹窗状态
        self._rebinding_main = False
        self._rebind_feedback_text = ""
        self._rebind_feedback_color = COLORS["muted"]
        self._rebind_feedback_until = 0.0
        self._rebind_preview_win: tk.Toplevel | None = None
        self._rebind_preview_photo: tk.PhotoImage | None = None
        self._rebind_preview_after_id: str | None = None

        # 日志筛选与自动滚动
        self._log_filter = tk.StringVar(value="ALL")
        self._log_level_filter = tk.StringVar(value="ALL")
        self._log_search_var = tk.StringVar(value="")
        self._log_autoscroll = tk.BooleanVar(value=True)
        self._all_logs: list[LogEntry] = []

        self._build_layout()
        self._switch_tab("superkey")
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.after_idle(self._apply_responsive_layout)

        # 点击输入框以外任意区域 → 立即移走焦点（光标消失并触发 <FocusOut> 自动保存）
        self.root.bind_all("<Button-1>", self._on_global_click, add="+")

        # 左侧高频置顶迷你悬浮条
        self.floating = FloatingPanel(
            self.root,
            self.engine,
            self.config,
            on_open_hub=self.bring_to_front,
            on_toggle_superkey=self.start_superkey,
            on_stop_superkey=lambda: self.stop_superkey("悬浮条"),
            scale=self._scale,
        )

        # Win32 全局热键 + 系统托盘（共用事件队列）
        self.hotkeys = HotkeyManager(self._ev_q, lambda m: self.log.info("Hotkey", m))
        if enable_hotkeys:
            self.hotkeys.start()

        self.tray: TrayIcon | None = None
        if enable_tray and sys.platform == "win32":
            self.tray = TrayIcon(self._ev_q, ico_path, tooltip=f"{APP_NAME} · {APP_SUBTITLE} v{__version__}")
            self.tray.start()
        self.engine.farm_stats.set_win_notifier(self._send_win_notification)
        self.engine.artifact.set_win_notifier(self._send_win_notification)

        # 启动一体化引擎
        if start_engine:
            self.engine.start()

        # 主窗点 × 默认缩小到系统托盘，不再直接退出程序
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray if self.tray else self.quit)
        self.root.after(100, self._pump)

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    # ==========================================================================
    # 点击空白处失焦 + 全局参数兜底提交
    # ==========================================================================

    def _on_global_click(self, event) -> None:
        w = event.widget
        if isinstance(w, _INPUT_WIDGET_TYPES):
            return
        cur = self.root.focus_get()
        if isinstance(cur, _INPUT_WIDGET_TYPES):
            self.root.focus_set()

    def _sync_setting_widget(self, key: str, value: object) -> None:
        """将功能页改动同步到「全局设定」页对应控件，避免缓存旧值。"""
        if not self._settings_built:
            return
        w = self._setting_widgets.get(key)
        if w is None:
            return
        p = PARAM_MAP.get(key)
        if isinstance(w, ToggleButton):
            w.set_value(bool(value))
        elif isinstance(w, tk.StringVar):
            if p is not None and p.kind == "choice":
                lbl_by_key = {k: lbl for k, lbl in p.choices}
                w.set(lbl_by_key.get(str(value), p.choices[0][1]))
            else:
                w.set(str(value))

    def _sync_panel_var(self, key: str, value: object) -> None:
        """将「全局设定」页改动反向同步到各功能页的快捷控件。"""
        for mapping in (
            getattr(self, "_loop_cycle_vars", {}),
            getattr(self, "_aj_param_vars", {}),
            getattr(self, "_ac_param_vars", {}),
            getattr(self, "_art_param_vars", {}),
        ):
            var = mapping.get(key)
            if isinstance(var, tk.StringVar):
                var.set(str(value))
        if key == "artifact_target_skill" and hasattr(self, "_art_skill_var"):
            self._art_skill_var.set(int(value))
            if hasattr(self, "_art_skill_cards"):
                self._refresh_art_skill_cards()
        elif key == "artifact_target_level" and hasattr(self, "_art_target_lv_var"):
            self._art_target_lv_var.set(f"Lv {int(value)}")
        elif key == "artifact_strategy" and hasattr(self, "_art_strat_var"):
            lbl = self._art_strat_label_by_key.get(str(value), ARTIFACT_STRATEGIES[0][1])
            self._art_strat_var.set(lbl)

    def _refresh_settings_widgets_from_config(self) -> None:
        """切回「全局设定」页时以 config 最新值刷新各控件，防止陈旧显示。"""
        if not self._settings_built:
            return
        for key in list(self._setting_widgets.keys()):
            p = PARAM_MAP.get(key)
            if p is None:
                continue
            self._sync_setting_widget(key, self.config.get(key, p.default))

    def _commit_all_settings(self, tab: str | None = None) -> None:
        """兜底提交当前激活页输入框中的编辑值，防止非当前页的旧缓存反写覆盖 config。"""
        active = tab or self._active_tab
        tab_var_map = {
            "superkey": {},
            "artifact": getattr(self, "_art_param_vars", {}),
            "loop": getattr(self, "_loop_cycle_vars", {}),
            "autojoin": getattr(self, "_aj_param_vars", {}),
            "autocollect": getattr(self, "_ac_param_vars", {}),
        }
        if active in tab_var_map:
            if active == "superkey" and hasattr(self, "_sk_timer_minutes"):
                self._commit_sk_timer_minutes()
            for key, var in tab_var_map[active].items():
                raw = var.get().strip()
                saved = self.config.set(key, raw)
                var.set(str(saved))
                self._sync_setting_widget(key, saved)
            return

        if active == "settings" and self._settings_built:
            for key, widget in self._setting_widgets.items():
                if isinstance(widget, tk.StringVar) and key in PARAM_MAP:
                    p = PARAM_MAP[key]
                    if p.kind == "choice":
                        continue
                    raw = widget.get().strip()
                    saved = self.config.set(key, raw)
                    widget.set(str(saved))
                    self._sync_panel_var(key, saved)

    # ==========================================================================
    # 整体骨架：左侧曜石纯黑导航栏 + 右侧内容容器
    # ==========================================================================

    def _build_layout(self) -> None:
        container = tk.Frame(self.root, bg=COLORS["bg"])
        container.pack(fill="both", expand=True)

        # ---- 左侧导航栏（宽窗 164px，窄窗/紧凑模式自动折叠为 52px 图标轨） ----
        nav = tk.Frame(container, bg=COLORS["nav_bg"], width=self._s(164))
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        self._nav_frame = nav

        # 导航栏与主内容区之间的 1px 细腻分割线
        tk.Frame(container, bg=COLORS["border"], width=1).pack(side="left", fill="y")

        # 顶部品牌纹章区
        brand = tk.Frame(nav, bg=COLORS["nav_bg"], pady=self._s(11), padx=self._s(10))
        brand.pack(fill="x")
        self._nav_brand = brand
        self._nav_brand_icon: tk.Label | None = None
        if self._brand_icon_photo is not None:
            self._nav_brand_icon = tk.Label(brand, image=self._brand_icon_photo, bg=COLORS["nav_bg"])
            self._nav_brand_icon.pack(side="left")
        brand_txt = tk.Frame(brand, bg=COLORS["nav_bg"])
        brand_txt.pack(side="left", padx=(self._s(8), 0), fill="x", expand=True)
        self._nav_brand_txt = brand_txt
        self.brand_name_lbl = tk.Label(
            brand_txt, text=APP_NAME, bg=COLORS["nav_bg"], fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"), anchor="w",
        )
        self.brand_name_lbl.pack(fill="x")
        self.brand_ver_lbl = tk.Label(
            brand_txt, text=f"v{__version__}", bg=COLORS["nav_bg"], fg=COLORS["accent_text"],
            font=(FONT_MONO, 7), anchor="w",
        )
        self.brand_ver_lbl.pack(fill="x")
        tk.Frame(nav, bg=COLORS["border"], height=1).pack(fill="x", padx=self._s(8), pady=(0, self._s(4)))

        self._nav_group_widgets: list[tuple[tk.Label, tk.Frame]] = []
        self._nav_inner_frames: dict[str, tk.Frame] = {}
        self._nav_labels_by_key: dict[str, str] = {}

        for key, icon_name, label in self.TABS:
            self._nav_labels_by_key[key] = label
            grp_title = _TAB_GROUPS.get(key)
            if grp_title:
                grp_lbl = tk.Label(
                    nav, text=grp_title, bg=COLORS["nav_bg"], fg=COLORS["muted_dim"],
                    font=(FONT_UI, 7, "bold"), anchor="w", padx=self._s(12), pady=self._s(3),
                )
                grp_lbl.pack(fill="x", pady=(self._s(4), 0))
                grp_div = tk.Frame(nav, bg=COLORS["border"], height=1)
                self._nav_group_widgets.append((grp_lbl, grp_div))

            row = tk.Frame(nav, bg=COLORS["nav_bg"], cursor="hand2")
            row.pack(fill="x", padx=self._s(8), pady=self._s(1))

            bar = tk.Frame(row, bg=COLORS["nav_bg"], width=self._s(3))
            bar.pack(side="left", fill="y")

            inner = tk.Frame(row, bg=COLORS["nav_bg"], padx=self._s(7), pady=self._s(6))
            inner.pack(side="left", fill="both", expand=True)
            self._nav_inner_frames[key] = inner

            ic_widget = VectorIcon(
                inner, icon_name, size=self._s(15), fg=COLORS["muted"], bg=COLORS["nav_bg"], cursor="hand2",
            )
            ic_widget.pack(side="left", padx=(0, self._s(6)))

            dot_sz = self._s(7)
            dot_cv = tk.Canvas(
                inner, width=dot_sz, height=dot_sz, bg=COLORS["nav_bg"],
                highlightthickness=0, borderwidth=0, cursor="hand2",
            )
            dot_cv.pack(side="right", padx=(self._s(3), 0))

            tx_lbl = tk.Label(
                inner, text=label, bg=COLORS["nav_bg"], fg=COLORS["muted"],
                font=(FONT_UI, 9, "bold"), anchor="w", cursor="hand2",
            )
            tx_lbl.pack(side="left", fill="x", expand=True)

            for w in (row, inner, ic_widget, tx_lbl, dot_cv):
                w.bind("<Button-1>", lambda _e, k=key: self._switch_tab(k))
                w.bind("<Enter>", lambda _e, k=key: self._hover_nav(k, True))
                w.bind("<Leave>", lambda _e, k=key: self._hover_nav(k, False))

            self._nav_items[key] = (row, bar, ic_widget, tx_lbl, dot_cv)

        # 导航栏底部：清晰的悬浮条显/隐按钮 + 重启 / 退出并排按钮（窄轨自动叠放）
        nav_bottom = tk.Frame(nav, bg=COLORS["nav_bg"], pady=self._s(9), padx=self._s(10))
        nav_bottom.pack(side="bottom", fill="x")
        self._nav_bottom = nav_bottom
        tk.Frame(nav_bottom, bg=COLORS["border"], height=1).pack(fill="x", pady=(0, self._s(8)))

        self.float_toggle_btn = ModernButton(
            nav_bottom, text="隐藏悬浮条", command=self._toggle_floating,
            variant="secondary", font=(FONT_UI, 8, "bold"),
            padx=self._s(8), pady=self._s(5), radius=self._s(7), expand_width=True,
        )
        self.float_toggle_btn.pack(fill="x", pady=(0, self._s(6)))

        nav_act_row = tk.Frame(nav_bottom, bg=COLORS["nav_bg"])
        nav_act_row.pack(fill="x")
        nav_act_row.columnconfigure(0, weight=1, uniform="nav_act")
        nav_act_row.columnconfigure(1, weight=1, uniform="nav_act")
        self._nav_act_row = nav_act_row

        self.restart_btn = ModernButton(
            nav_act_row, text="重启", command=self.restart,
            variant="teal", font=(FONT_UI, 8, "bold"),
            padx=self._s(6), pady=self._s(5), radius=self._s(7), expand_width=True,
        )
        self.restart_btn.grid(row=0, column=0, sticky="ew", padx=(0, self._s(3)))

        self.quit_btn = ModernButton(
            nav_act_row, text="退出", command=self.quit,
            variant="danger_soft", font=(FONT_UI, 8, "bold"),
            padx=self._s(6), pady=self._s(5), radius=self._s(7), expand_width=True,
        )
        self.quit_btn.grid(row=0, column=1, sticky="ew", padx=(self._s(3), 0))

        # ---- 右侧主区域 ----
        self.main_area = tk.Frame(container, bg=COLORS["bg"])
        self.main_area.pack(side="left", fill="both", expand=True)

        # 验证码最高优先级横幅（平时隐藏）
        self.captcha_banner = tk.Frame(self.main_area, bg="#991b1b", pady=self._s(6), padx=self._s(12))
        cap_inner = tk.Frame(self.captcha_banner, bg="#991b1b")
        cap_inner.pack()
        VectorIcon(cap_inner, "alert", size=self._s(15), fg="#ffffff", bg="#991b1b").pack(side="left", padx=(0, self._s(6)))
        tk.Label(
            cap_inner,
            text="检测到「画像認証」弹窗，已冻结所有自动操作，请到 Chrome 手动处理！",
            bg="#991b1b", fg="#ffffff", font=(FONT_UI, 10, "bold"),
        ).pack(side="left")

        # 跨 Tab 全局状态顶栏
        self.topbar_frame = tk.Frame(self.main_area, bg=COLORS["surface"], padx=self._s(14), pady=self._s(7))
        self.topbar_frame.pack(fill="x")
        tk.Frame(self.main_area, bg=COLORS["border"], height=1).pack(fill="x")

        self.topbar_title_lbl = tk.Label(
            self.topbar_frame, text="超级按键", bg=COLORS["surface"], fg=COLORS["fg"],
            font=(FONT_UI, 11, "bold"),
        )
        self.topbar_title_lbl.pack(side="left")

        self.compact_toggle_btn = ModernButton(
            self.topbar_frame,
            text="紧凑",
            command=self.toggle_compact_mode,
            variant="ghost",
            font=(FONT_UI, 8, "bold"),
            padx=self._s(7),
            pady=self._s(2),
            radius=self._s(5),
        )
        self.compact_toggle_btn.pack(side="left", padx=(self._s(8), 0))

        self.cdp_badge = tk.Label(
            self.topbar_frame, text="CDP 未连接", bg=COLORS["red_soft"], fg=COLORS["red_fg"],
            font=(FONT_UI, 8, "bold"), padx=self._s(8), pady=self._s(2),
        )
        self.cdp_badge.pack(side="right")

        self.sk_countdown = tk.Label(
            self.topbar_frame, text="", bg=COLORS["surface"], fg=COLORS["yellow"],
            font=(FONT_MONO, 9, "bold"),
        )
        self.sk_countdown.pack(side="right", padx=(0, self._s(8)))

        self.sk_status = tk.Label(
            self.topbar_frame, text="超级按键 · 已停止", bg=COLORS["surface"], fg=COLORS["fg_sub"],
            font=(FONT_UI, 9, "bold"),
        )
        self.sk_status.pack(side="right", padx=(self._s(4), self._s(8)))

        self.sk_dot = tk.Label(self.topbar_frame, text="●", bg=COLORS["surface"], fg=COLORS["muted_dim"], font=(FONT_UI, 10))
        self.sk_dot.pack(side="right")

        self._panels["superkey"] = self._build_superkey_panel(self.main_area)
        self._panels["loop"] = self._build_loop_panel(self.main_area)
        self._panels["autojoin"] = self._build_autojoin_panel(self.main_area)
        self.autohost_panel = AutoHostPanel(
            self.main_area,
            self.engine.autohost,
            self.engine.autojoin,
            self.engine.raid_db,
            self.engine.image_cache,
            self.config,
            scale=self._scale,
        )
        self._panels["autohost"] = self.autohost_panel
        self.battle_record_panel = BattleRecordPanel(
            self.main_area,
            self.engine.battle_recorder,
            self.config,
            tengen_auto=self.engine.tengen_auto,
            scale=self._scale,
        )
        self._panels["battle_record"] = self.battle_record_panel
        self._panels["artifact"] = self._build_artifact_panel(self.main_area)
        self._panels["autocollect"] = self._build_autocollect_panel(self.main_area)
        self.farm_panel = FarmPanel(
            self.main_area,
            self.engine.farm_stats,
            self.engine.image_cache,
            self.config,
            scale=self._scale,
            on_test_notify=self._on_test_drop_notify,
            raid_db=self.engine.raid_db,
        )
        self._panels["farm"] = self.farm_panel
        self.special_drops_panel = SpecialDropsPanel(
            self.main_area,
            self.engine.special_drops,
            self.engine.image_cache,
            scale=self._scale,
            assets_dir=self._base_dir / "assets",
        )
        self._panels["special_drops"] = self.special_drops_panel
        self.raid_catalog_panel = RaidCatalogPanel(
            self.main_area,
            self.engine.raid_db,
            self.engine.image_cache,
            self.config,
            autohost=self.engine.autohost,
            scale=self._scale,
        )
        self._panels["raid_catalog"] = self.raid_catalog_panel
        self._panels["settings"] = tk.Frame(self.main_area, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        self._panels["logs"] = self._build_logs_panel(self.main_area)

    def _hover_nav(self, key: str, entering: bool) -> None:
        if key not in self._nav_items:
            return
        row, bar, ic_widget, tx_lbl, dot_cv = self._nav_items[key]
        if self._nav_compact:
            if entering:
                lbl_txt = self._nav_labels_by_key.get(key, key)
                try:
                    self._nav_bubble.show(
                        row,
                        lbl_txt,
                        x_root=row.winfo_rootx() + row.winfo_width() + self._s(26),
                        y_root=row.winfo_rooty() + row.winfo_height() // 2 + self._s(12),
                    )
                except tk.TclError:
                    pass
            else:
                self._nav_bubble.hide(row)
        if key == self._active_tab:
            return
        bg = COLORS["nav_hover"] if entering else COLORS["nav_bg"]
        fg = COLORS["fg"] if entering else COLORS["muted"]
        row.configure(bg=bg)
        bar.configure(bg=bg)
        tx_lbl.master.configure(bg=bg)
        ic_widget.set_bg(bg)
        ic_widget.set_color(fg)
        tx_lbl.configure(bg=bg, fg=fg)
        dot_cv.configure(bg=bg)

    def toggle_compact_mode(self) -> None:
        """一键在紧凑宽度（贴近 Chrome 窗口）与常规宽窗之间切换。"""
        try:
            self.root.update_idletasks()
            cur_w = int(self.root.winfo_width())
            cur_h = max(self._s(460), int(self.root.winfo_height()))
            cur_x = int(self.root.winfo_rootx())
            cur_y = int(self.root.winfo_rooty())
        except tk.TclError:
            return
        if not self._is_compact:
            if cur_w >= self._compact_breakpoint_w:
                self.config.set("hub_normal_width", int(round(cur_w / self._scale)))
            target_w = self._compact_target_w
            self.config.set("hub_compact_mode", True)
        else:
            saved_nw = int(self.config.get("hub_normal_width", 880) or 880)
            target_w = max(self._s(780), self._s(saved_nw))
            self.config.set("hub_compact_mode", False)
        try:
            self.root.geometry(f"{target_w}x{cur_h}+{cur_x}+{cur_y}")
        except tk.TclError:
            self.root.geometry(f"{target_w}x{cur_h}")
        self._apply_responsive_layout(target_w)

    def _on_root_configure(self, event=None) -> None:
        if not self._running:
            return
        if event is not None and event.widget is not self.root:
            return
        try:
            w = int(event.width) if event is not None else int(self.root.winfo_width())
        except (AttributeError, tk.TclError, ValueError):
            return
        if w <= 1 or abs(w - self._last_layout_w) < 6:
            return
        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except tk.TclError:
                pass
        try:
            self._resize_after_id = self.root.after(45, lambda width=w: self._apply_responsive_layout(width))
        except tk.TclError:
            pass

    def _set_nav_compact(self, compact: bool) -> None:
        if compact == self._nav_compact:
            return
        self._nav_compact = compact
        self._nav_bubble.hide(immediate=True)
        try:
            if compact:
                self._nav_frame.configure(width=self._s(54))
                self._nav_brand.configure(padx=self._s(6), pady=self._s(9))
                self._nav_brand_txt.pack_forget()
                if self._nav_brand_icon is not None:
                    self._nav_brand_icon.pack_configure(side="top", anchor="center")
                for grp_lbl, grp_div in self._nav_group_widgets:
                    grp_div.pack(fill="x", padx=self._s(10), pady=self._s(4), before=grp_lbl)
                    grp_lbl.pack_forget()
                for key, (row, _bar, ic_w, tx_lbl, dot_cv) in self._nav_items.items():
                    row.pack_configure(padx=self._s(4))
                    self._nav_inner_frames[key].configure(padx=self._s(4), pady=self._s(6))
                    tx_lbl.pack_forget()
                    ic_w.pack_configure(side="left", padx=(self._s(6), 0))
                    dot_cv.pack_configure(side="right", padx=(0, self._s(2)))
                self._nav_bottom.configure(padx=self._s(5), pady=self._s(7))
                self.float_toggle_btn.configure(padx=self._s(2), pady=self._s(4))
                self._refresh_float_btn()
                self._nav_act_row.columnconfigure(0, weight=1, uniform="")
                self._nav_act_row.columnconfigure(1, weight=0, uniform="")
                self.restart_btn.grid_configure(row=0, column=0, padx=0, pady=(0, self._s(4)))
                self.quit_btn.grid_configure(row=1, column=0, padx=0, pady=0)
            else:
                self._nav_frame.configure(width=self._s(164))
                self._nav_brand.configure(padx=self._s(10), pady=self._s(11))
                if self._nav_brand_icon is not None:
                    self._nav_brand_icon.pack_configure(side="left", anchor="w")
                if not self._nav_brand_txt.winfo_ismapped():
                    self._nav_brand_txt.pack(side="left", padx=(self._s(8), 0), fill="x", expand=True)
                for grp_lbl, grp_div in self._nav_group_widgets:
                    grp_lbl.pack(fill="x", pady=(self._s(4), 0), before=grp_div)
                    grp_div.pack_forget()
                for key, (row, _bar, ic_w, tx_lbl, dot_cv) in self._nav_items.items():
                    row.pack_configure(padx=self._s(8))
                    self._nav_inner_frames[key].configure(padx=self._s(7), pady=self._s(6))
                    ic_w.pack_configure(side="left", padx=(0, self._s(6)))
                    dot_cv.pack_configure(side="right", padx=(self._s(3), 0))
                    if not tx_lbl.winfo_ismapped():
                        tx_lbl.pack(side="left", fill="x", expand=True)
                self._nav_bottom.configure(padx=self._s(10), pady=self._s(9))
                self.float_toggle_btn.configure(padx=self._s(8), pady=self._s(5))
                self._refresh_float_btn()
                self._nav_act_row.columnconfigure(0, weight=1, uniform="nav_act")
                self._nav_act_row.columnconfigure(1, weight=1, uniform="nav_act")
                self.restart_btn.grid_configure(row=0, column=0, padx=(0, self._s(3)), pady=0)
                self.quit_btn.grid_configure(row=0, column=1, padx=(self._s(3), 0), pady=0)
        except tk.TclError:
            pass

    def _apply_responsive_layout(self, win_w: int | None = None) -> None:
        self._resize_after_id = None
        if not self._running:
            return
        try:
            w = int(win_w) if win_w is not None else int(self.root.winfo_width())
        except (tk.TclError, ValueError):
            return
        if w <= 1:
            return
        self._last_layout_w = w
        compact = w < self._compact_breakpoint_w
        nav_w = self._s(54) if compact else self._s(164)
        content_w = max(self._s(360), w - nav_w - 2)
        mode_changed = compact != self._is_compact
        self._is_compact = compact

        self._set_nav_compact(compact)
        try:
            self.compact_toggle_btn.configure(
                text="展开" if compact else "紧凑",
                variant="teal" if compact else "ghost",
            )
            self.topbar_frame.configure(padx=self._s(10 if compact else 14))
        except tk.TclError:
            pass

        self._apply_panels_compact(compact, content_w, force_reflow=mode_changed)
        if mode_changed:
            self._last_ui_key = None
            self._refresh_ui()

    def _apply_panels_compact(self, compact: bool, content_w: int, *, force_reflow: bool = False) -> None:
        wrap = max(self._s(260), content_w - self._s(64))
        try:
            # 1. SuperKey
            self.sk_bind_info_lbl.configure(wraplength=wrap)
            self.sk_cheer_desc_lbl.configure(wraplength=wrap)
            if force_reflow:
                if compact:
                    self._sk_timer_box.pack_forget()
                    self._sk_timer_box.pack(in_=self._sk_timer_row, side="left", padx=0)
                    if not self._sk_timer_row.winfo_ismapped():
                        self._sk_timer_row.pack(fill="x", pady=(self._s(7), 0), after=self._sk_btn_row)
                else:
                    self._sk_timer_box.pack_forget()
                    self._sk_timer_box.pack(in_=self._sk_btn_row, side="left", padx=(self._s(14), 0))
                    if self._sk_timer_row.winfo_ismapped():
                        self._sk_timer_row.pack_forget()

            # 2. Loop (Boss 刷新 + 技能刷新 + 超时兜底)
            self.skill_rec_hint.configure(wraplength=wrap)
            if force_reflow:
                if compact:
                    self._boss_cap_btn.pack_forget()
                    self._boss_pick_btn.pack_forget()
                    self._boss_cap_btn.pack(in_=self._boss_add_row2, side="left")
                    self._boss_pick_btn.pack(in_=self._boss_add_row2, side="left", padx=(self._s(6), 0))
                    if not self._boss_add_row2.winfo_ismapped():
                        self._boss_add_row2.pack(fill="x", pady=(0, self._s(6)), after=self._boss_add_row1)
                    self._loop_cyc_sup_grp.pack_forget()
                    self._loop_cyc_sup_grp.pack(in_=self._loop_cyc_row2, side="left")
                    if not self._loop_cyc_row2.winfo_ismapped():
                        self._loop_cyc_row2.pack(fill="x", pady=(self._s(5), 0), after=self._loop_cyc_row1)
                else:
                    self._boss_cap_btn.pack_forget()
                    self._boss_pick_btn.pack_forget()
                    self._boss_cap_btn.pack(in_=self._boss_add_row1, side="left", padx=(self._s(6), 0))
                    self._boss_pick_btn.pack(in_=self._boss_add_row1, side="left", padx=(self._s(6), 0))
                    if self._boss_add_row2.winfo_ismapped():
                        self._boss_add_row2.pack_forget()
                    self._loop_cyc_sup_grp.pack_forget()
                    self._loop_cyc_sup_grp.pack(in_=self._loop_cyc_row1, side="left")
                    if self._loop_cyc_row2.winfo_ismapped():
                        self._loop_cyc_row2.pack_forget()
                self._render_boss_list()
                self._render_skill_list()

            # 3. AutoJoin
            self._aj_note_box.configure(wraplength=wrap)
            self.aj_stats_lbl.configure(wraplength=wrap)
            self.aj_live_lbl.configure(wraplength=wrap)
            if force_reflow:
                sw_cols = 1 if compact else 2
                for idx, cell in enumerate(self._aj_sw_cells):
                    r, c = divmod(idx, sw_cols)
                    pad_r = (0, self._s(8)) if (sw_cols > 1 and c == 0) else (0, 0)
                    cell.grid_configure(row=r, column=c, padx=pad_r)
                self._aj_sw_grid.columnconfigure(0, weight=1, uniform="aj_sw")
                self._aj_sw_grid.columnconfigure(1, weight=1 if sw_cols > 1 else 0, uniform="aj_sw" if sw_cols > 1 else "")

                if compact:
                    self._aj_honor_grp.pack_forget()
                    self._aj_honor_grp.pack(in_=self._aj_crow2, side="left")
                    if not self._aj_crow2.winfo_ismapped():
                        self._aj_crow2.pack(fill="x", pady=(0, self._s(6)), after=self._aj_crow1)
                else:
                    self._aj_honor_grp.pack_forget()
                    self._aj_honor_grp.pack(in_=self._aj_crow1, side="left")
                    if self._aj_crow2.winfo_ismapped():
                        self._aj_crow2.pack_forget()

                tm_cols = 2 if compact else 3
                for idx, grp in enumerate(self._aj_tm_groups):
                    r, c = divmod(idx, tm_cols)
                    grp.grid_configure(row=r, column=c, sticky="w", padx=(0, self._s(10)), pady=(0, self._s(4)))

            # 4. Artifact
            self.art_info_lbl.configure(wraplength=wrap)
            self._art_warn_lbl.configure(wraplength=wrap)
            self.art_status_lbl.configure(wraplength=wrap)
            if force_reflow:
                if compact:
                    if self._art_sub_pill.winfo_ismapped():
                        self._art_sub_pill.pack_forget()
                    self._art_strat_grp.pack_forget()
                    self._art_strat_grp.pack(in_=self._art_opt1_row2, side="left")
                    if not self._art_opt1_row2.winfo_ismapped():
                        self._art_opt1_row2.pack(fill="x", pady=(0, self._s(6)), after=self._art_opt1_row1)
                    self._art_notify_grp.pack_forget()
                    self._art_notify_grp.pack(in_=self._art_opt2_row2, side="left")
                    if not self._art_opt2_row2.winfo_ismapped():
                        self._art_opt2_row2.pack(fill="x", pady=(0, self._s(6)), after=self._art_opt2_row1)
                else:
                    if not self._art_sub_pill.winfo_ismapped():
                        self._art_sub_pill.pack(side="left", padx=(self._s(8), 0), before=self.art_badge)
                    self._art_strat_grp.pack_forget()
                    self._art_strat_grp.pack(in_=self._art_opt1_row1, side="left")
                    if self._art_opt1_row2.winfo_ismapped():
                        self._art_opt1_row2.pack_forget()
                    self._art_notify_grp.pack_forget()
                    self._art_notify_grp.pack(in_=self._art_opt2_row1, side="left")
                    if self._art_opt2_row2.winfo_ismapped():
                        self._art_opt2_row2.pack_forget()

            # 5. AutoCollect
            self.ac_route_lbl.configure(wraplength=wrap)
            self.ac_status_lbl.configure(wraplength=wrap)
            if force_reflow:
                ac_cols = 2 if compact else 3
                for idx, grp in enumerate(self._ac_param_groups):
                    r, c = divmod(idx, ac_cols)
                    grp.grid_configure(row=r, column=c, sticky="w", padx=(0, self._s(10)), pady=(0, self._s(4)))

            # 6. Logs
            if force_reflow:
                if compact:
                    self._log_actions_grp.pack_forget()
                    self._log_actions_grp.pack(in_=self._log_bar_row2, side="left")
                    if not self._log_bar_row2.winfo_ismapped():
                        self._log_bar_row2.pack(fill="x", pady=(0, self._s(6)), after=self._log_bar_row1)
                else:
                    self._log_actions_grp.pack_forget()
                    self._log_actions_grp.pack(in_=self._log_bar_row1, side="right")
                    if self._log_bar_row2.winfo_ismapped():
                        self._log_bar_row2.pack_forget()

            # 7. Settings (if already lazily built)
            if self._settings_built and force_reflow:
                self._layout_settings_cats()
                cb_w = 22 if compact else 36
                for cb in getattr(self, "_settings_comboboxes", ()):
                    if cb.winfo_exists():
                        cb.configure(width=cb_w)
                for lbl in getattr(self, "_settings_desc_labels", ()):
                    if lbl.winfo_exists():
                        lbl.configure(wraplength=wrap)

            # 8. Child tab panels
            for panel in (
                self.autohost_panel,
                self.farm_panel,
                self.special_drops_panel,
                self.battle_record_panel,
            ):
                if hasattr(panel, "set_compact"):
                    panel.set_compact(compact, content_w)
        except tk.TclError:
            pass

    def _switch_tab(self, key: str) -> None:
        if self._active_tab in ("superkey", "artifact", "settings", "loop", "autojoin", "autocollect") and key != self._active_tab:
            self._commit_all_settings(self._active_tab)
        if key == "settings":
            if not self._settings_built:
                self._settings_built = True
                self._populate_settings_panel(self._panels["settings"])
            else:
                self._refresh_settings_widgets_from_config()
        if key == "farm":
            self.farm_panel.refresh()
        elif key == "special_drops":
            self.special_drops_panel.refresh()
        elif key == "raid_catalog":
            self.raid_catalog_panel.refresh()
        elif key == "battle_record":
            self.battle_record_panel.refresh(force=True)
        self._active_tab = key
        for tkey, _, tlabel in self.TABS:
            if tkey == key:
                self.topbar_title_lbl.configure(text=tlabel)
                break
        for k, (row, bar, ic_widget, tx_lbl, dot_cv) in self._nav_items.items():
            active = k == key
            bg = COLORS["nav_active"] if active else COLORS["nav_bg"]
            ic_fg = COLORS["accent_text"] if active else COLORS["muted"]
            tx_fg = COLORS["fg"] if active else COLORS["muted"]
            row.configure(bg=bg)
            bar.configure(bg=COLORS["accent"] if active else bg)
            tx_lbl.master.configure(bg=bg)
            ic_widget.set_bg(bg)
            ic_widget.set_color(ic_fg)
            tx_lbl.configure(bg=bg, fg=tx_fg)
            dot_cv.configure(bg=bg)
        for k, panel in self._panels.items():
            if k == key:
                panel.pack(fill="both", expand=True)
            else:
                panel.pack_forget()

    def _toggle_floating(self) -> None:
        if self.floating.winfo_viewable():
            self.floating.hide_panel()
        else:
            self.floating.show_panel()
        self._refresh_float_btn()

    def _refresh_float_btn(self) -> None:
        vis = bool(self.config.get("floating_visible", True))
        if self._nav_compact:
            self.float_toggle_btn.configure(text="隐浮" if vis else "显浮", variant="secondary" if vis else "teal")
        elif vis:
            self.float_toggle_btn.configure(text="隐藏悬浮条", variant="secondary")
        else:
            self.float_toggle_btn.configure(text="显示悬浮条", variant="teal")

    def bring_to_front(self) -> None:
        # 透明态完成控件重绘后再瞬间显形，消除从托盘/最小化恢复时的逐控件重画闪烁
        try:
            self.root.attributes("-alpha", 0.0)
            self.root.deiconify()
            self.root.update_idletasks()
            apply_dark_titlebar(self.root)
            self.root.lift()
            self.root.attributes("-alpha", 1.0)
            self.root.focus_force()
        except Exception:  # noqa: BLE001
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()

    def hide_to_tray(self) -> None:
        self._commit_all_settings()
        try:
            self.config.set("hub_geometry", self.root.geometry())
        except Exception:  # noqa: BLE001
            pass
        self.root.withdraw()
        if not self._tray_hint_logged:
            self._tray_hint_logged = True
            self.log.info("Core", "主窗口已最小化到右下角系统托盘（双击托盘图标或点悬浮条「设置中心」可随时唤回）")

    # ==========================================================================
    # Tab 1: 超级按键（SuperKey）
    # ==========================================================================

    def _build_superkey_panel(self, parent: tk.Misc) -> tk.Frame:
        frame = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        sf = ScrollableFrame(frame, bg=COLORS["bg"])
        sf.pack(fill="both", expand=True)
        inner = sf.inner

        ctrl_card = make_card(inner, padx=self._s(12), pady=self._s(11))
        ctrl_card.pack(fill="x", pady=(0, self._s(10)))

        btn_row = tk.Frame(ctrl_card, bg=COLORS["card"])
        btn_row.pack(fill="x")
        self._sk_btn_row = btn_row
        self._sk_timer_row = tk.Frame(ctrl_card, bg=COLORS["card"])

        self.sk_btn_attack = self._mk_btn(
            btn_row, "F10（仅Auto）", "primary",
            lambda: self.start_superkey("attack"),
        )
        self.sk_btn_attack.pack(side="left")
        self.sk_btn_full = self._mk_btn(
            btn_row, "F9（FullAuto）", "cyan",
            lambda: self.start_superkey("full"),
        )
        self.sk_btn_full.pack(side="left", padx=self._s(8))
        self.sk_btn_stop = self._mk_btn(
            btn_row, "F8（停止）", "danger",
            lambda: self.stop_superkey("停止按钮"),
        )
        self.sk_btn_stop.pack(side="left")

        # 定时停止：宽窗与三个按钮同行并列，窄窗自动折到下一行防裁剪（以 ctrl_card 为共同祖先以支持 pack(in_=...)）
        timer_box = tk.Frame(ctrl_card, bg=COLORS["card"])
        timer_box.pack(in_=btn_row, side="left", padx=(self._s(14), 0))
        self._sk_timer_box = timer_box
        self.sk_timer_toggle = ToggleButton(
            timer_box,
            value=bool(self.config.get("sk_timer_enabled", False)),
            on_toggle=self._on_sk_timer_toggled,
        )
        self.sk_timer_toggle.pack(side="left")

        vcmd = (self.root.register(self._validate_sk_timer_input), "%P")
        self.sk_timer_spin = tk.Spinbox(
            timer_box, from_=1, to=360, width=4, textvariable=self._sk_timer_minutes,
            buttonbackground=COLORS["card_alt"], font=(FONT_MONO, 9), justify="right",
            validate="key", validatecommand=vcmd,
            command=self._commit_sk_timer_minutes,
        )
        style_entry(self.sk_timer_spin)
        self.sk_timer_spin.pack(side="left", padx=(self._s(8), self._s(4)))
        self.sk_timer_spin.bind("<FocusOut>", self._commit_sk_timer_minutes)
        self.sk_timer_spin.bind("<Return>", self._commit_sk_timer_minutes)

        tk.Label(
            timer_box, text="分钟后自动停止",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9),
        ).pack(side="left")

        # ---- 主战页绑定 ----
        bind_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        bind_card.pack(fill="x", pady=(0, self._s(10)))
        bind_hdr = tk.Frame(bind_card, bg=COLORS["card"])
        bind_hdr.pack(fill="x", pady=(0, self._s(4)))
        VectorIcon(bind_hdr, "repeat", size=self._s(14), fg=COLORS["accent_text"], bg=COLORS["card"]).pack(
            side="left", padx=(0, self._s(6))
        )
        tk.Label(
            bind_hdr, text="主战页绑定", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
        ).pack(side="left")
        self.sk_bind_badge = tk.Label(
            bind_hdr, text="未连接", bg=COLORS["red_soft"], fg=COLORS["red_fg"],
            font=(FONT_UI, 8, "bold"), padx=self._s(8), pady=self._s(2),
        )
        self.sk_bind_badge.pack(side="left", padx=(self._s(8), 0))
        self.sk_rebind_btn = self._mk_btn(
            bind_hdr, "取消并重新绑定", "teal",
            self._on_rebind_main_tab,
        )
        self.sk_rebind_btn.pack(side="right")
        self.sk_bind_info_lbl = tk.Label(
            bind_card,
            text="未连接主战标签页",
            bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_MONO, 8), anchor="w", justify="left",
            wraplength=self._s(640),
        )
        self.sk_bind_info_lbl.pack(fill="x")

        # ---- 自动胜利信 ----
        cheer_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        cheer_card.pack(fill="x", pady=(0, self._s(10)))
        cheer_hdr = tk.Frame(cheer_card, bg=COLORS["card"])
        cheer_hdr.pack(fill="x", pady=(0, self._s(4)))
        VectorIcon(cheer_hdr, "mail", size=self._s(14), fg=COLORS["accent_text"], bg=COLORS["card"]).pack(
            side="left", padx=(0, self._s(6))
        )
        tk.Label(
            cheer_hdr, text="自动胜利信", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
        ).pack(side="left")
        self.sk_auto_cheer_toggle = ToggleButton(
            cheer_hdr,
            value=bool(self.config.get("sk_auto_cheer", False)),
            on_toggle=lambda v: self.config.set("sk_auto_cheer", v),
        )
        self.sk_auto_cheer_toggle.pack(side="right")
        self.sk_cheer_desc_lbl = tk.Label(
            cheer_card,
            text="多人本团灭时刷新并自动发送胜利信后回归河道。",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w", justify="left", wraplength=self._s(640),
        )
        self.sk_cheer_desc_lbl.pack(fill="x")

        log_hdr = tk.Frame(inner, bg=COLORS["bg"])
        log_hdr.pack(fill="x", pady=(self._s(2), self._s(4)))
        tk.Label(log_hdr, text="实时动态", bg=COLORS["bg"], fg=COLORS["muted"],
                 font=(FONT_UI, 9, "bold")).pack(side="left")
        more = tk.Label(log_hdr, text="查看完整日志 →", bg=COLORS["bg"], fg=COLORS["accent_text"],
                        font=(FONT_UI, 9), cursor="hand2")
        more.pack(side="right")
        more.bind("<Button-1>", lambda _e: self._switch_tab("logs"))

        box = tk.Frame(
            inner, bg=COLORS["log_bg"],
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        box.pack(fill="both", expand=True)
        self.mini_log = tk.Text(
            box, height=13, wrap="word", state="disabled",
            font=(FONT_MONO, 9), bg=COLORS["log_bg"], fg=COLORS["fg_sub"],
            insertbackground=COLORS["accent"], relief="flat", padx=self._s(8), pady=self._s(6),
        )
        self.mini_log.tag_configure("WARN", foreground=COLORS["yellow"])
        self.mini_log.tag_configure("ERROR", foreground=COLORS["red_fg"])
        self.mini_log.tag_configure("DEBUG", foreground=COLORS["muted"])
        scr = ttk.Scrollbar(box, orient="vertical", command=self.mini_log.yview, style="Log.Vertical.TScrollbar")
        self.mini_log.configure(yscrollcommand=scr.set)
        self.mini_log.pack(side="left", fill="both", expand=True)
        scr.pack(side="right", fill="y")

        return frame

    # ==========================================================================
    # Tab 4: 圣遗物自动强化（独立标签页绑定，与战斗/收菜隔离）
    # ==========================================================================

    def _build_artifact_panel(self, parent: tk.Misc) -> tk.Frame:
        frame = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        sf = ScrollableFrame(frame, bg=COLORS["bg"])
        sf.pack(fill="both", expand=True)
        inner = sf.inner

        card = make_card(inner, padx=self._s(12), pady=self._s(10))
        card.pack(fill="x", pady=(0, self._s(10)))

        # 顶栏：标题 + 标签 + 绑定状态徽章
        hdr = tk.Frame(card, bg=COLORS["card"])
        hdr.pack(fill="x", pady=(0, self._s(6)))
        VectorIcon(hdr, "sparkles", size=self._s(14), fg=COLORS["accent_text"], bg=COLORS["card"]).pack(
            side="left", padx=(0, self._s(6))
        )
        tk.Label(
            hdr, text="圣遗物自动强化", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
        ).pack(side="left")
        self._art_sub_pill = tk.Label(
            hdr, text="独立标签页 · 与战斗/收菜隔离", bg=COLORS["accent_soft"], fg=COLORS["accent_text"],
            font=(FONT_UI, 8), padx=self._s(7), pady=self._s(2),
        )
        self._art_sub_pill.pack(side="left", padx=(self._s(8), 0))
        self.art_badge = tk.Label(
            hdr, text="未绑定", bg=COLORS["red_soft"], fg=COLORS["red_fg"],
            font=(FONT_UI, 8, "bold"), padx=self._s(8), pady=self._s(2),
        )
        self.art_badge.pack(side="right")

        # 绑定对象摘要
        self.art_info_lbl = tk.Label(
            card,
            text="打开 #artifact/detail/… 后点击「绑定圣遗物页」",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w", justify="left",
        )
        self.art_info_lbl.pack(fill="x", pady=(0, self._s(3)))

        self._art_warn_lbl = tk.Label(
            card,
            text="勿与副本周回同时运行，避免服务端刷新弹窗冲突。",
            bg=COLORS["card"], fg=COLORS["yellow"], font=(FONT_UI, 8), anchor="w", justify="left", wraplength=self._s(640),
        )
        self._art_warn_lbl.pack(fill="x", pady=(0, self._s(7)))

        # 操作按钮行
        brow = tk.Frame(card, bg=COLORS["card"])
        brow.pack(fill="x", pady=(0, self._s(8)))
        self._mk_btn(brow, "绑定圣遗物页", "primary", self._on_bind_artifact).pack(side="left")
        self._mk_btn(brow, "解绑", "secondary", self._on_unbind_artifact).pack(side="left", padx=(self._s(6), 0))
        self._mk_btn(brow, "开始强化", "success", self._on_start_artifact).pack(side="left", padx=(self._s(12), 0))
        self._mk_btn(brow, "停止强化", "danger", self._on_stop_artifact).pack(side="left", padx=(self._s(6), 0))

        # 4 条词条卡片式选择区（带圆点单选与 5 格等级条）
        sk_box = tk.Frame(
            card, bg=COLORS["surface"], padx=self._s(8), pady=self._s(7),
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        sk_box.pack(fill="x", pady=(0, self._s(8)))
        tk.Label(
            sk_box, text="选择目标强化词条（默认第 4 词条）：",
            bg=COLORS["surface"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        ).pack(fill="x", pady=(0, self._s(4)))

        self._art_skill_var = tk.IntVar(value=int(self.config.get("artifact_target_skill", 4)))
        self._art_skill_cards: list[dict[str, object]] = []
        r_sz = self._s(14)
        pip_w = self._s(44)
        pip_h = self._s(10)
        for idx in range(1, 5):
            default_txt = f"词条 {idx}（{'默认目标 · ' if idx == 4 else ''}绑定后自动读取）"
            row = tk.Frame(
                sk_box, bg=COLORS["card"], padx=self._s(8), pady=self._s(6),
                highlightthickness=1, highlightbackground=COLORS["border"], cursor="hand2",
            )
            row.pack(fill="x", pady=self._s(2))

            ring = tk.Canvas(
                row, width=r_sz, height=r_sz, bg=COLORS["card"],
                highlightthickness=0, borderwidth=0, cursor="hand2",
            )
            ring.pack(side="left", padx=(0, self._s(8)))

            lbl = tk.Label(
                row, text=default_txt, bg=COLORS["card"], fg=COLORS["fg"],
                font=(FONT_UI, 9), anchor="w", justify="left", cursor="hand2",
            )
            lbl.pack(side="left", fill="x", expand=True)

            pips = tk.Canvas(
                row, width=pip_w, height=pip_h, bg=COLORS["card"],
                highlightthickness=0, borderwidth=0, cursor="hand2",
            )
            pips.pack(side="right", padx=(self._s(8), 0))

            for w in (row, ring, lbl, pips):
                w.bind("<Button-1>", lambda _e, i=idx: self._on_artifact_skill_selected(i))

            self._art_skill_cards.append({"idx": idx, "row": row, "ring": ring, "lbl": lbl, "pips": pips, "lv": 0})
        self._refresh_art_skill_cards()

        # 策略 + 目标等级行（窄窗自动换行）
        opt_row1 = tk.Frame(card, bg=COLORS["card"])
        opt_row1.pack(fill="x", pady=(0, self._s(6)))
        self._art_opt1_row1 = opt_row1
        self._art_opt1_row2 = tk.Frame(card, bg=COLORS["card"])

        tk.Label(opt_row1, text="目标等级：", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 9)).pack(side="left")
        cur_tlv = int(self.config.get("artifact_target_level", 5))
        self._art_target_lv_var = tk.StringVar(value=f"Lv {cur_tlv}")
        tlv_cb = ttk.Combobox(
            opt_row1, textvariable=self._art_target_lv_var, state="readonly", width=6,
            values=["Lv 5", "Lv 4", "Lv 3", "Lv 2"],
        )
        tlv_cb.pack(side="left", padx=(self._s(2), self._s(12)))
        tlv_cb.bind("<<ComboboxSelected>>", self._on_artifact_target_lv_selected)

        self._art_strat_grp = tk.Frame(card, bg=COLORS["card"])
        self._art_strat_grp.pack(in_=opt_row1, side="left")
        tk.Label(self._art_strat_grp, text="分段策略：", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 9)).pack(side="left")
        self._art_strat_label_by_key = {k: lbl for k, lbl in ARTIFACT_STRATEGIES}
        self._art_strat_key_by_label = {lbl: k for k, lbl in ARTIFACT_STRATEGIES}
        cur_strat = str(self.config.get("artifact_strategy", "two_stage"))
        self._art_strat_var = tk.StringVar(
            value=self._art_strat_label_by_key.get(cur_strat, ARTIFACT_STRATEGIES[0][1])
        )
        strat_cb = ttk.Combobox(
            self._art_strat_grp, textvariable=self._art_strat_var, state="readonly", width=24,
            values=[lbl for _, lbl in ARTIFACT_STRATEGIES],
        )
        strat_cb.pack(side="left", padx=(self._s(2), 0))
        strat_cb.bind("<<ComboboxSelected>>", self._on_artifact_strategy_selected)

        # 安全保留线 + 通知行（窄窗自动换行）
        opt_row2 = tk.Frame(card, bg=COLORS["card"])
        opt_row2.pack(fill="x", pady=(0, self._s(6)))
        self._art_opt2_row1 = opt_row2
        self._art_opt2_row2 = tk.Frame(card, bg=COLORS["card"])
        self._art_param_vars: dict[str, tk.StringVar] = {}
        for key, lbl_txt in (
            ("artifact_min_cups", "保留武器杯 ≥"),
            ("artifact_min_reset_treasure", "保留重置石 ≥"),
        ):
            tk.Label(opt_row2, text=lbl_txt, bg=COLORS["card"], fg=COLORS["muted"],
                     font=(FONT_UI, 8)).pack(side="left")
            v = tk.StringVar(value=str(self.config.get(key, 50)))
            ent = tk.Entry(
                opt_row2, textvariable=v, width=6,
                font=(FONT_MONO, 9), justify="right",
            )
            style_entry(ent)
            ent.pack(side="left", padx=(self._s(4), self._s(10)), ipady=self._s(3))
            def _save_artp(event=None, k=key, var=v) -> None:
                saved = self.config.set(k, var.get().strip())
                var.set(str(saved))
                self._sync_setting_widget(k, saved)
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.root.focus_set()

            ent.bind("<FocusOut>", _save_artp)
            ent.bind("<Return>", _save_artp)
            self._art_param_vars[key] = v

        self._art_notify_grp = tk.Frame(card, bg=COLORS["card"])
        self._art_notify_grp.pack(in_=opt_row2, side="left")
        self._art_win_notify_var = tk.BooleanVar(value=bool(self.config.get("artifact_notify_win", True)))
        tk.Label(self._art_notify_grp, text="Windows 通知", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(
            side="left", padx=(0, self._s(4))
        )
        self.art_win_notify_toggle = ToggleButton(
            self._art_notify_grp,
            value=self._art_win_notify_var.get(),
            on_toggle=self._on_art_win_notify_toggled,
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.art_win_notify_toggle.pack(side="left", padx=(0, self._s(10)))

        self._art_push_notify_var = tk.BooleanVar(value=bool(self.config.get("artifact_notify_pushdeer", False)))
        tk.Label(self._art_notify_grp, text="远程推送", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(
            side="left", padx=(0, self._s(4))
        )
        self.art_push_notify_toggle = ToggleButton(
            self._art_notify_grp,
            value=self._art_push_notify_var.get(),
            on_toggle=self._on_art_push_notify_toggled,
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.art_push_notify_toggle.pack(side="left")

        # 底部状态与统计
        self.art_status_lbl = tk.Label(
            card,
            text="状态：未绑定圣遗物标签页  |  本轮：强化 0 次 · 重置 0 次 · 耗杯 0 · 耗石 0",
            bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8), anchor="w", justify="left",
        )
        self.art_status_lbl.pack(fill="x")

        return frame

    def _on_art_win_notify_toggled(self, val: bool) -> None:
        self._art_win_notify_var.set(bool(val))
        self.config.set("artifact_notify_win", bool(val))

    def _on_art_push_notify_toggled(self, val: bool) -> None:
        self._art_push_notify_var.set(bool(val))
        self.config.set("artifact_notify_pushdeer", bool(val))

    def _refresh_art_skill_cards(self, skills: list[dict] | None = None) -> None:
        cards = getattr(self, "_art_skill_cards", None)
        if not cards:
            return
        sel_idx = int(self._art_skill_var.get())
        sk_list = skills if skills is not None else []
        for i, rec in enumerate(cards):
            idx = int(rec["idx"])  # type: ignore[arg-type]
            row = rec["row"]  # type: ignore[assignment]
            ring = rec["ring"]  # type: ignore[assignment]
            lbl = rec["lbl"]  # type: ignore[assignment]
            pips = rec["pips"]  # type: ignore[assignment]
            is_sel = idx == sel_idx
            bg = "#1b170b" if is_sel else COLORS["card"]
            bd = COLORS["yellow"] if is_sel else COLORS["border"]
            row.configure(bg=bg, highlightbackground=bd)
            ring.configure(bg=bg)
            pips.configure(bg=bg)

            lv = 0
            if i < len(sk_list):
                sk = sk_list[i]
                lv = int(sk.get("lv", 1))
                sk_txt = str(sk.get("text", "") or "")
                if len(sk_txt) > 52:
                    sk_txt = sk_txt[:51] + "…"
                star = " ★" if is_sel else ""
                lbl.configure(
                    text=f"词条 {idx} [Lv {lv}]{star}  {sk_txt}",
                    bg=bg,
                    fg=COLORS["yellow_fg"] if is_sel else COLORS["fg"],
                )
            else:
                lbl.configure(
                    text=f"词条 {idx}（{'默认目标 · ' if idx == 4 else ''}绑定后自动读取）",
                    bg=bg,
                    fg=COLORS["yellow"] if is_sel else COLORS["muted"],
                )
            rec["lv"] = lv

            ring.delete("all")
            rsz = int(float(ring.cget("width")))
            ring.create_oval(
                2, 2, rsz - 2, rsz - 2,
                outline=COLORS["yellow"] if is_sel else COLORS["muted"],
                width=1.5,
            )
            if is_sel:
                ins = max(4, rsz // 3)
                ring.create_oval(ins, ins, rsz - ins, rsz - ins, fill=COLORS["yellow"], outline="")

            pips.delete("all")
            pw = int(float(pips.cget("width")))
            ph = int(float(pips.cget("height")))
            gap = 2
            bw = max(4, (pw - gap * 4) // 5)
            for p_idx in range(5):
                x1 = p_idx * (bw + gap)
                x2 = x1 + bw
                filled = p_idx < lv
                fill_c = (COLORS["yellow"] if is_sel else COLORS["accent"]) if filled else COLORS["border_strong"]
                pips.create_rectangle(x1, 2, x2, ph - 2, fill=fill_c, outline="")

    def _on_bind_artifact(self) -> None:
        self._commit_all_settings("artifact")
        ok, msg = self.engine.artifact.bind_artifact_tab()
        if not ok:
            messagebox.showwarning("绑定圣遗物页", msg, parent=self.root)

    def _on_unbind_artifact(self) -> None:
        self.engine.artifact.unbind_tab()

    def _on_start_artifact(self) -> None:
        self._commit_all_settings("artifact")
        ok, msg = self.engine.artifact.start_enhance()
        if not ok:
            messagebox.showwarning("启动圣遗物强化", msg, parent=self.root)

    def _on_stop_artifact(self) -> None:
        self.engine.artifact.stop_enhance("手动停止按钮")

    def _on_artifact_skill_selected(self, idx: int) -> None:
        self._art_skill_var.set(int(idx))
        saved = self.config.set("artifact_target_skill", idx)
        self._sync_setting_widget("artifact_target_skill", saved)
        self._refresh_art_skill_cards(self.engine.artifact.skills if hasattr(self, "engine") else None)

    def _on_artifact_target_lv_selected(self, _e=None) -> None:
        raw = self._art_target_lv_var.get().replace("Lv", "").strip()
        saved = self.config.set("artifact_target_level", raw)
        self._art_target_lv_var.set(f"Lv {saved}")
        self._sync_setting_widget("artifact_target_level", saved)

    def _on_artifact_strategy_selected(self, _e=None) -> None:
        key = self._art_strat_key_by_label.get(self._art_strat_var.get(), "two_stage")
        saved = self.config.set("artifact_strategy", key)
        self._sync_setting_widget("artifact_strategy", saved)

    # ==========================================================================
    # Tab 2: 周回助手 + 全局进场 Boss 识别刷新
    # ==========================================================================

    def _build_loop_panel(self, parent: tk.Misc) -> tk.Frame:
        frame = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        sf = ScrollableFrame(frame, bg=COLORS["bg"])
        sf.pack(fill="both", expand=True)
        inner = sf.inner

        # ---- 1. 周回核心控制卡 ----
        loop_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        loop_card.pack(fill="x", pady=(0, self._s(10)))

        top = tk.Frame(loop_card, bg=COLORS["card"])
        top.pack(fill="x")
        self.loop_title_lbl = tk.Label(
            top, text="周回助手", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 11, "bold"),
        )
        self.loop_title_lbl.pack(side="left")
        self.loop_enabled_toggle = ToggleButton(
            top,
            value=bool(self.config.get("loop_enabled", False)),
            on_toggle=lambda v: self.config.set("loop_enabled", v),
        )
        self.loop_enabled_toggle.pack(side="right")

        # ---- 2. 全局进场 Boss 识别刷新卡 ----
        boss_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        boss_card.pack(fill="x", pady=(0, self._s(10)))

        bhdr = tk.Frame(boss_card, bg=COLORS["card"])
        bhdr.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(bhdr, text="进场 Boss 识别刷新", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 11, "bold")).pack(side="left")
        self.boss_enabled_toggle = ToggleButton(
            bhdr,
            value=bool(self.config.get("boss_refresh_enabled", False)),
            on_toggle=lambda v: self.config.set("boss_refresh_enabled", v),
        )
        self.boss_enabled_toggle.pack(side="right")

        self.boss_desc_lbl = tk.Label(
            boss_card,
            text="识别到指定boss后自动刷新，全局启用。",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        )
        self.boss_desc_lbl.pack(fill="x", pady=(0, self._s(8)))

        # 添加栏 + 一键抓取当前副本 Boss 名（窄窗自动换行）
        add_row = tk.Frame(boss_card, bg=COLORS["card"])
        add_row.pack(fill="x", pady=(0, self._s(6)))
        self._boss_add_row1 = add_row
        self._boss_add_row2 = tk.Frame(boss_card, bg=COLORS["card"])
        self._boss_input_var = tk.StringVar()
        boss_ent = tk.Entry(
            add_row, textvariable=self._boss_input_var,
            font=(FONT_UI, 9),
        )
        style_entry(boss_ent)
        boss_ent.pack(side="left", fill="x", expand=True, ipady=self._s(4), padx=(0, self._s(6)))
        boss_ent.bind("<Return>", lambda _e: self._add_boss_name())
        self._mk_btn(add_row, "添加", "primary", self._add_boss_name).pack(side="left")
        self._boss_cap_btn = self._mk_btn(boss_card, "一键抓取当前Boss", "teal", self._capture_and_add_boss)
        self._boss_cap_btn.pack(in_=add_row, side="left", padx=(self._s(6), 0))
        self._boss_pick_btn = self._mk_btn(boss_card, "从副本库选择", "blue", self._pick_boss_from_catalog)
        self._boss_pick_btn.pack(in_=add_row, side="left", padx=(self._s(6), 0))

        self.boss_capture_hint = tk.Label(
            boss_card, text="", bg=COLORS["card"], fg=COLORS["green_fg"], font=(FONT_UI, 8), anchor="w"
        )
        self.boss_capture_hint.pack(fill="x")

        # Boss 名单容器（双列紧凑网格）
        self.boss_list_frame = tk.Frame(boss_card, bg=COLORS["card"])
        self.boss_list_frame.pack(fill="x", pady=(self._s(4), 0))
        self._render_boss_list()

        # ---- 2.5 特定技能刷新卡（集成在周回助手，可开关同步生效于河道加入） ----
        skill_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        skill_card.pack(fill="x", pady=(0, self._s(10)))

        shdr = tk.Frame(skill_card, bg=COLORS["card"])
        shdr.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(shdr, text="特定技能刷新", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 11, "bold")).pack(side="left")
        self.skill_enabled_toggle = ToggleButton(
            shdr,
            value=bool(self.config.get("skill_refresh_enabled", False)),
            on_toggle=lambda v: self.config.set("skill_refresh_enabled", v),
        )
        self.skill_enabled_toggle.pack(side="right")

        saj_row = tk.Frame(skill_card, bg=COLORS["card"])
        saj_row.pack(fill="x", pady=(self._s(2), self._s(6)))
        self.skill_aj_lbl = tk.Label(
            saj_row,
            text="在「河道加入」中也生效。",
            bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8), anchor="w",
        )
        self.skill_aj_lbl.pack(side="left", fill="x", expand=True)
        self.skill_aj_toggle = ToggleButton(
            saj_row,
            value=bool(self.config.get("skill_refresh_in_autojoin", False)),
            on_toggle=lambda v: self.config.set("skill_refresh_in_autojoin", v),
            width=5,
            font=(FONT_UI, 8, "bold"),
        )
        self.skill_aj_toggle.pack(side="right")

        # 固定快捷刷新开关：FC 刷新 / 暗书3技（カイロクメタ）刷新
        sfix_row = tk.Frame(skill_card, bg=COLORS["card"])
        sfix_row.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            sfix_row, text="FC 刷新", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8),
        ).pack(side="left", padx=(0, self._s(4)))
        self.skill_fc_toggle = ToggleButton(
            sfix_row,
            value=bool(self.config.get("skill_refresh_fc_enabled", False)),
            on_toggle=lambda v: self.config.set("skill_refresh_fc_enabled", v),
            width=5,
            font=(FONT_UI, 8, "bold"),
        )
        self.skill_fc_toggle.pack(side="left", padx=(0, self._s(14)))
        tk.Label(
            sfix_row, text="暗书3技刷新", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8),
        ).pack(side="left", padx=(0, self._s(4)))
        self.skill_zosimos_toggle = ToggleButton(
            sfix_row,
            value=bool(self.config.get("skill_refresh_zosimos_enabled", False)),
            on_toggle=lambda v: self.config.set("skill_refresh_zosimos_enabled", v),
            width=5,
            font=(FONT_UI, 8, "bold"),
        )
        self.skill_zosimos_toggle.pack(side="left", padx=(0, self._s(14)))
        tk.Label(
            sfix_row, text="暗牛1偷跑刷新", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8),
        ).pack(side="left", padx=(0, self._s(4)))
        self.skill_chatra_s1_toggle = ToggleButton(
            sfix_row,
            value=bool(self.config.get("skill_refresh_chatra_s1_enabled", True)),
            on_toggle=lambda v: self.config.set("skill_refresh_chatra_s1_enabled", v),
            width=5,
            font=(FONT_UI, 8, "bold"),
        )
        self.skill_chatra_s1_toggle.pack(side="left")

        rec_row = tk.Frame(skill_card, bg=COLORS["card"])
        rec_row.pack(fill="x", pady=(0, self._s(6)))
        self.skill_rec_btn = self._mk_btn(rec_row, "开始录制技能", "primary", self._toggle_skill_recording)
        self.skill_rec_btn.pack(side="left")
        self.skill_rec_hint = tk.Label(
            rec_row,
            text="点击后在战斗中手动释放目标技能，自动抓取精确 ID 与图标并结束录制。",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        )
        self.skill_rec_hint.pack(side="left", fill="x", expand=True, padx=(self._s(8), 0))

        self._skill_photo_refs: dict[str, tk.PhotoImage] = {}
        self._last_skill_rec_ver: int = -1
        self._skill_icon_refresh_scheduled = False
        self.skill_list_frame = tk.Frame(skill_card, bg=COLORS["card"])
        self.skill_list_frame.pack(fill="x", pady=(self._s(2), 0))
        self._render_skill_list()

        # ---- 3. 精简三阶段循环兜底卡 ----
        cyc_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        cyc_card.pack(fill="x", pady=(0, self._s(6)))

        chdr = tk.Frame(cyc_card, bg=COLORS["card"])
        chdr.pack(fill="x", pady=(0, self._s(8)))
        tk.Label(chdr, text="循环超时兜底（异常卡死自动恢复）", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 10, "bold")).pack(side="left")
        self.loop_cycle_toggle = ToggleButton(
            chdr,
            value=bool(self.config.get("loop_cycle_enabled", True)),
            on_toggle=lambda v: self.config.set("loop_cycle_enabled", v),
        )
        self.loop_cycle_toggle.pack(side="right")

        crow = tk.Frame(cyc_card, bg=COLORS["card"])
        crow.pack(fill="x")
        self._loop_cyc_row1 = crow
        self._loop_cyc_row2 = tk.Frame(cyc_card, bg=COLORS["card"])
        self._loop_cycle_vars: dict[str, tk.StringVar] = {}
        for key, lbl in (
            ("loop_cycle_raid_timeout", "战斗页超时"),
            ("loop_cycle_result_timeout", "结算页超时"),
            ("loop_cycle_supporter_timeout", "选人页超时"),
        ):
            grp = tk.Frame(cyc_card if key == "loop_cycle_supporter_timeout" else crow, bg=COLORS["card"])
            if key == "loop_cycle_supporter_timeout":
                grp.pack(in_=crow, side="left")
                self._loop_cyc_sup_grp = grp
            else:
                grp.pack(side="left")
            tk.Label(grp, text=lbl, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
            v = tk.StringVar(value=str(self.config.get(key, 60)))
            self._loop_cycle_vars[key] = v
            ent = tk.Entry(
                grp, textvariable=v, width=5, justify="right",
                font=(FONT_MONO, 9),
            )
            style_entry(ent)
            ent.pack(side="left", padx=(self._s(4), self._s(2)), ipady=self._s(3))

            def _save_cyc(event=None, k=key, sv=v) -> None:
                saved = self.config.set(k, sv.get().strip())
                sv.set(str(saved))
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.root.focus_set()

            ent.bind("<FocusOut>", _save_cyc)
            ent.bind("<Return>", _save_cyc)
            tk.Label(grp, text="秒", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(
                side="left", padx=(0, self._s(12))
            )

        return frame

    def _apply_raid_thumb_async(
        self,
        target_lbl: tk.Label,
        ref_key: str,
        png_path: Path,
        cache_refs: dict[str, tk.PhotoImage],
    ) -> None:
        """单张缩略图异步就绪后仅原地更新对应 Label，绝不触发整列表重绘。"""
        def _apply() -> None:
            if not self._running:
                return
            try:
                if not target_lbl.winfo_exists():
                    return
                photo = cache_refs.get(ref_key)
                if photo is None:
                    photo = tk.PhotoImage(file=str(png_path))
                    cache_refs[ref_key] = photo
                target_lbl.configure(image=photo)
            except tk.TclError:
                pass

        try:
            self.root.after(0, _apply)
        except Exception:  # noqa: BLE001
            pass

    def _bind_raid_thumb_label(
        self,
        entry,
        target_lbl: tk.Label,
        px: int | tuple[int, int],
        cache_refs: dict[str, tk.PhotoImage],
        prefix: str,
        *,
        quest_only: bool = False,
    ) -> bool:
        """统一优先使用副本 quest 图，仅在无 quest 图或拉取失败时回退 Boss 头像；异步原地回填不重建列表。"""
        if entry is None:
            return False
        w, h = (px, px) if isinstance(px, int) else (int(px[0]), int(px[1]))
        boss_sz = min(w, h)

        def _fallback_boss() -> None:
            if quest_only or not entry.boss_img_id or not self._running:
                return
            b_key = f"{prefix}:b:{entry.quest_id}:{entry.boss_img_id}:{boss_sz}x{boss_sz}"
            bp = self.engine.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(boss_sz, boss_sz),
                on_ready=lambda p, lbl=target_lbl, rk=b_key: self._apply_raid_thumb_async(lbl, rk, p, cache_refs),
            )
            if bp is not None:
                self._apply_raid_thumb_async(target_lbl, b_key, bp, cache_refs)

        if entry.quest_thumb:
            ref_key = f"{prefix}:q:{entry.quest_id}:{entry.quest_thumb}:{w}x{h}"
            png_path = self.engine.image_cache.get_quest_png(
                entry.quest_thumb,
                size=(w, h),
                on_ready=lambda p, lbl=target_lbl, rk=ref_key: self._apply_raid_thumb_async(lbl, rk, p, cache_refs),
                on_fail=_fallback_boss if (not quest_only and entry.boss_img_id) else None,
            )
        elif (not quest_only) and entry.boss_img_id:
            ref_key = f"{prefix}:b:{entry.quest_id}:{entry.boss_img_id}:{boss_sz}x{boss_sz}"
            png_path = self.engine.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(boss_sz, boss_sz),
                on_ready=lambda p, lbl=target_lbl, rk=ref_key: self._apply_raid_thumb_async(lbl, rk, p, cache_refs),
            )
        else:
            return False
        if png_path is not None:
            photo = cache_refs.get(ref_key)
            if photo is None:
                try:
                    photo = tk.PhotoImage(file=str(png_path))
                    cache_refs[ref_key] = photo
                except tk.TclError:
                    photo = None
            if photo is not None:
                target_lbl.configure(image=photo)
        return True

    def _boss_list_display_sig(self) -> tuple:
        bosses: list[str] = self.config.get("boss_refresh_list", []) or []
        out = []
        for name in bosses:
            entry = self.engine.raid_db.find_for_boss_entry(name)
            if entry is None:
                out.append((name, "", "", "", "", "", ""))
            else:
                out.append((
                    name,
                    entry.quest_id,
                    "" if entry.quest_thumb else entry.boss_img_id,
                    entry.quest_thumb,
                    entry.note,
                    entry.aliases[0] if entry.aliases else "",
                    entry.chapter_name,
                ))
        return tuple(out)

    def _render_boss_list(self) -> None:
        self._last_boss_list_sig = self._boss_list_display_sig()
        for w in self.boss_list_frame.winfo_children():
            w.destroy()
        bosses: list[str] = self.config.get("boss_refresh_list", []) or []
        if not bosses:
            tk.Label(self.boss_list_frame, text="暂无 Boss，请手动添加、一键抓取或「从副本库选择」",
                     bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(6)).pack(fill="x")
            return
        cols = 1 if self._is_compact else 2
        self.boss_list_frame.columnconfigure(0, weight=1, uniform="boss_col")
        self.boss_list_frame.columnconfigure(1, weight=1 if cols > 1 else 0, uniform="boss_col" if cols > 1 else "")
        gap = self._s(6)
        q_w, q_h = self._s(44), self._s(31)
        b_sz = self._s(31)
        for idx, name in enumerate(bosses):
            r, c = divmod(idx, cols)
            entry = self.engine.raid_db.find_for_boss_entry(name)
            chip = tk.Frame(
                self.boss_list_frame, bg=COLORS["surface"], padx=self._s(7), pady=self._s(4),
                highlightthickness=1, highlightbackground=COLORS["border"],
            )
            chip.grid(row=r, column=c, sticky="ew", padx=(0, gap) if (cols > 1 and c == 0) else (0, 0), pady=2)

            del_btn = tk.Label(
                chip, text="×", bg=COLORS["surface"], fg=COLORS["muted"],
                font=(FONT_UI, 10, "bold"), cursor="hand2", padx=self._s(4),
            )
            del_btn.pack(side="right")
            del_btn.bind("<Button-1>", lambda _e, i=idx: self._remove_boss_name(i))
            del_btn.bind("<Enter>", lambda _e, b=del_btn: b.configure(fg=COLORS["red_fg"]))
            del_btn.bind("<Leave>", lambda _e, b=del_btn: b.configure(fg=COLORS["muted"]))

            if entry is not None and (entry.quest_thumb or entry.boss_img_id):
                iw, ih = (q_w, q_h) if entry.quest_thumb else (b_sz, b_sz)
                ico_box = tk.Frame(chip, bg=COLORS["surface"], width=iw, height=ih)
                ico_box.pack(side="left", padx=(0, self._s(6)))
                ico_box.pack_propagate(False)
                ico_lbl = tk.Label(ico_box, bg=COLORS["surface"])
                ico_lbl.place(relx=0.5, rely=0.5, anchor="center")
                self._bind_raid_thumb_label(entry, ico_lbl, (iw, ih), self._boss_photo_refs, "boss")

            txt_box = tk.Frame(chip, bg=COLORS["surface"])
            txt_box.pack(side="left", fill="x", expand=True)
            tk.Label(
                txt_box, text=name, bg=COLORS["surface"], fg=COLORS["fg"],
                font=(FONT_UI, 8, "bold"), anchor="w",
            ).pack(fill="x")
            if entry is not None:
                sub = entry.note or (entry.aliases[0] if entry.aliases else "")
                if not sub and entry.chapter_name and entry.chapter_name != name:
                    sub = entry.chapter_name
                if sub and sub != name:
                    tk.Label(
                        txt_box, text=sub, bg=COLORS["surface"], fg=COLORS["muted"],
                        font=(FONT_UI, 7), anchor="w",
                    ).pack(fill="x")

    def _pick_boss_from_catalog(self) -> None:
        bosses: list[str] = self.config.get("boss_refresh_list", []) or []
        existing_qids: set[str] = set()
        for raw in bosses:
            ent = self.engine.raid_db.find_for_boss_entry(raw)
            if ent is not None:
                existing_qids.add(ent.quest_id)
        open_raid_picker(
            self.root,
            self.engine.raid_db,
            self.engine.image_cache,
            title="从副本库选择进场刷新 Boss",
            multi_select=True,
            existing_qids=existing_qids,
            scale=self._scale,
            on_confirm=self._on_boss_picked_from_catalog,
        )

    def _on_boss_picked_from_catalog(self, entries) -> None:
        bosses: list[str] = self.config.get("boss_refresh_list", []) or []
        added: list[str] = []
        for e in entries:
            val = e.primary_boss_name or e.chapter_name or f"qid:{e.quest_id}"
            qid_tag = f"qid:{e.quest_id}"
            if val in bosses or qid_tag in bosses:
                continue
            bosses.append(val)
            added.append(val)
        if not added:
            self.boss_capture_hint.configure(text="所选副本均已在名单中", fg=COLORS["yellow"])
            return
        self.config.set("boss_refresh_list", bosses)
        self.boss_capture_hint.configure(
            text=f"已从副本库添加 {len(added)} 项：{added[0]}" + (" 等" if len(added) > 1 else ""),
            fg=COLORS["green_fg"],
        )
        self._render_boss_list()

    def _add_boss_name(self, explicit_name: str | None = None) -> None:
        name = (explicit_name if explicit_name is not None else self._boss_input_var.get()).strip()
        if not name:
            return
        bosses: list[str] = self.config.get("boss_refresh_list", []) or []
        if name in bosses:
            self.boss_capture_hint.configure(text=f"已在名单中：{name}", fg=COLORS["yellow"])
            return
        bosses.append(name)
        self.config.set("boss_refresh_list", bosses)
        if explicit_name is None:
            self._boss_input_var.set("")
        self.boss_capture_hint.configure(text=f"已添加：{name}", fg=COLORS["green_fg"])
        self._render_boss_list()

    def _remove_boss_name(self, idx: int) -> None:
        bosses: list[str] = self.config.get("boss_refresh_list", []) or []
        if 0 <= idx < len(bosses):
            removed = bosses.pop(idx)
            self.config.set("boss_refresh_list", bosses)
            self.boss_capture_hint.configure(text=f"已删除：{removed}", fg=COLORS["muted"])
            self._render_boss_list()

    def _capture_and_add_boss(self) -> None:
        ok, res = self.engine.boss_refresh.capture_current_boss_name()
        if not ok:
            self.boss_capture_hint.configure(text=res, fg=COLORS["red_fg"])
            return
        self._boss_input_var.set(res)
        self._add_boss_name(res)

    # ---------------- 特定技能刷新交互 ----------------

    def _toggle_skill_recording(self) -> None:
        sr = self.engine.skill_refresh
        if sr.is_recording:
            sr.stop_recording("已取消录制")
        else:
            sr.start_recording()

    def _apply_skill_icon_async(self, target_lbl: tk.Label, aid: str, png_path: Path, icon_px: int) -> None:
        def _apply() -> None:
            if not self._running:
                return
            try:
                if not target_lbl.winfo_exists():
                    return
                photo = self._skill_photo_refs.get(aid)
                if photo is None:
                    photo = tk.PhotoImage(file=str(png_path))
                    self._skill_photo_refs[aid] = photo
                target_lbl.configure(image=photo, text="", width=icon_px, height=icon_px)
            except tk.TclError:
                pass

        try:
            self.root.after(0, _apply)
        except Exception:  # noqa: BLE001
            pass

    def _render_skill_list(self) -> None:
        for w in self.skill_list_frame.winfo_children():
            w.destroy()
        skills: list[dict] = self.config.get("skill_refresh_list", []) or []
        if not skills:
            tk.Label(
                self.skill_list_frame,
                text="暂无已录制技能，点击上方「开始录制技能」后进战斗释放目标技能即可自动添加。",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w", pady=self._s(6),
            ).pack(fill="x")
            return

        icon_px = self._s(26)
        cols = 1 if self._is_compact else 2
        self.skill_list_frame.columnconfigure(0, weight=1, uniform="skill_col")
        self.skill_list_frame.columnconfigure(1, weight=1 if cols > 1 else 0, uniform="skill_col" if cols > 1 else "")
        gap = self._s(6)
        for idx, item in enumerate(skills):
            aid = str(item.get("ability_id") or "")
            icon_id = str(item.get("icon_id") or "")
            note = str(item.get("note") or item.get("name") or aid)
            enabled = bool(item.get("enabled", True))
            r, c = divmod(idx, cols)

            cell = tk.Frame(
                self.skill_list_frame, bg=COLORS["surface"], padx=self._s(6), pady=self._s(3),
                highlightthickness=1, highlightbackground=COLORS["border"],
            )
            cell.grid(row=r, column=c, sticky="ew", padx=(0, gap) if (cols > 1 and c == 0) else (0, 0), pady=2)

            # 独立开关
            tb = ToggleButton(
                cell,
                value=enabled,
                on_toggle=lambda v, i=idx: self._toggle_skill_item(i, v),
                width=4,
                font=(FONT_UI, 8, "bold"),
            )
            tb.pack(side="left", padx=(0, self._s(5)))

            # 真实技能图标（单格异步原地回填，绝不重绘整表或抢走输入框焦点）
            ico_lbl = tk.Label(cell, bg=COLORS["card_alt"], fg=COLORS["muted"], font=(FONT_MONO, 7))
            png_path = None
            if icon_id:
                png_path = self.engine.image_cache.get_ability_png(
                    icon_id,
                    size=(icon_px, icon_px),
                    on_ready=lambda p, lbl=ico_lbl, a=aid, px=icon_px: self._apply_skill_icon_async(lbl, a, p, px),
                )
            if png_path is not None:
                try:
                    photo = self._skill_photo_refs.get(aid) or tk.PhotoImage(file=str(png_path))
                    self._skill_photo_refs[aid] = photo
                    ico_lbl.configure(image=photo, width=icon_px, height=icon_px)
                except tk.TclError:
                    ico_lbl.configure(text="技", width=3)
            else:
                ico_lbl.configure(text="技", width=3)
            ico_lbl.pack(side="left", padx=(0, self._s(5)))

            # 自定义备注输入（失焦/回车自动保存）
            nv = tk.StringVar(value=note)
            ent = tk.Entry(cell, textvariable=nv, width=8, font=(FONT_UI, 8))
            style_entry(ent)
            ent.pack(side="left", fill="x", expand=True, ipady=self._s(2), padx=(0, self._s(4)))

            def _save_note(event=None, i=idx, var=nv) -> None:
                self._update_skill_note(i, var.get())
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.root.focus_set()

            ent.bind("<FocusOut>", _save_note)
            ent.bind("<Return>", _save_note)

            tk.Label(
                cell, text=f"#{aid}", bg=COLORS["surface"], fg=COLORS["muted"],
                font=(FONT_MONO, 7),
            ).pack(side="left", padx=(0, self._s(3)))

            del_btn = tk.Label(
                cell, text="×", bg=COLORS["surface"], fg=COLORS["muted"],
                font=(FONT_UI, 10, "bold"), cursor="hand2", padx=self._s(3),
            )
            del_btn.pack(side="right")
            del_btn.bind("<Button-1>", lambda _e, i=idx: self._delete_skill_item(i))
            del_btn.bind("<Enter>", lambda _e, b=del_btn: b.configure(fg=COLORS["red_fg"]))
            del_btn.bind("<Leave>", lambda _e, b=del_btn: b.configure(fg=COLORS["muted"]))

    def _toggle_skill_item(self, idx: int, val: bool) -> None:
        skills: list[dict] = self.config.get("skill_refresh_list", []) or []
        if 0 <= idx < len(skills):
            skills[idx]["enabled"] = bool(val)
            self.config.set("skill_refresh_list", skills)

    def _update_skill_note(self, idx: int, new_note: str) -> None:
        skills: list[dict] = self.config.get("skill_refresh_list", []) or []
        if 0 <= idx < len(skills):
            cleaned = new_note.strip() or skills[idx].get("name") or skills[idx].get("ability_id") or ""
            if skills[idx].get("note") != cleaned:
                skills[idx]["note"] = cleaned
                self.config.set("skill_refresh_list", skills)

    def _delete_skill_item(self, idx: int) -> None:
        skills: list[dict] = self.config.get("skill_refresh_list", []) or []
        if 0 <= idx < len(skills):
            removed = skills.pop(idx)
            self.config.set("skill_refresh_list", skills)
            self.skill_rec_hint.configure(
                text=f"已删除技能：{removed.get('note') or removed.get('ability_id')}",
                fg=COLORS["muted"],
            )
            self._render_skill_list()

    # ==========================================================================
    # Tab 3: 河道自动加入（AutoJoin）
    # ==========================================================================

    def _build_autojoin_panel(self, parent: tk.Misc) -> tk.Frame:
        frame = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        sf = ScrollableFrame(frame, bg=COLORS["bg"])
        sf.pack(fill="both", expand=True)
        inner = sf.inner

        # ---- 1. 2×2 开关矩阵 + 可折叠说明 + 统计 ----
        sw_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        sw_card.pack(fill="x", pady=(0, self._s(10)))

        sw_grid = tk.Frame(sw_card, bg=COLORS["card"])
        sw_grid.pack(fill="x", pady=(0, self._s(4)))
        sw_grid.columnconfigure(0, weight=1, uniform="aj_sw")
        sw_grid.columnconfigure(1, weight=1, uniform="aj_sw")
        self._aj_sw_grid = sw_grid
        self._aj_sw_cells: list[tk.Frame] = []

        sw_defs = [
            ("河道自动加入 · 总开关", "autojoin_enabled", "aj_enabled_toggle"),
            ("悬浮条显示「河道加入」", "autojoin_visible", "aj_visible_toggle"),
            ("自动回归河道", "autojoin_auto_return", "aj_autoreturn_toggle"),
            ("河道速刷模式", "autojoin_fast_refresh", "aj_fast_refresh_toggle"),
        ]
        gap = self._s(8)
        for idx, (title, key, attr) in enumerate(sw_defs):
            r, c = divmod(idx, 2)
            cell = tk.Frame(
                sw_grid, bg=COLORS["surface"], padx=self._s(9), pady=self._s(6),
                highlightthickness=1, highlightbackground=COLORS["border"],
            )
            cell.grid(row=r, column=c, sticky="ew", padx=(0, gap) if c == 0 else (0, 0), pady=self._s(2))
            self._aj_sw_cells.append(cell)
            btn = ToggleButton(
                cell, value=bool(self.config.get(key, False)),
                on_toggle=lambda v, k=key: self.config.set(k, v),
                width=4,
            )
            btn.pack(side="right")
            tk.Label(cell, text=title, bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w").pack(side="left", fill="x", expand=True)
            setattr(self, attr, btn)

        self._aj_note_expanded = False
        self._aj_note_toggle_lbl = tk.Label(
            sw_card, text="受控项说明 ▸", bg=COLORS["card"], fg=COLORS["muted"],
            font=(FONT_UI, 8), anchor="w", cursor="hand2",
        )
        self._aj_note_toggle_lbl.pack(fill="x", pady=(self._s(2), self._s(4)))
        self._aj_note_box = tk.Label(
            sw_card,
            text=(
                "受控项：战斗胜利/后台收菜确认回河道 / 团灭回河道 / 战斗无心跳回河道 / 归属结算页回河道 / 选人页满员与エラー。\n"
                "不受控（总开关开即生效）：选人页「副本已结束」回河道 / 処理待機刷新 / 河道原地BP补豆 / 堵车超时 / 战斗页エラー / 验证码打断。"
            ),
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), justify="left", anchor="w", wraplength=self._s(620),
        )
        self._aj_note_toggle_lbl.bind("<Button-1>", self._toggle_aj_note)

        self.aj_stats_lbl = tk.Label(
            sw_card, text="统计：抢入 0 | 回河道 0 | 速刷刷新 0 | 定制刷新 0 | 定制撤退 0 | 补豆 0 | 兜底 0",
            bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 9), anchor="w",
        )
        self.aj_stats_lbl.pack(fill="x")

        self.aj_live_lbl = tk.Label(
            sw_card, text="当前场：暂无进行中的河道战斗",
            bg=COLORS["card"], fg=COLORS["accent_text"], font=(FONT_MONO, 8), anchor="w",
        )
        self.aj_live_lbl.pack(fill="x", pady=(self._s(4), 0))

        # 河道堵车插播自动自发联动快捷条
        jam_ah_bar = tk.Frame(
            sw_card, bg=COLORS["surface"], padx=self._s(9), pady=self._s(5),
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        jam_ah_bar.pack(fill="x", pady=(self._s(6), 0))
        self.aj_jam_status_lbl = tk.Label(
            jam_ah_bar, text="堵车自动自发：0/3 次（10分钟内）",
            bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 8, "bold"),
        )
        self.aj_jam_status_lbl.pack(side="left")
        self._mk_btn(jam_ah_bar, "自发清单 ▸", "ghost", lambda: self._switch_tab("autohost")).pack(side="right", padx=(self._s(6), 0))
        self.aj_jam_autohost_toggle = ToggleButton(
            jam_ah_bar,
            value=bool(self.config.get("autohost_jam_trigger_enabled", False)),
            on_toggle=lambda v: self.config.set("autohost_jam_trigger_enabled", bool(v)),
            width=4,
        )
        self.aj_jam_autohost_toggle.pack(side="right")

        # 河道修车模式（与堵车自动自发互斥）
        jam_repair_bar = tk.Frame(
            sw_card, bg=COLORS["surface"], padx=self._s(9), pady=self._s(5),
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        jam_repair_bar.pack(fill="x", pady=(self._s(4), 0))
        self.aj_repair_status_lbl = tk.Label(
            jam_repair_bar, text="河道修车模式",
            bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 8, "bold"),
        )
        self.aj_repair_status_lbl.pack(side="left")
        self.aj_repair_toggle = ToggleButton(
            jam_repair_bar,
            value=bool(self.config.get("autojoin_repair_mode", False)),
            on_toggle=lambda v: self.config.set("autojoin_repair_mode", bool(v)),
            width=4,
        )
        self.aj_repair_toggle.pack(side="right")

        # ---- 2. 副本筛选与定制化刷新配置卡（闭区间 HP + Q召/技能刷新/回合/贡献） ----
        raid_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        raid_card.pack(fill="x", pady=(0, self._s(10)))

        rhdr = tk.Frame(raid_card, bg=COLORS["card"])
        rhdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(rhdr, text="副本筛选与定制化刷新",
                 bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 10, "bold")).pack(side="left")

        self._aj_edit_idx: int = -1
        self.aj_raid_list_frame = tk.Frame(raid_card, bg=COLORS["card"])
        self.aj_raid_list_frame.pack(fill="x", pady=(0, self._s(8)))
        self._render_aj_raid_list()

        # 新增 / 编辑表单行 1：副本名 + HP 闭区间 + 人数上限
        frow = tk.Frame(raid_card, bg=COLORS["card"])
        frow.pack(fill="x", pady=(0, self._s(6)))
        self._aj_name_var = tk.StringVar()
        self._aj_hpmin_var = tk.StringVar(value="0")
        self._aj_hpmax_var = tk.StringVar(value="100")
        self._aj_players_var = tk.StringVar(value="18")

        ent_name = tk.Entry(frow, textvariable=self._aj_name_var, font=(FONT_UI, 9))
        style_entry(ent_name)
        ent_name.pack(side="left", fill="x", expand=True, ipady=self._s(3), padx=(0, self._s(4)))
        ent_name.bind("<Return>", lambda _e: self._submit_aj_raid())

        for lbl, var, w in (("HP", self._aj_hpmin_var, 4), ("~", self._aj_hpmax_var, 4), ("<", self._aj_players_var, 3)):
            tk.Label(frow, text=lbl, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
            e_num = tk.Entry(frow, textvariable=var, width=w, justify="right", font=(FONT_MONO, 9))
            style_entry(e_num)
            e_num.pack(side="left", padx=(self._s(2), self._s(4)), ipady=self._s(3))

        self.aj_add_btn = self._mk_btn(frow, "添加", "primary", self._submit_aj_raid)
        self.aj_add_btn.pack(side="left")
        self.aj_cancel_btn = self._mk_btn(frow, "取消", "secondary", self._cancel_aj_edit)

        # 新增 / 编辑表单行 2：定制化刷新（窄窗自动换行）
        crow = tk.Frame(raid_card, bg=COLORS["card"])
        crow.pack(fill="x", pady=(0, self._s(6)))
        self._aj_crow1 = crow
        self._aj_crow2 = tk.Frame(raid_card, bg=COLORS["card"])
        self._aj_summon_ref_val: bool = False
        self._aj_skref_var = tk.StringVar(value="0")
        self._aj_turns_var = tk.StringVar(value="0")
        self._aj_honor_wan_var = tk.StringVar(value="0")

        tk.Label(crow, text="定制刷新：", bg=COLORS["card"], fg=COLORS["accent_text"], font=(FONT_UI, 8, "bold")).pack(side="left")
        tk.Label(crow, text="Q召刷", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left", padx=(self._s(2), self._s(3)))
        self.aj_summon_ref_toggle = ToggleButton(
            crow,
            value=False,
            on_toggle=lambda v: setattr(self, "_aj_summon_ref_val", bool(v)),
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.aj_summon_ref_toggle.pack(side="left", padx=(0, self._s(8)))

        for lbl, var, unit, w in (
            ("技刷前", self._aj_skref_var, "次", 3),
            ("撤退", self._aj_turns_var, "T", 3),
        ):
            tk.Label(crow, text=lbl, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
            ent_c = tk.Entry(crow, textvariable=var, width=w, justify="right", font=(FONT_MONO, 9))
            style_entry(ent_c)
            ent_c.pack(side="left", padx=(self._s(2), self._s(2)), ipady=self._s(3))
            ent_c.bind("<Return>", lambda _e: self._submit_aj_raid())
            tk.Label(crow, text=unit, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(
                side="left", padx=(0, self._s(8))
            )

        self._aj_honor_grp = tk.Frame(raid_card, bg=COLORS["card"])
        self._aj_honor_grp.pack(in_=crow, side="left")
        tk.Label(self._aj_honor_grp, text="最低贡献", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        ent_h = tk.Entry(self._aj_honor_grp, textvariable=self._aj_honor_wan_var, width=6, justify="right", font=(FONT_MONO, 9))
        style_entry(ent_h)
        ent_h.pack(side="left", padx=(self._s(2), self._s(2)), ipady=self._s(3))
        ent_h.bind("<Return>", lambda _e: self._submit_aj_raid())
        tk.Label(self._aj_honor_grp, text="万", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")

        # 一键抓取 chapterName 行 + 从副本库选择
        cap_row = tk.Frame(raid_card, bg=COLORS["card"])
        cap_row.pack(fill="x")
        self._mk_btn(cap_row, "一键抓取当前 chapterName", "teal", self._capture_aj_chapter).pack(side="left")
        self._mk_btn(cap_row, "从副本库选择", "blue", self._pick_aj_from_catalog).pack(
            side="left", padx=(self._s(6), 0)
        )
        self.aj_fetch_hint = tk.Label(cap_row, text="", bg=COLORS["card"], fg=COLORS["green_fg"], font=(FONT_UI, 8), anchor="w")
        self.aj_fetch_hint.pack(side="left", padx=(self._s(8), 0), fill="x", expand=True)

        # ---- 3. Slot 1~4 自动刷新 ----
        slot_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        slot_card.pack(fill="x", pady=(0, self._s(10)))
        tk.Label(slot_card, text="Slot 自动刷新",
                 bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w").pack(fill="x", pady=(0, self._s(6)))
        srow = tk.Frame(slot_card, bg=COLORS["card"])
        srow.pack(fill="x")
        self._aj_slot_btns: dict[str, ToggleButton] = {}
        slot_cfg: dict[str, bool] = self.config.get("autojoin_slot_refresh", {}) or {}
        for i in range(1, 5):
            sk = f"slot{i}"
            tk.Label(srow, text=f"Slot{i}", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
            b = ToggleButton(
                srow,
                value=bool(slot_cfg.get(sk, False)),
                on_toggle=lambda v, key=sk: self._toggle_aj_slot(key, v),
                width=4,
            )
            b.pack(side="left", padx=(self._s(4), self._s(10)))
            self._aj_slot_btns[sk] = b

        # ---- 4. 直前缓冲 ----
        lo_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        lo_card.pack(fill="x", pady=(0, self._s(10)))

        lo_top = tk.Frame(lo_card, bg=COLORS["card"])
        lo_top.pack(fill="x", pady=(0, self._s(5)))
        tk.Label(
            lo_top, text="直前缓冲",
            bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"),
        ).pack(side="left")
        self.aj_lockout_toggle = ToggleButton(
            lo_top,
            value=bool(self.config.get("aj_lockout_buffer_enabled", True)),
            on_toggle=lambda v: self.config.set("aj_lockout_buffer_enabled", v),
            width=4,
        )
        self.aj_lockout_toggle.pack(side="right")

        self._aj_param_vars: dict[str, tk.StringVar] = {}
        lo_row = tk.Frame(lo_card, bg=COLORS["card"])
        lo_row.pack(fill="x")
        for pkey, plbl, unit in (
            ("aj_lockout_transition_sec", "转场抵扣", "s"),
            ("aj_lockout_allow_sec", "允许吃直前", "s"),
        ):
            tk.Label(lo_row, text=plbl, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
            sv = tk.StringVar(value=str(self.config.get(pkey, 0)))
            self._aj_param_vars[pkey] = sv
            ent = tk.Entry(lo_row, textvariable=sv, width=6, justify="right", font=(FONT_MONO, 9))
            style_entry(ent)
            ent.pack(side="left", padx=(self._s(4), self._s(2)), ipady=self._s(3))

            def _save_lo_p(event=None, k=pkey, var=sv) -> None:
                saved = self.config.set(k, var.get().strip())
                var.set(str(saved))
                sw = self._setting_widgets.get(k)
                if isinstance(sw, tk.StringVar):
                    sw.set(str(saved))
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.root.focus_set()

            ent.bind("<FocusOut>", _save_lo_p)
            ent.bind("<Return>", _save_lo_p)
            tk.Label(lo_row, text=unit, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(
                side="left", padx=(0, self._s(14))
            )

        # ---- 5. 关键定时与兜底超时快捷配置 ----
        tm_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        tm_card.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(tm_card, text="河道关键时序与兜底",
                 bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w").pack(fill="x", pady=(0, self._s(6)))

        quick_params = [
            ("aj_scan_min", "扫描下限", "ms"),
            ("aj_scan_max", "扫描上限", "ms"),
            ("aj_refresh_base", "刷新基础", "ms"),
            ("aj_bp_refill_threshold", "原地补豆BP≤", ""),
            ("aj_traffic_jam_timeout_s", "堵车超时", "s"),
            ("aj_cycle_raid_timeout", "战斗无心跳", "s"),
        ]
        tm_grid = tk.Frame(tm_card, bg=COLORS["card"])
        tm_grid.pack(fill="x")
        self._aj_tm_groups: list[tk.Frame] = []
        for idx, (pkey, plbl, unit) in enumerate(quick_params):
            grp = tk.Frame(tm_grid, bg=COLORS["card"])
            r, c = divmod(idx, 3)
            grp.grid(row=r, column=c, sticky="w", padx=(0, self._s(12)), pady=(0, self._s(4)))
            self._aj_tm_groups.append(grp)
            tk.Label(grp, text=plbl, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
            sv = tk.StringVar(value=str(self.config.get(pkey, 0)))
            self._aj_param_vars[pkey] = sv
            ent = tk.Entry(grp, textvariable=sv, width=6, justify="right", font=(FONT_MONO, 9))
            style_entry(ent)
            ent.pack(side="left", padx=(self._s(4), self._s(2)), ipady=self._s(3))

            def _save_ajp(event=None, k=pkey, var=sv) -> None:
                saved = self.config.set(k, var.get().strip())
                var.set(str(saved))
                sw = self._setting_widgets.get(k)
                if isinstance(sw, tk.StringVar):
                    sw.set(str(saved))
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.root.focus_set()

            ent.bind("<FocusOut>", _save_ajp)
            ent.bind("<Return>", _save_ajp)
            if unit:
                tk.Label(grp, text=unit, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")

        return frame

    def _toggle_aj_note(self, _e=None) -> None:
        self._aj_note_expanded = not self._aj_note_expanded
        if self._aj_note_expanded:
            self._aj_note_toggle_lbl.configure(text="受控项说明 ▾", fg=COLORS["accent_text"])
            self._aj_note_box.pack(fill="x", after=self._aj_note_toggle_lbl, pady=(0, self._s(5)))
        else:
            self._aj_note_toggle_lbl.configure(text="受控项说明 ▸", fg=COLORS["muted"])
            self._aj_note_box.pack_forget()

    def _resolve_aj_catalog_entry(self, cfg: dict):
        qid = str(cfg.get("questId") or "").strip()
        if qid:
            hit = self.engine.raid_db.get(qid)
            if hit is not None:
                return hit
        cname = str(cfg.get("name") or "").strip()
        if cname:
            hit = self.engine.raid_db.find_by_chapter_name(cname)
            if hit is not None:
                return hit
            return self.engine.raid_db.find_by_boss_name(cname)
        return None

    def _aj_list_display_sig(self) -> tuple:
        """仅包含河道副本清单真实展示内容与关联元数据，杜绝无关 raid_db 变动引发整块重绘。"""
        raids: list[dict] = self.config.get("autojoin_raid_configs", []) or []
        out = []
        for cfg in raids:
            entry = self._resolve_aj_catalog_entry(cfg)
            out.append((
                str(cfg.get("name") or ""),
                str(cfg.get("questId") or ""),
                bool(cfg.get("enabled", True)),
                int(cfg.get("hpMin", 0) or 0),
                int(cfg.get("hpMax", 100) or 100),
                int(cfg.get("maxPlayers", 30) or 30),
                bool(cfg.get("summonRefresh", False)),
                int(cfg.get("skillRefreshCount", 0) or 0),
                int(cfg.get("retreatTurns", 0) or 0),
                int(cfg.get("minHonor", 0) or 0),
                entry.quest_id if entry is not None else "",
                entry.quest_thumb if entry is not None else "",
                ("" if entry.quest_thumb else entry.boss_img_id) if entry is not None else "",
                entry.note if entry is not None else "",
                (entry.aliases[0] if entry.aliases else "") if entry is not None else "",
            ))
        return tuple(out)

    def _sync_aj_edit_highlight_inplace(self) -> None:
        """编辑态切换仅原地修改对应行背景与边框，绝不销毁重建整个清单。"""
        for idx, ref in enumerate(self._aj_row_refs):
            is_editing = idx == self._aj_edit_idx
            bg = COLORS["accent_soft"] if is_editing else COLORS["surface"]
            bd = COLORS["accent"] if is_editing else COLORS["border"]
            row = ref.get("row")
            if isinstance(row, tk.Frame) and row.winfo_exists():
                row.configure(bg=bg, highlightbackground=bd)
            for w in ref.get("bg_widgets") or ():
                try:
                    if w.winfo_exists():
                        w.configure(bg=bg)
                except tk.TclError:
                    pass

    def _render_aj_raid_list(self) -> None:
        self._last_aj_list_sig = self._aj_list_display_sig()
        for w in self.aj_raid_list_frame.winfo_children():
            w.destroy()
        self._aj_row_refs.clear()
        raids: list[dict] = self.config.get("autojoin_raid_configs", []) or []
        if not raids:
            tk.Label(self.aj_raid_list_frame, text="暂无副本配置，请添加、抓取 chapterName 或「从副本库选择」",
                     bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(6)).pack(fill="x")
            return
        thumb_w = self._s(48)
        thumb_h = self._s(34)
        for idx, cfg in enumerate(raids):
            is_editing = idx == self._aj_edit_idx
            bg = COLORS["accent_soft"] if is_editing else COLORS["surface"]
            bd = COLORS["accent"] if is_editing else COLORS["border"]
            row = tk.Frame(
                self.aj_raid_list_frame, bg=bg, padx=self._s(8), pady=self._s(6),
                highlightthickness=1, highlightbackground=bd,
            )
            row.pack(fill="x", pady=2)

            tb = ToggleButton(
                row,
                value=bool(cfg.get("enabled", True)),
                on_toggle=lambda v, i=idx: self._toggle_aj_raid(i, v),
                width=4,
                font=(FONT_UI, 8, "bold"),
            )
            tb.pack(side="left", padx=(0, self._s(8)))

            bg_widgets: list[tk.Misc] = [tb]
            clickable_widgets: list[tk.Misc] = []

            del_btn = tk.Label(row, text="×", bg=bg, fg=COLORS["muted"], font=(FONT_UI, 11, "bold"),
                               cursor="hand2", padx=self._s(6))
            del_btn.pack(side="right")
            del_btn.bind("<Button-1>", lambda _e, i=idx: self._delete_aj_raid(i))
            del_btn.bind("<Enter>", lambda _e, b=del_btn: b.configure(fg=COLORS["red_fg"]))
            del_btn.bind("<Leave>", lambda _e, b=del_btn: b.configure(fg=COLORS["muted"]))
            bg_widgets.append(del_btn)

            entry = self._resolve_aj_catalog_entry(cfg)
            if entry is not None and (entry.quest_thumb or entry.boss_img_id):
                iw = thumb_w if entry.quest_thumb else thumb_h
                ico_box = tk.Frame(row, bg=bg, width=iw, height=thumb_h, cursor="hand2")
                ico_box.pack(side="left", padx=(0, self._s(8)))
                ico_box.pack_propagate(False)
                ico_lbl = tk.Label(ico_box, bg=bg, cursor="hand2")
                ico_lbl.place(relx=0.5, rely=0.5, anchor="center")
                self._bind_raid_thumb_label(
                    entry, ico_lbl, (iw, thumb_h), self._aj_photo_refs, "aj"
                )
                bg_widgets.extend([ico_box, ico_lbl])
                clickable_widgets.extend([ico_box, ico_lbl])

            info_box = tk.Frame(row, bg=bg, cursor="hand2")
            info_box.pack(side="left", fill="x", expand=True)
            title_line = tk.Frame(info_box, bg=bg, cursor="hand2")
            title_line.pack(fill="x")
            raw_name = str(cfg.get("name", ""))
            nm = tk.Label(title_line, text=raw_name, bg=bg, fg=COLORS["fg"],
                          font=(FONT_UI, 9, "bold"), anchor="w", cursor="hand2")
            nm.pack(side="left")
            bg_widgets.extend([info_box, title_line, nm])
            clickable_widgets.extend([info_box, title_line, nm])

            if entry is not None:
                sub = entry.note or (entry.aliases[0] if entry.aliases else "")
                if sub and sub != raw_name:
                    sub_lbl = tk.Label(
                        title_line, text=f"({sub})", bg=bg, fg=COLORS["accent_text"],
                        font=(FONT_UI, 8), anchor="w", cursor="hand2",
                    )
                    sub_lbl.pack(side="left", padx=(self._s(6), 0))
                    bg_widgets.append(sub_lbl)
                    clickable_widgets.append(sub_lbl)

            tags_row = tk.Frame(info_box, bg=bg, cursor="hand2")
            tags_row.pack(fill="x", pady=(self._s(2), 0))
            bg_widgets.append(tags_row)
            tag_specs: list[tuple[str, str, str]] = [
                (f"HP {cfg.get('hpMin', 0)}~{cfg.get('hpMax', 100)}%", COLORS["card_alt"], COLORS["fg_sub"]),
                (f"<{cfg.get('maxPlayers', 30)}人", COLORS["card_alt"], COLORS["fg_sub"]),
            ]
            if cfg.get("summonRefresh"):
                tag_specs.append(("Q召刷", COLORS["accent_soft"], COLORS["accent_text"]))
            sk_cnt = int(cfg.get("skillRefreshCount", 0) or 0)
            if sk_cnt > 0:
                tag_specs.append((f"技刷{sk_cnt}次", COLORS["cyan_soft"], COLORS["cyan_fg"]))
            rt = int(cfg.get("retreatTurns", 0) or 0)
            if rt > 0:
                tag_specs.append((f"{rt}T撤", COLORS["yellow_soft"], COLORS["yellow_fg"]))
            mh = int(cfg.get("minHonor", 0) or 0)
            if mh > 0:
                mh_wan = mh / 10000.0
                mh_str = f"{int(mh_wan)}" if abs(mh_wan - round(mh_wan)) < 1e-6 else f"{mh_wan:.1f}"
                tag_specs.append((f"≥{mh_str}万", COLORS["yellow_soft"], COLORS["yellow_fg"]))

            clickable_widgets.append(tags_row)
            for txt, tbg, tfg in tag_specs:
                tag_lbl = tk.Label(
                    tags_row, text=txt, bg=tbg, fg=tfg,
                    font=(FONT_MONO, 7), padx=self._s(5), pady=1, cursor="hand2",
                )
                tag_lbl.pack(side="left", padx=(0, self._s(4)))
                clickable_widgets.append(tag_lbl)

            for w in clickable_widgets:
                w.bind("<Button-1>", lambda _e, i=idx: self._enter_aj_edit(i))

            self._aj_row_refs.append({"row": row, "bg_widgets": bg_widgets})

    def _toggle_aj_raid(self, idx: int, val: bool) -> None:
        raids = self.config.get("autojoin_raid_configs", []) or []
        if 0 <= idx < len(raids):
            raids[idx]["enabled"] = bool(val)
            self.config.set("autojoin_raid_configs", raids)
            self._last_aj_list_sig = self._aj_list_display_sig()

    def _enter_aj_edit(self, idx: int) -> None:
        raids = self.config.get("autojoin_raid_configs", []) or []
        if not (0 <= idx < len(raids)):
            return
        self._aj_edit_idx = idx
        c = raids[idx]
        self._aj_pending_quest_id = str(c.get("questId") or "")
        self._aj_name_var.set(str(c.get("name", "")))
        self._aj_hpmin_var.set(str(c.get("hpMin", 0)))
        self._aj_hpmax_var.set(str(c.get("hpMax", 100)))
        self._aj_players_var.set(str(c.get("maxPlayers", 30)))
        self._aj_summon_ref_val = bool(c.get("summonRefresh", False))
        self.aj_summon_ref_toggle.set_value(self._aj_summon_ref_val)
        self._aj_skref_var.set(str(int(c.get("skillRefreshCount", 0) or 0)))
        self._aj_turns_var.set(str(int(c.get("retreatTurns", 0) or 0)))
        mh = int(c.get("minHonor", 0) or 0)
        if mh <= 0:
            self._aj_honor_wan_var.set("0")
        else:
            mh_wan = mh / 10000.0
            self._aj_honor_wan_var.set(f"{int(round(mh_wan))}" if abs(mh_wan - round(mh_wan)) < 1e-6 else f"{mh_wan:.2f}".rstrip("0").rstrip("."))
        self.aj_add_btn.configure(text="保存")
        self.aj_cancel_btn.pack(side="left", padx=(self._s(4), 0))
        self._sync_aj_edit_highlight_inplace()

    def _cancel_aj_edit(self, *, rerender: bool = False) -> None:
        self._aj_edit_idx = -1
        self._aj_pending_quest_id = ""
        self._aj_name_var.set("")
        self._aj_hpmin_var.set("0")
        self._aj_hpmax_var.set("100")
        self._aj_players_var.set("18")
        self._aj_summon_ref_val = False
        self.aj_summon_ref_toggle.set_value(False)
        self._aj_skref_var.set("0")
        self._aj_turns_var.set("0")
        self._aj_honor_wan_var.set("0")
        self.aj_add_btn.configure(text="添加")
        self.aj_cancel_btn.pack_forget()
        if rerender:
            self._render_aj_raid_list()
        else:
            self._sync_aj_edit_highlight_inplace()

    def _submit_aj_raid(self) -> None:
        name = self._aj_name_var.get().strip()
        if not name:
            return
        try:
            hp_min = int(self._aj_hpmin_var.get().strip() or "0")
        except ValueError:
            hp_min = 0
        try:
            hp_max = int(self._aj_hpmax_var.get().strip() or "100")
        except ValueError:
            hp_max = 100
        try:
            players = int(self._aj_players_var.get().strip() or "30")
        except ValueError:
            players = 30
        try:
            sk_cnt = max(0, int(float(self._aj_skref_var.get().strip() or "0")))
        except ValueError:
            sk_cnt = 0
        try:
            ret_turns = max(0, int(float(self._aj_turns_var.get().strip() or "0")))
        except ValueError:
            ret_turns = 0
        try:
            honor_raw_txt = self._aj_honor_wan_var.get().strip().lower().rstrip("w万") or "0"
            min_honor = max(0, int(round(float(honor_raw_txt) * 10000.0)))
        except ValueError:
            min_honor = 0

        custom_fields = {
            "summonRefresh": bool(self._aj_summon_ref_val),
            "skillRefreshCount": sk_cnt,
            "retreatTurns": ret_turns,
            "minHonor": min_honor,
        }

        resolved_qid = self._aj_pending_quest_id.strip()
        if not resolved_qid:
            cat_hit = self.engine.raid_db.find_by_chapter_name(name) or self.engine.raid_db.find_by_boss_name(name)
            if cat_hit is not None:
                resolved_qid = cat_hit.quest_id

        raids = self.config.get("autojoin_raid_configs", []) or []
        if 0 <= self._aj_edit_idx < len(raids):
            upd = {
                "name": name, "hpMin": hp_min, "hpMax": hp_max, "maxPlayers": players,
                **custom_fields,
            }
            if resolved_qid and not raids[self._aj_edit_idx].get("questId"):
                upd["questId"] = resolved_qid
            raids[self._aj_edit_idx].update(upd)
            self.config.set("autojoin_raid_configs", raids)
            self._cancel_aj_edit(rerender=True)
            self.aj_fetch_hint.configure(text=f"已更新：{name}", fg=COLORS["green_fg"])
            return

        if any(r.get("name") == name for r in raids):
            self.aj_fetch_hint.configure(text=f"已存在同名配置：{name}", fg=COLORS["yellow"])
            return
        raids.append({
            "name": name, "hpMin": hp_min, "hpMax": hp_max, "maxPlayers": players,
            "enabled": True, "questId": resolved_qid, **custom_fields,
        })
        self.config.set("autojoin_raid_configs", raids)
        self._cancel_aj_edit(rerender=True)
        self.aj_fetch_hint.configure(text=f"已添加：{name}", fg=COLORS["green_fg"])

    def _delete_aj_raid(self, idx: int) -> None:
        raids = self.config.get("autojoin_raid_configs", []) or []
        if 0 <= idx < len(raids):
            removed = raids.pop(idx)
            self.config.set("autojoin_raid_configs", raids)
            if self._aj_edit_idx == idx:
                self._cancel_aj_edit(rerender=True)
            else:
                if self._aj_edit_idx > idx:
                    self._aj_edit_idx -= 1
                self._render_aj_raid_list()
            self.aj_fetch_hint.configure(text=f"已删除：{removed.get('name', '')}", fg=COLORS["muted"])

    def _capture_aj_chapter(self) -> None:
        ok, res = self.engine.autojoin.capture_current_chapter_name()
        if not ok:
            self.aj_fetch_hint.configure(text=res, fg=COLORS["red_fg"])
            return
        self._aj_name_var.set(res)
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(res)
        except Exception:  # noqa: BLE001
            pass
        self.aj_fetch_hint.configure(text=f"已填入并复制：{res}", fg=COLORS["green_fg"])

    def _pick_aj_from_catalog(self) -> None:
        raids = self.config.get("autojoin_raid_configs", []) or []
        existing_qids: set[str] = set()
        for cfg in raids:
            ent = self._resolve_aj_catalog_entry(cfg)
            if ent is not None:
                existing_qids.add(ent.quest_id)
        open_raid_picker(
            self.root,
            self.engine.raid_db,
            self.engine.image_cache,
            title="从副本库选择河道副本",
            multi_select=False,
            existing_qids=existing_qids,
            scale=self._scale,
            on_confirm=self._on_aj_picked_from_catalog,
        )

    def _on_aj_picked_from_catalog(self, entries) -> None:
        if not entries:
            return
        e = entries[0]
        target_name = e.chapter_name or e.primary_boss_name or e.quest_id
        self._aj_name_var.set(target_name)
        self._aj_pending_quest_id = e.quest_id
        if e.max_players > 0:
            self._aj_players_var.set(str(e.max_players))
        self.aj_fetch_hint.configure(
            text=f"已带入：{e.display_title} (#{e.quest_id})，确认 HP/人数后点击「添加」",
            fg=COLORS["green_fg"],
        )

    def _toggle_aj_slot(self, slot_key: str, val: bool) -> None:
        sc = self.config.get("autojoin_slot_refresh", {}) or {}
        sc[slot_key] = bool(val)
        self.config.set("autojoin_slot_refresh", sc)

    # ==========================================================================
    # Tab 4: 自动收菜（单 Chrome 双标签页后台自动结算）
    # ==========================================================================

    def _build_autocollect_panel(self, parent: tk.Misc) -> tk.Frame:
        frame = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        sf = ScrollableFrame(frame, bg=COLORS["bg"])
        sf.pack(fill="both", expand=True)
        body = sf.inner

        # 头部 + 连接状态
        hdr = tk.Frame(body, bg=COLORS["bg"])
        hdr.pack(fill="x", pady=(0, self._s(8)))
        tk.Label(hdr, text="自动收菜", bg=COLORS["bg"], fg=COLORS["fg"],
                 font=(FONT_UI, 12, "bold")).pack(side="left")
        self.ac_conn_badge = tk.Label(
            hdr, text="未连接收菜页", bg=COLORS["red_soft"], fg=COLORS["red_fg"],
            font=(FONT_UI, 9, "bold"), padx=self._s(10), pady=self._s(3),
        )
        self.ac_conn_badge.pack(side="right")

        # 1. 状态与快捷操作卡片
        ctrl = make_card(body, padx=self._s(12), pady=self._s(10))
        ctrl.pack(fill="x", pady=(0, self._s(10)))

        r1 = tk.Frame(ctrl, bg=COLORS["card"])
        r1.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(r1, text="自动收菜总开关：", bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 10, "bold")).pack(side="left")
        self.ac_enabled_toggle = ToggleButton(
            r1, value=bool(self.config.get("autocollect_enabled", False)),
            on_toggle=lambda v: self.config.set("autocollect_enabled", v),
        )
        self.ac_enabled_toggle.pack(side="left", padx=(self._s(4), self._s(18)))

        goto_farm = tk.Label(
            r1, text="出货通知 →", bg=COLORS["card"], fg=COLORS["accent_text"],
            font=(FONT_UI, 9, "bold"), cursor="hand2",
        )
        goto_farm.pack(side="right")
        goto_farm.bind("<Button-1>", lambda _e: self._switch_tab("farm"))

        self.ac_route_lbl = tk.Label(
            ctrl, text="当前收菜页：未绑定",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_MONO, 9), anchor="w", justify="left",
        )
        self.ac_route_lbl.pack(fill="x", pady=(0, self._s(4)))

        self.ac_status_lbl = tk.Label(
            ctrl, text="状态：未开启 | 统计：已收菜 0 场 | 冲突恢复 0 次",
            bg=COLORS["card"], fg=COLORS["yellow"], font=(FONT_UI, 9), anchor="w", justify="left",
        )
        self.ac_status_lbl.pack(fill="x", pady=(0, self._s(8)))

        btn_row = tk.Frame(ctrl, bg=COLORS["card"])
        btn_row.pack(fill="x")
        self._mk_btn(btn_row, "一键新建后台收菜页", "primary", self._on_ac_open_tab).pack(side="left")
        self._mk_btn(btn_row, "重新查找收菜页", "secondary", self._on_ac_rebind_tab).pack(side="left", padx=(self._s(8), 0))
        self.ac_action_hint = tk.Label(btn_row, text="", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8))
        self.ac_action_hint.pack(side="left", padx=(self._s(10), 0))

        # 2. 参数设置卡片
        cfg_card = make_card(body, padx=self._s(12), pady=self._s(10))
        cfg_card.pack(fill="x", pady=(0, self._s(10)))
        tk.Label(cfg_card, text="收菜刷新与缓冲节律",
                 bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w").pack(fill="x", pady=(0, self._s(6)))

        self._ac_param_vars: dict[str, tk.StringVar] = {}
        num_params = [
            ("ac_refresh_base", "空列表基准", "ms"),
            ("ac_refresh_range_min", "偏移下限", "ms"),
            ("ac_refresh_range_max", "偏移上限", "ms"),
            ("ac_action_delay_min", "延迟下限", "ms"),
            ("ac_action_delay_max", "延迟上限", "ms"),
        ]
        ac_grid = tk.Frame(cfg_card, bg=COLORS["card"])
        ac_grid.pack(fill="x")
        self._ac_param_groups: list[tk.Frame] = []
        for idx, (pkey, plbl, unit) in enumerate(num_params):
            grp = tk.Frame(ac_grid, bg=COLORS["card"])
            r, c = divmod(idx, 3)
            grp.grid(row=r, column=c, sticky="w", padx=(0, self._s(10)), pady=(0, self._s(4)))
            self._ac_param_groups.append(grp)
            tk.Label(grp, text=plbl, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
            sv = tk.StringVar(value=str(self.config.get(pkey, 0)))
            self._ac_param_vars[pkey] = sv
            ent = tk.Entry(grp, textvariable=sv, width=7, justify="right", font=(FONT_MONO, 9))
            style_entry(ent)
            ent.pack(side="left", padx=(self._s(4), self._s(2)), ipady=self._s(3))

            def _save_acp(event=None, k=pkey, var=sv) -> None:
                saved = self.config.set(k, var.get().strip())
                var.set(str(saved))
                sw = self._setting_widgets.get(k)
                if isinstance(sw, tk.StringVar):
                    sw.set(str(saved))
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.root.focus_set()

            ent.bind("<FocusOut>", _save_acp)
            ent.bind("<Return>", _save_acp)
            tk.Label(grp, text=unit, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")

        return frame

    def _on_ac_open_tab(self) -> None:
        ok, msg = self.engine.autocollect.open_or_bind_collect_tab()
        self.ac_action_hint.configure(text=msg, fg=COLORS["green_fg"] if ok else COLORS["red_fg"])

    def _on_ac_rebind_tab(self) -> None:
        self.engine.autocollect.rebind_collect_tab()
        self.ac_action_hint.configure(text="已触发重新扫描收菜标签页", fg=COLORS["yellow"])

    def _send_win_notification(self, title: str, message: str) -> None:
        if self.tray is not None:
            self.tray.show_notification(title, message)

    def _on_test_drop_notify(self) -> None:
        ts = time.strftime("%H:%M:%S")
        win_ok = False
        if bool(self.config.get("drop_notify_win_enabled", True)):
            if self.tray is not None:
                win_ok = self.tray.show_notification("Hitosi · 出货通知测试", f"Windows 系统通知通道正常（{ts}）")
        channels: list[str] = []
        if bool(self.config.get("drop_notify_pushdeer_enabled", False)):
            channels.append("pushdeer")
        if bool(self.config.get("drop_notify_tg_enabled", True)) and bool(self.config.get("tg_enabled", False)):
            channels.append("telegram")
        if channels:
            self.engine.captcha.push_async(
                f"[Hitosi-出货测试] 出货通知测试成功！时间：{ts}",
                channels=tuple(channels),
            )
        ch_desc = "+".join(channels) if channels else "未启用"
        self.log.info("Farm", f"已触发出货通知测试（Windows={'已发' if win_ok else '未启用/无托盘'}，远程={ch_desc}）")

    # ==========================================================================
    # 占位面板（肝度统计）
    # ==========================================================================

    def _build_placeholder_panel(self, parent: tk.Misc, title: str, body: str) -> tk.Frame:
        frame = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(16), pady=self._s(14))
        tk.Label(frame, text=title, bg=COLORS["bg"], fg=COLORS["fg"],
                 font=(FONT_UI, 13, "bold"), anchor="w").pack(fill="x", pady=(0, self._s(10)))
        tk.Frame(frame, bg=COLORS["border"], height=1).pack(fill="x", pady=(0, self._s(12)))
        card = tk.Frame(frame, bg=COLORS["card"], padx=self._s(14), pady=self._s(14))
        card.pack(fill="x")
        tk.Label(card, text=body, bg=COLORS["card"], fg="#c5cde0",
                 font=(FONT_UI, 9), justify="left", anchor="w").pack(fill="x")
        return frame

    # ==========================================================================
    # Tab 5: 全局设定（全部参数真接线生效，点空白失焦即自动保存）
    # ==========================================================================

    def _populate_settings_panel(self, frame: tk.Frame) -> None:
        hdr = tk.Frame(frame, bg=COLORS["bg"])
        hdr.pack(fill="x", pady=(0, self._s(8)))
        tk.Label(hdr, text="全局设定", bg=COLORS["bg"], fg=COLORS["fg"],
                 font=(FONT_UI, 11, "bold")).pack(side="left")
        self._mk_btn(hdr, "测试 Telegram", "primary", self._on_test_telegram).pack(side="right", padx=(self._s(6), 0))
        self._mk_btn(hdr, "测试 PushDeer", "secondary", self._on_test_pushdeer).pack(side="right")

        # 检索与分类筛选条
        flt_bar = tk.Frame(frame, bg=COLORS["bg"])
        flt_bar.pack(fill="x", pady=(0, self._s(8)))

        s_box = tk.Frame(
            flt_bar, bg=COLORS["input_bg"], padx=self._s(7), pady=self._s(2),
            highlightthickness=1, highlightbackground=COLORS["input_border"],
        )
        s_box.pack(fill="x", pady=(0, self._s(6)))
        VectorIcon(s_box, "search", size=self._s(13), fg=COLORS["muted"], bg=COLORS["input_bg"]).pack(
            side="left", padx=(0, self._s(6))
        )
        s_ent = tk.Entry(
            s_box, textvariable=self._settings_search_var, font=(FONT_UI, 9),
            bg=COLORS["input_bg"], fg=COLORS["fg"], insertbackground=COLORS["accent"],
            relief="flat", highlightthickness=0, borderwidth=0,
        )
        s_ent.pack(side="left", fill="x", expand=True, ipady=self._s(3))
        clr_lbl = tk.Label(
            s_box, text="×", bg=COLORS["input_bg"], fg=COLORS["muted"],
            font=(FONT_UI, 10, "bold"), cursor="hand2", padx=self._s(3),
        )
        clr_lbl.pack(side="right")
        clr_lbl.bind("<Button-1>", lambda _e: self._settings_search_var.set(""))

        groups: list[str] = []
        for p in PARAM_DEFS:
            if p.group not in groups:
                groups.append(p.group)

        cat_bar = tk.Frame(flt_bar, bg=COLORS["bg"])
        cat_bar.pack(fill="x")
        self._settings_cat_bar = cat_bar
        self._settings_cat_btns.clear()
        self._settings_cat_order: list[str] = ["全部", *groups]
        self._settings_comboboxes: list[ttk.Combobox] = []
        self._settings_desc_labels: list[tk.Label] = []
        for grp_name in self._settings_cat_order:
            short_lbl = grp_name.split("（", 1)[0]
            btn = ModernButton(
                cat_bar,
                text=short_lbl,
                command=lambda g=grp_name: self._select_settings_group(g),
                variant="teal" if grp_name == self._settings_group_filter else "ghost",
                font=(FONT_UI, 8, "bold"),
                padx=self._s(8),
                pady=self._s(3),
                radius=self._s(6),
            )
            self._settings_cat_btns[grp_name] = btn
        self._layout_settings_cats()

        sf = ScrollableFrame(frame, bg=COLORS["bg"])
        sf.pack(fill="both", expand=True)
        self._settings_sf = sf
        self._settings_group_refs.clear()

        for grp in groups:
            sect = make_card(sf.inner, padx=self._s(12), pady=self._s(9))
            sect.pack(fill="x", pady=(0, self._s(10)))
            tk.Label(sect, text=grp, bg=COLORS["card"], fg=COLORS["accent_text"],
                     font=(FONT_UI, 10, "bold"), anchor="w").pack(fill="x", pady=(0, self._s(6)))

            if "Telegram" in grp:
                self._tg_creds_status_lbl = tk.Label(
                    sect, text="", bg=COLORS["card"], fg=COLORS["muted"],
                    font=(FONT_UI, 8), anchor="w",
                )
                self._tg_creds_status_lbl.pack(fill="x", pady=(0, self._s(4)))
                self._refresh_tg_creds_status()

            row_refs: list[tuple[ParamDef, tk.Frame]] = []
            for p in PARAM_DEFS:
                if p.group != grp:
                    continue
                row_f = self._render_param_row(sect, p)
                row_refs.append((p, row_f))
            self._settings_group_refs.append((grp, sect, row_refs))

        self._settings_empty_lbl = tk.Label(
            sf.inner, text="未找到匹配的参数项", bg=COLORS["bg"], fg=COLORS["muted"],
            font=(FONT_UI, 9), pady=self._s(16),
        )
        self._settings_search_var.trace_add("write", lambda *_a: self._apply_settings_filter())

    def _layout_settings_cats(self) -> None:
        if not hasattr(self, "_settings_cat_order"):
            return
        cols = 4 if self._is_compact else 7
        for idx, grp_name in enumerate(self._settings_cat_order):
            btn = self._settings_cat_btns.get(grp_name)
            if btn is None:
                continue
            btn.grid_forget()
            r, c = divmod(idx, cols)
            btn.grid(row=r, column=c, sticky="w", padx=(0, self._s(4)), pady=(0, self._s(4)))

    def _select_settings_group(self, grp_name: str) -> None:
        self._settings_group_filter = grp_name
        for g, btn in self._settings_cat_btns.items():
            btn.set_variant("teal" if g == grp_name else "ghost")
        self._apply_settings_filter()

    def _apply_settings_filter(self) -> None:
        if not self._settings_built:
            return
        q = self._settings_search_var.get().strip().lower()
        target_grp = self._settings_group_filter
        any_visible = False

        if self._settings_empty_lbl is not None and self._settings_empty_lbl.winfo_ismapped():
            self._settings_empty_lbl.pack_forget()

        for grp, sect, row_refs in self._settings_group_refs:
            grp_match = target_grp == "全部" or grp == target_grp
            matched_rows = 0
            for p, row_f in row_refs:
                if not grp_match:
                    if row_f.winfo_ismapped():
                        row_f.pack_forget()
                    continue
                hay = f"{p.label} {p.key} {p.desc} {p.group}".lower()
                ok = (not q) or (q in hay)
                if ok:
                    matched_rows += 1
                    if not row_f.winfo_ismapped():
                        row_f.pack(fill="x")
                else:
                    if row_f.winfo_ismapped():
                        row_f.pack_forget()

            if grp_match and matched_rows > 0:
                any_visible = True
                if not sect.winfo_ismapped():
                    sect.pack(fill="x", pady=(0, self._s(10)))
            else:
                if sect.winfo_ismapped():
                    sect.pack_forget()

        if not any_visible and self._settings_empty_lbl is not None:
            self._settings_empty_lbl.pack(fill="x")

        if self._settings_sf is not None:
            self._settings_sf.inner.update_idletasks()
            self._settings_sf._on_inner_configure()  # noqa: SLF001
            self._settings_sf.canvas.yview_moveto(0)

    def _render_param_row(self, parent: tk.Misc, p: ParamDef) -> tk.Frame:
        row = tk.Frame(parent, bg=COLORS["card"], pady=self._s(3))
        row.pack(fill="x")

        top = tk.Frame(row, bg=COLORS["card"])
        top.pack(fill="x")
        tk.Label(top, text=p.label, bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 9), anchor="w").pack(side="left")

        cur = self.config.get(p.key, p.default)
        if p.kind == "bool":
            btn = ToggleButton(top, value=bool(cur), on_toggle=lambda v, k=p.key: self.config.set(k, v))
            btn.pack(side="right")
            self._setting_widgets[p.key] = btn
        elif p.kind == "choice":
            lbl_by_key = {k: lbl for k, lbl in p.choices}
            key_by_lbl = {lbl: k for k, lbl in p.choices}
            var = tk.StringVar(value=lbl_by_key.get(str(cur), p.choices[0][1]))
            cb = ttk.Combobox(
                top, textvariable=var, state="readonly", width=22 if self._is_compact else 36,
                values=[lbl for _, lbl in p.choices],
            )
            cb.pack(side="right", padx=(self._s(6), self._s(4)))
            self._settings_comboboxes.append(cb)

            def on_choice(_e=None, param=p, v=var, mp=key_by_lbl) -> None:
                kval = mp.get(v.get(), param.default)
                saved = self.config.set(param.key, kval)
                self._sync_panel_var(param.key, saved)

            cb.bind("<<ComboboxSelected>>", on_choice)
            self._setting_widgets[p.key] = var
        else:
            if p.unit:
                tk.Label(top, text=p.unit, bg=COLORS["card"], fg=COLORS["muted"],
                         font=(FONT_UI, 9), width=4, anchor="w").pack(side="right")
            var = tk.StringVar(value=str(cur))
            width = 22 if (p.kind == "str" and self._is_compact) else (28 if p.kind == "str" else 10)
            ent = tk.Entry(
                top, textvariable=var, width=width,
                font=(FONT_MONO, 9),
                justify="left" if p.kind == "str" else "right",
            )
            style_entry(ent)
            ent.pack(side="right", padx=(self._s(6), self._s(4)), ipady=self._s(3))

            def commit(event=None, param=p, v=var) -> None:
                raw = v.get().strip()
                saved = self.config.set(param.key, raw)
                v.set(str(saved))
                self._sync_panel_var(param.key, saved)
                if param.key == "tg_secrets_path":
                    self._refresh_tg_creds_status()
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.root.focus_set()

            ent.bind("<FocusOut>", commit)
            ent.bind("<Return>", commit)
            self._setting_widgets[p.key] = var

        if p.desc:
            d_lbl = tk.Label(
                row, text=p.desc, bg=COLORS["card"], fg=COLORS["muted"],
                font=(FONT_UI, 8), anchor="w", justify="left",
                wraplength=self._s(420 if self._is_compact else 620),
            )
            d_lbl.pack(fill="x")
            self._settings_desc_labels.append(d_lbl)
        return row

    def _on_test_pushdeer(self) -> None:
        self._commit_all_settings()

        def done(ok: bool, msg: str) -> None:
            self.root.after(
                0,
                lambda: messagebox.showinfo("PushDeer 测试", msg, parent=self.root)
                if ok
                else messagebox.showwarning("PushDeer 测试", msg, parent=self.root),
            )

        self.engine.captcha.test_push(done)

    def _refresh_tg_creds_status(self) -> None:
        lbl = getattr(self, "_tg_creds_status_lbl", None)
        if lbl is None:
            return
        ok, desc = self.engine.captcha.notifier.telegram_status_summary()
        lbl.configure(
            text=f"Telegram 本地凭据：{desc}",
            fg=COLORS["green_fg"] if ok else COLORS["yellow"],
        )

    def _on_test_telegram(self) -> None:
        self._commit_all_settings()
        self._refresh_tg_creds_status()

        def done(ok: bool, msg: str) -> None:
            self.root.after(
                0,
                lambda: messagebox.showinfo("Telegram 测试", msg, parent=self.root)
                if ok
                else messagebox.showwarning("Telegram 测试", msg, parent=self.root),
            )

        with_shot = bool(self.config.get("tg_captcha_screenshot", True))
        self.engine.captcha.test_telegram(done, with_screenshot=with_shot)

    # ==========================================================================
    # Tab 6: 完整运行日志 / Debug 区
    # ==========================================================================

    def _build_logs_panel(self, parent: tk.Misc) -> tk.Frame:
        frame = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))

        bar = tk.Frame(frame, bg=COLORS["bg"])
        bar.pack(fill="x", pady=(0, self._s(6)))
        self._log_bar_row1 = bar
        self._log_bar_row2 = tk.Frame(frame, bg=COLORS["bg"])

        tk.Label(bar, text="Debug:", bg=COLORS["bg"], fg=COLORS["muted"],
                 font=(FONT_UI, 9)).pack(side="left")
        self.log_debug_toggle = ToggleButton(
            bar,
            value=bool(self.config.get("debug_mode", False)),
            on_toggle=self._toggle_debug_from_log,
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.log_debug_toggle.pack(side="left", padx=(self._s(4), self._s(10)))

        tk.Label(bar, text="模块:", bg=COLORS["bg"], fg=COLORS["muted"],
                 font=(FONT_UI, 9)).pack(side="left", padx=(0, self._s(4)))
        cb = ttk.Combobox(
            bar, textvariable=self._log_filter, width=12, state="readonly",
            values=["ALL", "Core", "SuperKey", "Artifact", "Loop", "BossRefresh", "SkillRefresh", "CustomRefresh", "Network", "Network:main", "Network:collect", "Nav", "Captcha", "Popup", "AutoJoin", "AutoCollect", "Farm", "Hotkey"],
        )
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda _e: self._rebuild_full_log())

        act_grp = tk.Frame(frame, bg=COLORS["bg"])
        act_grp.pack(in_=bar, side="right")
        self._log_actions_grp = act_grp

        tk.Label(act_grp, text="自动滚底", bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        self.log_autoscroll_toggle = ToggleButton(
            act_grp,
            value=bool(self._log_autoscroll.get()),
            on_toggle=lambda v: self._log_autoscroll.set(bool(v)),
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.log_autoscroll_toggle.pack(side="left", padx=(self._s(4), self._s(8)))
        self._mk_btn(act_grp, "日志目录", "secondary", self._open_log_dir).pack(side="left")
        self._mk_btn(act_grp, "复制全部", "primary", self._copy_logs).pack(side="left", padx=self._s(6))
        self._mk_btn(act_grp, "清空", "danger_soft", self._clear_logs).pack(side="left")

        # 第二行：级别筛选胶囊 + 关键字过滤
        bar2 = tk.Frame(frame, bg=COLORS["bg"])
        bar2.pack(fill="x", pady=(0, self._s(8)))
        self._log_level_btns: dict[str, ModernButton] = {}
        for lv in ("ALL", "INFO", "WARN", "ERROR", "DEBUG"):
            b = ModernButton(
                bar2,
                text=lv,
                command=lambda lvl=lv: self._set_log_level_filter(lvl),
                variant="teal" if lv == self._log_level_filter.get() else "ghost",
                font=(FONT_UI, 8, "bold"),
                padx=self._s(8),
                pady=self._s(2),
                radius=self._s(5),
            )
            b.pack(side="left", padx=(0, self._s(4)))
            self._log_level_btns[lv] = b

        s_box = tk.Frame(
            bar2, bg=COLORS["input_bg"], padx=self._s(6), pady=self._s(1),
            highlightthickness=1, highlightbackground=COLORS["input_border"],
        )
        s_box.pack(side="right", fill="x", expand=True, padx=(self._s(12), 0))
        VectorIcon(s_box, "search", size=self._s(12), fg=COLORS["muted"], bg=COLORS["input_bg"]).pack(
            side="left", padx=(0, self._s(5))
        )
        l_ent = tk.Entry(
            s_box, textvariable=self._log_search_var, font=(FONT_UI, 8),
            bg=COLORS["input_bg"], fg=COLORS["fg"], insertbackground=COLORS["accent"],
            relief="flat", highlightthickness=0, borderwidth=0,
        )
        l_ent.pack(side="left", fill="x", expand=True, ipady=self._s(2))
        self._log_search_var.trace_add("write", lambda *_a: self._rebuild_full_log())

        box = tk.Frame(
            frame, bg=COLORS["log_bg"],
            highlightthickness=1, highlightbackground=COLORS["border"],
        )
        box.pack(fill="both", expand=True)
        self.full_log = tk.Text(
            box, wrap="word", state="disabled",
            font=(FONT_MONO, 9), bg=COLORS["log_bg"], fg=COLORS["fg_sub"],
            insertbackground=COLORS["accent"], relief="flat", padx=self._s(9), pady=self._s(8),
        )
        self.full_log.tag_configure("WARN", foreground=COLORS["yellow"])
        self.full_log.tag_configure("ERROR", foreground=COLORS["red_fg"])
        self.full_log.tag_configure("DEBUG", foreground=COLORS["muted"])
        scr = ttk.Scrollbar(box, orient="vertical", command=self.full_log.yview, style="Log.Vertical.TScrollbar")
        self.full_log.configure(yscrollcommand=scr.set)
        self.full_log.pack(side="left", fill="both", expand=True)
        scr.pack(side="right", fill="y")

        return frame

    def _set_log_level_filter(self, lv: str) -> None:
        self._log_level_filter.set(lv)
        for k, btn in self._log_level_btns.items():
            btn.set_variant("teal" if k == lv else "ghost")
        self._rebuild_full_log()

    def _toggle_debug_from_log(self, val: bool) -> None:
        self.config.set("debug_mode", val)
        w = self._setting_widgets.get("debug_mode")
        if isinstance(w, ToggleButton):
            w.set_value(val)

    def _clear_logs(self) -> None:
        self.log.clear()
        self._all_logs.clear()
        for t in (self.full_log, self.mini_log):
            t.configure(state="normal")
            t.delete("1.0", "end")
            t.configure(state="disabled")

    def _copy_logs(self) -> None:
        text = self.full_log.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.log.info("Core", "已复制当前日志到剪贴板")

    def _open_log_dir(self) -> None:
        log_dir = self.log.log_file.parent if self.log.log_file else (self._base_dir / "data" / "logs")
        log_dir.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "win32":
                os.startfile(str(log_dir))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", str(log_dir)])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", str(log_dir)])
        except Exception as exc:  # noqa: BLE001
            self.log.warn("Core", f"无法打开日志目录 ({log_dir}): {exc}")

    @staticmethod
    def _entry_matches_mini_log(entry: LogEntry) -> bool:
        return entry.module == "SuperKey"

    @staticmethod
    def _log_matches_filter(entry_module: str, flt: str) -> bool:
        if flt == "ALL" or entry_module == flt:
            return True
        if flt == "Network" and entry_module.startswith("Network"):
            return True
        return False

    def _entry_matches_full_log(self, entry: LogEntry) -> bool:
        if not self._log_matches_filter(entry.module, self._log_filter.get()):
            return False
        lvl = self._log_level_filter.get()
        if lvl != "ALL" and entry.level != lvl:
            return False
        q = self._log_search_var.get().strip().lower()
        if q and q not in f"{entry.module} {entry.message}".lower():
            return False
        return True

    def _rebuild_full_log(self) -> None:
        self.full_log.configure(state="normal")
        self.full_log.delete("1.0", "end")
        for entry in self._all_logs:
            if self._entry_matches_full_log(entry):
                self._insert_entry(self.full_log, entry)
        if self._log_autoscroll.get():
            self.full_log.see("end")
        self.full_log.configure(state="disabled")

    def _on_tk_exception(self, exc_type, exc_value, exc_tb) -> None:
        """接管 Tk 未捕获异常：在 pythonw 无控制台模式下也完整落盘到日志，杜绝静默卡死。"""
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        self.log.error("UI", f"Tk 回调异常: {exc_value}\n{tb.strip()}")

    @staticmethod
    def _tk_safe(text: str) -> str:
        if all(ord(c) <= 0xFFFF for c in text):
            return text
        return "".join(c if ord(c) <= 0xFFFF else "★" for c in text)

    def _insert_entry(self, widget: tk.Text, entry: LogEntry) -> None:
        tag = entry.level if entry.level in ("WARN", "ERROR", "DEBUG") else ""
        line = self._tk_safe(entry.format()) + "\n"
        if tag:
            widget.insert("end", line, tag)
        else:
            widget.insert("end", line)

    def _drain_logs(self) -> None:
        batch: list[LogEntry] = []
        while True:
            try:
                batch.append(self._log_q.get_nowait())
            except queue.Empty:
                break
        if not batch:
            return

        self._all_logs.extend(batch)
        if len(self._all_logs) > 1500:
            self._all_logs = self._all_logs[-1500:]

        self.full_log.configure(state="normal")
        self.mini_log.configure(state="normal")
        mini_added = False
        for entry in batch:
            if self._entry_matches_mini_log(entry):
                self._insert_entry(self.mini_log, entry)
                mini_added = True
            if self._entry_matches_full_log(entry):
                self._insert_entry(self.full_log, entry)

        for widget, limit in ((self.full_log, 1500), (self.mini_log, 300)):
            lines = int(widget.index("end-1c").split(".")[0])
            if lines > limit:
                widget.delete("1.0", f"{lines - limit}.0")

        if self._log_autoscroll.get():
            self.full_log.see("end")
        if mini_added:
            self.mini_log.see("end")
        self.full_log.configure(state="disabled")
        self.mini_log.configure(state="disabled")

    # ==========================================================================
    # SuperKey 启停与热键调度
    # ==========================================================================

    def _on_sk_timer_toggled(self, val: bool) -> None:
        self._sk_timer_enabled.set(bool(val))
        self.config.set("sk_timer_enabled", bool(val))

    @staticmethod
    def _validate_sk_timer_input(proposed: str) -> bool:
        if proposed == "":
            return True
        if not proposed.isdigit() or proposed.startswith("0"):
            return False
        return 1 <= int(proposed) <= 360

    def _commit_sk_timer_minutes(self, event=None) -> int:
        raw = self._sk_timer_minutes.get().strip()
        try:
            mins = int(raw)
        except (TypeError, ValueError):
            mins = int(self.config.get("sk_timer_minutes", 10))
        mins = max(1, min(360, mins))
        saved = int(self.config.set("sk_timer_minutes", mins))
        self._sk_timer_minutes.set(str(saved))
        if event is not None and getattr(event, "keysym", "") == "Return":
            self.root.focus_set()
        return saved

    def start_superkey(self, mode: str = "attack") -> None:
        self.engine.superkey.start(mode)
        self.engine.superkey.clear_timer()
        self._sk_deadline = None
        if self._sk_timer_enabled.get():
            mins = self._commit_sk_timer_minutes()
            self.engine.superkey.set_timer(mins)
            self._sk_deadline = self.engine.superkey._timer_deadline
            self.log.info("SuperKey", f"定时结束：{mins} 分钟后自动停止")
        self._update_sk_countdown()
        self._refresh_ui()

    def stop_superkey(self, reason: str = "F8") -> None:
        self._sk_deadline = None
        self.engine.superkey.clear_timer()
        if self.engine.autohost.is_active:
            self.engine.autohost.stop(reason, restore_superkey=False)
        self.engine.superkey.stop(reason)
        self._update_sk_countdown()
        self._refresh_ui()

    def _update_sk_countdown(self) -> None:
        txt = ""
        rem, paused = self.engine.superkey.timer_remaining_s()
        if paused and rem is not None:
            left = max(0.0, rem)
            if left >= 3600:
                txt = f"定时已暂停 {int(left // 3600)}:{int(left % 3600 // 60):02d}:{int(left % 60):02d}（自发中）"
            else:
                txt = f"定时已暂停 {int(left // 60):02d}:{int(left % 60):02d}（自发中）"
        elif rem is not None and self.engine.superkey.enabled:
            left = rem
            if left <= 0:
                self._sk_deadline = None
                stopped_now = self.engine.handle_sk_timer_expired("定时到")
                if not stopped_now and self.engine.superkey.is_draining:
                    txt = "定时到 · 等待本场结束"
                self._refresh_ui()
            elif left >= 3600:
                txt = f"剩余 {int(left // 3600)}:{int(left % 3600 // 60):02d}:{int(left % 60):02d}"
            else:
                txt = f"剩余 {int(left // 60):02d}:{int(left % 60):02d}"
        elif self.engine.superkey.is_draining:
            if (
                not self.engine.session.connected
                and self.engine.last_page == "disconnected"
                and (time.monotonic() - getattr(self.engine.superkey, "_drain_started_at", 0.0)) >= 5.0
            ):
                self.engine.superkey.stop("定时到·Chrome已断开")
                txt = ""
            else:
                txt = "定时到 · 等待本场结束"
        if txt != self._last_sk_countdown_text:
            self._last_sk_countdown_text = txt
            self.sk_countdown.configure(text=txt)

    # ==========================================================================
    # 周期刷新（100ms）
    # ==========================================================================

    def _pump(self) -> None:
        if not self._running:
            return
        try:
            self._drain_logs()

            # 处理全局热键与托盘事件
            while True:
                try:
                    ev = self._ev_q.get_nowait()
                except queue.Empty:
                    break
                if ev == "start":
                    self.start_superkey("attack")
                elif ev == "full":
                    self.start_superkey("full")
                elif ev == "stop":
                    self.stop_superkey("F8")
                elif ev == "tray_open":
                    self.bring_to_front()
                elif ev == "tray_toggle_float":
                    self._toggle_floating()
                elif ev == "tray_restart":
                    self.restart()
                    return
                elif ev == "tray_quit":
                    self.quit()
                    return

            # SuperKey 定时结束检查与倒计时更新
            self._update_sk_countdown()
            self._refresh_ui()
        except Exception as exc:  # noqa: BLE001
            now = time.monotonic()
            if now - self._last_pump_err_at >= 5.0:
                self._last_pump_err_at = now
                self.log.error("UI", f"主循环 _pump 异常已恢复: {exc}\n{traceback.format_exc().strip()}")
        finally:
            if self._running:
                try:
                    self.root.after(100, self._pump)
                except tk.TclError:
                    pass

    def _refresh_ui(self) -> None:
        captcha_on = self.engine.captcha.is_active
        running = self.engine.superkey.enabled
        draining = self.engine.superkey.is_draining
        mode_str = "FullAuto" if self.engine.superkey.mode == "full" else "仅Auto"
        connected = self.engine.session.connected
        main_tid = self.engine.session.target_id
        main_pinned = self.engine.session.pinned_target_id
        main_hash = self.engine.last_hash or self.engine.session.current_hash or ""
        fb_active = bool(self._rebind_feedback_text and time.monotonic() < self._rebind_feedback_until)
        fb_tuple = (self._rebind_feedback_text, self._rebind_feedback_color) if fb_active else ("", "")
        sk_cheer = bool(self.config.get("sk_auto_cheer", False))
        sk_timer_on = bool(self.config.get("sk_timer_enabled", False))
        sk_timer_mins = int(self.config.get("sk_timer_minutes", 10) or 10)
        stats_tuple = (sk_cheer, sk_timer_on, sk_timer_mins, main_tid, main_pinned, main_hash, fb_tuple)
        dbg = bool(self.config.get("debug_mode", False))
        float_vis = bool(self.config.get("floating_visible", True))
        loop_on = bool(self.config.get("loop_enabled", False))
        boss_on = bool(self.config.get("boss_refresh_enabled", False))
        sr = self.engine.skill_refresh
        sr_on = bool(self.config.get("skill_refresh_enabled", False))
        sr_aj = bool(self.config.get("skill_refresh_in_autojoin", False))
        sr_fc = bool(self.config.get("skill_refresh_fc_enabled", False))
        sr_zosi = bool(self.config.get("skill_refresh_zosimos_enabled", False))
        sr_rec = sr.is_recording
        sr_left = sr.record_remaining_s() if sr_rec else 0
        sr_tuple = (sr_on, sr_aj, sr_fc, sr_zosi, sr_rec, sr_left, sr.record_version, sr.last_record_status, sr.refresh_count)
        loop_cyc_on = bool(self.config.get("loop_cycle_enabled", True))
        aj_on = bool(self.config.get("autojoin_enabled", False))
        aj_vis = bool(self.config.get("autojoin_visible", True))
        aj_ar = bool(self.config.get("autojoin_auto_return", True))
        aj_fr = bool(self.config.get("autojoin_fast_refresh", False))
        aj_rep = bool(self.config.get("autojoin_repair_mode", False))
        aj_rep_active = self.engine.autojoin.repair_active
        aj_rep_rid = self.engine.autojoin.repair_raid_id
        ajs = self.engine.autojoin.stats
        aj_stats_tuple = (
            ajs["joined"], ajs["returned"], ajs["fast_reloads"],
            ajs["custom_reloads"], ajs["custom_retreats"],
            ajs["bp_flows"], ajs["rescues"],
        )
        live = self.engine.autojoin.get_live_raid_progress()
        aj_live_tuple = (
            live["in_raid"], live["chapter_name"], live["completed_turns"], live["retreat_turns"],
            int(live["total_honor"]), live["min_honor"],
            live["summon_refreshes"], live["skill_refreshes"], live["skill_refresh_limit"],
        ) if live else None

        ac = self.engine.autocollect
        ac_on = bool(self.config.get("autocollect_enabled", False))
        ac_conn = ac.connected
        ac_tid = ac.target_id[:10] if ac.target_id else ""
        ac_hash = ac.last_hash or ""
        ac_status = ac.status_text
        acs = ac.stats
        ac_tuple = (ac_on, ac_conn, ac_tid, ac_hash, ac_status, acs["collected"], acs["conflicts"])

        art = self.engine.artifact
        art_skills_sig = tuple(
            (int(x.get("idx", 0)), int(x.get("lv", 0)), str(x.get("text", "")))
            for x in (art.skills or [])[:4]
        )
        art_s = art.stats
        art_target_skill = int(self.config.get("artifact_target_skill", 4))
        art_target_lv = int(self.config.get("artifact_target_level", 5))
        art_strat = str(self.config.get("artifact_strategy", "two_stage"))
        art_tuple = (
            art.bound, art.connected, art.enhancing,
            art.artifact_id, art.artifact_name, art.artifact_level,
            art.cup_count, art.reset_treasure_count, art.status_text,
            art_skills_sig, art_target_skill, art_target_lv, art_strat,
            art_s["enhances"], art_s["resets"], art_s["cups_used"], art_s["treasure_used"],
        )

        ah = self.engine.autohost
        ah_jam_on = bool(self.config.get("autohost_jam_trigger_enabled", False))
        ah_jam_stat = self.engine.autojoin.get_jam_window_status()
        ah_tuple = (ah.is_active, ah.is_paused, ah.state_version, ah_jam_on, ah_jam_stat)

        br_st = self.engine.battle_recorder.get_live_status()
        br_tuple = (
            br_st["enabled"], br_st["recording"], br_st["turn"],
            br_st["packet_count"], br_st["state_version"],
        )

        ui_key = (
            captcha_on, running, draining, mode_str, connected,
            stats_tuple, dbg, float_vis, loop_on,
            boss_on, sr_tuple, loop_cyc_on,
            aj_on, aj_vis, aj_ar, aj_fr, aj_rep, aj_rep_active, aj_rep_rid, aj_stats_tuple, aj_live_tuple, ah_tuple, br_tuple, ac_tuple, art_tuple,
            self._is_compact,
        )
        if ui_key != self._last_ui_key:
            self._last_ui_key = ui_key

            if captcha_on:
                if not self.captcha_banner.winfo_ismapped():
                    self.captcha_banner.pack(fill="x", before=self.topbar_frame)
            elif self.captcha_banner.winfo_ismapped():
                self.captcha_banner.pack_forget()

            prefix_sk = "" if self._is_compact else "超级按键 · "
            if running and draining:
                self.sk_dot.configure(fg=COLORS["yellow"])
                self.sk_status.configure(text=f"{prefix_sk}收尾中（{mode_str}）")
            elif running:
                self.sk_dot.configure(fg=COLORS["cyan"] if self.engine.superkey.mode == "full" else COLORS["accent"])
                self.sk_status.configure(text=f"{prefix_sk}运行中（{mode_str}）")
            else:
                self.sk_dot.configure(fg=COLORS["muted_dim"])
                self.sk_status.configure(text=f"{prefix_sk}已停止")

            # 更新侧栏活跃模块指示点
            dot_colors = {
                "superkey": (COLORS["yellow"] if draining else (COLORS["cyan"] if self.engine.superkey.mode == "full" else COLORS["accent"])) if running else "",
                "loop": COLORS["accent"] if loop_on else "",
                "autojoin": COLORS["accent"] if aj_on else "",
                "autohost": COLORS["yellow"] if ah.is_paused else (COLORS["cyan"] if ah.is_active else ""),
                "battle_record": COLORS["red_fg"] if br_st["recording"] else (COLORS["accent"] if br_st["enabled"] else ""),
                "artifact": COLORS["yellow"] if art.enhancing else "",
                "autocollect": COLORS["accent"] if ac_on else "",
            }
            for nav_k, (_, _, _, _, dot_cv) in self._nav_items.items():
                dot_cv.delete("all")
                dc = dot_colors.get(nav_k, "")
                if dc:
                    dsz = int(float(dot_cv.cget("width")))
                    dot_cv.create_oval(1, 1, dsz - 1, dsz - 1, fill=dc, outline="")

            if connected:
                self.cdp_badge.configure(text="CDP 已连接", bg=COLORS["green_soft"], fg=COLORS["green_fg"])
            else:
                self.cdp_badge.configure(text="CDP 未连接", bg=COLORS["red_soft"], fg=COLORS["red_fg"])

            if connected and main_pinned and main_tid == main_pinned:
                self.sk_bind_badge.configure(text="已手动锁定", bg=COLORS["accent_soft"], fg=COLORS["accent_text"])
            elif connected:
                self.sk_bind_badge.configure(text="自动已连接", bg=COLORS["green_soft"], fg=COLORS["green_fg"])
            else:
                self.sk_bind_badge.configure(text="未连接", bg=COLORS["red_soft"], fg=COLORS["red_fg"])

            if fb_active:
                self.sk_bind_info_lbl.configure(text=self._rebind_feedback_text, fg=self._rebind_feedback_color)
            elif connected and main_tid:
                h_txt = main_hash or "(首页)"
                self.sk_bind_info_lbl.configure(
                    text=f"当前标签页：{main_tid[:12]}…  ·  {h_txt}",
                    fg=COLORS["fg_sub"],
                )
            else:
                self.sk_bind_info_lbl.configure(text="未连接主战标签页", fg=COLORS["muted"])

            self._sk_timer_enabled.set(sk_timer_on)
            self.sk_timer_toggle.set_value(sk_timer_on)
            if self.root.focus_get() is not self.sk_timer_spin and self._sk_timer_minutes.get() != str(sk_timer_mins):
                self._sk_timer_minutes.set(str(sk_timer_mins))
            self.sk_auto_cheer_toggle.set_value(sk_cheer)

            self.log_debug_toggle.set_value(dbg)
            w = self._setting_widgets.get("debug_mode")
            if isinstance(w, ToggleButton):
                w.set_value(dbg)

            # 同步周回助手面板状态
            self.loop_enabled_toggle.set_value(loop_on)
            self.boss_enabled_toggle.set_value(boss_on)
            self.skill_enabled_toggle.set_value(sr_on)
            self.skill_aj_toggle.set_value(sr_aj)
            self.skill_fc_toggle.set_value(sr_fc)
            self.skill_zosimos_toggle.set_value(sr_zosi)
            if sr_rec:
                self.skill_rec_btn.configure(text=f"停止录制 ({sr_left}s)", variant="danger")
                self.skill_rec_hint.configure(
                    text=f"监听中（剩余 {sr_left}s）…请在战斗中手动释放目标技能",
                    fg=COLORS["yellow"],
                )
            else:
                self.skill_rec_btn.configure(text="开始录制技能", variant="primary")
                if sr.last_record_status:
                    fg_c = COLORS["green_fg"] if "已录制" in sr.last_record_status else COLORS["muted"]
                    self.skill_rec_hint.configure(text=sr.last_record_status, fg=fg_c)
            if sr.record_version != self._last_skill_rec_ver:
                self._last_skill_rec_ver = sr.record_version
                self._render_skill_list()

            self.loop_cycle_toggle.set_value(loop_cyc_on)

            # 同步河道自动加入面板状态
            self.aj_enabled_toggle.set_value(aj_on)
            self.aj_visible_toggle.set_value(aj_vis)
            self.aj_autoreturn_toggle.set_value(aj_ar)
            self.aj_fast_refresh_toggle.set_value(aj_fr)
            self.aj_lockout_toggle.set_value(bool(self.config.get("aj_lockout_buffer_enabled", True)))
            self.aj_jam_autohost_toggle.set_value(ah_jam_on)
            self.aj_repair_toggle.set_value(aj_rep)
            self.aj_repair_status_lbl.configure(
                text=f"河道修车模式 · 修车中 #{aj_rep_rid}" if aj_rep_active else "河道修车模式",
                fg=COLORS["cyan_fg"] if aj_rep_active else COLORS["fg"],
            )
            j_cnt, j_th, j_win = ah_jam_stat
            self.aj_jam_status_lbl.configure(
                text=f"堵车自动自发：{j_cnt}/{j_th} 次（{j_win}分钟内）" + (" · 插播中" if ah.is_active and ah.run_mode == "jam" else "")
            )
            self.aj_stats_lbl.configure(
                text=(
                    f"统计：抢入 {ajs['joined']} | 回河道 {ajs['returned']} | "
                    f"速刷 {ajs['fast_reloads']} | 定制刷新 {ajs['custom_reloads']} | "
                    f"定制撤退 {ajs['custom_retreats']} | 补豆 {ajs['bp_flows']} | 兜底 {ajs['rescues']}"
                )
            )
            if live:
                tag = "战斗中" if live["in_raid"] else "最近场"
                t_str = f"{live['completed_turns']}/{live['retreat_turns']}T" if live["retreat_turns"] > 0 else f"{live['completed_turns']}T"
                h_wan = live["total_honor"] / 10000.0
                if live["min_honor"] > 0:
                    h_str = f"{h_wan:.2f}万/{live['min_honor'] / 10000.0:.1f}万"
                else:
                    h_str = f"{h_wan:.2f}万"
                act_str = f"Q召刷 {live['summon_refreshes']} · 技刷 {live['skill_refreshes']}/{live['skill_refresh_limit']}"
                self.aj_live_lbl.configure(
                    text=f"{tag}：{live['chapter_name'] or live['raid_id']}  |  回合 {t_str}  |  贡献 {h_str}  |  {act_str}",
                    fg=COLORS["green_fg"] if live["in_raid"] else COLORS["accent_text"],
                )
            else:
                self.aj_live_lbl.configure(text="当前场：暂无进行中的河道战斗", fg=COLORS["muted"])

            # 同步自动收菜面板状态
            self.ac_enabled_toggle.set_value(ac_on)
            if ac_conn:
                self.ac_conn_badge.configure(text=f"收菜页已连接 ({ac_tid}…)", bg=COLORS["green_soft"], fg=COLORS["green_fg"])
                self.ac_route_lbl.configure(text=f"当前收菜页：{ac_hash or '(loading)'}  (待结算 {ac.unclaimed_count} 个)")
            else:
                self.ac_conn_badge.configure(text="未连接收菜页", bg=COLORS["red_soft"], fg=COLORS["red_fg"])
                self.ac_route_lbl.configure(
                    text="当前收菜页：未绑定（可点击下方按钮在后台新建，或手动新开 #quest/assist/unclaimed）"
                )
            self.ac_status_lbl.configure(
                text=(
                    f"状态：{ac_status}  |  统计：已收菜 {acs['collected']} 场 | "
                    f"冲突恢复 {acs['conflicts']} 次"
                )
            )

            # 同步圣遗物自动强化卡片状态
            if art.enhancing:
                self.art_badge.configure(text=f"强化中 #{art.artifact_id}", bg=COLORS["green_soft"], fg=COLORS["green_fg"])
            elif art.bound and art.connected:
                self.art_badge.configure(text=f"已绑定 #{art.artifact_id or '…'}", bg=COLORS["accent_soft"], fg=COLORS["accent_text"])
            elif art.bound:
                self.art_badge.configure(text="重连中…", bg=COLORS["yellow_soft"], fg=COLORS["yellow"])
            else:
                self.art_badge.configure(text="未绑定", bg=COLORS["red_soft"], fg=COLORS["red_fg"])

            if art.bound and art.artifact_name:
                cup_str = f"{art.cup_count:,}" if art.cup_count >= 0 else "--"
                rst_str = f" | 重置石：{art.reset_treasure_count:,}" if art.reset_treasure_count >= 0 else ""
                self.art_info_lbl.configure(
                    text=f"当前绑定：{art.artifact_name} (#{art.artifact_id}) · Lv {art.artifact_level}  |  武器杯：{cup_str}{rst_str}",
                    fg=COLORS["fg"],
                )
            else:
                self.art_info_lbl.configure(
                    text="请先在独立 Chrome 标签页打开目标圣遗物（#artifact/detail/…），再点「绑定圣遗物页」（窗口保持未最小化）",
                    fg=COLORS["muted"],
                )

            if self._art_skill_var.get() != art_target_skill:
                self._art_skill_var.set(art_target_skill)
            self._refresh_art_skill_cards(art.skills)

            art_win_on = bool(self.config.get("artifact_notify_win", True))
            art_push_on = bool(self.config.get("artifact_notify_pushdeer", False))
            self._art_win_notify_var.set(art_win_on)
            self.art_win_notify_toggle.set_value(art_win_on)
            self._art_push_notify_var.set(art_push_on)
            self.art_push_notify_toggle.set_value(art_push_on)

            tlv_txt = f"Lv {art_target_lv}"
            if self._art_target_lv_var.get() != tlv_txt:
                self._art_target_lv_var.set(tlv_txt)
            strat_lbl = self._art_strat_label_by_key.get(art_strat, ARTIFACT_STRATEGIES[0][1])
            if self._art_strat_var.get() != strat_lbl:
                self._art_strat_var.set(strat_lbl)

            self.art_status_lbl.configure(
                text=(
                    f"状态：{art.status_text}  |  本件累计：强化 {art_s['enhances']} 次 · "
                    f"重置 {art_s['resets']} 次 · 耗杯 {art_s['cups_used']} · 耗石 {art_s['treasure_used']}"
                )
            )

            self._refresh_float_btn()

        if self._active_tab == "farm":
            self.farm_panel.refresh()
        elif self._active_tab == "special_drops":
            self.special_drops_panel.refresh()
        elif self._active_tab == "raid_catalog":
            self.raid_catalog_panel.refresh()
        elif self._active_tab == "autohost":
            self.autohost_panel.refresh()
        elif self._active_tab == "battle_record":
            self.battle_record_panel.refresh()

        cur_db_ver = self.engine.raid_db.version
        if cur_db_ver != self._last_raid_db_ver:
            self._last_raid_db_ver = cur_db_ver
            if self._boss_list_display_sig() != self._last_boss_list_sig:
                self._render_boss_list()
            if self._aj_list_display_sig() != self._last_aj_list_sig:
                self._render_aj_raid_list()

        self.floating.refresh()

    def _mk_btn(self, parent: tk.Misc, text: str, variant_or_bg: str, cmd) -> ModernButton:
        kw: dict[str, object] = {
            "font": (FONT_UI, 9, "bold"),
            "padx": self._s(13),
            "pady": self._s(5),
            "radius": self._s(7),
        }
        if variant_or_bg.startswith("#"):
            kw["bg"] = variant_or_bg
        else:
            kw["variant"] = variant_or_bg
        return ModernButton(parent, text=text, command=cmd, **kw)  # type: ignore[arg-type]

    # ---------------- main tab manual rebind & 10s screenshot preview ----------------

    def _on_rebind_main_tab(self) -> None:
        if self._rebinding_main:
            return
        self._rebinding_main = True
        self._close_rebind_screenshot_popup()
        self.sk_rebind_btn.configure(text="重新绑定中…", state="disabled")
        self._rebind_feedback_text = "正在取消旧绑定并扫描当前可见的选召页…"
        self._rebind_feedback_color = COLORS["accent_text"]
        self._rebind_feedback_until = time.monotonic() + 10.0
        self._last_ui_key = None
        self._refresh_ui()

        def worker() -> None:
            try:
                res = self.engine.rebind_main_tab(capture_screenshot=True)
            except Exception as exc:  # noqa: BLE001
                res = {
                    "ok": False,
                    "message": f"重绑异常：{exc}",
                    "target_id": "",
                    "url": "",
                    "hash": "",
                    "focused": False,
                    "screenshot_png": None,
                }
            try:
                self.root.after(0, lambda r=res: self._finish_rebind_main_tab(r))
            except tk.TclError:
                pass

        threading.Thread(target=worker, name="main-rebind", daemon=True).start()

    def _finish_rebind_main_tab(self, res: dict) -> None:
        self._rebinding_main = False
        try:
            self.sk_rebind_btn.configure(text="取消并重新绑定", state="normal")
        except tk.TclError:
            return

        ok = bool(res.get("ok"))
        msg = str(res.get("message") or ("重绑成功" if ok else "重绑失败"))
        self._rebind_feedback_text = msg
        self._rebind_feedback_color = COLORS["green_fg"] if ok else COLORS["yellow"]
        self._rebind_feedback_until = time.monotonic() + (8.0 if ok else 10.0)
        self._last_ui_key = None
        self._refresh_ui()

        if ok:
            png_bytes = res.get("screenshot_png")
            if isinstance(png_bytes, (bytes, bytearray)) and png_bytes:
                self._show_rebind_screenshot_popup(
                    bytes(png_bytes),
                    target_id=str(res.get("target_id") or ""),
                    hash_str=str(res.get("hash") or ""),
                    ttl_s=10,
                )

    def _close_rebind_screenshot_popup(self) -> None:
        if self._rebind_preview_after_id is not None:
            try:
                self.root.after_cancel(self._rebind_preview_after_id)
            except tk.TclError:
                pass
            self._rebind_preview_after_id = None
        win = self._rebind_preview_win
        self._rebind_preview_win = None
        self._rebind_preview_photo = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _load_screenshot_photo(self, png_bytes: bytes, max_w: int, max_h: int) -> tk.PhotoImage | None:
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix="hitosi_rebind_", suffix=".png")
            os.close(fd)
            tmp_path = Path(tmp_name)
            if convert_to_png_gdiplus(png_bytes, tmp_path, max_w=max_w, max_h=max_h) and tmp_path.exists():
                return tk.PhotoImage(file=str(tmp_path))
        except Exception:  # noqa: BLE001
            pass
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        try:
            b64 = base64.b64encode(png_bytes).decode("ascii")
            return tk.PhotoImage(data=b64)
        except Exception:  # noqa: BLE001
            return None

    def _show_rebind_screenshot_popup(
        self,
        png_bytes: bytes,
        *,
        target_id: str = "",
        hash_str: str = "",
        ttl_s: int = 10,
    ) -> tk.Toplevel | None:
        """展示主战页重绑成功截图确认窗，ttl_s 秒后自动销毁（仅手动重绑成功时触发）。"""
        self._close_rebind_screenshot_popup()
        photo = self._load_screenshot_photo(png_bytes, max_w=self._s(420), max_h=self._s(520))
        if photo is None:
            return None

        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("主战页重绑确认")
        win.configure(bg=COLORS["bg"])
        win.resizable(False, False)
        win.attributes("-topmost", True)
        apply_dark_titlebar(win)

        outer = tk.Frame(
            win, bg=COLORS["card"], padx=self._s(12), pady=self._s(10),
            highlightthickness=1, highlightbackground=COLORS["accent_border"],
        )
        outer.pack(fill="both", expand=True)

        hdr = tk.Frame(outer, bg=COLORS["card"])
        hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            hdr, text="主战页重绑成功", bg=COLORS["card"], fg=COLORS["green_fg"],
            font=(FONT_UI, 10, "bold"),
        ).pack(side="left")
        tid_txt = f"{target_id[:12]}…" if target_id else ""
        if tid_txt:
            tk.Label(
                hdr, text=tid_txt, bg=COLORS["accent_soft"], fg=COLORS["accent_text"],
                font=(FONT_MONO, 8, "bold"), padx=self._s(6), pady=self._s(1),
            ).pack(side="right")

        if hash_str:
            tk.Label(
                outer, text=hash_str, bg=COLORS["card"], fg=COLORS["muted"],
                font=(FONT_MONO, 8), anchor="w", wraplength=self._s(420),
            ).pack(fill="x", pady=(0, self._s(6)))

        img_wrap = tk.Frame(
            outer, bg=COLORS["surface"], padx=self._s(3), pady=self._s(3),
            highlightthickness=1, highlightbackground=COLORS["border_strong"],
        )
        img_wrap.pack()
        img_lbl = tk.Label(img_wrap, image=photo, bg=COLORS["surface"], bd=0)
        img_lbl.pack()

        footer = tk.Frame(outer, bg=COLORS["card"])
        footer.pack(fill="x", pady=(self._s(8), 0))
        countdown_lbl = tk.Label(
            footer,
            text=f"请核对绑定页面 · {max(1, int(ttl_s))}s 后自动销毁",
            bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8),
        )
        countdown_lbl.pack(side="left")
        self._mk_btn(footer, "关闭", "secondary", self._close_rebind_screenshot_popup).pack(side="right")

        self._rebind_preview_win = win
        self._rebind_preview_photo = photo
        win.protocol("WM_DELETE_WINDOW", self._close_rebind_screenshot_popup)

        place_window_near_parent(win, self.root)
        win.deiconify()

        remain = [max(1, int(ttl_s))]

        def _tick() -> None:
            if self._rebind_preview_win is not win:
                return
            remain[0] -= 1
            if remain[0] <= 0:
                self._close_rebind_screenshot_popup()
                return
            try:
                countdown_lbl.configure(text=f"请核对绑定页面 · {remain[0]}s 后自动销毁")
                self._rebind_preview_after_id = self.root.after(1000, _tick)
            except tk.TclError:
                self._close_rebind_screenshot_popup()

        self._rebind_preview_after_id = self.root.after(1000, _tick)
        return win

    def _shutdown(self, *, join_threads: bool = False) -> None:
        if not self._running:
            return
        self._running = False
        if self._resize_after_id is not None:
            try:
                self.root.after_cancel(self._resize_after_id)
            except tk.TclError:
                pass
            self._resize_after_id = None
        self._nav_bubble.destroy()
        self._close_rebind_screenshot_popup()
        self._commit_all_settings()
        try:
            if self.root.state() != "withdrawn":
                self.config.set("hub_geometry", self.root.geometry())
        except Exception:  # noqa: BLE001
            pass
        self.engine.stop()
        self.hotkeys.stop()
        if self.tray is not None:
            self.tray.stop()
        if join_threads:
            try:
                if self.hotkeys.is_alive():
                    self.hotkeys.join(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
            if self.tray is not None:
                try:
                    if self.tray.is_alive():
                        self.tray.join(timeout=1.0)
                except Exception:  # noqa: BLE001
                    pass
        try:
            self.root.after(120, self.root.destroy)
        except tk.TclError:
            pass

    def restart(self) -> None:
        """优雅停止当前实例并请求入口进程在释放单实例锁后重新拉起程序。"""
        if not self._running:
            return
        self.restart_requested = True
        self.log.info("Core", "正在重启程序…")
        self._shutdown(join_threads=True)

    def quit(self) -> None:
        self.restart_requested = False
        self._shutdown(join_threads=False)

    def run(self) -> None:
        self.root.mainloop()
