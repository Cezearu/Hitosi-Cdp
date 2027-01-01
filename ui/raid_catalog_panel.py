"""副本目录管理面板 v2（RaidCatalogPanel）及配套编辑弹窗。

特性：
  1. 多人自发：居中精致主轴（贴合游戏 #quest/multi/0 尺度），仿游戏三色胶囊 Tab（NORMAL / HIGH LEVEL / UNLIMITED），
     3 图标宽原比例（1.79:1）分区瓷砖 + 个人分区备注 + 点击向下展开抽屉；
  2. 副本卡片：严格优先显示游戏副本图 `quest_thumb`（1.43:1），仅无副本图时回退 `boss_img_id`；
     主标题统一纯日文原名 `chapter_name`，备注与别名默认不覆盖主标题；
  3. 限时活动与合集：2 列精致 Banner 网格（3.3:1），支持按期次三级下钻（活动 → 各期 → 副本）与
     扁平自建合集二级直达（如特殊星本，不强绑 `#event/*`），模板全部可编辑、改前缀、一键合并学习、安全删除；
  4. 未分类 / 杂项折叠区 + 一键隐藏/恢复一次性副本（不影响肝度统计面板展示）。
"""

from __future__ import annotations

import re
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable

from core.config import ConfigStore
from core.image_cache import ImageCache
from core.raid_db import (
    EventEdition,
    RaidCatalog,
    RaidCollection,
    RaidEntry,
    RaidGroup,
    normalize_text,
)
from ui.theme import (
    COLORS,
    FONT_MONO,
    FONT_UI,
    ModernButton,
    ScrollableFrame,
    VectorIcon,
    _rounded_rect_points,
    apply_dark_titlebar,
    make_card,
    place_window_near_parent,
    style_entry,
)

__all__ = [
    "RaidCatalogPanel",
    "RaidEditDialog",
    "GroupNoteDialog",
    "CollectionEditDialog",
    "EditionEditDialog",
    "EditionCreateDialog",
    "ArchiveQuestDialog",
]


def _split_list_text(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,，;；\r\n]+", str(raw or "")):
        s = part.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


# ==============================================================================
# GBF 原味三色胶囊 Tab 栏（NORMAL / HIGH LEVEL / UNLIMITED）
# ==============================================================================

_GBF_TAB_SPECS: list[tuple[str, str, dict[str, str]]] = [
    (
        "normal",
        "NORMAL",
        {
            "active_bg": "#a83c24",
            "active_hi": "#d66849",
            "active_bd": "#f3b299",
            "idle_bg": "#361a15",
            "idle_bd": "#66342a",
            "fg": "#fff5f0",
            "idle_fg": "#cfa397",
        },
    ),
    (
        "high",
        "HIGH LEVEL",
        {
            "active_bg": "#3b2886",
            "active_hi": "#6250bf",
            "active_bd": "#b4a7ff",
            "idle_bg": "#1b1633",
            "idle_bd": "#453b70",
            "fg": "#f4f2ff",
            "idle_fg": "#afa6d6",
        },
    ),
    (
        "unlimited",
        "UNLIMITED",
        {
            "active_bg": "#a3297e",
            "active_hi": "#d95fb4",
            "active_bd": "#f7b5e3",
            "idle_bg": "#331429",
            "idle_bd": "#662f54",
            "fg": "#fff2fb",
            "idle_fg": "#cfa0c0",
        },
    ),
]


class _GbfMultiTabBar(tk.Frame):
    """仿 GBF #quest/multi/0 顶部的三色胶囊难度切换条。"""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        active: str = "high",
        scale: float = 1.0,
        on_select: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(
            parent,
            bg="#121620",
            padx=max(4, int(round(7 * scale))),
            pady=max(4, int(round(6 * scale))),
            highlightthickness=1,
            highlightbackground=COLORS["border_strong"],
        )
        self._scale = max(1.0, scale)
        self._active = active
        self._on_select = on_select
        self._canvases: dict[str, tk.Canvas] = {}

        row = tk.Frame(self, bg="#121620")
        row.pack(fill="x")
        for idx in range(3):
            row.grid_columnconfigure(idx, weight=1, uniform="gbftab")

        h = self._s(26)
        w = self._s(124)
        for idx, (key, label, _spec) in enumerate(_GBF_TAB_SPECS):
            cv = tk.Canvas(
                row,
                width=w,
                height=h,
                bg="#121620",
                highlightthickness=0,
                bd=0,
                cursor="hand2",
            )
            cv.grid(row=0, column=idx, padx=self._s(3), sticky="ew")
            cv.bind("<Button-1>", lambda _e, k=key: self._pick(k))
            cv.bind("<Configure>", lambda _e, k=key: self._draw_one(k))
            self._canvases[key] = cv

        self.set_active(active)

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _pick(self, key: str) -> None:
        if key == self._active:
            return
        self.set_active(key)
        if self._on_select is not None:
            self._on_select(key)

    def set_active(self, key: str) -> None:
        self._active = key
        for k in self._canvases:
            self._draw_one(k)

    def _draw_one(self, key: str) -> None:
        cv = self._canvases.get(key)
        if cv is None:
            return
        spec = next((sp for k, _lb, sp in _GBF_TAB_SPECS if k == key), None)
        label = next((lb for k, lb, _sp in _GBF_TAB_SPECS if k == key), key.upper())
        if spec is None:
            return
        w = max(self._s(80), cv.winfo_width())
        h = max(self._s(24), cv.winfo_height())
        r = h / 2.0
        is_act = key == self._active
        bg = spec["active_bg"] if is_act else spec["idle_bg"]
        bd = spec["active_bd"] if is_act else spec["idle_bd"]
        fg = spec["fg"] if is_act else spec["idle_fg"]

        cv.delete("all")
        pts = _rounded_rect_points(1, 1, w - 2, h - 2, r)
        cv.create_polygon(pts, smooth=True, fill=bg, outline=bd, width=1.6 if is_act else 1.0)
        if is_act:
            hi_pts = _rounded_rect_points(3, 2, w - 4, h * 0.52, r * 0.7)
            cv.create_polygon(hi_pts, smooth=True, fill=spec["active_hi"], outline="")
        cv.create_text(
            w / 2.0,
            h / 2.0,
            text=label,
            fill=fg,
            font=(FONT_UI, 8, "bold"),
        )


# ==============================================================================
# 编辑弹窗集合
# ==============================================================================

class GroupNoteDialog(tk.Toplevel):
    """多人自发分区个人备注编辑弹窗（绑定在 group_id 上，新增分区顺移不串位）。"""

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        group: RaidGroup,
        *,
        scale: float = 1.0,
        on_saved: Callable[[RaidGroup], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.raid_db = raid_db
        self.group = group
        self._scale = max(1.0, scale)
        self._on_saved = on_saved

        self.withdraw()
        self.title(f"编辑分区备注 #{group.group_id}")
        self.configure(bg=COLORS["bg"])
        self.resizable(False, False)
        self.transient(parent.winfo_toplevel())
        apply_dark_titlebar(self)

        self._var = tk.StringVar(value=group.user_note)
        outer = tk.Frame(self, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        outer.pack(fill="both", expand=True)

        card = make_card(outer, padx=self._s(12), pady=self._s(10))
        card.pack(fill="both", expand=True, pady=(0, self._s(10)))

        ent = tk.Entry(card, textvariable=self._var, font=(FONT_UI, 9))
        style_entry(ent)
        ent.pack(fill="x", ipady=self._s(4))
        ent.bind("<Return>", lambda _e: self._save())

        bot = tk.Frame(outer, bg=COLORS["bg"])
        bot.pack(fill="x")
        ModernButton(
            bot, text="取消", command=self.destroy, variant="secondary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right", padx=(self._s(6), 0))
        ModernButton(
            bot, text="保存备注", command=self._save, variant="primary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right")

        place_window_near_parent(self, parent, width=self._s(380), height=self._s(132))
        self.deiconify()
        self.grab_set()
        ent.focus_set()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _save(self) -> None:
        updated = self.raid_db.update_group_note(self.group.group_id, self._var.get())
        cb = self._on_saved
        self.destroy()
        if updated is not None and cb is not None:
            cb(updated)


class RaidEditDialog(tk.Toplevel):
    """单条副本元数据编辑弹窗（主标题固定为日文原名，别名与备注由个人按需维护）。"""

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

        self.withdraw()
        self.title(f"编辑副本 #{entry.quest_id}")
        self.configure(bg=COLORS["bg"])
        self.minsize(self._s(440), self._s(340))
        self.transient(parent.winfo_toplevel())
        apply_dark_titlebar(self)

        self._aliases_var = tk.StringVar(value="，".join(entry.aliases))
        self._note_var = tk.StringVar(value=entry.note)
        self._diff_var = tk.StringVar(value=entry.difficulty_tag)
        self._boss_var = tk.StringVar(value="，".join(entry.boss_names))
        self._chapter_var = tk.StringVar(value=entry.chapter_name)
        self._hidden_var = tk.BooleanVar(value=entry.hidden)

        self._build_ui()
        place_window_near_parent(self, parent, width=self._s(500), height=self._s(420))
        self.deiconify()
        self.grab_set()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _build_ui(self) -> None:
        outer = tk.Frame(self, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        outer.pack(fill="both", expand=True)

        card = make_card(outer, padx=self._s(12), pady=self._s(10))
        card.pack(fill="both", expand=True, pady=(0, self._s(10)))

        tk.Label(
            card,
            text=f"quest_id: #{self.entry.quest_id}  （主标题始终显示日文原名，修改后自动锁定不被覆盖）",
            bg=COLORS["card"], fg=COLORS["accent_text"], font=(FONT_MONO, 8, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, self._s(8)))

        fields = [
            ("个人别名：", self._aliases_var, "逗号分隔，仅用于搜索检索（默认不在标题拼接）"),
            ("肝度备注：", self._note_var, "仅在肝度统计悬停气泡中显示（默认不显示在目录标题）"),
            ("难度标签：", self._diff_var, "如 PROUD / HELL·扫荡 / VH·门票 / EX / HL / 次元星本"),
            ("战内 Boss：", self._boss_var, "逗号分隔，首位为主 Boss 名（如 Lv150 プロトバハムート）"),
            ("日文原名：", self._chapter_var, "游戏内原始副本名（chapter_name）"),
        ]
        for label, var, hint in fields:
            row = tk.Frame(card, bg=COLORS["card"])
            row.pack(fill="x", pady=(0, self._s(2)))
            tk.Label(
                row, text=label, width=10, anchor="w",
                bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8),
            ).pack(side="left")
            ent = tk.Entry(row, textvariable=var, font=(FONT_UI, 9))
            style_entry(ent)
            ent.pack(side="left", fill="x", expand=True, ipady=self._s(3))
            tk.Label(
                card, text=f"    {hint}", bg=COLORS["card"], fg=COLORS["muted_dim"],
                font=(FONT_UI, 7), anchor="w",
            ).pack(fill="x", pady=(0, self._s(5)))

        chk_row = tk.Frame(card, bg=COLORS["card"])
        chk_row.pack(fill="x", pady=(self._s(4), 0))
        tk.Checkbutton(
            chk_row,
            text="在副本目录中隐藏此副本（一次性/临时本适用，不影响肝度统计面板）",
            variable=self._hidden_var,
            bg=COLORS["card"], fg=COLORS["fg_sub"],
            activebackground=COLORS["card"], activeforeground=COLORS["fg"],
            selectcolor=COLORS["input_bg"], font=(FONT_UI, 8),
        ).pack(side="left")

        bot = tk.Frame(outer, bg=COLORS["bg"])
        bot.pack(fill="x")
        ModernButton(
            bot, text="取消", command=self.destroy, variant="secondary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right", padx=(self._s(6), 0))
        ModernButton(
            bot, text="保存修改", command=self._save, variant="primary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right")

    def _save(self) -> None:
        updated = self.raid_db.update_user_fields(
            self.entry.quest_id,
            note=self._note_var.get(),
            aliases=_split_list_text(self._aliases_var.get()),
            difficulty_tag=self._diff_var.get(),
            boss_names=_split_list_text(self._boss_var.get()),
            chapter_name=self._chapter_var.get(),
            hidden=bool(self._hidden_var.get()),
        )
        cb = self._on_saved
        self.destroy()
        if updated is not None and cb is not None:
            cb(updated)


class CollectionEditDialog(tk.Toplevel):
    """新建 / 编辑活动大类与自建合集弹窗（支持扁平合集、多前缀绑定、合并学习与安全删除）。"""

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        collection: RaidCollection | None = None,
        *,
        scale: float = 1.0,
        on_changed: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.raid_db = raid_db
        self.collection = collection
        self._scale = max(1.0, scale)
        self._on_changed = on_changed

        is_edit = collection is not None
        self.withdraw()
        self.title(f"编辑「{collection.name}」" if collection else "新建活动 / 自建合集")
        self.configure(bg=COLORS["bg"])
        self.minsize(self._s(440), self._s(320))
        self.transient(parent.winfo_toplevel())
        apply_dark_titlebar(self)

        self._name_var = tk.StringVar(value=collection.name if collection else "")
        self._mode_var = tk.StringVar(value=collection.mode if collection else "flat")
        self._prefixes_var = tk.StringVar(value=", ".join(collection.hash_prefixes) if collection else "")
        self._banner_var = tk.StringVar(value=collection.banner_url if collection else "")
        self._merge_var = tk.StringVar(value="")
        self._merge_map: dict[str, str] = {}

        self._build_ui()
        place_window_near_parent(self, parent, width=self._s(500), height=self._s(420 if is_edit else 360))
        self.deiconify()
        self.grab_set()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _build_ui(self) -> None:
        outer = tk.Frame(self, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        outer.pack(fill="both", expand=True)

        card = make_card(outer, padx=self._s(12), pady=self._s(10))
        card.pack(fill="both", expand=True, pady=(0, self._s(10)))

        tk.Label(
            card,
            text="路由前缀完全选填：不填即可做成「特殊星本」这类纯手动扁平合集。",
            bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="w",
        ).pack(fill="x", pady=(0, self._s(8)))

        def _add_entry(label: str, var: tk.StringVar, hint: str) -> None:
            row = tk.Frame(card, bg=COLORS["card"])
            row.pack(fill="x", pady=(0, self._s(2)))
            tk.Label(
                row, text=label, width=11, anchor="w",
                bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8),
            ).pack(side="left")
            ent = tk.Entry(row, textvariable=var, font=(FONT_UI, 9))
            style_entry(ent)
            ent.pack(side="left", fill="x", expand=True, ipady=self._s(3))
            tk.Label(
                card, text=f"    {hint}", bg=COLORS["card"], fg=COLORS["muted_dim"],
                font=(FONT_UI, 7), anchor="w",
            ).pack(fill="x", pady=(0, self._s(6)))

        _add_entry("名称：", self._name_var, "如：特殊星本合集 / 月末战货 / 神灭战")

        if self.collection is None:
            mrow = tk.Frame(card, bg=COLORS["card"])
            mrow.pack(fill="x", pady=(0, self._s(8)))
            tk.Label(
                mrow, text="组织方式：", width=11, anchor="w",
                bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8),
            ).pack(side="left")
            tk.Radiobutton(
                mrow, text="扁平合集（点开直接放副本）", value="flat", variable=self._mode_var,
                bg=COLORS["card"], fg=COLORS["fg"], selectcolor=COLORS["input_bg"],
                activebackground=COLORS["card"], activeforeground=COLORS["fg"], font=(FONT_UI, 8),
            ).pack(side="left", padx=(0, self._s(10)))
            tk.Radiobutton(
                mrow, text="按期次分组（活动→各期→副本）", value="editions", variable=self._mode_var,
                bg=COLORS["card"], fg=COLORS["fg"], selectcolor=COLORS["input_bg"],
                activebackground=COLORS["card"], activeforeground=COLORS["fg"], font=(FONT_UI, 8),
            ).pack(side="left")

        _add_entry("路由前缀：", self._prefixes_var, "选填，逗号分隔（如 terra, subjugation）；留空表示不绑定 #event/*")
        _add_entry("封面 Banner：", self._banner_var, "选填，粘贴 GBF Banner 图片 URL；留空则自动嗅探或用文字卡")

        # 若正在编辑按期活动，支持一键合并至已有预留模板并自动学习前缀
        if self.collection is not None and self.collection.mode == "editions":
            targets = [
                c for c in self.raid_db.all_collections()
                if c.collection_id != self.collection.collection_id and c.mode == "editions"
            ]
            if targets:
                mbox = tk.Frame(
                    card, bg=COLORS["surface"], padx=self._s(8), pady=self._s(7),
                    highlightthickness=1, highlightbackground=COLORS["border_strong"],
                )
                mbox.pack(fill="x", pady=(self._s(4), 0))
                tk.Label(
                    mbox,
                    text="一键合并到已有预留模板（将迁入全部期次并自动学习路由前缀）：",
                    bg=COLORS["surface"], fg=COLORS["yellow_fg"], font=(FONT_UI, 8, "bold"), anchor="w",
                ).pack(fill="x", pady=(0, self._s(5)))
                mr = tk.Frame(mbox, bg=COLORS["surface"])
                mr.pack(fill="x")
                labels: list[str] = []
                for t in targets:
                    lb = f"{t.name} ({', '.join(t.hash_prefixes) or '无前缀'})"
                    labels.append(lb)
                    self._merge_map[lb] = t.collection_id
                self._merge_var.set(labels[0])
                ttk.Combobox(
                    mr, textvariable=self._merge_var, values=labels,
                    state="readonly", width=30, font=(FONT_UI, 8),
                ).pack(side="left", fill="x", expand=True, padx=(0, self._s(6)))
                ModernButton(
                    mr, text="合并并学习", command=self._do_merge, variant="teal",
                    font=(FONT_UI, 8, "bold"), padx=self._s(10), pady=self._s(3), radius=self._s(5),
                ).pack(side="left")

        bot = tk.Frame(outer, bg=COLORS["bg"])
        bot.pack(fill="x")
        if self.collection is not None:
            ModernButton(
                bot, text="删除此项", command=self._do_delete, variant="danger_soft",
                font=(FONT_UI, 8, "bold"), padx=self._s(10), pady=self._s(4), radius=self._s(6),
            ).pack(side="left")
        ModernButton(
            bot, text="取消", command=self.destroy, variant="secondary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right", padx=(self._s(6), 0))
        ModernButton(
            bot, text="保存", command=self._save, variant="primary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right")

    def _save(self) -> None:
        name = self._name_var.get().strip()
        if not name:
            return
        prefixes = _split_list_text(self._prefixes_var.get())
        banner = self._banner_var.get().strip()
        if self.collection is None:
            self.raid_db.create_collection(
                name,
                mode=self._mode_var.get(),
                hash_prefixes=prefixes,
                banner_url=banner,
            )
            msg = f"已新建「{name}」"
        else:
            self.raid_db.update_collection(
                self.collection.collection_id,
                name=name,
                hash_prefixes=prefixes,
                banner_url=banner,
            )
            msg = f"已更新「{name}」"
        cb = self._on_changed
        self.destroy()
        if cb is not None:
            cb(msg)

    def _do_merge(self) -> None:
        if self.collection is None:
            return
        target_id = self._merge_map.get(self._merge_var.get(), "")
        if not target_id:
            return
        dst = self.raid_db.merge_collection(self.collection.collection_id, target_id)
        cb = self._on_changed
        self.destroy()
        if dst is not None and cb is not None:
            cb(f"已合并至「{dst.name}」，当前路由前缀：{', '.join(dst.hash_prefixes)}")

    def _do_delete(self) -> None:
        if self.collection is None:
            return
        if not messagebox.askyesno(
            "确认删除",
            f"确认删除「{self.collection.name}」？\n若包含副本，它们会自动安全退回「未分类 / 杂项」，不会丢失数据。",
            parent=self,
        ):
            return
        moved = self.raid_db.delete_collection(self.collection.collection_id)
        msg = f"已删除「{self.collection.name}」" + (f"（{moved} 个副本已退回未分类）" if moved else "")
        cb = self._on_changed
        self.destroy()
        if cb is not None:
            cb(msg)


class EditionEditDialog(tk.Toplevel):
    """新建 / 编辑活动期次弹窗（标题直接用活动名，允许一行小字备注，默认展示开启年月）。"""

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        collection: RaidCollection,
        edition: EventEdition | None = None,
        *,
        scale: float = 1.0,
        on_saved: Callable[[EventEdition], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.raid_db = raid_db
        self.collection = collection
        self.edition = edition
        self._scale = max(1.0, scale)
        self._on_saved = on_saved
        is_edit = edition is not None

        self.withdraw()
        self.title(
            f"编辑期次 · {edition.title}" if edition is not None else f"新建期次 · {collection.name}"
        )
        self.configure(bg=COLORS["bg"])
        self.resizable(False, False)
        self.transient(parent.winfo_toplevel())
        apply_dark_titlebar(self)

        prefix = collection.hash_prefixes[0] if collection.hash_prefixes else collection.collection_id
        eds = raid_db.editions_for_collection(collection.collection_id)
        next_no = (max((e.edition_no for e in eds), default=0) + 1) if eds else 1

        self._prefix = prefix
        self._title_var = tk.StringVar(value=edition.title if edition is not None else "")
        self._note_var = tk.StringVar(value=edition.note if edition is not None else "")
        self._ym_var = tk.StringVar(value=edition.period_month if edition is not None else "")
        self._no_var = tk.StringVar(
            value=(str(edition.edition_no) if (edition is not None and edition.edition_no > 0) else ("" if is_edit else str(next_no)))
        )
        self._banner_var = tk.StringVar(value=edition.banner_url if edition is not None else "")

        outer = tk.Frame(self, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        outer.pack(fill="both", expand=True)
        card = make_card(outer, padx=self._s(12), pady=self._s(10))
        card.pack(fill="both", expand=True, pady=(0, self._s(10)))

        default_note_preview = edition.default_note() if edition is not None else ""
        note_hint = (
            f"留空默认显示活动开启年月（当前：{default_note_preview}）"
            if default_note_preview
            else "留空默认显示活动开启年月（如 26年12月）"
        )
        fields = (
            ("活动名称：", self._title_var, "如：うおとら絵巻 / 风神灭战"),
            ("备注小字：", self._note_var, note_hint),
            ("开启月份：", self._ym_var, "如 2026-12（用于生成默认年月备注）"),
            ("期号：", self._no_var, "用于各期排序，如 180"),
            ("Banner URL：", self._banner_var, "选填，留空可待游戏内自动嗅探"),
        )
        first_entry: tk.Entry | None = None
        for idx, (lb, var, hint) in enumerate(fields):
            r = tk.Frame(card, bg=COLORS["card"])
            r.pack(fill="x", pady=(0, self._s(2)))
            tk.Label(r, text=lb, width=10, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
            ent = tk.Entry(r, textvariable=var, font=(FONT_UI, 9))
            style_entry(ent)
            ent.pack(side="left", fill="x", expand=True, ipady=self._s(3))
            if idx == 0:
                first_entry = ent
            tk.Label(
                card, text=f"    {hint}", bg=COLORS["card"], fg=COLORS["muted_dim"],
                font=(FONT_UI, 7), anchor="w",
            ).pack(fill="x", pady=(0, self._s(5)))

        bot = tk.Frame(outer, bg=COLORS["bg"])
        bot.pack(fill="x")
        ModernButton(
            bot, text="取消", command=self.destroy, variant="secondary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right", padx=(self._s(6), 0))
        ModernButton(
            bot, text="保存修改" if is_edit else "创建期次", command=self._save, variant="primary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right")
        place_window_near_parent(self, parent, width=self._s(470), height=self._s(365))
        self.deiconify()
        self.grab_set()
        if first_entry is not None:
            first_entry.focus_set()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _save(self) -> None:
        title = self._title_var.get().strip()
        if not title:
            messagebox.showwarning("提示", "请填写活动名称。", parent=self)
            return
        note = self._note_var.get().strip()
        ym = self._ym_var.get().strip()
        banner = self._banner_var.get().strip()
        raw_no = self._no_var.get().strip()
        try:
            no = max(0, int(raw_no)) if raw_no else 0
        except ValueError:
            no = self.edition.edition_no if self.edition is not None else 0

        if self.edition is not None:
            ed = self.raid_db.update_edition(
                self.edition.edition_id,
                title=title,
                note=note,
                period_month=ym,
                edition_no=no,
                banner_url=banner,
            )
        else:
            eff_no = no if no > 0 else 1
            eid = f"{self._prefix}{eff_no}"
            ed = self.raid_db.create_or_update_edition(
                self.collection.collection_id,
                eid,
                edition_no=eff_no,
                title=title,
                note=note,
                period_month=ym,
                banner_url=banner,
                title_locked=True,
            )
        cb = self._on_saved
        self.destroy()
        if ed is not None and cb is not None:
            cb(ed)


EditionCreateDialog = EditionEditDialog


class ArchiveQuestDialog(tk.Toplevel):
    """将未分类副本归档至指定合集/活动期次，或按 quest_id 手动向合集添加副本。"""

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        *,
        quest_id: str = "",
        preset_collection_id: str = "",
        preset_edition_id: str = "",
        scale: float = 1.0,
        on_saved: Callable[[RaidEntry], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.raid_db = raid_db
        self._scale = max(1.0, scale)
        self._on_saved = on_saved
        self._preset_qid = quest_id.strip()

        self.withdraw()
        self.title(f"归档副本 #{quest_id}" if quest_id else "向合集 / 活动添加副本")
        self.configure(bg=COLORS["bg"])
        self.resizable(False, False)
        self.transient(parent.winfo_toplevel())
        apply_dark_titlebar(self)

        self._qid_var = tk.StringVar(value=self._preset_qid)
        self._diff_var = tk.StringVar(value="")
        self._cname_var = tk.StringVar(value="")
        self._target_var = tk.StringVar(value="")
        self._target_map: dict[str, tuple[str, str]] = {}

        outer = tk.Frame(self, bg=COLORS["bg"], padx=self._s(14), pady=self._s(12))
        outer.pack(fill="both", expand=True)
        card = make_card(outer, padx=self._s(12), pady=self._s(10))
        card.pack(fill="both", expand=True, pady=(0, self._s(10)))

        # 目标下拉列表：扁平合集 + 全部已有活动期次
        options: list[str] = []
        default_opt = ""
        for c in raid_db.all_collections():
            if c.mode == "flat":
                lb = f"[自建合集] {c.name}"
                options.append(lb)
                self._target_map[lb] = (c.collection_id, "")
                if c.collection_id == preset_collection_id:
                    default_opt = lb
            else:
                for ed in raid_db.editions_for_collection(c.collection_id):
                    n_txt = ed.display_note()
                    lb = f"[活动期次] {c.name} · {ed.title}" + (f"（{n_txt}）" if n_txt else "")
                    options.append(lb)
                    self._target_map[lb] = (c.collection_id, ed.edition_id)
                    if ed.edition_id == preset_edition_id:
                        default_opt = lb
        if not default_opt and options:
            default_opt = options[0]
        self._target_var.set(default_opt)

        if not self._preset_qid:
            r0 = tk.Frame(card, bg=COLORS["card"])
            r0.pack(fill="x", pady=(0, self._s(6)))
            tk.Label(r0, text="quest_id：", width=10, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
            e0 = tk.Entry(r0, textvariable=self._qid_var, font=(FONT_MONO, 9))
            style_entry(e0)
            e0.pack(side="left", fill="x", expand=True, ipady=self._s(3))

            r1 = tk.Frame(card, bg=COLORS["card"])
            r1.pack(fill="x", pady=(0, self._s(6)))
            tk.Label(r1, text="副本名：", width=10, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
            e1 = tk.Entry(r1, textvariable=self._cname_var, font=(FONT_UI, 9))
            style_entry(e1)
            e1.pack(side="left", fill="x", expand=True, ipady=self._s(3))

        r2 = tk.Frame(card, bg=COLORS["card"])
        r2.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(r2, text="目标归属：", width=10, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
        ttk.Combobox(
            r2, textvariable=self._target_var, values=options,
            state="readonly", width=32, font=(FONT_UI, 8),
        ).pack(side="left", fill="x", expand=True)

        r3 = tk.Frame(card, bg=COLORS["card"])
        r3.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(r3, text="难度/标签：", width=10, anchor="w", bg=COLORS["card"], fg=COLORS["fg_sub"], font=(FONT_UI, 8)).pack(side="left")
        e3 = tk.Entry(r3, textvariable=self._diff_var, font=(FONT_UI, 9))
        style_entry(e3)
        e3.pack(side="left", fill="x", expand=True, ipady=self._s(3))

        tk.Label(
            card,
            text="例如：VH·门票 / HL / HELL·扫荡 / 次元星本（会在肝度统计气泡里一同展示）",
            bg=COLORS["card"], fg=COLORS["muted_dim"], font=(FONT_UI, 7), anchor="w",
        ).pack(fill="x")

        bot = tk.Frame(outer, bg=COLORS["bg"])
        bot.pack(fill="x")
        ModernButton(
            bot, text="取消", command=self.destroy, variant="secondary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right", padx=(self._s(6), 0))
        ModernButton(
            bot, text="确认归档", command=self._save, variant="primary",
            font=(FONT_UI, 8, "bold"), padx=self._s(12), pady=self._s(4), radius=self._s(6),
        ).pack(side="right")
        place_window_near_parent(self, parent, width=self._s(460), height=self._s(265))
        self.deiconify()
        self.grab_set()

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _save(self) -> None:
        qid = self._qid_var.get().strip()
        target = self._target_map.get(self._target_var.get())
        if not qid or target is None:
            return
        cid, eid = target
        updated = self.raid_db.archive_quest_to_collection(
            qid,
            collection_id=cid,
            edition_id=eid,
            difficulty_tag=self._diff_var.get().strip(),
            chapter_name=self._cname_var.get().strip(),
        )
        cb = self._on_saved
        self.destroy()
        if updated is not None and cb is not None:
            cb(updated)


# ==============================================================================
# 主面板：RaidCatalogPanel v2
# ==============================================================================

class RaidCatalogPanel(tk.Frame):
    """独立「副本目录」Tab 面板 v2。"""

    MAX_SEARCH_RESULTS = 80

    def __init__(
        self,
        parent: tk.Misc,
        raid_db: RaidCatalog,
        image_cache: ImageCache,
        config: ConfigStore,
        *,
        autohost: Any = None,
        scale: float = 1.0,
    ) -> None:
        super().__init__(
            parent,
            bg=COLORS["bg"],
            padx=max(1, int(round(12 * scale))),
            pady=max(1, int(round(10 * scale))),
        )
        self.raid_db = raid_db
        self.image_cache = image_cache
        self.config = config
        self.autohost = autohost
        self._scale = max(1.0, scale)

        self._destroyed = False
        self._photo_refs: dict[str, tk.PhotoImage] = {}
        self._search_after_id: str | None = None
        self._last_sig: tuple | None = None
        self._last_multi_sig: tuple | None = None
        self._last_coll_sig: tuple | None = None
        self._last_unclass_sig: tuple | None = None
        self._last_search_sig: tuple | None = None
        self._in_search_mode = False

        # 视图交互状态
        self._multi_open = bool(self.config.get("raid_catalog_multi_open", True))
        self._multi_tab = "high"
        self._expanded_group_id: str | None = None
        self._coll_level = 1  # 1=合集总览, 2=期次列表(或扁平合集副本), 3=具体期次副本
        self._selected_coll_id: str | None = None
        self._selected_edition_id: str | None = None
        self._show_hidden_event = False
        self._show_hidden_unclass = False
        self._unclass_open = False
        self._unclass_body_rendered = False
        self._search_var = tk.StringVar(value="")

        # 局部原地更新引用表（按分区维护，避免牵连整页重绘）
        self._group_tile_refs: dict[str, dict[str, object]] = {}
        self._active_drawer_slot: tk.Frame | None = None
        self._drawer_title_lbl: tk.Label | None = None
        self._hero_banner_lbl: tk.Label | None = None
        self._hero_banner_box: tk.Frame | None = None
        self._entry_card_refs: dict[str, dict[str, dict[str, object]]] = {
            "multi": {},
            "coll": {},
            "unclass": {},
            "search": {},
        }

        self._build_ui()
        self.bind("<Destroy>", self._on_destroy)
        self._search_var.trace_add("write", lambda *_: self._schedule_search_update())
        self.refresh(force=True)

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self._scale)))

    def _on_destroy(self, event=None) -> None:
        if event is None or event.widget == self:
            self._destroyed = True
            if self._search_after_id is not None:
                try:
                    self.after_cancel(self._search_after_id)
                except tk.TclError:
                    pass
                self._search_after_id = None
            self._photo_refs.clear()

    def _mk_btn(
        self,
        parent: tk.Misc,
        text: str,
        variant: str,
        cmd,
        *,
        padx: int = 8,
        pady: int = 3,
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
            radius=self._s(5),
        )

    def _build_ui(self) -> None:
        # ---- 1. 顶栏状态与全局搜索卡 ----
        top_card = make_card(self, padx=self._s(11), pady=self._s(9))
        top_card.pack(fill="x", pady=(0, self._s(8)))

        hdr = tk.Frame(top_card, bg=COLORS["card"])
        hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            hdr, text="副本目录", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 11, "bold"),
        ).pack(side="left")

        self.stats_lbl = tk.Label(
            hdr, text="", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), anchor="e",
        )
        self.stats_lbl.pack(side="right")

        self.hint_lbl = tk.Label(
            top_card,
            text="",
            bg=COLORS["card"], fg=COLORS["muted_dim"], font=(FONT_UI, 7), anchor="w",
        )
        self._search_row = tk.Frame(top_card, bg=COLORS["card"])
        srow = self._search_row
        srow.pack(fill="x")
        VectorIcon(srow, "search", size=self._s(13), fg=COLORS["muted"], bg=COLORS["card"]).pack(
            side="left", padx=(0, self._s(6))
        )
        self.search_entry = tk.Entry(srow, textvariable=self._search_var, font=(FONT_UI, 9))
        style_entry(self.search_entry)
        self.search_entry.pack(side="left", fill="x", expand=True, ipady=self._s(3), padx=(0, self._s(6)))
        self._mk_btn(srow, "清空", "ghost", lambda: self._search_var.set(""), padx=8, pady=2).pack(side="left")

        # ---- 2. 主滚动内容区（持久化四大容器骨架，交互仅局部刷新） ----
        self.sf = ScrollableFrame(self, bg=COLORS["bg"])
        self.sf.pack(fill="both", expand=True)
        inner = self.sf.inner

        # 搜索态容器（仅搜索词非空时 pack）
        self._search_host = tk.Frame(inner, bg=COLORS["bg"])

        # 常规浏览态容器（包含三个独立持久卡片，互不销毁）
        self._browse_host = tk.Frame(inner, bg=COLORS["bg"])
        self._browse_host.pack(fill="x")

        # Block 1：多人自发（持久可折叠头部 + 持久 Tab 条 + 局部瓷砖容器）
        self._multi_card = make_card(self._browse_host, padx=self._s(11), pady=self._s(9))
        self._multi_card.pack(fill="x", pady=(0, self._s(9)))

        m_hdr = tk.Frame(self._multi_card, bg=COLORS["card"], cursor="hand2")
        m_hdr.pack(fill="x")
        self._multi_arrow = tk.Label(
            m_hdr, text="▾" if self._multi_open else "▸", bg=COLORS["card"], fg=COLORS["accent_text"],
            font=(FONT_UI, 9, "bold"), cursor="hand2",
        )
        self._multi_arrow.pack(side="left", padx=(0, self._s(5)))
        self._multi_title_lbl = tk.Label(
            m_hdr, text="多人自发", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"), cursor="hand2",
        )
        self._multi_title_lbl.pack(side="left")
        self._multi_campaign_lbl = tk.Label(
            m_hdr, text="", bg=COLORS["card"], fg=COLORS["yellow_fg"],
            font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=0, cursor="hand2",
        )
        for w in (m_hdr, self._multi_arrow, self._multi_title_lbl, self._multi_campaign_lbl):
            w.bind("<Button-1>", self._toggle_multi_open)

        self._multi_content = tk.Frame(self._multi_card, bg=COLORS["card"])
        if self._multi_open:
            self._multi_content.pack(fill="x", pady=(self._s(7), 0))

        self._multi_spine_w = self._s(406)
        tab_holder = tk.Frame(self._multi_content, bg=COLORS["card"])
        tab_holder.pack(fill="x", pady=(0, self._s(7)))
        tab_box = tk.Frame(tab_holder, bg=COLORS["card"], width=self._multi_spine_w)
        tab_box.pack(anchor="center")
        self._multi_tab_bar = _GbfMultiTabBar(
            tab_box,
            active=self._multi_tab,
            scale=self._scale,
            on_select=self._on_multi_tab_select,
        )
        self._multi_tab_bar.pack(fill="x")

        self._multi_body = tk.Frame(self._multi_content, bg=COLORS["card"])
        self._multi_body.pack(fill="x")

        # Block 2：限时活动与合集（持久卡片壳 + 动作条 + 面包屑 + 局部内容区）
        self._coll_card = make_card(self._browse_host, padx=self._s(11), pady=self._s(9))
        self._coll_card.pack(fill="x", pady=(0, self._s(9)))

        c_hdr = tk.Frame(self._coll_card, bg=COLORS["card"])
        c_hdr.pack(fill="x", pady=(0, self._s(4)))
        tk.Label(
            c_hdr, text="限时活动与合集", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 10, "bold"),
        ).pack(side="left")
        self._coll_act_box = tk.Frame(c_hdr, bg=COLORS["card"])
        self._coll_act_box.pack(side="right")

        self._coll_bc = tk.Frame(self._coll_card, bg=COLORS["card"])
        self._coll_bc.pack(fill="x", pady=(0, self._s(7)))

        self._coll_body = tk.Frame(self._coll_card, bg=COLORS["card"])
        self._coll_body.pack(fill="x")

        # Block 3：未分类 / 杂项（持久头部 + 独立折叠内容区）
        self._unclass_card = make_card(self._browse_host, padx=self._s(11), pady=self._s(8))
        self._unclass_card.pack(fill="x", pady=(0, self._s(8)))

        u_hdr = tk.Frame(self._unclass_card, bg=COLORS["card"], cursor="hand2")
        u_hdr.pack(fill="x")
        self._unclass_arrow = tk.Label(
            u_hdr, text="▸", bg=COLORS["card"], fg=COLORS["accent_text"],
            font=(FONT_UI, 9, "bold"), cursor="hand2",
        )
        self._unclass_arrow.pack(side="left", padx=(0, self._s(5)))
        self._unclass_title_lbl = tk.Label(
            u_hdr, text="未分类 / 杂项 (0)", bg=COLORS["card"], fg=COLORS["fg"],
            font=(FONT_UI, 9, "bold"), cursor="hand2",
        )
        self._unclass_title_lbl.pack(side="left")
        self._unclass_hid_box = tk.Frame(u_hdr, bg=COLORS["card"])
        self._unclass_hid_box.pack(side="right")
        for w in (u_hdr, self._unclass_arrow, self._unclass_title_lbl):
            w.bind("<Button-1>", self._toggle_unclassified_open)

        self._unclass_body = tk.Frame(self._unclass_card, bg=COLORS["card"])

    # ---------------- read-only membership check ----------------

    def _build_membership_sets(self) -> tuple[list[str], list[dict]]:
        boss_list = [str(x).strip() for x in (self.config.get("boss_refresh_list", []) or []) if str(x).strip()]
        aj_list = [x for x in (self.config.get("autojoin_raid_configs", []) or []) if isinstance(x, dict)]
        return boss_list, aj_list

    def _autohost_qid_set(self) -> frozenset[str]:
        items = self.config.get("autohost_items", []) or []
        return frozenset(str(x.get("questId") or "") for x in items if isinstance(x, dict) and x.get("questId"))

    def _compute_sig(
        self,
        boss_list: list[str] | None = None,
        aj_list: list[dict] | None = None,
    ) -> tuple:
        if boss_list is None or aj_list is None:
            boss_list, aj_list = self._build_membership_sets()
        return (
            self.raid_db.version,
            self.raid_db.passive_capture_count,
            tuple(boss_list),
            tuple((str(c.get("name") or ""), str(c.get("questId") or ""), bool(c.get("enabled", True))) for c in aj_list),
            tuple(sorted(self._autohost_qid_set())),
        )

    def _sync_local_sig_and_stats(self) -> None:
        self._last_sig = self._compute_sig()
        self._update_stats_label()

    def _update_stats_label(self) -> None:
        all_entries = self.raid_db.all_entries(include_hidden=True)
        multi_cnt = sum(1 for e in all_entries if e.scope == "multi" and not e.hidden)
        ev_cnt = sum(1 for e in all_entries if e.scope == "event" and not e.hidden)
        un_cnt = sum(1 for e in all_entries if e.scope == "unclassified" and not e.hidden)
        colls_cnt = len(self.raid_db.all_collections())
        self.stats_lbl.configure(
            text=f"多人 {multi_cnt}  |  活动/合集 {colls_cnt}组·{ev_cnt}本  |  未分类 {un_cnt}"
        )
        c_state, c_txt = self.raid_db.campaign_status_summary()
        if c_txt:
            c_bg = "#261c06" if c_state == "active" else "#0a1d2e"
            c_fg = "#f5c451" if c_state == "active" else "#66c7ff"
            self._multi_campaign_lbl.configure(text=c_txt, bg=c_bg, fg=c_fg)
            if not self._multi_campaign_lbl.winfo_ismapped():
                self._multi_campaign_lbl.pack(side="right")
        elif self._multi_campaign_lbl.winfo_ismapped():
            self._multi_campaign_lbl.pack_forget()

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

    def _is_in_autohost(self, entry: RaidEntry) -> bool:
        return entry.quest_id in self._autohost_qid_set()

    def _get_effective_host_info(self, entry: RaidEntry) -> tuple[str, bool, str]:
        if self.autohost is not None:
            return self.autohost.get_effective_host_info(entry.quest_id)
        return entry.host_url, bool(entry.host_url_verified), str(entry.host_url_source or "")

    def _on_jump_to_quest(self, entry: RaidEntry) -> None:
        if self.autohost is None:
            self._show_hint("当前未连接自动自发模块，无法直跳选召页。", COLORS["red_fg"])
            return
        ok, msg = self.autohost.jump_to_host_url(entry.quest_id)
        self._show_hint(msg, COLORS["green_fg"] if ok else COLORS["red_fg"])

    def _show_hint(self, text: str, fg: str) -> None:
        self.hint_lbl.configure(text=text, fg=fg)
        if text and not self.hint_lbl.winfo_ismapped():
            try:
                self.hint_lbl.pack(fill="x", pady=(0, self._s(5)), before=self._search_row)
            except tk.TclError:
                self.hint_lbl.pack(fill="x", pady=(0, self._s(5)))

    def _toggle_autohost_item(self, entry: RaidEntry) -> None:
        exists = self._is_in_autohost(entry)
        if self.autohost is not None:
            if exists:
                self.autohost.remove_item(entry.quest_id)
                self._show_hint(f"已从自动自发清单移出：{entry.display_title}", COLORS["muted"])
                now_in = False
            else:
                self.autohost.add_item(entry.quest_id, name=entry.display_title)
                self._show_hint(f"已加入自动自发清单：{entry.display_title}", COLORS["green_fg"])
                now_in = True
        else:
            items = list(self.config.get("autohost_items", []) or [])
            if exists:
                items = [x for x in items if not (isinstance(x, dict) and str(x.get("questId") or "") == entry.quest_id)]
                self.config.set("autohost_items", items)
                self._show_hint(f"已从自动自发清单移出：{entry.display_title}", COLORS["muted"])
                now_in = False
            else:
                default_target = max(1, int(entry.daily_host_limit or 1))
                items.append({
                    "questId": entry.quest_id,
                    "name": entry.display_title,
                    "enabled": True,
                    "targetCount": default_target,
                    "skMode": "full",
                    "autoBackup": False,
                    "backupTurn": 0,
                    "backupHonor": 0,
                    "hostUrl": "",
                })
                self.config.set("autohost_items", items)
                self._show_hint(f"已加入自动自发清单：{entry.display_title}", COLORS["green_fg"])
                now_in = True
        self._sync_autohost_card_inplace(entry.quest_id, now_in)
        boss_list, aj_list = self._build_membership_sets()
        ah_qids = self._autohost_qid_set()
        self._last_multi_sig = self._multi_section_sig(boss_list, aj_list, ah_qids)
        self._last_coll_sig = self._coll_section_sig(boss_list, aj_list, ah_qids)
        self._last_unclass_sig = self._unclass_section_sig(boss_list, aj_list, ah_qids)
        self._last_sig = self._compute_sig(boss_list, aj_list)
        self._update_stats_label()

    def _sync_autohost_card_inplace(self, quest_id: str, in_ah: bool) -> None:
        """原地更新对应副本卡片的「自发」徽章与按钮，零重建、零闪烁。"""
        for bucket in self._entry_card_refs.values():
            ref = bucket.get(quest_id)
            if not ref:
                continue
            btn = ref.get("ah_btn")
            if isinstance(btn, ModernButton):
                try:
                    if btn.winfo_exists():
                        btn.configure(
                            text="移出自发" if in_ah else "+自发",
                            variant="danger_soft" if in_ah else "primary",
                        )
                except tk.TclError:
                    pass
            badge = ref.get("ah_badge")
            if isinstance(badge, tk.Label):
                try:
                    if badge.winfo_exists():
                        if in_ah:
                            if not badge.winfo_ismapped():
                                badge.pack(side="left", padx=(self._s(4), 0))
                        else:
                            if badge.winfo_ismapped():
                                badge.pack_forget()
                except tk.TclError:
                    pass

    # ---------------- image loading (strict native proportions, in-place backfill!) ----------------

    def _schedule_search_update(self) -> None:
        if self._destroyed:
            return
        if self._search_after_id is not None:
            try:
                self.after_cancel(self._search_after_id)
            except tk.TclError:
                pass
            self._search_after_id = None

        def _do() -> None:
            self._search_after_id = None
            if not self._destroyed:
                self._apply_search_mode()

        try:
            self._search_after_id = self.after(110, _do)
        except tk.TclError:
            pass

    def _load_photo_from_path(self, key: str, png_path) -> tk.PhotoImage | None:
        if png_path is None:
            return None
        full_key = f"{key}:{png_path.name}"
        if full_key in self._photo_refs:
            return self._photo_refs[full_key]
        try:
            photo = tk.PhotoImage(file=str(png_path))
            self._photo_refs[full_key] = photo
            return photo
        except tk.TclError:
            return None

    def _apply_async_photo(
        self,
        target_lbl: tk.Label,
        photo_key: str,
        png_path,
        *,
        center_place: bool = False,
    ) -> None:
        """单张图片下载就绪后仅原地回填对应 Label，绝不触发整页重绘。"""
        def _apply() -> None:
            if self._destroyed:
                return
            try:
                if not target_lbl.winfo_exists():
                    return
                photo = self._load_photo_from_path(photo_key, png_path)
                if photo is not None:
                    target_lbl.configure(image=photo, text="")
                    if center_place:
                        target_lbl.place_configure(x=0, relx=0.5, rely=0.5, anchor="center")
            except tk.TclError:
                pass

        try:
            self.after(0, _apply)
        except Exception:  # noqa: BLE001
            pass

    def _bind_entry_photo(self, entry: RaidEntry, target_lbl: tk.Label) -> tuple[int, int]:
        """严格优先使用游戏副本图 quest_thumb（1.43:1），仅在无副本图或拉取失败时回退 boss_img_id；异步原地回填。"""
        def _load_boss_fallback() -> None:
            if not entry.boss_img_id or self._destroyed:
                return
            sz = self._s(37)
            bk = f"b:{entry.quest_id}"
            bp = self.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(sz, sz),
                on_ready=lambda path, lbl=target_lbl, pk=bk: self._apply_async_photo(lbl, pk, path),
            )
            if bp is not None:
                self._apply_async_photo(target_lbl, bk, bp)

        if entry.quest_thumb:
            w, h = self._s(52), self._s(37)
            k = f"q:{entry.quest_id}"
            p = self.image_cache.get_quest_png(
                entry.quest_thumb,
                size=(w, h),
                on_ready=lambda path, lbl=target_lbl, pk=k: self._apply_async_photo(lbl, pk, path),
                on_fail=_load_boss_fallback if entry.boss_img_id else None,
            )
            photo = self._load_photo_from_path(k, p)
            if photo is not None:
                target_lbl.configure(image=photo, text="")
            return w, h
        if entry.boss_img_id:
            sz = self._s(38)
            k = f"b:{entry.quest_id}"
            p = self.image_cache.get_boss_png(
                entry.boss_img_id,
                size=(sz, sz),
                on_ready=lambda path, lbl=target_lbl, pk=k: self._apply_async_photo(lbl, pk, path),
            )
            photo = self._load_photo_from_path(k, p)
            if photo is not None:
                target_lbl.configure(image=photo, text="")
            return sz, sz
        return self._s(38), self._s(38)

    def _bind_group_photo(self, thumb_id: str, target_lbl: tk.Label, *, mini: bool = False) -> bool:
        if not thumb_id:
            return False
        sz = (self._s(50), self._s(28)) if mini else (self._s(122), self._s(68))
        k = f"g:{thumb_id}:{'m' if mini else 't'}"
        p = self.image_cache.get_group_png(
            thumb_id,
            size=sz,
            on_ready=lambda path, lbl=target_lbl, pk=k: self._apply_async_photo(lbl, pk, path),
        )
        photo = self._load_photo_from_path(k, p)
        if photo is not None:
            target_lbl.configure(image=photo, text="")
            return True
        return False

    def _bind_banner_photo(
        self,
        url: str,
        target_lbl: tk.Label,
        *,
        hero: bool = False,
        center_place: bool = False,
    ) -> bool:
        if not url:
            return False
        sz = (self._s(148), self._s(45)) if hero else (self._s(196), self._s(59))
        k = f"bn:{'h' if hero else 'g'}"
        p = self.image_cache.get_url_png(
            url,
            size=sz,
            on_ready=lambda path, lbl=target_lbl, pk=k, cp=center_place: self._apply_async_photo(
                lbl, pk, path, center_place=cp
            ),
        )
        photo = self._load_photo_from_path(k, p)
        if photo is not None:
            target_lbl.configure(image=photo, text="")
            if center_place:
                target_lbl.place_configure(x=0, relx=0.5, rely=0.5, anchor="center")
            return True
        return False

    # ---------------- refresh & selective section render ----------------

    def _multi_section_sig(self, boss_list: list[str], aj_list: list[dict], ah_qids: frozenset[str]) -> tuple:
        groups = self.raid_db.all_groups(self._multi_tab, active_only=True)
        g_sig = tuple(
            (
                g.group_id, g.group_thumb, g.user_note, g.is_new, g.order,
                g.campaign_half_ap, g.campaign_free_treasure, g.campaign_host_limit_up,
                g.campaign_max_limit, g.campaign_limit_delta,
                len(self.raid_db.entries_for_group(g.group_id, include_hidden=False)),
            )
            for g in groups
        )
        drawer_sig: tuple = ()
        if self._expanded_group_id:
            raids = self.raid_db.entries_for_group(self._expanded_group_id, include_hidden=False)
            drawer_sig = tuple(
                (
                    e.quest_id, e.display_title, e.primary_boss_name, e.quest_thumb, e.boss_img_id,
                    tuple(e.aliases), e.difficulty_tag,
                    bool(self._get_effective_host_info(e)[0]), e.hidden,
                    self._is_in_boss_refresh(e, boss_list),
                    self._is_in_autojoin(e, aj_list),
                    e.quest_id in ah_qids,
                )
                for e in raids
            )
        return (self._multi_tab, self._expanded_group_id, g_sig, drawer_sig)

    def _coll_section_sig(self, boss_list: list[str], aj_list: list[dict], ah_qids: frozenset[str]) -> tuple:
        colls = self.raid_db.all_collections()
        c_sig = tuple(
            (
                c.collection_id, c.name, c.mode, tuple(c.hash_prefixes), c.banner_url, c.auto_discovered,
                len(self.raid_db.editions_for_collection(c.collection_id)) if c.mode != "flat" else 0,
                len(self.raid_db.entries_for_collection(c.collection_id, include_hidden=False)),
            )
            for c in colls
        )
        detail_sig: tuple = ()
        if self._coll_level >= 2 and self._selected_coll_id:
            coll = self.raid_db.get_collection(self._selected_coll_id)
            if coll is not None:
                if coll.mode == "flat":
                    qs = self.raid_db.entries_for_collection(coll.collection_id, include_hidden=True)
                    detail_sig = (
                        "flat",
                        self._show_hidden_event,
                        tuple(
                            (
                                e.quest_id, e.display_title, e.primary_boss_name, e.quest_thumb, e.boss_img_id,
                                tuple(e.aliases), e.difficulty_tag,
                                bool(self._get_effective_host_info(e)[0]), e.hidden,
                                self._is_in_boss_refresh(e, boss_list),
                                self._is_in_autojoin(e, aj_list),
                                e.quest_id in ah_qids,
                            )
                            for e in qs
                        ),
                    )
                elif self._coll_level == 2:
                    eds = self.raid_db.editions_for_collection(coll.collection_id)
                    detail_sig = (
                        "eds",
                        tuple(
                            (
                                ed.edition_id, ed.title, ed.note, ed.display_note(), ed.edition_no, ed.banner_url,
                                ed.event_status, ed.battle_start_at, ed.battle_end_at, ed.period_text,
                            )
                            for ed in eds
                        ),
                    )
                elif self._coll_level == 3 and self._selected_edition_id:
                    ed = self.raid_db.get_edition(self._selected_edition_id)
                    qs = self.raid_db.entries_for_collection(coll.collection_id, edition_id=self._selected_edition_id, include_hidden=True)
                    detail_sig = (
                        "ed3",
                        self._show_hidden_event,
                        ed.title if ed else "",
                        ed.note if ed else "",
                        ed.display_note() if ed else "",
                        ed.banner_url if ed else "",
                        tuple(ed.candidate_banners) if ed else (),
                        ed.period_month if ed else "",
                        ed.event_status if ed else "",
                        ed.battle_start_at if ed else "",
                        ed.battle_end_at if ed else "",
                        ed.period_text if ed else "",
                        tuple(
                            (
                                e.quest_id, e.display_title, e.primary_boss_name, e.quest_thumb, e.boss_img_id,
                                tuple(e.aliases), e.difficulty_tag,
                                bool(self._get_effective_host_info(e)[0]), e.hidden,
                                self._is_in_boss_refresh(e, boss_list),
                                self._is_in_autojoin(e, aj_list),
                                e.quest_id in ah_qids,
                            )
                            for e in qs
                        ),
                    )
        return (self._coll_level, self._selected_coll_id, self._selected_edition_id, c_sig, detail_sig)

    def _unclass_section_sig(self, boss_list: list[str], aj_list: list[dict], ah_qids: frozenset[str]) -> tuple:
        all_un = self.raid_db.unclassified_entries(include_hidden=True)
        return (
            self._unclass_open,
            self._show_hidden_unclass,
            tuple(
                (
                    e.quest_id, e.display_title, e.primary_boss_name, e.quest_thumb, e.boss_img_id,
                    tuple(e.aliases), e.difficulty_tag,
                    bool(self._get_effective_host_info(e)[0]), e.hidden,
                    self._is_in_boss_refresh(e, boss_list),
                    self._is_in_autojoin(e, aj_list),
                    e.quest_id in ah_qids,
                )
                for e in all_un
            ),
        )

    def refresh(self, *, force: bool = False) -> None:
        if self._destroyed:
            return
        boss_list, aj_list = self._build_membership_sets()
        sig = self._compute_sig(boss_list, aj_list)
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig
        self._update_stats_label()
        self._render_changed_sections(boss_list, aj_list, force=force)

    def _apply_search_mode(self) -> None:
        boss_list, aj_list = self._build_membership_sets()
        query = self._search_var.get().strip()
        if query:
            if not self._in_search_mode:
                self._browse_host.pack_forget()
                self._search_host.pack(fill="x")
                self._in_search_mode = True
            self._render_search_results(query, boss_list, aj_list)
        else:
            if self._in_search_mode:
                self._search_host.pack_forget()
                self._browse_host.pack(fill="x")
                self._in_search_mode = False
                self._last_search_sig = None
            self._render_changed_sections(boss_list, aj_list, force=False)

    def _render_changed_sections(
        self,
        boss_list: list[str],
        aj_list: list[dict],
        *,
        force: bool = False,
    ) -> None:
        if self._destroyed:
            return
        query = self._search_var.get().strip()
        if query:
            if not self._in_search_mode:
                self._browse_host.pack_forget()
                self._search_host.pack(fill="x")
                self._in_search_mode = True
            self._render_search_results(query, boss_list, aj_list)
            return

        if self._in_search_mode:
            self._search_host.pack_forget()
            self._browse_host.pack(fill="x")
            self._in_search_mode = False
            self._last_search_sig = None

        ah_qids = self._autohost_qid_set()
        m_sig = self._multi_section_sig(boss_list, aj_list, ah_qids)
        if force or m_sig != self._last_multi_sig:
            self._last_multi_sig = m_sig
            self._render_multi_body(boss_list, aj_list)

        c_sig = self._coll_section_sig(boss_list, aj_list, ah_qids)
        if force or c_sig != self._last_coll_sig:
            self._last_coll_sig = c_sig
            self._render_collections_body(boss_list, aj_list)

        u_sig = self._unclass_section_sig(boss_list, aj_list, ah_qids)
        if force or u_sig != self._last_unclass_sig:
            self._last_unclass_sig = u_sig
            self._render_unclassified_section(boss_list, aj_list)

    def _render_all(self) -> None:
        """兼容旧入口：仅更新已变化的分区，不再粗暴销毁整页。"""
        boss_list, aj_list = self._build_membership_sets()
        self._render_changed_sections(boss_list, aj_list, force=True)

    # ---------------- Search Mode ----------------

    def _render_search_results(
        self,
        query: str,
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
        hits = self.raid_db.search(query, include_hidden=False)
        ah_qids = self._autohost_qid_set()
        s_sig = (
            query,
            tuple(
                (
                    e.quest_id, e.display_title, e.primary_boss_name, tuple(e.aliases),
                    bool(self._get_effective_host_info(e)[0]), e.quest_id in ah_qids,
                )
                for e in hits[: self.MAX_SEARCH_RESULTS]
            ),
        )
        if s_sig == self._last_search_sig:
            return
        self._last_search_sig = s_sig

        for w in self._search_host.winfo_children():
            w.destroy()
        self._entry_card_refs["search"].clear()

        card = make_card(self._search_host, padx=self._s(11), pady=self._s(9))
        card.pack(fill="x", pady=(0, self._s(8)))

        hdr = tk.Frame(card, bg=COLORS["card"])
        hdr.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(
            hdr, text=f"搜索结果（共 {len(hits)} 条，已自动过滤隐藏项）",
            bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"),
        ).pack(side="left")
        self._mk_btn(hdr, "返回目录", "ghost", lambda: self._search_var.set(""), padx=8, pady=2).pack(side="right")

        if not hits:
            tk.Label(
                card, text=f"未找到匹配「{query}」的副本。",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), pady=self._s(16),
            ).pack(fill="x")
            return

        for e in hits[: self.MAX_SEARCH_RESULTS]:
            ctx = self.raid_db.get_context_label(e)
            scope_badge = (
                ("多人", COLORS["blue_soft"], COLORS["blue_fg"])
                if e.scope == "multi"
                else (ctx or "活动", COLORS["yellow_soft"], COLORS["yellow_fg"])
                if e.scope == "event"
                else ("未分类", COLORS["card_alt"], COLORS["muted"])
            )
            self._render_entry_card(card, e, boss_list, aj_list, leading_badge=scope_badge, bucket="search")

    # ---------------- Block 1: Multi-Battles (3-col 1.79:1 tiles + in-place drawer slot) ----------------

    def _toggle_multi_open(self, _e=None) -> None:
        self._multi_open = not self._multi_open
        self._multi_arrow.configure(text="▾" if self._multi_open else "▸")
        if self._multi_open:
            if not self._multi_content.winfo_ismapped():
                self._multi_content.pack(fill="x", pady=(self._s(7), 0))
        else:
            if self._multi_content.winfo_ismapped():
                self._multi_content.pack_forget()
        self.config.set("raid_catalog_multi_open", self._multi_open)

    def _render_multi_body(
        self,
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
        self._multi_tab_bar.set_active(self._multi_tab)
        for w in self._multi_body.winfo_children():
            w.destroy()
        self._group_tile_refs.clear()
        self._entry_card_refs["multi"].clear()
        self._active_drawer_slot = None
        self._drawer_title_lbl = None

        groups = self.raid_db.all_groups(self._multi_tab, active_only=True)
        if not groups:
            tk.Label(
                self._multi_body,
                text="当前难度暂未捕获分区：在游戏内打开多人自发页（#quest/multi/0）切换到对应标签即自动收录。",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), pady=self._s(14),
            ).pack(fill="x")
            return

        for row_start in range(0, len(groups), 3):
            row_groups = groups[row_start : row_start + 3]
            expanded_grp: RaidGroup | None = None

            row_outer = tk.Frame(self._multi_body, bg=COLORS["card"])
            row_outer.pack(fill="x", pady=self._s(3))
            grid_frame = tk.Frame(row_outer, bg=COLORS["card"], width=self._multi_spine_w)
            grid_frame.pack(anchor="center")
            for c_idx in range(3):
                grid_frame.grid_columnconfigure(c_idx, minsize=self._s(132))

            drawer_slot = tk.Frame(self._multi_body, bg=COLORS["card"])

            for c_idx, g in enumerate(row_groups):
                raids = self.raid_db.entries_for_group(g.group_id, include_hidden=False)
                is_sel = self._expanded_group_id == g.group_id
                if is_sel:
                    expanded_grp = g
                self._render_group_tile(grid_frame, g, len(raids), is_sel, c_idx, row_outer, drawer_slot)

            if expanded_grp is not None:
                self._populate_drawer_slot(drawer_slot, row_outer, expanded_grp, boss_list, aj_list)

    def _on_multi_tab_select(self, cat: str) -> None:
        if cat == self._multi_tab:
            return
        self._multi_tab = cat
        groups = self.raid_db.all_groups(cat, active_only=True)
        if not any(g.group_id == self._expanded_group_id for g in groups):
            self._expanded_group_id = None
        boss_list, aj_list = self._build_membership_sets()
        self._last_multi_sig = self._multi_section_sig(boss_list, aj_list, self._autohost_qid_set())
        self._render_multi_body(boss_list, aj_list)

    def _toggle_group_expand(self, gid: str) -> None:
        """原地切换分区抽屉：仅变更选中边框与抽屉内容，零销毁瓷砖与其他区块。"""
        prev_gid = self._expanded_group_id
        if prev_gid == gid:
            self._expanded_group_id = None
            new_gid = None
        else:
            self._expanded_group_id = gid
            new_gid = gid
            self.raid_db.mark_group_seen(gid)
            self._sync_local_sig_and_stats()

        # 1. 取消旧选中瓷砖高亮并收起旧抽屉
        if prev_gid and prev_gid in self._group_tile_refs:
            old_ref = self._group_tile_refs[prev_gid]
            old_tile = old_ref.get("tile")
            if isinstance(old_tile, tk.Frame) and old_tile.winfo_exists():
                old_tile.configure(highlightthickness=1, highlightbackground=COLORS["border"])
        if self._active_drawer_slot is not None:
            try:
                if self._active_drawer_slot.winfo_exists():
                    for w in self._active_drawer_slot.winfo_children():
                        w.destroy()
                    self._active_drawer_slot.pack_forget()
            except tk.TclError:
                pass
            self._active_drawer_slot = None
            self._drawer_title_lbl = None
            self._entry_card_refs["multi"].clear()

        # 2. 展开新选中分区抽屉
        boss_list, aj_list = self._build_membership_sets()
        if new_gid and new_gid in self._group_tile_refs:
            ref = self._group_tile_refs[new_gid]
            tile = ref.get("tile")
            if isinstance(tile, tk.Frame) and tile.winfo_exists():
                tile.configure(highlightthickness=2, highlightbackground=COLORS["accent"])
            new_lbl = ref.get("new_lbl")
            if isinstance(new_lbl, tk.Label) and new_lbl.winfo_exists():
                new_lbl.destroy()
                ref["new_lbl"] = None
            grp = self.raid_db.get_group(new_gid)
            row_outer = ref.get("row_outer")
            drawer_slot = ref.get("drawer_slot")
            if grp is not None and isinstance(row_outer, tk.Frame) and isinstance(drawer_slot, tk.Frame):
                self._populate_drawer_slot(drawer_slot, row_outer, grp, boss_list, aj_list)

        self._last_multi_sig = self._multi_section_sig(boss_list, aj_list, self._autohost_qid_set())

    def _populate_drawer_slot(
        self,
        drawer_slot: tk.Frame,
        row_outer: tk.Frame,
        g: RaidGroup,
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
        for w in drawer_slot.winfo_children():
            w.destroy()
        self._entry_card_refs["multi"].clear()
        self._render_group_drawer(drawer_slot, g, boss_list, aj_list)
        drawer_slot.pack(fill="x", pady=(self._s(2), self._s(6)), after=row_outer)
        self._active_drawer_slot = drawer_slot

    def _render_group_tile(
        self,
        parent: tk.Misc,
        g: RaidGroup,
        raid_count: int,
        is_selected: bool,
        col_idx: int,
        row_outer: tk.Frame,
        drawer_slot: tk.Frame,
    ) -> None:
        bd = COLORS["accent"] if is_selected else COLORS["border"]
        tile = tk.Frame(
            parent,
            bg=COLORS["surface"],
            highlightthickness=2 if is_selected else 1,
            highlightbackground=bd,
            cursor="hand2",
        )
        tile.grid(row=0, column=col_idx, padx=self._s(3), sticky="nsew")

        # 图像区：严格 122x68（1.79:1 原图比例，零裁切）
        img_box = tk.Frame(tile, bg="#0d1017", width=self._s(124), height=self._s(68), cursor="hand2")
        img_box.pack(fill="x")
        img_box.pack_propagate(False)

        img_lbl = tk.Label(
            img_box,
            text=g.group_thumb or f"#{g.group_id}",
            bg="#0d1017", fg=COLORS["muted"], font=(FONT_MONO, 7), cursor="hand2",
        )
        img_lbl.place(relx=0.5, rely=0.5, anchor="center")
        self._bind_group_photo(g.group_thumb, img_lbl, mini=False)

        # 右上角副本数角标
        cnt_lbl = tk.Label(
            img_box,
            text=str(raid_count),
            bg="#050608",
            fg=COLORS["fg"] if raid_count > 0 else COLORS["muted"],
            font=(FONT_MONO, 7, "bold"),
            padx=self._s(4),
            pady=0,
            cursor="hand2",
        )
        cnt_lbl.place(relx=1.0, x=-self._s(3), y=self._s(3), anchor="ne")

        if g.is_new:
            new_lbl = tk.Label(
                img_box, text="NEW", bg=COLORS["accent"], fg=COLORS["accent_fg"],
                font=(FONT_MONO, 6, "bold"), padx=self._s(3), pady=0, cursor="hand2",
            )
            new_lbl.place(x=self._s(3), y=self._s(3), anchor="nw")
        else:
            new_lbl = None

        # 左下角减半活动提醒角标（AP半减 / 免门票 / 自发次数提升）
        camp_specs: list[tuple[str, str, str]] = []
        if g.campaign_half_ap:
            camp_specs.append(("半减", "#261c06", "#f5c451"))
        if g.campaign_free_treasure:
            camp_specs.append(("免门票", "#08221b", "#4ec7a5"))
        if g.campaign_host_limit_up:
            if g.campaign_max_limit > 0:
                lim_txt = f"×{g.campaign_max_limit}"
            elif g.campaign_limit_delta > 0:
                lim_txt = f"+{g.campaign_limit_delta}"
            else:
                lim_txt = "次数↑"
            camp_specs.append((lim_txt, "#0a1d2e", "#66c7ff"))

        camp_widgets: list[tk.Widget] = []
        if camp_specs:
            camp_bar = tk.Frame(img_box, bg="#050608", cursor="hand2")
            camp_bar.place(x=self._s(3), rely=1.0, y=-self._s(3), anchor="sw")
            camp_widgets.append(camp_bar)
            for idx_c, (c_txt, c_bg, c_fg) in enumerate(camp_specs):
                c_lbl = tk.Label(
                    camp_bar,
                    text=c_txt,
                    bg=c_bg,
                    fg=c_fg,
                    font=(FONT_UI, 6, "bold"),
                    padx=self._s(3),
                    pady=0,
                    cursor="hand2",
                )
                c_lbl.pack(side="left", padx=(0 if idx_c == 0 else self._s(2), 0))
                camp_widgets.append(c_lbl)

        # 下方个人分区备注条 + 编辑按钮
        note_bar = tk.Frame(tile, bg=COLORS["card_alt"], padx=self._s(4), pady=self._s(2))
        note_bar.pack(fill="x")
        note_txt = g.user_note if g.user_note else "添加备注…"
        note_fg = COLORS["fg"] if g.user_note else COLORS["muted_dim"]
        note_lbl = tk.Label(
            note_bar,
            text=note_txt,
            bg=COLORS["card_alt"],
            fg=note_fg,
            font=(FONT_UI, 8, "bold" if g.user_note else "normal"),
            anchor="w",
            width=12,
            cursor="hand2",
        )
        note_lbl.pack(side="left", fill="x", expand=True)

        edit_lbl = tk.Label(
            note_bar,
            text="改",
            bg=COLORS["surface"],
            fg=COLORS["muted"],
            font=(FONT_UI, 7),
            padx=self._s(4),
            pady=0,
            cursor="hand2",
        )
        edit_lbl.pack(side="right", padx=(self._s(2), 0))
        edit_lbl.bind("<Button-1>", lambda _e, grp_id=g.group_id: self._open_group_note_dialog_by_id(grp_id))
        edit_lbl.bind("<Enter>", lambda _e, w=edit_lbl: w.configure(fg=COLORS["accent_text"]))
        edit_lbl.bind("<Leave>", lambda _e, w=edit_lbl: w.configure(fg=COLORS["muted"]))

        for w in (tile, img_box, img_lbl, cnt_lbl, note_bar, note_lbl, *([new_lbl] if new_lbl else []), *camp_widgets):
            w.bind("<Button-1>", lambda _e, k=g.group_id: self._toggle_group_expand(k))

        self._group_tile_refs[g.group_id] = {
            "tile": tile,
            "note_lbl": note_lbl,
            "new_lbl": new_lbl,
            "cnt_lbl": cnt_lbl,
            "camp_badges": tuple(x[0] for x in camp_specs),
            "row_outer": row_outer,
            "drawer_slot": drawer_slot,
        }

    def _render_group_drawer(
        self,
        parent: tk.Misc,
        g: RaidGroup,
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
        raids = self.raid_db.entries_for_group(g.group_id, include_hidden=False)
        drawer = tk.Frame(
            parent,
            bg="#0d1016",
            padx=self._s(10),
            pady=self._s(8),
            highlightthickness=1,
            highlightbackground=COLORS["accent_border"],
        )
        drawer.pack(fill="x")

        dhdr = tk.Frame(drawer, bg="#0d1016")
        dhdr.pack(fill="x", pady=(0, self._s(6)))

        if g.group_thumb:
            mini_lbl = tk.Label(dhdr, bg="#0d1016")
            if self._bind_group_photo(g.group_thumb, mini_lbl, mini=True):
                mini_lbl.pack(side="left", padx=(0, self._s(8)))
            else:
                mini_lbl.pack(side="left", padx=(0, self._s(8)))

        title = g.user_note if g.user_note else f"分区 #{g.group_id}"
        self._drawer_title_lbl = tk.Label(
            dhdr, text=title,
            bg="#0d1016", fg=COLORS["fg"], font=(FONT_UI, 9, "bold"),
        )
        self._drawer_title_lbl.pack(side="left")

        self._mk_btn(dhdr, "收起", "ghost", lambda k=g.group_id: self._toggle_group_expand(k), padx=7, pady=2).pack(
            side="right"
        )
        self._mk_btn(dhdr, "改分区备注", "teal", lambda grp_id=g.group_id: self._open_group_note_dialog_by_id(grp_id), padx=8, pady=2).pack(
            side="right", padx=(0, self._s(5))
        )

        if not raids:
            tk.Label(
                drawer,
                text="该分区暂未收录副本 — 在游戏多人自发页点击对应分区图标即可自动被动收录。",
                bg="#0d1016", fg=COLORS["muted"], font=(FONT_UI, 8), pady=self._s(10),
            ).pack(fill="x")
            return

        for e in raids:
            self._render_entry_card(drawer, e, boss_list, aj_list, bucket="multi")

    # ---------------- Block 2: Unified Limited-Time Events & Custom Collections ----------------

    def _render_collections_body(
        self,
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
        for w in self._coll_act_box.winfo_children():
            w.destroy()
        for w in self._coll_bc.winfo_children():
            w.destroy()
        for w in self._coll_body.winfo_children():
            w.destroy()
        self._entry_card_refs["coll"].clear()
        self._hero_banner_lbl = None
        self._hero_banner_box = None

        act_box = self._coll_act_box
        bc = self._coll_bc
        body = self._coll_body

        if self._coll_level == 1:
            if bc.winfo_ismapped():
                bc.pack_forget()
            self._mk_btn(act_box, "+ 新建活动/合集", "teal", lambda: self._open_collection_dialog(None), padx=8, pady=2).pack(side="right")
            self._render_collections_overview(body)
            return

        coll = self.raid_db.get_collection(self._selected_coll_id or "")
        if coll is None:
            self._coll_level = 1
            self._selected_coll_id = None
            self._selected_edition_id = None
            if bc.winfo_ismapped():
                bc.pack_forget()
            self._mk_btn(act_box, "+ 新建活动/合集", "teal", lambda: self._open_collection_dialog(None), padx=8, pady=2).pack(side="right")
            self._render_collections_overview(body)
            return

        if not bc.winfo_ismapped():
            bc.pack(fill="x", pady=(0, self._s(7)), before=body)

        # 扁平自建合集（模式 B：二级直接展示副本，例如特殊星本合集）
        if coll.mode == "flat":
            self._add_crumb_link(bc, "活动与合集", lambda: self._go_coll_level(1))
            tk.Label(bc, text=" / ", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
            tk.Label(bc, text=f"{coll.name}（自建合集）", bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 8, "bold")).pack(side="left")

            all_q = self.raid_db.entries_for_collection(coll.collection_id, include_hidden=True)
            hid_cnt = sum(1 for q in all_q if q.hidden)

            self._mk_btn(act_box, "设置合集", "ghost", lambda c=coll: self._open_collection_dialog(c), padx=7, pady=2).pack(side="right")
            self._mk_btn(act_box, "+ 添加副本", "teal", lambda c=coll: self._open_archive_dialog(preset_coll=c.collection_id), padx=7, pady=2).pack(side="right", padx=(0, self._s(4)))
            if hid_cnt > 0:
                self._mk_btn(
                    act_box,
                    "收起隐藏" if self._show_hidden_event else f"已隐藏 ({hid_cnt})",
                    "primary" if self._show_hidden_event else "ghost",
                    self._toggle_show_hidden_event,
                    padx=7, pady=2,
                ).pack(side="right", padx=(0, self._s(4)))
            self._mk_btn(act_box, "← 返回", "secondary", lambda: self._go_coll_level(1), padx=7, pady=2).pack(side="right", padx=(0, self._s(4)))

            shown = all_q if self._show_hidden_event else [q for q in all_q if not q.hidden]
            if not shown:
                tk.Label(
                    body, text="该合集暂无未隐藏副本：可点右上角「+ 添加副本」或从下方「未分类」一键归档。",
                    bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), pady=self._s(12),
                ).pack(fill="x")
            else:
                for e in shown:
                    self._render_entry_card(body, e, boss_list, aj_list, allow_hide=True, bucket="coll")
            return

        # 周期活动 Level 2：历期 Banner 列表
        if self._coll_level == 2:
            self._add_crumb_link(bc, "活动与合集", lambda: self._go_coll_level(1))
            tk.Label(bc, text=" / ", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
            tk.Label(bc, text=coll.name, bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 8, "bold")).pack(side="left")

            self._mk_btn(
                act_box,
                "编辑/合并" if coll.auto_discovered else "编辑模板",
                "ghost",
                lambda c=coll: self._open_collection_dialog(c),
                padx=7, pady=2,
            ).pack(side="right")
            self._mk_btn(act_box, "+ 新建期次", "teal", lambda c=coll: self._open_edition_create_dialog(c), padx=7, pady=2).pack(side="right", padx=(0, self._s(4)))
            self._mk_btn(act_box, "← 返回", "secondary", lambda: self._go_coll_level(1), padx=7, pady=2).pack(side="right", padx=(0, self._s(4)))

            eds = self.raid_db.editions_for_collection(coll.collection_id)
            if not eds:
                p_txt = ", ".join(f"#event/{p}*" for p in coll.hash_prefixes) if coll.hash_prefixes else "未绑定前缀"
                tk.Label(
                    body,
                    text=f"预留模板（监听：{p_txt}）\n活动开放并进入活动页后会自动嗅探 Banner 并建档；若前缀不一致，点右上角「编辑模板」改前缀或直接删除。",
                    bg=COLORS["surface"], fg=COLORS["muted"], font=(FONT_UI, 8),
                    pady=self._s(14), padx=self._s(10),
                ).pack(fill="x")
                return

            self._render_editions_grid(body, coll, eds)
            return

        # 周期活动 Level 3：当期副本列表
        ed = self.raid_db.get_edition(self._selected_edition_id or "")
        if ed is None:
            self._coll_level = 2
            self._render_collections_body(boss_list, aj_list)
            return

        self._add_crumb_link(bc, "活动与合集", lambda: self._go_coll_level(1))
        tk.Label(bc, text=" / ", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        self._add_crumb_link(bc, coll.name, lambda cid=coll.collection_id: self._go_coll_level(2, cid))
        tk.Label(bc, text=" / ", bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8)).pack(side="left")
        tk.Label(bc, text=ed.title, bg=COLORS["card"], fg=COLORS["fg"], font=(FONT_UI, 8, "bold")).pack(side="left")

        all_q = self.raid_db.entries_for_collection(coll.collection_id, edition_id=ed.edition_id, include_hidden=True)
        hid_cnt = sum(1 for q in all_q if q.hidden)

        self._mk_btn(
            act_box, "+ 添加副本", "teal",
            lambda c=coll.collection_id, e_id=ed.edition_id: self._open_archive_dialog(preset_coll=c, preset_ed=e_id),
            padx=7, pady=2,
        ).pack(side="right")
        self._mk_btn(
            act_box, "编辑期次", "ghost",
            lambda c=coll, edition=ed: self._open_edition_edit_dialog(c, edition),
            padx=7, pady=2,
        ).pack(side="right", padx=(0, self._s(4)))
        if len(ed.candidate_banners) >= 2:
            self._mk_btn(act_box, "换Banner", "ghost", lambda e_id=ed.edition_id: self._cycle_banner(e_id), padx=7, pady=2).pack(side="right", padx=(0, self._s(4)))
        is_ed_ended = ed.is_battle_ended()
        self._mk_btn(
            act_box,
            "标为进行中" if is_ed_ended else "标为已结束",
            "ghost",
            lambda e_id=ed.edition_id, target=("active" if is_ed_ended else "ended"): self._toggle_edition_ended(e_id, target),
            padx=7, pady=2,
        ).pack(side="right", padx=(0, self._s(4)))
        if hid_cnt > 0:
            self._mk_btn(
                act_box,
                "收起隐藏" if self._show_hidden_event else f"已隐藏 ({hid_cnt})",
                "primary" if self._show_hidden_event else "ghost",
                self._toggle_show_hidden_event,
                padx=7, pady=2,
            ).pack(side="right", padx=(0, self._s(4)))
        self._mk_btn(act_box, "← 各期", "secondary", lambda cid=coll.collection_id: self._go_coll_level(2, cid), padx=7, pady=2).pack(side="right", padx=(0, self._s(4)))

        # 期次摘要条
        hero = tk.Frame(
            body, bg=COLORS["surface"], padx=self._s(9), pady=self._s(7),
            highlightthickness=1, highlightbackground=COLORS["border_strong"],
        )
        hero.pack(fill="x", pady=(0, self._s(7)))
        if ed.banner_url:
            hbox = tk.Frame(hero, bg=COLORS["surface"], width=self._s(148), height=self._s(45))
            hbox.pack(side="left", padx=(0, self._s(10)))
            hbox.pack_propagate(False)
            hlbl = tk.Label(hbox, bg=COLORS["surface"])
            hlbl.place(relx=0.5, rely=0.5, anchor="center")
            self._bind_banner_photo(ed.banner_url, hlbl, hero=True)
            self._hero_banner_box = hbox
            self._hero_banner_lbl = hlbl
        hinfo = tk.Frame(hero, bg=COLORS["surface"])
        hinfo.pack(side="left", fill="x", expand=True)
        tk.Label(hinfo, text=ed.title, bg=COLORS["surface"], fg=COLORS["fg"], font=(FONT_UI, 9, "bold"), anchor="w").pack(fill="x")
        note_s = ed.display_note()
        p_disp = ed.period_display()
        sub_parts = [p for p in (note_s, p_disp) if p]
        if sub_parts:
            tk.Label(
                hinfo,
                text="  ·  ".join(sub_parts),
                bg=COLORS["surface"], fg=COLORS["red_fg"] if is_ed_ended else COLORS["muted"], font=(FONT_UI, 7), anchor="w",
            ).pack(fill="x", pady=(1, 0))

        shown = all_q if self._show_hidden_event else [q for q in all_q if not q.hidden]
        if not shown:
            tk.Label(
                body, text="本期暂无未隐藏副本：进入游戏活动页挑本将自动收录，或点「+ 添加副本」手动补充。",
                bg=COLORS["card"], fg=COLORS["muted"], font=(FONT_UI, 8), pady=self._s(10),
            ).pack(fill="x")
            return

        for e in shown:
            self._render_entry_card(body, e, boss_list, aj_list, allow_hide=True, bucket="coll")

    def _add_crumb_link(self, parent: tk.Misc, text: str, cmd: Callable[[], None]) -> None:
        lbl = tk.Label(
            parent, text=text, bg=COLORS["card"], fg=COLORS["accent_text"],
            font=(FONT_UI, 8, "bold"), cursor="hand2",
        )
        lbl.pack(side="left")
        lbl.bind("<Button-1>", lambda _e: cmd())

    def _go_coll_level(self, level: int, coll_id: str | None = None, ed_id: str | None = None) -> None:
        self._coll_level = level
        self._selected_coll_id = coll_id
        self._selected_edition_id = ed_id
        self._show_hidden_event = False
        boss_list, aj_list = self._build_membership_sets()
        self._last_coll_sig = self._coll_section_sig(boss_list, aj_list, self._autohost_qid_set())
        self._render_collections_body(boss_list, aj_list)

    def _toggle_show_hidden_event(self) -> None:
        self._show_hidden_event = not self._show_hidden_event
        boss_list, aj_list = self._build_membership_sets()
        self._last_coll_sig = self._coll_section_sig(boss_list, aj_list, self._autohost_qid_set())
        self._render_collections_body(boss_list, aj_list)

    def _toggle_edition_ended(self, edition_id: str, target_status: str) -> None:
        self.raid_db.set_edition_status(edition_id, target_status, reason="手动切换")
        self._sync_local_sig_and_stats()
        boss_list, aj_list = self._build_membership_sets()
        self._last_coll_sig = self._coll_section_sig(boss_list, aj_list, self._autohost_qid_set())
        self._render_collections_body(boss_list, aj_list)

    def _cycle_banner(self, edition_id: str) -> None:
        new_url = self.raid_db.cycle_edition_banner(edition_id)
        self._sync_local_sig_and_stats()
        boss_list, aj_list = self._build_membership_sets()
        self._last_coll_sig = self._coll_section_sig(boss_list, aj_list, self._autohost_qid_set())
        if new_url and self._hero_banner_lbl is not None and self._hero_banner_lbl.winfo_exists():
            self._bind_banner_photo(new_url, self._hero_banner_lbl, hero=True)
        else:
            self._render_collections_body(boss_list, aj_list)

    def _render_collections_overview(self, parent: tk.Misc) -> None:
        colls = self.raid_db.all_collections()
        grid_holder = tk.Frame(parent, bg=COLORS["card"])
        grid_holder.pack(fill="x")
        grid = tk.Frame(grid_holder, bg=COLORS["card"], width=self._s(426))
        grid.pack(anchor="center")
        for c_idx in range(2):
            grid.grid_columnconfigure(c_idx, minsize=self._s(208))

        for idx, c in enumerate(colls):
            r, col = divmod(idx, 2)
            is_flat = c.mode == "flat"
            eds = [] if is_flat else self.raid_db.editions_for_collection(c.collection_id)
            vis_q = len(self.raid_db.entries_for_collection(c.collection_id, include_hidden=False))
            is_empty = (not is_flat) and (len(eds) == 0)

            bd = COLORS["yellow"] if c.auto_discovered else COLORS["border"]
            tile = tk.Frame(
                grid, bg=COLORS["surface"], highlightthickness=1, highlightbackground=bd, cursor="hand2"
            )
            tile.grid(row=r, column=col, padx=self._s(4), pady=self._s(4), sticky="nsew")

            # Banner 图像区：精确 196x59（3.3:1）
            vis_bg = "#12212b" if (is_flat and not c.banner_url) else "#0e121a"
            vis = tk.Frame(tile, bg=vis_bg, width=self._s(198), height=self._s(60), cursor="hand2")
            vis.pack(fill="x")
            vis.pack_propagate(False)

            route_txt = ", ".join(f"#event/{p}*" for p in c.hash_prefixes) if c.hash_prefixes else "自建合集（不绑路由）"
            v_lbl = tk.Label(
                vis,
                text=f"{c.name}\n{route_txt}",
                bg=vis_bg, fg=COLORS["fg_sub"], font=(FONT_UI, 8, "bold"),
                justify="left", cursor="hand2",
            )
            v_lbl.place(x=self._s(8), rely=0.5, anchor="w")
            if c.banner_url:
                self._bind_banner_photo(c.banner_url, v_lbl, hero=False, center_place=True)

            # 左上角状态胶囊
            if c.auto_discovered:
                b_txt, b_fg = "新发现·待整理", COLORS["yellow_fg"]
            elif is_flat:
                b_txt, b_fg = f"自建·{vis_q}本", COLORS["cyan_fg"]
            elif is_empty:
                b_txt, b_fg = "预留模板", COLORS["muted"]
            else:
                b_txt, b_fg = f"{len(eds)}期·{vis_q}本", COLORS["accent_text"]
            badge = tk.Label(
                vis, text=b_txt, bg="#050608", fg=b_fg,
                font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=0, cursor="hand2",
            )
            badge.place(x=self._s(4), y=self._s(4), anchor="nw")

            # 底部信息栏 + 编辑按钮
            foot = tk.Frame(tile, bg=COLORS["card_alt"], padx=self._s(6), pady=self._s(4), cursor="hand2")
            foot.pack(fill="x")
            name_lbl = tk.Label(
                foot, text=c.name, bg=COLORS["card_alt"], fg=COLORS["fg"],
                font=(FONT_UI, 8, "bold"), anchor="w", cursor="hand2",
            )
            name_lbl.pack(side="left", fill="x", expand=True)

            edit_lbl = tk.Label(
                foot, text="编", bg=COLORS["surface"], fg=COLORS["muted"],
                font=(FONT_UI, 7), padx=self._s(5), pady=0, cursor="hand2",
            )
            edit_lbl.pack(side="right")
            edit_lbl.bind("<Button-1>", lambda _e, coll=c: self._open_collection_dialog(coll))
            edit_lbl.bind("<Enter>", lambda _e, w=edit_lbl: w.configure(fg=COLORS["accent_text"]))
            edit_lbl.bind("<Leave>", lambda _e, w=edit_lbl: w.configure(fg=COLORS["muted"]))

            for w in (tile, vis, v_lbl, badge, foot, name_lbl):
                w.bind("<Button-1>", lambda _e, cid=c.collection_id: self._go_coll_level(2, cid))

    def _render_editions_grid(self, parent: tk.Misc, coll: RaidCollection, eds: list[EventEdition]) -> None:
        grid_holder = tk.Frame(parent, bg=COLORS["card"])
        grid_holder.pack(fill="x")
        grid = tk.Frame(grid_holder, bg=COLORS["card"], width=self._s(426))
        grid.pack(anchor="center")
        for c_idx in range(2):
            grid.grid_columnconfigure(c_idx, minsize=self._s(208))

        for idx, ed in enumerate(eds):
            r, col = divmod(idx, 2)
            note_s = ed.display_note()

            tile = tk.Frame(
                grid, bg=COLORS["surface"], highlightthickness=1,
                highlightbackground=COLORS["border"], cursor="hand2",
            )
            tile.grid(row=r, column=col, padx=self._s(4), pady=self._s(4), sticky="nsew")

            vis = tk.Frame(tile, bg="#0e121a", width=self._s(198), height=self._s(60), cursor="hand2")
            vis.pack(fill="x")
            vis.pack_propagate(False)
            fallback_txt = f"{ed.title}\n（{note_s}）" if note_s else ed.title
            v_lbl = tk.Label(
                vis, text=fallback_txt,
                bg="#0e121a", fg=COLORS["fg_sub"], font=(FONT_UI, 8, "bold"),
                justify="left", cursor="hand2",
            )
            v_lbl.place(x=self._s(8), rely=0.5, anchor="w")
            if ed.banner_url:
                self._bind_banner_photo(ed.banner_url, v_lbl, hero=False, center_place=True)

            st_badge = None
            if ed.is_battle_ended():
                st_badge = tk.Label(
                    vis, text="已结束", bg="#050608", fg=COLORS["red_fg"],
                    font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=0, cursor="hand2",
                )
                st_badge.place(relx=1.0, x=-self._s(4), y=self._s(4), anchor="ne")
            elif ed.event_status == "active" or ed.battle_end_at:
                st_badge = tk.Label(
                    vis, text="进行中", bg="#050608", fg=COLORS["green_fg"],
                    font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=0, cursor="hand2",
                )
                st_badge.place(relx=1.0, x=-self._s(4), y=self._s(4), anchor="ne")

            foot = tk.Frame(tile, bg=COLORS["card_alt"], padx=self._s(6), pady=self._s(4), cursor="hand2")
            foot.pack(fill="x")
            foot_top = tk.Frame(foot, bg=COLORS["card_alt"], cursor="hand2")
            foot_top.pack(fill="x")
            edit_lbl = tk.Label(
                foot_top, text="编", bg=COLORS["surface"], fg=COLORS["muted"],
                font=(FONT_UI, 7), padx=self._s(5), pady=0, cursor="hand2",
            )
            edit_lbl.pack(side="right", padx=(self._s(4), 0))
            edit_lbl.bind("<Button-1>", lambda _e, c=coll, edition=ed: self._open_edition_edit_dialog(c, edition))
            edit_lbl.bind("<Enter>", lambda _e, w=edit_lbl: w.configure(fg=COLORS["accent_text"]))
            edit_lbl.bind("<Leave>", lambda _e, w=edit_lbl: w.configure(fg=COLORS["muted"]))

            t_lbl = tk.Label(
                foot_top, text=ed.title, bg=COLORS["card_alt"], fg=COLORS["fg"],
                font=(FONT_UI, 8, "bold"), anchor="w", cursor="hand2",
            )
            t_lbl.pack(side="left", fill="x", expand=True)

            note_lbl = None
            if note_s:
                note_lbl = tk.Label(
                    foot, text=note_s, bg=COLORS["card_alt"], fg=COLORS["muted"],
                    font=(FONT_UI, 7), anchor="w", cursor="hand2",
                )
                note_lbl.pack(fill="x", pady=(1, 0))

            click_widgets = [tile, vis, v_lbl, foot, foot_top, t_lbl]
            if st_badge is not None:
                click_widgets.append(st_badge)
            if note_lbl is not None:
                click_widgets.append(note_lbl)
            for w in click_widgets:
                w.bind("<Button-1>", lambda _e, cid=coll.collection_id, eid=ed.edition_id: self._go_coll_level(3, cid, eid))

    # ---------------- Block 3: Unclassified Collapsible Section ----------------

    def _toggle_unclassified_open(self, _e=None) -> None:
        self._unclass_open = not self._unclass_open
        self._unclass_arrow.configure(text="▾" if self._unclass_open else "▸")
        boss_list, aj_list = self._build_membership_sets()
        if self._unclass_open:
            if not self._unclass_body_rendered:
                self._render_unclassified_body(boss_list, aj_list)
            if not self._unclass_body.winfo_ismapped():
                self._unclass_body.pack(fill="x", pady=(self._s(7), 0))
        else:
            if self._unclass_body.winfo_ismapped():
                self._unclass_body.pack_forget()
        self._last_unclass_sig = self._unclass_section_sig(boss_list, aj_list, self._autohost_qid_set())

    def _render_unclassified_section(
        self,
        boss_list: list[str],
        aj_list: list[dict],
    ) -> None:
        all_un = self.raid_db.unclassified_entries(include_hidden=True)
        vis_un = [e for e in all_un if not e.hidden]
        hid_cnt = len(all_un) - len(vis_un)

        self._unclass_arrow.configure(text="▾" if self._unclass_open else "▸")
        self._unclass_title_lbl.configure(text=f"未分类 / 杂项 ({len(vis_un)})")

        for w in self._unclass_hid_box.winfo_children():
            w.destroy()
        if hid_cnt > 0:
            self._mk_btn(
                self._unclass_hid_box,
                "收起隐藏" if self._show_hidden_unclass else f"已隐藏 ({hid_cnt})",
                "primary" if self._show_hidden_unclass else "ghost",
                self._toggle_show_hidden_unclass,
                padx=7, pady=2,
            ).pack(side="right")

        if self._unclass_open:
            self._render_unclassified_body(boss_list, aj_list, all_un=all_un, vis_un=vis_un)
            if not self._unclass_body.winfo_ismapped():
                self._unclass_body.pack(fill="x", pady=(self._s(7), 0))
        else:
            self._unclass_body_rendered = False
            if self._unclass_body.winfo_ismapped():
                self._unclass_body.pack_forget()

    def _render_unclassified_body(
        self,
        boss_list: list[str],
        aj_list: list[dict],
        *,
        all_un: list[RaidEntry] | None = None,
        vis_un: list[RaidEntry] | None = None,
    ) -> None:
        if all_un is None:
            all_un = self.raid_db.unclassified_entries(include_hidden=True)
        if vis_un is None:
            vis_un = [e for e in all_un if not e.hidden]

        for w in self._unclass_body.winfo_children():
            w.destroy()
        self._entry_card_refs["unclass"].clear()
        self._unclass_body_rendered = True

        shown = all_un if self._show_hidden_unclass else vis_un
        if not shown:
            tk.Label(
                self._unclass_body, text="暂无未隐藏的杂项副本。", bg=COLORS["card"], fg=COLORS["muted"],
                font=(FONT_UI, 8), pady=self._s(8),
            ).pack(fill="x")
            return
        for e in shown:
            self._render_entry_card(self._unclass_body, e, boss_list, aj_list, allow_hide=True, allow_archive=True, bucket="unclass")

    def _toggle_show_hidden_unclass(self) -> None:
        self._show_hidden_unclass = not self._show_hidden_unclass
        self._unclass_open = True
        boss_list, aj_list = self._build_membership_sets()
        self._last_unclass_sig = self._unclass_section_sig(boss_list, aj_list, self._autohost_qid_set())
        self._render_unclassified_section(boss_list, aj_list)

    # ---------------- Shared Raid Entry Card ----------------

    def _render_entry_card(
        self,
        parent: tk.Misc,
        e: RaidEntry,
        boss_list: list[str],
        aj_list: list[dict],
        *,
        allow_hide: bool = False,
        allow_archive: bool = False,
        leading_badge: tuple[str, str, str] | None = None,
        bucket: str = "multi",
    ) -> None:
        bg = COLORS["card_alt"] if not e.hidden else COLORS["surface"]
        bd = COLORS["border"]
        row = tk.Frame(
            parent, bg=bg, padx=self._s(8), pady=self._s(6),
            highlightthickness=1, highlightbackground=bd,
        )
        row.pack(fill="x", pady=2)

        iw = self._s(52) if e.quest_thumb else self._s(38)
        ih = self._s(37) if e.quest_thumb else self._s(38)
        ico_box = tk.Frame(row, bg=COLORS["surface"], width=iw, height=ih, highlightthickness=1, highlightbackground=COLORS["border_strong"])
        ico_box.pack(side="left", padx=(0, self._s(9)))
        ico_box.pack_propagate(False)
        ico_lbl = tk.Label(ico_box, text=f"#{e.quest_id[-3:]}", bg=COLORS["surface"], fg=COLORS["muted"], font=(FONT_MONO, 7))
        ico_lbl.place(relx=0.5, rely=0.5, anchor="center")
        self._bind_entry_photo(e, ico_lbl)

        # 右侧动作区先 pack，保证窄窗缩放时按钮不被左侧文字挤出视野
        in_ah = self._is_in_autohost(e)
        acts = tk.Frame(row, bg=bg)
        acts.pack(side="right", padx=(self._s(6), 0))
        ah_btn: ModernButton | None = None
        if not e.hidden:
            ah_btn = self._mk_btn(
                acts,
                "移出自发" if in_ah else "+自发",
                "danger_soft" if in_ah else "primary",
                lambda entry=e: self._toggle_autohost_item(entry),
                padx=7, pady=2,
            )
            ah_btn.pack(side="left", padx=(0, self._s(3)))
        if allow_archive and not e.hidden:
            self._mk_btn(
                acts, "归档", "teal",
                lambda qid=e.quest_id: self._open_archive_dialog(quest_id=qid),
                padx=7, pady=2,
            ).pack(side="left", padx=(0, self._s(3)))
        self._mk_btn(
            acts, "编辑", "ghost",
            lambda entry=e: self._open_edit_dialog(entry),
            padx=7, pady=2,
        ).pack(side="left", padx=(0, self._s(3) if allow_hide else 0))
        if allow_hide:
            self._mk_btn(
                acts,
                "恢复" if e.hidden else "隐藏",
                "teal" if e.hidden else "danger_soft",
                lambda qid=e.quest_id, cur=e.hidden: self._toggle_quest_hidden(qid, not cur),
                padx=7, pady=2,
            ).pack(side="left")

        body = tk.Frame(row, bg=bg)
        body.pack(side="left", fill="x", expand=True)

        # 第一行：可选难度/作用域徽章 + 纯日文原名 + 只读河道/进场刷新徽章
        row1 = tk.Frame(body, bg=bg)
        row1.pack(fill="x")
        if leading_badge is not None:
            b_txt, b_bg, b_fg = leading_badge
            tk.Label(row1, text=b_txt, bg=b_bg, fg=b_fg, font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=0).pack(
                side="left", padx=(0, self._s(5))
            )
        elif e.difficulty_tag:
            tk.Label(
                row1, text=e.difficulty_tag, bg=COLORS["cyan_soft"], fg=COLORS["cyan_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(5), pady=0,
            ).pack(side="left", padx=(0, self._s(5)))

        host_hash, _verified, _src = self._get_effective_host_info(e)
        title_font_normal = (FONT_UI, 9, "bold")
        title_font_hover = (FONT_UI, 9, "bold", "underline")
        base_fg = COLORS["muted"] if e.hidden else COLORS["fg"]
        title_lbl = tk.Label(
            row1,
            text=e.display_title,
            bg=bg,
            fg=base_fg,
            font=title_font_normal,
            anchor="w",
            cursor="hand2" if host_hash else "",
        )
        title_lbl.pack(side="left")

        if host_hash:
            title_lbl.bind("<Enter>", lambda _e, lbl=title_lbl: lbl.configure(fg=COLORS["accent_text"], font=title_font_hover))
            title_lbl.bind("<Leave>", lambda _e, lbl=title_lbl, fg_c=base_fg: lbl.configure(fg=fg_c, font=title_font_normal))
        title_lbl.bind("<Button-1>", lambda _e, entry=e: self._on_jump_to_quest(entry))

        if e.hidden:
            tk.Label(
                row1, text="已隐藏", bg=COLORS["yellow_soft"], fg=COLORS["yellow_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(4), pady=0,
            ).pack(side="left", padx=(self._s(5), 0))
        if self._is_in_boss_refresh(e, boss_list):
            tk.Label(
                row1, text="进场刷新", bg=COLORS["cyan_soft"], fg=COLORS["cyan_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(4), pady=0,
            ).pack(side="left", padx=(self._s(5), 0))
        if self._is_in_autojoin(e, aj_list):
            tk.Label(
                row1, text="河道", bg=COLORS["green_soft"], fg=COLORS["green_fg"],
                font=(FONT_UI, 7, "bold"), padx=self._s(4), pady=0,
            ).pack(side="left", padx=(self._s(4), 0))

        ah_badge = tk.Label(
            row1, text="自发", bg=COLORS["accent_soft"], fg=COLORS["accent_text"],
            font=(FONT_UI, 7, "bold"), padx=self._s(4), pady=0,
        )
        if in_ah:
            ah_badge.pack(side="left", padx=(self._s(4), 0))

        # 第二行：仅保留 Boss 名（其余 quest_id / 人数 / AP / BP / 刷过次数不在副本条下方展示）
        boss_lbl: tk.Label | None = None
        if e.primary_boss_name:
            boss_lbl = tk.Label(
                body, text=e.primary_boss_name, bg=bg, fg=COLORS["muted"],
                font=(FONT_UI, 7), anchor="w",
            )
            boss_lbl.pack(fill="x", pady=(1, 0))

        # 第三行：仅当用户手动添过别名时轻量显示（备注默认不展示）
        if e.aliases:
            tk.Label(
                body, text="别名: " + " / ".join(e.aliases),
                bg=bg, fg=COLORS["accent_text"], font=(FONT_UI, 7), anchor="w",
            ).pack(fill="x", pady=(1, 0))

        if bucket in self._entry_card_refs:
            self._entry_card_refs[bucket][e.quest_id] = {
                "row": row,
                "title_lbl": title_lbl,
                "boss_lbl": boss_lbl,
                "host_hash": host_hash,
                "ah_btn": ah_btn,
                "ah_badge": ah_badge,
            }

    # ---------------- dialog launchers ----------------

    def _toggle_quest_hidden(self, quest_id: str, hidden: bool) -> None:
        self.raid_db.set_quest_hidden(quest_id, hidden)
        self._show_hint(
            f"已{'隐藏' if hidden else '恢复'}副本 #{quest_id}" + ("（可点「已隐藏」随时恢复）" if hidden else ""),
            COLORS["accent_text"],
        )
        self.refresh(force=False)

    def _open_group_note_dialog_by_id(self, group_id: str) -> None:
        grp = self.raid_db.get_group(group_id)
        if grp is not None:
            self._open_group_note_dialog(grp)

    def _open_group_note_dialog(self, group: RaidGroup) -> None:
        GroupNoteDialog(
            self,
            self.raid_db,
            group,
            scale=self._scale,
            on_saved=self._on_group_note_saved,
        )

    def _on_group_note_saved(self, g: RaidGroup) -> None:
        """原地更新分区备注文案，不重建任何瓷砖或抽屉。"""
        ref = self._group_tile_refs.get(g.group_id)
        if ref:
            note_lbl = ref.get("note_lbl")
            if isinstance(note_lbl, tk.Label) and note_lbl.winfo_exists():
                note_lbl.configure(
                    text=g.user_note if g.user_note else "添加备注…",
                    fg=COLORS["fg"] if g.user_note else COLORS["muted_dim"],
                    font=(FONT_UI, 8, "bold" if g.user_note else "normal"),
                )
        if self._expanded_group_id == g.group_id and self._drawer_title_lbl is not None:
            try:
                if self._drawer_title_lbl.winfo_exists():
                    title = g.user_note if g.user_note else f"分区 #{g.group_id}"
                    self._drawer_title_lbl.configure(text=title)
            except tk.TclError:
                pass
        boss_list, aj_list = self._build_membership_sets()
        self._last_multi_sig = self._multi_section_sig(boss_list, aj_list, self._autohost_qid_set())
        self._sync_local_sig_and_stats()
        self._show_hint(f"已保存分区 #{g.group_id} 备注", COLORS["green_fg"])

    def _open_edit_dialog(self, entry: RaidEntry) -> None:
        RaidEditDialog(
            self,
            self.raid_db,
            entry,
            scale=self._scale,
            on_saved=lambda ent: self._after_mutation(f"已保存副本 #{ent.quest_id}（{ent.display_title}）"),
        )

    def _open_collection_dialog(self, coll: RaidCollection | None) -> None:
        CollectionEditDialog(
            self,
            self.raid_db,
            coll,
            scale=self._scale,
            on_changed=lambda msg: self._after_mutation(msg, reset_missing=True),
        )

    def _open_edition_create_dialog(self, coll: RaidCollection) -> None:
        EditionEditDialog(
            self,
            self.raid_db,
            coll,
            edition=None,
            scale=self._scale,
            on_saved=lambda ed: self._after_mutation(f"已创建期次「{ed.title}」"),
        )

    def _open_edition_edit_dialog(self, coll: RaidCollection, edition: EventEdition) -> None:
        EditionEditDialog(
            self,
            self.raid_db,
            coll,
            edition=edition,
            scale=self._scale,
            on_saved=lambda ed: self._after_mutation(f"已更新期次「{ed.title}」"),
        )

    def _open_archive_dialog(
        self,
        *,
        quest_id: str = "",
        preset_coll: str = "",
        preset_ed: str = "",
    ) -> None:
        ArchiveQuestDialog(
            self,
            self.raid_db,
            quest_id=quest_id,
            preset_collection_id=preset_coll,
            preset_edition_id=preset_ed,
            scale=self._scale,
            on_saved=lambda ent: self._after_mutation(f"已归档副本 #{ent.quest_id}"),
        )

    def _after_mutation(self, msg: str, *, reset_missing: bool = False) -> None:
        if reset_missing and self._selected_coll_id and self.raid_db.get_collection(self._selected_coll_id) is None:
            self._coll_level = 1
            self._selected_coll_id = None
            self._selected_edition_id = None
        self._show_hint(msg, COLORS["green_fg"])
        self.refresh(force=False)
