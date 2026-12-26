"""CDP 安全导航与刷新调度器 — 支持基于实测的事件驱动结算跳（默认方案 R）。

核心特性：
  - 所有时序参数实时从 ConfigStore 读取（零硬编码）；
  - jump_after_win() 完整支持 4 种模式：
      * reload_event（方案 R · 默认）：F5 刷新 → 精准等 /result(multi)?/content/index 200 → 短随机抖动 → 跳目标页
      * supporter_event（方案 A）    ：跳目标页 → 等结算 API 200 → 短随机抖动 → 跳目标页
      * direct_result_event（方案 B）：直跳 #result(_multi)/<id> → 等结算 API 200 → 短随机抖动 → 跳目标页
      * fixed_double（传统二段跳）    ：跳目标页 → 固定延迟 double_jump → 复检跳目标页
  - generation 取消令牌确保新跳转 / 验证码打断时立刻作废旧任务；
  - 暴露 is_navigating 标志供 SuperKey 避让，彻底消除点击与跳转撞车。
"""

from __future__ import annotations

import random
import threading
import time
from typing import Callable

from .cdp import CdpError
from .config import ConfigStore
from .logger import LogBus
from .network_bus import NetworkBus
from .session import GbfSession

__all__ = ["Navigator"]


def _rand_ms(lo: int, hi: int) -> int:
    if hi < lo:
        lo, hi = hi, lo
    return random.randint(max(0, lo), max(0, hi))


class Navigator:
    def __init__(
        self,
        session: GbfSession,
        config: ConfigStore,
        logger: LogBus,
        network: NetworkBus | None = None,
        is_blocked: Callable[[], bool] | None = None,
    ) -> None:
        self.session = session
        self.config = config
        self.log = logger
        self._is_blocked = is_blocked or (lambda: False)

        self._lock = threading.Lock()
        self._gen = 0
        self._navigating_until = 0.0
        self.last_jump_sent = 0.0

        # 事件驱动结算跳等待信号
        self._result_ev = threading.Event()
        self._waiting_result_gen = -1

        if network is not None:
            network.subscribe_result_index_200(self._on_result_index_200)

    def _on_result_index_200(self, path: str) -> None:
        with self._lock:
            if self._waiting_result_gen == self._gen:
                self._result_ev.set()

    def notify_result_ready(self) -> None:
        """外部确认当前场次已结算（例如后台收菜抢先收完或主窗被重定向至 #quest/index），立即唤醒 Step#2。"""
        with self._lock:
            if self._waiting_result_gen == self._gen:
                self._result_ev.set()

    @property
    def is_navigating(self) -> bool:
        return time.monotonic() < self._navigating_until

    def cancel_pending(self) -> None:
        """作废所有挂起中的延迟跳转 / 结算跳第二步。"""
        with self._lock:
            self._gen += 1
            self._waiting_result_gen = -1
            self._result_ev.set()
            self._navigating_until = 0.0

    def _next_gen(self, guard_s: float = 0.6) -> int:
        with self._lock:
            self._gen += 1
            self._waiting_result_gen = -1
            self._result_ev.clear()
            self.last_jump_sent = time.monotonic()
            self._navigating_until = max(self._navigating_until, self.last_jump_sent + guard_s)
            return self._gen

    def _set_guard(self, gen: int, extra_s: float) -> None:
        with self._lock:
            if self._gen == gen:
                self._navigating_until = time.monotonic() + extra_s

    def _clear_guard(self, gen: int) -> None:
        with self._lock:
            if self._gen == gen:
                self._navigating_until = 0.0

    def _is_valid(self, gen: int) -> bool:
        if self._is_blocked():
            return False
        with self._lock:
            return self._gen == gen

    def _navigate_raw(self, url: str) -> bool:
        if self._is_blocked():
            return False
        try:
            client = self.session.ensure_connected()
            res = client.call("Page.navigate", {"url": url}, timeout=8.0)
            if isinstance(res, dict) and res.get("errorText"):
                self.log.warn("Nav", f"Page.navigate 返回错误 ({url}): {res.get('errorText')}")
                return False
            self.session.update_location(url=url)
            return True
        except (CdpError, OSError) as exc:
            self.log.warn("Nav", f"Page.navigate 失败 ({url}): {exc}")
            return False

    def _reload_raw(self) -> bool:
        if self._is_blocked():
            return False
        try:
            client = self.session.ensure_connected()
            client.call("Page.reload", {"ignoreCache": False}, timeout=8.0)
            return True
        except (CdpError, OSError) as exc:
            self.log.warn("Nav", f"Page.reload 失败: {exc}")
            return False

    # ---------------- public API ----------------

    def jump_now(self, url: str, *, reason: str = "") -> bool:
        if not url or self._is_blocked():
            return False
        self._next_gen(guard_s=0.5)
        self.log.debug("Nav", f"jump_now ({reason}) -> {url}")
        return self._navigate_raw(url)

    def jump_single(self, url: str, *, reason: str = "") -> None:
        if not url or self._is_blocked():
            return
        d_min = int(self.config.get("jump_delay_min", 200))
        d_max = int(self.config.get("jump_delay_max", 380))
        delay_ms = _rand_ms(d_min, d_max)
        gen = self._next_gen(guard_s=delay_ms / 1000.0 + 0.5)
        self.log.debug("Nav", f"jump_single ({reason}) T+{delay_ms}ms -> {url}")

        def worker() -> None:
            time.sleep(delay_ms / 1000.0)
            if not self._is_valid(gen):
                self.log.debug("Nav", "jump_single 已取消/被拦截，跳过")
                return
            self._navigate_raw(url)

        threading.Thread(target=worker, name="nav-single", daemon=True).start()

    def _wait_result_and_jump(
        self,
        gen: int,
        target_url: str,
        after_ms: int,
        wait_timeout_s: float,
        resolve_step2_url: Callable[[], str] | None = None,
    ) -> None:
        got = self._result_ev.wait(timeout=wait_timeout_s)
        with self._lock:
            if self._waiting_result_gen == gen:
                self._waiting_result_gen = -1

        if not self._is_valid(gen):
            return

        if got:
            if after_ms > 0:
                time.sleep(after_ms / 1000.0)
            if not self._is_valid(gen):
                return
            self.log.debug("Nav", f"Step#2: 结算200已达(+{after_ms}ms) -> {target_url}")
        else:
            self.log.warn("Nav", f"Step#2: 等待结算200超时({wait_timeout_s:.1f}s)，兜底跳目标页")

        # 发第二跳前复检：若用户/外部已离开 raid/supporter/result 路径则不误跳
        # （委托模式额外放行 #quest/index：后台收菜抢先结算后游戏会重定向至 #quest/index）
        try:
            cur_h = self.session.fetch_hash(timeout=2.5)
        except (CdpError, OSError):
            cur_h = self.session.current_hash
        if not self._is_valid(gen):
            self._clear_guard(gen)
            return
        allowed_keys = ("#result", "supporter", "#raid", "#quest/index") if resolve_step2_url is not None else ("#result", "supporter", "#raid")
        if (not cur_h) or any(k in cur_h for k in allowed_keys):
            final_url = target_url
            if resolve_step2_url is not None:
                try:
                    final_url = str(resolve_step2_url() or "").strip()
                except Exception as exc:  # noqa: BLE001
                    self.log.warn("Nav", f"Step#2 动态目标决策异常，回退原目标: {exc}")
                    final_url = target_url
            if not final_url:
                self._clear_guard(gen)
                return
            self._set_guard(gen, 0.35)
            self._navigate_raw(final_url)
        else:
            self.log.debug("Nav", f"Step#2 跳过：当前已离开战斗/结算路径 ({cur_h})")
            self._clear_guard(gen)

    def arm_after_reload_win(
        self,
        target_url: str,
        *,
        reason: str = "",
        resolve_step2_url: Callable[[], str] | None = None,
    ) -> None:
        """接管已发出的单次 F5 刷新：不再重复 reload，直接等待结算响应体入账后跳回 target_url。"""
        if not target_url or self._is_blocked():
            return
        after_ms = _rand_ms(
            int(self.config.get("after_result_min", 120)),
            int(self.config.get("after_result_max", 260)),
        )
        wait_timeout_s = max(1.0, int(self.config.get("result_wait_timeout_ms", 6000)) / 1000.0)
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._result_ev.clear()
            self._waiting_result_gen = gen
            now = time.monotonic()
            self.last_jump_sent = now
            self._navigating_until = max(
                self._navigating_until,
                now + wait_timeout_s + after_ms / 1000.0 + 0.8,
            )
        self.log.debug(
            "Nav",
            f"arm_after_reload_win ({reason}) after200={after_ms}ms timeout={wait_timeout_s:.1f}s",
        )
        threading.Thread(
            target=self._wait_result_and_jump,
            args=(gen, target_url, after_ms, wait_timeout_s, resolve_step2_url),
            name="nav-arm-win",
            daemon=True,
        ).start()

    def jump_after_win(
        self,
        target_url: str,
        *,
        raid_id: str = "",
        is_multi: bool = True,
        mode: str | None = None,
        reason: str = "",
        resolve_step2_url: Callable[[], str] | None = None,
    ) -> None:
        """战斗胜利后执行结算消费并回到 target_url（按配置模式调度，默认方案 R）。"""
        if not target_url or self._is_blocked():
            return
        eff_mode = mode or str(self.config.get("loop_jump_mode", "reload_event"))
        if eff_mode == "fixed_double":
            self.jump_double(target_url, reason=reason, resolve_step2_url=resolve_step2_url)
            return

        d1 = _rand_ms(
            int(self.config.get("jump_delay_min", 200)),
            int(self.config.get("jump_delay_max", 380)),
        )
        after_ms = _rand_ms(
            int(self.config.get("after_result_min", 120)),
            int(self.config.get("after_result_max", 260)),
        )
        wait_timeout_s = max(1.0, int(self.config.get("result_wait_timeout_ms", 6000)) / 1000.0)

        gen = self._next_gen(guard_s=d1 / 1000.0 + wait_timeout_s + after_ms / 1000.0 + 0.8)
        self.log.debug(
            "Nav",
            f"jump_after_win[{eff_mode}] ({reason}) T1={d1}ms after200={after_ms}ms timeout={wait_timeout_s:.1f}s",
        )

        def worker() -> None:
            time.sleep(d1 / 1000.0)
            if not self._is_valid(gen):
                return

            # 在发出第一步之前先 armed 结果信号，确保零漏接
            with self._lock:
                if self._gen != gen:
                    return
                self._result_ev.clear()
                self._waiting_result_gen = gen

            if eff_mode == "reload_event":
                self.log.debug("Nav", "Step#1: Page.reload() 等待结算200")
                ok = self._reload_raw()
            elif eff_mode == "direct_result_event" and raid_id:
                prefix = "#result_multi/" if is_multi else "#result/"
                res_url = f"{self.session.origin}/{prefix}{raid_id}"
                self.log.debug("Nav", f"Step#1: 直奔结算 {res_url}")
                ok = self._navigate_raw(res_url)
            else:
                self.log.debug("Nav", f"Step#1: 跳目标页触发结算 -> {target_url}")
                ok = self._navigate_raw(target_url)

            if not ok or not self._is_valid(gen):
                self._clear_guard(gen)
                return

            self._wait_result_and_jump(gen, target_url, after_ms, wait_timeout_s, resolve_step2_url)

        threading.Thread(target=worker, name="nav-win", daemon=True).start()

    def jump_double(
        self,
        url: str,
        *,
        reason: str = "",
        resolve_step2_url: Callable[[], str] | None = None,
    ) -> None:
        """传统固定时间二段跳（保留为可选模式）。"""
        if not url or self._is_blocked():
            return
        d1 = _rand_ms(
            int(self.config.get("jump_delay_min", 200)),
            int(self.config.get("jump_delay_max", 380)),
        )
        d2 = _rand_ms(
            int(self.config.get("double_jump_min", 777)),
            int(self.config.get("double_jump_max", 888)),
        )
        gen = self._next_gen(guard_s=(d1 + d2) / 1000.0 + 0.6)
        self.log.debug("Nav", f"jump_double ({reason}) T1+{d1}ms T2+{d2}ms -> {url}")

        def worker() -> None:
            time.sleep(d1 / 1000.0)
            if not self._is_valid(gen):
                return
            self.log.debug("Nav", f"Jump#1 -> {url}")
            self._navigate_raw(url)

            time.sleep(d2 / 1000.0)
            if not self._is_valid(gen):
                return
            try:
                cur_hash = self.session.fetch_hash(timeout=3.0)
            except (CdpError, OSError):
                cur_hash = self.session.current_hash
            if not self._is_valid(gen):
                self._clear_guard(gen)
                return
            allowed_keys = ("supporter", "#result", "#quest/index") if resolve_step2_url is not None else ("supporter", "#result")
            if cur_hash == "" or any(k in cur_hash for k in allowed_keys):
                final_url = url
                if resolve_step2_url is not None:
                    try:
                        final_url = str(resolve_step2_url() or "").strip()
                    except Exception as exc:  # noqa: BLE001
                        self.log.warn("Nav", f"Jump#2 动态目标决策异常，回退原目标: {exc}")
                        final_url = url
                if not final_url:
                    self._clear_guard(gen)
                    return
                self.log.debug("Nav", f"Jump#2 -> {final_url} (cur={cur_hash})")
                self._navigate_raw(final_url)
            else:
                self.log.debug("Nav", f"Jump#2 跳过：当前已离开 supporter/result ({cur_hash})")

        threading.Thread(target=worker, name="nav-double", daemon=True).start()

    def reload(
        self,
        *,
        expected_hash: str | None = None,
        delay_ms: int = 0,
        reason: str = "",
    ) -> None:
        if self._is_blocked():
            return
        gen = self._next_gen(guard_s=delay_ms / 1000.0 + 0.5)
        self.log.debug(
            "Nav",
            f"reload ({reason}) T+{delay_ms}ms expected={expected_hash or '*'}",
        )

        def worker() -> None:
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            if not self._is_valid(gen):
                return
            if expected_hash is not None:
                try:
                    cur = self.session.fetch_hash(timeout=3.0)
                except (CdpError, OSError):
                    cur = self.session.current_hash
                if not self._is_valid(gen):
                    self._clear_guard(gen)
                    return
                if cur != expected_hash:
                    self.log.debug(
                        "Nav",
                        f"reload 跳过：hash 已变更 ({expected_hash} -> {cur})",
                    )
                    return
            self._reload_raw()

        if delay_ms > 0:
            threading.Thread(target=worker, name="nav-reload", daemon=True).start()
        else:
            worker()
