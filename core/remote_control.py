"""PC 端远程控制台业务适配层（RemoteController）。

职责：
  1. 聚合 UnifiedEngine 全模块运行态势（主状态、SuperKey 定时与上轮结束原因、周回、河道、
     自发、收菜、圣遗物、今日肝度、特殊掉落、近期日志、快捷副本库）；
  2. 执行来自手机端 WebUI/PWA 的安全远程指令（周回更新 URL 并开工、SuperKey 定时调节、
     各模块启停与切页、浏览器刷新/重绑）；
  3. 原生 CDP 按需看屏与归一化坐标远程点屏/滚动/文本输入（严格零页面 DOM 注入）。
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from core.cdp import CdpError
from core.version import APP_NAME, __version__

if TYPE_CHECKING:
    from core.engine import UnifiedEngine
    from core.session import GbfSession

__all__ = [
    "RemoteController",
    "normalize_gbf_url",
    "format_hms",
]

_BJ_TZ = timezone(timedelta(hours=8))
_ALLOWED_GBF_HOSTS = frozenset({
    "game.granbluefantasy.jp",
    "gbf.game.mbga.jp",
})
_ALLOWED_KEYS: dict[str, dict[str, Any]] = {
    "Enter": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
    "Backspace": {"key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8},
    "Escape": {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
    "Tab": {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9},
    "ArrowUp": {"key": "ArrowUp", "code": "ArrowUp", "windowsVirtualKeyCode": 38},
    "ArrowDown": {"key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40},
    "ArrowLeft": {"key": "ArrowLeft", "code": "ArrowLeft", "windowsVirtualKeyCode": 37},
    "ArrowRight": {"key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39},
}
_AJ_BOOL_OPTIONS = frozenset({
    "autojoin_auto_return",
    "autojoin_fast_refresh",
    "autojoin_repair_mode",
    "autohost_jam_trigger_enabled",
    "aj_lockout_buffer_enabled",
    "boss_refresh_enabled",
    "skill_refresh_enabled",
    "skill_refresh_in_autojoin",
    "sk_auto_cheer",
})
_HASH_CLEAN_RE = re.compile(r"\s+")


def format_hms(seconds: float | None) -> str:
    if seconds is None:
        return ""
    secs = max(0, int(round(seconds)))
    h = secs // 3600
    m = (secs % 3600) // 60
    s = secs % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _ts_to_hm(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone(_BJ_TZ).strftime("%H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone(_BJ_TZ).isoformat(timespec="seconds")


def _is_gbf_host(host: str) -> bool:
    h = str(host or "").strip().lower()
    if not h:
        return False
    return (
        h in _ALLOWED_GBF_HOSTS
        or h.endswith(".granbluefantasy.jp")
        or h.endswith(".game.mbga.jp")
    )


def normalize_gbf_url(raw: str, *, origin: str = "https://game.granbluefantasy.jp") -> tuple[str, str]:
    """将用户输入归一化为适配目标域名的安全 GBF URL 与 hash；不合法时抛出 ValueError。

    自动完成 SkyLeap / Mobage（如 gbf.game.mbga.jp）与 PC 浏览器（game.granbluefantasy.jp）
    之间的域名适配，统一重写为目标 origin，保留 path / query / fragment。

    允许形式：
      - 完整 GBF/SkyLeap URL：https://gbf.game.mbga.jp/#quest/supporter/981741/1/0/10691
      - 仅 hash：#quest/supporter/305491/1
      - 相对 hash 路径：quest/supporter/305491/1 或 mypage
    严格拒绝 javascript:、file:、或非 GBF 域名，防止远程跳转滥用。
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("URL 不能为空")
    text = _HASH_CLEAN_RE.split(text, 1)[0].strip()
    if not text:
        raise ValueError("URL 不能为空")

    base_origin = str(origin or "https://game.granbluefantasy.jp").rstrip("/")
    parsed_base = urlparse(base_origin)
    if parsed_base.scheme not in ("http", "https") or not _is_gbf_host(parsed_base.hostname or ""):
        base_origin = "https://game.granbluefantasy.jp"

    low = text.lower()
    if low.startswith(("javascript:", "data:", "file:", "chrome:", "about:")):
        raise ValueError("不支持的链接协议")

    if "://" in text:
        parsed = urlparse(text)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("仅支持 http/https 的 GBF 链接")
        host = (parsed.hostname or "").lower()
        if not _is_gbf_host(host):
            raise ValueError(f"仅允许 GBF 域名链接，收到: {host or '(空)'}")
        frag = f"#{parsed.fragment}" if parsed.fragment else ""
        path = parsed.path or "/"
        if not path.startswith("/"):
            path = "/" + path
        full = f"{base_origin}{path}"
        if parsed.query:
            full += f"?{parsed.query}"
        full += frag
        return full, frag

    if text.startswith("#"):
        frag = text
    else:
        frag = "#" + text.lstrip("/")
    return f"{base_origin}/{frag}", frag


class RemoteController:
    """绑定到 UnifiedEngine 的远程状态查询、命令执行与看屏/点屏控制器。"""

    def __init__(self, engine: UnifiedEngine) -> None:
        self.engine = engine
        self._vp_lock = threading.Lock()
        self._last_viewport: dict[str, tuple[float, float]] = {}

    # ---------------- session helpers ----------------

    def _resolve_tab_session(self, tab: str) -> tuple[str, GbfSession]:
        key = str(tab or "main").strip().lower()
        if key == "collect":
            return "collect", self.engine.autocollect.session
        if key == "artifact":
            return "artifact", self.engine.artifact.session
        return "main", self.engine.session

    def _resolve_quest_display_name(self, quest_id: str, fallback: str = "") -> str:
        qid = str(quest_id or "").strip()
        if qid:
            entry = self.engine.raid_db.get(qid)
            if entry is not None:
                if entry.note:
                    return f"{entry.note}（{entry.display_title}）" if entry.display_title and entry.note != entry.display_title else entry.note
                if entry.display_title:
                    return entry.display_title
            item = self.engine.autohost.get_item(qid)
            if item and item.get("name"):
                return str(item["name"])
            hist = self.engine.farm_stats.lookup_quest_meta(qid)
            if hist and hist.get("boss_name"):
                return str(hist["boss_name"])
        return fallback or (f"副本 #{qid}" if qid else "")

    def _locked_loop_display(self) -> tuple[str, str, dict[str, Any]]:
        meta = self.engine.get_locked_target_meta()
        url = str(self.engine.config.get("loop_target_url", "") or "").strip()
        qid = str(meta.get("quest_id") or "").strip()
        name = (
            str(meta.get("api_quest_name") or "").strip()
            or str(meta.get("dom_quest_name") or "").strip()
            or str(meta.get("boss_name") or "").strip()
            or self._resolve_quest_display_name(qid)
        )
        return url, name, meta

    # ---------------- status aggregation ----------------

    def _build_headline(
        self,
        *,
        connected: bool,
        captcha_active: bool,
        captcha_owner: str,
        sk_enabled: bool,
        sk_mode: str,
        sk_draining: bool,
        sk_last_stop_reason: str,
        sk_last_stopped_at: float | None,
        sk_last_mode: str,
        loop_locked: bool,
        loop_name: str,
        loop_wins: int,
        aj_enabled: bool,
        aj_in_jam: bool,
        aj_jam_elapsed_s: float,
        aj_jam_timeout_s: int,
        aj_repair_active: bool,
        aj_repair_rid: str,
        aj_live: dict[str, Any] | None,
        aj_joined: int,
        ah_summary: dict[str, Any],
        ah_jam_trigger_on: bool,
        art_enhancing: bool,
        art_name: str,
        art_status: str,
        tengen_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        mode_lbl = "FullAuto" if sk_mode == "full" else "仅Auto"

        if captcha_active:
            return {
                "kind": "captcha",
                "tone": "danger",
                "badge": "画像認証",
                "title": "验证码冻结中",
                "detail": f"已暂停所有自动操作（触发方：{captcha_owner or '主页面'}）· 请点屏处理",
            }

        if not connected:
            return {
                "kind": "disconnected",
                "tone": "danger",
                "badge": "未连接",
                "title": "未连接 Chrome",
                "detail": f"等待连接到 {self.engine.config.get('cdp_endpoint', 'http://127.0.0.1:9222')}",
            }

        tg = tengen_info if isinstance(tengen_info, dict) else {}
        if tg.get("active"):
            tb = tg.get("battle") if isinstance(tg.get("battle"), dict) else None
            if tg.get("paused"):
                return {
                    "kind": "tengen_paused",
                    "tone": "danger",
                    "badge": "天元暂停",
                    "title": f"天元暂停 · {tg.get('pause_code') or '待处理'}",
                    "detail": str(tg.get("pause_reason") or tg.get("status_text") or "等待人工处理"),
                }
            if tb:
                hp_p = float(tb.get("boss_hp_pct") or 0.0)
                ph_lbl = str(tb.get("phase_label") or "")
                bid = str(tb.get("battle_id") or "")
                bid_s = f" · 救援码 {bid}" if bid else ""
                is_wait = tg.get("phase") == "wait_pearls"
                return {
                    "kind": "tengen_auto",
                    "tone": "amber" if is_wait else "cyan",
                    "badge": "天元等玉" if is_wait else "天元自发",
                    "title": f"天元 · {ph_lbl} · HP {hp_p:.1f}%",
                    "detail": f"T{tb.get('turn', 1)}{bid_s} · {tg.get('status_text') or ''}",
                }
            return {
                "kind": "tengen_auto",
                "tone": "cyan",
                "badge": "天元自发",
                "title": "天元正式自发 · 进本中",
                "detail": str(tg.get("status_text") or "正在自动进本…"),
            }

        ah_active = bool(ah_summary.get("active"))
        ah_paused = bool(ah_summary.get("paused"))
        ah_run_mode = str(ah_summary.get("run_mode") or "")
        ah_qid = str(ah_summary.get("active_quest_id") or "")
        ah_qname = self._resolve_quest_display_name(ah_qid)

        if ah_active and ah_run_mode == "jam":
            phase = str(ah_summary.get("phase") or "")
            return {
                "kind": "autohost_jam",
                "tone": "cyan",
                "badge": "插播自发",
                "title": f"河道堵车 · 插播自发中",
                "detail": f"{ah_qname or '自发任务'} · {ah_summary.get('status_text') or phase}",
            }

        if ah_active:
            return {
                "kind": "autohost",
                "tone": "cyan",
                "badge": "自动自发",
                "title": f"自动自发中 · {ah_qname or '执行队列'}",
                "detail": str(ah_summary.get("status_text") or f"阶段 {ah_summary.get('phase', '')}"),
            }

        if ah_paused:
            return {
                "kind": "autohost_paused",
                "tone": "amber",
                "badge": "自发暂停",
                "title": "自动自发已暂停",
                "detail": str(ah_summary.get("last_pause_reason") or ah_summary.get("status_text") or "等待人工处理"),
            }

        if loop_locked and sk_enabled:
            title_suffix = "（本场收尾中）" if sk_draining else ""
            return {
                "kind": "loop",
                "tone": "amber" if sk_draining else "accent",
                "badge": "周回中",
                "title": f"周回 · {loop_name or '已锁定副本'}{title_suffix}",
                "detail": f"{mode_lbl} · 累计胜场 {loop_wins}",
            }

        if aj_repair_active:
            return {
                "kind": "autojoin_repair",
                "tone": "cyan",
                "badge": "河道修车",
                "title": f"河道修车中 #{aj_repair_rid or '-'}",
                "detail": "堵车切入最早在途本维持输出，释放坑位后自动回河道",
            }

        if aj_enabled and aj_in_jam:
            rem = max(0, int(aj_jam_timeout_s - aj_jam_elapsed_s))
            jam_hint = " · 堵车插播已开" if ah_jam_trigger_on else ""
            return {
                "kind": "autojoin_jam",
                "tone": "amber",
                "badge": "河道堵车",
                "title": "河道堵车等待中",
                "detail": f"3本上限等待释放（距超时 {format_hms(rem)}）{jam_hint}",
            }

        if aj_enabled:
            jam_tag = " · 插播自发已开" if ah_jam_trigger_on else ""
            if aj_live and aj_live.get("in_raid"):
                boss = str(aj_live.get("chapter_name") or aj_live.get("raid_id") or "多人本")
                turns = int(aj_live.get("completed_turns") or 0)
                honor_w = float(aj_live.get("total_honor") or 0.0) / 10000.0
                return {
                    "kind": "autojoin",
                    "tone": "amber" if sk_draining else "accent",
                    "badge": "河道战斗",
                    "title": f"河道 · {boss}",
                    "detail": f"{turns}T · {honor_w:.1f}万贡献 · {mode_lbl if sk_enabled else 'SuperKey未开'}{jam_tag}",
                }
            return {
                "kind": "autojoin",
                "tone": "amber" if sk_draining else "accent",
                "badge": "河道蹲车",
                "title": "河道自动加入中",
                "detail": f"已抢入 {aj_joined} 场 · {mode_lbl if sk_enabled else 'SuperKey未开'}{jam_tag}",
            }

        if sk_enabled:
            cur_raid = self.engine.battle_tracker.get_current_raid()
            raid_hint = ""
            if cur_raid and self.engine.last_page == "raid":
                raid_hint = f" · {cur_raid.chapter_name or cur_raid.boss_name}"
            return {
                "kind": "superkey",
                "tone": "amber" if sk_draining else ("cyan" if sk_mode == "full" else "accent"),
                "badge": "收尾中" if sk_draining else mode_lbl,
                "title": f"SuperKey 运行中（{mode_lbl}）{raid_hint}",
                "detail": f"当前页：{self.engine.last_hash or self.engine.last_page}",
            }

        if art_enhancing:
            return {
                "kind": "artifact",
                "tone": "amber",
                "badge": "圣遗物",
                "title": f"圣遗物强化中 · {art_name or '目标圣遗物'}",
                "detail": art_status,
            }

        if loop_locked:
            return {
                "kind": "loop_ready",
                "tone": "muted",
                "badge": "周回待机",
                "title": f"空闲 · 已锁定 {loop_name or '周回副本'}",
                "detail": self._idle_last_run_detail(sk_last_mode, sk_last_stopped_at, sk_last_stop_reason)
                or "周回助手已开启，可一键跳页开工",
            }

        return {
            "kind": "idle",
            "tone": "muted",
            "badge": "空闲",
            "title": "空闲待机",
            "detail": self._idle_last_run_detail(sk_last_mode, sk_last_stopped_at, sk_last_stop_reason)
            or f"当前页：{self.engine.last_hash or self.engine.last_page}",
        }

    @staticmethod
    def _idle_last_run_detail(last_mode: str, stopped_at: float | None, reason: str) -> str:
        if not stopped_at and not reason:
            return ""
        m_lbl = "FullAuto" if last_mode == "full" else "仅Auto"
        hm = _ts_to_hm(stopped_at)
        t_part = f"于 {hm} " if hm else ""
        r_part = f"（{reason}）" if reason else ""
        return f"上一轮 SuperKey（{m_lbl}）{t_part}结束{r_part}"

    def get_status(self) -> dict[str, Any]:
        e = self.engine
        cfg = e.config
        sk = e.superkey
        aj = e.autojoin
        ah = e.autohost
        ac = e.autocollect
        art = e.artifact

        rem_s, timer_paused = sk.timer_remaining_s()
        rem_clean = max(0.0, float(rem_s)) if rem_s is not None else None

        loop_url, loop_name, loop_meta = self._locked_loop_display()
        loop_locked = e.loop.is_locked_active

        aj_live = aj.get_live_raid_progress()
        jam_cnt, jam_th, jam_win = aj.get_jam_window_status()
        jam_timeout_s = int(cfg.get("aj_traffic_jam_timeout_s", 180) or 180)
        with aj._lock:
            jam_since = aj._traffic_jam_since
        jam_elapsed_s = (time.monotonic() - jam_since) if jam_since is not None else 0.0

        ah_summary = ah.get_summary()
        ah_active_name = self._resolve_quest_display_name(str(ah_summary.get("active_quest_id") or ""))
        ah_jam_trigger_on = bool(cfg.get("autohost_jam_trigger_enabled", False))
        tengen_info = self._build_tengen_status()

        headline = self._build_headline(
            connected=e.session.connected,
            captcha_active=e.captcha.is_active,
            captcha_owner=e.captcha.owner,
            sk_enabled=sk.enabled,
            sk_mode=sk.mode,
            sk_draining=sk.is_draining,
            sk_last_stop_reason=sk.last_stop_reason,
            sk_last_stopped_at=sk.last_stopped_at,
            sk_last_mode=sk.last_mode,
            loop_locked=loop_locked,
            loop_name=loop_name,
            loop_wins=int(e.loop.stats.get("wins", 0)),
            aj_enabled=aj.enabled,
            aj_in_jam=aj.is_in_traffic_jam,
            aj_jam_elapsed_s=jam_elapsed_s,
            aj_jam_timeout_s=jam_timeout_s,
            aj_repair_active=aj.repair_active,
            aj_repair_rid=aj.repair_raid_id,
            aj_live=aj_live,
            aj_joined=int(aj.stats.get("joined", 0)),
            ah_summary=ah_summary,
            ah_jam_trigger_on=ah_jam_trigger_on,
            art_enhancing=art.enhancing,
            art_name=art.artifact_name,
            art_status=art.status_text,
            tengen_info=tengen_info,
        )

        # 今日肝度摘要 + 大巴 HL 出金实况（当前蓝箱 / 上次蓝箱 / 本月出金）
        today_agg = e.farm_stats.aggregate("today")
        pbhl_info = self._build_pbhl_gold_status()
        top_quests = []
        for q in (today_agg.get("quests") or [])[:6]:
            qid = str(q.get("questId") or "")
            qname = str(q.get("bossName") or "") or self._resolve_quest_display_name(qid)
            top_quests.append({
                "quest_id": qid,
                "name": qname,
                "count": int(q.get("count", 0) or 0),
                "ap": int(q.get("ap", 0) or 0),
                "is_replicard": bool(q.get("isReplicard", False)),
            })

        aj_raids_raw = cfg.get("autojoin_raid_configs", []) or []
        aj_raids = [
            {
                "index": idx,
                "name": str(r.get("name") or ""),
                "enabled": bool(r.get("enabled", True)),
                "hpMin": int(r.get("hpMin", 0) or 0),
                "hpMax": int(r.get("hpMax", 100) or 100),
                "maxPlayers": int(r.get("maxPlayers", 30) or 30),
                "questId": str(r.get("questId") or ""),
            }
            for idx, r in enumerate(aj_raids_raw)
        ]

        return {
            "ok": True,
            "server": {
                "app": APP_NAME,
                "version": __version__,
                "time": _now_iso(),
            },
            "headline": headline,
            "connection": {
                "connected": e.session.connected,
                "crashed": e.session.crashed,
                "page": e.last_page,
                "hash": e.last_hash or e.session.current_hash or "",
                "url": e.last_url or e.session.current_url or "",
                "target_id": e.session.target_id,
                "pinned": bool(e.session.pinned_target_id),
                "endpoint": str(cfg.get("cdp_endpoint", "http://127.0.0.1:9222")),
            },
            "captcha": {
                "active": e.captcha.is_active,
                "owner": e.captcha.owner,
            },
            "superkey": {
                "enabled": sk.enabled,
                "mode": sk.mode,
                "draining": sk.is_draining,
                "timer_enabled": bool(cfg.get("sk_timer_enabled", False)),
                "timer_minutes": int(cfg.get("sk_timer_minutes", 10) or 10),
                "timer_remaining_s": round(rem_clean, 1) if ((sk.enabled or timer_paused) and rem_clean is not None) else None,
                "timer_remaining_text": format_hms(rem_clean) if ((sk.enabled or timer_paused) and rem_clean is not None) else "",
                "timer_paused": bool(timer_paused),
                "last_started_hm": _ts_to_hm(sk.last_started_at),
                "last_stopped_hm": _ts_to_hm(sk.last_stopped_at),
                "last_stop_reason": sk.last_stop_reason,
                "last_mode": sk.last_mode,
                "auto_cheer": sk.auto_cheer_enabled,
                "stats": dict(sk.stats),
            },
            "loop": {
                "enabled": e.loop.enabled,
                "locked_active": loop_locked,
                "target_url": loop_url,
                "quest_id": str(loop_meta.get("quest_id") or ""),
                "quest_name": loop_name,
                "ap": int(loop_meta.get("ap", 0) or 0),
                "aap": int(loop_meta.get("aap", 0) or 0),
                "is_replicard": bool(loop_meta.get("is_replicard", False)),
                "is_delegated": e.loop.is_delegated,
                "delegate_owner": e.loop.delegate_owner,
                "boss_refresh_enabled": bool(cfg.get("boss_refresh_enabled", False)),
                "skill_refresh_enabled": bool(cfg.get("skill_refresh_enabled", False)),
                "stats": dict(e.loop.stats),
            },
            "autojoin": {
                "enabled": aj.enabled,
                "auto_return": aj.auto_return_enabled,
                "fast_refresh": aj.fast_refresh_enabled,
                "repair_mode": aj.repair_mode_enabled,
                "repair_active": aj.repair_active,
                "repair_raid_id": aj.repair_raid_id,
                "lockout_buffer": bool(cfg.get("aj_lockout_buffer_enabled", True)),
                "in_traffic_jam": aj.is_in_traffic_jam,
                "jam_elapsed_s": round(jam_elapsed_s, 1),
                "jam_timeout_s": jam_timeout_s,
                "jam_window_count": jam_cnt,
                "jam_window_threshold": jam_th,
                "jam_window_min": jam_win,
                "active_assist_count": aj.get_active_assist_count(),
                "live_raid": aj_live,
                "raids": aj_raids,
                "stats": dict(aj.stats),
            },
            "autohost": {
                "active": bool(ah_summary.get("active")),
                "paused": bool(ah_summary.get("paused")),
                "run_mode": str(ah_summary.get("run_mode") or ""),
                "phase": str(ah_summary.get("phase") or "idle"),
                "active_quest_id": str(ah_summary.get("active_quest_id") or ""),
                "active_quest_name": ah_active_name,
                "active_raid_id": str(ah_summary.get("active_raid_id") or ""),
                "status_text": str(ah_summary.get("status_text") or ""),
                "last_pause_reason": str(ah_summary.get("last_pause_reason") or ""),
                "jam_trigger_enabled": ah_jam_trigger_on,
                "inherit_sk_timer": ah.inherit_sk_timer,
                "total_enabled": int(ah_summary.get("total_enabled", 0) or 0),
                "done_quests": int(ah_summary.get("done_quests", 0) or 0),
                "eligible_quests": int(ah_summary.get("eligible_quests", 0) or 0),
                "total_runs": int(ah_summary.get("total_runs", 0) or 0),
            },
            "autocollect": {
                "enabled": ac.enabled,
                "connected": ac.connected,
                "monitoring": ac.is_monitoring_active,
                "unclaimed_count": int(ac.unclaimed_count or 0),
                "status_text": ac.status_text,
                "hash": ac.last_hash or ac.session.current_hash or "",
                "stats": dict(ac.stats),
            },
            "artifact": {
                "bound": art.bound,
                "connected": art.connected,
                "enhancing": art.enhancing,
                "artifact_id": art.artifact_id,
                "artifact_name": art.artifact_name,
                "artifact_level": int(art.artifact_level or 0),
                "target_skill": int(cfg.get("artifact_target_skill", 4) or 4),
                "target_level": int(cfg.get("artifact_target_level", 5) or 5),
                "strategy": str(cfg.get("artifact_strategy", "two_stage") or "two_stage"),
                "cup_count": int(art.cup_count),
                "reset_treasure_count": int(art.reset_treasure_count),
                "skills": list(art.skills or [])[:4],
                "status_text": art.status_text,
                "stats": dict(art.stats),
            },
            "farm_today": {
                "date": str(today_agg.get("range_label") or ""),
                "ap": int(today_agg.get("ap", 0) or 0),
                "aap": int(today_agg.get("aap", 0) or 0),
                "bp": int(today_agg.get("bp", 0) or 0),
                "kills": int(today_agg.get("total_kills", 0) or 0),
                "top_quests": top_quests,
            },
            "pbhl": pbhl_info,
            "tengen": tengen_info,
        }

    def _build_tengen_status(self) -> dict[str, Any]:
        e = self.engine
        ta = getattr(e, "tengen_auto", None)
        rec = getattr(e, "battle_recorder", None)
        st = ta.get_status() if ta is not None else {}
        cur_hash = str(e.last_hash or e.session.current_hash or "")
        rec_rid = rec.get_active_raid_id() if rec is not None else ""
        adv = rec.get_live_advice() if rec is not None else None

        in_raid_hash = "#raid_multi/" in cur_hash and "#result" not in cur_hash
        adv_ready = isinstance(adv, dict) and bool(adv.get("initialized"))
        matches_hash = in_raid_hash and (not rec_rid or f"/{rec_rid}" in cur_hash)
        in_battle = bool(adv_ready and (matches_hash or (st.get("active") and st.get("phase") in ("battle", "wait_pearls", "paused"))))

        battle_payload: dict[str, Any] | None = None
        if in_battle and isinstance(adv, dict):
            elapsed = adv.get("elapsed_sec")
            elapsed_i = int(elapsed) if isinstance(elapsed, (int, float)) and elapsed >= 0 else None
            battle_payload = {
                "turn": int(adv.get("turn") or 1),
                "boss_name": str(adv.get("boss_name") or ""),
                "boss_hp": int(adv.get("boss_hp") or 0),
                "boss_hpmax": int(adv.get("boss_hpmax") or 6_000_000_000),
                "boss_hp_pct": round(float(adv.get("boss_hp_pct") or 0.0), 1),
                "phase_label": str(adv.get("phase_label") or ""),
                "pair": str(adv.get("pair") or ""),
                "omen_label": str(adv.get("omen_label") or ""),
                "omen_text": str(adv.get("omen_text") or ""),
                "omen_state": str(adv.get("omen_state") or "none"),
                "dragons": [
                    {"elem": str(d.get("elem") or ""), "lv": int(d.get("lv") or 0)}
                    for d in (adv.get("dragons") or [])
                    if isinstance(d, dict) and d.get("elem")
                ],
                "crucible_lv": int(adv.get("crucible_lv") or 0),
                "halo_lv": int(adv.get("halo_lv") or 0),
                "halo_activity": int(adv.get("halo_activity") or 0),
                "pearls": list(adv.get("pearls") or []),
                "trial40_turns_left": int(adv.get("trial40_turns_left") or 0),
                "party": list(adv.get("party") or []),
                "battle_id": str(adv.get("battle_id") or ""),
                "elapsed_sec": elapsed_i,
                "can_disband_5m": bool(elapsed_i is not None and elapsed_i >= 300),
                "is_trial_multi": bool(adv.get("is_trial_multi", False)),
                "backup_sent": bool((adv.get("hidden_gauges") or {}).get("backup_sent", False)),
            }

        return {
            "available": ta is not None,
            "active": bool(st.get("active", False)),
            "mode": str(st.get("mode") or "idle"),
            "phase": str(st.get("phase") or "idle"),
            "paused": bool(st.get("paused", False)),
            "status_text": str(st.get("status_text") or "待机"),
            "last_action": str(st.get("last_action") or ""),
            "pause_code": str(st.get("pause_code") or ""),
            "pause_reason": str(st.get("pause_reason") or ""),
            "raid_id": str(st.get("raid_id") or rec_rid or ""),
            "runs_completed": int(st.get("runs_completed", 0) or 0),
            "wait_pearls_rem_s": int(st.get("wait_pearls_rem_s", 0) or 0),
            "in_battle": in_battle,
            "battle": battle_payload,
        }

    def _build_pbhl_gold_status(self) -> dict[str, Any]:
        """提取大巴 HL（quest_id=301061）当前蓝箱、上次出金蓝箱与本月出金数。"""
        sp = self.engine.special_drops
        cards = sp.get_quest_cards(only_visible=False, item_filter="17_20004")
        pbhl_card = next((c for c in cards if str(c.get("quest_id") or "") == "301061"), None)
        if pbhl_card is None:
            pbhl_card = next(
                (c for c in cards if "大巴" in str(c.get("short_name") or "") or "黒銀" in str(c.get("chapter_name") or "")),
                None,
            )
        qid = str(pbhl_card.get("quest_id") or "301061") if pbhl_card else "301061"
        cur_blue = int(pbhl_card.get("last_drop_count", 0) or 0) if pbhl_card else 0
        last_blue = int(pbhl_card.get("last_drop_take", 0) or 0) if pbhl_card else 0
        last_date = str(pbhl_card.get("last_drop_date") or "") if pbhl_card else ""

        now_bj = datetime.now(timezone.utc).astimezone(_BJ_TZ)
        ym_prefix = now_bj.strftime("%Y-%m-")
        month_gold = 0
        for rec in sp.get_drop_records(quest_id=qid, item_key="17_20004", limit=500):
            if str(rec.get("date") or "").startswith(ym_prefix):
                month_gold += max(1, int(rec.get("count", 1) or 1))

        return {
            "quest_id": qid,
            "current_blue": cur_blue,
            "last_blue": last_blue,
            "month_gold": month_gold,
            "month_label": f"{now_bj.month}月",
            "last_drop_date": last_date,
        }

    # ---------------- logs & quick quest catalog ----------------

    def get_logs(self, *, limit: int = 80, module: str = "", level: str = "") -> dict[str, Any]:
        lim = max(1, min(300, int(limit or 80)))
        mod_f = str(module or "").strip().lower()
        lvl_f = str(level or "").strip().upper()
        entries = self.engine.log.snapshot()
        filtered = []
        for entry in entries:
            if mod_f and mod_f not in entry.module.lower():
                continue
            if lvl_f and entry.level.upper() != lvl_f:
                continue
            filtered.append({
                "ts": entry.ts,
                "level": entry.level,
                "module": entry.module,
                "message": entry.message,
            })
        tail = filtered[-lim:]
        return {
            "ok": True,
            "total": len(filtered),
            "logs": tail,
        }

    def get_quick_quests(self, *, query: str = "", limit: int = 30) -> dict[str, Any]:
        """汇总可用于远程一键锁定的副本列表（当前锁定 + 自发清单 + 副本库已收录带选召链接项）。"""
        lim = max(1, min(100, int(limit or 30)))
        q_low = str(query or "").strip().lower()
        origin = self.engine.pc_gbf_origin()
        seen_urls: set[str] = set()
        items: list[dict[str, Any]] = []

        def _add_item(
            *,
            quest_id: str,
            title: str,
            note: str,
            url: str,
            source: str,
            verified: bool,
            farm_count: int = 0,
            aliases: list[str] | None = None,
        ) -> None:
            u = str(url or "").strip()
            if not u:
                return
            if u.startswith("#"):
                u = f"{origin}/{u}"
            if u in seen_urls:
                return
            if q_low:
                hay = " ".join([
                    quest_id,
                    title,
                    note,
                    u,
                    " ".join(aliases or []),
                ]).lower()
                if q_low not in hay:
                    return
            seen_urls.add(u)
            items.append({
                "quest_id": quest_id,
                "title": title or note or f"副本 #{quest_id}",
                "note": note,
                "url": u,
                "source": source,
                "verified": bool(verified),
                "farm_count": int(farm_count or 0),
            })

        # 1. 当前已锁定周回目标置顶
        cur_url, cur_name, cur_meta = self._locked_loop_display()
        if cur_url:
            _add_item(
                quest_id=str(cur_meta.get("quest_id") or ""),
                title=cur_name or cur_url,
                note="当前锁定",
                url=cur_url,
                source="locked",
                verified=True,
                farm_count=999999,
            )

        # 2. 自发清单里带链接的副本
        for it in self.engine.autohost.get_items():
            qid = str(it.get("questId") or "").strip()
            h_url, verified, _ = self.engine.autohost.get_effective_host_info(qid)
            if not h_url:
                continue
            entry = self.engine.raid_db.get(qid)
            _add_item(
                quest_id=qid,
                title=str(it.get("name") or (entry.display_title if entry else f"副本 #{qid}")),
                note=entry.note if entry else "",
                url=h_url,
                source="autohost",
                verified=verified,
                farm_count=(entry.farm_count if entry else 0),
                aliases=(entry.aliases if entry else []),
            )

        # 3. 副本库里已收集到选召链接的副本（按已验证优先、刷本次数降序）
        entries = self.engine.raid_db.all_entries(include_hidden=False)
        candidates = [en for en in entries if en.host_url]
        candidates.sort(
            key=lambda en: (
                0 if en.host_url_verified else 1,
                -int(en.farm_count or 0),
                str(en.updated_at or ""),
            )
        )
        for en in candidates:
            _add_item(
                quest_id=en.quest_id,
                title=en.display_title,
                note=en.note,
                url=en.host_url,
                source="raid_db",
                verified=en.host_url_verified,
                farm_count=en.farm_count,
                aliases=list(en.aliases) + list(en.boss_names),
            )
            if len(items) >= lim:
                break

        return {
            "ok": True,
            "quests": items[:lim],
        }

    # ---------------- command execution ----------------

    def _start_superkey_with_options(
        self,
        *,
        mode: str = "attack",
        timer_minutes: Any = None,
        use_timer: Any = None,
    ) -> str:
        e = self.engine
        eff_mode = "full" if str(mode or "attack").strip().lower() == "full" else "attack"
        e.superkey.start(eff_mode)
        e.superkey.clear_timer()

        timer_msg = ""
        if timer_minutes is not None and str(timer_minutes).strip() != "":
            try:
                mins = max(1, min(360, int(round(float(timer_minutes)))))
            except (TypeError, ValueError) as exc:
                raise ValueError("定时分钟数无效（需 1~360）") from exc
            e.config.set("sk_timer_minutes", mins)
            e.config.set("sk_timer_enabled", True)
            e.superkey.set_timer(mins)
            e.log.info("SuperKey", f"远程启动定时结束：{mins} 分钟后自动停止")
            timer_msg = f"，定时 {mins} 分钟"
        elif use_timer is False:
            e.config.set("sk_timer_enabled", False)
        elif use_timer is True or bool(e.config.get("sk_timer_enabled", False)):
            mins = max(1, min(360, int(e.config.get("sk_timer_minutes", 10) or 10)))
            e.config.set("sk_timer_enabled", True)
            e.superkey.set_timer(mins)
            e.log.info("SuperKey", f"远程启动定时结束：{mins} 分钟后自动停止")
            timer_msg = f"，定时 {mins} 分钟"

        m_lbl = "FullAuto" if eff_mode == "full" else "仅Auto"
        return f"SuperKey 已启动（{m_lbl}{timer_msg}）"

    def execute_command(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        act = str(action or "").strip()
        p = params if isinstance(params, dict) else {}
        e = self.engine

        if not act:
            return {"ok": False, "error": "missing_action", "message": "缺少 action 参数"}

        try:
            msg = self._dispatch_command(act, p)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_params", "message": str(exc), "status": self.get_status()}
        except (CdpError, OSError) as exc:
            return {"ok": False, "error": "cdp_error", "message": str(exc), "status": self.get_status()}
        except Exception as exc:  # noqa: BLE001
            e.log.error("Remote", f"执行远程指令 {act} 失败: {exc}")
            return {"ok": False, "error": "command_failed", "message": str(exc), "status": self.get_status()}

        return {
            "ok": True,
            "action": act,
            "message": msg,
            "status": self.get_status(),
        }

    def _dispatch_command(self, act: str, p: dict[str, Any]) -> str:
        e = self.engine

        # ---- SuperKey ----
        if act == "superkey.start":
            mode = str(p.get("mode") or e.superkey.mode or "attack")
            return self._start_superkey_with_options(
                mode=mode,
                timer_minutes=p.get("timer_minutes"),
                use_timer=p.get("use_timer"),
            )

        if act == "superkey.stop":
            graceful = bool(p.get("graceful", False))
            if graceful:
                stopped_now = e.handle_sk_timer_expired("远程收尾停止")
                return "已停止 SuperKey" if stopped_now else "已进入本场收尾，本场结束后自动停止"
            e.superkey.clear_timer()
            if e.autohost.is_active:
                e.autohost.stop("远程停止", restore_superkey=False)
            e.superkey.stop("远程停止")
            return "SuperKey 已立即停止"

        if act == "superkey.set_mode":
            mode = str(p.get("mode") or "").strip().lower()
            if mode not in ("attack", "full"):
                raise ValueError("mode 必须为 attack 或 full")
            e.superkey.set_mode(mode)
            return f"已切换为 {'FullAuto' if mode == 'full' else '仅Auto'}"

        if act == "superkey.timer":
            tmode = str(p.get("mode") or "set").strip().lower()
            if tmode == "clear":
                e.superkey.clear_timer()
                if bool(p.get("disable_config", True)):
                    e.config.set("sk_timer_enabled", False)
                e.log.info("SuperKey", "远程已清除定时倒计时")
                return "已清除 SuperKey 定时"
            raw_min = p.get("minutes")
            if raw_min is None or str(raw_min).strip() == "":
                raise ValueError("请提供 minutes 参数")
            try:
                mins = float(raw_min)
            except (TypeError, ValueError) as exc:
                raise ValueError("minutes 必须为数字") from exc
            _, paused = e.superkey.timer_remaining_s()
            is_live_running = bool(e.superkey.enabled or paused)
            if tmode == "add":
                if mins == 0:
                    raise ValueError("增减分钟数不能为 0")
                if is_live_running:
                    rem_before, _ = e.superkey.timer_remaining_s()
                    if rem_before is None and mins < 0:
                        raise ValueError("当前没有进行中的倒计时")
                    new_rem = e.superkey.adjust_timer(mins)
                    new_mins = max(1, min(360, int(round(new_rem / 60.0))))
                    e.config.set("sk_timer_enabled", True)
                    e.config.set("sk_timer_minutes", new_mins)
                    e.log.info("SuperKey", f"远程调整定时 {mins:+.0f} 分钟 → 剩余 {format_hms(new_rem)}")
                    return f"定时已调整为剩余 {format_hms(new_rem)}"
                # SuperKey 未启动：仅累加预设时长，不开始倒计时
                e.superkey.clear_timer()
                base_mins = int(e.config.get("sk_timer_minutes", 10) or 10) if bool(e.config.get("sk_timer_enabled", False)) else 0
                new_mins = max(1, min(360, int(round(base_mins + mins))))
                e.config.set("sk_timer_minutes", new_mins)
                e.config.set("sk_timer_enabled", True)
                e.log.info("SuperKey", f"远程预设定时：{new_mins} 分钟（待启动后开始倒计时）")
                return f"已预设定时 {new_mins} 分钟（启动后开始倒计时）"
            if tmode == "set":
                clamped = max(1, min(360, int(round(mins))))
                e.config.set("sk_timer_minutes", clamped)
                e.config.set("sk_timer_enabled", True)
                if is_live_running:
                    new_rem = e.superkey.set_timer_respecting_pause(clamped)
                    e.log.info("SuperKey", f"远程更新定时：{clamped} 分钟（剩余 {format_hms(new_rem)}）")
                    return f"已更新倒计时为 {clamped} 分钟"
                e.superkey.clear_timer()
                e.log.info("SuperKey", f"远程预设定时：{clamped} 分钟（待启动后开始倒计时）")
                return f"已预设定时 {clamped} 分钟（启动后开始倒计时）"
            raise ValueError(f"不支持的 timer mode: {tmode}")

        # ---- Loop (周回助手) ----
        if act == "loop.set_target":
            raw_url = str(p.get("url") or "").strip()
            if not raw_url:
                raise ValueError("请粘贴目标副本的选召页 URL")
            enable = p.get("enable")
            enable_flag = True if enable is None else bool(enable)
            allow_raid = bool(p.get("allow_raid_link", False))
            ok, detail, _meta = e.set_locked_target_url(
                raw_url,
                enable=enable_flag,
                allow_raid_link=allow_raid,
            )
            if not ok:
                raise ValueError(detail)
            parts = [f"已锁定周回：{detail}"]
            if bool(p.get("stop_autohost", True)) and e.autohost.is_active:
                e.autohost.stop("远程切换周回", restore_superkey=False)
            if bool(p.get("jump", False)):
                e.jump_to_locked_url()
                parts.append("已跳转选召页")
            if bool(p.get("start_superkey", False)):
                sk_mode = str(p.get("sk_mode") or e.superkey.mode or "attack")
                sk_msg = self._start_superkey_with_options(
                    mode=sk_mode,
                    timer_minutes=p.get("timer_minutes"),
                    use_timer=p.get("use_timer"),
                )
                parts.append(sk_msg)
            return " · ".join(parts)

        if act == "loop.start":
            target_url = str(e.config.get("loop_target_url", "") or "").strip()
            if not target_url:
                raise ValueError("当前未锁定周回副本 URL，请先粘贴或选择副本")
            if e.autohost.is_active:
                e.autohost.stop("远程启动周回", restore_superkey=False)
            e.config.set("loop_enabled", True)
            if bool(p.get("jump", True)):
                e.jump_to_locked_url()
            sk_mode = str(p.get("sk_mode") or e.superkey.mode or "attack")
            sk_msg = self._start_superkey_with_options(
                mode=sk_mode,
                timer_minutes=p.get("timer_minutes"),
                use_timer=p.get("use_timer"),
            )
            _, name, _ = self._locked_loop_display()
            return f"已跳转周回「{name or '已锁定副本'}」· {sk_msg}"

        if act == "loop.toggle":
            val = bool(p.get("enabled", not e.loop.enabled))
            e.config.set("loop_enabled", val)
            e.log.info("Loop", f"远程{'开启' if val else '关闭'}周回助手")
            return f"周回助手已{'开启' if val else '关闭'}"

        if act == "loop.jump":
            target_url = str(e.config.get("loop_target_url", "") or "").strip()
            if not target_url:
                raise ValueError("当前未锁定周回副本 URL")
            e.jump_to_locked_url()
            return "已向浏览器发送跳转周回选召页指令"

        if act == "loop.lock_current":
            ok, msg = e.lock_current_url()
            if not ok:
                raise ValueError(msg)
            return f"已锁定当前选召页：{msg}"

        if act == "loop.clear":
            e.clear_locked_url()
            return "已清除周回锁定目标"

        # ---- AutoJoin (河道自动加入) ----
        if act == "autojoin.toggle":
            val = bool(p.get("enabled", not e.autojoin.enabled))
            parts = []
            if val and bool(p.get("disable_loop", False)) and e.loop.enabled:
                e.config.set("loop_enabled", False)
                parts.append("已暂停周回让位")
            if val and bool(p.get("stop_autohost", False)) and e.autohost.is_active:
                e.autohost.stop("远程切回河道", restore_superkey=False)
            e.config.set("autojoin_enabled", val)
            e.log.info("AutoJoin", f"远程{'开启' if val else '关闭'}河道自动加入")
            parts.append(f"河道自动加入已{'开启' if val else '关闭'}")
            if val and bool(p.get("jump_assist", False)):
                e.navigator.jump_now(f"{e.pc_gbf_origin()}/#quest/assist", reason="远程跳转河道")
                parts.append("已跳转河道")
            if val and bool(p.get("start_superkey", False)):
                sk_mode = str(p.get("sk_mode") or e.superkey.mode or "attack")
                sk_msg = self._start_superkey_with_options(
                    mode=sk_mode,
                    timer_minutes=p.get("timer_minutes"),
                    use_timer=p.get("use_timer"),
                )
                parts.append(sk_msg)
            return " · ".join(parts)

        if act == "autojoin.jump_assist":
            e.navigator.jump_now(f"{e.pc_gbf_origin()}/#quest/assist", reason="远程跳转河道")
            return "已跳转到河道页 (#quest/assist)"

        if act == "autojoin.set_option":
            key = str(p.get("key") or "").strip()
            if key not in _AJ_BOOL_OPTIONS:
                raise ValueError(f"不允许通过此接口修改的配置项: {key}")
            val = bool(p.get("value", False))
            e.config.set(key, val)
            e.log.info("Remote", f"远程切换 {key} = {val}")
            return f"已更新 {key} → {'开' if val else '关'}"

        if act == "autojoin.toggle_raid":
            try:
                idx = int(p.get("index"))
            except (TypeError, ValueError) as exc:
                raise ValueError("index 无效") from exc
            raids = e.config.get("autojoin_raid_configs", []) or []
            if idx < 0 or idx >= len(raids):
                raise ValueError(f"河道副本序号越界: {idx}")
            val = bool(p.get("enabled", not bool(raids[idx].get("enabled", True))))
            raids[idx]["enabled"] = val
            e.config.set("autojoin_raid_configs", raids)
            name = str(raids[idx].get("name") or f"#{idx}")
            e.log.info("AutoJoin", f"远程切换河道副本「{name}」→ {'开' if val else '关'}")
            return f"{name} 已{'启用' if val else '停用'}"

        # ---- AutoHost (自动自发) ----
        if act == "autohost.start_queue":
            only_qid = str(p.get("quest_id") or "").strip()
            ok, msg = e.autohost.start_queue(only_quest_id=only_qid)
            if not ok:
                raise ValueError(msg)
            return msg

        if act == "autohost.stop":
            restore = bool(p.get("restore_superkey", True))
            e.autohost.stop("远程停止", restore_superkey=restore)
            return "已停止自动自发"

        if act == "autohost.toggle_jam_trigger":
            val = bool(p.get("enabled", not bool(e.config.get("autohost_jam_trigger_enabled", False))))
            e.config.set("autohost_jam_trigger_enabled", val)
            return f"堵车插播自发已{'开启' if val else '关闭'}"

        if act == "autohost.toggle_inherit_timer":
            val = bool(p.get("enabled", not bool(e.config.get("autohost_inherit_sk_timer", False))))
            e.config.set("autohost_inherit_sk_timer", val)
            return f"自发时长继承已{'开启' if val else '关闭'}"

        # ---- AutoCollect (后台收菜) ----
        if act == "autocollect.toggle":
            val = bool(p.get("enabled", not e.autocollect.enabled))
            e.config.set("autocollect_enabled", val)
            return f"后台自动收菜已{'开启' if val else '关闭'}"

        if act == "autocollect.open_tab":
            ok, msg = e.autocollect.open_or_bind_collect_tab()
            if not ok:
                raise ValueError(msg)
            return msg

        if act == "autocollect.wake":
            e.autocollect.request_immediate_refresh("远程手动查菜")
            return "已触发后台收菜立即刷新"

        # ---- Artifact (圣遗物强化) ----
        if act == "artifact.bind":
            ok, msg = e.artifact.bind_artifact_tab()
            if not ok:
                raise ValueError(msg)
            return msg

        if act == "artifact.start":
            ok, msg = e.artifact.start_enhance()
            if not ok:
                raise ValueError(msg)
            return msg

        if act == "artifact.stop":
            e.artifact.stop_enhance("远程停止")
            return "已停止圣遗物强化"

        # ---- Tengen Auto (天元正式自发) ----
        if act == "tengen.start_daily_host":
            ta = getattr(e, "tengen_auto", None)
            if ta is None:
                raise ValueError("天元执行器不可用")
            if e.autohost.is_active:
                e.autohost.stop("远程切换天元自发", restore_superkey=False)
            if e.superkey.enabled:
                e.superkey.stop("远程切换天元自发")
            ok, msg = ta.start_daily_host()
            if not ok:
                raise ValueError(msg)
            return msg

        if act == "tengen.stop":
            ta = getattr(e, "tengen_auto", None)
            if ta is None:
                raise ValueError("天元执行器不可用")
            ta.stop("远程停止")
            return "已停止天元全自动"

        if act == "tengen.resume":
            ta = getattr(e, "tengen_auto", None)
            if ta is None:
                raise ValueError("天元执行器不可用")
            ok, msg = ta.resume()
            if not ok:
                raise ValueError(msg)
            return msg

        # ---- Browser / Tab ----
        if act == "browser.reload":
            tab_key, sess = self._resolve_tab_session(str(p.get("tab") or "main"))
            ignore_cache = bool(p.get("ignore_cache", False))
            client = sess.ensure_connected()
            client.call("Page.reload", {"ignoreCache": ignore_cache}, timeout=8.0)
            e.log.info("Remote", f"远程刷新标签页 [{tab_key}]{' (清缓存)' if ignore_cache else ''}")
            return f"已刷新 {tab_key} 页面"

        if act == "browser.navigate":
            tab_key, sess = self._resolve_tab_session(str(p.get("tab") or "main"))
            raw_url = str(p.get("url") or "").strip()
            full_url, frag = e.adapt_url_to_pc(raw_url)
            client = sess.ensure_connected()
            client.call("Page.navigate", {"url": full_url}, timeout=8.0)
            e.log.info("Remote", f"远程跳转 [{tab_key}] → {frag or full_url}")
            return f"已跳转到 {frag or full_url}"

        if act == "browser.rebind_main":
            res = e.rebind_main_tab(capture_screenshot=False)
            if not res.get("ok"):
                raise ValueError(str(res.get("message") or "重绑失败"))
            return str(res.get("message") or "已重新绑定主战页")

        raise ValueError(f"未知远程指令: {act}")

    # ---------------- screen capture & remote input (pure CDP) ----------------

    def _get_viewport(self, tab_key: str, client: Any) -> tuple[float, float]:
        vw = 0.0
        vh = 0.0
        try:
            metrics = client.call("Page.getLayoutMetrics", timeout=3.0)
            if isinstance(metrics, dict):
                vp = metrics.get("cssVisualViewport") or metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
                if isinstance(vp, dict):
                    vw = float(vp.get("clientWidth") or 0.0)
                    vh = float(vp.get("clientHeight") or 0.0)
        except (CdpError, OSError, TypeError, ValueError):
            pass

        if vw <= 10.0 or vh <= 10.0:
            try:
                raw = client.evaluate("JSON.stringify({vw: window.innerWidth||0, vh: window.innerHeight||0})", timeout=2.5)
                if isinstance(raw, str):
                    d = json.loads(raw)
                    vw = float(d.get("vw") or 0.0)
                    vh = float(d.get("vh") or 0.0)
            except (CdpError, OSError, TypeError, ValueError):
                pass

        if vw > 10.0 and vh > 10.0:
            with self._vp_lock:
                self._last_viewport[tab_key] = (vw, vh)
            return vw, vh

        with self._vp_lock:
            cached = self._last_viewport.get(tab_key)
        if cached:
            return cached
        return 480.0, 854.0

    def capture_screen(self, *, tab: str = "main", quality: int = 65) -> dict[str, Any]:
        tab_key, sess = self._resolve_tab_session(tab)
        client = sess.client
        if client is None or not client.alive:
            raise CdpError(f"标签页 [{tab_key}] 未连接")

        q = max(25, min(92, int(quality or 65)))
        vw, vh = self._get_viewport(tab_key, client)
        res = client.call(
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": q},
            timeout=6.0,
        )
        b64 = res.get("data") if isinstance(res, dict) else None
        if not b64:
            raise CdpError("Chrome 未返回截图数据（窗口可能已最小化）")
        jpeg_bytes = base64.b64decode(b64)
        return {
            "ok": True,
            "tab": tab_key,
            "vw": round(vw, 1),
            "vh": round(vh, 1),
            "hash": sess.current_hash or "",
            "url": sess.current_url or "",
            "captured_at": _now_iso(),
            "jpeg_bytes": jpeg_bytes,
        }

    def dispatch_input(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("请求体必须为 JSON 对象")
        tab_key, sess = self._resolve_tab_session(str(payload.get("tab") or "main"))
        client = sess.client
        if client is None or not client.alive:
            raise CdpError(f"标签页 [{tab_key}] 未连接")

        action = str(payload.get("action") or "click").strip().lower()

        if action == "click":
            try:
                nx = float(payload.get("nx"))
                ny = float(payload.get("ny"))
            except (TypeError, ValueError) as exc:
                raise ValueError("click 需要合法的归一化坐标 nx, ny (0~1)") from exc
            nx = max(0.0, min(1.0, nx))
            ny = max(0.0, min(1.0, ny))
            vw, vh = self._get_viewport(tab_key, client)
            x = round(nx * vw, 1)
            y = round(ny * vh, 1)
            client.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=3.0)
            client.call(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
                timeout=3.0,
            )
            time.sleep(0.03)
            client.call(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
                timeout=3.0,
            )
            self.engine.log.info("Remote", f"远程点屏 [{tab_key}] @ ({x:.0f}, {y:.0f}) / ({vw:.0f}x{vh:.0f})")
            return {"ok": True, "action": "click", "tab": tab_key, "x": x, "y": y, "vw": vw, "vh": vh}

        if action == "scroll":
            nx = max(0.0, min(1.0, float(payload.get("nx", 0.5))))
            ny = max(0.0, min(1.0, float(payload.get("ny", 0.5))))
            try:
                dy = max(-2000.0, min(2000.0, float(payload.get("delta_y", 280.0))))
            except (TypeError, ValueError) as exc:
                raise ValueError("delta_y 必须为数字") from exc
            vw, vh = self._get_viewport(tab_key, client)
            x = round(nx * vw, 1)
            y = round(ny * vh, 1)
            client.call(
                "Input.dispatchMouseEvent",
                {"type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": dy},
                timeout=3.0,
            )
            return {"ok": True, "action": "scroll", "tab": tab_key, "delta_y": dy}

        if action == "text":
            text = str(payload.get("text") or "")
            if not text:
                raise ValueError("输入文本不能为空")
            if len(text) > 200:
                raise ValueError("单次输入文本不可超过 200 字符")
            client.call("Input.insertText", {"text": text}, timeout=3.0)
            if bool(payload.get("submit", False)):
                enter = _ALLOWED_KEYS["Enter"]
                client.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", **enter}, timeout=3.0)
                client.call("Input.dispatchKeyEvent", {"type": "keyUp", **enter}, timeout=3.0)
            self.engine.log.info("Remote", f"远程输入文本 [{tab_key}] ({len(text)} 字符)")
            return {"ok": True, "action": "text", "tab": tab_key, "length": len(text)}

        if action == "key":
            key_name = str(payload.get("key") or "").strip()
            spec = _ALLOWED_KEYS.get(key_name)
            if spec is None:
                raise ValueError(f"不支持的按键: {key_name}")
            client.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", **spec}, timeout=3.0)
            client.call("Input.dispatchKeyEvent", {"type": "keyUp", **spec}, timeout=3.0)
            return {"ok": True, "action": "key", "tab": tab_key, "key": key_name}

        raise ValueError(f"不支持的输入动作: {action}")
