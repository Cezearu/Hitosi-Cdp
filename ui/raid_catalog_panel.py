"""副本数据库管理面板（RaidCatalogPanel）与单条编辑弹窗（RaidEditDialog）。

定位：
  - 纯粹的副本知识库管理中心（浏览、NFKC 即时搜索、难度/标签筛选、批量打标、编辑备注/别名、Wiki 补全）；
  - 不放置向「进场 Boss 刷新」或「河道加入」的直投按钮（仅展示只读状态徽章），保持单向清晰的模块边界；
  - 纯被动游戏捕获模式：绝不自动点击游戏页面，仅提示被动监听状态。
"""

from __future__ import annotations

import re
import tkinter as tk
from tkinter import ttk
from typing import Callable

from core.config import ConfigStore
from core.image_cache import ImageCache
from core.raid_db import CATEGORY_LABELS, PRESET_TAGS, RaidCatalog, RaidEntry, normalize_text
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    ModernButton,
    ScrollableFrame,
    VectorIcon,
    apply_dark_titlebar,
    make_card,
    style_entry,
)

__all__ = ["RaidCatalogPanel", "RaidEditDialog"]


def _split_list_text(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,，;；\r\n]+", str(raw or "")):
        s = part.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


class RaidEditDialog(tk.Toplevel):
    """单条副本元数据编辑弹窗（保存后自动写入 user_locked 保护不被后续同步覆盖）。"""

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        entry: RaidEntry,
        *,
        scale: float = 1.0,
        on_saved: Callable[[RaidEntry], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.raid_db = raid_db
        self.entry = entry
        self._scale = max(1.0, scale)
        self._on_saved = on_saved

        self.title(f"编辑副本 #{entry.quest_id}")
        self.configure(bg=COLORS["bg"])
        self.geometry(f"{self._s(560)}x{self._s(500)}")
        self.minsize(self._s(480), self._s(420))
        self.transient(parent.winfo_toplevel())
        apply_dark_titlebar(self)

        self._note_var = tk.StringVar(value=entry.note)
        self._aliases_var = tk.StringVar(value="，".join(entry.aliases))
        self._boss_var = tk.StringVar(value="，".join(entry.boss_names))
        self._chapter_var = tk.StringVar(value=entry.chapter_name)
        self._tags_var = tk.StringVar(value="，".join(entry.tags))
        self._cat_map = {label: key for key, label in CATEGORY_LABELS if key != "all"}
        self._cat_rev = {key: label for key, label in CATEGORY_LABELS if key != "all"}
        self._cat_var = tk.StringVar(value=self._cat_rev.get(entry.category, "活动与周回"))

        self._preset_btns: dict[str, ModernButton] = {}
        self._build_ui()
        self.grab_set()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _mk_btn(self, parent: tk.Misc, text: str, variant: str, cmd, *, padx: int = 10, pady: int = 4) -> ModernButton:
        return ModernButton(
            parent,
            text=text,
            command=cmd,
            variant=variant,
            font=(FONT_UI, 8, "bold"),
            padx=self._s(padx),
            pady=self._s(pady),
            radius=self._s(6),
        )

    def _build_ui(self) -> None:
        outer = tk.Frame(self, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        outer.pack(fill="both", expand=True)

        card = make_card(outer, padx=self._s(12), pady=self._s(10))
        card.pack(fill="both", expand=True, pady=(0, self._s(10)))

        tk.Label(
            card,
            text=f"quest_id：{self.entry.quest_id}   （保存的字段将带锁定标记，后续同步不会覆盖）",
            bg=COLORS["card"], fg=COLORS["accent_text"], font=(FONT_MONO, 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, self._s(8)))

        fields = [
            ("自定义备注：", self._note_var, "例如：26年11月末战货 HL（将在肝度统计悬停气泡显示）"),
            ("中文别名：", self._aliases_var, "逗号分隔，如：大巴，巴哈HL，PBHL"),
            ("战内 Boss 名：", self._boss_var, "逗号分隔，首位为主 Boss 名（如：Lv150 プロトバハムート）"),
            ("游戏副本名：", self._chapter_var, "对应河道 data-chapter-name（保留原样日文）"),
            ("标签列表：", self._tags_var, "逗号分隔，或点击下方预设标签快速切选"),
        ]
        for label, var, hint in fields:
            row = tk.Frame(card, bg=COLORS["card"])
            row.pack(fill="x", pady=(0, self._s(2)))
            tk.Label(row, text=label, width=12, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 9)).pack(side="left")
            ent = tk.Entry(row, textvariable=var, font=(FONT_UI, 9))
            style_entry(ent)
            ent.pack(side="left", fill="x", expand=True, ipady=self._s(3))
            tk.Label(card, text=f"    {hint}", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 7), anchor="w").pack(
                fill="x", pady=(0, self._s(5))
            )

        # 快捷预设标签点击区
        prow = tk.Frame(card, bg=COLORS["card"])
        prow.pack(fill="x", pady=(0, self._s(8)))
        tk.Label(prow, text="快捷标签：", width=12, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 9)).pack(side="left")
        pbox = tk.Frame(prow, bg=COLORS["card"])
        pbox.pack(side="left", fill="x", expand=True)
        cur_tags = set(_split_list_text(self._tags_var.get()))
        for t in PRESET_TAGS:
            b = self._mk_btn(
                pbox,
                t,
                "teal" if t in cur_tags else "ghost",
                lambda tag=t: self._toggle_preset_tag(tag),
                padx=7,
                pady=2,
            )
            b.pack(side="left", padx=(0, self._s(4)), pady=2)
            self._preset_btns[t] = b

        # 分类下拉
        crow = tk.Frame(card, bg=COLORS["card"])
        crow.pack(fill="x")
        tk.Label(crow, text="所属分类：", width=12, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 9)).pack(side="left")
        cb = ttk.Combobox(
            crow,
            textvariable=self._cat_var,
            values=list(self._cat_map.keys()),
            state="readonly",
            width=18,
            font=(FONT_UI, 9),
        )
        cb.pack(side="left")

        bot = tk.Frame(outer, bg=COLORS["bg"])
        bot.pack(fill="x")
        self._mk_btn(bot, "取消", "secondary", self.destroy, padx=14, pady=5).pack(side="right", padx=(self._s(6), 0))
        self._mk_btn(bot, "保存修改", "primary", self._save, padx=14, pady=5).pack(side="right")

    def _toggle_preset_tag(self, tag: str) -> None:
        tags = _split_list_text(self._tags_var.get())
        if tag in tags:
            tags = [t for t in tags if t != tag]
        else:
            tags.append(tag)
        self._tags_var.set("，".join(tags))
        tset = set(tags)
        for t, btn in self._preset_btns.items():
            btn.configure(variant="teal" if t in tset else "ghost")

    def _save(self) -> None:
        cat_key = self._cat_map.get(self._cat_var.get(), self.entry.category)
        updated = self.raid_db.update_user_fields(
            self.entry.quest_id,
            note=self._note_var.get(),
            aliases=_split_list_text(self._aliases_var.get()),
            boss_names=_split_list_text(self._boss_var.get()),
            chapter_name=self._chapter_var.get(),
            tags=_split_list_text(self._tags_var.get()),
            category=cat_key,
        )
        cb = self._on_saved
        self.destroy()
        if updated is not None and cb is not None:
            cb(updated)


class RaidCatalogPanel(tk.Frame):
    """独立「副本库」Tab 面板。"""

    MAX_VISIBLE = 200

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        image_cache: ImageCache,
        config: ConfigStore,
        *,
        scale: float = 1.0,
    ) -> None:
        super().__init__(
            parent,
            bg=COLORS["bg"],
            padx=max(1, int(round(14 * scale))),
            pady=max(1, int(round(10 * scale))),
        )
        self.raid_db = raid_db
        self.image_cache = image_cache
        self.config = config
        self._scale = max(1.0, scale)

        self._destroyed = False
        self._photo_refs: dict[str, tk.PhotoImage] = {}
        self._rerender_scheduled = False
        self._rerender_after_id: str | None = None
        self._last_sig: tuple | None = None

        self._category = "all"
        self._tag_filter = ""
        self._search_var = tk.StringVar(value="")
        self._collapsed_groups: set[str] = set()

        self._batch_mode = False
        self._batch_selected: set[str] = set()
        self._batch_tag_var = tk.StringVar(value=PRESET_TAGS[0])
        self._visible_qids: list[str] = []

        self._cat_btns: dict[str, ModernButton] = {}
        self._tag_btns: dict[str, ModernButton] = {}

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy)
        self._search_var.trace_add("write", lambda *_: self._schedule_render())
        self.refresh(force=True)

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

    def _mk_btn(
        self,
        parent: tk.Misc,
        text: str,
        variant: str,
        cmd,
        *,
        padx: int = 10,
        pady: int = 4,
        font_size: int = 8,
    ) -> ModernButton:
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
        # ---- 1. 顶栏操作、搜索与筛选卡 ----
        top_card = make_card(self, padx=self._s(12), pady=self._s(10))
        top_card.pack(fill="x", pady=(0, self._s(8)))

        hdr = tk.Frame(top_card, bg=COLORS["card"])
        hdr.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(
            hdr, text="副本数据库", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 11, "bold"),
        ).pack(side="left")

        self.wiki_sync_btn = self._mk_btn(hdr, "从 gbf.wiki 补全", "teal", self._toggle_wiki_sync, padx=10, pady=4)
        self.wiki_sync_btn.pack(side="right")

        self.batch_toggle_btn = self._mk_btn(
            hdr, "批量打标", "secondary", self._toggle_batch_mode, padx=10, pady=4
        )
        self.batch_toggle_btn.pack(side="right", padx=(0, self._s(6)))

        self.stats_lbl = tk.Label(
            top_card,
            text="总计 0 条 | 已验证 Boss 0 条 | 被动捕获 0 次",
            bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8), anchor="w",
        )
        self.stats_lbl.pack(fill="x", pady=(0, self._s(2)))

        self.wiki_hint_lbl = tk.Label(
            top_card,
            text="纯被动捕获：日常打开自发页分区、逛河道或进战时自动增量入库（绝不自动点击游戏）。",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        )
        self.wiki_hint_lbl.pack(fill="x", pady=(0, self._s(6)))

        # 即时搜索行
        srow = tk.Frame(top_card, bg=COLORS["card"])
        srow.pack(fill="x", pady=(0, self._s(6)))
        VectorIcon(srow, "search", size=self._s(14), fg=COLORS["muted"], bg=COLORS["card"]).pack(
            side="left", padx=(0, self._s(6))
        )
        self.search_entry = tk.Entry(srow, textvariable=self._search_var, font=(FONT_UI, 9))
        style_entry(self.search_entry)
        self.search_entry.pack(side="left", fill="x", expand=True, ipady=self._s(4), padx=(0, self._s(6)))
        self._mk_btn(srow, "清空", "ghost", lambda: self._search_var.set(""), padx=8, pady=3).pack(side="left")

        # 分类行
        crow = tk.Frame(top_card, bg=COLORS["card"])
        crow.pack(fill="x", pady=(0, self._s(5)))
        tk.Label(crow, text="分类：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        for key, label in CATEGORY_LABELS:
            btn = self._mk_btn(
                crow,
                label,
                "primary" if key == self._category else "secondary",
                lambda k=key: self._set_category(k),
                padx=8,
                pady=3,
            )
            btn.pack(side="left", padx=(0, self._s(4)))
            self._cat_btns[key] = btn

        # 标签行
        trow = tk.Frame(top_card, bg=COLORS["card"])
        trow.pack(fill="x")
        tk.Label(trow, text="标签：", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        self._tag_bar = tk.Frame(trow, bg=COLORS["card"])
        self._tag_bar.pack(side="left", fill="x", expand=True)
        self._render_tag_bar()

        # ---- 2. 批量打标工具栏（默认隐藏） ----
        self.batch_bar = make_card(self, padx=self._s(10), pady=self._s(7))
        self._batch_cnt_lbl = tk.Label(
            self.batch_bar, text="已选 0 个", bg=COLORS["card"], fg=COLORS["accent_text"],
            font=(FONT_UI, 9, "bold"),
        )
        self._batch_cnt_lbl.pack(side="left", padx=(0, self._s(8)))
        self._batch_combo = ttk.Combobox(
            self.batch_bar,
            textvariable=self._batch_tag_var,
            values=list(PRESET_TAGS),
            width=14,
            font=(FONT_UI, 8),
        )
        self._batch_combo.pack(side="left", padx=(0, self._s(6)))
        self._mk_btn(self.batch_bar, "批量加标签", "primary", lambda: self._apply_batch_tag(add=True), padx=9, pady=3).pack(
            side="left", padx=(0, self._s(4))
        )
        self._mk_btn(self.batch_bar, "批量移标签", "secondary", lambda: self._apply_batch_tag(add=False), padx=9, pady=3).pack(
            side="left", padx=(0, self._s(6))
        )
        self._mk_btn(self.batch_bar, "全选当前", "ghost", self._select_all_visible, padx=8, pady=3).pack(
            side="left", padx=(0, self._s(4))
        )
        self._mk_btn(self.batch_bar, "清空勾选", "ghost", self._clear_batch_selection, padx=8, pady=3).pack(side="left")

        # ---- 3. 副本展示滚动区 ----
        self.sf = ScrollableFrame(self, bg=COLORS["bg"])
        self.sf.pack(fill="both", expand=True)

    # ---------------- top bar & actions ----------------

    def _render_tag_bar(self) -> None:
        for w in self._tag_bar.winfo_children():
            w.destroy()
        self._tag_btns.clear()
        items = [("", "全部")] + [(t, t) for t in self.raid_db.get_all_tags()]
        for key, label in items[:12]:
            btn = self._mk_btn(
                self._tag_bar,
                label,
                "teal" if key == self._tag_filter else "ghost",
                lambda k=key: self._set_tag_filter(k),
                padx=7,
                pady=2,
            )
            btn.pack(side="left", padx=(0, self._s(3)), pady=1)
            self._tag_btns[key] = btn

    def _set_category(self, key: str) -> None:
        self._category = key
        for k, btn in self._cat_btns.items():
            btn.configure(variant="primary" if k == key else "secondary")
        self._render_list()

    def _set_tag_filter(self, tag: str) -> None:
        self._tag_filter = tag
        for k, btn in self._tag_btns.items():
            btn.configure(variant="teal" if k == tag else "ghost")
        self._render_list()

    def _toggle_batch_mode(self) -> None:
        self._batch_mode = not self._batch_mode
        if self._batch_mode:
            self.batch_toggle_btn.configure(text="退出批量", variant="primary")
            self._batch_combo.configure(values=self.raid_db.get_all_tags())
            self.batch_bar.pack(fill="x", pady=(0, self._s(8)), before=self.sf)
        else:
            self.batch_toggle_btn.configure(text="批量打标", variant="secondary")
            self.batch_bar.pack_forget()
            self._batch_selected.clear()
        self._render_list()

    def _select_all_visible(self) -> None:
        self._batch_selected.update(self._visible_qids)
        self._render_list()

    def _clear_batch_selection(self) -> None:
        self._batch_selected.clear()
        self._render_list()

    def _apply_batch_tag(self, *, add: bool) -> None:
        tag = self._batch_tag_var.get().strip()
        if not tag or not self._batch_selected:
            return
        if add:
            cnt = self.raid_db.batch_update_tags(self._batch_selected, add_tag=tag)
            action = "添加"
        else:
            cnt = self.raid_db.batch_update_tags(self._batch_selected, remove_tag=tag)
            action = "移除"
        self.wiki_hint_lbl.configure(
            text=f"已为 {cnt} 个副本{action}标签「{tag}」",
            fg=COLORS["green_fg"],
        )
        self._render_tag_bar()
        self._render_list()

    def _toggle_wiki_sync(self) -> None:
        if self.raid_db.is_wiki_syncing:
            self.raid_db.cancel_wiki_sync()
            self.wiki_hint_lbl.configure(text="正在取消 gbf.wiki 补全…", fg=COLORS["yellow"])
            return
        proxy = str(self.config.get("tg_proxy", "") or "").strip()

        def _on_prog(msg: str) -> None:
            if self._destroyed:
                return
            try:
                self.after(0, lambda m=msg: self._update_sync_ui(syncing=True, msg=m))
            except tk.TclError:
                pass

        def _on_done(ok: bool, msg: str) -> None:
            if self._destroyed:
                return
            try:
                self.after(0, lambda: self._on_wiki_sync_finished(ok, msg))
            except tk.TclError:
                pass

        started = self.raid_db.start_wiki_sync_async(proxy=proxy, on_progress=_on_prog, on_done=_on_done)
        if started:
            self._update_sync_ui(syncing=True, msg="正在连接 gbf.wiki…")

    def _update_sync_ui(self, *, syncing: bool, msg: str) -> None:
        if self._destroyed:
            return
        if syncing:
            self.wiki_sync_btn.configure(text="停止同步", variant="danger")
            self.wiki_hint_lbl.configure(text=msg, fg=COLORS["yellow"])
        else:
            self.wiki_sync_btn.configure(text="从 gbf.wiki 补全", variant="teal")

    def _on_wiki_sync_finished(self, ok: bool, msg: str) -> None:
        if self._destroyed:
            return
        self._update_sync_ui(syncing=False, msg=msg)
        self.wiki_hint_lbl.configure(text=msg, fg=COLORS["green_fg"] if ok else COLORS["red_fg"])
        self.refresh(force=True)

    # ---------------- read-only membership check ----------------

    def _build_membership_sets(self) -> tuple[list[str], list[dict]]:
        boss_list = [str(x).strip() for x in (self.config.get("boss_refresh_list", []) or []) if str(x).strip()]
        aj_list = [x for x in (self.config.get("autojoin_raid_configs", []) or []) if isinstance(x, dict)]
        return boss_list, aj_list

    def _is_in_boss_refresh(self, entry: RaidEntry, boss_list: list[str]) -> bool:
        qid_tag = f"qid:{entry.quest_id}"
        c_norm = normalize_text(entry.chapter_name)
        b_norms = [normalize_text(b) for b in entry.boss_names if b]
        for raw in boss_list:
            if raw.lower() == qid_tag:
                return True
            rn = normalize_text(raw)
            if not rn:
                continue
            if c_norm and (rn == c_norm or rn in c_norm):
                return True
            if any(rn in bn or bn in rn for bn in b_norms):
                return True
        return False

    def _is_in_autojoin(self, entry: RaidEntry, aj_list: list[dict]) -> bool:
        c_norm = normalize_text(entry.chapter_name)
        for cfg in aj_list:
            cqid = str(cfg.get("questId") or "").strip()
            if cqid and cqid == entry.quest_id:
                return True
            cn = normalize_text(cfg.get("name"))
            if cn and c_norm and cn == c_norm:
                return True
        return False

    # ---------------- rendering ----------------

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
            self._rerender_after_id = self.after(60, _do)
        except tk.TclError:
            self._rerender_scheduled = False

    def _load_entry_photo(self, entry: RaidEntry, px: int) -> tk.PhotoImage | None:
        png_path = None
        if entry.boss_img_id:
            png_path = self.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(px, px),
                on_ready=lambda _p: self._schedule_render(),
            )
        elif entry.quest_thumb:
            png_path = self.image_cache.get_quest_png(
                entry.quest_thumb,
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

    def refresh(self, *, force: bool = False) -> None:
        if self._destroyed:
            return
        boss_list, aj_list = self._build_membership_sets()
        sig = (
            self.raid_db.version,
            self.raid_db.passive_capture_count,
            self.raid_db.is_wiki_syncing,
            tuple(boss_list),
            tuple((str(c.get("name") or ""), str(c.get("questId") or ""), bool(c.get("enabled", True))) for c in aj_list),
        )
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig

        all_entries = self.raid_db.all_entries()
        boss_ok = sum(1 for e in all_entries if e.boss_names)
        self.stats_lbl.configure(
            text=f"总计 {len(all_entries)} 条  |  已关联 Boss 名 {boss_ok} 条  |  被动捕获 {self.raid_db.passive_capture_count} 次"
        )
        self._render_tag_bar()
        self._render_list()

    def _render_list(self) -> None:
        if self._destroyed:
            return
        inner = self.sf.inner
        for w in inner.winfo_children():
            w.destroy()

        query = self._search_var.get().strip()
        entries = self.raid_db.search(query, category=self._category, tag=self._tag_filter)
        shown = entries[: self.MAX_VISIBLE]
        self._visible_qids = [e.quest_id for e in shown]
        if self._batch_mode:
            self._batch_cnt_lbl.configure(text=f"已选 {len(self._batch_selected)} 个")

        if not shown:
            tk.Label(
                inner,
                text="当前筛选条件下暂无副本。\n可以在游戏中打开自发页分区/河道，或点击上方「从 gbf.wiki 补全」扩充数据库。",
                bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 9), pady=self._s(24),
            ).pack(fill="x")
            return

        boss_list, aj_list = self._build_membership_sets()
        use_groups = (
            self._category in ("normal", "high", "unlimited")
            and not query
            and not self._tag_filter
        )
        if use_groups:
            self._render_grouped(inner, shown, boss_list, aj_list)
        else:
            for e in shown:
                self._render_entry_card(inner, e, boss_list, aj_list)

        if len(entries) > self.MAX_VISIBLE:
            tk.Label(
                inner,
                text=f"仅展示前 {self.MAX_VISIBLE} 条（共 {len(entries)} 条），请输入关键词缩小范围",
                bg=COLORS["bg"], fg=COLORS["muted"], font=(FONT_UI, 8), pady=self._s(6),
            ).pack(fill="x")

    def _render_grouped(
        self,
        parent: tk.Misc,
        entries: list[RaidEntry],
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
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
            gname = (g.group_name if g else "") or (items[0].group_name if items else "") or ("其他分区" if gid == "__other__" else f"分区 #{gid}")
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
            glbl = None
            if gphoto is not None:
                glbl = tk.Label(hdr, image=gphoto, bg=COLORS["card_alt"], cursor="hand2")
                glbl.pack(side="left", padx=(0, self._s(8)))

            tlbl = tk.Label(
                hdr, text=f"{gname}  ({len(items)})", bg=COLORS["card_alt"], fg=COLORS["fg"],
                font=(FONT_UI, 9, "bold"), anchor="w", cursor="hand2",
            )
            tlbl.pack(side="left", fill="x", expand=True)

            def _toggle(_e=None, k=gid) -> None:
                if k in self._collapsed_groups:
                    self._collapsed_groups.remove(k)
                else:
                    self._collapsed_groups.add(k)
                self._render_list()

            for w in (hdr, arrow, tlbl, *([glbl] if glbl is not None else [])):
                w.bind("<Button-1>", _toggle)

            if not collapsed:
                box = tk.Frame(parent, bg=COLORS["bg"], padx=self._s(6))
                box.pack(fill="x")
                for e in items:
                    self._render_entry_card(box, e, boss_list, aj_list)

    def _render_entry_card(
        self,
        parent: tk.Misc,
        e: RaidEntry,
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
        qid = e.quest_id
        is_checked = self._batch_mode and (qid in self._batch_selected)
        bg = COLORS["accent_soft"] if is_checked else COLORS["surface"]
        bd = COLORS["accent"] if is_checked else COLORS["border"]

        card = tk.Frame(
            parent, bg=bg, padx=self._s(10), pady=self._s(7),
            highlightthickness=1, highlightbackground=bd,
        )
        card.pack(fill="x", pady=2)

        if self._batch_mode:
            chk = tk.Label(
                card,
                text="☑" if is_checked else "☐",
                bg=bg,
                fg=COLORS["accent_text"] if is_checked else COLORS["muted"],
                font=(FONT_UI, 11, "bold"),
                cursor="hand2",
                width=2,
            )
            chk.pack(side="left", padx=(0, self._s(6)))
            chk.bind("<Button-1>", lambda _ev, k=qid: self._toggle_batch_item(k))

        px = self._s(44)
        ico = tk.Label(card, bg=COLORS["card_alt"], fg=COLORS["muted"], font=(FONT_MONO, 7))
        photo = self._load_entry_photo(e, px)
        if photo is not None:
            ico.configure(image=photo, width=px, height=px)
        else:
            ico.configure(text="RAID", width=6, height=2)
        ico.pack(side="left", padx=(0, self._s(10)))

        body = tk.Frame(card, bg=bg)
        body.pack(side="left", fill="x", expand=True)

        # 第一行：标题（备注/主别名 + 日文副本名）+ 只读状态徽章
        row1 = tk.Frame(body, bg=bg)
        row1.pack(fill="x")
        lead = e.note or (e.aliases[0] if e.aliases else "")
        if lead and e.chapter_name and lead != e.chapter_name:
            t_txt = f"{lead} · {e.chapter_name}"
        else:
            t_txt = e.chapter_name or lead or e.primary_boss_name or f"副本 #{qid}"
        tk.Label(
            row1, text=t_txt, bg=bg, fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"), anchor="w",
        ).pack(side="left")

        if self._is_in_boss_refresh(e, boss_list):
            tk.Label(
                row1, text="进场刷新", bg=COLORS["cyan_soft"], fg=COLORS["cyan_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=1,
            ).pack(side="left", padx=(self._s(6), 0))
        if self._is_in_autojoin(e, aj_list):
            tk.Label(
                row1, text="河道", bg=COLORS["green_soft"], fg=COLORS["green_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=1,
            ).pack(side="left", padx=(self._s(4), 0))
        if any(e.user_locked.values()):
            tk.Label(
                row1, text="已锁定", bg=COLORS["watch_bg"], fg=COLORS["yellow"],
                font=(FONT_UI, 7), padx=self._s(4), pady=1,
            ).pack(side="left", padx=(self._s(4), 0))

        # 第二行：Boss 名 + quest_id + 数值
        meta_parts: list[str] = [
            f"Boss: {e.primary_boss_name}" if e.primary_boss_name else "Boss: 待识别",
            f"#{qid}",
        ]
        if e.max_players > 0:
            meta_parts.append(f"{e.max_players}人")
        if e.ap > 0:
            meta_parts.append(f"AP {e.ap}")
        if e.bp > 0:
            meta_parts.append(f"BP {e.bp}")
        if e.farm_count > 0:
            meta_parts.append(f"刷过 {e.farm_count} 次")
        tk.Label(
            body, text="  |  ".join(meta_parts), bg=bg, fg=COLORS["muted"],
            font=(FONT_MONO, 8), anchor="w",
        ).pack(fill="x", pady=(self._s(2), 0))

        # 第三行：别名与标签芯片
        if e.tags or len(e.aliases) > 1 or (e.note and e.aliases):
            row3 = tk.Frame(body, bg=bg)
            row3.pack(fill="x", pady=(self._s(3), 0))
            for tg in e.tags:
                tk.Label(
                    row3, text=tg, bg=COLORS["card_alt"], fg=COLORS["accent_text"],
                    font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=1,
                ).pack(side="left", padx=(0, self._s(4)))
            alias_preview = " / ".join(e.aliases[:4])
            if alias_preview:
                tk.Label(
                    row3, text=f"别名: {alias_preview}", bg=bg, fg=COLORS["muted_dim"],
                    font=(FONT_UI, 7), anchor="w",
                ).pack(side="left")

        self._mk_btn(card, "编辑", "secondary", lambda ent=e: self._open_edit(ent), padx=9, pady=3).pack(
            side="right", padx=(self._s(8), 0)
        )

    def _toggle_batch_item(self, qid: str) -> None:
        if qid in self._batch_selected:
            self._batch_selected.remove(qid)
        else:
            self._batch_selected.add(qid)
        self._render_list()

    def _open_edit(self, entry: RaidEntry) -> None:
        RaidEditDialog(
            self,
            self.raid_db,
            entry,
            scale=self._scale,
            on_saved=lambda updated: self._on_entry_edited(updated),
        )

    def _on_entry_edited(self, entry: RaidEntry) -> None:
        self.wiki_hint_lbl.configure(
            text=f"已保存并锁定副本 #{entry.quest_id}（{entry.display_title}）",
            fg=COLORS["green_fg"],
        )
        self.refresh(force=True)
