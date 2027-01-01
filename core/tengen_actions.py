"""天元完全自动执行器：结构化动作指令协议（Action IR）与硬安全不变量校验器。

设计目标：
  - 将 TengenLiveAdvisor 的纯逻辑大脑与 Phase 3 纯 CDP 拟人键鼠执行器彻底解耦；
  - 同一套 TurnPlan / BotAction 同时驱动：
      1. 离线 28 场历史录像回测与安全红线校验；
      2. 「高难录像」Tab 实时动作队列预览（Dry-Run）；
      3. 单回合步进与全自动 CDP 执行器（支持混合队列 + 同步屏障闭环重算）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any

__all__ = [
    "ACTION_WAIT_ENTRY",
    "ACTION_SEND_STAMP",
    "ACTION_CAST_ABILITY",
    "ACTION_SUMMON",
    "ACTION_CAST_FC",
    "ACTION_USE_POTION",
    "ACTION_SET_GUARD",
    "ACTION_SET_OUGI",
    "ACTION_BACKUP_REQUEST",
    "ACTION_WAIT_PEARLS",
    "ACTION_ATTACK",
    "ACTION_PAUSE_ALERT",
    "TERMINAL_ACTIONS",
    "BotAction",
    "TurnPlan",
    "parse_omen_remaining_count",
    "validate_turn_plan",
]

_NUM_RE = re.compile(r"(\d+)")


def parse_omen_remaining_count(omen_text: str) -> int | None:
    """精确提取予兆剩余需求数（区分 '3回攻撃18回'->18、'3回攻撃4回'->4、'200万ダメ9ヒット'->9）。"""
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

ACTION_WAIT_ENTRY = "wait_entry"
ACTION_SEND_STAMP = "send_stamp"
ACTION_CAST_ABILITY = "cast_ability"
ACTION_SUMMON = "summon"
ACTION_CAST_FC = "cast_fc"
ACTION_USE_POTION = "use_potion"
ACTION_SET_GUARD = "set_guard"
ACTION_SET_OUGI = "set_ougi"
ACTION_BACKUP_REQUEST = "backup_request"
ACTION_WAIT_PEARLS = "wait_pearls"
ACTION_ATTACK = "attack"
ACTION_PAUSE_ALERT = "pause_alert"

TERMINAL_ACTIONS = frozenset({
    ACTION_WAIT_ENTRY,
    ACTION_WAIT_PEARLS,
    ACTION_ATTACK,
    ACTION_PAUSE_ALERT,
})


@dataclass
class BotAction:
    """单条可由 CDP 执行器执行的原子操作指令。"""

    kind: str
    label: str
    reason: str = ""
    barrier: bool = True

    # 角色技能字段
    char_slot: int | None = None      # 前排视觉槽位 0..3（对应 .lis-character0..3）
    char_pos: int | None = None       # formation 原始位置（0,1,2,4,5...）
    char_name: str = ""
    skill_slot: int | None = None     # 技能槽位 1..4
    skill_id: str = ""
    skill_name: str = ""

    # 选队友 / 分支技能 / 解绑标记
    target_slot: int | None = None    # 目标队友前排视觉槽位 0..3（含绿药目标）
    target_pos: int | None = None     # 目标队友 formation 位置
    target_name: str = ""
    sub_choice: int | None = None     # 时龙 3-1=1 / 3-2=2（硬禁止 3-3 给主角）
    toggle_unbind: bool = False       # 0 妈 1 解绑主角

    # 召唤石字段
    summon_slot: int | str | None = None  # 1..5 或 "supporter"
    summon_id: str = ""
    summon_name: str = ""
    use_quick: bool = False           # 优先走 Q 召（如路西法）

    # 喝药字段
    potion_kind: str = ""             # "green" | "blue"

    # Guard 字段
    guard_mode: str = ""              # "single" | "all"
    guard_slots: list[int] = field(default_factory=list)
    guard_positions: list[int] = field(default_factory=list)

    # 奥义开关字段
    ougi_on: bool | None = None

    # 40% 六龙真玉等待字段
    non_dark_pearls: list[str] = field(default_factory=list)
    wait_min_sec: int = 0

    # 重异常报警字段
    alert_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TurnPlan:
    """当前状态快照下由 TengenLiveAdvisor 推导出的确定性回合执行计划。"""

    turn: int
    eligible: bool
    ougi_on: bool
    actions: list[BotAction] = field(default_factory=list)
    blocked_reason: str = ""
    guard_applied_slots: list[int] = field(default_factory=list)
    safety_invariants: list[str] = field(default_factory=list)

    @property
    def next_action(self) -> BotAction | None:
        return self.actions[0] if self.actions else None

    def to_dict(self) -> dict[str, Any]:
        nxt = self.next_action
        return {
            "turn": self.turn,
            "eligible": self.eligible,
            "ougi_on": self.ougi_on,
            "blocked_reason": self.blocked_reason,
            "guard_applied_slots": list(self.guard_applied_slots),
            "safety_invariants": list(self.safety_invariants),
            "next_action": nxt.to_dict() if nxt is not None else None,
            "actions": [a.to_dict() for a in self.actions],
        }


def validate_turn_plan(plan: dict[str, Any], advice: dict[str, Any]) -> list[str]:
    """对单回合 TurnPlan 执行全部天元硬安全红线与闭环终止性校验，返回违规说明列表（空=全通过）。"""
    violations: list[str] = []
    if not isinstance(plan, dict) or not isinstance(advice, dict):
        return ["plan/advice 必须为 dict"]

    actions = plan.get("actions") or []
    if not plan.get("eligible"):
        # 非暗书起源法师编成或未初始化：不得输出任何战斗点击指令（允许空列表或 pause_alert）
        non_pause = [a for a in actions if a.get("kind") != ACTION_PAUSE_ALERT]
        if non_pause:
            violations.append(f"ineligible 状态输出了非暂停动作: {[a.get('kind') for a in non_pause]}")
        return violations

    if not actions:
        violations.append("eligible 状态下 actions 不能为空（必须以终端动作收尾）")
        return violations

    last_kind = str(actions[-1].get("kind") or "")
    if last_kind not in TERMINAL_ACTIONS:
        violations.append(f"计划末尾动作非终端指令: {last_kind}")

    turn = int(advice.get("turn") or 1)
    raw_hp_pct = advice.get("boss_hp_pct")
    hp_pct = float(raw_hp_pct) if raw_hp_pct is not None else 100.0
    omen_cat = str(advice.get("omen_category") or "none")
    omen_state = str(advice.get("omen_state") or "none")
    omen_text = str(advice.get("omen_text") or "")
    halo_lv = int(advice.get("halo_lv") or 0)
    halo_activity = int(advice.get("halo_activity") or 0)
    hg = advice.get("hidden_gauges") or {}
    in_active_trial40 = (omen_cat == "trial40" and omen_state == "active")
    has_aurora_veil = bool(hg.get("has_aurora_veil"))
    summon_enable = bool(hg.get("summon_enable", True))
    ougi_setting_on = bool(hg.get("ougi_setting_on", False))
    pot_small = int(hg.get("pot_small") or 0)
    pot_large = int(hg.get("pot_large") or 0)
    fc_gauge = int(hg.get("fc_gauge") or 0)
    chat_temp_claimed = bool(hg.get("chat_temp_claimed", False))
    guard_applied = set(plan.get("guard_applied_slots") or [])

    # 提取 40% 真玉剩余 TA 数
    trial_rem = 18
    if in_active_trial40:
        parsed_rem = parse_omen_remaining_count(omen_text)
        if parsed_rem is not None:
            trial_rem = parsed_rem

    summon_cnt = 0
    green_cnt = 0
    blue_cnt = 0
    halo_ability_cnt = 0
    halo_sealed_after = False
    for idx, act in enumerate(actions):
        k = str(act.get("kind") or "")
        sk_name = str(act.get("skill_name") or "")
        char_name = str(act.get("char_name") or "")
        sum_name = str(act.get("summon_name") or "")
        sub = act.get("sub_choice")

        if k == ACTION_CAST_ABILITY:
            if halo_sealed_after:
                violations.append(f"[{idx}] 触发光轮第 6 技封技后不得再施放主动技能 {sk_name}")
            # 实包验证：0 妈 1 (阿頼耶識＋，0CD 技能) 不计入光轮活性计数
            if not ("阿頼耶識" in sk_name or ("レイ" in char_name and act.get("skill_slot") == 1)):
                halo_ability_cnt += 1
                if hp_pct <= 40.0 and halo_lv > 0 and (halo_activity + halo_ability_cnt) >= 6:
                    halo_sealed_after = True
            # 1. 严禁对主角施放时龙 3-3
            if "オロロジャイア" in char_name and sub == 3 and act.get("target_slot") == 0:
                violations.append(f"[{idx}] 严禁对主角施放时龙 3-3")
            # 1b. 时龙 3 变身后 (ヴィンケレ) 必须显式指定合法分支 sub_choice (1/2)
            if "ヴィンケレ" in sk_name and sub not in (1, 2):
                violations.append(f"[{idx}] 时龙 3 变身技 ヴィンケレ 缺少合法 sub_choice={sub}")
            # 2. T1 严禁按主 3（开局 8 刻印，按主 1 变身+主 1 红技后仅 9 刻印不会触发 2 动）
            if turn == 1 and ("ハイチェイサー" in sk_name or (act.get("char_slot") == 0 and act.get("skill_slot") == 3)):
                violations.append(f"[{idx}] T1 严禁按主角 3 (ハイチェイサー)")
            # 3. 40% 真玉试炼剩 <=4TA 严禁按暗牛 1（防 A 前偷跑提前解试炼吃极光之祸暴毙）
            if in_active_trial40 and trial_rem <= 4 and ("三思九丑" in sk_name or ("シャトラ" in char_name and act.get("skill_slot") == 1)):
                violations.append(f"[{idx}] 真玉试炼剩 {trial_rem}TA 严禁按暗牛 1 偷跑")
            # 3b. 40% 真玉试炼结束前（龙玉锁伤期）严禁按暗书 20 层大招（主角终极技）
            if in_active_trial40 and "アブスティエンス" in sk_name:
                violations.append(f"[{idx}] 40% 真玉试炼锁伤期严禁施放主角终极技 (ザ・ファイナル・アブスティエンス)")
            # 4. 極光の帳(3226) 在场严禁交 0妈3(白眼視)（弱体完全无效必 MISS）
            if has_aurora_veil and ("白眼視" in sk_name or ("レイ" in char_name and act.get("skill_slot") == 3)):
                violations.append(f"[{idx}] 極光の帳(3226) 在场严禁施放 0妈3(白眼視)")
            # 4b. 0妈2(解脱＋) 无存活后排完全无效且不进 CD，严禁施放
            if "解脱" in sk_name or ("レイ" in char_name and act.get("skill_slot") == 2):
                violations.append(f"[{idx}] 严禁施放 0妈2(解脱＋)（无存活后排无效且易死循环）")
            # 4c. 40% 18TA 真玉试炼期间严禁施放 0妈4(天の逆手)（跳 5T 解不了龙玉）
            if in_active_trial40 and ("天の逆手" in sk_name or ("レイ" in char_name and act.get("skill_slot") == 4)):
                violations.append(f"[{idx}] 40% 18TA/真玉试炼期间严禁施放 0妈4(天の逆手)")
            # 5. 选目标/分支/变身/解绑技能必须为同步屏障
            if (act.get("target_slot") is not None or sub is not None or act.get("toggle_unbind") or "アセンダンス" in sk_name) and not act.get("barrier"):
                violations.append(f"[{idx}] 特殊技能 {sk_name} 必须设置 barrier=True")

        elif k == ACTION_SUMMON:
            summon_cnt += 1
            if not summon_enable:
                violations.append(f"[{idx}] 本回合 summon_enable=False 却计划了召唤 {sum_name}")
            if not act.get("barrier"):
                violations.append(f"[{idx}] 召唤动作必须 barrier=True")
            # 6. 40% 真玉试炼严禁召 000 黑翼
            if in_active_trial40 and ("トリプルゼロ" in sum_name or act.get("summon_id") == "2040425000") and "黑翼" in str(hg.get("s000_state") or ""):
                violations.append(f"[{idx}] 40% 真玉试炼严禁召 000 黑翼强解")

        elif k == ACTION_CAST_FC:
            if fc_gauge < 100:
                violations.append(f"[{idx}] FC={fc_gauge}% < 100% 却计划了交 FC")

        elif k == ACTION_USE_POTION:
            pk = str(act.get("potion_kind") or "")
            if pk == "green":
                green_cnt += 1
                if act.get("target_slot") is None:
                    violations.append(f"[{idx}] 绿药缺少 target_slot")
            elif pk == "blue":
                blue_cnt += 1
            else:
                violations.append(f"[{idx}] 未知药水类型: {pk}")

        elif k == ACTION_SET_OUGI:
            if bool(act.get("ougi_on")) == ougi_setting_on:
                violations.append(f"[{idx}] 冗余奥义切换（当前已是 ougi_on={ougi_setting_on}）")

        elif k == ACTION_SET_GUARD:
            gslots = list(act.get("guard_slots") or [])
            if not gslots:
                violations.append(f"[{idx}] SET_GUARD 缺少 guard_slots")
            elif set(gslots).issubset(guard_applied):
                violations.append(f"[{idx}] 冗余 SET_GUARD（目标槽位 {gslots} 已全部处于 Guard 态）")

        elif k == ACTION_SEND_STAMP:
            if chat_temp_claimed:
                violations.append(f"[{idx}] 免费蓝药已领取却仍计划 SEND_STAMP")

    if summon_cnt > 1:
        violations.append(f"单回合计划了 {summon_cnt} 次召唤（GBF 每回合仅限 1 次）")
    if green_cnt > pot_small:
        violations.append(f"计划绿药次数 {green_cnt} 超过库存 {pot_small}")
    if blue_cnt > pot_large:
        violations.append(f"计划蓝药次数 {blue_cnt} 超过库存 {pot_large}")

    # 7. 40% 后光轮吃坩埚（满 6 技当回合封技）：允许受控触发第 6 技降层，但本回合绝不可超 6 技或在封技后再追加主动技
    if hp_pct <= 40.0 and halo_lv > 0 and (halo_activity + halo_ability_cnt) > 6:
        violations.append(f"光轮活性超限：当前 {halo_activity}/6 + 本回合计划 {halo_ability_cnt} 技 > 6（封技后不可再按技）")

    return violations
