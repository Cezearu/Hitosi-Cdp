"""一体化主引擎（UnifiedEngine）— 编排会话、网络总线、导航、验证码守护、SuperKey、周回、Boss刷新与河道加入。"""

from __future__ import annotations

import base64
import http.client
import threading
import time
from typing import Any

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.cdp import CdpError
from core.config import ConfigStore
from core.image_cache import ImageCache
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import NetworkBus
from core.session import GbfSession
from modules.artifact import ArtifactEnhanceModule
from modules.autocollect import AutoCollectModule
from modules.autojoin import AutoJoinModule
from modules.boss_refresh import BossRefreshModule
from modules.farm_stats import FarmStatsModule
from modules.loop import LoopModule
from modules.skill_refresh import SkillRefreshModule
from modules.superkey import BattleCtx, DETECT_PAGE_JS, SuperKeyModule

__all__ = ["UnifiedEngine"]


class UnifiedEngine:
    MAX_CONSECUTIVE_EVAL_FAILS = 5

    def __init__(self, config: ConfigStore, logger: LogBus) -> None:
        self.config = config
        self.log = logger

        self.log.debug_enabled = bool(self.config.get("debug_mode", False))
        self.config.subscribe(self._on_config_changed)

        # 公共底座（主会话优先避开后台自动收菜页 #quest/assist/unclaimed）
        self.session = GbfSession(
            config,
            logger,
            role="main",
            log_module="Core",
            target_selector=self._select_main_target,
        )
        self.network = NetworkBus(self.session, logger, log_module="Network:main")
        # 战斗实时追踪器必须最先订阅 NetworkBus，确保先累加贡献/回合与技能表再进入各业务模块仲裁
        self.battle_tracker = BattleTracker(self.network)
        self.captcha = CaptchaGuard(
            config,
            logger,
            on_trigger=self._on_captcha_triggered,
            screenshot_fn=self._capture_main_screenshot,
        )
        self.navigator = Navigator(
            self.session,
            config,
            logger,
            network=self.network,
            is_blocked=lambda: self.captcha.is_active,
        )

        # 本地物品/Boss/技能图标缓存（数据跟随 config.path 同目录，测试隔离零污染）
        data_dir = config.path.parent
        self.image_cache = ImageCache(data_dir / "img_cache", logger)

        # 业务模块
        self.superkey = SuperKeyModule(
            self.session, config, logger, self.navigator, self.captcha, network=self.network
        )
        self.boss_refresh = BossRefreshModule(
            self.session, self.network, self.navigator, config, logger, self.captcha
        )
        self.loop = LoopModule(
            self.session, self.network, self.navigator, config, logger, self.captcha
        )
        self.autojoin = AutoJoinModule(
            self.session,
            self.network,
            self.navigator,
            config,
            logger,
            self.captcha,
            self.superkey,
            is_loop_locked=lambda: self.loop.is_locked_active,
            tracker=self.battle_tracker,
        )
        self.skill_refresh = SkillRefreshModule(
            self.session,
            self.network,
            self.navigator,
            config,
            logger,
            self.captcha,
            self.battle_tracker,
            image_cache=self.image_cache,
            is_loop_locked=lambda: self.loop.is_locked_active,
            is_autojoin_active=lambda: self.autojoin.enabled,
            is_event_claimed=self.autojoin.was_event_claimed,
        )
        self.autocollect = AutoCollectModule(
            self.session,
            config,
            logger,
            self.captcha,
            on_raid_finished=self.autojoin.on_external_raid_finished,
        )
        self.artifact = ArtifactEnhanceModule(
            self.session,
            config,
            logger,
            self.captcha,
            get_excluded_target_ids=lambda: {self.autocollect.target_id} if self.autocollect.target_id else set(),
        )
        self.farm_stats = FarmStatsModule(
            data_dir / "farm_stats.json",
            config,
            logger,
            self.captcha,
        )
        self.farm_stats.attach_network(self.network)
        self.farm_stats.attach_network(self.autocollect.network)

        # 运行时状态（供 GUI 渲染）
        self.last_page: str = "disconnected"
        self.last_hash: str = ""
        self.last_url: str = ""
        self._running = False
        self._thread: threading.Thread | None = None
        self._fails = 0
        self._eval_fails = 0
        self._last_err_log = 0.0
        self._last_popup_sig: tuple[str, str, str, str] | None = None
        self._last_popup_log_at: float = 0.0

    # ---------------- target routing (多标签页角色隔离) ----------------

    def _select_main_target(self, targets: list[dict]) -> dict | None:
        collect_tid = self.autocollect.target_id if hasattr(self, "autocollect") else ""
        artifact_tid = self.artifact.target_id if hasattr(self, "artifact") and self.artifact.bound else ""
        reserved = {tid for tid in (collect_tid, artifact_tid) if tid}
        # 1. 优先排除已绑定收菜/圣遗物页以及停留在专用 hash 的标签页
        preferred = [
            t for t in targets
            if str(t.get("id", "")) not in reserved
            and "#quest/assist/unclaimed" not in str(t.get("url", ""))
            and "#artifact/detail/" not in str(t.get("url", ""))
        ]
        if preferred:
            return preferred[0]
        # 2. 次优排除已被收菜/圣遗物占用的标签页
        others = [t for t in targets if str(t.get("id", "")) not in reserved]
        if others:
            return others[0]
        # 3. 若唯一标签页被圣遗物强化绑定则不抢占；否则兜底连接
        if artifact_tid:
            return None
        return targets[0] if targets else None

    # ---------------- config & callbacks ----------------

    def _on_config_changed(self, key: str, value: Any) -> None:
        if key == "debug_mode":
            self.log.debug_enabled = bool(value)
            self.log.info("Core", f"Debug 模式已{'开启' if value else '关闭'}")
        elif key in ("cdp_endpoint", "url_match"):
            self.log.info("Core", f"连接配置变更 ({key}={value})，正在重新连接…")
            self.session.close()
        elif key == "loop_enabled" and not value:
            self.navigator.cancel_pending()

    def _on_captcha_triggered(self, owner: str) -> None:
        self.navigator.cancel_pending()
        if self.superkey.is_in_ready_tap():
            self.superkey.stop("画像認証打断")
        if self.artifact.enhancing:
            self.artifact.stop_enhance("画像認証打断")

    def _capture_main_screenshot(self) -> tuple[bytes, str, str] | None:
        """抓取主战斗页当前截图（仅随验证码告警发送，便于用户查看后手动处理）。"""
        client = self.session.client
        if client is None or not client.alive:
            return None
        raw = client.call(
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": 80},
            timeout=5.0,
        )
        b64 = raw.get("data") if isinstance(raw, dict) else None
        if not b64:
            return None
        return (base64.b64decode(b64), "captcha.jpg", "image/jpeg")

    def _resolve_captcha_owner(self) -> str | None:
        """按流程发起方归属认领验证码；纯手动游玩返回 None（不推送）。"""
        if self.loop.is_locked_active:
            return "Loop"
        if self.autojoin.enabled and self.autojoin.auto_return_pending:
            return "Autojoin"
        if self.superkey.enabled:
            return "SuperKey"
        return None

    # ---------------- lifecycle ----------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self.network.start()
        self.autocollect.start()
        self.artifact.start()
        self._thread = threading.Thread(target=self._loop, name="unified-engine", daemon=True)
        self._thread.start()
        self.log.info("Core", "一体化 CDP 引擎已启动，等待连接 Chrome GBF 页面…")

    def stop(self) -> None:
        self._running = False
        self.superkey.stop("程序退出")
        self.autojoin.reset_all_state()
        self.autocollect.stop()
        self.artifact.stop()
        self.image_cache.stop()
        self.navigator.cancel_pending()
        self.network.stop()
        self.session.close()

    # ---------------- quick actions ----------------

    def lock_current_url(self) -> tuple[bool, str]:
        url = self.last_url or self.session.current_url
        h = self.last_hash or self.session.current_hash
        if not url or "supporter" not in h:
            return False, "当前不在选人页（supporter）"
        self.config.set("loop_target_url", url)
        self.config.set("loop_enabled", True)
        self.log.info("Loop", f"已锁定目标副本: {url}")
        return True, url

    def clear_locked_url(self) -> None:
        self.config.set("loop_target_url", "")
        self.config.set("loop_enabled", False)
        self.log.info("Loop", "已清除锁定目标 URL")

    def jump_to_locked_url(self) -> None:
        url = str(self.config.get("loop_target_url", "") or "")
        if url:
            self.navigator.jump_single(url, reason="快捷点击目标ID")

    # ---------------- main loop ----------------

    def _next_sleep_s(self) -> float:
        if self.superkey.is_in_ready_tap():
            return 0.0
        if self.superkey.enabled:
            ctx = self.superkey.active_battle
            if ctx is not None and ctx.state == BattleCtx.LOADING:
                if (time.monotonic() - ctx.entered_at) < float(self.config.get("sk_ready_tap_timeout", 120.0)):
                    return 0.04
            return max(0.03, int(self.config.get("sk_poll_ms", 100)) / 1000.0)
        if self.loop.is_locked_active or self.autojoin.enabled:
            return 0.12
        return 0.35

    def _step(self) -> None:
        self.session.ensure_connected()

        if self.superkey.is_in_ready_tap():
            self.superkey.step_ready_tap()
            return

        info = self.session.eval_json(DETECT_PAGE_JS, timeout=4.0)
        page = str(info.get("page", "other"))
        h = str(info.get("hash", "") or "")
        href = str(info.get("href", "") or "")

        self.last_page = page
        self.last_hash = h
        if href:
            self.last_url = href
            self.session.update_location(url=href)
        else:
            self.session.update_location(hash_str=h)

        # 全页面弹窗收集（测试阶段自动落盘记录所有弹窗标题、按钮与正文，方便后续按类型定制策略）
        self._record_popup(page, h, info)

        # 最高优先级：画像認証检测（冻结一切自动化动作含 SuperKey）
        captcha_vis = bool(info.get("captcha", False))
        blocked = self.captcha.update(
            url=href or self.session.current_url,
            hash_str=h,
            captcha_visible=captcha_vis,
            owner=self._resolve_captcha_owner(),
        )
        if blocked:
            return

        # AutoJoin 正在独立执行 Extra 自动补豆闭环时，暂停常规点击避免干扰
        if self.autojoin.is_refilling_bp:
            return

        self.loop.on_page_info(info)
        self.autojoin.on_page_info(info)
        self.superkey.on_page_info(info)

    def _record_popup(self, page: str, cur_hash: str, info: dict) -> None:
        hdr = str(info.get("popupHeader", "") or "").strip()
        body = str(info.get("popupBody", "") or "").strip()
        if not hdr and not body:
            self._last_popup_sig = None
            return
        btns = info.get("popupBtns") or []
        sig = (page, cur_hash, hdr, body[:160])
        now = time.monotonic()
        if sig == self._last_popup_sig and (now - self._last_popup_log_at) < 10.0:
            return
        self._last_popup_sig = sig
        self._last_popup_log_at = now
        self.log.info(
            "Popup",
            f"捕获弹窗 page={page} hash={cur_hash} header={hdr!r} btns={btns} body={body[:160]!r}",
        )

    def _loop(self) -> None:
        while self._running:
            try:
                self._step()
                self._fails = 0
                self._eval_fails = 0
            except (CdpError, OSError, ValueError, TypeError, http.client.HTTPException) as exc:
                self._fails += 1
                msg = str(exc)[:140] or exc.__class__.__name__
                if self.session.connected:
                    self._eval_fails += 1
                    if self._eval_fails >= self.MAX_CONSECUTIVE_EVAL_FAILS:
                        self.log.warn("Core", f"连续 {self._eval_fails} 次页面探测失败（{msg}），重置连接…")
                        self.session.close()
                        self.superkey.reset_cursor()
                        self._eval_fails = 0
                        self._last_err_log = time.monotonic()
                        time.sleep(0.5)
                    else:
                        if time.monotonic() - self._last_err_log > 8.0:
                            self._last_err_log = time.monotonic()
                            self.log.debug("Core", f"页面刷新/过渡中（{msg}），保持连接重试")
                        time.sleep(0.25)
                else:
                    self.last_page = "disconnected"
                    self.superkey.reset_cursor()
                    if time.monotonic() - self._last_err_log > 15.0:
                        self._last_err_log = time.monotonic()
                        self.log.warn("Core", f"等待连接 Chrome GBF 页面：{msg}")
                    time.sleep(min(0.5 * self._fails, 3.0))
                continue

            sleep_s = self._next_sleep_s()
            if sleep_s > 0:
                time.sleep(sleep_s)
