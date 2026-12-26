"""可复用的副本选择弹窗（RaidPickerDialog）— 供「进场 Boss 刷新」多选与「河道加入」单选共用。"""

from __future__ import annotations

import tkinter as tk
from typing import Callable

from core.image_cache import ImageCache
from core.raid_db import CATEGORY_LABELS, RaidCatalog, RaidEntry
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    ModernButton,
    ScrollableFrame,
    VectorIcon,
    apply_dark_titlebar,
    make_card,
    place_window_near_parent,
    style_entry,
)

__all__ = ["RaidPickerDialog", "open_raid_picker"]


class RaidPickerDialog(tk.Toplevel):
    """曜石黑副本选择器（支持即时 NFKC 搜索、难度分组折叠、标签过滤、头像展示）。"""

    MAX_VISIBLE = 50
    LOAD_MORE_STEP = 50

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        image_cache: ImageCache,
        *,
        title: str = "从副本库选择",
        multi_select: bool = True,
        existing_qids: set[str] | None = None,
        scale: float = 1.0,
        on_confirm: Callable[[list[RaidEntry]], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.raid_db = raid_db
        self.image_cache = image_cache
        self.multi_select = multi_select
        self.existing_qids: set[str] = set(existing_qids or ())
        self._scale = max(1.0, scale)
        self._on_confirm = on_confirm

        self._destroyed = False
        self._photo_refs: dict[str, tk.PhotoImage] = {}
        self._rerender_scheduled = False
        self._rerender_after_id: str | None = None
        self._selected_qids: set[str] = set()
        self._single_selected_qid: str = ""
        self._collapsed_groups: set[str] = set()
        self._row_widgets: dict[str, dict[str, object]] = {}
        self._visible_limit: int = self.MAX_VISIBLE
        self._category = "all"
        self._tag_filter = ""
        self._search_var = tk.StringVar(value="")

        self.withdraw()
        self.title(title)
        self.configure(bg=COLORS["bg"])
        w, h = self._s(700), self._s(580)
        self.minsize(self._s(500), self._s(420))
        self.transient(parent.winfo_toplevel())
        apply_dark_titlebar(self)

        self._cat_btns: dict[str, ModernButton] = {}
        self._tag_btns: dict[str, ModernButton] = {}
        self.result_entries: list[RaidEntry] = []

        self._build_ui()
        place_window_near_parent(self, parent, width=w, height=h)
        self.deiconify()
        self.bind("<Destroy>", self._on_destroy)
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self._search_var.trace_add("write", lambda *_: self._on_search_changed())
        self.grab_set()
        self._search_entry.focus_set()
        self._render_list()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _on_destroy(self, event=None) -> None:
        if event is None or event.widget == self:
            self._destroyed = True
            if self._rerender_after_id is not None:
                try:
                    self.after_cancel(self._rerender_after_id)
                except tk.TclError:
                    pass
                self._rerender_after_id = None
            self._photo_refs.clear()

    def _mk_btn(self, parent: tk.Misc, text: str, variant: str, cmd, *, padx: int = 10, pady: int = 4, font_size: int = 8) -> ModernButton:
        return ModernButton(
            parent,
            text=text,
            command=cmd,
            variant=variant,
            font=(FONT_UI, font_size, "bold"),
            padx=self._s(padx),
            pady=self._s(pady),
            radius=self._s(6),
        )

    def _build_ui(self) -> None:
        outer = tk.Frame(self, bg=COLORS["bg"], padx=self._s(12), pady=self._s(10))
        outer.pack(fill="both", expand=True)

        # ---- 顶部搜索 + 分组 + 标签筛选卡 ----
        top_card = make_card(outer, padx=self._s(10), pady=self._s(8))
        top_card.pack(fill="x", pady=(0, self._s(8)))

        srow = tk.Frame(top_card, bg=COLORS["card"])
        srow.pack(fill="x", pady=(0, self._s(6)))
        VectorIcon(srow, "search", size=self._s(14), fg=COLORS["muted"], bg=COLORS["card"]).pack(
            side="left", padx=(0, self._s(6))
        )
        self._search_entry = tk.Entry(srow, textvariable=self._search_var, font=(FONT_UI, 9))
        style_entry(self._search_entry)
        self._search_entry.pack(side="left", fill="x", expand=True, ipady=self._s(4), padx=(0, self._s(6)))
        self._mk_btn(srow, "清空", "ghost", lambda: self._search_var.set(""), padx=8, pady=3).pack(side="left")

        # 难度分区条
        crow = tk.Frame(top_card, bg=COLORS["card"])
        crow.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(crow, text="分类：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        for key, label in CATEGORY_LABELS:
            btn = self._mk_btn(
                crow,
                label,
                "primary" if key == self._category else "secondary",
                lambda k=key: self._set_category(k),
                padx=8,
                pady=3,
                font_size=8,
            )
            btn.pack(side="left", padx=(0, self._s(4)))
            self._cat_btns[key] = btn

        # 标签筛选条
        trow = tk.Frame(top_card, bg=COLORS["card"])
        trow.pack(fill="x")
        tk.Label(trow, text="标签：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        self._tag_row_inner = tk.Frame(trow, bg=COLORS["card"])
        self._tag_row_inner.pack(side="left", fill="x", expand=True)
        self._render_tag_bar()

        # ---- 中部可滚动副本列表 ----
        self.sf = ScrollableFrame(outer, bg=COLORS["bg"])
        self.sf.pack(fill="both", expand=True, pady=(0, self._s(8)))

        # ---- 底部确认条 ----
        bot = tk.Frame(outer, bg=COLORS["surface"], padx=self._s(10), pady=self._s(8),
                       highlightthickness=1, highlightbackground=COLORS["border"])
        bot.pack(fill="x")
        self._status_lbl = tk.Label(
            bot,
            text="请勾选需要添加的副本" if self.multi_select else "单击选中副本，双击可直接确认",
            bg=COLORS["surface"], fg=COLORS["fg_sub"], font=(FONT_UI, 8), anchor="w",
        )
        self._status_lbl.pack(side="left", fill="x", expand=True)
        self._mk_btn(bot, "取消", "secondary", self._cancel, padx=12, pady=4, font_size=9).pack(
            side="right", padx=(self._s(6), 0)
        )
        confirm_txt = "确认添加 (0)" if self.multi_select else "确认选择"
        self._confirm_btn = self._mk_btn(bot, confirm_txt, "primary", self._confirm, padx=14, pady=4, font_size=9)
        self._confirm_btn.pack(side="right")

    def _render_tag_bar(self) -> None:
        for w in self._tag_row_inner.winfo_children():
            w.destroy()
        self._tag_btns.clear()
        all_tags = [("", "全部")] + [(t, t) for t in self.raid_db.get_all_tags()]
        for key, label in all_tags[:10]:
            btn = self._mk_btn(
                self._tag_row_inner,
                label,
                "teal" if key == self._tag_filter else "ghost",
                lambda k=key: self._set_tag_filter(k),
                padx=7,
                pady=2,
                font_size=8,
            )
            btn.pack(side="left", padx=(0, self._s(3)))
            self._tag_btns[key] = btn

    def _set_category(self, key: str) -> None:
        self._category = key
        self._visible_limit = self.MAX_VISIBLE
        for k, btn in self._cat_btns.items():
            btn.configure(variant="primary" if k == key else "secondary")
        self._render_list()

    def _set_tag_filter(self, tag: str) -> None:
        self._tag_filter = tag
        self._visible_limit = self.MAX_VISIBLE
        for k, btn in self._tag_btns.items():
            btn.configure(variant="teal" if k == tag else "ghost")
        self._render_list()

    def _on_search_changed(self) -> None:
        self._visible_limit = self.MAX_VISIBLE
        self._schedule_render()

    def _load_more(self) -> None:
        self._visible_limit += self.LOAD_MORE_STEP
        self._render_list()

    def _schedule_render(self) -> None:
        if self._rerender_scheduled or self._destroyed:
            return
        self._rerender_scheduled = True

        def _do() -> None:
            self._rerender_scheduled = False
            self._rerender_after_id = None
            if not self._destroyed:
                self._render_list()

        try:
            self._rerender_after_id = self.after(140, _do)
        except tk.TclError:
            self._rerender_scheduled = False

    def _load_entry_photo(self, entry: RaidEntry, px: int) -> tk.PhotoImage | None:
        png_path = None
        if entry.quest_thumb:
            def _fallback_boss(e: RaidEntry = entry, sz: int = px) -> None:
                if e.boss_img_id and not self._destroyed:
                    self.image_cache.get_boss_png(
                        e.boss_img_id,
                        size=(sz, sz),
                        on_ready=lambda _p: self._schedule_render(),
                    )
            png_path = self.image_cache.get_quest_png(
                entry.quest_thumb,
                size=(int(round(px * 1.43)), px),
                on_ready=lambda _p: self._schedule_render(),
                on_fail=_fallback_boss,
            )
            if png_path is None and entry.boss_img_id:
                cand_boss = self.image_cache._cache_path("boss", entry.boss_img_id, px, px)  # noqa: SLF001
                if cand_boss.exists() and cand_boss.stat().st_size > 0:
                    # 仅当 quest_thumb 已确认拉取失败进入冷却时回退已缓存 Boss 图
                    q_token = f"quest:{entry.quest_thumb}:{int(round(px * 1.43))}x{px}"
                    if q_token in self.image_cache._failed_at:  # noqa: SLF001
                        png_path = cand_boss
        elif entry.boss_img_id:
            png_path = self.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(px, px),
                on_ready=lambda _p: self._schedule_render(),
            )
        if png_path is None:
            return None
        key = f"entry:{entry.quest_id}:{png_path.name}"
        if key in self._photo_refs:
            return self._photo_refs[key]
        try:
            photo = tk.PhotoImage(file=str(png_path))
            self._photo_refs[key] = photo
            return photo
        except tk.TclError:
            return None

    def _load_group_photo(self, thumb_id: str) -> tk.PhotoImage | None:
        if not thumb_id:
            return None
        png_path = self.image_cache.get_group_png(
            thumb_id,
            size=(self._s(96), self._s(32)),
            on_ready=lambda _p: self._schedule_render(),
        )
        if png_path is None:
            return None
        key = f"grp:{thumb_id}:{png_path.name}"
        if key in self._photo_refs:
            return self._photo_refs[key]
        try:
            photo = tk.PhotoImage(file=str(png_path))
            self._photo_refs[key] = photo
            return photo
        except tk.TclError:
            return None

    def _render_list(self) -> None:
        if self._destroyed:
            return
        inner = self.sf.inner
        self._row_widgets.clear()
        for w in inner.winfo_children():
            w.destroy()

        query = self._search_var.get().strip()
        entries = self.raid_db.search(query, category=self._category, tag=self._tag_filter)

        if not entries:
            tk.Label(
                inner,
                text="未找到匹配的副本。\n可尝试换关键词搜索，或在游戏内打开相应多人分区/活动页自动收录。",
                bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(24),
            ).pack(fill="x")
            self._update_footer()
            return

        shown = entries[: self._visible_limit]
        use_groups = (
            self._category in ("normal", "high", "unlimited")
            and not query
            and not self._tag_filter
        )
        if use_groups:
            self._render_grouped(inner, shown)
        else:
            for e in shown:
                self._render_entry_row(inner, e)

        remaining = len(entries) - len(shown)
        if remaining > 0:
            more_row = tk.Frame(inner, bg=COLORS["bg"], pady=self._s(6))
            more_row.pack(fill="x")
            self._mk_btn(
                more_row,
                f"加载更多（还有 {remaining} 条，或直接输入关键词搜索）",
                "secondary",
                self._load_more,
                padx=12,
                pady=4,
            ).pack()
        self._update_footer()

    def _render_grouped(self, parent: tk.Misc, entries: list[RaidEntry]) -> None:
        grp_meta = {g.group_id: g for g in self.raid_db.all_groups(self._category)}
        buckets: dict[str, list[RaidEntry]] = {}
        for e in entries:
            gid = e.group_id or "__other__"
            buckets.setdefault(gid, []).append(e)

        ordered_gids = [g.group_id for g in self.raid_db.all_groups(self._category) if g.group_id in buckets]
        for gid in buckets:
            if gid not in ordered_gids:
                ordered_gids.append(gid)

        for gid in ordered_gids:
            items = buckets[gid]
            g = grp_meta.get(gid)
            gname = (g.user_note if g else "") or (g.group_name if g else "") or ("其他分区" if gid == "__other__" else f"分区 #{gid}")
            gthumb = (g.group_thumb if g else "") or (items[0].group_thumb if items else "")
            collapsed = gid in self._collapsed_groups

            hdr = tk.Frame(
                parent, bg=COLORS["card_alt"], padx=self._s(8), pady=self._s(5),
                highlightthickness=1, highlightbackground=COLORS["border"], cursor="hand2",
            )
            hdr.pack(fill="x", pady=(self._s(4), self._s(2)))
            arrow = tk.Label(
                hdr, text="▸" if collapsed else "▾", bg=COLORS["card_alt"], fg=COLORS["accent_text"],
                font=(FONT_UI, 9, "bold"), cursor="hand2",
            )
            arrow.pack(side="left", padx=(0, self._s(6)))

            gphoto = self._load_group_photo(gthumb)
            if gphoto is not None:
                glbl = tk.Label(hdr, image=gphoto, bg=COLORS["card_alt"], cursor="hand2")
                glbl.pack(side="left", padx=(0, self._s(8)))
            else:
                glbl = None

            tlbl = tk.Label(
                hdr, text=f"{gname}  ({len(items)})", bg=COLORS["card_alt"], fg=COLORS["fg"],
                font=(FONT_UI, 9, "bold"), anchor="w", cursor="hand2",
            )
            tlbl.pack(side="left", fill="x", expand=True)

            def _toggle_grp(_e=None, k=gid) -> None:
                if k in self._collapsed_groups:
                    self._collapsed_groups.remove(k)
                else:
                    self._collapsed_groups.add(k)
                self._render_list()

            for w in (hdr, arrow, tlbl, *([glbl] if glbl is not None else [])):
                w.bind("<Button-1>", _toggle_grp)

            if not collapsed:
                box = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(6))
                box.pack(fill="x")
                for e in items:
                    self._render_entry_row(box, e)

    def _render_entry_row(self, parent: tk.Misc, e: RaidEntry) -> None:
        qid = e.quest_id
        is_sel = (qid in self._selected_qids) if self.multi_select else (qid == self._single_selected_qid)
        already = qid in self.existing_qids
        bg = COLORS["accent_soft"] if is_sel else COLORS["surface"]
        bd = COLORS["accent"] if is_sel else COLORS["border"]

        row = tk.Frame(
            parent, bg=bg, padx=self._s(8), pady=self._s(6),
            highlightthickness=1, highlightbackground=bd, cursor="hand2",
        )
        row.pack(fill="x", pady=2)

        click_widgets: list[tk.Misc] = [row]

        bg_widgets: list[tk.Misc] = [row]
        chk_widget: tk.Label | None = None

        if self.multi_select:
            chk = tk.Label(
                row,
                text="☑" if is_sel else "☐",
                bg=bg,
                fg=COLORS["accent_text"] if is_sel else COLORS["muted"],
                font=(FONT_UI, 11, "bold"),
                cursor="hand2",
                width=2,
            )
            chk.pack(side="left", padx=(0, self._s(6)))
            click_widgets.append(chk)
            bg_widgets.append(chk)
            chk_widget = chk

        px = self._s(34)
        ico = tk.Label(row, bg=COLORS["card_alt"], fg=COLORS["muted"], font=(FONT_MONO, 7), cursor="hand2")
        photo = self._load_entry_photo(e, px)
        if photo is not None:
            ico.configure(image=photo, width=int(round(px * 1.43)) if e.quest_thumb else px, height=px)
        else:
            ico.configure(text="RAID", width=5, height=2)
        ico.pack(side="left", padx=(0, self._s(8)))
        click_widgets.append(ico)

        info = tk.Frame(row, bg=bg, cursor="hand2")
        info.pack(side="left", fill="x", expand=True)
        click_widgets.append(info)
        bg_widgets.append(info)

        title_row = tk.Frame(info, bg=bg, cursor="hand2")
        title_row.pack(fill="x")
        click_widgets.append(title_row)
        bg_widgets.append(title_row)

        title_txt = e.display_title
        t_lbl = tk.Label(
            title_row, text=title_txt, bg=bg, fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"), anchor="w", cursor="hand2",
        )
        t_lbl.pack(side="left")
        click_widgets.append(t_lbl)
        bg_widgets.append(t_lbl)

        if already:
            ex_lbl = tk.Label(
                title_row, text="已在名单", bg=COLORS["green_soft"], fg=COLORS["green_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=1,
            )
            ex_lbl.pack(side="left", padx=(self._s(6), 0))
            click_widgets.append(ex_lbl)

        sub_parts: list[str] = []
        if e.primary_boss_name:
            sub_parts.append(f"Boss: {e.primary_boss_name}")
        else:
            sub_parts.append("Boss名待实战/Wiki补全")
        sub_parts.append(f"#{qid}")
        if e.max_players > 0:
            sub_parts.append(f"{e.max_players}人")
        if e.ap > 0:
            sub_parts.append(f"AP {e.ap}")
        sub_lbl = tk.Label(
            info, text="  |  ".join(sub_parts), bg=bg, fg=COLORS["muted"],
            font=(FONT_MONO, 7), anchor="w", cursor="hand2",
        )
        sub_lbl.pack(fill="x")
        click_widgets.append(sub_lbl)
        bg_widgets.append(sub_lbl)

        if e.tags:
            tags_line = tk.Frame(info, bg=bg, cursor="hand2")
            tags_line.pack(fill="x", pady=(self._s(2), 0))
            click_widgets.append(tags_line)
            bg_widgets.append(tags_line)
            for tg in e.tags[:6]:
                tl = tk.Label(
                    tags_line, text=tg, bg=COLORS["card_alt"], fg=COLORS["accent_text"],
                    font=(FONT_UI, 7), padx=self._s(4), pady=1,
                )
                tl.pack(side="left", padx=(0, self._s(3)))
                click_widgets.append(tl)

        self._row_widgets[qid] = {"row": row, "chk": chk_widget, "bg_widgets": bg_widgets}

        def _on_click(_ev=None, k=qid) -> None:
            if self.multi_select:
                if k in self._selected_qids:
                    self._selected_qids.remove(k)
                else:
                    self._selected_qids.add(k)
                self._apply_row_visual(k)
            else:
                prev = self._single_selected_qid
                self._single_selected_qid = k
                if prev and prev != k:
                    self._apply_row_visual(prev)
                self._apply_row_visual(k)
            self._update_footer()

        def _on_dbl_click(_ev=None, k=qid) -> None:
            if not self.multi_select:
                self._single_selected_qid = k
                self._confirm()

        for w in click_widgets:
            w.bind("<Button-1>", _on_click)
            w.bind("<Double-Button-1>", _on_dbl_click)

    def _apply_row_visual(self, qid: str) -> None:
        meta = self._row_widgets.get(qid)
        if not meta:
            return
        is_sel = (qid in self._selected_qids) if self.multi_select else (qid == self._single_selected_qid)
        bg = COLORS["accent_soft"] if is_sel else COLORS["surface"]
        bd = COLORS["accent"] if is_sel else COLORS["border"]
        try:
            row = meta["row"]
            row.configure(highlightbackground=bd)
            for w in meta["bg_widgets"]:
                w.configure(bg=bg)
            chk = meta["chk"]
            if chk is not None:
                chk.configure(text="☑" if is_sel else "☐", fg=COLORS["accent_text"] if is_sel else COLORS["muted"])
        except tk.TclError:
            pass

    def _update_footer(self) -> None:
        if self.multi_select:
            cnt = len(self._selected_qids)
            self._confirm_btn.configure(text=f"确认添加 ({cnt})")
            self._status_lbl.configure(text=f"已选 {cnt} 个副本（支持搜索中文别名、日文原名、全半角英文）")
        else:
            ent = self.raid_db.get(self._single_selected_qid) if self._single_selected_qid else None
            if ent is not None:
                self._status_lbl.configure(text=f"已选中：{ent.display_title} ({ent.chapter_name or ent.quest_id})")
            else:
                self._status_lbl.configure(text="单击选中副本，双击可直接确认")

    def _confirm(self) -> None:
        if self.multi_select:
            picked = [
                e for qid in sorted(self._selected_qids)
                if (e := self.raid_db.get(qid)) is not None
            ]
        else:
            ent = self.raid_db.get(self._single_selected_qid) if self._single_selected_qid else None
            picked = [ent] if ent is not None else []
        if not picked:
            return
        self.result_entries = picked
        cb = self._on_confirm
        self._destroyed = True
        self.destroy()
        if cb is not None:
            cb(picked)

    def _cancel(self) -> None:
        self.result_entries = []
        self._destroyed = True
        self.destroy()


def open_raid_picker(
    parent: tk.Misc,
    raid_db: RaidCatalog,
    image_cache: ImageCache,
    *,
    title: str = "从副本库选择",
    multi_select: bool = True,
    existing_qids: set[str] | None = None,
    scale: float = 1.0,
    on_confirm: Callable[[list[RaidEntry]], None] | None = None,
) -> RaidPickerDialog:
    return RaidPickerDialog(
        parent,
        raid_db,
        image_cache,
        title=title,
        multi_select=multi_select,
        existing_qids=existing_qids,
        scale=scale,
        on_confirm=on_confirm,
    )
