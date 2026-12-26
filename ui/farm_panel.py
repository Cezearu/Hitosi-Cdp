"""肝度统计与统一出货通知面板（FarmPanel）。

特性：
  - 仿 HitosiScript 月历视图（北京时间 UTC+8）：每格直接展示当日 AP / BP，点击日期查看当日 Boss 击杀与掉落；
  - 零闪烁静态增量更新：收菜结算时仅原地刷新数字与追加新增条目，绝不整页重绘、绝不跳动滚动条；
  - 掉落物仅在手动点击右上角「排序」按钮时重新排序，平时保持静态位置；
  - Boss 击杀次数仅展示 Boss 头像（56×56），悬停弹出对话气泡显示名称与等级；
  - 掉落物图标放大 1.5 倍（66×66），悬停气泡仅显示干净物品名与数量（不展示 key/img 等技术参数），点击切换「出货通知」；
  - 100% 兼容导入/导出旧版 HitosiScript 的 JSON 备份。
"""

from __future__ import annotations

import calendar
import json
import math
import tkinter as tk
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Any, Callable

from core.config import ConfigStore
from core.image_cache import ImageCache
from core.raid_db import RaidCatalog
from modules.farm_stats import FARM_TZ, FarmStatsModule, get_farm_date, parse_watch_input
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    HoverBubble,
    ModernButton,
    ScrollableFrame,
    ToggleButton,
    make_card,
    style_entry,
)

__all__ = ["FarmPanel", "format_ap_with_elixirs"]

_BOSS_ICON_SIZE = (56, 56)
_QUEST_THUMB_SIZE = (76, 54)
_ITEM_ICON_SIZE = (66, 66)
_QUEST_COLS = 6
_REWARD_COLS = 6
_HALF_ELIXIR_AP = 75


def format_ap_with_elixirs(ap_val: int) -> str:
    """格式化 AP / AAP 数值，追加向上取整的小红瓶数（1 瓶小红 = 75 AP）。"""
    n = max(0, int(ap_val or 0))
    pots = math.ceil(n / _HALF_ELIXIR_AP) if n > 0 else 0
    return f"{n:,}（{pots:,}瓶小红）"


class FarmPanel(tk.Frame):
    PERIODS = [
        ("date", "按日"),
        ("week", "本周"),
        ("month", "本月"),
        ("last7", "近7日"),
        ("all", "全部"),
    ]

    def __init__(
        self,
        parent: tk.Misc,
        farm: FarmStatsModule,
        cache: ImageCache,
        config: ConfigStore,
        *,
        scale: float = 1.0,
        on_test_notify: Callable[[], None] | None = None,
        raid_db: RaidCatalog | None = None,
    ) -> None:
        super().__init__(
            parent,
            bg=COLORS["bg"],
            padx=max(1, int(round(14 * scale))),
            pady=max(1, int(round(10 * scale))),
        )
        self.farm = farm
        self.cache = cache
        self.config = config
        self.raid_db = raid_db
        self._scale = max(1.0, scale)
        self._on_test_notify = on_test_notify

        tz_now = datetime.now(timezone.utc).astimezone(FARM_TZ)
        self._cal_year = tz_now.year
        self._cal_month = tz_now.month
        self._selected_date = tz_now.strftime("%Y-%m-%d")
        self._period = "date"  # 默认选中今日按日视图，点月历任意天即时切换
        self._reward_sort_mode = "acquire"  # 点击排序按钮时切换 acquire <-> count
        self._rewards_expanded = False  # 默认仅展示出货登记/外层固定物品，点展开查看全部掉落

        self._watch_url_var = tk.StringVar(value="")
        self._watch_name_var = tk.StringVar(value="")

        self._photo_refs: dict[str, tk.PhotoImage] = {}
        self._period_btns: dict[str, ModernButton] = {}
        self._cal_rendered_ym: tuple[int, int] | None = None
        self._cal_cells: dict[str, dict[str, Any]] = {}

        # 静态增量更新缓存（按当前筛选上下文 key 维护，不销毁重画）
        self._active_scope_key: tuple | None = None
        self._last_data_version: int = -1
        self._last_watch_sig: tuple | None = None
        self._last_pinned_sig: tuple | None = None
        self._last_notify_sig: tuple[bool, bool, bool] | None = None

        self._quest_order: list[str] = []
        self._quest_cells: dict[str, dict[str, Any]] = {}
        self._quest_empty_lbl: tk.Label | None = None
        self._quest_cols: int = _QUEST_COLS

        self._all_rewards_cache: list[dict[str, Any]] = []
        self._reward_order: list[str] = []
        self._reward_cells: dict[str, dict[str, Any]] = {}
        self._reward_empty_lbl: tk.Label | None = None
        self._reward_cols: int = _REWARD_COLS
        self._compact_mode: bool = False

        self._bubble = HoverBubble(self.winfo_toplevel())
        self._destroyed = False

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy)
        self.refresh(force=True)

    def set_compact(self, compact: bool, content_w: int = 0) -> None:
        compact_b = bool(compact)
        avail = max(self._s(340), content_w - self._s(52)) if content_w > 0 else self._s(440 if compact_b else 680)
        new_q_cols = max(3, min(_QUEST_COLS, avail // self._s(94)))
        new_r_cols = max(3, min(_REWARD_COLS, avail // self._s(86)))
        mode_changed = compact_b != self._compact_mode
        q_changed = new_q_cols != self._quest_cols
        r_changed = new_r_cols != self._reward_cols
        self._compact_mode = compact_b
        self._quest_cols = new_q_cols
        self._reward_cols = new_r_cols
        try:
            if mode_changed:
                self._layout_kpi_cards()
                self._layout_top_bar()
                self._layout_watch_inputs()
            if q_changed and self._quest_order:
                for idx, qid in enumerate(self._quest_order):
                    rec = self._quest_cells.get(qid)
                    if rec and rec["frame"].winfo_exists():
                        r, c = divmod(idx, self._quest_cols)
                        rec["frame"].grid_configure(row=r, column=c)
            if r_changed and self._reward_order:
                for idx, rk in enumerate(self._reward_order):
                    rec = self._reward_cells.get(rk)
                    if rec and rec["frame"].winfo_exists():
                        r, c = divmod(idx, self._reward_cols)
                        rec["frame"].grid_configure(row=r, column=c)
        except tk.TclError:
            pass

    def _layout_top_bar(self) -> None:
        if self._compact_mode:
            self._io_btns.pack_forget()
            self._io_btns.pack(in_=self._top_row2, side="left")
            if not self._top_row2.winfo_ismapped():
                self._top_row2.pack(fill="x", pady=(self._s(6), 0), after=self._top_row1)
        else:
            self._io_btns.pack_forget()
            self._io_btns.pack(in_=self._top_row1, side="right")
            if self._top_row2.winfo_ismapped():
                self._top_row2.pack_forget()

    def _layout_kpi_cards(self) -> None:
        cols = 2 if self._compact_mode else 4
        for idx, box in enumerate(self._kpi_boxes):
            box.grid_forget()
            r, c = divmod(idx, cols)
            pad_l = 0 if c == 0 else self._s(6)
            pad_t = 0 if r == 0 else self._s(6)
            box.grid(row=r, column=c, sticky="nsew", padx=(pad_l, 0), pady=(pad_t, 0))
        for c in range(4):
            self._kpi_row.columnconfigure(
                c,
                weight=1 if c < cols else 0,
                uniform="kpi_col" if c < cols else "",
            )

    def _layout_watch_inputs(self) -> None:
        if self._compact_mode:
            self._wn_name_grp.pack_forget()
            self._wn_name_grp.pack(in_=self._wn_add_row2, side="left")
            if not self._wn_add_row2.winfo_ismapped():
                self._wn_add_row2.pack(fill="x", pady=(self._s(4), self._s(5)), after=self._wn_add_row1)
            self._wn_ent_url.configure(width=24)
        else:
            self._wn_name_grp.pack_forget()
            self._wn_name_grp.pack(in_=self._wn_add_row1, side="left")
            if self._wn_add_row2.winfo_ismapped():
                self._wn_add_row2.pack_forget()
            self._wn_ent_url.configure(width=28)

    def _on_destroy(self, event=None) -> None:
        if event is None or event.widget == self:
            self._destroyed = True
            self._bubble.destroy()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _mk_btn(self, parent: tk.Misc, text: str, variant_or_bg: str, cmd) -> ModernButton:
        kw: dict[str, Any] = {
            "font": (FONT_UI, 8, "bold"),
            "padx": self._s(10),
            "pady": self._s(4),
            "radius": self._s(6),
        }
        if variant_or_bg.startswith("#"):
            kw["bg"] = variant_or_bg
        else:
            kw["variant"] = variant_or_bg
        return ModernButton(parent, text=text, command=cmd, **kw)

    # ==========================================================================
    # 布局构建（一次性创建静态骨架）
    # ==========================================================================

    def _build_ui(self) -> None:
        # ---- 顶部工具栏：周期切换 + 备份导入导出 ----
        top_wrap = tk.Frame(self, bg=COLORS["bg"])
        top_wrap.pack(fill="x", pady=(0, self._s(8)))
        top = tk.Frame(top_wrap, bg=COLORS["bg"])
        top.pack(fill="x")
        self._top_row1 = top
        self._top_row2 = tk.Frame(top_wrap, bg=COLORS["bg"])

        for key, label in self.PERIODS:
            btn = ModernButton(
                top,
                text=label,
                command=lambda k=key: self._set_period(k),
                variant="ghost",
                font=(FONT_UI, 9, "bold"),
                padx=self._s(10),
                pady=self._s(4),
                radius=self._s(7),
            )
            btn.pack(side="left", padx=(0, self._s(5)))
            self._period_btns[key] = btn

        self._io_btns = tk.Frame(top_wrap, bg=COLORS["bg"])
        self._io_btns.pack(in_=top, side="right")
        self._mk_btn(self._io_btns, "导入备份", "primary", self._import_json).pack(side="left", padx=(0, self._s(6)))
        self._mk_btn(self._io_btns, "导出 JSON", "secondary", self._export_json).pack(side="left")

        # ---- 可滚动主体（全局滚轮直驱，无需点击） ----
        self.sf = ScrollableFrame(self, bg=COLORS["bg"])
        self.sf.pack(fill="both", expand=True)
        body = self.sf.inner

        # 1. 四项概览 KPI 卡（宽窗 4 列、紧凑窗 2×2 自适应）
        kpi_row = tk.Frame(body, bg=COLORS["bg"])
        kpi_row.pack(fill="x", pady=(0, self._s(8)))
        self._kpi_row = kpi_row
        self._kpi_boxes: list[tk.Frame] = []
        self._kpi_labels: dict[str, tk.Label] = {}
        kpi_defs = [
            ("ap", "AP 消耗", COLORS["blue_fg"]),
            ("aap", "AAP 消耗", COLORS["accent_text"]),
            ("bp", "BP 消耗", COLORS["yellow"]),
            ("kills", "Boss 总击杀", COLORS["green_fg"]),
        ]
        for k, title, color in kpi_defs:
            box = make_card(kpi_row, padx=self._s(10), pady=self._s(7))
            tk.Frame(box, bg=color, height=2).pack(fill="x", pady=(0, self._s(5)))
            tk.Label(box, text=title, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(anchor="w")
            val_font = (FONT_MONO, 11, "bold") if k in ("ap", "aap") else (FONT_MONO, 13, "bold")
            val_lbl = tk.Label(box, text="0（0瓶小红）" if k in ("ap", "aap") else "0", bg=COLORS["card"], fg=color, font=val_font, anchor="w")
            val_lbl.pack(anchor="w")
            self._kpi_labels[k] = val_lbl
            self._kpi_boxes.append(box)
        self._layout_kpi_cards()

        # 2. 月历卡片（仿原版 HitosiScript，展示每日 AP / BP，点击日期查看当日详情）
        cal_card = make_card(body, padx=self._s(12), pady=self._s(9))
        cal_card.pack(fill="x", pady=(0, self._s(8)))
        self._cal_card = cal_card

        cal_hdr = tk.Frame(cal_card, bg=COLORS["card"])
        cal_hdr.pack(fill="x", pady=(0, self._s(6)))

        prev_btn = ModernButton(
            cal_hdr, text="◀", command=lambda: self._shift_month(-1),
            variant="secondary", font=(FONT_UI, 8, "bold"),
            padx=self._s(8), pady=self._s(3), radius=self._s(6),
        )
        prev_btn.pack(side="left")

        self.cal_title_lbl = tk.Label(
            cal_hdr, text="", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"), padx=self._s(12),
        )
        self.cal_title_lbl.pack(side="left")

        next_btn = ModernButton(
            cal_hdr, text="▶", command=lambda: self._shift_month(1),
            variant="secondary", font=(FONT_UI, 8, "bold"),
            padx=self._s(8), pady=self._s(3), radius=self._s(6),
        )
        next_btn.pack(side="left")

        today_btn = ModernButton(
            cal_hdr, text="回到今日", command=self._jump_today,
            variant="teal", font=(FONT_UI, 8, "bold"),
            padx=self._s(9), pady=self._s(3), radius=self._s(6),
        )
        today_btn.pack(side="left", padx=(self._s(10), 0))

        self.period_hint_lbl = tk.Label(
            cal_hdr, text="", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="e",
        )
        self.period_hint_lbl.pack(side="right")

        self.cal_grid = tk.Frame(cal_card, bg=COLORS["card"])
        self.cal_grid.pack(fill="x")
        for col in range(7):
            self.cal_grid.columnconfigure(col, weight=1, uniform="cal")

        # 3. Boss 击杀次数卡片（优先 quest 图，无 quest 图回退 Boss 头像）
        q_card = make_card(body, padx=self._s(12), pady=self._s(9))
        q_card.pack(fill="x", pady=(0, self._s(8)))
        q_hdr = tk.Frame(q_card, bg=COLORS["card"])
        q_hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(q_hdr, text="Boss 击杀次数", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 10, "bold")).pack(side="left")

        self.quests_frame = tk.Frame(q_card, bg=COLORS["card"])
        self.quests_frame.pack(fill="x")

        # 4. 掉落物统计卡片（默认仅展示出货登记与外层固定项，可展开查看当日全部掉落）
        r_card = make_card(body, padx=self._s(12), pady=self._s(9))
        r_card.pack(fill="x", pady=(0, self._s(8)))
        r_hdr = tk.Frame(r_card, bg=COLORS["card"])
        r_hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(r_hdr, text="掉落物统计", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 10, "bold")).pack(side="left")
        self.sort_btn = ModernButton(
            r_hdr, text="按数量排序 ⇅", command=self._apply_manual_sort,
            variant="secondary", font=(FONT_UI, 8, "bold"),
            padx=self._s(10), pady=self._s(3), radius=self._s(6),
        )
        self.sort_btn.pack(side="right")
        self.expand_rewards_btn = ModernButton(
            r_hdr, text="展开全部", command=self._toggle_rewards_expanded,
            variant="teal", font=(FONT_UI, 8, "bold"),
            padx=self._s(10), pady=self._s(3), radius=self._s(6),
        )
        self.expand_rewards_btn.pack(side="right", padx=(0, self._s(6)))

        self.rewards_frame = tk.Frame(r_card, bg=COLORS["card"])
        self.rewards_frame.pack(fill="x")

        # 5. 统一「出货通知」配置卡片
        wn_card = make_card(body, padx=self._s(12), pady=self._s(9))
        wn_card.pack(fill="x", pady=(0, self._s(6)))

        wn_hdr = tk.Frame(wn_card, bg=COLORS["card"])
        wn_hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(wn_hdr, text="出货通知", bg=COLORS["card"], fg=COLORS["fg"],
                 font=(FONT_UI, 10, "bold")).pack(side="left")
        self._mk_btn(wn_hdr, "测试通知", "secondary", self._test_notify).pack(side="right")

        wn_sw = tk.Frame(wn_card, bg=COLORS["card"])
        wn_sw.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(wn_sw, text="Windows", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        self.win_notify_toggle = ToggleButton(
            wn_sw,
            value=bool(self.config.get("drop_notify_win_enabled", True)),
            on_toggle=lambda v: self.config.set("drop_notify_win_enabled", v),
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.win_notify_toggle.pack(side="left", padx=(self._s(4), self._s(12)))

        tk.Label(wn_sw, text="PushDeer", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        self.pd_notify_toggle = ToggleButton(
            wn_sw,
            value=bool(self.config.get("drop_notify_pushdeer_enabled", False)),
            on_toggle=lambda v: self.config.set("drop_notify_pushdeer_enabled", v),
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.pd_notify_toggle.pack(side="left", padx=(self._s(4), self._s(12)))

        tk.Label(wn_sw, text="Telegram", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        self.tg_notify_toggle = ToggleButton(
            wn_sw,
            value=bool(self.config.get("drop_notify_tg_enabled", True)),
            on_toggle=lambda v: self.config.set("drop_notify_tg_enabled", v),
            width=4,
            font=(FONT_UI, 8, "bold"),
        )
        self.tg_notify_toggle.pack(side="left", padx=(self._s(4), 0))

        wn_add = tk.Frame(wn_card, bg=COLORS["card"])
        wn_add.pack(fill="x", pady=(0, self._s(5)))
        self._wn_add_row1 = wn_add
        self._wn_add_row2 = tk.Frame(wn_card, bg=COLORS["card"])
        tk.Label(wn_add, text="图片链接：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        ent_url = tk.Entry(
            wn_add, textvariable=self._watch_url_var, width=28,
            font=(FONT_MONO, 8),
        )
        style_entry(ent_url)
        ent_url.pack(side="left", padx=(self._s(4), self._s(6)), ipady=self._s(3))
        self._wn_ent_url = ent_url
        self._wn_name_grp = tk.Frame(wn_card, bg=COLORS["card"])
        self._wn_name_grp.pack(in_=wn_add, side="left")
        tk.Label(self._wn_name_grp, text="备注名：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        ent_nm = tk.Entry(
            self._wn_name_grp, textvariable=self._watch_name_var, width=10,
            font=(FONT_UI, 8),
        )
        style_entry(ent_nm)
        ent_nm.pack(side="left", padx=(self._s(4), self._s(6)), ipady=self._s(3))
        self._mk_btn(self._wn_name_grp, "加入监控", "primary", self._add_watch_from_input).pack(side="left")
        ent_url.bind("<Return>", lambda _e: self._add_watch_from_input())
        ent_nm.bind("<Return>", lambda _e: self._add_watch_from_input())

        self.watch_hint_lbl = tk.Label(
            wn_card, text="",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        )
        self.watch_hint_lbl.pack(fill="x", pady=(0, self._s(4)))

        self.watch_strip = tk.Frame(wn_card, bg=COLORS["card"])
        self.watch_strip.pack(fill="x")

    # ==========================================================================
    # 月历构建（仅在切换月份时重建框架，平时仅原地更新 AP / BP 文本，零闪烁）
    # ==========================================================================

    def _build_calendar_month(self, year: int, month: int) -> None:
        self._cal_rendered_ym = (year, month)
        self._cal_cells.clear()
        for w in self.cal_grid.winfo_children():
            w.destroy()

        self.cal_title_lbl.configure(text=f"{year}年 {month}月")
        headers = ["日", "一", "二", "三", "四", "五", "六"]
        for c, htxt in enumerate(headers):
            tk.Label(
                self.cal_grid, text=htxt, bg=COLORS["card"], fg=COLORS["muted"],
                font=(FONT_UI, 8, "bold"), pady=self._s(2),
            ).grid(row=0, column=c, sticky="ew")

        cal = calendar.Calendar(firstweekday=6)  # 周日打头，与原版 HitosiScript 一致
        weeks = cal.monthdatescalendar(year, month)
        for r_idx, week in enumerate(weeks, start=1):
            for c_idx, day_dt in enumerate(week):
                ds = day_dt.strftime("%Y-%m-%d")
                is_other = day_dt.month != month
                cell = tk.Frame(
                    self.cal_grid, bg=COLORS["surface"], padx=self._s(4), pady=self._s(3),
                    highlightthickness=1, highlightbackground=COLORS["border"], cursor="hand2",
                )
                cell.grid(row=r_idx, column=c_idx, sticky="nsew", padx=1, pady=1)

                num_lbl = tk.Label(
                    cell, text=str(day_dt.day), bg=COLORS["surface"],
                    fg=COLORS["muted_dim"] if is_other else COLORS["fg"],
                    font=(FONT_MONO, 9, "bold"), anchor="w", cursor="hand2",
                )
                num_lbl.pack(fill="x")

                ap_lbl = tk.Label(
                    cell, text=" ", bg=COLORS["surface"], fg=COLORS["accent_text"],
                    font=(FONT_MONO, 7), anchor="w", cursor="hand2",
                )
                ap_lbl.pack(fill="x")

                bp_lbl = tk.Label(
                    cell, text=" ", bg=COLORS["surface"], fg=COLORS["yellow"],
                    font=(FONT_MONO, 7), anchor="w", cursor="hand2",
                )
                bp_lbl.pack(fill="x")

                for w in (cell, num_lbl, ap_lbl, bp_lbl):
                    w.bind("<Button-1>", lambda _e, d=ds, oth=is_other: self._on_click_date(d, oth))

                self._cal_cells[ds] = {
                    "frame": cell,
                    "num": num_lbl,
                    "ap": ap_lbl,
                    "bp": bp_lbl,
                    "other": is_other,
                }

    def _update_calendar_cells_inplace(self, today_str: str) -> None:
        if self._cal_rendered_ym != (self._cal_year, self._cal_month):
            self._build_calendar_month(self._cal_year, self._cal_month)

        summary = self.farm.get_month_summary(self._cal_year, self._cal_month)
        # 相邻月灰格也允许展示简要数据（若跨月）
        prev_y, prev_m = (self._cal_year - 1, 12) if self._cal_month == 1 else (self._cal_year, self._cal_month - 1)
        next_y, next_m = (self._cal_year + 1, 1) if self._cal_month == 12 else (self._cal_year, self._cal_month + 1)
        summary.update(self.farm.get_month_summary(prev_y, prev_m))
        summary.update(self.farm.get_month_summary(next_y, next_m))

        for ds, ref in self._cal_cells.items():
            info = summary.get(ds)
            is_other = ref["other"]
            is_sel = (ds == self._selected_date and self._period == "date")
            is_today = (ds == today_str)

            if is_sel:
                bg = COLORS["accent_soft"]
                bd = COLORS["accent"]
            elif info:
                if is_other:
                    bg = "#0d1016"
                else:
                    score = int(info.get("ap", 0) or 0) + int(info.get("bp", 0) or 0) * 3
                    if score >= 1200:
                        bg = COLORS["heat_3"]
                    elif score >= 600:
                        bg = COLORS["heat_2"]
                    else:
                        bg = COLORS["heat_1"]
                bd = COLORS["yellow"] if is_today else COLORS["border_strong"]
            else:
                bg = COLORS["surface"] if not is_other else "#08090c"
                bd = COLORS["yellow"] if is_today else COLORS["border"]

            ref["frame"].configure(bg=bg, highlightbackground=bd)
            ref["num"].configure(
                bg=bg,
                fg=COLORS["yellow"] if is_today else (COLORS["muted_dim"] if is_other else (COLORS["accent_text"] if is_sel else COLORS["fg"])),
            )
            if info:
                ap_v = info.get("ap", 0)
                bp_v = info.get("bp", 0)
                ref["ap"].configure(bg=bg, text=f"AP {ap_v}" if ap_v else " ")
                ref["bp"].configure(bg=bg, text=f"BP {bp_v}" if bp_v else " ")
            else:
                ref["ap"].configure(bg=bg, text=" ")
                ref["bp"].configure(bg=bg, text=" ")

    # ==========================================================================
    # 用户交互
    # ==========================================================================

    def _shift_month(self, delta: int) -> None:
        m = self._cal_month + delta
        y = self._cal_year
        if m < 1:
            m = 12
            y -= 1
        elif m > 12:
            m = 1
            y += 1
        self._cal_year, self._cal_month = y, m
        self._selected_date = f"{y:04d}-{m:02d}-01"
        self.refresh(force=True)

    def _jump_today(self) -> None:
        today = get_farm_date()
        self._cal_year = int(today[:4])
        self._cal_month = int(today[5:7])
        self._selected_date = today
        self._period = "date"
        self.refresh(force=True)

    def _on_click_date(self, date_str: str, is_other_month: bool) -> None:
        self._selected_date = date_str
        self._period = "date"
        if is_other_month:
            self._cal_year = int(date_str[:4])
            self._cal_month = int(date_str[5:7])
        self.refresh(force=True)

    def _set_period(self, key: str) -> None:
        self._period = key
        self.refresh(force=True)

    def _apply_manual_sort(self) -> None:
        """仅在手动点击「排序」按钮时才对当前掉落物执行一次重排。"""
        self._reward_sort_mode = "count" if self._reward_sort_mode == "acquire" else "acquire"
        self.sort_btn.configure(
            text="按获得顺序 ⇅" if self._reward_sort_mode == "count" else "按数量排序 ⇅"
        )
        agg = self.farm.aggregate(
            self._period,
            target_date=self._selected_date,
            reward_sort=self._reward_sort_mode,
        )
        self._rebuild_rewards_grid(agg["rewards"])

    def _test_notify(self) -> None:
        if self._on_test_notify is not None:
            self._on_test_notify()

    def _add_watch_from_input(self) -> None:
        raw = self._watch_url_var.get().strip()
        nm = self._watch_name_var.get().strip()
        parsed = parse_watch_input(raw, name=nm)
        if not parsed:
            self.watch_hint_lbl.configure(text="请输入有效的 GBF 物品图片链接或物品 ID", fg=COLORS["red_fg"])
            return
        ok, msg = self.farm.add_watch_item(key=parsed["key"], img_id=parsed["imgId"], name=parsed["name"])
        self.watch_hint_lbl.configure(text=msg, fg=COLORS["green_fg"] if ok else COLORS["yellow"])
        if ok:
            self._watch_url_var.set("")
            self._watch_name_var.set("")
            self.refresh(force=True)

    def _toggle_rewards_expanded(self) -> None:
        self._rewards_expanded = not self._rewards_expanded
        self._rebuild_rewards_grid(self._all_rewards_cache)

    def _on_toggle_watch_item(self, item: dict[str, Any]) -> None:
        key = str(item.get("key", ""))
        img_id = str(item.get("imgId", ""))
        added = self.farm.toggle_watch_item(
            key=key,
            img_id=img_id,
            name=str(item.get("name", "")),
        )
        label = item.get("name") or "该物品"
        self.watch_hint_lbl.configure(
            text=f"{'★ 已加入出货通知' if added else '已移出出货通知'}：{label}",
            fg=COLORS["green_fg"] if added else COLORS["muted"],
        )
        self._sync_watch_visuals_inplace(
            rebuild_if_collapsed=(not self._rewards_expanded and not self.farm.is_default_visible_reward(key=key, img_id=img_id))
        )

    def _on_toggle_pinned_item(self, item: dict[str, Any]) -> None:
        key = str(item.get("key", ""))
        img_id = str(item.get("imgId", ""))
        added = self.farm.toggle_pinned_item(
            key=key,
            img_id=img_id,
            name=str(item.get("name", "")),
        )
        label = item.get("name") or "该物品"
        self.watch_hint_lbl.configure(
            text=f"{'◆ 已加入外层默认显示' if added else '已取消外层默认显示'}：{label}",
            fg=COLORS["accent_text"] if added else COLORS["muted"],
        )
        self._sync_watch_visuals_inplace(
            rebuild_if_collapsed=(not self._rewards_expanded and not self.farm.is_default_visible_reward(key=key, img_id=img_id))
        )

    def _export_json(self) -> None:
        data = self.farm.export_backup_json()
        default_name = f"hitosi_farm_backup_{data['farmToday'].get('date', 'today')}.json"
        top = self.winfo_toplevel()
        path = filedialog.asksaveasfilename(
            title="导出肝度统计 JSON 备份",
            defaultextension=".json",
            initialfile=default_name,
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            parent=top,
        )
        if not path:
            return
        try:
            Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            messagebox.showinfo("导出成功", f"已导出兼容 HitosiScript 的肝度备份：\n{path}", parent=top)
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc), parent=top)

    def _import_json(self) -> None:
        top = self.winfo_toplevel()
        path = filedialog.askopenfilename(
            title="导入肝度统计 JSON 备份（兼容旧版 HitosiScript）",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            parent=top,
        )
        if not path:
            return
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            messagebox.showerror("导入失败", f"读取文件失败：{exc}", parent=top)
            return
        ok, msg = self.farm.import_backup_json(raw)
        if ok:
            self.refresh(force=True)
            messagebox.showinfo("导入成功", msg, parent=top)
        else:
            messagebox.showwarning("导入失败", msg, parent=top)

    # ==========================================================================
    # 图片原地异步回填（单格更新，绝不触发整页重绘）
    # ==========================================================================

    def _load_photo(self, path: Path | None) -> tk.PhotoImage | None:
        if path is None or not path.exists():
            return None
        key = str(path)
        cached = self._photo_refs.get(key)
        if cached is not None:
            return cached
        try:
            img = tk.PhotoImage(file=key)
            self._photo_refs[key] = img
            return img
        except Exception:  # noqa: BLE001
            return None

    def _bind_image_callback(self, target_lbl: tk.Label, img_path: Path) -> None:
        def _apply() -> None:
            if self._destroyed:
                return
            try:
                if not target_lbl.winfo_exists():
                    return
                photo = self._load_photo(img_path)
                if photo is not None:
                    target_lbl.configure(image=photo, text="", width=0, height=0)
            except tk.TclError:
                pass

        try:
            self.after(0, _apply)
        except Exception:  # noqa: BLE001
            pass

    # ==========================================================================
    # 静态增量刷新主入口
    # ==========================================================================

    def refresh(self, *, force: bool = False) -> None:
        if self._destroyed:
            return

        watch_items = self.farm.get_watch_items()
        watch_sig = tuple((w["key"], w["imgId"], w["name"]) for w in watch_items)
        pinned_items = self.farm.get_pinned_items()
        pinned_sig = tuple((p["key"], p["imgId"], p["name"]) for p in pinned_items)
        win_on = bool(self.config.get("drop_notify_win_enabled", True))
        pd_on = bool(self.config.get("drop_notify_pushdeer_enabled", False))
        tg_on = bool(self.config.get("drop_notify_tg_enabled", True))
        notify_sig = (win_on, pd_on, tg_on)
        scope_key = (self._period, self._selected_date, self._cal_year, self._cal_month)
        ver = self.farm.data_version

        if (
            not force
            and scope_key == self._active_scope_key
            and ver == self._last_data_version
            and watch_sig == self._last_watch_sig
            and pinned_sig == self._last_pinned_sig
            and notify_sig == self._last_notify_sig
        ):
            return

        scope_changed = (scope_key != self._active_scope_key)
        watch_changed = (watch_sig != self._last_watch_sig)
        pinned_changed = (pinned_sig != self._last_pinned_sig)
        self._active_scope_key = scope_key
        self._last_data_version = ver
        self._last_watch_sig = watch_sig
        self._last_pinned_sig = pinned_sig
        self._last_notify_sig = notify_sig

        # 周期按钮高亮
        for k, btn in self._period_btns.items():
            active = k == self._period
            btn.set_variant("primary" if active else "ghost")

        self.win_notify_toggle.set_value(win_on)
        self.pd_notify_toggle.set_value(pd_on)
        self.tg_notify_toggle.set_value(tg_on)

        # 聚合统计（不触发自动重排：reward_sort='acquire' 保持稳定顺序，仅手动点排序按钮时重排）
        agg = self.farm.aggregate(
            self._period,
            target_date=self._selected_date,
            reward_sort=self._reward_sort_mode,
        )

        # 1. 月历原地更新（切换月份才建骨架）
        self._update_calendar_cells_inplace(agg["today"])

        # 2. KPI 原地更新
        self._kpi_labels["ap"].configure(text=format_ap_with_elixirs(agg["ap"]))
        self._kpi_labels["aap"].configure(text=format_ap_with_elixirs(agg["aap"]))
        self._kpi_labels["bp"].configure(text=f"{agg['bp']:,}")
        self._kpi_labels["kills"].configure(text=f"{agg['total_kills']:,}")
        self.period_hint_lbl.configure(
            text=f"UTC+8  {agg['range_label']}  ·  掉落 {len(agg['rewards'])} 种"
        )

        # 3. Boss 击杀 & 掉落物：仅切换日期/周期或折叠态过滤集合变化时重建，实时新增数据严格走增量原地更新（零闪烁）
        if scope_changed or force:
            self._rebuild_quests_grid(agg["quests"])
            self._rebuild_rewards_grid(agg["rewards"])
        else:
            self._update_quests_incremental(agg["quests"])
            if (watch_changed or pinned_changed) and not self._rewards_expanded:
                self._rebuild_rewards_grid(agg["rewards"])
            else:
                self._update_rewards_incremental(agg["rewards"])

        # 4. 监控条仅监控列表变化或 force 时更新
        if watch_changed or pinned_changed or force:
            self._render_watch_strip(watch_items)
            if not scope_changed and not force and self._rewards_expanded:
                self._sync_watch_visuals_inplace()

    # ==========================================================================
    # Boss 击杀次数（仅头像 + 悬停对话气泡，静态增量）
    # ==========================================================================

    def _make_boss_bubble_text(self, q: dict[str, Any]) -> str:
        qid = str(q.get("questId") or "").strip()
        name = str(q.get("bossName") or "").strip() or f"副本 #{qid}"
        cnt = int(q.get("count", 0) or 0)
        lines = [f"{name}"]
        entry = None
        if self.raid_db is not None:
            entry = self.raid_db.get(qid) if qid else None
            if entry is None and name:
                entry = self.raid_db.find_by_boss_name(name)
        if entry is not None and entry.chapter_name and entry.chapter_name != name:
            lines.append(f"{entry.chapter_name}  ·  击杀 ×{cnt}")
        else:
            lines.append(f"击杀 ×{cnt}")
        if entry is not None and self.raid_db is not None:
            ctx = self.raid_db.get_context_label(entry)
            if ctx:
                lines.append(f"归属：{ctx}")
            extra_parts: list[str] = []
            if entry.note:
                extra_parts.append(f"备注：{entry.note}")
            elif entry.aliases:
                extra_parts.append(f"别名：{entry.aliases[0]}")
            if extra_parts:
                lines.append("  ".join(extra_parts))
        return "\n".join(lines)

    def _rebuild_quests_grid(self, quests: list[dict[str, Any]]) -> None:
        self._bubble.hide()
        for w in self.quests_frame.winfo_children():
            w.destroy()
        self._quest_cells.clear()
        self._quest_order.clear()
        self._quest_empty_lbl = None

        if not quests:
            self._quest_empty_lbl = tk.Label(
                self.quests_frame, text="暂无 Boss 击杀记录",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(6),
            )
            self._quest_empty_lbl.pack(fill="x")
            return

        for q in quests:
            self._append_quest_cell(q)

    def _append_quest_cell(self, q: dict[str, Any]) -> None:
        if self._quest_empty_lbl is not None:
            self._quest_empty_lbl.destroy()
            self._quest_empty_lbl = None

        qid = str(q.get("questId", ""))
        idx = len(self._quest_order)
        r, c = divmod(idx, max(1, self._quest_cols))
        self._quest_order.append(qid)

        cell = tk.Frame(
            self.quests_frame, bg=COLORS["surface"], padx=self._s(5), pady=self._s(5),
            highlightthickness=1, highlightbackground=COLORS["border_strong"],
        )
        cell.grid(row=r, column=c, padx=self._s(3), pady=self._s(3), sticky="n")

        icon_lbl = tk.Label(cell, bg=COLORS["surface"])
        entry = None
        if self.raid_db is not None:
            entry = self.raid_db.get(qid) if qid else None
            if entry is None and q.get("bossName"):
                entry = self.raid_db.find_by_boss_name(str(q.get("bossName") or ""))
        qthumb = (entry.quest_thumb if entry is not None else "") or (qid if qid.startswith("30") else "")
        boss_img_id = str(q.get("bossImgId", "") or "") or (entry.boss_img_id if entry is not None else "")

        def _fallback_boss(lbl: tk.Label = icon_lbl, bid: str = boss_img_id) -> None:
            if not bid or self._destroyed:
                return
            bp = self.cache.get_boss_png(
                bid,
                size=_BOSS_ICON_SIZE,
                on_ready=lambda p, target=lbl: self._bind_image_callback(target, p),
            )
            if bp is not None:
                self._bind_image_callback(lbl, bp)

        img_path = None
        if qthumb:
            img_path = self.cache.get_quest_png(
                qthumb,
                size=_QUEST_THUMB_SIZE,
                on_ready=lambda p, lbl=icon_lbl: self._bind_image_callback(lbl, p),
                on_fail=_fallback_boss if boss_img_id else None,
            )
        elif boss_img_id:
            img_path = self.cache.get_boss_png(
                boss_img_id,
                size=_BOSS_ICON_SIZE,
                on_ready=lambda p, lbl=icon_lbl: self._bind_image_callback(lbl, p),
            )
        photo = self._load_photo(img_path)
        if photo is not None:
            icon_lbl.configure(image=photo)
        else:
            icon_lbl.configure(text="BOSS", bg=COLORS["card_alt"], fg=COLORS["muted"], font=(FONT_MONO, 8), width=8, height=3)
        icon_lbl.pack()

        cnt_lbl = tk.Label(
            cell, text=f"×{q.get('count', 0)}", bg=COLORS["surface"], fg=COLORS["yellow"],
            font=(FONT_MONO, 9, "bold"),
        )
        cnt_lbl.pack(pady=(self._s(2), 0))

        rec = {"frame": cell, "icon": icon_lbl, "cnt": cnt_lbl, "data": dict(q)}
        self._quest_cells[qid] = rec

        for w in (cell, icon_lbl, cnt_lbl):
            w.bind("<Enter>", lambda e, k=qid: self._show_boss_bubble(k, e))
            w.bind("<Leave>", lambda _e, frm=cell: self._bubble.hide(frm))

    def _show_boss_bubble(self, qid: str, event) -> None:
        rec = self._quest_cells.get(qid)
        if not rec:
            return
        self._bubble.show(
            rec["frame"],
            self._make_boss_bubble_text(rec["data"]),
            x_root=rec["frame"].winfo_rootx() + rec["frame"].winfo_width() // 2,
            y_root=rec["frame"].winfo_rooty(),
        )

    def _update_quests_incremental(self, quests: list[dict[str, Any]]) -> None:
        for q in quests:
            qid = str(q.get("questId", ""))
            rec = self._quest_cells.get(qid)
            if rec is not None:
                old_cnt = int(rec["data"].get("count", 0) or 0)
                new_cnt = int(q.get("count", 0) or 0)
                rec["data"].update(q)
                if new_cnt != old_cnt:
                    rec["cnt"].configure(text=f"×{new_cnt}")
            else:
                self._append_quest_cell(q)

    # ==========================================================================
    # 掉落物统计（默认仅显示出货登记与外层固定物品，可展开查看当日全部掉落）
    # ==========================================================================

    @staticmethod
    def _reward_visual_style(watched: bool, pinned: bool) -> tuple[str, str, str, str]:
        if watched and pinned:
            return COLORS["watch_bg"], COLORS["yellow"], COLORS["yellow_fg"], "★◆"
        if watched:
            return COLORS["watch_bg"], COLORS["yellow"], COLORS["yellow_fg"], "★"
        if pinned:
            return COLORS["accent_soft"], COLORS["accent"], COLORS["accent_text"], "◆"
        return COLORS["surface"], COLORS["border_strong"], COLORS["fg"], ""

    def _filter_visible_rewards(self, rewards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._rewards_expanded:
            return list(rewards)
        return [
            rw for rw in rewards
            if self.farm.is_default_visible_reward(
                key=str(rw.get("key", "")),
                img_id=str(rw.get("imgId", "")),
            )
        ]

    def _update_expand_btn(self, total_count: int, visible_count: int) -> None:
        if self._rewards_expanded:
            self.expand_rewards_btn.configure(text=f"收起（仅重点）", variant="ghost")
        elif total_count > visible_count:
            self.expand_rewards_btn.configure(text=f"展开全部 ({total_count})", variant="teal")
        elif total_count > 0:
            self.expand_rewards_btn.configure(text=f"展开全部 ({total_count})", variant="secondary")
        else:
            self.expand_rewards_btn.configure(text="展开全部", variant="secondary")

    def _make_reward_bubble_text(self, rw: dict[str, Any], watched: bool, pinned: bool) -> str:
        name = str(rw.get("name") or "").strip() or "未知掉落物"
        cnt = int(rw.get("count", 0) or 0)
        w_hint = "★ 已开启出货通知（左键取消）" if watched else "左键：加入出货通知"
        p_hint = "◆ 已设外层默认显示（右键取消）" if pinned else "右键：加入外层默认显示"
        return f"{name}  ×{cnt}\n{w_hint}\n{p_hint}"

    def _rebuild_rewards_grid(self, rewards: list[dict[str, Any]]) -> None:
        self._bubble.hide()
        self._all_rewards_cache = [dict(rw) for rw in rewards]
        visible = self._filter_visible_rewards(self._all_rewards_cache)
        self._update_expand_btn(len(self._all_rewards_cache), len(visible))

        for w in self.rewards_frame.winfo_children():
            w.destroy()
        self._reward_cells.clear()
        self._reward_order.clear()
        self._reward_empty_lbl = None

        if not self._all_rewards_cache:
            self._reward_empty_lbl = tk.Label(
                self.rewards_frame, text="暂无掉落记录",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(6),
            )
            self._reward_empty_lbl.pack(fill="x")
            return

        if not visible:
            self._reward_empty_lbl = tk.Label(
                self.rewards_frame,
                text=f"暂无已登记的出货或外层默认展示道具（共掉落 {len(self._all_rewards_cache)} 种，点击此处或「展开全部」查看）",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(8), cursor="hand2",
            )
            self._reward_empty_lbl.pack(fill="x")
            self._reward_empty_lbl.bind("<Button-1>", lambda _e: self._toggle_rewards_expanded())
            return

        for rw in visible:
            self._append_reward_cell(rw)

    def _append_reward_cell(self, rw: dict[str, Any]) -> None:
        if self._reward_empty_lbl is not None:
            self._reward_empty_lbl.destroy()
            self._reward_empty_lbl = None

        rk = str(rw.get("key", ""))
        img_id = str(rw.get("imgId", "") or "")
        idx = len(self._reward_order)
        r, c = divmod(idx, max(1, self._reward_cols))
        self._reward_order.append(rk)

        watched = self.farm.is_watched(key=rk, img_id=img_id)
        pinned = self.farm.is_pinned(key=rk, img_id=img_id)
        bg, bd, cnt_fg, prefix = self._reward_visual_style(watched, pinned)

        cell = tk.Frame(
            self.rewards_frame, bg=bg, padx=self._s(6), pady=self._s(5),
            highlightthickness=1, highlightbackground=bd, cursor="hand2",
        )
        cell.grid(row=r, column=c, padx=self._s(4), pady=self._s(4), sticky="n")

        icon_lbl = tk.Label(cell, bg=bg, cursor="hand2")
        img_path = (
            self.cache.get_item_png(
                img_id,
                size=_ITEM_ICON_SIZE,
                on_ready=lambda p, lbl=icon_lbl: self._bind_image_callback(lbl, p),
            )
            if img_id
            else None
        )
        photo = self._load_photo(img_path)
        if photo is not None:
            icon_lbl.configure(image=photo)
        else:
            icon_lbl.configure(text="ITEM", bg=COLORS["card_alt"], fg=COLORS["muted"], font=(FONT_MONO, 8), width=8, height=3)
        icon_lbl.pack()

        cnt_lbl = tk.Label(
            cell, text=f"{prefix}×{rw.get('count', 0)}", bg=bg,
            fg=cnt_fg,
            font=(FONT_MONO, 9, "bold"), cursor="hand2",
        )
        cnt_lbl.pack(pady=(self._s(3), 0))

        rec = {"frame": cell, "icon": icon_lbl, "cnt": cnt_lbl, "data": dict(rw)}
        self._reward_cells[rk] = rec

        for w in (cell, icon_lbl, cnt_lbl):
            w.bind("<Button-1>", lambda _e, k=rk: self._on_toggle_watch_by_key(k))
            w.bind("<Button-3>", lambda _e, k=rk: self._on_toggle_pinned_by_key(k))
            w.bind("<Enter>", lambda e, k=rk: self._show_reward_bubble(k, e))
            w.bind("<Leave>", lambda _e, frm=cell: self._bubble.hide(frm))

    def _on_toggle_watch_by_key(self, rk: str) -> None:
        rec = self._reward_cells.get(rk)
        if rec:
            self._on_toggle_watch_item(rec["data"])
            rec_after = self._reward_cells.get(rk)
            if rec_after and self._bubble.active_widget == rec_after["frame"]:
                self._show_reward_bubble(rk, None)

    def _on_toggle_pinned_by_key(self, rk: str) -> None:
        rec = self._reward_cells.get(rk)
        if rec:
            self._on_toggle_pinned_item(rec["data"])
            rec_after = self._reward_cells.get(rk)
            if rec_after and self._bubble.active_widget == rec_after["frame"]:
                self._show_reward_bubble(rk, None)

    def _show_reward_bubble(self, rk: str, event) -> None:
        rec = self._reward_cells.get(rk)
        if not rec:
            return
        d = rec["data"]
        key = str(d.get("key", ""))
        img_id = str(d.get("imgId", ""))
        watched = self.farm.is_watched(key=key, img_id=img_id)
        pinned = self.farm.is_pinned(key=key, img_id=img_id)
        self._bubble.show(
            rec["frame"],
            self._make_reward_bubble_text(d, watched, pinned),
            x_root=rec["frame"].winfo_rootx() + rec["frame"].winfo_width() // 2,
            y_root=rec["frame"].winfo_rooty(),
        )

    def _update_rewards_incremental(self, rewards: list[dict[str, Any]]) -> None:
        """原地更新数量，新物品只追加到末尾，绝不打乱顺序或闪烁。"""
        self._all_rewards_cache = [dict(rw) for rw in rewards]
        visible = self._filter_visible_rewards(self._all_rewards_cache)
        self._update_expand_btn(len(self._all_rewards_cache), len(visible))

        if not visible:
            if self._reward_empty_lbl is not None and self._all_rewards_cache:
                self._reward_empty_lbl.configure(
                    text=f"暂无已登记的出货或外层默认展示道具（共掉落 {len(self._all_rewards_cache)} 种，点击此处或「展开全部」查看）"
                )
            elif not self._reward_cells and self._all_rewards_cache:
                self._rebuild_rewards_grid(self._all_rewards_cache)
            return

        for rw in visible:
            rk = str(rw.get("key", ""))
            img_id = str(rw.get("imgId", ""))
            rec = self._reward_cells.get(rk)
            if rec is not None:
                old_cnt = int(rec["data"].get("count", 0) or 0)
                new_cnt = int(rw.get("count", 0) or 0)
                rec["data"].update(rw)
                if new_cnt != old_cnt:
                    watched = self.farm.is_watched(key=rk, img_id=img_id)
                    pinned = self.farm.is_pinned(key=rk, img_id=img_id)
                    _, _, _, prefix = self._reward_visual_style(watched, pinned)
                    rec["cnt"].configure(text=f"{prefix}×{new_cnt}")
            else:
                self._append_reward_cell(rw)

    def _sync_watch_visuals_inplace(self, *, rebuild_if_collapsed: bool = False) -> None:
        watch_items = self.farm.get_watch_items()
        pinned_items = self.farm.get_pinned_items()
        self._last_watch_sig = tuple((w["key"], w["imgId"], w["name"]) for w in watch_items)
        self._last_pinned_sig = tuple((p["key"], p["imgId"], p["name"]) for p in pinned_items)

        if rebuild_if_collapsed and not self._rewards_expanded:
            self._rebuild_rewards_grid(self._all_rewards_cache)
            self._render_watch_strip(watch_items)
            return

        for rk, rec in self._reward_cells.items():
            d = rec["data"]
            img_id = str(d.get("imgId", ""))
            watched = self.farm.is_watched(key=rk, img_id=img_id)
            pinned = self.farm.is_pinned(key=rk, img_id=img_id)
            bg, bd, cnt_fg, prefix = self._reward_visual_style(watched, pinned)
            rec["frame"].configure(bg=bg, highlightbackground=bd)
            rec["icon"].configure(bg=bg)
            rec["cnt"].configure(
                bg=bg,
                fg=cnt_fg,
                text=f"{prefix}×{d.get('count', 0)}",
            )
        visible_cnt = len(self._filter_visible_rewards(self._all_rewards_cache))
        self._update_expand_btn(len(self._all_rewards_cache), visible_cnt)
        self._render_watch_strip(watch_items)

    # ==========================================================================
    # 当前监控物列表条
    # ==========================================================================

    def _render_watch_strip(self, watch_items: list[dict[str, str]]) -> None:
        for w in self.watch_strip.winfo_children():
            w.destroy()
        if not watch_items:
            tk.Label(self.watch_strip, text="当前未监控任何物品", bg=COLORS["card"], fg=COLORS["muted"],
                     font=(FONT_UI, 8), anchor="w").pack(fill="x")
            return

        row = tk.Frame(self.watch_strip, bg=COLORS["card"])
        row.pack(fill="x")
        col = 0
        for item in watch_items:
            if col >= 4:
                row = tk.Frame(self.watch_strip, bg=COLORS["card"])
                row.pack(fill="x", pady=(self._s(4), 0))
                col = 0
            chip = tk.Frame(row, bg=COLORS["yellow_soft"], padx=self._s(7), pady=self._s(3),
                            highlightthickness=1, highlightbackground=COLORS["yellow"])
            chip.pack(side="left", padx=(0, self._s(6)))

            icon_lbl = tk.Label(chip, bg=COLORS["yellow_soft"])
            img_path = (
                self.cache.get_item_png(
                    item["imgId"],
                    size=(26, 26),
                    on_ready=lambda p, lbl=icon_lbl: self._bind_image_callback(lbl, p),
                )
                if item.get("imgId")
                else None
            )
            photo = self._load_photo(img_path)
            if photo is not None:
                icon_lbl.configure(image=photo)
                icon_lbl.pack(side="left", padx=(0, self._s(4)))

            lbl_txt = (item.get("name") or "监控物品")[:16]
            tk.Label(chip, text=f"★ {lbl_txt}", bg=COLORS["yellow_soft"], fg=COLORS["yellow_fg"], font=(FONT_UI, 8)).pack(side="left")
            rm = tk.Label(chip, text=" ×", bg=COLORS["yellow_soft"], fg=COLORS["red_fg"], font=(FONT_UI, 9, "bold"), cursor="hand2")
            rm.pack(side="left")
            rm.bind(
                "<Button-1>",
                lambda _e, it=item: (
                    self.farm.remove_watch_item(key=it["key"], img_id=it["imgId"]),
                    self._sync_watch_visuals_inplace(rebuild_if_collapsed=True),
                ),
            )
            col += 1
