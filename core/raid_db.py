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

import html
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
from urllib.parse import unquote

from core.logger import LogBus
from core.network_bus import ApiJsonEvent, BattleStartEvent, NetworkBus
from core.wiki_host_lookup import normalize_host_hash

__all__ = [
    "RaidEntry",
    "RaidGroup",
    "RaidCollection",
    "EventEdition",
    "CampaignWindow",
    "RaidCatalog",
    "PRESET_TAGS",
    "CATEGORY_LABELS",
    "STAGE_TYPE_TO_CATEGORY",
    "DEFAULT_COLLECTIONS",
    "normalize_text",
    "compact_norm",
    "is_exact_boss_name",
    "parse_gbf_period_range",
    "parse_campaign_news_html",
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
_EVENT_TOP_CONTENT_RE = re.compile(r"^/([a-z][a-z0-9_]*)/top/content/(?:new)?index(?:/|$)", re.I)
_MYPAGE_INDEX_RE = re.compile(r"^/user/content/index(?:/|$)", re.I)
_NEWS_DETAIL_RE = re.compile(r"^/news/news_detail/(\d+)(?:/|$)", re.I)
_SUPPORTER_API_RE = re.compile(r"^/quest/content/supporter/(\d+)(?:/|$)", re.I)
_BACK_LINK_EVENT_RE = re.compile(r"^#?event/([a-z][a-z0-9_]*)(?:/|$)", re.I)

_EVENT_HASH_RE = re.compile(r"^#event/([a-z][a-z0-9_]*)(?:/|$)", re.I)
_EVENT_SLUG_NUM_RE = re.compile(r"^([a-z][a-z0-9_]*?)(\d+)$", re.I)
_ASSET_EVENT_DIR_RE = re.compile(r"/events?/([a-z][a-z0-9_]*?)(?:(\d+))?(?:/|$)", re.I)
_NON_EVENT_SLUGS = frozenset({
    "top", "index", "list", "history", "archive", "detail", "result", "help", "notice",
    "mypage", "quest", "gacha", "casino", "shop", "party", "profile", "guild", "lobby",
    "arcarum", "replicard", "trial", "trial_battle", "cooperate",
})
_SUPPORTER_QID_RE = re.compile(r"^#quest/supporter/(\d+)(?:/(\d+))?(?:/|$)", re.I)
_SUPPORTER_STR_QID_RE = re.compile(r"^#quest/supporter/str_params/.*?(?:^|[&?])quest_id=(\d+)", re.I)
_EXTRA_HASH_RE = re.compile(r"^#quest/extra(?:/|$)", re.I)
_NON_EVENT_RESET_RE = re.compile(
    r"^#(?:mypage|quest/(?:index|extra|free|island|assist|multi|stage|main|supporter_raid|supporter_lobby)"
    r"|lobby|casino|arcarum2?|replicard|cooperate|trial(?:_battle)?|babel)(?:/|$)",
    re.I,
)
_EXTRA_COLLECTION_ID = "extra"
_EXTRA_QUEST_TYPES = frozenset({"5", "22"})
_TRIAL_QUEST_TYPES = frozenset({"17"})
_NON_EVENT_QID_PREFIXES = ("30", "800", "9900")
_SKIP_QID_RE = re.compile(r"quest_id=(\d+)", re.I)

_NOISY_BANNER_RE = re.compile(
    r"(?:^|/)(?:sr_banner|banner_event_end[^/]*|banner_proud[^/]*|banner_hell[^/]*"
    r"|banner_[^/]*(?:disable|not_join)[^/]*|[^/]*_title)\.(?:png|jpe?g)$",
    re.I,
)
_BANNER_START_VARIANT_RE = re.compile(r"^(.*?/banner_event_start)(?:_\d+)?\.(?:png|jpe?g)$", re.I)
_HTML_TAG_QID_RE = re.compile(r"<[^>]+data-quest-id\s*=\s*['\"]\d{4,}['\"][^>]*>", re.I)
_HTML_ATTR_RE = re.compile(r"([a-z0-9_-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.I)
_HTML_QUEST_TITLE_RE = re.compile(
    r"<[^>]+class\s*=\s*['\"][^'\"]*(?:txt-quest-title|txt-chapter-name|prt-quest-title|txt-quest-name)[^'\"]*['\"][^>]*>([^<]+)<",
    re.I,
)
_HTML_AP_RE = re.compile(r"(?:消費\s*AP|AP)\s*[:：\-]?\s*(\d{1,3})\b", re.I)
_TREASURERAID_SUFFIX_DIFF_MAP: dict[str, str] = {
    "01": "PROUD",
    "11": "HELL·扫荡",
    "21": "VH·门票",
    "31": "EX",
    "41": "HL",
}

_LV_BOSS_RE = re.compile(r"^lv\d+\s+\S+", re.I)
_COMPACT_STRIP_RE = re.compile(r"[\s・、：:_\-/（）()「」『』.,!?！？　]+")

_BANNER_EVENT_END_RE = re.compile(r"/events?/([a-z][a-z0-9_]*?)(?:(\d+))?/banner_event_end[^/]*\.(?:png|jpe?g)$", re.I)
_HTML_INPUT_PERIOD_RE = re.compile(
    r"<input\b[^>]*(?:id\s*=\s*['\"]period['\"][^>]*value\s*=\s*['\"]([^'\"]+)['\"]"
    r"|value\s*=\s*['\"]([^'\"]+)['\"][^>]*id\s*=\s*['\"]period['\"])[^>]*>",
    re.I,
)
_HTML_INPUT_TITLE_RE = re.compile(
    r"<input\b[^>]*(?:id\s*=\s*['\"](?:title|event_title)['\"][^>]*value\s*=\s*['\"]([^'\"]+)['\"]"
    r"|value\s*=\s*['\"]([^'\"]+)['\"][^>]*id\s*=\s*['\"](?:title|event_title)['\"])[^>]*>",
    re.I,
)
_HTML_INPUT_EVENT_ID_RE = re.compile(
    r"<input\b[^>]*(?:id\s*=\s*['\"]event_id['\"][^>]*value\s*=\s*['\"]([^'\"]+)['\"]"
    r"|value\s*=\s*['\"]([^'\"]+)['\"][^>]*id\s*=\s*['\"]event_id['\"])[^>]*>",
    re.I,
)
_YM_FULL_RE = re.compile(r"(\d{4})\s*[-/年]\s*(\d{1,2})")
_YM_SHORT_RE = re.compile(r"^(\d{2})年(\d{1,2})月?$")
_NEWS_CAT_TITLE_SPLIT_RE = re.compile(
    r"(<div\b[^>]*class\s*=\s*['\"][^'\"]*\bcategory_title\b[^'\"]*['\"][^>]*>[\s\S]*?</div>)",
    re.I,
)
_NEWS_TR_FIRST_TD_RE = re.compile(
    r"<tr\b[^>]*>\s*<td\b(?![^>]*colspan)[^>]*>([\s\S]*?)</td>",
    re.I,
)
_NEWS_TARGET_QUEST_BLOCK_RE = re.compile(
    r"■\s*対象クエスト(?:・マルチバトル)?\s*</div>([\s\S]*?)</div>",
    re.I,
)
_NEWS_PLUS_LIMIT_RE = re.compile(
    r"(?:Pro対象外のマルチバトル\s*[:：]?\s*)?挑戦(?:可能)?回数\s*[＋+]\s*(\d+)\s*回",
    re.I,
)
_NEWS_MUL_LIMIT_RE = re.compile(r"挑戦(?:可能)?回数\s*(\d+)\s*倍", re.I)
_VALID_CAMPAIGN_KINDS = frozenset({"half_ap", "free_treasure", "host_limit_up"})
_HTML_PRT_PERIOD_RE = re.compile(
    r"<div\b[^>]*class\s*=\s*['\"]([^'\"]*\bprt-period\b[^'\"]*)['\"][^>]*>([\s\S]{0,260}?)</div>",
    re.I,
)
_HTML_PRT_GACHA_PERIOD_RE = re.compile(
    r"<div\b[^>]*class\s*=\s*['\"][^'\"]*\bprt-gacha-period\b[^'\"]*['\"][^>]*>([\s\S]{0,260}?)</div>",
    re.I,
)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_PERIOD_REWARD_KEYWORDS = (
    "報酬受け取り",
    "報酬受取",
    "報酬交換",
    "交換期間",
    "戦貨ガチャ",
    "ガチャ期間",
    "イベント終了",
)
_EVENT_PROBE_KEY_RE = re.compile(
    r"period|date|time|end|status|term|schedule|stage|phase|round|battle|open|close|event_id|title",
    re.I,
)
_GBF_PERIOD_RANGE_RE = re.compile(
    r"(?:(\d{4})[/年])?\s*(\d{1,2})[/月]\s*(\d{1,2})日?\s*(?:\([^)]*\))?\s*(\d{1,2}):(\d{2})"
    r"\s*[～~\-－―]\s*"
    r"(?:(\d{4})[/年])?\s*(\d{1,2})[/月]\s*(\d{1,2})日?\s*(?:\([^)]*\))?\s*(\d{1,2}):(\d{2})"
)
_JST_TZ = timezone(timedelta(hours=9))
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


def _parse_iso_dt(raw: str | None) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_JST_TZ)
    return dt


def parse_gbf_period_range(
    text: str | None,
    *,
    ref_utc: datetime | None = None,
) -> tuple[str, str]:
    """解析 GBF 活动时间文案（默认 JST/+09:00），返回 `(start_iso, end_iso)`；无法解析返回 `("", "")`。

    兼容常见格式：
      - `12/29 17:00 ～ 1/6 20:59`
      - `期間12月29日 17:00 ～ 1月13日 21:00`
      - `2026/12/29 17:00 ~ 2027/01/06 20:59`
    自动处理跨年（如 12/29 ～ 1/6），并将结束时刻补齐至 `:59` 秒（20:59 表示 20:59:59 结束）。
    """
    raw = str(text or "").strip()
    if not raw:
        return "", ""
    m = _GBF_PERIOD_RANGE_RE.search(raw)
    if not m:
        return "", ""
    sy_s, sm_s, sd_s, sh_s, smin_s, ey_s, em_s, ed_s, eh_s, emin_s = m.groups()
    sm, sd, sh, smin = int(sm_s), int(sd_s), int(sh_s), int(smin_s)
    em, ed, eh, emin = int(em_s), int(ed_s), int(eh_s), int(emin_s)
    if not (1 <= sm <= 12 and 1 <= sd <= 31 and 0 <= sh <= 23 and 0 <= smin <= 59):
        return "", ""
    if not (1 <= em <= 12 and 1 <= ed <= 31 and 0 <= eh <= 23 and 0 <= emin <= 59):
        return "", ""

    ref_jst = (ref_utc or datetime.now(timezone.utc)).astimezone(_JST_TZ)

    def _build_pair(sy: int, ey: int) -> tuple[datetime, datetime] | None:
        try:
            st = datetime(sy, sm, sd, sh, smin, 0, tzinfo=_JST_TZ)
            en = datetime(ey, em, ed, eh, emin, 59, tzinfo=_JST_TZ)
        except ValueError:
            return None
        if en < st:
            return None
        return st, en

    if sy_s:
        sy = int(sy_s)
        ey = int(ey_s) if ey_s else (sy + 1 if (em, ed) < (sm, sd) else sy)
        pair = _build_pair(sy, ey)
    else:
        candidates: list[tuple[float, datetime, datetime]] = []
        for cand_sy in (ref_jst.year - 1, ref_jst.year, ref_jst.year + 1):
            cand_ey = int(ey_s) if ey_s else (cand_sy + 1 if (em, ed) < (sm, sd) else cand_sy)
            p = _build_pair(cand_sy, cand_ey)
            if p is None:
                continue
            st, en = p
            if st <= ref_jst <= en:
                dist = 0.0
            elif ref_jst < st:
                dist = (st - ref_jst).total_seconds()
            else:
                dist = (ref_jst - en).total_seconds()
            candidates.append((dist, st, en))
        if not candidates:
            return "", ""
        candidates.sort(key=lambda item: item[0])
        pair = (candidates[0][1], candidates[0][2])

    if pair is None:
        return "", ""
    return pair[0].isoformat(timespec="seconds"), pair[1].isoformat(timespec="seconds")


def _parse_int_list(raw: Any) -> list[int]:
    if isinstance(raw, (list, tuple)):
        vals = raw
    elif raw is None or raw == "":
        return []
    else:
        vals = [raw]
    out: list[int] = []
    for v in vals:
        s = str(v if v is not None else "").strip()
        if not s:
            continue
        try:
            out.append(int(float(s)))
        except (TypeError, ValueError):
            continue
    return out


def _extract_stage_quest_campaign(item: dict[str, Any]) -> dict[str, Any]:
    """从 GBF `stage_detail` / `quest_data` 单条副本中提取每日上限与减半/免门票/次数提升标记。"""
    max_lim = _safe_int(item.get("max_limited_count"), 0)
    def_lim = _safe_int(item.get("max_default_limited_count"), 0)
    cmp_lim = _safe_int(item.get("max_campaign_limited_count"), 0)
    if max_lim <= 0:
        for lim_k in ("chapter_limit_count", "limit_number", "daily_limit", "max_challenge_count"):
            v = _safe_int(item.get(lim_k), 0)
            if v > 0:
                max_lim = v
                break
    daily_limit = max_lim or cmp_lim or def_lim
    has_limit_fields = any(
        k in item
        for k in (
            "max_limited_count",
            "max_default_limited_count",
            "max_campaign_limited_count",
            "chapter_limit_count",
            "limit_number",
            "daily_limit",
            "max_challenge_count",
        )
    )
    host_limit_up = bool(
        (max_lim > def_lim > 0)
        or (max_lim <= 0 and cmp_lim > def_lim > 0)
    )

    has_half_field = "is_half" in item
    half_ap = bool(item.get("is_half"))

    is_free_flag = bool(item.get("is_free"))
    use_ap = _safe_int(item.get("use_action_point"), _safe_int(item.get("action_point"), 0))
    raw_ids = item.get("use_item_id")
    raw_names = item.get("use_item_name")
    item_ids = (
        [str(x).strip() for x in raw_ids if str(x or "").strip()]
        if isinstance(raw_ids, (list, tuple))
        else ([str(raw_ids).strip()] if str(raw_ids or "").strip() else [])
    )
    item_names = (
        [str(x).strip() for x in raw_names if str(x or "").strip()]
        if isinstance(raw_names, (list, tuple))
        else ([str(raw_names).strip()] if str(raw_names or "").strip() else [])
    )
    item_nums = _parse_int_list(item.get("use_item_num"))
    item_consumes = _parse_int_list(item.get("use_item_consume"))
    has_treasure_def = bool(item_ids or item_names or any(n > 0 for n in item_nums))
    treasure_zeroed = has_treasure_def and (
        (bool(item_consumes) and all(c == 0 for c in item_consumes))
        or (not item_consumes and bool(item_nums) and all(n == 0 for n in item_nums))
    )
    free_treasure = bool(treasure_zeroed or (is_free_flag and has_treasure_def and use_ap > 0))
    has_free_fields = any(
        k in item for k in ("use_item_consume", "use_item_num", "use_item_id", "is_free")
    )

    has_adddrop_field = "is_adddrop" in item
    adddrop = bool(item.get("is_adddrop"))
    return {
        "daily_host_limit": max(0, daily_limit),
        "default_daily_host_limit": max(0, def_lim),
        "has_limit_fields": has_limit_fields,
        "campaign_host_limit_up": host_limit_up,
        "has_half_field": has_half_field,
        "campaign_half_ap": half_ap,
        "has_free_fields": has_free_fields,
        "campaign_free_treasure": free_treasure,
        "has_adddrop_field": has_adddrop_field,
        "campaign_adddrop": adddrop,
    }


def _format_short_ym(year: int, month: int) -> str:
    if year <= 0 or not (1 <= month <= 12):
        return ""
    return f"{year % 100:02d}年{month}月"


def _is_generic_edition_title(title: str, coll_name: str, edition_id: str) -> bool:
    t = str(title or "").strip()
    if not t or t == edition_id:
        return True
    if t.startswith("新活动:"):
        return True
    cn = str(coll_name or "").strip()
    if cn and (t == cn or t.startswith(f"{cn} #") or t.startswith(f"{cn} (") or t.startswith(f"{cn}（")):
        return True
    return False


def _extract_event_period_from_payload(
    data: dict[str, Any],
    *,
    ref_utc: datetime | None = None,
) -> dict[str, Any]:
    """从 `/<event>/top/content/(new)?index` 响应中提取活动名、活动期状态、战斗起止时间与报酬截止时间。"""
    opt = data.get("option") if isinstance(data.get("option"), dict) else {}
    raw_html = _decode_gbf_html(data.get("data"))
    event_id = str(opt.get("event_id") or "").strip()
    event_title = str(opt.get("title") or opt.get("event_title") or opt.get("event_name") or "").strip()
    raw_status = _safe_int(opt.get("event_status"), 0)

    if raw_html:
        if not event_title:
            m_title = _HTML_INPUT_TITLE_RE.search(raw_html)
            if m_title:
                event_title = (m_title.group(1) or m_title.group(2) or "").strip()
        if not event_id:
            m_eid = _HTML_INPUT_EVENT_ID_RE.search(raw_html)
            if m_eid:
                event_id = (m_eid.group(1) or m_eid.group(2) or "").strip()

    is_ended = raw_status == 4
    battle_period_text = ""
    reward_period_text = ""

    # 1. 优先读战货等活动主页的 <input type="hidden" id="period" value="12/29 17:00 ～ 1/6 20:59">
    if raw_html:
        m_inp = _HTML_INPUT_PERIOD_RE.search(raw_html)
        if m_inp:
            cand = (m_inp.group(1) or m_inp.group(2) or "").strip()
            if cand:
                if any(kw in cand for kw in _PERIOD_REWARD_KEYWORDS):
                    reward_period_text = cand
                    is_ended = True
                else:
                    battle_period_text = cand

        # 2. 检查 .prt-period（若含 is-event-end 或 報酬受け取り期間，说明已进入结束/兑换期）
        for m_p in _HTML_PRT_PERIOD_RE.finditer(raw_html):
            cls_s = (m_p.group(1) or "").lower()
            inner_txt = re.sub(r"\s+", " ", _HTML_TAG_STRIP_RE.sub("", m_p.group(2) or "")).strip()
            if "is-event-end" in cls_s:
                is_ended = True
                if inner_txt and not reward_period_text:
                    reward_period_text = inner_txt
                continue
            if inner_txt:
                if any(kw in inner_txt for kw in _PERIOD_REWARD_KEYWORDS):
                    is_ended = True
                    if not reward_period_text:
                        reward_period_text = inner_txt
                elif not battle_period_text and _GBF_PERIOD_RANGE_RE.search(inner_txt):
                    battle_period_text = inner_txt

        # 3. 单独提取战货抽卡期 .prt-gacha-period（绝不当作战斗截止时间）
        m_gp = _HTML_PRT_GACHA_PERIOD_RE.search(raw_html)
        if m_gp:
            gp_txt = re.sub(r"\s+", " ", _HTML_TAG_STRIP_RE.sub("", m_gp.group(1) or "")).strip()
            if gp_txt and not reward_period_text:
                reward_period_text = gp_txt

    # 4. 读取 option.event_period（如神灭战：进行中为战斗期，event_status==4 / is-event-end 时为兑换期）
    opt_period = str(opt.get("event_period") or "").strip()
    if opt_period:
        if is_ended or any(kw in opt_period for kw in _PERIOD_REWARD_KEYWORDS):
            is_ended = True
            if not reward_period_text:
                reward_period_text = opt_period
        elif not battle_period_text:
            battle_period_text = opt_period

    battle_start_at, battle_end_at = (
        parse_gbf_period_range(battle_period_text, ref_utc=ref_utc) if (battle_period_text and not is_ended) else ("", "")
    )
    _, reward_end_at = (
        parse_gbf_period_range(reward_period_text, ref_utc=ref_utc) if reward_period_text else ("", "")
    )
    if battle_end_at:
        end_dt = _parse_iso_dt(battle_end_at)
        now_dt = ref_utc or datetime.now(timezone.utc)
        if end_dt is not None and now_dt > end_dt:
            is_ended = True

    status = "ended" if is_ended else ("active" if (battle_end_at or raw_status in (1, 2, 3)) else "")
    return {
        "event_id": event_id,
        "title": event_title,
        "raw_status": raw_status,
        "status": status,
        "period_text": battle_period_text if not is_ended else "",
        "battle_start_at": battle_start_at,
        "battle_end_at": battle_end_at,
        "reward_end_at": reward_end_at,
    }


def _summarize_event_probe_option(opt: Any, *, max_len: int = 220) -> str:
    if not isinstance(opt, dict):
        return "{}"
    parts: list[str] = []
    for k, v in opt.items():
        ks = str(k)
        if ks == "langMsg":
            continue
        if _EVENT_PROBE_KEY_RE.search(ks):
            if isinstance(v, (str, int, float, bool)) or v is None:
                sv = str(v)
                if len(sv) <= 80:
                    parts.append(f"{ks}={v!r}")
            elif isinstance(v, dict) and len(v) <= 6:
                sub = {sk: sv for sk, sv in v.items() if isinstance(sv, (str, int, float, bool)) or sv is None}
                if sub:
                    parts.append(f"{ks}={sub!r}")
    text = ", ".join(parts) if parts else f"keys={list(opt.keys())[:10]}"
    return text[:max_len]


def _clean_boss_str(s: str) -> str:
    """清除旧 Wiki 残留的 HTML 注释尾巴（如 '<!--'）。"""
    cleaned = re.sub(r"<!--.*$", "", str(s or "")).strip()
    return cleaned


def _is_noisy_banner_url(url: str) -> bool:
    u = str(url or "").strip().split("?", 1)[0]
    if not u:
        return True
    return bool(_NOISY_BANNER_RE.search(u))


def _banner_family_key(url: str) -> str:
    u = str(url or "").strip().split("?", 1)[0].lower()
    m = _BANNER_START_VARIANT_RE.match(u)
    if m:
        return m.group(1)
    return u


def _banner_priority(url: str) -> int:
    u = str(url or "").strip().split("?", 1)[0]
    if not u or _is_noisy_banner_url(u):
        return 0
    low = u.lower()
    if "banner_event_start" in low:
        return 30
    if "banner_top" in low:
        return 25
    if "banner_multi" in low:
        return 20
    if "boss_quest" in low or "banner_quest" in low:
        return 15
    return 10


def _dedup_banner_candidates(urls: list[str], preferred_url: str = "") -> list[str]:
    """过滤杂图按钮/结束横幅，并将同目录 banner_event_start_1..N 折叠为单一代表图。"""
    pref = str(preferred_url or "").strip().split("?", 1)[0]
    out: list[str] = []
    seen_fam: set[str] = set()

    ordered: list[str] = []
    if pref and not _is_noisy_banner_url(pref):
        ordered.append(pref)
    ordered.extend(urls or [])

    for raw in ordered:
        u = str(raw or "").strip().split("?", 1)[0]
        if not u or _is_noisy_banner_url(u):
            continue
        fam = _banner_family_key(u)
        if fam in seen_fam:
            continue
        seen_fam.add(fam)
        out.append(u)
    return out


def _infer_treasureraid_difficulty_tag(collection_id: str, edition_id: str, quest_id: str) -> str:
    qid = str(quest_id or "").strip()
    if not qid:
        return ""
    if qid in _TREASURERAID179_DIFF_MAP:
        return _TREASURERAID179_DIFF_MAP[qid]
    cid = str(collection_id or "").strip().lower()
    eid = str(edition_id or "").strip().lower()
    if cid == "treasureraid" or eid.startswith("treasureraid"):
        if len(qid) == 6 and qid.isdigit() and qid.startswith("98"):
            return _TREASURERAID_SUFFIX_DIFF_MAP.get(qid[-2:], "")
    return ""


def _is_non_event_quest_id(quest_id: str, quest_type: str = "") -> bool:
    qid = str(quest_id or "").strip()
    qt = str(quest_type or "").strip()
    if qt in _EXTRA_QUEST_TYPES or qt in _TRIAL_QUEST_TYPES:
        return True
    if qid.startswith(_NON_EVENT_QID_PREFIXES):
        return True
    return False


def _decode_gbf_html(raw_html: Any) -> str:
    if not isinstance(raw_html, str) or not raw_html:
        return ""
    s = unquote(raw_html) if "%" in raw_html else raw_html
    return html.unescape(s)


def _extract_quests_from_gbf_html(raw_html: Any) -> list[dict[str, Any]]:
    decoded = _decode_gbf_html(raw_html)
    if not decoded or "data-quest-id" not in decoded.lower():
        return []
    found: dict[str, dict[str, Any]] = {}
    for m_tag in _HTML_TAG_QID_RE.finditer(decoded):
        attrs: dict[str, str] = {}
        for am in _HTML_ATTR_RE.finditer(m_tag.group(0)):
            attrs[am.group(1).lower()] = (am.group(2) if am.group(2) is not None else (am.group(3) or "")).strip()
        qid = attrs.get("data-quest-id", "").strip()
        if not qid.isdigit() or len(qid) < 4:
            continue
        cname = (
            attrs.get("data-chapter-name")
            or attrs.get("data-quest-name")
            or attrs.get("data-title")
            or ""
        ).strip()
        ap = _safe_int(attrs.get("data-ap") or attrs.get("data-action-point"), 0)
        qtype = attrs.get("data-quest-type", "").strip()
        if not cname and ap <= 0:
            continue
        prev = found.get(qid)
        if prev is None:
            found[qid] = {"quest_id": qid, "chapter_name": cname, "ap": ap, "quest_type": qtype}
        else:
            if cname and not prev["chapter_name"]:
                prev["chapter_name"] = cname
            if ap > 0 and prev["ap"] <= 0:
                prev["ap"] = ap
            if qtype and not prev["quest_type"]:
                prev["quest_type"] = qtype
    return list(found.values())


def _extract_supporter_meta_from_payload(qid: str, data: dict[str, Any]) -> tuple[str, int]:
    """从 /quest/content/supporter/<qid>/... 的 JSON 字段或编码 HTML 中提取副本名与 AP。"""
    cname = ""
    ap = 0
    containers: list[dict[str, Any]] = [data]
    opt = data.get("option")
    if isinstance(opt, dict):
        containers.append(opt)
        for sub_k in ("quest_data", "quest", "chapter"):
            sub = opt.get(sub_k)
            if isinstance(sub, dict):
                containers.append(sub)
    for sub_k in ("quest_data", "quest"):
        sub = data.get(sub_k)
        if isinstance(sub, dict):
            containers.append(sub)

    for obj in containers:
        if not cname:
            for nk in ("chapter_name", "quest_name", "title"):
                v = obj.get(nk)
                if isinstance(v, str) and v.strip():
                    cname = v.strip()
                    break
        if ap <= 0:
            for ak in ("action_point", "ap"):
                v = _safe_int(obj.get(ak), 0)
                if v > 0:
                    ap = v
                    break

    raw_html = data.get("data")
    if isinstance(raw_html, str) and raw_html and (not cname or ap <= 0):
        html_quests = _extract_quests_from_gbf_html(raw_html)
        for q in html_quests:
            if q["quest_id"] == qid:
                if not cname and q["chapter_name"]:
                    cname = q["chapter_name"]
                if ap <= 0 and q["ap"] > 0:
                    ap = q["ap"]
                break
        if not cname or ap <= 0:
            decoded = _decode_gbf_html(raw_html)
            if not cname:
                mt = _HTML_QUEST_TITLE_RE.search(decoded)
                if mt:
                    cand = mt.group(1).strip()
                    if cand:
                        cname = cand
            if ap <= 0:
                ma = _HTML_AP_RE.search(decoded)
                if ma:
                    ap = _safe_int(ma.group(1), 0)
    return cname, ap


def _clean_news_html_text(raw: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", str(raw or ""), flags=re.I)
    s = _HTML_TAG_STRIP_RE.sub("", s)
    return html.unescape(s)


@dataclass
class CampaignWindow:
    """从官方活动公告（#news/detail/<id>）解析出的单个减半子活动时间窗与对象列表。"""

    kind: str  # "half_ap" | "free_treasure" | "host_limit_up"
    news_id: str = ""
    news_title: str = ""
    start_at: str = ""
    end_at: str = ""
    quests: list[str] = field(default_factory=list)
    all_multi: bool = False
    limit_delta: int = 0
    limit_multiplier: int = 0
    expired_applied: bool = False

    def is_active(self, now_utc: datetime | None = None) -> bool:
        st = _parse_iso_dt(self.start_at)
        en = _parse_iso_dt(self.end_at)
        if st is None or en is None:
            return False
        now_dt = now_utc or datetime.now(timezone.utc)
        return st <= now_dt <= en

    def is_upcoming(self, now_utc: datetime | None = None) -> bool:
        st = _parse_iso_dt(self.start_at)
        if st is None:
            return False
        now_dt = now_utc or datetime.now(timezone.utc)
        return now_dt < st

    def is_expired(self, now_utc: datetime | None = None) -> bool:
        en = _parse_iso_dt(self.end_at)
        if en is None:
            return False
        now_dt = now_utc or datetime.now(timezone.utc)
        return now_dt > en

    def quest_norm_sets(self) -> tuple[set[str], set[str]]:
        norms = {normalize_text(q) for q in self.quests if q}
        comps = {compact_norm(q) for q in self.quests if q}
        norms.discard("")
        comps.discard("")
        return norms, comps

    def matches_name(self, chapter_name: str, *, _cache: tuple[set[str], set[str]] | None = None) -> bool:
        if self.all_multi:
            return True
        cn = normalize_text(chapter_name)
        if not cn:
            return False
        norms, comps = _cache if _cache is not None else self.quest_norm_sets()
        if cn in norms:
            return True
        cc = compact_norm(chapter_name)
        return bool(cc and cc in comps)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "news_id": self.news_id,
            "news_title": self.news_title,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "quests": list(self.quests),
            "all_multi": bool(self.all_multi),
            "limit_delta": max(0, int(self.limit_delta or 0)),
            "limit_multiplier": max(0, int(self.limit_multiplier or 0)),
            "expired_applied": bool(self.expired_applied),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CampaignWindow | None:
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in _VALID_CAMPAIGN_KINDS:
            return None
        st = str(raw.get("start_at") or "").strip()
        en = str(raw.get("end_at") or "").strip()
        if not st or not en:
            return None
        return cls(
            kind=kind,
            news_id=str(raw.get("news_id") or "").strip(),
            news_title=str(raw.get("news_title") or "").strip(),
            start_at=st,
            end_at=en,
            quests=_dedup_str_list(raw.get("quests")),
            all_multi=bool(raw.get("all_multi", False)),
            limit_delta=max(0, _safe_int(raw.get("limit_delta"), 0)),
            limit_multiplier=max(0, _safe_int(raw.get("limit_multiplier"), 0)),
            expired_applied=bool(raw.get("expired_applied", False)),
        )


def parse_campaign_news_html(
    news_id: str,
    news_title: str,
    raw_html: str,
    *,
    ref_utc: datetime | None = None,
) -> list[CampaignWindow]:
    """解析 GBF 官方公告 HTML，提取 AP半减 / 免门票 / 自发次数提升 子活动时间窗与目标副本名列表。"""
    html_str = str(raw_html or "")
    if not html_str:
        return []
    parts = _NEWS_CAT_TITLE_SPLIT_RE.split(html_str)
    if len(parts) < 3:
        return []

    clean_nid = str(news_id or "").strip()
    clean_title = re.sub(r"\s+", " ", _clean_news_html_text(news_title)).strip()
    out: list[CampaignWindow] = []

    for i in range(1, len(parts), 2):
        hdr_html = parts[i]
        body_html = parts[i + 1] if (i + 1) < len(parts) else ""
        hdr = re.sub(r"\s+", " ", _clean_news_html_text(hdr_html)).strip()
        hdr_norm = normalize_text(hdr)

        kind = ""
        if (
            (
                "prt-half-quest" in hdr_html.lower()
                or ("ap" in hdr_norm and "bp" in hdr_norm and ("1/2" in hdr_norm or "半減" in hdr))
            )
            and not any(ex in hdr for ex in ("フリークエスト", "エクストラクエスト", "サイドストーリー", "共闘"))
        ):
            kind = "half_ap"
        elif (
            "prt-half-treasure" in hdr_html.lower()
            or ("トレジャー" in hdr and ("0" in hdr_norm or "ゼロ" in hdr) and "交換" not in hdr)
        ):
            kind = "free_treasure"
        elif "マルチバトル" in hdr and "挑戦" in hdr and "回数" in hdr and (
            "up" in hdr_norm or "増加" in hdr or "アップ" in hdr
        ):
            kind = "host_limit_up"

        if not kind:
            continue

        body_txt = _clean_news_html_text(body_html)
        st, en = parse_gbf_period_range(body_txt, ref_utc=ref_utc)
        if not st or not en:
            continue

        quests: list[str] = []
        all_multi = False
        delta = 0
        mult = 0

        if kind == "half_ap":
            for m in _NEWS_TR_FIRST_TD_RE.finditer(body_html):
                qn = re.sub(r"\s+", " ", _clean_news_html_text(m.group(1))).strip()
                if qn and not qn.startswith("※"):
                    quests.append(qn)
            if not quests:
                m_blk = _NEWS_TARGET_QUEST_BLOCK_RE.search(body_html)
                if m_blk:
                    for ln in _clean_news_html_text(m_blk.group(1)).splitlines():
                        qn = ln.strip()
                        if qn and not qn.startswith("※"):
                            quests.append(qn)
        elif kind == "free_treasure":
            m_blk = _NEWS_TARGET_QUEST_BLOCK_RE.search(body_html)
            if m_blk:
                for ln in _clean_news_html_text(m_blk.group(1)).splitlines():
                    qn = ln.strip()
                    if qn and not qn.startswith("※"):
                        quests.append(qn)
            if not quests:
                for m in _NEWS_TR_FIRST_TD_RE.finditer(body_html):
                    qn = re.sub(r"\s+", " ", _clean_news_html_text(m.group(1))).strip()
                    if qn and not qn.startswith("※"):
                        quests.append(qn)
        elif kind == "host_limit_up":
            m_blk = _NEWS_TARGET_QUEST_BLOCK_RE.search(body_html)
            if m_blk:
                for ln in _clean_news_html_text(m_blk.group(1)).splitlines():
                    qn = ln.strip()
                    if qn and not qn.startswith("※"):
                        quests.append(qn)
            m_plus = _NEWS_PLUS_LIMIT_RE.search(body_txt)
            if m_plus:
                delta = _safe_int(m_plus.group(1), 0)
            m_mul = _NEWS_MUL_LIMIT_RE.search(body_txt)
            if m_mul:
                mult = _safe_int(m_mul.group(1), 0)
            if not quests and (delta > 0 or mult > 0):
                all_multi = True

        deduped = _dedup_str_list(quests)
        if not deduped and not all_multi:
            continue
        out.append(
            CampaignWindow(
                kind=kind,
                news_id=clean_nid,
                news_title=clean_title,
                start_at=st,
                end_at=en,
                quests=deduped,
                all_multi=all_multi,
                limit_delta=delta,
                limit_multiplier=mult,
                expired_applied=False,
            )
        )
    return out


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
    campaign_half_ap: bool = False
    campaign_free_treasure: bool = False
    campaign_host_limit_up: bool = False
    campaign_max_limit: int = 0
    campaign_limit_delta: int = 0
    campaign_updated_at: str = ""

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
            "campaign_half_ap": bool(self.campaign_half_ap),
            "campaign_free_treasure": bool(self.campaign_free_treasure),
            "campaign_host_limit_up": bool(self.campaign_host_limit_up),
            "campaign_max_limit": max(0, int(self.campaign_max_limit or 0)),
            "campaign_limit_delta": max(0, int(self.campaign_limit_delta or 0)),
            "campaign_updated_at": self.campaign_updated_at,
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
            campaign_half_ap=bool(raw.get("campaign_half_ap", False)),
            campaign_free_treasure=bool(raw.get("campaign_free_treasure", False)),
            campaign_host_limit_up=bool(raw.get("campaign_host_limit_up", False)),
            campaign_max_limit=max(0, _safe_int(raw.get("campaign_max_limit"), 0)),
            campaign_limit_delta=max(0, _safe_int(raw.get("campaign_limit_delta"), 0)),
            campaign_updated_at=str(raw.get("campaign_updated_at") or "").strip(),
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
    """周期性限时活动的某一具体期次（如 treasureraid180）。"""

    edition_id: str
    collection_id: str
    edition_no: int = 0
    title: str = ""
    note: str = ""                # 用户自定义小字备注；留空时默认展示活动开启年月（如 26年12月）
    title_locked: bool = False    # 手动编辑过标题后锁定，避免被被动抓包覆盖
    period_month: str = ""
    banner_url: str = ""
    candidate_banners: list[str] = field(default_factory=list)
    banner_locked: bool = False
    event_id: str = ""
    event_status: str = ""        # "" | "active" | "ended"
    period_text: str = ""         # 如 "12/29 17:00 ～ 1/6 20:59" (JST)
    battle_start_at: str = ""     # ISO-8601 (+09:00)
    battle_end_at: str = ""       # ISO-8601 (+09:00)，仅代表战斗截止时间，不含抽卡/兑换期
    reward_end_at: str = ""       # ISO-8601 (+09:00)，抽卡/报酬兑换截止时间（仅供参考）
    updated_at: str = ""

    def default_note(self) -> str:
        """默认备注：活动开启年月（如 '26年12月'）。"""
        if self.battle_start_at:
            dt = _parse_iso_dt(self.battle_start_at)
            if dt is not None:
                jst = dt.astimezone(_JST_TZ)
                return _format_short_ym(jst.year, jst.month)
        pm = str(self.period_month or "").strip()
        if pm:
            m_full = _YM_FULL_RE.search(pm)
            if m_full:
                return _format_short_ym(int(m_full.group(1)), int(m_full.group(2)))
            m_short = _YM_SHORT_RE.match(pm)
            if m_short:
                return _format_short_ym(2000 + int(m_short.group(1)), int(m_short.group(2)))
            if pm.isdigit() and 1 <= int(pm) <= 12:
                ref_dt = _parse_iso_dt(self.updated_at) or datetime.now(timezone.utc)
                return _format_short_ym(ref_dt.astimezone(_JST_TZ).year, int(pm))
        if self.updated_at:
            dt = _parse_iso_dt(self.updated_at)
            if dt is not None:
                jst = dt.astimezone(_JST_TZ)
                return _format_short_ym(jst.year, jst.month)
        return ""

    def display_note(self) -> str:
        """UI 小字备注：优先用户手填备注，留空自动回退活动开启年月（如 '26年12月'）。"""
        return str(self.note or "").strip() or self.default_note()

    def is_battle_ended(self, now_utc: datetime | None = None) -> bool:
        """判断本期活动是否已无法打本（明确标为 ended 或已超过 battle_end_at）。"""
        if self.event_status == "ended":
            return True
        if self.battle_end_at:
            end_dt = _parse_iso_dt(self.battle_end_at)
            if end_dt is not None:
                now_dt = now_utc or datetime.now(timezone.utc)
                if now_dt > end_dt:
                    return True
        return False

    def period_display(self, now_utc: datetime | None = None) -> str:
        """生成面向 UI 的精简活动时间/状态文案（JST）。"""
        ended = self.is_battle_ended(now_utc)
        if self.period_text:
            return f"{self.period_text} JST（已结束）" if ended else f"{self.period_text} JST"
        if self.battle_end_at:
            end_dt = _parse_iso_dt(self.battle_end_at)
            if end_dt is not None:
                jst_end = end_dt.astimezone(_JST_TZ).strftime("%m/%d %H:%M")
                return f"至 {jst_end} JST（已结束）" if ended else f"至 {jst_end} JST"
        if ended:
            return "已结束"
        if self.event_status == "active":
            return "进行中"
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "collection_id": self.collection_id,
            "edition_no": self.edition_no,
            "title": self.title,
            "note": self.note,
            "title_locked": bool(self.title_locked),
            "period_month": self.period_month,
            "banner_url": self.banner_url,
            "candidate_banners": list(self.candidate_banners),
            "banner_locked": bool(self.banner_locked),
            "event_id": self.event_id,
            "event_status": self.event_status,
            "period_text": self.period_text,
            "battle_start_at": self.battle_start_at,
            "battle_end_at": self.battle_end_at,
            "reward_end_at": self.reward_end_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EventEdition | None:
        eid = str(raw.get("edition_id") or "").strip()
        cid = str(raw.get("collection_id") or "").strip()
        if not eid or not cid:
            return None
        ev_st = str(raw.get("event_status") or "").strip().lower()
        if ev_st not in ("", "active", "ended"):
            ev_st = ""
        return cls(
            edition_id=eid,
            collection_id=cid,
            edition_no=max(0, _safe_int(raw.get("edition_no"), 0)),
            title=str(raw.get("title") or "").strip() or eid,
            note=str(raw.get("note") or "").strip(),
            title_locked=bool(raw.get("title_locked", False)),
            period_month=str(raw.get("period_month") or "").strip(),
            banner_url=str(raw.get("banner_url") or "").strip(),
            candidate_banners=_dedup_str_list(raw.get("candidate_banners")),
            banner_locked=bool(raw.get("banner_locked", False)),
            event_id=str(raw.get("event_id") or "").strip(),
            event_status=ev_st,
            period_text=str(raw.get("period_text") or "").strip(),
            battle_start_at=str(raw.get("battle_start_at") or "").strip(),
            battle_end_at=str(raw.get("battle_end_at") or "").strip(),
            reward_end_at=str(raw.get("reward_end_at") or "").strip(),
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
    default_daily_host_limit: int = 0
    campaign_half_ap: bool = False
    campaign_free_treasure: bool = False
    campaign_host_limit_up: bool = False
    campaign_adddrop: bool = False
    campaign_updated_at: str = ""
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
            "default_daily_host_limit": max(0, int(self.default_daily_host_limit or 0)),
            "campaign_half_ap": bool(self.campaign_half_ap),
            "campaign_free_treasure": bool(self.campaign_free_treasure),
            "campaign_host_limit_up": bool(self.campaign_host_limit_up),
            "campaign_adddrop": bool(self.campaign_adddrop),
            "campaign_updated_at": self.campaign_updated_at,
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
            default_daily_host_limit=max(0, _safe_int(raw.get("default_daily_host_limit"), 0)),
            campaign_half_ap=bool(raw.get("campaign_half_ap", False)),
            campaign_free_treasure=bool(raw.get("campaign_free_treasure", False)),
            campaign_host_limit_up=bool(raw.get("campaign_host_limit_up", False)),
            campaign_adddrop=bool(raw.get("campaign_adddrop", False)),
            campaign_updated_at=str(raw.get("campaign_updated_at") or "").strip(),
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
        self._campaign_windows: list[CampaignWindow] = []
        self._planned_events: list[dict[str, Any]] = []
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
        self._probed_event_keys: set[str] = set()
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

                    for cw_raw in raw.get("campaign_schedule") or []:
                        if isinstance(cw_raw, dict):
                            cw = CampaignWindow.from_dict(cw_raw)
                            if cw is not None:
                                self._campaign_windows.append(cw)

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

                if self._sanitize_v2_data_unlocked():
                    need_save = True
                if self._sync_campaign_schedule_unlocked()["changed"]:
                    need_save = True

        if need_save:
            self.save()

    def _sanitize_v2_data_unlocked(self) -> bool:
        """幂等自愈：清洗历史候选杂图/重复 Banner、同步大类最新期封面、补全战货难度标签、回退串台非活动本。"""
        changed = False

        # 1. 清洗每期 candidate_banners，去噪并折叠 banner_event_start_1..N；若未锁定且当前图非最优则升级
        for ed in self._editions.values():
            cleaned = _dedup_banner_candidates(ed.candidate_banners, preferred_url=ed.banner_url)
            if cleaned != ed.candidate_banners:
                ed.candidate_banners = cleaned
                changed = True
            if not ed.banner_locked and cleaned:
                best = max(cleaned, key=_banner_priority)
                if (
                    not ed.banner_url
                    or _is_noisy_banner_url(ed.banner_url)
                    or _banner_priority(best) > _banner_priority(ed.banner_url)
                ):
                    if ed.banner_url != best:
                        ed.banner_url = best
                        changed = True

            # 若用户已将自动发现的活动大类重命名，顺带把仍叫「新活动: xxx #N」的期次标题同步为新名
            coll = self._collections.get(ed.collection_id)
            if (
                coll is not None
                and not coll.auto_discovered
                and not coll.name.startswith("新活动:")
                and ed.title.startswith("新活动:")
            ):
                new_title = f"{coll.name} #{ed.edition_no}" if ed.edition_no > 0 else coll.name
                if ed.title != new_title:
                    ed.title = new_title
                    changed = True

        # 2. 未锁定的按期次活动大类：自动把封面同步到最新一期封面（不再锁死在上一期模板图）
        for coll in self._collections.values():
            if coll.mode != "editions" or coll.banner_locked:
                continue
            latest_ed = self._latest_edition_for_collection_unlocked(coll.collection_id)
            if latest_ed is None or not latest_ed.banner_url or _is_noisy_banner_url(latest_ed.banner_url):
                continue
            cur_u = coll.banner_url
            should_sync = False
            if not cur_u or _is_noisy_banner_url(cur_u):
                should_sync = True
            elif latest_ed.edition_no > 0 and f"/{latest_ed.edition_id.lower()}/" not in cur_u.lower():
                should_sync = True
            elif _banner_priority(latest_ed.banner_url) > _banner_priority(cur_u):
                should_sync = True
            if should_sync and coll.banner_url != latest_ed.banner_url:
                coll.banner_url = latest_ed.banner_url
                changed = True

        # 3. 补全全期战货 difficulty_tag，并把此前因上下文残留串台进活动期的木人/转世/常驻多人本退回未分类
        for ent in self._entries.values():
            if ent.scope == "event" and ent.collection_id != _EXTRA_COLLECTION_ID:
                if not ent.user_locked.get("scope"):
                    m_sup = _SUPPORTER_QID_RE.match(ent.host_url or "")
                    q_type = (m_sup.group(2) or "") if m_sup else ""
                    if _is_non_event_quest_id(ent.quest_id, q_type):
                        ent.scope = "unclassified"
                        ent.collection_id = ""
                        ent.edition_id = ""
                        ent.updated_at = _now_iso()
                        changed = True
                        continue
            if not ent.difficulty_tag and not ent.user_locked.get("difficulty_tag"):
                inferred = _infer_treasureraid_difficulty_tag(ent.collection_id, ent.edition_id, ent.quest_id)
                if inferred:
                    ent.difficulty_tag = inferred
                    changed = True

        return changed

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
                "campaign_schedule": [w.to_dict() for w in self._campaign_windows],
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
        _set_int("default_daily_host_limit", patch.get("default_daily_host_limit"), force=(priority >= 3))

        if priority >= 3:
            camp_touched = False
            for bk in ("campaign_half_ap", "campaign_free_treasure", "campaign_host_limit_up", "campaign_adddrop"):
                if bk in patch and patch[bk] is not None:
                    nv = bool(patch[bk])
                    if bool(getattr(entry, bk)) != nv:
                        setattr(entry, bk, nv)
                        changed = True
                    camp_touched = True
            if camp_touched:
                ts_c = str(patch.get("campaign_updated_at") or _now_iso())
                if entry.campaign_updated_at != ts_c:
                    entry.campaign_updated_at = ts_c
                    changed = True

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

    def _find_edition_for_event_signal_unlocked(
        self,
        *,
        asset_slug: str = "",
        route_slug: str = "",
        event_id: str = "",
    ) -> EventEdition | None:
        """按资产目录 slug（如 godslayer18001 / treasureraid179）、路由 slug 或数字 event_id 精准定位期次。"""
        a_slug = str(asset_slug or "").strip().lower()
        r_slug = str(route_slug or "").strip().lower()
        ev_id = str(event_id or "").strip()

        for cand in (a_slug, r_slug):
            if cand and cand in self._editions:
                return self._editions[cand]

        if ev_id:
            for ed in self._editions.values():
                if ed.event_id and ed.event_id == ev_id:
                    return ed

        # 按已收集 Banner URL 精准反查（例如 godslayer1 的 banner 含 /godslayer18001/ 或 /18001/）
        tokens: list[str] = []
        if a_slug:
            tokens.append(f"/{a_slug}/")
        if ev_id and len(ev_id) >= 4:
            tokens.append(f"/{ev_id}/")
        if tokens:
            for ed in self._editions.values():
                urls = [ed.banner_url, *ed.candidate_banners]
                for u in urls:
                    ul = str(u or "").lower()
                    if any(tok in ul for tok in tokens):
                        return ed
        return None

    def _mark_edition_ended_unlocked(
        self,
        ed: EventEdition,
        *,
        event_id: str = "",
        reason: str = "",
    ) -> bool:
        changed = False
        if event_id and not ed.event_id:
            ed.event_id = event_id
            changed = True
        if ed.event_status != "ended":
            ed.event_status = "ended"
            ed.updated_at = _now_iso()
            changed = True
            if self.log is not None:
                note = f"（{reason}）" if reason else ""
                self.log.info("RaidDB", f"检测到活动已结束：{ed.title} [{ed.edition_id}]{note}")
        return changed

    def _log_event_probe_once(self, key: str, msg: str) -> None:
        if self.log is None:
            return
        with self._lock:
            if key in self._probed_event_keys:
                return
            self._probed_event_keys.add(key)
            if len(self._probed_event_keys) > 200:
                self._probed_event_keys.clear()
        self.log.info("EventProbe", msg)

    def _find_recent_edition_for_collection_unlocked(
        self,
        collection_id: str,
        *,
        event_id: str = "",
        active_only: bool = False,
    ) -> EventEdition | None:
        """为无数字期号的活动路由（如 #event/godslayer）优先按 event_id 匹配，其次复用当月或近 21 天内活跃期次。"""
        ev_id = str(event_id or "").strip()
        if ev_id:
            for ed in self._editions.values():
                if ed.collection_id != collection_id:
                    continue
                if ed.event_id == ev_id:
                    return ed
                if len(ev_id) >= 4:
                    for u in (ed.banner_url, *ed.candidate_banners):
                        ul = str(u or "").lower()
                        if f"/{ev_id}/" in ul or f"{ev_id}/" in ul:
                            return ed
        cur_ym = _now_ym()
        cur_mon = str(int(cur_ym.split("-")[1]))
        now_utc = datetime.now(timezone.utc)
        candidates: list[tuple[int, str, EventEdition]] = []
        for ed in self._editions.values():
            if ed.collection_id != collection_id:
                continue
            if ev_id and ed.event_id and ed.event_id != ev_id:
                continue
            if active_only and ed.is_battle_ended(now_utc):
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
        *,
        event_id: str = "",
        allow_ended_reuse: bool = True,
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
                    event_id=str(event_id or "").strip(),
                    updated_at=_now_iso(),
                )
                self._enrich_edition_from_planned_unlocked(ed, coll.name)
                self._editions[edition_id] = ed
                changed = True
            elif event_id and not ed.event_id:
                ed.event_id = str(event_id).strip()
                changed = True
            if self._enrich_edition_from_planned_unlocked(ed, coll.name):
                changed = True
            return coll, ed, changed

        # 无数字期号路由（如 #event/godslayer）：优先按 event_id 精确匹配，其次复用当月/近期已有期次，否则自动建期
        ed = self._find_recent_edition_for_collection_unlocked(
            coll.collection_id,
            event_id=event_id,
            active_only=not allow_ended_reuse,
        )
        if ed is None:
            cur_ym = _now_ym()
            ym_compact = cur_ym.replace("-", "")
            existing_nos = [e.edition_no for e in self._editions.values() if e.collection_id == coll.collection_id]
            next_no = max(existing_nos, default=0) + 1
            gen_eid = f"{prefix}{event_id}" if event_id else f"{prefix}_{ym_compact}"
            ed = self._editions.get(gen_eid)
            if ed is None:
                ed = EventEdition(
                    edition_id=gen_eid,
                    collection_id=coll.collection_id,
                    edition_no=next_no,
                    title=f"{coll.name} ({cur_ym})",
                    period_month=cur_ym,
                    event_id=str(event_id or "").strip(),
                    updated_at=_now_iso(),
                )
                self._enrich_edition_from_planned_unlocked(ed, coll.name)
                self._editions[gen_eid] = ed
                changed = True
        elif event_id and not ed.event_id:
            ed.event_id = str(event_id).strip()
            changed = True
        if self._enrich_edition_from_planned_unlocked(ed, coll.name):
            changed = True
        return coll, ed, changed

    def _activate_event_slug_unlocked(
        self,
        slug: str,
        *,
        event_id: str = "",
        allow_ended_reuse: bool = True,
    ) -> bool:
        prefix, eno, raw_eid = self._parse_event_slug(slug)
        if not prefix:
            return False
        coll, ed, c_changed = self._ensure_event_edition_unlocked(
            prefix,
            eno,
            raw_eid,
            event_id=event_id,
            allow_ended_reuse=allow_ended_reuse,
        )
        if coll is None or ed is None:
            return False
        self._active_event_ctx = (prefix, ed.edition_no, ed.edition_id, coll.collection_id, time.monotonic())
        self._active_event_fuzzy_banner = (raw_eid == "")
        if c_changed:
            self._passive_captures += 1
        return c_changed

    def _bind_quest_to_active_event_unlocked(self, qid: str, *, quest_type: str = "") -> bool:
        """将当前活跃活动页进入的非多人副本自动归档到对应活动期次。"""
        if not qid or not self._active_event_ctx:
            return False
        if _is_non_event_quest_id(qid, quest_type):
            return False
        prefix, _eno, eid, cid, ts = self._active_event_ctx
        if (time.monotonic() - ts) > self.EVENT_CTX_TTL_S:
            return False

        entry = self._entries.get(qid)
        if entry is not None:
            if entry.scope == "multi" or entry.user_locked.get("scope"):
                return False
            # 若已归属某个合集/期次且并非待分类，不随意覆盖（但允许补齐缺失的战货难度标签）
            if entry.scope == "event" and entry.collection_id:
                if not entry.difficulty_tag and not entry.user_locked.get("difficulty_tag"):
                    inferred = _infer_treasureraid_difficulty_tag(entry.collection_id, entry.edition_id, qid)
                    if inferred:
                        entry.difficulty_tag = inferred
                        entry.updated_at = _now_iso()
                        return True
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
        if not entry.difficulty_tag and not entry.user_locked.get("difficulty_tag"):
            entry.difficulty_tag = _infer_treasureraid_difficulty_tag(coll.collection_id, eid, qid)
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
            if self._bind_quest_to_active_event_unlocked(qid, quest_type=quest_type):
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
                    if q_type in _TRIAL_QUEST_TYPES or qid.startswith("9900"):
                        self._active_event_ctx = None
                        self._active_event_fuzzy_banner = False
                    elif q_type in _EXTRA_QUEST_TYPES:
                        if self._bind_quest_to_extra_unlocked(qid):
                            self._passive_captures += 1
                            changed = True
                    elif _EVENT_HASH_RE.match(oh) or self._active_event_ctx is not None:
                        if self._bind_quest_to_active_event_unlocked(qid, quest_type=q_type):
                            self._passive_captures += 1
                            changed = True
                    elif self._is_extra_ctx_active_unlocked():
                        if self._bind_quest_to_extra_unlocked(qid):
                            self._passive_captures += 1
                            changed = True
        if changed:
            self.save()

    def _latest_edition_for_collection_unlocked(self, collection_id: str) -> EventEdition | None:
        eds = [e for e in self._editions.values() if e.collection_id == collection_id]
        if not eds:
            return None
        eds.sort(key=lambda e: (e.edition_no, e.updated_at or "", e.edition_id), reverse=True)
        return eds[0]

    def _is_latest_edition_unlocked(self, coll: RaidCollection | None, ed: EventEdition | None) -> bool:
        if coll is None or ed is None:
            return True
        latest = self._latest_edition_for_collection_unlocked(coll.collection_id)
        return latest is None or latest.edition_id == ed.edition_id

    @staticmethod
    def _apply_banner_to_targets(
        url: str,
        low: str,
        coll: RaidCollection | None,
        ed: EventEdition | None,
        *,
        is_latest_edition: bool = True,
    ) -> bool:
        if _is_noisy_banner_url(url):
            return False
        changed = False
        new_prio = _banner_priority(url)
        new_fam = _banner_family_key(url)

        if ed is not None:
            existing_fams = {_banner_family_key(u) for u in ed.candidate_banners}
            if new_fam not in existing_fams:
                ed.candidate_banners.append(url)
                changed = True
            if not ed.banner_locked:
                cur_prio = _banner_priority(ed.banner_url)
                if not ed.banner_url or new_prio > cur_prio:
                    if ed.banner_url != url:
                        ed.banner_url = url
                        changed = True
            if changed:
                ed.updated_at = _now_iso()

        if coll is not None and not coll.banner_locked and is_latest_edition:
            cur_u = coll.banner_url
            cur_prio = _banner_priority(cur_u)
            is_older_ed_banner = bool(
                ed is not None
                and ed.edition_no > 0
                and cur_u
                and f"/{ed.edition_id.lower()}/" not in cur_u.lower()
            )
            if not cur_u or is_older_ed_banner or new_prio > cur_prio:
                if coll.banner_url != url:
                    coll.banner_url = url
                    changed = True
        return changed

    def on_asset_url(self, url: str) -> None:
        """零开销被动嗅探当前活动页的 Banner 图片 URL，同时识别 `banner_event_end` 结束信号。"""
        u = str(url or "").strip().split("?", 1)[0]
        if not u:
            return
        low = u.lower()
        if "banner" not in low:
            return
        if not low.endswith((".png", ".jpg", ".jpeg")):
            return

        # 结束横幅（banner_event_end*.png）不作封面图，但作为活动已进入结束/抽卡期的强信号
        m_end = _BANNER_EVENT_END_RE.search(low)
        if m_end:
            end_prefix = m_end.group(1).lower()
            end_num = (m_end.group(2) or "")
            asset_slug = f"{end_prefix}{end_num}"
            changed_end = False
            with self._lock:
                ed = self._find_edition_for_event_signal_unlocked(
                    asset_slug=asset_slug,
                    event_id=end_num if len(end_num) >= 4 else "",
                )
                if ed is not None:
                    changed_end = self._mark_edition_ended_unlocked(
                        ed,
                        event_id=end_num if len(end_num) >= 4 else "",
                        reason=f"banner_event_end:{asset_slug}",
                    )
            if changed_end:
                self.save()
            return

        if _is_noisy_banner_url(u):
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
                        is_latest = self._is_latest_edition_unlocked(coll, ed)
                        if self._apply_banner_to_targets(u, low, coll, ed, is_latest_edition=is_latest):
                            changed = True

            # 兜底：若用户直接停在活动选召页（如 #quest/supporter/903871/3）未经过活动主页，
            # 仅在目标期次或大类缺封面/封面落后时补齐，避免 #mypage 轮播反复改写旧期次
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
                    is_latest = self._is_latest_edition_unlocked(coll, target_ed)
                    ed_needs = target_ed is not None and (
                        not target_ed.banner_url
                        or (not target_ed.banner_locked and _banner_priority(u) > _banner_priority(target_ed.banner_url))
                    )
                    coll_needs = (
                        not coll.banner_locked
                        and is_latest
                        and (
                            not coll.banner_url
                            or (
                                target_ed is not None
                                and target_ed.edition_no > 0
                                and f"/{target_ed.edition_id.lower()}/" not in coll.banner_url.lower()
                            )
                            or _banner_priority(u) > _banner_priority(coll.banner_url)
                        )
                    )
                    if ed_needs or coll_needs:
                        if self._apply_banner_to_targets(
                            u, low, coll, target_ed if ed_needs else None, is_latest_edition=is_latest
                        ):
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

        m_ev_top = _EVENT_TOP_CONTENT_RE.match(path)
        if m_ev_top:
            self._ingest_event_top_content(m_ev_top.group(1), data)
            return

        if _MYPAGE_INDEX_RE.match(path):
            self._ingest_mypage_index(data)
            return

        m_news = _NEWS_DETAIL_RE.match(path)
        if m_news:
            self._ingest_news_detail_api(m_news.group(1), data)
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

    def _ingest_mypage_index(self, data: dict[str, Any]) -> None:
        """捕获主页 `/user/content/index` 的 `option.topic`，精准识别已进入结束/抽卡/兑换期的往期活动。"""
        opt = data.get("option")
        if not isinstance(opt, dict):
            return
        topic = opt.get("topic")
        if not isinstance(topic, dict):
            return

        ended_signals: list[tuple[str, str, str]] = []  # (asset_slug, route_slug, topic_id)
        for items in topic.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                img = str(item.get("image") or "").strip()
                url = str(item.get("url") or "").strip()
                tid = str(item.get("topic_id") or "").strip()
                img_low = img.lower()
                url_low = url.lower()
                is_end = ("banner_event_end" in img_low) or url_low.endswith("/end")
                if not is_end:
                    continue
                asset_slug = ""
                m_img = _ASSET_EVENT_DIR_RE.search("/" + img_low.lstrip("/"))
                if m_img:
                    asset_slug = f"{m_img.group(1).lower()}{m_img.group(2) or ''}"
                route_slug = ""
                m_url = _EVENT_HASH_RE.match(url_low if url_low.startswith("#") else f"#{url_low}")
                if m_url:
                    route_slug = m_url.group(1).lower()
                if asset_slug or route_slug:
                    ended_signals.append((asset_slug, route_slug, tid))

        if not ended_signals:
            return

        changed = False
        matched_ids: list[str] = []
        with self._lock:
            for asset_slug, route_slug, tid in ended_signals:
                ed = self._find_edition_for_event_signal_unlocked(
                    asset_slug=asset_slug,
                    route_slug=route_slug,
                    event_id=tid,
                )
                if ed is None:
                    continue
                matched_ids.append(ed.edition_id)
                if self._mark_edition_ended_unlocked(
                    ed,
                    event_id=tid,
                    reason=f"主页Topic已结束({asset_slug or route_slug})",
                ):
                    changed = True
        if matched_ids:
            sig_key = "mypage_topic:" + ",".join(sorted(set(matched_ids)))
            self._log_event_probe_once(
                sig_key,
                f"mypage topic 已结束活动={sorted(set(matched_ids))} raw={[s[0] or s[1] for s in ended_signals]}",
            )
        if changed:
            self.save()

    def _ingest_event_top_content(self, event_slug: str, data: dict[str, Any]) -> None:
        """捕获 `/<event_slug>/top/content/(new)?index`（战货/神灭/复刻/古战场等活动主页），收录副本与活动期时间。"""
        prefix, _eno, raw_eid = self._parse_event_slug(event_slug)
        if not prefix or prefix in _NON_EVENT_SLUGS:
            return
        with self._lock:
            known_coll = self._find_collection_by_prefix_unlocked(prefix) is not None
        if not raw_eid and not known_coll:
            return

        period_info = _extract_event_period_from_payload(data)
        ev_id = period_info["event_id"]
        ev_title = str(period_info.get("title") or "").strip()
        ev_status = period_info["status"]
        is_ended = ev_status == "ended"

        # 轻量去重探针：新活动或首次进入该活动状态时记录一次精简字段摘要，便于持续适配古战场/四象等
        probe_key = f"top:{event_slug.lower()}:{ev_id}:{period_info['raw_status']}:{ev_status}:{ev_title}"
        opt_summary = _summarize_event_probe_option(data.get("option"))
        self._log_event_probe_once(
            probe_key,
            f"/{event_slug}/top title={ev_title!r} status={ev_status or '?'} raw_status={period_info['raw_status']} "
            f"event_id={ev_id or '-'} period={period_info['period_text']!r} "
            f"battle_end={period_info['battle_end_at'] or '-'} reward_end={period_info['reward_end_at'] or '-'} "
            f"| {opt_summary}",
        )

        html_quests = _extract_quests_from_gbf_html(data.get("data"))
        json_quests: list[dict[str, Any]] = []

        def _walk_json(obj: Any) -> None:
            if isinstance(obj, dict):
                qid = str(obj.get("quest_id") or "").strip()
                cname = str(obj.get("chapter_name") or obj.get("quest_name") or "").strip()
                if qid.isdigit() and len(qid) >= 6:
                    ap = _safe_int(obj.get("action_point"), 0)
                    if cname or ap > 0:
                        json_quests.append({"quest_id": qid, "chapter_name": cname, "ap": ap})
                for k, v in obj.items():
                    if k == "data" and isinstance(v, str):
                        continue
                    if isinstance(v, (dict, list)):
                        _walk_json(v)
            elif isinstance(obj, list):
                for v in obj:
                    if isinstance(v, (dict, list)):
                        _walk_json(v)

        _walk_json(data)
        merged_by_qid: dict[str, dict[str, Any]] = {}
        for q in (*json_quests, *html_quests):
            qid = q["quest_id"]
            if _is_non_event_quest_id(qid, q.get("quest_type", "")):
                continue
            prev = merged_by_qid.get(qid)
            if prev is None:
                merged_by_qid[qid] = dict(q)
            else:
                if q.get("chapter_name") and not prev.get("chapter_name"):
                    prev["chapter_name"] = q["chapter_name"]
                if q.get("ap", 0) > 0 and prev.get("ap", 0) <= 0:
                    prev["ap"] = q["ap"]

        has_period_meta = bool(ev_id or ev_title or ev_status or period_info["battle_end_at"] or period_info["reward_end_at"])
        if not merged_by_qid and not raw_eid and not has_period_meta:
            return

        changed = False
        with self._lock:
            if self._activate_event_slug_unlocked(
                event_slug,
                event_id=ev_id,
                allow_ended_reuse=is_ended,
            ):
                changed = True
            ed: EventEdition | None = None
            if self._active_event_ctx is not None:
                ed = self._editions.get(self._active_event_ctx[2])
            if ed is not None:
                coll = self._collections.get(ed.collection_id)
                coll_name = coll.name if coll is not None else ""
                if ev_title and not ed.title_locked:
                    if ed.title != ev_title and (
                        _is_generic_edition_title(ed.title, coll_name, ed.edition_id) or not ed.title
                    ):
                        ed.title = ev_title
                        changed = True
                if ev_id and not ed.event_id:
                    ed.event_id = ev_id
                    changed = True
                if period_info["battle_start_at"] and ed.battle_start_at != period_info["battle_start_at"]:
                    ed.battle_start_at = period_info["battle_start_at"]
                    st_dt = _parse_iso_dt(ed.battle_start_at)
                    if st_dt is not None:
                        st_ym = st_dt.astimezone(_JST_TZ).strftime("%Y-%m")
                        if ed.period_month != st_ym:
                            ed.period_month = st_ym
                    changed = True
                if period_info["battle_end_at"] and ed.battle_end_at != period_info["battle_end_at"]:
                    ed.battle_end_at = period_info["battle_end_at"]
                    changed = True
                if period_info["period_text"] and ed.period_text != period_info["period_text"]:
                    ed.period_text = period_info["period_text"]
                    changed = True
                if period_info["reward_end_at"] and ed.reward_end_at != period_info["reward_end_at"]:
                    ed.reward_end_at = period_info["reward_end_at"]
                    changed = True
                if is_ended:
                    if self._mark_edition_ended_unlocked(
                        ed,
                        event_id=ev_id,
                        reason=f"活动主页状态结束(/{event_slug})",
                    ):
                        changed = True
                elif ev_status == "active" and ed.event_status != "active":
                    ed.event_status = "active"
                    changed = True
                if changed:
                    ed.updated_at = _now_iso()
            for q in merged_by_qid.values():
                if self._merge_entry_unlocked(
                    {"quest_id": q["quest_id"], "chapter_name": q.get("chapter_name", ""), "ap": q.get("ap", 0)},
                    source="game_api",
                    priority=3,
                ):
                    changed = True
                if self._bind_quest_to_active_event_unlocked(q["quest_id"], quest_type=q.get("quest_type", "")):
                    changed = True
            if changed:
                self._passive_captures += 1
        if changed:
            self.save()

    def _ingest_supporter_api(self, qid: str, data: dict[str, Any]) -> None:
        """从 `/quest/content/supporter/<qid>/...` 提取副本名/AP（防止未开打留下空壳）并识别活动归属。"""
        qid = str(qid or "").strip()
        if not qid:
            return
        option = data.get("option") if isinstance(data.get("option"), dict) else {}

        event_slug = ""
        back_link = str(option.get("back_link") or "").strip()
        m_bl = _BACK_LINK_EVENT_RE.match(back_link)
        if m_bl:
            event_slug = m_bl.group(1)
        elif "is_godslayer_orb_bonus" in option:
            event_slug = "godslayer"

        cname, ap = _extract_supporter_meta_from_payload(qid, data)
        if not event_slug and not cname and ap <= 0:
            return

        changed = False
        with self._lock:
            self._last_supporter_qid = qid
            if cname or ap > 0:
                if self._merge_entry_unlocked(
                    {"quest_id": qid, "chapter_name": cname, "ap": ap},
                    source="game_api",
                    priority=3,
                ):
                    changed = True
            if event_slug:
                if self._activate_event_slug_unlocked(event_slug):
                    changed = True
                if self._bind_quest_to_active_event_unlocked(qid):
                    changed = True
            if changed:
                self._passive_captures += 1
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

    def _ingest_news_detail_api(self, news_id: str, data: dict[str, Any]) -> None:
        """被动捕获 `/news/news_detail/<id>` 响应（JSON 数组经 NetworkBus 包装为 `{"items": [...]}`）。"""
        item: dict[str, Any] | None = None
        raw_items = data.get("items")
        if isinstance(raw_items, list) and raw_items and isinstance(raw_items[0], dict):
            item = raw_items[0]
        elif isinstance(data.get("0"), dict):
            item = data["0"]
        elif isinstance(data.get("contents"), str) or isinstance(data.get("body"), str):
            item = data
        if item is None:
            return
        nid = str(item.get("id") or news_id or "").strip()
        title = str(item.get("title") or "").strip()
        contents = str(item.get("contents") or item.get("body") or "")
        if not contents:
            return
        self.ingest_news_article(nid, title, contents)

    def has_ingested_news(self, news_id: str) -> bool:
        nid = str(news_id or "").strip()
        if not nid:
            return False
        with self._lock:
            return any(w.news_id == nid for w in self._campaign_windows)

    def campaign_windows(self) -> list[CampaignWindow]:
        with self._lock:
            return list(self._campaign_windows)

    def campaign_status_summary(self, *, now_utc: datetime | None = None) -> tuple[str, str]:
        """返回面向 UI 的精简减半状态 `(state, text)`；无生效或预告活动时返回 `("", "")`。"""
        now_dt = now_utc or datetime.now(timezone.utc)
        with self._lock:
            wins = list(self._campaign_windows)
        active = [w for w in wins if w.is_active(now_dt)]
        if active:
            end_dts = [dt for dt in (_parse_iso_dt(w.end_at) for w in active) if dt is not None]
            if end_dts:
                latest_end = max(end_dts).astimezone(_JST_TZ).strftime("%m/%d %H:%M")
                return "active", f"减半中 · 至 {latest_end}"
            return "active", "减半中"
        upcoming = [w for w in wins if w.is_upcoming(now_dt)]
        if upcoming:
            st_dts = [dt for dt in (_parse_iso_dt(w.start_at) for w in upcoming) if dt is not None]
            if st_dts:
                earliest_st = min(st_dts).astimezone(_JST_TZ).strftime("%m/%d %H:%M")
                return "upcoming", f"预告 · {earliest_st} 开启"
            return "upcoming", "活动预告"
        return "", ""

    def _active_windows_for_kind_unlocked(self, kind: str, now_dt: datetime) -> list[CampaignWindow]:
        return [w for w in self._campaign_windows if w.kind == kind and w.is_active(now_dt)]

    def _is_entry_covered_by_active_window_unlocked(
        self,
        chapter_name: str,
        kind: str,
        now_dt: datetime,
    ) -> bool:
        for w in self._campaign_windows:
            if w.kind == kind and w.is_active(now_dt) and w.matches_name(chapter_name):
                return True
        return False

    def ingest_news_article(
        self,
        news_id: str,
        news_title: str,
        contents_html: str,
        *,
        now_utc: datetime | None = None,
    ) -> list[CampaignWindow]:
        """从官方公告 HTML 提取减半日程并落盘，随后立即按当前时间同步生效/预告/过期状态。"""
        parsed = parse_campaign_news_html(news_id, news_title, contents_html, ref_utc=now_utc)
        if not parsed:
            return []

        now_dt = now_utc or datetime.now(timezone.utc)
        with self._lock:
            changed = False
            for nw in parsed:
                existing = next(
                    (
                        w for w in self._campaign_windows
                        if w.kind == nw.kind and (
                            (nw.news_id and w.news_id == nw.news_id)
                            or (w.start_at == nw.start_at and w.end_at == nw.end_at)
                        )
                    ),
                    None,
                )
                if existing is not None:
                    same = (
                        existing.news_title == nw.news_title
                        and existing.start_at == nw.start_at
                        and existing.end_at == nw.end_at
                        and existing.quests == nw.quests
                        and existing.all_multi == nw.all_multi
                        and existing.limit_delta == nw.limit_delta
                        and existing.limit_multiplier == nw.limit_multiplier
                    )
                    if not same:
                        existing.news_id = nw.news_id or existing.news_id
                        existing.news_title = nw.news_title or existing.news_title
                        existing.start_at = nw.start_at
                        existing.end_at = nw.end_at
                        existing.quests = list(nw.quests)
                        existing.all_multi = nw.all_multi
                        existing.limit_delta = nw.limit_delta
                        existing.limit_multiplier = nw.limit_multiplier
                        existing.expired_applied = False
                        changed = True
                else:
                    self._campaign_windows.append(nw)
                    changed = True

            # 清理过期超过 45 天的旧日程，保持 raid_catalog.json 精简
            keep: list[CampaignWindow] = []
            for w in self._campaign_windows:
                en = _parse_iso_dt(w.end_at)
                if en is not None and (now_dt - en) > timedelta(days=45):
                    changed = True
                    continue
                keep.append(w)
            self._campaign_windows = keep

            sync_res = self._sync_campaign_schedule_unlocked(now_utc=now_dt)
            if sync_res["changed"]:
                changed = True
            if changed:
                self._passive_captures += 1

        if changed:
            self.save()
        if self.log is not None:
            summary_bits: list[str] = []
            for w in parsed:
                if w.kind == "half_ap":
                    summary_bits.append(f"AP半减({len(w.quests)}本)")
                elif w.kind == "free_treasure":
                    summary_bits.append(f"免门票({len(w.quests)}本)")
                elif w.kind == "host_limit_up":
                    tag = f"+{w.limit_delta}" if w.limit_delta else (f"×{w.limit_multiplier}" if w.limit_multiplier else "UP")
                    summary_bits.append(f"自发次数{tag}")
            st_disp = parsed[0].start_at[:16].replace("T", " ")
            en_disp = parsed[0].end_at[:16].replace("T", " ")
            title_s = parsed[0].news_title or f"公告#{news_id}"
            self.log.info(
                "RaidDB",
                f"已从公告同步减半日程「{title_s}」：{' / '.join(summary_bits)}（{st_disp} ~ {en_disp} JST）",
            )
        return parsed

    def _sync_campaign_schedule_unlocked(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """按当前时间应用生效中的公告减半日程，并自动回收已到期日程（含恢复每日上限）。"""
        now_dt = now_utc or datetime.now(timezone.utc)
        if not self._campaign_windows:
            return {"changed": False, "activated": 0, "expired": 0}

        changed = False
        activated_cnt = 0
        expired_cnt = 0
        now_ts = _now_iso()

        active_by_kind: dict[str, list[tuple[CampaignWindow, tuple[set[str], set[str]]]]] = {
            "half_ap": [],
            "free_treasure": [],
            "host_limit_up": [],
        }
        newly_expired: list[tuple[CampaignWindow, tuple[set[str], set[str]]]] = []

        for w in self._campaign_windows:
            cache = w.quest_norm_sets()
            if w.is_active(now_dt):
                active_by_kind[w.kind].append((w, cache))
            elif w.is_expired(now_dt) and not w.expired_applied:
                newly_expired.append((w, cache))

        multi_entries = [e for e in self._entries.values() if e.scope == "multi" and not e.hidden]

        # 1. 回收刚到期的子活动日程（若无其它同类型生效日程覆盖，则清除标记并恢复平时上限）
        if newly_expired:
            for w, w_cache in newly_expired:
                other_active = active_by_kind[w.kind]
                for e in multi_entries:
                    if not w.matches_name(e.chapter_name, _cache=w_cache):
                        continue
                    still_covered = any(ow.matches_name(e.chapter_name, _cache=oc) for ow, oc in other_active)
                    if still_covered:
                        continue
                    if w.kind == "half_ap" and e.campaign_half_ap:
                        e.campaign_half_ap = False
                        e.campaign_updated_at = now_ts
                        changed = True
                    elif w.kind == "free_treasure" and e.campaign_free_treasure:
                        e.campaign_free_treasure = False
                        e.campaign_updated_at = now_ts
                        changed = True
                    elif w.kind == "host_limit_up":
                        ent_changed = False
                        if e.campaign_host_limit_up:
                            e.campaign_host_limit_up = False
                            ent_changed = True
                        if e.default_daily_host_limit > 0 and e.daily_host_limit != e.default_daily_host_limit:
                            e.daily_host_limit = e.default_daily_host_limit
                            ent_changed = True
                        elif e.default_daily_host_limit <= 0 and w.limit_delta > 0 and e.daily_host_limit > w.limit_delta:
                            e.daily_host_limit = max(1, e.daily_host_limit - w.limit_delta)
                            ent_changed = True
                        if ent_changed:
                            e.campaign_updated_at = now_ts
                            e.updated_at = now_ts
                            changed = True
                w.expired_applied = True
                expired_cnt += 1
                changed = True

        # 2. 应用当前生效中的子活动日程
        for kind, active_list in active_by_kind.items():
            if not active_list:
                continue
            for e in multi_entries:
                matched_wins = [w for w, wc in active_list if w.matches_name(e.chapter_name, _cache=wc)]
                if not matched_wins:
                    continue
                if kind == "half_ap":
                    if not e.campaign_half_ap:
                        e.campaign_half_ap = True
                        e.campaign_updated_at = now_ts
                        activated_cnt += 1
                        changed = True
                elif kind == "free_treasure":
                    if not e.campaign_free_treasure:
                        e.campaign_free_treasure = True
                        e.campaign_updated_at = now_ts
                        activated_cnt += 1
                        changed = True
                elif kind == "host_limit_up":
                    ent_changed = False
                    if not e.campaign_host_limit_up:
                        e.campaign_host_limit_up = True
                        ent_changed = True
                    max_delta = max((mw.limit_delta for mw in matched_wins), default=0)
                    if max_delta > 0 and e.default_daily_host_limit > 0 and e.daily_host_limit <= e.default_daily_host_limit:
                        e.daily_host_limit = e.default_daily_host_limit + max_delta
                        ent_changed = True
                    if ent_changed:
                        e.campaign_updated_at = now_ts
                        activated_cnt += 1
                        changed = True

        # 3. 同步所有多人分区卡片角标
        if changed or active_by_kind["host_limit_up"] or newly_expired:
            for gid in list(self._groups.keys()):
                if self._recompute_group_campaign_unlocked(gid, now_utc=now_dt):
                    changed = True

        return {"changed": changed, "activated": activated_cnt, "expired": expired_cnt}

    def sync_campaign_schedule(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """线程安全地按当前时刻触发公告减半日程生效/到期回收，并在变化时落盘通知下游。"""
        with self._lock:
            res = self._sync_campaign_schedule_unlocked(now_utc=now_utc)
        if res["changed"]:
            self.save()
            if self.log is not None:
                if res["expired"] > 0:
                    self.log.info("RaidDB", f"公告减半日程到期，已自动清理 {res['expired']} 项过期活动状态并恢复上限")
                elif res["activated"] > 0:
                    self.log.info("RaidDB", f"公告减半日程生效，已自动更新 {res['activated']} 项副本减半/免门票/次数状态")
        return res

    @staticmethod
    def _normalize_planned_event_dict(item: Any) -> dict[str, Any] | None:
        if hasattr(item, "to_dict") and callable(item.to_dict):
            raw = item.to_dict()
        elif isinstance(item, dict):
            raw = dict(item)
        else:
            return None
        title = str(raw.get("title") or "").strip()
        cid = str(raw.get("collection_id") or "").strip()
        status = str(raw.get("status") or "planned").strip().lower()
        if status in ("postponed", "cancelled"):
            return None
        if not title and not cid:
            return None
        return {
            "collection_id": cid,
            "title": title,
            "note": str(raw.get("note") or "").strip(),
            "period_month": str(raw.get("period_month") or "").strip(),
            "period_text": str(raw.get("period_text") or "").strip(),
            "start_at": str(raw.get("start_at") or "").strip(),
            "end_at": str(raw.get("end_at") or "").strip(),
            "fuzzy_window": str(raw.get("fuzzy_window") or "").strip(),
        }

    def _enrich_edition_from_planned_unlocked(
        self,
        ed: EventEdition,
        coll_name: str = "",
    ) -> bool:
        """用官网预告的 `planned_events` 非破坏式补全活动期次标题、起止时间与备注（尊重用户锁定与游戏真实标题）。"""
        if not self._planned_events:
            return False
        ed_cid = str(ed.collection_id or "").strip()
        ed_pm = str(ed.period_month or "").strip()
        ed_title_norm = compact_norm(ed.title)
        if not coll_name:
            coll = self._collections.get(ed_cid)
            coll_name = coll.name if coll is not None else ""

        same_coll = [pe for pe in self._planned_events if pe["collection_id"] == ed_cid] if ed_cid else []
        matched: dict[str, Any] | None = None

        # 1. 优先按活动标题匹配
        if ed_title_norm and not _is_generic_edition_title(ed.title, coll_name, ed.edition_id):
            for pe in (same_coll or self._planned_events):
                pe_norm = compact_norm(pe["title"])
                if not pe_norm:
                    continue
                if pe_norm == ed_title_norm or (
                    min(len(pe_norm), len(ed_title_norm)) >= 4
                    and (pe_norm in ed_title_norm or ed_title_norm in pe_norm)
                ):
                    matched = pe
                    break

        # 2. 若期次仍是占位名，按 (collection_id, period_month) 唯一匹配，避免同月双活动串期
        if matched is None and same_coll and ed_pm:
            same_month = [pe for pe in same_coll if pe["period_month"] == ed_pm]
            if len(same_month) == 1:
                matched = same_month[0]

        if matched is None:
            return False

        changed = False
        if (
            matched["title"]
            and not ed.title_locked
            and _is_generic_edition_title(ed.title, coll_name, ed.edition_id)
        ):
            ed.title = matched["title"]
            changed = True
        if matched["period_text"] and not ed.period_text:
            ed.period_text = matched["period_text"]
            changed = True
        if matched["start_at"] and not ed.battle_start_at:
            ed.battle_start_at = matched["start_at"]
            changed = True
        if matched["end_at"] and not ed.battle_end_at:
            ed.battle_end_at = matched["end_at"]
            changed = True
        if matched["note"] and not ed.note:
            ed.note = matched["note"]
            changed = True
        elif matched["fuzzy_window"] and not ed.period_text and not ed.note:
            ed.note = matched["fuzzy_window"]
            changed = True
        if changed:
            ed.updated_at = _now_iso()
        return changed

    def apply_official_schedule(self, planned_events: list[Any]) -> int:
        """载入官网预告活动列表，并对现有活动期次执行非破坏式预填/补全，返回更新的期次数。"""
        normalized: list[dict[str, Any]] = []
        for item in (planned_events or []):
            d = self._normalize_planned_event_dict(item)
            if d is not None:
                normalized.append(d)
        updated_cnt = 0
        with self._lock:
            self._planned_events = normalized
            for ed in self._editions.values():
                if self._enrich_edition_from_planned_unlocked(ed):
                    updated_cnt += 1
        if updated_cnt > 0:
            self.save()
            if self.log is not None:
                self.log.info("RaidDB", f"已按官网活动预告自动补全 {updated_cnt} 个活动期次信息")
        return updated_cnt

    def _recompute_group_campaign_unlocked(
        self,
        group_id: str,
        *,
        now_utc: datetime | None = None,
    ) -> bool:
        gid = str(group_id or "").strip()
        grp = self._groups.get(gid)
        if grp is None:
            return False
        raids = [e for e in self._entries.values() if e.scope == "multi" and e.group_id == gid and not e.hidden]
        if not raids:
            return False
        half_ap = any(e.campaign_half_ap for e in raids)
        free_tr = any(e.campaign_free_treasure for e in raids)
        lim_up = any(e.campaign_host_limit_up for e in raids)
        max_lim = max((e.daily_host_limit for e in raids if e.campaign_host_limit_up and e.daily_host_limit > 0), default=0) if lim_up else 0
        lim_delta = 0
        if lim_up:
            now_dt = now_utc or datetime.now(timezone.utc)
            active_lim_wins = self._active_windows_for_kind_unlocked("host_limit_up", now_dt)
            for w in active_lim_wins:
                if w.limit_delta > lim_delta and any(w.matches_name(e.chapter_name) for e in raids):
                    lim_delta = w.limit_delta
        changed = False
        if grp.campaign_half_ap != half_ap:
            grp.campaign_half_ap = half_ap
            changed = True
        if grp.campaign_free_treasure != free_tr:
            grp.campaign_free_treasure = free_tr
            changed = True
        if grp.campaign_host_limit_up != lim_up:
            grp.campaign_host_limit_up = lim_up
            changed = True
        if grp.campaign_max_limit != max_lim:
            grp.campaign_max_limit = max_lim
            changed = True
        if grp.campaign_limit_delta != lim_delta:
            grp.campaign_limit_delta = lim_delta
            changed = True
        if changed:
            grp.campaign_updated_at = _now_iso()
        return changed

    def clear_entry_host_limit_boost(self, quest_id: str) -> RaidEntry | None:
        """运行期确认次数提升活动已结束时，将副本每日上限回退至平时默认上限并同步分区状态。"""
        qid = str(quest_id or "").strip()
        if not qid:
            return None
        changed = False
        with self._lock:
            entry = self._entries.get(qid)
            if entry is None:
                return None
            if entry.default_daily_host_limit > 0 and entry.daily_host_limit != entry.default_daily_host_limit:
                entry.daily_host_limit = entry.default_daily_host_limit
                changed = True
            if entry.campaign_host_limit_up:
                entry.campaign_host_limit_up = False
                changed = True
            if changed:
                now_ts = _now_iso()
                entry.campaign_updated_at = now_ts
                entry.updated_at = now_ts
                if entry.group_id:
                    self._recompute_group_campaign_unlocked(entry.group_id)
        if changed:
            self.save()
        return entry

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

            saw_half_field = False
            saw_free_fields = False
            saw_limit_fields = False
            grp_half = False
            grp_free = False
            grp_lim_up = False
            grp_max_lim = 0
            now_ts = _now_iso()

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
                camp = _extract_stage_quest_campaign(item)
                patch: dict[str, Any] = {
                    "quest_id": qid,
                    "chapter_name": cname,
                    "quest_thumb": qthumb,
                    "scope": "multi",
                    "category": cat,
                    "group_id": str(group_id),
                    "group_thumb": gthumb,
                    "ap": ap,
                    "level": lvl,
                    "daily_host_limit": camp["daily_host_limit"],
                    "default_daily_host_limit": camp["default_daily_host_limit"],
                }
                if camp["has_half_field"]:
                    saw_half_field = True
                    patch["campaign_half_ap"] = camp["campaign_half_ap"]
                    if camp["campaign_half_ap"]:
                        grp_half = True
                if camp["has_free_fields"]:
                    saw_free_fields = True
                    # GBF stage_detail 在消費トレジャー0 活动期间往往仍返回原消耗数：若官方公告明确覆盖该本免门票，不以 False 冲掉
                    eff_free = bool(camp["campaign_free_treasure"]) or self._is_entry_covered_by_active_window_unlocked(
                        cname, "free_treasure", datetime.now(timezone.utc)
                    )
                    patch["campaign_free_treasure"] = eff_free
                    if eff_free:
                        grp_free = True
                if camp["has_limit_fields"]:
                    saw_limit_fields = True
                    patch["campaign_host_limit_up"] = camp["campaign_host_limit_up"]
                    if camp["campaign_host_limit_up"]:
                        grp_lim_up = True
                        if camp["daily_host_limit"] > grp_max_lim:
                            grp_max_lim = camp["daily_host_limit"]
                if camp["has_adddrop_field"]:
                    patch["campaign_adddrop"] = camp["campaign_adddrop"]
                if camp["has_half_field"] or camp["has_free_fields"] or camp["has_limit_fields"] or camp["has_adddrop_field"]:
                    patch["campaign_updated_at"] = now_ts

                if self._merge_entry_unlocked(patch, source="game_api", priority=3):
                    changed = True

            if grp is not None and (saw_half_field or saw_free_fields or saw_limit_fields):
                if self._recompute_group_campaign_unlocked(str(group_id)):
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
        camp = _extract_stage_quest_campaign(data)
        has_camp = bool(camp["has_limit_fields"] or camp["has_half_field"] or camp["has_free_fields"] or camp["has_adddrop_field"])
        if not cname and ap <= 0 and not has_camp:
            return

        patch: dict[str, Any] = {"quest_id": qid, "chapter_name": cname, "ap": ap}
        if camp["daily_host_limit"] > 0:
            patch["daily_host_limit"] = camp["daily_host_limit"]
        if camp["default_daily_host_limit"] > 0:
            patch["default_daily_host_limit"] = camp["default_daily_host_limit"]
        if camp["has_half_field"]:
            patch["campaign_half_ap"] = camp["campaign_half_ap"]
        if camp["has_free_fields"]:
            patch["campaign_free_treasure"] = camp["campaign_free_treasure"]
        if camp["has_limit_fields"]:
            patch["campaign_host_limit_up"] = camp["campaign_host_limit_up"]
        if camp["has_adddrop_field"]:
            patch["campaign_adddrop"] = camp["campaign_adddrop"]

        changed = False
        with self._lock:
            if self._merge_entry_unlocked(
                patch,
                source="game_api",
                priority=3,
            ):
                changed = True
                ent = self._entries.get(qid)
                if ent is not None and ent.scope == "multi" and ent.group_id and has_camp:
                    self._recompute_group_campaign_unlocked(ent.group_id)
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

    def is_quest_expired(
        self,
        quest_id: str,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str]:
        """判断指定副本是否属于「已结束的限时活动期次」（绝不误判常驻多人本 / Extra 特殊本 / 未分类本）。"""
        qid = str(quest_id or "").strip()
        if not qid:
            return False, ""
        with self._lock:
            entry = self._entries.get(qid)
            if entry is None:
                return False, ""
            if entry.scope != "event" or not entry.edition_id or entry.collection_id == _EXTRA_COLLECTION_ID:
                return False, ""
            ed = self._editions.get(entry.edition_id)
            if ed is None or not ed.is_battle_ended(now_utc):
                return False, ""
            reason = f"{ed.title} 已结束"
            if ed.battle_end_at:
                end_dt = _parse_iso_dt(ed.battle_end_at)
                if end_dt is not None:
                    reason = f"{ed.title} 已于 {end_dt.astimezone(_JST_TZ).strftime('%m/%d %H:%M')} JST 结束"
            return True, reason

    def is_boss_name_exclusively_expired(
        self,
        boss_entry: str,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str]:
        """判断进场刷新名单中的一项是否「仅对应已结束的活动副本」（若同时命中常驻/在期副本则绝不清理）。"""
        s = str(boss_entry or "").strip()
        if not s:
            return False, ""
        if s.lower().startswith("qid:"):
            return self.is_quest_expired(s[4:].strip(), now_utc=now_utc)
        s_norm = normalize_text(s)
        if not s_norm:
            return False, ""
        with self._lock:
            expired_reason = ""
            matched_active = False
            for ent in self._entries.values():
                hit = False
                if ent.chapter_name and normalize_text(ent.chapter_name) == s_norm:
                    hit = True
                else:
                    for bn in ent.boss_names:
                        if normalize_text(bn) == s_norm:
                            hit = True
                            break
                if not hit:
                    continue
                if (
                    ent.scope == "event"
                    and ent.edition_id
                    and ent.collection_id != _EXTRA_COLLECTION_ID
                ):
                    ed = self._editions.get(ent.edition_id)
                    if ed is not None and ed.is_battle_ended(now_utc):
                        if not expired_reason:
                            expired_reason = f"{ed.title} 已结束"
                        continue
                matched_active = True
                break
            if expired_reason and not matched_active:
                return True, expired_reason
            return False, ""

    def set_edition_status(
        self,
        edition_id: str,
        status: str,
        *,
        reason: str = "",
    ) -> bool:
        """设置活动期状态（`active` / `ended` / `""`），返回是否有变更。"""
        eid = str(edition_id or "").strip()
        st = str(status or "").strip().lower()
        if not eid or st not in ("", "active", "ended"):
            return False
        changed = False
        with self._lock:
            ed = self._editions.get(eid)
            if ed is None:
                return False
            if st == "ended":
                changed = self._mark_edition_ended_unlocked(ed, reason=reason)
            elif ed.event_status != st:
                ed.event_status = st
                ed.updated_at = _now_iso()
                changed = True
        if changed:
            self.save()
        return changed

    def mark_quest_edition_ended(self, quest_id: str, *, reason: str = "") -> bool:
        """将指定活动副本所属期次标为已结束（常驻多人本 / Extra / 未分类本不生效）。"""
        qid = str(quest_id or "").strip()
        if not qid:
            return False
        with self._lock:
            ent = self._entries.get(qid)
            if (
                ent is None
                or ent.scope != "event"
                or not ent.edition_id
                or ent.collection_id == _EXTRA_COLLECTION_ID
            ):
                return False
            eid = ent.edition_id
        return self.set_edition_status(eid, "ended", reason=reason)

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
        """生成肝度统计悬停气泡用的自动继承归属文本（如 'うおとら絵巻（26年12月）· VH·门票'）。"""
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
                        head = ed.title or (f"{cname} #{ed.edition_no}" if ed.edition_no else cname)
                        note_s = ed.display_note()
                        if note_s:
                            head += f"（{note_s}）"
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
            ed_titles = {
                ed.edition_id: f"{ed.title} {ed.note} {ed.display_note()} {ed.edition_id} {ed.period_month}"
                for ed in self._editions.values()
            }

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
            old_name = coll.name
            if name is not None and str(name).strip():
                coll.name = str(name).strip()
                if coll.name != old_name:
                    for ed in self._editions.values():
                        if ed.collection_id == cid and not ed.title_locked and _is_generic_edition_title(ed.title, old_name, ed.edition_id):
                            ed.title = f"{coll.name} #{ed.edition_no}" if ed.edition_no else coll.name
                            ed.updated_at = _now_iso()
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
                    if not ed.title_locked and _is_generic_edition_title(ed.title, src.name, ed.edition_id):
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
        note: str = "",
        period_month: str = "",
        banner_url: str = "",
        title_locked: bool | None = None,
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
            clean_title = title.strip()
            clean_note = note.strip()
            clean_banner = banner_url.strip()
            if ed is None:
                is_locked = bool(title_locked) if title_locked is not None else bool(
                    clean_title and not _is_generic_edition_title(clean_title, coll.name, eid)
                )
                ed = EventEdition(
                    edition_id=eid,
                    collection_id=cid,
                    edition_no=max(0, edition_no),
                    title=clean_title or (f"{coll.name} #{edition_no}" if edition_no else eid),
                    note=clean_note,
                    title_locked=is_locked,
                    period_month=period_month.strip() or _now_ym(),
                    banner_url=clean_banner,
                    candidate_banners=[clean_banner] if clean_banner else [],
                    banner_locked=bool(clean_banner),
                    updated_at=_now_iso(),
                )
                self._editions[eid] = ed
            else:
                if clean_title:
                    ed.title = clean_title
                    if title_locked is not None:
                        ed.title_locked = bool(title_locked)
                    elif not _is_generic_edition_title(clean_title, coll.name, eid):
                        ed.title_locked = True
                if clean_note:
                    ed.note = clean_note
                if period_month.strip():
                    ed.period_month = period_month.strip()
                if edition_no > 0:
                    ed.edition_no = edition_no
                if clean_banner:
                    ed.banner_url = clean_banner
                    ed.banner_locked = True
                    if clean_banner not in ed.candidate_banners:
                        ed.candidate_banners.append(clean_banner)
                ed.updated_at = _now_iso()
            if ed.banner_url and not coll.banner_locked and self._is_latest_edition_unlocked(coll, ed):
                coll.banner_url = ed.banner_url
        self.save()
        return ed

    def update_edition(
        self,
        edition_id: str,
        *,
        title: str | None = None,
        note: str | None = None,
        period_month: str | None = None,
        edition_no: int | None = None,
        banner_url: str | None = None,
        event_status: str | None = None,
    ) -> EventEdition | None:
        """编辑已有活动期次信息（支持修改标题、清空/自定义小字备注、修改月份/期号/Banner）。"""
        eid = str(edition_id or "").strip()
        if not eid:
            return None
        with self._lock:
            ed = self._editions.get(eid)
            if ed is None:
                return None
            coll = self._collections.get(ed.collection_id)
            if title is not None:
                clean_title = str(title).strip()
                if clean_title:
                    ed.title = clean_title
                    ed.title_locked = True
            if note is not None:
                ed.note = str(note).strip()
            if period_month is not None:
                ed.period_month = str(period_month).strip()
            if edition_no is not None:
                ed.edition_no = max(0, _safe_int(edition_no, ed.edition_no))
            if banner_url is not None:
                clean_banner = str(banner_url).strip()
                ed.banner_url = clean_banner
                ed.banner_locked = bool(clean_banner)
                if clean_banner and clean_banner not in ed.candidate_banners:
                    ed.candidate_banners.append(clean_banner)
            if event_status is not None:
                st = str(event_status).strip().lower()
                if st in ("", "active", "ended"):
                    ed.event_status = st
            ed.updated_at = _now_iso()
            if coll is not None and ed.banner_url and not coll.banner_locked and self._is_latest_edition_unlocked(coll, ed):
                coll.banner_url = ed.banner_url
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
            coll = self._collections.get(ed.collection_id)
            if coll is not None and not coll.banner_locked and self._is_latest_edition_unlocked(coll, ed):
                coll.banner_url = chosen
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
