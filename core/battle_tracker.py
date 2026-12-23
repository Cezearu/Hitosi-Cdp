"""战斗实时状态追踪器（BattleTracker）— 按 raid_id 持久化贡献、回合与技能字典。

设计要点（经阶段 0 实机 CDP 探针与 Tarou 实测校验）：
  - 同一 raid_id 中途 F5 刷新再次收到 start.json 时，绝不清零累计贡献、已打回合或计数；
  - 累加本场全部战斗包（start 开幕 / summon / ability / fc / normal_attack / 药品等）scenario 中
    cmd == "contribution" 的 amount；
  - 维护河道列表 raid_id -> chapterName 与 quest_id -> chapterName 双级映射，
    解决河道筛选名（如「邂逅、黒銀の翼ＨＬ」）与 start.json Boss 名（如「Lv150 プロトバハムート」）不一致的问题；
  - 维护每场动态更新的技能字典 ability_id -> {icon_id, name}（含子技能 get_select_if / 暗器 get_hiddenweapon）。
"""

from __future__ import annotations

import collections
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .network_bus import (
    ApiJsonEvent,
    BattleActionEvent,
    BattleStartEvent,
    NetworkBus,
    extract_abilities_from_raw,
)

__all__ = ["RaidBattleState", "BattleTracker"]

_HIDDEN_WEAPON_ABILITY_IDS = {"7241", "201581"}


@dataclass
class RaidBattleState:
    raid_id: str
    quest_id: str = ""
    boss_name: str = ""
    chapter_name: str = ""
    start_count: int = 0
    total_honor: float = 0.0
    completed_turns: int = 0
    server_turn: int = 1
    summon_count: int = 0
    skill_count: int = 0
    last_attack_at: float = 0.0
    last_lockout_sec: float = 0.0
    last_attack_detail: str = ""
    ability_catalog: dict[str, dict[str, str]] = field(default_factory=dict)
    sub_abilities: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)


class BattleTracker:
    MAX_RAIDS = 30
    MAX_ASSIST_CACHE = 400

    def __init__(self, network: NetworkBus | None = None) -> None:
        self._lock = threading.RLock()
        self._raids: collections.OrderedDict[str, RaidBattleState] = collections.OrderedDict()
        self._current_raid_id: str = ""

        # 河道列表映射缓存（支持手动点进本与重启后凭 quest_id 识别）
        self._raid_to_chapter: collections.OrderedDict[str, str] = collections.OrderedDict()
        self._quest_to_chapter: dict[str, str] = {}

        if network is not None:
            self.attach_network(network)

    def attach_network(self, network: NetworkBus) -> None:
        network.subscribe_battle_start(self.on_battle_start)
        network.subscribe_battle_action(self.on_battle_action)
        network.subscribe_api_json(self.on_api_json)

    # ---------------- mapping registration ----------------

    def preload_quest_bindings(self, raid_configs: list[dict[str, Any]]) -> None:
        """启动或配置更新时，从 autojoin_raid_configs 预加载已学习到的 questId -> chapterName 绑定。"""
        with self._lock:
            for cfg in raid_configs or []:
                if not isinstance(cfg, dict):
                    continue
                cname = str(cfg.get("name") or "").strip()
                qid = str(cfg.get("questId") or "").strip()
                if cname and qid:
                    self._quest_to_chapter[qid] = cname

    def preload_raid_catalog(self, entries: list[Any]) -> None:
        """从副本库全量预加载 quest_id -> chapterName 映射（不覆盖更鲜活的运行时绑定）。"""
        with self._lock:
            for item in entries or []:
                if isinstance(item, dict):
                    qid = str(item.get("quest_id") or "").strip()
                    cname = str(item.get("chapter_name") or "").strip()
                else:
                    qid = str(getattr(item, "quest_id", "") or "").strip()
                    cname = str(getattr(item, "chapter_name", "") or "").strip()
                if qid and cname and qid not in self._quest_to_chapter:
                    self._quest_to_chapter[qid] = cname

    def register_assist_raids(self, raids: list[dict[str, Any]]) -> None:
        """从河道页扫描到的列表批量登记 raidId / questId -> chapterName。"""
        if not raids:
            return
        with self._lock:
            for r in raids:
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("raidId") or "").strip()
                qid = str(r.get("questId") or "").strip()
                cname = str(r.get("chapterName") or "").strip()
                if not cname:
                    continue
                if rid:
                    self._raid_to_chapter[rid] = cname
                    self._raid_to_chapter.move_to_end(rid)
                    while len(self._raid_to_chapter) > self.MAX_ASSIST_CACHE:
                        self._raid_to_chapter.popitem(last=False)
                if qid:
                    self._quest_to_chapter[qid] = cname

    def register_raid_binding(self, raid_id: str, chapter_name: str, quest_id: str = "") -> None:
        """显式登记某次抢本的 raidId / questId 对应河道副本名。"""
        cname = str(chapter_name or "").strip()
        rid = str(raid_id or "").strip()
        qid = str(quest_id or "").strip()
        if not cname:
            return
        with self._lock:
            if rid:
                self._raid_to_chapter[rid] = cname
                self._raid_to_chapter.move_to_end(rid)
                while len(self._raid_to_chapter) > self.MAX_ASSIST_CACHE:
                    self._raid_to_chapter.popitem(last=False)
                st = self._raids.get(rid)
                if st is not None:
                    st.chapter_name = cname
            if qid:
                self._quest_to_chapter[qid] = cname

    def resolve_chapter_name(self, raid_id: str = "", quest_id: str = "") -> str:
        with self._lock:
            if raid_id and raid_id in self._raid_to_chapter:
                return self._raid_to_chapter[raid_id]
            if quest_id and quest_id in self._quest_to_chapter:
                return self._quest_to_chapter[quest_id]
            st = self._raids.get(raid_id) if raid_id else None
            return st.chapter_name if st else ""

    # ---------------- state accessors ----------------

    def _get_or_create(self, raid_id: str) -> tuple[RaidBattleState, bool]:
        rid = str(raid_id or "").strip() or "__unknown__"
        st = self._raids.get(rid)
        if st is not None:
            self._raids.move_to_end(rid)
            return st, False
        st = RaidBattleState(raid_id=rid)
        self._raids[rid] = st
        while len(self._raids) > self.MAX_RAIDS:
            self._raids.popitem(last=False)
        return st, True

    def get_raid(self, raid_id: str) -> RaidBattleState | None:
        if not raid_id:
            return None
        with self._lock:
            return self._raids.get(str(raid_id))

    def get_current_raid(self) -> RaidBattleState | None:
        with self._lock:
            if not self._current_raid_id:
                return None
            return self._raids.get(self._current_raid_id)

    def resolve_ability_meta(
        self,
        raid_id: str,
        ability_id: str,
        *,
        sub_param: list[Any] | None = None,
        fallback_name: str = "",
    ) -> tuple[str, str, str]:
        """将 ability_id（及子技能参数）解析为 (effective_id, icon_id, name)。"""
        aid = str(ability_id or "").strip()
        if not aid:
            return "", "", str(fallback_name or "").strip()

        with self._lock:
            st = self._raids.get(str(raid_id or "")) or (
                self._raids.get(self._current_raid_id) if self._current_raid_id else None
            )
            meta = (st.ability_catalog.get(aid) or {}) if st else {}
            icon_id = str(meta.get("icon_id") or "")
            name = str(meta.get("name") or "")
            effective_id = aid

            if st and sub_param and aid in st.sub_abilities:
                sub_hit = st.sub_abilities[aid].get(str(sub_param[0]))
                if sub_hit:
                    effective_id = str(sub_hit.get("id") or aid)
                    icon_id = str(sub_hit.get("icon_id") or icon_id)
                    name = str(sub_hit.get("name") or name)

        if not name and fallback_name:
            name = str(fallback_name).strip()
        return effective_id, icon_id, name

    # ---------------- NetworkBus listeners ----------------

    def on_battle_start(self, ev: BattleStartEvent) -> None:
        with self._lock:
            rid = str(ev.raid_id or "").strip()
            if not rid:
                return
            st, _created = self._get_or_create(rid)
            self._current_raid_id = rid
            st.start_count += 1
            if ev.quest_id:
                st.quest_id = str(ev.quest_id)
            if ev.boss_name:
                st.boss_name = str(ev.boss_name)
            if ev.turn:
                st.server_turn = int(ev.turn)

            mapped = self._raid_to_chapter.get(rid) or (
                self._quest_to_chapter.get(st.quest_id, "") if st.quest_id else ""
            )
            if mapped:
                st.chapter_name = mapped
                if st.quest_id:
                    self._quest_to_chapter[st.quest_id] = mapped

            if ev.ability_map:
                st.ability_catalog.update(ev.ability_map)
            elif isinstance(ev.raw, dict) and (ev.raw.get("ability") or ev.raw.get("group_gauge")):
                st.ability_catalog.update(
                    extract_abilities_from_raw(ev.raw.get("ability"), ev.raw.get("group_gauge"))
                )

            if ev.contribution_delta:
                st.total_honor += float(ev.contribution_delta)

    def on_battle_action(self, ev: BattleActionEvent) -> None:
        with self._lock:
            rid = str(ev.raid_id or self._current_raid_id or "").strip()
            if not rid:
                return
            st, _ = self._get_or_create(rid)
            self._current_raid_id = rid

            if ev.turn is not None:
                st.server_turn = int(ev.turn)
            if ev.contribution_delta:
                st.total_honor += float(ev.contribution_delta)

            if ev.kind == "attack":
                st.completed_turns += 1
                if ev.lockout_sec > 0:
                    st.last_attack_at = time.monotonic()
                    st.last_lockout_sec = float(ev.lockout_sec)
                    parts: list[str] = []
                    if ev.normal_hits:
                        parts.append(f"{ev.normal_hits}普攻")
                    if ev.ougi_count:
                        parts.append(f"{ev.ougi_count}奥义")
                    detail = "+".join(parts)
                    if ev.chain_count >= 2:
                        detail += f"({ev.chain_count}C)"
                    st.last_attack_detail = detail
            elif ev.kind == "summon":
                st.summon_count += 1
            elif ev.kind == "ability":
                st.skill_count += 1

            # 同步更新状态栏最新技能表（应对换人/形态变化）
            status = ev.raw.get("status") if isinstance(ev.raw, dict) else None
            if isinstance(status, dict) and status.get("ability"):
                st.ability_catalog.update(extract_abilities_from_raw(status.get("ability")))

    def on_api_json(self, ev: ApiJsonEvent) -> None:
        """监听子技能（get_select_if）与暗器（get_hiddenweapon）列表，完善图标与 ID 解析。"""
        path = ev.path or ""
        if "get_select_if" not in path and "get_hiddenweapon" not in path:
            return
        payload: dict[str, Any] = {}
        if ev.request_data:
            try:
                parsed = json.loads(ev.request_data)
                if isinstance(parsed, dict):
                    payload = parsed
            except ValueError:
                pass
        data = ev.response_data if isinstance(ev.response_data, dict) else {}
        with self._lock:
            rid = str(payload.get("raid_id") or self._current_raid_id or "").strip()
            if not rid:
                return
            st, _ = self._get_or_create(rid)

            if "get_select_if" in path:
                aid = str(payload.get("ability_id") or "").strip()
                sel = data.get("select_ability_info")
                if aid and isinstance(sel, dict):
                    sub_map: dict[str, dict[str, str]] = {}
                    for item in sel.values():
                        if isinstance(item, dict):
                            idx = str(item.get("index") or "")
                            if idx:
                                sub_map[idx] = {
                                    "id": str(item.get("action_id") or ""),
                                    "icon_id": f"/sp/assets/item/ability/s/{item.get('image')}.jpg",
                                    "name": str(item.get("name") or ""),
                                }
                    if sub_map:
                        st.sub_abilities[aid] = sub_map
            elif "get_hiddenweapon" in path:
                hw = ((data.get("hiddenweapon_info") or {}).get("set_hidden_weapon")) or {}
                if isinstance(hw, dict):
                    sub_map = {}
                    for item in hw.values():
                        if isinstance(item, dict):
                            pos = str(item.get("set_pos") or "")
                            hid = str(item.get("hiddenweapon_id") or "")
                            if pos and hid:
                                sub_map[pos] = {
                                    "id": hid,
                                    "icon_id": f"/sp/assets/item/hiddenweapon/s/{hid}.jpg",
                                    "name": str(item.get("name") or ""),
                                }
                    if sub_map:
                        for hw_aid in _HIDDEN_WEAPON_ABILITY_IDS:
                            st.sub_abilities[hw_aid] = dict(sub_map)
