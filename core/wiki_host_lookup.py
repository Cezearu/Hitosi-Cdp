"""按需查询 gbf.wiki 获取副本自发链接（Start Quest）辅助工具。

设计原则：
  1. 绝不自动批量爬取；仅在用户主动点击「查 Wiki」时对单个副本发起查询；
  2. 优先按 quest_id 在 gbf.wiki MediaWiki API 精准检索，再从页面 wikitext / HTML 提取
     `#quest/supporter/{quest_id}/...` 链接；
  3. 查到的链接一律标为 `wiki_unverified`（待核对），需经游戏内「试跳验证」无报错后才可参与自动自发。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

__all__ = [
    "normalize_host_hash",
    "extract_supporter_hash_from_text",
    "lookup_host_url_from_gbf_wiki",
]

_SUPPORTER_URL_RE = re.compile(
    r"(?:https?://game\.granbluefantasy\.jp/)?(#quest/supporter/(?!_raid)[^\s\]\"'<>|{}]+)",
    re.I,
)
_SUPPORTER_QID_RE = re.compile(r"^#quest/supporter/(\d+)(?:/|$)", re.I)
_SUPPORTER_STR_QID_RE = re.compile(r"^#quest/supporter/str_params/.*?(?:^|[&?])quest_id=(\d+)", re.I)

_WIKI_API_BASE = "https://gbf.wiki/api.php"
_USER_AGENT = "HitosiCDP/1.0 (+https://github.com/hitosi-cdp; personal GBF helper)"


def normalize_host_hash(raw: str | None) -> str:
    """将完整 GBF 选召 URL 或 hash 归一化为 `#quest/supporter/...` 形式；非自发选召链接返回空串。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "#" in s:
        s = "#" + s.split("#", 1)[1]
    elif s.startswith("quest/supporter"):
        s = "#" + s
    s = s.split()[0].strip().rstrip(".,;)]}")
    low = s.lower()
    if not low.startswith("#quest/supporter/"):
        return ""
    if low.startswith("#quest/supporter_raid"):
        return ""
    if "skip_count" in low or "is_event_hell_skip" in low:
        return ""
    if not (_SUPPORTER_QID_RE.match(s) or _SUPPORTER_STR_QID_RE.match(s)):
        return ""
    return s


def extract_supporter_hash_from_text(text: str, quest_id: str = "") -> str:
    """从 Wiki wikitext/HTML 或任意文本中提取自发选召 hash；优先匹配指定 quest_id。"""
    if not text:
        return ""
    qid = str(quest_id or "").strip()
    candidates: list[str] = []
    for m in _SUPPORTER_URL_RE.finditer(text):
        h = normalize_host_hash(m.group(1))
        if not h:
            continue
        if h not in candidates:
            candidates.append(h)

    if qid:
        for h in candidates:
            mq = _SUPPORTER_QID_RE.match(h) or _SUPPORTER_STR_QID_RE.match(h)
            if mq and mq.group(1) == qid:
                return h

        # 兼容部分 gbf.wiki 模板参数形式（如 {{Raid|id=305601|host_mat=...}} 或 quest_id/type/0/mat）
        m_tpl = re.search(
            rf"#quest/supporter/{re.escape(qid)}(?:/[0-9A-Za-z_=&?/-]+)?",
            text,
            re.I,
        )
        if m_tpl:
            h = normalize_host_hash(m_tpl.group(0))
            if h:
                return h
        return ""

    return candidates[0] if candidates else ""


def _http_get_json(url: str, *, proxy: str = "", timeout: float = 10.0) -> dict[str, Any]:
    handlers: list[urllib.request.BaseHandler] = []
    p = str(proxy or "").strip()
    if p:
        handlers.append(urllib.request.ProxyHandler({"http": p, "https": p}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def _wiki_search_titles(query: str, *, proxy: str = "", timeout: float = 10.0) -> list[str]:
    q = str(query or "").strip()
    if not q:
        return []
    params = urllib.parse.urlencode({
        "action": "query",
        "list": "search",
        "srsearch": q,
        "srlimit": "5",
        "format": "json",
    })
    data = _http_get_json(f"{_WIKI_API_BASE}?{params}", proxy=proxy, timeout=timeout)
    hits = (data.get("query") or {}).get("search") or []
    titles: list[str] = []
    for item in hits:
        if isinstance(item, dict):
            t = str(item.get("title") or "").strip()
            if t and t not in titles:
                titles.append(t)
    return titles


def _wiki_fetch_page_html_and_wikitext(title: str, *, proxy: str = "", timeout: float = 10.0) -> str:
    params = urllib.parse.urlencode({
        "action": "parse",
        "page": title,
        "prop": "text|wikitext",
        "format": "json",
    })
    data = _http_get_json(f"{_WIKI_API_BASE}?{params}", proxy=proxy, timeout=timeout)
    parse = data.get("parse") if isinstance(data.get("parse"), dict) else {}
    parts: list[str] = []
    for key in ("text", "wikitext"):
        val = parse.get(key)
        if isinstance(val, dict) and val.get("*"):
            parts.append(str(val["*"]))
        elif isinstance(val, str) and val:
            parts.append(val)
    return "\n".join(parts)


def lookup_host_url_from_gbf_wiki(
    quest_id: str,
    *,
    chapter_name: str = "",
    boss_name: str = "",
    aliases: list[str] | None = None,
    proxy: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """按 quest_id（及名称兜底）查询 gbf.wiki 上的 Start Quest 自发链接。

    返回字典：
      - ok: bool
      - host_url: str（归一化后的 `#quest/supporter/...`）
      - page_title: str（命中的 Wiki 页面标题）
      - page_url: str
      - message: str
    """
    qid = str(quest_id or "").strip()
    if not qid or not qid.isdigit():
        return {"ok": False, "host_url": "", "page_title": "", "page_url": "", "message": "无效的 quest_id"}

    queries: list[str] = [
        f'"{qid}" "Start Quest"',
        f'"{qid}" supporter',
        qid,
    ]
    for extra in (chapter_name, boss_name, *(aliases or [])):
        s = str(extra or "").strip()
        if s and s not in queries:
            queries.append(s)

    checked_titles: set[str] = set()
    last_err = ""
    for q in queries[:5]:
        try:
            titles = _wiki_search_titles(q, proxy=proxy, timeout=timeout)
        except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
            last_err = str(exc)
            break

        for title in titles:
            if title in checked_titles:
                continue
            checked_titles.add(title)
            try:
                content = _wiki_fetch_page_html_and_wikitext(title, proxy=proxy, timeout=timeout)
            except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
                last_err = str(exc)
                continue
            found = extract_supporter_hash_from_text(content, quest_id=qid)
            if found:
                page_url = f"https://gbf.wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
                return {
                    "ok": True,
                    "host_url": found,
                    "page_title": title,
                    "page_url": page_url,
                    "message": f"已在 gbf.wiki「{title}」找到候选链接（待游戏实测核对）",
                }
        if len(checked_titles) >= 8:
            break

    if last_err:
        return {
            "ok": False,
            "host_url": "",
            "page_title": "",
            "page_url": "",
            "message": f"查询 gbf.wiki 失败（网络/代理异常）：{last_err}",
        }
    return {
        "ok": False,
        "host_url": "",
        "page_title": "",
        "page_url": "",
        "message": f"未在 gbf.wiki 找到 quest_id={qid} 的 Start Quest 链接，建议在游戏内点进一次选召页自动捕获",
    }
