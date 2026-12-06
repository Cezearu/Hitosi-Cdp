"""全局进场 Boss 识别刷新模块（独立于周回开关，周回与河道通用）。

优势（相比旧扩展读 DOM .name）：
  - 直接订阅 NetworkBus 的 start.json 事件，进战 ~400ms、READY 刚出现时即识别并触发刷新；
  - 同一 raid_id 仅触发一次（内存 LRU 集合防重入）；
  - 提供一键抓取当前副本 Boss 名（优先读 start.json 缓存，兜底读页面 .name）。
"""

from __future__ import annotations

import collections
import random
import threading

from core.captcha import CaptchaGuard
from core.cdp import CdpError
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleStartEvent, NetworkBus
from core.raid_db import RaidCatalog, normalize_text
from core.session import GbfSession

__all__ = ["BossRefreshModule"]


class BossRefreshModule:
    MAX_HANDLED_RAIDS = 200

    def __init__(
        self,
        session: GbfSession,
        network: NetworkBus,
        navigator: Navigator,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        raid_db: RaidCatalog | None = None,
    ) -> None:
        self.session = session
        self.network = network
        self.navigator = navigator
        self.config = config
        self.log = logger
        self.captcha = captcha
        self.raid_db = raid_db

        self._lock = threading.Lock()
        self._handled_raids: collections.OrderedDict[str, None] = collections.OrderedDict()
        self.refresh_count = 0

        self.network.subscribe_battle_start(self._on_battle_start)

    def _mark_handled(self, raid_id: str) -> bool:
        """若 raid_id 尚未处理则记录并返回 True；已处理过返回 False。"""
        if not raid_id:
            return False
        with self._lock:
            if raid_id in self._handled_raids:
                return False
            self._handled_raids[raid_id] = None
            while len(self._handled_raids) > self.MAX_HANDLED_RAIDS:
                self._handled_raids.popitem(last=False)
            return True

    def _matches_boss_entry(self, ev: BattleStartEvent, entry: str) -> bool:
        """支持按 qid:<quest_id>、NFKC 全半角归一化子串，以及 RaidCatalog 反查 chapter_name/boss_names 命中。"""
        s = str(entry or "").strip()
        if not s:
            return False
        ev_qid = str(ev.quest_id or "").strip()
        if s.lower().startswith("qid:"):
            return bool(ev_qid and ev_qid == s[4:].strip())

        s_norm = normalize_text(s)
        b_norm = normalize_text(ev.boss_name)
        if s_norm and b_norm and s_norm in b_norm:
            return True

        if self.raid_db is not None and ev_qid:
            rec = self.raid_db.get(ev_qid)
            if rec is not None:
                if rec.chapter_name:
                    c_norm = normalize_text(rec.chapter_name)
                    if c_norm == s_norm or (s_norm and s_norm in c_norm):
                        return True
                for bn in rec.boss_names:
                    bn_norm = normalize_text(bn)
                    if bn_norm and (s_norm in bn_norm or bn_norm in s_norm):
                        return True
        return False

    def _on_battle_start(self, ev: BattleStartEvent) -> None:
        if not bool(self.config.get("boss_refresh_enabled", False)):
            return
        if self.captcha.is_active:
            return
        if not ev.raid_id or (not ev.boss_name and not ev.quest_id):
            return
        if not self._mark_handled(ev.raid_id):
            return

        boss_list: list[str] = self.config.get("boss_refresh_list", []) or []
        matched = any(self._matches_boss_entry(ev, name) for name in boss_list)
        label = ev.boss_name or f"quest#{ev.quest_id}"
        if not matched:
            self.log.debug("BossRefresh", f"未命中名单，放行: {label} (raid={ev.raid_id})")
            return

        d_min = int(self.config.get("boss_refresh_min", 150))
        d_max = max(d_min, int(self.config.get("boss_refresh_max", 350)))
        delay_ms = random.randint(max(0, d_min), max(0, d_max))

        cur_hash = self.session.current_hash
        expected = cur_hash if "#raid" in cur_hash else None
        self.refresh_count += 1
        self.log.info(
            "BossRefresh",
            f"命中进场刷新: {label} (raid={ev.raid_id}) | 延迟 {delay_ms}ms 后 F5",
        )
        self.navigator.reload(
            expected_hash=expected,
            delay_ms=delay_ms,
            reason=f"Boss进场刷新:{label}",
        )

    def capture_current_boss_name(self) -> tuple[bool, str]:
        """一键获取当前副本 Boss 名称：优先取最近 start.json 缓存，兜底读页面 .name。"""
        last = self.network.last_battle_start
        cur_hash = self.session.current_hash or ""
        if last and last.boss_name and ("#raid" in cur_hash or not self.session.connected):
            return True, last.boss_name

        if self.session.connected:
            try:
                name = self.session.ensure_connected().evaluate(
                    "(() => { const el = document.querySelector('.name'); return el ? el.textContent.trim() : ''; })()",
                    timeout=3.0,
                )
                if isinstance(name, str) and name.strip():
                    return True, name.strip()
            except (CdpError, OSError):
                pass

        if last and last.boss_name:
            return True, last.boss_name
        return False, "未检测到 Boss 名称（请进入任意副本后再抓取）"
