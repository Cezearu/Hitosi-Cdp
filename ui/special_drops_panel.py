"""特殊掉落统计面板（SpecialDropsPanel）— Tarou 风格掉率卡片 + 出货日期记录 + 历史基数管理。"""

from __future__ import annotations

import json
import tkinter as tk
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from core.image_cache import ImageCache
from modules.special_drops import (
    DROP_TZ,
    ETERNITY_SAND_KEY,
    GOLD_BRICK_KEY,
    SPECIAL_ITEMS,
    SpecialDropsModule,
    box_label,
)
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    HoverBubble,
    ModernButton,
    ScrollableFrame,
    apply_dark_titlebar,
    make_card,
    place_window_near_parent,
    style_entry,
)

__all__ = ["SpecialDropsPanel"]

_QUEST_BANNER_SIZE = (92, 65)
_CARD_COLS = 2

_BOX_OPTIONS = [
    ("11", "蓝箱"),
    ("4", "红箱"),
    ("3", "金箱"),
    ("12", "紫箱"),
    ("13", "绿箱"),
]

_ITEM_OPTIONS = [
    (GOLD_BRICK_KEY, "绯绯金 (ヒヒイロカネ)"),
    (ETERNITY_SAND_KEY, "刻之流砂 (刻の流砂)"),
]


class SpecialDropsPanel(tk.Frame):
    """特殊掉落（金本 / 沙漏本）统计与出货日期记录主面板。"""

    def __init__(
        self,
        parent: tk.Misc,
        special_drops: SpecialDropsModule,
        cache: ImageCache,
        *,
        scale: float = 1.0,
        assets_dir: Path | None = None,
    ) -> None:
        super().__init__(
            parent,
            bg=COLORS["bg"],
            padx=max(1, int(round(14 * scale))),
            pady=max(1, int(round(10 * scale))),
        )
        self.module = special_drops
        self.cache = cache
        self._scale = max(1.0, scale)
        self._assets_dir = assets_dir or (Path(__file__).resolve().parent.parent / "assets")

        self._card_filter: str = "all"      # "all" | GOLD_BRICK_KEY | ETERNITY_SAND_KEY
        self._rec_item_filter: str = "all"  # "all" | GOLD_BRICK_KEY | ETERNITY_SAND_KEY
        self._rec_quest_filter: str = ""    # "" | quest_id
        self._rec_quest_filter_name: str = ""

        self._last_data_version: int = -1
        self._last_render_sig: tuple | None = None
        self._last_cards_sig: tuple | None = None
        self._last_records_sig: tuple | None = None

        self._photo_refs: dict[str, tk.PhotoImage] = {}
        self._static_icons: dict[str, tk.PhotoImage] = {}
        self._card_filter_btns: dict[str, ModernButton] = {}
        self._rec_filter_btns: dict[str, ModernButton] = {}
        self._quest_img_labels: dict[str, list[tk.Label]] = {}
        self._card_refs: dict[str, list[Any]] = {}

        self._card_cols: int = _CARD_COLS
        self._compact_mode: bool = False
        self._bubble = HoverBubble(self.winfo_toplevel())
        self._destroyed = False

        self._load_static_icons()
        self._build_ui()
        self.bind("<Destroy>", self._on_destroy)
        self.refresh(force=True)

    def _on_destroy(self, event=None) -> None:
        if event is None or event.widget == self:
            self._destroyed = True
            self._bubble.destroy()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _mk_btn(self, parent: tk.Misc, text: str, variant: str, cmd, *, font_size: int = 8) -> ModernButton:
        return ModernButton(
            parent,
            text=text,
            command=cmd,
            variant=variant,
            font=(FONT_UI, font_size, "bold"),
            padx=self._s(10),
            pady=self._s(4),
            radius=self._s(6),
        )

    def _make_titled_card(self, parent: tk.Misc, title: str) -> tk.Frame:
        card = make_card(parent, padx=self._s(12), pady=self._s(10))
        tk.Label(
            card,
            text=title,
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, self._s(6)))
        return card

    def _load_static_icons(self) -> None:
        names = {
            "blue_chest": "blue_chest.png",
            "blue_chest_dim": "blue_chest_dim.png",
            "red_chest": "red_chest.png",
            GOLD_BRICK_KEY: "gold_brick.png",
            ETERNITY_SAND_KEY: "eternity_sand.png",
        }
        for key, fname in names.items():
            p = self._assets_dir / fname
            if p.exists():
                try:
                    self._static_icons[key] = tk.PhotoImage(file=str(p))
                except tk.TclError:
                    pass

    # ==========================================================================
    # UI 静态骨架构建
    # ==========================================================================

    def set_compact(self, compact: bool, content_w: int = 0) -> None:
        new_cols = 1 if (compact or (content_w > 0 and content_w < self._s(600))) else _CARD_COLS
        changed = (bool(compact) != self._compact_mode) or (new_cols != self._card_cols)
        self._compact_mode = bool(compact)
        self._card_cols = new_cols
        if not changed:
            return
        try:
            if self._compact_mode:
                self._right_grp.pack_forget()
                self._right_grp.pack(in_=self._top_row2, side="left")
                if not self._top_row2.winfo_ismapped():
                    self._top_row2.pack(fill="x", pady=(self._s(6), 0), after=self._top_row1)
            else:
                self._right_grp.pack_forget()
                self._right_grp.pack(in_=self._top_row1, side="right")
                if self._top_row2.winfo_ismapped():
                    self._top_row2.pack_forget()
            for c in range(_CARD_COLS):
                self._cards_grid.columnconfigure(
                    c,
                    weight=1 if c < self._card_cols else 0,
                    uniform="sp_card_col" if c < self._card_cols else "",
                )
            self._render_cards()
        except tk.TclError:
            pass

    def _build_ui(self) -> None:
        # ---- 顶部工具栏 ----
        top_wrap = tk.Frame(self, bg=COLORS["bg"])
        top_wrap.pack(fill="x", pady=(0, self._s(8)))
        top = tk.Frame(top_wrap, bg=COLORS["bg"])
        top.pack(fill="x")
        self._top_row1 = top
        self._top_row2 = tk.Frame(top_wrap, bg=COLORS["bg"])

        filter_grp = tk.Frame(top, bg=COLORS["bg"])
        filter_grp.pack(side="left")

        for fkey, flabel in (
            ("all", "全部副本"),
            (GOLD_BRICK_KEY, "金本"),
            (ETERNITY_SAND_KEY, "沙漏本"),
        ):
            btn = ModernButton(
                filter_grp,
                text=flabel,
                command=lambda k=fkey: self._set_card_filter(k),
                variant="ghost",
                font=(FONT_UI, 8, "bold"),
                padx=self._s(10),
                pady=self._s(4),
                radius=self._s(6),
            )
            btn.pack(side="left", padx=(0, self._s(4)))
            self._card_filter_btns[fkey] = btn

        # 汇总徽标
        self._summary_gold_lbl = tk.Label(
            top,
            text="总金 0",
            bg=COLORS["yellow_soft"],
            fg=COLORS["yellow"],
            font=(FONT_UI, 8, "bold"),
            padx=self._s(8),
            pady=self._s(3),
        )
        self._summary_gold_lbl.pack(side="left", padx=(self._s(8), self._s(4)))

        self._summary_sand_lbl = tk.Label(
            top,
            text="总沙 0",
            bg=COLORS["cyan_soft"],
            fg=COLORS["cyan_fg"],
            font=(FONT_UI, 8, "bold"),
            padx=self._s(8),
            pady=self._s(3),
        )
        self._summary_sand_lbl.pack(side="left", padx=(0, self._s(4)))

        # 右侧操作按钮（以 top_wrap 为共同祖先以支持窄窗折行）
        right_grp = tk.Frame(top_wrap, bg=COLORS["bg"])
        right_grp.pack(in_=top, side="right")
        self._right_grp = right_grp

        self._mk_btn(right_grp, "管理副本", "teal", self._open_manage_dialog).pack(side="left", padx=(0, self._s(5)))
        self._mk_btn(right_grp, "补录出货", "primary", self._open_add_record_dialog).pack(side="left", padx=(0, self._s(5)))
        self._mk_btn(right_grp, "导出", "secondary", self._on_export).pack(side="left", padx=(0, self._s(4)))
        self._mk_btn(right_grp, "导入", "secondary", self._on_import).pack(side="left")

        # ---- 主滚动区域 ----
        self.scroll = ScrollableFrame(self, bg=COLORS["bg"])
        self.scroll.pack(fill="both", expand=True)
        body = self.scroll.inner

        # 1. 副本卡片容器
        self._cards_grid = tk.Frame(body, bg=COLORS["bg"])
        self._cards_grid.pack(fill="x", pady=(0, self._s(10)))
        for c in range(_CARD_COLS):
            self._cards_grid.columnconfigure(c, weight=1, uniform="sp_card_col")

        # 2. 出货日期记录卡片
        rec_card = self._make_titled_card(body, "出货日期记录（UTC+8）")
        rec_card.pack(fill="x", pady=(0, self._s(8)))

        rec_bar = tk.Frame(rec_card, bg=COLORS["card"])
        rec_bar.pack(fill="x", pady=(0, self._s(8)))

        for rkey, rlabel in (
            ("all", "全部记录"),
            (GOLD_BRICK_KEY, "仅看金"),
            (ETERNITY_SAND_KEY, "仅看沙漏"),
        ):
            rbtn = ModernButton(
                rec_bar,
                text=rlabel,
                command=lambda k=rkey: self._set_rec_item_filter(k),
                variant="ghost",
                font=(FONT_UI, 8, "bold"),
                padx=self._s(9),
                pady=self._s(3),
                radius=self._s(6),
            )
            rbtn.pack(side="left", padx=(0, self._s(4)))
            self._rec_filter_btns[rkey] = rbtn

        self._rec_quest_pill = tk.Frame(rec_bar, bg=COLORS["accent_soft"])
        self._rec_quest_pill_lbl = tk.Label(
            self._rec_quest_pill,
            text="",
            bg=COLORS["accent_soft"],
            fg=COLORS["accent_text"],
            font=(FONT_UI, 8, "bold"),
            padx=self._s(8),
            pady=self._s(2),
        )
        self._rec_quest_pill_lbl.pack(side="left")
        self._rec_quest_clear_lbl = tk.Label(
            self._rec_quest_pill,
            text="×",
            bg=COLORS["accent_soft"],
            fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"),
            padx=self._s(6),
            pady=self._s(2),
            cursor="hand2",
        )
        self._rec_quest_clear_lbl.pack(side="left")
        self._rec_quest_clear_lbl.bind("<Button-1>", lambda _e: self._clear_rec_quest_filter())

        self._rec_count_lbl = tk.Label(
            rec_bar,
            text="共 0 条",
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
        )
        self._rec_count_lbl.pack(side="right")

        # 表头
        hdr = tk.Frame(rec_card, bg=COLORS["surface"], padx=self._s(8), pady=self._s(5))
        hdr.pack(fill="x", pady=(0, self._s(2)))
        cols_spec = [
            ("出货日期时间", 18, "w"),
            ("副本", 14, "w"),
            ("掉落物", 10, "w"),
            ("来源箱子", 8, "center"),
            ("本次消耗", 12, "center"),
            ("备注", 16, "w"),
            ("操作", 6, "e"),
        ]
        for title, width_ch, anc in cols_spec:
            lbl = tk.Label(
                hdr,
                text=title,
                width=width_ch,
                bg=COLORS["surface"],
                fg=COLORS["muted"],
                font=(FONT_UI, 8, "bold"),
                anchor=anc,
            )
            lbl.pack(side="left", padx=(0, self._s(4)), expand=(title == "备注"), fill=("x" if title == "备注" else "none"))

        self._rec_list_frame = tk.Frame(rec_card, bg=COLORS["card"])
        self._rec_list_frame.pack(fill="x")

    # ==========================================================================
    # 筛选与增量刷新
    # ==========================================================================

    def _set_card_filter(self, key: str) -> None:
        if self._card_filter != key:
            self._card_filter = key
            self.refresh(force=False)

    def _set_rec_item_filter(self, key: str) -> None:
        if self._rec_item_filter != key:
            self._rec_item_filter = key
            self.refresh(force=False)

    def _toggle_rec_quest_filter(self, quest_id: str, short_name: str) -> None:
        if self._rec_quest_filter == quest_id:
            self._rec_quest_filter = ""
            self._rec_quest_filter_name = ""
        else:
            self._rec_quest_filter = quest_id
            self._rec_quest_filter_name = short_name
        self._sync_card_selection_inplace()
        self.refresh(force=False)

    def _clear_rec_quest_filter(self) -> None:
        if self._rec_quest_filter:
            self._rec_quest_filter = ""
            self._rec_quest_filter_name = ""
            self._sync_card_selection_inplace()
            self.refresh(force=False)

    def _sync_card_selection_inplace(self) -> None:
        """切换卡片筛选选中态时仅原地更新边框与底色，绝不销毁重绘上方卡片网格。"""
        for qid, rec in list(self._card_refs.items()):
            outer, edit_btn, old_bg = rec
            try:
                if not outer.winfo_exists():
                    continue
            except tk.TclError:
                continue
            is_sel = self._rec_quest_filter == qid
            new_bg = COLORS["card_alt"] if is_sel else COLORS["card"]
            new_bd = COLORS["accent"] if is_sel else COLORS["border"]
            if new_bg != old_bg:
                def _recolor(w: tk.Misc, src_bg: str = old_bg, dst_bg: str = new_bg) -> None:
                    if w is edit_btn:
                        return
                    try:
                        if str(w.cget("bg")) == src_bg:
                            w.configure(bg=dst_bg)
                    except tk.TclError:
                        pass
                    for ch in w.winfo_children():
                        if ch is not edit_btn:
                            _recolor(ch, src_bg, dst_bg)

                _recolor(outer)
                try:
                    edit_btn.configure(parent_bg=new_bg)
                except tk.TclError:
                    pass
                rec[2] = new_bg
            try:
                outer.configure(highlightbackground=new_bd)
            except tk.TclError:
                pass

    def refresh(self, *, force: bool = False) -> None:
        if self._destroyed:
            return
        ver = self.module.data_version
        sig = (ver, self._card_filter, self._rec_item_filter, self._rec_quest_filter)
        if not force and sig == self._last_render_sig:
            return
        self._last_data_version = ver
        self._last_render_sig = sig

        # 更新筛选按钮样式
        for k, btn in self._card_filter_btns.items():
            btn.configure(variant="teal" if k == self._card_filter else "ghost")
        for k, btn in self._rec_filter_btns.items():
            btn.configure(variant="teal" if k == self._rec_item_filter else "ghost")

        # 汇总徽标
        totals = self.module.get_summary_totals()
        self._summary_gold_lbl.configure(text=f"总金 {totals['gold_total']}")
        self._summary_sand_lbl.configure(text=f"总沙 {totals['sand_total']}")

        # 卡片区与出货记录区解耦刷新：切换记录筛选/点选卡片不重建卡片网格，切换卡片筛选不重建记录表
        cards_sig = (ver, self._card_filter)
        if force or cards_sig != self._last_cards_sig:
            self._last_cards_sig = cards_sig
            self._render_cards()
        else:
            self._sync_card_selection_inplace()

        records_sig = (ver, self._rec_item_filter, self._rec_quest_filter)
        if force or records_sig != self._last_records_sig:
            self._last_records_sig = records_sig
            self._render_records()

    def _render_cards(self) -> None:
        self._bubble.hide()
        for child in self._cards_grid.winfo_children():
            child.destroy()
        self._quest_img_labels.clear()
        self._card_refs.clear()

        cards = self.module.get_quest_cards(only_visible=True, item_filter=self._card_filter)
        if not cards:
            empty_box = tk.Frame(
                self._cards_grid,
                bg=COLORS["card"],
                highlightthickness=1,
                highlightbackground=COLORS["border"],
                padx=self._s(16),
                pady=self._s(24),
            )
            empty_box.grid(row=0, column=0, columnspan=_CARD_COLS, sticky="ew")
            tk.Label(
                empty_box,
                text="当前筛选下没有显示的副本，请点击右上角「管理副本」勾选关注副本。",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=(FONT_UI, 9),
            ).pack()
            return

        cols = max(1, int(self._card_cols))
        for idx, card in enumerate(cards):
            r = idx // cols
            c = idx % cols
            w = self._build_quest_card(self._cards_grid, card)
            pad_r = (0, self._s(8)) if (cols > 1 and c == 0) else (0, 0)
            w.grid(row=r, column=c, sticky="nsew", padx=pad_r, pady=(0, self._s(8)))

    def _build_quest_card(self, parent: tk.Misc, data: dict[str, Any]) -> tk.Frame:
        qid = data["quest_id"]
        sname = data["short_name"]
        cname = data["chapter_name"]
        is_selected = self._rec_quest_filter == qid
        border_col = COLORS["accent"] if is_selected else COLORS["border"]
        bg = COLORS["card_alt"] if is_selected else COLORS["card"]

        outer = tk.Frame(
            parent,
            bg=bg,
            highlightthickness=1,
            highlightbackground=border_col,
            padx=self._s(10),
            pady=self._s(8),
        )

        # ---- 卡片标题栏 ----
        head = tk.Frame(outer, bg=bg)
        head.pack(fill="x", pady=(0, self._s(6)))

        title_lbl = tk.Label(
            head,
            text=sname,
            bg=bg,
            fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
            cursor="hand2",
        )
        title_lbl.pack(side="left")

        mode_txt = (
            f"蓝箱出{data['target_item_short']}"
            if data["is_blue_treasure"]
            else f"场次出{data['target_item_short']}"
        )
        mode_bg = COLORS["yellow_soft"] if data["target_item_key"] == GOLD_BRICK_KEY else COLORS["cyan_soft"]
        mode_fg = COLORS["yellow"] if data["target_item_key"] == GOLD_BRICK_KEY else COLORS["cyan_fg"]
        mode_lbl = tk.Label(
            head,
            text=mode_txt,
            bg=mode_bg,
            fg=mode_fg,
            font=(FONT_UI, 7, "bold"),
            padx=self._s(5),
            pady=self._s(1),
        )
        mode_lbl.pack(side="left", padx=(self._s(6), 0))

        edit_btn = ModernButton(
            head,
            text="编辑",
            command=lambda d=data: self._open_edit_quest_dialog(d),
            variant="ghost",
            font=(FONT_UI, 7, "bold"),
            padx=self._s(7),
            pady=self._s(2),
            radius=self._s(5),
        )
        edit_btn.pack(side="right")

        # ---- 卡片主体（左：封面+总击杀；右：蓝箱+目标掉落+垫刀文案） ----
        body = tk.Frame(outer, bg=bg)
        body.pack(fill="x")

        # 左侧：官方 lobby 封面 + 总场数
        left = tk.Frame(body, bg=bg, width=self._s(98))
        left.pack(side="left", padx=(0, self._s(10)))

        img_lbl = tk.Label(
            left,
            text=sname[:4],
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
            width=12,
            height=4,
            cursor="hand2",
        )
        img_lbl.pack()
        self._bind_quest_banner(img_lbl, qid)

        kills_lbl = tk.Label(
            left,
            text=f"⚔ {data['total']:,}",
            bg=bg,
            fg=COLORS["orange"],
            font=(FONT_MONO, 9, "bold"),
            pady=self._s(3),
            cursor="hand2",
        )
        kills_lbl.pack()

        # 右侧：两大指标块 + 底部进度文案
        right = tk.Frame(body, bg=bg)
        right.pack(side="left", fill="both", expand=True)

        metrics = tk.Frame(right, bg=bg)
        metrics.pack(fill="x", pady=(0, self._s(6)))
        metrics.columnconfigure(0, weight=1)
        metrics.columnconfigure(1, weight=1)

        # 指标 1：蓝箱
        m_blue = tk.Frame(metrics, bg=bg)
        m_blue.grid(row=0, column=0, sticky="n")
        blue_icon = self._static_icons.get("blue_chest" if data["is_blue_box"] else "blue_chest_dim")
        b_ic_row = tk.Frame(m_blue, bg=bg)
        b_ic_row.pack()
        if blue_icon is not None:
            tk.Label(b_ic_row, image=blue_icon, bg=bg).pack(side="left")
        else:
            tk.Label(
                b_ic_row,
                text="蓝箱",
                bg=COLORS["blue_soft"] if data["is_blue_box"] else COLORS["surface"],
                fg=COLORS["blue_fg"] if data["is_blue_box"] else COLORS["muted_dim"],
                font=(FONT_UI, 8, "bold"),
                padx=self._s(6),
                pady=self._s(4),
            ).pack(side="left")

        if data["is_blue_box"]:
            tk.Label(
                b_ic_row,
                text=str(data["blue_chest"]),
                bg=COLORS["blue_soft"],
                fg=COLORS["blue_fg"],
                font=(FONT_MONO, 8, "bold"),
                padx=self._s(5),
                pady=self._s(1),
            ).pack(side="left", padx=(self._s(3), 0), anchor="n")
            tk.Label(
                m_blue,
                text=f"{data['blue_rate']:.2f}%",
                bg=bg,
                fg=COLORS["fg_sub"],
                font=(FONT_MONO, 9, "bold"),
            ).pack(pady=(self._s(2), 0))
        else:
            tk.Label(
                m_blue,
                text="无蓝箱",
                bg=bg,
                fg=COLORS["muted_dim"],
                font=(FONT_UI, 8),
            ).pack(pady=(self._s(2), 0))

        # 指标 2：目标掉落（金 / 沙漏）
        m_drop = tk.Frame(metrics, bg=bg)
        m_drop.grid(row=0, column=1, sticky="n")
        item_icon = self._static_icons.get(data["target_item_key"])
        d_ic_row = tk.Frame(m_drop, bg=bg)
        d_ic_row.pack()
        if item_icon is not None:
            tk.Label(d_ic_row, image=item_icon, bg=bg).pack(side="left")
        else:
            tk.Label(
                d_ic_row,
                text=data["target_item_short"],
                bg=mode_bg,
                fg=mode_fg,
                font=(FONT_UI, 8, "bold"),
                padx=self._s(6),
                pady=self._s(4),
            ).pack(side="left")

        badge_bg = COLORS["red_soft"] if data["target_count"] > 0 else COLORS["surface"]
        badge_fg = COLORS["red_fg"] if data["target_count"] > 0 else COLORS["muted"]
        tk.Label(
            d_ic_row,
            text=str(data["target_count"]),
            bg=badge_bg,
            fg=badge_fg,
            font=(FONT_MONO, 8, "bold"),
            padx=self._s(5),
            pady=self._s(1),
        ).pack(side="left", padx=(self._s(3), 0), anchor="n")

        rate_row = tk.Frame(m_drop, bg=bg)
        rate_row.pack(pady=(self._s(2), 0))
        tk.Label(
            rate_row,
            text=f"{data['drop_rate']:.2f}%",
            bg=bg,
            fg=COLORS["yellow"] if data["target_item_key"] == GOLD_BRICK_KEY else COLORS["cyan_fg"],
            font=(FONT_MONO, 9, "bold"),
        ).pack(side="left")

        # 若存在红箱/其它非蓝箱额外出货（如大巴自发红箱金），紧贴标注「红箱+N」
        if data["red_target_count"] > 0:
            tk.Label(
                rate_row,
                text=f"红箱+{data['red_target_count']}",
                bg=COLORS["red_soft"],
                fg=COLORS["red_fg"],
                font=(FONT_UI, 7, "bold"),
                padx=self._s(4),
                pady=self._s(1),
            ).pack(side="left", padx=(self._s(4), 0))
        elif data["other_target_count"] > 0:
            tk.Label(
                rate_row,
                text=f"其它+{data['other_target_count']}",
                bg=COLORS["surface"],
                fg=COLORS["fg_sub"],
                font=(FONT_UI, 7, "bold"),
                padx=self._s(4),
                pady=self._s(1),
            ).pack(side="left", padx=(self._s(4), 0))

        # 垫刀进度 + 最近出货日期
        prog_lbl = tk.Label(
            right,
            text=data["progress_text"],
            bg=bg,
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
            anchor="center",
        )
        prog_lbl.pack(fill="x")

        if data["last_drop_date"]:
            date_lbl = tk.Label(
                right,
                text=f"最近出货：{data['last_drop_date']}",
                bg=bg,
                fg=COLORS["accent_text"],
                font=(FONT_MONO, 7),
                anchor="center",
            )
            date_lbl.pack(fill="x", pady=(self._s(1), 0))

        # 悬停提示（副本原名、ID、精确分母说明）
        den_desc = "蓝箱数" if data["is_blue_treasure"] else "总击杀数"
        tip_lines = [
            f"{sname}（{cname} · ID:{qid}）",
            f"出率口径：{data['target_item_short']}数 / {den_desc} = {data['drop_rate']:.2f}%",
        ]
        if data["is_blue_box"]:
            tip_lines.append(f"蓝箱率：{data['blue_chest']} / {data['total']} = {data['blue_rate']:.2f}%")
        if data["red_target_count"] > 0:
            tip_lines.append(f"自发/非蓝红箱出{data['target_item_short']}：{data['red_target_count']}（已单独记入出货记录，不计入蓝箱率）")
        tip_lines.append("点击卡片可筛选下方该副本的出货日期记录")
        tip_text = "\n".join(tip_lines)

        def _bind_click_and_tip(w: tk.Misc) -> None:
            if w is edit_btn:
                return
            w.bind("<Button-1>", lambda _e, q=qid, n=sname: self._toggle_rec_quest_filter(q, n), add="+")
            w.bind("<Enter>", lambda _e, target=outer, t=tip_text: self._bubble.show(target, t), add="+")
            w.bind("<Leave>", lambda _e, target=outer: self._bubble.hide(target), add="+")
            for ch in w.winfo_children():
                if ch is not edit_btn:
                    _bind_click_and_tip(ch)

        edit_btn.bind("<Enter>", lambda _e: self._bubble.hide(immediate=True), add="+")
        _bind_click_and_tip(outer)
        self._card_refs[qid] = [outer, edit_btn, bg]
        return outer

    def _bind_quest_banner(self, lbl: tk.Label, quest_id: str) -> None:
        self._quest_img_labels.setdefault(quest_id, []).append(lbl)
        photo = self._photo_refs.get(quest_id)
        if photo is not None:
            lbl.configure(image=photo, text="", width=_QUEST_BANNER_SIZE[0], height=_QUEST_BANNER_SIZE[1])
            return

        def _on_ready(p: Path, qid: str = quest_id) -> None:
            if self._destroyed:
                return
            try:
                self.after(0, lambda path=p, q=qid: self._apply_quest_photo(q, path))
            except tk.TclError:
                pass

        cached = self.cache.get_quest_png(quest_id, size=_QUEST_BANNER_SIZE, on_ready=_on_ready)
        if cached is not None:
            self._apply_quest_photo(quest_id, cached)

    def _apply_quest_photo(self, quest_id: str, path: Path) -> None:
        if self._destroyed:
            return
        try:
            photo = tk.PhotoImage(file=str(path))
        except tk.TclError:
            return
        self._photo_refs[quest_id] = photo
        for lbl in self._quest_img_labels.get(quest_id, []):
            try:
                if lbl.winfo_exists():
                    lbl.configure(image=photo, text="", width=_QUEST_BANNER_SIZE[0], height=_QUEST_BANNER_SIZE[1])
            except tk.TclError:
                pass

    # ==========================================================================
    # 出货日期记录表格渲染
    # ==========================================================================

    def _render_records(self) -> None:
        if self._rec_quest_filter:
            self._rec_quest_pill_lbl.configure(text=f"副本：{self._rec_quest_filter_name or self._rec_quest_filter}")
            if not self._rec_quest_pill.winfo_ismapped():
                self._rec_quest_pill.pack(side="left", padx=(self._s(8), 0))
        else:
            if self._rec_quest_pill.winfo_ismapped():
                self._rec_quest_pill.pack_forget()

        for child in self._rec_list_frame.winfo_children():
            child.destroy()

        records = self.module.get_drop_records(
            quest_id=self._rec_quest_filter,
            item_key=self._rec_item_filter,
            limit=300,
        )
        self._rec_count_lbl.configure(text=f"共 {len(records)} 条")

        if not records:
            tk.Label(
                self._rec_list_frame,
                text="暂无出货日期记录 — 战斗结算或后台收菜出金/出沙时将自动记录，也可点击右上角「补录出货」手动录入。",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=(FONT_UI, 8),
                pady=self._s(18),
            ).pack(fill="x")
            return

        for idx, rec in enumerate(records):
            row_bg = COLORS["card"] if idx % 2 == 0 else COLORS["surface"]
            row = tk.Frame(self._rec_list_frame, bg=row_bg, padx=self._s(8), pady=self._s(5))
            row.pack(fill="x")

            dt_txt = f"{rec['date']} {rec['time']}" if rec.get("time") and rec["time"] != "00:00:00" else str(rec["date"])
            tk.Label(
                row, text=dt_txt, width=18, bg=row_bg, fg=COLORS["fg_sub"],
                font=(FONT_MONO, 8), anchor="w",
            ).pack(side="left", padx=(0, self._s(4)))

            tk.Label(
                row, text=str(rec.get("quest_name") or rec.get("quest_id") or "-"),
                width=14, bg=row_bg, fg=COLORS["fg"],
                font=(FONT_UI, 8, "bold"), anchor="w",
            ).pack(side="left", padx=(0, self._s(4)))

            ik = str(rec.get("item_key") or GOLD_BRICK_KEY)
            meta = SPECIAL_ITEMS.get(ik, SPECIAL_ITEMS[GOLD_BRICK_KEY])
            cnt = int(rec.get("count", 1) or 1)
            item_txt = f"{meta['cn']}" + (f" x{cnt}" if cnt > 1 else "")
            item_fg = COLORS["yellow"] if ik == GOLD_BRICK_KEY else COLORS["cyan_fg"]
            tk.Label(
                row, text=item_txt, width=10, bg=row_bg, fg=item_fg,
                font=(FONT_UI, 8, "bold"), anchor="w",
            ).pack(side="left", padx=(0, self._s(4)))

            b_str = str(rec.get("box") or "11")
            b_lbl_txt = box_label(b_str)
            if b_str == "11":
                b_bg, b_fg = COLORS["blue_soft"], COLORS["blue_fg"]
            elif b_str == "4":
                b_bg, b_fg = COLORS["red_soft"], COLORS["red_fg"]
            elif b_str == "3":
                b_bg, b_fg = COLORS["yellow_soft"], COLORS["yellow_fg"]
            else:
                b_bg, b_fg = COLORS["surface_hover"], COLORS["fg_sub"]
            box_holder = tk.Frame(row, bg=row_bg, width=self._s(64))
            box_holder.pack(side="left", padx=(0, self._s(4)))
            box_holder.pack_propagate(False)
            tk.Label(
                box_holder, text=b_lbl_txt, bg=b_bg, fg=b_fg,
                font=(FONT_UI, 7, "bold"), padx=self._s(6), pady=self._s(1),
            ).pack(anchor="center")

            tk_val = rec.get("take_count")
            tk_unit = str(rec.get("take_unit") or "")
            if tk_val is not None and int(tk_val) > 0:
                take_txt = f"{tk_val} {tk_unit}"
                take_fg = COLORS["fg_sub"]
            elif not rec.get("counts_for_rate", True):
                take_txt = "不计蓝箱率"
                take_fg = COLORS["muted_dim"]
            else:
                take_txt = "-"
                take_fg = COLORS["muted_dim"]
            tk.Label(
                row, text=take_txt, width=12, bg=row_bg, fg=take_fg,
                font=(FONT_MONO, 8), anchor="center",
            ).pack(side="left", padx=(0, self._s(4)))

            note_parts: list[str] = []
            if rec.get("manual"):
                note_parts.append("[手动]")
            if rec.get("note"):
                note_parts.append(str(rec["note"]))
            note_txt = " ".join(note_parts) or "-"
            tk.Label(
                row, text=note_txt, bg=row_bg, fg=COLORS["muted"],
                font=(FONT_UI, 8), anchor="w",
            ).pack(side="left", fill="x", expand=True, padx=(0, self._s(4)))

            del_lbl = tk.Label(
                row,
                text="删除",
                width=5,
                bg=row_bg,
                fg=COLORS["red_fg"],
                font=(FONT_UI, 8),
                anchor="e",
                cursor="hand2",
            )
            del_lbl.pack(side="right")
            del_lbl.bind("<Button-1>", lambda _e, r_id=rec["id"], r_txt=f"{dt_txt} {rec.get('quest_name', '')} {meta['short']}": self._on_delete_record(r_id, r_txt))

    # ==========================================================================
    # 交互弹窗：管理副本 / 编辑基数 / 补录出货 / 删除 / 导入导出
    # ==========================================================================

    def _make_dialog(self, title: str, width: int, height: int) -> tk.Toplevel:
        dlg = tk.Toplevel(self.winfo_toplevel())
        dlg.withdraw()
        dlg.title(title)
        dlg.configure(bg=COLORS["bg"])
        dlg.transient(self.winfo_toplevel())
        dlg.grab_set()
        w, h = self._s(width), self._s(height)
        dlg.minsize(self._s(min(width, 360)), self._s(min(height, 260)))
        apply_dark_titlebar(dlg)
        place_window_near_parent(dlg, self, width=w, height=h)
        dlg.deiconify()
        return dlg

    def _open_manage_dialog(self) -> None:
        dlg = self._make_dialog("管理特殊掉落副本", 560, 560)

        tk.Label(
            dlg,
            text="勾选要在主面板显示的副本，可调整显示顺序；隐藏的副本仍会在后台自动累计战绩。",
            bg=COLORS["bg"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
            anchor="w",
            padx=self._s(12),
            pady=self._s(8),
        ).pack(fill="x")

        sf = ScrollableFrame(dlg, bg=COLORS["bg"])
        sf.pack(fill="both", expand=True, padx=self._s(10))

        def _rebuild_list() -> None:
            for ch in sf.inner.winfo_children():
                ch.destroy()
            all_cards = self.module.get_quest_cards(only_visible=False)
            last_group = None
            for card in all_cards:
                grp = card["group"]
                if grp != last_group:
                    last_group = grp
                    tk.Label(
                        sf.inner,
                        text=f"  {grp}",
                        bg=COLORS["bg"],
                        fg=COLORS["accent_text"],
                        font=(FONT_UI, 8, "bold"),
                        anchor="w",
                        pady=self._s(4),
                    ).pack(fill="x", pady=(self._s(6), self._s(2)))

                row = tk.Frame(
                    sf.inner,
                    bg=COLORS["card"],
                    highlightthickness=1,
                    highlightbackground=COLORS["border"],
                    padx=self._s(8),
                    pady=self._s(5),
                )
                row.pack(fill="x", pady=(0, self._s(3)))

                var = tk.BooleanVar(value=bool(card["visible"]))

                def _on_toggle(qid: str = card["quest_id"], v: tk.BooleanVar = var) -> None:
                    self.module.set_quest_visible(qid, v.get())
                    self.refresh(force=True)

                chk = tk.Checkbutton(
                    row,
                    text=f"{card['short_name']}",
                    variable=var,
                    command=_on_toggle,
                    bg=COLORS["card"],
                    fg=COLORS["fg"],
                    activebackground=COLORS["card"],
                    activeforeground=COLORS["fg"],
                    selectcolor=COLORS["input_bg"],
                    font=(FONT_UI, 9, "bold"),
                    cursor="hand2",
                )
                chk.pack(side="left")

                sub = f"ID:{card['quest_id']}  ·  {'蓝箱' if card['is_blue_treasure'] else '场次'}出{card['target_item_short']}"
                if card["total"] > 0:
                    sub += f"  (已打 {card['total']} 场)"
                tk.Label(
                    row, text=sub, bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8),
                ).pack(side="left", padx=(self._s(6), 0))

                if card["custom"]:
                    def _rm(qid: str = card["quest_id"]) -> None:
                        self.module.remove_custom_quest(qid)
                        _rebuild_list()
                        self.refresh(force=True)

                    self._mk_btn(row, "删", "danger_soft", _rm, font_size=7).pack(side="right", padx=(self._s(4), 0))

                def _mv(qid: str = card["quest_id"], d: int = -1) -> None:
                    self.module.move_quest(qid, d)
                    _rebuild_list()
                    self.refresh(force=True)

                self._mk_btn(row, "↓", "ghost", lambda q=card["quest_id"]: _mv(q, 1), font_size=7).pack(side="right", padx=(self._s(2), 0))
                self._mk_btn(row, "↑", "ghost", lambda q=card["quest_id"]: _mv(q, -1), font_size=7).pack(side="right")

        _rebuild_list()

        # 底部：新增自定义副本表单
        add_box = self._make_titled_card(dlg, "新增自定义副本（可用于未来新出的高难/金沙本）")
        add_box.pack(fill="x", padx=self._s(10), pady=self._s(8))

        r1 = tk.Frame(add_box, bg=COLORS["card"])
        r1.pack(fill="x", pady=(0, self._s(5)))
        tk.Label(r1, text="Quest ID:", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
        qid_var = tk.StringVar()
        e_qid = tk.Entry(r1, textvariable=qid_var, width=10)
        style_entry(e_qid)
        e_qid.pack(side="left", padx=(self._s(4), self._s(10)))

        tk.Label(r1, text="简称:", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
        name_var = tk.StringVar()
        e_name = tk.Entry(r1, textvariable=name_var, width=14)
        style_entry(e_name)
        e_name.pack(side="left", padx=(self._s(4), self._s(10)))

        item_var = tk.StringVar(value=_ITEM_OPTIONS[1][1])
        cb_item = ttk.Combobox(r1, textvariable=item_var, values=[x[1] for x in _ITEM_OPTIONS], state="readonly", width=16)
        cb_item.pack(side="left")

        r2 = tk.Frame(add_box, bg=COLORS["card"])
        r2.pack(fill="x")
        bb_var = tk.BooleanVar(value=False)
        bt_var = tk.BooleanVar(value=False)
        tk.Checkbutton(
            r2, text="有蓝箱", variable=bb_var,
            bg=COLORS["card"], fg=COLORS["fg_sub"], activebackground=COLORS["card"],
            activeforeground=COLORS["fg"], selectcolor=COLORS["input_bg"], font=(FONT_UI, 8),
        ).pack(side="left", padx=(0, self._s(10)))
        tk.Checkbutton(
            r2, text="蓝箱出目标（按蓝箱算率）", variable=bt_var,
            bg=COLORS["card"], fg=COLORS["fg_sub"], activebackground=COLORS["card"],
            activeforeground=COLORS["fg"], selectcolor=COLORS["input_bg"], font=(FONT_UI, 8),
        ).pack(side="left")

        def _do_add() -> None:
            ik = GOLD_BRICK_KEY if item_var.get() == _ITEM_OPTIONS[0][1] else ETERNITY_SAND_KEY
            ok, msg = self.module.add_custom_quest(
                qid_var.get(),
                name_var.get(),
                ik,
                is_blue_box=bb_var.get(),
                is_blue_treasure=bt_var.get(),
            )
            if not ok:
                messagebox.showwarning("提示", msg, parent=dlg)
                return
            qid_var.set("")
            name_var.set("")
            _rebuild_list()
            self.refresh(force=True)

        self._mk_btn(r2, "添加副本", "primary", _do_add).pack(side="right")

        foot = tk.Frame(dlg, bg=COLORS["bg"], pady=self._s(6))
        foot.pack(fill="x", padx=self._s(10))
        self._mk_btn(foot, "完成", "secondary", dlg.destroy).pack(side="right")

    def _open_edit_quest_dialog(self, data: dict[str, Any]) -> None:
        qid = data["quest_id"]
        sname = data["short_name"]
        dlg = self._make_dialog(f"编辑副本基数 · {sname}", 400, 390)

        body = self._make_titled_card(dlg, f"{sname}（ID: {qid}）")
        body.pack(fill="both", expand=True, padx=self._s(12), pady=self._s(10))

        tk.Label(
            body,
            text="可直接填写从 Tarou 等工具迁移过来的历史统计数值，后续新场次将在此基础上自动累加。",
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
            wraplength=self._s(340),
            justify="left",
        ).pack(fill="x", pady=(0, self._s(8)))

        unit = "蓝箱" if data["is_blue_treasure"] else "场"
        fields: list[tuple[str, str, str, bool]] = [
            ("total", "总击杀数（场）：", str(data["total"]), True),
            ("blue_chest", "蓝箱数：", str(data["blue_chest"]), bool(data["is_blue_box"])),
            (
                "target_count",
                f"{'蓝箱' if data['is_blue_treasure'] else '总'}出{data['target_item_short']}数：",
                str(data["target_count"]),
                True,
            ),
        ]
        if data["is_blue_treasure"]:
            fields.append(
                ("red_target_count", f"红箱额外出{data['target_item_short']}数：", str(data["red_target_count"]), True)
            )
        fields.extend([
            ("last_drop_take", f"上次出货消耗（{unit}）：", str(data["last_drop_take"]), True),
            ("last_drop_count", f"当前已垫（{unit}）：", str(data["last_drop_count"]), True),
            ("last_drop_date", "最近出货日期（YYYY-MM-DD）：", str(data["last_drop_date"]), True),
        ])

        vars_map: dict[str, tk.StringVar] = {}
        for key, label, init_val, enabled in fields:
            row = tk.Frame(body, bg=COLORS["card"])
            row.pack(fill="x", pady=self._s(3))
            tk.Label(row, text=label, width=22, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
            v = tk.StringVar(value=init_val)
            ent = tk.Entry(row, textvariable=v, width=16)
            style_entry(ent)
            if not enabled:
                ent.configure(state="disabled")
            ent.pack(side="left", fill="x", expand=True)
            vars_map[key] = v

        def _parse_int(key: str) -> int:
            raw = vars_map.get(key)
            if raw is None:
                return 0
            s = raw.get().strip()
            if not s:
                return 0
            val = int(s)
            if val < 0:
                raise ValueError("不能为负数")
            return val

        def _do_save() -> None:
            try:
                total = _parse_int("total")
                blue = _parse_int("blue_chest")
                t_cnt = _parse_int("target_count")
                r_cnt = _parse_int("red_target_count")
                l_take = _parse_int("last_drop_take")
                l_cnt = _parse_int("last_drop_count")
            except ValueError:
                messagebox.showwarning("输入有误", "所有计数字段须为非负整数。", parent=dlg)
                return
            ld_str = vars_map["last_drop_date"].get().strip()
            if ld_str:
                try:
                    datetime.strptime(ld_str, "%Y-%m-%d")
                except ValueError:
                    messagebox.showwarning("日期格式有误", "最近出货日期请填写 YYYY-MM-DD 或留空。", parent=dlg)
                    return

            ok, msg = self.module.update_quest_stats(
                qid,
                total=total,
                blue_chest=blue,
                target_count=t_cnt,
                red_target_count=r_cnt,
                last_drop_take=l_take,
                last_drop_count=l_cnt,
                last_drop_date=ld_str,
            )
            if not ok:
                messagebox.showwarning("保存失败", msg, parent=dlg)
                return
            self.refresh(force=True)
            dlg.destroy()

        def _do_reset() -> None:
            if not messagebox.askyesno("确认清零", f"确定将「{sname}」的所有计数清零吗？（不会删除下方出货日期记录）", parent=dlg):
                return
            self.module.reset_quest_stats(qid)
            self.refresh(force=True)
            dlg.destroy()

        foot = tk.Frame(dlg, bg=COLORS["bg"], padx=self._s(12), pady=self._s(8))
        foot.pack(fill="x")
        self._mk_btn(foot, "清零计数", "danger_soft", _do_reset).pack(side="left")
        self._mk_btn(foot, "取消", "secondary", dlg.destroy).pack(side="right", padx=(self._s(6), 0))
        self._mk_btn(foot, "保存", "primary", _do_save).pack(side="right")

    def _open_add_record_dialog(self) -> None:
        dlg = self._make_dialog("手动补录出货日期记录", 420, 390)
        body = self._make_titled_card(dlg, "新增出货日期记录（UTC+8）")
        body.pack(fill="both", expand=True, padx=self._s(12), pady=self._s(10))

        tz_now = datetime.now(timezone.utc).astimezone(DROP_TZ)
        all_cards = self.module.get_quest_cards(only_visible=False)
        quest_choices = [f"{c['short_name']} ({c['quest_id']})" for c in all_cards]
        quest_by_label = {f"{c['short_name']} ({c['quest_id']})": c for c in all_cards}

        date_var = tk.StringVar(value=tz_now.strftime("%Y-%m-%d"))
        time_var = tk.StringVar(value=tz_now.strftime("%H:%M:%S"))
        quest_var = tk.StringVar(value=quest_choices[0] if quest_choices else "")
        item_var = tk.StringVar(value=_ITEM_OPTIONS[0][1])
        box_var = tk.StringVar(value=_BOX_OPTIONS[0][1])
        take_var = tk.StringVar(value="")
        note_var = tk.StringVar(value="")
        inc_var = tk.BooleanVar(value=False)

        def _row(label: str) -> tk.Frame:
            r = tk.Frame(body, bg=COLORS["card"])
            r.pack(fill="x", pady=self._s(3))
            tk.Label(r, text=label, width=16, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
            return r

        e_date = tk.Entry(_row("出货日期："), textvariable=date_var, width=18)
        style_entry(e_date)
        e_date.pack(side="left", fill="x", expand=True)

        e_time = tk.Entry(_row("出货时间(可选)："), textvariable=time_var, width=18)
        style_entry(e_time)
        e_time.pack(side="left", fill="x", expand=True)

        cb_q = ttk.Combobox(_row("所属副本："), textvariable=quest_var, values=quest_choices, state="readonly", width=22)
        cb_q.pack(side="left", fill="x", expand=True)

        cb_i = ttk.Combobox(_row("掉落物："), textvariable=item_var, values=[x[1] for x in _ITEM_OPTIONS], state="readonly", width=22)
        cb_i.pack(side="left", fill="x", expand=True)

        cb_b = ttk.Combobox(_row("来源箱子："), textvariable=box_var, values=[x[1] for x in _BOX_OPTIONS], state="readonly", width=22)
        cb_b.pack(side="left", fill="x", expand=True)

        def _on_quest_change(_e=None) -> None:
            c = quest_by_label.get(quest_var.get())
            if c is None:
                return
            item_var.set(_ITEM_OPTIONS[0][1] if c["target_item_key"] == GOLD_BRICK_KEY else _ITEM_OPTIONS[1][1])
            box_var.set("蓝箱" if c["is_blue_treasure"] else "金箱")

        cb_q.bind("<<ComboboxSelected>>", _on_quest_change)
        _on_quest_change()

        e_take = tk.Entry(_row("本次消耗(可选)："), textvariable=take_var, width=18)
        style_entry(e_take)
        e_take.pack(side="left", fill="x", expand=True)

        e_note = tk.Entry(_row("备注(可选)："), textvariable=note_var, width=18)
        style_entry(e_note)
        e_note.pack(side="left", fill="x", expand=True)

        tk.Checkbutton(
            body,
            text="同步使该副本卡片出货计数 +1（若已编辑过历史基数请勿勾选）",
            variable=inc_var,
            bg=COLORS["card"],
            fg=COLORS["muted"],
            activebackground=COLORS["card"],
            activeforeground=COLORS["fg"],
            selectcolor=COLORS["input_bg"],
            font=(FONT_UI, 8),
        ).pack(anchor="w", pady=(self._s(6), 0))

        def _do_add() -> None:
            c = quest_by_label.get(quest_var.get())
            qid = c["quest_id"] if c is not None else ""
            ik = GOLD_BRICK_KEY if item_var.get() == _ITEM_OPTIONS[0][1] else ETERNITY_SAND_KEY
            box_code = next((code for code, lbl in _BOX_OPTIONS if lbl == box_var.get()), "11")
            tk_raw = take_var.get().strip()
            tk_val: int | None = None
            if tk_raw:
                try:
                    tk_val = int(tk_raw)
                    if tk_val < 0:
                        raise ValueError
                except ValueError:
                    messagebox.showwarning("输入有误", "本次消耗请填写非负整数或留空。", parent=dlg)
                    return

            ok, msg = self.module.add_manual_drop_record(
                date_str=date_var.get().strip(),
                time_str=time_var.get().strip() or "00:00:00",
                quest_id=qid,
                item_key=ik,
                box=box_code,
                take_count=tk_val,
                note=note_var.get().strip(),
                increment_quest=inc_var.get(),
            )
            if not ok:
                messagebox.showwarning("补录失败", msg, parent=dlg)
                return
            self.refresh(force=True)
            dlg.destroy()

        foot = tk.Frame(dlg, bg=COLORS["bg"], padx=self._s(12), pady=self._s(8))
        foot.pack(fill="x")
        self._mk_btn(foot, "取消", "secondary", dlg.destroy).pack(side="right", padx=(self._s(6), 0))
        self._mk_btn(foot, "确认添加", "primary", _do_add).pack(side="right")

    def _on_delete_record(self, record_id: str, summary: str) -> None:
        if not messagebox.askyesno(
            "确认删除",
            f"确定删除这条出货日期记录吗？\n{summary}\n（不会改动上方副本累计计数）",
            parent=self.winfo_toplevel(),
        ):
            return
        if self.module.delete_drop_record(record_id):
            self.refresh(force=True)

    def _on_export(self) -> None:
        default_name = f"hitosi_special_drops_{datetime.now(DROP_TZ).strftime('%Y%m%d')}.json"
        path = filedialog.asksaveasfilename(
            title="导出特殊掉落备份 JSON",
            defaultextension=".json",
            initialfile=default_name,
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            parent=self.winfo_toplevel(),
        )
        if not path:
            return
        try:
            payload = self.module.export_backup_json()
            Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            messagebox.showinfo("导出成功", f"已导出特殊掉落统计备份至：\n{path}", parent=self.winfo_toplevel())
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc), parent=self.winfo_toplevel())

    def _on_import(self) -> None:
        path = filedialog.askopenfilename(
            title="导入特殊掉落备份 JSON",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            parent=self.winfo_toplevel(),
        )
        if not path:
            return
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            messagebox.showerror("读取失败", f"无法解析 JSON 文件：{exc}", parent=self.winfo_toplevel())
            return
        ok, msg = self.module.import_backup_json(raw)
        if ok:
            self.refresh(force=True)
            messagebox.showinfo("导入完成", msg, parent=self.winfo_toplevel())
        else:
            messagebox.showwarning("导入失败", msg, parent=self.winfo_toplevel())
