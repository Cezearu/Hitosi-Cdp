"""自动自发模块（AutoHostModule）— 每日自发队列、链接核对、自动放野、主窗结算+收菜兜底与河道堵车插播。

核心设计：
  1. 每日进度按 GBF 游戏日（北京时间 04:00 / JST 05:00）自动重置并持久化至 data/autohost_state.json；
  2. 自发链接严格准入：仅允许 `host_url_verified == True` 的实测/手动验证链接进入自动执行队列，
     gbf.wiki 预填链接标为 `wiki_unverified`，需经「试跳验证」无报错加载选召页后自动转正；
  3. 按每个副本设定的每日目标次数（默认 1 次，或副本库记录的每日上限，不设上限）或「无限」周回控制进度，
     达标后自动标为已完成并顺延下一本；开启无限的副本不限制周回次数且默认排在队列最后；若直跳选召页弹出游戏通用エラー（如无剩余次数），立即暂停提醒；
  4. 按副本配置 SuperKey 模式（默认 F9 FullAuto，可选 F10 仅Auto）与自动放野（第 X 回合或贡献 ≥ Y 触发，
     交由 SuperKey 纯键鼠两步点击）；
  5. 结算与完成确认（按 raid_id 去重）：
     - 主路径：主标签页收到 WIN / 结束信号后直接走事件驱动结算（F5 → 等结算 API 200 → 计数 +1 → 跳下一场或回河道）；
     - 兜底路径：异常离场或外部结束时，接收后台 AutoCollect 的 `result` 回调确认 +1；
  6. 异常保护：
     - AP 不足（若游戏原生自动吃半红未生效）→ 暂停自发并远程通知；
     - 自发素材不足 → 标为当日跳过并顺延下一本；
     - 今日次数已满 → 标为当日已完成并顺延下一本；
     - 战斗团灭 → 严禁碰大红续关，直接暂停自发并远程通知人工接管；
     - 自然超时结束 → 接受结果，按计划继续执行剩余自发；
  7. 河道堵车联动：
     - 接收 AutoJoin 滑动时间窗堵车触发，冻结暂停 SuperKey 定时倒计时并保存当前 SuperKey 状态；
     - 插播执行 1 场自发，结算确认后跳回 `#quest/assist`，恢复 SuperKey 模式并继续原定时倒计时；
     - 不清空 AutoJoin 堵车滑动窗计数，回去若继续堵车将立刻再次插播下一场。
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import ApiJsonEvent, BattleActionEvent, BattleStartEvent, NetworkBus
from core.raid_db import RaidCatalog
from core.session import GbfSession
from core.wiki_host_lookup import lookup_host_url_from_gbf_wiki, normalize_host_hash
from modules.loop import LoopModule
from modules.superkey import SuperKeyModule

__all__ = [
    "AutoHostModule",
    "current_gbf_day",
]

_BJ_TZ = timezone(timedelta(hours=8))
_RAID_ID_RE = re.compile(r"#(?:raid(?:_multi)?|result(?:_multi)?(?:/empty)?)/(\d+)", re.I)
_SUPPORTER_QID_RE = re.compile(r"#quest/supporter/(\d+)(?:/|$)", re.I)
_SUPPORTER_STR_QID_RE = re.compile(r"#quest/supporter/str_params/.*?(?:^|[&?])quest_id=(\d+)", re.I)

# 战前阻断弹窗日文关键词（实机若捕获到新文案可通过 Popup 日志持续补充）
_LIMIT_REACHED_KEYWORDS = (
    "回数上限",
    "挑戦回数",
    "自発回数",
    "本日の挑戦",
    "1日の挑戦",
    "制限回数",
    "これ以上挑戦できません",
    "挑戦できる回数",
    "上限に達して",
    "上限に達しました",
)
_MAT_SHORTAGE_KEYWORDS = (
    "トレジャーが不足",
    "必要トレジャー",
    "素材が不足",
    "アイテムが不足",
    "所持数が不足",
    "トレジャーが足りません",
)
_AP_SHORTAGE_KEYWORDS = (
    "APが不足",
    "AP回復",
    "行動力が不足",
    "スタミナが不足",
    "APが足りません",
)
_ACTIVE_HOST_CONFLICT_KEYWORDS = (
    "発生中のマルチバトル",
    "未確認のバトル",
    "進行中のマルチバトル",
    "既にマルチバトル",
    "自発中のマルチバトル",
)
_RAID_ENDED_KEYWORDS = (
    "このバトルは終了しました",
    "すでに終了",
    "終了しています",
    "終了している",
    "バトルは既に終了",
    "討伐されました",
    "タイムアップ",
    "制限時間",
    "バトルに敗北",
    "討伐失敗",
    "クエストに失敗",
)
_WAIT_POPUP_KEYWORDS = (
    "ターン処理待機",
    "処理待機中",
)
_EVENT_ENDED_KEYWORDS = (
    "このイベントは終了",
    "イベントは終了",
    "開催期間が終了",
    "開催期間は終了",
    "イベントの開催期間",
)
_PERIOD_CLOSED_KEYWORDS = (
    "開催期間外",
    "対象期間外",
    "挑戦期間外",
    "インターバル中",
    "集計中",
    "結果集計中",
    "現在は挑戦できません",
)


def current_gbf_day(now_utc: datetime | None = None) -> str:
    """返回当前所属的 GBF 游戏日（北京时间 04:00 / JST 05:00 切日）。"""
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(_BJ_TZ)
    if dt.hour < 4:
        dt = dt - timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def _extract_supporter_qid(hash_str: str) -> str:
    h = str(hash_str or "").strip()
    if not h or "supporter_raid" in h.lower():
        return ""
    m = _SUPPORTER_QID_RE.search(h) or _SUPPORTER_STR_QID_RE.search(h)
    return m.group(1) if m else ""


def _extract_raid_id(hash_str: str) -> str:
    m = _RAID_ID_RE.search(str(hash_str or ""))
    return m.group(1) if m else ""


class AutoHostModule:
    SUPPORTER_POPUP_COOLDOWN_S = 1.8
    WIPE_CHAR0_CONFIRM_S = 4.0
    VERIFY_TIMEOUT_S = 15.0
    VERIFY_CLEAN_STABLE_S = 0.55
    REVISIT_SETTLE_DELAY_S = 2.0
    REVISIT_REDIRECT_CONFIRM_S = 1.5
    REVISIT_TIMEOUT_S = 18.0
    JAM_UNLIMITED_MAX_RUNS = 15
    JAM_UNLIMITED_MAX_SEC = 180.0

    def __init__(
        self,
        state_path: str | Path,
        session: GbfSession,
        network: NetworkBus,
        navigator: Navigator,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        superkey: SuperKeyModule,
        tracker: BattleTracker,
        raid_db: RaidCatalog,
        *,
        is_loop_locked: Callable[[], bool] | None = None,
        now_utc_fn: Callable[[], datetime] | None = None,
        loop: LoopModule | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.session = session
        self.network = network
        self.navigator = navigator
        self.config = config
        self.log = logger
        self.captcha = captcha
        self.superkey = superkey
        self.tracker = tracker
        self.raid_db = raid_db
        self._is_loop_locked = is_loop_locked or (lambda: False)
        self._now_utc_fn = now_utc_fn or (lambda: datetime.now(timezone.utc))
        self._loop = loop

        self._lock = threading.RLock()
        self._state_day: str = current_gbf_day(self._now_utc_fn())
        self._progress: dict[str, dict[str, Any]] = {}
        self._settled_raids_today: set[str] = set()
        self._state_version: int = 0

        # 运行态状态机
        self.run_mode: str = ""          # "" | "queue" | "single" | "jam"
        self.phase: str = "idle"         # "idle" | "navigating" | "supporter" | "battle" | "revisit" | "settling" | "between" | "paused"
        self.active_quest_id: str = ""
        self.active_raid_id: str = ""
        self.active_host_url: str = ""
        self.single_target_qid: str = ""
        self.status_text: str = "待机中"
        self.last_pause_reason: str = ""
        self._phase_entered_at: float = 0.0
        self._battle_entered_at: float = 0.0
        self._last_popup_act_at: float = 0.0
        self._wait_retries: int = 0
        self._nav_bounce_retries: int = 0
        self._wiped_since: float | None = None
        self._settling_raid_id: str = ""
        self._settle_wait_ev = threading.Event()
        self._settle_gen: int = 0
        self._run_gen: int = 0
        self._battle_seq: int = 0
        self._completed_battle_seq: int = -1

        # 自动放野状态
        self._backup_sent_raids: set[str] = set()
        self._backup_running: bool = False
        self._backup_last_try_at: float = 0.0

        # 河道插播团灭后的待回访/待结算场次（GBF 同时间仅允许 1 个进行中自发，不可跳过开下一本）
        self._wiped_jam_quest_id: str = ""
        self._wiped_jam_raid_id: str = ""
        self._revisiting_wiped_jam: bool = False
        self._revisit_backup_attempted: bool = False
        self._revisit_assist_disallowed: bool = False
        self._revisit_raid_seen_at: float = 0.0

        # 河道堵车无限自发插播联动（精准等待至少释放 1 个真实参战坑位后再回河道）
        self._check_river_slot_freed: Callable[[], tuple[bool, str]] | None = None
        self._wake_autocollect: Callable[[str], None] | None = None
        self._jam_session_runs: int = 0
        self._jam_session_started_at: float = 0.0

        # 保存进入自动自发前的 SuperKey 状态（含定时倒计时暂停标记）
        self._saved_sk_state: dict[str, Any] | None = None
        self._timer_expired_stop: bool = False
        self._paused_run_mode: str = ""
        self._paused_quest_id: str = ""
        self._paused_raid_id: str = ""

        # 试跳验证状态
        self._verifying_qid: str = ""
        self._verifying_hash: str = ""
        self._verifying_deadline: float = 0.0
        self._verifying_clean_since: float | None = None
        self.verify_feedback: str = ""
        self.verify_feedback_ok: bool = True

        # 被动追踪用户手动自发进入的战斗（supporter -> raid_multi）
        self._pending_manual_qid: str = ""
        self._pending_manual_at: float = 0.0
        self._manual_hosted_raids: dict[str, str] = {}  # raid_id -> quest_id

        self.stats = {
            "completed": 0,
            "jam_triggers": 0,
            "backups": 0,
            "skipped": 0,
            "pauses": 0,
        }

        self._load_state()
        self.session.add_hash_listener(self._on_hash_changed)
        self.network.subscribe_battle_start(self._on_battle_start)
        self.network.subscribe_battle_action(self._on_battle_action)
        self.network.subscribe_api_json(self._on_api_json)
        self.network.subscribe_result_index_200(self._on_result_index_200)

    # ---------------- properties ----------------

    @property
    def is_active(self) -> bool:
        with self._lock:
            return bool(self.run_mode and self.phase not in ("idle", "paused"))

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self.phase == "paused"

    def is_holding_battle(self, hash_str: str = "") -> bool:
        """运行中，或因团灭/异常暂停且主战页仍停留在被暂停的自发场次时，阻止 AutoJoin 抢占接管。"""
        with self._lock:
            if self.run_mode and self.phase not in ("idle", "paused"):
                return True
            if self.phase == "paused" and self._paused_raid_id:
                cur_rid = _extract_raid_id(hash_str or self.session.current_hash or "")
                if cur_rid and cur_rid == self._paused_raid_id:
                    return True
            return False

    @property
    def state_version(self) -> int:
        with self._lock:
            return self._state_version

    @property
    def is_verifying(self) -> bool:
        with self._lock:
            return bool(self._verifying_qid)

    @property
    def is_waiting_river_slot(self) -> bool:
        """无限自发正在河道堵车插播中（供后台收菜自动切入 ~5s 加速查菜频率）。"""
        with self._lock:
            if not (self.run_mode == "jam" and self.phase not in ("idle", "paused")):
                return False
            qid = self.active_quest_id
        if not qid:
            return False
        item = self.get_item(qid)
        return bool(item and item.get("unlimited", False))

    def set_river_slot_hooks(
        self,
        *,
        check_river_slot_freed: Callable[[], tuple[bool, str]] | None = None,
        wake_autocollect: Callable[[str], None] | None = None,
    ) -> None:
        if check_river_slot_freed is not None:
            self._check_river_slot_freed = check_river_slot_freed
        if wake_autocollect is not None:
            self._wake_autocollect = wake_autocollect

    @property
    def inherit_sk_timer(self) -> bool:
        return bool(self.config.get("autohost_inherit_sk_timer", False))

    @property
    def assist_url(self) -> str:
        return f"{self.session.origin}/#quest/assist"

    # ---------------- persistence & GBF daily reset ----------------

    def _bump_version_unlocked(self) -> None:
        self._state_version += 1

    def _ensure_day_unlocked(self) -> bool:
        today = current_gbf_day(self._now_utc_fn())
        if today != self._state_day:
            self._state_day = today
            self._progress.clear()
            self._settled_raids_today.clear()
            self._manual_hosted_raids.clear()
            self._wiped_jam_quest_id = ""
            self._wiped_jam_raid_id = ""
            self._bump_version_unlocked()
            self._save_state_unlocked()
            self.log.info("AutoHost", f"GBF 游戏日已切换至 {today}（04:00 重置），今日自发进度已清零")
            return True
        return False

    def _load_state(self) -> None:
        today = current_gbf_day(self._now_utc_fn())
        with self._lock:
            self._state_day = today
            self._progress = {}
            self._settled_raids_today = set()
            if not self.state_path.exists():
                return
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    return
                if str(raw.get("day") or "") != today:
                    self._save_state_unlocked()
                    return
                prog = raw.get("progress")
                if isinstance(prog, dict):
                    for qid, rec in prog.items():
                        if not isinstance(rec, dict):
                            continue
                        sqid = str(qid).strip()
                        if not sqid:
                            continue
                        st = str(rec.get("status") or "pending").strip()
                        if st not in ("pending", "done", "skipped"):
                            st = "pending"
                        rids = [str(x).strip() for x in (rec.get("settled_raid_ids") or []) if str(x).strip()]
                        self._progress[sqid] = {
                            "done": max(0, int(rec.get("done", 0) or 0)),
                            "status": st,
                            "reason": str(rec.get("reason") or "").strip(),
                            "settled_raid_ids": rids[-20:],
                        }
                        self._settled_raids_today.update(rids)
            except Exception as exc:  # noqa: BLE001
                self.log.warn("AutoHost", f"读取今日自发进度失败，已重置: {exc}")
                self._progress.clear()
                self._settled_raids_today.clear()

    def _save_state_unlocked(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "day": self._state_day,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "progress": self._progress,
            }
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError as exc:
            self.log.warn("AutoHost", f"保存今日自发进度失败: {exc}")

    def _get_prog_unlocked(self, quest_id: str) -> dict[str, Any]:
        self._ensure_day_unlocked()
        rec = self._progress.get(quest_id)
        if rec is None:
            rec = {"done": 0, "status": "pending", "reason": "", "settled_raid_ids": []}
            self._progress[quest_id] = rec
        return rec

    # ---------------- list & host URL helpers ----------------

    def get_items(self) -> list[dict[str, Any]]:
        return list(self.config.get("autohost_items", []) or [])

    def get_item(self, quest_id: str) -> dict[str, Any] | None:
        qid = str(quest_id or "").strip()
        for it in self.get_items():
            if str(it.get("questId") or "") == qid:
                return it
        return None

    def is_in_list(self, quest_id: str) -> bool:
        return self.get_item(quest_id) is not None

    @staticmethod
    def _reorder_unlimited_to_tail(
        items: list[dict[str, Any]],
        *,
        moved_qid: str = "",
    ) -> list[dict[str, Any]]:
        """将开启无限的副本默认排到队列末尾（保持有限与无限组各自的相对顺序；刚变更的项置于目标组末尾）。"""
        limited: list[dict[str, Any]] = []
        unlimited: list[dict[str, Any]] = []
        moved_item: dict[str, Any] | None = None
        for it in items:
            if moved_qid and str(it.get("questId") or "") == moved_qid:
                moved_item = it
                continue
            if bool(it.get("unlimited", False)):
                unlimited.append(it)
            else:
                limited.append(it)
        if moved_item is not None:
            if bool(moved_item.get("unlimited", False)):
                unlimited.append(moved_item)
            else:
                limited.append(moved_item)
        return limited + unlimited

    def add_item(self, quest_id: str, *, name: str = "", unlimited: bool = False) -> bool:
        qid = str(quest_id or "").strip()
        if not qid:
            return False
        items = self.get_items()
        if any(str(x.get("questId") or "") == qid for x in items):
            return False
        entry = self.raid_db.get(qid)
        title = str(name or "").strip() or (entry.display_title if entry else f"副本 #{qid}")
        default_target = 1
        if entry is not None and int(getattr(entry, "daily_host_limit", 0) or 0) > 0:
            default_target = max(1, int(entry.daily_host_limit))
        items.append({
            "questId": qid,
            "name": title,
            "enabled": True,
            "targetCount": default_target,
            "unlimited": bool(unlimited),
            "skMode": "full",
            "autoBackup": False,
            "backupTurn": 0,
            "backupHonor": 0,
            "hostUrl": "",
        })
        items = self._reorder_unlimited_to_tail(items, moved_qid=qid)
        self.config.set("autohost_items", items)
        with self._lock:
            self._bump_version_unlocked()
        self.log.info("AutoHost", f"已添加至自发清单：{title} (#{qid})")
        return True

    def add_item_by_url(
        self,
        raw_url: str,
        *,
        name: str = "",
        target_count: int = 1,
        unlimited: bool = False,
        sk_mode: str = "full",
    ) -> tuple[bool, str, str]:
        """直接粘贴完整选召页 URL 或 #quest/supporter/... 添加/更新自发副本（不依赖副本库事先收录）。"""
        norm = normalize_host_hash(raw_url)
        if not norm:
            return (
                False,
                "链接格式无效，请粘贴完整选召页链接（如 https://game.granbluefantasy.jp/#quest/supporter/800011/22）。",
                "",
            )
        qid = _extract_supporter_qid(norm)
        if not qid:
            return False, "无法从链接中解析出 questId，请检查选召页链接格式。", ""

        mode = sk_mode if sk_mode in ("full", "attack") else "full"
        t_cnt = max(1, int(target_count or 1))
        custom_name = str(name or "").strip()

        # 写入/补建副本库记录并标为已验证（/5 与 /22 特殊本由 set_host_url 自动归入「Extra / 特殊本」）
        entry = self.raid_db.set_host_url(qid, norm, source="manual", verified=True, lock_field=True)
        if entry is not None and custom_name and not entry.note and not entry.chapter_name:
            self.raid_db.update_user_fields(qid, note=custom_name)
            entry = self.raid_db.get(qid)

        entry_real_title = (entry.chapter_name or entry.primary_boss_name) if entry is not None else ""
        title = custom_name or entry_real_title or f"副本 #{qid}"

        existing = self.get_item(qid)
        if existing is not None:
            patch: dict[str, Any] = {
                "hostUrl": norm,
                "skMode": mode,
                "targetCount": t_cnt,
                "unlimited": bool(unlimited),
            }
            if custom_name:
                patch["name"] = custom_name
            self.update_item(qid, patch)
            self.log.info("AutoHost", f"通过链接更新自发副本：{title} (#{qid}) → {norm}")
            return True, f"副本 #{qid} 已在清单中，已同步更新自发链接与配置。", qid

        items = self.get_items()
        items.append({
            "questId": qid,
            "name": title,
            "enabled": True,
            "targetCount": t_cnt,
            "unlimited": bool(unlimited),
            "skMode": mode,
            "autoBackup": False,
            "backupTurn": 0,
            "backupHonor": 0,
            "hostUrl": norm,
        })
        items = self._reorder_unlimited_to_tail(items, moved_qid=qid)
        self.config.set("autohost_items", items)
        with self._lock:
            self._bump_version_unlocked()
        self.log.info("AutoHost", f"已通过链接添加至自发清单：{title} (#{qid}) → {norm}")
        return True, f"已添加至自发清单：{title} (#{qid})", qid

    def remove_item(self, quest_id: str) -> bool:
        qid = str(quest_id or "").strip()
        items = self.get_items()
        new_items = [x for x in items if str(x.get("questId") or "") != qid]
        if len(new_items) == len(items):
            return False
        self.config.set("autohost_items", new_items)
        with self._lock:
            self._bump_version_unlocked()
        self.log.info("AutoHost", f"已从自发清单移除：#{qid}")
        return True

    def purge_expired_event_items(self, *, now_utc: datetime | None = None) -> list[dict[str, str]]:
        """自动移除已结束限时活动的自发副本（绝不动常驻多人本 / Extra / 未分类，且不打断进行中战斗）。"""
        items = self.get_items()
        if not items:
            return []
        with self._lock:
            busy_qid = self.active_quest_id if (self.is_active and self.phase == "battle") else ""
        kept: list[dict[str, Any]] = []
        removed: list[dict[str, str]] = []
        for it in items:
            qid = str(it.get("questId") or "").strip()
            if not qid or qid == busy_qid:
                kept.append(it)
                continue
            expired, reason = self.raid_db.is_quest_expired(qid, now_utc=now_utc)
            if expired:
                removed.append({
                    "questId": qid,
                    "name": str(it.get("name") or f"#{qid}"),
                    "reason": reason,
                })
                continue
            kept.append(it)
        if not removed:
            return []
        self.config.set("autohost_items", kept)
        with self._lock:
            self._ensure_day_unlocked()
            prog_changed = False
            for r in removed:
                if r["questId"] in self._progress:
                    self._progress.pop(r["questId"], None)
                    prog_changed = True
            if prog_changed:
                self._save_state_unlocked()
            self._bump_version_unlocked()
        for r in removed:
            self.log.info("AutoHost", f"已自动移出已结束活动副本：{r['name']} (#{r['questId']}，{r['reason']})")
        return removed

    def reconcile_daily_host_limits(
        self,
        *,
        only_quest_id: str = "",
        override_limits: dict[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """检查自动自发清单与当前游戏每日自发上限：若活动结束/上限降低导致设定次数超限，自动调回当前上限并记日志。"""
        items = self.get_items()
        if not items:
            return []
        target_qid = str(only_quest_id or "").strip()
        ov_map = override_limits or {}
        adjusted: list[dict[str, Any]] = []
        changed = False
        for it in items:
            qid = str(it.get("questId") or "").strip()
            if not qid:
                continue
            if target_qid and qid != target_qid:
                continue
            if bool(it.get("unlimited", False)):
                continue
            live_lim = int(ov_map.get(qid, 0) or 0)
            entry = self.raid_db.get(qid)
            if live_lim <= 0 and entry is not None:
                live_lim = int(getattr(entry, "daily_host_limit", 0) or 0)
            if live_lim <= 0:
                continue
            cur_target = max(1, int(it.get("targetCount", 1) or 1))
            if cur_target > live_lim:
                it["targetCount"] = live_lim
                changed = True
                display_name = (
                    (entry.chapter_name or entry.primary_boss_name) if entry is not None else ""
                ) or str(it.get("name") or f"#{qid}")
                adjusted.append({
                    "questId": qid,
                    "name": display_name,
                    "oldTarget": cur_target,
                    "newTarget": live_lim,
                    "defaultLimit": int(getattr(entry, "default_daily_host_limit", 0) or 0) if entry is not None else 0,
                })
        if not changed:
            return []
        self.config.set("autohost_items", items)
        with self._lock:
            self._ensure_day_unlocked()
            prog_changed = False
            for r in adjusted:
                rec = self._progress.get(r["questId"])
                if rec is None:
                    continue
                done_now = int(rec.get("done", 0) or 0)
                if done_now >= r["newTarget"] and rec.get("status") != "done":
                    rec["status"] = "done"
                    rec["reason"] = f"已达目标次数 {done_now}/{r['newTarget']}"
                    prog_changed = True
            if prog_changed:
                self._save_state_unlocked()
            self._bump_version_unlocked()
        for r in adjusted:
            self.log.info(
                "AutoHost",
                f"检测到每日自发上限降至 {r['newTarget']} 次，已自动将 [{r['name']}] (#{r['questId']}) "
                f"目标次数从 {r['oldTarget']} 次调回 {r['newTarget']} 次",
            )
        return adjusted

    def update_item(self, quest_id: str, patch: dict[str, Any]) -> bool:
        qid = str(quest_id or "").strip()
        items = self.get_items()
        changed = False
        new_target: int | None = None
        unlimited_changed = False
        target_item: dict[str, Any] | None = None
        for it in items:
            if str(it.get("questId") or "") == qid:
                target_item = it
                prev_unlimited = bool(it.get("unlimited", False))
                for k in ("name", "enabled", "targetCount", "unlimited", "skMode", "autoBackup", "backupTurn", "backupHonor", "hostUrl"):
                    if k in patch:
                        val = patch[k]
                        if k == "targetCount":
                            try:
                                val = max(1, int(float(val or 1)))
                            except (TypeError, ValueError):
                                val = 1
                            new_target = val
                        elif k == "unlimited":
                            val = bool(val)
                            if val != prev_unlimited:
                                unlimited_changed = True
                        it[k] = val
                        changed = True
                break
        if not changed:
            return False
        if unlimited_changed:
            items = self._reorder_unlimited_to_tail(items, moved_qid=qid)
        self.config.set("autohost_items", items)
        with self._lock:
            if (new_target is not None or unlimited_changed) and target_item is not None:
                self._ensure_day_unlocked()
                rec = self._progress.get(qid)
                if rec is not None:
                    is_unlim = bool(target_item.get("unlimited", False))
                    eff_target = max(1, int(target_item.get("targetCount", 1) or 1))
                    done_now = int(rec.get("done", 0))
                    if is_unlim:
                        if rec.get("status") == "done" and (
                            "目标次数" in str(rec.get("reason") or "") or not str(rec.get("reason") or "")
                        ):
                            rec["status"] = "pending"
                            rec["reason"] = ""
                            self._save_state_unlocked()
                    elif done_now >= eff_target:
                        rec["status"] = "done"
                        rec["reason"] = f"已达目标次数 {done_now}/{eff_target}"
                        self._save_state_unlocked()
                    elif rec.get("status") == "done" and (
                        "目标次数" in str(rec.get("reason") or "") or not str(rec.get("reason") or "")
                    ):
                        rec["status"] = "pending"
                        rec["reason"] = ""
                        self._save_state_unlocked()
            self._bump_version_unlocked()
        return True

    def move_item(self, quest_id: str, delta: int) -> bool:
        qid = str(quest_id or "").strip()
        items = self.get_items()
        idx = next((i for i, x in enumerate(items) if str(x.get("questId") or "") == qid), -1)
        if idx < 0:
            return False
        new_idx = idx + int(delta)
        if new_idx < 0 or new_idx >= len(items) or new_idx == idx:
            return False
        items[idx], items[new_idx] = items[new_idx], items[idx]
        self.config.set("autohost_items", items)
        with self._lock:
            self._bump_version_unlocked()
        return True

    def get_effective_host_info(self, quest_id: str) -> tuple[str, bool, str]:
        """返回 (normalized_host_hash, verified, source)。"""
        qid = str(quest_id or "").strip()
        item = self.get_item(qid)
        item_url = normalize_host_hash(item.get("hostUrl") if item else "")
        if item_url:
            return item_url, True, "manual"
        entry = self.raid_db.get(qid)
        if entry is not None and entry.host_url:
            norm = normalize_host_hash(entry.host_url)
            if norm:
                return norm, bool(entry.host_url_verified), str(entry.host_url_source or "")
        return "", False, ""

    def get_item_progress(self, quest_id: str) -> dict[str, Any]:
        with self._lock:
            self._ensure_day_unlocked()
            rec = self._progress.get(str(quest_id or "").strip())
            if rec is None:
                return {"done": 0, "status": "pending", "reason": "", "settled_raid_ids": []}
            return {
                "done": int(rec.get("done", 0)),
                "status": str(rec.get("status", "pending")),
                "reason": str(rec.get("reason", "")),
                "settled_raid_ids": list(rec.get("settled_raid_ids") or []),
            }

    def is_item_completed_today(self, item: dict[str, Any]) -> bool:
        qid = str(item.get("questId") or "").strip()
        prog = self.get_item_progress(qid)
        if prog["status"] == "done":
            return True
        if bool(item.get("unlimited", False)):
            return False
        target = max(1, int(item.get("targetCount", 1) or 1))
        if prog["done"] >= target:
            return True
        return False

    def is_item_eligible(self, item: dict[str, Any]) -> bool:
        if not bool(item.get("enabled", True)):
            return False
        qid = str(item.get("questId") or "").strip()
        if not qid:
            return False
        expired, _reason = self.raid_db.is_quest_expired(qid)
        if expired:
            return False
        host_hash, verified, _src = self.get_effective_host_info(qid)
        if not host_hash or not verified:
            return False
        prog = self.get_item_progress(qid)
        if prog["status"] in ("done", "skipped"):
            return False
        if not bool(item.get("unlimited", False)):
            target = max(1, int(item.get("targetCount", 1) or 1))
            if prog["done"] >= target:
                return False
        return True

    def next_eligible_item(
        self,
        *,
        only_quest_id: str = "",
    ) -> dict[str, Any] | None:
        items = self.get_items()
        if only_quest_id:
            for it in items:
                if str(it.get("questId") or "") == only_quest_id and self.is_item_eligible(it):
                    return it
            return None
        for it in items:
            if self.is_item_eligible(it):
                return it
        return None

    def has_eligible_tasks(self) -> bool:
        return self.next_eligible_item() is not None

    def adjust_done_count(self, quest_id: str, delta: int) -> dict[str, Any]:
        qid = str(quest_id or "").strip()
        item = self.get_item(qid)
        is_unlim = bool(item.get("unlimited", False)) if item else False
        target = max(1, int(item.get("targetCount", 1) or 1)) if item else 0
        with self._lock:
            rec = self._get_prog_unlocked(qid)
            new_done = max(0, int(rec.get("done", 0)) + int(delta))
            rec["done"] = new_done
            if not is_unlim and target > 0 and new_done >= target:
                rec["status"] = "done"
                rec["reason"] = "已达目标次数"
            elif rec["status"] in ("done", "skipped") and delta < 0:
                rec["status"] = "pending"
                rec["reason"] = ""
            self._bump_version_unlocked()
            self._save_state_unlocked()
            return dict(rec)

    def set_item_status(self, quest_id: str, status: str, reason: str = "") -> None:
        qid = str(quest_id or "").strip()
        if status not in ("pending", "done", "skipped"):
            return
        with self._lock:
            rec = self._get_prog_unlocked(qid)
            rec["status"] = status
            rec["reason"] = str(reason or "").strip()
            self._bump_version_unlocked()
            self._save_state_unlocked()

    def reset_today_progress(self, quest_id: str = "") -> None:
        with self._lock:
            self._ensure_day_unlocked()
            if quest_id:
                rec = self._progress.pop(quest_id, None)
                if rec:
                    for rid in rec.get("settled_raid_ids") or []:
                        self._settled_raids_today.discard(rid)
                if self._wiped_jam_quest_id == quest_id:
                    self._wiped_jam_quest_id = ""
                    self._wiped_jam_raid_id = ""
            else:
                self._progress.clear()
                self._settled_raids_today.clear()
                self._wiped_jam_quest_id = ""
                self._wiped_jam_raid_id = ""
            self._bump_version_unlocked()
            self._save_state_unlocked()
        self.log.info("AutoHost", f"已重置今日自发进度（{quest_id or '全部副本'}）")

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_day_unlocked()
            day = self._state_day
        items = self.get_items()
        enabled_items = [x for x in items if bool(x.get("enabled", True))]
        done_quests = 0
        skipped_quests = 0
        unverified_quests = 0
        eligible_quests = 0
        total_runs = 0
        for it in enabled_items:
            qid = str(it.get("questId") or "")
            prog = self.get_item_progress(qid)
            total_runs += int(prog["done"])
            _, verified, _ = self.get_effective_host_info(qid)
            if self.is_item_completed_today(it):
                done_quests += 1
            elif prog["status"] == "skipped":
                skipped_quests += 1
            elif not verified:
                unverified_quests += 1
            else:
                eligible_quests += 1
        return {
            "day": day,
            "total_enabled": len(enabled_items),
            "done_quests": done_quests,
            "skipped_quests": skipped_quests,
            "unverified_quests": unverified_quests,
            "eligible_quests": eligible_quests,
            "total_runs": total_runs,
            "active": self.is_active,
            "paused": self.is_paused,
            "run_mode": self.run_mode,
            "paused_run_mode": self._paused_run_mode,
            "paused_quest_id": self._paused_quest_id,
            "paused_raid_id": self._paused_raid_id,
            "wiped_jam_quest_id": self._wiped_jam_quest_id,
            "wiped_jam_raid_id": self._wiped_jam_raid_id,
            "phase": self.phase,
            "active_quest_id": self.active_quest_id,
            "active_raid_id": self.active_raid_id,
            "status_text": self.status_text,
            "last_pause_reason": self.last_pause_reason,
        }

    # ---------------- Wiki lookup & test-jump verification ----------------

    def lookup_wiki_host_url(self, quest_id: str) -> dict[str, Any]:
        """按需查询 gbf.wiki 获取候选自发链接，写入副本库并标为 wiki_unverified（待核对）。"""
        qid = str(quest_id or "").strip()
        entry = self.raid_db.get(qid)
        item = self.get_item(qid)
        cname = (entry.chapter_name if entry else "") or (item.get("name", "") if item else "")
        bname = entry.primary_boss_name if entry else ""
        aliases = list(entry.aliases) if entry else []
        proxy = str(self.config.get("tg_proxy", "") or "").strip()

        res = lookup_host_url_from_gbf_wiki(
            qid,
            chapter_name=cname,
            boss_name=bname,
            aliases=aliases,
            proxy=proxy,
            timeout=10.0,
        )
        if res.get("ok") and res.get("host_url"):
            self.raid_db.set_host_url(
                qid,
                res["host_url"],
                source="wiki_unverified",
                verified=False,
                lock_field=False,
            )
            with self._lock:
                self._bump_version_unlocked()
            self.log.info("AutoHost", f"Wiki 预填 #{qid} → {res['host_url']}（待游戏内试跳核对）")
        else:
            self.log.warn("AutoHost", f"Wiki 查询 #{qid} 失败：{res.get('message', '')}")
        return res

    def jump_to_host_url(self, quest_id: str) -> tuple[bool, str]:
        """点击自发副本名称直接跳转至选召页（未验证候选链接同步走试跳验证流程）。"""
        qid = str(quest_id or "").strip()
        host_hash, verified, _src = self.get_effective_host_info(qid)
        if not host_hash:
            return False, "该副本尚未配置自发链接，请先点「查Wiki」或在游戏中打开一次选召页"
        if not verified:
            return self.start_verify_host_url(qid)
        if self.captcha.is_active:
            return False, "当前处于画像認証冻结状态"
        if not self.session.connected:
            return False, "未连接到 Chrome 主战标签页"

        entry = self.raid_db.get(qid)
        item = self.get_item(qid)
        title = (
            (entry.chapter_name or entry.primary_boss_name) if entry else ""
        ) or (str(item.get("name") or "") if item else "") or f"#{qid}"
        target_url = f"{self.session.origin}/{host_hash}"
        self.log.info("AutoHost", f"直跳自发选召页 [{title}] → {target_url}")
        ok = self.navigator.jump_now(target_url, reason=f"AutoHost:直跳:{qid}")
        if not ok:
            return False, f"跳转失败，请检查 Chrome 连接"
        return True, f"已跳转：{title}"

    def start_verify_host_url(self, quest_id: str) -> tuple[bool, str]:
        """跳转游戏主标签页至候选自发链接，等待无报错选召页加载后自动转正为已验证。"""
        qid = str(quest_id or "").strip()
        host_hash, _verified, _src = self.get_effective_host_info(qid)
        if not host_hash:
            return False, "该副本尚未配置自发链接（可先在游戏点进一次或点击「查Wiki」）"
        if self.is_active:
            return False, "自动自发正在运行，请先停止后再试跳验证"
        if not self.session.connected:
            return False, "未连接到 Chrome 主战标签页"

        target_url = f"{self.session.origin}/{host_hash}"
        with self._lock:
            self._verifying_qid = qid
            self._verifying_hash = host_hash
            self._verifying_deadline = time.monotonic() + self.VERIFY_TIMEOUT_S
            self._verifying_clean_since = None
            self.verify_feedback = f"正在跳转验证 #{qid} ({host_hash})…"
            self.verify_feedback_ok = True
            self._bump_version_unlocked()

        self.log.info("AutoHost", f"试跳验证 #{qid} → {target_url}")
        ok = self.navigator.jump_now(target_url, reason=f"AutoHost:试跳验证:{qid}")
        if not ok:
            with self._lock:
                self._verifying_qid = ""
                self.verify_feedback = f"试跳 #{qid} 导航失败，请检查 Chrome 连接"
                self.verify_feedback_ok = False
                self._bump_version_unlocked()
            return False, self.verify_feedback
        return True, self.verify_feedback

    def _tick_verification(self, info: dict) -> None:
        with self._lock:
            qid = self._verifying_qid
            deadline = self._verifying_deadline
            expected_h = self._verifying_hash
        if not qid:
            return

        now = time.monotonic()
        if now >= deadline:
            with self._lock:
                self._verifying_qid = ""
                self._verifying_clean_since = None
                self.verify_feedback = f"验证 #{qid} 超时：未加载到有效选召页，请核对链接"
                self.verify_feedback_ok = False
                self._bump_version_unlocked()
            self.log.warn("AutoHost", self.verify_feedback)
            return

        page = str(info.get("page", "other"))
        cur_hash = str(info.get("hash", "") or "")
        popup = str(info.get("popupHeader", "") or "")
        body = str(info.get("popupBody", "") or "")
        combined = f"{popup} {body}"

        if page == "supporter" and _extract_supporter_qid(cur_hash) == qid:
            if popup:
                if any(kw in combined for kw in _LIMIT_REACHED_KEYWORDS):
                    self.raid_db.set_host_url(qid, cur_hash or expected_h, source="game_verified", verified=True)
                    self.set_item_status(qid, "done", "试跳确认今日次数已满")
                    with self._lock:
                        self._verifying_qid = ""
                        self._verifying_clean_since = None
                        self.verify_feedback = f"#{qid} 链接已验证通过（今日自发次数已满，已标为已完成）"
                        self.verify_feedback_ok = True
                        self._bump_version_unlocked()
                    self.log.info("AutoHost", self.verify_feedback)
                    return
                if any(kw in combined for kw in _MAT_SHORTAGE_KEYWORDS):
                    self.raid_db.set_host_url(qid, cur_hash or expected_h, source="game_verified", verified=True)
                    with self._lock:
                        self._verifying_qid = ""
                        self._verifying_clean_since = None
                        self.verify_feedback = f"#{qid} 链接已验证通过（当前自发素材不足）"
                        self.verify_feedback_ok = True
                        self._bump_version_unlocked()
                    self.log.info("AutoHost", self.verify_feedback)
                    return
                with self._lock:
                    self._verifying_qid = ""
                    self._verifying_clean_since = None
                    self.verify_feedback = f"验证 #{qid} 失败：选召页出现弹窗「{popup}」{body[:50]}"
                    self.verify_feedback_ok = False
                    self._bump_version_unlocked()
                self.log.warn("AutoHost", self.verify_feedback)
                return

            has_ok = bool(info.get("ok"))
            with self._lock:
                if self._verifying_clean_since is None:
                    self._verifying_clean_since = now
                clean_elapsed = now - self._verifying_clean_since
            if has_ok or clean_elapsed >= self.VERIFY_CLEAN_STABLE_S:
                self.raid_db.set_host_url(qid, cur_hash or expected_h, source="game_verified", verified=True)
                with self._lock:
                    self._verifying_qid = ""
                    self._verifying_clean_since = None
                    self.verify_feedback = f"#{qid} 选召页实测无报错，链接已核对通过！"
                    self.verify_feedback_ok = True
                    self._bump_version_unlocked()
                self.log.info("AutoHost", self.verify_feedback)

    # ---------------- start / stop / jam-trigger lifecycle ----------------

    def _save_and_prepare_superkey(self, target_mode: str, *, reason: str) -> None:
        inherit = self.inherit_sk_timer
        with self._lock:
            if self._saved_sk_state is None:
                rem, already_paused = self.superkey.timer_remaining_s()
                timer_paused_by_us = False
                if rem is not None and not already_paused:
                    if not inherit:
                        self.superkey.pause_timer(reason)
                        timer_paused_by_us = True
                    else:
                        self.log.info(
                            "AutoHost",
                            f"已开启时长继承：SuperKey 倒计时继续走表（剩余 {int(max(0.0, rem) // 60):02d}:{int(max(0.0, rem) % 60):02d}）",
                        )
                self._saved_sk_state = {
                    "was_enabled": bool(self.superkey.enabled),
                    "prev_mode": str(self.superkey.mode or "attack"),
                    "timer_paused_by_us": timer_paused_by_us,
                }
        mode = "attack" if target_mode == "attack" else "full"
        if not self.superkey.enabled:
            self.superkey.start(mode)
        elif self.superkey.mode != mode:
            self.superkey.set_mode(mode)

    def _save_superkey_for_revisit(self, *, reason: str) -> None:
        """回访团灭未结自发房时冻结 SuperKey 倒计时（未开启时长继承时）并暂时停用常规战斗点击，避免误触 READY/选召页 OK。"""
        inherit = self.inherit_sk_timer
        with self._lock:
            if self._saved_sk_state is None:
                rem, already_paused = self.superkey.timer_remaining_s()
                timer_paused_by_us = False
                if rem is not None and not already_paused:
                    if not inherit:
                        self.superkey.pause_timer(reason)
                        timer_paused_by_us = True
                self._saved_sk_state = {
                    "was_enabled": bool(self.superkey.enabled),
                    "prev_mode": str(self.superkey.mode or "attack"),
                    "timer_paused_by_us": timer_paused_by_us,
                }
        if self.superkey.enabled:
            self.superkey.stop(reason)

    def handle_sk_timer_expired(self, reason: str = "定时到") -> tuple[bool, bool]:
        """时长继承开启后 SuperKey 倒计时归零的协调入口。

        返回 (是否由自动自发接管处理, 是否已立即停止)：
          - 若当前正在自发战斗中（或刚点选召页 OK 进战），保持 SuperKey 本场收尾并标记 _timer_expired_stop，
            本场结束后立即停止自发与 SuperKey（不再续打无限/队列自发，也不跳回河道）；
          - 若尚未进战（跳转/选召/场间/回访/结算等阶段），立即停止自发与 SuperKey。
        """
        with self._lock:
            if not self.is_active:
                return False, False
            cur_phase = self.phase

        if cur_phase in ("battle", "supporter") and self.superkey.enabled:
            stopped_now = self.superkey.request_graceful_stop(reason)
            if not stopped_now:
                with self._lock:
                    self._timer_expired_stop = True
                    self.status_text = "定时到 · 等待本场自发结束"
                    self._bump_version_unlocked()
                self.log.info(
                    "AutoHost",
                    f"SuperKey {reason}（时长继承）→ 等待当前自发战斗结束后停止（不再续打或回河道）",
                )
                return True, False

        self.stop(f"SuperKey {reason}", restore_superkey=False, cancel_nav=True)
        if self.superkey.enabled:
            self.superkey.stop(reason)
        return True, True

    def _restore_superkey_after_run(self, *, stop_only: bool = False, reason: str = "") -> None:
        with self._lock:
            saved = self._saved_sk_state
            self._saved_sk_state = None
        if stop_only:
            if self.superkey.enabled:
                self.superkey.stop(reason or "自动自发暂停")
            return
        if saved is None:
            if self.superkey.enabled:
                self.superkey.stop(reason or "自动自发完成")
            return

        was_enabled = bool(saved.get("was_enabled", False))
        prev_mode = str(saved.get("prev_mode") or "attack")
        timer_paused = bool(saved.get("timer_paused_by_us", False))

        if was_enabled:
            if not self.superkey.enabled or self.superkey.mode != prev_mode:
                self.superkey.start(prev_mode)
            if timer_paused:
                self.superkey.resume_timer(reason or "自动自发结束")
        else:
            if self.superkey.enabled:
                self.superkey.stop(reason or "自动自发完成")
            if timer_paused:
                self.superkey.clear_timer()

    def start_queue(self, *, only_quest_id: str = "") -> tuple[bool, str]:
        """手动启动自动自发（全部剩余任务，或指定单个副本的剩余次数）。"""
        if self._is_loop_locked():
            return False, "周回助手已锁定目标副本，请先关闭周回后再启动自动自发"
        if self.captcha.is_active:
            return False, "当前处于画像認証冻结状态"
        item = self.next_eligible_item(only_quest_id=only_quest_id)
        if item is None:
            if only_quest_id:
                return False, "该副本今日已完成/已跳过，或链接尚未验证通过"
            return False, "今日自发清单中暂无可执行的已验证未完成副本"

        mode = "single" if only_quest_id else "queue"
        self._begin_run(mode=mode, item=item, only_quest_id=only_quest_id)
        return True, f"已开始自动自发：{item.get('name') or item.get('questId')}"

    def resume_paused(self) -> tuple[bool, str]:
        """从暂停态恢复自动自发：保留原模式（河道插播 jam 打完本场即回河道并恢复倒计时），且若已手动进战则直接原地接管不跳离。"""
        if self._is_loop_locked():
            return False, "周回助手已锁定目标副本，请先关闭周回后再继续自动自发"
        if self.captcha.is_active:
            return False, "当前处于画像認証冻结状态"
        with self._lock:
            if self.phase != "paused":
                return self.start_queue()
            pmode = self._paused_run_mode or "queue"
            pqid = self._paused_quest_id
            prid = self._paused_raid_id
            prev_single = self.single_target_qid

        cur_hash = str(self.session.current_hash or "").strip()
        cur_rid = _extract_raid_id(cur_hash)

        # 1. 若用户已手动修复并进入该自发战斗（或原本在战斗中团灭后人手救起），直接原地接管战斗，绝不跳回选召页！
        in_same_battle = False
        if cur_rid and "#raid" in cur_hash and "#result" not in cur_hash:
            if prid and cur_rid == prid:
                in_same_battle = True
            elif pqid:
                st = self.tracker.get_raid(cur_rid)
                if (st is not None and str(st.quest_id or "") == pqid) or self._manual_hosted_raids.get(cur_rid) == pqid:
                    in_same_battle = True
        if in_same_battle and pqid:
            item = self.get_item(pqid)
            sk_mode = str(item.get("skMode") or "full") if item else "full"
            label = (item.get("name") if item else "") or f"#{pqid}"
            now = time.monotonic()
            with self._lock:
                self._run_gen += 1
                my_run_gen = self._run_gen
                self._battle_seq += 1
                my_seq = self._battle_seq
                self.run_mode = pmode
                self.single_target_qid = pqid if pmode == "single" else prev_single
                self.active_quest_id = pqid
                self.active_raid_id = cur_rid
                host_hash, _ver, _src = self.get_effective_host_info(pqid)
                if host_hash:
                    self.active_host_url = f"{self.session.origin}/{host_hash}"
                self.phase = "battle"
                self._phase_entered_at = now
                self._battle_entered_at = now
                self._wiped_since = None
                self._nav_bounce_retries = 0
                self._settling_raid_id = ""
                self._backup_running = False
                self._backup_last_try_at = 0.0
                self.last_pause_reason = ""
                self._timer_expired_stop = False
                self._paused_run_mode = ""
                self._paused_quest_id = ""
                self._paused_raid_id = ""
                self._manual_hosted_raids.pop(cur_rid, None)
                self.status_text = f"战斗中：{label}"
                self._bump_version_unlocked()
            if self.active_host_url:
                self._attach_loop_delegate(self.active_host_url, run_gen=my_run_gen, battle_seq=my_seq)
            self._save_and_prepare_superkey(
                sk_mode,
                reason="恢复河道插播自发" if pmode == "jam" else "恢复自动自发",
            )
            tail = "（本场完成后自动回河道并恢复倒计时）" if pmode == "jam" else ""
            self.log.info("AutoHost", f"恢复暂停自发并原地接管当前战斗 [{label}] (raid={cur_rid}, 模式={pmode}){tail}")
            return True, f"已原地接管当前战斗：{label}{tail}"

        # 2. 若恢复时主窗已经落在该场结算页，直接走主窗结算推进（jam 模式结算后自动回河道）
        if "#result" in cur_hash and cur_rid and ((prid and cur_rid == prid) or (pqid and self._manual_hosted_raids.get(cur_rid) == pqid)):
            with self._lock:
                self._run_gen += 1
                self.run_mode = pmode
                self.single_target_qid = pqid if pmode == "single" else prev_single
                self.active_quest_id = pqid
                self.active_raid_id = cur_rid
                self.phase = "battle"
                self.last_pause_reason = ""
                self._timer_expired_stop = False
                self._paused_run_mode = ""
                self._paused_quest_id = ""
                self._paused_raid_id = ""
                self._manual_hosted_raids.pop(cur_rid, None)
                self._bump_version_unlocked()
            self._start_main_settlement(raid_id=cur_rid, source="恢复时已在结算页", already_on_result=True)
            return True, "检测到该场已进入结算，正在确认并继续…"

        # 3. 否则从原副本（或剩余队列）重新发起，严格保留原模式（jam 仍只打 1 场并回河道）
        item = None
        if pqid:
            cand = self.get_item(pqid)
            if cand is not None and self.is_item_eligible(cand):
                item = cand
        if item is None and pmode != "single":
            item = self.next_eligible_item()
        if item is None:
            if pmode == "jam":
                self._return_to_river_after_jam(reason="暂停场次已完成或无剩余自发")
                return True, "当前自发已无需继续，已返回河道并恢复倒计时"
            self.stop("无剩余可执行自发", restore_superkey=True)
            return False, "今日自发清单中暂无可执行的已验证未完成副本"

        only_qid = pqid if pmode == "single" else ""
        self._begin_run(mode=pmode, item=item, only_quest_id=only_qid)
        tail = "（本场完成后自动回河道并恢复倒计时）" if pmode == "jam" else ""
        return True, f"已恢复自发：{item.get('name') or item.get('questId')}{tail}"

    def abort_paused_to_river(self) -> tuple[bool, str]:
        """放弃暂停中的河道插播自发，直接恢复 SuperKey（含暂停中的倒计时）并跳回河道；
        若该场已经进入战斗（存在 raid_id），同步转入待回访/待结算追踪，防止下次插播撞单活自发限制。
        """
        keep_wiped = False
        with self._lock:
            is_jam_paused = (self.phase == "paused" and self._paused_run_mode == "jam")
            if is_jam_paused and self._paused_quest_id and self._paused_raid_id:
                self._wiped_jam_quest_id = self._paused_quest_id
                self._wiped_jam_raid_id = self._paused_raid_id
                keep_wiped = True
        if is_jam_paused:
            self._return_to_river_after_jam(reason="用户放弃插播返回河道", keep_wiped_jam=keep_wiped)
            return True, "已放弃本次自发插播，返回河道并恢复倒计时。"
        self.stop("用户取消暂停", restore_superkey=True)
        return True, "已取消暂停并恢复待机。"

    def trigger_from_river_jam(self, jam_count: int, window_min: int) -> bool:
        """由 AutoJoin 河道堵车滑动窗触发：中断堵车等待，插播 1 场自动自发；
        若存在此前插播团灭且尚未结束的自发场次，严禁跳过开下一本（GBF 仅允许 1 个进行中自发），
        而是优先回访该场检查是否结束并在可点击时补发 1 次救援。
        """
        if not bool(self.config.get("autohost_jam_trigger_enabled", False)):
            return False
        if self.is_active or self._is_loop_locked() or self.captcha.is_active:
            return False

        # 优先处理尚未结算的团灭插播自发：回访原房检查结局或补点救援，绝不跳过开下一本
        with self._lock:
            self._ensure_day_unlocked()
            wiped_qid = self._wiped_jam_quest_id
            wiped_rid = self._wiped_jam_raid_id
            if wiped_qid and wiped_rid and wiped_rid in self._settled_raids_today:
                self._wiped_jam_quest_id = ""
                self._wiped_jam_raid_id = ""
                wiped_qid = ""
                wiped_rid = ""
        if wiped_qid:
            self._begin_wiped_jam_revisit(wiped_qid, wiped_rid, jam_count=jam_count, window_min=window_min)
            return True

        item = self.next_eligible_item()
        if item is None:
            self.log.debug("AutoHost", f"河道堵车达 {jam_count} 次/{window_min}分，但今日自发清单已无剩余可执行副本")
            return False

        self.stats["jam_triggers"] += 1
        with self._lock:
            self._jam_session_runs = 0
            self._jam_session_started_at = time.monotonic()
        is_unlim = bool(item.get("unlimited", False))
        tag = "无限兜底自发" if is_unlim else "1 场自发"
        self.log.info(
            "AutoHost",
            f"河道 {window_min} 分钟内累计堵车 {jam_count} 次 → 自动插播{tag}：{item.get('name') or item.get('questId')}",
        )
        self._begin_run(mode="jam", item=item, only_quest_id="")
        return True

    def _begin_wiped_jam_revisit(self, quest_id: str, raid_id: str, *, jam_count: int, window_min: int) -> None:
        item = self.get_item(quest_id)
        lbl = (item.get("name") if item else "") or f"#{quest_id}"
        host_hash, _verified, _src = self.get_effective_host_info(quest_id)
        if raid_id:
            target_url = f"{self.session.origin}/#raid_multi/{raid_id}"
            target_desc = f"#raid_multi/{raid_id}"
        elif host_hash:
            target_url = f"{self.session.origin}/{host_hash}"
            target_desc = host_hash
        else:
            # 既无 raid_id 又无自发链接，无法回访，直接清理待回访标记
            with self._lock:
                self._wiped_jam_quest_id = ""
                self._wiped_jam_raid_id = ""
                self._bump_version_unlocked()
            return

        now = time.monotonic()
        with self._lock:
            self._run_gen += 1
            self.run_mode = "jam"
            self.phase = "revisit"
            self.active_quest_id = quest_id
            self.active_raid_id = raid_id
            self.active_host_url = target_url
            self.single_target_qid = ""
            self.last_pause_reason = ""
            self._paused_run_mode = ""
            self._paused_quest_id = ""
            self._paused_raid_id = ""
            self._verifying_qid = ""
            self._phase_entered_at = now
            self._battle_entered_at = 0.0
            self._wiped_since = None
            self._settling_raid_id = ""
            self._backup_running = False
            self._timer_expired_stop = False
            self._revisiting_wiped_jam = True
            self._revisit_backup_attempted = False
            self._revisit_assist_disallowed = False
            self._revisit_raid_seen_at = 0.0
            self.stats["jam_triggers"] += 1
            self.status_text = f"插播回访中：{lbl}（检查状态/补发救援…）"
            self._bump_version_unlocked()

        self._detach_loop_delegate()
        self._save_superkey_for_revisit(reason="河道堵车回访团灭自发")
        self.navigator.cancel_pending()
        self.log.info(
            "AutoHost",
            f"河道 {window_min} 分钟内累计堵车 {jam_count} 次 → 回访未结团灭自发 [{lbl}] ({target_desc})，未打完将尝试补发救援",
        )
        self.navigator.jump_now(target_url, reason=f"AutoHost:回访团灭自发:{quest_id}")

    def _handle_jam_wipe(self, quest_id: str, raid_id: str, *, source: str) -> None:
        """河道插播自发团灭：不阻塞河道，记录未结场次先回河道继续，下次插播回访检查结局/补发救援。"""
        qid = str(quest_id or self.active_quest_id or "").strip()
        rid = str(raid_id or self.active_raid_id or _extract_raid_id(self.session.current_hash or "")).strip()
        item = self.get_item(qid)
        lbl = (item.get("name") if item else "") or f"#{qid}"
        with self._lock:
            self._wiped_jam_quest_id = qid
            self._wiped_jam_raid_id = rid
            timer_expired = self._timer_expired_stop
        if timer_expired:
            self.log.info(
                "AutoHost",
                f"堵车插播自发 [{lbl}] 团灭且 SuperKey 定时已到 → 停止自动自发与 SuperKey（不再回河道）",
            )
            self.stop("SuperKey 定时到（本场团灭）", restore_superkey=False, cancel_nav=True)
            if self.superkey.enabled:
                self.superkey.stop("定时到·本场自发团灭")
            return
        self.log.warn(
            "AutoHost",
            f"堵车插播自发 [{lbl}] 团灭（raid={rid or '-'}, 来源={source}）→ 先返回河道继续抢本，下次插播将回访检查/补发救援（允许接受失败结局）",
        )
        self._return_to_river_after_jam(reason=f"团灭先回河道({lbl})", keep_wiped_jam=True)

    def _begin_run(self, *, mode: str, item: dict[str, Any], only_quest_id: str) -> None:
        with self._lock:
            self._run_gen += 1
            self.run_mode = mode
            self.single_target_qid = only_quest_id
            self._timer_expired_stop = False
            self.last_pause_reason = ""
            self._paused_run_mode = ""
            self._paused_quest_id = ""
            self._paused_raid_id = ""
            self._verifying_qid = ""
            self._bump_version_unlocked()
        self._launch_item(item, is_first=True)

    def _is_loop_delegated(self) -> bool:
        return self._loop is not None and self._loop.is_delegated and self._loop.delegate_owner == "AutoHost"

    def _attach_loop_delegate(self, target_url: str, *, run_gen: int, battle_seq: int) -> None:
        if self._loop is None or not target_url:
            return
        self._loop.activate_delegate(
            "AutoHost",
            target_url,
            resolve_next_url=lambda rid, src, rg=run_gen, bs=battle_seq: self._complete_delegated_battle(
                run_gen=rg,
                battle_seq=bs,
                raid_id=rid,
                source=src,
            ),
            is_busy=lambda: self._backup_running,
        )

    def _detach_loop_delegate(self) -> None:
        if self._loop is not None:
            self._loop.deactivate_delegate("AutoHost")

    def _prepare_same_quest_continuation(self, item: dict[str, Any], target_url: str, *, run_gen: int) -> str:
        qid = str(item.get("questId") or "").strip()
        label = str(item.get("name") or f"#{qid}")
        now = time.monotonic()
        with self._lock:
            if not self.is_active or self._run_gen != run_gen:
                return ""
            self._battle_seq += 1
            next_seq = self._battle_seq
            self.active_raid_id = ""
            self.phase = "navigating"
            self._phase_entered_at = now
            self._battle_entered_at = 0.0
            self._wait_retries = 0
            self._nav_bounce_retries = 0
            self._wiped_since = None
            self._settling_raid_id = ""
            self._backup_running = False
            self._backup_last_try_at = 0.0
            self.status_text = f"自发中（周回接管）：{label}"
            self._bump_version_unlocked()
        self._attach_loop_delegate(target_url, run_gen=run_gen, battle_seq=next_seq)
        return target_url

    def _prepare_return_to_river_after_jam(self, *, reason: str, keep_wiped_jam: bool = False) -> str:
        """退出河道堵车插播态并恢复 SuperKey/定时倒计时，返回河道 URL 交由调用方单次跳转。"""
        with self._lock:
            self._run_gen += 1
            self._settle_gen += 1
            self._settle_wait_ev.set()
            self.run_mode = ""
            self.phase = "idle"
            self.active_quest_id = ""
            self.active_raid_id = ""
            self.active_host_url = ""
            self._paused_run_mode = ""
            self._paused_quest_id = ""
            self._paused_raid_id = ""
            self._settling_raid_id = ""
            self._backup_running = False
            self._revisiting_wiped_jam = False
            self._revisit_backup_attempted = False
            self._revisit_assist_disallowed = False
            self._revisit_raid_seen_at = 0.0
            if not keep_wiped_jam:
                self._wiped_jam_quest_id = ""
                self._wiped_jam_raid_id = ""
                self.status_text = "已回河道（堵车插播完成）"
            else:
                wq = self._wiped_jam_quest_id
                item = self.get_item(wq) if wq else None
                lbl = (item.get("name") if item else "") or (f"#{wq}" if wq else "")
                self.status_text = f"已回河道（待补援/结算：{lbl}）" if lbl else "已回河道（待补援/结算）"
            self._bump_version_unlocked()

        self._detach_loop_delegate()
        self._restore_superkey_after_run(stop_only=False, reason=f"堵车插播回河道:{reason}")
        if keep_wiped_jam:
            self.log.info("AutoHost", f"堵车插播暂返河道（{reason}）→ 恢复河道抢本与倒计时")
        else:
            self.log.info("AutoHost", f"堵车插播自发 1 场已完成（{reason}）→ 返回河道继续抢本")
        return self.assist_url

    def _complete_delegated_battle(
        self,
        *,
        run_gen: int,
        battle_seq: int,
        raid_id: str,
        source: str,
    ) -> str:
        """周回执行器在结算 200 后（Step#2 前）回调：记账并决策继续下一场自发还是回河道。"""
        with self._lock:
            if not self.is_active or self._run_gen != run_gen:
                return ""
            if self._completed_battle_seq == battle_seq:
                return ""
            self._completed_battle_seq = battle_seq
            qid = self.active_quest_id
            eff_rid = str(raid_id or self.active_raid_id or "").strip()
            mode = self.run_mode
            only_qid = self.single_target_qid
            cur_host_url = self.active_host_url

        self._record_completed_raid(qid, eff_rid, source=f"周回接管:{source}")

        with self._lock:
            timer_expired = self._timer_expired_stop
        if timer_expired:
            self.log.info("AutoHost", f"本场自发已收尾（{source}），SuperKey 定时已到 → 停止自动自发与 SuperKey")
            self.stop("SuperKey 定时到", restore_superkey=False, cancel_nav=False)
            if self.superkey.enabled:
                self.superkey.stop("定时到·本场自发已结束")
            return ""

        if mode == "jam":
            cur_item = self.get_item(qid) if qid else None
            if (
                cur_item is not None
                and bool(cur_item.get("unlimited", False))
                and self.is_item_eligible(cur_item)
                and self._check_river_slot_freed is not None
            ):
                with self._lock:
                    self._jam_session_runs += 1
                    runs = self._jam_session_runs
                    started = self._jam_session_started_at or time.monotonic()
                elapsed = max(0.0, time.monotonic() - started)
                try:
                    freed, slot_note = self._check_river_slot_freed()
                except Exception:  # noqa: BLE001
                    freed, slot_note = True, "坑位检查异常，安全回河道"
                hit_cap = runs >= self.JAM_UNLIMITED_MAX_RUNS or elapsed >= self.JAM_UNLIMITED_MAX_SEC
                if not freed and not hit_cap:
                    lbl = str(cur_item.get("name") or f"#{qid}")
                    self.log.info(
                        "AutoHost",
                        f"无限插播 [{lbl}] 第 {runs} 场完成，河道尚无真实空位（{slot_note}）→ 由周回助手继续下一场",
                    )
                    return self._prepare_same_quest_continuation(cur_item, cur_host_url, run_gen=run_gen)
                ret_reason = (
                    f"{source} · {slot_note}"
                    if freed
                    else f"{source} · 无限插播保底回探({runs}场/{elapsed:.0f}s)"
                )
                return self._prepare_return_to_river_after_jam(reason=ret_reason)
            return self._prepare_return_to_river_after_jam(reason=source)

        nxt = self.next_eligible_item(only_quest_id=only_qid if mode == "single" else "")
        if nxt is None:
            self.log.info("AutoHost", f"本轮自发任务已全部完成（{source}）")
            self.stop("全部自发任务已完成", restore_superkey=True, cancel_nav=False)
            return ""
        if str(nxt.get("questId") or "") == qid and cur_host_url:
            return self._prepare_same_quest_continuation(nxt, cur_host_url, run_gen=run_gen)
        self._schedule_next_launch(nxt, run_gen=run_gen)
        return ""

    def _launch_item(self, item: dict[str, Any], *, is_first: bool = False) -> None:
        qid = str(item.get("questId") or "").strip()
        host_hash, verified, _src = self.get_effective_host_info(qid)
        if not host_hash or not verified:
            self._advance_or_finish(reason="链接未验证")
            return

        target_url = f"{self.session.origin}/{host_hash}"
        sk_mode = str(item.get("skMode") or "full")
        label = str(item.get("name") or f"#{qid}")
        now = time.monotonic()

        with self._lock:
            self._battle_seq += 1
            my_seq = self._battle_seq
            my_run_gen = self._run_gen
            self.active_quest_id = qid
            self.active_raid_id = ""
            self.active_host_url = target_url
            self.phase = "navigating"
            self._phase_entered_at = now
            self._battle_entered_at = 0.0
            self._wait_retries = 0
            self._nav_bounce_retries = 0
            self._wiped_since = None
            self._settling_raid_id = ""
            self._backup_running = False
            self._backup_last_try_at = 0.0
            self.status_text = (
                f"自发中（周回接管）：{label}" if self._loop is not None else f"自发中：{label}（跳转选召页…）"
            )
            self._bump_version_unlocked()

        self._attach_loop_delegate(target_url, run_gen=my_run_gen, battle_seq=my_seq)
        self._save_and_prepare_superkey(
            sk_mode,
            reason="河道堵车插播自动自发" if self.run_mode == "jam" else "自动自发接管",
        )
        self.navigator.cancel_pending()
        self.log.info(
            "AutoHost",
            f"发起自发 [{label}] (#{qid}, 模式={'FullAuto' if sk_mode == 'full' else '仅Auto'}) → {host_hash}",
        )
        self.navigator.jump_now(target_url, reason=f"AutoHost:跳转自发:{qid}")

    def stop(self, reason: str = "手动停止", *, restore_superkey: bool = True, cancel_nav: bool = True) -> None:
        with self._lock:
            was_running = bool(self.run_mode or self.phase not in ("idle",))
            prev_mode = self.run_mode
            self._run_gen += 1
            self._settle_gen += 1
            self._settle_wait_ev.set()
            self.run_mode = ""
            self.phase = "idle"
            self.active_quest_id = ""
            self.active_raid_id = ""
            self.active_host_url = ""
            self.single_target_qid = ""
            self._wiped_since = None
            self._settling_raid_id = ""
            self._backup_running = False
            self._revisiting_wiped_jam = False
            self._revisit_backup_attempted = False
            self._revisit_assist_disallowed = False
            self._revisit_raid_seen_at = 0.0
            self.last_pause_reason = ""
            self._paused_run_mode = ""
            self._paused_quest_id = ""
            self._paused_raid_id = ""
            self._timer_expired_stop = False
            if not restore_superkey:
                self._saved_sk_state = None
            self.status_text = "待机中"
            self._bump_version_unlocked()

        self._detach_loop_delegate()
        if cancel_nav:
            self.navigator.cancel_pending()
        if restore_superkey:
            self._restore_superkey_after_run(
                stop_only=(prev_mode != "jam"),
                reason=reason,
            )
        if was_running:
            self.log.info("AutoHost", f"自动自发已停止（{reason}）")

    def _pause_and_notify(self, reason: str, *, notify_msg: str = "") -> None:
        with self._lock:
            prev_mode = self.run_mode
            prev_qid = self.active_quest_id
            prev_rid = self.active_raid_id
            self._run_gen += 1
            self._settle_gen += 1
            self._settle_wait_ev.set()
            self.run_mode = ""
            self.phase = "paused"
            self._paused_run_mode = prev_mode
            self._paused_quest_id = prev_qid
            self._paused_raid_id = prev_rid
            self.last_pause_reason = reason
            self.status_text = f"已暂停：{reason}"
            self._wiped_since = None
            self._backup_running = False
            self.stats["pauses"] += 1
            self._bump_version_unlocked()

        self._detach_loop_delegate()
        self.navigator.cancel_pending()
        # 暂停期间保留 _saved_sk_state（含暂停中的定时倒计时），仅停掉 SuperKey 避免误操作；
        # 若该场随后由路人/收菜结算结束，堵车插播模式仍可完整恢复 SuperKey 与倒计时。
        if self.superkey.enabled:
            self.superkey.stop(reason or "自动自发暂停")
        self.log.warn("AutoHost", f"自动自发已暂停：{reason}")
        if notify_msg:
            try:
                self.captcha.push_async(notify_msg, force=True)
            except Exception:  # noqa: BLE001
                pass

    # ---------------- completion & advancement ----------------

    def _record_completed_raid(self, quest_id: str, raid_id: str, *, source: str) -> bool:
        """按 raid_id 严格去重登记今日自发完成次数；返回是否为首次入账。"""
        qid = str(quest_id or "").strip()
        rid = str(raid_id or "").strip()
        if not qid:
            return False
        item = self.get_item(qid)
        is_unlim = bool(item.get("unlimited", False)) if item else False
        target = max(1, int(item.get("targetCount", 1) or 1)) if item else 0
        with self._lock:
            self._ensure_day_unlocked()
            if rid and rid in self._settled_raids_today:
                return False
            rec = self._get_prog_unlocked(qid)
            if rid:
                self._settled_raids_today.add(rid)
                rec["settled_raid_ids"].append(rid)
                if len(rec["settled_raid_ids"]) > 20:
                    rec["settled_raid_ids"] = rec["settled_raid_ids"][-20:]
            rec["done"] = int(rec.get("done", 0)) + 1
            if not is_unlim and target > 0 and rec["done"] >= target:
                rec["status"] = "done"
                rec["reason"] = f"已达目标次数 {rec['done']}/{target}"
            if (rid and rid == self._wiped_jam_raid_id) or (not rid and qid == self._wiped_jam_quest_id):
                self._wiped_jam_quest_id = ""
                self._wiped_jam_raid_id = ""
            self.stats["completed"] += 1
            done_now = rec["done"]
            self._bump_version_unlocked()
            self._save_state_unlocked()

        label = (item.get("name") if item else "") or f"#{qid}"
        self.log.info("AutoHost", f"确认自发完成 [{label}]（今日第 {done_now} 次，raid={rid or '-'}，来源={source}）")
        return True

    def _schedule_next_launch(self, nxt: dict[str, Any], *, run_gen: int) -> None:
        d_min = int(self.config.get("ah_between_delay_min", 800))
        d_max = max(d_min, int(self.config.get("ah_between_delay_max", 1600)))
        delay_ms = random.randint(max(100, d_min), max(100, d_max))
        with self._lock:
            # 使用独立 between 阶段并重置时间戳，避免等待期间被 _tick_supporter 用旧时间戳误判 35s 超时
            self.phase = "between"
            self._phase_entered_at = time.monotonic()
            self.status_text = f"准备下一场：{nxt.get('name') or nxt.get('questId')}…"
            self._bump_version_unlocked()

        def worker() -> None:
            time.sleep(delay_ms / 1000.0)
            with self._lock:
                if self._run_gen != run_gen or not self.is_active:
                    return
            if self.captcha.is_active:
                return
            self._launch_item(nxt, is_first=False)

        threading.Thread(target=worker, name="ah-next", daemon=True).start()

    def _advance_or_finish(self, *, reason: str) -> None:
        with self._lock:
            mode = self.run_mode
            only_qid = self.single_target_qid
            active_qid = self.active_quest_id
            run_gen = self._run_gen
            timer_expired = self._timer_expired_stop
        if not mode:
            return
        if timer_expired:
            self.log.info("AutoHost", f"本场自发已收尾（{reason}），SuperKey 定时已到 → 停止自动自发与 SuperKey")
            self.stop("SuperKey 定时到", restore_superkey=False, cancel_nav=True)
            if self.superkey.enabled:
                self.superkey.stop("定时到·本场自发已结束")
            return

        # 河道堵车插播模式：
        # - 有限自发：打完 1 场立即回河道，恢复 SuperKey 模式与倒计时（且不清空河道堵车计数）；
        # - 无限自发：借助河道活跃参战集合精确判定，持续原地连打直到至少释放 1 个真实坑位（且未领取 < 5）或触发保底上限后再回河道。
        if mode == "jam":
            cur_item = self.get_item(active_qid) if active_qid else None
            if (
                cur_item is not None
                and bool(cur_item.get("unlimited", False))
                and self.is_item_eligible(cur_item)
                and self._check_river_slot_freed is not None
            ):
                with self._lock:
                    self._jam_session_runs += 1
                    runs = self._jam_session_runs
                    started = self._jam_session_started_at or time.monotonic()
                elapsed = max(0.0, time.monotonic() - started)
                try:
                    freed, slot_note = self._check_river_slot_freed()
                except Exception:  # noqa: BLE001
                    freed, slot_note = True, "坑位检查异常，安全回河道"
                hit_cap = runs >= self.JAM_UNLIMITED_MAX_RUNS or elapsed >= self.JAM_UNLIMITED_MAX_SEC
                if not freed and not hit_cap:
                    lbl = str(cur_item.get("name") or f"#{active_qid}")
                    self.log.info(
                        "AutoHost",
                        f"无限插播 [{lbl}] 第 {runs} 场完成，河道尚无真实空位（{slot_note}）→ 原地连打下一场",
                    )
                    self._schedule_next_launch(cur_item, run_gen=run_gen)
                    return
                ret_reason = (
                    f"{reason} · {slot_note}"
                    if freed
                    else f"{reason} · 无限插播保底回探({runs}场/{elapsed:.0f}s)"
                )
                self._return_to_river_after_jam(reason=ret_reason)
                return
            self._return_to_river_after_jam(reason=reason)
            return

        nxt = self.next_eligible_item(only_quest_id=only_qid if mode == "single" else "")
        if nxt is None:
            self.log.info("AutoHost", f"本轮自发任务已全部完成（{reason}）")
            self.stop("全部自发任务已完成", restore_superkey=True)
            return

        self._schedule_next_launch(nxt, run_gen=run_gen)

    def _return_to_river_after_jam(self, *, reason: str, keep_wiped_jam: bool = False) -> None:
        assist_url = self._prepare_return_to_river_after_jam(reason=reason, keep_wiped_jam=keep_wiped_jam)
        self.navigator.cancel_pending()
        self.navigator.jump_now(assist_url, reason=f"AutoHost:插播回河道:{reason}")

    # ---------------- settlement workflow (主窗自带结算 + 收菜兜底) ----------------

    def _start_main_settlement(self, *, raid_id: str, source: str, already_on_result: bool = False) -> None:
        with self._lock:
            if not self.is_active:
                return
            if self.phase == "settling" and self._settling_raid_id == (raid_id or "__active__"):
                return
            qid = self.active_quest_id
            eff_rid = raid_id or self.active_raid_id
            self.phase = "settling"
            self._settling_raid_id = eff_rid or "__active__"
            self._settle_gen += 1
            my_gen = self._settle_gen
            my_run_gen = self._run_gen
            self._settle_wait_ev.clear()
            if already_on_result and "/empty" in (self.session.current_hash or ""):
                # 失败/已过期空结算页无需苦等 6s 结算 200
                self._settle_wait_ev.set()
            self.status_text = f"结算确认中（{source}）…"
            self._bump_version_unlocked()

        self.log.info("AutoHost", f"检测到自发战斗结束（{source}, raid={eff_rid or '-'}）→ 主窗结算确认")

        def worker() -> None:
            try:
                if not already_on_result:
                    d_min = int(self.config.get("jump_delay_min", 200))
                    d_max = max(d_min, int(self.config.get("jump_delay_max", 380)))
                    time.sleep(random.randint(max(0, d_min), max(0, d_max)) / 1000.0)
                    with self._lock:
                        if self._settle_gen != my_gen or self._run_gen != my_run_gen:
                            return
                    if self.captcha.is_active:
                        return
                    cur_h = self.session.current_hash or ""
                    if "#result" not in cur_h:
                        self.navigator.reload(delay_ms=0, reason=f"AutoHost:结算刷新:{eff_rid}")

                timeout_s = max(1.5, int(self.config.get("result_wait_timeout_ms", 6000)) / 1000.0)
                got_200 = self._settle_wait_ev.wait(timeout=timeout_s)

                with self._lock:
                    if self._settle_gen != my_gen or self._run_gen != my_run_gen:
                        return
                if self.captcha.is_active:
                    return

                a_min = int(self.config.get("after_result_min", 120))
                a_max = max(a_min, int(self.config.get("after_result_max", 260)))
                time.sleep(random.randint(max(0, a_min), max(0, a_max)) / 1000.0)

                with self._lock:
                    if self._settle_gen != my_gen or self._run_gen != my_run_gen:
                        return

                self._record_completed_raid(qid, eff_rid, source=f"主窗结算:{'200' if got_200 else '超时兜底'}")
                self._advance_or_finish(reason=source)
            except Exception as exc:  # noqa: BLE001
                self.log.error("AutoHost", f"主窗结算流程异常: {exc}")

        threading.Thread(target=worker, name="ah-settle", daemon=True).start()

    # ---------------- callbacks from NetworkBus / Session / AutoCollect ----------------

    def _on_hash_changed(self, old_hash: str, new_hash: str) -> None:
        nh = str(new_hash or "").strip()
        oh = str(old_hash or "").strip()
        if not nh:
            return

        # 1. 被动追踪用户手动自发：从 #quest/supporter/{qid} 进入 #raid_multi/{rid}（严格排除共斗/试炼房）
        if not self.is_active:
            if nh.startswith("#lobby/") or nh.startswith("#coopraid") or "supporter_lobby" in nh:
                with self._lock:
                    self._pending_manual_qid = ""
                    self._pending_manual_at = 0.0
                return
            sup_qid = _extract_supporter_qid(nh)
            if sup_qid and self.is_in_list(sup_qid):
                with self._lock:
                    self._pending_manual_qid = sup_qid
                    self._pending_manual_at = time.monotonic()
            elif "#raid" in nh and "#result" not in nh:
                rid = _extract_raid_id(nh)
                if rid and (oh.startswith("#lobby/room/") or self.network.is_trial_raid(rid)):
                    with self._lock:
                        self._pending_manual_qid = ""
                    return
                with self._lock:
                    if rid and self._pending_manual_qid and (time.monotonic() - self._pending_manual_at) <= 60.0:
                        if self.phase == "paused" and self._paused_quest_id == self._pending_manual_qid and not self._paused_raid_id:
                            # 选召页暂停后用户手动进战该自发副本 → 绑定到 _paused_raid_id，防止 AutoJoin 抢占接管并支持恢复后自动回河道
                            self._paused_raid_id = rid
                        else:
                            self._manual_hosted_raids[rid] = self._pending_manual_qid
                        self._pending_manual_qid = ""
            return

        # 2. 运行期间路由追踪
        with self._lock:
            cur_phase = self.phase
            active_qid = self.active_quest_id
        if "#quest/supporter/" in nh and "supporter_raid" not in nh:
            if cur_phase == "navigating":
                with self._lock:
                    self.phase = "supporter"
                    self._phase_entered_at = time.monotonic()
                    self.status_text = f"选召页进本中：#{active_qid}"
                    self._bump_version_unlocked()
        elif "#raid" in nh and "#result" not in nh:
            rid = _extract_raid_id(nh)
            if cur_phase == "revisit":
                with self._lock:
                    if rid:
                        self.active_raid_id = rid
                        self._wiped_jam_raid_id = rid
                    if self._revisit_raid_seen_at <= 0.0:
                        self._revisit_raid_seen_at = time.monotonic()
            elif cur_phase in ("navigating", "supporter"):
                with self._lock:
                    self.phase = "battle"
                    self.active_raid_id = rid
                    self._phase_entered_at = time.monotonic()
                    self._battle_entered_at = self._phase_entered_at
                    self._wiped_since = None
                    self._nav_bounce_retries = 0
                    self.status_text = f"战斗中（FA）：#{active_qid}"
                    self._bump_version_unlocked()
        elif "#result" in nh and cur_phase in ("battle", "revisit"):
            if cur_phase == "battle" and self._is_loop_delegated():
                return
            rid = _extract_raid_id(nh) or self.active_raid_id
            src = "回访进入结算页" if cur_phase == "revisit" else "路由进入结算页"
            self._start_main_settlement(raid_id=rid, source=src, already_on_result=True)
        elif nh.startswith("#quest/index") or nh.startswith("#quest/assist"):
            if cur_phase == "settling":
                # 后台收菜抢先结算完成后，主窗刷新战斗页会被 GBF 重定向至 #quest/index；立即唤醒结算推进，防止停留在主页
                self.log.debug("AutoHost", f"结算期间页面被游戏重定向至 {nh}（通常已由后台收菜抢先结算）→ 立即确认推进")
                self._settle_wait_ev.set()
            elif cur_phase == "battle" and self._is_loop_delegated() and self.navigator.is_navigating:
                self.navigator.notify_result_ready()

    def _on_battle_start(self, ev: BattleStartEvent) -> None:
        qid = str(ev.quest_id or "").strip()
        rid = str(ev.raid_id or "").strip()
        if not self.is_active:
            if rid and self.network.is_trial_raid(rid):
                return
            with self._lock:
                if self.phase == "paused" and rid and qid and self._paused_quest_id == qid and not self._paused_raid_id:
                    self._paused_raid_id = rid
                    self._pending_manual_qid = ""
                    return
                if (
                    rid
                    and qid
                    and self.is_in_list(qid)
                    and self._pending_manual_qid == qid
                    and (time.monotonic() - self._pending_manual_at) <= 60.0
                ):
                    self._manual_hosted_raids[rid] = qid
                    self._pending_manual_qid = ""
            return
        with self._lock:
            if self.phase in ("navigating", "supporter", "battle"):
                if rid:
                    self.active_raid_id = rid
                if self.phase != "battle":
                    self.phase = "battle"
                    self._phase_entered_at = time.monotonic()
                    self._battle_entered_at = self._phase_entered_at
                    self._wiped_since = None
                    item = self.get_item(self.active_quest_id)
                    lbl = (item.get("name") if item else "") or f"#{self.active_quest_id}"
                    self.status_text = f"战斗中：{lbl}"
                    self._bump_version_unlocked()

    def _on_result_index_200(self, path: str) -> None:
        if self.is_active and self.phase == "settling":
            self._settle_wait_ev.set()
            return
        # 被动同步：手动自发场次在主窗结算完成
        cur_rid = _extract_raid_id(self.session.current_hash or "")
        if not cur_rid:
            m = re.search(r"/content/index/(\d+)", path or "")
            cur_rid = m.group(1) if m else ""
        if cur_rid:
            if self.network.is_trial_raid(cur_rid):
                with self._lock:
                    self._manual_hosted_raids.pop(cur_rid, None)
                return
            with self._lock:
                manual_qid = self._manual_hosted_raids.pop(cur_rid, "")
                wiped_qid = self._wiped_jam_quest_id if (self._wiped_jam_raid_id and cur_rid == self._wiped_jam_raid_id) else ""
            if manual_qid:
                self._record_completed_raid(manual_qid, cur_rid, source="手动自发主窗结算")
            if wiped_qid:
                self._record_completed_raid(wiped_qid, cur_rid, source="插播团灭场次主窗结算")

    def _on_battle_action(self, ev: BattleActionEvent) -> None:
        if not self.is_active or self.captcha.is_active:
            return
        with self._lock:
            if self.phase != "battle":
                return
            active_rid = self.active_raid_id
            active_qid = self.active_quest_id
        if active_rid and ev.raid_id and str(ev.raid_id) != active_rid:
            return
        has_finished = any(isinstance(s, dict) and s.get("cmd") == "finished" for s in (ev.scenario or []))
        if ev.has_win or has_finished:
            ev.claimed = True
            tag = f"WIN:{ev.kind}" if ev.has_win else f"finished:{ev.kind}"
            if self._is_loop_delegated():
                # 已委托给周回助手执行：WIN 事件已由 LoopModule 统一走 jump_after_win + Step#2 回调；
                # 仅对无 has_win 的 finished 信号显式并入周回结算跳，杜绝双结算撞车。
                if not ev.has_win and self._loop is not None:
                    self._loop.trigger_delegate_win(raid_id=str(ev.raid_id or active_rid), source=tag)
                return
            self._start_main_settlement(raid_id=str(ev.raid_id or active_rid), source=tag)
            return
        if ev.has_lose:
            ev.claimed = True
            with self._lock:
                cur_mode = self.run_mode
            if cur_mode == "jam":
                self._handle_jam_wipe(active_qid, str(ev.raid_id or active_rid), source=f"lose:{ev.kind}")
                return
            item = self.get_item(active_qid)
            lbl = (item.get("name") if item else "") or f"#{active_qid}"
            self._pause_and_notify(
                f"自发战斗团灭（{lbl}）",
                notify_msg=f"[Hitosi] 自动自发团灭已暂停：{lbl}（raid={ev.raid_id or active_rid}），请手动处理",
            )

    def _on_api_json(self, ev: ApiJsonEvent) -> None:
        path = ev.path or ""
        data = ev.response_data if isinstance(ev.response_data, dict) else {}
        if not data:
            return

        # 1. 被动从 stage_detail 同步当前每日上限冲突（自动调回上限）与今日剩余次数为 0
        if "/rest/quest/multi/stage_detail/" in path:
            raw_items = data.get("list") or data.get("quest_list")
            items = list(raw_items.values()) if isinstance(raw_items, dict) else (raw_items if isinstance(raw_items, list) else [])
            live_limits: dict[str, int] = {}
            for it in items:
                if not isinstance(it, dict):
                    continue
                qid = str(it.get("quest_id") or "").strip()
                if not qid or not self.is_in_list(qid):
                    continue
                max_lim = 0
                for mk in ("max_limited_count", "max_campaign_limited_count", "max_default_limited_count", "chapter_limit_count", "limit_number", "daily_limit", "max_challenge_count"):
                    raw_m = it.get(mk)
                    if raw_m is not None and str(raw_m).strip() != "":
                        try:
                            mv = int(float(raw_m))
                        except (TypeError, ValueError):
                            continue
                        if mv > 0:
                            max_lim = mv
                            break
                if max_lim > 0:
                    live_limits[qid] = max_lim
                if "limited_count" in it and it.get("limited_count") is not None and str(it.get("limited_count")).strip() != "":
                    if max_lim > 0:
                        try:
                            if int(float(it["limited_count"])) == 0:
                                self.set_item_status(qid, "done", "游戏列表同步今日次数已满")
                        except (TypeError, ValueError):
                            pass
                else:
                    for rem_k in ("remaining_count", "rest_count", "challenge_count"):
                        if it.get(rem_k) is not None:
                            try:
                                rem_v = int(it[rem_k])
                            except (TypeError, ValueError):
                                continue
                            if rem_v == 0:
                                self.set_item_status(qid, "done", "游戏列表同步今日次数已满")
                            break
            if live_limits:
                self.reconcile_daily_host_limits(override_limits=live_limits)
            return

        # 1.5 被动识别已手动/自动放野的场次，避免接管战斗后反复尝试点击 .btn-assist 刷日志
        if "/rest/multiraid/assist.json" in path:
            cur_rid = self.active_raid_id or _extract_raid_id(self.session.current_hash or "")
            if cur_rid:
                with self._lock:
                    self._backup_sent_raids.add(cur_rid)
            return
        if "/rest/multiraid/assist_check" in path:
            if "is_allowed_to_requesting_assistance" in data and not data.get("is_allowed_to_requesting_assistance"):
                cur_rid = self.active_raid_id or _extract_raid_id(self.session.current_hash or "")
                with self._lock:
                    if self.phase == "revisit":
                        self._revisit_assist_disallowed = True
                    elif cur_rid:
                        self._backup_sent_raids.add(cur_rid)
            return

        # 2. 运行中多人战响应重定向至结算或提示已结束（含自然超时/路人击杀/失败）
        if not self.is_active or self.phase not in ("battle", "revisit"):
            return
        if "/rest/raid/" not in path and "/rest/multiraid/" not in path:
            return
        redir = str(data.get("redirect") or "")
        if "result" in redir:
            if self.phase == "battle" and self._is_loop_delegated() and self._loop is not None:
                self._loop.trigger_delegate_win(raid_id=self.active_raid_id, source=f"redirect:{path}")
                return
            self._start_main_settlement(raid_id=self.active_raid_id, source=f"redirect:{path}")
            return
        popup_obj = data.get("popup")
        popup_txt = (
            f"{popup_obj.get('header', '')} {popup_obj.get('body', '')}"
            if isinstance(popup_obj, dict)
            else str(popup_obj or "")
        )
        combined = f"{popup_txt} {data.get('message', '')}"
        if combined.strip() and any(kw in combined for kw in _RAID_ENDED_KEYWORDS):
            if self.phase == "battle" and self._is_loop_delegated() and self._loop is not None:
                self._loop.trigger_delegate_win(raid_id=self.active_raid_id, source=f"api_ended:{path}")
                return
            self._start_main_settlement(raid_id=self.active_raid_id, source=f"api_ended:{path}")

    def on_external_raid_finished(self, raid_id: str, stage: str = "unclaimed") -> None:
        """后台自动收菜（AutoCollect）兜底回调：仅在真正完成结算（stage=='result'）时确认打完。"""
        rid = str(raid_id or "").strip()
        if not rid or stage != "result":
            return

        # 1. 手动自发场次被后台收菜结算（跳过试炼模式）
        if self.network.is_trial_raid(rid):
            with self._lock:
                self._manual_hosted_raids.pop(rid, None)
            return
        with self._lock:
            manual_qid = self._manual_hosted_raids.pop(rid, "")
        if manual_qid:
            self._record_completed_raid(manual_qid, rid, source="后台收菜确认(手动自发)")

        # 2. 河道插播团灭后的待结算场次由后台收菜完成结算（含胜利/失败/超时，均计入今日自发次数）
        wiped_qid_bg = ""
        wiped_revisiting = False
        with self._lock:
            if self._wiped_jam_raid_id and rid == self._wiped_jam_raid_id:
                wiped_qid_bg = self._wiped_jam_quest_id
                if self.is_active and self.phase == "settling" and self.active_raid_id == rid:
                    self._settle_wait_ev.set()
                    return
                if self.is_active and self.phase == "revisit":
                    wiped_revisiting = True
        if wiped_qid_bg:
            self._record_completed_raid(wiped_qid_bg, rid, source="插播团灭场次后台收菜结算")
            if wiped_revisiting:
                self._return_to_river_after_jam(reason="回访期间后台收菜已结算", keep_wiped_jam=False)
            else:
                # 已经在河道正常刷本时，绝不抢占主窗或打断 SuperKey，仅静默更新待机状态文案
                with self._lock:
                    if not self.is_active and self.phase == "idle":
                        self.status_text = "待机中（团灭插播场次已结算入账）"
                        self._bump_version_unlocked()
            return

        # 3. 当前自动自发（或因团灭暂停中的自发场次）被后台收菜兜底结算
        paused_jam_recover = False
        delegated_bg_finish: tuple[int, int] | None = None
        with self._lock:
            if self.phase == "paused" and self._paused_raid_id and rid == self._paused_raid_id:
                pqid = self._paused_quest_id
                pmode = self._paused_run_mode
                self._paused_raid_id = ""
                self._paused_quest_id = ""
                self._paused_run_mode = ""
                if pmode == "jam":
                    paused_jam_recover = True
                else:
                    self.phase = "idle"
                    self.status_text = "待机中（暂停场次已结算）"
                    self._bump_version_unlocked()
            elif self.is_active:
                active_rid = self.active_raid_id
                active_qid = self.active_quest_id
                cur_phase = self.phase
                cur_run_gen = self._run_gen
                cur_seq = self._battle_seq
                if not active_rid or rid != active_rid:
                    return
                if cur_phase == "settling":
                    # 唤醒主窗结算等待，避免双推进
                    self._settle_wait_ev.set()
                    return
                if self._is_loop_delegated():
                    if self.navigator.is_navigating:
                        self.navigator.notify_result_ready()
                        return
                    self._settle_gen += 1
                    delegated_bg_finish = (cur_run_gen, cur_seq)
                else:
                    self._settle_gen += 1
                    delegated_bg_finish = None
            else:
                return

        if paused_jam_recover:
            self._record_completed_raid(pqid, rid, source="暂停场次后台收菜结算")
            self._return_to_river_after_jam(reason="暂停场次已由后台收菜结算")
            return
        if not self.is_active:
            if pqid:
                self._record_completed_raid(pqid, rid, source="暂停场次后台收菜结算")
            return

        if delegated_bg_finish is not None:
            rg, bs = delegated_bg_finish
            next_url = self._complete_delegated_battle(
                run_gen=rg,
                battle_seq=bs,
                raid_id=rid,
                source="后台收菜兜底结算",
            )
            if next_url:
                self.navigator.jump_now(next_url, reason="AutoHost:收菜兜底推进")
            return

        self._record_completed_raid(active_qid, rid, source="后台收菜兜底结算")
        self._advance_or_finish(reason="后台收菜确认结束")

    # ---------------- main tick (driven by UnifiedEngine) ----------------

    def on_page_info(self, info: dict) -> None:
        # 1. 优先处理试跳验证
        if self._verifying_qid:
            self._tick_verification(info)

        # 2. 被动确认选召页已验证链接（正常游戏访问，排除待核对 Wiki 试跳外直接落入干净选召页）
        page = str(info.get("page", "other"))
        cur_hash = str(info.get("hash", "") or "")
        popup = str(info.get("popupHeader", "") or "")
        if page == "supporter" and not popup and info.get("ok") and not self._verifying_qid:
            sup_qid = _extract_supporter_qid(cur_hash)
            if sup_qid:
                entry = self.raid_db.get(sup_qid)
                norm_h = normalize_host_hash(cur_hash)
                if norm_h and (entry is None or not entry.host_url_verified or entry.host_url != norm_h):
                    if entry is None or not entry.user_locked.get("host_url"):
                        self.raid_db.set_host_url(sup_qid, norm_h, source="game_verified", verified=True)

        if self.captcha.is_active:
            return

        # 若因团灭暂停中的堵车插播场次已被路人打死（主窗出现结束弹窗或已进结算页），自动恢复回河道与 SuperKey 定时
        if self.phase == "paused" and self._paused_raid_id:
            cur_rid = _extract_raid_id(cur_hash)
            if cur_rid == self._paused_raid_id:
                body = str(info.get("popupBody", "") or "")
                combined = f"{popup} {body}"
                if "#result" in cur_hash or ((popup or body) and any(kw in combined for kw in _RAID_ENDED_KEYWORDS)):
                    with self._lock:
                        pqid = self._paused_quest_id
                        pmode = self._paused_run_mode
                        self._paused_raid_id = ""
                        self._paused_quest_id = ""
                        self._paused_run_mode = ""
                    if pqid:
                        self._record_completed_raid(pqid, cur_rid, source="暂停场次战斗结束")
                    if pmode == "jam":
                        self._return_to_river_after_jam(reason="暂停场次已结束")
                    else:
                        with self._lock:
                            self.phase = "idle"
                            self.status_text = "待机中（暂停场次已结束）"
                            self._bump_version_unlocked()
            return

        # 若未在运行但主窗落在了待结算团灭插播场次的结算页，静默入账并清理待回访标记
        if not self.is_active and self._wiped_jam_raid_id and "#result" in cur_hash:
            cur_rid = _extract_raid_id(cur_hash)
            if cur_rid == self._wiped_jam_raid_id:
                with self._lock:
                    wq = self._wiped_jam_quest_id
                if wq:
                    self._record_completed_raid(wq, cur_rid, source="插播团灭场次主窗结算页")
                with self._lock:
                    if self.phase == "idle":
                        self.status_text = "待机中（团灭插播场次已结算入账）"
                        self._bump_version_unlocked()

        if not self.is_active:
            return

        now = time.monotonic()
        with self._lock:
            cur_phase = self.phase
            active_qid = self.active_quest_id

        if cur_phase in ("navigating", "supporter"):
            self._tick_supporter(info, cur_hash, active_qid, now)
        elif cur_phase == "battle":
            self._tick_battle(info, cur_hash, active_qid, now)
        elif cur_phase == "revisit":
            self._tick_revisit(info, cur_hash, active_qid, now)

    def _tick_supporter(self, info: dict, cur_hash: str, active_qid: str, now: float) -> None:
        page = str(info.get("page", "other"))
        popup = str(info.get("popupHeader", "") or "")
        body = str(info.get("popupBody", "") or "")
        combined = f"{popup} {body}"
        stamina_after = info.get("staminaAfter")

        # 已进入战斗页
        if page == "raid":
            rid = _extract_raid_id(cur_hash)
            with self._lock:
                self.phase = "battle"
                if rid:
                    self.active_raid_id = rid
                self._phase_entered_at = now
                self._battle_entered_at = now
                self._wiped_since = None
                item = self.get_item(active_qid)
                lbl = (item.get("name") if item else "") or f"#{active_qid}"
                self.status_text = f"战斗中：{lbl}"
                self._bump_version_unlocked()
            return

        # 弹窗分类处理（任意页或选召页都可能弹出阻断窗）
        if popup or body:
            if (now - self._last_popup_act_at) < self.SUPPORTER_POPUP_COOLDOWN_S:
                return
            item = self.get_item(active_qid)
            lbl = (item.get("name") if item else "") or f"#{active_qid}"

            if any(kw in combined for kw in _EVENT_ENDED_KEYWORDS):
                self._last_popup_act_at = now
                self.stats["skipped"] += 1
                self.log.info("AutoHost", f"[{lbl}] 游戏提示活动已结束 → 标为跳过并自动移出自发清单")
                self.set_item_status(active_qid, "skipped", "活动已结束")
                self._advance_or_finish(reason="活动已结束")
                self.raid_db.mark_quest_edition_ended(active_qid, reason=f"自发弹窗:{popup or body[:30]}")
                self.remove_item(active_qid)
                return

            if any(kw in combined for kw in _PERIOD_CLOSED_KEYWORDS):
                self._last_popup_act_at = now
                self.stats["skipped"] += 1
                self.log.info("AutoHost", f"[{lbl}] 游戏提示当前不在开放时段（休战/未解锁）→ 今日跳过并顺延下一本")
                self.set_item_status(active_qid, "skipped", "当前不在开放时段")
                self._advance_or_finish(reason="不在开放时段")
                return

            if any(kw in combined for kw in _LIMIT_REACHED_KEYWORDS):
                self._last_popup_act_at = now
                cur_item = self.get_item(active_qid)
                cur_entry = self.raid_db.get(active_qid)
                cur_prog = self.get_item_progress(active_qid)
                if (
                    cur_item is not None
                    and not bool(cur_item.get("unlimited", False))
                    and cur_entry is not None
                    and cur_entry.campaign_host_limit_up
                    and cur_entry.default_daily_host_limit > 0
                    and int(cur_prog.get("done", 0) or 0) == cur_entry.default_daily_host_limit
                    and max(1, int(cur_item.get("targetCount", 1) or 1)) > cur_entry.default_daily_host_limit
                ):
                    self.raid_db.clear_entry_host_limit_boost(active_qid)
                    self.reconcile_daily_host_limits(only_quest_id=active_qid)
                self.log.info("AutoHost", f"[{lbl}] 游戏提示今日自发次数已满 → 标为已完成并顺延下一本")
                self.set_item_status(active_qid, "done", "今日自发次数已满")
                self._advance_or_finish(reason="今日自发次数已满")
                return

            if any(kw in combined for kw in _MAT_SHORTAGE_KEYWORDS):
                self._last_popup_act_at = now
                self.stats["skipped"] += 1
                self.log.warn("AutoHost", f"[{lbl}] 游戏提示自发素材不足 → 标为今日跳过并顺延下一本")
                self.set_item_status(active_qid, "skipped", "自发素材不足")
                self._advance_or_finish(reason="自发素材不足")
                return

            if any(kw in combined for kw in _AP_SHORTAGE_KEYWORDS):
                self._last_popup_act_at = now
                self._pause_and_notify(
                    f"AP 不足（{lbl}）",
                    notify_msg=f"[Hitosi] 自动自发已暂停：{lbl} 出现 AP 不足弹窗，请检查游戏自动吃半红或手动补充 AP",
                )
                return

            if any(kw in combined for kw in _ACTIVE_HOST_CONFLICT_KEYWORDS):
                self._last_popup_act_at = now
                self._pause_and_notify(
                    f"存在未结束自发（{lbl}）",
                    notify_msg=f"[Hitosi] 自动自发已暂停：存在进行中/未确认的自发战斗（{popup}），请查看游戏页面",
                )
                return

            if any(kw in combined for kw in _WAIT_POPUP_KEYWORDS):
                self._last_popup_act_at = now
                self._wait_retries += 1
                if self._wait_retries <= 3:
                    self.log.warn("AutoHost", f"自发选召页「{popup}」→ 第 {self._wait_retries} 次 F5 刷新")
                    self.navigator.reload(expected_hash=cur_hash, reason=f"AutoHost:{popup}")
                else:
                    self._pause_and_notify(
                        f"选召页持续处理待机（{lbl}）",
                        notify_msg=f"[Hitosi] 自动自发已暂停：{lbl} 连续 3 次处理待机重试失败",
                    )
                return

            # 兜底：选召页消耗后 AP < 0 且弹出确认/错误窗
            if page == "supporter" and stamina_after is not None and int(stamina_after) < 0:
                self._last_popup_act_at = now
                self._pause_and_notify(
                    f"AP 不足（消耗后 {stamina_after}）",
                    notify_msg=f"[Hitosi] 自动自发已暂停：{lbl} 选召页 AP 不足（{stamina_after}）",
                )
                return

            # 直跳选召页若已无今日自发次数（或其它服务端拒绝），GBF 会弹通用エラー（含随机错误码 B-001-xxxx）
            if page == "supporter" and ("エラー" in popup or "エラーコード" in combined or "Network Error" in combined):
                self._last_popup_act_at = now
                snippet = (body or popup).replace("\n", " ").strip()[:80]
                self._pause_and_notify(
                    f"选召页报错（可能今日次数已满 · {lbl}）",
                    notify_msg=f"[Hitosi] 自动自发已暂停：{lbl} 选召页出现错误弹窗（{snippet}），可能今日自发次数已用完或素材不足，请核对每日次数设定",
                )
                return

        # 路由偏离兜底：若直跳自发链接后被游戏重定向至 #quest/index / #mypage 等非选召非战斗页，重试 1 次后快速暂停防止乱飞或干等 35s
        if (
            page == "other"
            and cur_hash
            and "#quest/supporter/" not in cur_hash
            and "#raid" not in cur_hash
            and "#result" not in cur_hash
            and (now - self._phase_entered_at) >= 2.5
        ):
            item = self.get_item(active_qid)
            lbl = (item.get("name") if item else "") or f"#{active_qid}"
            if self._nav_bounce_retries < 1 and self.active_host_url:
                with self._lock:
                    self._nav_bounce_retries += 1
                    self._phase_entered_at = now
                    self.phase = "navigating"
                    self.status_text = f"自发页偏离({cur_hash})，重试跳转…"
                    self._bump_version_unlocked()
                self.log.warn("AutoHost", f"[{lbl}] 自发跳转偏离至 {cur_hash} → 第 1 次兜底重试跳转自发选召页")
                self.navigator.jump_now(self.active_host_url, reason=f"AutoHost:偏离重试:{active_qid}")
            else:
                self._pause_and_notify(
                    f"自发跳转偏离至 {cur_hash}（{lbl}）",
                    notify_msg=f"[Hitosi] 自动自发已暂停：{lbl} 跳转后被游戏重定向至 {cur_hash}，可能今日自发次数已满、未解锁或链接失效，请检查页面",
                )
            return

        # 选召页进本超时保护
        timeout_s = max(10, int(self.config.get("ah_supporter_timeout_s", 35)))
        if (now - self._phase_entered_at) >= timeout_s:
            item = self.get_item(active_qid)
            lbl = (item.get("name") if item else "") or f"#{active_qid}"
            self._pause_and_notify(
                f"选召页超时 {timeout_s}s 未进本（{lbl}）",
                notify_msg=f"[Hitosi] 自动自发已暂停：{lbl} 在选召页超过 {timeout_s}s 未进入战斗，请检查自发链接/素材/AP",
            )

    def _tick_battle(self, info: dict, cur_hash: str, active_qid: str, now: float) -> None:
        page = str(info.get("page", "other"))
        popup = str(info.get("popupHeader", "") or "")
        body = str(info.get("popupBody", "") or "")
        combined = f"{popup} {body}"

        if "#result" in cur_hash:
            if self._is_loop_delegated():
                return
            rid = _extract_raid_id(cur_hash) or self.active_raid_id
            self._start_main_settlement(raid_id=rid, source="战斗转入结算页", already_on_result=True)
            return

        if page != "raid":
            return

        rid = _extract_raid_id(cur_hash) or self.active_raid_id
        if rid and not self.active_raid_id:
            with self._lock:
                self.active_raid_id = rid

        item = self.get_item(active_qid)
        lbl = (item.get("name") if item else "") or f"#{active_qid}"

        # 1. 团灭弹窗保护（严禁碰大红续关）
        if "コンティニュー" in popup or "全滅" in combined:
            with self._lock:
                cur_mode = self.run_mode
            if cur_mode == "jam":
                self._handle_jam_wipe(active_qid, rid, source=f"弹窗:{popup or '全滅'}")
                return
            self._pause_and_notify(
                f"自发战斗团灭（{lbl}）",
                notify_msg=f"[Hitosi] 自动自发团灭已暂停：{lbl}（raid={rid}），请手动处理",
            )
            return

        # 2. 战斗页提示已结束（含路人击杀 / 自然超时结束）
        if (popup or body) and any(kw in combined for kw in _RAID_ENDED_KEYWORDS):
            if self._is_loop_delegated() and self._loop is not None:
                self._loop.trigger_delegate_win(raid_id=rid, source=f"战斗页结束弹窗:{popup or 'ended'}")
                return
            self._start_main_settlement(raid_id=rid, source=f"战斗页结束弹窗:{popup or 'ended'}")
            return

        # 2.5 独立运行兜底（未挂载 LoopModule 时）：战斗中出现「ターン処理待機 / 処理待機中」自动 F5 刷新恢复
        if not self._is_loop_delegated() and popup and any(kw in popup for kw in _WAIT_POPUP_KEYWORDS):
            if (now - self._last_popup_act_at) >= 2.5:
                self._last_popup_act_at = now
                self.log.warn("AutoHost", f"自发战斗页「{popup}」→ F5 刷新恢复")
                self.navigator.reload(expected_hash=cur_hash, reason=f"AutoHost战斗待机:{popup}")
            return

        # 注：不再把 1号位(主角) HP=0 判作全队团灭（大巴等副本主角阵亡后队友仍可继续 FA 打完），
        # 真实全队团灭严格以 BattleActionEvent.has_lose (cmd="lose") 或「コンティニュー / 全滅」弹窗为准。

        # 3. 自动放野判断（第 X 回合 OR 贡献 >= Y）
        if item and bool(item.get("autoBackup", False)) and rid and not info.get("ready"):
            self._maybe_trigger_backup(item, rid, now)

        # 5. 自然超时兜底：战斗超过设定最长时长仍未结束，接受该结果并继续剩余自发
        stale_timeout = max(60, int(self.config.get("ah_battle_stale_timeout_s", 900)))
        if self._battle_entered_at > 0 and (now - self._battle_entered_at) >= stale_timeout:
            self.log.warn("AutoHost", f"[{lbl}] 战斗已达兜底超时 {stale_timeout}s → 接受超时结果，继续执行剩余计划")
            self._record_completed_raid(active_qid, rid, source="超时结束兜底")
            self._advance_or_finish(reason="战斗超时结束")

    def _tick_revisit(self, info: dict, cur_hash: str, active_qid: str, now: float) -> None:
        """河道堵车回访此前团灭未结自发场次：
        - 已进结算页 / 弹出结束或失败弹窗 / 被游戏重定向回 #quest/index 或 #mypage → 接受结局（含失败）入账并回河道；
        - 仍在战斗中未打完 → 尝试补点 1 次救援（若可点击且未冷却），随后立即回河道继续刷本。
        """
        page = str(info.get("page", "other"))
        popup = str(info.get("popupHeader", "") or "")
        body = str(info.get("popupBody", "") or "")
        combined = f"{popup} {body}"
        rid = _extract_raid_id(cur_hash) or self.active_raid_id

        # 1. 已跳转至结算页（含胜利、失败、/empty）
        if "#result" in cur_hash:
            self._start_main_settlement(raid_id=rid, source="回访进入结算页", already_on_result=True)
            return

        # 2. 战斗页提示已结束（含路人击杀 / 超时 / 败北）
        if (popup or body) and any(kw in combined for kw in _RAID_ENDED_KEYWORDS):
            self._start_main_settlement(raid_id=rid, source=f"回访结束弹窗:{popup or 'ended'}")
            return

        # 3. 跳转 #raid_multi/{rid} 后被 GBF 重定向至 #quest/index 或 #mypage → 该自发场次已结束/过期，接受结局并入账
        if (
            (cur_hash.startswith("#quest/index") or cur_hash.startswith("#mypage"))
            and (now - self._phase_entered_at) >= self.REVISIT_REDIRECT_CONFIRM_S
        ):
            self.log.info("AutoHost", f"回访团灭自发被游戏重定向至 {cur_hash} → 确认场次已结束（接受结局，计入自发次数）")
            self._record_completed_raid(active_qid, self.active_raid_id, source="回访重定向确认已结束(接受结局)")
            self._return_to_river_after_jam(reason="回访确认场次已结束", keep_wiped_jam=False)
            return

        # 4. 兜底回访选召页且干净加载（无进行中冲突弹窗）→ 说明前一场团灭自发已彻底结束
        if (
            page == "supporter"
            and _extract_supporter_qid(cur_hash) == active_qid
            and not popup
            and not body
            and (now - self._phase_entered_at) >= self.REVISIT_REDIRECT_CONFIRM_S
        ):
            self.log.info("AutoHost", f"回访选召页 #{active_qid} 无进行中冲突 → 确认前场团灭自发已结束（接受结局）")
            self._record_completed_raid(active_qid, self.active_raid_id, source="回访选召页确认已结束(接受结局)")
            self._return_to_river_after_jam(reason="回访确认前场已结束", keep_wiped_jam=False)
            return

        # 5. 仍在战斗页且未打完：稳定后补充尝试点 1 次救援（若可点击），随后回河道继续
        if page == "raid":
            with self._lock:
                if rid and not self.active_raid_id:
                    self.active_raid_id = rid
                    self._wiped_jam_raid_id = rid
                if self._revisit_raid_seen_at <= 0.0:
                    self._revisit_raid_seen_at = now
                seen_elapsed = now - self._revisit_raid_seen_at
                already_tried = self._revisit_backup_attempted or self._backup_running
                my_run_gen = self._run_gen
                eff_rid = self.active_raid_id or rid
                disallowed = self._revisit_assist_disallowed

            if seen_elapsed < self.REVISIT_SETTLE_DELAY_S or already_tried:
                return

            with self._lock:
                if self._revisit_backup_attempted or self._backup_running:
                    return
                self._revisit_backup_attempted = True
                self._backup_running = True

            item = self.get_item(active_qid)
            lbl = (item.get("name") if item else "") or f"#{active_qid}"

            def revisit_backup_worker() -> None:
                try:
                    if disallowed:
                        self.log.info("AutoHost", f"插播回访 [{lbl}] 救援冷却中/不可发送（raid={eff_rid or '-'}）→ 先回河道继续抢本")
                    else:
                        ok = self.superkey.request_backup(expected_raid_id=eff_rid, dismiss_cheer_popup=True)
                        if ok:
                            with self._lock:
                                self.stats["backups"] += 1
                            self.log.info("AutoHost", f"插播回访 [{lbl}] 补发救援成功（raid={eff_rid or '-'}）→ 返回河道继续抢本")
                        else:
                            self.log.info("AutoHost", f"插播回访 [{lbl}] 救援暂不可点击或冷却中（raid={eff_rid or '-'}）→ 返回河道继续抢本")
                except Exception as exc:  # noqa: BLE001
                    self.log.warn("AutoHost", f"插播回访补援异常（raid={eff_rid or '-'}）: {exc}")
                finally:
                    should_return = False
                    with self._lock:
                        self._backup_running = False
                        if self._run_gen == my_run_gen and self.is_active and self.phase == "revisit":
                            should_return = True
                    if should_return and not self.captcha.is_active:
                        self._return_to_river_after_jam(reason=f"回访补援结束({lbl})", keep_wiped_jam=True)

            threading.Thread(target=revisit_backup_worker, name="ah-revisit-backup", daemon=True).start()
            return

        # 6. 回访超时兜底：防止因网络卡顿一直滞留，先回河道继续
        if (now - self._phase_entered_at) >= self.REVISIT_TIMEOUT_S:
            self.log.warn("AutoHost", f"回访团灭自发 #{active_qid} 超过 {self.REVISIT_TIMEOUT_S:.0f}s 未完成探测 → 先返回河道继续")
            self._return_to_river_after_jam(reason="回访超时先回河道", keep_wiped_jam=True)

    def _maybe_trigger_backup(self, item: dict[str, Any], raid_id: str, now: float) -> None:
        with self._lock:
            if raid_id in self._backup_sent_raids or self._backup_running:
                return
            if (now - self._backup_last_try_at) < 4.0:
                return

        req_turn = int(item.get("backupTurn", 0) or 0)
        req_honor = int(item.get("backupHonor", 0) or 0)
        st = self.tracker.get_raid(raid_id)
        cur_turn = max(1, int(st.server_turn)) if st else 1
        cur_honor = float(st.total_honor) if st else 0.0

        # 「第 X 回合或者贡献满 Y 后放野」：均为 0 则进本立刻放野；任一设值则满足其一即触发
        if req_turn <= 0 and req_honor <= 0:
            triggered = True
            reason_txt = "进本即放野"
        else:
            turn_hit = req_turn > 0 and cur_turn >= req_turn
            honor_hit = req_honor > 0 and cur_honor >= req_honor
            triggered = turn_hit or honor_hit
            if turn_hit:
                reason_txt = f"达到第 {cur_turn}/{req_turn} 回合"
            elif honor_hit:
                reason_txt = f"贡献达到 {cur_honor / 10000.0:.2f}万/{req_honor / 10000.0:.2f}万"
            else:
                reason_txt = ""

        if not triggered:
            return

        with self._lock:
            self._backup_running = True
            self._backup_last_try_at = now
        self.log.info("AutoHost", f"触发自动放野（raid={raid_id}, {reason_txt}），交由 SuperKey 执行两步点击…")

        def worker() -> None:
            try:
                ok = self.superkey.request_backup(expected_raid_id=raid_id)
                if ok:
                    with self._lock:
                        self._backup_sent_raids.add(raid_id)
                        self.stats["backups"] += 1
                    self.log.info("AutoHost", f"自动放野完成（raid={raid_id}）")
            except Exception as exc:  # noqa: BLE001
                self.log.warn("AutoHost", f"自动放野执行异常（raid={raid_id}）: {exc}")
            finally:
                with self._lock:
                    self._backup_running = False

        threading.Thread(target=worker, name="ah-backup", daemon=True).start()
