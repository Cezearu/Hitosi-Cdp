"""河道自动加入模块（AutoJoinModule）— 闭区间筛选、相关性刷新、一体化补豆闭环、可靠战斗心跳与自动回归。

核心职责：
  1. 禁用即重置：关闭 autojoin_enabled 立刻清空所有抢本追踪、补豆、堵车与循环状态；
  2. 河道扫描（#quest/assist）：
     - 闭区间匹配：hpMin <= hp <= hpMax 且 currentPlayers < maxPlayers；
     - 基于 session.origin 动态拼装 supporter_raid URL（零硬编码域名）；
     - Slot 1~4 相关性门控：仅当激活 slot 启用且空列表或含配置相关副本但不达标时才刷新；
     - DOM/URL 不匹配连续 15 次自动 reload 重绘；
  3. 选人页异常处理（#quest/supporter_raid）：
     - 验证码最高优先级由 CaptchaGuard 统一打断；
     - 不受自动回归开关控制：「処理待機」刷新、「副本已结束」回河道、BP 不足一体化补豆、堵车超时回河道；
     - 受自动回归开关控制：「確認(满员)」延时回河道、「エラー」弹窗（BP不足→补豆 / BP足→刷新 / 二次→回河道）；
  4. 河道原地自动补豆（优先于抢本，无需绕道 #quest/extra）：
     - 河道开启时在 #quest/assist 顶部直接读取 BP，BP ≤ 阈值（默认 2）立即原地调用 SuperKey.refill_bp()；
     - 补豆确认完成后刷新一次河道继续扫描；
     - 若在选人页仍遇 BP 不足（如 3~4 BP 误进 5 BP 本），直接回河道清弹窗后原地补豆并刷新；
  5. 战斗页监控与自动回归（周回锁定时一律让位）：
     - WIN 信号（含多人本 redirect 指向 result 兜底）→ 回河道；
     - 意外落入 #result / #result_multi/empty → 回河道；
     - 战斗页「エラー」弹窗（典型：结算窗先结算完）→ 首次 F5，二次回河道；
     - 团灭检测（1号位 HP=0 持续超时）→ 回河道；
     - 可靠战斗终极无心跳（基于网络战斗包 + 回合/Boss血量/角色HP指纹变化，零假心跳，超时自由可调）。
"""

from __future__ import annotations

import collections
import json
import random
import re
import threading
import time
from typing import Any, Callable

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.cdp import CdpError
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import ApiJsonEvent, BattleActionEvent, BattleStartEvent, NetworkBus
from core.raid_db import RaidCatalog, normalize_text
from core.session import GbfSession
from modules.superkey import SuperKeyModule

__all__ = ["AutoJoinModule", "DETECT_ASSIST_JS"]

_CYCLE_ID_RE = re.compile(r"#(?:quest/supporter_raid|raid(?:_multi)?)/([\w-]+)")
_RESULT_ID_RE = re.compile(r"#result(?:_multi)?/(?:empty/)?([\w-]+)")

# 选人页「副本已结束」常见日文弹窗正文关键词（含实测日志捕获）
_RAID_ENDED_KEYWORDS = (
    "このバトルは終了しました",
    "すでに終了",
    "終了しています",
    "終了している",
    "バトルは既に終了",
    "討伐されました",
)

# 河道页轻量只读探测（一次评估拿回顶部 BP、Slot 状态、空列表标记与所有可见副本）
DETECT_ASSIST_JS = r"""
(() => {
  const hash = location.hash || '';
  if (hash.indexOf('#quest/assist') === -1) {
    return JSON.stringify({ onAssist: false, hash });
  }
  const vis = el => {
    if (!el) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0;
  };
  const bpValEl = document.querySelector('.prt-user-bp-value');
  let bp = null;
  if (bpValEl) {
    const bpRaw = bpValEl.getAttribute('data-current-bp');
    if (bpRaw !== null && /^\d+$/.test(bpRaw)) {
      bp = parseInt(bpRaw, 10);
    } else {
      const m = (bpValEl.textContent || '').match(/\d+/);
      if (m) bp = parseInt(m[0], 10);
    }
  }
  const bpBtn = document.querySelector('.prt-user-bp');
  const br = bpBtn ? bpBtn.getBoundingClientRect() : null;
  const bpBox = (br && br.width > 10 && br.height > 10 && vis(bpBtn))
    ? { x: br.left, y: br.top, w: br.width, h: br.height }
    : null;

  const activeSlots = [];
  for (let i = 1; i <= 4; i++) {
    if (document.querySelector('.btn-search-switch.slot' + i + '.active')) {
      activeSlots.push('slot' + i);
    }
  }
  const noMsgEl = document.querySelector('.txt-lead.txt-no-search-target');
  const hasNoRaidsEl = noMsgEl !== null;
  const hasNoRaidsMsg = !!(noMsgEl && (noMsgEl.textContent || '').indexOf('参加できるマルチバトルはありません') !== -1);

  const raids = [];
  const nodes = document.querySelectorAll('.btn-multi-raid.lis-raid.search');
  for (const r of nodes) {
    const hpEl = r.querySelector('.prt-raid-gauge-inner');
    const plEl = r.querySelector('.prt-flees-in');
    const hp = hpEl ? (parseInt(hpEl.style.width, 10) || 0) : 0;
    const players = plEl ? (parseInt((plEl.textContent || '').split('/')[0], 10) || 0) : 0;
    raids.push({
      raidId: r.dataset.raidId || '',
      questId: r.dataset.questId || '',
      bp: r.dataset.bp || '',
      chapterName: r.dataset.chapterName || '',
      hp,
      players,
    });
  }
  return JSON.stringify({
    onAssist: true,
    hash,
    bp,
    bpBox,
    vw: innerWidth,
    vh: innerHeight,
    activeSlots,
    hasNoRaidsEl,
    hasNoRaidsMsg,
    raids,
  });
})()
"""


class AutoJoinModule:
    RESCUE_COOLDOWN_S = 30.0
    DOM_MISMATCH_THRESHOLD = 15
    CUSTOM_RELOAD_DEBOUNCE_S = 0.40
    MAX_CUSTOM_RAIDS = 30
    TRAFFIC_JAM_SETTLE_GOAL = 1
    REPAIR_WIPE_CONFIRM_S = 6.0
    MAX_LOCKOUT_BUFFER_S = 15.0

    def __init__(
        self,
        session: GbfSession,
        network: NetworkBus,
        navigator: Navigator,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        superkey: SuperKeyModule,
        is_loop_locked: Callable[[], bool] | None = None,
        is_autohost_active: Callable[[], bool] | None = None,
        on_jam_trigger: Callable[[int, int], bool] | None = None,
        tracker: BattleTracker | None = None,
        raid_db: RaidCatalog | None = None,
    ) -> None:
        self.session = session
        self.network = network
        self.navigator = navigator
        self.config = config
        self.log = logger
        self.captcha = captcha
        self.superkey = superkey
        self.raid_db = raid_db
        self._is_loop_locked = is_loop_locked or (lambda: False)
        self._is_autohost_active = is_autohost_active or (lambda: False)
        self._on_jam_trigger = on_jam_trigger
        # 确保 BattleTracker 始终先于 AutoJoin 收到 NetworkBus 事件（先累加贡献/回合再做撤退裁决）
        self.tracker = tracker if tracker is not None else BattleTracker(network)
        self.tracker.preload_quest_bindings(self.config.get("autojoin_raid_configs", []) or [])

        self._lock = threading.Lock()
        self.auto_return_pending = False
        self.cycle_active = False
        self.cycle_raid_id = ""
        self.cycle_phase = ""
        self._error_reloaded = False
        self._last_heartbeat = time.monotonic()
        self._last_rescue_at = 0.0
        self._wiped_since: float | None = None
        self._last_battle_sig: tuple | None = None

        # 河道扫描状态
        self._next_scan_at = 0.0
        self._assist_refresh_pending = False
        self._mismatch_count = 0
        self._no_relevant_logged = False

        # 选人页处理状态
        self._bp_checked_hash = ""
        self._handled_popup_hash = ""
        self._traffic_jam_url = ""
        self._traffic_jam_since: float | None = None
        self._traffic_jam_settled_ids: set[str] = set()
        self._jam_timestamps: collections.deque[float] = collections.deque()
        self._last_popup_act_at = 0.0

        # 活跃参战池（追踪通过河道参战进本、尚未确认结束的 raid_id，避免收菜间歇旧未领取误判释放坑位）
        self._pending_assist_join_ids: dict[str, float] = {}
        self._active_assist_raids: dict[str, float] = {}
        self._finished_assist_ids: dict[str, float] = {}
        self._jam_watch_snapshot: set[str] = set()
        self._jam_watch_tracked_count: int = 0
        self._jam_watch_post_finished_ids: set[str] = set()
        self._jam_watch_nonhost_settled_ids: set[str] = set()
        self._wake_autocollect: Callable[[str], None] | None = None
        self._get_unclaimed_count_fn: Callable[[], int] = lambda: 0

        # 河道修车模式状态（与堵车自动自发互斥）
        self.repair_active: bool = False
        self.repair_raid_id: str = ""
        self._repair_wiped_ids: dict[str, float] = {}
        self._repair_saved_sk_state: dict[str, Any] | None = None
        self._repair_jam_due_at: float | None = None

        # 原地补豆闭环状态
        self._bp_refill_running = False
        self._bp_refill_retry_after = 0.0

        # 结算页宽松缓冲 & 残余弹回认领（防在途 XHR 弹回 #result_multi/empty 卡死）
        self._last_returned_raid_id = ""
        self._last_returned_at = 0.0
        self._result_return_pending = False
        self._returning_battle_raid_id = ""
        # 记录归属 AutoJoin 的 raidId（仅从河道/战斗页进入登记，绝不误认用户手动翻看的历史结算页）
        self._owned_raid_ids: dict[str, float] = {}
        # 记录后台自动收菜已确认结束的 raidId（跨标签页即时联动）
        self._external_finished_ids: dict[str, float] = {}

        # 河道速刷模式（A 出去后无 WIN/无结算则 F5 刷新跳过攻击动画，与回河道严格仲裁防打架）
        self._battle_ended_ev = threading.Event()
        self._fast_refresh_lock = False
        self._fast_refresh_gen = 0
        self._last_fast_reload_at = 0.0

        # 河道定制化刷新状态（按 raid_id 持久化，中途 F5 不清零）
        self._custom_states: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()

        self.stats = {
            "joined": 0,
            "returned": 0,
            "bp_flows": 0,
            "rescues": 0,
            "fast_reloads": 0,
            "custom_reloads": 0,
            "custom_retreats": 0,
            "repairs": 0,
        }

        self.config.subscribe(self._on_config_changed)
        self.session.add_hash_listener(self._on_hash_changed)
        self.network.subscribe_request_sent(self._on_request_sent)
        self.network.subscribe_battle_start(self._on_battle_start)
        self.network.subscribe_battle_action(self._on_battle_action)
        self.network.subscribe_api_json(self._on_api_json)

    # ---------------- properties ----------------

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("autojoin_enabled", False))

    @property
    def auto_return_enabled(self) -> bool:
        return bool(self.config.get("autojoin_auto_return", True))

    @property
    def fast_refresh_enabled(self) -> bool:
        return bool(self.config.get("autojoin_fast_refresh", False))

    @property
    def repair_mode_enabled(self) -> bool:
        return bool(self.config.get("autojoin_repair_mode", False))

    @property
    def is_refilling_bp(self) -> bool:
        return self._bp_refill_running

    @property
    def assist_url(self) -> str:
        return f"{self.session.origin}/#quest/assist"

    @property
    def extra_url(self) -> str:
        return f"{self.session.origin}/#quest/extra"

    @staticmethod
    def extract_raid_id(hash_str: str) -> str:
        m = _CYCLE_ID_RE.search(hash_str or "")
        return m.group(1) if m else ""

    @staticmethod
    def extract_result_raid_id(hash_str: str) -> str:
        """从 #result_multi/<id> 或 #result_multi/empty/<id> 提取数字 raid_id（排除历史详情页 detail）。"""
        h = str(hash_str or "")
        if "#result_multi/detail/" in h:
            return ""
        m = _RESULT_ID_RE.search(h)
        rid = m.group(1) if m else ""
        return rid if rid.isdigit() else ""

    def set_autohost_hooks(
        self,
        *,
        is_autohost_active: Callable[[], bool] | None = None,
        on_jam_trigger: Callable[[int, int], bool] | None = None,
    ) -> None:
        if is_autohost_active is not None:
            self._is_autohost_active = is_autohost_active
        if on_jam_trigger is not None:
            self._on_jam_trigger = on_jam_trigger

    def set_autocollect_wake_hook(self, fn: Callable[[str], None] | None) -> None:
        self._wake_autocollect = fn

    def set_unclaimed_count_getter(self, fn: Callable[[], int] | None) -> None:
        self._get_unclaimed_count_fn = fn or (lambda: 0)

    def _get_unclaimed_count(self) -> int:
        try:
            return max(0, int(self._get_unclaimed_count_fn() or 0))
        except Exception:  # noqa: BLE001
            return 0

    @property
    def is_in_traffic_jam(self) -> bool:
        with self._lock:
            return self._traffic_jam_since is not None

    # ---------------- active assist raid slot tracking (精准堵车坑位追踪) ----------------

    ACTIVE_ASSIST_TTL_S = 5400.0
    FINISHED_ASSIST_TTL_S = 900.0
    PENDING_JOIN_TTL_S = 120.0

    def _prune_assist_sets_unlocked(self, now: float) -> None:
        for k in [k for k, ts in self._pending_assist_join_ids.items() if now - ts > self.PENDING_JOIN_TTL_S]:
            self._pending_assist_join_ids.pop(k, None)
        for k in [k for k, ts in self._active_assist_raids.items() if now - ts > self.ACTIVE_ASSIST_TTL_S]:
            self._active_assist_raids.pop(k, None)
        for k in [k for k, ts in self._finished_assist_ids.items() if now - ts > self.FINISHED_ASSIST_TTL_S]:
            self._finished_assist_ids.pop(k, None)
        for k in [k for k, ts in self._repair_wiped_ids.items() if now - ts > self.ACTIVE_ASSIST_TTL_S]:
            self._repair_wiped_ids.pop(k, None)

    def _remember_pending_assist_join(self, raid_id: str) -> None:
        rid = str(raid_id or "").strip()
        if not rid or not rid.isdigit():
            return
        now = time.monotonic()
        with self._lock:
            self._prune_assist_sets_unlocked(now)
            self._pending_assist_join_ids[rid] = now

    def _mark_assist_raid_active(self, raid_id: str) -> None:
        rid = str(raid_id or "").strip()
        if not rid or not rid.isdigit():
            return
        if self.network.is_trial_raid(rid):
            return
        now = time.monotonic()
        with self._lock:
            self._prune_assist_sets_unlocked(now)
            if rid in self._finished_assist_ids:
                return
            self._active_assist_raids[rid] = now
            self._pending_assist_join_ids.pop(rid, None)

    def _mark_assist_raid_finished(self, raid_id: str, *, stage: str = "main") -> None:
        rid = str(raid_id or "").strip()
        if not rid or not rid.isdigit():
            return
        now = time.monotonic()
        with self._lock:
            self._prune_assist_sets_unlocked(now)
            was_in_snapshot = rid in self._jam_watch_snapshot
            self._active_assist_raids.pop(rid, None)
            self._pending_assist_join_ids.pop(rid, None)
            self._repair_wiped_ids.pop(rid, None)
            self._finished_assist_ids[rid] = now
            if self._jam_watch_tracked_count < 3:
                if stage == "result" or was_in_snapshot:
                    self._jam_watch_post_finished_ids.add(rid)
            if stage == "result" and was_in_snapshot:
                self._jam_watch_nonhost_settled_ids.add(rid)

    def _on_request_sent(self, url: str, path: str, post_data: str | None) -> None:
        if "/quest/raid_deck_data_create" not in (path or "") or not post_data:
            return
        try:
            req = json.loads(post_data)
        except ValueError:
            return
        if isinstance(req, dict):
            rid = str(req.get("raid_id") or "").strip()
            if rid.isdigit():
                self._remember_pending_assist_join(rid)

    def begin_jam_slot_watch(self) -> tuple[int, int]:
        """堵车触发瞬间快照当前活跃参战集合 S，并立即唤醒后台收菜查清积压未领取。
        返回 (快照大小 |S|, 预计需清理才释放1个真坑位的最少场次)。
        """
        now = time.monotonic()
        with self._lock:
            self._prune_assist_sets_unlocked(now)
            self._jam_watch_snapshot = set(self._active_assist_raids.keys())
            self._jam_watch_tracked_count = len(self._jam_watch_snapshot)
            self._jam_watch_post_finished_ids.clear()
            self._jam_watch_nonhost_settled_ids.clear()
            snap_cnt = self._jam_watch_tracked_count
        if self._wake_autocollect is not None:
            try:
                self._wake_autocollect("河道堵车立即查菜")
            except Exception:  # noqa: BLE001
                pass
        need_clear = max(1, snap_cnt - 2) if snap_cnt >= 3 else 1
        return snap_cnt, need_clear

    def _is_jam_slot_freed_unlocked(self, *, unclaimed_count: int = 0) -> tuple[bool, str]:
        """无锁内部版：调用方必须已持有 self._lock。"""
        if unclaimed_count >= 5:
            return False, f"未领取已满 {unclaimed_count}/5，等待收菜清出空位"
        now = time.monotonic()
        self._prune_assist_sets_unlocked(now)
        if self._jam_watch_tracked_count >= 3:
            remaining = len(self._jam_watch_snapshot.intersection(self._active_assist_raids.keys()))
            if remaining <= 2:
                freed = max(1, 3 - remaining)
                return True, f"活跃参战降至 {remaining}/3（已释放≥{freed}个真坑位）"
            return False, f"真实参战仍满（快照剩 {remaining} 场待结，原记录 {self._jam_watch_tracked_count} 场）"
        settled_cnt = len(self._jam_watch_post_finished_ids)
        if settled_cnt >= 1:
            return True, f"堵车后已确认结算 {settled_cnt} 场"
        return False, "等待收菜确认空位（0/1）"

    def is_jam_slot_freed(self, *, unclaimed_count: int = 0) -> tuple[bool, str]:
        """判定堵车后是否已至少释放 1 个真实参战坑位（且未触发 5 未领取上限）。"""
        with self._lock:
            return self._is_jam_slot_freed_unlocked(unclaimed_count=unclaimed_count)

    def reconcile_empty_unclaimed(self) -> int:
        """当后台收菜在稳定渲染后确认未领取列表为空时，裁剪超过 GBF 3 本硬上限的陈旧幽灵记录。

        原理：GBF 同时参战上限严格为 3；当未领取列表确认为 0 时，不可能再有“刚死但收菜尚未扫到”的旧本，
        因此活跃池中超出最近 3 场的更早条目必然已结算/过期（例如手机端手动收菜或异常漏检）。
        """
        now = time.monotonic()
        evicted: list[str] = []
        with self._lock:
            self._prune_assist_sets_unlocked(now)
            if len(self._active_assist_raids) <= 3:
                return 0
            ordered = sorted(self._active_assist_raids.items(), key=lambda kv: kv[1])
            excess = len(ordered) - 3
            for rid, _ts in ordered[:excess]:
                self._active_assist_raids.pop(rid, None)
                self._finished_assist_ids[rid] = now
                self._jam_watch_snapshot.discard(rid)
                evicted.append(rid)
            if self._jam_watch_tracked_count > 3:
                self._jam_watch_tracked_count = len(self._jam_watch_snapshot)
        if evicted:
            self.log.info(
                "AutoJoin",
                f"收菜确认未领取为空，自动清理 {len(evicted)} 条超限残留活跃记录（{', '.join(evicted)}），活跃池校准为 3/3",
            )
        return len(evicted)

    def get_active_assist_count(self) -> int:
        now = time.monotonic()
        with self._lock:
            self._prune_assist_sets_unlocked(now)
            return len(self._active_assist_raids)

    # ---------------- 河道修车模式（堵车时切回最早未团灭在途本维持 FA/点攻击） ----------------

    def _pick_repair_candidate_unlocked(self, now: float) -> str:
        """从本机活跃参战池中按参战先后挑最早且尚未团灭的 raid_id；无可用候选返回空串。"""
        self._prune_assist_sets_unlocked(now)
        ordered = sorted(self._active_assist_raids.items(), key=lambda kv: kv[1])
        for rid, _ts in ordered:
            if rid not in self._repair_wiped_ids and rid not in self._finished_assist_ids:
                return rid
        return ""

    def _enter_repair_mode(self, raid_id: str) -> None:
        rid = str(raid_id or "").strip()
        if not rid:
            return
        with self._lock:
            self._traffic_jam_since = None
            self._traffic_jam_url = ""
            self._traffic_jam_settled_ids.clear()
            self._repair_jam_due_at = None
            self.repair_active = True
            self.repair_raid_id = rid
            self.cycle_active = True
            self.cycle_raid_id = rid
            self.cycle_phase = "raid"
            self.auto_return_pending = True
            self._error_reloaded = False
            self._wiped_since = None
            self._last_battle_sig = None
            self._fast_refresh_lock = False
            self._fast_refresh_gen += 1
            self._battle_ended_ev.clear()
            self._returning_battle_raid_id = ""
            if self._repair_saved_sk_state is None:
                self._repair_saved_sk_state = {
                    "was_enabled": bool(self.superkey.enabled),
                    "prev_mode": str(self.superkey.mode or "attack"),
                }
        self._mark_raid_owned(rid)
        self._touch_heartbeat()
        self.stats["repairs"] = self.stats.get("repairs", 0) + 1

        # 修车期间临时接管 SuperKey 为 FULL + 无 FA 按钮回落点攻击（不冻结倒计时）
        self.superkey.set_repair_fallback(True)
        if not self.superkey.enabled:
            self.superkey.start("full")
        elif self.superkey.mode != "full":
            self.superkey.set_mode("full")

        target_url = f"{self.session.origin}/#raid_multi/{rid}"
        self.log.info("AutoJoin", f"修车模式启动：切入最早在途副本 #{rid}（维持 FA / 无 FA 回落点攻擊）")
        self.navigator.cancel_pending()
        self.navigator.jump_now(target_url, reason=f"AutoJoin:修车进入:{rid}")

    def _exit_repair_mode(
        self,
        *,
        reason: str = "",
        mark_wiped: bool = False,
        return_to_assist: bool = False,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            was_repair = self.repair_active
            rid = self.repair_raid_id
            saved = self._repair_saved_sk_state
            self.repair_active = False
            self.repair_raid_id = ""
            self._repair_saved_sk_state = None
            self._repair_jam_due_at = None
            if mark_wiped and rid:
                self._repair_wiped_ids[rid] = now

        if not was_repair and saved is None:
            return

        self.superkey.set_repair_fallback(False)
        if saved is not None:
            if saved.get("was_enabled"):
                if self.superkey.enabled:
                    prev_mode = str(saved.get("prev_mode") or "attack")
                    if self.superkey.mode != prev_mode:
                        self.superkey.set_mode(prev_mode)
            else:
                if self.superkey.enabled:
                    self.superkey.stop(f"修车结束:{reason or '完成'}")

        if reason:
            tag = "团灭记账" if mark_wiped else "结束"
            self.log.info("AutoJoin", f"修车模式{tag}（#{rid or '-'}，{reason}）")

        if return_to_assist:
            self._clear_cycle()
            self.auto_return_pending = False
            self.stats["returned"] += 1
            self.navigator.cancel_pending()
            self.navigator.jump_now(self.assist_url, reason=f"AutoJoin:修车回河道:{reason or '完成'}")

    def exit_repair_if_active(self, reason: str = "") -> None:
        """供外部（如 SuperKey 定时到停机）安全退出修车态，避免残留修车接管。"""
        if self.repair_active or self._repair_saved_sk_state is not None:
            self._exit_repair_mode(reason=reason, mark_wiped=False, return_to_assist=False)

    def _is_yielded(self) -> bool:
        return bool(self._is_loop_locked() or self._is_autohost_active())

    def get_jam_window_status(self) -> tuple[int, int, int]:
        """返回 (当前滑动窗内堵车次数, 触发阈值, 时间窗分钟数)。"""
        window_min = max(1, int(self.config.get("ah_jam_window_min", 10)))
        threshold = max(1, int(self.config.get("ah_jam_threshold", 3)))
        cutoff = time.monotonic() - window_min * 60.0
        with self._lock:
            while self._jam_timestamps and self._jam_timestamps[0] < cutoff:
                self._jam_timestamps.popleft()
            cnt = len(self._jam_timestamps)
        return cnt, threshold, window_min

    # ---------------- state reset (禁用即重置) ----------------

    def reset_all_state(self, *, reason: str = "") -> None:
        self._exit_repair_mode(reason="", mark_wiped=False, return_to_assist=False)
        with self._lock:
            self.auto_return_pending = False
            self.cycle_active = False
            self.cycle_raid_id = ""
            self.cycle_phase = ""
            self._error_reloaded = False
            self._wiped_since = None
            self._last_battle_sig = None
            self._assist_refresh_pending = False
            self._mismatch_count = 0
            self._no_relevant_logged = False
            self._bp_checked_hash = ""
            self._handled_popup_hash = ""
            self._traffic_jam_url = ""
            self._traffic_jam_since = None
            self._traffic_jam_settled_ids.clear()
            self._repair_jam_due_at = None
            self._repair_wiped_ids.clear()
            self._jam_timestamps.clear()
            self._bp_refill_retry_after = 0.0
            self._last_returned_raid_id = ""
            self._last_returned_at = 0.0
            self._result_return_pending = False
            self._returning_battle_raid_id = ""
            self._owned_raid_ids.clear()
            self._fast_refresh_lock = False
            self._fast_refresh_gen += 1
            self._battle_ended_ev.set()
            self._custom_states.clear()
        if reason:
            self.log.debug("AutoJoin", f"状态已重置（{reason}）")

    def _clear_cycle(self) -> None:
        with self._lock:
            self.cycle_active = False
            self.cycle_raid_id = ""
            self.cycle_phase = ""
            self._error_reloaded = False
            self._wiped_since = None
            self._last_battle_sig = None

    def _touch_heartbeat(self) -> None:
        with self._lock:
            self._last_heartbeat = time.monotonic()

    # ---------------- config & event callbacks ----------------

    def _on_config_changed(self, key: str, value: Any) -> None:
        if key == "autojoin_enabled" and not value:
            self.reset_all_state(reason="总开关关闭")
        elif key == "autojoin_repair_mode" and not value:
            self._exit_repair_mode(reason="修车开关已关闭", mark_wiped=False, return_to_assist=False)
        elif key == "autojoin_raid_configs" and isinstance(value, list):
            self.tracker.preload_quest_bindings(value)

    def _on_hash_changed(self, old_hash: str, new_hash: str) -> None:
        self._touch_heartbeat()
        m_sup = re.search(r"#quest/supporter_raid/(\d+)", new_hash or "")
        if m_sup:
            self._remember_pending_assist_join(m_sup.group(1))
        elif "#raid_multi/" in (new_hash or "") and "#result" not in (new_hash or ""):
            new_rid = self.extract_raid_id(new_hash)
            m_old_sup = re.search(r"#quest/supporter_raid/(\d+)", old_hash or "")
            if new_rid and m_old_sup and m_old_sup.group(1) == new_rid:
                self._mark_assist_raid_active(new_rid)
        elif "#result_multi/" in (new_hash or "") and "#result_multi/detail/" not in (new_hash or ""):
            res_rid = self.extract_result_raid_id(new_hash)
            if res_rid:
                self._mark_assist_raid_finished(res_rid, stage="main_result")

        with self._lock:
            self._assist_refresh_pending = False
            self._handled_popup_hash = ""
            # 路由变更或页面重载（#raid -> empty -> #raid）时解除同回合速刷锁，并打断上一轮挂起的速刷裁决
            self._fast_refresh_lock = False
            self._fast_refresh_gen += 1
            if "#raid" in new_hash and "#raid" not in old_hash:
                self._battle_ended_ev.clear()
            elif "#raid" not in new_hash:
                self._battle_ended_ev.set()
            if new_hash and "#quest/supporter_raid" not in new_hash:
                self._bp_checked_hash = ""
                self._traffic_jam_url = ""
                self._traffic_jam_since = None
                self._traffic_jam_settled_ids.clear()
                self._repair_jam_due_at = None

        if not self.enabled:
            return

        # 回到河道 → 正常收口
        if "#quest/assist" in new_hash:
            if self.repair_active:
                self._exit_repair_mode(reason="已回到河道", mark_wiped=False, return_to_assist=False)
            if self.cycle_active or self.auto_return_pending:
                self.log.debug("AutoJoin", "已回到河道，本轮循环正常结束")
            self.auto_return_pending = False
            self._clear_cycle()
            self._mismatch_count = 0
            self._no_relevant_logged = False
            return

        # 离开所有关键路径 → 清除残留抢本标记
        is_key_path = any(
            k in new_hash
            for k in ("#quest/assist", "#quest/supporter", "#quest/extra", "#raid", "#result")
        )
        if not is_key_path and self.auto_return_pending and not self.cycle_active:
            self.auto_return_pending = False
            self._clear_cycle()

    def _on_battle_start(self, ev: BattleStartEvent) -> None:
        if ev.raid_id:
            with self._lock:
                is_pending_assist = ev.raid_id in self._pending_assist_join_ids
            if is_pending_assist:
                self._mark_assist_raid_active(ev.raid_id)
        if self.cycle_active:
            self._touch_heartbeat()
            if ev.raid_id and not self.cycle_raid_id:
                self.cycle_raid_id = ev.raid_id

    @staticmethod
    def _claim_event(ev: BattleActionEvent) -> None:
        ev.claimed = True

    @staticmethod
    def was_event_claimed(ev: BattleActionEvent) -> bool:
        """供 SkillRefreshModule 查询：若河道定制化刷新/WIN 已认领该事件，则不再重复触发 F5。"""
        return bool(ev.claimed)

    def _get_custom_state(self, raid_id: str) -> dict[str, Any]:
        with self._lock:
            st = self._custom_states.get(raid_id)
            if st is not None:
                self._custom_states.move_to_end(raid_id)
                return st
            st = {
                "skill_refreshes": 0,
                "summon_refreshes": 0,
                "retreat_triggered": False,
                "last_action_reload_at": 0.0,
            }
            self._custom_states[raid_id] = st
            while len(self._custom_states) > self.MAX_CUSTOM_RAIDS:
                self._custom_states.popitem(last=False)
            return st

    @staticmethod
    def _has_custom_rule(cfg: dict[str, Any]) -> bool:
        return bool(
            cfg.get("summonRefresh", False)
            or int(cfg.get("skillRefreshCount", 0) or 0) > 0
            or int(cfg.get("retreatTurns", 0) or 0) > 0
            or int(cfg.get("minHonor", 0) or 0) > 0
        )

    @staticmethod
    def _config_matches_raid(
        cfg: dict[str, Any],
        *,
        chapter_name: str = "",
        quest_id: str = "",
    ) -> bool:
        cfg_qid = str(cfg.get("questId") or "").strip()
        qid = str(quest_id or "").strip()
        if cfg_qid and qid and cfg_qid == qid:
            return True
        cfg_name = str(cfg.get("name") or "").strip()
        cname = str(chapter_name or "").strip()
        if cfg_name and cname:
            if cfg_name == cname:
                return True
            if normalize_text(cfg_name) == normalize_text(cname):
                return True
        return False

    def _resolve_raid_config(self, raid_id: str, quest_id: str = "") -> dict[str, Any] | None:
        chapter_name = self.tracker.resolve_chapter_name(raid_id, quest_id)
        configs: list[dict[str, Any]] = self.config.get("autojoin_raid_configs", []) or []
        for cfg in configs:
            if cfg.get("enabled", True) and self._config_matches_raid(
                cfg, chapter_name=chapter_name, quest_id=quest_id
            ):
                return cfg
        return None

    def _learn_quest_id(self, chapter_name: str, quest_id: str) -> None:
        """首次在河道命中某 Boss 时自动学习并缓存其 questId，方便后续手动进本也能识别定制规则。"""
        cname = str(chapter_name or "").strip()
        qid = str(quest_id or "").strip()
        if not cname or not qid:
            return
        configs: list[dict[str, Any]] = self.config.get("autojoin_raid_configs", []) or []
        changed = False
        cname_norm = normalize_text(cname)
        for cfg in configs:
            cfg_name = str(cfg.get("name") or "").strip()
            if (cfg_name == cname or (cname_norm and normalize_text(cfg_name) == cname_norm)) and str(cfg.get("questId") or "") != qid:
                cfg["questId"] = qid
                changed = True
                break
        if changed:
            self.config.set("autojoin_raid_configs", configs)

    def get_live_raid_progress(self) -> dict[str, Any] | None:
        """供 UI 展示当前/最近河道战斗的实时回合、贡献与动作刷新进度。"""
        cur_hash = self.session.current_hash or ""
        rid = self.extract_raid_id(cur_hash) if "#raid_multi/" in cur_hash else ""
        st = self.tracker.get_raid(rid) if rid else self.tracker.get_current_raid()
        if st is None:
            return None
        cfg = self._resolve_raid_config(st.raid_id, st.quest_id)
        with self._lock:
            cst = dict(self._custom_states.get(st.raid_id) or {})
        return {
            "in_raid": bool("#raid_multi/" in cur_hash and rid == st.raid_id),
            "raid_id": st.raid_id,
            "chapter_name": st.chapter_name or (cfg.get("name", "") if cfg else "") or st.boss_name,
            "completed_turns": st.completed_turns,
            "retreat_turns": int(cfg.get("retreatTurns", 0) or 0) if cfg else 0,
            "total_honor": st.total_honor,
            "min_honor": int(cfg.get("minHonor", 0) or 0) if cfg else 0,
            "skill_refreshes": int(cst.get("skill_refreshes", 0)),
            "skill_refresh_limit": int(cfg.get("skillRefreshCount", 0) or 0) if cfg else 0,
            "summon_refreshes": int(cst.get("summon_refreshes", 0)),
            "summon_refresh": bool(cfg.get("summonRefresh", False)) if cfg else False,
            "has_custom_rule": bool(cfg and self._has_custom_rule(cfg)),
        }

    def _on_battle_action(self, ev: BattleActionEvent) -> None:
        if self.cycle_active:
            self._touch_heartbeat()
        # P0: 验证码最高优先级冻结
        if self.captcha.is_active:
            return
        # P1: 收到 WIN 信号最高优先走常规结束流程，绝不触发定制/技能刷新
        if ev.has_win:
            if ev.raid_id:
                self._mark_assist_raid_finished(ev.raid_id, stage="main_win")
            self._claim_event(ev)
            self._handle_battle_win(source=f"WIN:{ev.kind}")
            return
        # P1.5: 收到团灭信号（cmd="lose"）→ 立即中止挂起的 DOM 速刷裁决避免撞车；
        # 若正处于修车模式，标记该本已团灭并退出本次修车（未开自动胜利信时直接回河道，开了则由自动胜利信发信后回河道）
        if ev.has_lose:
            with self._lock:
                self._fast_refresh_lock = True
                self._fast_refresh_gen += 1
                self._battle_ended_ev.set()
                in_repair = self.repair_active
                rep_rid = self.repair_raid_id
            if in_repair and (not ev.raid_id or not rep_rid or str(ev.raid_id) == rep_rid):
                self._exit_repair_mode(
                    reason=f"团灭({ev.kind})",
                    mark_wiped=True,
                    return_to_assist=(not self.superkey.auto_cheer_enabled),
                )
            return
        # P2 ~ P4: 河道定制化刷新与撤退仲裁（修车期间屏蔽定制撤退、Q召刷与技能刷新）
        if self.repair_active:
            return
        self._handle_custom_battle_action(ev)

    def _handle_custom_battle_action(self, ev: BattleActionEvent) -> None:
        if not self.enabled or self._is_yielded():
            return
        cur_hash = self.session.current_hash or ""
        if "#raid_multi/" not in cur_hash or "#result" in cur_hash:
            return

        cur_id = str(ev.raid_id or self.extract_raid_id(cur_hash) or self.cycle_raid_id or "").strip()
        if not cur_id:
            return

        raid_state = self.tracker.get_raid(cur_id)
        quest_id = raid_state.quest_id if raid_state else ""
        cfg = self._resolve_raid_config(cur_id, quest_id)
        if cfg is None or not self._has_custom_rule(cfg):
            return

        # 若用户在开启河道后手动点进该配置副本，顺带认领归属确保撤退流程闭环
        if not self.cycle_active:
            self.cycle_active = True
            self.cycle_raid_id = cur_id
            self.cycle_phase = "raid"
            self.auto_return_pending = True
            self._mark_raid_owned(cur_id)

        cst = self._get_custom_state(cur_id)
        if cst["retreat_triggered"] or self._returning_battle_raid_id == cur_id:
            self._claim_event(ev)
            return

        boss_label = str(cfg.get("name") or cur_id)
        req_turns = int(cfg.get("retreatTurns", 0) or 0)
        req_honor = int(cfg.get("minHonor", 0) or 0)
        cur_turns = raid_state.completed_turns if raid_state else 0
        cur_honor = raid_state.total_honor if raid_state else 0.0

        # ---- P2: 达标撤退判定（回合数 + 最低贡献，0 表示不限） ----
        if req_turns > 0 or req_honor > 0:
            turn_ok = (req_turns <= 0) or (cur_turns >= req_turns)
            honor_ok = (req_honor <= 0) or (cur_honor >= req_honor)
            if turn_ok and honor_ok:
                cst["retreat_triggered"] = True
                self._claim_event(ev)
                self._schedule_custom_retreat(
                    cur_id=cur_id,
                    boss_label=boss_label,
                    cur_turns=cur_turns,
                    req_turns=req_turns,
                    cur_honor=cur_honor,
                    req_honor=req_honor,
                )
                return

        now = time.monotonic()

        # ---- P3: 动作刷新（Q召刷新 ON/OFF + 技能前 X 次刷新） ----
        if ev.kind == "summon" and bool(cfg.get("summonRefresh", False)):
            if (now - float(cst["last_action_reload_at"])) < self.CUSTOM_RELOAD_DEBOUNCE_S:
                return
            self._claim_event(ev)
            cst["summon_refreshes"] += 1
            cst["last_action_reload_at"] = now
            self.stats["custom_reloads"] += 1
            d_min = int(self.config.get("summon_refresh_delay_min", 150))
            d_max = max(d_min, int(self.config.get("summon_refresh_delay_max", 300)))
            delay_ms = random.randint(max(0, d_min), max(0, d_max))
            self.log.info(
                "CustomRefresh",
                f"召唤刷新 [{boss_label}] (第 {cst['summon_refreshes']} 次) → {delay_ms}ms 后 F5",
            )
            self.navigator.reload(
                expected_hash=cur_hash,
                delay_ms=delay_ms,
                reason=f"CustomRefresh:召唤:{boss_label}",
            )
            return

        if ev.kind == "ability":
            max_sk = int(cfg.get("skillRefreshCount", 0) or 0)
            if max_sk > 0 and int(cst["skill_refreshes"]) < max_sk:
                if (now - float(cst["last_action_reload_at"])) < self.CUSTOM_RELOAD_DEBOUNCE_S:
                    return
                self._claim_event(ev)
                cst["skill_refreshes"] += 1
                cst["last_action_reload_at"] = now
                self.stats["custom_reloads"] += 1
                d_min = int(self.config.get("skill_refresh_delay_min", 50))
                d_max = max(d_min, int(self.config.get("skill_refresh_delay_max", 150)))
                delay_ms = random.randint(max(0, d_min), max(0, d_max))
                self.log.info(
                    "CustomRefresh",
                    f"技能刷新 [{boss_label}] ({cst['skill_refreshes']}/{max_sk}) → {delay_ms}ms 后 F5",
                )
                self.navigator.reload(
                    expected_hash=cur_hash,
                    delay_ms=delay_ms,
                    reason=f"CustomRefresh:技能:{boss_label}",
                )
                return
            # 配额为 0 或已用完：不认领 ev，交由 SkillRefreshModule 判断是否命中特定技能清单
            return

        # ---- P4: A 出去结算且未达撤退线 → 确认无 WIN，直接快速 F5 进下一回合补刀 ----
        if ev.kind == "attack" and (req_turns > 0 or req_honor > 0):
            if (now - float(cst["last_action_reload_at"])) < self.CUSTOM_RELOAD_DEBOUNCE_S:
                return
            with self._lock:
                # 锁定本回合，避免旧版 DOM 速刷线程再重复发一次 F5
                self._fast_refresh_lock = True
                self._fast_refresh_gen += 1
                self._last_fast_reload_at = now
            cst["last_action_reload_at"] = now
            self.stats["custom_reloads"] += 1
            d_min = int(self.config.get("summon_refresh_delay_min", 150))
            d_max = max(d_min, int(self.config.get("summon_refresh_delay_max", 300)))
            delay_ms = random.randint(max(0, d_min), max(0, d_max))
            turn_txt = f"{cur_turns}/{req_turns}" if req_turns > 0 else f"{cur_turns}/∞"
            honor_txt = f"{cur_honor / 10000.0:.2f}万/{req_honor / 10000.0:.2f}万" if req_honor > 0 else f"{cur_honor / 10000.0:.2f}万"
            self.log.info(
                "CustomRefresh",
                f"未达撤退线 [{boss_label}]（回合 {turn_txt} | 贡献 {honor_txt}）→ {delay_ms}ms 后 F5 补刀",
            )
            self.navigator.reload(
                expected_hash=cur_hash,
                delay_ms=delay_ms,
                reason=f"CustomRefresh:补刀刷新:{boss_label}",
            )

    def _compute_lockout_return_delay_ms(self, raid_id: str, base_delay_ms: int) -> tuple[int, str]:
        """根据本场最近一次 A 出去的预估直前时长，计算折中缓冲后的回河道延迟（ms）。"""
        if not bool(self.config.get("aj_lockout_buffer_enabled", True)):
            return base_delay_ms, ""
        if self.tracker is None:
            return base_delay_ms, ""
        st = self.tracker.get_raid(raid_id) if raid_id else self.tracker.get_current()
        if st is None or st.last_lockout_sec <= 0.0 or st.last_attack_at <= 0.0:
            return base_delay_ms, ""

        elapsed = max(0.0, time.monotonic() - st.last_attack_at)
        transition_s = max(0.0, float(self.config.get("aj_lockout_transition_sec", 4.5) or 0.0))
        allow_s = max(0.0, float(self.config.get("aj_lockout_allow_sec", 0.5) or 0.0))
        deduct_s = transition_s + allow_s
        needed_s = st.last_lockout_sec - elapsed - deduct_s
        if needed_s <= 0.0:
            return base_delay_ms, ""

        clamped_s = min(self.MAX_LOCKOUT_BUFFER_S, needed_s)
        jitter_ms = random.randint(0, 180)
        wait_ms = int(round(clamped_s * 1000.0)) + jitter_ms
        final_ms = max(base_delay_ms, wait_ms)
        detail = f"[{st.last_attack_detail}]" if st.last_attack_detail else ""
        note = f"直前缓冲: 预估{st.last_lockout_sec:.2f}s{detail} - 抵扣{deduct_s:.1f}s"
        return final_ms, note

    def _interruptible_sleep(self, delay_ms: int) -> bool:
        """可中断睡眠：缓冲等待期间若关闭河道加入/触发验证码/周回锁定，立即中止返回 False。"""
        deadline = time.monotonic() + max(0, delay_ms) / 1000.0
        while True:
            if not self.enabled or self.captcha.is_active or self._is_yielded():
                return False
            rem = deadline - time.monotonic()
            if rem <= 0:
                return True
            time.sleep(min(0.05, rem))

    def _schedule_custom_retreat(
        self,
        *,
        cur_id: str,
        boss_label: str,
        cur_turns: int,
        req_turns: int,
        cur_honor: float,
        req_honor: int,
    ) -> None:
        with self._lock:
            if cur_id and self._returning_battle_raid_id == cur_id:
                return
            self._returning_battle_raid_id = cur_id or "__active__"
            self.auto_return_pending = False
            self._wiped_since = None
            self._last_returned_raid_id = cur_id or self.cycle_raid_id
            self._last_returned_at = time.monotonic()
            # 打断并作废任何挂起的速刷裁决与待执行刷新
            self._fast_refresh_gen += 1
            self._battle_ended_ev.set()

        self.navigator.cancel_pending()
        self._touch_heartbeat()
        if cur_id:
            self._mark_raid_owned(cur_id)
        self.stats["custom_retreats"] += 1
        self.stats["returned"] += 1

        d_min = int(self.config.get("custom_retreat_delay_min", 150))
        d_max = max(d_min, int(self.config.get("custom_retreat_delay_max", 350)))
        base_delay_ms = random.randint(max(0, d_min), max(0, d_max))
        delay_ms, lo_note = self._compute_lockout_return_delay_ms(cur_id, base_delay_ms)
        lo_suffix = f"（{lo_note}）" if lo_note else ""
        turn_txt = f"{cur_turns}/{req_turns}" if req_turns > 0 else f"{cur_turns}/∞"
        honor_txt = f"{cur_honor / 10000.0:.2f}万/{req_honor / 10000.0:.2f}万" if req_honor > 0 else f"{cur_honor / 10000.0:.2f}万"
        self.log.info(
            "CustomRefresh",
            f"达标撤退 [{boss_label}]（回合 {turn_txt} | 贡献 {honor_txt}）→ {delay_ms}ms 后跳回河道{lo_suffix}",
        )

        if delay_ms <= 0:
            ok = self.navigator.jump_now(self.assist_url, reason=f"CustomRefresh:撤退:{boss_label}")
            with self._lock:
                if self._returning_battle_raid_id == (cur_id or "__active__"):
                    self._returning_battle_raid_id = ""
                if not ok and cur_id:
                    st_c = self._custom_states.get(cur_id)
                    if st_c is not None:
                        st_c["retreat_triggered"] = False
            return

        def worker() -> None:
            jumped = False
            try:
                if not self._interruptible_sleep(delay_ms):
                    return
                now_h = self.session.current_hash or ""
                if "#quest/assist" in now_h:
                    jumped = True
                    return
                if cur_id and not self._is_same_or_non_battle_hash(now_h, cur_id):
                    jumped = True
                    self.log.debug("CustomRefresh", f"达标撤退取消：页面已切入新场次 ({now_h})")
                    return
                jumped = self.navigator.jump_now(self.assist_url, reason=f"CustomRefresh:撤退:{boss_label}")
            finally:
                with self._lock:
                    if self._returning_battle_raid_id == (cur_id or "__active__"):
                        self._returning_battle_raid_id = ""
                    if not jumped and cur_id:
                        st_c = self._custom_states.get(cur_id)
                        if st_c is not None:
                            st_c["retreat_triggered"] = False

        threading.Thread(target=worker, name="aj-custom-retreat", daemon=True).start()

    def _is_same_or_non_battle_hash(self, now_hash: str, expected_raid_id: str) -> bool:
        """延迟回河道前校验：若已抢入另一场 supporter_raid 或战斗，严禁把新场次踢回河道。"""
        if not expected_raid_id or not now_hash:
            return True
        now_rid = self.extract_raid_id(now_hash)
        if now_rid and now_rid != expected_raid_id:
            return False
        m_sup = re.search(r"#quest/supporter_raid/(\d+)", now_hash)
        if m_sup and m_sup.group(1) != expected_raid_id:
            return False
        return True

    def _mark_raid_owned(self, raid_id: str) -> None:
        if not raid_id:
            return
        now = time.monotonic()
        with self._lock:
            self._owned_raid_ids[raid_id] = now
            # 清理 3 分钟前的旧记录
            stale = [k for k, ts in self._owned_raid_ids.items() if now - ts > 180.0]
            for k in stale:
                self._owned_raid_ids.pop(k, None)

    def _is_raid_owned(self, raid_id: str) -> bool:
        if not raid_id:
            return False
        now = time.monotonic()
        with self._lock:
            ts = self._owned_raid_ids.get(raid_id)
            return ts is not None and (now - ts) <= 180.0

    def on_external_raid_finished(self, raid_id: str, stage: str = "unclaimed") -> None:
        """接收后台自动收菜（AutoCollect）的跨标签页通知：某 raidId 已出现在未领取列表或已完成结算。"""
        if not raid_id:
            return
        self._mark_assist_raid_finished(raid_id, stage=stage)
        now = time.monotonic()
        jam_early_return = False
        jam_count = 0
        jam_goal = self.TRAFFIC_JAM_SETTLE_GOAL
        repair_abort_reason = ""
        unclaimed_cnt = self._get_unclaimed_count()

        with self._lock:
            self._external_finished_ids[raid_id] = now
            stale = [k for k, ts in self._external_finished_ids.items() if now - ts > 90.0]
            for k in stale:
                self._external_finished_ids.pop(k, None)

            # 0. 修车途中若当前修车本已死，或另外的在途本结束释放出参战空位 → 立刻中止修车回河道抢新本
            if (
                self.repair_active
                and self.enabled
                and not self.captcha.is_active
                and not self._is_yielded()
            ):
                if self.repair_raid_id and raid_id == self.repair_raid_id:
                    repair_abort_reason = f"后台收菜确认修车本已结束:{stage}"
                elif stage == "result":
                    freed, note = self._is_jam_slot_freed_unlocked(unclaimed_count=unclaimed_cnt)
                    if freed:
                        repair_abort_reason = f"后台收菜已腾出空位({note})"

            # 1. 堵车等待期间（不受 autojoin_auto_return 开关限制，与 180s 堵车超时保持一致）：
            # 只要释放出 ≥1 个真实参战空位（且未领取 < 5），立即提前结束堵车回河道继续刷！
            # - 若快照 >= 3 场：需清 need_clear = max(1, tracked_count - 2) 场快照内本（例如 3/3 只需清 1 场，5 场含2旧死本需清 3 场）；
            # - 若快照 < 3 场：堵车后结算 1 场（stage=='result'）即释放空位提前回河道。
            if (
                not repair_abort_reason
                and stage == "result"
                and self._traffic_jam_since is not None
                and self.enabled
                and not self.captcha.is_active
                and not self._is_yielded()
                and "#quest/supporter_raid" in (self.session.current_hash or "")
            ):
                if self._jam_watch_tracked_count >= 3:
                    jam_goal = max(1, self._jam_watch_tracked_count - 2)
                    remaining = len(self._jam_watch_snapshot.intersection(self._active_assist_raids.keys()))
                    if raid_id in self._jam_watch_snapshot:
                        jam_count = len(self._jam_watch_nonhost_settled_ids)
                        if (jam_count >= jam_goal or remaining <= 2) and unclaimed_cnt < 5:
                            self._traffic_jam_since = None
                            self._traffic_jam_url = ""
                            self._traffic_jam_settled_ids.clear()
                            self._repair_jam_due_at = None
                            jam_early_return = True
                    elif remaining <= 2 and unclaimed_cnt < 5:
                        jam_count = jam_goal
                        self._traffic_jam_since = None
                        self._traffic_jam_url = ""
                        self._traffic_jam_settled_ids.clear()
                        self._repair_jam_due_at = None
                        jam_early_return = True
                elif raid_id not in self._traffic_jam_settled_ids:
                    self._traffic_jam_settled_ids.add(raid_id)
                    jam_count = len(self._traffic_jam_settled_ids)
                    jam_goal = self.TRAFFIC_JAM_SETTLE_GOAL
                    if jam_count >= jam_goal and unclaimed_cnt < 5:
                        self._traffic_jam_since = None
                        self._traffic_jam_url = ""
                        self._traffic_jam_settled_ids.clear()
                        self._repair_jam_due_at = None
                        jam_early_return = True

        if repair_abort_reason:
            self._exit_repair_mode(reason=repair_abort_reason, mark_wiped=False, return_to_assist=True)
            return

        if jam_early_return:
            self._clear_cycle()
            self.auto_return_pending = False
            self.stats["returned"] += 1
            self.log.info(
                "AutoJoin",
                f"堵车等待期间后台收菜已释放参战空位（已结算 {jam_count}/{jam_goal} 场）→ 提前结束堵车等待，返回河道继续刷",
            )
            self.navigator.jump_now(self.assist_url, reason="AutoJoin:堵车期间收菜释放空位提前回河道")
            return
        if jam_count > 0:
            self.log.info(
                "AutoJoin",
                f"堵车等待期间后台收菜已结算 {jam_count}/{jam_goal} 场（raid={raid_id}）",
            )

        if not self.enabled or not self.auto_return_enabled:
            return
        if self.captcha.is_active or self._is_yielded():
            return

        cur_hash = self.session.current_hash or ""
        if "#raid" not in cur_hash or "#result" in cur_hash:
            return
        cur_id = self.extract_raid_id(cur_hash)
        if not cur_id or cur_id != raid_id:
            return
        self._mark_raid_owned(cur_id)
        self._schedule_battle_return(cur_id=cur_id, source=f"后台收菜确认结束:{stage}")

    def _on_api_json(self, ev: ApiJsonEvent) -> None:
        """多人本被他人打死时的兜底信号捕获（redirect 指向 #result 或 popup 提示已结束）。"""
        if not self.enabled:
            return
        if "/rest/raid/" not in ev.path and "/rest/multiraid/" not in ev.path:
            return
        if self.cycle_active:
            self._touch_heartbeat()
        data = ev.response_data
        redir = str(data.get("redirect") or "")
        if "result" in redir:
            cur_hash = self.session.current_hash or ""
            cur_rid = (
                self.extract_raid_id(cur_hash)
                or self.extract_result_raid_id(redir)
                or self.extract_result_raid_id(cur_hash)
            )
            if cur_rid:
                self._mark_assist_raid_finished(cur_rid, stage="main_redirect")
            self.log.debug("AutoJoin", f"多人本响应含结算重定向 redirect={redir} ({ev.path})")
            self._handle_battle_win(source=f"redirect:{ev.path}")
            return
        popup_obj = data.get("popup")
        popup_text = ""
        if isinstance(popup_obj, dict):
            popup_text = f"{popup_obj.get('header', '')} {popup_obj.get('body', '')}"
        elif isinstance(popup_obj, str):
            popup_text = popup_obj
        msg_text = str(data.get("message") or "")
        combined = f"{popup_text} {msg_text}"
        if combined.strip() and any(kw in combined for kw in _RAID_ENDED_KEYWORDS):
            cur_rid = self.extract_raid_id(self.session.current_hash or "")
            if cur_rid:
                self._mark_assist_raid_finished(cur_rid, stage="main_ended")
            self.log.info("AutoJoin", f"多人本响应提示战斗已结束 ({ev.path}) → 触发回河道")
            self._handle_battle_win(source=f"api_ended:{ev.path}")

    def _handle_battle_win(self, *, source: str) -> None:
        if not self.enabled or (not self.auto_return_enabled and not self.repair_active):
            return
        if self.captcha.is_active:
            return
        cur_hash = self.session.current_hash or ""
        if "#raid" not in cur_hash or "#result" in cur_hash:
            return

        # 周回锁定 / 自动自发运行中让位
        if self._is_yielded():
            if self._is_loop_locked():
                self.log.info("AutoJoin", "周回助手已锁定副本，让位周回并清理河道标记")
            self.auto_return_pending = False
            self._clear_cycle()
            return

        if self.repair_active:
            self._exit_repair_mode(reason=f"Boss已击败({source})", mark_wiped=False, return_to_assist=False)

        cur_id = self.extract_raid_id(cur_hash)
        # 仅在确实由 AutoJoin 抢入/认领的场次上回河道；未触发 AutoJoin 抢本（如手动/天元自发）绝不抢跳
        if not self.auto_return_pending:
            if not (cur_id and self._is_raid_owned(cur_id)):
                return
            self.cycle_raid_id = cur_id
        elif self.cycle_raid_id and cur_id and cur_id != self.cycle_raid_id:
            if not self._is_raid_owned(cur_id):
                return
            self.log.debug(
                "AutoJoin",
                f"raidId 不匹配 ({cur_id} != {self.cycle_raid_id})，切换到已归属场次",
            )
            self.cycle_raid_id = cur_id

        self._schedule_battle_return(cur_id=cur_id or self.cycle_raid_id, source=source)

    def _schedule_battle_return(self, *, cur_id: str, source: str) -> None:
        with self._lock:
            if cur_id and self._returning_battle_raid_id == cur_id:
                return
            self._returning_battle_raid_id = cur_id or "__active__"
            self.auto_return_pending = False
            self._wiped_since = None
            self._last_returned_raid_id = cur_id or self.cycle_raid_id
            self._last_returned_at = time.monotonic()
            # 最高优先级仲裁（回河道 > 速刷刷新）：立即唤醒并作废任何挂起的速刷裁决
            self._fast_refresh_gen += 1
            self._battle_ended_ev.set()
            since_fast_reload = time.monotonic() - self._last_fast_reload_at

        self._touch_heartbeat()
        if cur_id:
            self._mark_raid_owned(cur_id)
        self.stats["returned"] += 1

        d_min = int(self.config.get("aj_win_return_delay_min", 350))
        d_max = max(d_min, int(self.config.get("aj_win_return_delay_max", 750)))
        delay_ms = random.randint(max(0, d_min), max(0, d_max))
        # 防打架顺延：若 650ms 内刚发过速刷 reload，顺延让该次刷新先落地稳定再回河道，杜绝半途撞车
        if 0.0 <= since_fast_reload < 0.65:
            extra_ms = int((0.85 - since_fast_reload) * 1000)
            if extra_ms > delay_ms:
                delay_ms = extra_ms
                self.log.debug("AutoJoin", f"刚触发过速刷刷新({since_fast_reload*1000:.0f}ms前)，回河道顺延至 {delay_ms}ms 避让")
        delay_ms, lo_note = self._compute_lockout_return_delay_ms(cur_id, delay_ms)
        lo_suffix = f"（{lo_note}）" if lo_note else ""
        self.log.info("AutoJoin", f"检测到战斗结束（{source}）→ {delay_ms}ms 缓冲后返回河道{lo_suffix}")

        if delay_ms <= 0:
            self.navigator.jump_now(self.assist_url, reason=f"AutoJoin:{source}")
            with self._lock:
                if self._returning_battle_raid_id == (cur_id or "__active__"):
                    self._returning_battle_raid_id = ""
            return

        def worker() -> None:
            try:
                if not self._interruptible_sleep(delay_ms):
                    return
                now_h = self.session.current_hash or ""
                if "#quest/assist" in now_h:
                    return
                if cur_id and not self._is_same_or_non_battle_hash(now_h, cur_id):
                    self.log.debug("AutoJoin", f"回河道取消：页面已切入新场次 ({now_h})")
                    return
                self.navigator.jump_now(self.assist_url, reason=f"AutoJoin:{source}")
            finally:
                with self._lock:
                    if self._returning_battle_raid_id == (cur_id or "__active__"):
                        self._returning_battle_raid_id = ""

        threading.Thread(target=worker, name="aj-win-return", daemon=True).start()

    # ---------------- matching & helpers ----------------

    def should_join_raid(self, raid: dict[str, Any]) -> bool:
        """闭区间匹配：hpMin <= hp <= hpMax 且 players < maxPlayers。"""
        name = str(raid.get("chapterName") or "")
        qid = str(raid.get("questId") or "")
        hp = int(raid.get("hp", 0) or 0)
        players = int(raid.get("players", 0) or 0)
        configs: list[dict[str, Any]] = self.config.get("autojoin_raid_configs", []) or []
        for cfg in configs:
            if not cfg.get("enabled", True):
                continue
            if self._config_matches_raid(cfg, chapter_name=name, quest_id=qid):
                hp_min = int(cfg.get("hpMin", 0))
                hp_max = int(cfg.get("hpMax", 100))
                max_p = int(cfg.get("maxPlayers", 30))
                return hp_min <= hp <= hp_max and players < max_p
        return False

    def has_config_relevant_raid(self, raids: list[dict[str, Any]]) -> bool:
        configs: list[dict[str, Any]] = [
            cfg for cfg in (self.config.get("autojoin_raid_configs", []) or [])
            if cfg.get("enabled", True)
        ]
        if not configs:
            return False
        return any(
            self._config_matches_raid(
                cfg,
                chapter_name=str(r.get("chapterName") or ""),
                quest_id=str(r.get("questId") or ""),
            )
            for r in raids
            for cfg in configs
        )

    def _is_any_slot_enabled(self) -> bool:
        sc: dict[str, bool] = self.config.get("autojoin_slot_refresh", {}) or {}
        return any(bool(sc.get(f"slot{i}", False)) for i in range(1, 5))

    def _is_active_slot_enabled(self, active_slots: list[str]) -> bool:
        sc: dict[str, bool] = self.config.get("autojoin_slot_refresh", {}) or {}
        return any(bool(sc.get(s, False)) for s in active_slots)

    def capture_current_chapter_name(self) -> tuple[bool, str]:
        """从当前河道列表抓取第一条副本的 chapterName。"""
        if not self.session.connected:
            return False, "未连接到 Chrome 页面"
        try:
            name = self.session.ensure_connected().evaluate(
                "(() => { const el = document.querySelector('.btn-multi-raid.lis-raid.search'); "
                "return (el && el.dataset && el.dataset.chapterName) ? el.dataset.chapterName : ''; })()",
                timeout=3.0,
            )
            if isinstance(name, str) and name.strip():
                return True, name.strip()
        except (CdpError, OSError) as exc:
            return False, f"读取失败: {exc}"
        return False, "未检测到河道副本（请在 #quest/assist 列表页重试）"

    # ---------------- 河道原地自动补豆闭环（优先于抢本，无需跳 Extra） ----------------

    def _start_assist_bp_refill(
        self,
        cur_bp: int,
        bp_box: dict,
        *,
        vw: float | None = None,
        vh: float | None = None,
        reason: str = "",
    ) -> None:
        if self._bp_refill_running or self.captcha.is_active:
            return
        self._bp_refill_running = True
        self.superkey.external_bp_flow_active = True
        self._assist_refresh_pending = False
        self.stats["bp_flows"] += 1
        self.log.info("AutoJoin", f"河道顶部 BP={cur_bp}（{reason}）→ 优先原地补豆（暂不进本）")

        def worker() -> None:
            try:
                ok = self.superkey.refill_bp(
                    cur_bp,
                    bp_box,
                    vw=vw,
                    vh=vh,
                    start_delay_s=0.60,
                    allow_when_disabled=True,
                    expected_hash_prefix="#quest/assist",
                )
                if not ok:
                    self._bp_refill_retry_after = time.monotonic() + 8.0
                    self.log.warn("AutoJoin", "河道原地补豆未确认完成，8s 后允许重试")
                    return
                self._bp_refill_retry_after = 0.0
                if self.enabled and not self.captcha.is_active:
                    time.sleep(random.uniform(0.75, 1.25))
                    if self.enabled and not self.captcha.is_active:
                        self.log.info("AutoJoin", "河道原地补豆完成 → 刷新一次河道列表")
                        self.navigator.reload(
                            expected_hash="#quest/assist",
                            delay_ms=0,
                            reason="AutoJoin:补豆完成刷新河道",
                        )
            except Exception as exc:  # noqa: BLE001
                self._bp_refill_retry_after = time.monotonic() + 8.0
                self.log.error("AutoJoin", f"河道原地补豆异常: {exc}")
            finally:
                self._bp_refill_running = False
                self.superkey.external_bp_flow_active = False

        threading.Thread(target=worker, name="aj-bp-refill", daemon=True).start()

    def _start_return_and_assist_bp_refill(self, reason: str) -> None:
        """选人页兜底（如 3~4 BP 误进 5 BP 本）：直接回河道清弹窗并原地补豆，不再绕道 Extra。"""
        if self._bp_refill_running or self.captcha.is_active:
            return
        self._bp_refill_running = True
        self.superkey.external_bp_flow_active = True
        self.stats["bp_flows"] += 1
        self.log.info("AutoJoin", f"选人页 BP 不足（{reason}）→ 回河道原地补豆")
        self._clear_cycle()
        self.auto_return_pending = False

        def worker() -> None:
            try:
                # 1. 直接返回 #quest/assist 并刷新一次清掉可能残留的选人页 エラー 弹窗
                self.navigator.jump_now(self.assist_url, reason="AutoJoin:BP不足回河道补豆")
                time.sleep(0.45)
                if not self.enabled or self.captcha.is_active:
                    return
                self.navigator.reload(delay_ms=0, reason="AutoJoin:河道清残留弹窗准备补豆")
                time.sleep(0.75)

                # 2. 等待河道顶部 BP 元素就绪（最长 12s）
                deadline = time.monotonic() + 12.0
                bp = None
                bp_box = None
                vw = vh = None
                while time.monotonic() < deadline and self.enabled and not self.captcha.is_active:
                    try:
                        info = self.session.eval_json(DETECT_ASSIST_JS, timeout=4.0)
                        if info.get("onAssist") and info.get("bp") is not None and info.get("bpBox"):
                            bp = int(info["bp"])
                            bp_box = info["bpBox"]
                            vw, vh = info.get("vw"), info.get("vh")
                            break
                    except Exception:
                        pass
                    time.sleep(0.25)

                if not self.enabled or self.captcha.is_active:
                    return

                bp_target = int(self.config.get("sk_bp_target", 99))
                if bp is not None and bp_box is not None and bp < bp_target:
                    ok = self.superkey.refill_bp(
                        bp,
                        bp_box,
                        vw=vw,
                        vh=vh,
                        start_delay_s=0.35,
                        allow_when_disabled=True,
                        expected_hash_prefix="#quest/assist",
                    )
                    if ok and self.enabled and not self.captcha.is_active:
                        time.sleep(random.uniform(0.35, 0.70))
                        if self.enabled and not self.captcha.is_active:
                            self.log.info("AutoJoin", "回河道补豆完成 → 刷新一次河道列表")
                            self.navigator.reload(
                                expected_hash="#quest/assist",
                                delay_ms=0,
                                reason="AutoJoin:补豆完成刷新河道",
                            )
                    elif not ok:
                        self._bp_refill_retry_after = time.monotonic() + 8.0
                        self.log.warn("AutoJoin", "回河道补豆未确认完成，8s 后允许重试")
                elif bp is not None:
                    self.log.info("AutoJoin", f"河道顶部 BP={bp} >= {bp_target}，无需吃豆")
                else:
                    self.log.warn("AutoJoin", "河道页等待 BP 元素超时")
            except Exception as exc:  # noqa: BLE001
                self._bp_refill_retry_after = time.monotonic() + 8.0
                self.log.error("AutoJoin", f"回河道补豆异常: {exc}")
            finally:
                self._bp_refill_running = False
                self.superkey.external_bp_flow_active = False

        threading.Thread(target=worker, name="aj-bp-refill", daemon=True).start()

    # ---------------- 主步进（由 UnifiedEngine 驱动） ----------------

    def on_page_info(self, info: dict) -> None:
        if not self.enabled:
            return
        if self.captcha.is_active or self._bp_refill_running or self._is_autohost_active():
            return

        h = str(info.get("hash", "") or "")
        page = str(info.get("page", "other"))

        # 1. 河道列表页扫描（#quest/assist）
        if "#quest/assist" in h:
            self._tick_assist(h)
            return

        # 2. 河道选人页异常处理（#quest/supporter_raid）
        if "#quest/supporter_raid" in h:
            self._tick_supporter_raid(info, h)
            return

        # 3. 周回锁定让位：以下战斗/结算回归逻辑在周回锁定时一律让位
        if self._is_loop_locked():
            return

        # 4. 意外落入结算页（#result / #result_multi/empty）及残余在途 XHR 弹回认领
        if "#result" in h:
            self._handle_result_page(h)
            return

        # 5. 战斗页监控（#raid / #raid_multi）
        if page == "raid":
            # 若用户在开启河道后手动点进 #raid_multi（且非周回锁定），自动接管本场战斗归属
            if not self.cycle_active and "#raid_multi/" in h:
                rid = self.extract_raid_id(h)
                if rid:
                    self.cycle_active = True
                    self.cycle_raid_id = rid
                    self.cycle_phase = "raid"
                    self.auto_return_pending = True
                    self._mark_raid_owned(rid)
                    self._touch_heartbeat()
                    self.log.debug("AutoJoin", f"接管当前多人战斗页归属 raid={rid}")
            if self.cycle_active:
                self._tick_raid(info, h)

    def _handle_result_page(self, cur_hash: str) -> None:
        """严格按 raidId 归属处理河道结算页：仅归属 AutoJoin 的 raidId（含刚退回残余弹回与后台已收空页）才回河道，绝不干扰翻看历史战绩。"""
        res_num_id = self.extract_result_raid_id(cur_hash)
        if res_num_id:
            self._mark_assist_raid_finished(res_num_id, stage="main_result")
        if self.repair_active and (not res_num_id or not self.repair_raid_id or res_num_id == self.repair_raid_id):
            self._exit_repair_mode(reason="进入结算页", mark_wiped=False, return_to_assist=False)
        if (not self.auto_return_enabled and not res_num_id) or self._result_return_pending or self.navigator.is_navigating:
            return
        if not self.auto_return_enabled:
            return
        m = _RESULT_ID_RE.search(cur_hash)
        res_id = m.group(1) if m else ""
        is_empty = "/empty" in cur_hash
        now = time.monotonic()

        with self._lock:
            ext_ts = self._external_finished_ids.get(res_id) if res_id else None
        is_ext_finished = ext_ts is not None and (now - ext_ts) <= 90.0

        matches_active_cycle = bool(
            self.cycle_active
            and (not self.cycle_raid_id or (res_id and res_id == self.cycle_raid_id))
        )
        matches_owned = bool(res_id and self._is_raid_owned(res_id))
        recent_bounce = (
            (now - self._last_returned_at) <= 15.0
            and (
                (res_id and res_id == self._last_returned_raid_id)
                or (is_empty and bool(self._last_returned_raid_id))
            )
        )
        # 严格门控：非归属 raidId 绝不拉走（保护用户手动查看历史结算页）；空结算页额外允许命中后台刚收完的 raidId
        if not (matches_active_cycle or matches_owned or recent_bounce or (is_empty and is_ext_finished)):
            return

        self._result_return_pending = True
        self._last_returned_raid_id = res_id or self.cycle_raid_id or self._last_returned_raid_id
        self._last_returned_at = now
        self.auto_return_pending = False
        self._clear_cycle()

        # 宽松缓冲：非 empty 时稍多等一会让在途 /resultmulti/content/index/ 落袋，避免跳回河道后再被弹回
        d_min = int(self.config.get("aj_win_return_delay_min", 350))
        d_max = max(d_min, int(self.config.get("aj_win_return_delay_max", 750)))
        if not is_empty:
            d_min = max(d_min, 550)
            d_max = max(d_max, 950)
        delay_ms = random.randint(max(0, d_min), max(0, d_max))
        tag = "空结算页" if is_empty else ("残余弹回结算页" if recent_bounce and not matches_active_cycle else "到达结算页")
        self.log.info("AutoJoin", f"{tag} ({cur_hash}) → {delay_ms}ms 缓冲后返回河道")

        def worker() -> None:
            try:
                if delay_ms > 0:
                    time.sleep(delay_ms / 1000.0)
                if not self.enabled or self.captcha.is_active or self._is_yielded():
                    return
                now_h = self.session.current_hash or ""
                if "#quest/assist" in now_h:
                    return
                if "#result" not in now_h:
                    return
                self.stats["returned"] += 1
                self._last_returned_at = time.monotonic()
                self.navigator.jump_now(self.assist_url, reason="AutoJoin:result回河道")
            finally:
                self._result_return_pending = False

        threading.Thread(target=worker, name="aj-result-return", daemon=True).start()

    # ---------------- 1. 河道扫描 ----------------

    def _tick_assist(self, cur_hash: str) -> None:
        if self.navigator.is_navigating or self._assist_refresh_pending:
            return
        now = time.monotonic()
        if now < self._next_scan_at:
            return

        s_min = int(self.config.get("aj_scan_min", 500))
        s_max = max(s_min, int(self.config.get("aj_scan_max", 800)))
        self._next_scan_at = now + random.randint(max(100, s_min), max(100, s_max)) / 1000.0

        try:
            data = self.session.eval_json(DETECT_ASSIST_JS, timeout=3.0)
        except (CdpError, OSError):
            return
        if not data.get("onAssist"):
            return

        # 最高优先级：河道页顶部 BP 检查（≤阈值先原地补豆，优先于抢本与刷新）
        bp_threshold = int(self.config.get("aj_bp_refill_threshold", 2))
        cur_bp = data.get("bp")
        bp_box = data.get("bpBox")
        if bp_threshold > 0 and cur_bp is not None and int(cur_bp) <= bp_threshold and bp_box:
            if now >= self._bp_refill_retry_after:
                self._start_assist_bp_refill(
                    int(cur_bp),
                    bp_box,
                    vw=data.get("vw"),
                    vh=data.get("vh"),
                    reason=f"≤{bp_threshold}",
                )
            return

        active_slots: list[str] = data.get("activeSlots") or []
        raids: list[dict[str, Any]] = data.get("raids") or []
        if raids:
            self.tracker.register_assist_raids(raids)
            if self.raid_db is not None:
                self.raid_db.ingest_assist_raids(raids)
        slot_active_on = self._is_active_slot_enabled(active_slots)

        # 空列表 → 触发刷新
        if slot_active_on and data.get("hasNoRaidsMsg"):
            self._schedule_assist_refresh("当前列表为空", cur_hash)
            return

        # 逐条筛选匹配目标
        for raid in raids:
            if self.should_join_raid(raid):
                rid = str(raid.get("raidId") or "")
                qid = str(raid.get("questId") or "")
                bp = str(raid.get("bp") or "")
                cname = str(raid.get("chapterName") or "")
                if not rid or not qid:
                    continue
                self.tracker.register_raid_binding(rid, cname, qid)
                self._learn_quest_id(cname, qid)
                target_url = f"{self.session.origin}/#quest/supporter_raid/{rid}/{qid}/1/{bp}/0/7"
                self.log.info(
                    "AutoJoin",
                    f"命中目标：{raid.get('chapterName')} (HP={raid.get('hp')}% 人数={raid.get('players')}) → 抢入",
                )
                self._mismatch_count = 0
                self._assist_refresh_pending = True
                self.auto_return_pending = True
                self.cycle_active = True
                self.cycle_raid_id = rid
                self.cycle_phase = "supporter"
                self._mark_raid_owned(rid)
                self._error_reloaded = False
                self._wiped_since = None
                self._last_battle_sig = None
                self._touch_heartbeat()
                self.stats["joined"] += 1

                j_min = int(self.config.get("aj_jump_delay_min", 5))
                j_max = max(j_min, int(self.config.get("aj_jump_delay_max", 10)))
                delay_ms = random.randint(max(0, j_min), max(0, j_max))

                def do_jump() -> None:
                    if delay_ms > 0:
                        time.sleep(delay_ms / 1000.0)
                    if not self.enabled or self.captcha.is_active:
                        return
                    self.navigator.jump_now(target_url, reason="AutoJoin:抢本进选人页")

                threading.Thread(target=do_jump, name="aj-join", daemon=True).start()
                return

        # 相关性门控：仅列表中存在配置相关副本但不达标时刷新
        if slot_active_on and len(raids) > 0:
            if self.has_config_relevant_raid(raids):
                self._no_relevant_logged = False
                self._schedule_assist_refresh("列表无符合条件副本", cur_hash)
                return
            if not self._no_relevant_logged:
                self._no_relevant_logged = True
                self.log.debug("AutoJoin", "当前列表无配置相关副本，静默等待不刷新")

        # DOM/URL 不匹配连续 15 次兜底重绘
        if self._is_any_slot_enabled() and len(raids) == 0 and not data.get("hasNoRaidsEl"):
            self._mismatch_count += 1
            if self._mismatch_count >= self.DOM_MISMATCH_THRESHOLD:
                self._mismatch_count = 0
                self.stats["rescues"] += 1
                self.log.warn("AutoJoin", "连续 15 次河道 DOM/URL 不匹配，强制 F5 重绘")
                self.navigator.reload(expected_hash=cur_hash, reason="AutoJoin:DOM不匹配重绘")
        else:
            self._mismatch_count = 0

    def _schedule_assist_refresh(self, reason: str, expected_hash: str) -> None:
        if self._assist_refresh_pending:
            return
        self._assist_refresh_pending = True
        base = int(self.config.get("aj_refresh_base", 1000))
        rmin = int(self.config.get("aj_refresh_random_min", -300))
        rmax = max(rmin, int(self.config.get("aj_refresh_random_max", 500)))
        delay_ms = max(200, base + random.randint(rmin, rmax))
        self.log.debug("AutoJoin", f"{reason}，{delay_ms}ms 后刷新河道")
        self.navigator.reload(expected_hash=expected_hash, delay_ms=delay_ms, reason=f"AutoJoin:{reason}")

        def release_flag() -> None:
            time.sleep(delay_ms / 1000.0 + 0.6)
            self._assist_refresh_pending = False

        threading.Thread(target=release_flag, name="aj-refresh-guard", daemon=True).start()

    # ---------------- 2. 选人页监控 ----------------

    def _tick_supporter_raid(self, info: dict, cur_hash: str) -> None:
        if self.navigator.is_navigating:
            return
        if self.cycle_active and self.cycle_phase != "supporter":
            self.cycle_phase = "supporter"

        popup = str(info.get("popupHeader", "") or "")
        body = str(info.get("popupBody", "") or "")
        stamina_after = info.get("staminaAfter")
        now = time.monotonic()

        # ① 不受自动回归开关控制：「副本已结束」弹窗 → 延时回河道
        if popup and any(kw in body or kw in popup for kw in _RAID_ENDED_KEYWORDS):
            if self._handled_popup_hash != cur_hash:
                self._handled_popup_hash = cur_hash
                self.log.info("AutoJoin", f"选人页提示副本已结束（{popup}）→ 返回河道")
                self._clear_cycle()
                self.auto_return_pending = False
                self._delayed_return_assist(cur_hash, reason="副本已结束")
            return

        # ② 受自动回归开关控制：「確認」参戦人数上限弹窗 → 延时回河道
        if self.auto_return_enabled and "確認" in popup and "参戦人数が上限に達している" in body:
            if self._handled_popup_hash != cur_hash:
                self._handled_popup_hash = cur_hash
                self.log.info("AutoJoin", "选人页提示参戦人数已达上限 → 返回河道")
                self._clear_cycle()
                self.auto_return_pending = False
                self._delayed_return_assist(cur_hash, reason="满员")
            return

        # ③ 受自动回归开关控制：「エラー」弹窗（仅抢本进入时）
        if self.auto_return_enabled and self.auto_return_pending and "エラー" in popup:
            if now - self._last_popup_act_at < 1.5:
                return
            self._last_popup_act_at = now
            if self._error_reloaded:
                self.log.warn("AutoJoin", "选人页エラー弹窗再次出现 → 返回河道")
                self._clear_cycle()
                self.auto_return_pending = False
                self.navigator.jump_now(self.assist_url, reason="选人页二次错误")
                return
            if stamina_after is not None and int(stamina_after) < 0:
                self._start_return_and_assist_bp_refill("选人页エラー + BP不足")
            else:
                self._error_reloaded = True
                self.log.warn("AutoJoin", f"选人页エラー弹窗（BP充足, body={body[:40]}）→ F5 刷新")
                self.navigator.reload(expected_hash=cur_hash, reason="AutoJoin:选人页エラー")
            return

        # ④ 不受开关控制：「処理待機」弹窗 → F5 刷新
        if "ターン処理待機" in popup or "処理待機中" in popup:
            if now - self._last_popup_act_at >= 2.0:
                self._last_popup_act_at = now
                self.log.warn("AutoJoin", f"选人页弹窗「{popup}」→ F5 刷新")
                self.navigator.reload(expected_hash=cur_hash, reason=f"AutoJoin:{popup}")
            return

        # ⑤ 主动 BP 充足性检查（每进选人页检测一次，兜底 3~4 BP 误进 5 BP 本场景）
        if self._bp_checked_hash != cur_hash and stamina_after is not None:
            self._bp_checked_hash = cur_hash
            bp_after = int(stamina_after)
            if bp_after < 0:
                self._start_return_and_assist_bp_refill(f"选人页预检 BP 消耗后={bp_after}")
                return
            self.log.debug("AutoJoin", f"选人页 BP 充足（消耗后剩余 {bp_after}）")

        # ⑥ 堵车检测（同时参战 3 本上限弹窗 header 含 マルチバトル）
        if "マルチバトル" in popup:
            cur_url = str(info.get("href") or self.session.current_url)
            jam_timeout = int(self.config.get("aj_traffic_jam_timeout_s", 180))
            window_min = max(1, int(self.config.get("ah_jam_window_min", 10)))
            jam_threshold = max(1, int(self.config.get("ah_jam_threshold", 3)))
            cutoff = now - window_min * 60.0
            jam_win_cnt = 0
            with self._lock:
                is_new_jam = self._traffic_jam_since is None or self._traffic_jam_url != cur_url
                if is_new_jam:
                    self._traffic_jam_since = now
                    self._traffic_jam_url = cur_url
                    self._traffic_jam_settled_ids.clear()
                    self._jam_timestamps.append(now)
                    while self._jam_timestamps and self._jam_timestamps[0] < cutoff:
                        self._jam_timestamps.popleft()
                    jam_win_cnt = len(self._jam_timestamps)
                    jam_elapsed = 0.0
                else:
                    jam_elapsed = now - self._traffic_jam_since
            if is_new_jam:
                snap_cnt, need_clear = self.begin_jam_slot_watch()
                # 1) 滑动时间窗内堵车达到阈值且开启了「河道堵车触发自动自发」：立即插播自发（保留堵车计数不清空）
                if (
                    bool(self.config.get("autohost_jam_trigger_enabled", False))
                    and jam_win_cnt >= jam_threshold
                    and self._on_jam_trigger is not None
                    and not self._is_yielded()
                ):
                    if self._on_jam_trigger(jam_win_cnt, window_min):
                        with self._lock:
                            self._traffic_jam_since = None
                            self._traffic_jam_url = ""
                            self._traffic_jam_settled_ids.clear()
                            self._repair_jam_due_at = None
                        self._clear_cycle()
                        self.auto_return_pending = False
                        return
                # 2) 河道修车模式（与堵车自动自发互斥）：先缓冲等待几秒给收菜自然腾位，仍堵车再切入最早未团灭在途本
                if self.repair_mode_enabled and not self._is_yielded():
                    with self._lock:
                        cand_rid = self._pick_repair_candidate_unlocked(now)
                        delay_s = max(0, int(self.config.get("aj_repair_jam_delay_s", 8)))
                        if cand_rid:
                            self._repair_jam_due_at = now + delay_s
                        else:
                            self._repair_jam_due_at = None
                    if cand_rid:
                        if delay_s <= 0:
                            self._enter_repair_mode(cand_rid)
                            return
                        self.log.warn(
                            "AutoJoin",
                            f"检测到堵车（修车模式）：先缓冲 {delay_s}s 等待后台收菜腾位，仍堵车将自动切入在途本 #{cand_rid} 修车",
                        )
                        return
                    self.log.warn(
                        "AutoJoin",
                        f"检测到堵车（修车模式）：活跃在途本均已团灭或无追踪记录 → 回落普通堵车等待 {jam_timeout}s（或等后台收菜释放空位）",
                    )
                    return

                snap_hint = f"（当前追踪活跃 {snap_cnt} 场，需清 {need_clear} 场释放空位）" if snap_cnt >= 3 else ""
                self.log.warn(
                    "AutoJoin",
                    f"检测到同时参战上限弹窗（堵车，{window_min}分内第 {jam_win_cnt} 次）{snap_hint}，启动 {jam_timeout}s 回归倒计时"
                    f"（期间后台收菜释放空位将提前回河道）",
                )
            else:
                # 修车缓冲期到期裁决：期间若收菜已腾出空位则直接回河道，否则切入最早未团灭在途本
                due_at = self._repair_jam_due_at
                if self.repair_mode_enabled and due_at is not None and now >= due_at and not self._is_yielded():
                    unclaimed_cnt = self._get_unclaimed_count()
                    with self._lock:
                        self._repair_jam_due_at = None
                        freed, note = self._is_jam_slot_freed_unlocked(unclaimed_count=unclaimed_cnt)
                        cand_rid = "" if freed else self._pick_repair_candidate_unlocked(now)
                    if freed:
                        with self._lock:
                            self._traffic_jam_since = None
                            self._traffic_jam_url = ""
                            self._traffic_jam_settled_ids.clear()
                        self._clear_cycle()
                        self.auto_return_pending = False
                        self.stats["returned"] += 1
                        self.log.info("AutoJoin", f"修车缓冲期内已释放参战空位（{note}）→ 直接回河道继续抢本")
                        self.navigator.jump_now(self.assist_url, reason="AutoJoin:修车缓冲期腾位回河道")
                        return
                    if cand_rid:
                        self._enter_repair_mode(cand_rid)
                        return
                    self.log.warn(
                        "AutoJoin",
                        f"修车缓冲期结束，当前已无未团灭在途本可修 → 回落普通堵车等待 {jam_timeout}s（或等后台收菜释放空位）",
                    )
                if jam_elapsed >= jam_timeout:
                    with self._lock:
                        self._traffic_jam_since = None
                        self._traffic_jam_url = ""
                        self._traffic_jam_settled_ids.clear()
                        self._repair_jam_due_at = None
                    self._clear_cycle()
                    self.auto_return_pending = False
                    self.stats["rescues"] += 1
                    self.log.warn("AutoJoin", f"堵车超时 {jam_timeout}s 仍未进本 → 自动返回河道")
                    self.navigator.jump_now(self.assist_url, reason="AutoJoin:堵车超时")
        elif popup:
            # 记录未识别选人页弹窗（方便 Debug 抓取新关键词）
            self.log.debug("AutoJoin", f"选人页未分类弹窗: header={popup!r} body={body[:60]!r}")

    def _delayed_return_assist(self, expected_hash: str, *, reason: str) -> None:
        d_min = int(self.config.get("aj_supporter_popup_delay_min", 150))
        d_max = max(d_min, int(self.config.get("aj_supporter_popup_delay_max", 280)))
        delay_ms = random.randint(max(0, d_min), max(0, d_max))

        def worker() -> None:
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            if not self.enabled or self.captcha.is_active:
                return
            if (self.session.current_hash or "") != expected_hash:
                return
            self.stats["returned"] += 1
            self.navigator.jump_now(self.assist_url, reason=f"AutoJoin:{reason}")

        threading.Thread(target=worker, name="aj-popup-return", daemon=True).start()

    # ---------------- 3. 战斗页监控 ----------------

    def _tick_raid(self, info: dict, cur_hash: str) -> None:
        if self.navigator.is_navigating:
            return
        cur_id = self.extract_raid_id(cur_hash)
        if cur_id and self.cycle_raid_id and cur_id != self.cycle_raid_id:
            self.log.debug("AutoJoin", f"战斗页 ID 变更 ({cur_id} != {self.cycle_raid_id})，放弃旧河道循环")
            self._clear_cycle()
            return

        if self.cycle_phase != "raid":
            self.cycle_phase = "raid"
            self._wiped_since = None
            self._last_battle_sig = None

        now = time.monotonic()
        popup = str(info.get("popupHeader", "") or "")
        body = str(info.get("popupBody", "") or "")

        # 0. 若后台收菜早已确认本场已结束 → 立即缓冲回河道
        if cur_id:
            with self._lock:
                ext_ts = self._external_finished_ids.get(cur_id)
            if ext_ts is not None and (now - ext_ts) <= 90.0:
                if self.auto_return_enabled:
                    self._schedule_battle_return(cur_id=cur_id, source="后台收菜已确认结束")
                return

        # ① 战斗页明确提示「副本已结束」弹窗（不限于 エラー，兼容 確認 等标题）
        if (popup or body) and any(kw in body or kw in popup for kw in _RAID_ENDED_KEYWORDS):
            if cur_id:
                self._mark_assist_raid_finished(cur_id, stage="main_popup_ended")
            if self.repair_active:
                self._exit_repair_mode(reason=f"战斗页结束弹窗:{popup}", mark_wiped=False, return_to_assist=True)
                return
            if now - self._last_popup_act_at >= 1.5:
                self._last_popup_act_at = now
                if self.auto_return_enabled:
                    self.log.info("AutoJoin", f"战斗页弹窗提示已结束（{popup}）→ 缓冲返回河道")
                    self._schedule_battle_return(cur_id=cur_id or self.cycle_raid_id, source="战斗页结束弹窗")
            return

        # ①.2 修车模式团灭弹窗保护（コンティニュー 大红续关 / 参戦メンバーの応援 应援窗）
        if self.repair_active:
            if "コンティニュー" in popup:
                self._exit_repair_mode(reason="出现大红续关弹窗(团灭)", mark_wiped=True, return_to_assist=True)
                return
            if "参戦メンバーの応援" in popup or ("応援" in popup and "応援しました" in body):
                self._exit_repair_mode(
                    reason="出现应援弹窗(团灭)",
                    mark_wiped=True,
                    return_to_assist=(not self.superkey.auto_cheer_enabled),
                )
                return

        # ①.5 应援弹窗由 SuperKey「自动胜利信」独立接管（开启时让位避免重复跳回）
        if self.superkey.auto_cheer_enabled and (
            "参戦メンバーの応援" in popup or ("応援" in popup and "応援しました" in body)
        ):
            return

        # ② 战斗页「エラー」弹窗（典型场景：结算窗先结算完，主窗再 A 出去报错）
        if "エラー" in popup:
            if now - self._last_popup_act_at < 2.0:
                return
            self._last_popup_act_at = now
            if self._error_reloaded:
                self.log.warn("AutoJoin", "战斗页エラー弹窗再次出现 → 直接返回河道")
                self._clear_cycle()
                self.auto_return_pending = False
                self.stats["returned"] += 1
                self.navigator.jump_now(self.assist_url, reason="AutoJoin:战斗页二次错误")
            else:
                self._error_reloaded = True
                self.stats["rescues"] += 1
                self.log.warn("AutoJoin", "战斗页出现エラー弹窗 → 首次 F5 刷新")
                self.navigator.reload(expected_hash=cur_hash, reason="AutoJoin:战斗页エラー")
            return

        timeout_s = max(5, int(self.config.get("aj_cycle_raid_timeout", 120)))

        # ② 团灭检测：1号位角色 HP 持续为 0 超过阈值（修车模式 6s 快速确认，常规模式沿用 timeout_s）
        char0_hp = info.get("char0Hp")
        wipe_limit_s = self.REPAIR_WIPE_CONFIRM_S if self.repair_active else timeout_s
        if char0_hp == 0:
            if self._wiped_since is None:
                self._wiped_since = now
                self.log.debug("AutoJoin", f"char0 HP=0，开始团灭倒计时 {wipe_limit_s}s")
            elif (now - self._wiped_since) >= wipe_limit_s:
                if self.repair_active:
                    self._exit_repair_mode(
                        reason=f"char0 HP=0 持续 {wipe_limit_s:.0f}s（团灭）",
                        mark_wiped=True,
                        return_to_assist=True,
                    )
                    return
                if self.auto_return_enabled:
                    self.log.warn("AutoJoin", f"char0 HP=0 持续 {timeout_s}s（判定团灭）→ 返回河道")
                    self._clear_cycle()
                    self.auto_return_pending = False
                    self.stats["returned"] += 1
                    self.navigator.jump_now(self.assist_url, reason="AutoJoin:团灭回河道")
                return
        elif char0_hp is not None and self._wiped_since is not None:
            self._wiped_since = None

        # ③ 河道速刷模式：A 出去（attack + cancel 同时 display-off）→ 判胜/判结算 → 仍存活则 F5 刷新跳过动画
        #    注：常规模式下若本场配置了定制化撤退，则由 _handle_custom_battle_action 统一裁决；
        #    修车模式下屏蔽定制撤退，但仍保留河道速刷 F5 跳过动画。
        attack_dispatched = bool(info.get("attackDispatched"))
        eff_raid_id = cur_id or self.cycle_raid_id
        raid_st = self.tracker.get_raid(eff_raid_id) if eff_raid_id else None
        custom_cfg = self._resolve_raid_config(eff_raid_id, raid_st.quest_id if raid_st else "") if eff_raid_id else None
        has_custom_retreat = (
            False
            if self.repair_active
            else bool(
                custom_cfg
                and (int(custom_cfg.get("retreatTurns", 0) or 0) > 0 or int(custom_cfg.get("minHonor", 0) or 0) > 0)
            )
        )
        if not attack_dispatched:
            self._fast_refresh_lock = False
        elif (
            self.fast_refresh_enabled
            and not has_custom_retreat
            and not self._fast_refresh_lock
            and not self._returning_battle_raid_id
            and "#raid_multi/" in cur_hash
        ):
            self._start_fast_refresh_judge(cur_hash=cur_hash, cur_id=eff_raid_id)

        # ④ 可靠真实战斗心跳：仅当回合/Boss血量/char0血量/A出去状态变化时刷新心跳
        sig = (
            info.get("turnSig", ""),
            info.get("bossHpSig", ""),
            char0_hp,
            attack_dispatched,
        )
        if sig != self._last_battle_sig:
            self._last_battle_sig = sig
            self._touch_heartbeat()

        # ⑤ 终极无心跳超时兜底
        with self._lock:
            elapsed = now - self._last_heartbeat
            can_rescue = (now - self._last_rescue_at) >= self.RESCUE_COOLDOWN_S
        if can_rescue and elapsed >= timeout_s:
            with self._lock:
                self._last_rescue_at = now
            if self.auto_return_enabled:
                self.stats["rescues"] += 1
                self.stats["returned"] += 1
                self.log.warn("AutoJoin", f"战斗页无真实活动超时 {timeout_s}s → 兜底返回河道")
                self._clear_cycle()
                self.auto_return_pending = False
                self.navigator.jump_now(self.assist_url, reason="AutoJoin:无心跳超时")

    def _start_fast_refresh_judge(self, *, cur_hash: str, cur_id: str) -> None:
        """速刷模式 A 出去裁决：可打断等待 WIN/结算/后台收菜信号，无结束信号则 F5 刷新跳过动画。"""
        with self._lock:
            if self._fast_refresh_lock or self._returning_battle_raid_id:
                return
            ext_ts = self._external_finished_ids.get(cur_id) if cur_id else None
            if ext_ts is not None and (time.monotonic() - ext_ts) <= 90.0:
                return
            self._fast_refresh_lock = True
            self._fast_refresh_gen += 1
            gen = self._fast_refresh_gen
            self._battle_ended_ev.clear()

        w_min = int(self.config.get("aj_fast_refresh_wait_min", 500))
        w_max = max(w_min, int(self.config.get("aj_fast_refresh_wait_max", 1000)))
        wait_ms = random.randint(max(50, w_min), max(50, w_max))
        self.log.debug("AutoJoin", f"速刷模式：已 A 出去，等待 {wait_ms}ms 确认无 WIN/结算后 F5 刷新")

        def worker() -> None:
            # 使用 Event.wait：期间一旦收到 WIN / redirect / 后台收菜结束通知立刻唤醒中止刷新
            woken = self._battle_ended_ev.wait(timeout=wait_ms / 1000.0)
            if woken:
                self.log.debug("AutoJoin", "速刷裁决被结束信号打断，放弃刷新交由回河道流程")
                return
            if not self.enabled or not self.fast_refresh_enabled or self.captcha.is_active or self._is_loop_locked():
                return
            with self._lock:
                if gen != self._fast_refresh_gen or self._returning_battle_raid_id:
                    return
                ext_ts2 = self._external_finished_ids.get(cur_id) if cur_id else None
                if ext_ts2 is not None and (time.monotonic() - ext_ts2) <= 90.0:
                    return
            if (self.session.current_hash or "") != cur_hash:
                return
            with self._lock:
                self._last_fast_reload_at = time.monotonic()
            self.stats["fast_reloads"] += 1
            self.log.info("AutoJoin", "速刷模式：Boss 仍存活（无 WIN/结算）→ F5 刷新跳过攻击动画")
            self.navigator.reload(expected_hash=cur_hash, delay_ms=0, reason="AutoJoin:速刷A出去刷新")

        threading.Thread(target=worker, name="aj-fast-refresh", daemon=True).start()
