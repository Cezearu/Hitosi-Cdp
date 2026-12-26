"""GBF 副本与 Boss 数据库（RaidCatalog v2）— 纯被动游戏捕获 + 统一活动与合集 + 隐藏过滤。

设计要点：
  1. 以 `quest_id` 为唯一主键，彻底分离三大作用域：
     - `multi`：常驻多人自发（normal / high / unlimited），完全以游戏实时
       `/rest/quest/multi/stage_list/{1|2|4}` 与 `stage_detail` 为准，支持未来新增分区自动扩行，
       个人分区备注 `user_note` 绑定在 `group_id` 上永不串位；
     - `event`：统一「限时活动与合集（RaidCollection）」，支持按期次三级下钻（活动 → 各期 → 副本）
       与扁平自建合集二级直达（不强制绑定 `#event/*`，如特殊星本）；所有模板可编辑、改前缀、
       一键合并学习新前缀、安全删除；
     - `unclassified`：复刻 / Extra / Free Quest / 木人等杂项，支持一键归档或隐藏。
  2. 停用 gbf.wiki 全量拉取与错误静态映射，副本主标题固定为游戏拉取的纯日文原名 `chapter_name`，
     备注与别名完全由用户手动维护；
  3. 路由上下文自动归档 + Banner 零开销被动嗅探：监听 `#event/<prefix><num>` 跳转链与静态图 URL，
     自动建档、自动归类副本、自动收集候选 Banner，无需硬编码新活动；
  4. 隐藏保护（`hidden`）与用户编辑锁定（`user_locked`）：一次性副本（如战货 Proud）或临时本
     可一键从副本目录隐藏并随时恢复，且不影响肝度统计面板展示。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from core.logger import LogBus
from core.network_bus import ApiJsonEvent, BattleStartEvent, NetworkBus
from core.wiki_host_lookup import normalize_host_hash

__all__ = [
    "RaidEntry",
    "RaidGroup",
    "RaidCollection",
    "EventEdition",
    "RaidCatalog",
    "PRESET_TAGS",
    "CATEGORY_LABELS",
    "STAGE_TYPE_TO_CATEGORY",
    "DEFAULT_COLLECTIONS",
    "normalize_text",
    "compact_norm",
    "is_exact_boss_name",
]

PRESET_TAGS: tuple[str, ...] = (
    "月末战货",
    "古战场",
    "四象",
    "神灭战",
    "特殊本",
    "金本",
    "沙漏本",
    "高难",
)

CATEGORY_LABELS: list[tuple[str, str]] = [
    ("all", "全部"),
    ("normal", "NORMAL"),
    ("high", "HIGH LEVEL"),
    ("unlimited", "UNLIMITED"),
    ("event", "活动与合集"),
]

# 实测确认：Unlimited 对应 /rest/quest/multi/stage_list/4（不是 3）
STAGE_TYPE_TO_CATEGORY: dict[str, str] = {
    "1": "normal",
    "2": "high",
    "4": "unlimited",
}

_VALID_CATEGORIES = {"normal", "high", "unlimited", "event"}
_VALID_SCOPES = {"multi", "event", "unclassified"}
_VALID_COLL_MODES = {"editions", "flat"}

_STAGE_LIST_RE = re.compile(r"/rest/quest/multi/stage_list/(\d+)", re.I)
_STAGE_DETAIL_RE = re.compile(r"/rest/quest/multi/stage_detail/(\d+)(?:/\d+)?/(\d+)", re.I)
_QUEST_SETTING_RE = re.compile(r"/rest/quest/assist/search/quest_setting", re.I)
_QUEST_DATA_RE = re.compile(r"/quest/quest_data(?:/(\d+))?", re.I)
_REST_EVENT_QLIST_RE = re.compile(r"^/rest/([a-z][a-z0-9_]*)/top/quest_list(?:/|$)", re.I)
_SUPPORTER_API_RE = re.compile(r"^/quest/content/supporter/(\d+)(?:/|$)", re.I)
_BACK_LINK_EVENT_RE = re.compile(r"^#?event/([a-z][a-z0-9_]*)(?:/|$)", re.I)

_EVENT_HASH_RE = re.compile(r"^#event/([a-z][a-z0-9_]*)(?:/|$)", re.I)
_EVENT_SLUG_NUM_RE = re.compile(r"^([a-z][a-z0-9_]*?)(\d+)$", re.I)
_ASSET_EVENT_DIR_RE = re.compile(r"/events?/([a-z][a-z0-9_]*?)(?:(\d+))?(?:/|$)", re.I)
_NON_EVENT_SLUGS = frozenset({
    "top", "index", "list", "history", "archive", "detail", "result", "help", "notice",
})
_SUPPORTER_QID_RE = re.compile(r"^#quest/supporter/(\d+)(?:/(\d+))?(?:/|$)", re.I)
_SUPPORTER_STR_QID_RE = re.compile(r"^#quest/supporter/str_params/.*?(?:^|[&?])quest_id=(\d+)", re.I)
_EXTRA_HASH_RE = re.compile(r"^#quest/extra(?:/|$)", re.I)
_NON_EVENT_RESET_RE = re.compile(
    r"^#(?:mypage|quest/(?:index|extra|free|island|assist|multi|stage|main)|lobby|casino|arcarum|replicard|cooperate)(?:/|$)",
    re.I,
)
_EXTRA_COLLECTION_ID = "extra"
_EXTRA_QUEST_TYPES = frozenset({"5", "22"})
_SKIP_QID_RE = re.compile(r"quest_id=(\d+)", re.I)

_LV_BOSS_RE = re.compile(r"^lv\d+\s+\S+", re.I)
_COMPACT_STRIP_RE = re.compile(r"[\s・、：:_\-/（）()「」『』.,!?！？　]+")

_BJ_TZ = timezone(timedelta(hours=8))

# 默认预留的活动大类模板（全部为普通本地数据，可在 UI 自由编辑、改前缀、合并、删除）
DEFAULT_COLLECTIONS: list[dict[str, Any]] = [
    {
        "collection_id": "treasureraid",
        "name": "月末战货",
        "mode": "editions",
        "hash_prefixes": ["treasureraid"],
        "banner_url": "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/treasureraid179/banner_event_start_4.png",
        "order": 10,
    },
    {
        "collection_id": "teamraid",
        "name": "星之古战场",
        "mode": "editions",
        "hash_prefixes": ["teamraid"],
        "banner_url": "",
        "order": 20,
    },
    {
        "collection_id": "advent",
        "name": "四象降临",
        "mode": "editions",
        "hash_prefixes": ["advent"],
        "banner_url": "",
        "order": 30,
    },
    {
        "collection_id": "terra",
        "name": "神灭战",
        "mode": "editions",
        "hash_prefixes": ["godslayer", "terra"],
        "banner_url": "",
        "order": 40,
    },
    {
        "collection_id": "proving",
        "name": "勇气战 / 连战",
        "mode": "editions",
        "hash_prefixes": ["proving", "tower"],
        "banner_url": "",
        "order": 50,
    },
    {
        "collection_id": "extra",
        "name": "Extra / 特殊本",
        "mode": "flat",
        "hash_prefixes": [],
        "banner_url": "",
        "order": 60,
    },
]

_TREASURERAID179_BANNER_MULTI = (
    "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/event/"
    "treasureraid179/assets/other/98053/banner_multi.png"
)
_TREASURERAID179_BANNER_START = (
    "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/"
    "events/treasureraid179/banner_event_start_4.png"
)
_TREASURERAID179_DIFF_MAP: dict[str, str] = {
    "980501": "PROUD",
    "980511": "HELL·扫荡",
    "980521": "VH·门票",
    "980531": "EX",
    "980541": "HL",
}

# 旧 raid_seed.json 已知被错误 quest_id 污染的条目，在 v1->v2 清洗时修复
_POLLUTED_V1_SEED_BOSS_MAP: dict[str, set[str]] = {
    "303291": {"Lv250 ルシファー"},
    "305161": {"Lv250 ベルゼバブ"},
    "305241": {"Lv250 ベリアル"},
    "305251": {"Lv300 スーパーアルティメットバハムート"},
}


def normalize_text(s: str | None) -> str:
    """NFKC 全半角统一 + 去首尾空白 + 小写，用于全角/半角混合检索与匹配。"""
    return unicodedata.normalize("NFKC", str(s or "")).strip().lower()


def compact_norm(s: str | None) -> str:
    """去除空白与中点/括号/冒号等常见分隔符的紧凑归一化串。"""
    return _COMPACT_STRIP_RE.sub("", normalize_text(s))


def is_exact_boss_name(s: str | None) -> bool:
    """严格判断是否为标准战内 Boss 名（必须以 LvXXX 开头）。"""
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


def _dedup_prefix_list(items: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(items, (list, tuple)):
        return out
    for raw in items:
        s = re.sub(r"^#?event/", "", str(raw or "").strip().lower()).strip("/* ")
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


def _now_ym() -> str:
    return datetime.now(timezone.utc).astimezone(_BJ_TZ).strftime("%Y-%m")


def _clean_boss_str(s: str) -> str:
    """清除旧 Wiki 残留的 HTML 注释尾巴（如 '<!--'）。"""
    cleaned = re.sub(r"<!--.*$", "", str(s or "")).strip()
    return cleaned


@dataclass
class RaidGroup:
    group_id: str
    category: str = "high"
    group_name: str = ""
    group_thumb: str = ""
    order: int = 0
    user_note: str = ""
    is_new: bool = False
    active: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "category": self.category,
            "group_name": self.group_name,
            "group_thumb": self.group_thumb,
            "order": self.order,
            "user_note": self.user_note,
            "is_new": bool(self.is_new),
            "active": bool(self.active),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RaidGroup | None:
        gid = str(raw.get("group_id") or "").strip()
        if not gid:
            return None
        cat = str(raw.get("category") or "high").strip().lower()
        if cat not in ("normal", "high", "unlimited"):
            cat = "high"
        return cls(
            group_id=gid,
            category=cat,
            group_name=str(raw.get("group_name") or "").strip(),
            group_thumb=str(raw.get("group_thumb") or "").strip(),
            order=_safe_int(raw.get("order"), 0),
            user_note=str(raw.get("user_note") or "").strip(),
            is_new=bool(raw.get("is_new", False)),
            active=bool(raw.get("active", True)),
        )


@dataclass
class RaidCollection:
    """统一「限时活动与合集」一级入口：支持按期次分组（editions）与扁平自建合集（flat）。"""

    collection_id: str
    name: str
    mode: str = "editions"  # "editions" | "flat"
    hash_prefixes: list[str] = field(default_factory=list)
    banner_url: str = ""
    banner_locked: bool = False
    order: int = 0
    auto_discovered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "collection_id": self.collection_id,
            "name": self.name,
            "mode": self.mode,
            "hash_prefixes": list(self.hash_prefixes),
            "banner_url": self.banner_url,
            "banner_locked": bool(self.banner_locked),
            "order": self.order,
            "auto_discovered": bool(self.auto_discovered),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RaidCollection | None:
        cid = str(raw.get("collection_id") or "").strip()
        name = str(raw.get("name") or "").strip()
        if not cid or not name:
            return None
        mode = str(raw.get("mode") or "editions").strip().lower()
        if mode not in _VALID_COLL_MODES:
            mode = "editions"
        return cls(
            collection_id=cid,
            name=name,
            mode=mode,
            hash_prefixes=_dedup_prefix_list(raw.get("hash_prefixes")),
            banner_url=str(raw.get("banner_url") or "").strip(),
            banner_locked=bool(raw.get("banner_locked", False)),
            order=_safe_int(raw.get("order"), 0),
            auto_discovered=bool(raw.get("auto_discovered", False)),
        )


@dataclass
class EventEdition:
    """周期性限时活动的某一具体期次（如 treasureraid179）。"""

    edition_id: str
    collection_id: str
    edition_no: int = 0
    title: str = ""
    period_month: str = ""
    banner_url: str = ""
    candidate_banners: list[str] = field(default_factory=list)
    banner_locked: bool = False
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "collection_id": self.collection_id,
            "edition_no": self.edition_no,
            "title": self.title,
            "period_month": self.period_month,
            "banner_url": self.banner_url,
            "candidate_banners": list(self.candidate_banners),
            "banner_locked": bool(self.banner_locked),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EventEdition | None:
        eid = str(raw.get("edition_id") or "").strip()
        cid = str(raw.get("collection_id") or "").strip()
        if not eid or not cid:
            return None
        return cls(
            edition_id=eid,
            collection_id=cid,
            edition_no=max(0, _safe_int(raw.get("edition_no"), 0)),
            title=str(raw.get("title") or "").strip() or eid,
            period_month=str(raw.get("period_month") or "").strip(),
            banner_url=str(raw.get("banner_url") or "").strip(),
            candidate_banners=_dedup_str_list(raw.get("candidate_banners")),
            banner_locked=bool(raw.get("banner_locked", False)),
            updated_at=str(raw.get("updated_at") or "").strip(),
        )


@dataclass
class RaidEntry:
    quest_id: str
    chapter_name: str = ""
    boss_names: list[str] = field(default_factory=list)
    boss_img_id: str = ""
    quest_thumb: str = ""
    scope: str = "unclassified"  # "multi" | "event" | "unclassified"
    category: str = "event"      # "normal" | "high" | "unlimited" | "event"
    group_id: str = ""
    group_name: str = ""
    group_thumb: str = ""
    collection_id: str = ""
    edition_id: str = ""
    difficulty_tag: str = ""
    ap: int = 0
    bp: int = 0
    max_players: int = 0
    level: str = ""
    element: str = ""
    aliases: list[str] = field(default_factory=list)
    note: str = ""
    tags: list[str] = field(default_factory=list)
    hidden: bool = False
    sources: list[str] = field(default_factory=list)
    user_locked: dict[str, bool] = field(default_factory=dict)
    host_url: str = ""
    host_url_source: str = ""      # "" | "game_verified" | "manual" | "wiki_unverified"
    host_url_verified: bool = False
    daily_host_limit: int = 0
    updated_at: str = ""
    farm_count: int = 0  # 运行期辅助统计（不写入 raid_catalog.json）

    @property
    def primary_boss_name(self) -> str:
        return self.boss_names[0] if self.boss_names else ""

    @property
    def display_title(self) -> str:
        """副本库统一展示游戏日文原名，不拼接/覆盖备注与别名。"""
        return self.chapter_name or self.primary_boss_name or f"副本 #{self.quest_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "quest_id": self.quest_id,
            "chapter_name": self.chapter_name,
            "boss_names": list(self.boss_names),
            "boss_img_id": self.boss_img_id,
            "quest_thumb": self.quest_thumb,
            "scope": self.scope,
            "category": self.category,
            "group_id": self.group_id,
            "group_name": self.group_name,
            "group_thumb": self.group_thumb,
            "collection_id": self.collection_id,
            "edition_id": self.edition_id,
            "difficulty_tag": self.difficulty_tag,
            "ap": self.ap,
            "bp": self.bp,
            "max_players": self.max_players,
            "level": self.level,
            "element": self.element,
            "aliases": list(self.aliases),
            "note": self.note,
            "tags": list(self.tags),
            "hidden": bool(self.hidden),
            "sources": list(self.sources),
            "user_locked": {str(k): bool(v) for k, v in self.user_locked.items() if v},
            "host_url": self.host_url,
            "host_url_source": self.host_url_source,
            "host_url_verified": bool(self.host_url_verified),
            "daily_host_limit": max(0, int(self.daily_host_limit or 0)),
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
        scope = str(raw.get("scope") or "").strip().lower()
        if scope not in _VALID_SCOPES:
            if cat in ("normal", "high", "unlimited"):
                scope = "multi"
            elif raw.get("collection_id") or raw.get("edition_id"):
                scope = "event"
            else:
                scope = "unclassified"
        locked_raw = raw.get("user_locked")
        locked = (
            {str(k): bool(v) for k, v in locked_raw.items() if v}
            if isinstance(locked_raw, dict)
            else {}
        )
        return cls(
            quest_id=qid,
            chapter_name=str(raw.get("chapter_name") or "").strip(),
            boss_names=_dedup_str_list([_clean_boss_str(b) for b in (raw.get("boss_names") or [])]),
            boss_img_id=str(raw.get("boss_img_id") or "").strip(),
            quest_thumb=str(raw.get("quest_thumb") or "").strip(),
            scope=scope,
            category=cat,
            group_id=str(raw.get("group_id") or "").strip(),
            group_name=str(raw.get("group_name") or "").strip(),
            group_thumb=str(raw.get("group_thumb") or "").strip(),
            collection_id=str(raw.get("collection_id") or "").strip(),
            edition_id=str(raw.get("edition_id") or "").strip(),
            difficulty_tag=str(raw.get("difficulty_tag") or "").strip(),
            ap=max(0, _safe_int(raw.get("ap"), 0)),
            bp=max(0, _safe_int(raw.get("bp"), 0)),
            max_players=max(0, _safe_int(raw.get("max_players"), 0)),
            level=str(raw.get("level") or "").strip(),
            element=str(raw.get("element") or "").strip().lower(),
            aliases=_dedup_str_list(raw.get("aliases")),
            note=str(raw.get("note") or "").strip(),
            tags=_dedup_str_list(raw.get("tags")),
            hidden=bool(raw.get("hidden", False)),
            sources=_dedup_str_list(raw.get("sources")),
            user_locked=locked,
            host_url=normalize_host_hash(raw.get("host_url")),
            host_url_source=str(raw.get("host_url_source") or "").strip(),
            host_url_verified=bool(raw.get("host_url_verified", False)) and bool(normalize_host_hash(raw.get("host_url"))),
            daily_host_limit=max(0, _safe_int(raw.get("daily_host_limit"), 0)),
            updated_at=str(raw.get("updated_at") or "").strip(),
            farm_count=max(0, _safe_int(raw.get("farm_count"), 0)),
        )


class RaidCatalog:
    """线程安全的本地副本知识库 v2（持久化至 data/raid_catalog.json）。"""

    SCHEMA_VERSION = 2
    EVENT_CTX_TTL_S = 600.0
    BANNER_SNIFF_TTL_S = 180.0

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
        self._collections: dict[str, RaidCollection] = {}
        self._editions: dict[str, EventEdition] = {}
        self._version = 0
        self._passive_captures = 0
        self._listeners: list[Callable[[int], None]] = []
        self._watched_networks: set[int] = set()
        self._watched_sessions: set[int] = set()

        # 当前活跃的活动页路由上下文：(prefix, edition_no, edition_id, collection_id, monotonic_ts)
        self._active_event_ctx: tuple[str, int, str, str, float] | None = None
        # 当活动路由本身不带数字期号（如 #event/godslayer），Banner 路径常带独立期号（如 /events/godslayer18001/）
        self._active_event_fuzzy_banner: bool = False
        # 当前活跃的 Extra/特殊本路由上下文时间戳（用于将 #quest/extra 进入的副本归入「Extra / 特殊本」扁平合集）
        self._active_extra_ctx_ts: float = 0.0
        self._last_supporter_qid: str = ""
        self._loaded_schema_version = 0
        self._initialized_collections = False
        self._extra_default_seeded = False

        self.load()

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
    def active_event_edition_id(self) -> str:
        with self._lock:
            if not self._active_event_ctx:
                return ""
            _, _, eid, _, ts = self._active_event_ctx
            if (time.monotonic() - ts) > self.EVENT_CTX_TTL_S:
                return ""
            return eid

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

    # ---------------- persistence & v1->v2 migration ----------------

    def load(self) -> None:
        need_save = False
        with self._lock:
            if not self.path.exists():
                self._ensure_default_collections_unlocked()
                need_save = True
            else:
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError(f"顶层应为 JSON 对象，实际为 {type(raw).__name__}")

                    schema_ver = _safe_int(raw.get("version"), 1)
                    self._loaded_schema_version = schema_ver

                    for g_raw in raw.get("groups") or []:
                        if isinstance(g_raw, dict):
                            g = RaidGroup.from_dict(g_raw)
                            if g is not None:
                                self._groups[g.group_id] = g

                    colls_raw = raw.get("collections")
                    if isinstance(colls_raw, list):
                        self._initialized_collections = True
                        for c_raw in colls_raw:
                            if isinstance(c_raw, dict):
                                c = RaidCollection.from_dict(c_raw)
                                if c is not None:
                                    self._collections[c.collection_id] = c
                    self._extra_default_seeded = bool(raw.get("extra_default_seeded", False)) or (
                        _EXTRA_COLLECTION_ID in self._collections
                    )

                    for ed_raw in raw.get("editions") or []:
                        if isinstance(ed_raw, dict):
                            ed = EventEdition.from_dict(ed_raw)
                            if ed is not None:
                                self._editions[ed.edition_id] = ed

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
                except (OSError, ValueError, TypeError) as exc:
                    from core.config import backup_corrupt_file

                    bak = backup_corrupt_file(self.path)
                    bak_note = f"（已隔离备份至 {bak.name}）" if bak is not None else ""
                    if self.log is not None:
                        self.log.warn("RaidDB", f"读取副本库失败，已回退默认集合{bak_note}: {exc}")
                    self._groups.clear()
                    self._collections.clear()
                    self._editions.clear()
                    self._entries.clear()
                    self._initialized_collections = False
                    self._ensure_default_collections_unlocked()
                    return

                if schema_ver < self.SCHEMA_VERSION:
                    self._backup_before_migration()
                    self._migrate_v1_to_v2_unlocked()
                    need_save = True
                elif not self._initialized_collections:
                    self._ensure_default_collections_unlocked()
                    need_save = True

                # 兼容旧默认模板：若神灭战仍停留在旧前缀 ["terra"]，自动补全真实路由前缀 "godslayer"
                terra_coll = self._collections.get("terra")
                if terra_coll is not None and terra_coll.hash_prefixes == ["terra"]:
                    terra_coll.hash_prefixes = ["godslayer", "terra"]
                    need_save = True

                # 一次性补齐默认扁平合集「Extra / 特殊本」，并将先前因串台误归入活动期的 /22 特殊本移回
                if not self._extra_default_seeded:
                    self._extra_default_seeded = True
                    self._ensure_extra_collection_unlocked()
                    for ent in self._entries.values():
                        if ent.scope == "multi" or ent.user_locked.get("scope"):
                            continue
                        m_ex = _SUPPORTER_QID_RE.match(ent.host_url or "")
                        if m_ex and (m_ex.group(2) or "") == "22":
                            if ent.collection_id != _EXTRA_COLLECTION_ID or ent.edition_id:
                                ent.scope = "event"
                                ent.category = "event"
                                ent.collection_id = _EXTRA_COLLECTION_ID
                                ent.edition_id = ""
                                ent.updated_at = _now_iso()
                    need_save = True

        if need_save:
            self.save()

    def _backup_before_migration(self) -> None:
        if not self.path.exists():
            return
        bak = self.path.with_name(f"{self.path.stem}.v1.bak.json")
        if bak.exists():
            return
        try:
            shutil.copy2(self.path, bak)
            if self.log is not None:
                self.log.info("RaidDB", f"已备份旧版副本库至 {bak.name}")
        except OSError:
            pass

    def _ensure_default_collections_unlocked(self) -> None:
        if self._initialized_collections:
            return
        self._initialized_collections = True
        self._extra_default_seeded = True
        for raw in DEFAULT_COLLECTIONS:
            c = RaidCollection.from_dict(raw)
            if c is not None and c.collection_id not in self._collections:
                self._collections[c.collection_id] = c

    def _ensure_extra_collection_unlocked(self) -> RaidCollection:
        coll = self._collections.get(_EXTRA_COLLECTION_ID)
        if coll is not None:
            return coll
        coll = RaidCollection(
            collection_id=_EXTRA_COLLECTION_ID,
            name="Extra / 特殊本",
            mode="flat",
            hash_prefixes=[],
            banner_url="",
            order=60,
            auto_discovered=False,
        )
        self._collections[_EXTRA_COLLECTION_ID] = coll
        return coll

    def _migrate_v1_to_v2_unlocked(self) -> None:
        """v1 -> v2 一次性数据清洗：移除 Wiki 垃圾与错配 seed，清空旧别名/备注，初始化活动模板。"""
        self._ensure_default_collections_unlocked()

        # 1. 清理被旧 seed 污染的 group_name（个人备注留空由用户自定义）
        for g in self._groups.values():
            g.group_name = ""
            g.is_new = False
            g.active = True

        # 2. 剔除纯 wiki / 纯 seed 废记录，清洗其余条目的旧备注与错配别名
        kept: dict[str, RaidEntry] = {}
        removed = 0
        for qid, e in self._entries.items():
            src_set = set(e.sources)
            has_real_source = bool(src_set & {"game_api", "game_battle", "game_assist", "farm_stats"})
            if not has_real_source:
                removed += 1
                continue

            # 清空全部旧备注、自动别名、自动标签，由用户重新按需维护
            e.note = ""
            e.aliases = []
            e.tags = []
            e.user_locked = {}
            e.group_name = ""

            # 清理已知被旧 seed 错配的 boss_names
            polluted = _POLLUTED_V1_SEED_BOSS_MAP.get(qid)
            if polluted:
                e.boss_names = [b for b in e.boss_names if b not in polluted]
            e.boss_names = _dedup_str_list([_clean_boss_str(b) for b in e.boss_names])

            # 去除来源里的 wiki / seed 历史印记
            e.sources = [s for s in e.sources if s not in ("wiki", "seed")]

            # 统一 scope 划分
            if e.category in ("normal", "high", "unlimited") and e.group_id:
                e.scope = "multi"
            else:
                e.scope = "unclassified"
                e.category = "event"

            kept[qid] = e

        self._entries = kept

        # 3. 若本地已有 9805xx（第 179 期月末战货）记录，自动建期次并归档
        tr179_qids = [qid for qid in self._entries if qid in _TREASURERAID179_DIFF_MAP]
        if tr179_qids:
            if "treasureraid" not in self._collections:
                c0 = RaidCollection.from_dict(DEFAULT_COLLECTIONS[0])
                if c0 is not None:
                    self._collections[c0.collection_id] = c0
            ed = self._editions.get("treasureraid179")
            if ed is None:
                ed = EventEdition(
                    edition_id="treasureraid179",
                    collection_id="treasureraid",
                    edition_no=179,
                    title="月末战货 #179",
                    period_month=_now_ym(),
                    banner_url=_TREASURERAID179_BANNER_MULTI,
                    candidate_banners=[_TREASURERAID179_BANNER_MULTI, _TREASURERAID179_BANNER_START],
                    updated_at=_now_iso(),
                )
                self._editions[ed.edition_id] = ed
            for qid in tr179_qids:
                ent = self._entries[qid]
                ent.scope = "event"
                ent.category = "event"
                ent.collection_id = "treasureraid"
                ent.edition_id = "treasureraid179"
                ent.difficulty_tag = _TREASURERAID179_DIFF_MAP.get(qid, "")

        if self.log is not None:
            self.log.info(
                "RaidDB",
                f"副本库已升级至 v2：清理旧 Wiki/基线条目 {removed} 条，保留实战有效条目 {len(self._entries)} 条",
            )

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": self.SCHEMA_VERSION,
                "extra_default_seeded": bool(self._extra_default_seeded),
                "updated_at": _now_iso(),
                "groups": [
                    g.to_dict()
                    for g in sorted(self._groups.values(), key=lambda x: (x.category, x.order, x.group_id))
                ],
                "collections": [
                    c.to_dict()
                    for c in sorted(self._collections.values(), key=lambda x: (x.order, x.collection_id))
                ],
                "editions": [
                    ed.to_dict()
                    for ed in sorted(
                        self._editions.values(),
                        key=lambda x: (x.collection_id, -x.edition_no, x.edition_id),
                    )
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

    # ---------------- entry merge ----------------

    def _merge_entry_unlocked(
        self,
        patch: dict[str, Any],
        *,
        source: str,
        priority: int = 2,
    ) -> bool:
        """非破坏式合并一条副本记录，严格尊重 user_locked 与 hidden 保护。

        priority 约定：
          1 = farm_stats（历史刷本导入，仅填空）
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
            scope = str(patch.get("scope") or "").strip().lower()
            if scope not in _VALID_SCOPES:
                scope = "multi" if cat in ("normal", "high", "unlimited") else "unclassified"
            entry = RaidEntry(quest_id=qid, scope=scope, category=cat)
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

        _set_str("chapter_name", patch.get("chapter_name"), force=(priority >= 3))
        _set_str("quest_thumb", patch.get("quest_thumb"), force=(priority >= 3))
        _set_str("group_id", patch.get("group_id"), force=(priority >= 3))
        _set_str("group_thumb", patch.get("group_thumb"), force=(priority >= 3))
        _set_str("level", patch.get("level"), force=(priority >= 3))
        _set_str("element", str(patch.get("element") or "").lower(), force=False)
        _set_str("boss_img_id", patch.get("boss_img_id"), force=False)

        _set_int("ap", patch.get("ap"), force=(priority >= 3))
        _set_int("bp", patch.get("bp"), force=(priority >= 3))
        _set_int("max_players", patch.get("max_players"), force=False)
        _set_int("daily_host_limit", patch.get("daily_host_limit"), force=(priority >= 3))

        new_cat = str(patch.get("category") or "").strip().lower()
        if new_cat in ("normal", "high", "unlimited") and not entry.user_locked.get("category"):
            if entry.category != new_cat and (entry.category == "event" or priority >= 3):
                entry.category = new_cat
                changed = True
            if not entry.user_locked.get("scope") and entry.scope != "multi":
                entry.scope = "multi"
                entry.collection_id = ""
                entry.edition_id = ""
                changed = True

        if not entry.user_locked.get("boss_names"):
            incoming_bosses = _dedup_str_list([_clean_boss_str(b) for b in (patch.get("boss_names") or [])])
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

        if source and source not in entry.sources:
            entry.sources.append(source)
            changed = True

        if changed:
            entry.updated_at = _now_iso()
        return changed

    # ---------------- passive event routing & banner sniffing ----------------

    def attach_session(self, session: Any) -> None:
        sid = id(session)
        with self._lock:
            if sid in self._watched_sessions:
                return
            self._watched_sessions.add(sid)
        if hasattr(session, "add_hash_listener"):
            session.add_hash_listener(self.on_hash_changed)
        cur_hash = str(getattr(session, "current_hash", "") or "").strip()
        if cur_hash:
            self.on_hash_changed("", cur_hash)

    def attach_network(self, network: NetworkBus) -> None:
        nid = id(network)
        with self._lock:
            if nid in self._watched_networks:
                return
            self._watched_networks.add(nid)
        network.subscribe_api_json(self.on_api_json)
        network.subscribe_battle_start(self.on_battle_start)
        if hasattr(network, "subscribe_asset_url"):
            network.subscribe_asset_url(self.on_asset_url)
        sess = getattr(network, "session", None)
        if sess is not None and getattr(sess, "role", "main") == "main":
            self.attach_session(sess)

    def _find_collection_by_prefix_unlocked(self, prefix: str) -> RaidCollection | None:
        p = prefix.strip().lower()
        for c in self._collections.values():
            if p in c.hash_prefixes:
                return c
        return None

    @staticmethod
    def _parse_event_slug(slug: str) -> tuple[str, int, str]:
        """解析 `#event/<slug>`：兼容带期号（treasureraid179）与无期号（godslayer）。"""
        s = str(slug or "").strip().lower()
        if not s:
            return "", 0, ""
        m = _EVENT_SLUG_NUM_RE.match(s)
        if m:
            prefix = m.group(1).lower()
            num_str = m.group(2)
            return prefix, _safe_int(num_str, 0), f"{prefix}{num_str}"
        return s, 0, ""

    def _find_recent_edition_for_collection_unlocked(self, collection_id: str) -> EventEdition | None:
        """为无数字期号的活动路由（如 #event/godslayer）优先复用当月或近 21 天内活跃期次。"""
        cur_ym = _now_ym()
        cur_mon = str(int(cur_ym.split("-")[1]))
        now_utc = datetime.now(timezone.utc)
        candidates: list[tuple[int, str, EventEdition]] = []
        for ed in self._editions.values():
            if ed.collection_id != collection_id:
                continue
            pm = str(ed.period_month or "").strip()
            score = 0
            if pm == cur_ym or pm == cur_mon or pm == cur_ym.split("-")[1]:
                score = 2
            elif ed.updated_at:
                try:
                    dt = datetime.fromisoformat(ed.updated_at.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if (now_utc - dt) <= timedelta(days=21):
                        score = 1
                except ValueError:
                    pass
            if score > 0:
                candidates.append((score, ed.updated_at or "", ed))
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return candidates[0][2]

    def _ensure_event_edition_unlocked(
        self,
        prefix: str,
        edition_no: int,
        edition_id: str,
    ) -> tuple[RaidCollection | None, EventEdition | None, bool]:
        changed = False
        coll = self._find_collection_by_prefix_unlocked(prefix)
        if coll is None:
            if not edition_id and prefix in _NON_EVENT_SLUGS:
                return None, None, False
            cid = f"auto_{prefix}"
            if cid in self._collections:
                coll = self._collections[cid]
                if prefix not in coll.hash_prefixes:
                    coll.hash_prefixes.append(prefix)
                    changed = True
            else:
                next_ord = max((c.order for c in self._collections.values()), default=0) + 10
                coll = RaidCollection(
                    collection_id=cid,
                    name=f"新活动: {prefix}",
                    mode="editions",
                    hash_prefixes=[prefix],
                    order=next_ord,
                    auto_discovered=True,
                )
                self._collections[cid] = coll
                changed = True

        if edition_id:
            ed = self._editions.get(edition_id)
            if ed is None:
                ed = EventEdition(
                    edition_id=edition_id,
                    collection_id=coll.collection_id,
                    edition_no=edition_no,
                    title=f"{coll.name} #{edition_no}" if edition_no > 0 else coll.name,
                    period_month=_now_ym(),
                    updated_at=_now_iso(),
                )
                self._editions[edition_id] = ed
                changed = True
            return coll, ed, changed

        # 无数字期号路由（如 #event/godslayer）：优先复用当月/近期已有期次，否则按当月自动建期
        ed = self._find_recent_edition_for_collection_unlocked(coll.collection_id)
        if ed is None:
            cur_ym = _now_ym()
            ym_compact = cur_ym.replace("-", "")
            existing_nos = [e.edition_no for e in self._editions.values() if e.collection_id == coll.collection_id]
            next_no = max(existing_nos, default=0) + 1
            gen_eid = f"{prefix}_{ym_compact}"
            ed = self._editions.get(gen_eid)
            if ed is None:
                ed = EventEdition(
                    edition_id=gen_eid,
                    collection_id=coll.collection_id,
                    edition_no=next_no,
                    title=f"{coll.name} ({cur_ym})",
                    period_month=cur_ym,
                    updated_at=_now_iso(),
                )
                self._editions[gen_eid] = ed
                changed = True
        return coll, ed, changed

    def _activate_event_slug_unlocked(self, slug: str) -> bool:
        prefix, eno, raw_eid = self._parse_event_slug(slug)
        if not prefix:
            return False
        coll, ed, c_changed = self._ensure_event_edition_unlocked(prefix, eno, raw_eid)
        if coll is None or ed is None:
            return False
        self._active_event_ctx = (prefix, ed.edition_no, ed.edition_id, coll.collection_id, time.monotonic())
        self._active_event_fuzzy_banner = (raw_eid == "")
        if c_changed:
            self._passive_captures += 1
        return c_changed

    def _bind_quest_to_active_event_unlocked(self, qid: str) -> bool:
        """将当前活跃活动页进入的非多人副本自动归档到对应活动期次。"""
        if not qid or not self._active_event_ctx:
            return False
        prefix, _eno, eid, cid, ts = self._active_event_ctx
        if (time.monotonic() - ts) > self.EVENT_CTX_TTL_S:
            return False

        entry = self._entries.get(qid)
        if entry is not None:
            if entry.scope == "multi" or entry.user_locked.get("scope"):
                return False
            # 若已归属某个合集/期次且并非待分类，不随意覆盖
            if entry.scope == "event" and entry.collection_id:
                return False
        else:
            entry = RaidEntry(quest_id=qid, scope="event", category="event", sources=["event_route"])
            self._entries[qid] = entry

        coll = self._collections.get(cid)
        if coll is None:
            return False

        entry.scope = "event"
        entry.category = "event"
        entry.collection_id = coll.collection_id
        if coll.mode == "editions":
            entry.edition_id = eid
        if eid == "treasureraid179" and not entry.difficulty_tag:
            entry.difficulty_tag = _TREASURERAID179_DIFF_MAP.get(qid, "")
        if "event_route" not in entry.sources:
            entry.sources.append("event_route")
        entry.updated_at = _now_iso()
        return True

    def _is_extra_ctx_active_unlocked(self) -> bool:
        return bool(
            self._active_extra_ctx_ts > 0.0
            and (time.monotonic() - self._active_extra_ctx_ts) <= self.EVENT_CTX_TTL_S
        )

    def _bind_quest_to_extra_unlocked(self, qid: str) -> bool:
        """将从 #quest/extra 或特殊本选召路由进入的非多人副本自动归档到「Extra / 特殊本」扁平合集。"""
        if not qid:
            return False
        entry = self._entries.get(qid)
        if entry is not None:
            if entry.scope == "multi" or entry.user_locked.get("scope"):
                return False
            if entry.scope == "event" and entry.collection_id:
                return False
        else:
            entry = RaidEntry(quest_id=qid, scope="event", category="event", sources=["extra_route"])
            self._entries[qid] = entry

        coll = self._ensure_extra_collection_unlocked()
        entry.scope = "event"
        entry.category = "event"
        entry.collection_id = coll.collection_id
        entry.edition_id = ""
        if "extra_route" not in entry.sources:
            entry.sources.append("extra_route")
        entry.updated_at = _now_iso()
        return True

    def _bind_quest_to_active_context_unlocked(self, qid: str, *, quest_type: str = "") -> bool:
        if self._active_event_ctx is not None:
            if self._bind_quest_to_active_event_unlocked(qid):
                return True
        if self._is_extra_ctx_active_unlocked() or quest_type in _EXTRA_QUEST_TYPES:
            return self._bind_quest_to_extra_unlocked(qid)
        return False

    def _record_host_url_unlocked(
        self,
        qid: str,
        raw_url: str,
        *,
        source: str,
        verified: bool,
        lock_field: bool = False,
    ) -> bool:
        norm = normalize_host_hash(raw_url)
        if not qid or not norm:
            return False
        entry = self._entries.get(qid)
        if entry is None:
            entry = RaidEntry(quest_id=qid, scope="unclassified", category="event", sources=["host_route"])
            self._entries[qid] = entry
        if not lock_field and entry.user_locked.get("host_url"):
            # 用户手动锁定自定义素材链接时，仅当同链接实测访问时补标已验证
            if entry.host_url == norm and verified and not entry.host_url_verified:
                entry.host_url_verified = True
                entry.host_url_source = source
                entry.updated_at = _now_iso()
                return True
            return False
        changed = False
        if entry.host_url != norm:
            entry.host_url = norm
            changed = True
        if entry.host_url_source != source:
            entry.host_url_source = source
            changed = True
        if bool(entry.host_url_verified) != bool(verified):
            entry.host_url_verified = bool(verified)
            changed = True
        if lock_field and not entry.user_locked.get("host_url"):
            entry.user_locked["host_url"] = True
            changed = True
        if changed:
            entry.updated_at = _now_iso()
        return changed

    def set_host_url(
        self,
        quest_id: str,
        raw_url: str,
        *,
        source: str = "manual",
        verified: bool = True,
        lock_field: bool = False,
    ) -> RaidEntry | None:
        """设置或核对副本的自发选召链接（空串表示清除）。"""
        qid = str(quest_id or "").strip()
        if not qid:
            return None
        s = str(raw_url or "").strip()
        with self._lock:
            entry = self._entries.get(qid)
            if not s:
                if entry is None:
                    return None
                entry.host_url = ""
                entry.host_url_source = ""
                entry.host_url_verified = False
                entry.user_locked.pop("host_url", None)
                entry.updated_at = _now_iso()
            else:
                norm = normalize_host_hash(s)
                if not norm:
                    return None
                self._record_host_url_unlocked(
                    qid,
                    norm,
                    source=source,
                    verified=verified,
                    lock_field=lock_field,
                )
                m_ex = _SUPPORTER_QID_RE.match(norm)
                if m_ex and (m_ex.group(2) or "") in _EXTRA_QUEST_TYPES:
                    self._bind_quest_to_extra_unlocked(qid)
                entry = self._entries.get(qid)
        self.save()
        return entry

    def on_hash_changed(self, old_hash: str, new_hash: str) -> None:
        nh = str(new_hash or "").strip()
        oh = str(old_hash or "").strip()
        if not nh:
            return

        changed = False
        with self._lock:
            m_ev = _EVENT_HASH_RE.match(nh)
            if m_ev:
                self._active_extra_ctx_ts = 0.0
                if self._activate_event_slug_unlocked(m_ev.group(1)):
                    changed = True
            elif _EXTRA_HASH_RE.match(nh):
                # 进入 #quest/extra（特殊星本/宝珠本/半减本等）立即清除先前活动上下文，防止串台
                self._active_event_ctx = None
                self._active_event_fuzzy_banner = False
                self._active_extra_ctx_ts = time.monotonic()
            elif _NON_EVENT_RESET_RE.match(nh):
                # 离开活动页返回主页/常规任务/河道等路由时立即清空活动与 Extra 上下文，防止串台
                self._active_event_ctx = None
                self._active_event_fuzzy_banner = False
                self._active_extra_ctx_ts = 0.0
            else:
                m_sup = _SUPPORTER_QID_RE.match(nh)
                m_sup_str = None if m_sup else _SUPPORTER_STR_QID_RE.match(nh)
                if m_sup or m_sup_str:
                    qid = (m_sup.group(1) if m_sup else m_sup_str.group(1)).strip()  # type: ignore[union-attr]
                    q_type = (m_sup.group(2) or "").strip() if m_sup else ""
                    self._last_supporter_qid = qid
                    # 被动实测捕获精确自发选召链接（排除 supporter_raid / 扫荡）
                    # 注：若该条目当前为 wiki_unverified 待核对链接，延后至选召页无报错加载后再转正
                    norm_h = normalize_host_hash(nh)
                    if norm_h:
                        existing_e = self._entries.get(qid)
                        is_pending_wiki = bool(
                            existing_e is not None
                            and existing_e.host_url == norm_h
                            and existing_e.host_url_source == "wiki_unverified"
                            and not existing_e.host_url_verified
                        )
                        if not is_pending_wiki:
                            if self._record_host_url_unlocked(qid, norm_h, source="game_verified", verified=True):
                                self._passive_captures += 1
                                changed = True
                    # 自动归档：优先按活动路由归入对应活动期次；从 #quest/extra 或特殊本类型(/5,/22)进入则归入「Extra / 特殊本」
                    if _EXTRA_HASH_RE.match(oh):
                        self._active_event_ctx = None
                        self._active_event_fuzzy_banner = False
                        self._active_extra_ctx_ts = time.monotonic()
                    if _EVENT_HASH_RE.match(oh) or self._active_event_ctx is not None:
                        if self._bind_quest_to_active_event_unlocked(qid):
                            self._passive_captures += 1
                            changed = True
                    elif self._is_extra_ctx_active_unlocked() or q_type in _EXTRA_QUEST_TYPES:
                        if self._bind_quest_to_extra_unlocked(qid):
                            self._passive_captures += 1
                            changed = True
        if changed:
            self.save()

    @staticmethod
    def _apply_banner_to_targets(
        url: str,
        low: str,
        coll: RaidCollection | None,
        ed: EventEdition | None,
    ) -> bool:
        changed = False
        if ed is not None:
            if url not in ed.candidate_banners:
                ed.candidate_banners.append(url)
                changed = True
            if not ed.banner_locked:
                # 优先选择 banner_multi / banner_top 作为二级期次封面
                if not ed.banner_url or (
                    ("banner_multi" in low or "banner_top" in low)
                    and "banner_multi" not in ed.banner_url.lower()
                ):
                    if ed.banner_url != url:
                        ed.banner_url = url
                        changed = True
            if changed:
                ed.updated_at = _now_iso()
        if coll is not None and not coll.banner_locked:
            if not coll.banner_url or (
                "banner_event_start" in low and "banner_event_start" not in coll.banner_url.lower()
            ):
                if coll.banner_url != url:
                    coll.banner_url = url
                    changed = True
        return changed

    def on_asset_url(self, url: str) -> None:
        """零开销被动嗅探当前活动页的 Banner 图片 URL（兼容无期号路由如 #event/godslayer 与 godslayer18001 目录）。"""
        u = str(url or "").strip()
        if not u:
            return
        low = u.lower()
        if "banner" not in low:
            return
        if not low.endswith((".png", ".jpg", ".jpeg")):
            return

        m_dir = _ASSET_EVENT_DIR_RE.search(low)
        url_prefix = m_dir.group(1).lower() if m_dir else ""
        url_num = (m_dir.group(2) or "") if m_dir else ""
        url_dir = f"{url_prefix}{url_num}" if url_prefix else ""

        changed = False
        with self._lock:
            matched_active = False
            if self._active_event_ctx:
                ctx_prefix, _eno, eid, cid, ts = self._active_event_ctx
                if (time.monotonic() - ts) <= self.BANNER_SNIFF_TTL_S:
                    ed = self._editions.get(eid)
                    coll = self._collections.get(cid)
                    exact_match = (f"/events/{eid.lower()}/" in low or f"/event/{eid.lower()}/" in low)
                    fuzzy_match = (
                        self._active_event_fuzzy_banner
                        and bool(url_prefix)
                        and (
                            url_prefix == ctx_prefix
                            or (coll is not None and url_prefix in coll.hash_prefixes)
                        )
                    )
                    if (exact_match or fuzzy_match) and ed is not None:
                        matched_active = True
                        if self._apply_banner_to_targets(u, low, coll, ed):
                            changed = True

            # 兜底：若用户直接停在活动选召页（如 #quest/supporter/903871/3）未经过活动主页，
            # 只要 Banner 路径前缀命中已有活动大类，仍自动补齐空 Banner（绝不串写无关期次）
            if not matched_active and url_prefix:
                coll = self._find_collection_by_prefix_unlocked(url_prefix)
                if coll is not None:
                    target_ed: EventEdition | None = self._editions.get(url_dir) if url_dir else None
                    if target_ed is None and self._last_supporter_qid:
                        sup_entry = self._entries.get(self._last_supporter_qid)
                        if (
                            sup_entry is not None
                            and sup_entry.collection_id == coll.collection_id
                            and sup_entry.edition_id
                        ):
                            target_ed = self._editions.get(sup_entry.edition_id)
                    if self._apply_banner_to_targets(u, low, coll, target_ed):
                        changed = True
        if changed:
            self.save()

    # ---------------- passive game API capture ----------------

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

        m_ev_qlist = _REST_EVENT_QLIST_RE.match(path)
        if m_ev_qlist:
            self._ingest_event_quest_list(m_ev_qlist.group(1), data)
            return

        m_sup_api = _SUPPORTER_API_RE.match(path)
        if m_sup_api:
            self._ingest_supporter_api(m_sup_api.group(1), data)
            return

        if "/quest/quest_data" in path:
            self._ingest_quest_data(ev.url, path, ev.request_data, data)

    def _ingest_event_quest_list(self, event_slug: str, data: dict[str, Any]) -> None:
        """捕获 `/rest/<event>/top/quest_list`（如神灭战 `/rest/godslayer/top/quest_list`），自动激活活动上下文并收录副本。"""
        found_quests: list[dict[str, Any]] = []
        found_banners: list[str] = []

        def _walk(obj: Any) -> None:
            if isinstance(obj, dict):
                qid = str(obj.get("quest_id") or "").strip()
                cname = str(obj.get("chapter_name") or obj.get("quest_name") or "").strip()
                if qid.isdigit() and len(qid) >= 4:
                    ap = _safe_int(obj.get("action_point"), 0)
                    lvl = str(obj.get("level") or "").strip()
                    if cname or ap > 0 or lvl:
                        found_quests.append({
                            "quest_id": qid,
                            "chapter_name": cname,
                            "ap": ap,
                            "level": lvl,
                        })
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
                    elif isinstance(v, str) and "banner" in v.lower() and v.lower().startswith("http"):
                        found_banners.append(v.split("?", 1)[0])
            elif isinstance(obj, list):
                for v in obj:
                    if isinstance(v, (dict, list)):
                        _walk(v)

        _walk(data)
        changed = False
        with self._lock:
            if self._activate_event_slug_unlocked(event_slug):
                changed = True
            for q in found_quests:
                if self._merge_entry_unlocked(q, source="game_api", priority=3):
                    changed = True
                if self._bind_quest_to_active_event_unlocked(q["quest_id"]):
                    changed = True
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()
        for b_url in found_banners:
            self.on_asset_url(b_url)

    def _ingest_supporter_api(self, qid: str, data: dict[str, Any]) -> None:
        """从 `/quest/content/supporter/<qid>/...` 的 option.back_link / is_godslayer_orb_bonus 识别活动归属。"""
        qid = str(qid or "").strip()
        if not qid:
            return
        option = data.get("option")
        if not isinstance(option, dict):
            return

        event_slug = ""
        back_link = str(option.get("back_link") or "").strip()
        m_bl = _BACK_LINK_EVENT_RE.match(back_link)
        if m_bl:
            event_slug = m_bl.group(1)
        elif "is_godslayer_orb_bonus" in option:
            event_slug = "godslayer"

        if not event_slug:
            return

        changed = False
        with self._lock:
            self._last_supporter_qid = qid
            if self._activate_event_slug_unlocked(event_slug):
                changed = True
            if self._bind_quest_to_active_event_unlocked(qid):
                self._passive_captures += 1
                changed = True
        if changed:
            self.save()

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
            had_existing_for_cat = any(g.category == cat for g in self._groups.values())
            seen_gids: set[str] = set()
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                gid = str(item.get("stage_id") or item.get("id") or item.get("group_id") or "").strip()
                if not gid:
                    continue
                seen_gids.add(gid)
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
                        user_note="",
                        is_new=had_existing_for_cat,
                        active=True,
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
                    if not cur.active:
                        cur.active = True
                        changed = True
                    # 严格保留 cur.user_note，不因顺移而覆盖

                for entry in self._entries.values():
                    if entry.group_id == gid:
                        if not entry.user_locked.get("category") and entry.category != cat:
                            entry.category = cat
                            changed = True
                        if gthumb and entry.group_thumb != gthumb:
                            entry.group_thumb = gthumb
                            changed = True

            # 若游戏移除了某个历史分区，标记为 inactive（不删除已有副本数据）
            for g in self._groups.values():
                if g.category == cat and g.group_id not in seen_gids and g.active:
                    g.active = False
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
                daily_limit = 0
                for lim_k in ("chapter_limit_count", "limit_number", "daily_limit", "max_challenge_count"):
                    v = _safe_int(item.get(lim_k), 0)
                    if v > 0:
                        daily_limit = v
                        break
                patch = {
                    "quest_id": qid,
                    "chapter_name": cname,
                    "quest_thumb": qthumb,
                    "scope": "multi",
                    "category": cat,
                    "group_id": str(group_id),
                    "group_thumb": gthumb,
                    "ap": ap,
                    "level": lvl,
                    "daily_host_limit": daily_limit,
                }
                if self._merge_entry_unlocked(patch, source="game_api", priority=3):
                    changed = True
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def _ingest_quest_setting(self, data: dict[str, Any]) -> None:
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
            m_q = _SKIP_QID_RE.search(url or "")
            if m_q:
                qid = m_q.group(1)
        if not qid:
            return

        cname = str(data.get("chapter_name") or data.get("quest_name") or "").strip()
        ap = _safe_int(data.get("action_point"), 0)
        if not cname and ap <= 0:
            return

        changed = False
        with self._lock:
            if self._merge_entry_unlocked(
                {"quest_id": qid, "chapter_name": cname, "ap": ap},
                source="game_api",
                priority=3,
            ):
                changed = True
            if self._bind_quest_to_active_context_unlocked(qid):
                changed = True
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
        changed = False
        with self._lock:
            if self._merge_entry_unlocked(patch, source="game_battle", priority=4):
                changed = True
            if self._bind_quest_to_active_context_unlocked(qid):
                changed = True
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def ingest_assist_raids(self, raids: list[dict[str, Any]]) -> int:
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
                if not qid or qid.startswith("name:"):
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
                    "scope": "unclassified",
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

    # ---------------- query & matching APIs ----------------

    def get(self, quest_id: str) -> RaidEntry | None:
        qid = str(quest_id or "").strip()
        if not qid:
            return None
        with self._lock:
            return self._entries.get(qid)

    def all_entries(self, *, include_hidden: bool = True) -> list[RaidEntry]:
        with self._lock:
            items = list(self._entries.values())
            if not include_hidden:
                items = [e for e in items if not e.hidden]
            return items

    def all_groups(self, category: str = "all", *, active_only: bool = True) -> list[RaidGroup]:
        cat = str(category or "all").strip().lower()
        with self._lock:
            groups = list(self._groups.values())
            if active_only:
                groups = [g for g in groups if g.active]
            if cat != "all":
                groups = [g for g in groups if g.category == cat]
            return sorted(groups, key=lambda g: (g.category, g.order, g.group_id))

    def get_group(self, group_id: str) -> RaidGroup | None:
        with self._lock:
            return self._groups.get(str(group_id or "").strip())

    def all_collections(self) -> list[RaidCollection]:
        with self._lock:
            return sorted(
                self._collections.values(),
                key=lambda c: (0 if c.auto_discovered else 1, c.order, c.collection_id),
            )

    def get_collection(self, collection_id: str) -> RaidCollection | None:
        with self._lock:
            return self._collections.get(str(collection_id or "").strip())

    def editions_for_collection(self, collection_id: str) -> list[EventEdition]:
        cid = str(collection_id or "").strip()
        with self._lock:
            eds = [e for e in self._editions.values() if e.collection_id == cid]
            return sorted(eds, key=lambda e: (-e.edition_no, e.edition_id))

    def all_editions(self) -> list[EventEdition]:
        with self._lock:
            return sorted(
                self._editions.values(),
                key=lambda e: (e.collection_id, -e.edition_no, e.edition_id),
            )

    def get_edition(self, edition_id: str) -> EventEdition | None:
        with self._lock:
            return self._editions.get(str(edition_id or "").strip())

    def entries_for_group(self, group_id: str, *, include_hidden: bool = False) -> list[RaidEntry]:
        gid = str(group_id or "").strip()
        with self._lock:
            out = [
                e for e in self._entries.values()
                if e.scope == "multi" and e.group_id == gid and (include_hidden or not e.hidden)
            ]
            return sorted(out, key=lambda e: e.quest_id)

    def entries_for_collection(
        self,
        collection_id: str,
        *,
        edition_id: str = "",
        include_hidden: bool = False,
    ) -> list[RaidEntry]:
        cid = str(collection_id or "").strip()
        eid = str(edition_id or "").strip()
        with self._lock:
            out: list[RaidEntry] = []
            for e in self._entries.values():
                if e.scope != "event" or e.collection_id != cid:
                    continue
                if eid and e.edition_id != eid:
                    continue
                if not include_hidden and e.hidden:
                    continue
                out.append(e)
            return sorted(out, key=lambda e: e.quest_id)

    def unclassified_entries(self, *, include_hidden: bool = False) -> list[RaidEntry]:
        with self._lock:
            out = [
                e for e in self._entries.values()
                if e.scope == "unclassified" and (include_hidden or not e.hidden)
            ]
            return sorted(out, key=lambda e: (-e.farm_count, e.quest_id))

    def get_context_label(self, entry: RaidEntry | None) -> str:
        """生成肝度统计悬停气泡用的自动继承归属文本（如 '月末战货 #179（2026-12）· VH·门票'）。"""
        if entry is None:
            return ""
        with self._lock:
            if entry.scope == "event" and entry.collection_id:
                coll = self._collections.get(entry.collection_id)
                cname = coll.name if coll else entry.collection_id
                parts: list[str] = []
                if entry.edition_id:
                    ed = self._editions.get(entry.edition_id)
                    if ed is not None:
                        head = f"{cname} #{ed.edition_no}" if ed.edition_no else ed.title
                        if ed.period_month:
                            head += f"（{ed.period_month}）"
                        parts.append(head)
                    else:
                        parts.append(f"{cname} {entry.edition_id}")
                else:
                    parts.append(cname)
                if entry.difficulty_tag:
                    parts.append(entry.difficulty_tag)
                return " · ".join(parts)
            if entry.scope == "multi" and entry.group_id:
                grp = self._groups.get(entry.group_id)
                if grp and grp.user_note:
                    return grp.user_note
        return ""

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
        include_hidden: bool = False,
        scope: str = "",
    ) -> list[RaidEntry]:
        q_norm = normalize_text(query)
        q_comp = compact_norm(query)
        cat = str(category or "all").strip().lower()
        t_filter = str(tag or "").strip()
        sc_filter = str(scope or "").strip().lower()

        with self._lock:
            entries = list(self._entries.values())
            grp_notes = {g.group_id: g.user_note for g in self._groups.values()}
            coll_names = {c.collection_id: c.name for c in self._collections.values()}
            ed_titles = {ed.edition_id: f"{ed.title} {ed.edition_id} {ed.period_month}" for ed in self._editions.values()}

        out: list[RaidEntry] = []
        for e in entries:
            if not include_hidden and e.hidden:
                continue
            if sc_filter and e.scope != sc_filter:
                continue
            if cat != "all" and e.category != cat:
                continue
            if t_filter and t_filter not in e.tags:
                continue
            if q_norm:
                fields = [
                    e.quest_id,
                    e.chapter_name,
                    e.note,
                    e.difficulty_tag,
                    grp_notes.get(e.group_id, ""),
                    coll_names.get(e.collection_id, ""),
                    ed_titles.get(e.edition_id, ""),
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

    # ---------------- user editing & CRUD ----------------

    def update_group_note(self, group_id: str, user_note: str) -> RaidGroup | None:
        gid = str(group_id or "").strip()
        if not gid:
            return None
        with self._lock:
            g = self._groups.get(gid)
            if g is None:
                return None
            g.user_note = str(user_note or "").strip()
            g.is_new = False
        self.save()
        return g

    def mark_group_seen(self, group_id: str) -> None:
        gid = str(group_id or "").strip()
        changed = False
        with self._lock:
            g = self._groups.get(gid)
            if g is not None and g.is_new:
                g.is_new = False
                changed = True
        if changed:
            self.save()

    def create_collection(
        self,
        name: str,
        *,
        mode: str = "flat",
        hash_prefixes: list[str] | None = None,
        banner_url: str = "",
        collection_id: str = "",
    ) -> RaidCollection | None:
        clean_name = str(name or "").strip()
        if not clean_name:
            return None
        m = mode if mode in _VALID_COLL_MODES else "flat"
        prefixes = _dedup_prefix_list(hash_prefixes or [])
        with self._lock:
            cid = str(collection_id or "").strip()
            if not cid:
                base = prefixes[0] if prefixes else f"coll_{int(time.time() * 1000)}"
                cid = base
                idx = 1
                while cid in self._collections:
                    idx += 1
                    cid = f"{base}_{idx}"
            next_ord = max((c.order for c in self._collections.values()), default=0) + 10
            coll = RaidCollection(
                collection_id=cid,
                name=clean_name,
                mode=m,
                hash_prefixes=prefixes,
                banner_url=str(banner_url or "").strip(),
                banner_locked=bool(str(banner_url or "").strip()),
                order=next_ord,
                auto_discovered=False,
            )
            self._collections[cid] = coll
        self.save()
        return coll

    def update_collection(
        self,
        collection_id: str,
        *,
        name: str | None = None,
        hash_prefixes: list[str] | None = None,
        banner_url: str | None = None,
    ) -> RaidCollection | None:
        cid = str(collection_id or "").strip()
        with self._lock:
            coll = self._collections.get(cid)
            if coll is None:
                return None
            if name is not None and str(name).strip():
                coll.name = str(name).strip()
            if hash_prefixes is not None:
                coll.hash_prefixes = _dedup_prefix_list(hash_prefixes)
            if banner_url is not None:
                bu = str(banner_url).strip()
                coll.banner_url = bu
                coll.banner_locked = bool(bu)
            coll.auto_discovered = False
        self.save()
        return coll

    def merge_collection(self, src_id: str, target_id: str) -> RaidCollection | None:
        """将源活动入口（如未知前缀自动建档项）合并至目标模板，并自动学习全部路由前缀。"""
        s_id = str(src_id or "").strip()
        t_id = str(target_id or "").strip()
        if not s_id or not t_id or s_id == t_id:
            return None
        with self._lock:
            src = self._collections.get(s_id)
            dst = self._collections.get(t_id)
            if src is None or dst is None:
                return None
            for p in src.hash_prefixes:
                if p not in dst.hash_prefixes:
                    dst.hash_prefixes.append(p)
            if not dst.banner_url and src.banner_url:
                dst.banner_url = src.banner_url
            dst.auto_discovered = False
            for ed in self._editions.values():
                if ed.collection_id == s_id:
                    ed.collection_id = t_id
                    if ed.title.startswith(src.name):
                        ed.title = f"{dst.name} #{ed.edition_no}" if ed.edition_no else dst.name
                    ed.updated_at = _now_iso()
            for e in self._entries.values():
                if e.collection_id == s_id:
                    e.collection_id = t_id
                    if dst.mode == "flat":
                        e.edition_id = ""
                    e.updated_at = _now_iso()
            self._collections.pop(s_id, None)
        self.save()
        return dst

    def delete_collection(self, collection_id: str) -> int:
        """安全删除合集/模板：其中已有副本自动退回未分类，绝不丢数据。"""
        cid = str(collection_id or "").strip()
        moved = 0
        with self._lock:
            if cid not in self._collections:
                return 0
            self._collections.pop(cid, None)
            rm_eds = [eid for eid, ed in self._editions.items() if ed.collection_id == cid]
            for eid in rm_eds:
                self._editions.pop(eid, None)
            for e in self._entries.values():
                if e.collection_id == cid or (e.edition_id and e.edition_id in rm_eds):
                    e.scope = "unclassified"
                    e.collection_id = ""
                    e.edition_id = ""
                    e.updated_at = _now_iso()
                    moved += 1
        self.save()
        return moved

    def create_or_update_edition(
        self,
        collection_id: str,
        edition_id: str,
        *,
        edition_no: int = 0,
        title: str = "",
        period_month: str = "",
        banner_url: str = "",
    ) -> EventEdition | None:
        cid = str(collection_id or "").strip()
        eid = str(edition_id or "").strip()
        if not cid or not eid:
            return None
        with self._lock:
            coll = self._collections.get(cid)
            if coll is None:
                return None
            ed = self._editions.get(eid)
            if ed is None:
                ed = EventEdition(
                    edition_id=eid,
                    collection_id=cid,
                    edition_no=max(0, edition_no),
                    title=title.strip() or (f"{coll.name} #{edition_no}" if edition_no else eid),
                    period_month=period_month.strip() or _now_ym(),
                    banner_url=banner_url.strip(),
                    candidate_banners=[banner_url.strip()] if banner_url.strip() else [],
                    banner_locked=bool(banner_url.strip()),
                    updated_at=_now_iso(),
                )
                self._editions[eid] = ed
            else:
                if title.strip():
                    ed.title = title.strip()
                if period_month.strip():
                    ed.period_month = period_month.strip()
                if edition_no > 0:
                    ed.edition_no = edition_no
                if banner_url.strip():
                    ed.banner_url = banner_url.strip()
                    ed.banner_locked = True
                    if banner_url.strip() not in ed.candidate_banners:
                        ed.candidate_banners.append(banner_url.strip())
                ed.updated_at = _now_iso()
        self.save()
        return ed

    def cycle_edition_banner(self, edition_id: str) -> str:
        eid = str(edition_id or "").strip()
        with self._lock:
            ed = self._editions.get(eid)
            if ed is None or len(ed.candidate_banners) < 2:
                return ed.banner_url if ed else ""
            try:
                idx = ed.candidate_banners.index(ed.banner_url)
            except ValueError:
                idx = -1
            ed.banner_url = ed.candidate_banners[(idx + 1) % len(ed.candidate_banners)]
            ed.banner_locked = True
            ed.updated_at = _now_iso()
            chosen = ed.banner_url
        self.save()
        return chosen

    def archive_quest_to_collection(
        self,
        quest_id: str,
        *,
        collection_id: str,
        edition_id: str = "",
        difficulty_tag: str = "",
        chapter_name: str = "",
    ) -> RaidEntry | None:
        qid = str(quest_id or "").strip()
        cid = str(collection_id or "").strip()
        if not qid or not cid:
            return None
        with self._lock:
            coll = self._collections.get(cid)
            if coll is None:
                return None
            entry = self._entries.get(qid)
            if entry is None:
                entry = RaidEntry(
                    quest_id=qid,
                    chapter_name=str(chapter_name or "").strip(),
                    scope="event",
                    category="event",
                    sources=["manual"],
                )
                self._entries[qid] = entry
            entry.scope = "event"
            entry.category = "event"
            entry.collection_id = cid
            entry.edition_id = str(edition_id or "").strip() if coll.mode == "editions" else ""
            if difficulty_tag is not None:
                entry.difficulty_tag = str(difficulty_tag).strip()
            entry.user_locked["scope"] = True
            entry.updated_at = _now_iso()
        self.save()
        return entry

    def set_quest_hidden(self, quest_id: str, hidden: bool) -> RaidEntry | None:
        qid = str(quest_id or "").strip()
        if not qid:
            return None
        with self._lock:
            entry = self._entries.get(qid)
            if entry is None:
                return None
            entry.hidden = bool(hidden)
            entry.user_locked["hidden"] = True
            entry.updated_at = _now_iso()
        self.save()
        return entry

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
        difficulty_tag: str | None = None,
        hidden: bool | None = None,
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
            if difficulty_tag is not None:
                entry.difficulty_tag = str(difficulty_tag).strip()
                entry.user_locked["difficulty_tag"] = True
            if hidden is not None:
                entry.hidden = bool(hidden)
                entry.user_locked["hidden"] = True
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
