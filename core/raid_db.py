"""GBF 副本与 Boss 数据库（RaidCatalog）— 纯被动游戏捕获 + 静态基线 + gbf.wiki 补全 + 历史导入。

设计要点：
  1. 以 `quest_id` 为唯一主键，彻底解决河道名（如「邂逅、黒銀の翼ＨＬ」）与
     战内 Boss 名（如「Lv150 プロトバハムート」）不一致的问题；
  2. NFKC 全角/半角归一化检索与匹配：支持中文俗称、备注、标签、日文原名、半角英文与 quest_id 即时检索；
  3. 四源融合与权威优先级：
     - 静态基线（data_seed/raid_seed.json）：开箱即用 + 常用中文别名与标签规则；
     - 纯被动游戏监听（NetworkBus）：/rest/quest/multi/stage_list/{1|2|4}、stage_detail、
       assist/search/quest_setting、quest_data 与战斗 start.json（最高权威战内 Boss 名与头像）；
     - 历史肝度导入（FarmStatsModule）：自动收录刷过的限时活动本（四象/古战场/神灭战/月末战货等）到「活动与周回」；
     - gbf.wiki 在线补全：仅查询 Raids: 命名空间（namespace=3000），提取精确 quest_id、participants、BP、敌方头像与严格过滤后的 LvXXX Boss 名；
  4. 用户编辑锁定保护（user_locked）：用户手动修改过的 note / tags / aliases / boss_names / chapter_name / category
     绝不被后续被动捕获或 Wiki 同步覆盖。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from core.logger import LogBus
from core.network_bus import ApiJsonEvent, BattleStartEvent, NetworkBus

__all__ = [
    "RaidEntry",
    "RaidGroup",
    "RaidCatalog",
    "PRESET_TAGS",
    "CATEGORY_LABELS",
    "STAGE_TYPE_TO_CATEGORY",
    "normalize_text",
    "compact_norm",
    "is_exact_boss_name",
    "parse_wiki_raid_wikitext",
]

PRESET_TAGS: tuple[str, ...] = (
    "月末战货",
    "古战场",
    "四象",
    "神灭战",
    "活动",
    "金本",
    "沙漏本",
    "高难",
)

CATEGORY_LABELS: list[tuple[str, str]] = [
    ("all", "全部"),
    ("normal", "Normal"),
    ("high", "High Level"),
    ("unlimited", "Unlimited"),
    ("event", "活动与周回"),
]

# 阶段 0 实测确认：Unlimited 对应 /rest/quest/multi/stage_list/4（不是 3）
STAGE_TYPE_TO_CATEGORY: dict[str, str] = {
    "1": "normal",
    "2": "high",
    "4": "unlimited",
}

_VALID_CATEGORIES = {"normal", "high", "unlimited", "event"}

_STAGE_LIST_RE = re.compile(r"/rest/quest/multi/stage_list/(\d+)", re.I)
_STAGE_DETAIL_RE = re.compile(r"/rest/quest/multi/stage_detail/(\d+)(?:/\d+)?/(\d+)", re.I)
_QUEST_SETTING_RE = re.compile(r"/rest/quest/assist/search/quest_setting", re.I)
_QUEST_DATA_RE = re.compile(r"/quest/quest_data(?:/(\d+))?", re.I)

_LV_BOSS_RE = re.compile(r"^lv\d+\s+\S+", re.I)
_COMPACT_STRIP_RE = re.compile(r"[\s・、：:_\-/（）()「」『』.,!?！？　]+")

_GAMELINK_SUPPORTER_RAID_QID_RE = re.compile(r"#quest/supporter_raid/\d+/(\d+)", re.I)
_GAMELINK_SUPPORTER_QID_RE = re.compile(r"#quest/supporter(?:_[a-z]+)?/(\d+)", re.I)
_PARTICIPANTS_RE = re.compile(r"\|\s*participants\s*=\s*(\d+)", re.I)
_COST_JOIN_EP_RE = re.compile(r"\|\s*cost_join\s*=[^\n]*?(\d+)\s*(?:EP|BP)", re.I)
_TWEETDECK_RE = re.compile(r"\|\s*tweetdeck\s*=\s*([^\n|{}]+)", re.I)
_FIELD_NAME_JP_RE = re.compile(r"\|\s*(?:jpname|name_jp|title_jp)\s*=\s*([^\n|{}]+)", re.I)
_BATTLE_ENEMY_BLOCK_RE = re.compile(r"\{\{\s*BattleEnemy\b(.*?)\}\}", re.I | re.S)
_ENEMY_ID_RE = re.compile(r"\|\s*id\s*=\s*(\d{5,9})", re.I)
_ENEMY_LVL_RE = re.compile(r"\|\s*lvl\s*=\s*(\d+)", re.I)
_ENEMY_ELEMENT_RE = re.compile(r"\|\s*element\s*=\s*([a-zA-Z]+)", re.I)
_ENEMY_NAME_RE = re.compile(r"\|\s*name\s*=\s*([^\n|{}]+)", re.I)
_ENEMY_JPNAME_RE = re.compile(r"\|\s*jpname\s*=\s*([^\n|{}]+)", re.I)

_GBF_WIKI_API = "https://gbf.wiki/api.php"


def normalize_text(s: str | None) -> str:
    """NFKC 全半角统一 + 去首尾空白 + 小写，用于全角/半角混合检索与匹配。"""
    return unicodedata.normalize("NFKC", str(s or "")).strip().lower()


def compact_norm(s: str | None) -> str:
    """去除空白与中点/括号/冒号等常见分隔符的紧凑归一化串。"""
    return _COMPACT_STRIP_RE.sub("", normalize_text(s))


def is_exact_boss_name(s: str | None) -> bool:
    """严格判断是否为标准战内 Boss 名（必须以 LvXXX 开头，避免把 Wiki 玩家简称混入主名单）。"""
    return bool(_LV_BOSS_RE.match(normalize_text(s)))


def _dedup_str_list(items: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(items, (list, tuple)):
        return out
    for raw in items:
        s = str(raw or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class RaidGroup:
    group_id: str
    category: str = "high"
    group_name: str = ""
    group_thumb: str = ""
    order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "category": self.category,
            "group_name": self.group_name,
            "group_thumb": self.group_thumb,
            "order": self.order,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RaidGroup | None:
        gid = str(raw.get("group_id") or "").strip()
        if not gid:
            return None
        cat = str(raw.get("category") or "high").strip().lower()
        if cat not in _VALID_CATEGORIES:
            cat = "high"
        return cls(
            group_id=gid,
            category=cat,
            group_name=str(raw.get("group_name") or "").strip(),
            group_thumb=str(raw.get("group_thumb") or "").strip(),
            order=_safe_int(raw.get("order"), 0),
        )


@dataclass
class RaidEntry:
    quest_id: str
    chapter_name: str = ""
    boss_names: list[str] = field(default_factory=list)
    boss_img_id: str = ""
    quest_thumb: str = ""
    category: str = "event"
    group_id: str = ""
    group_name: str = ""
    group_thumb: str = ""
    ap: int = 0
    bp: int = 0
    max_players: int = 0
    level: str = ""
    element: str = ""
    aliases: list[str] = field(default_factory=list)
    note: str = ""
    tags: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    user_locked: dict[str, bool] = field(default_factory=dict)
    updated_at: str = ""
    farm_count: int = 0  # 运行期辅助统计（不写入 raid_catalog.json）

    @property
    def primary_boss_name(self) -> str:
        return self.boss_names[0] if self.boss_names else ""

    @property
    def display_title(self) -> str:
        if self.note:
            return self.note
        if self.aliases:
            return self.aliases[0]
        return self.chapter_name or self.primary_boss_name or f"副本 #{self.quest_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "quest_id": self.quest_id,
            "chapter_name": self.chapter_name,
            "boss_names": list(self.boss_names),
            "boss_img_id": self.boss_img_id,
            "quest_thumb": self.quest_thumb,
            "category": self.category,
            "group_id": self.group_id,
            "group_name": self.group_name,
            "group_thumb": self.group_thumb,
            "ap": self.ap,
            "bp": self.bp,
            "max_players": self.max_players,
            "level": self.level,
            "element": self.element,
            "aliases": list(self.aliases),
            "note": self.note,
            "tags": list(self.tags),
            "sources": list(self.sources),
            "user_locked": {str(k): bool(v) for k, v in self.user_locked.items() if v},
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RaidEntry | None:
        qid = str(raw.get("quest_id") or "").strip()
        if not qid:
            return None
        cat = str(raw.get("category") or "event").strip().lower()
        if cat not in _VALID_CATEGORIES:
            cat = "event"
        locked_raw = raw.get("user_locked")
        locked = (
            {str(k): bool(v) for k, v in locked_raw.items() if v}
            if isinstance(locked_raw, dict)
            else {}
        )
        return cls(
            quest_id=qid,
            chapter_name=str(raw.get("chapter_name") or "").strip(),
            boss_names=_dedup_str_list(raw.get("boss_names")),
            boss_img_id=str(raw.get("boss_img_id") or "").strip(),
            quest_thumb=str(raw.get("quest_thumb") or "").strip(),
            category=cat,
            group_id=str(raw.get("group_id") or "").strip(),
            group_name=str(raw.get("group_name") or "").strip(),
            group_thumb=str(raw.get("group_thumb") or "").strip(),
            ap=max(0, _safe_int(raw.get("ap"), 0)),
            bp=max(0, _safe_int(raw.get("bp"), 0)),
            max_players=max(0, _safe_int(raw.get("max_players"), 0)),
            level=str(raw.get("level") or "").strip(),
            element=str(raw.get("element") or "").strip().lower(),
            aliases=_dedup_str_list(raw.get("aliases")),
            note=str(raw.get("note") or "").strip(),
            tags=_dedup_str_list(raw.get("tags")),
            sources=_dedup_str_list(raw.get("sources")),
            user_locked=locked,
            updated_at=str(raw.get("updated_at") or "").strip(),
            farm_count=max(0, _safe_int(raw.get("farm_count"), 0)),
        )


def parse_wiki_raid_wikitext(title: str, wikitext: str) -> dict[str, Any] | None:
    """从 gbf.wiki Raids: 页面的 Wikitext 提取结构化副本元数据。

    阶段 0 实测避坑：
      - 推特救援停服后的新本（如 Dark Rapture Zero），`|tweetdeck=` 可能是玩家简称而非 `LvXXX ...`，
        故仅将匹配 `^Lv\\d+\\s+` 的项收录进 `boss_names`，其余放入 `aliases`。
    """
    if not wikitext or not isinstance(wikitext, str):
        return None
    m_qid = _GAMELINK_SUPPORTER_RAID_QID_RE.search(wikitext) or _GAMELINK_SUPPORTER_QID_RE.search(wikitext)
    if not m_qid:
        return None
    quest_id = m_qid.group(1).strip()

    clean_title = str(title or "").strip()
    if clean_title.lower().startswith("raids:"):
        clean_title = clean_title[6:].strip()
    clean_title = clean_title.replace("_", " ").strip()

    boss_names: list[str] = []
    aliases: list[str] = []
    if clean_title:
        aliases.append(clean_title)

    m_part = _PARTICIPANTS_RE.search(wikitext)
    max_players = _safe_int(m_part.group(1), 0) if m_part else 0

    m_bp = _COST_JOIN_EP_RE.search(wikitext)
    bp = _safe_int(m_bp.group(1), 0) if m_bp else 0

    m_jp = _FIELD_NAME_JP_RE.search(wikitext)
    jp_hint = m_jp.group(1).strip() if m_jp else ""
    if jp_hint:
        if is_exact_boss_name(jp_hint):
            boss_names.append(jp_hint)
        else:
            aliases.append(jp_hint)

    m_td = _TWEETDECK_RE.search(wikitext)
    if m_td:
        raw_td = m_td.group(1).strip()
        for part in re.split(r"[;\r\n]+", raw_td):
            item = part.strip()
            if not item:
                continue
            if is_exact_boss_name(item):
                boss_names.append(item)
            else:
                aliases.append(item)

    boss_img_id = ""
    level = ""
    element = ""
    for block in _BATTLE_ENEMY_BLOCK_RE.findall(wikitext):
        if not boss_img_id:
            mid = _ENEMY_ID_RE.search(block)
            if mid:
                boss_img_id = mid.group(1).strip()
        if not level:
            mlv = _ENEMY_LVL_RE.search(block)
            if mlv:
                level = mlv.group(1).strip()
        if not element:
            mel = _ENEMY_ELEMENT_RE.search(block)
            if mel:
                element = mel.group(1).strip().lower()
        men = _ENEMY_NAME_RE.search(block)
        if men:
            en = men.group(1).strip()
            if en:
                aliases.append(en)
        mjp_e = _ENEMY_JPNAME_RE.search(block)
        if mjp_e:
            jp_e = mjp_e.group(1).strip()
            if jp_e:
                if is_exact_boss_name(jp_e):
                    boss_names.append(jp_e)
                else:
                    aliases.append(jp_e)

    return {
        "quest_id": quest_id,
        "boss_names": _dedup_str_list(boss_names),
        "boss_img_id": boss_img_id,
        "max_players": max_players,
        "bp": bp,
        "level": level,
        "element": element,
        "aliases": _dedup_str_list(aliases),
    }


def _http_get_json(url: str, *, proxy: str = "", timeout: float = 15.0) -> dict[str, Any]:
    handlers: list[urllib.request.BaseHandler] = []
    px = str(proxy or "").strip()
    if px:
        handlers.append(urllib.request.ProxyHandler({"http": px, "https": px}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "HitosiCDP/1.0 (GBF Desktop Companion; Python urllib)",
            "Accept": "application/json",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


class RaidCatalog:
    """线程安全的本地副本知识库（持久化至 data/raid_catalog.json）。"""

    def __init__(
        self,
        path: str | Path,
        *,
        logger: LogBus | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        self.path = Path(path)
        self.log = logger
        self.seed_path = Path(seed_path) if seed_path is not None else None

        self._lock = threading.RLock()
        self._entries: dict[str, RaidEntry] = {}
        self._groups: dict[str, RaidGroup] = {}
        self._alias_rules: list[dict[str, Any]] = []
        self._version = 0
        self._passive_captures = 0
        self._listeners: list[Callable[[int], None]] = []
        self._watched_networks: set[int] = set()

        self._wiki_sync_lock = threading.Lock()
        self._wiki_syncing = False
        self._wiki_cancel_ev = threading.Event()
        self._wiki_status = ""

        self.load()
        self._load_and_merge_seed()

    # ---------------- properties & subscriptions ----------------

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def passive_capture_count(self) -> int:
        with self._lock:
            return self._passive_captures

    @property
    def is_wiki_syncing(self) -> bool:
        with self._wiki_sync_lock:
            return self._wiki_syncing

    @property
    def wiki_status(self) -> str:
        with self._wiki_sync_lock:
            return self._wiki_status

    def subscribe(self, fn: Callable[[int], None]) -> None:
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def _notify_listeners(self) -> None:
        with self._lock:
            ver = self._version
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(ver)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- persistence ----------------

    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                if self.log is not None:
                    self.log.warn("RaidDB", f"读取副本库失败，跳过旧文件: {exc}")
                return
            if not isinstance(raw, dict):
                return

            for g_raw in raw.get("groups") or []:
                if isinstance(g_raw, dict):
                    g = RaidGroup.from_dict(g_raw)
                    if g is not None:
                        self._groups[g.group_id] = g

            raids_raw = raw.get("raids")
            if isinstance(raids_raw, dict):
                iter_items = raids_raw.values()
            elif isinstance(raids_raw, list):
                iter_items = raids_raw
            else:
                iter_items = []

            for r_raw in iter_items:
                if isinstance(r_raw, dict):
                    entry = RaidEntry.from_dict(r_raw)
                    if entry is not None:
                        self._entries[entry.quest_id] = entry

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "updated_at": _now_iso(),
                "groups": [
                    g.to_dict()
                    for g in sorted(self._groups.values(), key=lambda x: (x.category, x.order, x.group_id))
                ],
                "raids": [
                    e.to_dict()
                    for e in sorted(self._entries.values(), key=lambda x: x.quest_id)
                ],
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            self._version += 1
        self._notify_listeners()

    # ---------------- seed merge ----------------

    def _load_and_merge_seed(self) -> None:
        if self.seed_path is None or not self.seed_path.exists():
            return
        try:
            raw = json.loads(self.seed_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            if self.log is not None:
                self.log.warn("RaidDB", f"读取内置副本基线失败: {exc}")
            return
        if not isinstance(raw, dict):
            return

        changed = False
        with self._lock:
            for g_raw in raw.get("groups") or []:
                if not isinstance(g_raw, dict):
                    continue
                g = RaidGroup.from_dict(g_raw)
                if g is None:
                    continue
                cur_g = self._groups.get(g.group_id)
                if cur_g is None:
                    self._groups[g.group_id] = g
                    changed = True
                else:
                    if not cur_g.group_name and g.group_name:
                        cur_g.group_name = g.group_name
                        changed = True
                    if not cur_g.group_thumb and g.group_thumb:
                        cur_g.group_thumb = g.group_thumb
                        changed = True
                    if cur_g.order == 0 and g.order != 0:
                        cur_g.order = g.order
                        changed = True

            rules = raw.get("alias_rules")
            if isinstance(rules, list):
                self._alias_rules = [r for r in rules if isinstance(r, dict)]

            for r_raw in raw.get("raids") or []:
                if not isinstance(r_raw, dict):
                    continue
                if self._merge_entry_unlocked(r_raw, source="seed", priority=1):
                    changed = True

            for entry in self._entries.values():
                if self._apply_alias_rules_unlocked(entry):
                    changed = True

        if changed or not self.path.exists():
            self.save()

    def _apply_alias_rules_unlocked(self, entry: RaidEntry) -> bool:
        if not self._alias_rules:
            return False
        hay_parts = [entry.chapter_name, *entry.boss_names]
        hay_nfkc = [normalize_text(x) for x in hay_parts if x]
        if not hay_nfkc:
            return False

        changed = False
        for rule in self._alias_rules:
            pat = normalize_text(rule.get("match"))
            if not pat:
                continue
            if not any(pat in h for h in hay_nfkc):
                continue
            if not entry.user_locked.get("aliases"):
                for al in rule.get("aliases") or []:
                    al_s = str(al or "").strip()
                    if al_s and al_s not in entry.aliases:
                        entry.aliases.append(al_s)
                        changed = True
            if not entry.user_locked.get("tags"):
                for tg in rule.get("tags") or []:
                    tg_s = str(tg or "").strip()
                    if tg_s and tg_s not in entry.tags:
                        entry.tags.append(tg_s)
                        changed = True
        return changed

    def _merge_entry_unlocked(
        self,
        patch: dict[str, Any],
        *,
        source: str,
        priority: int = 2,
    ) -> bool:
        """非破坏式合并一条副本记录，严格尊重 user_locked。

        priority 约定：
          1 = seed（仅填空 & 追加缺失别名/标签）
          2 = wiki（补全人/BP/头像/非冲突 Boss 名）
          3 = game_api / game_assist（覆盖游戏真实 chapter_name / category / group / ap / quest_thumb）
          4 = game_battle（start.json 实战 Boss 名最高权威）
        """
        qid = str(patch.get("quest_id") or "").strip()
        if not qid:
            return False

        entry = self._entries.get(qid)
        created = entry is None
        if entry is None:
            cat = str(patch.get("category") or "event").strip().lower()
            if cat not in _VALID_CATEGORIES:
                cat = "event"
            entry = RaidEntry(quest_id=qid, category=cat)
            self._entries[qid] = entry

        changed = created

        def _set_str(attr: str, val: Any, *, force: bool = False) -> None:
            nonlocal changed
            if entry.user_locked.get(attr):
                return
            s = str(val or "").strip()
            if not s:
                return
            cur = str(getattr(entry, attr) or "").strip()
            if (not cur) or (force and cur != s):
                setattr(entry, attr, s)
                changed = True

        def _set_int(attr: str, val: Any, *, force: bool = False) -> None:
            nonlocal changed
            if entry.user_locked.get(attr):
                return
            num = _safe_int(val, 0)
            if num <= 0:
                return
            cur = int(getattr(entry, attr) or 0)
            if cur <= 0 or (force and cur != num):
                setattr(entry, attr, num)
                changed = True

        # chapter_name：游戏接口（priority >= 3）权威覆盖；其余仅填空
        _set_str("chapter_name", patch.get("chapter_name"), force=(priority >= 3))
        _set_str("quest_thumb", patch.get("quest_thumb"), force=(priority >= 3))
        _set_str("group_id", patch.get("group_id"), force=(priority >= 3))
        _set_str("group_name", patch.get("group_name"), force=(priority >= 3))
        _set_str("group_thumb", patch.get("group_thumb"), force=(priority >= 3))
        _set_str("level", patch.get("level"), force=(priority >= 3))
        _set_str("element", str(patch.get("element") or "").lower(), force=False)
        _set_str("boss_img_id", patch.get("boss_img_id"), force=(priority >= 4))

        _set_int("ap", patch.get("ap"), force=(priority >= 3))
        _set_int("bp", patch.get("bp"), force=(priority >= 3))
        _set_int("max_players", patch.get("max_players"), force=False)

        new_cat = str(patch.get("category") or "").strip().lower()
        if new_cat in _VALID_CATEGORIES and not entry.user_locked.get("category"):
            # 常驻分类（normal/high/unlimited）优先于 event
            if entry.category == "event" and new_cat != "event":
                entry.category = new_cat
                changed = True
            elif priority >= 3 and new_cat != "event" and entry.category != new_cat:
                entry.category = new_cat
                changed = True

        # boss_names：game_battle（priority >= 4）将主 Boss 置顶；其余只追加不覆盖现有主 Boss
        if not entry.user_locked.get("boss_names"):
            incoming_bosses = _dedup_str_list(patch.get("boss_names"))
            if incoming_bosses:
                if priority >= 4:
                    merged = [incoming_bosses[0]] + [
                        b for b in (incoming_bosses[1:] + entry.boss_names) if b != incoming_bosses[0]
                    ]
                    merged = _dedup_str_list(merged)
                    if merged != entry.boss_names:
                        entry.boss_names = merged
                        changed = True
                else:
                    for b in incoming_bosses:
                        if b not in entry.boss_names:
                            entry.boss_names.append(b)
                            changed = True

        if not entry.user_locked.get("aliases"):
            for al in _dedup_str_list(patch.get("aliases")):
                if al not in entry.aliases:
                    entry.aliases.append(al)
                    changed = True

        if not entry.user_locked.get("tags"):
            for tg in _dedup_str_list(patch.get("tags")):
                if tg not in entry.tags:
                    entry.tags.append(tg)
                    changed = True

        if source and source not in entry.sources:
            entry.sources.append(source)
            changed = True

        if self._apply_alias_rules_unlocked(entry):
            changed = True

        if changed:
            entry.updated_at = _now_iso()
        return changed

    # ---------------- passive game capture ----------------

    def attach_network(self, network: NetworkBus) -> None:
        nid = id(network)
        with self._lock:
            if nid in self._watched_networks:
                return
            self._watched_networks.add(nid)
        network.subscribe_api_json(self.on_api_json)
        network.subscribe_battle_start(self.on_battle_start)

    def on_api_json(self, ev: ApiJsonEvent) -> None:
        path = ev.path or ""
        data = ev.response_data if isinstance(ev.response_data, dict) else {}
        if not data:
            return

        m_sl = _STAGE_LIST_RE.search(path)
        if m_sl:
            self._ingest_stage_list(m_sl.group(1), data)
            return

        m_sd = _STAGE_DETAIL_RE.search(path)
        if m_sd:
            self._ingest_stage_detail(m_sd.group(1), m_sd.group(2), data)
            return

        if _QUEST_SETTING_RE.search(path):
            self._ingest_quest_setting(data)
            return

        if "/quest/quest_data" in path:
            self._ingest_quest_data(ev.url, path, ev.request_data, data)

    def _ingest_stage_list(self, stage_type: str, data: dict[str, Any]) -> None:
        cat = STAGE_TYPE_TO_CATEGORY.get(str(stage_type), "high")
        raw_items = data.get("list") or data.get("stage_list")
        if isinstance(raw_items, dict):
            items = list(raw_items.values())
        elif isinstance(raw_items, list):
            items = raw_items
        else:
            items = []
        if not items:
            return

        changed = False
        with self._lock:
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                gid = str(item.get("stage_id") or item.get("id") or item.get("group_id") or "").strip()
                if not gid:
                    continue
                gname = str(item.get("name") or item.get("stage_name") or item.get("title") or "").strip()
                gthumb = str(item.get("thumbnail_image") or item.get("thumbnail_img") or "").strip()
                cur = self._groups.get(gid)
                if cur is None:
                    self._groups[gid] = RaidGroup(
                        group_id=gid,
                        category=cat,
                        group_name=gname,
                        group_thumb=gthumb,
                        order=idx + 1,
                    )
                    changed = True
                else:
                    if cur.category != cat:
                        cur.category = cat
                        changed = True
                    if gname and cur.group_name != gname:
                        cur.group_name = gname
                        changed = True
                    if gthumb and cur.group_thumb != gthumb:
                        cur.group_thumb = gthumb
                        changed = True
                    if cur.order != idx + 1:
                        cur.order = idx + 1
                        changed = True

                # 同步回填归属该 group 的副本元数据
                for entry in self._entries.values():
                    if entry.group_id == gid:
                        if not entry.user_locked.get("category") and entry.category != cat:
                            entry.category = cat
                            changed = True
                        if gname and entry.group_name != gname:
                            entry.group_name = gname
                            changed = True
                        if gthumb and entry.group_thumb != gthumb:
                            entry.group_thumb = gthumb
                            changed = True
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def _ingest_stage_detail(self, stage_type: str, group_id: str, data: dict[str, Any]) -> None:
        cat = STAGE_TYPE_TO_CATEGORY.get(str(stage_type), "high")
        raw_items = data.get("list") or data.get("quest_list")
        if isinstance(raw_items, dict):
            items = list(raw_items.values())
        elif isinstance(raw_items, list):
            items = raw_items
        else:
            items = []
        if not items:
            return

        changed = False
        with self._lock:
            grp = self._groups.get(str(group_id))
            gname = grp.group_name if grp else ""
            gthumb = grp.group_thumb if grp else ""

            for item in items:
                if not isinstance(item, dict):
                    continue
                qid = str(item.get("quest_id") or "").strip()
                if not qid:
                    continue
                cname = str(item.get("chapter_name") or item.get("quest_name") or "").strip()
                qthumb = str(item.get("thumbnail_image") or item.get("thumbnail_img") or "").strip()
                ap = _safe_int(item.get("action_point"), 0)
                lvl = str(item.get("level") or "").strip()
                patch = {
                    "quest_id": qid,
                    "chapter_name": cname,
                    "quest_thumb": qthumb,
                    "category": cat,
                    "group_id": str(group_id),
                    "group_name": gname,
                    "group_thumb": gthumb,
                    "ap": ap,
                    "level": lvl,
                }
                if self._merge_entry_unlocked(patch, source="game_api", priority=3):
                    changed = True
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def _ingest_quest_setting(self, data: dict[str, Any]) -> None:
        """递归扫描 /rest/quest/assist/search/quest_setting 中自带的 quest_id + quest_name。"""
        found: list[tuple[str, str]] = []

        def _walk(obj: Any) -> None:
            if isinstance(obj, dict):
                qid = str(obj.get("quest_id") or "").strip()
                qname = str(obj.get("chapter_name") or obj.get("quest_name") or "").strip()
                if qid.isdigit() and qname:
                    found.append((qid, qname))
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    if isinstance(v, (dict, list)):
                        _walk(v)

        _walk(data)
        if not found:
            return

        changed = False
        with self._lock:
            for qid, qname in found:
                if self._merge_entry_unlocked(
                    {"quest_id": qid, "chapter_name": qname},
                    source="game_assist",
                    priority=3,
                ):
                    changed = True
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def _ingest_quest_data(
        self,
        url: str,
        path: str,
        request_data: str | None,
        data: dict[str, Any],
    ) -> None:
        qid = ""
        m = _QUEST_DATA_RE.search(path)
        if m and m.group(1):
            qid = m.group(1).strip()
        if not qid and request_data:
            try:
                req = json.loads(request_data)
                if isinstance(req, dict) and req.get("quest_id"):
                    qid = str(req["quest_id"]).strip()
            except ValueError:
                pass
        if not qid:
            m_q = re.search(r"quest_id=(\d+)", url or "")
            if m_q:
                qid = m_q.group(1)
        if not qid:
            return

        cname = str(data.get("chapter_name") or data.get("quest_name") or "").strip()
        ap = _safe_int(data.get("action_point"), 0)
        if not cname and ap <= 0:
            return

        with self._lock:
            changed = self._merge_entry_unlocked(
                {"quest_id": qid, "chapter_name": cname, "ap": ap},
                source="game_api",
                priority=3,
            )
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def on_battle_start(self, ev: BattleStartEvent) -> None:
        qid = str(ev.quest_id or "").strip()
        if not qid:
            return
        bname = str(ev.boss_name or "").strip()
        bimg = str(ev.boss_img_id or "").strip()
        if not bname and not bimg:
            return

        patch: dict[str, Any] = {
            "quest_id": qid,
            "boss_names": [bname] if bname else [],
            "boss_img_id": bimg,
        }
        with self._lock:
            changed = self._merge_entry_unlocked(patch, source="game_battle", priority=4)
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def ingest_assist_raids(self, raids: list[dict[str, Any]]) -> int:
        """从河道扫描列表被动补充 quest_id / chapter_name / bp。"""
        if not raids:
            return 0
        updated = 0
        with self._lock:
            for r in raids:
                if not isinstance(r, dict):
                    continue
                qid = str(r.get("questId") or "").strip()
                cname = str(r.get("chapterName") or "").strip()
                if not qid or not cname:
                    continue
                bp = _safe_int(r.get("bp"), 0)
                if self._merge_entry_unlocked(
                    {"quest_id": qid, "chapter_name": cname, "bp": bp},
                    source="game_assist",
                    priority=3,
                ):
                    updated += 1
            if updated > 0:
                self._passive_captures += updated
        if updated > 0:
            self.save()
        return updated

    def import_from_farm_stats(self, farm_stats: Any) -> int:
        """从 FarmStatsModule 导入历史刷过的副本到副本库（未在常驻库者自动归入 event）。"""
        if farm_stats is None:
            return 0
        try:
            agg = farm_stats.aggregate("all")
        except Exception:  # noqa: BLE001
            return 0
        quests = agg.get("quests") if isinstance(agg, dict) else None
        if not isinstance(quests, list):
            return 0

        imported = 0
        with self._lock:
            for q in quests:
                if not isinstance(q, dict):
                    continue
                qid = str(q.get("questId") or "").strip()
                if not qid:
                    continue
                bname = str(q.get("bossName") or "").strip()
                bimg = str(q.get("bossImgId") or "").strip()
                ap = _safe_int(q.get("ap"), 0)
                cnt = max(0, _safe_int(q.get("count"), 0))
                patch: dict[str, Any] = {
                    "quest_id": qid,
                    "boss_names": [bname] if bname else [],
                    "boss_img_id": bimg,
                    "ap": ap,
                    "category": "event",
                }
                if self._merge_entry_unlocked(patch, source="farm_stats", priority=1):
                    imported += 1
                entry = self._entries.get(qid)
                if entry is not None and cnt > entry.farm_count:
                    entry.farm_count = cnt
        if imported > 0:
            self.save()
        return imported

    # ---------------- gbf.wiki sync ----------------

    def sync_from_gbf_wiki(
        self,
        *,
        proxy: str = "",
        on_progress: Callable[[str], None] | None = None,
        cancel_ev: threading.Event | None = None,
        fetch_json: Callable[[str], dict[str, Any]] | None = None,
    ) -> dict[str, int]:
        """从 gbf.wiki Raids: 命名空间（namespace=3000）补全副本元数据。"""
        getter = fetch_json or (lambda u: _http_get_json(u, proxy=proxy))

        def _report(msg: str) -> None:
            with self._wiki_sync_lock:
                self._wiki_status = msg
            if on_progress is not None:
                try:
                    on_progress(msg)
                except Exception:  # noqa: BLE001
                    pass

        # Step 1: 枚举 Raids: 命名空间全部页面标题
        titles: list[str] = []
        apcontinue = ""
        while True:
            if cancel_ev is not None and cancel_ev.is_set():
                return {"pages": len(titles), "parsed": 0, "updated": 0, "cancelled": 1}
            qs = {
                "action": "query",
                "list": "allpages",
                "apnamespace": "3000",
                "apfilterredir": "nonredirects",
                "aplimit": "500",
                "format": "json",
            }
            if apcontinue:
                qs["apcontinue"] = apcontinue
            url = f"{_GBF_WIKI_API}?{urllib.parse.urlencode(qs)}"
            _report(f"正在枚举 gbf.wiki Raids 列表（已发现 {len(titles)} 篇）…")
            res = getter(url)
            pages = ((res.get("query") or {}).get("allpages")) or []
            for p in pages:
                if isinstance(p, dict) and p.get("title"):
                    titles.append(str(p["title"]))
            cont = (res.get("continue") or {}).get("apcontinue")
            if not cont:
                break
            apcontinue = str(cont)

        # Step 2: 分批（每批 50 篇）拉取 Wikitext
        parsed_records: list[dict[str, Any]] = []
        batch_size = 50
        for i in range(0, len(titles), batch_size):
            if cancel_ev is not None and cancel_ev.is_set():
                return {"pages": len(titles), "parsed": len(parsed_records), "updated": 0, "cancelled": 1}
            batch = titles[i : i + batch_size]
            qs = {
                "action": "query",
                "prop": "revisions",
                "rvslots": "main",
                "rvprop": "content",
                "formatversion": "2",
                "titles": "|".join(batch),
                "format": "json",
            }
            url = f"{_GBF_WIKI_API}?{urllib.parse.urlencode(qs)}"
            _report(f"正在拉取 Wiki 模板 ({min(i + len(batch), len(titles))}/{len(titles)})…")
            res = getter(url)
            q_pages = ((res.get("query") or {}).get("pages")) or []
            for pg in q_pages:
                if not isinstance(pg, dict):
                    continue
                pg_title = str(pg.get("title") or "")
                revs = pg.get("revisions") or []
                if not revs or not isinstance(revs[0], dict):
                    continue
                slots = revs[0].get("slots") or {}
                content = ""
                if isinstance(slots, dict) and isinstance(slots.get("main"), dict):
                    content = str(slots["main"].get("content") or "")
                elif revs[0].get("content"):
                    content = str(revs[0].get("content") or "")
                parsed = parse_wiki_raid_wikitext(pg_title, content)
                if parsed is not None:
                    parsed_records.append(parsed)

        # Step 3: 融合入库
        updated = 0
        with self._lock:
            for rec in parsed_records:
                if self._merge_entry_unlocked(rec, source="wiki", priority=2):
                    updated += 1
        if updated > 0:
            self.save()

        summary = f"Wiki 补全完成：扫描 {len(titles)} 篇，匹配 {len(parsed_records)} 个副本，更新 {updated} 条"
        _report(summary)
        if self.log is not None:
            self.log.info("RaidDB", summary)
        return {"pages": len(titles), "parsed": len(parsed_records), "updated": updated, "cancelled": 0}

    def start_wiki_sync_async(
        self,
        *,
        proxy: str = "",
        on_progress: Callable[[str], None] | None = None,
        on_done: Callable[[bool, str], None] | None = None,
    ) -> bool:
        with self._wiki_sync_lock:
            if self._wiki_syncing:
                return False
            self._wiki_syncing = True
            self._wiki_cancel_ev.clear()
            self._wiki_status = "正在连接 gbf.wiki…"

        def _worker() -> None:
            ok = False
            msg = ""
            try:
                stats = self.sync_from_gbf_wiki(
                    proxy=proxy,
                    on_progress=on_progress,
                    cancel_ev=self._wiki_cancel_ev,
                )
                if stats.get("cancelled"):
                    msg = "已取消 Wiki 补全"
                    ok = False
                else:
                    msg = f"Wiki 补全完成：匹配 {stats['parsed']} 个副本，更新 {stats['updated']} 条"
                    ok = True
            except (urllib.error.URLError, OSError, ValueError) as exc:
                msg = f"Wiki 补全失败：{exc}"
                if self.log is not None:
                    self.log.warn("RaidDB", msg)
            except Exception as exc:  # noqa: BLE001
                msg = f"Wiki 补全异常：{exc}"
                if self.log is not None:
                    self.log.error("RaidDB", msg)
            finally:
                with self._wiki_sync_lock:
                    self._wiki_syncing = False
                    self._wiki_status = msg
                if on_done is not None:
                    try:
                        on_done(ok, msg)
                    except Exception:  # noqa: BLE001
                        pass

        threading.Thread(target=_worker, name="raid-wiki-sync", daemon=True).start()
        return True

    def cancel_wiki_sync(self) -> None:
        self._wiki_cancel_ev.set()

    # ---------------- query & matching APIs ----------------

    def get(self, quest_id: str) -> RaidEntry | None:
        qid = str(quest_id or "").strip()
        if not qid:
            return None
        with self._lock:
            return self._entries.get(qid)

    def all_entries(self) -> list[RaidEntry]:
        with self._lock:
            return list(self._entries.values())

    def all_groups(self, category: str = "all") -> list[RaidGroup]:
        cat = str(category or "all").strip().lower()
        with self._lock:
            groups = list(self._groups.values())
            if cat != "all":
                groups = [g for g in groups if g.category == cat]
            return sorted(groups, key=lambda g: (g.category, g.order, g.group_id))

    def get_all_tags(self) -> list[str]:
        with self._lock:
            tags = list(PRESET_TAGS)
            seen = set(tags)
            extra: list[str] = []
            for e in self._entries.values():
                for t in e.tags:
                    if t and t not in seen:
                        seen.add(t)
                        extra.append(t)
            return tags + sorted(extra)

    def find_by_chapter_name(self, name: str) -> RaidEntry | None:
        raw = str(name or "").strip()
        if not raw:
            return None
        norm = normalize_text(raw)
        comp = compact_norm(raw)
        with self._lock:
            for e in self._entries.values():
                if e.chapter_name == raw:
                    return e
            for e in self._entries.values():
                if e.chapter_name and normalize_text(e.chapter_name) == norm:
                    return e
            for e in self._entries.values():
                if e.chapter_name and compact_norm(e.chapter_name) == comp:
                    return e
        return None

    def find_by_boss_name(self, name: str) -> RaidEntry | None:
        raw = str(name or "").strip()
        if not raw:
            return None
        norm = normalize_text(raw)
        with self._lock:
            for e in self._entries.values():
                if raw in e.boss_names:
                    return e
            for e in self._entries.values():
                for b in e.boss_names:
                    bn = normalize_text(b)
                    if bn == norm or (norm and norm in bn) or (bn and bn in norm):
                        return e
        return None

    def find_for_boss_entry(self, entry_str: str) -> RaidEntry | None:
        """兼容 boss_refresh_list 中的 `qid:<id>`、Boss 名称或 chapterName。"""
        s = str(entry_str or "").strip()
        if not s:
            return None
        if s.lower().startswith("qid:"):
            return self.get(s[4:].strip())
        hit = self.find_by_boss_name(s)
        if hit is not None:
            return hit
        return self.find_by_chapter_name(s)

    def search(
        self,
        query: str = "",
        *,
        category: str = "all",
        tag: str = "",
    ) -> list[RaidEntry]:
        q_norm = normalize_text(query)
        q_comp = compact_norm(query)
        cat = str(category or "all").strip().lower()
        t_filter = str(tag or "").strip()

        with self._lock:
            entries = list(self._entries.values())

        out: list[RaidEntry] = []
        for e in entries:
            if cat != "all" and e.category != cat:
                continue
            if t_filter and t_filter not in e.tags:
                continue
            if q_norm:
                fields = [
                    e.quest_id,
                    e.chapter_name,
                    e.note,
                    e.group_name,
                    *e.boss_names,
                    *e.aliases,
                    *e.tags,
                ]
                matched = False
                for f in fields:
                    if not f:
                        continue
                    fn = normalize_text(f)
                    if q_norm in fn or (q_comp and q_comp in compact_norm(f)):
                        matched = True
                        break
                if not matched:
                    continue
            out.append(e)

        cat_rank = {"unlimited": 0, "high": 1, "normal": 2, "event": 3}
        out.sort(
            key=lambda x: (
                cat_rank.get(x.category, 9),
                -x.farm_count if x.category == "event" else 0,
                x.group_id or "99999",
                x.quest_id,
            )
        )
        return out

    # ---------------- user editing ----------------

    def update_user_fields(
        self,
        quest_id: str,
        *,
        note: str | None = None,
        tags: list[str] | None = None,
        aliases: list[str] | None = None,
        boss_names: list[str] | None = None,
        chapter_name: str | None = None,
        category: str | None = None,
    ) -> RaidEntry | None:
        qid = str(quest_id or "").strip()
        if not qid:
            return None
        with self._lock:
            entry = self._entries.get(qid)
            if entry is None:
                return None
            if note is not None:
                entry.note = str(note).strip()
                entry.user_locked["note"] = True
            if tags is not None:
                entry.tags = _dedup_str_list(tags)
                entry.user_locked["tags"] = True
            if aliases is not None:
                entry.aliases = _dedup_str_list(aliases)
                entry.user_locked["aliases"] = True
            if boss_names is not None:
                entry.boss_names = _dedup_str_list(boss_names)
                entry.user_locked["boss_names"] = True
            if chapter_name is not None:
                entry.chapter_name = str(chapter_name).strip()
                entry.user_locked["chapter_name"] = True
            if category is not None:
                c = str(category).strip().lower()
                if c in _VALID_CATEGORIES:
                    entry.category = c
                    entry.user_locked["category"] = True
            entry.updated_at = _now_iso()
        self.save()
        return entry

    def batch_update_tags(
        self,
        quest_ids: list[str] | set[str],
        *,
        add_tag: str = "",
        remove_tag: str = "",
    ) -> int:
        add_t = str(add_tag or "").strip()
        rem_t = str(remove_tag or "").strip()
        if not add_t and not rem_t:
            return 0
        count = 0
        with self._lock:
            for qid in quest_ids:
                entry = self._entries.get(str(qid or "").strip())
                if entry is None:
                    continue
                changed = False
                if add_t and add_t not in entry.tags:
                    entry.tags.append(add_t)
                    changed = True
                if rem_t and rem_t in entry.tags:
                    entry.tags = [t for t in entry.tags if t != rem_t]
                    changed = True
                if changed:
                    entry.user_locked["tags"] = True
                    entry.updated_at = _now_iso()
                    count += 1
        if count > 0:
            self.save()
        return count
