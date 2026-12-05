"""一体化主引擎（UnifiedEngine）— 编排会话、网络总线、导航、验证码守护、SuperKey、周回、Boss刷新与河道加入。"""

from __future__ import annotations

import base64
import http.client
import json
import re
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
from core.network_bus import ApiJsonEvent, BattleStartEvent, NetworkBus
from core.session import GbfSession
from modules.artifact import ArtifactEnhanceModule
from modules.autocollect import AutoCollectModule
from modules.autojoin import AutoJoinModule
from modules.boss_refresh import BossRefreshModule
from modules.farm_stats import FarmStatsModule
from modules.loop import LoopModule
from modules.skill_refresh import SkillRefreshModule
from modules.superkey import BattleCtx, DETECT_PAGE_JS, SuperKeyModule

__all__ = ["UnifiedEngine", "extract_quest_id_from_url"]

_QID_QUERY_RE = re.compile(r"quest_id=(\d+)")
_QID_SUPPORTER_RAID_RE = re.compile(r"#quest/supporter_raid/\d+/(\d+)", re.I)
_QID_SUPPORTER_RE = re.compile(r"#quest/supporter(?:_[a-z]+)?/(\d+)", re.I)
_QID_API_PATH_RE = re.compile(r"/(?:quest_data|supporter)/(\d+)", re.I)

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
        def _on_external_raid_finished(raid_id: str) -> None:
            self.autojoin.on_external_raid_finished(raid_id)
            self.superkey.on_external_raid_finished(raid_id)

        self.autocollect = AutoCollectModule(
            self.session,
            config,
            logger,
            self.captcha,
            on_raid_finished=_on_external_raid_finished,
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

        # 锁定副本元数据缓存（汇聚 /quest/quest_data、/quest/content/supporter、start.json、DOM 与历史库）
        self._meta_lock = threading.Lock()
        self._quest_api_cache: dict[str, dict[str, Any]] = {}
        self.network.subscribe_api_json(self._on_engine_api_json)
        self.network.subscribe_battle_start(self._on_engine_battle_start)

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

    def clear_locked_url(self) -> None:
        self.config.set("loop_target_url", "")
        self.config.set("loop_target_meta", {})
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
