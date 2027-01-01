"""自动自发面板（AutoHostPanel）— 每日自发清单、链接核对、自动放野配置与河道堵车插播控制。"""

from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox
from typing import Any, Callable

from core.config import ConfigStore
from core.image_cache import ImageCache
from core.raid_db import RaidCatalog
from core.wiki_host_lookup import normalize_host_hash
from modules.autohost import AutoHostModule
from modules.autojoin import AutoJoinModule
from ui.raid_picker import open_raid_picker
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    ModernButton,
    ScrollableFrame,
    ToggleButton,
    apply_dark_titlebar,
    make_card,
    place_window_near_parent,
    style_entry,
)

__all__ = ["AutoHostPanel", "AutoHostItemDialog", "AutoHostAddUrlDialog"]


class AutoHostItemDialog(tk.Toplevel):
    """单条自发副本配置弹窗（模式、目标次数、自动放野、链接与今日进度微调）。"""

    def __init__(
        self,
        master: tk.Misc,
        autohost: AutoHostModule,
        raid_db: RaidCatalog,
        item: dict[str, Any],
        *,
        scale: float = 1.0,
        on_saved: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(master)
        self.autohost = autohost
        self.raid_db = raid_db
        self.item = dict(item)
        self.qid = str(item.get("questId") or "")
        self._scale = scale
        self._on_saved = on_saved

        self.withdraw()
        self.title(f"配置自动自发 · {self.item.get('name') or self.qid}")
        self.configure(bg=COLORS["bg"])
        self.resizable(False, False)
        self.transient(master.winfo_toplevel())
        apply_dark_titlebar(self)

        self._build_ui()
        place_window_near_parent(self, master)
        self.deiconify()
        self.grab_set()

    def _s(self, v: int) -> int:
        return max(1, int(round(v * self._scale)))

    def _build_ui(self) -> None:
        wrap = tk.Frame(self, bg=COLORS["bg"], padx=self._s(16), pady=self._s(14))
        wrap.pack(fill="both", expand=True)

        entry = self.raid_db.get(self.qid)
        entry_title = (entry.chapter_name or entry.primary_boss_name) if entry else ""
        title_txt = entry_title or self.item.get("name") or f"副本 #{self.qid}"
        tk.Label(
            wrap, text=f"{title_txt}  (#{self.qid})",
            bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 10, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, self._s(10)))

        # 1. 自发链接
        host_hash, verified, src = self.autohost.get_effective_host_info(self.qid)
        src_hint = "游戏实测已验证" if (verified and src == "game_verified") else (
            "手动链接（已验证）" if verified else ("Wiki 候选（待试跳核对）" if host_hash else "尚未获取")
        )
        tk.Label(
            wrap, text=f"自发选召链接（当前：{src_hint}）",
            bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        ).pack(fill="x")
        self._url_var = tk.StringVar(value=self.item.get("hostUrl") or host_hash)
        ent_url = tk.Entry(wrap, textvariable=self._url_var, width=52, font=(FONT_MONO, 9))
        style_entry(ent_url)
        ent_url.pack(fill="x", ipady=self._s(3), pady=(self._s(3), self._s(8)))

        # 2. SuperKey 模式
        r1 = tk.Frame(wrap, bg=COLORS["bg"])
        r1.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(r1, text="战斗模式：", bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 9)).pack(side="left")
        self._sk_mode = tk.StringVar(value=str(self.item.get("skMode") or "full"))
        for val, lbl in (("full", "F9 FullAuto"), ("attack", "F10 仅Auto")):
            tk.Radiobutton(
                r1, text=lbl, variable=self._sk_mode, value=val,
                bg=COLORS["bg"], fg=COLORS["fg"], selectcolor=COLORS["surface"],
                activebackground=COLORS["bg"], activeforeground=COLORS["fg"],
                font=(FONT_UI, 9),
            ).pack(side="left", padx=(self._s(4), self._s(10)))

        # 2b. 每日次数与无限开关（取消 20 次上限；开启无限不限制周回次数并默认排到最后）
        r2 = tk.Frame(wrap, bg=COLORS["bg"])
        r2.pack(fill="x", pady=(0, self._s(3)))
        tk.Label(r2, text="每日次数：", bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 9)).pack(side="left")
        init_target = max(1, int(self.item.get("targetCount", 1) or 1))
        self._unlimited_on = bool(self.item.get("unlimited", False))
        self._target_var = tk.StringVar(value=str(init_target))
        ModernButton(
            r2, text="−", command=lambda: self._step_target(-1), variant="ghost",
            font=(FONT_UI, 9, "bold"), padx=self._s(7), pady=self._s(1), radius=self._s(5),
        ).pack(side="left", padx=(self._s(4), self._s(2)))
        self._ent_target = tk.Entry(r2, textvariable=self._target_var, width=6, justify="left", font=(FONT_MONO, 9))
        style_entry(self._ent_target)
        self._ent_target.pack(side="left", padx=self._s(2), ipady=self._s(2))
        ModernButton(
            r2, text="+", command=lambda: self._step_target(1), variant="ghost",
            font=(FONT_UI, 9, "bold"), padx=self._s(7), pady=self._s(1), radius=self._s(5),
        ).pack(side="left", padx=(self._s(2), self._s(8)))
        for preset in (1, 2, 3):
            ModernButton(
                r2, text=f"{preset}次", command=lambda v=preset: self._set_target(v), variant="secondary",
                font=(FONT_UI, 8, "bold"), padx=self._s(6), pady=self._s(1), radius=self._s(5),
            ).pack(side="left", padx=(0, self._s(4)))
        tk.Label(r2, text="无限：", bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold")).pack(side="left", padx=(self._s(8), self._s(2)))
        self._unlimited_toggle = ToggleButton(
            r2, value=self._unlimited_on,
            on_toggle=self._set_unlimited,
            width=4,
        )
        self._unlimited_toggle.pack(side="left")

        self._target_hint_lbl = tk.Label(
            wrap, text="", bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        )
        self._target_hint_lbl.pack(fill="x", pady=(0, self._s(8)))
        self._sync_unlimited_ui()

        # 3. 自动放野配置
        bk_card = make_card(wrap, padx=self._s(10), pady=self._s(8))
        bk_card.pack(fill="x", pady=(0, self._s(10)))
        bk_top = tk.Frame(bk_card, bg=COLORS["card"])
        bk_top.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(bk_top, text="自动放野（发救援依頼）", bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold")).pack(side="left")
        self._backup_on = bool(self.item.get("autoBackup", False))
        self._backup_toggle = ToggleButton(
            bk_top, value=self._backup_on,
            on_toggle=lambda v: setattr(self, "_backup_on", bool(v)),
            width=4,
        )
        self._backup_toggle.pack(side="right")

        bk_row = tk.Frame(bk_card, bg=COLORS["card"])
        bk_row.pack(fill="x")
        tk.Label(bk_row, text="第", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
        self._bturn_var = tk.StringVar(value=str(int(self.item.get("backupTurn", 0) or 0)))
        self._ent_bturn = tk.Entry(bk_row, textvariable=self._bturn_var, width=5, justify="left", font=(FONT_MONO, 9))
        style_entry(self._ent_bturn)
        self._ent_bturn.pack(side="left", padx=self._s(3), ipady=self._s(2))
        tk.Label(bk_row, text="回合  或  贡献 ≥", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
        honor_wan = int(self.item.get("backupHonor", 0) or 0) / 10000.0
        h_str = "" if honor_wan <= 0 else (f"{int(honor_wan)}" if honor_wan.is_integer() else f"{honor_wan:.1f}")
        self._bhonor_var = tk.StringVar(value=h_str or "0")
        self._ent_bhonor = tk.Entry(bk_row, textvariable=self._bhonor_var, width=7, justify="left", font=(FONT_MONO, 9))
        style_entry(self._ent_bhonor)
        self._ent_bhonor.pack(side="left", padx=self._s(3), ipady=self._s(2))
        tk.Label(bk_row, text="万", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
        tk.Label(
            bk_card,
            text="提示：回合与贡献均填 0 表示进本立刻放野；任一填 >0 则满足其中任意条件即放野。",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        ).pack(fill="x", pady=(self._s(4), 0))

        # 4. 今日进度手动微调
        prog = self.autohost.get_item_progress(self.qid)
        pr_row = tk.Frame(wrap, bg=COLORS["bg"])
        pr_row.pack(fill="x", pady=(0, self._s(12)))
        self._prog_lbl = tk.Label(
            pr_row,
            text=self._format_prog(prog),
            bg=COLORS["bg"], fg=COLORS["accent_text"], font=(FONT_UI, 8, "bold"),
        )
        self._prog_lbl.pack(side="left")

        for txt, variant, fn in (
            ("+1", "ghost", lambda: self._adj_prog(1)),
            ("-1", "ghost", lambda: self._adj_prog(-1)),
            ("标已完成", "teal", lambda: self._set_prog_status("done", "手动标为已完成")),
            ("重置今日", "danger_soft", self._reset_prog),
        ):
            ModernButton(
                pr_row, text=txt, command=fn, variant=variant,
                font=(FONT_UI, 8, "bold"), padx=self._s(7), pady=self._s(2), radius=self._s(5),
            ).pack(side="right", padx=(self._s(4), 0))

        # 5. 保存 / 取消
        foot = tk.Frame(wrap, bg=COLORS["bg"])
        foot.pack(fill="x")
        ModernButton(
            foot, text="保存配置", command=self._save, variant="primary",
            font=(FONT_UI, 9, "bold"), padx=self._s(14), pady=self._s(5), radius=self._s(6),
        ).pack(side="right")
        ModernButton(
            foot, text="取消", command=self.destroy, variant="secondary",
            font=(FONT_UI, 9, "bold"), padx=self._s(12), pady=self._s(5), radius=self._s(6),
        ).pack(side="right", padx=(0, self._s(8)))

    def _sync_unlimited_ui(self) -> None:
        if self._unlimited_on:
            self._ent_target.configure(state="disabled")
            self._target_hint_lbl.configure(
                text="已开启无限：不限制该副本周回次数，保存后默认排到队列最后。",
                fg=COLORS["cyan_fg"],
            )
        else:
            self._ent_target.configure(state="normal")
            entry = self.raid_db.get(self.qid)
            lim = int(getattr(entry, "daily_host_limit", 0) or 0) if entry is not None else 0
            def_lim = int(getattr(entry, "default_daily_host_limit", 0) or 0) if entry is not None else 0
            if lim > 0 and def_lim > 0 and lim > def_lim:
                hint = f"当前每日上限 {lim} 次（活动提升，平时 {def_lim} 次；活动结束后自动回落）。"
                fg = COLORS["cyan_fg"]
            elif lim > 0:
                hint = f"当前游戏每日上限 {lim} 次；达设定次数后自动标已完成。"
                fg = COLORS["muted"]
            else:
                hint = "无次数上限限制（填正整数）；达设定次数后自动标已完成。"
                fg = COLORS["muted"]
            self._target_hint_lbl.configure(text=hint, fg=fg)

    def _set_unlimited(self, val: bool) -> None:
        self._unlimited_on = bool(val)
        try:
            self._unlimited_toggle.set_value(self._unlimited_on)
        except Exception:  # noqa: BLE001
            pass
        self._sync_unlimited_ui()

    def _step_target(self, delta: int) -> None:
        if self._unlimited_on:
            self._set_unlimited(False)
        try:
            cur = int(float(self._target_var.get().strip() or "1"))
        except ValueError:
            cur = 1
        self._set_target(cur + delta)

    def _set_target(self, val: int) -> None:
        if self._unlimited_on:
            self._set_unlimited(False)
        clamped = max(1, int(val))
        self._target_var.set(str(clamped))
        try:
            self._ent_target.icursor(tk.END)
        except tk.TclError:
            pass

    @staticmethod
    def _format_prog(prog: dict[str, Any]) -> str:
        st_map = {"pending": "待执行", "done": "已完成", "skipped": "已跳过"}
        st_txt = st_map.get(prog.get("status", "pending"), "待执行")
        return f"今日进度：已打 {prog.get('done', 0)} 次 · {st_txt}"

    def _adj_prog(self, delta: int) -> None:
        rec = self.autohost.adjust_done_count(self.qid, delta)
        self._prog_lbl.configure(text=self._format_prog(rec))
        if self._on_saved:
            self._on_saved()

    def _set_prog_status(self, st: str, reason: str) -> None:
        self.autohost.set_item_status(self.qid, st, reason)
        self._prog_lbl.configure(text=self._format_prog(self.autohost.get_item_progress(self.qid)))
        if self._on_saved:
            self._on_saved()

    def _reset_prog(self) -> None:
        self.autohost.reset_today_progress(self.qid)
        self._prog_lbl.configure(text=self._format_prog(self.autohost.get_item_progress(self.qid)))
        if self._on_saved:
            self._on_saved()

    def _save(self) -> None:
        raw_url = self._url_var.get().strip()
        host_url_override = ""
        if raw_url:
            norm = normalize_host_hash(raw_url)
            if not norm:
                messagebox.showwarning("链接格式无效", "请输入有效的自发选召链接（形如 #quest/supporter/305601/1/0/525）。", parent=self)
                return
            # 若用户手动修改了链接，直接同步写入副本库并标为 manual 已验证
            cur_h, cur_v, _ = self.autohost.get_effective_host_info(self.qid)
            if norm != cur_h or not cur_v:
                self.raid_db.set_host_url(self.qid, norm, source="manual", verified=True, lock_field=True)
            host_url_override = norm

        try:
            target_cnt = max(1, int(float(self._target_var.get().strip() or "1")))
        except ValueError:
            target_cnt = 1
        try:
            b_turn = max(0, min(99, int(float(self._bturn_var.get().strip() or "0"))))
        except ValueError:
            b_turn = 0
        try:
            b_honor = max(0, int(round(float(self._bhonor_var.get().strip() or "0") * 10000)))
        except ValueError:
            b_honor = 0

        self.autohost.update_item(
            self.qid,
            {
                "skMode": self._sk_mode.get(),
                "targetCount": target_cnt,
                "unlimited": bool(self._unlimited_on),
                "autoBackup": bool(self._backup_on),
                "backupTurn": b_turn,
                "backupHonor": b_honor,
                "hostUrl": host_url_override,
            },
        )
        if self._on_saved:
            self._on_saved()
        self.destroy()


class AutoHostAddUrlDialog(tk.Toplevel):
    """通过粘贴选召页 URL 或 #quest/supporter/... 直接添加自发副本的弹窗（不依赖副本库）。"""

    def __init__(
        self,
        master: tk.Misc,
        autohost: AutoHostModule,
        raid_db: RaidCatalog,
        *,
        scale: float = 1.0,
        on_added: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(master)
        self.autohost = autohost
        self.raid_db = raid_db
        self._scale = scale
        self._on_added = on_added

        self.withdraw()
        self.title("粘贴链接直接添加自发副本")
        self.configure(bg=COLORS["bg"])
        self.resizable(False, False)
        self.transient(master.winfo_toplevel())
        apply_dark_titlebar(self)

        self._build_ui()
        place_window_near_parent(self, master)
        self.deiconify()
        self.grab_set()

    def _s(self, v: int) -> int:
        return max(1, int(round(v * self._scale)))

    def _build_ui(self) -> None:
        wrap = tk.Frame(self, bg=COLORS["bg"], padx=self._s(16), pady=self._s(14))
        wrap.pack(fill="both", expand=True)

        tk.Label(
            wrap,
            text="粘贴完整选召页链接（例如 https://game.granbluefantasy.jp/#quest/supporter/800011/22）",
            bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, self._s(4)))

        url_row = tk.Frame(wrap, bg=COLORS["bg"])
        url_row.pack(fill="x", pady=(0, self._s(4)))
        self._url_var = tk.StringVar(value="")
        self._ent_url = tk.Entry(url_row, textvariable=self._url_var, width=50, font=(FONT_MONO, 9))
        style_entry(self._ent_url)
        self._ent_url.pack(side="left", fill="x", expand=True, ipady=self._s(3), padx=(0, self._s(6)))
        ModernButton(
            url_row, text="粘贴", command=self._paste_clipboard, variant="secondary",
            font=(FONT_UI, 8, "bold"), padx=self._s(8), pady=self._s(3), radius=self._s(5),
        ).pack(side="right")

        self._preview_lbl = tk.Label(
            wrap,
            text="支持任意 Extra / 特殊星本 / 活动 / 多人自发选召链接，无需先进入副本库。",
            bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        )
        self._preview_lbl.pack(fill="x", pady=(0, self._s(8)))

        tk.Label(
            wrap, text="显示名称（选填，留空则自动读取游戏副本名或 #questId）",
            bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        ).pack(fill="x")
        self._name_var = tk.StringVar(value="")
        ent_name = tk.Entry(wrap, textvariable=self._name_var, width=50, font=(FONT_UI, 9))
        style_entry(ent_name)
        ent_name.pack(fill="x", ipady=self._s(3), pady=(self._s(3), self._s(8)))

        # 战斗模式
        r1 = tk.Frame(wrap, bg=COLORS["bg"])
        r1.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(r1, text="战斗模式：", bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 9)).pack(side="left")
        self._sk_mode = tk.StringVar(value="full")
        for val, lbl in (("full", "F9 FullAuto"), ("attack", "F10 仅Auto")):
            tk.Radiobutton(
                r1, text=lbl, variable=self._sk_mode, value=val,
                bg=COLORS["bg"], fg=COLORS["fg"], selectcolor=COLORS["surface"],
                activebackground=COLORS["bg"], activeforeground=COLORS["fg"],
                font=(FONT_UI, 9),
            ).pack(side="left", padx=(self._s(4), self._s(10)))

        # 每日次数 + 无限开关
        r2 = tk.Frame(wrap, bg=COLORS["bg"])
        r2.pack(fill="x", pady=(0, self._s(12)))
        tk.Label(r2, text="每日次数：", bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 9)).pack(side="left")
        self._unlimited_on = False
        self._target_var = tk.StringVar(value="1")
        ModernButton(
            r2, text="−", command=lambda: self._step_target(-1), variant="ghost",
            font=(FONT_UI, 9, "bold"), padx=self._s(7), pady=self._s(1), radius=self._s(5),
        ).pack(side="left", padx=(self._s(4), self._s(2)))
        self._ent_target = tk.Entry(r2, textvariable=self._target_var, width=6, justify="left", font=(FONT_MONO, 9))
        style_entry(self._ent_target)
        self._ent_target.pack(side="left", padx=self._s(2), ipady=self._s(2))
        ModernButton(
            r2, text="+", command=lambda: self._step_target(1), variant="ghost",
            font=(FONT_UI, 9, "bold"), padx=self._s(7), pady=self._s(1), radius=self._s(5),
        ).pack(side="left", padx=(self._s(2), self._s(10)))
        tk.Label(r2, text="无限：", bg=COLORS["bg"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold")).pack(side="left", padx=(self._s(4), self._s(2)))
        self._unlimited_toggle = ToggleButton(
            r2, value=False,
            on_toggle=self._set_unlimited,
            width=4,
        )
        self._unlimited_toggle.pack(side="left")

        foot = tk.Frame(wrap, bg=COLORS["bg"])
        foot.pack(fill="x")
        ModernButton(
            foot, text="确认添加", command=self._submit, variant="primary",
            font=(FONT_UI, 9, "bold"), padx=self._s(14), pady=self._s(5), radius=self._s(6),
        ).pack(side="right")
        ModernButton(
            foot, text="取消", command=self.destroy, variant="secondary",
            font=(FONT_UI, 9, "bold"), padx=self._s(12), pady=self._s(5), radius=self._s(6),
        ).pack(side="right", padx=(0, self._s(8)))

        self._url_var.trace_add("write", lambda *_: self._update_preview())
        self._ent_url.bind("<Return>", lambda _e: self._submit())
        self._ent_url.focus_set()

    def _paste_clipboard(self) -> None:
        try:
            txt = str(self.clipboard_get() or "").strip()
        except tk.TclError:
            txt = ""
        if txt:
            self._url_var.set(txt)

    def _set_unlimited(self, val: bool) -> None:
        self._unlimited_on = bool(val)
        try:
            self._unlimited_toggle.set_value(self._unlimited_on)
            self._ent_target.configure(state="disabled" if self._unlimited_on else "normal")
        except tk.TclError:
            pass

    def _step_target(self, delta: int) -> None:
        if self._unlimited_on:
            self._set_unlimited(False)
        try:
            cur = int(float(self._target_var.get().strip() or "1"))
        except ValueError:
            cur = 1
        self._target_var.set(str(max(1, cur + delta)))

    def _update_preview(self) -> None:
        raw = self._url_var.get().strip()
        if not raw:
            self._preview_lbl.configure(
                text="支持任意 Extra / 特殊星本 / 活动 / 多人自发选召链接，无需先进入副本库。",
                fg=COLORS["muted"],
            )
            return
        norm = normalize_host_hash(raw)
        if not norm:
            self._preview_lbl.configure(
                text="未识别为有效的自发选召链接（需含 #quest/supporter/<id>/...，不支持 supporter_raid 救援链接）。",
                fg=COLORS["red_fg"],
            )
            return
        from modules.autohost import _extract_supporter_qid
        qid = _extract_supporter_qid(norm)
        entry = self.raid_db.get(qid) if qid else None
        known = (entry.chapter_name or entry.primary_boss_name) if entry else ""
        if known:
            self._preview_lbl.configure(
                text=f"已识别副本：{known} (#{qid})  →  {norm}",
                fg=COLORS["green_fg"],
            )
        else:
            self._preview_lbl.configure(
                text=f"已解析新副本 #{qid}  →  {norm}（首次进入将自动补全游戏原名）",
                fg=COLORS["cyan_fg"],
            )

    def _submit(self) -> None:
        raw_url = self._url_var.get().strip()
        try:
            t_cnt = max(1, int(float(self._target_var.get().strip() or "1")))
        except ValueError:
            t_cnt = 1
        ok, msg, qid = self.autohost.add_item_by_url(
            raw_url,
            name=self._name_var.get().strip(),
            target_count=t_cnt,
            unlimited=self._unlimited_on,
            sk_mode=self._sk_mode.get(),
        )
        if not ok:
            messagebox.showwarning("无法添加", msg, parent=self)
            return
        if self._on_added:
            self._on_added(qid, msg)
        self.destroy()


class AutoHostPanel(tk.Frame):
    """「自动自发」独立 Tab 面板。"""

    def __init__(
        self,
        parent: tk.Misc,
        autohost: AutoHostModule,
        autojoin: AutoJoinModule,
        raid_db: RaidCatalog,
        image_cache: ImageCache,
        config: ConfigStore,
        *,
        scale: float = 1.0,
    ) -> None:
        super().__init__(parent, bg=COLORS["bg"], padx=max(1, int(round(14 * scale))), pady=max(1, int(round(12 * scale))))
        self.autohost = autohost
        self.autojoin = autojoin
        self.raid_db = raid_db
        self.image_cache = image_cache
        self.config = config
        self._scale = scale

        self._photo_refs: dict[str, tk.PhotoImage] = {}
        self._last_header_key: Any = None
        self._last_struct_key: Any = None
        self._last_list_key: Any = None
        self._row_refs: dict[str, dict[str, Any]] = {}
        self._wiki_busy_qids: set[str] = set()
        self._feedback_text: str = ""
        self._feedback_ok: bool = True
        self._compact_mode: bool = False
        self._destroyed = False

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy)
        self.refresh(force=True)

    def set_compact(self, compact: bool, content_w: int = 0) -> None:
        compact_b = bool(compact)
        changed = compact_b != self._compact_mode
        self._compact_mode = compact_b
        wrap = max(self._s(260), (content_w - self._s(64)) if content_w > 0 else self._s(440 if compact_b else 640))
        try:
            self.feedback_lbl.configure(wraplength=wrap)
            self.jam_live_lbl.configure(wraplength=wrap)
        except tk.TclError:
            pass
        if not changed:
            return
        try:
            if self._compact_mode:
                self._add_by_url_btn.pack_forget()
                self._reset_today_btn.pack_forget()
                self._add_by_url_btn.pack(in_=self._btn_row2, side="left", padx=(0, self._s(6)))
                self._reset_today_btn.pack(in_=self._btn_row2, side="left")
                if not self._btn_row2.winfo_ismapped():
                    self._btn_row2.pack(fill="x", pady=(self._s(6), self._s(8)), after=self._btn_row1)
            else:
                self._add_by_url_btn.pack_forget()
                self._reset_today_btn.pack_forget()
                self._add_by_url_btn.pack(in_=self._btn_row1, side="left", padx=(0, self._s(6)))
                self._reset_today_btn.pack(in_=self._btn_row1, side="left")
                if self._btn_row2.winfo_ismapped():
                    self._btn_row2.pack_forget()
        except tk.TclError:
            pass
        self._render_list(self.autohost.active_quest_id if self.autohost.is_active else "")

    def _on_destroy(self, event=None) -> None:
        if event is None or event.widget == self:
            self._destroyed = True

    def _s(self, v: int) -> int:
        return max(1, int(round(v * self._scale)))

    def _mk_btn(self, parent: tk.Misc, text: str, variant: str, cmd, *, padx: int = 10, pady: int = 4) -> ModernButton:
        return ModernButton(
            parent, text=text, command=cmd, variant=variant,
            font=(FONT_UI, 8, "bold"), padx=self._s(padx), pady=self._s(pady), radius=self._s(6),
        )

    def _build_ui(self) -> None:
        self.sf = ScrollableFrame(self, bg=COLORS["bg"])
        self.sf.pack(fill="both", expand=True)
        inner = self.sf.inner

        # ---- 1. 总控与今日进度卡片 ----
        ctrl_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        ctrl_card.pack(fill="x", pady=(0, self._s(10)))

        top_row = tk.Frame(ctrl_card, bg=COLORS["card"])
        top_row.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            top_row, text="自动自发",
            bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 10, "bold"),
        ).pack(side="left")
        self.status_badge = tk.Label(
            top_row, text="待机中", bg=COLORS["surface"], fg=COLORS["muted"],
            font=(FONT_UI, 8, "bold"), padx=self._s(8), pady=self._s(2),
        )
        self.status_badge.pack(side="right")

        btn_row = tk.Frame(ctrl_card, bg=COLORS["card"])
        btn_row.pack(fill="x", pady=(0, self._s(8)))
        self._btn_row1 = btn_row
        self._btn_row2 = tk.Frame(ctrl_card, bg=COLORS["card"])
        self.start_btn = ModernButton(
            btn_row, text="开始执行剩余自发", command=self._on_toggle_run, variant="primary",
            font=(FONT_UI, 9, "bold"), padx=self._s(14), pady=self._s(5), radius=self._s(7),
        )
        self.start_btn.pack(side="left", padx=(0, self._s(8)))
        self.abort_jam_btn = ModernButton(
            btn_row, text="放弃插播回河道", command=self._on_abort_paused_to_river, variant="secondary",
            font=(FONT_UI, 8, "bold"), padx=self._s(10), pady=self._s(5), radius=self._s(6),
        )
        self._add_from_cat_btn = self._mk_btn(btn_row, "从副本库添加", "blue", self._on_pick_from_catalog, padx=11, pady=5)
        self._add_from_cat_btn.pack(side="left", padx=(0, self._s(6)))
        self._add_by_url_btn = self._mk_btn(ctrl_card, "粘贴链接添加", "teal", self._on_add_by_url, padx=11, pady=5)
        self._add_by_url_btn.pack(in_=btn_row, side="left", padx=(0, self._s(6)))
        self._reset_today_btn = self._mk_btn(ctrl_card, "重置今日进度", "danger_soft", self._on_reset_today, padx=10, pady=5)
        self._reset_today_btn.pack(in_=btn_row, side="left")

        sw_row = tk.Frame(ctrl_card, bg=COLORS["surface"], padx=self._s(9), pady=self._s(6), highlightthickness=1, highlightbackground=COLORS["border"])
        sw_row.pack(fill="x")
        self.sr_toggle = ToggleButton(
            sw_row,
            value=bool(self.config.get("autohost_skill_refresh_enabled", False)),
            on_toggle=lambda v: self.config.set("autohost_skill_refresh_enabled", bool(v)),
            width=4,
        )
        self.sr_toggle.pack(side="right")
        tk.Label(
            sw_row, text="自发期间启用特定技能刷新",
            bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 8, "bold"), anchor="w",
        ).pack(side="left", fill="x", expand=True)

        inherit_row = tk.Frame(ctrl_card, bg=COLORS["surface"], padx=self._s(9), pady=self._s(6), highlightthickness=1, highlightbackground=COLORS["border"])
        inherit_row.pack(fill="x", pady=(self._s(6), 0))
        self.inherit_timer_toggle = ToggleButton(
            inherit_row,
            value=bool(self.config.get("autohost_inherit_sk_timer", False)),
            on_toggle=lambda v: self.config.set("autohost_inherit_sk_timer", bool(v)),
            width=4,
        )
        self.inherit_timer_toggle.pack(side="right")
        tk.Label(
            inherit_row, text="时长继承",
            bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 8, "bold"), anchor="w",
        ).pack(side="left", fill="x", expand=True)

        self.feedback_lbl = tk.Label(
            ctrl_card, text="",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w", wraplength=self._s(640), justify="left",
        )

        # ---- 2. 河道堵车联动卡片 ----
        jam_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        jam_card.pack(fill="x", pady=(0, self._s(10)))

        jtop = tk.Frame(jam_card, bg=COLORS["card"])
        jtop.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            jtop, text="河道堵车联动",
            bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"),
        ).pack(side="left")
        self.jam_toggle = ToggleButton(
            jtop,
            value=bool(self.config.get("autohost_jam_trigger_enabled", False)),
            on_toggle=lambda v: self.config.set("autohost_jam_trigger_enabled", bool(v)),
            width=4,
        )
        self.jam_toggle.pack(side="right")

        jrow = tk.Frame(jam_card, bg=COLORS["card"])
        jrow.pack(fill="x", pady=(0, self._s(4)))
        self._jam_win_var = tk.StringVar(value=str(self.config.get("ah_jam_window_min", 10)))
        self._jam_th_var = tk.StringVar(value=str(self.config.get("ah_jam_threshold", 3)))

        tk.Label(jrow, text="时间窗", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")
        e_win = tk.Entry(jrow, textvariable=self._jam_win_var, width=4, justify="left", font=(FONT_MONO, 9))
        style_entry(e_win)
        e_win.pack(side="left", padx=(self._s(4), self._s(2)), ipady=self._s(2))
        tk.Label(jrow, text="分内", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left", padx=(0, self._s(6)))

        e_th = tk.Entry(jrow, textvariable=self._jam_th_var, width=4, justify="left", font=(FONT_MONO, 9))
        style_entry(e_th)
        e_th.pack(side="left", padx=(self._s(2), self._s(2)), ipady=self._s(2))
        tk.Label(jrow, text="次堵车 → 插播自发", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9)).pack(side="left")

        for ent, k, var in ((e_win, "ah_jam_window_min", self._jam_win_var), (e_th, "ah_jam_threshold", self._jam_th_var)):
            def _commit_p(event=None, key=k, sv=var) -> None:
                saved = self.config.set(key, sv.get().strip())
                sv.set(str(saved))
                if event is not None and getattr(event, "keysym", "") == "Return":
                    self.focus_set()

            ent.bind("<FocusOut>", _commit_p)
            ent.bind("<Return>", _commit_p)

        self.jam_live_lbl = tk.Label(
            jam_card, text="当前堵车窗口：0/3 次（10 分钟内）",
            bg=COLORS["card"], fg=COLORS["accent_text"], font=(FONT_MONO, 8), anchor="w", justify="left",
        )
        self.jam_live_lbl.pack(fill="x", pady=(self._s(2), 0))

        # ---- 3. 每日自发清单卡片 ----
        list_card = make_card(inner, padx=self._s(12), pady=self._s(10))
        list_card.pack(fill="x", pady=(0, self._s(8)))
        tk.Label(
            list_card, text="每日自发清单",
            bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, self._s(6)))

        self.list_frame = tk.Frame(list_card, bg=COLORS["card"])
        self.list_frame.pack(fill="x")

    # ---------------- actions ----------------

    def _on_toggle_run(self) -> None:
        if self.autohost.is_active:
            self.autohost.stop("用户点击停止")
            self._set_feedback("已停止自动自发。", ok=True)
        elif self.autohost.is_paused:
            ok, msg = self.autohost.resume_paused()
            self._set_feedback(msg, ok=ok)
        else:
            ok, msg = self.autohost.start_queue()
            self._set_feedback(msg, ok=ok)
        self.refresh(force=False)

    def _on_abort_paused_to_river(self) -> None:
        ok, msg = self.autohost.abort_paused_to_river()
        self._set_feedback(msg, ok=ok)
        self.refresh(force=False)

    def _on_jump_to_quest(self, quest_id: str) -> None:
        ok, msg = self.autohost.jump_to_host_url(quest_id)
        self._set_feedback(msg, ok=ok)
        self.refresh(force=False)

    def _on_run_single(self, quest_id: str) -> None:
        if self.autohost.is_active:
            self._set_feedback("自动自发正在运行中，请先停止当前任务。", ok=False)
            self.refresh(force=False)
            return
        ok, msg = self.autohost.start_queue(only_quest_id=quest_id)
        self._set_feedback(msg, ok=ok)
        self.refresh(force=False)

    def _on_pick_from_catalog(self) -> None:
        existing_qids = {str(x.get("questId") or "") for x in self.autohost.get_items()}

        def _on_picked(entries: list[Any]) -> None:
            if not entries:
                return
            added = 0
            for entry in entries:
                if self.autohost.add_item(entry.quest_id, name=entry.display_title):
                    added += 1
            if added > 0:
                self._set_feedback(f"已添加 {added} 个副本到自动自发清单。", ok=True)
            else:
                self._set_feedback("所选副本已在自发清单中。", ok=True)
            self.refresh(force=False)

        open_raid_picker(
            self,
            self.raid_db,
            self.image_cache,
            title="从副本库添加至自动自发清单",
            multi_select=True,
            existing_qids=existing_qids,
            scale=self._scale,
            on_confirm=_on_picked,
        )

    def _on_add_by_url(self) -> None:
        def _done(_qid: str, msg: str) -> None:
            self._set_feedback(msg, ok=True)
            self.refresh(force=False)

        AutoHostAddUrlDialog(
            self,
            self.autohost,
            self.raid_db,
            scale=self._scale,
            on_added=_done,
        )

    def _on_reset_today(self) -> None:
        if messagebox.askyesno("重置今日进度", "确定清空今日所有副本的已完成/已跳过进度吗？", parent=self):
            self.autohost.reset_today_progress()
            self._set_feedback("已重置今日全部自发进度。", ok=True)
            self.refresh(force=False)

    def _on_lookup_wiki(self, quest_id: str) -> None:
        if quest_id in self._wiki_busy_qids:
            return
        self._wiki_busy_qids.add(quest_id)
        self._set_feedback(f"正在查询 gbf.wiki（#{quest_id}）…", ok=True)
        self.refresh(force=False)

        def worker() -> None:
            res = self.autohost.lookup_wiki_host_url(quest_id)

            def done() -> None:
                self._wiki_busy_qids.discard(quest_id)
                self._set_feedback(str(res.get("message") or ""), ok=bool(res.get("ok")))
                self.refresh(force=False)

            try:
                self.after(0, done)
            except tk.TclError:
                self._wiki_busy_qids.discard(quest_id)

        threading.Thread(target=worker, name=f"ah-wiki-{quest_id}", daemon=True).start()

    def _on_verify_url(self, quest_id: str) -> None:
        ok, msg = self.autohost.start_verify_host_url(quest_id)
        self._set_feedback(msg, ok=ok)
        self.refresh(force=False)

    def _on_edit_item(self, item: dict[str, Any]) -> None:
        AutoHostItemDialog(
            self,
            self.autohost,
            self.raid_db,
            item,
            scale=self._scale,
            on_saved=lambda: self.refresh(force=False),
        )

    def _on_edit_item_by_qid(self, quest_id: str) -> None:
        item = self.autohost.get_item(quest_id)
        if item is not None:
            self._on_edit_item(item)

    def _on_toggle_item(self, quest_id: str, val: bool) -> None:
        self.autohost.update_item(quest_id, {"enabled": bool(val)})
        # 仅原地更新标题颜色与顶栏汇总，绝不整表销毁闪烁
        ref = self._row_refs.get(quest_id)
        if ref:
            t_lbl = ref.get("title_lbl")
            if isinstance(t_lbl, tk.Label) and t_lbl.winfo_exists():
                t_lbl.configure(fg=COLORS["fg"] if val else COLORS["muted"])
        self.refresh(force=False)

    def _on_move_item(self, quest_id: str, delta: int) -> None:
        if self.autohost.move_item(quest_id, delta):
            self.refresh(force=False)

    def _on_remove_item(self, quest_id: str) -> None:
        self.autohost.remove_item(quest_id)
        self.refresh(force=False)

    def _set_feedback(self, text: str, *, ok: bool = True) -> None:
        self._feedback_text = text
        self._feedback_ok = ok

    # ---------------- rendering (header/list decoupled + in-place async thumbnails!) ----------------

    def _apply_thumb_async(self, target_lbl: tk.Label, png_path: Path) -> None:
        """单张缩略图下载完成后仅原地回填对应 Label，绝不触发整个自发列表重建。"""
        def _apply() -> None:
            if self._destroyed:
                return
            try:
                if not target_lbl.winfo_exists():
                    return
                key = str(png_path)
                ph = self._photo_refs.get(key)
                if ph is None:
                    ph = tk.PhotoImage(file=key)
                    self._photo_refs[key] = ph
                target_lbl.configure(image=ph, text="")
            except tk.TclError:
                pass

        try:
            self.after(0, _apply)
        except Exception:  # noqa: BLE001
            pass

    def _bind_thumb_label(self, quest_id: str, target_lbl: tk.Label) -> None:
        entry = self.raid_db.get(quest_id)
        if entry is None:
            return

        def _load_boss_fallback() -> None:
            if not entry.boss_img_id or self._destroyed:
                return
            bp = self.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(self._s(34), self._s(34)),
                on_ready=lambda p, lbl=target_lbl: self._apply_thumb_async(lbl, p),
            )
            if bp is not None:
                self._apply_thumb_async(target_lbl, bp)

        path: Path | None = None
        if entry.quest_thumb:
            path = self.image_cache.get_quest_png(
                entry.quest_thumb,
                size=(self._s(48), self._s(34)),
                on_ready=lambda p, lbl=target_lbl: self._apply_thumb_async(lbl, p),
                on_fail=_load_boss_fallback if entry.boss_img_id else None,
            )
        elif entry.boss_img_id:
            path = self.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(self._s(34), self._s(34)),
                on_ready=lambda p, lbl=target_lbl: self._apply_thumb_async(lbl, p),
            )
        if path is not None and path.exists():
            key = str(path)
            ph = self._photo_refs.get(key)
            if ph is None:
                try:
                    ph = tk.PhotoImage(file=key)
                    self._photo_refs[key] = ph
                except tk.TclError:
                    ph = None
            if ph is not None:
                target_lbl.configure(image=ph, text="")

    @staticmethod
    def _effective_thumb_key(entry: Any) -> tuple[str, str]:
        """返回该行实际渲染使用的缩略图标识：已有 quest_thumb 时彻底忽略 boss_img_id 阶段切换。"""
        if entry is None:
            return ("", "")
        if entry.quest_thumb:
            return ("q", str(entry.quest_thumb))
        if entry.boss_img_id:
            return ("b", str(entry.boss_img_id))
        return ("", "")

    def _build_row_view_state(self, it: dict[str, Any], active_qid: str) -> dict[str, Any]:
        qid = str(it.get("questId") or "")
        entry = self.raid_db.get(qid)
        entry_title = (entry.chapter_name or entry.primary_boss_name) if entry else ""
        title = entry_title or str(it.get("name") or "") or f"副本 #{qid}"
        host_hash, verified, src = self.autohost.get_effective_host_info(qid)
        prog = self.autohost.get_item_progress(qid)
        is_cur = bool(active_qid and active_qid == qid)
        enabled = bool(it.get("enabled", True))
        is_unlimited = bool(it.get("unlimited", False))
        target_cnt = max(1, int(it.get("targetCount", 1) or 1))
        done_cnt = int(prog.get("done", 0) or 0)
        prog_status = str(prog.get("status") or "")
        prog_reason = str(prog.get("reason") or "")

        if verified:
            link_txt, link_bg, link_fg = "已验证", COLORS["green_soft"], COLORS["green_fg"]
        elif host_hash:
            link_txt, link_bg, link_fg = "Wiki待核对", COLORS["yellow_soft"], COLORS["yellow"]
        else:
            link_txt, link_bg, link_fg = "未配链接", COLORS["red_soft"], COLORS["red_fg"]

        cnt_txt = f"{done_cnt}/∞次" if is_unlimited else f"{done_cnt}/{target_cnt}次"
        if self.autohost.is_item_completed_today(it):
            p_txt, p_bg, p_fg = f"已完成 · {cnt_txt}", COLORS["green_soft"], COLORS["green_fg"]
        elif prog_status == "skipped":
            p_txt, p_bg, p_fg = f"已跳过 · {prog_reason or cnt_txt}", COLORS["yellow_soft"], COLORS["yellow"]
        elif is_cur:
            p_txt, p_bg, p_fg = f"执行中 · {cnt_txt}", COLORS["cyan_soft"], COLORS["cyan_fg"]
        else:
            p_txt, p_bg, p_fg = f"待执行 · {cnt_txt}", COLORS["surface"], COLORS["fg_sub"]

        is_full = str(it.get("skMode") or "full") == "full"
        mode_txt = "F9" if is_full else "F10"
        mode_bg = COLORS["cyan_soft"] if is_full else COLORS["accent_soft"]
        mode_fg = COLORS["cyan_fg"] if is_full else COLORS["accent_text"]

        return {
            "qid": qid,
            "title": title,
            "thumb_key": self._effective_thumb_key(entry),
            "enabled": enabled,
            "is_cur": is_cur,
            "bg": COLORS["surface"] if is_cur else COLORS["card_alt"],
            "bd": COLORS["cyan"] if is_cur else COLORS["border"],
            "host_hash": host_hash,
            "verified": bool(verified),
            "src": src,
            "is_unlimited": is_unlimited,
            "p_txt": p_txt,
            "p_bg": p_bg,
            "p_fg": p_fg,
            "mode_txt": mode_txt,
            "mode_bg": mode_bg,
            "mode_fg": mode_fg,
            "wiki_busy": qid in self._wiki_busy_qids,
            "row_sig": (
                qid,
                title,
                self._effective_thumb_key(entry),
                enabled,
                is_cur,
                target_cnt,
                is_unlimited,
                str(it.get("skMode") or "full"),
                host_hash,
                bool(verified),
                src,
                done_cnt,
                prog_status,
                prog_reason,
                qid in self._wiki_busy_qids,
            ),
            "struct_sig": (qid, bool(verified), bool(host_hash), is_unlimited),
        }

    def _compute_keys(self, active_qid: str, items: list[dict[str, Any]] | None = None) -> tuple[tuple, tuple, list[dict[str, Any]]]:
        """分离结构键与展示键：仅结构变化才重建行，数值/高亮/状态变化纯原地更新，彻底杜绝列表闪烁。"""
        cur_items = self.autohost.get_items() if items is None else items
        states = [self._build_row_view_state(x, active_qid) for x in cur_items]
        struct_key = tuple(st["struct_sig"] for st in states)
        list_key = (active_qid, tuple(st["row_sig"] for st in states))
        return struct_key, list_key, states

    def _compute_list_key(self, active_qid: str) -> tuple:
        _, list_key, _ = self._compute_keys(active_qid)
        return list_key

    def refresh(self, *, force: bool = False) -> None:
        if self._destroyed:
            return
        summary = self.autohost.get_summary()
        jam_cnt, jam_th, jam_win = self.autojoin.get_jam_window_status()
        sr_on = bool(self.config.get("autohost_skill_refresh_enabled", False))
        inherit_on = bool(self.config.get("autohost_inherit_sk_timer", False))
        jam_on = bool(self.config.get("autohost_jam_trigger_enabled", False))
        v_fb = (self.autohost.verify_feedback, self.autohost.verify_feedback_ok)
        active_qid = summary["active_quest_id"] if summary["active"] else ""

        header_key = (
            summary["active"],
            summary["paused"],
            summary["run_mode"],
            summary["paused_run_mode"],
            summary["phase"],
            summary["wiped_jam_quest_id"],
            jam_cnt,
            jam_th,
            jam_win,
            self.autohost.stats["jam_triggers"],
            sr_on,
            inherit_on,
            jam_on,
            self._feedback_text,
            self._feedback_ok,
            v_fb,
        )
        items = self.autohost.get_items()
        struct_key, list_key, row_states = self._compute_keys(active_qid, items)

        if force or header_key != self._last_header_key:
            self._last_header_key = header_key
            # 顶栏状态与按钮（纯原地更新，不销毁重建）
            if summary["active"]:
                if summary.get("phase") == "revisit":
                    b_txt = "插播回访补援中"
                else:
                    b_txt = "堵车插播中" if summary["run_mode"] == "jam" else "自发运行中"
                self.status_badge.configure(text=b_txt, bg=COLORS["cyan_soft"], fg=COLORS["cyan_fg"])
                self.start_btn.configure(text="停止自发", variant="danger")
                if self.abort_jam_btn.winfo_ismapped():
                    self.abort_jam_btn.pack_forget()
            elif summary["paused"]:
                is_jam_paused = summary.get("paused_run_mode") == "jam"
                if is_jam_paused:
                    self.status_badge.configure(text="插播已暂停（待接管）", bg=COLORS["yellow_soft"], fg=COLORS["yellow"])
                    self.start_btn.configure(text="继续本场插播（打完回河道）", variant="primary")
                    if not self.abort_jam_btn.winfo_ismapped():
                        self.abort_jam_btn.pack(side="left", padx=(0, self._s(6)), before=self._add_from_cat_btn)
                else:
                    self.status_badge.configure(text="已暂停（需处理）", bg=COLORS["yellow_soft"], fg=COLORS["yellow"])
                    self.start_btn.configure(text="继续执行剩余自发", variant="primary")
                    if self.abort_jam_btn.winfo_ismapped():
                        self.abort_jam_btn.pack_forget()
            elif summary.get("wiped_jam_quest_id"):
                self.status_badge.configure(text="待补援/结算", bg=COLORS["yellow_soft"], fg=COLORS["yellow"])
                self.start_btn.configure(text="开始执行剩余自发", variant="primary")
                if self.abort_jam_btn.winfo_ismapped():
                    self.abort_jam_btn.pack_forget()
            else:
                self.status_badge.configure(text="待机中", bg=COLORS["surface"], fg=COLORS["muted"])
                self.start_btn.configure(text="开始执行剩余自发", variant="primary")
                if self.abort_jam_btn.winfo_ismapped():
                    self.abort_jam_btn.pack_forget()

            self.sr_toggle.set_value(sr_on)
            self.inherit_timer_toggle.set_value(inherit_on)
            self.jam_toggle.set_value(jam_on)
            self.jam_live_lbl.configure(
                text=f"当前堵车窗口：{jam_cnt}/{jam_th} 次（最近 {jam_win} 分钟）  |  累计插播：{self.autohost.stats['jam_triggers']} 次"
            )

            fb_txt = self.autohost.verify_feedback or self._feedback_text
            fb_ok = self.autohost.verify_feedback_ok if self.autohost.verify_feedback else self._feedback_ok
            if fb_txt:
                self.feedback_lbl.configure(text=fb_txt, fg=COLORS["green_fg"] if fb_ok else COLORS["red_fg"])
                if not self.feedback_lbl.winfo_ismapped():
                    self.feedback_lbl.pack(fill="x", pady=(self._s(6), 0))
            elif self.feedback_lbl.winfo_ismapped():
                self.feedback_lbl.pack_forget()

        need_rebuild = (
            force
            or struct_key != self._last_struct_key
            or len(self._row_refs) != len(row_states)
        )
        if need_rebuild:
            self._last_struct_key = struct_key
            self._last_list_key = list_key
            self._render_list(active_qid, row_states)
        elif list_key != self._last_list_key:
            self._last_list_key = list_key
            self._update_rows_inplace(row_states)

    def _update_rows_inplace(self, row_states: list[dict[str, Any]]) -> None:
        """原地更新现有行控件（完成次数、执行高亮、状态徽章、配置摘要、查Wiki态等），不销毁重建。"""
        for st in row_states:
            qid = st["qid"]
            ref = self._row_refs.get(qid)
            if not ref:
                continue
            if ref.get("row_sig") == st["row_sig"]:
                continue
            row = ref["row"]
            if not isinstance(row, tk.Frame) or not row.winfo_exists():
                continue

            bg = st["bg"]
            bd = st["bd"]
            if ref.get("bg") != bg or ref.get("bd") != bd:
                row.configure(bg=bg, highlightbackground=bd)
                for fr in ref["bg_frames"]:
                    if fr.winfo_exists():
                        fr.configure(bg=bg)
                for lbl in ref["bg_labels"]:
                    if lbl.winfo_exists():
                        lbl.configure(bg=bg)
                tb = ref["toggle_btn"]
                if tb.winfo_exists():
                    tb.configure(bg=bg)
                for btn in ref["bg_buttons"]:
                    if btn.winfo_exists():
                        btn.configure(parent_bg=bg)
                ref["bg"] = bg
                ref["bd"] = bd

            if ref.get("thumb_key") != st["thumb_key"]:
                ico_lbl = ref["ico_lbl"]
                if ico_lbl.winfo_exists():
                    self._bind_thumb_label(qid, ico_lbl)
                ref["thumb_key"] = st["thumb_key"]

            title_lbl = ref["title_lbl"]
            if title_lbl.winfo_exists():
                title_lbl.configure(
                    text=st["title"],
                    fg=COLORS["fg"] if st["enabled"] else COLORS["muted"],
                    cursor="hand2" if st["host_hash"] else "",
                )
            ref["enabled"] = st["enabled"]
            ref["host_hash"] = st["host_hash"]

            mode_badge = ref["mode_badge"]
            if mode_badge.winfo_exists():
                mode_badge.configure(text=st["mode_txt"], bg=st["mode_bg"], fg=st["mode_fg"])

            prog_badge = ref["prog_badge"]
            if prog_badge.winfo_exists():
                prog_badge.configure(text=st["p_txt"], bg=st["p_bg"], fg=st["p_fg"])

            tb = ref["toggle_btn"]
            if tb.winfo_exists():
                tb.set_value(st["enabled"])

            w_btn = ref.get("wiki_btn")
            if w_btn is not None and w_btn.winfo_exists():
                w_btn.configure(
                    text="查中…" if st["wiki_busy"] else "查Wiki",
                    state="disabled" if st["wiki_busy"] else "normal",
                )

            ref["row_sig"] = st["row_sig"]

    def _render_list(self, active_qid: str, row_states: list[dict[str, Any]] | None = None) -> None:
        for ch in self.list_frame.winfo_children():
            ch.destroy()
        self._row_refs.clear()

        if row_states is None:
            _, _, row_states = self._compute_keys(active_qid)

        if not row_states:
            tk.Label(
                self.list_frame,
                text="暂无自发副本",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(14),
            ).pack(fill="x")
            return

        total = len(row_states)
        compact = self._compact_mode
        for idx, st in enumerate(row_states):
            qid = st["qid"]
            bg = st["bg"]
            bd = st["bd"]
            row = tk.Frame(
                self.list_frame, bg=bg, padx=self._s(8), pady=self._s(6),
                highlightthickness=1, highlightbackground=bd,
            )
            row.pack(fill="x", pady=2)

            bg_frames: list[tk.Frame] = []
            bg_labels: list[tk.Label] = []
            bg_buttons: list[ModernButton] = []

            if compact:
                top_line = tk.Frame(row, bg=bg)
                top_line.pack(fill="x")
                bot_line = tk.Frame(row, bg=bg)
                bot_line.pack(fill="x", pady=(self._s(5), 0))
                bg_frames.extend([top_line, bot_line])
                thumb_host = top_line
                title_host = top_line
                badge_host = bot_line
                acts = tk.Frame(bot_line, bg=bg)
                acts.pack(side="right", padx=(self._s(4), 0))
                bg_frames.append(acts)
            else:
                thumb_host = row
                acts = tk.Frame(row, bg=bg)
                acts.pack(side="right", padx=(self._s(6), 0))
                bg_frames.append(acts)

            # 缩略图（单格原地异步回填，绝不触发整列表重绘）
            ico = tk.Frame(
                thumb_host, bg=COLORS["surface"], width=self._s(48), height=self._s(34),
                highlightthickness=1, highlightbackground=COLORS["border_strong"],
            )
            ico.pack(side="left", padx=(0, self._s(8)))
            ico.pack_propagate(False)
            ico_lbl = tk.Label(ico, text=f"#{qid[-3:]}", bg=COLORS["surface"], fg=COLORS["muted"], font=(FONT_MONO, 7))
            ico_lbl.place(relx=0.5, rely=0.5, anchor="center")
            self._bind_thumb_label(qid, ico_lbl)

            if compact:
                toggle_btn = ToggleButton(
                    top_line, value=st["enabled"],
                    on_toggle=lambda v, q=qid: self._on_toggle_item(q, v),
                    width=4, font=(FONT_UI, 7, "bold"),
                )
                toggle_btn.pack(side="right", padx=(self._s(6), 0))
                body = tk.Frame(top_line, bg=bg)
                body.pack(side="left", fill="x", expand=True)
                bg_frames.append(body)
                r1 = body
                r2 = tk.Frame(badge_host, bg=bg)
                r2.pack(side="left", fill="x", expand=True)
                bg_frames.append(r2)
            else:
                body = tk.Frame(row, bg=bg)
                body.pack(side="left", fill="x", expand=True)
                r1 = tk.Frame(body, bg=bg)
                r1.pack(fill="x")
                r2 = tk.Frame(body, bg=bg)
                r2.pack(fill="x", pady=(self._s(2), 0))
                bg_frames.extend([body, r1, r2])
                toggle_btn = ToggleButton(
                    acts, value=st["enabled"],
                    on_toggle=lambda v, q=qid: self._on_toggle_item(q, v),
                    width=4, font=(FONT_UI, 7, "bold"),
                )
                toggle_btn.pack(side="left", padx=(0, self._s(5)))

            # 副本名本身即为直跳链接（无需额外「单发」按钮）
            title_font_normal = (FONT_UI, 9, "bold")
            title_font_hover = (FONT_UI, 9, "bold", "underline")
            title_lbl = tk.Label(
                r1, text=st["title"], bg=bg,
                fg=COLORS["fg"] if st["enabled"] else COLORS["muted"],
                font=title_font_normal, anchor="w",
                cursor="hand2" if st["host_hash"] else "",
            )
            title_lbl.pack(side="left", fill="x", expand=True)
            bg_labels.append(title_lbl)

            def _on_title_enter(_e, q=qid, lbl=title_lbl) -> None:
                ref_cur = self._row_refs.get(q)
                if ref_cur and ref_cur.get("host_hash"):
                    lbl.configure(fg=COLORS["accent_text"], font=title_font_hover)

            def _on_title_leave(_e, q=qid, lbl=title_lbl) -> None:
                ref_cur = self._row_refs.get(q)
                en = bool(ref_cur.get("enabled", True)) if ref_cur else True
                lbl.configure(fg=COLORS["fg"] if en else COLORS["muted"], font=title_font_normal)

            title_lbl.bind("<Button-1>", lambda _e, q=qid: self._on_jump_to_quest(q))
            title_lbl.bind("<Enter>", _on_title_enter)
            title_lbl.bind("<Leave>", _on_title_leave)

            # 状态信息行：仅保留高价值的 F9 / F10 + 无限 + 今日进度
            mode_badge = tk.Label(
                r2, text=st["mode_txt"], bg=st["mode_bg"], fg=st["mode_fg"],
                font=(FONT_MONO, 7, "bold"), padx=self._s(5),
            )
            mode_badge.pack(side="left", padx=(0, self._s(4)))

            if st["is_unlimited"]:
                tk.Label(
                    r2, text="∞", bg=COLORS["cyan_soft"], fg=COLORS["cyan_fg"],
                    font=(FONT_MONO, 7, "bold"), padx=self._s(5),
                ).pack(side="left", padx=(0, self._s(4)))

            prog_badge = tk.Label(
                r2, text=st["p_txt"], bg=st["p_bg"], fg=st["p_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(5),
            )
            prog_badge.pack(side="left")

            # 右侧操作区：查Wiki / 试跳验证 / 已验证 共用同一低视觉权重槽位
            w_btn: ModernButton | None = None
            verified_lbl: tk.Label | None = None
            if st["verified"]:
                verified_lbl = tk.Label(
                    acts, text="已验证", bg=bg, fg=COLORS["muted_dim"],
                    font=(FONT_UI, 7), padx=self._s(4),
                )
                verified_lbl.pack(side="left", padx=(0, self._s(3)))
                bg_labels.append(verified_lbl)
            elif st["host_hash"]:
                b_ver = self._mk_btn(acts, "试跳验证", "primary", lambda q=qid: self._on_verify_url(q), padx=6, pady=2)
                b_ver.pack(side="left", padx=(0, self._s(3)))
                bg_buttons.append(b_ver)
            else:
                wiki_lbl = "查中…" if st["wiki_busy"] else "查Wiki"
                w_btn = self._mk_btn(acts, wiki_lbl, "ghost", lambda q=qid: self._on_lookup_wiki(q), padx=6, pady=2)
                if st["wiki_busy"]:
                    w_btn.configure(state="disabled")
                w_btn.pack(side="left", padx=(0, self._s(3)))
                bg_buttons.append(w_btn)

            b_cfg = self._mk_btn(acts, "配置", "ghost", lambda q=qid: self._on_edit_item_by_qid(q), padx=6, pady=2)
            b_cfg.pack(side="left", padx=(0, self._s(3)))
            bg_buttons.append(b_cfg)

            if idx > 0:
                b_up = self._mk_btn(acts, "↑", "ghost", lambda q=qid: self._on_move_item(q, -1), padx=4, pady=2)
                b_up.pack(side="left", padx=(0, self._s(2)))
                bg_buttons.append(b_up)
            if idx < total - 1:
                b_dn = self._mk_btn(acts, "↓", "ghost", lambda q=qid: self._on_move_item(q, 1), padx=4, pady=2)
                b_dn.pack(side="left", padx=(0, self._s(2)))
                bg_buttons.append(b_dn)
            b_rm = self._mk_btn(acts, "×", "danger_soft", lambda q=qid: self._on_remove_item(q), padx=5, pady=2)
            b_rm.pack(side="left")
            bg_buttons.append(b_rm)

            self._row_refs[qid] = {
                "row": row,
                "bg": bg,
                "bd": bd,
                "enabled": st["enabled"],
                "host_hash": st["host_hash"],
                "bg_frames": tuple(bg_frames),
                "bg_labels": tuple(bg_labels),
                "bg_buttons": tuple(bg_buttons),
                "ico_lbl": ico_lbl,
                "thumb_key": st["thumb_key"],
                "title_lbl": title_lbl,
                "mode_badge": mode_badge,
                "prog_badge": prog_badge,
                "toggle_btn": toggle_btn,
                "wiki_btn": w_btn,
                "verified_lbl": verified_lbl,
                "row_sig": st["row_sig"],
            }
