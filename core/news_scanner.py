"""游戏空闲超时后的零点击官方公告巡检状态机（#news/1/1 → #news/detail/<id>）。

核心原则：
  1. 严格空闲门控：仅当游戏已连续空闲 >= campaign_news_idle_min（默认 60 分钟）、
     非战斗/非选人/非结算/无自动化运行/无验证码时才启动；
  2. 全程零点击：仅使用 `Page.navigate` 依次进入 `#news/1/<page>` 与 `#news/detail/<id>`，
     列表通过被动监听 `/news/news_list/` + 只读 DOM `.lis-news[data-id]` 双路获取，
     详情由现有 `NetworkBus` (`/news/news_detail/`) + `READ_OPEN_NEWS_DOM_JS` 自动解析写入 `raid_db`；
  3. 即时让权：巡检途中若检测到用户手动切页、开启任何自动化模块或触发验证码，立刻中止并交还控制权。
"""

from __future__ import annotations

import random
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .config import ConfigStore
from .logger import LogBus
from .navigator import Navigator
from .network_bus import ApiJsonEvent
from .official_schedule import OfficialScheduleStore, PendingCampaignCheck
from .raid_db import RaidCatalog
from .session import GbfSession

__all__ = [
    "READ_NEWS_LIST_DOM_JS",
    "READ_OPEN_NEWS_DOM_JS",
    "CampaignNewsScanner",
    "is_safe_idle_scan_page",
]

_NEWS_LIST_API_RE = re.compile(r"^/news/news_list/(\d+)/(\d+)(?:/|$)", re.I)
_NEWS_LIST_HASH_RE = re.compile(r"^#news(?:/(\d+)(?:/(\d+))?)?(?:/|$)", re.I)
_NEWS_DETAIL_HASH_RE = re.compile(r"^#news/detail/(\d+)(?:/|$)", re.I)

_UNSAFE_IDLE_PAGES = frozenset({
    "battle",
    "result",
    "supporter",
    "disconnected",
    "error",
})

_UNSAFE_IDLE_HASH_PREFIXES = (
    "#raid",
    "#result",
    "#quest/supporter",
    "#coopraid/room",
    "#lobby/room",
    "#gacha",
    "#party",
    "#enhancement",
    "#present",
    "#casino",
)

READ_NEWS_LIST_DOM_JS = r"""
(() => {
  const active = document.querySelector('#prt-replace-log-inner .prt-log-inner.active')
    || document.querySelector('.prt-log-inner.active');
  if (!active) return JSON.stringify({ready: false});
  const rows = active.querySelectorAll('.lis-news[data-id]');
  if (!rows || !rows.length) return JSON.stringify({ready: false});
  const items = [];
  for (const el of rows) {
    const id = String(el.getAttribute('data-id') || '').trim();
    if (!id) continue;
    const dateEl = el.querySelector('.txt-log-date');
    const capEl = el.querySelector('.txt-log-caption');
    items.push({
      id,
      date: dateEl ? (dateEl.textContent || '').trim() : '',
      title: capEl ? (capEl.textContent || '').trim() : '',
    });
  }
  return JSON.stringify({
    ready: items.length > 0,
    hash: location.hash || '',
    items,
  });
})()
"""

READ_OPEN_NEWS_DOM_JS = r"""
(() => {
  const content = document.querySelector('.prt-detail-content');
  if (!content) return JSON.stringify({ready: false});
  const html = content.innerHTML || '';
  if (html.length < 80) return JSON.stringify({ready: false});
  const titleEl = document.querySelector('.prt-detail-title');
  return JSON.stringify({
    ready: true,
    title: titleEl ? (titleEl.textContent || '').trim() : '',
    html: html,
  });
})()
"""


def is_safe_idle_scan_page(page: str, hash_str: str) -> bool:
    """判断当前页面是否允许在空闲 1 小时后安全借道跳转 `#news/1/1`（绝不打断战斗/房内/编队/抽卡）。"""
    p = str(page or "").strip().lower()
    if p in _UNSAFE_IDLE_PAGES:
        return False
    h = str(hash_str or "").strip().lower()
    if any(h.startswith(pref) for pref in _UNSAFE_IDLE_HASH_PREFIXES):
        return False
    return True


def _extract_news_list_items_from_api(data: dict[str, Any]) -> list[dict[str, str]]:
    raw_items: Any = None
    for key in ("items", "list", "news_list", "data"):
        v = data.get(key)
        if isinstance(v, list):
            raw_items = v
            break
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, str]] = []
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        nid = str(row.get("id") or row.get("news_id") or "").strip()
        if not nid:
            continue
        title = str(row.get("title") or row.get("caption") or row.get("subject") or "").strip()
        date_s = str(row.get("date") or row.get("post_date") or row.get("created_at") or "").strip()
        out.append({"id": nid, "date": date_s, "title": title})
    return out


class CampaignNewsScanner:
    """非阻塞零点击官方公告巡检状态机，由 `UnifiedEngine._step()` 驱动。"""

    POLL_SCHEDULE_INTERVAL_S = 30.0
    WAIT_LIST_TIMEOUT_S = 12.0
    WAIT_DETAIL_TIMEOUT_S = 10.0
    MAX_DETAILS_PER_SCAN = 3

    def __init__(
        self,
        session: GbfSession,
        navigator: Navigator,
        raid_db: RaidCatalog,
        schedule_store: OfficialScheduleStore,
        config: ConfigStore,
        logger: LogBus,
        *,
        origin_fn: Callable[[], str],
    ) -> None:
        self.session = session
        self.navigator = navigator
        self.raid_db = raid_db
        self.schedule = schedule_store
        self.config = config
        self.log = logger
        self._origin_fn = origin_fn

        self._state: str = "idle"  # idle | nav_list | wait_list | nav_detail | wait_detail | returning
        self._state_since: float = 0.0
        self._next_action_at: float = 0.0
        self._last_due_poll_at: float = 0.0

        self._return_url: str = ""
        self._origin_hash_before_scan: str = ""
        self._active_checks: list[PendingCampaignCheck] = []
        self._max_pages: int = 3
        self._cur_page: int = 1
        self._candidate_queue: list[tuple[str, str, list[str]]] = []
        self._cur_detail: tuple[str, str, list[str]] | None = None
        self._visited_detail_ids: set[str] = set()
        self._details_opened_count: int = 0
        self._ingested_any: bool = False
        self._list_api_cache: dict[tuple[int, int], list[dict[str, str]]] = {}

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_busy(self) -> bool:
        return self._state != "idle"

    def on_api_json(self, ev: ApiJsonEvent) -> None:
        """被动缓存 `/news/news_list/<page>/<category>` 列表响应，供状态机直接复用。"""
        m = _NEWS_LIST_API_RE.match(ev.path or "")
        if not m:
            return
        try:
            page = int(m.group(1))
            cat = int(m.group(2))
        except ValueError:
            return
        items = _extract_news_list_items_from_api(ev.response_data)
        if items:
            self._list_api_cache[(cat, page)] = items

    def abort(self, reason: str = "") -> None:
        if self._state == "idle":
            return
        if reason:
            self.log.info("NewsScan", f"中止自动公告巡检（{reason}），交还页面控制权")
        self._reset_state()

    def _reset_state(self) -> None:
        self._state = "idle"
        self._state_since = 0.0
        self._next_action_at = 0.0
        self._return_url = ""
        self._origin_hash_before_scan = ""
        self._active_checks = []
        self._candidate_queue = []
        self._cur_detail = None
        self._visited_detail_ids.clear()
        self._details_opened_count = 0
        self._ingested_any = False

    def _polite_delay_s(self) -> float:
        return random.uniform(1.0, 1.8)

    def _start_return(self, now_mono: float, now_utc: datetime) -> None:
        rem_ids = [c.check_id for c in self._active_checks if c.status == "pending"]
        if rem_ids:
            self.schedule.mark_check_attempt(rem_ids, now_utc=now_utc)
        self._state = "returning"
        self._state_since = now_mono
        self._next_action_at = now_mono + self._polite_delay_s()

    def _user_hijacked_page(self, cur_hash: str, now_mono: float) -> bool:
        """若在巡检等待期间页面被用户主动切离 `#news` 与初始页，立即识别并让权。"""
        if (now_mono - self._state_since) < 1.8:
            return False
        h = str(cur_hash or "").strip().lower()
        if not h or h.startswith("#news"):
            return False
        if self._origin_hash_before_scan and h == self._origin_hash_before_scan.lower():
            return False
        return True

    def step(
        self,
        info: dict[str, Any],
        *,
        idle_seconds: float,
        can_scan: bool,
        now_mono: float | None = None,
        now_utc: datetime | None = None,
        force_poll: bool = False,
    ) -> bool:
        """推进一次状态机；返回 True 表示本轮由公告巡检占用主标签页。"""
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        now_u = now_utc or datetime.now(timezone.utc)
        cur_hash = str(info.get("hash", "") or "")
        cur_href = str(info.get("href", "") or "")
        cur_page_kind = str(info.get("page", "other") or "other")

        if self._state != "idle":
            if not can_scan:
                self.abort("游戏状态变更或自动化已启动")
                return False
            if self._state in ("wait_list", "wait_detail") and self._user_hijacked_page(cur_hash, now_m):
                self.abort(f"检测到手动切页至 {cur_hash}")
                return False

        # ---- 1. IDLE: 检查配置、1 小时空闲门控与待抓队列 ----
        if self._state == "idle":
            if not can_scan or not bool(self.config.get("auto_campaign_news_scan", True)):
                return False
            if not is_safe_idle_scan_page(cur_page_kind, cur_hash):
                return False
            idle_min = max(1, int(self.config.get("campaign_news_idle_min", 60) or 60))
            if idle_seconds < float(idle_min * 60):
                return False
            if not force_poll and self._last_due_poll_at > 0.0 and (now_m - self._last_due_poll_at) < self.POLL_SCHEDULE_INTERVAL_S:
                return False
            self._last_due_poll_at = now_m

            self.schedule.reload_if_changed()
            due = self.schedule.due_campaign_checks(now_utc=now_u)
            if not due:
                return False

            origin = self._origin_fn()
            if cur_href and not cur_hash.lower().startswith("#news"):
                self._return_url = cur_href
            else:
                self._return_url = f"{origin}/#mypage"
            self._origin_hash_before_scan = cur_hash
            self._active_checks = list(due)
            self._max_pages = min(4, max(c.max_pages for c in due))
            self._cur_page = 1
            self._candidate_queue = []
            self._cur_detail = None
            self._visited_detail_ids.clear()
            self._details_opened_count = 0
            self._ingested_any = False
            self._list_api_cache.clear()

            hints = "、".join(c.title_hint or c.check_id for c in due[:3])
            self.log.info(
                "NewsScan",
                f"游戏已空闲 {int(idle_seconds // 60)} 分钟，零点击巡检游戏公告（待查: {hints}）",
            )
            target = f"{origin}/#news/1/1"
            if not self.navigator.jump_now(target, reason="空闲巡检活动公告"):
                self.abort("导航至 #news/1/1 失败")
                return False
            self._state = "wait_list"
            self._state_since = now_m
            return True

        # ---- 2. NAV_LIST: 延迟后跳下一页 ----
        if self._state == "nav_list":
            if now_m < self._next_action_at:
                return True
            origin = self._origin_fn()
            target = f"{origin}/#news/1/{self._cur_page}"
            if not self.navigator.jump_now(target, reason=f"空闲巡检公告第{self._cur_page}页"):
                self._start_return(now_m, now_u)
                return True
            self._state = "wait_list"
            self._state_since = now_m
            return True

        # ---- 3. WAIT_LIST: 读取 `#news/1/<page>` 列表（优先网络包，兜底 DOM data-id）----
        if self._state == "wait_list":
            if (now_m - self._state_since) >= self.WAIT_LIST_TIMEOUT_S:
                self.log.warn("NewsScan", f"等待公告列表第 {self._cur_page} 页超时，结束本次巡检")
                self._start_return(now_m, now_u)
                return True

            m_h = _NEWS_LIST_HASH_RE.match(cur_hash)
            on_expected_list = False
            if m_h:
                h_cat = int(m_h.group(1) or "1")
                h_pg = int(m_h.group(2) or "1")
                on_expected_list = (h_cat == 1 and h_pg == self._cur_page)

            items: list[dict[str, str]] = []
            cached = self._list_api_cache.get((1, self._cur_page))
            if cached:
                items = list(cached)
            elif on_expected_list:
                try:
                    dom_res = self.session.eval_json(READ_NEWS_LIST_DOM_JS, timeout=3.0)
                    if isinstance(dom_res, dict) and dom_res.get("ready"):
                        raw_items = dom_res.get("items")
                        if isinstance(raw_items, list):
                            items = [
                                {
                                    "id": str(x.get("id") or "").strip(),
                                    "date": str(x.get("date") or "").strip(),
                                    "title": str(x.get("title") or "").strip(),
                                }
                                for x in raw_items
                                if isinstance(x, dict) and str(x.get("id") or "").strip()
                            ]
                except Exception:  # noqa: BLE001
                    pass

            if not items:
                return True

            # 匹配当前页列表项
            for it in items:
                nid = it["id"]
                title = it["title"]
                if nid in self._visited_detail_ids:
                    continue
                matched_ids = [
                    c.check_id for c in self._active_checks
                    if c.status == "pending" and c.matches_game_title(title)
                ]
                if not matched_ids:
                    continue
                if self.raid_db.has_ingested_news(nid):
                    self.schedule.mark_check_done(
                        matched_ids,
                        game_news_id=nid,
                        game_title=title,
                        now_utc=now_u,
                    )
                    self._active_checks = [c for c in self._active_checks if c.check_id not in matched_ids]
                    self.log.info("NewsScan", f"公告 #{nid}「{title}」已在库中，直接核销待查任务")
                    continue
                self._visited_detail_ids.add(nid)
                self._candidate_queue.append((nid, title, matched_ids))

            if self._candidate_queue:
                self._state = "nav_detail"
                self._state_since = now_m
                self._next_action_at = now_m + self._polite_delay_s()
                return True

            if self._active_checks and self._cur_page < self._max_pages:
                self._cur_page += 1
                self._state = "nav_list"
                self._state_since = now_m
                self._next_action_at = now_m + self._polite_delay_s()
                return True

            self.log.info("NewsScan", "游戏内前几页暂未发现匹配的减半公告，将在下次空闲窗口重试")
            self._start_return(now_m, now_u)
            return True

        # ---- 4. NAV_DETAIL: 零点击直跳 `#news/detail/<id>` ----
        if self._state == "nav_detail":
            if now_m < self._next_action_at:
                return True
            if not self._candidate_queue or self._details_opened_count >= self.MAX_DETAILS_PER_SCAN:
                self._start_return(now_m, now_u)
                return True
            nid, title, matched_ids = self._candidate_queue.pop(0)
            self._cur_detail = (nid, title, matched_ids)
            self._details_opened_count += 1
            origin = self._origin_fn()
            target = f"{origin}/#news/detail/{nid}"
            self.log.info("NewsScan", f"零点击打开游戏公告 #{nid}「{title}」提取减半信息")
            if not self.navigator.jump_now(target, reason=f"读取活动公告 #{nid}"):
                self._cur_detail = None
                self._state = "nav_detail"
                self._next_action_at = now_m + self._polite_delay_s()
                return True
            self._state = "wait_detail"
            self._state_since = now_m
            return True

        # ---- 5. WAIT_DETAIL: 等待 NetworkBus 自动入库或 DOM 只读兜底 ----
        if self._state == "wait_detail":
            if self._cur_detail is None:
                self._start_return(now_m, now_u)
                return True
            nid, title, matched_ids = self._cur_detail
            ingested = self.raid_db.has_ingested_news(nid)
            dom_done = False

            m_det = _NEWS_DETAIL_HASH_RE.match(cur_hash)
            on_this_detail = bool(m_det and m_det.group(1) == nid)

            if not ingested and on_this_detail and (now_m - self._state_since) >= 1.2:
                try:
                    dom = self.session.eval_json(READ_OPEN_NEWS_DOM_JS, timeout=3.0)
                    if isinstance(dom, dict) and dom.get("ready"):
                        dom_done = True
                        wins = self.raid_db.ingest_news_article(
                            nid,
                            str(dom.get("title") or title),
                            str(dom.get("html") or ""),
                            now_utc=now_u,
                        )
                        ingested = bool(wins) or self.raid_db.has_ingested_news(nid)
                except Exception:  # noqa: BLE001
                    pass

            timed_out = (now_m - self._state_since) >= self.WAIT_DETAIL_TIMEOUT_S
            if not (ingested or dom_done or timed_out):
                return True

            if ingested:
                self._ingested_any = True
                self.schedule.mark_check_done(
                    matched_ids,
                    game_news_id=nid,
                    game_title=title,
                    now_utc=now_u,
                )
                self._active_checks = [c for c in self._active_checks if c.check_id not in matched_ids]
                self.log.info("NewsScan", f"公告 #{nid}「{title}」减半日程已入库并核销任务")
            elif dom_done:
                self.log.info("NewsScan", f"公告 #{nid}「{title}」未包含多人本减半/免门票/次数提升表格，跳过")
            else:
                self.log.warn("NewsScan", f"等待公告 #{nid} 正文超时，稍后重试")

            self._cur_detail = None
            if self._active_checks and self._candidate_queue and self._details_opened_count < self.MAX_DETAILS_PER_SCAN:
                self._state = "nav_detail"
                self._state_since = now_m
                self._next_action_at = now_m + self._polite_delay_s()
                return True
            if self._active_checks and not self._candidate_queue and self._cur_page < self._max_pages:
                self._cur_page += 1
                self._state = "nav_list"
                self._state_since = now_m
                self._next_action_at = now_m + self._polite_delay_s()
                return True
            self._start_return(now_m, now_u)
            return True

        # ---- 6. RETURNING: 跳回原页面 / 主页并收尾 ----
        if self._state == "returning":
            if now_m < self._next_action_at:
                return True
            ret = self._return_url or f"{self._origin_fn()}/#mypage"
            if cur_href != ret:
                self.navigator.jump_now(ret, reason="公告巡检完成返回原页")
            self.log.info(
                "NewsScan",
                "自动公告巡检结束（已同步减半日程）" if self._ingested_any else "自动公告巡检结束",
            )
            self._reset_state()
            return False

        return False
