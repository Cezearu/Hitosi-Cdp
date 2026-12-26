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
from tkinter import messagebox
from typing import Any

from core.config import ConfigStore
from modules.battle_recorder import BattleRecorderModule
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
        scale: float = 1.0,
    ) -> None:
        super().__init__(parent, bg=COLORS["bg"])
        self.recorder = recorder
        self.config = config
        self._scale = scale

        self._last_live_sig: tuple | None = None
        self._last_records_sig: tuple | None = None
        self._records: list[dict[str, Any]] = []
        self._selected_dir: str = ""
        self._notes_dirty: bool = False
        self._row_frames: list[tuple[str, tk.Frame, tk.Label, tk.Label]] = []
        self._compact_mode: bool = False

        self._build_ui()
        self.refresh(force=True)

    def set_compact(self, compact: bool, content_w: int = 0) -> None:
        self._compact_mode = bool(compact)
        wrap = max(self._s(260), (content_w - self._s(64)) if content_w > 0 else self._s(440 if compact else 620))
        try:
            self.live_info_lbl.configure(wraplength=wrap)
            self.deck_info_lbl.configure(wraplength=wrap)
            self.selected_meta_lbl.configure(wraplength=wrap)
            if self._compact_mode:
                self._opt2_ws_wrap.pack_forget()
                self._opt2_ws_wrap.pack(in_=self._opt2_row2, side="left", padx=(0, self._s(10)))
                if not self._opt2_row2.winfo_ismapped():
                    self._opt2_row2.pack(fill="x", pady=(0, self._s(8)), after=self._opt2_row1)
            else:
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

        # ---- 卡片 2：已录制战报清单与轴原理补充 ----
        b2 = make_card(body, padx=self._s(12), pady=self._s(10))
        b2.pack(fill="both", expand=True)
        tk.Label(
            b2,
            text="战报归档与轴原理补充（供 AI / 人工复盘）",
            bg=COLORS["card"],
            fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, self._s(8)))

        self.records_list_frame = tk.Frame(b2, bg=COLORS["card"])
        self.records_list_frame.pack(fill="x", pady=(0, self._s(8)))

        # 选中记录摘要 + 操作栏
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
            text="未选择战报记录",
            bg=COLORS["surface"],
            fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"),
            anchor="w",
        )
        self.selected_title_lbl.pack(fill="x")

        self.selected_meta_lbl = tk.Label(
            self.detail_box,
            text="打完一场天元/极法后，可在此查看 5000万验算摘要、打开 Markdown 战报并补充轴原理。",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8),
            anchor="w",
            justify="left",
            wraplength=self._s(620),
        )
        self.selected_meta_lbl.pack(fill="x", pady=(self._s(3), self._s(6)))

        act_bar = tk.Frame(self.detail_box, bg=COLORS["surface"])
        act_bar.pack(fill="x")
        self.btn_open_dir = ModernButton(
            act_bar, text="打开目录", command=self._on_open_selected_dir, variant="secondary"
        )
        self.btn_open_dir.pack(side="left", padx=(0, self._s(6)))
        self.btn_open_md = ModernButton(
            act_bar, text="打开 MD 战报", command=self._on_open_selected_md, variant="secondary"
        )
        self.btn_open_md.pack(side="left", padx=(0, self._s(6)))
        self.btn_reanalyze = ModernButton(
            act_bar, text="离线重算战报", command=self._on_reanalyze_selected, variant="ghost"
        )
        self.btn_reanalyze.pack(side="left", padx=(0, self._s(6)))
        self.btn_copy_path = ModernButton(
            act_bar, text="复制 MD 路径", command=self._on_copy_md_path, variant="ghost"
        )
        self.btn_copy_path.pack(side="left")

        # 轴原理与打法备注编辑器
        notes_hdr = tk.Frame(b2, bg=COLORS["card"])
        notes_hdr.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(
            notes_hdr,
            text="本场轴原理与打法补充（strategy_notes.md）：",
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

    def _on_save_notes(self) -> None:
        if not self._selected_dir:
            messagebox.showinfo("提示", "请先选择一场战报记录。", parent=self.winfo_toplevel())
            return
        txt = self.notes_text.get("1.0", "end-1c")
        self.recorder.save_notes_and_reanalyze(self._selected_dir, txt)
        self._notes_dirty = False
        self.notes_feedback_lbl.configure(text="已保存并同步进 battle_summary.md", fg=COLORS["green_fg"])
        self.refresh(force=True)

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
            self.selected_title_lbl.configure(text="未选择战报记录")
            self.selected_meta_lbl.configure(
                text="打完一场天元/极法后，可在此查看 5000万验算摘要、打开 Markdown 战报并补充轴原理。"
            )
            return
        rdir = Path(self._selected_dir)
        rep_p = rdir / "battle_report.json"
        if rep_p.exists():
            try:
                rep = json.loads(rep_p.read_text(encoding="utf-8"))
                meta = rep.get("meta") or {}
                deck = rep.get("deck") or {}
                t50 = rep.get("tengen_50m_summary") or {}
                solvers = rep.get("omen_solvers") or []
                title = f"{meta.get('boss_name', rdir.name)}  ·  raid={meta.get('raid_id', '')}  ·  {meta.get('result', '')}"
                parts = [
                    f"共 {meta.get('total_turns', 0)} 回合 / {meta.get('packet_count', 0)} 包 / F5 {meta.get('reload_count', 0)} 次",
                    "含完整武器盘" if deck.get("has_weapon_grid") else "仅战内技能召唤",
                    f"予兆类型 {len(solvers)} 种",
                ]
                if t50:
                    parts.append(
                        f"天元5000w验算: Y模型 {t50.get('yunciat_cap90m_hits', 0)}/{t50.get('yunciat_cap90m_total', 0)}"
                        f" vs 朴素 {t50.get('naive_reset_hits', 0)}/{t50.get('naive_reset_total', 0)}"
                    )
                if meta.get("backup_sent_at_turn") is not None:
                    parts.append(f"T{meta['backup_sent_at_turn']}({meta.get('backup_sent_at_hp_pct')}%)发码")
                self.selected_title_lbl.configure(text=title)
                self.selected_meta_lbl.configure(text=" ｜ ".join(parts))
            except Exception:  # noqa: BLE001
                self.selected_title_lbl.configure(text=rdir.name)
                self.selected_meta_lbl.configure(text="已发现原始包，可点击「离线重算战报」生成完整摘要。")
        else:
            self.selected_title_lbl.configure(text=rdir.name)
            self.selected_meta_lbl.configure(text="仅存 raw_packets.jsonl，点击「离线重算战报」即可生成 JSON & MD。")

        if reload_notes and not self._notes_dirty:
            txt = self.recorder.read_notes(rdir)
            self.notes_text.delete("1.0", "end")
            self.notes_text.insert("1.0", txt)
            self.notes_feedback_lbl.configure(text="")

    def _render_records_list(self, records: list[dict[str, Any]]) -> None:
        for child in self.records_list_frame.winfo_children():
            child.destroy()
        self._row_frames = []

        if not records:
            tk.Label(
                self.records_list_frame,
                text="暂无高难录像记录。开启上方开关后，进入天元或极法即可自动全量录制。",
                bg=COLORS["card"],
                fg=COLORS["muted"],
                font=(FONT_UI, 8),
                anchor="w",
            ).pack(fill="x", pady=self._s(4))
            return

        kind_labels = {"tengen": "天元", "faa0": "极法", "other": "其他"}
        for rec in records[:20]:
            rdir = str(rec["dir"])
            row = tk.Frame(
                self.records_list_frame,
                bg=COLORS["surface"],
                padx=self._s(8),
                pady=self._s(6),
                highlightthickness=1,
                highlightbackground=COLORS["border"],
                cursor="hand2",
            )
            row.pack(fill="x", pady=(0, self._s(4)))

            tag = kind_labels.get(str(rec.get("raid_kind") or "other"), "其他")
            title_txt = f"[{tag}] {rec.get('boss_name') or rec.get('folder')}"
            deck_tag = "武器盘✓" if rec.get("has_weapon_grid") else "仅战内"
            meta_txt = (
                f"{rec.get('started_at') or rec.get('folder')[:15]}  ·  "
                f"{rec.get('total_turns', 0)}T  ·  {rec.get('result', '')}  ·  {deck_tag}"
            )

            t_lbl = tk.Label(
                row, text=title_txt, bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w"
            )
            t_lbl.pack(side="left", fill="x", expand=True)
            m_lbl = tk.Label(
                row, text=meta_txt, bg=COLORS["surface"], fg=COLORS["muted"], font=(FONT_MONO, 8), anchor="e"
            )
            m_lbl.pack(side="right")

            for w in (row, t_lbl, m_lbl):
                w.bind("<Button-1>", lambda _e, d=rdir: self._select_record(d))
            self._row_frames.append((rdir, row, t_lbl, m_lbl))

        if not self._selected_dir or not any(r["dir"] == self._selected_dir for r in records):
            self._selected_dir = str(records[0]["dir"])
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

        recs = self.recorder.list_records(limit=20)
        rec_sig = tuple(
            (r["dir"], r["total_turns"], r["packet_count"], r["result"], r["has_weapon_grid"])
            for r in recs
        )
        if force or rec_sig != self._last_records_sig:
            self._last_records_sig = rec_sig
            self._records = recs
            self._render_records_list(recs)
            if self._selected_dir:
                self._load_selected_detail(reload_notes=False)
