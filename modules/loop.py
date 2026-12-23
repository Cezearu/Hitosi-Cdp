"""周回助手模块（LoopModule）— 贯彻 GBF「A 出去」语义 + 事件驱动结算跳（默认方案 R）+ 精简单一防卡死状态机。

核心职责：
  1. 选人页路由自动联动：仅在切入 supporter 页的瞬间比对 target_url 自动置 ON/OFF，
     停留期间允许用户手动切 OFF，彻底修复旧版「点 OFF 弹回 ON」的 Bug；
  2. 战斗流转（贯彻「A 出去」= 攻击与取消同时 display-off）：
     - 非 Wave 本：WIN 快通道直接走结算跳；A 出去后等待可配延时二次裁决（胜→结算跳 / 未胜→F5 跳动画）；
     - 多 Wave 本：同样兼容 WIN（is_last_raid）；A 出去后非最终 Wave 单跳 target_url（4s 冷却防重入），最终 Wave 走结算跳；
     - HELL 扫荡：#result_hell_skip + target_url 含 skip_count → 单跳回 target_url；
  3. 精简单一防卡死状态机：
     - 异常弹窗即时补救（ターン処理待機 / 処理待機中 → F5 重试，耗尽硬跳 target_url）；
     - 结算页意外滞留补跳（无导航进行中且停在 #result* 超 2.5s → 单跳 target_url）；
     - 单一三阶段超时兜底（raid / result / supporter 独立可配超时，30s 冷却）。
"""

from __future__ import annotations

import random
import re
import threading
import time

from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, BattleStartEvent, NetworkBus
from core.session import GbfSession

__all__ = ["LoopModule"]

_RAID_HASH_RE = re.compile(r"#raid(?:_multi)?/(\d+)")
_RESULT_INDEX_ID_RE = re.compile(r"/result(?:multi)?/content/index/(\d+)", re.I)
_RESULT_HASH_ID_RE = re.compile(r"#result(?:_multi)?/(\d+)", re.I)


class LoopModule:
    RESCUE_COOLDOWN_S = 30.0
    WAVE_COOLDOWN_S = 4.0
    RESULT_STUCK_GRACE_S = 3.0

    def __init__(
        self,
        session: GbfSession,
        network: NetworkBus,
        navigator: Navigator,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
    ) -> None:
        self.session = session
        self.network = network
        self.navigator = navigator
        self.config = config
        self.log = logger
        self.captcha = captcha

        self._lock = threading.Lock()
        self._acted = False
        self._win_received = False
        self._win_is_last_raid = False
        self._win_ev = threading.Event()
        self._decision_gen = 0
        self._reloaded_for_turn = False
        self._last_settled_result_rid = ""
        self._last_settled_result_at = 0.0

        # 当前场次信息（由 start.json / hash 更新）
        self._cur_raid_id = ""
        self._cur_is_multi = True
        self._last_wave_info: dict = {"isWave": False, "current": 0, "max": 0}
        self._last_wave_jump_at = 0.0

        # 异常弹窗重试 & 结算滞留 & 三阶段超时兜底
        self._popup_retry = 0
        self._last_popup_action_at = 0.0
        self._result_entered_at: float | None = None
        self._cycle_phase: str | None = None
        self._last_heartbeat = time.monotonic()
        self._last_rescue_at = 0.0

        self.stats = {"wins": 0, "reloads": 0, "rescues": 0}

        # 订阅底座事件
        self.session.add_hash_listener(self._on_hash_changed)
        self.network.subscribe_battle_start(self._on_battle_start)
        self.network.subscribe_battle_action(self._on_battle_action)
        self.network.subscribe_result_index_200(self._on_result_index_200)

    # ---------------- helpers ----------------

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("loop_enabled", False))

    @property
    def target_url(self) -> str:
        return str(self.config.get("loop_target_url", "") or "").strip()

    @property
    def is_locked_active(self) -> bool:
        """周回助手是否处于「已开启 + 已锁定目标 URL」（用于 AutoJoin 让位与验证码归属）。"""
        return self.enabled and bool(self.target_url)

    def _touch_heartbeat(self, phase: str | None = None) -> None:
        now = time.monotonic()
        with self._lock:
            self._last_heartbeat = now
            if phase is not None:
                self._cycle_phase = phase

    @staticmethod
    def _phase_of(hash_str: str) -> str | None:
        if "#quest/supporter" in hash_str:
            return "supporter"
        if "#raid" in hash_str and "#result" not in hash_str:
            return "raid"
        if "#result" in hash_str:
            return "result"
        return None

    def _extract_raid_from_hash(self, hash_str: str) -> tuple[str, bool]:
        m = _RAID_HASH_RE.search(hash_str or "")
        if not m:
            return "", True
        return m.group(1), ("#raid_multi/" in hash_str)

    # ---------------- event callbacks ----------------

    def _on_result_index_200(self, path: str) -> None:
        m = _RESULT_INDEX_ID_RE.search(path or "")
        if not m:
            return
        with self._lock:
            self._last_settled_result_rid = m.group(1)
            self._last_settled_result_at = time.monotonic()

    def _on_hash_changed(self, old_hash: str, new_hash: str) -> None:
        phase = self._phase_of(new_hash)
        now = time.monotonic()
        with self._lock:
            self._acted = False
            self._win_received = False
            self._win_is_last_raid = False
            self._win_ev.clear()
            self._decision_gen += 1
            self._reloaded_for_turn = False
            self._last_wave_info = {"isWave": False, "current": 0, "max": 0}
            if phase == "result":
                self._result_entered_at = now
            else:
                self._result_entered_at = None
            if phase is not None:
                self._cycle_phase = phase
                self._last_heartbeat = now
            else:
                self._cycle_phase = None

            if phase == "raid":
                rid, is_m = self._extract_raid_from_hash(new_hash)
                if rid:
                    self._cur_raid_id = rid
                    self._cur_is_multi = is_m

        # 选人页路由自动联动：仅在切入 supporter 页的瞬间触发，停留期间手动点 OFF 绝不弹回
        if "supporter" in new_hash and new_hash != old_hash:
            t_url = self.target_url
            if t_url:
                cur_url = self.session.current_url
                is_same = bool(cur_url and cur_url == t_url)
                if is_same and not self.enabled:
                    self.config.set("loop_enabled", True)
                    self.log.info("Loop", "进入已锁定选人页，自动开启周回助手")
                elif not is_same and self.enabled:
                    self.config.set("loop_enabled", False)
                    self.log.info("Loop", "进入非锁定选人页，自动关闭周回助手")

    def _on_battle_start(self, ev: BattleStartEvent) -> None:
        with self._lock:
            if ev.raid_id:
                self._cur_raid_id = ev.raid_id
            self._cur_is_multi = "/multiraid/" in (ev.url or "")
            self._last_heartbeat = time.monotonic()

    def _on_battle_action(self, ev: BattleActionEvent) -> None:
        self._touch_heartbeat()
        if not ev.has_win:
            return

        with self._lock:
            self._win_received = True
            self._win_is_last_raid = ev.is_last_raid
            self._win_ev.set()
            already_acted = self._acted
            reloaded_for_turn = self._reloaded_for_turn
            wave_info = dict(self._last_wave_info)
            rid = self._cur_raid_id
            is_m = self._cur_is_multi

        if not self.is_locked_active or self.captcha.is_active:
            return
        cur_hash = self.session.current_hash or ""
        if "#raid" not in cur_hash or "#result" in cur_hash:
            return

        # 多 Wave 本仅在 is_last_raid=True 时走 WIN 快通道；非 Wave 本直接走 WIN 快通道
        if wave_info.get("isWave") and not ev.is_last_raid:
            self.log.debug("Loop", "多 Wave 非终局 WIN 信号，等待 Wave 流转")
            return

        if already_acted:
            if reloaded_for_turn:
                with self._lock:
                    if not self._reloaded_for_turn:
                        return
                    self._reloaded_for_turn = False
                    self._decision_gen += 1
                self.stats["wins"] += 1
                self.log.info("Loop", f"A出去刷新后迟到 WIN ({ev.kind}) → 接管结算跳")
                self.navigator.arm_after_reload_win(
                    self.target_url,
                    reason=f"迟到WIN接管:{ev.kind}",
                )
            return

        with self._lock:
            if self._acted:
                return
            self._acted = True
            self._decision_gen += 1
        self.stats["wins"] += 1
        self.log.info("Loop", f"WIN 快通道 ({ev.kind}) → 触发周回结算跳")
        self.navigator.jump_after_win(
            self.target_url,
            raid_id=rid,
            is_multi=is_m,
            reason=f"WIN快通道:{ev.kind}",
        )

    # ---------------- periodic tick (driven by UnifiedEngine) ----------------

    def on_page_info(self, info: dict) -> None:
        page = str(info.get("page", "other"))
        h = str(info.get("hash", "") or "")
        popup = str(info.get("popupHeader", "") or "")

        if page == "raid" and isinstance(info.get("wave"), dict):
            with self._lock:
                self._last_wave_info = dict(info["wave"])

        # 验证码最高优先级打断
        if self.captcha.is_active:
            return

        # 回到选人页且无异常弹窗 → 清空弹窗重试计数
        if page == "supporter" and not popup:
            self._popup_retry = 0

        if not self.is_locked_active:
            return

        # 1. 异常弹窗即时补救（ターン処理待機 / 処理待機中）
        if popup and ("ターン処理待機" in popup or "処理待機中" in popup):
            self._handle_wait_popup(h, popup)
            return

        # 2. HELL 扫荡结果页
        if "#result_hell_skip" in h and "skip_count" in self.target_url:
            with self._lock:
                if self._acted:
                    return
                self._acted = True
            self._touch_heartbeat("result")
            self.log.info("Loop", "HELL 扫荡完成 → 跳回目标选召页")
            self.navigator.jump_single(self.target_url, reason="HELL扫荡")
            return

        # 3. 结算页意外滞留补跳（无导航进行中且超过宽限期）
        if "#result" in h and "#result_hell_skip" not in h:
            self._handle_result_stuck(h)
            self._check_cycle_timeout(h)
            return

        # 4. 战斗页「A 出去」流转
        if page == "raid":
            self._handle_raid_turn(info, h)
            self._check_cycle_timeout(h)
            return

        # 5. 选人页超时兜底
        if page == "supporter":
            self._check_cycle_timeout(h)

    def _handle_wait_popup(self, cur_hash: str, popup: str) -> None:
        now = time.monotonic()
        if now - self._last_popup_action_at < 2.5:
            return
        self._last_popup_action_at = now
        self._touch_heartbeat()

        max_retries = int(self.config.get("rescue_max_retries", 3))
        if self._popup_retry < max_retries:
            self._popup_retry += 1
            self.stats["rescues"] += 1
            self.log.warn("Loop", f"检测到阻塞弹窗「{popup}」→ F5 刷新重试 ({self._popup_retry}/{max_retries})")
            self.navigator.reload(expected_hash=cur_hash, reason=f"弹窗补救:{popup}")
        else:
            self._popup_retry = 0
            self.stats["rescues"] += 1
            self.log.warn("Loop", f"弹窗「{popup}」重试耗尽 → 硬跳目标 URL")
            self.navigator.jump_single(self.target_url, reason="弹窗重试耗尽")

    def _handle_result_stuck(self, cur_hash: str) -> None:
        if self.navigator.is_navigating:
            return
        now = time.monotonic()
        m_hash = _RESULT_HASH_ID_RE.search(cur_hash or "")
        cur_rid = m_hash.group(1) if m_hash else ""
        with self._lock:
            if self._acted:
                return
            if self._result_entered_at is None:
                self._result_entered_at = now
                return
            stayed = now - self._result_entered_at
            body_settled = bool(
                cur_rid
                and cur_rid == self._last_settled_result_rid
                and (now - self._last_settled_result_at) < 30.0
                and stayed >= 0.2
            )
            grace_s = max(
                self.RESULT_STUCK_GRACE_S,
                float(self.config.get("result_wait_timeout_ms", 6000) or 6000) / 1000.0,
            )
            if not body_settled and stayed < grace_s:
                return
            self._acted = True
        self.stats["rescues"] += 1
        if body_settled:
            self.log.info("Loop", "结算页响应体已入账 → 补跳目标 URL")
            self.navigator.jump_single(self.target_url, reason="结算页入账补跳")
        else:
            self.log.info("Loop", f"结算页滞留超 {grace_s:.1f}s → 补跳目标 URL")
            self.navigator.jump_single(self.target_url, reason="结算页滞留补跳")

    def _handle_raid_turn(self, info: dict, cur_hash: str) -> None:
        if self.navigator.is_navigating:
            return
        if not info.get("attackDispatched"):
            return

        wave = info.get("wave") or {"isWave": False, "current": 0, "max": 0}
        is_wave = bool(wave.get("isWave"))
        cur_w = int(wave.get("current", 1) or 1)
        max_w = int(wave.get("max", 1) or 1)

        now = time.monotonic()
        with self._lock:
            if self._acted:
                return
            # 多 Wave 中途冷却，防止单跳回来后同一回合状态重复触发
            if is_wave and cur_w < max_w and (now - self._last_wave_jump_at) < self.WAVE_COOLDOWN_S:
                return
            self._acted = True
            self._last_heartbeat = now
            gen = self._decision_gen
            rid = self._cur_raid_id
            is_m = self._cur_is_multi
            if is_wave and cur_w < max_w:
                self._last_wave_jump_at = now

        if is_wave:
            if cur_w < max_w:
                self.log.info("Loop", f"Wave {cur_w}/{max_w} 已 A 出去 → 单跳切下一 Wave")
                self.navigator.jump_single(self.target_url, reason=f"Wave {cur_w}/{max_w}")
            else:
                self.stats["wins"] += 1
                self.log.info("Loop", f"Wave {cur_w}/{max_w}（终局）已 A 出去 → 周回结算跳")
                self.navigator.jump_after_win(
                    self.target_url, raid_id=rid, is_multi=is_m, reason=f"Wave {cur_w}/{max_w} 终局"
                )
            return

        # 非 Wave 本：已 A 出去 → 随机延时后二次裁决（胜→结算跳 / 未胜→F5 刷新跳动画）
        w_min = int(self.config.get("attack_win_wait_min", 850))
        w_max = max(w_min, int(self.config.get("attack_win_wait_max", 1350)))
        wait_ms = random.randint(max(50, w_min), max(50, w_max))
        self.log.debug("Loop", f"检测到已 A 出去，等待 {wait_ms}ms 二次裁决 WIN")

        def decide() -> None:
            # 只要期间 WIN 到达立刻唤醒，不干等剩余时间；未胜时等满 wait_ms 再刷新
            self._win_ev.wait(timeout=wait_ms / 1000.0)
            if self.captcha.is_active or not self.is_locked_active:
                return
            if (self.session.current_hash or "") != cur_hash:
                return
            with self._lock:
                if self._decision_gen != gen:
                    return
                won = self._win_received
                cur_rid = self._cur_raid_id
                cur_im = self._cur_is_multi
                if not won:
                    self._reloaded_for_turn = True
            if won:
                self.stats["wins"] += 1
                self.log.info("Loop", "A 出去 + WIN → 周回结算跳")
                self.navigator.jump_after_win(
                    self.target_url, raid_id=cur_rid, is_multi=cur_im, reason="A出去+WIN"
                )
            else:
                self.stats["reloads"] += 1
                self.log.info("Loop", "A 出去未胜 → F5 刷新跳回合动画")
                self.navigator.reload(expected_hash=cur_hash, reason="A出去未胜刷新")

        threading.Thread(target=decide, name="loop-turn-decide", daemon=True).start()

    def _check_cycle_timeout(self, cur_hash: str) -> None:
        if not bool(self.config.get("loop_cycle_enabled", True)):
            return
        if self.navigator.is_navigating:
            return
        phase = self._phase_of(cur_hash)
        if not phase:
            return

        now = time.monotonic()
        with self._lock:
            if self._cycle_phase != phase:
                self._cycle_phase = phase
                self._last_heartbeat = now
                return
            if (now - self._last_rescue_at) < self.RESCUE_COOLDOWN_S:
                return
            elapsed = now - self._last_heartbeat

        if phase == "raid":
            timeout = int(self.config.get("loop_cycle_raid_timeout", 180))
        elif phase == "result":
            timeout = int(self.config.get("loop_cycle_result_timeout", 60))
        else:
            timeout = int(self.config.get("loop_cycle_supporter_timeout", 60))

        if elapsed <= timeout:
            return

        with self._lock:
            self._last_rescue_at = now
            self._last_heartbeat = now
        self.stats["rescues"] += 1
        if phase == "result":
            self.log.warn("Loop", f"循环兜底：结算页超时({timeout}s) → 跳回目标 URL")
            self.navigator.jump_single(self.target_url, reason="循环兜底:result超时")
        else:
            self.log.warn("Loop", f"循环兜底：{phase} 页超时({timeout}s) → F5 刷新")
            self.navigator.reload(expected_hash=cur_hash, reason=f"循环兜底:{phase}超时")
