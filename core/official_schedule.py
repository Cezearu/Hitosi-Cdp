"""GBF 官网公告抓取（Kuroco JSON API）与 `official_schedule.json` 共享日程协议。

职责划分：
  1. 公网只读抓取：`granbluefantasy.com/rcms-api/1/news` 与 `/news/details/<id>`（纯 JSON，零浏览器开销）；
  2. 共享日程存储：`data/official_schedule.json` 作为 Antigravity cronjob 与 `hitosi_cdp` 之间的解耦协议：
     - `seen_official_news`: 已处理的官网新闻 topics_id 记录（避免重复处理）；
     - `monthly_summaries`: 每月「これからの『グランブルーファンタジー』」摘要；
     - `planned_events`: 本月/近期活动日程（用于自动匹配与预填副本库 `EventEdition` 的标题、起止时间与备注）；
     - `pending_campaign_checks`: 待 `hitosi_cdp` 在游戏空闲 1 小时后零点击进入 `#news/1/1` → `#news/detail/<id>` 抓取精确减半表的任务队列。
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "OFFICIAL_NEWS_API_BASE",
    "OFFICIAL_NEWS_WEB_BASE",
    "PlannedEvent",
    "PendingCampaignCheck",
    "OfficialScheduleStore",
    "classify_official_news_subject",
    "html_to_clean_text",
    "fetch_official_news_list",
    "fetch_official_news_detail",
    "infer_collection_id_from_text",
]

OFFICIAL_NEWS_API_BASE = "https://granbluefantasy.com/rcms-api/1"
OFFICIAL_NEWS_WEB_BASE = "https://granbluefantasy.com/ja/news"
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

_JST_TZ = timezone(timedelta(hours=9))
_BJ_TZ = timezone(timedelta(hours=8))

_NON_RAID_CAMPAIGN_EXCLUDES = (
    "スターターセット",
    "プレゼントキャンペーン",
    "グッズ",
    "リポスト",
    "フォロー",
    "twitter",
    "xキャンペーン",
    "スカイスコープ",
    "ミッション",
    "tvcm",
    "コラボカフェ",
    "サイストア",
    "セール",
    "年越しセット",
    "販売のお知らせ",
    "ガチャセット",
    "スキンセット",
    "アンケート",
    "コンテスト",
    "アワード",
    "マンスリーキャンペーン",
    "サンドボックス",
    "スカイコンパス",
)

_EVENT_SUBJECT_KEYWORDS = (
    "イベント",
    "古戦場",
    "四象降臨",
    "神滅戦",
    "ドレッドバラージュ",
    "ブレイブグラウンド",
    "バブ・イールの塔",
    "年年歳歳",
    "ゼノ・",
)

_SCHEDULE_UPDATE_KEYWORDS = (
    "緊急メンテナンス",
    "メンテナンス",
    "生放送",
    "延期",
    "開催期間の変更",
    "スケジュール変更",
    "スケジュールについて",
    "お詫びと補てん",
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso_bj() -> str:
    return datetime.now(_BJ_TZ).isoformat(timespec="seconds")


def _parse_iso_dt(raw: str | None) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_JST_TZ)
    return dt


def _norm(s: str | None) -> str:
    return unicodedata.normalize("NFKC", str(s or "")).strip().lower()


def classify_official_news_subject(subject: str) -> str:
    """将官网新闻标题粗分为 koregra / campaign / schedule_update / event / other。"""
    raw = str(subject or "").strip()
    low = _norm(raw)
    if not raw:
        return "other"
    if "これからの" in raw and "グランブルーファンタジー" in raw:
        return "koregra"
    if "キャンペーン" in raw or "半額" in raw or "1/2" in low:
        if not any(ex in low for ex in _NON_RAID_CAMPAIGN_EXCLUDES):
            return "campaign"
    if any(kw in raw for kw in _SCHEDULE_UPDATE_KEYWORDS):
        # 仅当涉及维护/延期/日程变动或生放送汇总时归为 schedule_update（排除纯生放送预告播报）
        if "生放送" in raw and not any(k in raw for k in ("まとめ", "発表", "スケジュール", "延期", "変更")):
            return "other"
        return "schedule_update"
    if any(kw in raw for kw in _EVENT_SUBJECT_KEYWORDS):
        return "event"
    return "other"


def infer_collection_id_from_text(text: str) -> str:
    """根据活动名称推断副本库标准 collection_id（未知返回空串）。"""
    s = str(text or "")
    if not s:
        return ""
    if "古戦場" in s or "星の古戦場" in s or "ドレッドバラージュ" in s:
        return "teamraid"
    if "四象降臨" in s:
        return "advent"
    if "神滅戦" in s:
        return "terra"
    if "ブレイブグラウンド" in s or "バブ・イールの塔" in s or "勇气战" in s:
        return "proving"
    if any(k in s for k in ("シナリオイベント", "月末", "ストーリーイベント", "復刻", "年年歳歳")):
        return "treasureraid"
    return ""


def html_to_clean_text(raw_html: str) -> str:
    """将官网公告 HTML 转为紧凑可读的纯文本/Markdown（保留标题层级与日期结构，去除图片与样式噪音）。"""
    s = str(raw_html or "")
    if not s:
        return ""
    s = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", "", s, flags=re.I | re.S)
    s = re.sub(r"<figure[^>]*>.*?</figure>", "\n", s, flags=re.I | re.S)
    s = re.sub(r"<h1[^>]*>(.*?)</h1>", lambda m: f"\n# {m.group(1).strip()}\n", s, flags=re.I | re.S)
    s = re.sub(r"<h2[^>]*>(.*?)</h2>", lambda m: f"\n## {m.group(1).strip()}\n", s, flags=re.I | re.S)
    s = re.sub(r"<h3[^>]*>(.*?)</h3>", lambda m: f"\n### {m.group(1).strip()}\n", s, flags=re.I | re.S)
    s = re.sub(r"<h4[^>]*>(.*?)</h4>", lambda m: f"\n#### {m.group(1).strip()}\n", s, flags=re.I | re.S)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(?:p|div|li|tr|section|article)>", "\n", s, flags=re.I)
    s = re.sub(r"<li[^>]*>", "- ", s, flags=re.I)
    s = re.sub(r"</t[dh]>", " | ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    lines = [re.sub(r"[ \t\u3000]+", " ", ln).strip() for ln in s.splitlines()]
    out_lines: list[str] = []
    blank = False
    for ln in lines:
        if not ln:
            if not blank and out_lines:
                out_lines.append("")
            blank = True
        else:
            out_lines.append(ln)
            blank = False
    return "\n".join(out_lines).strip()


def _http_get_json(url: str, *, proxy: str = "", timeout: float = 15.0) -> dict[str, Any]:
    handlers: list[urllib.request.BaseHandler] = []
    p = str(proxy or "").strip()
    if p:
        handlers.append(urllib.request.ProxyHandler({"http": p, "https": p}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ja,zh-CN;q=0.8,en;q=0.6",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def fetch_official_news_list(
    *,
    count: int = 15,
    page: int = 1,
    proxy: str = "",
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """拉取 GBF 官网新闻列表（Kuroco JSON API）。"""
    cnt = max(1, min(50, int(count)))
    pg = max(1, int(page))
    qs = urllib.parse.urlencode({"cnt": str(cnt), "pageID": str(pg), "_lang": "ja"})
    url = f"{OFFICIAL_NEWS_API_BASE}/news?{qs}"
    data = _http_get_json(url, proxy=proxy, timeout=timeout)
    raw_list = data.get("list")
    if not isinstance(raw_list, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("topics_id") or "").strip()
        if not tid:
            continue
        subj = str(item.get("subject") or "").strip()
        ymd = str(item.get("ymd") or "").strip()
        cats = []
        raw_cats = item.get("categories")
        if isinstance(raw_cats, list):
            for c in raw_cats:
                if isinstance(c, dict):
                    cats.append(str(c.get("slug") or c.get("category_nm") or "").strip())
                elif isinstance(c, str):
                    cats.append(c.strip())
        out.append(
            {
                "topics_id": tid,
                "ymd": ymd,
                "subject": subj,
                "kind": classify_official_news_subject(subj),
                "categories": [c for c in cats if c],
                "url": f"{OFFICIAL_NEWS_WEB_BASE}/{tid}/",
            }
        )
    return out


def fetch_official_news_detail(
    topics_id: str,
    *,
    proxy: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """拉取 GBF 官网单篇新闻详情（含原始 HTML 与清洗后的紧凑正文）。"""
    tid = str(topics_id or "").strip()
    if not tid:
        return {}
    url = f"{OFFICIAL_NEWS_API_BASE}/news/details/{urllib.parse.quote(tid)}?cnt=1&_lang=ja"
    data = _http_get_json(url, proxy=proxy, timeout=timeout)
    d = data.get("details")
    if not isinstance(d, dict):
        return {}
    subj = str(d.get("subject") or "").strip()
    ymd = str(d.get("ymd") or "").strip()
    raw_html = str(d.get("content") or d.get("contents") or "")
    return {
        "topics_id": str(d.get("topics_id") or tid).strip(),
        "ymd": ymd,
        "subject": subj,
        "kind": classify_official_news_subject(subj),
        "url": f"{OFFICIAL_NEWS_WEB_BASE}/{tid}/",
        "content_html": raw_html,
        "content_text": html_to_clean_text(raw_html),
    }


@dataclass
class PlannedEvent:
    """从官网月号/活动预告提取的活动条目，用于预填与补全副本库 `EventEdition`。"""

    event_key: str
    collection_id: str = ""       # treasureraid | teamraid | advent | terra | proving | ""
    title: str = ""               # 日文活动名（如 四象降臨 / うおとら絵巻）
    note: str = ""                # 中文简注（如 27年1月 · 火有利）
    period_month: str = ""        # YYYY-MM
    period_text: str = ""         # 如 "1/7 17:00 ～ 1/14 16:59"
    start_at: str = ""            # ISO-8601 (+09:00)
    end_at: str = ""              # ISO-8601 (+09:00)
    fuzzy_window: str = ""        # 官网未写精确日期时的模糊描述（如 "1月中旬"）
    status: str = "planned"       # planned | postponed | cancelled
    source_topics_id: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_key": self.event_key,
            "collection_id": self.collection_id,
            "title": self.title,
            "note": self.note,
            "period_month": self.period_month,
            "period_text": self.period_text,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "fuzzy_window": self.fuzzy_window,
            "status": self.status,
            "source_topics_id": self.source_topics_id,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PlannedEvent | None:
        if not isinstance(raw, dict):
            return None
        title = str(raw.get("title") or "").strip()
        cid = str(raw.get("collection_id") or "").strip() or infer_collection_id_from_text(title)
        pm = str(raw.get("period_month") or "").strip()
        ek = str(raw.get("event_key") or "").strip()
        if not ek:
            if not title and not cid:
                return None
            ek = f"{pm or 'unknown'}:{cid or 'event'}:{_norm(title)[:40]}"
        st = str(raw.get("status") or "planned").strip().lower()
        if st not in ("planned", "postponed", "cancelled"):
            st = "planned"
        return cls(
            event_key=ek,
            collection_id=cid,
            title=title,
            note=str(raw.get("note") or "").strip(),
            period_month=pm,
            period_text=str(raw.get("period_text") or "").strip(),
            start_at=str(raw.get("start_at") or "").strip(),
            end_at=str(raw.get("end_at") or "").strip(),
            fuzzy_window=str(raw.get("fuzzy_window") or "").strip(),
            status=st,
            source_topics_id=str(raw.get("source_topics_id") or "").strip(),
            updated_at=str(raw.get("updated_at") or "").strip() or _now_iso_bj(),
        )


@dataclass
class PendingCampaignCheck:
    """待 `hitosi_cdp` 在空闲 1 小时后零点击进 `#news/1/1` 抓取对应游戏内减半公告的任务。"""

    check_id: str
    source: str = "koregra"           # koregra | official_news | manual
    source_topics_id: str = ""
    title_hint: str = ""              # 如 "ゆく年くる年キャンペーン" / "ニューイヤーキャンペーン"
    keywords: list[str] = field(default_factory=list)
    earliest_check_at: str = ""       # ISO-8601（允许最早去游戏内找公告的时间）
    expires_at: str = ""              # ISO-8601（超时后不再重试）
    max_pages: int = 3
    status: str = "pending"           # pending | done | expired
    matched_game_news_id: str = ""
    matched_game_title: str = ""
    last_attempt_at: str = ""
    attempts: int = 0
    note: str = ""

    def is_due(self, now_utc: datetime, *, min_retry_interval_s: float = 7200.0) -> bool:
        if self.status != "pending":
            return False
        exp = _parse_iso_dt(self.expires_at)
        if exp is not None and now_utc > exp:
            return False
        ear = _parse_iso_dt(self.earliest_check_at)
        if ear is not None and now_utc < ear:
            return False
        last = _parse_iso_dt(self.last_attempt_at)
        if last is not None and (now_utc - last).total_seconds() < max(0.0, float(min_retry_interval_s)):
            return False
        return True

    def is_expired(self, now_utc: datetime) -> bool:
        if self.status == "expired":
            return True
        if self.status != "pending":
            return False
        exp = _parse_iso_dt(self.expires_at)
        return exp is not None and now_utc > exp

    def matches_game_title(self, game_title: str) -> bool:
        """判断游戏内 `#news/1/x` 的某条公告标题是否命中本待抓任务。"""
        raw = str(game_title or "").strip()
        low = _norm(raw)
        if not raw:
            return False
        # 明确排除非副本减半类促销/周边/转推/月常沙盒
        if any(ex in low for ex in _NON_RAID_CAMPAIGN_EXCLUDES):
            # 若用户/cronjob 明确给了专属关键字且精确命中，允许例外
            hint_low = _norm(self.title_hint)
            if not (hint_low and len(hint_low) >= 4 and hint_low in low):
                return False
        # 1. 关键词命中（除泛词「キャンペーン」外，只要命中任意具体关键词即匹配）
        specific_kws = [
            _norm(k) for k in self.keywords
            if _norm(k) and _norm(k) not in ("キャンペーン", "campaign", "半額", "1/2")
        ]
        if specific_kws:
            if any(k in low for k in specific_kws):
                return True
            # 若带「キャンペーン」且同时包含具体活动词或半减词也视为命中
            if "キャンペーン" in raw and ("半額" in raw or "1/2" in low or "開催" in raw):
                # 当所有特定词都不匹配时，检查 title_hint 的核心前缀（如 ニューイヤー / ウィンター）
                pass
        hint_clean = _norm(self.title_hint)
        if hint_clean and hint_clean not in ("キャンペーン", "半額キャンペーン", "大型キャンペーン"):
            if hint_clean in low:
                return True
        # 2. 兜底：若没有指定特定关键词（例如月号只说「1月中旬有减半」），则命中任意常规「キャンペーン開催」公告
        if not specific_kws and ("キャンペーン" in raw or "半額" in raw or "1/2" in low):
            return True
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "source": self.source,
            "source_topics_id": self.source_topics_id,
            "title_hint": self.title_hint,
            "keywords": list(self.keywords),
            "earliest_check_at": self.earliest_check_at,
            "expires_at": self.expires_at,
            "max_pages": max(1, min(5, int(self.max_pages or 3))),
            "status": self.status,
            "matched_game_news_id": self.matched_game_news_id,
            "matched_game_title": self.matched_game_title,
            "last_attempt_at": self.last_attempt_at,
            "attempts": max(0, int(self.attempts or 0)),
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PendingCampaignCheck | None:
        if not isinstance(raw, dict):
            return None
        cid = str(raw.get("check_id") or "").strip()
        if not cid:
            return None
        st = str(raw.get("status") or "pending").strip().lower()
        if st not in ("pending", "done", "expired"):
            st = "pending"
        kws = [str(x).strip() for x in (raw.get("keywords") or []) if str(x).strip()]
        return cls(
            check_id=cid,
            source=str(raw.get("source") or "koregra").strip(),
            source_topics_id=str(raw.get("source_topics_id") or "").strip(),
            title_hint=str(raw.get("title_hint") or "").strip(),
            keywords=kws,
            earliest_check_at=str(raw.get("earliest_check_at") or "").strip(),
            expires_at=str(raw.get("expires_at") or "").strip(),
            max_pages=max(1, min(5, int(raw.get("max_pages") or 3))),
            status=st,
            matched_game_news_id=str(raw.get("matched_game_news_id") or "").strip(),
            matched_game_title=str(raw.get("matched_game_title") or "").strip(),
            last_attempt_at=str(raw.get("last_attempt_at") or "").strip(),
            attempts=max(0, int(raw.get("attempts") or 0)),
            note=str(raw.get("note") or "").strip(),
        )


class OfficialScheduleStore:
    """线程安全、支持 mtime 热重载的 `official_schedule.json` 读写仓库。"""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._mtime_ns: int = -1
        self._seen_official_news: dict[str, dict[str, Any]] = {}
        self._monthly_summaries: dict[str, dict[str, Any]] = {}
        self._planned_events: dict[str, PlannedEvent] = {}
        self._pending_checks: dict[str, PendingCampaignCheck] = {}
        self._updated_at: str = ""
        self.load()

    def _stat_mtime_ns(self) -> int:
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return -1

    def load(self) -> bool:
        with self._lock:
            mtime = self._stat_mtime_ns()
            if mtime < 0:
                self._mtime_ns = -1
                return False
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if not isinstance(raw, dict):
                return False
            self._updated_at = str(raw.get("updated_at") or "")
            seen = raw.get("seen_official_news")
            self._seen_official_news = dict(seen) if isinstance(seen, dict) else {}
            ms = raw.get("monthly_summaries")
            self._monthly_summaries = dict(ms) if isinstance(ms, dict) else {}

            ev_map: dict[str, PlannedEvent] = {}
            for item in (raw.get("planned_events") or []):
                pe = PlannedEvent.from_dict(item)
                if pe is not None:
                    ev_map[pe.event_key] = pe
            self._planned_events = ev_map

            chk_map: dict[str, PendingCampaignCheck] = {}
            for item in (raw.get("pending_campaign_checks") or []):
                pc = PendingCampaignCheck.from_dict(item)
                if pc is not None:
                    chk_map[pc.check_id] = pc
            self._pending_checks = chk_map
            self._mtime_ns = mtime
            return True

    def reload_if_changed(self) -> bool:
        """若外部进程（如 Antigravity cronjob）更新了文件，则热重载并返回 True。"""
        mtime = self._stat_mtime_ns()
        with self._lock:
            if mtime == self._mtime_ns:
                return False
        return self.load()

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._updated_at = _now_iso_bj()
            payload = {
                "version": self.SCHEMA_VERSION,
                "updated_at": self._updated_at,
                "seen_official_news": self._seen_official_news,
                "monthly_summaries": self._monthly_summaries,
                "planned_events": [
                    e.to_dict()
                    for e in sorted(
                        self._planned_events.values(),
                        key=lambda x: (x.period_month, x.start_at, x.event_key),
                    )
                ],
                "pending_campaign_checks": [
                    c.to_dict()
                    for c in sorted(
                        self._pending_checks.values(),
                        key=lambda x: (x.earliest_check_at, x.check_id),
                    )
                ],
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            self._mtime_ns = self._stat_mtime_ns()

    # ---- read helpers ----

    def seen_news_ids(self) -> set[str]:
        with self._lock:
            return set(self._seen_official_news.keys())

    def monthly_summary(self, ym: str) -> dict[str, Any] | None:
        with self._lock:
            v = self._monthly_summaries.get(str(ym or "").strip())
            return dict(v) if isinstance(v, dict) else None

    def planned_events(self) -> list[PlannedEvent]:
        with self._lock:
            return list(self._planned_events.values())

    def pending_checks(self) -> list[PendingCampaignCheck]:
        with self._lock:
            return list(self._pending_checks.values())

    def due_campaign_checks(
        self,
        *,
        now_utc: datetime | None = None,
        min_retry_interval_s: float = 7200.0,
    ) -> list[PendingCampaignCheck]:
        """返回当前已到时间且未处于重试冷却期的待抓公告任务，同时自动清理过期项。"""
        now_dt = now_utc or _now_utc()
        expired_changed = False
        due: list[PendingCampaignCheck] = []
        with self._lock:
            for c in self._pending_checks.values():
                if c.status == "pending" and c.is_expired(now_dt):
                    c.status = "expired"
                    expired_changed = True
                elif c.is_due(now_dt, min_retry_interval_s=min_retry_interval_s):
                    due.append(c)
        if expired_changed:
            self.save()
        return due

    # ---- write helpers ----

    def mark_seen_news(self, topics_id: str, *, ymd: str = "", subject: str = "", kind: str = "") -> None:
        tid = str(topics_id or "").strip()
        if not tid:
            return
        with self._lock:
            self._seen_official_news[tid] = {
                "ymd": str(ymd or "").strip(),
                "subject": str(subject or "").strip(),
                "kind": str(kind or classify_official_news_subject(subject)).strip(),
                "processed_at": _now_iso_bj(),
            }

    def set_monthly_summary(
        self,
        ym: str,
        *,
        topics_id: str,
        ymd: str = "",
        subject: str = "",
        summary: str = "",
    ) -> None:
        key = str(ym or "").strip()
        if not key:
            return
        tid = str(topics_id or "").strip()
        with self._lock:
            self._monthly_summaries[key] = {
                "topics_id": tid,
                "ymd": str(ymd or "").strip(),
                "subject": str(subject or "").strip(),
                "url": f"{OFFICIAL_NEWS_WEB_BASE}/{tid}/" if tid else "",
                "summary": str(summary or "").strip(),
                "updated_at": _now_iso_bj(),
            }

    def upsert_planned_event(self, ev: PlannedEvent) -> PlannedEvent:
        with self._lock:
            cur = self._planned_events.get(ev.event_key)
            if cur is not None:
                if ev.collection_id:
                    cur.collection_id = ev.collection_id
                if ev.title:
                    cur.title = ev.title
                if ev.note:
                    cur.note = ev.note
                if ev.period_month:
                    cur.period_month = ev.period_month
                if ev.period_text:
                    cur.period_text = ev.period_text
                if ev.start_at:
                    cur.start_at = ev.start_at
                if ev.end_at:
                    cur.end_at = ev.end_at
                if ev.fuzzy_window:
                    cur.fuzzy_window = ev.fuzzy_window
                if ev.status:
                    cur.status = ev.status
                    if ev.status in ("postponed", "cancelled"):
                        cur.period_text = ev.period_text
                        cur.start_at = ev.start_at
                        cur.end_at = ev.end_at
                if ev.source_topics_id:
                    cur.source_topics_id = ev.source_topics_id
                cur.updated_at = _now_iso_bj()
                return cur
            ev.updated_at = _now_iso_bj()
            self._planned_events[ev.event_key] = ev
            return ev

    def upsert_campaign_check(self, chk: PendingCampaignCheck, *, force_reopen: bool = False) -> PendingCampaignCheck:
        with self._lock:
            cur = self._pending_checks.get(chk.check_id)
            if cur is not None:
                if cur.status == "done" and not force_reopen:
                    return cur
                if chk.title_hint:
                    cur.title_hint = chk.title_hint
                if chk.keywords:
                    merged_kws = list(cur.keywords)
                    for k in chk.keywords:
                        if k not in merged_kws:
                            merged_kws.append(k)
                    cur.keywords = merged_kws
                if chk.earliest_check_at:
                    cur.earliest_check_at = chk.earliest_check_at
                if chk.expires_at:
                    cur.expires_at = chk.expires_at
                if chk.note:
                    cur.note = chk.note
                if force_reopen:
                    cur.status = "pending"
                return cur
            self._pending_checks[chk.check_id] = chk
            return chk

    def mark_check_attempt(self, check_ids: list[str], *, now_utc: datetime | None = None) -> None:
        ts = (now_utc or _now_utc()).astimezone(_BJ_TZ).isoformat(timespec="seconds")
        changed = False
        with self._lock:
            for cid in check_ids:
                c = self._pending_checks.get(cid)
                if c is not None and c.status == "pending":
                    c.attempts += 1
                    c.last_attempt_at = ts
                    changed = True
        if changed:
            self.save()

    def mark_check_done(
        self,
        check_ids: list[str],
        *,
        game_news_id: str,
        game_title: str = "",
        now_utc: datetime | None = None,
    ) -> None:
        ts = (now_utc or _now_utc()).astimezone(_BJ_TZ).isoformat(timespec="seconds")
        changed = False
        with self._lock:
            for cid in check_ids:
                c = self._pending_checks.get(cid)
                if c is not None:
                    c.status = "done"
                    c.matched_game_news_id = str(game_news_id or "").strip()
                    c.matched_game_title = str(game_title or "").strip()
                    c.last_attempt_at = ts
                    changed = True
        if changed:
            self.save()
