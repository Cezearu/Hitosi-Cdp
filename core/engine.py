"""一体化主引擎（UnifiedEngine）— 编排会话、网络总线、导航、验证码守护、SuperKey、周回、Boss刷新与河道加入。"""

from __future__ import annotations

import base64
import http.client
import json
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.cdp import CdpClient, CdpError, create_target, list_targets
from core.chrome_launcher import (
    DEFAULT_CHROME_START_URL,
    build_chrome_launch_command,
    extract_cdp_port,
    is_local_cdp_endpoint,
    launch_chrome_process,
    resolve_chrome_executable,
)
from core.config import ConfigStore
from core.image_cache import ImageCache
from core.logger import LogBus
from core.mobile_sync_server import (
    MobileSyncServer,
    load_fallback_workspace_auth,
    resolve_default_tls_paths,
)
from core.navigator import Navigator
from core.network_bus import ApiJsonEvent, BattleActionEvent, BattleStartEvent, NetworkBus
from core.news_scanner import CampaignNewsScanner, READ_OPEN_NEWS_DOM_JS
from core.official_schedule import OfficialScheduleStore
from core.raid_db import RaidCatalog
from core.recovery import ReloadBackoff, classify_gbf_popup, is_browser_error_url, is_crash_cdp_error
from core.remote_control import RemoteController, normalize_gbf_url
from core.session import GbfSession
from modules.artifact import ArtifactEnhanceModule
from modules.autocollect import AutoCollectModule
from modules.autohost import AutoHostModule
from modules.autojoin import AutoJoinModule
from modules.battle_recorder import BattleRecorderModule
from modules.boss_refresh import BossRefreshModule
from modules.farm_stats import FarmStatsModule
from modules.loop import LoopModule
from modules.skill_refresh import SkillRefreshModule
from modules.special_drops import SpecialDropsModule
from modules.superkey import BattleCtx, DETECT_PAGE_JS, SuperKeyModule
from modules.tengen_auto import TengenAutoModule

__all__ = ["UnifiedEngine", "extract_quest_id_from_url"]

_QID_QUERY_RE = re.compile(r"quest_id=(\d+)")
_QID_SUPPORTER_RAID_RE = re.compile(r"#quest/supporter_raid/\d+/(\d+)", re.I)
_QID_SUPPORTER_RE = re.compile(r"#quest/supporter(?:_[a-z]+)?/(\d+)", re.I)
_QID_API_PATH_RE = re.compile(r"/(?:quest_data|supporter)/(\d+)", re.I)

_PROBE_TAB_STATE_JS = r"""
(() => JSON.stringify({
  visible: document.visibilityState === 'visible',
  focused: typeof document.hasFocus === 'function' ? !!document.hasFocus() : false,
  hash: location.hash || '',
  href: location.href || '',
  title: document.title || ''
}))()
"""

_PROBE_SUPPORTER_META_JS = r"""
(() => {
  const vis = el => {
    if (!el) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity || '1') > 0;
  };
  const clean = s => String(s || '').replace(/\s+/g, ' ').trim();
  const pickFirst = sels => {
    for (const sel of sels) {
      for (const el of document.querySelectorAll(sel)) {
        if (!vis(el)) continue;
        const t = clean(el.textContent);
        if (t) return { sel, text: t };
      }
    }
    return null;
  };

  const titleHit = pickFirst([
    '.txt-quest-title', '.prt-quest-title', '.txt-quest-name', '.prt-quest-name',
    '.txt-stage-title', '.prt-stage-name', '.prt-supporter-title',
    '.txt-chapter-name', '.prt-chapter-name', '.prt-header-title', '.txt-header-title',
  ]);
  const subHit = pickFirst([
    '.txt-chapter-name', '.prt-chapter-name', '.txt-quest-subtitle',
    '.prt-quest-subtitle', '.txt-difficulty', '.prt-quest-difficulty',
  ]);
  const apHit = pickFirst([
    '.txt-use-ap', '.prt-use-ap', '.txt-ap-num', '.prt-quest-ap', '.txt-stamina-use', '.prt-stamina',
  ]);
  const bpHit = pickFirst(['.txt-use-bp', '.prt-use-bp', '.txt-bp-num']);

  const numFrom = sel => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const m = clean(el.textContent).match(/-?\d+/);
    return m ? parseInt(m[0], 10) : null;
  };
  const staminaBefore = numFrom('.txt-stamina-before');
  const staminaAfter = numFrom('.txt-stamina-after');

  const candidates = [];
  const seenTxt = new Set();
  const root = document.querySelector('.cnt-quest-supporter, .prt-quest-detail, .contents') || document.body;
  if (root) {
    for (const el of root.querySelectorAll('[class*="quest"], [class*="title"], [class*="chapter"], [class*="stamina"], [class*="ap"], [class*="bp"]')) {
      if (!vis(el)) continue;
      if (el.children.length > 3) continue;
      const t = clean(el.textContent);
      if (!t || t.length > 60 || seenTxt.has(t)) continue;
      seenTxt.add(t);
      const cls = clean(el.className).slice(0, 48);
      candidates.push({ cls, text: t });
      if (candidates.length >= 10) break;
    }
  }

  const images = [];
  const seenImg = new Set();
  for (const img of document.querySelectorAll('img[src]')) {
    if (!vis(img)) continue;
    const src = String(img.getAttribute('src') || '');
    if (!src || seenImg.has(src)) continue;
    if (/quest|enemy|boss|banner|event|stage/i.test(src) && !/arrow|btn|icon_attr|ico_/i.test(src)) {
      seenImg.add(src);
      images.push(src);
      if (images.length >= 4) break;
    }
  }

  return JSON.stringify({
    href: location.href || '',
    hash: location.hash || '',
    docTitle: clean(document.title),
    questName: titleHit ? titleHit.text : '',
    questNameSel: titleHit ? titleHit.sel : '',
    chapterName: subHit ? subHit.text : '',
    apText: apHit ? apHit.text : '',
    bpText: bpHit ? bpHit.text : '',
    staminaBefore,
    staminaAfter,
    candidates,
    images,
  });
})()
"""


def extract_quest_id_from_url(url: str) -> str:
    """从选人页 URL 中提取精确 quest_id（兼容普通/多人/巴比伦/Hell扫荡格式）。"""
    u = str(url or "").strip()
    if not u:
        return ""
    if "skip_count" in u or "is_event_hell_skip" in u:
        return "Hell扫荡"
    for pat in (_QID_QUERY_RE, _QID_SUPPORTER_RAID_RE, _QID_SUPPORTER_RE):
        m = pat.search(u)
        if m:
            return m.group(1)
    parts = u.rstrip("/").split("/")
    if len(parts) >= 2 and parts[-2].isdigit():
        return parts[-2]
    return ""


_NEWS_DETAIL_HASH_RE = re.compile(r"^#news/detail/(\d+)(?:/|$)", re.I)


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

        # 本地物品/Boss/技能图标缓存 & 副本数据库（数据跟随 config.path 同目录，测试隔离零污染）
        data_dir = config.path.parent
        self.image_cache = ImageCache(data_dir / "img_cache", logger)
        seed_path = Path(__file__).resolve().parent.parent / "data_seed" / "raid_seed.json"
        self.raid_db = RaidCatalog(data_dir / "raid_catalog.json", logger=logger, seed_path=seed_path)

        # 业务模块
        self.superkey = SuperKeyModule(
            self.session, config, logger, self.navigator, self.captcha, network=self.network
        )
        self.boss_refresh = BossRefreshModule(
            self.session, self.network, self.navigator, config, logger, self.captcha, raid_db=self.raid_db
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
            raid_db=self.raid_db,
        )
        self.autohost = AutoHostModule(
            data_dir / "autohost_state.json",
            self.session,
            self.network,
            self.navigator,
            config,
            logger,
            self.captcha,
            self.superkey,
            self.battle_tracker,
            self.raid_db,
            is_loop_locked=lambda: self.loop.is_locked_active,
            loop=self.loop,
        )
        self.superkey.set_autohost_active_checker(
            lambda: self.autohost.is_holding_battle(self.session.current_hash)
        )
        self.autojoin.set_autohost_hooks(
            is_autohost_active=lambda: (
                self.autohost.is_holding_battle(self.session.current_hash)
                or bool(getattr(self, "tengen_auto", None) and self.tengen_auto.is_active)
            ),
            on_jam_trigger=self.autohost.trigger_from_river_jam,
        )
        self.battle_recorder = BattleRecorderModule(
            data_dir / "battle_records",
            data_dir / "deck_cache.json",
            self.session,
            self.network,
            self.navigator,
            config,
            logger,
            self.captcha,
            self.battle_tracker,
            is_event_claimed=self.autojoin.was_event_claimed,
        )
        self.tengen_auto = TengenAutoModule(
            self.session,
            self.network,
            self.navigator,
            self.battle_recorder,
            config,
            logger,
            self.captcha,
            self.superkey,
        )
        ms_cert = str(config.get("mobile_sync_tls_cert", "") or "")
        ms_key = str(config.get("mobile_sync_tls_key", "") or "")
        if not ms_cert or not ms_key:
            d_cert, d_key = resolve_default_tls_paths(data_dir.parent)
            ms_cert = ms_cert or d_cert
            ms_key = ms_key or d_key
        fb_user, fb_pass = load_fallback_workspace_auth(data_dir.parent)

        def _on_mobile_ingested(_res: dict[str, Any]) -> None:
            with self.battle_recorder._lock:
                self.battle_recorder.state_version += 1

        def _mobile_sync_log(level: str, msg: str) -> None:
            if level == "error":
                logger.error("MobileSync", msg)
            elif level == "warn":
                logger.warn("MobileSync", msg)
            else:
                logger.info("MobileSync", msg)

        self.remote_control = RemoteController(self)
        self.mobile_sync = MobileSyncServer(
            self.battle_recorder.records_dir,
            self.battle_recorder.deck_cache,
            bind=str(config.get("mobile_sync_bind", "0.0.0.0") or "0.0.0.0"),
            port=int(config.get("mobile_sync_port", 8098) or 8098),
            tls_cert=ms_cert,
            tls_key=ms_key,
            token=str(config.get("mobile_sync_token", "") or ""),
            basic_user=fb_user,
            basic_pass=fb_pass,
            on_ingested=_on_mobile_ingested,
            log_fn=_mobile_sync_log,
            remote_controller=self.remote_control,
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
            is_autohost_active=lambda: self.autohost.is_active,
            is_repair_active=lambda: self.autojoin.repair_active,
            is_battle_recorder_active=lambda: self.battle_recorder.is_recording_current_hash(
                self.session.current_hash
            ),
            is_tengen_auto_active=lambda: self.tengen_auto.is_active,
            is_event_claimed=self.autojoin.was_event_claimed,
        )
        def _on_external_raid_finished(raid_id: str, stage: str = "unclaimed") -> None:
            self.autohost.on_external_raid_finished(raid_id, stage)
            self.autojoin.on_external_raid_finished(raid_id, stage)
            self.superkey.on_external_raid_finished(raid_id)

        self.autocollect = AutoCollectModule(
            self.session,
            config,
            logger,
            self.captcha,
            on_raid_finished=_on_external_raid_finished,
        )
        # 堵车精准坑位联动：堵车瞬间唤醒收菜、堵车/无限插播期间加速查菜、无限自发直到空出 ≥1 个真坑位再回河道
        self.autojoin.set_autocollect_wake_hook(self.autocollect.request_immediate_refresh)
        self.autojoin.set_unclaimed_count_getter(lambda: self.autocollect.unclaimed_count)
        self.autocollect.set_fast_poll_checker(
            lambda: self.autojoin.is_in_traffic_jam or self.autojoin.repair_active or self.autohost.is_waiting_river_slot
        )
        self.autocollect.set_unclaimed_empty_callback(self.autojoin.reconcile_empty_unclaimed)
        self.autohost.set_river_slot_hooks(
            check_river_slot_freed=lambda: (
                (True, "后台收菜未运行，单场即回河道")
                if not self.autocollect.is_monitoring_active
                else self.autojoin.is_jam_slot_freed(unclaimed_count=self.autocollect.unclaimed_count)
            ),
            wake_autocollect=self.autocollect.request_immediate_refresh,
        )
        self.tengen_auto.set_autocollect_wake_hook(self.autocollect.request_immediate_refresh)
        self.artifact = ArtifactEnhanceModule(
            self.session,
            config,
            logger,
            self.captcha,
            get_excluded_target_ids=lambda: {self.autocollect.target_id} if self.autocollect.target_id else set(),
        )
        # 特殊掉落模块必须先于肝度统计订阅双路网络，确保出货通知能立即读到本次蓝箱/场次垫刀数
        self.special_drops = SpecialDropsModule(
            data_dir / "special_drops.json",
            logger,
            raid_db=self.raid_db,
        )
        self.special_drops.attach_network(self.network)
        self.special_drops.attach_network(self.autocollect.network)

        self.farm_stats = FarmStatsModule(
            data_dir / "farm_stats.json",
            config,
            logger,
            self.captcha,
            raid_db=self.raid_db,
            special_drops=self.special_drops,
        )
        self.farm_stats.attach_network(self.network)
        self.farm_stats.attach_network(self.autocollect.network)

        def _on_unclaimed_meta(items: list[dict[str, str]]) -> None:
            self.farm_stats.remember_unclaimed_raids(items)
            self.special_drops.remember_unclaimed_raids(items)

        self.autocollect.set_unclaimed_meta_callback(_on_unclaimed_meta)

        # 副本数据库全链路接线：导入历史刷过副本 + 监听双网络被动捕获 + 预加载至 BattleTracker
        self._expiry_cleanup_lock = threading.Lock()
        self._last_expiry_check_at: float = 0.0
        self._probed_news_ids: set[str] = set()
        self._last_game_activity_at: float = time.monotonic()
        self.official_schedule = OfficialScheduleStore(data_dir / "official_schedule.json")
        self.news_scanner = CampaignNewsScanner(
            self.session,
            self.navigator,
            self.raid_db,
            self.official_schedule,
            config,
            logger,
            origin_fn=self.pc_gbf_origin,
        )
        self.raid_db.import_from_farm_stats(self.farm_stats)
        self.raid_db.attach_network(self.network)
        self.raid_db.attach_network(self.autocollect.network)
        self.battle_tracker.preload_raid_catalog(self.raid_db.all_entries())

        def _on_raid_db_updated(_ver: int) -> None:
            self.battle_tracker.preload_raid_catalog(self.raid_db.all_entries())
            self.cleanup_expired_event_targets()
            self.autohost.reconcile_daily_host_limits()

        self.raid_db.subscribe(_on_raid_db_updated)

        # 锁定副本元数据缓存（汇聚 /quest/quest_data、/quest/content/supporter、start.json、DOM 与历史库）
        self._meta_lock = threading.Lock()
        self._quest_api_cache: dict[str, dict[str, Any]] = {}
        self.network.subscribe_api_json(self._on_engine_api_json)
        self.network.subscribe_api_json(self.news_scanner.on_api_json)
        self.network.subscribe_battle_start(self._on_engine_battle_start)
        self.network.subscribe_battle_action(self._on_engine_battle_action)

        # 运行时状态（供 GUI 渲染）
        self.last_page: str = "disconnected"
        self.last_hash: str = ""
        self.last_url: str = ""
        self._running = False
        self._thread: threading.Thread | None = None
        self._startup_chrome_checked = False
        self._rebind_lock = threading.Lock()
        self._rebinding = False
        self._fails = 0
        self._eval_fails = 0
        self._fatal_fails = 0
        self.last_tick_at: float = 0.0
        self._last_err_log = 0.0
        self._last_popup_sig: tuple[str, str, str, str] | None = None
        self._last_popup_log_at: float = 0.0
        self._recovery_backoff = ReloadBackoff()
        self.recovery_stats = {"crashes": 0, "browser_errors": 0, "version_updates": 0}
        self._last_maint_log_at: float = 0.0

        # 启动时自动修正历史遗留的跨域名周回锁定链接（例如从 SkyLeap 复制的 gbf.game.mbga.jp）
        self._heal_locked_target_origin()
        # 启动时清理已结束的活动自发本与周回目标，同步公告减半日程与官网预告，并校准超出当前每日上限的自发次数
        self.raid_db.apply_official_schedule(self.official_schedule.planned_events())
        self.raid_db.sync_campaign_schedule()
        self.cleanup_expired_event_targets()
        self.autohost.reconcile_daily_host_limits()

    def pc_gbf_origin(self) -> str:
        """返回本机 PC 浏览器应使用的规范 GBF origin（如 https://game.granbluefantasy.jp）。

        避免把 SkyLeap 的 gbf.game.mbga.jp 或异常错误页 origin 污染到 PC 跳转地址中。
        """
        url_match = str(self.config.get("url_match", "granbluefantasy") or "").strip().lower()
        for cand in (self.session.current_url, self.last_url):
            u = str(cand or "").strip()
            if not u or "://" not in u:
                continue
            parsed = urlparse(u)
            host = (parsed.hostname or "").lower()
            if parsed.scheme not in ("http", "https") or not host:
                continue
            if not (host.endswith("granbluefantasy.jp") or host.endswith("game.mbga.jp")):
                continue
            if url_match and url_match not in host:
                continue
            return f"{parsed.scheme}://{parsed.netloc}"

        start_url = str(self.config.get("chrome_start_url", DEFAULT_CHROME_START_URL) or DEFAULT_CHROME_START_URL).strip()
        if "://" in start_url:
            parsed = urlparse(start_url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme in ("http", "https") and (host.endswith("granbluefantasy.jp") or host.endswith("game.mbga.jp")):
                return f"{parsed.scheme}://{parsed.netloc}"

        return "https://game.granbluefantasy.jp"

    def adapt_url_to_pc(self, raw_url: str) -> tuple[str, str]:
        """将任意来源（SkyLeap / 手机粘贴 / hash）的 GBF URL 统一适配为本机 PC 浏览器域名。"""
        return normalize_gbf_url(raw_url, origin=self.pc_gbf_origin())

    def _heal_locked_target_origin(self) -> str:
        """若当前已锁定的 loop_target_url 域名与 PC 浏览器不一致（如 mbga.jp），自动就地适配。"""
        raw = str(self.config.get("loop_target_url", "") or "").strip()
        if not raw:
            return ""
        try:
            adapted, _frag = self.adapt_url_to_pc(raw)
        except ValueError:
            return raw
        if adapted != raw:
            self.config.set("loop_target_url", adapted)
            cur_meta = self.config.get("loop_target_meta", {})
            if isinstance(cur_meta, dict) and cur_meta.get("url") == raw:
                cur_meta["url"] = adapted
                self.config.set("loop_target_meta", cur_meta)
            self.log.info("Loop", f"已自动适配周回锁定链接域名：{raw} → {adapted}")
        return adapted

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
        if self.tengen_auto.is_active:
            self.tengen_auto.pause_for_captcha()
        if self.superkey.is_in_ready_tap():
            self.superkey.stop("画像認証打断")
        if self.artifact.enhancing:
            self.artifact.stop_enhance("画像認証打断")

    def handle_sk_timer_expired(self, reason: str = "定时到") -> bool:
        """统一处理 SuperKey 定时归零（兼容自动自发「时长继承」与河道修车态收口）。

        返回 True 表示已立即停止，False 表示进入本场收尾等待。
        """
        self.superkey.clear_timer()
        handled_ah, stopped_now = self.autohost.handle_sk_timer_expired(reason)
        if handled_ah:
            return stopped_now
        stopped_now = self.superkey.request_graceful_stop(reason)
        if stopped_now and self.autojoin.repair_active:
            self.autojoin.exit_repair_if_active(reason)
        return stopped_now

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

    def capture_main_screenshot_png(self) -> bytes | None:
        """抓取主战页 PNG 截图字节（用于手动重绑后的本地确认弹窗）。"""
        client = self.session.client
        if client is None or not client.alive:
            return None
        try:
            raw = client.call(
                "Page.captureScreenshot",
                {"format": "png"},
                timeout=5.0,
            )
        except (CdpError, OSError):
            return None
        b64 = raw.get("data") if isinstance(raw, dict) else None
        if not b64:
            return None
        try:
            return base64.b64decode(b64)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _probe_target_state(target: dict) -> dict[str, Any] | None:
        """短连接探测单个候选标签页的可见性、焦点状态与实时 hash。"""
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return None
        client = CdpClient(ws_url, recv_timeout=2.0)
        try:
            client.connect(timeout=2.5)
            raw = client.evaluate(_PROBE_TAB_STATE_JS, timeout=2.5)
            if not isinstance(raw, str):
                return None
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except (CdpError, OSError, ValueError, TypeError):
            return None
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def rebind_main_tab(self, *, capture_screenshot: bool = True) -> dict[str, Any]:
        """取消现有主战页绑定，并重新绑定到当前可见且位于选召页（supporter）的标签页。

        选页规则：
          1. 排除已绑定的圣遗物页（#artifact/detail/）与后台收菜页（#quest/assist/unclaimed）；
          2. 仅限选召页（URL / hash 含 supporter），与周回助手/SuperKey 入口一致且不与其它专页冲突；
          3. 仅接受 document.visibilityState === 'visible' 的可见标签页，若有焦点（hasFocus）则最优先，
             同级按 Chrome /json 最近激活顺序选取；
          4. 重绑成功后钉住该 target_id（pin_target），可选抓取 PNG 截图供 UI 展示确认。
        """
        with self._rebind_lock:
            self._rebinding = True
            try:
                # 1. 安全停掉当前点击与挂起导航，取消旧绑定并断开主会话
                if self.autohost.is_active:
                    self.autohost.stop("重新绑定主战页", restore_superkey=False)
                if self.superkey.enabled:
                    self.superkey.stop("重新绑定主战页")
                self.navigator.cancel_pending()
                self.superkey.reset_cursor()
                self.session.clear_pin()
                self.session.close()
                self.last_page = "disconnected"
                self.last_hash = ""
                self.last_url = ""

                endpoint = str(self.config.get("cdp_endpoint", "http://127.0.0.1:9222"))
                url_match = str(self.config.get("url_match", "granbluefantasy"))
                try:
                    targets = list_targets(endpoint, url_match, timeout=3.0)
                except (CdpError, OSError) as exc:
                    msg = f"无法连接 Chrome ({endpoint})：{exc}"
                    self.log.warn("SuperKey", f"重绑主战页失败：{msg}")
                    return {
                        "ok": False,
                        "message": msg,
                        "target_id": "",
                        "url": "",
                        "hash": "",
                        "focused": False,
                        "screenshot_png": None,
                    }

                if not targets:
                    msg = "未找到 GBF 标签页，请确认 Chrome 已带调试端口启动并打开游戏"
                    self.log.warn("SuperKey", f"重绑主战页失败：{msg}")
                    return {
                        "ok": False,
                        "message": msg,
                        "target_id": "",
                        "url": "",
                        "hash": "",
                        "focused": False,
                        "screenshot_png": None,
                    }

                artifact_tid = self.artifact.target_id if hasattr(self, "artifact") and self.artifact.bound else ""
                supporter_candidates: list[tuple[int, dict]] = []
                for idx, t in enumerate(targets):
                    tid = str(t.get("id", ""))
                    t_url = str(t.get("url", ""))
                    if not tid or tid == artifact_tid:
                        continue
                    if "#quest/assist/unclaimed" in t_url or "#artifact/detail/" in t_url:
                        continue
                    if "supporter" in t_url.lower():
                        supporter_candidates.append((idx, t))

                if not supporter_candidates:
                    msg = "未找到选召页（#quest/supporter…），请先将目标窗口切到选召页后再重新绑定"
                    self.log.warn("SuperKey", f"重绑主战页失败：{msg}")
                    return {
                        "ok": False,
                        "message": msg,
                        "target_id": "",
                        "url": "",
                        "hash": "",
                        "focused": False,
                        "screenshot_png": None,
                    }

                visible_hits: list[tuple[int, int, dict, dict[str, Any]]] = []
                for idx, t in supporter_candidates:
                    state = self._probe_target_state(t)
                    if not state:
                        continue
                    probed_hash = str(state.get("hash") or "")
                    probed_href = str(state.get("href") or t.get("url") or "")
                    if "supporter" not in (probed_hash or probed_href).lower():
                        continue
                    if not bool(state.get("visible")):
                        continue
                    is_focused = bool(state.get("focused"))
                    visible_hits.append((0 if is_focused else 1, idx, t, state))

                if not visible_hits:
                    msg = (
                        f"检测到 {len(supporter_candidates)} 个选召页但均处于后台或已最小化，"
                        "请将目标选召页切到前台窗口且保持未最小化后重试"
                    )
                    self.log.warn("SuperKey", f"重绑主战页失败：{msg}")
                    return {
                        "ok": False,
                        "message": msg,
                        "target_id": "",
                        "url": "",
                        "hash": "",
                        "focused": False,
                        "screenshot_png": None,
                    }

                visible_hits.sort(key=lambda item: (item[0], item[1]))
                _, _, chosen, chosen_state = visible_hits[0]
                chosen_tid = str(chosen.get("id", ""))
                chosen_href = str(chosen_state.get("href") or chosen.get("url") or "")
                chosen_hash = str(chosen_state.get("hash") or "")
                if not chosen_hash and "#" in chosen_href:
                    chosen_hash = "#" + chosen_href.split("#", 1)[1]
                chosen_focused = bool(chosen_state.get("focused"))

                # 若后台收菜模块之前占用了该标签页（例如处于非收菜页静默待机），礼貌让出
                if hasattr(self, "autocollect") and self.autocollect.target_id == chosen_tid:
                    self.autocollect.rebind_collect_tab()

                self.session.pin_target(chosen_tid)
                try:
                    self.session.ensure_connected()
                except (CdpError, OSError) as exc:
                    self.session.clear_pin()
                    msg = f"连接目标选召页失败：{exc}"
                    self.log.warn("SuperKey", f"重绑主战页失败：{msg}")
                    return {
                        "ok": False,
                        "message": msg,
                        "target_id": "",
                        "url": "",
                        "hash": "",
                        "focused": False,
                        "screenshot_png": None,
                    }

                self.last_page = "supporter"
                self.last_hash = chosen_hash
                self.last_url = chosen_href
                if chosen_href:
                    self.session.update_location(url=chosen_href)
                elif chosen_hash:
                    self.session.update_location(hash_str=chosen_hash)

                shot_png = self.capture_main_screenshot_png() if capture_screenshot else None
                focus_tag = "已聚焦" if chosen_focused else "前台可见"
                msg = f"已重新绑定主战选召页 {chosen_tid[:12]}…（{focus_tag}）"
                self.log.info("SuperKey", f"{msg} {chosen_hash or chosen_href}")
                return {
                    "ok": True,
                    "message": msg,
                    "target_id": chosen_tid,
                    "url": chosen_href,
                    "hash": chosen_hash,
                    "focused": chosen_focused,
                    "screenshot_png": shot_png,
                }
            finally:
                self._rebinding = False

    def _resolve_captcha_owner(self) -> str | None:
        """按流程发起方归属认领验证码；纯手动游玩返回 None（不推送）。"""
        if self.tengen_auto.is_active:
            return "TengenAuto"
        if self.autohost.is_active:
            return "AutoHost"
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
        self._startup_chrome_checked = False
        self.network.start()
        self.autocollect.start()
        self.artifact.start()
        if bool(self.config.get("mobile_sync_enabled", True)):
            self.mobile_sync.start()
        self._thread = threading.Thread(target=self._loop, name="unified-engine", daemon=True)
        self._thread.start()
        self.log.info("Core", "一体化 CDP 引擎已启动，等待连接 Chrome GBF 页面…")

    def _find_main_battle_target(self, targets: list[dict]) -> dict | None:
        """筛选真正可用的 GBF 主战页（严格排除收菜页与圣遗物专页）。"""
        collect_tid = self.autocollect.target_id if hasattr(self, "autocollect") else ""
        artifact_tid = self.artifact.target_id if hasattr(self, "artifact") and self.artifact.bound else ""
        reserved = {tid for tid in (collect_tid, artifact_tid) if tid}
        for t in targets:
            tid = str(t.get("id", ""))
            t_url = str(t.get("url", ""))
            if not tid or tid in reserved:
                continue
            if "#quest/assist/unclaimed" in t_url or "#artifact/detail/" in t_url:
                continue
            return t
        return None

    def _auto_open_startup_collect_tab(self) -> None:
        if not bool(self.config.get("auto_open_collect_tab", True)):
            return
        ok, msg = self.autocollect.open_or_bind_collect_tab()
        if ok:
            self.log.info("Core", f"启动顺带处理收菜页：{msg}")
            try:
                self.autocollect.session.ensure_connected()
            except (CdpError, OSError, http.client.HTTPException):
                pass
        else:
            self.log.warn("Core", f"启动新建收菜页失败：{msg}")

    def ensure_startup_chrome(self, *, wait_timeout_s: float = 20.0, poll_interval_s: float = 0.4) -> bool:
        """启动时检测是否存在已绑定的 GBF 主战页；若无则自动拉起 Chrome、绑定主战页并新建收菜页。"""
        if not bool(self.config.get("auto_launch_chrome", True)):
            return False

        endpoint = str(self.config.get("cdp_endpoint", "http://127.0.0.1:9222") or "http://127.0.0.1:9222").strip()
        url_match = str(self.config.get("url_match", "granbluefantasy") or "granbluefantasy").strip()
        start_url = str(self.config.get("chrome_start_url", DEFAULT_CHROME_START_URL) or DEFAULT_CHROME_START_URL).strip()

        cdp_reachable = False
        try:
            targets = list_targets(endpoint, url_match, timeout=2.0)
            cdp_reachable = True
            existing_main = self._find_main_battle_target(targets)
            if existing_main is not None:
                self.log.debug("Core", "启动检测：已存在 GBF 主战页，直接复用现有 Chrome 实例")
                return False
        except (CdpError, OSError, http.client.HTTPException):
            cdp_reachable = False

        # 情况 1：Chrome 调试端口已开启，但尚未打开 GBF 主战页 -> 直接在当前调试 Chrome 新建主战页
        if cdp_reachable:
            self.log.info("Core", f"调试 Chrome 已运行但无主战页，正在自动打开主战页：{start_url}")
            try:
                created = create_target(endpoint, start_url, timeout=4.0)
                new_tid = str(created.get("id") or "")
                if new_tid:
                    self.session.pin_target(new_tid)
                    self.session.ensure_connected()
                    self.log.info("Core", f"已自动打开并绑定主战页 {new_tid[:12]}…")
                    self._auto_open_startup_collect_tab()
                    return True
            except (CdpError, OSError, http.client.HTTPException) as exc:
                self.log.warn("Core", f"通过现有调试 Chrome 打开主战页失败（{exc}），尝试拉起 Chrome 实例…")

        # 情况 2：本机调试端口未监听 -> 按快捷方式参数自动拉起 Chrome 实例
        if not is_local_cdp_endpoint(endpoint):
            self.log.debug("Core", f"CDP 端点 {endpoint} 非本机地址，跳过自动启动 Chrome")
            return False

        configured_exe = str(self.config.get("chrome_exe_path", "") or "").strip()
        chrome_exe = resolve_chrome_executable(configured_exe)
        if not chrome_exe:
            hint = f"（已配置路径不存在：{configured_exe}）" if configured_exe else "（未在默认安装目录找到 chrome.exe）"
            self.log.warn("Core", f"启动时未检测到 GBF 主战页，但未找到 Chrome 可执行文件{hint}，跳过自动启动")
            return False

        port = extract_cdp_port(endpoint, default=9222)
        user_data_dir = str(self.config.get("chrome_user_data_dir", "") or "").strip()
        profile_dir = str(self.config.get("chrome_profile_dir", "Default") or "Default").strip()
        cmd = build_chrome_launch_command(
            chrome_exe,
            port=port,
            user_data_dir=user_data_dir,
            profile_dir=profile_dir,
            start_url=start_url,
        )
        self.log.info(
            "Core",
            f"启动时未检测到 GBF 主战页，正在自动拉起 Chrome (port={port}, profile={profile_dir})…",
        )
        try:
            launch_chrome_process(cmd)
        except OSError as exc:
            self.log.warn("Core", f"自动拉起 Chrome 失败：{exc}")
            return False

        respect_running = self._running
        deadline = time.monotonic() + max(0.5, float(wait_timeout_s))
        step_sleep = max(0.05, float(poll_interval_s))
        while (self._running if respect_running else True) and time.monotonic() < deadline:
            try:
                targets = list_targets(endpoint, url_match, timeout=2.0)
                main_target = self._find_main_battle_target(targets)
                if main_target is not None:
                    main_tid = str(main_target.get("id", ""))
                    self.session.pin_target(main_tid)
                    self.session.ensure_connected()
                    self.log.info("Core", f"Chrome 自动启动完成，已绑定主战页 {main_tid[:12]}…")
                    self._auto_open_startup_collect_tab()
                    return True
            except (CdpError, OSError, http.client.HTTPException):
                pass
            time.sleep(step_sleep)

        if (not respect_running) or self._running:
            self.log.warn(
                "Core",
                f"已拉起 Chrome，但在 {wait_timeout_s:.0f}s 内未检测到端口 {port} 上的 GBF 主战页"
                "（请确认该用户数据目录未被非调试模式 Chrome 占用），将继续后台等待连接…",
            )
        return False

    def stop(self) -> None:
        self._running = False
        self.tengen_auto.stop("程序退出")
        self.mobile_sync.stop()
        self.battle_recorder.stop()
        self.autohost.stop("程序退出", restore_superkey=False)
        self.superkey.stop("程序退出")
        self.autojoin.reset_all_state()
        self.autocollect.stop()
        self.artifact.stop()
        self.image_cache.stop()
        self.navigator.cancel_pending()
        self.network.stop()
        self.session.close()

    # ---------------- locked quest metadata capture ----------------

    @staticmethod
    def _extract_scalar_meta(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in keys:
            val = data.get(k)
            if val is None or val == "":
                continue
            if isinstance(val, (str, int, float, bool)):
                out[k] = val
        return out

    def _merge_and_save_locked_meta(self, patch: dict[str, Any], *, target_url: str | None = None) -> dict[str, Any]:
        url = target_url if target_url is not None else str(self.config.get("loop_target_url", "") or "")
        if not url:
            return {}
        with self._meta_lock:
            cur = self.config.get("loop_target_meta", {})
            merged: dict[str, Any] = dict(cur) if isinstance(cur, dict) else {}
            if merged.get("url") and merged.get("url") != url:
                merged = {}
            merged["url"] = url
            qid = extract_quest_id_from_url(url)
            if qid:
                merged["quest_id"] = qid
            for k, v in patch.items():
                if v is None or v == "" or v == [] or v == {}:
                    continue
                if isinstance(v, dict) and isinstance(merged.get(k), dict):
                    sub = dict(merged[k])
                    sub.update({sk: sv for sk, sv in v.items() if sv not in (None, "", [], {})})
                    merged[k] = sub
                else:
                    merged[k] = v
            merged["updated_at"] = time.strftime("%H:%M:%S")
            self.config.set("loop_target_meta", merged)
            return merged

    def _on_engine_api_json(self, ev: ApiJsonEvent) -> None:
        path = ev.path or ""
        if not (self.news_scanner.is_busy and ("/news/news_list/" in path or "/news/news_detail/" in path)):
            self._last_game_activity_at = time.monotonic()
        res = ev.response_data
        if not isinstance(res, dict):
            return

        req: dict[str, Any] = {}
        if isinstance(ev.request_data, str) and ev.request_data.strip():
            try:
                parsed = json.loads(ev.request_data)
                if isinstance(parsed, dict):
                    req = parsed
            except ValueError:
                req = {}

        if "/quest/quest_data" in path:
            qid = str(req.get("quest_id") or res.get("quest_id") or "").strip()
            if not qid:
                m = _QID_API_PATH_RE.search(path)
                if m:
                    qid = m.group(1)
            if not qid:
                return
            fields = self._extract_scalar_meta(
                res,
                (
                    "quest_id", "chapter_id", "chapter_name", "quest_name", "name", "title",
                    "action_point", "quest_type", "difficulty", "enemy_image", "quest_image",
                    "multi_raid_id", "comment", "area_name", "island_name",
                ),
            )
            entry = {
                "path": path,
                "fields": fields,
                "raw_keys": sorted(str(k) for k in res.keys())[:30],
            }
            with self._meta_lock:
                self._quest_api_cache[qid] = entry
                if len(self._quest_api_cache) > 80:
                    oldest = next(iter(self._quest_api_cache))
                    self._quest_api_cache.pop(oldest, None)
            locked_url = str(self.config.get("loop_target_url", "") or "")
            if locked_url and extract_quest_id_from_url(locked_url) == qid:
                patch: dict[str, Any] = {"quest_data": entry}
                for nk in ("quest_name", "chapter_name", "name", "title"):
                    if fields.get(nk):
                        patch["api_quest_name"] = str(fields[nk])
                        break
                if fields.get("action_point") is not None:
                    patch["ap"] = int(fields["action_point"])
                self._merge_and_save_locked_meta(patch, target_url=locked_url)
            return

        if "/quest/content/supporter" in path:
            m = _QID_API_PATH_RE.search(path)
            qid = m.group(1) if m else str(req.get("quest_id") or "").strip()
            opt = res.get("option") if isinstance(res.get("option"), dict) else {}
            fields = self._extract_scalar_meta(
                res,
                ("quest_id", "chapter_name", "quest_name", "title", "action_point"),
            )
            opt_fields = self._extract_scalar_meta(
                opt,
                ("quest_id", "chapter_name", "quest_name", "title", "action_point", "boss_name"),
            )
            sup_entry = {
                "path": path,
                "fields": {**fields, **opt_fields},
                "raw_keys": sorted(str(k) for k in res.keys())[:24],
                "option_keys": sorted(str(k) for k in opt.keys())[:24],
            }
            if qid:
                with self._meta_lock:
                    prev = dict(self._quest_api_cache.get(qid) or {})
                    prev["supporter_api"] = sup_entry
                    self._quest_api_cache[qid] = prev
                locked_url = str(self.config.get("loop_target_url", "") or "")
                if locked_url and extract_quest_id_from_url(locked_url) == qid:
                    self._merge_and_save_locked_meta({"supporter_api": sup_entry}, target_url=locked_url)
            return

        if "/rest/replicard/user_aap_recovery_info" in path:
            qid = str(req.get("quest_id") or "").strip()
            aap = int(res.get("consume_aap") or 0)
            if qid:
                with self._meta_lock:
                    prev = dict(self._quest_api_cache.get(qid) or {})
                    prev["aap"] = aap
                    prev["is_replicard"] = True
                    self._quest_api_cache[qid] = prev
                locked_url = str(self.config.get("loop_target_url", "") or "")
                if locked_url and extract_quest_id_from_url(locked_url) == qid:
                    self._merge_and_save_locked_meta(
                        {"aap": aap, "is_replicard": True}, target_url=locked_url
                    )

    def _on_engine_battle_start(self, ev: BattleStartEvent) -> None:
        self._last_game_activity_at = time.monotonic()
        locked_url = str(self.config.get("loop_target_url", "") or "")
        if not locked_url:
            return
        locked_qid = extract_quest_id_from_url(locked_url)
        ev_qid = str(ev.quest_id or "").strip()
        matched = bool(locked_qid and ev_qid and locked_qid == ev_qid)
        if not matched and self.loop.is_locked_active and locked_qid in ("", "Hell扫荡", "未知"):
            matched = True
        if not matched:
            return
        raw = ev.raw if isinstance(ev.raw, dict) else {}
        start_fields = self._extract_scalar_meta(
            raw,
            ("quest_id", "raid_id", "chapter_name", "quest_name", "stage_name", "turn", "multi"),
        )
        patch: dict[str, Any] = {
            "boss_name": ev.boss_name,
            "boss_img_id": ev.boss_img_id,
            "start_meta": {
                "fields": start_fields,
                "raw_keys": sorted(str(k) for k in raw.keys())[:28],
            },
        }
        if ev_qid:
            patch["quest_id"] = ev_qid
        self._merge_and_save_locked_meta(patch, target_url=locked_url)

    def _on_engine_battle_action(self, _ev: BattleActionEvent) -> None:
        self._last_game_activity_at = time.monotonic()

    def game_idle_seconds(self, *, now_mono: float | None = None) -> float:
        """返回游戏主标签页已连续空闲的秒数。"""
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        return max(0.0, now_m - self._last_game_activity_at)

    def _is_idle_news_scan_allowed(self) -> bool:
        """严格检查是否允许公告巡检占用主标签页（无自动化运行、无验证码、非导航中）。"""
        if self.captcha.is_active:
            return False
        if self.tengen_auto.is_active:
            return False
        if self.superkey.enabled or self.superkey.is_draining or self.superkey.auto_cheer_enabled:
            return False
        if self.loop.is_locked_active or self.autohost.is_active:
            return False
        if self.autojoin.enabled or self.autojoin.is_refilling_bp:
            return False
        if self.artifact.enhancing:
            return False
        if self.battle_recorder.is_recording_current_hash(self.last_hash):
            return False
        if self.navigator.is_navigating and not self.news_scanner.is_busy:
            return False
        return True

    def get_locked_target_meta(self) -> dict[str, Any]:
        """汇总当前锁定副本的全部可用元信息（配置快照 + 实时接口缓存 + 肝度历史库反查）。"""
        url = str(self.config.get("loop_target_url", "") or "").strip()
        if not url:
            return {}
        qid = extract_quest_id_from_url(url)
        saved = self.config.get("loop_target_meta", {})
        meta: dict[str, Any] = dict(saved) if isinstance(saved, dict) and saved.get("url") == url else {}
        meta["url"] = url
        if qid and not meta.get("quest_id"):
            meta["quest_id"] = qid
        eff_qid = str(meta.get("quest_id") or qid or "")
        if eff_qid:
            with self._meta_lock:
                cached = self._quest_api_cache.get(eff_qid)
            if cached:
                if "fields" in cached and not meta.get("quest_data"):
                    meta["quest_data"] = cached
                if "supporter_api" in cached and not meta.get("supporter_api"):
                    meta["supporter_api"] = cached["supporter_api"]
                if cached.get("aap") and not meta.get("aap"):
                    meta["aap"] = cached["aap"]
                    meta["is_replicard"] = True
            hist = self.farm_stats.lookup_quest_meta(eff_qid)
            if hist:
                meta["farm_history"] = hist
                if not meta.get("boss_name") and hist.get("boss_name"):
                    meta["boss_name"] = hist["boss_name"]
                if not meta.get("boss_img_id") and hist.get("boss_img_id"):
                    meta["boss_img_id"] = hist["boss_img_id"]
                if not meta.get("ap") and not hist.get("is_replicard") and hist.get("ap"):
                    meta["ap"] = hist["ap"]
                if not meta.get("aap") and hist.get("is_replicard") and hist.get("ap"):
                    meta["aap"] = hist["ap"]
                    meta["is_replicard"] = True
        return meta

    # ---------------- quick actions ----------------

    def lock_current_url(self) -> tuple[bool, str]:
        url = self.last_url or self.session.current_url
        h = self.last_hash or self.session.current_hash
        if not url or "supporter" not in h:
            return False, "当前不在选人页（supporter）"
        qid = extract_quest_id_from_url(url)
        patch: dict[str, Any] = {
            "url": url,
            "hash": h,
            "quest_id": qid,
        }
        # 读取选人页 DOM 信息（只读，不阻塞失败）
        if self.session.connected:
            try:
                dom_info = self.session.eval_json(_PROBE_SUPPORTER_META_JS, timeout=2.5)
                if isinstance(dom_info, dict) and dom_info:
                    patch["dom"] = dom_info
                    if dom_info.get("questName"):
                        patch["dom_quest_name"] = str(dom_info["questName"])
                    sb = dom_info.get("staminaBefore")
                    sa = dom_info.get("staminaAfter")
                    if isinstance(sb, int) and isinstance(sa, int) and sb >= sa >= 0:
                        patch["dom_stamina_cost"] = sb - sa
            except Exception:  # noqa: BLE001
                pass

        if qid:
            with self._meta_lock:
                cached = self._quest_api_cache.get(qid)
            if cached:
                if "fields" in cached:
                    patch["quest_data"] = cached
                    for nk in ("quest_name", "chapter_name", "name", "title"):
                        if cached["fields"].get(nk):
                            patch["api_quest_name"] = str(cached["fields"][nk])
                            break
                    if cached["fields"].get("action_point") is not None:
                        patch["ap"] = int(cached["fields"]["action_point"])
                if "supporter_api" in cached:
                    patch["supporter_api"] = cached["supporter_api"]
                if cached.get("aap"):
                    patch["aap"] = cached["aap"]
                    patch["is_replicard"] = True
            hist = self.farm_stats.lookup_quest_meta(qid)
            if hist:
                patch["farm_history"] = hist
                if hist.get("boss_name"):
                    patch["boss_name"] = hist["boss_name"]
                if hist.get("boss_img_id"):
                    patch["boss_img_id"] = hist["boss_img_id"]
                if hist.get("is_replicard") and hist.get("ap") and "aap" not in patch:
                    patch["aap"] = hist["ap"]
                    patch["is_replicard"] = True
                elif hist.get("ap") and "ap" not in patch:
                    patch["ap"] = hist["ap"]

        self.config.set("loop_target_url", url)
        self._merge_and_save_locked_meta(patch, target_url=url)
        self.config.set("loop_enabled", True)
        display_name = patch.get("api_quest_name") or patch.get("dom_quest_name") or patch.get("boss_name") or qid or url
        self.log.info("Loop", f"已锁定目标副本: {display_name} ({url})")
        return True, url

    def set_locked_target_url(
        self,
        raw_url: str,
        *,
        enable: bool | None = True,
        allow_raid_link: bool = False,
    ) -> tuple[bool, str, dict[str, Any]]:
        """通过外部粘贴/远程下发的选召页 URL 更新周回锁定副本，并自动适配 PC 域名与补全元信息。"""
        try:
            url, frag = self.adapt_url_to_pc(raw_url)
        except ValueError as exc:
            return False, str(exc), {}

        low_frag = frag.lower()
        if not low_frag:
            return False, "请提供包含选召页路由的 GBF 链接（如 #quest/supporter/…）", {}
        if low_frag.startswith("#quest/supporter_raid") and not allow_raid_link:
            return False, "这是单次救援车链接（supporter_raid），不适合设为周回目标", {}
        if "supporter" not in low_frag and "skip_count" not in low_frag and "is_event_hell_skip" not in low_frag:
            return False, "链接不是有效的选召页或扫荡页（需含 supporter 或 skip_count）", {}

        qid = extract_quest_id_from_url(url)
        patch: dict[str, Any] = {
            "url": url,
            "hash": frag,
            "quest_id": qid,
        }
        if qid:
            with self._meta_lock:
                cached = self._quest_api_cache.get(qid)
            if cached:
                if "fields" in cached:
                    patch["quest_data"] = cached
                    for nk in ("quest_name", "chapter_name", "name", "title"):
                        if cached["fields"].get(nk):
                            patch["api_quest_name"] = str(cached["fields"][nk])
                            break
                    if cached["fields"].get("action_point") is not None:
                        patch["ap"] = int(cached["fields"]["action_point"])
                if "supporter_api" in cached:
                    patch["supporter_api"] = cached["supporter_api"]
                if cached.get("aap"):
                    patch["aap"] = cached["aap"]
                    patch["is_replicard"] = True
            entry = self.raid_db.get(qid)
            if entry is not None:
                if entry.chapter_name and "api_quest_name" not in patch:
                    patch["api_quest_name"] = entry.chapter_name
                if entry.primary_boss_name:
                    patch["boss_name"] = entry.primary_boss_name
                if entry.ap and "ap" not in patch:
                    patch["ap"] = int(entry.ap)
            hist = self.farm_stats.lookup_quest_meta(qid)
            if hist:
                patch["farm_history"] = hist
                if hist.get("boss_name") and "boss_name" not in patch:
                    patch["boss_name"] = hist["boss_name"]
                if hist.get("boss_img_id"):
                    patch["boss_img_id"] = hist["boss_img_id"]
                if hist.get("is_replicard") and hist.get("ap") and "aap" not in patch:
                    patch["aap"] = hist["ap"]
                    patch["is_replicard"] = True
                elif hist.get("ap") and "ap" not in patch:
                    patch["ap"] = hist["ap"]

        self.config.set("loop_target_url", url)
        merged = self._merge_and_save_locked_meta(patch, target_url=url)
        if enable is not None:
            self.config.set("loop_enabled", bool(enable))
        display_name = (
            str(merged.get("api_quest_name") or "")
            or str(merged.get("boss_name") or "")
            or qid
            or frag
        )
        self.log.info("Loop", f"已更新周回目标副本: {display_name} ({url})")
        return True, display_name, merged

    def clear_locked_url(self) -> None:
        self.config.set("loop_target_url", "")
        self.config.set("loop_target_meta", {})
        self.config.set("loop_enabled", False)
        self.log.info("Loop", "已清除锁定目标 URL")

    def cleanup_expired_event_targets(self, *, now_utc=None) -> dict[str, Any]:
        """自动清理已结束限时活动的自发清单条目、周回助手锁定目标及专属进场 Boss 刷新条目。"""
        if not self._expiry_cleanup_lock.acquire(blocking=False):
            return {"autohost_removed": [], "loop_cleared": False, "boss_refresh_removed": []}
        try:
            removed_ah = self.autohost.purge_expired_event_items(now_utc=now_utc)

            loop_cleared = False
            loop_url = str(self.config.get("loop_target_url", "") or "").strip()
            loop_meta = self.config.get("loop_target_meta", {})
            loop_qid = extract_quest_id_from_url(loop_url)
            if not loop_qid and isinstance(loop_meta, dict):
                loop_qid = str(loop_meta.get("quest_id") or "").strip()
            if loop_qid:
                expired, reason = self.raid_db.is_quest_expired(loop_qid, now_utc=now_utc)
                if expired:
                    meta_name = ""
                    if isinstance(loop_meta, dict):
                        meta_name = str(loop_meta.get("api_quest_name") or loop_meta.get("boss_name") or "").strip()
                    self.config.set("loop_target_url", "")
                    self.config.set("loop_target_meta", {})
                    self.config.set("loop_enabled", False)
                    loop_cleared = True
                    self.log.info(
                        "Loop",
                        f"周回助手已自动清理已结束活动目标：{meta_name or f'#{loop_qid}'} (#{loop_qid}，{reason})",
                    )

            removed_boss: list[str] = []
            boss_list = list(self.config.get("boss_refresh_list", []) or [])
            if boss_list:
                kept_boss: list[str] = []
                for b_entry in boss_list:
                    b_exp, b_reason = self.raid_db.is_boss_name_exclusively_expired(b_entry, now_utc=now_utc)
                    if b_exp:
                        removed_boss.append(b_entry)
                        self.log.info("BossRefresh", f"已自动清理已结束活动进场刷新条目：{b_entry}（{b_reason}）")
                    else:
                        kept_boss.append(b_entry)
                if removed_boss:
                    self.config.set("boss_refresh_list", kept_boss)

            return {
                "autohost_removed": removed_ah,
                "loop_cleared": loop_cleared,
                "boss_refresh_removed": removed_boss,
            }
        finally:
            self._expiry_cleanup_lock.release()

    def jump_to_locked_url(self) -> None:
        url = self._heal_locked_target_origin()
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
        if self.loop.is_locked_active or self.autojoin.enabled or self.autohost.is_active or self.autohost.is_verifying:
            return 0.12
        return 0.35

    def _auto_recovery_enabled(self) -> bool:
        return bool(self.config.get("auto_page_recovery", True))

    def _last_healthy_gbf_url(self) -> str:
        for cand in (self.last_url, self.session.current_url):
            u = str(cand or "").strip()
            if u and "granbluefantasy" in u.lower() and not is_browser_error_url(u):
                return u
        return ""

    def _recover_main_page(
        self,
        reason: str,
        *,
        ignore_cache: bool = False,
        use_session_crash_recovery: bool = True,
        kind: str = "crashes",
    ) -> bool:
        """主战页崩溃 / 浏览器错页 / 版本更新弹窗的统一退避自愈入口。"""
        if not self._auto_recovery_enabled() or self.captcha.is_active:
            return False
        now = time.monotonic()
        if not self._recovery_backoff.can_attempt(now):
            return False

        attempt = self._recovery_backoff.record_attempt(now)
        self.navigator.cancel_pending()
        self.superkey.reset_cursor()
        fallback = self._last_healthy_gbf_url()

        ok = False
        if use_session_crash_recovery:
            ok = self.session.recover_crashed_page(
                fallback_url=fallback,
                ignore_cache=ignore_cache,
                reason=f"{reason} (第 {attempt} 次)",
            )
        else:
            try:
                client = self.session.ensure_connected()
                if kind == "browser_errors" and attempt >= 2 and fallback:
                    client.call("Page.navigate", {"url": fallback}, timeout=8.0)
                    self.log.warn("Core", f"检测到主页面异常（{reason}）→ 导航回原页面恢复 (第 {attempt} 次): {fallback}")
                else:
                    client.call("Page.reload", {"ignoreCache": bool(ignore_cache)}, timeout=8.0)
                    self.log.warn(
                        "Core",
                        f"检测到主页面异常（{reason}）→ 自动刷新恢复"
                        f"{' (ignoreCache)' if ignore_cache else ''} (第 {attempt} 次)",
                    )
                ok = True
            except (CdpError, OSError) as exc:
                self.log.warn("Core", f"主页面自动刷新失败（{reason}）: {exc}")
                ok = self.session.recover_crashed_page(
                    fallback_url=fallback,
                    ignore_cache=ignore_cache,
                    reason=f"{reason}:兜底复活 (第 {attempt} 次)",
                )

        if ok:
            self.recovery_stats[kind] = self.recovery_stats.get(kind, 0) + 1
        return ok

    def _step(self) -> None:
        if self._rebinding:
            return
        if self.session.crashed:
            self._recover_main_page("渲染进程崩溃", use_session_crash_recovery=True, kind="crashes")
            return
        self.session.ensure_connected()

        if self.superkey.is_in_ready_tap():
            self.superkey.step_ready_tap()
            return

        info = self.session.eval_json(DETECT_PAGE_JS, timeout=4.0)
        page = str(info.get("page", "other"))
        h = str(info.get("hash", "") or "")
        href = str(info.get("href", "") or "")
        is_browser_err = bool(info.get("browserError", False)) or page == "error" or is_browser_error_url(href)

        prev_hash = self.last_hash
        self.last_page = page
        self.last_hash = h
        if href and not is_browser_err:
            self.last_url = href
            self.session.update_location(url=href)
        elif not is_browser_err:
            self.session.update_location(hash_str=h)

        # 游戏空闲计时：路由变化（排除巡检自身跳转）、任意自动化运行或战斗/敏感页面均刷新活跃时间
        if (
            (h and prev_hash and h != prev_hash and not self.news_scanner.is_busy)
            or not self._is_idle_news_scan_allowed()
            or page in ("battle", "result", "supporter")
        ):
            self._last_game_activity_at = time.monotonic()

        # 全页面弹窗收集（测试阶段自动落盘记录所有弹窗标题、按钮与正文，方便后续按类型定制策略）
        self._record_popup(page, h, info)
        if info.get("isTrialLobby"):
            self.network.notify_trial_lobby_dom(h)

        # 最高优先级：画像認証检测（任意页面出现可见「画像認証」弹窗均冻结一切自动化动作含 SuperKey）
        captcha_vis = bool(info.get("captcha", False)) or ("画像認証" in str(info.get("popupHeader", "") or ""))
        blocked = self.captcha.update(
            url=href or self.session.current_url,
            hash_str=h,
            captcha_visible=captcha_vis,
            owner=self._resolve_captcha_owner(),
        )
        if blocked:
            return

        # 浏览器错页自愈（如 chrome-error:// / 502 / 503 网关错页）
        if is_browser_err:
            self._recover_main_page(
                f"浏览器错页:{href or page}",
                ignore_cache=False,
                use_session_crash_recovery=False,
                kind="browser_errors",
            )
            return

        # GBF 版本更新弹窗自愈（忽略缓存 F5 加载最新客户端资源；维护弹窗绝不硬刷）
        pop_hdr = str(info.get("popupHeader", "") or "")
        pop_body = str(info.get("popupBody", "") or "")
        pop_kind = classify_gbf_popup(pop_hdr, pop_body)
        if pop_kind == "version_update":
            self._recover_main_page(
                f"版本更新弹窗:{pop_hdr or pop_body[:24]}",
                ignore_cache=True,
                use_session_crash_recovery=False,
                kind="version_updates",
            )
            return
        if pop_kind == "maintenance":
            now = time.monotonic()
            if now - self._last_maint_log_at >= 60.0:
                self._last_maint_log_at = now
                self.log.warn("Core", f"检测到游戏维护提示（{pop_hdr or pop_body[:30]}），暂缓自动刷新")
            return

        self._recovery_backoff.note_healthy()

        # 若主页面停留在官方公告详情页（如启动前已打开），单次只读采集公告正文同步减半日程（零额外请求）
        m_news_h = _NEWS_DETAIL_HASH_RE.match(h)
        if m_news_h:
            nid = m_news_h.group(1)
            if nid not in self._probed_news_ids and not self.raid_db.has_ingested_news(nid):
                try:
                    news_dom = self.session.eval_json(READ_OPEN_NEWS_DOM_JS, timeout=3.0)
                    if isinstance(news_dom, dict) and news_dom.get("ready"):
                        self._probed_news_ids.add(nid)
                        self.raid_db.ingest_news_article(
                            nid,
                            str(news_dom.get("title") or ""),
                            str(news_dom.get("html") or ""),
                        )
                except Exception:  # noqa: BLE001
                    pass

        # 空闲 >= 1 小时且存在到期的官网待查减半任务时，自动零点击巡检游戏内公告
        if self.news_scanner.step(
            info,
            idle_seconds=self.game_idle_seconds(),
            can_scan=self._is_idle_news_scan_allowed(),
        ):
            return

        # AutoJoin 正在独立执行 Extra 自动补豆闭环，或天元全自动接管主标签页时，暂停常规点击避免干扰
        if self.autojoin.is_refilling_bp or self.tengen_auto.is_active:
            return

        self.loop.on_page_info(info)
        self.autohost.on_page_info(info)
        self.autojoin.on_page_info(info)
        self.superkey.on_page_info(info)

    def _record_popup(self, page: str, cur_hash: str, info: dict) -> None:
        hdr = str(info.get("popupHeader", "") or "").strip()
        body = str(info.get("popupBody", "") or "").strip()
        if not hdr and not body:
            self._last_popup_sig = None
            return
        self.network.notify_popup(cur_hash, hdr, body)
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

    def _check_sk_timer_expiry(self) -> None:
        """在引擎主循环中也检查 SuperKey 定时归零（与桌面 GUI 幂等，无界面/最小化时同样准时停机）。"""
        rem, paused = self.superkey.timer_remaining_s()
        if not paused and rem is not None and self.superkey.enabled and rem <= 0:
            self.handle_sk_timer_expired("定时到")
        elif (
            self.superkey.is_draining
            and not self.session.connected
            and self.last_page == "disconnected"
            and (time.monotonic() - getattr(self.superkey, "_drain_started_at", 0.0)) >= 5.0
        ):
            self.superkey.stop("定时到·Chrome已断开")

    def _loop(self) -> None:
        if not self._startup_chrome_checked:
            self._startup_chrome_checked = True
            try:
                self.ensure_startup_chrome()
            except Exception as exc:  # noqa: BLE001
                self.log.warn("Core", f"启动自动检测/拉起 Chrome 异常（已忽略并继续等待连接）: {exc}")
        while self._running:
            try:
                self._check_sk_timer_expiry()
                now_mono = time.monotonic()
                if (now_mono - self._last_expiry_check_at) >= 60.0:
                    self._last_expiry_check_at = now_mono
                    if self.official_schedule.reload_if_changed():
                        self.raid_db.apply_official_schedule(self.official_schedule.planned_events())
                    self.raid_db.sync_campaign_schedule()
                    self.cleanup_expired_event_targets()
                self._step()
                self._fails = 0
                self._eval_fails = 0
                self._fatal_fails = 0
                self.last_tick_at = time.monotonic()
            except (CdpError, OSError, ValueError, TypeError, http.client.HTTPException) as exc:
                self._fails += 1
                self._fatal_fails = 0
                msg = str(exc)[:140] or exc.__class__.__name__
                if self.session.connected:
                    self._eval_fails += 1
                    crash_hit = self.session.crashed or (self._eval_fails >= 3 and is_crash_cdp_error(exc))
                    if crash_hit or self._eval_fails >= self.MAX_CONSECUTIVE_EVAL_FAILS:
                        recovered = self._recover_main_page(
                            f"页面无响应/崩溃:{msg}",
                            use_session_crash_recovery=True,
                            kind="crashes",
                        )
                        if not recovered:
                            self.log.warn("Core", f"连续 {self._eval_fails} 次页面探测失败（{msg}），重置连接…")
                            self.session.close()
                            self.superkey.reset_cursor()
                        self._eval_fails = 0
                        self._last_err_log = time.monotonic()
                        time.sleep(0.8 if recovered else 0.5)
                    else:
                        if time.monotonic() - self._last_err_log > 8.0:
                            self._last_err_log = time.monotonic()
                            self.log.debug("Core", f"页面刷新/过渡中（{msg}），保持连接重试")
                        time.sleep(0.25)
                else:
                    self.last_page = "disconnected"
                    self.superkey.reset_cursor()
                    if self.session.crashed or is_crash_cdp_error(exc):
                        if self._recover_main_page(
                            f"目标页疑似崩溃:{msg}",
                            use_session_crash_recovery=True,
                            kind="crashes",
                        ):
                            time.sleep(1.0)
                            continue
                    if time.monotonic() - self._last_err_log > 15.0:
                        self._last_err_log = time.monotonic()
                        self.log.warn("Core", f"等待连接 Chrome GBF 页面：{msg}")
                    time.sleep(min(0.5 * self._fails, 3.0))
                continue
            except Exception as exc:  # noqa: BLE001
                self._fatal_fails += 1
                tb = traceback.format_exc().strip().splitlines()
                tail = " | ".join(tb[-3:]) if tb else repr(exc)
                self.log.error(
                    "Core",
                    f"主循环未预期异常（第 {self._fatal_fails} 次，已自愈）: {exc} [{tail}]",
                )
                if self._fatal_fails >= 5:
                    self._running = False
                    self.log.error("Core", "主循环连续 5 次未预期异常，引擎已自动停止以防静默假死")
                    try:
                        self.captcha.push_async(
                            f"[Hitosi] 引擎主循环连续异常已自动停止，请查看日志：{exc}",
                            force=True,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    return
                time.sleep(min(0.5 * self._fatal_fails, 3.0))
                continue

            sleep_s = self._next_sleep_s()
            if sleep_s > 0:
                time.sleep(sleep_s)
