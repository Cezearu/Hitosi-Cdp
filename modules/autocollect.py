"""自动收菜模块（AutoCollectModule）— 单 Chrome 双标签页后台自动结算（零 DOM 注入）。

替代原 Edge + 篡改猴脚本「自动收菜助手 (无限刷新版)」，具备以下特性：
  1. 独立后台 CDP 会话（GbfSession role="collect"）与独立 NetworkBus，自动避开主战斗标签页；
  2. 支持同窗口双标签页（前台战斗 + 后台自动结算），亦天然兼容独立双窗口；
  3. Python 侧定时驱动，完全不受 Chrome 后台标签页 JS setTimeout 节流影响；
  4. 优先级逻辑：
     - 最高优先级：主窗触发画像認証（CaptchaGuard.is_active）时自动暂停；
     - 冲突恢复：检测到「処理待機中」弹窗自动延迟 F5 刷新恢复；
     - 未领取列表（#quest/assist/unclaimed）：发现副本后宽松随机延迟进入 #result_multi/<id>，无副本则按基准±随机偏移定时刷新；
     - 结算页（#result_multi/...）：检测目标宝箱（如 10_79 绯绯金）/ 空页 / 返回按钮，确认后宽松延迟返回未领取列表（切走页面自动放弃返回不抢页面）；
  5. 一键在后台新建 #quest/assist/unclaimed 标签页并绑定，同时为 Phase 5/6 肝度统计无缝采集后台结算掉落流。
"""

from __future__ import annotations

import http.client
import random
import re
import threading
import time
from typing import Any, Callable

from core.captcha import CaptchaGuard
from core.cdp import CdpError, create_target, list_targets
from core.config import ConfigStore
from core.logger import LogBus
from core.network_bus import NetworkBus
from core.recovery import ReloadBackoff, classify_gbf_popup, is_browser_error_url, is_crash_cdp_error
from core.session import GbfSession

__all__ = ["AutoCollectModule", "DETECT_COLLECT_JS", "select_collect_target"]

_UNCLAIMED_HASH = "#quest/assist/unclaimed"
_RESULT_MULTI_HASH = "#result_multi/"
_RESULT_DETAIL_HASH = "#result_multi/detail/"
_RESULT_RAID_RE = re.compile(r"#result_multi/(?:empty/)?(\d+)")

# 收菜页只读探测（一次评估拿回冲突弹窗、未领取列表与结算宝箱/按钮状态）
DETECT_COLLECT_JS = r"""
(() => {
  const hash = location.hash || '';
  const href = location.href || '';
  const vis = el => {
    if (!el) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0
      && (el.offsetParent !== null || el.getClientRects().length > 0);
  };

  const browserError = (
    location.protocol === 'chrome-error:' ||
    href.indexOf('chrome-error://') === 0 ||
    !!document.querySelector('#main-frame-error, .neterror, #sub-frame-error') ||
    (document.readyState === 'complete' &&
      !document.querySelector('#wrapper, .contents, .cnt-global-header, #cnt-global-header') &&
      /\b(502|503|504)\b|bad gateway|service unavailable|gateway time-?out/i.test((document.body && document.body.innerText) || ''))
  );

  let popupHeader = '';
  let popupBody = '';
  let conflict = false;
  for (const el of document.querySelectorAll('.prt-popup-header')) {
    if (vis(el)) {
      const hdr = (el.textContent || '').trim();
      const root = el.closest('.popup-view-root, .pop-usual') || el.parentElement;
      const bodyEl = root ? root.querySelector('.prt-popup-body, .txt-popup-body') : null;
      const bodyTxt = bodyEl ? (bodyEl.textContent || '').replace(/\s+/g, ' ').trim() : '';
      if (!popupHeader && !popupBody) {
        popupHeader = hdr;
        popupBody = bodyTxt;
      }
      if (hdr.indexOf('処理待機中') !== -1 || bodyTxt.indexOf('処理待機中') !== -1) {
        conflict = true;
        popupHeader = hdr;
        popupBody = bodyTxt;
        break;
      }
    }
  }
  if (!popupHeader && !popupBody) {
    for (const root of document.querySelectorAll('.pop-usual.pop-show, .popup-view-root .pop-show')) {
      if (vis(root)) {
        const bodyEl = root.querySelector('.prt-popup-body, .txt-popup-body');
        const bodyTxt = bodyEl ? (bodyEl.textContent || '').replace(/\s+/g, ' ').trim() : '';
        if (bodyTxt) {
          const hdrEl = root.querySelector('.prt-popup-header');
          popupHeader = hdrEl ? (hdrEl.textContent || '').trim() : '';
          popupBody = bodyTxt;
          if (popupHeader.indexOf('処理待機中') !== -1 || bodyTxt.indexOf('処理待機中') !== -1) {
            conflict = true;
          }
          break;
        }
      }
    }
  }

  let firstRaidId = '';
  let unclaimedCount = 0;
  let listReady = false;
  const unclaimedIds = [];
  const unclaimedMeta = [];
  if (hash.indexOf('#quest/assist/unclaimed') !== -1) {
    const btns = document.querySelectorAll('.btn-multi-raid.lis-raid[data-href^="result_multi/"]');
    unclaimedCount = btns.length;
    for (const b of btns) {
      const dh = b.getAttribute('data-href') || '';
      const parts = dh.split('/');
      if (parts.length >= 2 && parts[1]) {
        const rid = parts[1];
        unclaimedIds.push(rid);
        let qid = (b.getAttribute('data-quest-id') || '').trim();
        let cname = (b.getAttribute('data-chapter-name') || '').trim();
        if (!cname) {
          const nmEl = b.querySelector('.txt-raid-name, .txt-quest-name, .prt-raid-name, .txt-enemy-name');
          if (nmEl) cname = (nmEl.textContent || '').trim();
        }
        let bossImgId = '';
        const imgs = b.querySelectorAll('img');
        for (const im of imgs) {
          const src = im.getAttribute('src') || '';
          if (!qid) {
            const mq = src.match(/\/(?:lobby|quest\/assets\/lobby)\/(\d+)/i);
            if (mq) qid = mq[1];
          }
          if (!bossImgId) {
            const me = src.match(/\/assets\/enemy\/[sm]\/(\d+)/i);
            if (me) bossImgId = me[1];
          }
        }
        unclaimedMeta.push({ raidId: rid, questId: qid, chapterName: cname, bossImgId });
      }
    }
    if (unclaimedIds.length > 0) {
      firstRaidId = unclaimedIds[0];
    }
    const loadingEl = document.querySelector('#loading, .prt-loading');
    const isLoading = !!(loadingEl && vis(loadingEl));
    const hasListDom = !!(
      unclaimedIds.length > 0 ||
      document.querySelector('.prt-list-top, .cnt-assist, .txt-empty, .prt-empty, .txt-lead, .prt-assist-list, .lis-empty')
    );
    listReady = (document.readyState === 'complete') && hasListDom && !isLoading;
  }

  let isEmpty = false;
  let hasBackBtn = false;
  if (hash.indexOf('#result_multi/') !== -1 && hash.indexOf('#result_multi/detail/') === -1) {
    isEmpty = hash.indexOf('/empty') !== -1;
    const backBtn = document.querySelector('.btn-control, .btn-result-ok');
    hasBackBtn = !!(backBtn && vis(backBtn));
  }

  return JSON.stringify({
    hash,
    href,
    browserError,
    popupHeader,
    popupBody,
    conflict,
    firstRaidId,
    unclaimedIds,
    unclaimedMeta,
    unclaimedCount,
    listReady,
    isEmpty,
    hasBackBtn,
  });
})()
"""


def select_collect_target(targets: list[dict], *, main_target_id: str = "") -> dict | None:
    """从 Chrome 打开的 GBF 页面中选择专用于自动收菜的标签页（绝不抢占主战斗页）。"""
    candidates = [t for t in targets if str(t.get("id", "")) != main_target_id]
    if not candidates:
        return None
    # 1. 优先匹配停留在 #quest/assist/unclaimed 的标签页
    for t in candidates:
        if _UNCLAIMED_HASH in str(t.get("url", "")):
            return t
    # 2. 次优匹配停留在 #result_multi 的标签页（排除手动翻看的历史详情页 #result_multi/detail/）
    for t in candidates:
        u = str(t.get("url", ""))
        if _RESULT_MULTI_HASH in u and _RESULT_DETAIL_HASH not in u:
            return t
    return None


class AutoCollectModule:
    CONFLICT_COOLDOWN_S = 3.5
    RESULT_FALLBACK_TIMEOUT_S = 12.0
    MIN_WAKE_INTERVAL_S = 6.5
    MIN_RELOAD_INTERVAL_S = 6.5
    EMPTY_RECONCILE_SETTLE_S = 5.0
    FAST_POLL_MIN_S = 6.5
    FAST_POLL_MAX_S = 8.5

    def __init__(
        self,
        main_session: GbfSession,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        *,
        on_raid_finished: Callable[[str, str], None] | None = None,
        on_unclaimed_meta: Callable[[list[dict[str, str]]], None] | None = None,
    ) -> None:
        self.main_session = main_session
        self.config = config
        self.log = logger
        self.captcha = captcha
        self._on_raid_finished = on_raid_finished
        self._on_unclaimed_meta = on_unclaimed_meta

        self.session = GbfSession(
            config,
            logger,
            role="collect",
            log_module="AutoCollect",
            target_selector=lambda targets: select_collect_target(
                targets, main_target_id=self.main_session.target_id
            ),
        )
        self.network = NetworkBus(self.session, logger, log_module="Network:collect")
        self.network.subscribe_result_index_200(self._on_result_index_200)

        self._lock = threading.Lock()
        self._running = False
        self._thread: threading.Thread | None = None

        # 运行状态（供 GUI 展示）
        self.last_hash: str = ""
        self.last_url: str = ""
        self.unclaimed_count: int = 0
        self.status_text: str = "未启动"
        self.stats = {"collected": 0, "conflicts": 0, "recoveries": 0}

        # 内部节拍状态
        self._busy = False
        self._next_refresh_at: float | None = None
        self._last_wake_at: float = 0.0
        self._last_reload_at: float = 0.0
        self._empty_reconciled_at: float = -1.0
        self._fast_poll_checker: Callable[[], bool] | None = None
        self._on_unclaimed_empty: Callable[[], Any] | None = None
        self._last_conflict_at: float = 0.0
        self._result_hash_seen: str = ""
        self._result_entered_at: float = 0.0
        self._result_200_for_hash: str = ""
        self._last_err_log: float = 0.0
        self._eval_fails: int = 0
        self._recovery_backoff = ReloadBackoff()
        self._expect_unclaimed_after_recovery_until: float = 0.0
        self._last_maint_log_at: float = 0.0

        self.config.subscribe(self._on_config_changed)

    # ---------------- properties ----------------

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("autocollect_enabled", False))

    @property
    def connected(self) -> bool:
        return self.session.connected

    @property
    def target_id(self) -> str:
        return self.session.target_id

    @property
    def is_monitoring_active(self) -> bool:
        h = self.last_hash or self.session.current_hash or ""
        return bool(self.enabled and self.connected and (_UNCLAIMED_HASH in h or _RESULT_MULTI_HASH in h))

    def set_fast_poll_checker(self, fn: Callable[[], bool] | None) -> None:
        self._fast_poll_checker = fn

    def set_unclaimed_empty_callback(self, fn: Callable[[], Any] | None) -> None:
        self._on_unclaimed_empty = fn

    def request_immediate_refresh(self, reason: str = "") -> None:
        """外部联动（如河道堵车 / 无限自发换场）：唤醒收菜页尽快刷一次未领取列表，带防频刷与防打断渲染保护。"""
        if not self.enabled or not self.connected or self.captcha.is_active:
            return
        now = time.monotonic()
        with self._lock:
            if (now - self._last_wake_at) < self.MIN_WAKE_INTERVAL_S:
                return
            self._last_wake_at = now
            min_due = (self._last_reload_at + self.MIN_RELOAD_INTERVAL_S) if self._last_reload_at > 0.0 else 0.0
            if min_due > now:
                # 刚触发过 Page.reload 不足 4s：让当前未领取页完成 AJAX 渲染后再刷，绝不中途打断
                if self._next_refresh_at is None or self._next_refresh_at > min_due:
                    self._next_refresh_at = min_due
            else:
                self._next_refresh_at = 0.0
        if reason:
            self.log.debug("AutoCollect", f"收到加速查菜唤醒（{reason}）")

    @property
    def origin(self) -> str:
        if self.session.current_url:
            return self.session.origin
        return self.main_session.origin

    @property
    def unclaimed_url(self) -> str:
        return f"{self.origin}/{_UNCLAIMED_HASH}"

    def set_unclaimed_meta_callback(self, fn: Callable[[list[dict[str, str]]], None] | None) -> None:
        self._on_unclaimed_meta = fn

    def _notify_raid_finished(self, raid_id: str, stage: str) -> None:
        if not raid_id or self._on_raid_finished is None:
            return
        try:
            self._on_raid_finished(raid_id, stage)
        except Exception as exc:  # noqa: BLE001
            self.log.debug("AutoCollect", f"联动回调异常 ({raid_id}): {exc}")

    def _rand_action_delay_s(self) -> float:
        lo = max(100, int(self.config.get("ac_action_delay_min", 600)))
        hi = max(lo, int(self.config.get("ac_action_delay_max", 1400)))
        return random.randint(lo, hi) / 1000.0

    def _rand_refresh_delay_s(self) -> float:
        if self._fast_poll_checker is not None:
            try:
                if self._fast_poll_checker():
                    return random.uniform(self.FAST_POLL_MIN_S, self.FAST_POLL_MAX_S)
            except Exception:  # noqa: BLE001
                pass
        base = int(self.config.get("ac_refresh_base", 10000))
        rmin = int(self.config.get("ac_refresh_range_min", -2345))
        rmax = max(rmin, int(self.config.get("ac_refresh_range_max", 2678)))
        return max(2500, base + random.randint(rmin, rmax)) / 1000.0

    # ---------------- lifecycle ----------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self.network.start()
        self._thread = threading.Thread(target=self._loop, name="autocollect-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._reset_timers()
        self.network.stop()
        self.session.close()

    def _reset_timers(self) -> None:
        with self._lock:
            self._busy = False
            self._next_refresh_at = None
            self._result_hash_seen = ""
            self._result_entered_at = 0.0
            self._result_200_for_hash = ""

    def _on_config_changed(self, key: str, value: Any) -> None:
        if key == "autocollect_enabled":
            if not value:
                self._reset_timers()
                self.status_text = "已暂停"
                self.log.info("AutoCollect", "自动收菜已关闭")
            else:
                self._reset_timers()
                self.status_text = "运行中"
                self.log.info("AutoCollect", "自动收菜已开启，等待附着后台收菜标签页…")
        elif key in ("cdp_endpoint", "url_match"):
            self.session.close()

    def _on_result_index_200(self, path: str) -> None:
        h = self.last_hash or self.session.current_hash
        if _RESULT_MULTI_HASH in h and _RESULT_DETAIL_HASH not in h:
            self._result_200_for_hash = h

    # ---------------- tab creation & binding ----------------

    def open_or_bind_collect_tab(self) -> tuple[bool, str]:
        """在当前 Chrome 窗口后台新建 #quest/assist/unclaimed 标签页（若已有则直接绑定）。"""
        endpoint = str(self.config.get("cdp_endpoint", "http://127.0.0.1:9222"))
        url_match = str(self.config.get("url_match", "granbluefantasy"))
        target_url = self.unclaimed_url

        # 1. 若已存在可用的收菜标签页，直接绑定不重复新建
        try:
            targets = list_targets(endpoint, url_match, timeout=3.0)
            existing = select_collect_target(targets, main_target_id=self.main_session.target_id)
            if existing:
                tid = str(existing.get("id", ""))
                self.session.close()
                self.session.pin_target(tid)
                self.log.info("AutoCollect", f"已绑定已有收菜标签页 {tid[:12]}…")
                return True, f"已绑定已有收菜页 ({tid[:10]}…)"
        except (CdpError, OSError):
            pass

        # 2. 优先通过主会话 Target.createTarget(background=True) 在后台静默新建，不抢主战焦点
        new_tid = ""
        main_client = self.main_session.client
        if main_client is not None and main_client.alive:
            try:
                res = main_client.call(
                    "Target.createTarget",
                    {"url": target_url, "background": True},
                    timeout=5.0,
                )
                new_tid = str((res or {}).get("targetId") or "")
            except (CdpError, OSError) as exc:
                self.log.debug("AutoCollect", f"Target.createTarget 不可用，回退 /json/new: {exc}")

        # 3. 回退 Chrome HTTP /json/new
        if not new_tid:
            try:
                created = create_target(endpoint, target_url, timeout=4.0)
                new_tid = str(created.get("id") or "")
            except (CdpError, OSError) as exc:
                return False, f"新建收菜标签页失败: {exc}"

        if not new_tid:
            return False, "Chrome 未返回新标签页 ID"

        self.session.close()
        self.session.pin_target(new_tid)
        self.log.info("AutoCollect", f"已在当前 Chrome 窗口新建后台收菜页 {new_tid[:12]}… ({target_url})")
        return True, f"已新建并绑定后台收菜页 ({new_tid[:10]}…)"

    def rebind_collect_tab(self) -> None:
        """清除固定绑定并重新搜索已打开的 #quest/assist/unclaimed 标签页。"""
        self.session.clear_pin()
        self.session.close()
        self._reset_timers()
        self.log.info("AutoCollect", "已重置收菜标签页绑定，重新扫描 Chrome 标签页…")

    # ---------------- core state machine (unit-testable) ----------------

    def _navigate(self, url: str, reason: str) -> bool:
        try:
            client = self.session.ensure_connected()
            client.call("Page.navigate", {"url": url}, timeout=8.0)
            self.session.update_location(url=url)
            if _UNCLAIMED_HASH in url:
                with self._lock:
                    self._last_reload_at = time.monotonic()
            self.log.debug("AutoCollect", f"navigate ({reason}) -> {url}")
            return True
        except (CdpError, OSError) as exc:
            self.log.warn("AutoCollect", f"Page.navigate 失败 ({reason}): {exc}")
            return False

    def _reload(self, reason: str, *, ignore_cache: bool = False) -> bool:
        try:
            client = self.session.ensure_connected()
            with self._lock:
                self._last_reload_at = time.monotonic()
            client.call("Page.reload", {"ignoreCache": bool(ignore_cache)}, timeout=8.0)
            self.log.debug("AutoCollect", f"reload ({reason}, ignoreCache={ignore_cache})")
            return True
        except (CdpError, OSError) as exc:
            self.log.warn("AutoCollect", f"Page.reload 失败 ({reason}): {exc}")
            return False

    def _auto_recovery_enabled(self) -> bool:
        return bool(self.config.get("auto_page_recovery", True))

    def _recover_collect_page(
        self,
        reason: str,
        *,
        ignore_cache: bool = False,
        use_crash_recovery: bool = False,
        navigate_unclaimed: bool = False,
        async_exec: bool = False,
    ) -> bool:
        """后台收菜页崩溃 / 浏览器错页 / 版本更新或通信错误弹窗的统一退避自愈。"""
        if not self.enabled or not self._auto_recovery_enabled() or self.captcha.is_active:
            return False
        now = time.monotonic()
        if not self._recovery_backoff.can_attempt(now):
            remain = self._recovery_backoff.seconds_until_next(now)
            self.status_text = f"异常待恢复（{remain:.0f}s 后重试）"
            return False

        attempt = self._recovery_backoff.record_attempt(now)
        self._next_refresh_at = None
        self._expect_unclaimed_after_recovery_until = now + 25.0
        self.status_text = f"收菜页自愈恢复中（第 {attempt} 次）…"

        def run_recovery() -> bool:
            ok = False
            try:
                if use_crash_recovery:
                    ok = self.session.recover_crashed_page(
                        fallback_url=self.unclaimed_url,
                        ignore_cache=ignore_cache,
                        reason=f"{reason} (第 {attempt} 次)",
                    )
                elif navigate_unclaimed:
                    self.log.warn("AutoCollect", f"检测到{reason} → 导航回未领取列表恢复 (第 {attempt} 次)")
                    ok = self._navigate(self.unclaimed_url, reason=f"自愈回未领取:{reason}")
                else:
                    self.log.warn(
                        "AutoCollect",
                        f"检测到{reason} → 自动刷新恢复"
                        f"{' (ignoreCache)' if ignore_cache else ''} (第 {attempt} 次)",
                    )
                    ok = self._reload(f"自愈刷新:{reason}", ignore_cache=ignore_cache)
                if ok:
                    self.stats["recoveries"] = self.stats.get("recoveries", 0) + 1
            finally:
                if async_exec:
                    self._busy = False
            return ok

        if async_exec:
            self._busy = True
            threading.Thread(target=run_recovery, name="ac-recover", daemon=True).start()
            return True
        return run_recovery()

    def step_once(self) -> None:
        """执行单次探测与状态推进。"""
        info = self.session.eval_json(DETECT_COLLECT_JS, timeout=4.0)
        h = str(info.get("hash", "") or "")
        href = str(info.get("href", "") or "")
        is_browser_err = bool(info.get("browserError", False)) or is_browser_error_url(href)
        self.last_hash = h
        if href and not is_browser_err:
            self.last_url = href
            self.session.update_location(url=href)
        elif not is_browser_err:
            self.session.update_location(hash_str=h)
        if _UNCLAIMED_HASH in h:
            self.unclaimed_count = int(info.get("unclaimedCount", 0) or 0)
        elif _RESULT_MULTI_HASH not in h:
            self.unclaimed_count = 0

        if not self.enabled:
            self.status_text = "已连接（待机）"
            return

        if self.captcha.is_active:
            self.status_text = "验证码冻结中"
            self._next_refresh_at = None
            return

        if self._busy:
            return

        now = time.monotonic()

        # 优先级 0：浏览器错误页（断网 / chrome-error:// / 502 / 503）自动拉回未领取列表
        if is_browser_err:
            nav_back = is_browser_error_url(href) or ("granbluefantasy" not in href.lower())
            self._recover_collect_page(
                f"浏览器错误页({href or 'unknown'})",
                navigate_unclaimed=nav_back,
                async_exec=True,
            )
            return

        # 优先级 1：弹窗统一分类（画像認証冻结 / 维护不硬刷 / 版本更新强制刷新 / 処理待機中 / 通信错误）
        popup_hdr = str(info.get("popupHeader", "") or "")
        popup_body = str(info.get("popupBody", "") or "")
        pop_kind = classify_gbf_popup(popup_hdr, popup_body)
        if pop_kind == "captcha":
            self.status_text = "验证码冻结中"
            self._next_refresh_at = None
            return
        if pop_kind == "maintenance":
            self._next_refresh_at = None
            self.status_text = "游戏维护中，暂缓刷新"
            if now - self._last_maint_log_at >= 60.0:
                self._last_maint_log_at = now
                self.log.warn("AutoCollect", f"检测到游戏维护提示（{popup_hdr or popup_body[:30]}），暂缓刷新")
            return
        if pop_kind == "version_update":
            self._recover_collect_page(
                f"版本更新弹窗({popup_hdr or popup_body[:24]})",
                ignore_cache=True,
                async_exec=True,
            )
            return

        # 冲突弹窗「処理待機中」自动 F5 恢复
        if info.get("conflict") or pop_kind == "conflict":
            if now - self._last_conflict_at >= self.CONFLICT_COOLDOWN_S:
                self._last_conflict_at = now
                self._next_refresh_at = None
                self._busy = True
                self.stats["conflicts"] += 1
                self.status_text = "处理待機冲突，刷新恢复中…"
                self.log.warn("AutoCollect", "检测到「処理待機中」弹窗 → 缓冲后刷新恢复")

                def do_conflict_reload() -> None:
                    try:
                        time.sleep(random.uniform(0.55, 0.90))
                        if self.enabled and not self.captcha.is_active:
                            self._reload("処理待機中冲突恢复")
                    finally:
                        self._busy = False

                threading.Thread(target=do_conflict_reload, name="ac-conflict", daemon=True).start()
            return

        if pop_kind == "network_error":
            self._recover_collect_page(
                f"通信错误弹窗({popup_hdr or popup_body[:24]})",
                ignore_cache=False,
                async_exec=True,
            )
            return

        # 优先级 2：未领取列表页（#quest/assist/unclaimed）
        if _UNCLAIMED_HASH in h:
            self._recovery_backoff.note_healthy(now)
            self._expect_unclaimed_after_recovery_until = 0.0
            self._result_hash_seen = ""
            unclaimed_ids: list[str] = [str(x) for x in (info.get("unclaimedIds") or []) if x]
            first_rid = str(info.get("firstRaidId") or (unclaimed_ids[0] if unclaimed_ids else ""))
            if first_rid and first_rid not in unclaimed_ids:
                unclaimed_ids.insert(0, first_rid)
            # 跨标签页即时通知：凡出现在未领取列表的 raidId 均已确认结束
            raw_meta = info.get("unclaimedMeta")
            if isinstance(raw_meta, list) and raw_meta and self._on_unclaimed_meta is not None:
                try:
                    self._on_unclaimed_meta([m for m in raw_meta if isinstance(m, dict)])
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("AutoCollect", f"未领取副本元数据回调异常: {exc}")
            for rid in unclaimed_ids:
                self._notify_raid_finished(rid, "unclaimed")

            if first_rid:
                self._next_refresh_at = None
                self._busy = True
                delay_s = self._rand_action_delay_s()
                self.status_text = f"发现 {self.unclaimed_count} 个待结算，准备进入 {first_rid}…"
                self.log.info("AutoCollect", f"发现待结算副本 {first_rid}（共 {self.unclaimed_count} 个），{delay_s:.2f}s 后进入")

                def do_enter() -> None:
                    try:
                        time.sleep(delay_s)
                        if not self.enabled or self.captcha.is_active:
                            return
                        if _UNCLAIMED_HASH not in (self.session.current_hash or ""):
                            return
                        target = f"{self.origin}/{_RESULT_MULTI_HASH}{first_rid}"
                        self._navigate(target, reason=f"进入结算:{first_rid}")
                    finally:
                        self._busy = False

                threading.Thread(target=do_enter, name="ac-enter", daemon=True).start()
                return

            # 列表为空且页面已稳定渲染（DOM 就绪且距上次刷新/跳回 ≥ 5s）→ 通知河道模块清理超限残留幽灵记录
            list_ready = bool(info.get("listReady", True))
            if (
                self._on_unclaimed_empty is not None
                and list_ready
                and self._last_reload_at > 0.0
                and (now - self._last_reload_at) >= self.EMPTY_RECONCILE_SETTLE_S
                and self._empty_reconciled_at != self._last_reload_at
            ):
                self._empty_reconciled_at = self._last_reload_at
                try:
                    self._on_unclaimed_empty()
                except Exception as exc:  # noqa: BLE001
                    self.log.debug("AutoCollect", f"未领取空列表校准回调异常: {exc}")

            # 列表为空 → 按基准 + 随机偏移定时刷新（同时严守最小刷新间距，避免打断正在加载的列表）
            with self._lock:
                if self._next_refresh_at is None:
                    delay_s = self._rand_refresh_delay_s()
                    self._next_refresh_at = now + delay_s
                    self.log.debug("AutoCollect", f"暂无待结算副本，{delay_s:.2f}s 后刷新列表")
                min_due = (self._last_reload_at + self.MIN_RELOAD_INTERVAL_S) if self._last_reload_at > 0.0 else 0.0
                due_at = max(self._next_refresh_at, min_due)
                remain = max(0.0, due_at - now)
                should_reload = now >= due_at
                if should_reload:
                    self._next_refresh_at = None
            self.status_text = f"待机监控中（{remain:.1f}s 后刷新）"
            if should_reload:
                self._busy = True
                try:
                    self._reload("定时刷新未领取列表")
                finally:
                    self._busy = False
            return

        # 优先级 3：结算结果页（#result_multi/...，排除手动翻看的历史详情页 #result_multi/detail/）
        if _RESULT_MULTI_HASH in h and _RESULT_DETAIL_HASH not in h:
            self._recovery_backoff.note_healthy(now)
            self._expect_unclaimed_after_recovery_until = 0.0
            self._next_refresh_at = None
            if self._result_hash_seen != h:
                self._result_hash_seen = h
                self._result_entered_at = now

            is_empty = bool(info.get("isEmpty"))
            has_back = bool(info.get("hasBackBtn"))
            net_ready = self._result_200_for_hash == h and (now - self._result_entered_at) >= 1.2
            fallback_ready = (now - self._result_entered_at) >= self.RESULT_FALLBACK_TIMEOUT_S

            if is_empty or has_back or net_ready or fallback_ready:
                self._busy = True
                m_rid = _RESULT_RAID_RE.search(h)
                rid_label = m_rid.group(1) if m_rid else ""
                if rid_label:
                    self.unclaimed_count = max(0, self.unclaimed_count - 1)
                    self._notify_raid_finished(rid_label, "result")

                delay_s = 0.6 + self._rand_action_delay_s()
                self.status_text = f"结算完成，{delay_s:.2f}s 后返回列表…"
                reason_lbl = "空页" if is_empty else ("按钮" if has_back else ("结算200" if net_ready else "超时兜底"))
                self.log.debug(
                    "AutoCollect",
                    f"结果确认 ({reason_lbl})，{delay_s:.2f}s 后回未领取页",
                )

                def do_back() -> None:
                    try:
                        time.sleep(delay_s)
                        if not self.enabled or self.captcha.is_active:
                            return
                        cur_h = self.session.current_hash or ""
                        if _RESULT_MULTI_HASH not in cur_h or _RESULT_DETAIL_HASH in cur_h:
                            self.log.debug("AutoCollect", "页面已手动切走，取消自动返回列表")
                            return
                        if self._navigate(self.unclaimed_url, reason="结算完成回未领取列表"):
                            self.stats["collected"] += 1
                    finally:
                        self._busy = False

                threading.Thread(target=do_back, name="ac-back", daemon=True).start()
            else:
                self.status_text = "等待结算内容加载…"
            return

        # 刚经历自愈刷新后若被游戏重定向至 #top / #mypage / 空 hash，自动拉回未领取列表
        if (
            now < self._expect_unclaimed_after_recovery_until
            and self._auto_recovery_enabled()
            and (not h or h in ("#top", "#mypage", "#error") or h.startswith("#top/"))
        ):
            self._recover_collect_page(
                f"自愈后重定向({h or '/'})",
                navigate_unclaimed=True,
                async_exec=True,
            )
            return

        # 其它页面：静默停止刷新，绝不抢占用户手动浏览
        self._next_refresh_at = None
        self._result_hash_seen = ""
        self.status_text = f"非收菜页静默待机 ({h or '/'})"

    # ---------------- background thread ----------------

    def _loop(self) -> None:
        while self._running:
            if not self.enabled and not self.session.connected:
                self.status_text = "未开启"
                time.sleep(0.5)
                continue

            if self.enabled and not self.captcha.is_active and self.session.crashed:
                recovered = self._recover_collect_page("渲染进程崩溃", use_crash_recovery=True)
                time.sleep(1.0 if recovered else 0.8)
                continue

            try:
                self.session.ensure_connected()
                self.step_once()
                self._eval_fails = 0
            except (CdpError, OSError, ValueError, TypeError, http.client.HTTPException) as exc:
                msg = str(exc)[:140] or exc.__class__.__name__
                if self.session.connected:
                    self._eval_fails += 1
                    crash_hit = self.session.crashed or (self._eval_fails >= 3 and is_crash_cdp_error(exc))
                    if crash_hit or self._eval_fails >= 5:
                        recovered = self._recover_collect_page(
                            f"探测无响应/崩溃({msg})",
                            use_crash_recovery=True,
                        )
                        if not recovered:
                            self.log.warn("AutoCollect", f"收菜页连续探测失败（{msg}），重置连接…")
                            self.session.close()
                        self._eval_fails = 0
                        self._reset_timers()
                        time.sleep(1.0 if recovered else 0.5)
                    else:
                        time.sleep(0.5)
                else:
                    self.last_hash = ""
                    if (
                        self.enabled
                        and not self.captcha.is_active
                        and (self.session.crashed or (self.session.pinned_target_id and is_crash_cdp_error(exc)))
                    ):
                        if self._recover_collect_page(f"收菜页已崩溃({msg})", use_crash_recovery=True):
                            time.sleep(1.0)
                            continue
                    self.status_text = "未找到收菜页（请新建或打开 #quest/assist/unclaimed）"
                    if self.enabled and time.monotonic() - self._last_err_log > 20.0:
                        self._last_err_log = time.monotonic()
                        self.log.warn("AutoCollect", f"等待收菜标签页：{msg}")
                    time.sleep(1.5)
                continue

            time.sleep(0.5 if self.enabled else 1.2)
