"""GBF 官网新闻/月号同步 CLI（供 Antigravity cronjob 与手动巡检调用）。

常用子命令：
  1. 拉取官网最新新闻列表并比对本地已读记录：
     python app/hitosi_cdp/tools/official_news_sync.py fetch-latest --count 15
  2. 拉取指定官网文章清洗后的纯文本/Markdown 正文：
     python app/hitosi_cdp/tools/official_news_sync.py fetch-detail 9792
  3. 将 LLM 整理好的 JSON（月报摘要 / 活动日程 / 待抓减半公告任务 / 已读 ID）写入 official_schedule.json：
     python app/hitosi_cdp/tools/official_news_sync.py apply --json-file <path>
  4. 查看当前共享日程摘要：
     python app/hitosi_cdp/tools/official_news_sync.py status
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.official_schedule import (  # noqa: E402
    OfficialScheduleStore,
    PendingCampaignCheck,
    PlannedEvent,
    fetch_official_news_detail,
    fetch_official_news_list,
)

DEFAULT_SCHEDULE_PATH = APP_ROOT / "data" / "official_schedule.json"
DEFAULT_CONFIG_PATH = APP_ROOT / "data" / "config.json"
_JST_TZ = timezone(timedelta(hours=9))


def _load_default_proxy(explicit_proxy: str = "") -> str:
    if explicit_proxy:
        return explicit_proxy.strip()
    if DEFAULT_CONFIG_PATH.exists():
        try:
            cfg = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
            p = str(cfg.get("tg_proxy") or "").strip()
            if p:
                return p
        except Exception:
            pass
    return ""


def _cmd_fetch_latest(args: argparse.Namespace) -> int:
    store = OfficialScheduleStore(Path(args.schedule))
    proxy = _load_default_proxy(args.proxy)
    items = fetch_official_news_list(count=args.count, page=args.page, proxy=proxy)
    seen = store.seen_news_ids()
    now_jst = datetime.now(_JST_TZ)
    cur_ym = now_jst.strftime("%Y-%m")
    cur_month_tag = f"{now_jst.year}年{now_jst.month}月号"

    unseen = [it for it in items if it["topics_id"] not in seen]
    koregra_hit = next(
        (it for it in items if it["kind"] == "koregra" and cur_month_tag in it["subject"]),
        None,
    )
    payload = {
        "now_jst": now_jst.isoformat(timespec="seconds"),
        "current_ym": cur_ym,
        "current_koregra_recorded": store.monthly_summary(cur_ym) is not None,
        "current_koregra_found": koregra_hit,
        "total_fetched": len(items),
        "unseen_count": len(unseen),
        "unseen_articles": unseen,
        "all_articles": items if args.all else items[:10],
        "pending_checks": [c.to_dict() for c in store.pending_checks() if c.status == "pending"],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_fetch_detail(args: argparse.Namespace) -> int:
    proxy = _load_default_proxy(args.proxy)
    det = fetch_official_news_detail(args.topics_id, proxy=proxy)
    if not det:
        print(json.dumps({"error": f"article not found: {args.topics_id}"}, ensure_ascii=False))
        return 1
    txt = str(det.get("content_text") or "")
    max_chars = max(500, int(args.max_chars))
    truncated = len(txt) > max_chars
    if truncated:
        txt = txt[:max_chars] + "\n...[truncated]"
    out = {
        "topics_id": det["topics_id"],
        "ymd": det["ymd"],
        "subject": det["subject"],
        "kind": det["kind"],
        "url": det["url"],
        "text_len": len(det.get("content_text") or ""),
        "truncated": truncated,
        "content_text": txt,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    store = OfficialScheduleStore(Path(args.schedule))
    raw_text = Path(args.json_file).read_text(encoding="utf-8") if args.json_file else sys.stdin.read()
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError("apply payload must be a JSON object")

    seen_added = 0
    for item in (data.get("seen_official_news") or []):
        if isinstance(item, dict) and item.get("topics_id"):
            store.mark_seen_news(
                str(item["topics_id"]),
                ymd=str(item.get("ymd") or ""),
                subject=str(item.get("subject") or ""),
                kind=str(item.get("kind") or ""),
            )
            seen_added += 1

    ms = data.get("monthly_summary")
    ms_written = False
    if isinstance(ms, dict) and ms.get("ym"):
        store.set_monthly_summary(
            str(ms["ym"]),
            topics_id=str(ms.get("topics_id") or ""),
            ymd=str(ms.get("ymd") or ""),
            subject=str(ms.get("subject") or ""),
            summary=str(ms.get("summary") or ""),
        )
        ms_written = True

    ev_added = 0
    for raw_ev in (data.get("planned_events") or []):
        pe = PlannedEvent.from_dict(raw_ev)
        if pe is not None:
            store.upsert_planned_event(pe)
            ev_added += 1

    chk_added = 0
    for raw_chk in (data.get("pending_campaign_checks") or []):
        pc = PendingCampaignCheck.from_dict(raw_chk)
        if pc is not None:
            store.upsert_campaign_check(pc)
            chk_added += 1

    store.save()
    print(
        json.dumps(
            {
                "ok": True,
                "schedule_path": str(store.path),
                "seen_added": seen_added,
                "monthly_summary_written": ms_written,
                "planned_events_upserted": ev_added,
                "pending_campaign_checks_upserted": chk_added,
                "total_planned_events": len(store.planned_events()),
                "total_pending_checks": sum(1 for c in store.pending_checks() if c.status == "pending"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    store = OfficialScheduleStore(Path(args.schedule))
    payload = {
        "schedule_path": str(store.path),
        "exists": store.path.exists(),
        "seen_count": len(store.seen_news_ids()),
        "planned_events": [e.to_dict() for e in store.planned_events()],
        "pending_campaign_checks": [c.to_dict() for c in store.pending_checks()],
        "due_now": [c.check_id for c in store.due_campaign_checks()],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="GBF 官网公告/月号同步 CLI")
    ap.add_argument("--schedule", default=str(DEFAULT_SCHEDULE_PATH), help="official_schedule.json 路径")
    ap.add_argument("--proxy", default="", help="可选 HTTP/HTTPS 代理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_lat = sub.add_parser("fetch-latest", help="拉取官网最新新闻列表并比对已读")
    p_lat.add_argument("--count", type=int, default=15)
    p_lat.add_argument("--page", type=int, default=1)
    p_lat.add_argument("--all", action="store_true")
    p_lat.set_defaults(func=_cmd_fetch_latest)

    p_det = sub.add_parser("fetch-detail", help="拉取单篇官网文章清洗正文")
    p_det.add_argument("topics_id")
    p_det.add_argument("--max-chars", type=int, default=16000)
    p_det.set_defaults(func=_cmd_fetch_detail)

    p_app = sub.add_parser("apply", help="写入结构化日程与待抓减半任务")
    p_app.add_argument("--json-file", default="", help="JSON 文件路径（留空从 stdin 读取）")
    p_app.set_defaults(func=_cmd_apply)

    p_st = sub.add_parser("status", help="查看当前共享日程状态")
    p_st.set_defaults(func=_cmd_status)

    args = ap.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
