"""特定技能刷新模块（SkillRefreshModule）— 精确 ability_id 录制、独立开关、图标缓存与作用域门控。

核心职责：
  1. 单次技能录制：点击「开始录制」后监听下一条 ability_result.json（默认 60s 超时），
     自动从 BattleTracker 解析精确 ability_id、官方图标 icon_id 与技能日文原名，
     写入 skill_refresh_list 并立即结束录制；
  2. 作用域门控：
     - skill_refresh_enabled（总开关）：开启后默认在周回助手（loop.is_locked_active）内生效；
     - skill_refresh_in_autojoin（副开关）：开启后在河道自动加入（autojoin.enabled 且 #raid_multi/）内也生效；
  3. 严格防冲突：
     - 仅在 HTTP 200 响应且 has_win == False 时触发（炸死 Boss 绝对让位 WIN 结算跳/回河道）；
     - 若河道定制化刷新已对同一 BattleActionEvent 触发了撤退或前 X 次技能刷新，自动让位不重复 F5；
     - 触发延迟取 skill_refresh_delay_min ~ skill_refresh_delay_max（默认 50~150ms），并带 400ms 刷新去抖。
"""

from __future__ import annotations

import random
import threading
import time
from typing import Any, Callable

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.image_cache import ImageCache
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, NetworkBus
from core.session import GbfSession

__all__ = ["SkillRefreshModule"]


def _is_zosimos_proc(scenario: list[dict[str, Any]] | None) -> bool:
    """判断本次技能回包 scenario 是否触发了暗书主手 3 技被动「カイロクメタ」（含 I/II/III 或 status=74583）。"""
    if not isinstance(scenario, list):
        return False
    for step in scenario:
        if not isinstance(step, dict):
            continue
        cmd = str(step.get("cmd") or "")
        if cmd in ("ability", "windoweffect"):
            if "カイロクメタ" in str(step.get("name") or ""):
                return True
        elif cmd == "message":
            data = step.get("data")
            pm = data.get("player") if isinstance(data, dict) else None
            if isinstance(pm, list):
                for grp in pm:
                    items = grp if isinstance(grp, list) else [grp]
                    for it in items:
                        if isinstance(it, dict) and str(it.get("status") or "") == "74583":
                            return True
    return False


class SkillRefreshModule:
    DEFAULT_RECORD_TIMEOUT_S = 60.0
    RELOAD_DEBOUNCE_S = 0.40

    def __init__(
        self,
        session: GbfSession,
        network: NetworkBus,
        navigator: Navigator,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        tracker: BattleTracker,
        *,
        image_cache: ImageCache | None = None,
        is_loop_locked: Callable[[], bool] | None = None,
        is_autojoin_active: Callable[[], bool] | None = None,
        is_autohost_active: Callable[[], bool] | None = None,
        is_repair_active: Callable[[], bool] | None = None,
        is_battle_recorder_active: Callable[[], bool] | None = None,
        is_event_claimed: Callable[[BattleActionEvent], bool] | None = None,
    ) -> None:
        self.session = session
        self.network = network
        self.navigator = navigator
        self.config = config
        self.log = logger
        self.captcha = captcha
        self.tracker = tracker
        self.image_cache = image_cache
        self._is_loop_locked = is_loop_locked or (lambda: False)
        self._is_autojoin_active = is_autojoin_active or (lambda: False)
        self._is_autohost_active = is_autohost_active or (lambda: False)
        self._is_repair_active = is_repair_active or (lambda: False)
        self._is_battle_recorder_active = is_battle_recorder_active or (lambda: False)
        self._is_event_claimed = is_event_claimed or (lambda _ev: False)

        self._lock = threading.Lock()
        self._recording = False
        self._record_deadline = 0.0
        self._record_gen = 0
        self._last_reload_at = 0.0

        self.last_record_status: str = ""
        self.record_version: int = 0
        self.refresh_count: int = 0

        self.network.subscribe_battle_action(self._on_battle_action)

    # ---------------- properties ----------------

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("skill_refresh_enabled", False))

    @property
    def in_autojoin(self) -> bool:
        return bool(self.config.get("skill_refresh_in_autojoin", False))

    @property
    def fc_enabled(self) -> bool:
        return bool(self.config.get("skill_refresh_fc_enabled", False))

    @property
    def zosimos_enabled(self) -> bool:
        return bool(self.config.get("skill_refresh_zosimos_enabled", False))

    @property
    def is_recording(self) -> bool:
        with self._lock:
            if self._recording and time.monotonic() >= self._record_deadline:
                self._recording = False
                self.last_record_status = "录制超时，已自动停止"
                self.record_version += 1
            return self._recording

    def record_remaining_s(self) -> int:
        with self._lock:
            if not self._recording:
                return 0
            left = self._record_deadline - time.monotonic()
            return max(0, int(left + 0.99))

    # ---------------- recording controls ----------------

    def start_recording(self, timeout_s: float = DEFAULT_RECORD_TIMEOUT_S) -> None:
        timeout_s = max(5.0, float(timeout_s))
        with self._lock:
            self._recording = True
            self._record_deadline = time.monotonic() + timeout_s
            self._record_gen += 1
            gen = self._record_gen
            self.last_record_status = f"录制中…请在战斗中手动释放目标技能（{int(timeout_s)}s 内有效）"
            self.record_version += 1
        self.log.info("SkillRefresh", f"开始录制特定技能（{int(timeout_s)}s 后自动超时）")

        def _timeout_guard() -> None:
            time.sleep(timeout_s + 0.1)
            timed_out = False
            with self._lock:
                if self._recording and self._record_gen == gen and time.monotonic() >= self._record_deadline:
                    self._recording = False
                    self.last_record_status = "录制超时，已自动停止"
                    self.record_version += 1
                    timed_out = True
            if timed_out:
                self.log.info("SkillRefresh", "特定技能录制超时，已自动停止")

        threading.Thread(target=_timeout_guard, name="skill-rec-timeout", daemon=True).start()

    def stop_recording(self, reason: str = "已取消录制") -> None:
        with self._lock:
            was = self._recording
            self._recording = False
            self._record_gen += 1
            if reason:
                self.last_record_status = reason
            self.record_version += 1
        if was:
            self.log.info("SkillRefresh", f"停止录制特定技能：{reason}")

    # ---------------- list management helpers ----------------

    def _capture_skill(self, ev: BattleActionEvent) -> None:
        eff_id, icon_id, name = self.tracker.resolve_ability_meta(
            ev.raid_id,
            ev.ability_id,
            sub_param=ev.sub_param,
            fallback_name=ev.ability_name,
        )
        if not eff_id:
            return

        skills: list[dict[str, Any]] = self.config.get("skill_refresh_list", []) or []
        existing = next((s for s in skills if str(s.get("ability_id")) == eff_id), None)

        if existing is not None:
            changed = False
            if icon_id and not existing.get("icon_id"):
                existing["icon_id"] = icon_id
                changed = True
            if name and not existing.get("name"):
                existing["name"] = name
                changed = True
            if changed:
                self.config.set("skill_refresh_list", skills)
            status_msg = f"已在清单中：{existing.get('note') or eff_id} (ID:{eff_id})"
            self.log.info("SkillRefresh", f"录制捕获到已存在技能：{eff_id} ({existing.get('note')})")
        else:
            note = name or eff_id
            skills.append({
                "ability_id": eff_id,
                "icon_id": icon_id,
                "name": name,
                "note": note,
                "enabled": True,
            })
            self.config.set("skill_refresh_list", skills)
            status_msg = f"已录制并添加：{note} (ID:{eff_id})"
            self.log.info("SkillRefresh", f"录制成功：ability_id={eff_id} icon_id={icon_id} name={name!r}")

        if icon_id and self.image_cache is not None:
            self.image_cache.get_ability_png(icon_id, size=(36, 36))

        with self._lock:
            self._recording = False
            self._record_gen += 1
            self.last_record_status = status_msg
            self.record_version += 1

    # ---------------- runtime trigger ----------------

    @property
    def in_autohost(self) -> bool:
        return bool(self.config.get("autohost_skill_refresh_enabled", False))

    def is_scope_active(self, cur_hash: str) -> bool:
        if not self.enabled:
            return False
        if "#raid" not in cur_hash or "#result" in cur_hash:
            return False
        if self._is_autohost_active():
            return self.in_autohost
        if self._is_repair_active():
            return False
        if self._is_loop_locked():
            return True
        if self._is_battle_recorder_active():
            return True
        if self.in_autojoin and self._is_autojoin_active() and "#raid_multi/" in cur_hash:
            return True
        return False

    def find_enabled_skill(self, ability_id: str) -> dict[str, Any] | None:
        if not ability_id:
            return None
        skills: list[dict[str, Any]] = self.config.get("skill_refresh_list", []) or []
        for item in skills:
            if str(item.get("ability_id")) == ability_id and bool(item.get("enabled", True)):
                return item
        return None

    def _on_battle_action(self, ev: BattleActionEvent) -> None:
        if ev.kind not in ("ability", "fc"):
            return

        # 1. 录制态最高优先：仅捕获 ability，不借机刷新干扰
        if self.is_recording:
            if ev.kind == "ability":
                self._capture_skill(ev)
            return

        # 2. P0 / P1 安全门控：验证码或本动作已触发 WIN/LOSE 时绝不刷新
        if self.captcha.is_active or ev.has_win or ev.has_lose:
            return

        # 3. 仲裁防双刷：若河道定制化刷新/高难录制已对该事件触发刷新，直接让位
        if self._is_event_claimed(ev) or getattr(ev, "claimed", False):
            return

        cur_hash = self.session.current_hash or ""
        if not self.is_scope_active(cur_hash):
            return

        trigger_label = ""
        log_detail = ""
        if ev.kind == "fc":
            if not self.fc_enabled:
                return
            trigger_label = "FC"
            log_detail = "命中固定开关「FC 刷新」(Fatal Chain)"
        else:
            # ev.kind == "ability"：优先判断暗书满3技触发 カイロクメタ，再匹配自定义技能表
            if self.zosimos_enabled and _is_zosimos_proc(ev.scenario):
                trigger_label = "暗书3技(カイロクメタ)"
                log_detail = "命中固定开关「暗书3技刷新」(触发 カイロクメタ)"
            else:
                eff_id, _icon_id, name = self.tracker.resolve_ability_meta(
                    ev.raid_id,
                    ev.ability_id,
                    sub_param=ev.sub_param,
                    fallback_name=ev.ability_name,
                )
                matched = self.find_enabled_skill(eff_id)
                if matched is None:
                    return
                trigger_label = matched.get("note") or name or eff_id
                log_detail = f"命中特定技能「{trigger_label}」(ID:{eff_id})"

        now = time.monotonic()
        with self._lock:
            if (now - self._last_reload_at) < self.RELOAD_DEBOUNCE_S:
                return
            self._last_reload_at = now
            self.refresh_count += 1

        ev.claimed = True
        d_min = int(self.config.get("skill_refresh_delay_min", 50))
        d_max = max(d_min, int(self.config.get("skill_refresh_delay_max", 150)))
        delay_ms = random.randint(max(0, d_min), max(0, d_max))
        self.log.info(
            "SkillRefresh",
            f"{log_detail} → {delay_ms}ms 后 F5 刷新",
        )
        self.navigator.reload(
            expected_hash=cur_hash,
            delay_ms=delay_ms,
            reason=f"特定技能刷新:{trigger_label}",
        )
