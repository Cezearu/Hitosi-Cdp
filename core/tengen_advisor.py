"""天元たる六色の理（Lv325）纯本地实时打法优化器与离线回测引擎（纯标准库，零 LLM 延迟）。

核心能力：
  1. 与 raw_packets.jsonl 100% 同构的流式状态机（TengenLiveAdvisor.feed_packet）：
     在线实时推理与离线历史录像回测共用同一套确定性代码，保证零偏差；
  2. 后台隐形数据全追踪：
     - 奥义 / 技伤 5000w 累积槽（YunCiaT 余数模型：特动期暂停、A前解/吃特动后恢复、触发按 %5000w 取余），
       并对「暗牛3反击炮近 5000w 边界」灰区单独标注预警；
     - Boss 六龙龙气（7636_x_y）、坩埚（7637_1_lv）与 13 层红线、40% 六龙真玉（7667_1~6）、
       光轮（7637_2_lv）与光轮活性（7696_x / 6 技封预警）；
     - 暗书起源法师我方状态：妮娅期(T1~T8) / 0妈期(T9+)、主角2动(6107)、主角暗刻印(65321~10)、
       暗书计数(74581~3)、时龙1驱散(3280)、时龙因果Lv4(7928_4)、暗牛3反击(3229/3230)、
       妮娅必TA(6417)与Token(6415_x)、000白翼/黑翼(7743/7742)、FC槽(chain_burst_gauge)与血药。
  3. 双分支 What-If 推演（「关奥义直接 A」vs「开奥义 A」）：
     计算预计解除情况、预计压血与踩中节点（90/80/70/60/50/40/15%）、下回合予兆预测；
  4. 确定性推荐动作与风险预警（适配暗书起源法师，并兼容其他属性通用天元遥测）。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .battle_telemetry import (
    classify_tengen_omen,
    clean_gbf_text,
    extract_tengen_boss_state,
    load_raw_packets_jsonl,
    parse_scenario_packet,
)
from .tengen_actions import TurnPlan, validate_turn_plan
from .tengen_planner import build_tengen_turn_plan

__all__ = [
    "TengenLiveAdvisor",
    "backtest_record_dir",
    "render_backtest_md",
]

_NUM_RE = re.compile(r"(\d+)")
_DRAGON_THREAT: dict[str, tuple[str, str]] = {
    "暗": ("S", "普攻挂亡灵/强压"),
    "风": ("A", "≥3层追加乱击"),
    "光": ("A", "再攻击UP"),
    "水": ("B", "每层1000反射×5"),
    "火": ("C", "每层+30%攻"),
    "土": ("C", "每层+30%防"),
}
_PAIR_OMENS: dict[str, tuple[str, str, str, str]] = {
    # pair -> (ougi_dragon, ougi_omen, skill_dragon, skill_omen)
    "火风": ("火", "火36Hit", "风", "风5奥义"),
    "水土": ("水", "水4TA", "土", "土FC"),
    "光暗": ("光", "光5技能", "暗", "暗10DB"),
}


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _fmt_w(val: int | float) -> str:
    n = float(val or 0)
    if abs(n) >= 100_000_000:
        return f"{n / 100_000_000:.2f}亿"
    if abs(n) >= 10_000:
        return f"{int(round(n / 10_000))}w"
    return str(int(round(n)))


def _fmt_hp_w(val: int | float) -> str:
    """血量/伤害精简格式（保留 1 位小数如 3.9w，避免 39k 四舍五入成 4w）。"""
    n = float(val or 0)
    if abs(n) >= 10_000:
        return f"{n / 10_000:.1f}w"
    return str(int(round(n)))


def _parse_remaining_count(omen_text: str) -> int | None:
    """从予兆文本提取当前剩余需求数字（如 '弱体効果4回' -> 4, '3回攻撃4回' -> 4, '3回攻撃8回/奥義18回' -> 8）。"""
    txt = str(omen_text or "").replace(",", "")
    if not txt:
        return None
    if "3回攻撃" in txt:
        m = re.search(r"3回攻撃(\d+)", txt)
        return int(m.group(1)) if m else None
    if "200万" in txt:
        m = re.search(r"(\d+)\s*(?:回|ヒット)", txt.split("200万", 1)[1])
        return int(m.group(1)) if m else None
    m = _NUM_RE.search(txt)
    return int(m.group(1)) if m else None


def _extract_debuff_codes(cond: Any) -> set[str]:
    """从 Boss condition 字典中提取当前弱体 status 编码集合（如 '6802_1' 白眼視、'1428' 攻DOWN）。"""
    if not isinstance(cond, dict):
        return set()
    out: set[str] = set()
    for d in cond.get("debuff") or []:
        if isinstance(d, dict) and d.get("status"):
            out.add(str(d["status"]).strip())
        elif isinstance(d, str) and d.strip():
            out.add(d.strip())
    return out


class TengenLiveAdvisor:
    """天元前/后全流程本地实时状态机 + 双分支 What-If 打法优化器。"""

    THRESH_50M = 50_000_000

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.initialized: bool = False
        self.turn: int = 1
        self.boss_name: str = ""
        self.boss_hp: int = 6_000_000_000
        self.boss_hpmax: int = 6_000_000_000
        self.boss_hp_pct: float = 100.0
        self.boss_ct: int = 3
        self.boss_ct_max: int = 3
        self.is_trial_multi: bool = False
        self.battle_id: str = ""
        self.is_host: bool = False
        self.member_count: int = 1
        self.raid_timer_s: int = -1
        self.raid_timer_sync_mono: float = 0.0

        self.omen_text: str = ""
        self.omen_info: dict[str, str] = {"category": "none", "code": "", "label": ""}
        self.omen_state: str = "none"  # none | active | ended
        self.turn_omen_start_cat: str = "none"
        self.turn_has_acted: bool = False
        self.turn_cleared_pre_atk: bool = False

        self.tengen_state: dict[str, Any] = extract_tengen_boss_state("", None)
        self.boss_debuffs: set[str] = set()
        self.seen_pairs: list[str] = []
        self.turn_cast_abilities: list[str] = []
        self.ta_down_stacks: dict[str, int] = {}
        self.ta_down_sources: dict[str, set[str]] = {}
        self.hp_triggers_seen: set[int] = set()  # 90, 70, 50
        self.crucible_at_40: int = 0
        self.pearls_seen_ts: str = ""
        self.pearls_seen_monotonic: float = 0.0
        self.backup_sent: bool = False
        self.summon_enable: bool = True
        self.chat_temp_claimed: bool = False
        self.stamp_sent: bool = False
        self.turn_guard_positions: set[int] = set()
        self.turn_guard_unavailable_positions: set[int] = set()
        self.turn_guard_status_positions: set[int] = set()
        self.turn_halo_sealed: bool = False
        self.rei_linked_override: bool | None = None
        self.turn_rei_unlinked: bool = False
        self.turn_rei_unlinked_from_oro: bool = False
        self.allow_backup_at_40: bool = False
        self.last_pkt_kind: str = ""
        self.last_pkt_ability_id: str = ""
        self.last_pkt_summon_id: str = ""
        self.last_pkt_has_steal_attack: bool = False
        self.last_attack_had_ougi: bool = False

        # 5000w 双轨状态（回合初已扣减后的基准 + 本回合已产生有效增量）
        self.y_ougi: int = 0
        self.y_skill: int = 0
        self.cur_ougi_all: int = 0
        self.cur_skill_all: int = 0
        self.cur_ougi_after: int = 0
        self.cur_skill_after: int = 0
        self.cur_counter_sk: int = 0
        self.skill_grey_zone: bool = False
        self.last_turn_note: str = ""

        # 我方与编成状态
        self.fc_gauge: int = 0
        self.special_skill_flag: int = 1  # 0=ON, 1=OFF
        self.pot_small: int = 2
        self.pot_large: int = 1
        self.formation: list[int] = []
        self.party: list[dict[str, Any]] = []
        self.abilities_by_pos: dict[int, list[dict[str, Any]]] = {}
        self.summons: list[dict[str, Any]] = []
        self.supporter_recast: int = 0
        self.supporter_name: str = ""
        self.supporter_id: str = ""
        self.is_dark_zosimos: bool = False
        self.triple_zero_used_black: bool = False
        self.oro_summon_used: bool = False
        self.chatra_s1_casts: int = 0
        self.last_advice: dict[str, Any] = {}

    # ---------------- packet ingestion ----------------

    def feed_packet(
        self,
        kind: str,
        request: dict[str, Any] | None = None,
        response: dict[str, Any] | None = None,
        *,
        ts: str = "",
    ) -> dict[str, Any]:
        """消费单个战斗包（start / ability / summon / fc / attack / special_skill_setting / temporary / guard_setting）。"""
        req = request if isinstance(request, dict) else {}
        res = response if isinstance(response, dict) else {}
        k = str(kind or "")
        self.last_pkt_kind = k
        self.last_pkt_ability_id = str(req.get("ability_id") or "") if k == "ability" else ""
        self.last_pkt_summon_id = str(req.get("summon_id") or "") if k == "summon" else ""
        self.last_pkt_has_steal_attack = False

        if k == "start":
            self._ingest_start(res, ts=ts)
        elif k == "special_skill_setting":
            self.special_skill_flag = _safe_int(req.get("value"), 1)
        elif k == "guard_setting":
            self._ingest_guard_setting(req, res)
        elif k == "stamp":
            self.stamp_sent = True
            self.chat_temp_claimed = True
            if res.get("temporary") and isinstance(res["temporary"], dict):
                self.pot_large = _safe_int(res["temporary"].get("large"), self.pot_large)
        elif k == "assist":
            self.backup_sent = True
        elif k in ("ability", "summon", "fc", "temporary", "event_temporary", "recovery", "attack"):
            self._ingest_action(k, req, res, ts=ts)

        self.last_advice = self.compute_advice()
        return self.last_advice

    def _ingest_guard_setting(self, req: dict[str, Any], res: dict[str, Any]) -> None:
        gs = res.get("guard_status")
        if isinstance(gs, dict):
            # 单人 guard_setting 回包仅含被点击的单个槽位（如 {'5': {...}}），必须增量合并而非覆盖全队，
            # 否则连点两个单人 Guard（如先时龙后 0 妈）会清空前一槽位并引发 Guard 无限 F5 死循环！
            alive_cnt = sum(1 for p in self.party if p.get("alive", True))
            replace_all = bool(req.get("is_all")) or (alive_cnt >= 2 and len(gs) >= alive_cnt)
            if replace_all:
                active: set[int] = set()
                unavail: set[int] = set()
                seen_pos: set[int] = set()
                for k_str, entry in gs.items():
                    if not isinstance(entry, dict):
                        continue
                    pos = _safe_int(entry.get("target_num"), _safe_int(k_str, -1))
                    if pos < 0:
                        continue
                    seen_pos.add(pos)
                    if _safe_int(entry.get("is_guard_status"), 0) == 1:
                        active.add(pos)
                    if _safe_int(entry.get("is_guard_unavailable"), 0) == 1:
                        unavail.add(pos)
                self.turn_guard_positions = active
                self.turn_guard_unavailable_positions = unavail
                self.turn_guard_status_positions = seen_pos
                return
            for k_str, entry in gs.items():
                if not isinstance(entry, dict):
                    continue
                pos = _safe_int(entry.get("target_num"), _safe_int(k_str, -1))
                if pos < 0:
                    continue
                if "is_guard_status" in entry:
                    if _safe_int(entry.get("is_guard_status"), 0) == 1:
                        self.turn_guard_positions.add(pos)
                    else:
                        self.turn_guard_positions.discard(pos)
                if "is_guard_unavailable" in entry:
                    if _safe_int(entry.get("is_guard_unavailable"), 0) == 1:
                        self.turn_guard_unavailable_positions.add(pos)
                    else:
                        self.turn_guard_unavailable_positions.discard(pos)
                    self.turn_guard_status_positions.add(pos)
            return
        if isinstance(gs, list):
            for entry in gs:
                if not isinstance(entry, dict):
                    continue
                pos = _safe_int(entry.get("target_num"), -1)
                if pos < 0:
                    continue
                if _safe_int(entry.get("is_guard_status"), 0) == 1:
                    self.turn_guard_positions.add(pos)
                elif "is_guard_status" in entry:
                    self.turn_guard_positions.discard(pos)
                if _safe_int(entry.get("is_guard_unavailable"), 0) == 1:
                    self.turn_guard_unavailable_positions.add(pos)
                    self.turn_guard_status_positions.add(pos)
                elif "is_guard_unavailable" in entry:
                    self.turn_guard_unavailable_positions.discard(pos)
                    self.turn_guard_status_positions.add(pos)
            return
        if req.get("is_all"):
            alive_pos = {
                int(p.get("pos") or 0)
                for p in self.party
                if p.get("alive", True) and int(p.get("pos") or 0) not in self.turn_guard_unavailable_positions
            }
            if alive_pos and alive_pos.issubset(self.turn_guard_positions):
                self.turn_guard_positions.clear()
            else:
                self.turn_guard_positions = alive_pos
        elif req.get("target_num") is not None:
            tpos = _safe_int(req.get("target_num"), -1)
            if tpos >= 0:
                if tpos in self.turn_guard_positions:
                    self.turn_guard_positions.discard(tpos)
                else:
                    self.turn_guard_positions.add(tpos)

    def _begin_new_turn_if_needed(self, new_turn: int, omen_text: str, hp_pct: float) -> None:
        if new_turn != self.turn or not self.initialized:
            self.turn = new_turn
            self.turn_has_acted = False
            self.turn_cleared_pre_atk = False
            self.turn_cast_abilities = []
            self.summon_enable = True
            self.turn_guard_positions.clear()
            self.turn_guard_unavailable_positions.clear()
            self.turn_guard_status_positions.clear()
            self.turn_halo_sealed = False
            self.rei_linked_override = None
            self.turn_rei_unlinked = False
            self.turn_rei_unlinked_from_oro = False
            self.cur_ougi_all = 0
            self.cur_skill_all = 0
            self.cur_ougi_after = 0
            self.cur_skill_after = 0
            self.cur_counter_sk = 0
            # 白眼視(6802_*)仅持续 1 回合，跨回合时先清除，若新回合仍存在会由 start 包回填
            self.boss_debuffs = {d for d in self.boss_debuffs if d != "6802" and not d.startswith("6802_")}
            self._set_turn_start_omen(omen_text, hp_pct, deduct_50m=True)

    def _set_turn_start_omen(self, omen_text: str, hp_pct: float, *, deduct_50m: bool) -> None:
        self.omen_text = str(omen_text or "").strip()
        self.omen_info = classify_tengen_omen(self.omen_text)
        cat = self.omen_info["category"]
        self.turn_omen_start_cat = cat
        self.omen_state = "active" if self.omen_text else "none"

        if cat == "hp":
            code = self.omen_info.get("code", "")
            if code == "HP_200W_9":
                self.hp_triggers_seen.add(90)
            elif code == "HP_200W_12":
                self.hp_triggers_seen.add(70)
            elif code == "HP_200W_15":
                self.hp_triggers_seen.add(50)

        if deduct_50m and hp_pct > 40.0:
            if cat == "ougi":
                self.y_ougi %= self.THRESH_50M
            elif cat == "skill":
                self.y_skill %= self.THRESH_50M

    def _ingest_start(self, res: dict[str, Any], *, ts: str = "") -> None:
        b_params = (res.get("boss") or {}).get("param") or []
        b0 = b_params[0] if isinstance(b_params, list) and b_params and isinstance(b_params[0], dict) else {}
        hp = _safe_int(b0.get("hp"), self.boss_hp)
        hpmax = max(1, _safe_int(b0.get("hpmax"), self.boss_hpmax or 6_000_000_000))
        hp_pct = round(hp * 100.0 / hpmax, 2)
        b_name = clean_gbf_text(
            b0.get("monster")
            or ((b0.get("name") or {}).get("ja") if isinstance(b0.get("name"), dict) else "")
        )
        b_cond = b0.get("condition") if isinstance(b0.get("condition"), dict) else {}

        ssi = (res.get("status") or {}).get("special_skill_indicate") or res.get("special_skill_indicate")
        omen_txt = ""
        if isinstance(ssi, list) and ssi and isinstance(ssi[0], dict):
            rt = ssi[0].get("interrupt_display_text")
            if isinstance(rt, list):
                omen_txt = " | ".join(str(x).strip() for x in rt if str(x).strip())
            elif isinstance(rt, str):
                omen_txt = rt.strip()

        tno = _safe_int(res.get("turn"), self.turn or 1)
        was_init = self.initialized
        self.boss_name = b_name or self.boss_name
        self.boss_hp = hp
        self.boss_hpmax = hpmax
        self.boss_hp_pct = hp_pct
        self.boss_ct = _safe_int(b0.get("recast"), self.boss_ct)
        self.boss_ct_max = _safe_int(b0.get("recastmax"), self.boss_ct_max)
        self.is_trial_multi = bool(res.get("is_trial_multi", self.is_trial_multi))
        tw = res.get("twitter")
        if isinstance(tw, dict) and tw.get("battle_id"):
            self.battle_id = str(tw.get("battle_id") or "").strip()
        if "is_host" in res:
            self.is_host = bool(res.get("is_host"))
        members = res.get("multi_raid_member_info")
        if isinstance(members, list) and members:
            self.member_count = len(members)
        if res.get("timer") is not None:
            t_val = _safe_int(res.get("timer"), -1)
            if t_val >= 0:
                self.raid_timer_s = t_val
                self.raid_timer_sync_mono = time.monotonic()
        self.tengen_state = extract_tengen_boss_state(self.boss_name, b_cond)
        self.boss_debuffs = _extract_debuff_codes(b_cond)
        cur_pair = str(self.tengen_state.get("pair") or "")
        if cur_pair in ("火风", "水土", "光暗") and cur_pair not in self.seen_pairs:
            self.seen_pairs.append(cur_pair)

        if self.tengen_state.get("crucible_lv"):
            self.crucible_at_40 = max(self.crucible_at_40, int(self.tengen_state["crucible_lv"]))
        if self.tengen_state.get("pearls"):
            if not self.pearls_seen_ts and ts:
                self.pearls_seen_ts = ts
            if self.pearls_seen_monotonic <= 0.0:
                self.pearls_seen_monotonic = time.monotonic()

        if "summon_enable" in res:
            self.summon_enable = bool(_safe_int(res.get("summon_enable"), 1))
        if "chat_temporary_flag" in res:
            claimed = bool(_safe_int(res.get("chat_temporary_flag"), 0))
            self.chat_temp_claimed = claimed
            if claimed:
                self.stamp_sent = True
        if isinstance(res.get("guard_status"), (dict, list)):
            self._ingest_guard_setting({}, res)

        if res.get("chain_burst_gauge") is not None:
            self.fc_gauge = _safe_int(res.get("chain_burst_gauge"), self.fc_gauge)
        elif res.get("special_gauge") is not None:
            self.fc_gauge = _safe_int(res.get("special_gauge"), self.fc_gauge)
        if res.get("special_skill_flag") is not None:
            self.special_skill_flag = _safe_int(res.get("special_skill_flag"), 1)

        temp = res.get("temporary") if isinstance(res.get("temporary"), dict) else {}
        if temp:
            self.pot_small = _safe_int(temp.get("small"), self.pot_small)
            self.pot_large = _safe_int(temp.get("large"), self.pot_large)

        # 解析技能状态与队伍状态
        self._update_abilities_from_raw(res.get("ability"))
        self._update_party_from_start(res)
        self._update_summons_from_start(res)

        # 用服务器权威 guard_status 同步 0妈1 真实绑定态（防主角3/时龙召的 6107 误判 rei_linked）
        rei_start = next((p for p in self.party if p.get("name") == "レイ" and p.get("alive", True)), None)
        if rei_start is not None:
            rpos_start = _safe_int(rei_start.get("pos"), -1)
            if rpos_start >= 0 and rpos_start in self.turn_guard_status_positions:
                self.rei_linked_override = rpos_start in self.turn_guard_unavailable_positions
            elif (not was_init) or (tno != self.turn):
                self.rei_linked_override = None
        else:
            self.rei_linked_override = None

        if not was_init:
            self.initialized = True
            self.turn = tno
            self._set_turn_start_omen(omen_txt, hp_pct, deduct_50m=False)
        elif tno != self.turn:
            # 手动刷新跳过了上一回合 attack 包时，直接切换到新回合
            self._begin_new_turn_if_needed(tno, omen_txt, hp_pct)
        elif not self.turn_has_acted:
            # 同一回合开局 F5 刷新（比如 A 出去后自动 F5）：仅刷新最新予兆文案，不重复扣 5000w
            if omen_txt != self.omen_text:
                had_omen = bool(self.omen_text)
                self._set_turn_start_omen(omen_txt, hp_pct, deduct_50m=not had_omen)
        else:
            # 回合中途手动 F5：同步最新剩余予兆文案（若已前解则 omen_txt 为空）
            self.omen_text = omen_txt
            if not omen_txt and self.omen_state == "active":
                self.omen_state = "ended"

    def _update_abilities_from_raw(self, raw_ab: Any) -> None:
        if not isinstance(raw_ab, dict):
            return
        for k, entry in raw_ab.items():
            if not isinstance(entry, dict):
                continue
            pos = _safe_int(entry.get("pos"), _safe_int(k, -1))
            if pos < 0:
                continue
            ab_list = entry.get("list")
            if not isinstance(ab_list, dict):
                continue
            skills: list[dict[str, Any]] = []
            for sk in sorted(ab_list.keys(), key=lambda x: _safe_int(x, 99)):
                items = ab_list.get(sk)
                if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                    continue
                it = items[0]
                cls_s = str(it.get("class") or "")
                recast = _safe_int(it.get("ability-recast") or it.get("recast"), 0)
                base_cd = _safe_int(it.get("ability-recast-max") or it.get("recast-max"), -1)
                skills.append({
                    "slot": _safe_int(sk, len(skills) + 1),
                    "id": str(it.get("ability-id") or it.get("ability_id") or ""),
                    "name": clean_gbf_text(it.get("ability-name") or it.get("name")),
                    "recast": recast,
                    "base_cd": base_cd,
                    "usable": recast == 0 and "disabled" not in cls_s.lower(),
                })
            self.abilities_by_pos[pos] = skills

    def _update_party_from_start(self, res: dict[str, Any]) -> None:
        raw_form = res.get("formation")
        if isinstance(raw_form, list) and raw_form:
            self.formation = [_safe_int(x, -1) for x in raw_form if _safe_int(x, -1) >= 0]
        elif isinstance(res.get("ability"), dict):
            self.formation = [
                _safe_int(v.get("pos"), -1)
                for v in res["ability"].values()
                if isinstance(v, dict) and _safe_int(v.get("pos"), -1) >= 0
            ]

        params = (res.get("player") or {}).get("param") or []
        party: list[dict[str, Any]] = []
        all_names: set[str] = set()
        start_guard_active: set[int] = set()
        start_guard_unavail: set[int] = set()
        start_guard_seen: set[int] = set()
        for pp in params:
            if isinstance(pp, dict) and pp.get("name"):
                all_names.add(clean_gbf_text(pp.get("name")))

        for pos in self.formation:
            if 0 <= pos < len(params) and isinstance(params[pos], dict):
                pp = params[pos]
                hp = _safe_int(pp.get("hp"), 0)
                hpmax = max(1, _safe_int(pp.get("hpmax"), 1))
                cond = pp.get("condition") if isinstance(pp.get("condition"), dict) else {}
                buffs = [str(b.get("status") or "") for b in (cond.get("buff") or []) if isinstance(b, dict) and b.get("status")]
                debuffs = [str(b.get("status") or "") for b in (cond.get("debuff") or []) if isinstance(b, dict) and b.get("status")]
                if "is_guard_status" in pp or "is_guard_unavailable" in pp:
                    start_guard_seen.add(pos)
                    if _safe_int(pp.get("is_guard_status"), 0) == 1:
                        start_guard_active.add(pos)
                    if _safe_int(pp.get("is_guard_unavailable"), 0) == 1:
                        start_guard_unavail.add(pos)
                pid_full = str(pp.get("pid") or "")
                party.append({
                    "pos": pos,
                    "pid": pid_full.split("_")[0] if pid_full else "",
                    "name": clean_gbf_text(pp.get("name")),
                    "attr": _safe_int(pp.get("attr"), 0),
                    "hp": hp,
                    "hpmax": hpmax,
                    "hp_pct": int(hp * 100 // hpmax),
                    "ca": _safe_int(pp.get("recast"), 0),
                    "alive": bool(pp.get("alive", True)),
                    "buffs": buffs,
                    "debuffs": debuffs,
                    "skills": self.abilities_by_pos.get(pos, []),
                })
        self.party = party
        # start.json 的权威 guard 字段在 player.param[pos] 中（顶层无 guard_status），F5 必须回填防死锁
        if start_guard_seen:
            self.turn_guard_positions = start_guard_active
            self.turn_guard_unavailable_positions = start_guard_unavail
            self.turn_guard_status_positions = start_guard_seen
        # 若存活前排全员持有 1111（アビリティ封印 / 吃光轮第 6 技不可回复封技），同步标记本回合全队封技
        alive_front = [p for p in party if p.get("alive", True) and int(p.get("hp") or 0) > 0 and str(p.get("name") or "") != "ティコ"]
        if alive_front and all("1111" in (p.get("debuffs") or []) for p in alive_front):
            self.turn_halo_sealed = True
        # 若角色 debuffs 中已无 6111(TA DOWN 累积)，同步清零计数
        for p in party:
            nm = str(p.get("name") or "")
            if nm and nm in self.ta_down_stacks and "6111" not in (p.get("debuffs") or []):
                self.ta_down_stacks.pop(nm, None)
                self.ta_down_sources.pop(nm, None)

        # 识别是否为暗书起源法师体系（主角暗属性 + 含暗书起源技能或暗牛/时龙/0妈）
        mc_skills = {s["name"] for s in self.abilities_by_pos.get(0, [])}
        mc_is_dark = bool(party and party[0].get("attr") == 6)
        has_wizard_origin = any(
            k in n for n in mc_skills for k in ("エーテルブラスト", "バースト・リフレイン", "ハイチェイサー", "アセンダンス・ブルー", "ファイナル・アブスティエンス")
        )
        has_core_allies = sum(1 for n in ("シャトラ", "オロロジャイア", "ニーア", "レイ") if n in all_names) >= 2
        if mc_is_dark and (has_wizard_origin or has_core_allies):
            self.is_dark_zosimos = True

    def _update_summons_from_start(self, res: dict[str, Any]) -> None:
        raw_sum = res.get("summon")
        if isinstance(raw_sum, list):
            sums: list[dict[str, Any]] = []
            for idx, s in enumerate(raw_sum):
                if not isinstance(s, dict):
                    continue
                sid = str(s.get("id") or "")
                sname = clean_gbf_text(s.get("name"))
                rc = _safe_int(s.get("recast"), 99)
                once_flg = bool(s.get("special_once_flag"))
                if (sid == "2040433000" or sname == "オロロジャイア") and rc >= 90000:
                    self.oro_summon_used = True
                sums.append({
                    "slot": idx + 1,
                    "id": sid,
                    "name": sname,
                    "recast": rc,
                    "special_once_flag": once_flg,
                    "is_quick": bool(s.get("is_quick_summon") or s.get("is_quick")),
                })
            self.summons = sums
        sup = res.get("supporter")
        if isinstance(sup, dict):
            if sup.get("recast") is not None:
                self.supporter_recast = _safe_int(sup.get("recast"), 0)
            if sup.get("name"):
                self.supporter_name = clean_gbf_text(sup.get("name"))
            if sup.get("id") or sup.get("summon_id"):
                self.supporter_id = str(sup.get("id") or sup.get("summon_id") or "")

    def _ingest_action(self, kind: str, req: dict[str, Any], res: dict[str, Any], *, ts: str = "") -> None:
        if not self.initialized:
            self.initialized = True
        self.turn_has_acted = True

        if kind == "summon":
            self.summon_enable = False
            for st in res.get("scenario") or []:
                if isinstance(st, dict) and st.get("cmd") == "summon":
                    skind = str(st.get("kind") or "")
                    sname = str(st.get("name") or "").strip()
                    if sname:
                        self.turn_cast_abilities.append(sname)
                    # 000 黑翼二召（2040425000_01_b / パラダイス・ロスト，排除路西法 パラダイス・ロスト＋）
                    # 黑翼强制解除予兆全场仅限 1 次，使用后变回白翼且不再具有强解效果
                    if "2040425000_01_b" in skind or sname == "パラダイス・ロスト":
                        self.triple_zero_used_black = True
                    # 时龙石（2040433000 / 因果継ぐ咆哮）再召喚不可，施放后立即永久标记已用
                    if "2040433000" in skind or "因果継ぐ咆哮" in sname:
                        self.oro_summon_used = True
        rei_s1_cast = False
        was_rei_linked_before_ab = False
        was_rei_linked_to_oro_before_ab = False
        if kind == "ability":
            scen_ab = res.get("scenario") or []
            for st in scen_ab:
                if isinstance(st, dict) and st.get("cmd") == "ability" and st.get("name"):
                    ab_nm = str(st["name"]).strip()
                    self.turn_cast_abilities.append(ab_nm)
                    if "三思九丑" in ab_nm:
                        self.chatra_s1_casts += 1
                    if "阿頼耶識" in ab_nm:
                        rei_s1_cast = True
                        mc0 = self.party[0] if self.party else None
                        prev_mc_6107 = "6107" in ((mc0.get("buffs") or []) if mc0 else [])
                        oro_pre = next((p for p in self.party if p.get("name") == "オロロジャイア" and p.get("alive", True)), None)
                        prev_oro_6107 = "6107" in ((oro_pre.get("buffs") or []) if oro_pre else [])
                        rei_pre = next((p for p in self.party if p.get("name") == "レイ" and p.get("alive", True)), None)
                        if self.rei_linked_override is not None:
                            was_rei_linked_before_ab = bool(self.rei_linked_override)
                        else:
                            was_rei_linked_before_ab = bool(rei_pre is not None and (prev_mc_6107 or prev_oro_6107))
                        was_rei_linked_to_oro_before_ab = bool(was_rei_linked_before_ab and prev_oro_6107 and not prev_mc_6107)
                    break
            # 标记本技能是否包含我方偷跑普攻（如暗牛1第3次起带双人偷跑，用于自动跳过超长动画）
            self.last_pkt_has_steal_attack = any(
                isinstance(st, dict) and st.get("cmd") == "attack" and st.get("from") == "player"
                for st in scen_ab
            )

        # 实时同步玩家侧 condition(buff/debuff)、奥义槽 recast 与光5技 6111(TA DOWN 累积) 计数
        for st in res.get("scenario") or []:
            if not isinstance(st, dict):
                continue
            cmd = st.get("cmd")
            if cmd == "recast" and st.get("to") == "player":
                sl = _safe_int(st.get("pos"), -1)
                if 0 <= sl < len(self.party) and st.get("value") is not None:
                    self.party[sl]["ca"] = _safe_int(st.get("value"), self.party[sl].get("ca", 0))
            elif cmd == "damage" and st.get("to") == "player":
                raw_dmg_list = st.get("list")
                dmg_items: list[dict[str, Any]] = []
                if isinstance(raw_dmg_list, list):
                    for grp in raw_dmg_list:
                        if isinstance(grp, list):
                            dmg_items.extend(x for x in grp if isinstance(x, dict))
                        elif isinstance(grp, dict):
                            dmg_items.append(grp)
                elif isinstance(raw_dmg_list, dict):
                    for grp in raw_dmg_list.values():
                        if isinstance(grp, list):
                            dmg_items.extend(x for x in grp if isinstance(x, dict))
                        elif isinstance(grp, dict):
                            dmg_items.append(grp)
                for it in dmg_items:
                    sl = _safe_int(it.get("pos"), -1)
                    if 0 <= sl < len(self.party):
                        hpmax = max(1, _safe_int(self.party[sl].get("hpmax"), 1))
                        if it.get("hp") is not None:
                            new_hp = max(0, _safe_int(it.get("hp"), self.party[sl].get("hp", 0)))
                        else:
                            new_hp = max(0, _safe_int(self.party[sl].get("hp"), 0) - _safe_int(it.get("value"), 0))
                        self.party[sl]["hp"] = new_hp
                        self.party[sl]["hp_pct"] = int(new_hp * 100 // hpmax)
            elif cmd == "heal" and st.get("to") == "player":
                for it in (st.get("list") or []):
                    if not isinstance(it, dict):
                        continue
                    sl = _safe_int(it.get("pos"), -1)
                    if 0 <= sl < len(self.party):
                        hpmax = max(1, _safe_int(self.party[sl].get("hpmax"), 1))
                        if it.get("hp") is not None:
                            new_hp = max(0, _safe_int(it.get("hp"), self.party[sl].get("hp", 0)))
                        else:
                            new_hp = min(hpmax, _safe_int(self.party[sl].get("hp"), 0) + _safe_int(it.get("value"), 0))
                        self.party[sl]["hp"] = new_hp
                        self.party[sl]["hp_pct"] = int(new_hp * 100 // hpmax)
            elif cmd == "die" and st.get("to") == "player":
                sl = _safe_int(st.get("pos"), -1)
                if 0 <= sl < len(self.party):
                    self.party[sl]["alive"] = False
                    self.party[sl]["hp"] = 0
                    self.party[sl]["hp_pct"] = 0
            elif cmd == "resurrection" and st.get("to") in (None, "", "player"):
                sl = _safe_int(st.get("pos"), _safe_int(st.get("index"), -1))
                if 0 <= sl < len(self.party):
                    self.party[sl]["alive"] = True
                    if st.get("hp") is not None:
                        hpmax = max(1, _safe_int(self.party[sl].get("hpmax"), 1))
                        new_hp = max(1, _safe_int(st.get("hp"), hpmax))
                        self.party[sl]["hp"] = new_hp
                        self.party[sl]["hp_pct"] = int(new_hp * 100 // hpmax)
            elif cmd == "condition" and st.get("to") == "player":
                sl = _safe_int(st.get("pos"), -1)
                if 0 <= sl < len(self.party):
                    cond = st.get("condition")
                    if isinstance(cond, dict):
                        if "buff" in cond:
                            self.party[sl]["buffs"] = [
                                str(b.get("status") or "")
                                for b in (cond.get("buff") or [])
                                if isinstance(b, dict) and b.get("status")
                            ]
                        if "debuff" in cond:
                            dbs = [
                                str(b.get("status") or "")
                                for b in (cond.get("debuff") or [])
                                if isinstance(b, dict) and b.get("status")
                            ]
                            self.party[sl]["debuffs"] = dbs
                            alive_now = [p for p in self.party if p.get("alive", True) and int(p.get("hp") or 0) > 0 and str(p.get("name") or "") != "ティコ"]
                            if alive_now and all("1111" in (p.get("debuffs") or []) for p in alive_now):
                                self.turn_halo_sealed = True
                            nm = str(self.party[sl].get("name") or "")
                            if nm and "6111" not in dbs and nm in self.ta_down_stacks:
                                self.ta_down_stacks.pop(nm, None)
                                self.ta_down_sources.pop(nm, None)
            elif cmd == "message" and isinstance(st.get("data"), dict):
                if self.omen_info["category"] == "trial40" or self.boss_hp_pct <= 40.0:
                    ta_src = "40%真玉试炼随机弱体"
                elif self.omen_info["code"] == "OUGI_5SKILLS" or self.tengen_state.get("pair") == "光暗":
                    ta_src = "光5技(万雷散華)"
                else:
                    ta_src = "TA DOWN"
                for grp in (st["data"].get("player") or []):
                    items = grp if isinstance(grp, list) else [grp]
                    for it in items:
                        if isinstance(it, dict) and str(it.get("status") or "") == "6111":
                            sl = _safe_int(it.get("pos"), -1)
                            if 0 <= sl < len(self.party):
                                nm = str(self.party[sl].get("name") or "")
                                if nm:
                                    self.ta_down_stacks[nm] = self.ta_down_stacks.get(nm, 0) + 1
                                    self.ta_down_sources.setdefault(nm, set()).add(ta_src)

        if rei_s1_cast:
            if isinstance(res.get("guard_status"), (dict, list)):
                self._ingest_guard_setting({}, res)
            rei_post = next((p for p in self.party if p.get("name") == "レイ" and p.get("alive", True)), None)
            rpos_post = _safe_int(rei_post.get("pos"), -1) if rei_post is not None else -1
            if isinstance(res.get("guard_status"), (dict, list)) and rpos_post >= 0 and rpos_post in self.turn_guard_status_positions:
                new_linked = rpos_post in self.turn_guard_unavailable_positions
            else:
                new_linked = not was_rei_linked_before_ab
            self.rei_linked_override = new_linked
            if rpos_post >= 0:
                if new_linked:
                    self.turn_guard_unavailable_positions.add(rpos_post)
                else:
                    self.turn_guard_unavailable_positions.discard(rpos_post)
            if was_rei_linked_before_ab and not new_linked:
                self.turn_rei_unlinked = True
                if was_rei_linked_to_oro_before_ab:
                    self.turn_rei_unlinked_from_oro = True

        parsed = parse_scenario_packet(kind, res, omen_state=self.omen_state)

        # 技能/召唤/FC 后更新本回合累积与予兆中断状态
        d_all = parsed["damage_total"]
        d_aft = parsed["damage_after_omen_end"]
        sk_all = d_all["active_skill"] + d_all["auto_skill"] + d_all["eot_or_counter_skill"]
        sk_aft = d_aft["active_skill"] + d_aft["auto_skill"] + d_aft["eot_or_counter_skill"]

        self.cur_ougi_all += d_all["ougi"]
        self.cur_skill_all += sk_all
        self.cur_ougi_after += d_aft["ougi"]
        self.cur_skill_after += sk_aft
        self.cur_counter_sk += d_all["eot_or_counter_skill"]

        if parsed["omen_interrupted"]:
            if kind != "attack":
                self.turn_cleared_pre_atk = True
            if self.omen_state == "active":
                self.omen_state = "ended"
        if parsed["boss_super_fired"] and self.omen_state == "active":
            self.omen_state = "ended"

        # 实时更新最新 Boss HP / Buff / 召唤 CD / FC 槽 / 技能 CD
        if parsed["latest_boss_hpmax"] and parsed["latest_boss_hpmax"] > 0:
            self.boss_hpmax = parsed["latest_boss_hpmax"]
        if parsed["latest_boss_hp"] is not None:
            self.boss_hp = parsed["latest_boss_hp"]
            self.boss_hp_pct = round(self.boss_hp * 100.0 / max(1, self.boss_hpmax), 2)
        prev_halo_lv = int(self.tengen_state.get("halo_lv") or 0)
        prev_halo_act = int(self.tengen_state.get("halo_activity") or 0)
        if parsed["latest_boss_cond"] is not None:
            self.tengen_state = extract_tengen_boss_state(self.boss_name, parsed["latest_boss_cond"])
            self.boss_debuffs = _extract_debuff_codes(parsed["latest_boss_cond"])
            new_halo_lv = int(self.tengen_state.get("halo_lv") or 0)
            new_halo_act = int(self.tengen_state.get("halo_activity") or 0)
            if kind == "ability" and prev_halo_act >= 5 and new_halo_act == 0 and new_halo_lv < prev_halo_lv:
                self.turn_halo_sealed = True
        if parsed["status_fatal_chain"] >= 0:
            self.fc_gauge = parsed["status_fatal_chain"]
        if parsed["status_abilities"]:
            self._update_abilities_from_raw((res.get("status") or {}).get("ability"))
            for p in self.party:
                p["skills"] = self.abilities_by_pos.get(p["pos"], p.get("skills", []))
        if parsed["status_summon_recasts"]:
            for idx, rc in enumerate(parsed["status_summon_recasts"]):
                if idx < len(self.summons):
                    self.summons[idx]["recast"] = rc
        if parsed["status_supporter_recast"] is not None:
            self.supporter_recast = parsed["status_supporter_recast"]
        if kind == "temporary":
            for st in res.get("scenario") or []:
                if isinstance(st, dict) and st.get("cmd") == "temporary":
                    self.pot_small = _safe_int(st.get("small"), self.pot_small)
                    self.pot_large = _safe_int(st.get("large"), self.pot_large)

        # Attack 结算：提交本回合 5000w 累积并进入下一回合！
        if kind == "attack":
            self.last_attack_had_ougi = bool(d_all.get("ougi", 0) > 0)
            if req.get("lock") is not None:
                self.special_skill_flag = _safe_int(req.get("lock"), self.special_skill_flag)

            if self.boss_hp_pct > 40.0 and self.turn_omen_start_cat not in ("trial40", "post40", "final15"):
                cat = self.turn_omen_start_cat
                if cat == "ougi":
                    eff_o = self.cur_ougi_after
                    eff_s = self.cur_skill_all
                elif cat == "skill":
                    eff_o = self.cur_ougi_all
                    eff_s = self.cur_skill_after
                else:
                    eff_o = self.cur_ougi_all
                    eff_s = self.cur_skill_all

                self.y_ougi += eff_o
                self.y_skill += eff_s
                # 暗牛 3 反击炮近 5000w 边界灰区标记（覆盖反击伤害波动与 4 处跨 80%/60% 切龙边界样本 37.2M~57.6M）
                self.skill_grey_zone = (
                    cat == "skill"
                    and self.cur_counter_sk >= 15_000_000
                    and 36_000_000 <= self.y_skill <= 58_000_000
                )

            nxt_omens = parsed["status_next_omens"]
            nxt_omen_txt = " | ".join(nxt_omens) if nxt_omens else ""
            nxt_turn = parsed["status_turn"] if (parsed["status_turn"] and parsed["status_turn"] > self.turn) else (self.turn + 1)
            if not parsed["has_win"] and not parsed["has_lose"]:
                self._begin_new_turn_if_needed(nxt_turn, nxt_omen_txt, self.boss_hp_pct)
        else:
            # 技能/召唤/FC 后若 status 返回了更新后的剩余予兆（如 弱体効果10回 -> 4回），即时刷新
            if parsed["status_next_omens"]:
                self.omen_text = " | ".join(parsed["status_next_omens"])
            elif parsed["omen_interrupted"]:
                self.omen_text = ""

    # ---------------- party feature extraction ----------------

    def _inspect_party_flags(self) -> dict[str, Any]:
        mc = self.party[0] if self.party else {}
        mc_buffs = set(mc.get("buffs") or [])
        all_buffs: set[str] = set()
        for p in self.party:
            all_buffs.update(p.get("buffs") or [])

        # 主角刻印 (65321..653210)
        mc_crests = 0
        for b in mc_buffs:
            if b.startswith("6532"):
                mc_crests = max(mc_crests, _safe_int(b[4:], 0))

        # 暗书 3 技计数 (74581..74583)
        zosimos_cnt = 0
        for b in mc_buffs:
            if b.startswith("7458"):
                zosimos_cnt = max(zosimos_cnt, _safe_int(b[4:], 0))

        # 000 状态（黑翼强解全场仅 1 次，用过一次后即使再召 000 也不再具备强解效果）
        s000_recast = 99
        for s in self.summons:
            if s.get("name") == "トリプルゼロ" or s.get("id") == "2040425000":
                s000_recast = _safe_int(s.get("recast"), 99)
                break
        has_black_wing = any(b.startswith("7742") for b in mc_buffs)
        has_white_wing_12 = "7743_12" in mc_buffs
        white_feathers = 0
        for b in mc_buffs:
            if b.startswith("7743_"):
                white_feathers = max(white_feathers, _safe_int(b.split("_")[-1], 0))
        if self.triple_zero_used_black:
            s000_state = "强解已用"
            s000_black_ready = False
            s000_black_available = False
        elif has_black_wing:
            s000_black_available = True
            s000_black_ready = s000_recast == 0
            s000_state = "黑翼强解就绪" if s000_black_ready else f"黑翼CD:{s000_recast}"
        elif has_white_wing_12:
            s000_black_available = False
            s000_black_ready = False
            s000_state = "白翼就绪" if s000_recast == 0 else f"白翼CD:{s000_recast}"
        elif white_feathers > 0:
            s000_black_available = False
            s000_black_ready = False
            s000_state = f"白翼羽{white_feathers}/12"
        else:
            s000_black_available = False
            s000_black_ready = False
            s000_state = f"000 CD:{s000_recast}" if s000_recast < 99 else "无000"

        # 角色在场与关键技能 CD
        by_name = {p.get("name", ""): p for p in self.party}
        nia = by_name.get("ニーア")
        rei = by_name.get("レイ")
        chatra = by_name.get("シャトラ")
        oro = by_name.get("オロロジャイア")

        mc_double_strike = "6107" in mc_buffs
        oro_double_strike = bool(oro and "6107" in set(oro.get("buffs") or []))
        rei_in_front = rei is not None and rei.get("alive", True)
        rei_linked = bool(
            rei_in_front
            and (self.rei_linked_override if self.rei_linked_override is not None else (mc_double_strike or oro_double_strike))
        )
        nia_in_front = nia is not None and nia.get("alive", True)
        phase_unit = "rei" if rei_in_front else ("nia" if nia_in_front else "other")

        nia_tokens = 0
        nia_has_ta = False
        if nia:
            nb = set(nia.get("buffs") or [])
            nia_has_ta = "6417" in nb
            for b in nb:
                if b.startswith("6415_"):
                    nia_tokens = max(nia_tokens, _safe_int(b.split("_")[-1], 0))

        oro_karma = 0
        if oro:
            for b in oro.get("buffs") or []:
                if b.startswith("7928_"):
                    oro_karma = max(oro_karma, _safe_int(b.split("_")[-1], 0))

        def _skill_info(char_obj: dict[str, Any] | None, name_kw: str, fallback_slot: int = 0) -> tuple[bool, int]:
            if not char_obj or not char_obj.get("alive", True) or int(char_obj.get("hp") or 0) <= 0:
                return False, 99
            for sk in char_obj.get("skills") or []:
                if name_kw and name_kw in sk.get("name", ""):
                    return bool(sk.get("usable")), _safe_int(sk.get("recast"), 99)
            if fallback_slot > 0:
                for sk in char_obj.get("skills") or []:
                    if sk.get("slot") == fallback_slot:
                        return bool(sk.get("usable")), _safe_int(sk.get("recast"), 99)
            return False, 99

        mc_s1_blast_ok, mc_s1_cd = _skill_info(mc, "エーテルブラスト", 0)
        mc_s1_ok = mc_s1_blast_ok
        if not mc_s1_ok and mc:
            mc_s1_ok, mc_s1_cd = _skill_info(mc, "アセンダンス", 1)
        mc_s2_ok, mc_s2_cd = _skill_info(mc, "バースト", 2)
        mc_s3_ok, mc_s3_cd = _skill_info(mc, "ハイチェイサー", 3)
        mc_s4_ok, mc_s4_cd = _skill_info(mc, "トレジャー", 4)
        mc_ult_ok, _ = _skill_info(mc, "ゼノグロシア", 0)
        mc_final_ok, _ = _skill_info(mc, "アブスティエンス", 0)
        ch_s1_ok, _ = _skill_info(chatra, "三思九丑", 1)
        ch_s2_ok, _ = _skill_info(chatra, "噴射水筒", 2)
        ch_s3_ok, ch_s3_cd = _skill_info(chatra, "猛夢丑", 3)
        ch_ca = _safe_int(chatra.get("ca"), 0) if chatra else 0
        oro_s1_ok, _ = _skill_info(oro, "ミスティカ", 1)
        oro_s2_ok, _ = _skill_info(oro, "イアム", 2)
        oro_s3_casa_ok, _ = _skill_info(oro, "カーザ", 0)
        oro_s3_vincere_ok, _ = _skill_info(oro, "ヴィンケレ", 0)
        oro_s3_ok = oro_s3_casa_ok or oro_s3_vincere_ok
        if not oro_s3_ok and oro:
            oro_s3_ok, _ = _skill_info(oro, "", 3)
        nia_s1_ok, _ = _skill_info(nia, "死ト愛ノ世界", 1)
        nia_s2_ok, _ = _skill_info(nia, "愛シイ人", 2)
        nia_s3_ok, _ = _skill_info(nia, "終焉ノ愛", 3)
        rei_s1_ok, _ = _skill_info(rei, "阿頼耶識", 1)
        rei_s3_ok, rei_s3_cd = _skill_info(rei, "白眼視", 3)
        rei_s4_ok, rei_s4_cd = _skill_info(rei, "天の逆手", 4)

        # 统计当前可用的非 0CD 技能总数（用于光 5 技能判定），同时区分不含主角4大招的常规技与可被主角4刷新的冷却中红技数
        usable_skills_cnt = 0
        usable_non_ult_skills_cnt = 0
        red_skills_on_cd = 0
        for p in self.party:
            if not p.get("alive", True):
                continue
            for sk in p.get("skills") or []:
                sname = str(sk.get("name") or "")
                if sk.get("usable"):
                    # 0 妈 S1(阿頼耶識) 0CD 不计入光 5 技能；0 妈 S2(解脱) 无存活后排完全无效且不进 CD；
                    # 0 妈 S3(白眼視) 40% 前留给进 40%、S4(天の逆手) 属特殊跳 T 技，均不作常规凑数；
                    # 时龙 3 变身分支(ヴィンケレ)与妮娅 1(死ト愛ノ世界＋)领域不计入常规技
                    if "阿頼耶識" in sname or "解脱" in sname:
                        continue
                    usable_skills_cnt += 1
                    if not any(
                        ex in sname
                        for ex in ("ゼノグロシア", "ヴィンケレ", "死ト愛ノ世界", "白眼視", "天の逆手")
                    ):
                        usable_non_ult_skills_cnt += 1
                else:
                    # 主角4 (エーテル・ゼノグロシア) 可立即刷新全队冷却中的红技（主1/主2/暗牛2/时龙2）
                    if any(rk in sname for rk in ("エーテルブラスト", "バースト", "噴射水筒", "イアム")):
                        red_skills_on_cd += 1

        # 统计「开奥义」时的链式充能奥义总数与逐人明细（前位每发奥义给后位 +10%，带哈迪斯 1074 时 +12%）
        mc_ougi_active = "1540" in mc_buffs
        mc_double_ougi_active = ("1540" in mc_buffs) and ("6410" in mc_buffs)

        def _calc_ougi_chain_detail(
            *,
            assume_mc_s2: bool = False,
            unlink_rei: bool = False,
            with_nia_s3: bool = False,
            bonus_ca: int = 0,
            force_hades_1074: bool = False,
        ) -> dict[str, Any]:
            total = 0
            shared_shots = 0
            parts: list[str] = []
            mc_shots = 0
            rei_eff_ca: int | None = None
            rei_gap = 0
            rei_fired = False

            if mc_ougi_active:
                mc_shots = 2 if (mc_double_ougi_active or assume_mc_s2) else 1
                total += mc_shots
                shared_shots += mc_shots
                parts.append(f"主{mc_shots}")
            elif assume_mc_s2:
                mc_shots = 2
                total += 2
                shared_shots += 2
                parts.append("主2")
            elif not self.is_dark_zosimos and (_safe_int(mc.get("ca"), 0) + bonus_ca) >= 100:
                mc_shots = 2 if ("6410" in mc_buffs) else 1
                total += mc_shots
                shared_shots += mc_shots
                parts.append(f"主{mc_shots}")

            short_labels = {"シャトラ": "牛", "オロロジャイア": "时", "ニーア": "妮", "レイ": "0妈"}
            for p in self.party[1:]:
                if not p.get("alive", True):
                    continue
                pname = str(p.get("name") or "")
                if pname == "ティコ":
                    continue
                pb = set(p.get("buffs") or [])
                gain_per_shot = 12 if ("1074" in pb or force_hades_1074) else 10
                eff_ca = _safe_int(p.get("ca"), 0) + bonus_ca + shared_shots * gain_per_shot
                # 0 妈套住主角时不行动（不打奥义）；但仍记录其若解绑后的预期奥义槽供诊断
                if pname == "レイ" and rei_linked and not unlink_rei:
                    rei_eff_ca = eff_ca
                    rei_gap = max(0, 100 - eff_ca)
                    continue
                if pname == "レイ":
                    rei_eff_ca = eff_ca
                    rei_gap = max(0, 100 - eff_ca)
                if eff_ca >= 100:
                    has_dbl = (
                        "3418" in pb
                        or "6410" in pb
                        or (with_nia_s3 and nia_in_front and pname in ("オロロジャイア", "ニーア"))
                    )
                    shots = 2 if has_dbl else 1
                    total += shots
                    shared_shots += shots
                    lbl = short_labels.get(pname, pname[:2] or "队")
                    if pname == "レイ":
                        rei_fired = True
                        parts.append(f"0妈{shots}({eff_ca}%)")
                    elif pname == "オロロジャイア" and shots == 2 and "3418" in pb and not nia_in_front:
                        parts.append("时2(双奥)")
                    else:
                        parts.append(f"{lbl}{shots}")

            return {
                "total": total,
                "mc_shots": mc_shots,
                "rei_eff_ca": rei_eff_ca,
                "rei_gap": rei_gap,
                "rei_fired": rei_fired,
                "summary": "+".join(parts) if parts else "0奥",
            }

        can_refresh_mc_s2 = (not mc_s2_ok) and (not mc_ougi_active) and (mc_ult_ok or (oro_karma >= 4 and oro_s3_ok))
        hades_main_cd = 99
        for s in self.summons:
            sname = str(s.get("name") or "")
            sid = str(s.get("id") or "")
            if sname == "ハデス" or sid == "2040090000" or "ルール・オブ・ディシス" in sname or "ローズパレス" in sname:
                hades_main_cd = _safe_int(s.get("recast"), 99)
                break
        sup_is_hades = (
            self.supporter_id == "2040090000"
            or "ハデス" in self.supporter_name
            or "ルール・オブ・ディシス" in self.supporter_name
            or (self.is_dark_zosimos and not self.supporter_name and not self.supporter_id)
        )
        hades_sup_cd = self.supporter_recast if sup_is_hades else 99
        hades_main_ok = hades_main_cd == 0
        hades_sup_ok = hades_sup_cd == 0
        hades_ok = hades_main_ok or hades_sup_ok
        luci_ok = any(
            (s.get("name") == "ルシフェル" or str(s.get("id") or "") == "2040056000")
            and s.get("recast", 99) == 0
            for s in self.summons
        )
        oro_summon_ok = (not self.oro_summon_used) and any(
            (s.get("name") == "オロロジャイア" or str(s.get("id") or "") == "2040433000")
            and s.get("recast", 99) == 0
            for s in self.summons
        )
        sariel_ok = any(
            (("サリエル" in str(s.get("name") or "") or str(s.get("id") or "") in ("2040327000", "2040328000")) and s.get("recast", 99) == 0)
            for s in self.summons
        )
        mc_ascendance_active = any(b.startswith("7980") for b in mc_buffs)
        mc_has_oro_s1 = ("7981" in mc_buffs) and any(
            sk.get("usable") and ("アセンダンス" in str(sk.get("name") or "") or int(sk.get("slot") or 0) == 1)
            for sk in ((mc.get("skills") or []) if mc else [])
        )

        ougi_now_detail = _calc_ougi_chain_detail()
        ougi_unlink_now_detail = _calc_ougi_chain_detail(unlink_rei=rei_linked)
        ougi_with_s2_detail = _calc_ougi_chain_detail(assume_mc_s2=mc_s2_ok)
        ougi_potential_detail = _calc_ougi_chain_detail(
            assume_mc_s2=mc_s2_ok,
            unlink_rei=rei_linked,
            with_nia_s3=nia_in_front and nia_s3_ok,
        )
        ougi_with_refresh_keep_detail = _calc_ougi_chain_detail(
            assume_mc_s2=True,
            unlink_rei=False,
            with_nia_s3=nia_in_front and nia_s3_ok,
        )
        ougi_with_refresh_detail = _calc_ougi_chain_detail(
            assume_mc_s2=True,
            unlink_rei=rei_linked,
            with_nia_s3=nia_in_front and nia_s3_ok,
        )
        ougi_with_sariel_now_detail = _calc_ougi_chain_detail(bonus_ca=30)
        ougi_with_sariel_keep_detail = _calc_ougi_chain_detail(
            assume_mc_s2=mc_s2_ok or can_refresh_mc_s2,
            unlink_rei=False,
            with_nia_s3=nia_in_front and nia_s3_ok,
            bonus_ca=30,
        )
        ougi_with_sariel_detail = _calc_ougi_chain_detail(
            assume_mc_s2=mc_s2_ok or can_refresh_mc_s2,
            unlink_rei=rei_linked,
            with_nia_s3=nia_in_front and nia_s3_ok,
            bonus_ca=30,
        )
        ougi_with_hades_keep_detail = _calc_ougi_chain_detail(
            assume_mc_s2=mc_s2_ok or can_refresh_mc_s2,
            unlink_rei=False,
            with_nia_s3=nia_in_front and nia_s3_ok,
            force_hades_1074=True,
        )
        ougi_with_hades_detail = _calc_ougi_chain_detail(
            assume_mc_s2=mc_s2_ok or can_refresh_mc_s2,
            unlink_rei=rei_linked,
            with_nia_s3=nia_in_front and nia_s3_ok,
            force_hades_1074=True,
        )

        ougi_ready_now = ougi_now_detail["total"]
        ougi_with_s2 = ougi_with_s2_detail["total"]
        ougi_potential = ougi_potential_detail["total"]

        # 血量健康度（排除 T1 进场献祭的 ティコ）
        alive_p = [p for p in self.party if p.get("alive", True) and p.get("name") != "ティコ"]
        if not alive_p:
            alive_p = [p for p in self.party if p.get("alive", True)]
        min_hp_char = min(alive_p, key=lambda x: x["hp_pct"]) if alive_p else {"name": "-", "hp": 0, "hp_pct": 100}
        low_hp_cnt = sum(1 for p in alive_p if p["hp_pct"] < 55)
        mc_chatra_min_hp = min(
            (p["hp"] for p in alive_p if p.get("pos") == 0 or p.get("name") == "シャトラ"),
            default=min_hp_char["hp"],
        )
        party_double_strike_cnt = sum(
            1 for p in alive_p if "6107" in (p.get("buffs") or [])
        )
        oro_has_nia2 = bool(oro and "6417" in set(oro.get("buffs") or []))
        oro_has_nia3 = bool(oro and "3418" in set(oro.get("buffs") or []))
        oro_hp = int(oro.get("hp") or 0) if oro else 0
        rei_hp = int(rei.get("hp") or 0) if rei else 0
        hades_1074_active = any("1074" in (p.get("buffs") or []) for p in alive_p)
        # 根据当前可读 Buff/Debuff 组合动态推断主角 1 与终极技单发技伤（基于 37 场实机统计，无需读隐藏 Buff 数值）
        has_boss_def_down = any(d in self.boss_debuffs for d in ("1441", "1436", "1437", "1438", "1439", "1440"))
        has_suppl_1466 = any("1466" in (p.get("buffs") or []) for p in alive_p)
        if self.turn == 1:
            mc_s1_est_dmg = 16_000_000
        elif self.boss_hp_pct <= 40.0:
            mc_s1_est_dmg = 26_000_000
        elif phase_unit == "rei":
            mc_s1_est_dmg = 30_000_000
        else:
            mc_s1_est_dmg = 24_000_000
        if mc_ascendance_active:
            mc_s1_est_dmg += 3_000_000
        if has_boss_def_down:
            mc_s1_est_dmg += 2_000_000
        if has_suppl_1466:
            mc_s1_est_dmg += 2_000_000
        mc_final_est_dmg = 84_000_000
        if zosimos_cnt == 2:
            mc_s1_est_dmg_total = mc_s1_est_dmg + 28_000_000
            mc_final_est_dmg_total = mc_final_est_dmg + 28_000_000
        else:
            mc_s1_est_dmg_total = mc_s1_est_dmg
            mc_final_est_dmg_total = mc_final_est_dmg

        return {
            "phase_unit": phase_unit,
            "mc_double_strike": mc_double_strike,
            "oro_double_strike": oro_double_strike,
            "party_double_strike_cnt": party_double_strike_cnt,
            "mc_ougi_active": mc_ougi_active,
            "mc_double_ougi_active": mc_double_ougi_active,
            "can_refresh_mc_s2": can_refresh_mc_s2,
            "mc_crests": mc_crests,
            "zosimos_cnt": zosimos_cnt,
            "mc_s1_transformed": "3403" in mc_buffs,
            "mc_s1_ok": mc_s1_ok,
            "mc_s1_blast_ok": mc_s1_blast_ok,
            "mc_s1_est_dmg": mc_s1_est_dmg_total,
            "mc_final_est_dmg": mc_final_est_dmg_total,
            "mc_s2_ok": mc_s2_ok,
            "mc_s2_cd": mc_s2_cd,
            "mc_s3_ok": mc_s3_ok,
            "mc_s4_ok": mc_s4_ok,
            "mc_ult_ok": mc_ult_ok,
            "mc_final_ok": mc_final_ok,
            "usable_non_ult_skills_cnt": usable_non_ult_skills_cnt,
            "red_skills_on_cd": red_skills_on_cd,
            "mc_ascendance_active": mc_ascendance_active,
            "mc_has_oro_s1": mc_has_oro_s1,
            "mc_has_block": "6083" in mc_buffs,
            "chatra_counter_active": (
                "3229" in all_buffs
                or "3230" in all_buffs
                or any("猛夢丑" in nm for nm in self.turn_cast_abilities)
            ),
            "ch_s1_ok": ch_s1_ok,
            "chatra_s1_casts": self.chatra_s1_casts,
            "ch_s1_has_steal_turn": self.chatra_s1_casts >= 2,
            "ch_s2_ok": ch_s2_ok,
            "ch_s3_ok": ch_s3_ok,
            "ch_s3_cd": ch_s3_cd,
            "ch_ca": ch_ca,
            "oro_s1_active": ("3280" in all_buffs or any("ミスティカ" in nm for nm in self.turn_cast_abilities)),
            "oro_s1_ok": oro_s1_ok,
            "oro_s2_ok": oro_s2_ok,
            "oro_s3_ok": oro_s3_ok,
            "oro_s3_casa_ok": oro_s3_casa_ok and oro_karma < 4,
            "oro_karma": oro_karma,
            "oro_ult_ready": oro_s3_vincere_ok or (oro_karma >= 4 and oro_s3_ok),
            "nia_in_front": nia_in_front,
            "nia_tokens": nia_tokens,
            "nia_has_ta": nia_has_ta,
            "nia_s1_ok": nia_s1_ok,
            "nia_s2_ok": nia_s2_ok,
            "nia_s3_ok": nia_s3_ok,
            "rei_in_front": rei_in_front,
            "rei_linked": rei_linked,
            "rei_s1_ok": rei_s1_ok,
            "rei_s3_ok": rei_s3_ok,
            "rei_s3_cd": rei_s3_cd,
            "rei_s4_ok": rei_s4_ok,
            "rei_s4_cd": rei_s4_cd,
            "s000_state": s000_state,
            "s000_recast": s000_recast,
            "s000_black_available": s000_black_available,
            "s000_black_ready": s000_black_ready,
            "s000_white_ready": has_white_wing_12 and s000_recast == 0,
            "white_feathers": white_feathers,
            "s000_unlocked": has_black_wing or has_white_wing_12 or self.triple_zero_used_black,
            "hades_ok": hades_ok,
            "hades_main_ok": hades_main_ok,
            "hades_sup_ok": hades_sup_ok,
            "hades_main_cd": hades_main_cd,
            "hades_sup_cd": hades_sup_cd,
            "hades_1074_active": hades_1074_active,
            "luci_ok": luci_ok,
            "oro_summon_ok": oro_summon_ok,
            "sariel_ok": sariel_ok,
            "oro_has_nia2": oro_has_nia2,
            "oro_has_nia3": oro_has_nia3,
            "oro_hp": oro_hp,
            "rei_hp": rei_hp,
            "usable_skills_cnt": usable_skills_cnt,
            "ougi_ready_now": ougi_ready_now,
            "ougi_with_s2": ougi_with_s2,
            "ougi_potential": ougi_potential,
            "ougi_now_detail": ougi_now_detail,
            "ougi_unlink_now_detail": ougi_unlink_now_detail,
            "ougi_with_s2_detail": ougi_with_s2_detail,
            "ougi_potential_detail": ougi_potential_detail,
            "ougi_with_refresh_keep_detail": ougi_with_refresh_keep_detail,
            "ougi_with_refresh_detail": ougi_with_refresh_detail,
            "ougi_with_sariel_now_detail": ougi_with_sariel_now_detail,
            "ougi_with_sariel_keep_detail": ougi_with_sariel_keep_detail,
            "ougi_with_sariel_detail": ougi_with_sariel_detail,
            "ougi_with_hades_keep_detail": ougi_with_hades_keep_detail,
            "ougi_with_hades_detail": ougi_with_hades_detail,
            "min_hp": min_hp_char["hp"],
            "min_hp_pct": min_hp_char["hp_pct"],
            "min_hp_name": min_hp_char["name"],
            "mc_chatra_min_hp": mc_chatra_min_hp,
            "low_hp_cnt": low_hp_cnt,
        }

    # ---------------- What-If forward simulation ----------------

    def _predict_hp_cross(self, cur_hp_pct: float, drop_pct: float) -> tuple[float, str]:
        est_hp = max(0.0, round(cur_hp_pct - drop_pct, 1))
        if cur_hp_pct > 40.0:
            if cur_hp_pct > 90.0 and est_hp <= 90.0 and 90 not in self.hp_triggers_seen:
                return est_hp, "90% 200万×9"
            if cur_hp_pct > 70.0 and est_hp <= 70.0 and 70 not in self.hp_triggers_seen:
                return est_hp, "70% 200万×12"
            if cur_hp_pct > 50.0 and est_hp <= 50.0 and 50 not in self.hp_triggers_seen:
                return est_hp, "50% 200万×15"
            if est_hp <= 40.0:
                return 40.0, "40% 锁血进场"
            if cur_hp_pct > 80.0 and est_hp <= 80.0:
                return est_hp, "切80%龙对"
            if cur_hp_pct > 60.0 and est_hp <= 60.0:
                return est_hp, "切60%龙对"
        elif cur_hp_pct > 15.0:
            if est_hp <= 15.0:
                return 15.0, "15% 锁血FC"
        return est_hp, ""

    def _simulate_branch(self, ougi_on: bool, pf: dict[str, Any]) -> dict[str, Any]:
        """推演本回合选 关奥义A / 开奥义A 后的解除判定与下回合予兆预测。"""
        is_rei = pf["phase_unit"] == "rei" and pf["mc_double_strike"]
        cat = self.omen_info["category"]
        code = self.omen_info["code"]
        rem = _parse_remaining_count(self.omen_text)
        pair = self.tengen_state.get("pair") or ""

        # 1. 基线出力估算（基于 17 场实机统计校准）
        if ougi_on:
            ougis = pf["ougi_ready_now"]
            if ougis <= 0:
                # 无人满奥义，开奥义等价于平 A
                return self._simulate_branch(False, pf) | {"mode": "开奥义(当前无人满奥)", "ougis": 0}
            mc_shots = int(pf["ougi_now_detail"].get("mc_shots") or 0)
            rei_fired = bool(pf["ougi_now_detail"].get("rei_fired"))
            if is_rei:
                other_dmg_ougis = max(0, ougis - mc_shots - (1 if rei_fired else 0))
                est_ougi_dmg = mc_shots * 11_000_000 + other_dmg_ougis * 6_800_000
            else:
                est_ougi_dmg = ougis * 7_800_000
            est_auto_sk = 118_000_000 if is_rei else 100_000_000
            est_drop_pct = 3.2 if is_rei else 2.8
            est_hits = 65 if is_rei else 60
            est_2m = 36 if is_rei else 30
            has_light_bar = "光" in (self.tengen_state.get("barriers") or [])
            est_db = 10 if (is_rei or pf["mc_double_strike"]) else 7
            safe_db = (6 if has_light_bar else 9) if (is_rei or pf["mc_double_strike"]) else (4 if has_light_bar else 6)
            est_ta = max(0, 4 - min(4, ougis))
            # 实包校准（#2 T19 4奥=+50%、T32/T35 2奥=+23%、5奥≈+60%）：0妈期/40%后按实测阶梯估算，避免高估成 20%/奥
            if is_rei or self.boss_hp_pct <= 40.0:
                _fc_tbl = (0, 10, 23, 36, 50, 60)
                est_fc_gain = _fc_tbl[ougis] if ougis < len(_fc_tbl) else min(100, 60 + (ougis - 5) * 10)
            else:
                est_fc_gain = min(100, ougis * 20)
            est_dispels = 1 if pf["oro_s1_active"] else 0
        else:
            ougis = 0
            est_ougi_dmg = 0
            if self.turn == 1 and not is_rei:
                est_auto_sk = 96_000_000 if pf.get("party_double_strike_cnt", 0) >= 3 else 48_000_000
            elif is_rei:
                est_auto_sk = 130_000_000
            elif pf.get("party_double_strike_cnt", 0) >= 3:
                est_auto_sk = 110_000_000
            else:
                est_auto_sk = 67_000_000
            est_drop_pct = 3.1 if is_rei else 2.0
            # 实测 33 场校准：主角持有时龙1 5T Buff (7980_1..7) 时，0妈期每回合多打 +0.45% HP、妮娅期 +0.27% HP
            if pf.get("mc_ascendance_active"):
                est_drop_pct = round(est_drop_pct + (0.45 if is_rei else 0.27), 2)
            est_hits = 95 if is_rei else 78
            est_2m = 40 if is_rei else 22
            # 基于来源 + 光障壁实测命中分布的动态弱体预算（180+ 回合校准）：
            # 主角每动 = 天元小精灵 6属防DOWN + 时龙1(3280)追发イアム 1攻DOWN；暗牛TA追发噴射水筒 +1
            # 无光障壁(含仅暗障壁)：mc2 p10=12~13 / med=14~15，p2>=3 min=14，mc1 p10=7~8
            # 光障壁(3218)在场：命中率明显下降，mc2 min=7 / med=11，mc1 p10=4
            mc_acts = 2 if pf["mc_double_strike"] else 1
            raw_db_attempts = mc_acts * (6 + (1 if pf["oro_s1_active"] else 0)) + 1
            has_light_bar = "光" in (self.tengen_state.get("barriers") or [])
            if has_light_bar:
                est_db = max(4, int(round(raw_db_attempts * 0.67)))
                safe_db = max(3, int(raw_db_attempts * 0.48))  # mc2(15)->7, mc1(8)->3~4
            else:
                est_db = max(6, raw_db_attempts - (1 if mc_acts >= 2 else 0))
                if pf.get("party_double_strike_cnt", 0) >= 3:
                    safe_db = max(10, raw_db_attempts - 1)  # 14
                elif mc_acts >= 2:
                    safe_db = max(10, raw_db_attempts - 3)  # 15->12 (仅暗障壁 p10=12, min=10)
                else:
                    safe_db = max(5, raw_db_attempts - 1)   # 8->7
            if pf.get("party_double_strike_cnt", 0) >= 3:
                est_ta = 7
            elif pf["mc_double_strike"] or not pf["nia_in_front"] or pf["nia_has_ta"]:
                est_ta = 4
            else:
                est_ta = 3
            est_fc_gain = 0
            est_dispels = (3 if pf["oro_s1_active"] else 1) if is_rei else (2 if pf["oro_s1_active"] else 0)

        # 2. 当前予兆能否解除判定
        clear_status = "无予兆"
        will_clear = True
        if not self.omen_text or self.omen_state == "ended":
            clear_status = "已解除/无予兆"
            will_clear = True
        elif cat == "hp":
            need = rem or 12
            will_clear = est_2m >= need
            clear_status = f"✓ 稳解(约{est_2m}≥{need})" if will_clear else f"⚠ 约{est_2m}/{need}"
        elif cat == "ct":
            clear_status = "✓ 稳解(远超2000w)"
            will_clear = True
        elif code == "OUGI_36HITS":
            need = rem or 36
            will_clear = est_hits >= need
            clear_status = f"✓ 稳解(约{est_hits}Hit)" if will_clear else f"⚠ 约{est_hits}/{need}Hit"
        elif code == "OUGI_4TA":
            need = rem or 4
            will_clear = est_ta >= need
            if will_clear:
                clear_status = f"✓ 稳解(约{est_ta}TA)"
            elif not ougi_on and pf["nia_in_front"] and not pf["nia_has_ta"]:
                clear_status = "✕ 妮娅缺必TA(约3TA)"
            else:
                clear_status = f"✕ 仅约{est_ta}/{need}TA"
        elif code == "OUGI_5SKILLS":
            need = rem or 5
            will_clear = False
            clear_status = f"需A前再按{need}技"
        elif code == "SKILL_10DB":
            need = rem or 10
            will_clear = safe_db >= need
            if will_clear:
                clear_status = f"✓ 稳解(保底{safe_db}/均{est_db}DB)"
            elif est_db >= need:
                clear_status = f"⚠ 障壁波动(保底{safe_db}/均{est_db}/{need}DB)"
            else:
                clear_status = f"✕ 仅约{safe_db}~{est_db}/{need}DB(需补弱体)"
        elif code == "SKILL_5OUGI":
            need = rem or 5
            will_clear = ougis >= need
            clear_status = f"✓ 稳解({ougis}奥)" if will_clear else f"✕ 仅{ougis}/{need}奥"
        elif code == "SKILL_FC":
            will_clear = False
            clear_status = "需A前交FC" if self.fc_gauge >= 100 else "✕ 无FC(硬吃)"
        elif cat == "trial40":
            need = rem or 18
            will_clear = (est_ta >= need) if not ougi_on else (ougis >= need)
            clear_status = f"✓ 本回合收尾" if will_clear else f"推进 -{est_ta}TA (剩约{max(0, need - est_ta)})"
        elif code == "POST40_40HIT":
            need = rem or 40
            will_clear = est_hits >= need
            clear_status = f"✓ 稳解(约{est_hits}Hit)" if will_clear else f"⚠ 约{est_hits}/{need}Hit"
        elif code == "POST40_2500W":
            clear_status = "✓ 稳解"
            will_clear = True
        elif code == "OMEN_DISPEL":
            need = rem or 3
            will_clear = est_dispels >= need
            clear_status = f"✓ 稳解(约{est_dispels}驱)" if will_clear else f"✕ 仅约{est_dispels}/{need}驱(需补驱散)"
        elif code == "FINAL_CA_2000W":
            will_clear = est_ougi_dmg >= 20_000_000
            clear_status = f"✓ 约{_fmt_w(est_ougi_dmg)}奥伤" if will_clear else f"✕ 仅{_fmt_w(est_ougi_dmg)}/2000w"
        elif code == "FINAL_SKILL_2000W":
            clear_status = "✓ 稳解"
            will_clear = True

        # 3. 预计压血与下回合予兆预测
        est_hp, hp_event = self._predict_hp_cross(self.boss_hp_pct, est_drop_pct)

        if self.boss_hp_pct <= 40.0:
            if hp_event:
                next_pred = hp_event
            elif cat == "trial40" and not will_clear:
                next_pred = "继续 18TA 试炼"
            elif self.boss_hp_pct <= 15.0:
                next_pred = "15% 顺序斩杀下一试炼"
            else:
                next_pred = "40%后随机满豆(40Hit/2500w/3驱)"
            return {
                "mode": "开奥义 A" if ougi_on else "关奥义 A",
                "ougis": ougis,
                "est_hp": est_hp,
                "hp_event": hp_event,
                "will_clear": will_clear,
                "clear_status": clear_status,
                "next_omen": next_pred,
                "grey_warning": False,
                "est_ougi_dmg": est_ougi_dmg,
                "est_skill_dmg": est_auto_sk,
                "est_auto_skill_dmg": est_auto_sk,
                "est_counter_skill_dmg": 0,
                "proj_ougi": self.y_ougi,
                "proj_skill": self.y_skill,
                "proj_ougi_rem": 0,
                "proj_skill_rem": 0,
                "est_fc_after": min(100, self.fc_gauge + est_fc_gain),
                "est_db": est_db,
                "safe_db": safe_db,
            }

        # 前 60% 精确 5000w 推演
        counter_add = 22_000_000 if (pf["chatra_counter_active"] and not will_clear and bool(self.omen_text)) else 0
        if self.omen_state == "ended":
            # 已在本回合 A 前解：本回合 Attack 伤害全部恢复计入！
            add_o = self.cur_ougi_after + est_ougi_dmg
            add_s = self.cur_skill_after + est_auto_sk + counter_add
        elif cat == "ougi":
            add_o = self.cur_ougi_after
            add_s = self.cur_skill_all + est_auto_sk + counter_add
        elif cat == "skill":
            add_o = self.cur_ougi_all + est_ougi_dmg
            add_s = self.cur_skill_after + counter_add
        else:
            add_o = self.cur_ougi_all + est_ougi_dmg
            add_s = self.cur_skill_all + est_auto_sk + counter_add

        proj_o = self.y_ougi + add_o
        proj_s = self.y_skill + add_s
        grey = bool(counter_add > 0 and cat == "skill" and 36_000_000 <= proj_s <= 58_000_000)

        # 确定下回合对应龙对的予兆名
        _, ougi_lbl, _, skill_lbl = _PAIR_OMENS.get(pair, ("", "奥义侧试炼", "", "技伤侧试炼"))
        if hp_event in ("90% 200万×9", "70% 200万×12", "50% 200万×15", "40% 锁血进场"):
            next_pred = hp_event
        else:
            phase_note = f"({hp_event}后)" if hp_event else ""
            if proj_o >= self.THRESH_50M:
                next_pred = f"{phase_note}{'新龙对奥义侧' if hp_event else ougi_lbl}"
            elif proj_s >= self.THRESH_50M:
                tag = "⚠灰区可能连发:" if grey else ""
                next_pred = f"{tag}{phase_note}{'新龙对技伤侧' if hp_event else skill_lbl}"
            else:
                next_pred = f"{phase_note}满豆 2000w"

        return {
            "mode": "开奥义 A" if ougi_on else "关奥义 A",
            "ougis": ougis,
            "est_hp": est_hp,
            "hp_event": hp_event,
            "will_clear": will_clear,
            "clear_status": clear_status,
            "next_omen": next_pred,
            "grey_warning": grey,
            "est_ougi_dmg": est_ougi_dmg,
            "est_skill_dmg": est_auto_sk + counter_add,
            "est_auto_skill_dmg": est_auto_sk,
            "est_counter_skill_dmg": counter_add,
            "proj_ougi": proj_o,
            "proj_skill": proj_s,
            "proj_ougi_rem": max(0, self.THRESH_50M - proj_o),
            "proj_skill_rem": max(0, self.THRESH_50M - proj_s),
            "est_fc_after": min(100, self.fc_gauge + est_fc_gain),
            "est_db": est_db,
            "safe_db": safe_db,
        }

    # ---------------- burst push & Boss damage / lethality forecast ----------------

    def _estimate_burst_push(self, pf: dict[str, Any], base_drop_pct: float) -> dict[str, Any]:
        """评估手头可用加速资源能否将 Boss 血量压过下一个会打断试炼循环的血线节点（90/80/70/60/50/40%）。"""
        cur = self.boss_hp_pct
        if cur <= 40.0:
            return {"can_push": False}

        # 确定下一个关键血线（90/70/50 血量特动优先，80/60/40 切阶段/进场）
        milestones: list[tuple[float, str]] = []
        if cur > 90.0 and 90 not in self.hp_triggers_seen:
            milestones.append((90.0, "90% 200万×9"))
        if cur > 80.0:
            milestones.append((80.0, "切80%龙对"))
        if cur > 70.0 and 70 not in self.hp_triggers_seen:
            milestones.append((70.0, "70% 200万×12"))
        if cur > 60.0:
            milestones.append((60.0, "切60%龙对"))
        if cur > 50.0 and 50 not in self.hp_triggers_seen:
            milestones.append((50.0, "50% 200万×15"))
        if cur > 40.0:
            milestones.append((40.0, "40% 锁血进场"))
        if not milestones:
            return {"can_push": False}

        target_hp, target_label = milestones[0]
        base_est = max(0.0, cur - base_drop_pct)
        if base_est <= target_hp:
            # 裸 A 本身就能压进去，无需额外冲线
            return {"can_push": False, "already_reaches": True, "target_label": target_label}

        gap = round(base_est - target_hp, 2)
        if gap > 5.5:
            return {"can_push": False}

        # 按性价比收集当前可用加速技能（数据来自 9 场实机统计，6000w = 1.0% HP）
        candidates: list[tuple[str, float]] = []
        if pf["ch_s1_ok"] and pf.get("ch_s1_has_steal_turn"):
            candidates.append(("暗牛1(偷跑)", 1.7))
        if pf["mc_s3_ok"] and pf["mc_crests"] >= 10:
            candidates.append(("主角3(刻印10再攻)", 1.5))
        elif pf["mc_s3_ok"]:
            candidates.append(("主角3(追击)", 0.6))
        if pf["mc_final_ok"]:
            candidates.append(("主角终极技", round(pf.get("mc_final_est_dmg", 84_000_000) / 60_000_000, 2)))
        if pf["mc_s1_blast_ok"]:
            candidates.append(("主角1", round(pf.get("mc_s1_est_dmg", 28_000_000) / 60_000_000, 2)))
        if (
            self.turn >= 6
            and self.summon_enable
            and pf["oro_summon_ok"]
            and not pf.get("mc_ascendance_active")
        ):
            # 实测校准：交时龙石+主角1(アセンダンス・ブルー5T)当回合 0妈期 +1.35% HP / 妮娅期(附再攻击) +2.05% HP，且后续 4T 持续 +0.45%/T
            oro_gain = 1.35 if pf["mc_double_strike"] else 2.05
            candidates.append(("召时龙+主角1(5T爆发)", oro_gain))
        if pf["ch_s2_ok"]:
            candidates.append(("暗牛2", 0.25))
        if pf["oro_s2_ok"]:
            candidates.append(("时龙2", 0.25))
        if pf["zosimos_cnt"] == 2 and (pf["mc_s1_ok"] or pf["mc_s3_ok"] or pf["mc_s2_ok"]):
            candidates.append(("触发暗书カイロクメタ", 0.5))
        if pf["mc_s2_ok"]:
            candidates.append(("主角2(10段红技)", 0.7))
        if pf["oro_ult_ready"]:
            candidates.append(("时龙3-2->主角(3动)", 1.8))

        chosen: list[str] = []
        acc_extra = 0.0
        for label, gain in candidates:
            chosen.append(label)
            acc_extra += gain
            if acc_extra >= gap:
                return {
                    "can_push": True,
                    "target_hp": target_hp,
                    "target_label": target_label,
                    "gap_pct": gap,
                    "extra_pct": round(acc_extra, 2),
                    "skills": chosen,
                }
        return {"can_push": False}

    def _forecast_boss_damage(
        self,
        pf: dict[str, Any],
        *,
        boss_has_hakuganshi: bool,
        aurora_bane_attack_danger: bool,
        in_active_trial40: bool,
        will_eat_super: bool,
    ) -> dict[str, Any]:
        """基于 9 场天元实机统计，按当前阶段/龙气/特动/光轮/援护估算各角色本回合预计承伤与阵亡风险。"""
        ts = self.tengen_state
        dragons: dict[str, int] = dict(ts.get("dragons") or {})
        crucible = int(ts.get("crucible_lv") or 0)
        halo = int(ts.get("halo_lv") or 0)
        pearls: list[str] = list(ts.get("pearls") or [])
        cat = self.omen_info["category"]
        code = self.omen_info["code"]
        ch3 = bool(pf["chatra_counter_active"])
        has_blk = bool(pf["mc_has_block"])
        no_atk_down = "1428" not in self.boss_debuffs

        threat_label = "普攻"
        est_p01 = 18_000
        est_p23 = 28_000
        is_unrevivable = False

        # 1. 40% 进场锁血特动 ヴィコロール・リベラティオ
        if 39.5 <= self.boss_hp_pct <= 40.5 and cat == "none" and not pearls and halo == 0:
            is_unrevivable = True
            plain_base = max(1, crucible) * 3000
            if boss_has_hakuganshi or pf["rei_s3_ok"]:
                threat_label = f"40%白字(坩{crucible})"
                if ch3:
                    est_p01 = plain_base * 2
                    est_p23 = 0
                else:
                    est_p01 = plain_base
                    est_p23 = plain_base
            else:
                threat_label = "40%进场特动(无白眼视)"
                est_p01 = plain_base * (2 if ch3 else 1) + 75_000
                est_p23 = (0 if ch3 else plain_base) + (20_000 if ch3 else 95_000)

        # 2. 40% 真玉试炼进行中（Boss 不攻击，回合末固定 1w 白字）
        elif in_active_trial40:
            threat_label = "真玉试炼1w白字"
            est_p01 = 10_000
            est_p23 = 10_000

        # 3. 40% 后 極光の禍(7674, +250%攻) 狂暴三连普攻
        elif aurora_bane_attack_danger:
            threat_label = "極光の禍(+250%攻)三连"
            est_p01 = 44_000 if has_blk else 58_000
            est_p23 = 120_000 if no_atk_down else 100_000

        # 4. 15%~0% 斩杀段（固定顺序试炼，与当前血量无关）
        elif self.boss_hp_pct <= 15.0:
            has_1010 = any(d.startswith("1010_") for d in self.boss_debuffs)
            if will_eat_super:
                f15_lbl = "15%锁血FC" if code == "SKILL_FC" else (self.omen_info["label"] or "特动")
                threat_label = f"15%后硬吃{f15_lbl}"
                est_p01 = 150_000
                est_p23 = 150_000
            else:
                threat_label = "15%后普攻"
                if has_1010:
                    est_p01 = 20_000 + halo * 300
                    est_p23 = 24_000 + halo * 400
                elif no_atk_down:
                    est_p01 = 26_000 + halo * 400
                    est_p23 = 34_000 + halo * 500
                else:
                    est_p01 = 23_000 + halo * 350
                    est_p23 = 29_000 + halo * 500
                if has_blk:
                    est_p01 = int(est_p01 * 0.85)

        # 5. 40%~15% 常规光轮阶段（按 43 场 32 样本实测校准：区分 1428 累攻 DOWN 与 1010 暗书降攻）
        elif self.boss_hp_pct < 40.0:
            has_1010 = any(d.startswith("1010_") for d in self.boss_debuffs)
            if will_eat_super:
                threat_label = f"40后硬吃{self.omen_info['label'] or '满豆'}"
                est_p01 = 55_000
                est_p23 = 85_000
            else:
                threat_label = f"光轮Lv{halo}普攻"
                est_p01 = 22_000 + halo * 1_600
                est_p23 = 0 if ch3 else (28_000 + halo * 1_400)
                if no_atk_down:
                    est_p01 += 5_000
                    if not ch3:
                        est_p23 += 9_000
                if has_1010:
                    est_p01 = int(est_p01 * 0.85)
                    est_p23 = int(est_p23 * 0.85)
                if has_blk:
                    est_p01 = int(est_p01 * 0.78)

        # 6. 前 60%（100%~40%）
        else:
            if will_eat_super:
                if code == "SKILL_5OUGI":
                    threat_label = "硬吃风5奥(36倍乱击)"
                    est_p01, est_p23 = (15_000, 5_000) if ch3 else (60_000, 105_000)
                elif code == "SKILL_FC":
                    has_kairokumeta_atk_down = any(d.startswith("1010_") for d in self.boss_debuffs)
                    if ch3:
                        threat_label = "硬吃土FC(暗牛3援护)"
                        est_p01, est_p23 = 22_000, 0
                    elif self.turn <= 2 and not has_kairokumeta_atk_down:
                        # 14 场实测：T2 省主3无暗书降攻裸吃天地激震，时龙 103k~139k（必触发渇望复活）
                        threat_label = "T2无降攻硬吃土FC(天地激震)"
                        est_p01, est_p23 = 48_000, 115_000
                    else:
                        threat_label = "硬吃土FC(天地激震)"
                        est_p01, est_p23 = 42_000, 85_000
                elif code == "SKILL_10DB":
                    threat_label = "硬吃暗10DB"
                    est_p01, est_p23 = (12_000, 0) if ch3 else (50_000, 92_000)
                elif cat == "hp":
                    threat_label = "硬吃血量特动"
                    est_p01, est_p23 = (80_000, 80_000) if ch3 else (120_000, 140_000)
                elif cat == "ct":
                    threat_label = "硬吃满豆无属性"
                    est_p01, est_p23 = 36_000, 36_000
                else:
                    threat_label = f"硬吃{self.omen_info['label'] or '特动'}"
                    est_p01, est_p23 = (18_000, 0) if ch3 else (45_000, 70_000)
            else:
                wind_lv = dragons.get("风", 0)
                dark_lv = dragons.get("暗", 0)
                light_lv = dragons.get("光", 0)
                if ch3:
                    threat_label = "暗牛3援护普攻"
                    est_p01 = 5_000
                    est_p23 = 0
                else:
                    threat_label = "前60%普攻"
                    if wind_lv >= 3:
                        threat_label = f"风龙气Lv{wind_lv}乱击"
                        est_p01 = 26_000
                        est_p23 = 43_000
                    else:
                        est_p01 = 18_000
                        est_p23 = 28_000
                    if dark_lv >= 2 or light_lv >= 3:
                        est_p01 += 4_000
                        est_p23 += 5_000
                    if has_blk:
                        est_p01 = int(est_p01 * 0.78)

        chars: list[dict[str, Any]] = []
        lethal_chars: list[dict[str, Any]] = []
        warn_chars: list[dict[str, Any]] = []

        for p in self.party:
            if not p.get("alive", True):
                continue
            cname = str(p.get("name") or "")
            # ティコ为 T1 进场献祭换妮娅角色，绝不触发致死误报
            if cname == "ティコ":
                continue
            hp = int(p.get("hp") or 0)
            pbuffs = set(p.get("buffs") or [])
            is_front = (p.get("pos") == 0 or cname == "シャトラ")
            est = est_p01 if is_front else est_p23
            # 妮娅在场有愛シイ人(6417)+90%减伤且属轴内正常献祭角色，不触发误报绿药预警
            # 注：14 场实测已证实 6417 并未对时龙提供可抵挡天地激震的额外 22% 折扣（坩埚 1 无视全属性减免）
            is_nia = (cname == "ニーア")
            if is_nia and pf["nia_has_ta"] and not in_active_trial40 and not is_unrevivable:
                est = int(est * 0.55)
            rem_hp = hp - est
            if is_nia:
                risk = "safe"
            elif est > 0 and (rem_hp <= 4_000 or hp <= int(est * 1.08)):
                risk = "lethal"
            elif est > 0 and rem_hp <= 15_000:
                risk = "warn"
            else:
                risk = "safe"

            entry = {
                "name": cname,
                "hp": hp,
                "hp_pct": int(p.get("hp_pct") or 0),
                "est_dmg": est,
                "rem_hp": rem_hp,
                "risk": risk,
            }
            chars.append(entry)
            if risk == "lethal":
                lethal_chars.append(entry)
            elif risk == "warn":
                warn_chars.append(entry)

        max_est = max((c["est_dmg"] for c in chars), default=0)
        return {
            "threat_label": threat_label,
            "est_p01": est_p01,
            "est_p23": est_p23,
            "max_est_dmg": max_est,
            "is_unrevivable": is_unrevivable,
            "chars": chars,
            "lethal_chars": lethal_chars,
            "warn_chars": warn_chars,
        }

    # ---------------- deterministic recommendation engine ----------------

    def compute_advice(self) -> dict[str, Any]:
        pf = self._inspect_party_flags()
        ts = self.tengen_state
        pair = ts.get("pair") or ""
        dragons: dict[str, int] = dict(ts.get("dragons") or {})
        crucible = int(ts.get("crucible_lv") or 0)
        halo = int(ts.get("halo_lv") or 0)
        activity = int(ts.get("halo_activity") or 0)
        pearls: list[str] = list(ts.get("pearls") or [])
        trial40_turns_left = int(ts.get("trial40_turns_left") or 0)
        has_aurora_bane = bool(ts.get("has_aurora_bane"))
        has_aurora_veil = bool(ts.get("has_aurora_veil"))
        boss_has_hakuganshi = any(d == "6802" or d.startswith("6802_") for d in self.boss_debuffs)

        what_off = self._simulate_branch(False, pf)
        what_on = self._simulate_branch(True, pf)

        warnings: list[str] = []
        tips: list[str] = []

        # ---- 全局高优先级预警 ----
        if self.boss_hp_pct <= 40.0 and halo > 0:
            if activity >= 5:
                plain_note = "主角/暗牛各吃 4w 白字(后排0伤)" if pf["chatra_counter_active"] else "全队吃 2w 白字"
                warnings.append(
                    f"🔴 光轮活性 {activity}/6！再按 1 技吃坩埚（{plain_note} + 当回合不可回复技封，光轮-1/活性清零；0妈1不计活性）"
                )
            elif activity == 4:
                warnings.append(f"🟡 光轮活性 {activity}/6，留好关键技能余量或挑安全回合主动吃坩埚降层")

        if self.boss_hp_pct > 40.0:
            proj_cruc = crucible + sum(dragons.values())
            if proj_cruc >= 13:
                warnings.append(f"🔴 坩埚红线警告：当前坩埚{crucible}+在场龙气{sum(dragons.values())}={proj_cruc}≥13（40%后Boss防UP无效！）")
            elif proj_cruc >= 10:
                warnings.append(f"🟡 坩埚注意：当前累计约 {proj_cruc} 层（目标压在 ≤12 层，优秀 ≤8 层）")
            if self.boss_hp_pct <= 44.5:
                need_hp = max(1, proj_cruc) * 3000 + 5000
                rei3_s = "已生效✓" if boss_has_hakuganshi else ("就绪✓" if pf["rei_s3_ok"] else f"CD:{pf['rei_s3_cd']}!")
                warnings.append(f"🟡 临近 40%：0妈3白眼视({rei3_s})，全队最低血需 > {_fmt_w(need_hp)} 抗无属性白字")
            if dragons.get("暗", 0) >= 2:
                warnings.append("🟡 暗龙气 ≥2：普攻易挂亡灵/强压，务必解 10DB 压低")
            if dragons.get("风", 0) >= 3:
                warnings.append(f"🟡 风龙气 Lv{dragons['风']}：Boss 已追加乱击，注意血线")

        if self.boss_hp_pct <= 40.0 and self.boss_hp_pct > 15.0:
            if self.boss_hp_pct <= 27.0 and self.fc_gauge < 100:
                warnings.append(f"🟡 临近 15% 锁血且 FC={self.fc_gauge}% 未满，尽快开奥义攒满 FC！")

        all_pairs = ("火风", "水土", "光暗")
        if len(self.seen_pairs) >= 2:
            rem_pairs = [p for p in all_pairs if p not in self.seen_pairs]
            route_label = "→".join((list(self.seen_pairs) + rem_pairs)[:3])
        elif len(self.seen_pairs) == 1:
            route_label = f"{self.seen_pairs[0]}开"
        else:
            route_label = ""
        unseen_pairs = [p for p in all_pairs if p not in self.seen_pairs]
        future_reserve = sum(1 if p == "光暗" else 3 for p in unseen_pairs) if self.boss_hp_pct > 40.0 else 0
        proj_40_crucible = (crucible + sum(dragons.values()) + future_reserve) if self.boss_hp_pct > 40.0 else crucible

        if self.ta_down_stacks and (self.omen_info["code"] == "OUGI_4TA" or self.omen_info["category"] == "trial40"):
            td_s = "、".join(f"{k}(-{v * 10}%)" for k, v in sorted(self.ta_down_stacks.items()))
            all_srcs: set[str] = set()
            for nm in self.ta_down_stacks:
                all_srcs.update(self.ta_down_sources.get(nm) or set())
            src_lbl = "/".join(sorted(all_srcs)) if all_srcs else "TA DOWN"
            max_td_stack = max(self.ta_down_stacks.values(), default=0)
            if self.omen_info["category"] == "trial40" and max_td_stack == 1 and not pf["nia_in_front"]:
                src_hint = "（非光龙残留；主/暗牛/时龙Lv2+常规满TA影响极小，叠至≥2层再留意）" if src_lbl == "40%真玉试炼随机弱体" else "（主/暗牛/时龙Lv2+常规满TA影响极小，叠至≥2层再留意）"
                tips.append(f"检测到{src_lbl} TA DOWN(6111) 1层(-10%)：{td_s}{src_hint}")
            else:
                warnings.append(f"🟡 检测到{src_lbl} TA DOWN(6111) 累积：{td_s}，注意补必TA或2动防断TA")

        # 暗书特色状态提示
        if self.is_dark_zosimos:
            if pf["rei_in_front"] and not pf["mc_double_strike"] and self.omen_info["code"] != "SKILL_5OUGI":
                warnings.append("🟡 0妈在场但主角无 2 动，记得补 0妈1(阿頼耶識->主角)")
            if pf["zosimos_cnt"] == 2:
                tips.append("暗书2/3：再按1个主角技能触发 カイロクメタIII (群伤+驱散+多DB)")
            if pf["mc_crests"] >= 10:
                tips.append("主角刻印10：大招/主角3再攻已就绪")
            if pf["oro_ult_ready"]:
                tips.append("时龙3变身就绪：3-1刷主角全技(可急救主角2双奥) / 3-2主角3动(勿对主角用3-3)")
            elif pf["oro_s3_casa_ok"] and self.turn >= 2:
                tips.append("时龙3(カーザ・トラクト)就绪：全队暗属性技-1CD+累攻防，好了就放")

        # ---- 核心回合动作决策 ----
        ougi_mode = "关奥义"
        headline = "关奥义平 A 推进"
        steps: list[str] = []
        reason = ""
        will_eat_super = False

        cat = self.omen_info["category"]
        code = self.omen_info["code"]
        rem = _parse_remaining_count(self.omen_text)
        ougi_d, ougi_lbl, skill_d, skill_lbl = _PAIR_OMENS.get(pair, ("", "", "", ""))
        in_active_trial40 = (cat == "trial40" and self.omen_state == "active")
        aurora_bane_attack_danger = (
            self.boss_hp_pct <= 40.0
            and has_aurora_bane
            and not in_active_trial40
            and trial40_turns_left == 0
        )
        proj_cruc_now = crucible + sum(dragons.values()) if self.boss_hp_pct > 40.0 else crucible
        base_drop_off = 3.1 if (pf["phase_unit"] == "rei" and pf["mc_double_strike"]) else 2.0
        burst_push = self._estimate_burst_push(pf, base_drop_off)

        # 分支 1：40% 进场锁血（HP == 40% 且无真玉试炼且未进光轮）
        if 39.5 <= self.boss_hp_pct <= 40.5 and cat == "none" and not pearls and halo == 0:
            need_hp = max(1, crucible) * 3000 + 5000
            ougi_mode = "关奥义"
            if boss_has_hakuganshi:
                headline = "进 40% 锁血：0妈3(白眼視) 已生效 ✓，直接关奥义 A 过场"
            else:
                headline = "进 40% 锁血：开 0妈3(白眼視) 过场"
                if pf["rei_s3_ok"]:
                    steps.append("0妈3(白眼視)")
                else:
                    warnings.append("🔴 0妈3 白眼视不在手！需全员 Guard/暗牛3 扛属性伤")
            if pf["chatra_counter_active"]:
                need_front_hp = max(1, crucible) * 6000 + 5000
                if pf["mc_chatra_min_hp"] < need_front_hp:
                    steps.append(f"暗牛3援护生效中：主角/暗牛血量需>{_fmt_w(need_front_hp)}")
                    warnings.append(
                        f"🔴 暗牛3援护代伤会吃双倍白字({_fmt_w(crucible * 6000)})，主角/暗牛当前最低 {_fmt_w(pf['mc_chatra_min_hp'])}，请先补血！"
                    )
            elif pf["min_hp"] < need_hp:
                steps.append(f"先补血至>{_fmt_w(need_hp)}(蓝药/路西法)")
                warnings.append(f"🔴 最低血 {_fmt_w(pf['min_hp'])} 不足抗 40% 白字({_fmt_w(need_hp)})，被打死不可复活！")
            steps.append("关奥义 A 进 40%")
            reason = (
                f"坩埚 Lv{crucible} → 40% 特动附加约 {_fmt_w(crucible * 3000)} 无属性白字"
                + ("（暗牛3援护时主角/暗牛代伤各吃双倍）" if pf["chatra_counter_active"] else "")
            )

        # 分支 2：40% 真玉试炼进行中（18TA / 18奥义，仅在 active 状态进入）
        elif in_active_trial40:
            ougi_mode = "关奥义"
            non_dark_pearls = [p for p in pearls if p != "暗"]
            # 仅当本场尚未使用过 000 黑翼强解且当前处于黑翼态时才提醒禁用黑翼
            if not self.triple_zero_used_black and pf["s000_black_available"]:
                if pf["s000_black_ready"]:
                    warnings.append("🟡 000 黑翼强解就绪：真玉试炼严禁按 000 黑翼（暗真玉将永久无法消除）")
                else:
                    warnings.append(f"🟡 000 黑翼尚未使用(CD:{pf['s000_recast']})：真玉试炼严禁使用黑翼强解")
            if len(pearls) == 6:
                tips.append("六龙真玉已出现：现在可以发码/开救援，等 5 分钟后非暗龙玉自动消失")
            need_ta = rem or 18
            if need_ta <= 4 and non_dark_pearls:
                headline = f"原地等待龙玉消失后再直接平 A 收尾（剩 {need_ta}TA，外玉余 {len(non_dark_pearls)} 颗）"
                steps = [
                    f"暂勿 A 出去，等待 {''.join(non_dark_pearls)} 龙玉 5 分钟消失",
                    "5 分钟后直接关奥义点 Attack 平 A 收尾（切勿在 A 前按暗牛1偷跑提前解试炼！）",
                ]
                reason = "平 A 解试炼当回合 Boss 不攻击，回合末可无伤消除 極光の禍(+250%攻)；A 前偷跑解试炼会立刻挨一轮 +250% 攻三连暴打！"
            elif need_ta <= 4:
                headline = f"外玉已清：直接关奥义平 A 收尾真玉试炼（剩 {need_ta}TA）"
                steps = [
                    "切勿在 A 前按暗牛1(偷跑)提前解试炼！",
                    "直接关奥义点 Attack 用平 A 收尾（本回合 Boss 不攻击，回合末无伤消除 極光の禍）",
                ]
                reason = "平 A 中解掉最后 TA 可跳过 Boss 攻击，避免顶着 極光の禍(+250%攻) 吃三连普攻秒 0妈"
            else:
                ta_turns_needed = (need_ta + 3) // 4
                spare_turns = trial40_turns_left - ta_turns_needed
                wait_one_turn_for_s2 = (
                    (not pf["mc_s2_ok"])
                    and (not pf["mc_ougi_active"])
                    and pf["mc_s2_cd"] == 1
                    and spare_turns >= 2
                )
                trial_ougi_fc_ready = (
                    self.fc_gauge < 100
                    and spare_turns >= 1
                    and what_on["ougis"] >= 2
                    and not wait_one_turn_for_s2
                )
                if trial_ougi_fc_ready:
                    ougi_mode = "开奥义"
                    est_o_cnt = what_on["ougis"] + (2 if (pf["mc_s2_ok"] and not pf["mc_ougi_active"]) else 0)
                    _fc_tbl = (0, 10, 23, 36, 50, 60)
                    est_gain = _fc_tbl[est_o_cnt] if est_o_cnt < len(_fc_tbl) else min(100, 60 + (est_o_cnt - 5) * 10)
                    est_fc_now = min(100, self.fc_gauge + est_gain)
                    headline = (
                        f"真玉试炼空闲回合开奥义垫 FC（{self.fc_gauge}%→约{est_fc_now}%，剩 {need_ta}TA / 余 {trial40_turns_left}T）"
                    )
                    if pf["mc_s2_ok"] and not pf["mc_ougi_active"]:
                        steps.append(f"主角2(バースト・リフレイン，配全队约{est_o_cnt}奥 +{est_gain}% FC)")
                    steps.append("开奥义 A（先垫高 FC 方便 40% 后轻松凑满 100%，后续仍有充裕回合刷完 18TA）")
                    reason = (
                        f"试炼期 Boss 不攻击且余 {trial40_turns_left}T（刷完 {need_ta}TA 仅需 {ta_turns_needed}T），"
                        "主角2 CD 不必硬等，趁机垫高 FC 减轻 40%~15% 攒 FC 压力"
                    )
                else:
                    headline = f"关奥义刷 TA 推进真玉试炼（剩 {need_ta}TA，余 {trial40_turns_left}T）"
                    if pf["ch_s1_ok"]:
                        steps.append("暗牛1(累计3次带偷跑+2TA，注意勿在剩≤2TA时A前偷跑解完)")
                    if pf["mc_s3_ok"] and pf["mc_crests"] >= 10:
                        steps.append("主角3(刻印10再攻)")
                    if pf["oro_ult_ready"] and trial40_turns_left <= 2 and need_ta > trial40_turns_left * 4:
                        steps.append("紧急：时龙3-2->主角(3动抢最后TA，平时留给40%后！)")
                    steps.append("关奥义 A")
                    reason = f"单回合预计推进 {what_off['clear_status']}"

        # 分支 2.5：试炼已结束（含 A 前偷跑提前解完 / 提前解完后等满 5 分钟）但 極光の禍(+250%攻) 尚未消除！
        elif aurora_bane_attack_danger and (self.omen_state != "active" or not self.omen_text or cat == "trial40"):
            ougi_mode = "关奥义"
            non_dark_pearls = [p for p in pearls if p != "暗"]
            warnings.append(
                "🔴 致命警告：極光の禍(+250%攻)尚未消除且 Boss 本回合将三连普攻（单人 8w~12w 极易秒杀 0妈/时龙）！極光の禍要到回合末才消失！"
            )
            if non_dark_pearls:
                headline = f"🔴 外玉未消且 極光の禍(+250%攻)在场：先等 {''.join(non_dark_pearls)} 龙玉消失，再全员 Guard 过回合！"
                steps = [
                    f"先原地等待 {''.join(non_dark_pearls)} 龙玉 5 分钟消失",
                    "消失后全员按 Guard 过完本回合（切勿裸接 +250% 攻三连普攻！）",
                ]
            else:
                headline = "🔴 试炼已A前解除但 極光の禍(+250%攻)未消：全员 Guard 保命过回合！"
                steps = [
                    "全员按 Guard 过完本回合（切勿裸接 +250% 攻三连普攻，0妈/时龙极易阵亡！）",
                ]
            if has_aurora_veil:
                steps.append("注意：極光の帳(3226)弱体无效仍在场，勿交 0妈3(白眼視) 会 MISS")
            if pf["min_hp"] < 80_000:
                steps.append("低血角色可先补血（绿药/蓝药/路西法）再 Guard")
            steps.append("本回合结束后 極光の禍/帳 自动消失，下回合恢复正常输出")
            reason = "A 前解除真玉试炼会立刻取消 Boss 无法攻击状态并清空 Boss 攻 DOWN，而 極光の禍(+250%攻) 要到回合末才消除"

        # 分支 3：15% 斩杀段（HP <= 15%，解除 15% 锁血后按固定回合顺序依次触发，与血量无关）
        elif self.boss_hp_pct <= 15.0:
            if code == "SKILL_FC":
                ougi_mode = "关奥义"
                next_hint = "下回合顺序1(2000w奥义)有 000 黑翼可直接强解！" if pf["s000_black_ready"] else "留主角2给下回合顺序1(2000w奥义)"
                if self.omen_state == "ended":
                    headline = "15% 锁血 FC 已解除 ✓：关奥义猛打推进！"
                    steps = [f"关奥义 A 全力压血（{next_hint}）"]
                else:
                    if self.fc_gauge >= 100:
                        headline = "15% 锁血/顺序5 FC：立刻交 FC 解除！"
                        steps = ["交 FC", f"关奥义 A（{next_hint}）"]
                    elif pf["s000_black_ready"]:
                        headline = f"15% 锁血缺 FC({self.fc_gauge}%)：立刻召 000 黑翼强解保命！"
                        steps = ["召 000(黑翼强解跳过15%锁血FC)", "关奥义 A（下回合顺序1 2000w奥义用主角2+开奥义解）"]
                    else:
                        headline = "15% 锁血/顺序5 FC：缺 FC 无法解！"
                        will_eat_super = True
                        steps = ["🔴 无 FC 且无 000 黑翼！全员 Guard/暗牛3 硬扛", f"关奥义 A（{next_hint}）"]
                reason = "15% 锁血解除后进入固定顺序试炼：2000w奥义 → 2000w技伤 → 10弱体 → 200w×10 → FC → 强制全灭"
            elif code == "FINAL_CA_2000W":
                if self.omen_state == "ended":
                    ougi_mode = "关奥义"
                    headline = "15%后·顺序1(2000万奥义)已解除：关奥义猛打推进！"
                    steps = ["关奥义 A 全力压血"]
                    reason = "下回合固定为顺序2(2000万技伤)"
                elif pf["s000_black_ready"]:
                    ougi_mode = "关奥义"
                    headline = "15%后·顺序1(2000万奥义)：直接交 000 黑翼强解跳过！"
                    steps = ["召 000(黑翼强解直接跳过 2000w奥义)", "关奥义 A（主角2留作输出，丝滑进下回合顺序2 2000w技伤）"]
                    reason = "000 黑翼一键跳过 2000w 奥义，省奥义且 0 强压风险"
                else:
                    ougi_mode = "开奥义"
                    headline = "15%后·顺序1(2000万奥义)：主角2 + 开奥义稳解"
                    if pf["mc_ougi_active"]:
                        steps.append("主角2已生效（双奥就绪）")
                    elif pf["mc_s2_ok"]:
                        steps.append("主角2(バースト・リフレイン)")
                    elif pf["mc_ult_ok"]:
                        steps.append("主角4(刷新主角2) → 主角2")
                    elif pf["oro_ult_ready"]:
                        steps.append("时龙3-1->主角(刷新主角2，只按主角2，其余刷新技留后回合) → 主角2")
                    else:
                        will_eat_super = True
                        warnings.append("🔴 主角2 CD 且无 000 黑翼/时龙3-1：评估 0妈3(白眼視) 硬吃（吃 6T 不可回复强压）")
                    steps.append("开奥义 A（实测 4 奥约 2500w 稳解）")
                    reason = "不解会吃 60 倍水 + 6T 不可回复强压"
            elif code == "FINAL_SKILL_2000W":
                ougi_mode = "关奥义"
                headline = "15%后·顺序2(2000万技伤)：关奥义猛打白送"
                steps = ["可交时龙3-2→主角(+0妈1转时龙)或主力技冲刺", "关奥义 A（自动技轻松超 3000w）"]
                reason = "固定顺序第2试炼白送，全力压血抢斩杀"
            elif code == "SKILL_10DB":
                ougi_mode = "关奥义"
                headline = "15%后·顺序3(10弱体)：主角2动关奥义白送"
                steps = ["可交时龙3-2/主角3/红技斩杀", "关奥义 A（预计 12~15 DB）"]
                reason = "固定顺序第3试炼，不解会吃 6T 召唤不可"
            elif cat == "hp":
                ougi_mode = "关奥义"
                headline = "15%后·顺序4(200万×10)：全交资源斩杀收尾！"
                steps = ["全红技/召唤倾泻", "关奥义 A 击杀"]
                reason = "固定顺序第4试炼，下回合为顺序5 FC 与强制全灭"
            else:
                ougi_mode = "关奥义"
                headline = "15% 斩杀段：全力输出"
                steps = ["关奥义 A"]

        # 分支 4：40%~15% 常规循环
        elif self.boss_hp_pct < 40.0:
            need_fc = self.boss_hp_pct <= 27.0 and self.fc_gauge < 100
            non_dark_pearls = [p for p in pearls if p != "暗"]
            if aurora_bane_attack_danger:
                warnings.append(
                    "🔴 致命警告：極光の禍(+250%攻)未消且 Boss 本回合将三连普攻（单人 8w~12w 极易秒杀 0妈/时龙）！务必让 0妈/时龙 Guard 或拉满血！"
                )
            if code == "OMEN_DISPEL":
                ougi_mode = "关奥义"
                if what_off["will_clear"]:
                    headline = "40后 3驱散：时龙1在线，关奥义平 A 稳解"
                    steps = ["确认主角2动+时龙1在线", "关奥义 A（预计 3+ 驱散）"]
                else:
                    headline = "40后 3驱散：时龙1断档，补技能驱散！"
                    if pf["oro_s1_ok"]:
                        steps.append("时龙1(补TA驱散)")
                    if pf["ch_s2_ok"]:
                        steps.append("暗牛2(+1驱)")
                    if pf["oro_s2_ok"]:
                        steps.append("时龙2(+1驱)")
                    if pf["mc_s2_ok"]:
                        steps.append("主角2(+3驱)")
                    steps.append("关奥义 A")
                if aurora_bane_attack_danger:
                    headline = f"🔴 顶着極光の禍(+250%攻)解 3驱散：0妈务必 Guard，时龙拉满血！"
                    steps.insert(0, "0妈按 Guard 防三连秒杀（极光之账在场勿交0妈3）")
                    if non_dark_pearls:
                        steps.insert(0, f"先等 {''.join(non_dark_pearls)} 龙玉 5 分钟消失再行动")
                reason = "不解吃 2T 窒息+腐败 且 FC -30%"
            elif need_fc and what_on["will_clear"] and (what_on["ougis"] >= 1 or (pf["mc_s2_ok"] and self.boss_hp_pct <= 22.0)):
                ougi_mode = "开奥义"
                headline = f"临近 15% 攒 FC（当前 {self.fc_gauge}%）：开奥义解予兆顺便充 FC"
                steps = ["主角2 + 开奥义 A（补满100% FC）" if (what_on["ougis"] == 0 and pf["mc_s2_ok"]) else "开奥义 A（目标进 15% 前 FC=100%）"]
                reason = f"开奥义后预计 FC 涨至 {what_on['est_fc_after']}%"
            else:
                ougi_mode = "关奥义"
                headline = f"{self.omen_info['label'] or '40%~15% 常规'}：关奥义平 A 白送"
                steps = ["无特动回合可点到活性3/6留空位，5/6安全时主动吃坩埚降层，关奥义 A"]
                if aurora_bane_attack_danger:
                    lbl = self.omen_info["label"] or "本回合"
                    headline = f"🔴 顶着極光の禍(+250%攻)过 {lbl}：时龙与 0妈 务必按 Guard 保命！"
                    steps = []
                    if non_dark_pearls:
                        steps.append(f"先原地等待 {''.join(non_dark_pearls)} 龙玉 5 分钟消失后再行动")
                    steps.append("主角+暗牛关奥义平 A 解予兆，时龙与 0妈 务必按 Guard（防 +250% 攻三连秒杀！）")
                    if has_aurora_veil:
                        steps.append("注意：極光の帳(3226)弱体无效在场，勿交 0妈3(白眼視) 会 MISS")
                reason = what_off["clear_status"]

        # 分支 5：前 60%（100%~40%）核心策略
        else:
            next_phase_hp = 80.0 if 80.0 < self.boss_hp_pct <= 89.0 else (60.0 if 60.0 < self.boss_hp_pct <= 69.0 else (40.0 if 40.0 < self.boss_hp_pct <= 49.0 else 0.0))
            dist_to_phase = round(self.boss_hp_pct - next_phase_hp, 2) if next_phase_hp > 0 else 99.0
            near_phase_cross = (
                (next_phase_hp > 0 and dist_to_phase <= 6.0)
                or what_off["hp_event"] in ("切80%龙对", "切60%龙对", "40% 锁血进场")
                or (bool(burst_push.get("can_push")) and burst_push.get("target_label") in ("切80%龙对", "切60%龙对", "40% 锁血进场"))
            )
            if self.turn == 1 and cat == "none":
                ougi_mode = "关奥义"
                pair_hint = {
                    "火风": "三开局统一暖机：开暗牛3保前2T后排0伤（若T2受击不足则召萨列尔补满5C稳解风5奥义 + 90% FC，省主3）",
                    "水土": "三开局统一暖机：开暗牛3保T2天地激震时龙0伤留渇望复活（因T1无受击涨奥，T2召萨列尔补满5C攒90% FC，省主3给T4/T5水4TA）",
                    "光暗": "三开局统一暖机：开暗牛3保前2T后排0伤 → T2按主3破10DB(关奥义8TA满槽) → T3满豆按主2双奥固定开奥义直满100% FC + 000白翼12羽",
                }.get(pair, "T1 黄金轴暖机")
                headline = f"T1 黄金轴暖机（{pair or '前60%'}）"
                t1_checklist = [
                    ("主角1(变身)", ("アセンダンス",)),
                    ("暗牛1", ("三思九丑",)),
                    ("时龙1", ("ミスティカ",)),
                    ("妮娅2(→时龙)", ("愛シイ人",)),
                    ("妮娅3(→时龙)", ("終焉ノ愛",)),
                    ("妮娅4", ("永久ノ誓イ",)),
                    ("主角1(エーテルブラスト)", ("エーテルブラスト",)),
                    ("召 哈迪斯(ルール・オブ・ディシス＋)", ("ルール・オブ・ディシス", "ハデス", "ローズパレス")),
                    ("暗牛3(猛夢丑)", ("猛夢丑",)),
                    ("时龙3(カーザ・トラクト)", ("カーザ",)),
                ]
                cast_blob = " ".join(self.turn_cast_abilities)
                rem_t1 = [
                    lbl
                    for lbl, kws in t1_checklist
                    if not any(kw in cast_blob for kw in kws)
                ]
                if rem_t1:
                    steps = [" → ".join(rem_t1), "关奥义 A（T1 勿按主3；开暗牛3保T1~T2后排0伤留时龙渇望复活）"]
                else:
                    steps = ["T1 黄金轴技能已按齐 ✓ → 直接关奥义 A"]
                reason = pair_hint

            elif cat == "hp":
                # 90/70/50% 血量特动：绝对必解，且两侧 5000w 不暂停！
                ougi_lv = dragons.get(ougi_d, 0)
                has_ready_ougi = what_on["ougis"] > 0
                need_feathers_hp = (not pf["s000_unlocked"]) and pf["white_feathers"] < 12
                can_s2_ougi = (not has_ready_ougi) and pf["mc_s2_ok"] and (
                    (what_on["proj_ougi"] + 15_000_000) >= self.THRESH_50M
                    or self.fc_gauge <= 80
                    or need_feathers_hp
                )
                # 光暗段光龙气 ≤1 时无需专门开奥义骗光5技能（若 FC 已高或水土已过，且不缺 000 羽毛则关奥义平 A 更省心）
                ld_low_light_skip = (
                    pair == "光暗"
                    and ougi_lv <= 1
                    and not (need_feathers_hp and (pf["mc_s2_ok"] or pf["mc_ougi_active"]))
                    and (self.fc_gauge >= 80 or ("水土" in self.seen_pairs and self.fc_gauge >= 50))
                )
                want_ougi = (
                    not ld_low_light_skip
                    and (has_ready_ougi or can_s2_ougi)
                    and (self.fc_gauge < 100 or ougi_lv >= 2 or (need_feathers_hp and pf["mc_s2_ok"]))
                    and what_on["will_clear"]
                    and (what_on["proj_ougi"] >= self.THRESH_50M or can_s2_ougi or self.fc_gauge < 100)
                )
                if want_ougi:
                    ougi_mode = "开奥义"
                    bait_suffix = f" / 骗 {ougi_lbl}" if (ougi_lv >= 2 or pair != "光暗") else ""
                    if pf["s000_white_ready"]:
                        steps.append("召 000(白翼固定解首个200万×N并解锁黑翼，补5段≥200w)")
                    if has_ready_ougi:
                        headline = f"必解 {self.omen_info['label']} + 顺手开奥义攒 FC{bait_suffix}"
                        if pf["mc_s2_ok"] and (pf["ougi_ready_now"] < 4 or need_feathers_hp):
                            steps.append("可选 主角2(补双奥 + 叠 000 白翼羽)" if need_feathers_hp else "可选 主角2(补双奥)")
                    else:
                        headline = f"必解 {self.omen_info['label']} + 开主角2双奥攒 FC{bait_suffix}"
                        steps.append("主角2(バースト・リフレイン，当前队友无满奥)")
                    steps.append(f"开奥义 A → 预计下回合：{what_on['next_omen']}")
                    reason = f"血量特动两侧照常累积，顺手开奥义可攒 FC 至 {what_on['est_fc_after']}% 并压低 {ougi_d} 龙气(Lv{ougi_lv})"
                else:
                    ougi_mode = "关奥义"
                    headline = f"必解 {self.omen_info['label']}：{'召 000(白翼) + 关奥义平 A 稳解' if pf['s000_white_ready'] else '关奥义平 A 稳解'}"
                    steps = []
                    if pf["s000_white_ready"]:
                        steps.append("召 000(白翼固定解首个200万×N并解锁黑翼，补5段≥200w)")
                    steps.append(f"关奥义 A（{what_off['clear_status']}）→ 预计下回合：{what_off['next_omen']}")
                    reason = "光龙气仅 Lv1 无需无谓开奥义骗 5 技能，关奥义稳解并双龙气各 -1" if ld_low_light_skip else "血量特动不解会挂永续脆性+双龙气各+2，平 A 稳解并双龙气各 -1"

            elif code == "SKILL_FC":
                earth_lv = dragons.get("土", 0)
                # 水土临近切阶段(80/60/40%)窗口检测：土Lv1（或差一点满FC）+ 下回合确定满FC + 暗牛3就绪/已开 → 主动开暗牛3反击炮钓鱼连发土FC 压线清零！
                min_dist = 3.5 if next_phase_hp == 40.0 else 2.2
                next_turn_fc_guaranteed = (
                    self.fc_gauge >= 100
                    or (self.fc_gauge >= 80 and what_on["ougis"] >= 1 and what_on["est_fc_after"] >= 100)
                )
                can_bait_next_fc = (
                    pair == "水土"
                    and self.omen_state == "active"
                    and min_dist <= dist_to_phase <= 7.0
                    and (earth_lv <= 1 or self.fc_gauge < 100)
                    and next_turn_fc_guaranteed
                    and (pf["ch_s3_ok"] or pf["chatra_counter_active"])
                )
                will_cross_phase_now = (
                    what_off["hp_event"] in ("切80%龙对", "切60%龙对", "40% 锁血进场")
                    or what_on["hp_event"] in ("切80%龙对", "切60%龙对", "40% 锁血进场")
                    or (next_phase_hp > 0 and dist_to_phase <= 4.5)
                )
                if self.omen_state == "ended":
                    # 已经在本回合交过 FC 前解！
                    if burst_push.get("can_push") and "土FC" in what_off["next_omen"]:
                        ougi_mode = "关奥义"
                        headline = f"FC 已前解 · 加速冲线压进 {burst_push['target_label']}（防连出土FC）！"
                        steps = [
                            f"补 {' + '.join(burst_push['skills'])}（额外压血 ~{burst_push['extra_pct']}%，抹平 {burst_push['gap_pct']}% 差额）",
                            f"关奥义 A 直接进 {burst_push['target_label']}",
                        ]
                        reason = "利用手头加速资源直接跨过血线节点，避免关奥义打不进下阶段又连发土FC"
                    elif what_on["proj_ougi"] >= self.THRESH_50M or self.fc_gauge < 100:
                        ougi_mode = "开奥义"
                        headline = "FC 已前解：建议开奥义补 FC + 骗出白送 水4TA（防下回合连发土FC）"
                        steps = [f"开奥义 A → 预计下回合：{what_on['next_omen']}，FC 回充至 {what_on['est_fc_after']}%"]
                        reason = "FC 前解后同回合技伤会立刻重新累积；开奥义可把下回合顶成白送 水4TA"
                    else:
                        ougi_mode = "关奥义"
                        headline = "FC 已前解：关奥义平 A"
                        steps = [f"关奥义 A → 预计下回合：{what_off['next_omen']}"]
                elif self.fc_gauge >= 100 and (
                    earth_lv >= 2
                    or (will_cross_phase_now and not can_bait_next_fc)
                ):
                    ougi_mode = "开奥义" if pf["ougi_ready_now"] >= 2 else "关奥义"
                    if earth_lv <= 1:
                        headline = f"换阶段前土FC（土Lv{earth_lv} + 满FC）：立刻交 FC 清零过阶段（防硬吃徒增 +2 永久坩埚）！"
                    else:
                        headline = f"土龙气 Lv{earth_lv} + 满 FC：立刻交 FC 前解！"
                    steps = ["交 FC 前解（土龙气 -3）"]
                    if burst_push.get("can_push"):
                        steps.append(f"也可补 {' + '.join(burst_push['skills'])} 关奥义直接冲进 {burst_push['target_label']}")
                    if pf["ougi_ready_now"] >= 2 or pf["mc_s2_ok"]:
                        steps.append("前解后开奥义 A（补回 FC + 骗下回合白送 水4TA 避免连发土FC）")
                    else:
                        steps.append("前解后关奥义 A（注意下回合大概率连出土FC）")
                    reason = "吃满 -3 土龙气，并用奥义或加速冲线卡掉连续土FC"
                elif can_bait_next_fc:
                    will_eat_super = True
                    need_ougi_for_fc = self.fc_gauge < 100
                    ougi_mode = "开奥义" if need_ougi_for_fc else "关奥义"
                    ch3_prefix = "暗牛3已开 ✓：" if pf["chatra_counter_active"] else "开暗牛3(猛夢丑)援护硬吃 + "
                    if need_ougi_for_fc:
                        headline = f"土Lv{earth_lv} 临近切{int(next_phase_hp)}%：{ch3_prefix}开奥义补满 FC，钓鱼下回合连发土FC 一刀清零！"
                        steps = []
                        if not pf["chatra_counter_active"]:
                            steps.append("暗牛3(猛夢丑，后排0伤 + 反击炮约 2200w 顶爆技伤槽)")
                        steps.append(f"开奥义 A（FC {self.fc_gauge}%→{what_on['est_fc_after']}%，稳保下回合满 FC）")
                        steps.append(f"下回合在切 {int(next_phase_hp)}% 前立刻交 FC 前解清零土龙气！")
                    else:
                        headline = f"土Lv{earth_lv} + 满FC 临近切{int(next_phase_hp)}%：{ch3_prefix}用反击炮钓鱼下回合连发土FC 压线清零！"
                        steps = []
                        if not pf["chatra_counter_active"]:
                            steps.append("暗牛3(猛夢丑，后排0伤 + 反击炮约 2200w 顶爆技伤槽)")
                        steps.append(f"关奥义 A（省下 FC，下回合土 Lv2~3 连出土FC 时一刀 -3 清零，避免切 {int(next_phase_hp)}% 带走残留龙气）")
                    if next_phase_hp == 40.0:
                        tips.append("注意暗牛3援护持续 2T：若下回合直接进 40%，主角/暗牛需留足双倍白字血量")
                    reason = f"距切 {int(next_phase_hp)}% 仅余 {dist_to_phase}%：若全员 Guard 下回合易转满豆直接压穿阶段；主动开暗牛3既保后排满血，又能靠反击炮抢在切阶段前连发土FC 清零"
                elif self.fc_gauge >= 100 and earth_lv <= 1:
                    will_eat_super = True
                    ougi_mode = "关奥义"
                    headline = "首次土FC（土龙气仅 Lv1）：可放掉省 FC，留到 Lv2~3 再 -3 清零"
                    if what_off["hp_event"] in ("90% 200万×9", "70% 200万×12", "50% 200万×15", "切80%龙对", "切60%龙对", "40% 锁血进场"):
                        steps = [f"本回合直 A 可压进 {what_off['hp_event']}（0妈/时龙可单独 Guard 防天地激震8~9w炸残）"]
                        reason = "1层解浪费2层减益，且直A踩节点不连发；单独Guard后排可省绿药"
                    elif burst_push.get("can_push"):
                        steps = [
                            f"⚡ 可补 {' + '.join(burst_push['skills'])} 加速压进 {burst_push['target_label']}（差 {burst_push['gap_pct']}%），避免再吃土FC",
                            "注意裸吃天地激震后排约吃 8~9w：建议 0妈/时龙 Guard 或先保血线",
                        ]
                        reason = "靠现有资源直接快进到下一血线节点，避免拖回合再吃试炼"
                    else:
                        steps = ["推荐全员 Guard 硬吃（或仅 0妈/时龙 Guard；勿开暗牛3防2200w反击炮连发）"]
                        reason = "土龙气 1 层解亏 2 层；全员 Guard 吃完下回合稳转满豆 2000w(-1龙气)"
                else:
                    # 无 FC：水土开 T2 黄金轴优先检测（满奥直开 5C，缺奥义则召萨列尔补满 5C！）
                    t2_we_ready_now = (
                        self.turn == 2
                        and self.is_dark_zosimos
                        and self.fc_gauge < 100
                        and pf["ougi_ready_now"] >= 5
                    )
                    t2_we_with_sariel = (
                        self.turn == 2
                        and self.is_dark_zosimos
                        and self.fc_gauge < 100
                        and not t2_we_ready_now
                        and pf["sariel_ok"]
                        and pf["ougi_with_sariel_now_detail"]["total"] >= 5
                    )
                    # 激进 000 黑翼策略：吃 1 强解 2（土Lv≥2 临近切阶段 或 土Lv≥3 或 坩埚≥10）直接 -3 清零并压进下阶段！
                    need_black_urgent = pf["s000_black_ready"] and (
                        proj_cruc_now >= 10
                        or earth_lv >= 3
                        or (earth_lv >= 2 and near_phase_cross)
                    )
                    if t2_we_ready_now or t2_we_with_sariel:
                        will_eat_super = True
                        ougi_mode = "开奥义"
                        survive_tag = "暗牛3援护在线，后排0伤" if pf["chatra_counter_active"] else "时龙将吃渇望复活"
                        if t2_we_with_sariel:
                            headline = f"T2 水土黄金轴：召萨列尔补满奥义 + 省主3开 5C 攒 90% FC（{survive_tag}）"
                            steps = [
                                "召 萨列尔(+30%奥) → 不按主3(留给 T4/T5 稳解水4TA)，直接开奥义 A 拿 5C → FC 0→90%",
                                "实测 T2 无暗书降攻裸吃天地激震约 10~14w，时龙会消耗渇望复活（保留因果Lv2与满血被动，会掉3280驱散）" if not pf["chatra_counter_active"] else "暗牛3援护已在线，后排0伤稳接天地激震（保留时龙渇望复活）",
                            ]
                        else:
                            headline = f"T2 水土黄金轴：省主3直接开奥义 5C 攒 90% FC（{survive_tag}）"
                            steps = [
                                f"无需按主3(留给 T4/T5 水4TA)也无需召萨列尔：链式实算 {pf['ougi_now_detail']['summary']} = 5C（后排虽未满100%也会靠前位传能自然凑满），直接开奥义 A → FC 0→90%",
                                "实测 T2 无暗书降攻裸吃天地激震约 10~14w，时龙会消耗渇望复活（保留因果Lv2与满血被动，会掉3280驱散）" if not pf["chatra_counter_active"] else "暗牛3援护已在线，后排0伤稳接天地激震（保留时龙渇望复活）",
                            ]
                        reason = "T2 拿 90% FC + T3 主2补满 100% FC；省下的主3稳兜后续水4TA（若开暗牛3后T3灰区连出土FC，时龙可单人Guard保渇望）"
                    elif need_black_urgent:
                        ougi_mode = "关奥义"
                        phase_tag = f"压进 {int(next_phase_hp)}%" if near_phase_cross and next_phase_hp > 0 else "吃满 -3 土龙气"
                        headline = f"无 FC + 土Lv{earth_lv}：交 000 黑翼强解（{phase_tag}，不浪费 -3！）"
                        steps = ["召 000(黑翼强解，土龙气 -3 且免吃天地激震)"]
                        if burst_push.get("can_push"):
                            steps.append(f"补 {' + '.join(burst_push['skills'])} 关奥义 A 直接压进 {burst_push['target_label']} 带 0 龙气切阶段")
                        else:
                            steps.append("关奥义 A 高速推进（15% 后 12% 2000w奥义留 主角2+开奥义 即可稳解）")
                        reason = f"土龙气已达 Lv{earth_lv}，交黑翼强解不浪费 -3 且可高速压进下阶段，省下 3~4 层永久坩埚"
                    elif what_off["hp_event"] in ("90% 200万×9", "70% 200万×12", "50% 200万×15", "切80%龙对", "切60%龙对", "40% 锁血进场"):
                        will_eat_super = True
                        ougi_mode = "关奥义"
                        headline = f"无 FC 硬吃：本回合直 A 踩 {what_off['hp_event']} 快进！"
                        steps = ["0妈/时龙可单独 Guard 防天地激震（裸吃 ~9w），主角+暗牛关奥义 A 压线"]
                        reason = "血量特动/切阶段直接打断土FC循环"
                    elif burst_push.get("can_push"):
                        will_eat_super = True
                        ougi_mode = "关奥义"
                        headline = f"无 FC · 加速冲线压进 {burst_push['target_label']}（免再吃土FC）！"
                        steps = [
                            f"补 {' + '.join(burst_push['skills'])}（额外压血 ~{burst_push['extra_pct']}%）直接压进 {burst_push['target_label']}",
                            "硬吃天地激震注意保命（0妈/时龙 Guard 或开暗牛3抗伤）",
                        ]
                        reason = "裸 A 差一点压不进下阶段会连吃试炼，用手头加速直接快进"
                    else:
                        will_eat_super = True
                        ougi_mode = "关奥义"
                        headline = "无 FC 硬吃土FC：建议全员 Guard（勿开暗牛3防反击连发）"
                        steps = ["全员 Guard 硬吃（无反击炮 → 下回合稳回满豆 2000w）"]
                        if pf["chatra_counter_active"]:
                            warnings.append("🟡 暗牛3反击炮当前在线：吃完预计打 ~2200w 反击技伤，下回合灰区可能连发土FC！")
                        reason = "避免暗牛 3 反击炮把技伤槽再次顶爆造成连吃土FC"
                    if pf["s000_black_ready"] and not need_black_urgent:
                        if earth_lv <= 1:
                            tips.append("手上有 000 黑翼：土龙气仅 Lv1 先硬吃不浪费 -3，留到下轮土 Lv2~3 再交黑翼强解一刀清零压进下阶段！")
                        else:
                            tips.append("手上有 000 黑翼：可激进强解清龙气，或保留给 15% 后 12% 2000w 奥义")

            elif code == "SKILL_5OUGI":
                wind_lv = dragons.get("风", 0)
                d_now = pf["ougi_now_detail"]
                d_unlink_now = pf["ougi_unlink_now_detail"]
                d_pot = pf["ougi_potential_detail"]
                d_ref = pf["ougi_with_refresh_detail"]
                d_sar = pf["ougi_with_sariel_detail"]
                d_had = pf["ougi_with_hades_detail"]
                d_sar_now = pf["ougi_with_sariel_now_detail"]
                can_ref = bool(pf["can_refresh_mc_s2"])
                ref_label = "主角4(エーテル・ゼノグロシア)" if pf["mc_ult_ok"] else "时龙3-1(サピエンティア)->主角"
                use_black_5ougi = pf["s000_black_ready"] and (
                    proj_cruc_now >= 10
                    or wind_lv >= 2
                    or (wind_lv >= 1 and near_phase_cross)
                )

                def _warn_unlink_rei(detail: dict[str, Any], *, mc_ready_now: bool = False) -> None:
                    if not pf["rei_linked"]:
                        return
                    rei_ca_s = f"{detail['rei_eff_ca']}%" if detail.get("rei_eff_ca") is not None else "≥100%"
                    if mc_ready_now:
                        warnings.append(
                            f"🔴 5奥义提醒：主角双奥已挂✓，但 0妈仍绑定主角（当前仅 {d_now['total']}/5 奥）！务必先关 0妈1(阿頼耶識)，0妈链式充能至 {rei_ca_s} 凑齐 {detail['total']}/5 奥！"
                        )
                    else:
                        warnings.append(
                            f"🔴 5奥义提醒：0妈当前绑定主角无法放奥义！务必先关 0妈1(阿頼耶識)（解绑后链式充能 0妈可达 {rei_ca_s}，凑齐 {detail['total']}/5 奥）"
                        )

                can_reach_5 = (
                    d_now["total"] >= 5
                    or d_unlink_now["total"] >= 5
                    or d_pot["total"] >= 5
                    or (pf["sariel_ok"] and d_sar_now["total"] >= 5)
                    or (can_ref and d_ref["total"] >= 5)
                    or (pf["sariel_ok"] and d_sar["total"] >= 5)
                    or (pf["hades_ok"] and d_had["total"] >= 5)
                )
                will_cross_phase_now = (
                    what_off["hp_event"] in ("切80%龙对", "切60%龙对", "40% 锁血进场")
                    or what_on["hp_event"] in ("切80%龙对", "切60%龙对", "40% 锁血进场")
                    or (next_phase_hp > 0 and dist_to_phase <= 4.5)
                )
                # 与土FC统一标准：段中首次风5奥义(wind_lv<=1 且离换阶段尚远)不烧主角2/主角4/时龙3-1/萨列尔/000黑翼，
                # 仅零成本自然满5奥或 T2 火风黄金轴直接解；但若临近换阶段(will_cross_phase_now)哪怕只有 Lv1 也必须解掉防徒增+2永久坩埚！
                t2_fw_golden = (self.turn == 2 and self.is_dark_zosimos)
                free_5ougi_now = (d_now["total"] >= 5 or d_unlink_now["total"] >= 5)
                hold_lv1_wind_res = (
                    wind_lv <= 1
                    and not will_cross_phase_now
                    and not t2_fw_golden
                    and not free_5ougi_now
                )

                if self.omen_state == "ended":
                    ougi_mode = "关奥义"
                    if burst_push.get("can_push") and "风5奥义" in what_off["next_omen"]:
                        headline = f"风5奥义已前解 · 加速冲线压进 {burst_push['target_label']}（防再出5奥义）！"
                        steps = [
                            f"补 {' + '.join(burst_push['skills'])}（额外压血 ~{burst_push['extra_pct']}%）",
                            f"关奥义 A 直接进 {burst_push['target_label']}",
                        ]
                        reason = "前解后若关奥义没压进下阶段极易再出风5奥义，交加速直接快进"
                    else:
                        headline = "风5奥义已前解：关奥义平 A 推进"
                        steps = [f"关奥义 A → 预计下回合：{what_off['next_omen']}"]
                elif hold_lv1_wind_res or (wind_lv <= 1 and not can_reach_5 and not use_black_5ougi):
                    will_eat_super = True
                    ougi_mode = "关奥义"
                    if hold_lv1_wind_res and can_reach_5:
                        headline = f"首次风5奥义（风Lv{wind_lv} 远离换阶段）：省技能保命硬吃，留到 Lv2~3 再 -3 清零！"
                        steps = ["全员 Guard（或开暗牛3减伤，严禁裸吃 36 倍风乱击；保留主角2/主角4/时龙3-1 给 Lv2~3 或换阶段前）"]
                        reason = "与土FC同标准：段中仅 Lv0~1 时不烧关键 CD 强解，避免下轮 Lv2~3 缺技能被迫交 000 黑翼"
                    elif burst_push.get("can_push"):
                        headline = f"风5奥义（Lv1 缺奥义）：保命硬吃 + 加速压进 {burst_push['target_label']}！"
                        steps = [
                            "先保命：开暗牛3减伤（或全员 Guard，严禁裸吃 36 倍风乱击！）",
                            f"若开暗牛3抗伤，可补 {' + '.join(burst_push['skills'])} 直接压进 {burst_push['target_label']} 防下回合连吃",
                        ]
                        reason = "压进下一血线节点可跳过再吃风5奥义；暗牛3援护可将 36 倍风乱击压至 ~1.5w"
                    else:
                        headline = "风5奥义（风龙气仅 Lv1 且奥义不足）：保命硬吃，严禁裸吃！"
                        steps = ["全员 Guard（或开暗牛3减伤，严禁裸吃 36 倍风乱击！）"]
                        reason = "风5奥义为 12 次合计 36 倍乱击，裸吃极易点名秒人"
                    if pf["s000_black_ready"]:
                        tips.append("手上有 000 黑翼：风龙气仅 Lv1 先硬吃不浪费 -3，留到下轮风 Lv2~3 再交黑翼强解一刀清零压进下阶段！")
                elif d_now["total"] >= 5:
                    ougi_mode = "开奥义"
                    if self.turn == 2 and self.is_dark_zosimos:
                        headline = "T2 火风黄金轴：省主3直接开奥义 5C 稳解风5奥义！"
                        steps = ["无需按主3(2动)与主2，直接开奥义 A（暗牛1奥→时龙2奥→妮娅2奥 = 5C，FC 0→90%）"]
                        reason = "T1 哈迪斯+妮娅3双奥已够第一动稳定 5C，省下主3留作后备且更稳骗出白送 火36Hit"
                    else:
                        mc_tag = "主角双奥已挂✓ · " if pf["mc_double_ougi_active"] else ""
                        if pf["rei_in_front"] and not pf["rei_linked"]:
                            rei_tag = "0妈已解绑✓ · "
                        elif pf["rei_linked"] and pf["oro_has_nia3"]:
                            rei_tag = "时龙带妮娅双奥无需解绑0妈1 · "
                        elif pf["rei_linked"]:
                            rei_tag = "无需解绑0妈1 · "
                        else:
                            rei_tag = ""
                        headline = f"风5奥义（风Lv{wind_lv}）：{mc_tag}{rei_tag}实算 {d_now['total']}/5 奥已就绪 ✓（{d_now['summary']}）→ 直接开奥义稳解！"
                        steps = [f"直接开奥义 A（链式实算 {d_now['summary']} = {d_now['total']} 奥，风龙气 -3）"]
                        if pf["rei_in_front"] and not pf["rei_linked"]:
                            tips.append("下回合记得立刻把 0妈1(阿頼耶識) 重新套回主角！")
                        reason = "已核验全员奥义槽与链式传能充足，解完顺手推高奥义槽常直接骗出白送 火36Hit (-3火龙气)"
                elif d_unlink_now["total"] >= 5:
                    ougi_mode = "开奥义"
                    mc_tag = "主角双奥已挂✓" if pf["mc_double_ougi_active"] else "当前奥义够用"
                    headline = f"风5奥义（{mc_tag}）：务必先关 0妈1(阿頼耶識) 再开奥义 → 实算 {d_unlink_now['total']}/5 奥稳解！"
                    steps = [
                        f"⚠ 关掉 0妈1(阿頼耶識) 解绑（解绑后实算 {d_unlink_now['summary']} = {d_unlink_now['total']} 奥）",
                        "开奥义 A 稳解风5奥义（风龙气 -3）",
                    ]
                    _warn_unlink_rei(d_unlink_now, mc_ready_now=pf["mc_double_ougi_active"])
                    tips.append("下回合记得立刻把 0妈1(阿頼耶識) 重新套回主角！")
                    reason = "0妈绑定主角时不会行动放奥义；解绑后链式传能足够 5 奥稳解"
                elif d_pot["total"] >= 5:
                    ougi_mode = "开奥义"
                    d_s2 = pf["ougi_with_s2_detail"]
                    need_unlink = pf["rei_linked"] and d_s2["total"] < 5
                    chosen_d = d_s2 if (pf["rei_linked"] and not need_unlink) else d_pot
                    if need_unlink:
                        unlink_tag = " + 务必关 0妈1"
                    elif pf["rei_linked"] and pf["oro_has_nia3"]:
                        unlink_tag = " · 时龙带妮娅双奥无需解绑0妈1"
                    elif pf["rei_linked"]:
                        unlink_tag = " · 无需解绑0妈1"
                    else:
                        unlink_tag = ""
                    headline = f"风5奥义（风Lv{wind_lv}）：凑 {chosen_d['total']}/5 奥稳解{unlink_tag}（{chosen_d['summary']}）！"
                    if pf["mc_s2_ok"] and not pf["mc_ougi_active"]:
                        steps.append("主角2(バースト・リフレイン，挂主角双奥)")
                    if need_unlink:
                        steps.append(f"⚠ 关掉 0妈1(阿頼耶識) 解绑让 0妈放奥义（链式后 0妈 {chosen_d['rei_eff_ca']}% ≥ 100%）")
                        _warn_unlink_rei(chosen_d)
                        tips.append("下回合记得立刻把 0妈1(阿頼耶識) 重新套回主角！")
                    elif pf["nia_in_front"] and pf["nia_s3_ok"] and d_s2["total"] < 5:
                        steps.append("妮娅3(双奥)")
                    no_unlink_prefix = "无需解绑0妈1，直接" if (pf["rei_linked"] and not need_unlink) else ""
                    steps.append(f"{no_unlink_prefix}开奥义 A（实算 {chosen_d['summary']} = {chosen_d['total']} 奥，风龙气 -3）")
                    reason = "已核验主角双奥+链式充能可达 5 奥；解完顺手推高奥义槽常骗出白送 火36Hit (-3火龙气)"
                elif pf["sariel_ok"] and d_sar_now["total"] >= 5:
                    ougi_mode = "开奥义"
                    if self.turn == 2 and self.is_dark_zosimos:
                        headline = "T2 火风黄金轴：召萨列尔(+30%奥)补满 5C 稳解风5奥义（省主3与主角4）！"
                        steps = [f"召 萨列尔(+30%奥) → 无需按主3/主角4，直接开奥义 A（{d_sar_now['summary']} = 5C，FC 0→90%）"]
                        reason = "T1 开暗牛3保后排 0 伤后，召萨列尔即可补满 5C 稳解风5奥义，同时保留主角4大招与主3"
                    else:
                        headline = f"风5奥义：召萨列尔(+30%奥) 直接凑满 {d_sar_now['total']}/5 奥稳解（省刷主2资源）！"
                        steps = ["召 萨列尔(+30%奥)", f"直接开奥义 A（实算 {d_sar_now['summary']} = {d_sar_now['total']} 奥，风龙气 -3）"]
                        reason = "仅召萨列尔即可凑齐 5 奥，无需消耗一次性主角4大招或时龙3-1"
                elif can_ref and d_ref["total"] >= 5:
                    ougi_mode = "开奥义"
                    d_ref_keep = pf["ougi_with_refresh_keep_detail"]
                    need_unlink = pf["rei_linked"] and d_ref_keep["total"] < 5
                    chosen_ref = d_ref_keep if (pf["rei_linked"] and not need_unlink) else d_ref
                    if need_unlink:
                        unlink_tag = " + 务必关 0妈1"
                    elif pf["rei_linked"] and pf["oro_has_nia3"]:
                        unlink_tag = " · 时龙带妮娅双奥无需解绑0妈1"
                    elif pf["rei_linked"]:
                        unlink_tag = " · 无需解绑0妈1"
                    else:
                        unlink_tag = ""
                    headline = f"风5奥义：主角2 CD → 用{ref_label}刷主角2{unlink_tag}（实算 {chosen_ref['total']}/5 奥稳解！）"
                    steps = [
                        f"{ref_label}（刷新主角2）",
                        "主角2(バースト・リフレイン，挂双奥)",
                    ]
                    if need_unlink:
                        steps.append(f"⚠ 关掉 0妈1(阿頼耶識) 解绑（链式后 0妈 {chosen_ref['rei_eff_ca']}% ≥ 100%）")
                        _warn_unlink_rei(chosen_ref)
                        tips.append("下回合记得立刻把 0妈1(阿頼耶識) 重新套回主角！")
                    no_unlink_prefix = "无需解绑0妈1，直接" if (pf["rei_linked"] and not need_unlink) else ""
                    steps.append(f"{no_unlink_prefix}开奥义 A（实算 {chosen_ref['summary']} = {chosen_ref['total']} 奥）")
                    if pf["s000_black_ready"] and (wind_lv >= 2 or near_phase_cross):
                        tips.append("也可直接交 000 黑翼强解连解本轮并关奥义高速压进下阶段（12% 2000w奥义留主角2+开奥义稳解）")
                    reason = "利用刷新技能救出主角2双奥，已核验链式充能足够 5 奥（勿对主角用时龙3-3）"
                elif pf["sariel_ok"] and d_sar["total"] >= 5:
                    ougi_mode = "开奥义"
                    d_sar_keep = pf["ougi_with_sariel_keep_detail"]
                    need_unlink = pf["rei_linked"] and d_sar_keep["total"] < 5
                    chosen_sar = d_sar_keep if (pf["rei_linked"] and not need_unlink) else d_sar
                    target_who = "0妈奥义" if need_unlink else "全队奥义"
                    no_unlink_tag = "（时龙带妮娅双奥无需解绑0妈1）" if (pf["rei_linked"] and not need_unlink and pf["oro_has_nia3"]) else ""
                    headline = f"风5奥义：召萨列尔(+30%奥) 补满{target_who}{no_unlink_tag} → 实算 {chosen_sar['total']}/5 奥稳解！"
                    steps = ["召 萨列尔(+30%奥，补足后排奥义槽)"]
                    if can_ref:
                        steps.append(f"{ref_label} → 主角2(双奥)")
                    elif pf["mc_s2_ok"] and not pf["mc_ougi_active"]:
                        steps.append("主角2(双奥)")
                    if need_unlink:
                        steps.append(f"⚠ 关掉 0妈1(阿頼耶識) 解绑（召萨列尔+链式后 0妈 {chosen_sar['rei_eff_ca']}% ≥ 100%）")
                        _warn_unlink_rei(chosen_sar)
                        tips.append("下回合记得立刻把 0妈1(阿頼耶識) 重新套回主角！")
                    steps.append(f"开奥义 A（实算 {chosen_sar['summary']} = {chosen_sar['total']} 奥）")
                    reason = "当前裸链奥义槽差一点，补萨列尔 +30% 即可稳够 5 奥"
                elif pf["hades_ok"] and d_had["total"] >= 5:
                    ougi_mode = "开奥义"
                    d_had_keep = pf["ougi_with_hades_keep_detail"]
                    need_unlink = pf["rei_linked"] and d_had_keep["total"] < 5
                    chosen_had = d_had_keep if (pf["rei_linked"] and not need_unlink) else d_had
                    no_unlink_tag = "（时龙带妮娅双奥无需解绑0妈1）" if (pf["rei_linked"] and not need_unlink and pf["oro_has_nia3"]) else ""
                    headline = f"风5奥义：召哈迪斯(1074提传能至+12%/奥){no_unlink_tag} → 实算 {chosen_had['total']}/5 奥稳解！"
                    steps = ["召 哈迪斯(挂1074奥义上升量UP，链式传能 +10%→+12%/奥)"]
                    if can_ref:
                        steps.append(f"{ref_label} → 主角2(双奥)")
                    elif pf["mc_s2_ok"] and not pf["mc_ougi_active"]:
                        steps.append("主角2(双奥)")
                    if need_unlink:
                        steps.append(f"⚠ 关掉 0妈1(阿頼耶識) 解绑（挂1074+链式后 0妈 {chosen_had['rei_eff_ca']}% ≥ 100%）")
                        _warn_unlink_rei(chosen_had)
                        tips.append("下回合记得立刻把 0妈1(阿頼耶識) 重新套回主角！")
                    steps.append(f"开奥义 A（实算 {chosen_had['summary']} = {chosen_had['total']} 奥）")
                    reason = "利用哈迪斯 1074 把链式传能抬高到 +12%/奥，刚好把 0 妈推满 100% 凑齐 5 奥"
                elif use_black_5ougi:
                    ougi_mode = "关奥义"
                    best_d = d_ref if can_ref else d_pot
                    gap_note = f" · 0妈链式后{best_d['rei_eff_ca']}%差{best_d['rei_gap']}%" if (best_d.get("rei_eff_ca") is not None and best_d["rei_gap"] > 0) else ""
                    phase_tag = f"清零风Lv{wind_lv}并压进 {int(next_phase_hp)}%" if (near_phase_cross and next_phase_hp > 0) else f"风Lv{wind_lv}吃满 -3"
                    headline = f"风5奥义缺奥义（实算仅{best_d['total']}/5奥{gap_note}）：交 000 黑翼强解（{phase_tag}！）"
                    steps = ["召 000(黑翼强解，风龙气 -3 且免吃 36 倍风乱击)"]
                    if burst_push.get("can_push"):
                        steps.append(f"补 {' + '.join(burst_push['skills'])} 关奥义 A 直接压进 {burst_push['target_label']} 防连发")
                    else:
                        steps.append("关奥义 A 高速推进（15% 后 12% 2000w奥义留 主角2+开奥义 即可稳解）")
                    reason = "风龙气 ≥2 或临近切阶段，交黑翼强解不浪费 -3 并可直接带 0 龙气切进下阶段，比硬留到 12% 更省坩埚"
                else:
                    will_eat_super = True
                    ougi_mode = "关奥义"
                    best_d = d_ref if can_ref else d_pot
                    gap_note = (
                        f"（实算仅 {best_d['total']}/5 奥，0妈链式后仅 {best_d['rei_eff_ca']}% 差 {best_d['rei_gap']}%）"
                        if (best_d.get("rei_eff_ca") is not None and best_d["rei_gap"] > 0)
                        else f"（实算仅 {best_d['total']}/5 奥）"
                    )
                    if burst_push.get("can_push"):
                        headline = f"风5奥义不足{gap_note}：暗牛3保命 + 加速压进 {burst_push['target_label']}！"
                        steps = [
                            "开暗牛3保命（无暗牛3则全员 Guard，严禁裸吃 36 倍风乱击！）",
                            f"开暗牛3后补 {' + '.join(burst_push['skills'])} 直接压进 {burst_push['target_label']} 避免再吃",
                        ]
                        reason = "借助手头加速技能直接跨过血线节点，同时把 000 黑翼留给 15% 后 2000w 奥义"
                    else:
                        headline = f"风5奥义资源不足{gap_note}：保命硬吃（严禁裸吃 36 倍乱击！）"
                        steps = ["全员 Guard 硬吃（若直 A 可踩 90/70/50% 则可开暗牛3冲血线）"]
                        reason = "链式奥义实算不足 5 奥，防止 36 倍风乱击点名减员，吃完后下回合稳回满豆/血量"
                    if pf["s000_black_ready"]:
                        tips.append("手上有 000 黑翼：当前坩埚安全，优先留给 15% 后 2000w 奥义直接跳过")

            elif code == "SKILL_10DB":
                need_db = rem or 10
                ougi_mode = "关奥义"
                safe_flat_db = int(what_off.get("safe_db") or 0)
                est_flat_db = int(what_off.get("est_db") or 0)
                db_gap = max(0, need_db - safe_flat_db)
                has_light_bar = "光" in (ts.get("barriers") or [])
                if self.omen_state == "ended":
                    headline = "暗10DB 已前解：关奥义平 A"
                    steps = [f"关奥义 A → 预计下回合：{what_off['next_omen']}"]
                elif db_gap <= 0:
                    headline = f"暗10DB（需 {need_db}DB）：主角2动关奥义平 A 稳解！"
                    steps = [f"关奥义 A（保底 {safe_flat_db} / 均 {est_flat_db} DB，省下哈迪斯/暗牛2/时龙2给光5技能）→ 预计下回合：{what_off['next_omen']}"]
                    reason = "按来源预算（主角2动×小精灵6+时龙1 + 暗牛追发）平 A 保底已覆盖剩余需求"
                elif pf["rei_in_front"] and not pf["mc_double_strike"]:
                    headline = f"暗10DB（需 {need_db}DB）：先补 0妈1(阿頼耶識->主角) 后平 A 稳解！"
                    steps = ["0妈1(阿頼耶識->主角)", "关奥义 A（套上2动后预计落地 12~15 DB）"]
                    reason = "0 妈已上场，主角套上 2 动即可裸 A 轻松解 10DB"
                elif not pf["mc_double_strike"] and pf["mc_s3_ok"] and pf["mc_crests"] >= 10:
                    if self.turn == 2 and self.is_dark_zosimos and pf["nia_in_front"] and pf["ougi_ready_now"] >= 5:
                        ougi_mode = "开奥义"
                        headline = "T2 光暗黄金轴：按主3套2动破 10DB + 开奥义 5C 攒 90% FC"
                        steps = ["主角3(ハイチェイサー，套主角2动+触发暗书 カイロクメタ)", "开奥义 A（省下哈迪斯/牛2/时龙2）"]
                        reason = "T2 按主3套主角2动并触发暗书已足够破 10DB，省下技能留给后续光5技能"
                    else:
                        headline = f"暗10DB（需 {need_db}DB）：按主角3套2动即够，省下哈迪斯/牛2/时龙2！"
                        steps = ["主角3(ハイチェイサー，刻印10套全队2动+触暗书)", "关奥义 A（省下哈迪斯/暗牛2/时龙2留给光5技能）"]
                        reason = "刻印10主角3套主角2动后平 A 保底 14 DB，无需交额外技能"
                elif not pf["mc_double_strike"] and pf["nia_in_front"] and pf["oro_summon_ok"]:
                    headline = f"暗10DB（需 {need_db}DB）：召时龙石套主角2动稳解 + 续 5T 主角1！"
                    steps = ["召 时龙石(因果継ぐ咆哮→主角2动，平A保底12DB)", "主角1(アセンダンス5T)", "关奥义 A"]
                    reason = "妮娅期无主角3时交时龙石：一石三鸟稳解10DB + 续5T爆发 + 全队满血"
                else:
                    bar_tag = " · 光障壁在场" if has_light_bar else ""
                    headline = f"⚠ 暗10DB（剩 {need_db}DB，平A保底 {safe_flat_db}DB，差 {db_gap}DB{bar_tag}）：精准补齐缺口！"
                    if pf["zosimos_cnt"] == 2 and (pf["mc_s1_blast_ok"] or pf["mc_final_ok"] or pf["mc_s2_ok"]):
                        steps.append("主角技触发暗书 カイロクメタIII(+6DB)")
                    if pf["ch_s1_ok"] and pf.get("ch_s1_has_steal_turn"):
                        steps.append("暗牛1(第3次偷跑 +7DB)")
                    if pf["hades_ok"] and db_gap >= 2:
                        steps.append("召 哈迪斯(+2DB)")
                    if pf["oro_s2_ok"]:
                        steps.append("时龙2(+1DB)")
                    if pf["ch_s2_ok"]:
                        steps.append("暗牛2(+1DB)")
                    if pf["mc_s2_ok"] and not pf["hades_ok"] and not pf["oro_s2_ok"] and not pf["ch_s2_ok"]:
                        steps.append("主角2(+2DB兜底)")
                    steps.append(f"补到剩余 ≤ {safe_flat_db}DB 即停手关奥义 A")
                    if has_light_bar:
                        warnings.append("🟡 光障壁(3218)在场降低弱体命中，补足缺口即停手留技能给光5技能")
                    reason = f"动态弱体预算：当前平 A 保底 {safe_flat_db}DB，需补 {db_gap}DB 后关奥义 A 稳解"

            elif code == "OUGI_36HITS":
                ougi_mode = "关奥义"
                headline = "奥义侧·火36Hit：关奥义平 A 白送（火龙气 -3）"
                steps = [f"关奥义 A（约 {95 if pf['mc_double_strike'] else 78} Hit）→ 下回合：{what_off['next_omen']}"]
                reason = "白送试炼，同时清 3 层火龙气"

            elif code == "OUGI_4TA":
                ougi_mode = "关奥义"
                if what_off["will_clear"]:
                    headline = "奥义侧·水4TA：关奥义平 A 白送（水龙气 -3）"
                    steps = [f"关奥义 A（{what_off['clear_status']}）→ 下回合：{what_off['next_omen']}"]
                    reason = "白送试炼，同时清 3 层水龙气（消除反射磨血）"
                else:
                    if pf["mc_s3_ok"]:
                        headline = "⚠ 水4TA 陷阱（妮娅缺必TA）：交主3全队2动稳解！"
                        steps = ["主角3(ハイチェイサー全队2动，保底6~7TA碾压)", "关奥义 A 稳解 4TA"]
                        reason = "T3 妮娅复活丢失必 TA；用 T2 省下的主3可直接无视妮娅 TA 概率稳过"
                    elif pf["oro_summon_ok"]:
                        headline = "⚠ 水4TA 陷阱（妮娅缺必TA）：召时龙石主角2动稳解！"
                        steps = ["召 时龙石(因果継ぐ咆哮→主角2动，保底4TA稳解)", "关奥义 A 稳解 4TA"]
                        reason = "时龙石给主角施加再攻击(6107)，主2TA+牛1TA+时龙1TA=保底4TA"
                    elif pf["nia_s2_ok"]:
                        headline = "⚠ 水4TA 陷阱：妮娅复活丢失必 TA！"
                        steps = ["补 妮娅2(愛シイ人) 拿回必 TA", "关奥义 A 稳解 4TA"]
                        reason = "T3 妮娅假死复活会清除必 TA，补回即可稳解"
                    else:
                        headline = "⚠ 水4TA 陷阱：妮娅复活丢失必 TA！"
                        steps = ["主3/时龙石/妮娅2均CD：预计仅 3TA，可暗牛1偷跑或全员 Guard 扛下"]
                        reason = "T3 妮娅假死复活会清除必 TA，直接平 A 存在 3TA 风险"
                    warnings.append("🟡 妮娅当前无 愛シイ人(6417) 必 TA buff，直接平 A 易 3TA 翻车")

            elif code == "OUGI_5SKILLS":
                need_sk = rem or 5
                ougi_mode = "关奥义"
                non_ult_cnt = int(pf.get("usable_non_ult_skills_cnt") or 0)
                red_cd_cnt = int(pf.get("red_skills_on_cd") or 0)
                if self.omen_state == "ended":
                    headline = "光5技能已前解：关奥义平 A（避免连发）"
                    steps = [f"关奥义 A → 下回合：{what_off['next_omen']}"]
                    reason = "前解后关奥义平 A 可立刻切回技伤侧/满豆，避免无限 5 技能"
                elif non_ult_cnt >= need_sk:
                    headline = f"奥义侧·光5技能（剩 {need_sk} 技，常规可用 {non_ult_cnt} 技）：A 前按满解掉！"
                    steps = [f"按任意 {need_sk} 个非 0CD 技能（注意 0妈1 0CD 不计数）", "前解后关奥义 A"]
                    reason = "不解会吃永续 -10% TA 且涨光龙气；解掉 -3 光龙气"
                elif pf["mc_ult_ok"] and (non_ult_cnt + 1 + red_cd_cnt) >= need_sk:
                    headline = f"奥义侧·光5技能（常规仅 {non_ult_cnt} < {need_sk}）：开主角4刷新红技稳解！"
                    steps = [f"主角4(エーテル・ゼノグロシア，本身+1并刷新 {red_cd_cnt} 个红技)", "按满剩余技能后关奥义 A"]
                    reason = "主角4 可直接提供 3~5 个红技凑满 5 技能，无需动用 000 黑翼/妮娅1领域或时龙 3-1"
                elif pf.get("rei_s4_ok") and (non_ult_cnt + 1) == need_sk:
                    headline = f"奥义侧·光5技能（常规仅差最后 1 技且无主角4）：补 0妈4(天の逆手) 凑满并推进 5T CD！"
                    steps = [
                        f"先按完其余 {non_ult_cnt} 个常规技" if non_ult_cnt > 0 else "已仅剩最后 1 技",
                        "最后 1 技补 0妈4(天の逆手) 立刻前解光5技能并推进 5T CD 备战后续连续试炼",
                    ]
                    reason = "40% 前连续试炼缺最后 1 技时可用 0妈4(天の逆手) 解掉并刷回全队 CD"
                elif pf.get("nia_s1_ok") and (non_ult_cnt + 1) == need_sk:
                    headline = f"奥义侧·光5技能（常规仅差最后 1 技且无主角4）：按完常规技后补妮娅1应急解掉！"
                    steps = [
                        f"先按完其余 {non_ult_cnt} 个常规技（含妮娅2/3，切勿先开领域再按妮娅2/3）" if non_ult_cnt > 0 else "已仅剩最后 1 技",
                        "最后 1 技补 妮娅1(死ト愛ノ世界＋) 立刻前解光5技能，再关奥义 A",
                    ]
                    reason = "妮娅1领域平时尽量不开，仅在差最后 1 技且无主角4时作为最后兜底避免吃永续 -10% TA"
                else:
                    light_lv = dragons.get("光", 0)
                    must_clear = light_lv >= 2 or near_phase_cross or proj_cruc_now >= 10
                    headline = f"奥义侧·光5技能（剩 {need_sk} 技，可用不足）：{'交黑翼/时龙3-1强解' if must_clear else '光Lv1可全员Guard省资源'}"
                    if must_clear and pf["s000_black_ready"]:
                        steps = ["召 000(黑翼强解，优先于时龙3-1防6技伤溢出)", "关奥义 A"]
                    elif must_clear and pf["oro_ult_ready"]:
                        steps = ["时龙3-1→主角(刷技能凑5技，注意主角6连技易导致技伤大幅溢出)", "关奥义 A"]
                    else:
                        steps = ["全员 Guard 硬吃（保留 000 黑翼 / 时龙 3-1）"]
                    warnings.append(f"🔴 当前常规可用技能仅 {non_ult_cnt} < {need_sk}（主角4刷新后仍不足）")
                    reason = "优先主角4刷红技 → 必解时 000 黑翼 > 时龙3-1（防6技伤溢出），低层可 Guard"

            else:
                # T3 黄金轴收口：满豆 2000w 且（FC 未满 或 000 白翼羽未满 12）且主2就绪/已挂 → 固定按主2双奥开奥义！
                need_t3_feathers = (not pf["s000_unlocked"]) and pf["white_feathers"] < 12
                t3_golden_fc = (
                    self.turn == 3
                    and cat == "ct"
                    and self.is_dark_zosimos
                    and (self.fc_gauge < 100 or need_t3_feathers)
                    and (pf["mc_s2_ok"] or pf["mc_ougi_active"])
                )
                # 满豆 2000w 或 无予兆回合：检查「可控开奥义骗白送奥义试炼 / 攒 FC」机会！
                ougi_lv = dragons.get(ougi_d, 0)
                min_bait_ougis = 2 if pf["phase_unit"] == "rei" else 3
                can_bait_ougi = (
                    pair in _PAIR_OMENS
                    and ougi_lv >= 2
                    and what_on["ougis"] >= min_bait_ougis
                    and what_on["proj_ougi"] >= self.THRESH_50M
                    and what_on["hp_event"] == ""
                )
                can_bait_ougi_with_s2 = (
                    pair in _PAIR_OMENS
                    and ougi_lv >= 2
                    and not can_bait_ougi
                    and pf["mc_s2_ok"]
                    and not pf["mc_ougi_active"]
                    and (what_on["ougis"] + 2) >= min_bait_ougis
                    and (what_on["proj_ougi"] + 15_000_000) >= self.THRESH_50M
                    and what_on["hp_event"] == ""
                )
                need_fc_water = (pair == "水土" and self.fc_gauge < 100 and what_on["ougis"] >= min_bait_ougis)
                if t3_golden_fc:
                    ougi_mode = "开奥义"
                    if pf["mc_ougi_active"]:
                        headline = f"T3 黄金轴：主角双奥已挂✓ → 固定开奥义推满 FC + 叠 000 白翼羽（当前羽 {pf['white_feathers']}/12）！"
                        steps = ["固定开奥义 A（双奥 +4 羽直冲 12/12 备战 90% 000 白翼，同时推满 100% FC + 妮娅准时一爆）"]
                    else:
                        headline = f"T3 黄金轴：开主2(双奥)固定开奥义（推满 100% FC + 叠 000 白翼羽，当前 FC {self.fc_gauge}% / 羽 {pf['white_feathers']}/12）"
                        steps = [
                            "主角2(バースト・リフレイン，+2羽 + 奥义焕发双奥)",
                            "固定开奥义 A（双奥再 +4 羽冲 12/12 保障 90% 开 000 白翼，同时推满 100% FC + 妮娅回合末准时一爆）",
                        ]
                    reason = "奥义焕发(1540) 仅持续 1T 不开奥义即浪费，且少叠 4 层 000 翅膀会拖慢 90% 开白翼与后续黑翼就绪"
                elif can_bait_ougi:
                    ougi_mode = "开奥义"
                    headline = f"战术开奥义：推爆奥义槽骗出白送 {ougi_lbl}（清 {ougi_d}龙气 Lv{ougi_lv}！）"
                    steps = [f"开奥义 A（{what_on['ougis']}奥推至 {_fmt_w(what_on['proj_ougi'])}）→ 下回合：{what_on['next_omen']}"]
                    reason = f"奥义优先级 > 技伤，既白嫖 -3 {ougi_d}龙气，又卡掉下回合 {skill_lbl}"
                elif can_bait_ougi_with_s2:
                    ougi_mode = "开奥义"
                    proj_s2_o = what_on["proj_ougi"] + 15_000_000
                    headline = f"战术开奥义：按主角2 + 开奥义推爆奥义槽骗出白送 {ougi_lbl}（清 {ougi_d}龙气 Lv{ougi_lv}！）"
                    steps = [
                        "主角2(バースト・リフレイン，补 2 奥约 +1500w 奥义槽)",
                        f"开奥义 A（奥义槽推至 ~{_fmt_w(proj_s2_o)}）→ 下回合提前出 {ougi_lbl} 清龙气",
                    ]
                    reason = f"仅靠 {what_on['ougis']} 奥略差一点；补主角2即可提早 1~2 回合骗出 {ougi_lbl} 避免临近切阶段漏清龙气"
                elif need_fc_water:
                    ougi_mode = "开奥义"
                    headline = f"水土段满豆趁机攒 FC（当前 {self.fc_gauge}%）"
                    steps = [f"开奥义 A（FC 涨至约 {what_on['est_fc_after']}%）→ 下回合：{what_on['next_omen']}"]
                    reason = "为后续土FC 提前备好满 FC"
                else:
                    ougi_mode = "关奥义"
                    lbl_now = self.omen_info["label"] or "常规输出回合"
                    if burst_push.get("can_push") and any(k in what_off["next_omen"] for k in ("风5奥义", "土FC")):
                        headline = f"{lbl_now} · ⚡可加速压进 {burst_push['target_label']}（跳过下回合{what_off['next_omen']}）"
                        steps = [
                            f"可选补 {' + '.join(burst_push['skills'])}（额外压血 ~{burst_push['extra_pct']}%）直接进 {burst_push['target_label']}",
                            f"或常规关奥义 A → 预计压至 {what_off['est_hp']}% · 下回合：{what_off['next_omen']}",
                        ]
                        reason = f"裸 A 仅差 {burst_push['gap_pct']}% 就能跨过 {burst_push['target_label']}，加速推进可直接避开下回合难解试炼"
                    else:
                        headline = f"{lbl_now}：关奥义高速平 A 推进"
                        steps = [f"关奥义 A → 预计压至 {what_off['est_hp']}% · 下回合：{what_off['next_omen']}"]
                        reason = f"技伤/自动炮稳解，下回合预计 {what_off['next_omen']}"
                    # 满豆 2000w 且无需开奥义时，结合 6 路线决定暗牛 3 开/留策略（44.5% 以上绝不撞 40% 双倍白字）
                    if (
                        cat == "ct"
                        and self.boss_hp_pct > 44.5
                        and pf["ch_s3_ok"]
                        and not pf["chatra_counter_active"]
                    ):
                        risk_unseen = [p for p in unseen_pairs if p in ("火风", "水土")]
                        if pair == "光暗" and risk_unseen and pf["min_hp_pct"] >= 60:
                            tips.append(
                                f"暗牛3留存：光暗段 10DB 可稳解，暗牛3(猛夢丑)就绪建议留给后续 {'/'.join(risk_unseen)} 硬吃技伤特动保时龙"
                            )
                        elif pf["min_hp_pct"] < 85 or pair in ("火风", "水土"):
                            steps.insert(0, "可选 暗牛3(猛夢丑，2T援护保后排0伤维持血线，并覆盖下回合防突袭)")
                            tips.append("满豆 2000w 关奥义回合暗牛3就绪：可顺手开 暗牛3(猛夢丑) 维持 2T 后排 0 伤血线（不撞 40% 白字）")

        # ---- 主角已挂 奥义焕发(1540) 防浪费保护（避免关奥义白白过期 + 少叠 000 白翼羽 +4） ----
        if (
            self.is_dark_zosimos
            and pf["mc_ougi_active"]
            and ougi_mode == "关奥义"
            and not in_active_trial40
            and not aurora_bane_attack_danger
            and code not in ("OUGI_4TA", "OMEN_DISPEL")
        ):
            safe_to_spend_1540 = (self.omen_state == "ended") or bool(what_on["will_clear"])
            need_feathers_now = (not pf["s000_unlocked"]) and pf["white_feathers"] < 12
            if safe_to_spend_1540 and (need_feathers_now or self.fc_gauge < 100):
                ougi_mode = "开奥义"
                feather_tag = f"（当前 000 羽 {pf['white_feathers']}/12，双奥 +4 羽直冲白翼！）" if need_feathers_now else ""
                warnings.append(f"🟡 主角已挂 奥义焕发(1540) 仅持续 1T，关奥义会直接过期浪费！当前开奥义可稳解，建议固定开奥义 A{feather_tag}")
            elif safe_to_spend_1540:
                tips.append("主角已挂 奥义焕发(1540) 仅持续 1T：本回合若无需保奥义槽，可顺手开奥义用掉双奥")

        # ---- 妮娅双奥(3418) 留给后续火风 5 奥义的战术提示 ----
        if self.is_dark_zosimos and self.boss_hp_pct > 40.0:
            fire_wind_unseen = ("火风" not in self.seen_pairs) and (pair != "火风")
            fire_wind_pending = fire_wind_unseen or (pair == "火风")
            if (
                pf["nia_in_front"]
                and 2 <= pf["nia_tokens"] <= 4
                and fire_wind_unseen
                and pf["nia_s3_ok"]
                and not pf["oro_has_nia3"]
                and ougi_mode == "关奥义"
            ):
                tips.append("妮娅临近退场且火风未出：关奥义前可补 妮娅3(終焉ノ愛)→时龙，把永久双奥(3418)留给后续火风5奥义（可免解绑0妈1）")
            elif pf["oro_has_nia3"] and fire_wind_pending and code != "SKILL_5OUGI":
                if not pf["nia_in_front"] and fire_wind_unseen and ougi_mode == "开奥义":
                    tips.append("注意：时龙当前留着妮娅双奥(3418)，本回合开奥义会消耗掉它；若想留给后续火风5奥义（免解绑0妈1），也可关奥义平 A")
                elif not pf["nia_in_front"]:
                    tips.append("时龙持有妮娅双奥(3418)：后续火风5奥义可少凑1奥（主2+牛1+时2直接5奥，无需解绑0妈1）")
                elif fire_wind_unseen and ougi_mode == "关奥义":
                    tips.append("时龙已存妮娅双奥(3418) ✓：后续关奥义留到火风5奥义即可直接 主2+牛1+时2 稳解（免解绑0妈1）")

        # ---- 暗牛3(猛夢丑) 路线覆盖、真空期 Guard 兜底 & 后 40% 高光轮保命调度 ----
        if self.is_dark_zosimos:
            if self.boss_hp_pct > 40.0 and will_eat_super and code in ("SKILL_FC", "SKILL_5OUGI", "SKILL_10DB"):
                if pf["chatra_counter_active"]:
                    tips.append("暗牛3(猛夢丑)援护在线 ✓：后排时龙/0妈硬吃本特动 0 伤")
                elif pf["ch_s3_ok"]:
                    if code in ("SKILL_5OUGI", "SKILL_10DB") or bool(what_off["hp_event"]) or bool(burst_push.get("can_push")):
                        if not any("暗牛3" in s or "猛夢丑" in s for s in steps):
                            steps.insert(0, "暗牛3(猛夢丑，2T援护保后排时龙/0妈硬吃 0 伤)")
                    else:
                        tips.append("暗牛3(猛夢丑)当前就绪：为防 2200w 反击炮连发土FC 优先推荐时龙/全员 Guard；若血线告急可开暗牛3强保后排 0 伤")
                else:
                    b2b = route_label in ("水土→火风→光暗", "火风→水土→光暗")
                    b2b_tag = "（背靠背高危路线真空期）" if b2b else ""
                    warnings.append(
                        f"🟡 暗牛3(猛夢丑) CD:{pf['ch_s3_cd']} 真空期{b2b_tag}：裸吃{self.omen_info['label']}极易秒杀时龙，时龙务必单人/全员 Guard（或交 FC/000黑翼）！"
                    )
            elif (
                15.0 < self.boss_hp_pct < 40.0
                and halo >= 5
                and not in_active_trial40
                and not aurora_bane_attack_danger
                and pf["ch_s3_ok"]
                and not pf["chatra_counter_active"]
                and activity < 5
                and ((0 < pf["oro_hp"] < 65_000) or (0 < pf["rei_hp"] < 65_000))
            ):
                est_halo_dmg = 38 + int(round(halo * 1.4))
                steps.insert(0, f"建议 暗牛3(猛夢丑，光轮Lv{halo}高伤期换 2T 后排时龙/0妈 0 伤，省绿/蓝药留15%后)")
                tips.append(f"光轮 Lv{halo} 后排单回合承伤约 {est_halo_dmg}k：暗牛3就绪可主动覆盖 2T 稳血线")

        # ---- 双哈迪斯(1074 奥义获取量+20%) 近无缝续杯轻提醒（主哈/友哈交替 6/7T 覆盖；手操赶时间可跳过） ----
        if (
            self.is_dark_zosimos
            and self.turn >= 2
            and not in_active_trial40
            and not aurora_bane_attack_danger
            and ((self.boss_hp_pct > 40.0) or (15.0 < self.boss_hp_pct <= 30.0 and self.fc_gauge < 100))
            and not pf["hades_1074_active"]
            and pf["hades_ok"]
        ):
            steps_blob = " ".join(steps)
            has_priority_summon = any(k in steps_blob for k in ("召 000", "召 萨列尔", "召 时龙", "路西法", "召 哈迪斯"))
            if not has_priority_summon:
                if pf["hades_main_ok"] and pf["hades_sup_ok"]:
                    h_lbl = "主/友召哈迪斯(ルール・オブ・ディシス＋)"
                elif pf["hades_main_ok"]:
                    h_lbl = "主召哈迪斯(ルール・オブ・ディシス＋)"
                else:
                    h_lbl = "友召哈迪斯(ルール・オブ・ディシス＋)"
                niu_low_note = "；当前暗牛奥义偏低，续1074可防T6卡96%" if (self.turn in (4, 5) and 5 <= pf["ch_ca"] <= 65) else ""
                tips.append(
                    f"哈迪斯续杯(可选)：1074已断档，{h_lbl}就绪（TA +37%→+45% / 链式+12%{niu_low_note}，手操嫌慢可跳过）"
                )

        # ---- 基于历史数据的 Boss 伤害预测与阵亡风险评估（替代固定百分比血量提醒） ----
        damage_forecast = self._forecast_boss_damage(
            pf,
            boss_has_hakuganshi=boss_has_hakuganshi,
            aurora_bane_attack_danger=aurora_bane_attack_danger,
            in_active_trial40=in_active_trial40,
            will_eat_super=will_eat_super,
        )
        lethal_list = damage_forecast["lethal_chars"]
        warn_list = damage_forecast["warn_chars"]
        threat_lbl = damage_forecast["threat_label"]
        if lethal_list:
            names_s = "、".join(f"{c['name']}({_fmt_hp_w(c['hp'])})" for c in lethal_list)
            max_l_dmg = max(c["est_dmg"] for c in lethal_list)
            remedies: list[str] = []
            if len(lethal_list) == 1 and self.pot_small > 0:
                remedies.append(f"喂绿药(余{self.pot_small})")
            if pf["luci_ok"]:
                remedies.append("Q召路西法")
            if pf["oro_summon_ok"] and (self.boss_hp_pct <= 40.0 or len(lethal_list) >= 2):
                remedies.append("时龙召(全奶)")
            if self.pot_large > 0:
                remedies.append(f"蓝药(余{self.pot_large})")
            if (
                pf["ch_s3_ok"]
                and not pf["chatra_counter_active"]
                and not damage_forecast["is_unrevivable"]
                and (self.boss_hp_pct > 44.5 or (15.0 < self.boss_hp_pct < 40.0))
                and any(c["name"] in ("オロロジャイア", "レイ") for c in lethal_list)
            ):
                remedies.append("暗牛3(猛夢丑)")
            if not damage_forecast["is_unrevivable"]:
                remedies.append("单人/全员Guard")
            remedy_s = " / ".join(remedies) if remedies else "Guard 保命"
            revive_note = "（将触发妮娅渇望复活）" if (self.turn == 2 and code == "SKILL_FC" and pf["nia_in_front"] and len(lethal_list) == 1 and lethal_list[0]["name"] == "オロロジャイア") else ""
            warnings.append(
                f"🔴 致死预测：{names_s} 预计吃「{threat_lbl}」约 {_fmt_hp_w(max_l_dmg)} 有阵亡风险{revive_note}！建议 {remedy_s}"
            )
        elif warn_list:
            names_s = "、".join(f"{c['name']}({_fmt_hp_w(c['hp'])})" for c in warn_list)
            max_w_dmg = max(c["est_dmg"] for c in warn_list)
            heal_src = []
            if pf["luci_ok"]:
                heal_src.append("Q召路西法")
            if self.pot_large > 0 and len(warn_list) >= 2:
                heal_src.append(f"蓝药(余{self.pot_large})")
            elif self.pot_small > 0 and len(warn_list) == 1:
                heal_src.append(f"绿药(余{self.pot_small})")
            act_s = f"，可交 {' / '.join(heal_src)}" if heal_src else ""
            warnings.append(
                f"🟡 承伤预警：{names_s} 预计吃「{threat_lbl}」约 {_fmt_hp_w(max_w_dmg)} 后残血{act_s}"
            )

        # 计算当前回合已实时累计（含本回合已按技能但未 A）的展示值
        disp_ougi = self.y_ougi + (self.cur_ougi_after if self.omen_state == "ended" else (0 if cat == "ougi" else self.cur_ougi_all))
        disp_skill = self.y_skill + (self.cur_skill_after if self.omen_state == "ended" else (0 if cat == "skill" else self.cur_skill_all))

        dragon_items = [
            {
                "elem": el,
                "lv": lv,
                "tier": _DRAGON_THREAT.get(el, ("C", ""))[0],
                "note": _DRAGON_THREAT.get(el, ("C", ""))[1],
            }
            for el, lv in dragons.items()
        ]

        turn_plan: TurnPlan = build_tengen_turn_plan(
            self,
            pf=pf,
            what_off=what_off,
            what_on=what_on,
            burst_push=burst_push,
            damage_forecast=damage_forecast,
            ougi_mode=ougi_mode,
            will_eat_super=will_eat_super,
            boss_has_hakuganshi=boss_has_hakuganshi,
            in_active_trial40=in_active_trial40,
            aurora_bane_attack_danger=aurora_bane_attack_danger,
            has_aurora_veil=has_aurora_veil,
            unseen_pairs=unseen_pairs,
            allow_backup_at_40=self.allow_backup_at_40,
        )

        elapsed_sec: int | None = None
        if self.raid_timer_s >= 0:
            rem_now = max(0.0, float(self.raid_timer_s) - max(0.0, time.monotonic() - self.raid_timer_sync_mono))
            elapsed_sec = max(0, int(round(1800.0 - rem_now)))

        if self.boss_hp_pct <= 15.0:
            phase_label = "15% 斩杀"
        elif pearls:
            phase_label = "40% 真玉试炼"
        elif 39.5 <= self.boss_hp_pct <= 40.5 and halo == 0:
            phase_label = "40% 锁血进场"
        elif self.boss_hp_pct < 40.0:
            phase_label = "40~15% 光轮"
        elif self.boss_hp_pct > 80.0:
            phase_label = f"100~80% {pair or '前段'}"
        elif self.boss_hp_pct > 60.0:
            phase_label = f"80~60% {pair or '中段'}"
        else:
            phase_label = f"60~40% {pair or '后段'}"

        party_summary = [
            {
                "pos": int(p.get("pos") or 0),
                "name": str(p.get("name") or ""),
                "hp": int(p.get("hp") or 0),
                "hpmax": int(p.get("hpmax") or 1),
                "hp_pct": int(p.get("hp_pct") or 0),
                "alive": bool(p.get("alive", True)) and int(p.get("hp") or 0) > 0,
            }
            for p in self.party
        ]

        return {
            "initialized": self.initialized,
            "is_dark_zosimos": self.is_dark_zosimos,
            "is_trial_multi": self.is_trial_multi,
            "is_host": self.is_host,
            "battle_id": self.battle_id,
            "member_count": self.member_count,
            "elapsed_sec": elapsed_sec,
            "turn": self.turn,
            "boss_name": self.boss_name,
            "boss_hp": self.boss_hp,
            "boss_hpmax": self.boss_hpmax,
            "boss_hp_pct": self.boss_hp_pct,
            "phase_label": phase_label,
            "boss_ct": f"{self.boss_ct}/{self.boss_ct_max}",
            "pair": pair,
            "omen_text": self.omen_text,
            "omen_label": self.omen_info["label"],
            "omen_category": cat,
            "omen_state": self.omen_state,
            "dragons": dragon_items,
            "crucible_lv": crucible,
            "halo_lv": halo,
            "halo_activity": activity,
            "pearls": pearls,
            "trial40_turns_left": ts.get("trial40_turns_left", 0),
            "crucible_perks": ts.get("crucible_perks") or [],
            "party": party_summary,
            "hidden_gauges": {
                "route_label": route_label,
                "proj_40_crucible": proj_40_crucible,
                "ta_down_stacks": dict(self.ta_down_stacks),
                "ta_down_sources": {k: sorted(v) for k, v in self.ta_down_sources.items()},
                "oro_has_nia3": pf["oro_has_nia3"],
                "ougi": disp_ougi,
                "skill": disp_skill,
                "ougi_rem": max(0, self.THRESH_50M - disp_ougi),
                "skill_rem": max(0, self.THRESH_50M - disp_skill),
                "ougi_paused": bool(self.boss_hp_pct > 40.0 and self.omen_state == "active" and cat == "ougi"),
                "skill_paused": bool(self.boss_hp_pct > 40.0 and self.omen_state == "active" and cat == "skill"),
                "skill_grey_zone": self.skill_grey_zone,
                "hades_1074_active": pf["hades_1074_active"],
                "hades_main_cd": pf["hades_main_cd"],
                "hades_sup_cd": pf["hades_sup_cd"],
                "ch_s3_ok": pf["ch_s3_ok"],
                "ch_s3_cd": pf["ch_s3_cd"],
                "fc_gauge": self.fc_gauge,
                "ougi_setting_on": self.special_skill_flag == 0,
                "s000_state": pf["s000_state"],
                "mc_crests": pf["mc_crests"],
                "zosimos_cnt": pf["zosimos_cnt"],
                "oro_karma": pf["oro_karma"],
                "phase_unit": pf["phase_unit"],
                "mc_double_strike": pf["mc_double_strike"],
                "oro_s1_active": pf["oro_s1_active"],
                "chatra_counter_active": pf["chatra_counter_active"],
                "boss_has_hakuganshi": boss_has_hakuganshi,
                "aurora_bane_attack_danger": aurora_bane_attack_danger,
                "has_aurora_veil": has_aurora_veil,
                "summon_enable": self.summon_enable,
                "chat_temp_claimed": self.chat_temp_claimed or self.stamp_sent,
                "guard_applied_slots": list(turn_plan.guard_applied_slots),
                "guard_unavailable_positions": sorted(self.turn_guard_unavailable_positions),
                "turn_halo_sealed": bool(
                    self.turn_halo_sealed
                    or (
                        bool(self.party)
                        and all(
                            "1111" in (p.get("debuffs") or [])
                            for p in self.party
                            if p.get("alive", True) and int(p.get("hp") or 0) > 0 and str(p.get("name") or "") != "ティコ"
                        )
                    )
                ),
                "last_pkt_kind": self.last_pkt_kind,
                "last_pkt_ability_id": self.last_pkt_ability_id,
                "last_pkt_summon_id": self.last_pkt_summon_id,
                "last_pkt_has_steal_attack": self.last_pkt_has_steal_attack,
                "last_attack_had_ougi": self.last_attack_had_ougi,
                "backup_sent": self.backup_sent,
                "pearls_seen_monotonic": self.pearls_seen_monotonic,
                "pot_small": self.pot_small,
                "pot_large": self.pot_large,
                "min_hp_name": pf["min_hp_name"],
                "min_hp_pct": pf["min_hp_pct"],
                "est_max_boss_dmg": damage_forecast["max_est_dmg"],
                "est_threat_label": damage_forecast["threat_label"],
            },
            "damage_forecast": damage_forecast,
            "burst_push": burst_push,
            "what_if_off": what_off,
            "what_if_on": what_on,
            "recommendation": {
                "ougi_mode": ougi_mode,
                "headline": headline,
                "steps": steps,
                "reason": reason,
                "warnings": warnings,
                "tips": tips,
            },
            "action_plan": turn_plan.to_dict(),
        }


# ==============================================================================
# 离线回测工具：用真实录像 raw_packets.jsonl 逐回合检验优化器建议与 5000w 预测
# ==============================================================================

def backtest_record_dir(record_dir: str | Path) -> dict[str, Any]:
    """回放单场天元录像，记录每回合开局（动作前）优化器给出的完整建议与实际下回合对照。"""
    rdir = Path(record_dir)
    packets = load_raw_packets_jsonl(rdir / "raw_packets.jsonl")
    advisor = TengenLiveAdvisor()

    turn_snapshots: list[dict[str, Any]] = []
    captured_turns: set[int] = set()

    for pkt in packets:
        k = str(pkt.get("kind") or "")
        req = pkt.get("request") if isinstance(pkt.get("request"), dict) else {}
        res = pkt.get("response") if isinstance(pkt.get("response"), dict) else {}
        ts = str(pkt.get("ts") or "")

        advice = advisor.feed_packet(k, req, res, ts=ts)
        if k == "start" and advice["turn"] not in captured_turns:
            captured_turns.add(advice["turn"])
            turn_snapshots.append(json.loads(json.dumps(advice)))

    # 统计前 60% 5000w 预测对照（按实际选择关奥义/开奥义回查）
    return {
        "record_dir": str(rdir),
        "folder": rdir.name,
        "turns_count": len(turn_snapshots),
        "turns": turn_snapshots,
    }


def render_backtest_md(bt: dict[str, Any]) -> str:
    """将离线回测结果渲染为易读 Markdown，方便人工逐回合核对优化器算得准不准。"""
    lines = [
        f"# 天元实时打法优化器回测：{bt.get('folder', '')}",
        "",
        "| T | HP% / 阶段 / 龙气坩埚 | 予兆 | 隐形槽(奥/技) / FC / 000 | 关奥义A预测 | 开奥义A预测 | 优化器主建议 | 预警 |",
        "|---:|---|---|---|---|---|---|---|",
    ]
    for s in bt.get("turns") or []:
        hg = s.get("hidden_gauges") or {}
        rec = s.get("recommendation") or {}
        wo = s.get("what_if_off") or {}
        wn = s.get("what_if_on") or {}
        dr = "".join(f"{d['elem']}{d['lv']}" for d in (s.get("dragons") or []))
        st_parts = [f"{s.get('boss_hp_pct', 0):.1f}%", s.get("pair") or ""]
        if dr:
            st_parts.append(dr)
        if s.get("crucible_lv"):
            st_parts.append(f"坩{s['crucible_lv']}")
        if s.get("halo_lv"):
            st_parts.append(f"轮{s['halo_lv']}活{s.get('halo_activity', 0)}/6")
        hp_col = " ".join(x for x in st_parts if x)

        g_col = (
            f"{_fmt_w(hg.get('ougi', 0))}/{_fmt_w(hg.get('skill', 0))}"
            f" · FC{hg.get('fc_gauge', 0)}% · {hg.get('s000_state', '')}"
        )
        off_col = f"{wo.get('clear_status', '')} → {wo.get('next_omen', '')}".replace("|", "/")
        on_col = f"{wn.get('clear_status', '')} → {wn.get('next_omen', '')}".replace("|", "/")
        adv_col = f"[{rec.get('ougi_mode', '')}] {rec.get('headline', '')}".replace("|", "/")
        warn_col = " ; ".join(rec.get("warnings") or []).replace("|", "/") or "-"
        omen_col = (s.get("omen_text") or "-").replace("|", "/")
        lines.append(f"| {s.get('turn')} | {hp_col} | {omen_col} | {g_col} | {off_col} | {on_col} | {adv_col} | {warn_col} |")
    return "\n".join(lines) + "\n"
