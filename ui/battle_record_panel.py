"""高难战斗全量录制与复盘面板（BattleRecordPanel）。

提供：
  - 天元 / 极法目标开关与「拿完数据落盘后自动 F5」控制；
  - 实时录制状态与 DeckCache（武器盘 / 角色技能详情 / 职业）缓存覆盖提示；
  - 历史战报清单、一键打开目录 / 打开 Markdown 战报 / 离线重算；
  - 直接在面板编辑并保存本场「轴原理与打法备注（strategy_notes.md）」，同步写入 AI 复盘报告。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, simpledialog
from typing import Any

from core.config import ConfigStore
from modules.battle_recorder import BattleRecorderModule
from modules.tengen_auto import TengenAutoModule
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    ModernButton,
    ScrollableFrame,
    ToggleButton,
    make_card,
)

__all__ = ["BattleRecordPanel"]


def _open_in_os(target: str | Path) -> bool:
    p = Path(target)
    if not p.exists():
        return False
    try:
        if sys.platform == "win32":
            os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
        return True
    except OSError:
        return False


class BattleRecordPanel(tk.Frame):
    """「高难录像」主面板（曜石黑极简卡片布局）。"""

    def __init__(
        self,
        parent: tk.Misc,
        recorder: BattleRecorderModule,
        config: ConfigStore,
        *,
        tengen_auto: TengenAutoModule | None = None,
        scale: float = 1.0,
    ) -> None:
        super().__init__(parent, bg=COLORS["bg"])
        self.recorder = recorder
        self.config = config
        self.tengen_auto = tengen_auto
        self._scale = scale

        self._last_live_sig: tuple | None = None
        self._last_advice_sig: str = ""
        self._last_auto_sig: tuple | None = None
        self._last_records_sig: tuple | None = None
        self._records: list[dict[str, Any]] = []
        self._filter_key: str = "all"
        self._filter_btns: dict[str, tk.Label] = {}
        self._selected_dir: str = ""
        self._notes_dirty: bool = False
        self._row_frames: list[tuple[str, tk.Frame, tk.Label, tk.Label]] = []
        self._compact_mode: bool = False

        self._build_ui()
        self.refresh(force=True)

    def set_compact(self, compact: bool, content_w: int = 0) -> None:
        self._compact_mode = bool(compact)
        wrap = max(self._s(260), (content_w - self._s(64)) if content_w > 0 else self._s(440 if compact else 620))
        half_wrap = max(self._s(180), (wrap - self._s(24)) // 2)
        try:
            self.live_info_lbl.configure(wraplength=wrap)
            self.deck_info_lbl.configure(wraplength=wrap)
            self.adv_gauges_lbl.configure(wraplength=wrap)
            self.adv_party_lbl.configure(wraplength=wrap)
            self.adv_headline_lbl.configure(wraplength=wrap)
            self.adv_steps_lbl.configure(wraplength=wrap)
            self.adv_warn_lbl.configure(wraplength=wrap)
            self.auto_plan_lbl.configure(wraplength=wrap)
            self.auto_status_lbl.configure(wraplength=wrap)
            self.adv_off_body.configure(wraplength=wrap if self._compact_mode else half_wrap)
            self.adv_on_body.configure(wraplength=wrap if self._compact_mode else half_wrap)
            self.selected_meta_lbl.configure(wraplength=wrap)
            if self._compact_mode:
                self._adv_off_card.grid_configure(row=0, column=0, columnspan=2, padx=0, pady=(0, self._s(6)))
                self._adv_on_card.grid_configure(row=1, column=0, columnspan=2, padx=0, pady=0)
                self._opt2_ws_wrap.pack_forget()
                self._opt2_ws_wrap.pack(in_=self._opt2_row2, side="left", padx=(0, self._s(10)))
                if not self._opt2_row2.winfo_ismapped():
                    self._opt2_row2.pack(fill="x", pady=(0, self._s(8)), after=self._opt2_row1)
            else:
                self._adv_off_card.grid_configure(row=0, column=0, columnspan=1, padx=(0, self._s(4)), pady=0)
                self._adv_on_card.grid_configure(row=0, column=1, columnspan=1, padx=(self._s(4), 0), pady=0)
                self._opt2_ws_wrap.pack_forget()
                self._opt2_ws_wrap.pack(in_=self._opt2_row1, side="left", padx=(0, self._s(12)))
                if self._opt2_row2.winfo_ismapped():
                    self._opt2_row2.pack_forget()
        except tk.TclError:
            pass

    def _s(self, v: int) -> int:
        return max(1, int(round(v * self._scale)))

    # ---------------- UI construction ----------------

    def _build_ui(self) -> None:
        self.sf = ScrollableFrame(self, bg=COLORS["bg"])
        self.sf.pack(fill="both", expand=True)
        body = self.sf.inner
        body.configure(padx=self._s(14), pady=self._s(12))

        # ---- 卡片 1：高难全量录制与拿完数据自动 F5 ----
        b1 = make_card(body, padx=self._s(12), pady=self._s(10))
        b1.pack(fill="x", pady=(0, self._s(10)))
        tk.Label(
            b1,
            text="高难战斗全量录制（天元 / 极法）",
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, self._s(8)))

        top_row = tk.Frame(b1, bg=COLORS["card"])
        top_row.pack(fill="x", pady=(0, self._s(8)))
        self.enabled_toggle = ToggleButton(
            top_row,
            value=bool(self.config.get("br_enabled", False)),
            on_toggle=lambda v: self._set_cfg("br_enabled", v),
        )
        self.enabled_toggle.pack(side="left", padx=(0, self._s(8)))
        tk.Label(
            top_row,
            text="启用高难全量录制",
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
        ).pack(side="left")

        self.status_badge = tk.Label(
            top_row,
            text="已关闭",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8, "bold"),
            padx=self._s(8),
            pady=self._s(2),
        )
        self.status_badge.pack(side="right")

        # 目标副本与自动 F5 选项（紧凑两行）
        opt1 = tk.Frame(b1, bg=COLORS["card"])
        opt1.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(opt1, text="录制目标：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(
            side="left", padx=(0, self._s(6))
        )
        self.tengen_toggle = self._make_labeled_toggle(
            opt1, "天元 (305491)", "br_target_tengen", True
        )
        self.faa0_toggle = self._make_labeled_toggle(
            opt1, "极法 (305581)", "br_target_faa0", True
        )
        self.all_toggle = self._make_labeled_toggle(
            opt1, "不限 Boss（调试）", "br_record_all_raids", False
        )

        opt2 = tk.Frame(b1, bg=COLORS["card"])
        opt2.pack(fill="x", pady=(0, self._s(6)))
        self._opt2_row1 = opt2
        self._opt2_row2 = tk.Frame(b1, bg=COLORS["card"])
        tk.Label(opt2, text="收包策略：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(
            side="left", padx=(0, self._s(6))
        )
        self.reload_atk_toggle = self._make_labeled_toggle(
            opt2, "A出去自动 F5", "br_auto_reload_after_attack", True
        )
        self.reload_sk_toggle = self._make_labeled_toggle(
            opt2, "技能/召唤后 F5", "br_auto_reload_after_skill", False
        )
        self.ws_toggle = self._make_labeled_toggle(
            b1, "录 WS 推送", "br_capture_ws", True, pack_in=opt2
        )
        self._opt2_ws_wrap = self.ws_toggle.master

        # 实时录制信息条
        live_box = tk.Frame(
            b1,
            bg=COLORS["surface"],
            padx=self._s(10),
            pady=self._s(8),
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        live_box.pack(fill="x", pady=(0, self._s(8)))

        self.live_info_lbl = tk.Label(
            live_box,
            text="待机中：开启后进入天元或极法即自动全量落盘，A 出去拿到完整回包后再自动 F5。",
            bg=COLORS["surface"],
            fg=COLORS["fg_sub"],
            font=(FONT_UI, 9),
            anchor="w",
            justify="left",
        )
        self.live_info_lbl.pack(fill="x")

        self.deck_info_lbl = tk.Label(
            live_box,
            text="编成缓存：0 套武器盘 · 0 名角色详情 · 0 个职业",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
            anchor="w",
            justify="left",
        )
        self.deck_info_lbl.pack(fill="x", pady=(self._s(3), 0))

        btn_row = tk.Frame(b1, bg=COLORS["card"])
        btn_row.pack(fill="x")
        ModernButton(
            btn_row,
            text="立即导出当前战报",
            command=self._on_export_active,
            variant="primary",
        ).pack(side="left", padx=(0, self._s(8)))
        ModernButton(
            btn_row,
            text="打开录像目录",
            command=self._on_open_root_dir,
            variant="secondary",
        ).pack(side="left", padx=(0, self._s(8)))
        ModernButton(
            btn_row,
            text="刷新清单",
            command=lambda: self.refresh(force=True),
            variant="ghost",
        ).pack(side="left")

        # ---- 卡片 2：天元实时打法优化器（纯本地毫秒计算，零 LLM 延迟）----
        b_adv = make_card(body, padx=self._s(12), pady=self._s(10))
        b_adv.pack(fill="x", pady=(0, self._s(10)))

        adv_hdr = tk.Frame(b_adv, bg=COLORS["card"])
        adv_hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            adv_hdr,
            text="天元实时打法优化器",
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
            anchor="w",
        ).pack(side="left")
        self.adv_ougi_badge = tk.Label(
            adv_hdr,
            text="待机",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8, "bold"),
            padx=self._s(8),
            pady=self._s(2),
        )
        self.adv_ougi_badge.pack(side="right")

        # 隐形数据与我方状态条
        gauge_box = tk.Frame(
            b_adv,
            bg=COLORS["surface"],
            padx=self._s(10),
            pady=self._s(6),
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        gauge_box.pack(fill="x", pady=(0, self._s(6)))
        self.adv_gauges_lbl = tk.Label(
            gauge_box,
            text="进天元后自动跟踪：奥义/技伤 5000w 累积 · 六龙龙气 · 坩埚/光轮活性 · 六龙真玉 · FC / 000",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_MONO, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.adv_gauges_lbl.pack(fill="x")
        self.adv_party_lbl = tk.Label(
            gauge_box,
            text="",
            bg=COLORS["surface"],
            fg=COLORS["fg_sub"],
            font=(FONT_MONO, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.adv_party_lbl.pack(fill="x", pady=(self._s(2), 0))

        # 双分支 What-If 对比栏（关奥义 A vs 开奥义 A）
        wif_grid = tk.Frame(b_adv, bg=COLORS["card"])
        wif_grid.pack(fill="x", pady=(0, self._s(6)))
        wif_grid.columnconfigure(0, weight=1, uniform="wif")
        wif_grid.columnconfigure(1, weight=1, uniform="wif")

        self._adv_off_card = tk.Frame(
            wif_grid,
            bg=COLORS["surface"],
            padx=self._s(8),
            pady=self._s(6),
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        self._adv_off_card.grid(row=0, column=0, sticky="nsew", padx=(0, self._s(4)))
        tk.Label(
            self._adv_off_card,
            text="关奥义 A",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8, "bold"),
            anchor="w",
        ).pack(fill="x")
        self.adv_off_body = tk.Label(
            self._adv_off_card,
            text="-",
            bg=COLORS["surface"],
            fg=COLORS["fg"],
            font=(FONT_UI, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(290),
        )
        self.adv_off_body.pack(fill="x", pady=(self._s(2), 0))

        self._adv_on_card = tk.Frame(
            wif_grid,
            bg=COLORS["surface"],
            padx=self._s(8),
            pady=self._s(6),
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        self._adv_on_card.grid(row=0, column=1, sticky="nsew", padx=(self._s(4), 0))
        tk.Label(
            self._adv_on_card,
            text="开奥义 A",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8, "bold"),
            anchor="w",
        ).pack(fill="x")
        self.adv_on_body = tk.Label(
            self._adv_on_card,
            text="-",
            bg=COLORS["surface"],
            fg=COLORS["fg"],
            font=(FONT_UI, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(290),
        )
        self.adv_on_body.pack(fill="x", pady=(self._s(2), 0))

        # 主推荐动作与风险预警条
        self.adv_rec_box = tk.Frame(
            b_adv,
            bg=COLORS["surface"],
            padx=self._s(10),
            pady=self._s(7),
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        self.adv_rec_box.pack(fill="x")
        self.adv_headline_lbl = tk.Label(
            self.adv_rec_box,
            text="等待天元对局开始（也可在下方选中历史录像点击「回测优化器」）",
            bg=COLORS["surface"],
            fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.adv_headline_lbl.pack(fill="x")
        self.adv_steps_lbl = tk.Label(
            self.adv_rec_box,
            text="",
            bg=COLORS["surface"],
            fg=COLORS["fg_sub"],
            font=(FONT_UI, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.adv_steps_lbl.pack(fill="x", pady=(self._s(2), 0))
        self.adv_warn_lbl = tk.Label(
            self.adv_rec_box,
            text="",
            bg=COLORS["surface"],
            fg=COLORS["red_fg"],
            font=(FONT_UI, 8, "bold"),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.adv_warn_lbl.pack(fill="x", pady=(self._s(2), 0))

        # Phase 3 全自动执行器控制条
        auto_box = tk.Frame(
            b_adv,
            bg=COLORS["surface"],
            padx=self._s(10),
            pady=self._s(8),
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        auto_box.pack(fill="x", pady=(self._s(8), 0))

        auto_hdr = tk.Frame(auto_box, bg=COLORS["surface"])
        auto_hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            auto_hdr,
            text="天元全自动执行器",
            bg=COLORS["surface"],
            fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"),
            anchor="w",
        ).pack(side="left")
        self.auto_anchor_badge = tk.Label(
            auto_hdr,
            text="未锚定编成",
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=(FONT_MONO, 8),
            padx=self._s(6),
            pady=self._s(1),
        )
        self.auto_anchor_badge.pack(side="left", padx=(self._s(8), 0))
        self.auto_phase_badge = tk.Label(
            auto_hdr,
            text="待机",
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8, "bold"),
            padx=self._s(8),
            pady=self._s(1),
        )
        self.auto_phase_badge.pack(side="right")

        self.auto_plan_lbl = tk.Label(
            auto_box,
            text="执行队列：-",
            bg=COLORS["surface"],
            fg=COLORS["fg_sub"],
            font=(FONT_MONO, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.auto_plan_lbl.pack(fill="x", pady=(0, self._s(6)))

        auto_btn_row = tk.Frame(auto_box, bg=COLORS["surface"])
        auto_btn_row.pack(fill="x", pady=(0, self._s(6)))
        self.auto_practice_btn = ModernButton(
            auto_btn_row,
            text="练习房自动",
            command=self._on_auto_practice_toggle,
            variant="primary",
        )
        self.auto_practice_btn.pack(side="left", padx=(0, self._s(6)))
        self.auto_step_btn = ModernButton(
            auto_btn_row,
            text="单回合步进",
            command=self._on_auto_step_turn,
            variant="secondary",
        )
        self.auto_step_btn.pack(side="left", padx=(0, self._s(6)))
        self.auto_battle_btn = ModernButton(
            auto_btn_row,
            text="战内接管",
            command=self._on_auto_battle_takeover,
            variant="secondary",
        )
        self.auto_battle_btn.pack(side="left", padx=(0, self._s(6)))
        self.auto_resume_btn = ModernButton(
            auto_btn_row,
            text="继续",
            command=self._on_auto_resume,
            variant="secondary",
        )
        self.auto_resume_btn.pack(side="left", padx=(0, self._s(6)))
        self.auto_retreat_btn = ModernButton(
            auto_btn_row,
            text="撤退",
            command=self._on_auto_retreat,
            variant="ghost",
        )
        self.auto_retreat_btn.pack(side="left", padx=(0, self._s(6)))
        self.auto_daily_btn = ModernButton(
            auto_btn_row,
            text="自发实战",
            command=self._on_auto_daily_host,
            variant="ghost",
        )
        self.auto_daily_btn.pack(side="left")

        auto_opt_row = tk.Frame(auto_box, bg=COLORS["surface"])
        auto_opt_row.pack(fill="x", pady=(0, self._s(4)))
        self.auto_anchor_btn = ModernButton(
            auto_opt_row,
            text="锚定编成",
            command=self._on_anchor_deck,
            variant="ghost",
        )
        self.auto_anchor_btn.pack(side="left", padx=(0, self._s(10)))
        self.auto_loop_toggle = self._make_labeled_toggle(
            auto_opt_row, "通关连打", "tengen_practice_loop", False
        )
        self.auto_backup_toggle = self._make_labeled_toggle(
            auto_opt_row, "40%放野", "tengen_auto_backup_40", False
        )
        self.auto_fastq_toggle = self._make_labeled_toggle(
            auto_opt_row, "同角色连点", "tengen_auto_fast_queue", True
        )

        self.auto_status_lbl = tk.Label(
            auto_box,
            text="就绪",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.auto_status_lbl.pack(fill="x")

        # ---- 卡片 3：战报归档与轴原理 ----
        b2 = make_card(body, padx=self._s(12), pady=self._s(10))
        b2.pack(fill="both", expand=True)

        arch_hdr = tk.Frame(b2, bg=COLORS["card"])
        arch_hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            arch_hdr,
            text="战报归档",
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
            anchor="w",
        ).pack(side="left")

        # 紧凑属性/结果筛选条
        self._filter_bar = tk.Frame(arch_hdr, bg=COLORS["card"])
        self._filter_bar.pack(side="right")
        for fkey, flbl in (
            ("all", "全部"),
            ("win", "通关"),
            ("火风", "火风"),
            ("水土", "水土"),
            ("光暗", "光暗"),
            ("faa0", "极法"),
        ):
            chip = tk.Label(
                self._filter_bar,
                text=flbl,
                bg=COLORS["surface"],
                fg=COLORS["muted"],
                font=(FONT_UI, 8, "bold"),
                padx=self._s(7),
                pady=self._s(2),
                cursor="hand2",
                highlightthickness=1,
                highlightbackground=COLORS["border"],
            )
            chip.pack(side="left", padx=(self._s(4), 0))
            chip.bind("<Button-1>", lambda _e, k=fkey: self._set_filter(k))
            self._filter_btns[fkey] = chip

        # 固定可视高度的滚动列表容器，避免大量历史记录把下方详情挤出视口
        list_wrap = tk.Frame(
            b2,
            bg=COLORS["bg"],
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        list_wrap.pack(fill="x", pady=(0, self._s(8)))
        self._rec_canvas = tk.Canvas(
            list_wrap,
            bg=COLORS["bg"],
            highlightthickness=0,
            bd=0,
            height=self._s(226),
        )
        self._rec_vbar = tk.Scrollbar(
            list_wrap,
            orient="vertical",
            command=self._rec_canvas.yview,
            bg=COLORS["surface"],
            troughcolor=COLORS["bg"],
            activebackground=COLORS["border_strong"],
            relief="flat",
            bd=0,
            width=self._s(8),
        )
        self._rec_canvas.configure(yscrollcommand=self._rec_vbar.set)
        self._rec_vbar.pack(side="right", fill="y")
        self._rec_canvas.pack(side="left", fill="both", expand=True)

        self.records_list_frame = tk.Frame(self._rec_canvas, bg=COLORS["bg"], padx=self._s(4), pady=self._s(4))
        self._rec_win_id = self._rec_canvas.create_window((0, 0), window=self.records_list_frame, anchor="nw")
        self.records_list_frame.bind(
            "<Configure>",
            lambda _e: self._rec_canvas.configure(scrollregion=self._rec_canvas.bbox("all")),
        )
        self._rec_canvas.bind(
            "<Configure>",
            lambda e: self._rec_canvas.itemconfigure(self._rec_win_id, width=e.width),
        )
        self._rec_canvas.bind("<Enter>", lambda _e: self._bind_rec_wheel(True))
        self._rec_canvas.bind("<Leave>", lambda _e: self._bind_rec_wheel(False))

        # 选中记录摘要 + 精简操作栏
        self.detail_box = tk.Frame(
            b2,
            bg=COLORS["surface"],
            padx=self._s(10),
            pady=self._s(8),
            highlightthickness=1,
            highlightbackground=COLORS["border"],
        )
        self.detail_box.pack(fill="x", pady=(0, self._s(8)))

        self.selected_title_lbl = tk.Label(
            self.detail_box,
            text="未选择战报",
            bg=COLORS["surface"],
            fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"),
            anchor="w",
        )
        self.selected_title_lbl.pack(fill="x")

        self.selected_meta_lbl = tk.Label(
            self.detail_box,
            text="",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_MONO, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.selected_meta_lbl.pack(fill="x", pady=(self._s(3), self._s(6)))

        act_bar = tk.Frame(self.detail_box, bg=COLORS["surface"])
        act_bar.pack(fill="x")
        self.btn_open_md = ModernButton(
            act_bar, text="打开 MD", command=self._on_open_selected_md, variant="secondary"
        )
        self.btn_open_md.pack(side="left", padx=(0, self._s(6)))
        self.btn_backtest = ModernButton(
            act_bar, text="回测优化器", command=self._on_backtest_selected, variant="secondary"
        )
        self.btn_backtest.pack(side="left", padx=(0, self._s(6)))
        self.btn_open_dir = ModernButton(
            act_bar, text="打开目录", command=self._on_open_selected_dir, variant="ghost"
        )
        self.btn_open_dir.pack(side="left", padx=(0, self._s(6)))
        self.btn_label = ModernButton(
            act_bar, text="打标签", command=self._on_label_selected, variant="ghost"
        )
        self.btn_label.pack(side="left", padx=(0, self._s(6)))
        self.btn_reanalyze = ModernButton(
            act_bar, text="重算", command=self._on_reanalyze_selected, variant="ghost"
        )
        self.btn_reanalyze.pack(side="left", padx=(0, self._s(6)))
        self.btn_copy_path = ModernButton(
            act_bar, text="复制路径", command=self._on_copy_md_path, variant="ghost"
        )
        self.btn_copy_path.pack(side="left", padx=(0, self._s(6)))
        self.btn_delete = ModernButton(
            act_bar, text="删除", command=self._on_delete_selected, variant="danger_soft"
        )
        self.btn_delete.pack(side="right")

        # 轴原理与打法备注编辑器
        notes_hdr = tk.Frame(b2, bg=COLORS["card"])
        notes_hdr.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(
            notes_hdr,
            text="轴原理备注（strategy_notes.md）",
            bg=COLORS["card"],
            fg=COLORS["fg_sub"],
            font=(FONT_UI, 9, "bold"),
        ).pack(side="left")
        self.notes_feedback_lbl = tk.Label(
            notes_hdr, text="", bg=COLORS["card"], fg=COLORS["green_fg"], font=(FONT_UI, 8)
        )
        self.notes_feedback_lbl.pack(side="right")

        self.notes_text = tk.Text(
            b2,
            height=9,
            bg=COLORS["input_bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            selectbackground=COLORS["accent"],
            selectforeground="#FFFFFF",
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            highlightcolor=COLORS["accent"],
            font=(FONT_MONO, 9),
            wrap="word",
            padx=self._s(8),
            pady=self._s(6),
        )
        self.notes_text.pack(fill="x", pady=(0, self._s(6)))
        self.notes_text.bind("<KeyRelease>", self._on_notes_edited)

        notes_btn_row = tk.Frame(b2, bg=COLORS["card"])
        notes_btn_row.pack(fill="x")
        self.btn_save_notes = ModernButton(
            notes_btn_row,
            text="保存轴原理并同步进战报",
            command=self._on_save_notes,
            variant="primary",
        )
        self.btn_save_notes.pack(side="left")

    def _make_labeled_toggle(
        self,
        parent: tk.Misc,
        label: str,
        cfg_key: str,
        default: bool,
        *,
        pack_in: tk.Misc | None = None,
    ) -> ToggleButton:
        wrap = tk.Frame(parent, bg=COLORS["card"])
        if pack_in is not None:
            wrap.pack(in_=pack_in, side="left", padx=(0, self._s(12)))
        else:
            wrap.pack(side="left", padx=(0, self._s(12)))
        sw = ToggleButton(
            wrap,
            value=bool(self.config.get(cfg_key, default)),
            on_toggle=lambda v, k=cfg_key: self._set_cfg(k, v),
        )
        sw.pack(side="left", padx=(0, self._s(5)))
        tk.Label(wrap, text=label, bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
        return sw

    # ---------------- config & actions ----------------

    def _set_cfg(self, key: str, value: bool) -> None:
        self.config.set(key, bool(value))
        self.refresh(force=True)

    # ---------------- Phase 3 Tengen Auto handlers ----------------

    def _on_auto_practice_toggle(self) -> None:
        if self.tengen_auto is None:
            return
        if self.tengen_auto.is_active:
            self.tengen_auto.stop("面板手动停止")
        else:
            loop_on = bool(self.config.get("tengen_practice_loop", False))
            ok, msg = self.tengen_auto.start_practice(loop=loop_on)
            if not ok:
                messagebox.showwarning("天元全自动", msg, parent=self)
        self.refresh(force=True)

    def _on_auto_step_turn(self) -> None:
        if self.tengen_auto is None:
            return
        ok, msg = self.tengen_auto.step_one_turn()
        if not ok:
            messagebox.showwarning("单回合步进", msg, parent=self)
        self.refresh(force=True)

    def _on_auto_battle_takeover(self) -> None:
        if self.tengen_auto is None:
            return
        if self.tengen_auto.is_active:
            self.tengen_auto.stop("面板手动停止")
        else:
            ok, msg = self.tengen_auto.start_battle_auto()
            if not ok:
                messagebox.showwarning("战内接管", msg, parent=self)
        self.refresh(force=True)

    def _on_auto_daily_host(self) -> None:
        if self.tengen_auto is None:
            return
        if self.tengen_auto.is_active:
            self.tengen_auto.stop("面板手动停止")
            self.refresh(force=True)
            return
        if not messagebox.askyesno(
            "正式自发天元",
            "将消耗今日自发次数与六龙素材进入正式天元并开启全自动，确认开始？",
            parent=self,
        ):
            return
        ok, msg = self.tengen_auto.start_daily_host()
        if not ok:
            messagebox.showwarning("正式自发", msg, parent=self)
        self.refresh(force=True)

    def _on_auto_resume(self) -> None:
        if self.tengen_auto is None:
            return
        ok, msg = self.tengen_auto.resume()
        if not ok:
            messagebox.showinfo("天元全自动", msg, parent=self)
        self.refresh(force=True)

    def _on_auto_retreat(self) -> None:
        if self.tengen_auto is None:
            return
        if not messagebox.askyesno(
            "主动撤退",
            "确认对当前战斗执行撤退（练习房撤退后原房间将解散）？",
            parent=self,
        ):
            return
        ok, msg = self.tengen_auto.retreat_current_raid()
        if not ok:
            messagebox.showwarning("撤退", msg, parent=self)
        self.refresh(force=True)

    def _on_anchor_deck(self) -> None:
        if self.tengen_auto is None:
            return
        ok, msg = self.tengen_auto.anchor_current_deck()
        if not ok:
            messagebox.showinfo("锚定编成", msg, parent=self)
        self.refresh(force=True)

    def _on_notes_edited(self, _e=None) -> None:
        self._notes_dirty = True
        self.notes_feedback_lbl.configure(text="未保存", fg=COLORS["yellow"])

    def _on_export_active(self) -> None:
        rep = self.recorder.finalize_active()
        if rep is None:
            messagebox.showinfo("提示", "当前没有进行中的录制会话。", parent=self.winfo_toplevel())
            return
        meta = rep.get("meta") or {}
        self.notes_feedback_lbl.configure(
            text=f"已导出：{meta.get('boss_name', '')} ({meta.get('total_turns', 0)}T)",
            fg=COLORS["green_fg"],
        )
        self.refresh(force=True)

    def _on_open_root_dir(self) -> None:
        self.recorder.records_dir.mkdir(parents=True, exist_ok=True)
        _open_in_os(self.recorder.records_dir)

    def _on_open_selected_dir(self) -> None:
        if self._selected_dir:
            _open_in_os(self._selected_dir)

    def _on_open_selected_md(self) -> None:
        if not self._selected_dir:
            return
        md_p = Path(self._selected_dir) / "battle_summary.md"
        if not md_p.exists():
            self.recorder.reanalyze(self._selected_dir)
        _open_in_os(md_p)

    def _on_copy_md_path(self) -> None:
        if not self._selected_dir:
            return
        md_p = Path(self._selected_dir) / "battle_summary.md"
        try:
            self.clipboard_clear()
            self.clipboard_append(str(md_p))
            self.notes_feedback_lbl.configure(text="已复制 battle_summary.md 路径", fg=COLORS["green_fg"])
        except tk.TclError:
            pass

    def _on_reanalyze_selected(self) -> None:
        if not self._selected_dir:
            return
        rep = self.recorder.reanalyze(self._selected_dir)
        meta = rep.get("meta") or {}
        self.notes_feedback_lbl.configure(
            text=f"重算完成 · {meta.get('total_turns', 0)}T / {meta.get('packet_count', 0)}包",
            fg=COLORS["green_fg"],
        )
        self.refresh(force=True)
        self._load_selected_detail(reload_notes=False)

    def _on_backtest_selected(self) -> None:
        if not self._selected_dir:
            return
        bt, md_p = self.recorder.backtest_record(self._selected_dir)
        self.notes_feedback_lbl.configure(
            text=f"回测完成({bt.get('turns_count', 0)}T) → advisor_backtest.md",
            fg=COLORS["green_fg"],
        )
        _open_in_os(md_p)

    def _on_save_notes(self) -> None:
        if not self._selected_dir:
            messagebox.showinfo("提示", "请先选择一场战报记录。", parent=self.winfo_toplevel())
            return
        txt = self.notes_text.get("1.0", "end-1c")
        self.recorder.save_notes_and_reanalyze(self._selected_dir, txt)
        self._notes_dirty = False
        self.notes_feedback_lbl.configure(text="已保存并同步进 battle_summary.md", fg=COLORS["green_fg"])
        self.refresh(force=True)

    def _on_label_selected(self) -> None:
        if not self._selected_dir:
            return
        cur = next((str(r.get("label") or "") for r in self._records if r["dir"] == self._selected_dir), "")
        val = simpledialog.askstring(
            "战报短标签",
            "输入短标签（留空清除，如：水土新轴 / 40%稳过）：",
            initialvalue=cur,
            parent=self.winfo_toplevel(),
        )
        if val is None:
            return
        self.recorder.set_record_label(self._selected_dir, val)
        self.refresh(force=True)

    def _on_delete_selected(self) -> None:
        if not self._selected_dir:
            return
        rec = next((r for r in self._records if r["dir"] == self._selected_dir), None)
        name = (rec.get("route") or rec.get("boss_name") or Path(self._selected_dir).name) if rec else Path(self._selected_dir).name
        turns_s = f" ({rec.get('total_turns', 0)}T)" if rec else ""
        if not messagebox.askyesno(
            "删除战报",
            f"确认永久删除该条战报归档？\n{name}{turns_s}",
            parent=self.winfo_toplevel(),
        ):
            return
        if self.recorder.delete_record(self._selected_dir):
            self._selected_dir = ""
            self._notes_dirty = False
            self.refresh(force=True)

    def _bind_rec_wheel(self, bind: bool) -> None:
        try:
            if bind:
                self._rec_canvas.bind_all("<MouseWheel>", self._on_rec_wheel, add="+")
            else:
                self._rec_canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass

    def _on_rec_wheel(self, event) -> str | None:
        try:
            bbox = self._rec_canvas.bbox("all")
            if not bbox or (bbox[3] - bbox[1]) <= self._rec_canvas.winfo_height():
                return None
            delta = -1 if event.delta > 0 else 1
            self._rec_canvas.yview_scroll(delta, "units")
            return "break"
        except tk.TclError:
            return None

    def _set_filter(self, key: str) -> None:
        if key == self._filter_key:
            return
        self._filter_key = key
        self._render_records_list(self._records)

    def _filter_records(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        fk = self._filter_key
        if fk == "all":
            return records
        if fk == "win":
            return [r for r in records if r.get("result") == "win"]
        if fk == "faa0":
            return [r for r in records if r.get("raid_kind") == "faa0"]
        return [r for r in records if r.get("opening_pair") == fk]

    def _update_filter_chips(self, records: list[dict[str, Any]]) -> None:
        counts = {
            "all": len(records),
            "win": sum(1 for r in records if r.get("result") == "win"),
            "火风": sum(1 for r in records if r.get("opening_pair") == "火风"),
            "水土": sum(1 for r in records if r.get("opening_pair") == "水土"),
            "光暗": sum(1 for r in records if r.get("opening_pair") == "光暗"),
            "faa0": sum(1 for r in records if r.get("raid_kind") == "faa0"),
        }
        labels = {"all": "全部", "win": "通关", "火风": "火风", "水土": "水土", "光暗": "光暗", "faa0": "极法"}
        for k, chip in self._filter_btns.items():
            active = k == self._filter_key
            cnt = counts.get(k, 0)
            chip.configure(
                text=f"{labels[k]} {cnt}" if cnt else labels[k],
                bg=COLORS["accent_soft"] if active else COLORS["surface"],
                fg=COLORS["accent_text"] if active else COLORS["muted"],
                highlightbackground=COLORS["accent_border"] if active else COLORS["border"],
            )

    # ---------------- rendering & refresh ----------------

    def _select_record(self, rec_dir: str) -> None:
        if rec_dir == self._selected_dir:
            return
        self._selected_dir = rec_dir
        self._notes_dirty = False
        self._highlight_rows()
        self._load_selected_detail(reload_notes=True)

    def _highlight_rows(self) -> None:
        for rdir, row_f, title_l, meta_l in self._row_frames:
            sel = rdir == self._selected_dir
            bg = COLORS["accent_soft"] if sel else COLORS["surface"]
            border = COLORS["accent_border"] if sel else COLORS["border"]
            row_f.configure(bg=bg, highlightbackground=border)
            title_l.configure(bg=bg, fg=COLORS["accent_text"] if sel else COLORS["fg"])
            meta_l.configure(bg=bg)

    def _load_selected_detail(self, *, reload_notes: bool = True) -> None:
        if not self._selected_dir:
            self.selected_title_lbl.configure(text="未选择战报")
            self.selected_meta_lbl.configure(text="")
            return
        rdir = Path(self._selected_dir)
        rec_item = next((r for r in self._records if r["dir"] == self._selected_dir), None)
        rep_p = rdir / "battle_report.json"
        if rep_p.exists():
            try:
                rep = json.loads(rep_p.read_text(encoding="utf-8"))
                meta = rep.get("meta") or {}
                deck = rep.get("deck") or {}
                t50 = rep.get("tengen_50m_summary") or {}
                lbl_s = f"[{rec_item['label']}] " if (rec_item and rec_item.get("label")) else ""
                route_s = (rec_item.get("route") if rec_item else "") or meta.get("route") or meta.get("boss_name", rdir.name)
                res_map = {"win": "通关", "lose": "战败", "retreat": "撤退", "recording": "录制中", "in_progress": "未终局"}
                res_s = res_map.get(str((rec_item or {}).get("result") or meta.get("result") or ""), str(meta.get("result") or ""))
                title = f"{lbl_s}{route_s}  ·  {res_s}  ·  raid={meta.get('raid_id', '')}"
                tot_d = sum(int(v or 0) for v in (meta.get("total_damage_by_bucket") or {}).values())
                parts = [
                    f"{meta.get('total_turns', 0)}T / HP {(rec_item or {}).get('final_hp_pct', meta.get('final_hp_pct', 0)):.1f}%",
                    f"总伤 {tot_d / 1e8:.2f}亿" if tot_d >= 1e8 else f"总伤 {tot_d // 10000}w",
                    "武器盘✓" if deck.get("has_weapon_grid") else "仅战内",
                ]
                stage_s = (rec_item or {}).get("final_stage_tag") or meta.get("final_stage_tag")
                if stage_s:
                    parts.append(stage_s)
                if t50:
                    parts.append(
                        f"5000w {t50.get('yunciat_cap90m_hits', 0)}/{t50.get('yunciat_cap90m_total', 0)}"
                    )
                if meta.get("backup_sent_at_turn") is not None:
                    parts.append(f"T{meta['backup_sent_at_turn']}({meta.get('backup_sent_at_hp_pct')}%)发码")
                self.selected_title_lbl.configure(text=title)
                self.selected_meta_lbl.configure(text=" ｜ ".join(parts))
            except Exception:  # noqa: BLE001
                self.selected_title_lbl.configure(text=rdir.name)
                self.selected_meta_lbl.configure(text="点击「重算」生成摘要")
        else:
            self.selected_title_lbl.configure(text=rdir.name)
            self.selected_meta_lbl.configure(text="正在后台生成战报…")

        if reload_notes and not self._notes_dirty:
            txt = self.recorder.read_notes(rdir)
            self.notes_text.delete("1.0", "end")
            self.notes_text.insert("1.0", txt)
            self.notes_feedback_lbl.configure(text="")

    @staticmethod
    def _fmt_short_time(started_at: str, folder: str) -> str:
        s = str(started_at or "")
        if len(s) >= 16 and s[4] == "-":
            return f"{s[5:10]} {s[11:16]}"
        f = str(folder or "")
        if len(f) >= 13 and f[8] == "_":
            return f"{f[4:6]}-{f[6:8]} {f[9:11]}:{f[11:13]}"
        return f[:13]

    def _render_records_list(self, records: list[dict[str, Any]]) -> None:
        self._update_filter_chips(records)
        for child in self.records_list_frame.winfo_children():
            child.destroy()
        self._row_frames = []

        visible = self._filter_records(records)
        if not visible:
            tk.Label(
                self.records_list_frame,
                text="暂无匹配战报" if records else "暂无高难录像记录",
                bg=COLORS["bg"],
                fg=COLORS["muted"],
                font=(FONT_UI, 8),
                anchor="w",
            ).pack(fill="x", padx=self._s(6), pady=self._s(8))
            return

        pair_styles = {
            "火风": ("#2b1612", "#fb923c"),
            "水土": ("#102133", "#60a5fa"),
            "光暗": ("#211830", "#c084fc"),
            "极法": (COLORS["cyan_soft"], COLORS["cyan_fg"]),
        }

        for rec in visible[:50]:
            rdir = str(rec["dir"])
            row = tk.Frame(
                self.records_list_frame,
                bg=COLORS["surface"],
                padx=self._s(8),
                pady=self._s(5),
                highlightthickness=1,
                highlightbackground=COLORS["border"],
                cursor="hand2",
            )
            row.pack(fill="x", pady=(0, self._s(3)))

            # 1. 状态色标
            res = str(rec.get("result") or "")
            f_hp = float(rec.get("final_hp_pct", 100.0))
            if res == "win":
                st_txt, st_bg, st_fg = "通关", COLORS["green_soft"], COLORS["green_fg"]
            elif res == "recording":
                st_txt, st_bg, st_fg = "录中", COLORS["red_soft"], COLORS["red_fg"]
            elif res == "lose":
                st_txt, st_bg, st_fg = "战败", COLORS["red_soft"], COLORS["red_fg"]
            elif f_hp <= 40.5 and rec.get("raid_kind") == "tengen":
                st_txt, st_bg, st_fg = "40%", COLORS["cyan_soft"], COLORS["cyan_fg"]
            elif res == "retreat":
                st_txt, st_bg, st_fg = "撤退", COLORS["yellow_soft"], COLORS["yellow_fg"]
            else:
                st_txt, st_bg, st_fg = "未终", COLORS["card_alt"], COLORS["muted"]

            st_lbl = tk.Label(
                row,
                text=st_txt,
                bg=st_bg,
                fg=st_fg,
                font=(FONT_UI, 8, "bold"),
                width=4,
                pady=self._s(1),
            )
            st_lbl.pack(side="left", padx=(0, self._s(5)))

            # 2. 开局龙对 / 副本色标
            kind = str(rec.get("raid_kind") or "other")
            op = str(rec.get("opening_pair") or "")
            badge_k = op if (kind == "tengen" and op) else ("极法" if kind == "faa0" else "其他")
            p_bg, p_fg = pair_styles.get(badge_k, (COLORS["card_alt"], COLORS["muted"]))
            op_lbl = tk.Label(
                row,
                text=badge_k,
                bg=p_bg,
                fg=p_fg,
                font=(FONT_UI, 8, "bold"),
                width=4,
                pady=self._s(1),
            )
            op_lbl.pack(side="left", padx=(0, self._s(7)))

            # 3. 路线 / 自定义标签
            route_txt = str(rec.get("route") or rec.get("boss_name") or rec.get("folder"))
            if rec.get("label"):
                title_txt = f"{rec['label']} · {route_txt}"
            else:
                title_txt = route_txt
            if rec.get("is_trial_multi"):
                title_txt += " [练]"

            t_lbl = tk.Label(
                row, text=title_txt, bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w"
            )
            t_lbl.pack(side="left", fill="x", expand=True)

            # 4. 右侧等宽核心数据：时间 | 回合 | 终血 | 坩埚/光轮
            tm_s = self._fmt_short_time(str(rec.get("started_at") or ""), str(rec.get("folder") or ""))
            turns_n = int(rec.get("total_turns") or 0)
            stage_s = str(rec.get("final_stage_tag") or "-")
            if res == "win" and rec.get("crucible_at_40") is not None:
                stage_s = f"40坩{rec['crucible_at_40']}"
            meta_txt = f"{tm_s}  {turns_n:>2d}T  {f_hp:>5.1f}%  {stage_s}"

            m_lbl = tk.Label(
                row, text=meta_txt, bg=COLORS["surface"], fg=COLORS["muted"], font=(FONT_MONO, 8), anchor="e"
            )
            m_lbl.pack(side="right", padx=(self._s(6), 0))

            for w in (row, st_lbl, op_lbl, t_lbl, m_lbl):
                w.bind("<Button-1>", lambda _e, d=rdir: self._select_record(d))
            self._row_frames.append((rdir, row, t_lbl, m_lbl))

        if not self._selected_dir or not any(r["dir"] == self._selected_dir for r in visible):
            self._selected_dir = str(visible[0]["dir"])
            self._notes_dirty = False
            self._load_selected_detail(reload_notes=True)
        self._highlight_rows()

    def refresh(self, *, force: bool = False) -> None:
        st = self.recorder.get_live_status()
        cfg_sig = (
            bool(self.config.get("br_enabled", False)),
            bool(self.config.get("br_target_tengen", True)),
            bool(self.config.get("br_target_faa0", True)),
            bool(self.config.get("br_record_all_raids", False)),
            bool(self.config.get("br_auto_reload_after_attack", True)),
            bool(self.config.get("br_auto_reload_after_skill", False)),
            bool(self.config.get("br_capture_ws", True)),
        )
        live_sig = (
            cfg_sig,
            st["recording"],
            st["raid_id"],
            st["turn"],
            st["boss_hp_pct"],
            st["omen_text"],
            st["packet_count"],
            st["auto_reloads"],
            st["has_deck_snapshot"],
            st["deck_cache"]["decks"],
            st["deck_cache"]["npcs"],
            st["deck_cache"]["jobs"],
            st["state_version"],
        )

        if force or live_sig != self._last_live_sig:
            self._last_live_sig = live_sig
            self.enabled_toggle.set_value(cfg_sig[0])
            self.tengen_toggle.set_value(cfg_sig[1])
            self.faa0_toggle.set_value(cfg_sig[2])
            self.all_toggle.set_value(cfg_sig[3])
            self.reload_atk_toggle.set_value(cfg_sig[4])
            self.reload_sk_toggle.set_value(cfg_sig[5])
            self.ws_toggle.set_value(cfg_sig[6])

            if st["recording"]:
                self.status_badge.configure(
                    text=f"录制中 · T{st['turn']}",
                    bg=COLORS["red_soft"],
                    fg=COLORS["red_fg"],
                )
                omen_note = f" ｜ 予兆：{st['omen_text']}" if st["omen_text"] else ""
                deck_note = " ｜ 武器盘✓" if st["has_deck_snapshot"] else ""
                self.live_info_lbl.configure(
                    text=(
                        f"正在录制：{st['boss_name']} (raid={st['raid_id']}) · "
                        f"HP {st['boss_hp_pct']:.1f}% · 已录 {st['packet_count']} 包 · "
                        f"自动F5 {st['auto_reloads']} 次{deck_note}{omen_note}"
                    ),
                    fg=COLORS["fg"],
                )
            elif cfg_sig[0]:
                self.status_badge.configure(
                    text="待机监听中",
                    bg=COLORS["green_soft"],
                    fg=COLORS["green_fg"],
                )
                self.live_info_lbl.configure(
                    text="已开启高难监听：进入天元/极法战斗页即自动全量落盘，A 出去拿完完整数据后自动 F5。",
                    fg=COLORS["fg_sub"],
                )
            else:
                self.status_badge.configure(
                    text="已关闭",
                    bg=COLORS["surface"],
                    fg=COLORS["muted"],
                )
                self.live_info_lbl.configure(
                    text="待机中：开启后进入天元或极法即自动全量落盘，A 出去拿到完整回包后再自动 F5。",
                    fg=COLORS["muted"],
                )

            dc = st["deck_cache"]
            prio_s = f" · 最近编成 #{dc['last_priority']}" if dc.get("last_priority") else ""
            self.deck_info_lbl.configure(
                text=f"编成缓存：已收录 {dc['decks']} 套武器盘 · {dc['npcs']} 名角色详情 · {dc['jobs']} 个职业{prio_s}"
            )

        self._refresh_advisor_card(force=force)
        self._refresh_auto_card(force=force)

        recs = self.recorder.list_records(limit=50)
        rec_sig = tuple(
            (
                r["dir"],
                r["total_turns"],
                r["packet_count"],
                r["result"],
                r["has_weapon_grid"],
                r.get("route"),
                r.get("final_hp_pct"),
                r.get("final_stage_tag"),
                r.get("label"),
            )
            for r in recs
        )
        if force or rec_sig != self._last_records_sig:
            self._last_records_sig = rec_sig
            self._records = recs
            self._render_records_list(recs)
            if self._selected_dir:
                self._load_selected_detail(reload_notes=False)

    def _refresh_advisor_card(self, *, force: bool = False) -> None:
        adv = self.recorder.get_live_advice()
        sig = json.dumps(adv, ensure_ascii=False, sort_keys=True) if adv else ""
        if not force and sig == self._last_advice_sig:
            return
        self._last_advice_sig = sig

        if not adv:
            self.adv_ougi_badge.configure(text="待机", bg=COLORS["surface"], fg=COLORS["muted"])
            self.adv_gauges_lbl.configure(
                text="进天元后自动跟踪：奥义/技伤 5000w 累积 · 六龙龙气 · 坩埚/光轮活性 · 六龙真玉 · FC / 000",
                fg=COLORS["muted"],
            )
            self.adv_party_lbl.configure(text="")
            self.adv_off_body.configure(text="-")
            self.adv_on_body.configure(text="-")
            self.adv_rec_box.configure(bg=COLORS["surface"], highlightbackground=COLORS["border"])
            self.adv_headline_lbl.configure(
                text="等待天元对局开始（也可在下方选中历史录像点击「回测优化器」）",
                bg=COLORS["surface"],
                fg=COLORS["muted"],
            )
            self.adv_steps_lbl.configure(text="", bg=COLORS["surface"])
            self.adv_warn_lbl.configure(text="", bg=COLORS["surface"])
            return

        hg = adv.get("hidden_gauges") or {}
        rec = adv.get("recommendation") or {}
        wo = adv.get("what_if_off") or {}
        wn = adv.get("what_if_on") or {}

        ougi_mode = str(rec.get("ougi_mode") or "关奥义")
        badge_bg = COLORS["accent_soft"] if ougi_mode == "开奥义" else COLORS["green_soft"]
        badge_fg = COLORS["accent_text"] if ougi_mode == "开奥义" else COLORS["green_fg"]
        pair_s = adv.get("pair") or ""
        self.adv_ougi_badge.configure(
            text=f"T{adv.get('turn', 1)} {pair_s} {adv.get('boss_hp_pct', 0):.1f}% · 建议{ougi_mode}",
            bg=badge_bg,
            fg=badge_fg,
        )

        # 第一行：隐形 5000w 槽（含距触发差值）+ 龙气 + 坩埚/光轮/真玉 + FC + 000
        def _fw(v: int) -> str:
            if v >= 100_000_000:
                return f"{v / 100_000_000:.2f}亿"
            return f"{int(round(v / 10_000))}w" if v >= 10_000 else str(int(v))

        def _fg(val: int, rem: int, tag: str) -> str:
            if val >= 50_000_000:
                return f"{_fw(val)}(满){tag}"
            return f"{_fw(val)}(差{_fw(rem)}){tag}"

        o_p = "[停]" if hg.get("ougi_paused") else ""
        s_p = "[停]" if hg.get("skill_paused") else ("[!灰]" if hg.get("skill_grey_zone") else "")
        drag_s = " ".join(f"{d['elem']}{d['lv']}" for d in (adv.get("dragons") or [])) or "-"
        phase_items = []
        if adv.get("boss_hp_pct", 100.0) > 40.0:
            if hg.get("route_label"):
                phase_items.append(str(hg["route_label"]))
            o_val = int(hg.get("ougi", 0) or 0)
            s_val = int(hg.get("skill", 0) or 0)
            o_rem = int(hg.get("ougi_rem", max(0, 50_000_000 - o_val)) or 0)
            s_rem = int(hg.get("skill_rem", max(0, 50_000_000 - s_val)) or 0)
            phase_items.append(f"奥:{_fg(o_val, o_rem, o_p)}")
            phase_items.append(f"技:{_fg(s_val, s_rem, s_p)}")
            phase_items.append(f"龙气:{drag_s}")
            phase_items.append(f"坩埚:{adv.get('crucible_lv', 0)}")
        else:
            if adv.get("pearls"):
                phase_items.append(f"真玉:{''.join(adv['pearls'])}({len(adv['pearls'])})")
            if adv.get("halo_lv"):
                phase_items.append(f"光轮:{adv['halo_lv']} 活性:{adv.get('halo_activity', 0)}/6")
            else:
                phase_items.append(f"坩埚:{adv.get('crucible_lv', 0)}")
        phase_items.append(f"FC:{hg.get('fc_gauge', 0)}%")
        phase_items.append(f"000:{hg.get('s000_state', '-')}")
        self.adv_gauges_lbl.configure(text=" ｜ ".join(phase_items), fg=COLORS["fg"])

        # 第二行：我方关键状态
        unit_lbl = {"nia": "妮娅期", "rei": "0妈期"}.get(str(hg.get("phase_unit") or ""), "常规")
        df = adv.get("damage_forecast") or {}
        lethal_chars = df.get("lethal_chars") or []
        max_dmg = int(hg.get("est_max_boss_dmg") or 0)
        dmg_txt = (
            f"⚠致死:{lethal_chars[0]['name'][:2]}({int(round(lethal_chars[0]['est_dmg']/10000))}w)"
            if lethal_chars
            else (f"预伤:~{max_dmg/10000:.1f}w" if max_dmg >= 10000 else f"预伤:{max_dmg}")
        )
        ch3_cd = int(hg.get("ch_s3_cd", 99) or 0)
        if hg.get("chatra_counter_active"):
            ch3_lbl = "牛3护"
        elif hg.get("ch_s3_ok"):
            ch3_lbl = "牛3✓"
        elif ch3_cd < 99:
            ch3_lbl = f"牛3:{ch3_cd}"
        else:
            ch3_lbl = ""
        p_parts = [
            unit_lbl,
            f"2动{'✓' if hg.get('mc_double_strike') else '✕'}",
            f"时龙1{'✓' if hg.get('oro_s1_active') else '✕'}",
            *([ch3_lbl] if ch3_lbl else []),
            f"印{hg.get('mc_crests', 0)}",
            f"书{hg.get('zosimos_cnt', 0)}/3",
            f"因果{hg.get('oro_karma', 0)}/4",
            f"药:{hg.get('pot_small', 0)}绿/{hg.get('pot_large', 0)}蓝",
            f"最低:{hg.get('min_hp_name', '-')[:2]} {hg.get('min_hp_pct', 100)}%",
            dmg_txt,
        ]
        if adv.get("omen_text"):
            p_parts.insert(0, f"予兆:{adv['omen_text']}")
        self.adv_party_lbl.configure(text=" · ".join(p_parts))

        # 双栏 What-If（含当前点 A 预计奥义/技伤与落槽）
        is_pre40 = adv.get("boss_hp_pct", 100.0) > 40.0
        wo_est_o = int(wo.get("est_ougi_dmg", 0) or 0)
        wo_est_s = int(wo.get("est_skill_dmg", 0) or 0)
        wn_est_o = int(wn.get("est_ougi_dmg", 0) or 0)
        wn_est_s = int(wn.get("est_skill_dmg", 0) or 0)
        if is_pre40:
            off_dmg_line = f"本A预估: 奥{_fw(wo_est_o)} / 技{_fw(wo_est_s)} → 槽 奥{_fw(int(wo.get('proj_ougi', 0) or 0))} 技{_fw(int(wo.get('proj_skill', 0) or 0))}"
            on_dmg_line = f"本A预估: 奥{_fw(wn_est_o)} / 技{_fw(wn_est_s)} → 槽 奥{_fw(int(wn.get('proj_ougi', 0) or 0))} 技{_fw(int(wn.get('proj_skill', 0) or 0))}"
        else:
            off_dmg_line = f"本A预估: 奥{_fw(wo_est_o)} / 技{_fw(wo_est_s)}"
            on_dmg_line = f"本A预估: 奥{_fw(wn_est_o)} / 技{_fw(wn_est_s)}"
        off_txt = (
            f"{wo.get('clear_status', '-')}\n"
            f"{off_dmg_line}\n"
            f"压至 {wo.get('est_hp', 0):.1f}% → 下回合: {wo.get('next_omen', '-')}"
        )
        on_txt = (
            f"{wn.get('clear_status', '-')}\n"
            f"{on_dmg_line}\n"
            f"压至 {wn.get('est_hp', 0):.1f}% (FC→{wn.get('est_fc_after', 0)}%) → 下回合: {wn.get('next_omen', '-')}"
        )
        self.adv_off_body.configure(text=off_txt)
        self.adv_on_body.configure(text=on_txt)
        self._adv_off_card.configure(
            highlightbackground=COLORS["accent_border"] if ougi_mode == "关奥义" else COLORS["border"]
        )
        self._adv_on_card.configure(
            highlightbackground=COLORS["accent_border"] if ougi_mode == "开奥义" else COLORS["border"]
        )

        # 主推荐条与风险预警
        warns = rec.get("warnings") or []
        has_red = any("🔴" in w for w in warns)
        rec_bg = COLORS["red_soft"] if has_red else COLORS["accent_soft"]
        rec_bd = COLORS["red_fg"] if has_red else COLORS["accent_border"]
        self.adv_rec_box.configure(bg=rec_bg, highlightbackground=rec_bd)
        self.adv_headline_lbl.configure(
            text=f"[{ougi_mode}] {rec.get('headline', '')}",
            bg=rec_bg,
            fg=COLORS["red_fg"] if has_red else COLORS["accent_text"],
        )
        step_lines = " → ".join(rec.get("steps") or [])
        reason_s = rec.get("reason") or ""
        tips_s = " / ".join(rec.get("tips") or [])
        detail_lines = [x for x in (step_lines, reason_s, f"提示：{tips_s}" if tips_s else "") if x]
        self.adv_steps_lbl.configure(text="\n".join(detail_lines), bg=rec_bg)
        self.adv_warn_lbl.configure(
            text="\n".join(warns) if warns else "",
            bg=rec_bg,
            fg=COLORS["red_fg"] if has_red else COLORS["yellow"],
        )

    def _refresh_auto_card(self, *, force: bool = False) -> None:
        if self.tengen_auto is None:
            return
        ast = self.tengen_auto.get_status()
        adv = self.recorder.get_live_advice()
        plan = (adv.get("action_plan") or {}) if isinstance(adv, dict) else {}
        acts = plan.get("actions") or []
        plan_txt = " → ".join(str(a.get("label") or a.get("kind") or "") for a in acts[:10]) if acts else "-"
        if len(acts) > 10:
            plan_txt += f" …(+{len(acts) - 10})"
        loop_v = bool(self.config.get("tengen_practice_loop", False))
        bk_v = bool(self.config.get("tengen_auto_backup_40", False))
        fq_v = bool(self.config.get("tengen_auto_fast_queue", True))

        sig = (
            ast["active"],
            ast["mode"],
            ast["phase"],
            ast["paused"],
            ast["status_text"],
            ast["wait_pearls_rem_s"],
            ast["runs_completed"],
            ast["anchor_deck_id"],
            ast["anchor_deck_name"],
            ast["state_version"],
            plan_txt,
            loop_v,
            bk_v,
            fq_v,
        )
        if not force and sig == self._last_auto_sig:
            return
        self._last_auto_sig = sig

        self.auto_loop_toggle.set_value(loop_v)
        self.auto_backup_toggle.set_value(bk_v)
        self.auto_fastq_toggle.set_value(fq_v)

        anc_id = ast["anchor_deck_id"]
        anc_nm = ast["anchor_deck_name"]
        if anc_id:
            anc_txt = f"锚定 #{anc_id}" + (f" {anc_nm[:8]}" if anc_nm else "")
            self.auto_anchor_badge.configure(text=anc_txt, bg=COLORS["green_soft"], fg=COLORS["green_fg"])
        else:
            self.auto_anchor_badge.configure(text="未锚定编成", bg=COLORS["card"], fg=COLORS["muted"])

        self.auto_plan_lbl.configure(text=f"执行队列：{plan_txt}")

        if ast["paused"]:
            self.auto_phase_badge.configure(text=f"暂停 · {ast['pause_code']}", bg=COLORS["red_soft"], fg=COLORS["red_fg"])
            self.auto_status_lbl.configure(text=ast["status_text"], fg=COLORS["red_fg"])
        elif ast["active"]:
            mode_lbl = {
                "practice_once": "练习房",
                "practice_loop": f"连打({ast['runs_completed']}胜)",
                "daily_host": "正式自发",
                "battle_auto": "战内自动",
                "battle_step": "单回合",
                "retreating": "撤退中",
            }.get(ast["mode"], ast["mode"])
            self.auto_phase_badge.configure(text=mode_lbl, bg=COLORS["accent_soft"], fg=COLORS["accent_text"])
            self.auto_status_lbl.configure(text=ast["status_text"], fg=COLORS["fg"])
        else:
            self.auto_phase_badge.configure(text="待机", bg=COLORS["card"], fg=COLORS["muted"])
            self.auto_status_lbl.configure(text=ast["status_text"] or "就绪", fg=COLORS["muted"])

        if ast["active"]:
            self.auto_practice_btn.configure(text="停止执行", variant="danger")
            self.auto_step_btn.configure(state="disabled")
            self.auto_battle_btn.configure(state="disabled")
            self.auto_daily_btn.configure(state="disabled")
        else:
            self.auto_practice_btn.configure(text="练习房自动", variant="primary")
            self.auto_step_btn.configure(state="normal")
            self.auto_battle_btn.configure(state="normal")
            self.auto_daily_btn.configure(state="normal")

        self.auto_resume_btn.configure(state="normal" if ast["paused"] else "disabled")
