"""天元（暗书起源法师 Solo）确定性回合动作编译器（TurnPlan Planner）。

将 TengenLiveAdvisor 实时计算出的状态特征（party_flags / What-If / damage_forecast / burst_push /
tengen_state）收口为单一、无歧义、可直接被 CDP 执行器消费的 TurnPlan / BotAction 序列。

核心原则（已对齐）：
  1. 稳健通关优先：致死保命严格遵循「免费减伤 / 路西法Q召 / 单人Guard(不破予兆) → 绿药(单人)/蓝药(多人)/时龙召 → 全员Guard」；
  2. 混合加速队列：常规无目标/无分支/非变身/非暗书第 3 技技能设置 barrier=False 允许快速排队；
     选队友 / 时龙分支 / 主角1变身 / 暗书第 3 技 / 召唤 / FC / 喝药 / 切奥义 / Guard / 表情 / Attack 均设 barrier=True；
  3. 闭环重算安全：每次回包同步后重算计划，天然容忍人工暂停插手与 F5 重建状态；
  4. 硬安全不变量：绝不输出时龙3-3给主角、T1主3、真玉≤4TA暗牛1偷跑、真玉期主角终极技/000黑翼、极光之账0妈3、光轮第6技封技后再按技、单回合双召唤。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .tengen_actions import (
    ACTION_ATTACK,
    ACTION_BACKUP_REQUEST,
    ACTION_CAST_ABILITY,
    ACTION_CAST_FC,
    ACTION_PAUSE_ALERT,
    ACTION_SEND_STAMP,
    ACTION_SET_GUARD,
    ACTION_SET_OUGI,
    ACTION_SUMMON,
    ACTION_USE_POTION,
    ACTION_WAIT_ENTRY,
    ACTION_WAIT_PEARLS,
    BotAction,
    TurnPlan,
    parse_omen_remaining_count,
)

if TYPE_CHECKING:
    from .tengen_advisor import TengenLiveAdvisor

__all__ = ["build_tengen_turn_plan"]

_PEARL_WAIT_SEC = 305  # 5 分钟 + 5s 缓冲，确保外 5 玉彻底过期后再 F5 校验


def _parse_rem(text: str) -> int | None:
    return parse_omen_remaining_count(text)


def build_tengen_turn_plan(
    advisor: TengenLiveAdvisor,
    *,
    pf: dict[str, Any],
    what_off: dict[str, Any],
    what_on: dict[str, Any],
    burst_push: dict[str, Any],
    damage_forecast: dict[str, Any],
    ougi_mode: str,
    will_eat_super: bool,
    boss_has_hakuganshi: bool,
    in_active_trial40: bool,
    aurora_bane_attack_danger: bool,
    has_aurora_veil: bool,
    unseen_pairs: list[str],
    allow_backup_at_40: bool = False,
) -> TurnPlan:
    """根据当前 TengenLiveAdvisor 完整状态生成本回合确定性执行计划。"""
    target_ougi_on = (ougi_mode == "开奥义")

    # 0. 硬前置门控：未初始化或非暗书起源法师编成绝不接管
    if not advisor.initialized:
        return TurnPlan(
            turn=advisor.turn,
            eligible=False,
            ougi_on=target_ougi_on,
            blocked_reason="尚未收到天元战斗 start.json",
        )
    if not advisor.is_dark_zosimos:
        return TurnPlan(
            turn=advisor.turn,
            eligible=False,
            ougi_on=target_ougi_on,
            blocked_reason="当前编成非暗书起源法师天元 Solo，禁止自动接管",
        )

    party = advisor.party or []
    guard_applied_positions = set(advisor.turn_guard_positions)
    guard_applied_slots = [
        idx for idx, p in enumerate(party)
        if p.get("pos") in guard_applied_positions and p.get("alive", True)
    ]
    guard_unavailable_positions = set(getattr(advisor, "turn_guard_unavailable_positions", set()) or set())
    guard_unavailable_slots = {
        idx for idx, p in enumerate(party)
        if p.get("pos") in guard_unavailable_positions and p.get("alive", True)
    }

    # 1. T1 进场门控：ティコ 仍在场时先等自动交换 ニーア 上场
    if advisor.turn == 1 and any(str(p.get("name") or "") == "ティコ" for p in party):
        return TurnPlan(
            turn=advisor.turn,
            eligible=True,
            ougi_on=False,
            actions=[
                BotAction(
                    kind=ACTION_WAIT_ENTRY,
                    label="等待缇可退场换妮娅",
                    reason="T1 开场 4 号位仍为 ティコ，待交换 ニーア 到位后再启动黄金轴",
                    barrier=True,
                )
            ],
            guard_applied_slots=guard_applied_slots,
            safety_invariants=["WAIT_TICO_SWAP"],
        )

    # 2. 重异常红线：非预期核心角色阵亡或失踪（排除 ティコ 与 ニーア 轴内献祭）
    #   - 40% 前 / 40%~15% 斩杀前：主角/暗牛/时龙/0妈任意暴毙立刻暂停报警（提示满 5 分钟解散）；
    #   - 进 15% 斩杀段后（hp_pct <= 15.0）：有人阵亡不停机，继续尽力输出；仅全队团灭时停机报警。
    hp_pct = float(advisor.boss_hp_pct)
    dead_core: list[str] = []
    alive_front_any = False
    for idx, p in enumerate(party):
        nm = str(p.get("name") or "")
        alive = bool(p.get("alive", True)) and int(p.get("hp") or 0) > 0
        if alive and nm != "ティコ":
            alive_front_any = True
        if idx == 0 and not alive:
            dead_core.append(nm or "主角")
        elif nm in ("シャトラ", "オロロジャイア", "レイ") and not alive:
            dead_core.append(nm)
    if not alive_front_any:
        return TurnPlan(
            turn=advisor.turn,
            eligible=True,
            ougi_on=target_ougi_on,
            blocked_reason="前排全员阵亡（团灭）",
            actions=[
                BotAction(
                    kind=ACTION_PAUSE_ALERT,
                    label="暂停报警：全队团灭",
                    reason="前排全员阵亡，请确认满 5 分钟后解散",
                    barrier=True,
                    alert_code="PARTY_WIPED",
                )
            ],
            guard_applied_slots=guard_applied_slots,
            safety_invariants=["HARD_STOP_PARTY_WIPED"],
        )
    if dead_core and hp_pct > 15.0:
        who = "、".join(dead_core)
        stage_lbl = "40%前" if hp_pct > 40.0 else "40%~15%阶段"
        return TurnPlan(
            turn=advisor.turn,
            eligible=True,
            ougi_on=target_ougi_on,
            blocked_reason=f"检测到{stage_lbl}核心角色非预期阵亡：{who}",
            actions=[
                BotAction(
                    kind=ACTION_PAUSE_ALERT,
                    label=f"暂停报警：核心角色阵亡({who})",
                    reason=f"{stage_lbl}核心角色阵亡({who})，已停机等待确认满 5 分钟解散",
                    barrier=True,
                    alert_code="UNEXPECTED_DEATH",
                )
            ],
            guard_applied_slots=guard_applied_slots,
            safety_invariants=["HARD_STOP_UNEXPECTED_DEATH"],
        )

    # ---------------- 内部规划上下文与防呆辅助 ----------------
    ts = advisor.tengen_state
    pair = str(ts.get("pair") or "")
    dragons: dict[str, int] = dict(ts.get("dragons") or {})
    crucible = int(ts.get("crucible_lv") or 0)
    halo = int(ts.get("halo_lv") or 0)
    activity = int(ts.get("halo_activity") or 0)
    pearls: list[str] = list(ts.get("pearls") or [])
    non_dark_pearls = [p for p in pearls if p != "暗"]
    cat = str(advisor.omen_info.get("category") or "none")
    code = str(advisor.omen_info.get("code") or "")
    rem = _parse_rem(advisor.omen_text)
    in_40_entry = (39.5 <= hp_pct <= 40.5 and cat == "none" and not pearls and halo == 0)

    actions: list[BotAction] = []
    safety_invariants: list[str] = []
    if advisor.turn == 1:
        safety_invariants.append("FORBID_T1_MC_S3")
    if in_active_trial40:
        safety_invariants.append("FORBID_000_BLACK")
        safety_invariants.append("FORBID_REI_S4_TRIAL40")
        safety_invariants.append("FORBID_TRIAL40_MC_FINAL")
        if (rem or 18) <= 4:
            safety_invariants.append("FORBID_CHATRA_S1_FINISH")
    if pf.get("rei_in_front"):
        safety_invariants.append("FORBID_REI_S2_SWAP")
    if has_aurora_veil:
        safety_invariants.append("FORBID_REI_S3_AURORA_VEIL")
    if hp_pct <= 40.0 and halo > 0:
        safety_invariants.append(f"HALO_ACTIVITY_{activity}/6")

    planned_skill_keys: set[tuple[int, int]] = set()
    planned_abilities = 0
    planned_halo_abilities = 0
    alive_front_init = [p for p in party if p.get("alive", True) and int(p.get("hp") or 0) > 0 and str(p.get("name") or "") != "ティコ"]
    halo_sealed_this_turn = bool(
        getattr(advisor, "turn_halo_sealed", False)
        or (alive_front_init and all("1111" in (p.get("debuffs") or []) for p in alive_front_init))
    )
    planned_oro_3_2 = False
    sim_zosimos_cnt = int(pf.get("zosimos_cnt") or 0)
    planned_summon = not bool(advisor.summon_enable)
    planned_summon_kind = ""
    planned_fc = False
    planned_ch3 = bool(pf.get("chatra_counter_active"))
    planned_all_guard = False
    planned_guard_slots: set[int] = set(guard_applied_slots)
    sim_pot_small = int(advisor.pot_small)
    sim_pot_large = int(advisor.pot_large)
    sim_hp: dict[int, int] = {
        idx: int(p.get("hp") or 0) for idx, p in enumerate(party)
    }
    sim_hpmax: dict[int, int] = {
        idx: max(1, int(p.get("hpmax") or 1)) for idx, p in enumerate(party)
    }

    def _alive_slots() -> list[int]:
        return [
            idx for idx, p in enumerate(party)
            if p.get("alive", True) and int(p.get("hp") or 0) > 0 and str(p.get("name") or "") != "ティコ"
        ]

    def _find_char(name_kw: str, *, slot_hint: int | None = None) -> tuple[int | None, dict[str, Any] | None]:
        if slot_hint is not None and 0 <= slot_hint < len(party):
            p = party[slot_hint]
            if p.get("alive", True) and (not name_kw or name_kw in str(p.get("name") or "")):
                return slot_hint, p
        for idx, p in enumerate(party):
            if not p.get("alive", True):
                continue
            if name_kw and name_kw in str(p.get("name") or ""):
                return idx, p
        return None, None

    def _find_usable_skill(
        char_slot: int | None,
        char_obj: dict[str, Any] | None,
        name_kw: str,
        fallback_slot: int = 0,
    ) -> dict[str, Any] | None:
        if char_slot is None or not char_obj:
            return None
        skills = char_obj.get("skills") or []
        for sk in skills:
            if name_kw and name_kw in str(sk.get("name") or ""):
                sk_slot = int(sk.get("slot") or 0)
                if sk.get("usable") and (char_slot, sk_slot) not in planned_skill_keys:
                    return sk
                return None
        if fallback_slot > 0:
            for sk in skills:
                if int(sk.get("slot") or 0) == fallback_slot:
                    sk_slot = int(sk.get("slot") or 0)
                    if sk.get("usable") and (char_slot, sk_slot) not in planned_skill_keys:
                        return sk
                    return None
        return None

    def _blue_pot_heal_ratio(slot: int) -> float:
        """天元 40% 后受 1524(回復性能DOWN -30%) 影响，实测蓝药仅回 35% HPMax，非 50%。"""
        if 0 <= slot < len(party):
            dbs = party[slot].get("debuffs") or []
            if any(str(d).startswith("1524") for d in dbs):
                return 0.35
        return 0.35 if hp_pct <= 40.0 else 0.50

    def _halo_6th_plain_dmg(will_have_ch3: bool) -> dict[int, int]:
        """计算触发光轮第 6 技（吃坩埚）瞬间的逐人无属性白字：有暗牛 3 援护时主/牛各 4w、后排 0；否则全队各 2w。"""
        out: dict[int, int] = {}
        for sl in _alive_slots():
            if will_have_ch3:
                is_front = (sl == 0 or "シャトラ" in str(party[sl].get("name") or ""))
                out[sl] = 40_000 if is_front else 0
            else:
                out[sl] = 20_000
        return out

    def _prepare_for_halo_6th_skill(*, will_have_ch3: bool, mandatory: bool) -> bool:
        """在按下触发吃坩埚的第 6 技前，校验全队不会当场被 2w/4w 白字炸死；不够血先尝试 Q 路/吃药抬血。"""
        plain_map = _halo_6th_plain_dmg(will_have_ch3)

        def _plain_lethal_slots() -> list[int]:
            return [
                sl for sl, dmg in plain_map.items()
                if dmg > 0 and sim_hp.get(sl, 0) <= dmg + 3_000
            ]

        bad = _plain_lethal_slots()
        if not bad:
            return True

        # 15% 斩杀段吃坩埚前若仅 1 人低于白字线、但吃白字后另有队友也落入 Boss 普攻致死线，
        # 直接改喝 1 瓶蓝药一步全抬，避免先喂绿药再立刻补喝蓝药的双重浪费！
        est_by_slot: dict[int, int] = {}
        for _c in damage_forecast.get("chars") or []:
            _sl, _ = _find_char(str(_c.get("name") or ""))
            if _sl is not None:
                est_by_slot[_sl] = int(_c.get("est_dmg") or 0)

        def _post_plain_lethal_cnt() -> int:
            cnt = 0
            for _sl, _dmg in plain_map.items():
                _est = est_by_slot.get(_sl, 0)
                _after = sim_hp.get(_sl, 0) - _dmg
                if _after <= 3_000 or (_est > 0 and (_after - _est <= 4_000 or _after <= int(_est * 1.08))):
                    cnt += 1
            return cnt

        # 若为非必解主动吃坩埚，先预判即使全交现有回血/药水是否够抗白字，不够则不浪费药水直接放弃
        if not mandatory:
            sim_test = dict(sim_hp)
            if pf.get("luci_ok") and not planned_summon:
                for s_idx in _alive_slots():
                    sim_test[s_idx] = min(sim_hpmax[s_idx], sim_test[s_idx] + 6_500)
            rem_bad = [sl for sl, dmg in plain_map.items() if dmg > 0 and sim_test.get(sl, 0) <= dmg + 3_000]
            ts_small, ts_large = sim_pot_small, sim_pot_large
            if len(rem_bad) == 1 and ts_small > 0:
                sim_test[rem_bad[0]] = sim_hpmax[rem_bad[0]]
                ts_small -= 1
                rem_bad = [sl for sl, dmg in plain_map.items() if dmg > 0 and sim_test.get(sl, 0) <= dmg + 3_000]
            while rem_bad and ts_large > 0:
                for s_idx in _alive_slots():
                    sim_test[s_idx] = min(sim_hpmax[s_idx], sim_test[s_idx] + int(sim_hpmax[s_idx] * _blue_pot_heal_ratio(s_idx)))
                ts_large -= 1
                rem_bad = [sl for sl, dmg in plain_map.items() if dmg > 0 and sim_test.get(sl, 0) <= dmg + 3_000]
            if rem_bad and pf.get("oro_summon_ok") and not planned_summon and not pf.get("luci_ok"):
                for s_idx in _alive_slots():
                    sim_test[s_idx] = sim_hpmax[s_idx]
                rem_bad = [sl for sl, dmg in plain_map.items() if dmg > 0 and sim_test.get(sl, 0) <= dmg + 3_000]
            while rem_bad and ts_small > 0:
                sim_test[rem_bad[0]] = sim_hpmax[rem_bad[0]]
                ts_small -= 1
                rem_bad = [sl for sl, dmg in plain_map.items() if dmg > 0 and sim_test.get(sl, 0) <= dmg + 3_000]
            if rem_bad:
                return False

        # 正式按先免费后药水顺序在按第 6 技前抬血过白字线
        if bad and pf.get("luci_ok") and not planned_summon:
            _add_summon("luci", label="Q召 路西法(吃坩埚前抬血)", reason="吃光轮第6技白字前先免费抬血")
            bad = _plain_lethal_slots()
        if bad and hp_pct <= 15.0 and sim_pot_large > 0 and _post_plain_lethal_cnt() >= 2:
            _add_potion("blue", reason="15%吃坩埚前多人将落入白字+普攻致死线，直接喝蓝药全队抬血")
            bad = _plain_lethal_slots()
        if len(bad) == 1 and sim_pot_small > 0:
            _add_potion("green", target_slot=bad[0], reason="吃坩埚白字前单人喂绿药")
            bad = _plain_lethal_slots()
        while bad and sim_pot_large > 0:
            if not _add_potion("blue", reason="吃坩埚白字前喝蓝药抬全队血"):
                break
            bad = _plain_lethal_slots()
        if bad and pf.get("oro_summon_ok") and not planned_summon:
            _add_summon("oro", label="召 时龙石(吃坩埚前全奶)", reason="吃光轮第6技白字前全队满血")
            bad = _plain_lethal_slots()
        while bad and sim_pot_small > 0:
            if not _add_potion("green", target_slot=bad[0], reason="吃坩埚白字前补绿药"):
                break
            bad = _plain_lethal_slots()
        return True if mandatory else (not bad)

    def _add_ability(
        char_kw: str,
        skill_kw: str,
        *,
        label: str = "",
        reason: str = "",
        char_slot_hint: int | None = None,
        fallback_slot: int = 0,
        target_kw: str = "",
        target_slot_hint: int | None = None,
        sub_choice: int | None = None,
        toggle_unbind: bool = False,
        force_barrier: bool = False,
        allow_trigger_halo: bool = False,
        halo_mandatory: bool = False,
    ) -> bool:
        nonlocal planned_abilities, planned_halo_abilities, halo_sealed_this_turn, planned_oro_3_2, sim_zosimos_cnt, planned_ch3
        c_slot, c_obj = _find_char(char_kw, slot_hint=char_slot_hint)
        sk = _find_usable_skill(c_slot, c_obj, skill_kw, fallback_slot=fallback_slot)
        if c_slot is None or c_obj is None or sk is None:
            return False

        sk_slot = int(sk.get("slot") or 0)
        sk_name = str(sk.get("name") or "")
        c_name = str(c_obj.get("name") or "")
        is_rei_s1 = ("阿頼耶識" in sk_name or ("レイ" in c_name and sk_slot == 1))

        # 硬安全不变量门控
        if advisor.turn == 1 and ("ハイチェイサー" in sk_name or (c_slot == 0 and sk_slot == 3)):
            return False
        if in_active_trial40 and (rem or 18) <= 4 and ("三思九丑" in sk_name or ("シャトラ" in c_name and sk_slot == 1)):
            return False
        if (in_active_trial40 or aurora_bane_attack_danger) and "アブスティエンス" in sk_name:
            return False
        if has_aurora_veil and ("白眼視" in sk_name or ("レイ" in c_name and sk_slot == 3)):
            return False
        if "解脱" in sk_name or ("レイ" in c_name and sk_slot == 2):
            return False
        if in_active_trial40 and ("天の逆手" in sk_name or ("レイ" in c_name and sk_slot == 4)):
            return False
        if "オロロジャイア" in c_name and sub_choice == 3 and target_slot_hint == 0:
            return False

        # 技能封印硬门控（跨 F5/重算防死磕弹窗）：
        # 吃光轮第 6 技后即使 halo 降为 0，本回合仍全队挂 1111(アビリティ封印)；单体被封技(1111)亦禁止施放
        char_debuffs = set(c_obj.get("debuffs") or [])
        if halo_sealed_this_turn or ("1111" in char_debuffs):
            return False

        # 光轮活性（吃坩埚）精准门控：
        # 1. 一旦本回合已触发第 6 技封技，任何技能（含 0 妈 1）均不可再追加；
        # 2. 0 妈 1 (阿頼耶識＋) 不计入光轮活性，未封技前自由放行；
        # 3. 即将触发第 6 技时，仅在 allow_trigger_halo=True 且通过 2w/4w 白字防炸死校验后放行。
        will_trigger_halo_6 = False
        will_have_ch3_on_halo = False
        if hp_pct <= 40.0 and halo > 0:
            if not is_rei_s1 and (activity + planned_halo_abilities) >= 5:
                if not allow_trigger_halo:
                    return False
                # 0 妈 1 不计光轮活性但吃坩埚后全队封技：若本计划已排了 0妈1 解绑换绑，绝不在同批追加第 6 技封技
                if any(a.toggle_unbind for a in actions):
                    return False
                will_have_ch3_on_halo = bool(planned_ch3 or ("猛夢丑" in sk_name))
                if not _prepare_for_halo_6th_skill(will_have_ch3=will_have_ch3_on_halo, mandatory=halo_mandatory):
                    return False
                will_trigger_halo_6 = True

        t_slot: int | None = None
        t_pos: int | None = None
        t_name = ""
        if target_kw or target_slot_hint is not None:
            t_slot, t_obj = _find_char(target_kw, slot_hint=target_slot_hint)
            if t_slot is None or t_obj is None:
                return False
            t_pos = int(t_obj.get("pos") or t_slot)
            t_name = str(t_obj.get("name") or "")

        is_transform = ("アセンダンス" in sk_name)
        mc1_to_halo5 = (
            c_slot == 0
            and sk_slot == 1
            and hp_pct <= 40.0
            and halo > 0
            and (activity + planned_halo_abilities) == 4
        )
        is_ch1_steal = ("三思九丑" in sk_name and bool(pf.get("ch_s1_has_steal_turn")))
        triggers_zosimos = (c_slot == 0 and (sim_zosimos_cnt + 1) >= 3)
        is_barrier = bool(
            force_barrier
            or is_transform
            or mc1_to_halo5
            or is_ch1_steal
            or triggers_zosimos
            or will_trigger_halo_6
            or (t_slot is not None)
            or (sub_choice is not None)
            or toggle_unbind
        )

        actions.append(
            BotAction(
                kind=ACTION_CAST_ABILITY,
                label=label or f"{c_name or f'位{c_slot+1}'}:{sk_name}",
                reason=reason,
                barrier=is_barrier,
                char_slot=c_slot,
                char_pos=int(c_obj.get("pos") or c_slot),
                char_name=c_name,
                skill_slot=sk_slot,
                skill_id=str(sk.get("id") or ""),
                skill_name=sk_name,
                target_slot=t_slot,
                target_pos=t_pos,
                target_name=t_name,
                sub_choice=sub_choice,
                toggle_unbind=toggle_unbind,
            )
        )
        planned_skill_keys.add((c_slot, sk_slot))
        planned_abilities += 1
        if not is_rei_s1:
            planned_halo_abilities += 1
        if c_slot == 0:
            sim_zosimos_cnt = 0 if triggers_zosimos else (sim_zosimos_cnt + 1)
        if "猛夢丑" in sk_name:
            planned_ch3 = True
        if "ヴィンケレ" in sk_name and sub_choice == 2:
            planned_oro_3_2 = True
        if will_trigger_halo_6:
            halo_sealed_this_turn = True
            for sl, dmg in _halo_6th_plain_dmg(will_have_ch3_on_halo).items():
                if dmg > 0:
                    sim_hp[sl] = max(1, sim_hp.get(sl, 1) - dmg)
        return True

    def _dump_ready_red_skills_before_mc4(*, for_5skills: bool = False) -> int:
        """按主角 4 (エーテル・ゼノグロシア) 刷新全队红技前，先把当前已就绪的红技用完以免白白浪费刷新。

        注意：40% 后光轮 6 技限速区（halo > 0）不随意多按技能以免撞 6 技上限。
        """
        if hp_pct <= 40.0 and halo > 0:
            return 0
        dumped = 0
        red_candidates: list[tuple[str, str, int | None, int, str]] = []
        if not pf.get("mc_has_oro_s1"):
            red_candidates.append(("", "エーテルブラスト", 0, 0, "主角1(主4刷红前先交)"))
        if for_5skills:
            red_candidates.append(("", "バースト", 0, 2, "主角2(主4刷红前先交)"))
        red_candidates.append(("シャトラ", "噴射水筒", None, 2, "暗牛2(主4刷红前先交)"))
        red_candidates.append(("オロロジャイア", "イアム", None, 2, "时龙2(主4刷红前先交)"))
        for c_kw, s_kw, c_hint, f_slot, lbl in red_candidates:
            if _add_ability(
                c_kw,
                s_kw,
                char_slot_hint=c_hint,
                fallback_slot=f_slot,
                label=lbl,
                reason="主角4刷新全队红技前先消耗当前可用红技，避免浪费刷新",
            ):
                dumped += 1
        return dumped

    def _add_oro_casa_s3(*, reason: str, force_barrier: bool = True, before_guard: bool = False) -> bool:
        """施放未变身的时龙 3 (カーザ・トラクト)：全队暗属性技能 -1T CD + 累攻防。

        严禁使用 fallback_slot=3，防止因果 Lv4 变身 ヴィンケレ・カルクルス 后无 sub_choice 误点。
        """
        if not pf.get("oro_s3_casa_ok"):
            return False
        oro_sl, _ = _find_char("オロロジャイア")
        if oro_sl is not None and oro_sl in guard_applied_slots:
            return False
        prev_len = len(actions)
        ok = _add_ability(
            "オロロジャイア",
            "カーザ",
            label="时龙3(全队-1CD)",
            reason=reason,
            fallback_slot=0,
            force_barrier=force_barrier,
        )
        if ok and before_guard and len(actions) == prev_len + 1:
            guard_idx = next((i for i, a in enumerate(actions[:-1]) if a.kind == ACTION_SET_GUARD), None)
            if guard_idx is not None:
                actions.insert(guard_idx, actions.pop())
        return ok

    def _find_ready_summon(kind_key: str) -> tuple[int | str, str, str, bool] | None:
        if planned_summon:
            return None
        for s in advisor.summons:
            raw_rc = s.get("recast")
            rc = 99 if raw_rc is None or raw_rc == "" else int(raw_rc)
            if rc != 0:
                continue
            sid = str(s.get("id") or "")
            sname = str(s.get("name") or "")
            slot = int(s.get("slot") or 0)
            is_q = bool(s.get("is_quick"))
            if kind_key == "000" and (sname == "トリプルゼロ" or sid == "2040425000"):
                if in_active_trial40 and pf.get("s000_black_available"):
                    return None
                return (slot, sid, sname or "トリプルゼロ", False)
            if kind_key == "sariel" and ("サリエル" in sname or sid in ("2040327000", "2040328000")):
                return (slot, sid, sname or "サリエル", False)
            if kind_key == "oro" and (sname == "オロロジャイア" or sid == "2040433000"):
                if advisor.oro_summon_used or rc >= 90000:
                    return None
                return (slot, sid, sname or "オロロジャイア", False)
            if kind_key == "luci" and (sname == "ルシフェル" or sid == "2040056000"):
                # 用户已在游戏内将 Q 召设为路西法；即使 start.json 未标 is_quick 也允许走 Q 召（执行器找不到 Q 召则回退召唤抽屉）
                return (slot, sid, sname or "ルシフェル", True if (is_q or True) else False)
            if kind_key == "hades" and (
                sname == "ハデス" or sid == "2040090000" or "ルール・オブ・ディシス" in sname or "ローズパレス" in sname
            ):
                return (slot, sid, sname or "ハデス", False)
        if kind_key == "hades" and pf.get("hades_sup_ok"):
            return ("supporter", advisor.supporter_id or "2040090000", advisor.supporter_name or "ハデス(友召)", False)
        return None

    def _add_summon(kind_key: str, *, label: str = "", reason: str = "") -> bool:
        nonlocal planned_summon, planned_summon_kind
        found = _find_ready_summon(kind_key)
        if found is None:
            return False
        slot, sid, sname, use_quick = found
        actions.append(
            BotAction(
                kind=ACTION_SUMMON,
                label=label or (f"Q召 {sname}" if use_quick else f"召 {sname}"),
                reason=reason,
                barrier=True,
                summon_slot=slot,
                summon_id=sid,
                summon_name=sname,
                use_quick=use_quick,
            )
        )
        planned_summon = True
        planned_summon_kind = kind_key
        if kind_key == "luci":
            for s_idx in _alive_slots():
                sim_hp[s_idx] = min(sim_hpmax[s_idx], sim_hp[s_idx] + 6_500)
        elif kind_key == "oro":
            for s_idx in _alive_slots():
                sim_hp[s_idx] = sim_hpmax[s_idx]
        return True

    def _add_fc(*, reason: str = "") -> bool:
        nonlocal planned_fc
        if planned_fc or advisor.fc_gauge < 100:
            return False
        actions.append(
            BotAction(
                kind=ACTION_CAST_FC,
                label="交 FC (Fatal Chain)",
                reason=reason,
                barrier=True,
            )
        )
        planned_fc = True
        return True

    def _add_potion(kind: str, *, target_slot: int | None = None, reason: str = "") -> bool:
        nonlocal sim_pot_small, sim_pot_large
        if kind == "green":
            if sim_pot_small <= 0 or target_slot is None or not (0 <= target_slot < len(party)):
                return False
            t_obj = party[target_slot]
            t_name = str(t_obj.get("name") or f"位{target_slot+1}")
            actions.append(
                BotAction(
                    kind=ACTION_USE_POTION,
                    label=f"绿药→{t_name}",
                    reason=reason,
                    barrier=True,
                    potion_kind="green",
                    target_slot=target_slot,
                    target_pos=int(t_obj.get("pos") or target_slot),
                    target_name=t_name,
                )
            )
            sim_pot_small -= 1
            sim_hp[target_slot] = sim_hpmax[target_slot]
            return True
        if kind == "blue":
            if sim_pot_large <= 0:
                return False
            actions.append(
                BotAction(
                    kind=ACTION_USE_POTION,
                    label="喝蓝药(全队回血)",
                    reason=reason,
                    barrier=True,
                    potion_kind="blue",
                )
            )
            sim_pot_large -= 1
            for s_idx in _alive_slots():
                sim_hp[s_idx] = min(sim_hpmax[s_idx], sim_hp[s_idx] + int(sim_hpmax[s_idx] * _blue_pot_heal_ratio(s_idx)))
            return True
        return False

    def _add_guard(slots: list[int], *, reason: str = "") -> bool:
        nonlocal planned_all_guard
        alive = _alive_slots()
        rei_sl, _ = _find_char("レイ")
        requested = [s for s in slots if s in alive]
        covers_all_alive = bool(alive) and set(alive).issubset(set(requested) | planned_guard_slots)
        # 0 妈 1 (阿頼耶識＋) 不计入光轮活性，只要本回合未触发吃坩埚封技即可解绑 Guard
        halo_allows_cast = (not halo_sealed_this_turn)

        # 0妈绑定主角时服务器返回 is_guard_unavailable=1（按钮 disabled 无法 Guard）：
        # 全员蹲 / 极光之祸 / 0妈自身面临致死时，优先先关 0妈1 解绑（barrier=True），
        # 下一步重算后 0妈恢复可防御态再一键全员 Guard，彻底杜绝 0妈裸吃伤害与 Guard 死锁！
        need_rei_unlink_for_guard = (
            rei_sl is not None
            and rei_sl in requested
            and rei_sl not in planned_guard_slots
            and bool(pf.get("rei_linked"))
            and not bool(advisor.turn_rei_unlinked)
            and bool(pf.get("rei_s1_ok"))
            and halo_allows_cast
            and (
                covers_all_alive
                or aurora_bane_attack_danger
                or any(sl == rei_sl for sl, _ in _remaining_lethal_slots())
            )
        )
        unlinked_rei_now = False
        if need_rei_unlink_for_guard:
            unlinked_rei_now = _add_ability(
                "レイ",
                "阿頼耶識",
                label="关0妈1(解绑以便Guard)",
                reason="0妈绑定主角时无法Guard，先解绑再安全Guard保命",
                fallback_slot=1,
                toggle_unbind=True,
                force_barrier=True,
            )

        # 若某角色确认不可防御（且未能通过上方解绑解除），从目标列表排除防死循环
        eff_unavail = set(guard_unavailable_slots)
        if rei_sl is not None and bool(pf.get("rei_linked")) and not unlinked_rei_now:
            eff_unavail.add(rei_sl)
        guardable_alive = [s for s in alive if s not in eff_unavail]
        wanted = [s for s in requested if s not in planned_guard_slots and s not in eff_unavail]
        if not wanted:
            if guardable_alive and set(guardable_alive).issubset(planned_guard_slots):
                planned_all_guard = True
            return False
        will_cover_all = bool(guardable_alive) and set(guardable_alive).issubset(planned_guard_slots | set(wanted)) and len(guardable_alive) >= 2
        mode = "all" if (will_cover_all and not planned_guard_slots) else "single"
        target_slots = list(guardable_alive) if mode == "all" else wanted
        target_positions = [int(party[s].get("pos") or s) for s in target_slots]
        if mode == "all":
            lbl = "全员 Guard"
        else:
            names = "、".join(str(party[s].get("name") or f"位{s+1}") for s in target_slots)
            lbl = f"单人 Guard({names})"
        actions.append(
            BotAction(
                kind=ACTION_SET_GUARD,
                label=lbl,
                reason=reason,
                barrier=True,
                guard_mode=mode,
                guard_slots=target_slots,
                guard_positions=target_positions,
            )
        )
        planned_guard_slots.update(target_slots)
        if guardable_alive and set(guardable_alive).issubset(planned_guard_slots):
            planned_all_guard = True
        return True

    def _add_burst_skills() -> None:
        """按 burst_push 推荐的最小加速组合逐个加入可用技能。"""
        for sk_lbl in burst_push.get("skills") or []:
            if "暗牛1" in sk_lbl:
                _add_ability("シャトラ", "三思九丑", label="暗牛1(加速冲线)", reason="加速压进下血线", fallback_slot=1)
            elif "主角3" in sk_lbl:
                _add_ability("", "ハイチェイサー", char_slot_hint=0, label="主角3(加速冲线)", reason="加速压进下血线", fallback_slot=3)
            elif "主角终极技" in sk_lbl:
                _add_ability("", "アブスティエンス", char_slot_hint=0, label="主角终极技(加速冲线)", reason="加速压进下血线")
            elif "主角1" in sk_lbl:
                _add_ability("", "エーテルブラスト", char_slot_hint=0, label="主角1(加速冲线)", reason="加速压进下血线", fallback_slot=1)
            elif "暗牛2" in sk_lbl:
                _add_ability("シャトラ", "噴射水筒", label="暗牛2(加速冲线)", reason="加速压进下血线", fallback_slot=2)
            elif "时龙2" in sk_lbl:
                _add_ability("オロロジャイア", "イアム", label="时龙2(加速冲线)", reason="加速压进下血线", fallback_slot=2)
            elif "主角2" in sk_lbl:
                _add_ability("", "バースト", char_slot_hint=0, label="主角2(加速冲线)", reason="加速压进下血线", fallback_slot=2)
            elif "召时龙" in sk_lbl:
                _add_summon("oro", label="召 时龙石(压线+续5T主角1)", reason="压线换阶段并解锁主角5Tアセンダンス・ブルー")
            elif "时龙3-2" in sk_lbl:
                _add_ability(
                    "オロロジャイア",
                    "ヴィンケレ",
                    label="时龙3-2→主角(3动加速)",
                    reason="加速压进下血线",
                    fallback_slot=3,
                    target_slot_hint=0,
                    sub_choice=2,
                )

    def _finalize_attack(ougi_on_final: bool, *, skip_survival: bool = False) -> TurnPlan:
        # 最终统一收口：致死保命层 → 奥义开关 → Attack
        if not skip_survival and not planned_all_guard:
            _apply_deterministic_survival(ougi_on_final)

        cur_ougi_on = (advisor.special_skill_flag == 0)
        if cur_ougi_on != ougi_on_final:
            actions.append(
                BotAction(
                    kind=ACTION_SET_OUGI,
                    label="切换 开奥义" if ougi_on_final else "切换 关奥义",
                    reason=f"当前奥义={'开' if cur_ougi_on else '关'}，目标={'开' if ougi_on_final else '关'}",
                    barrier=True,
                    ougi_on=ougi_on_final,
                )
            )
        actions.append(
            BotAction(
                kind=ACTION_ATTACK,
                label="点击 Attack",
                reason="推进回合",
                barrier=True,
            )
        )
        return TurnPlan(
            turn=advisor.turn,
            eligible=True,
            ougi_on=ougi_on_final,
            actions=actions,
            guard_applied_slots=guard_applied_slots,
            safety_invariants=safety_invariants,
        )

    def _effective_slot_est(slot: int, c: dict[str, Any], *, assume_guard: bool = False) -> int:
        is_unrev = bool(damage_forecast.get("is_unrevivable"))
        est = int(c.get("est_dmg") or 0)
        # 若本回合新开了暗牛 3，则非不可复活白字场景下后排承伤归 0
        if planned_ch3 and not pf.get("chatra_counter_active") and not is_unrev and slot >= 2:
            est = 0
        if (assume_guard or slot in planned_guard_slots) and not is_unrev:
            # 实机验证（160110 T34 暗牛 1.13w Guard 吃 1.18w 死 / 161904 T33 暗牛 1.7w Guard 吃 1.79w 死、
            # T34 时龙 1.4w Guard 吃 1.59w 死）：40% 后光轮普攻无视全属减免，Guard 承伤约 48%，绝不能当 0 伤跳过！
            guard_mult = 0.48 if (hp_pct < 40.0 and not aurora_bane_attack_danger) else 0.25
            est = int(est * guard_mult)
        return est

    def _is_slot_lethal(slot: int, c: dict[str, Any], *, assume_guard: bool = False) -> bool:
        est = _effective_slot_est(slot, c, assume_guard=assume_guard)
        hp_now = sim_hp.get(slot, int(c.get("hp") or 0))
        rem_hp = hp_now - est
        return est > 0 and (rem_hp <= 4_000 or hp_now <= int(est * 1.08))

    def _remaining_lethal_slots() -> list[tuple[int, dict[str, Any]]]:
        """根据本回合已规划的 暗牛3 / Guard / 治疗 重算仍处于致死线的存活角色。"""
        out: list[tuple[int, dict[str, Any]]] = []
        for c in damage_forecast.get("chars") or []:
            cname = str(c.get("name") or "")
            if cname == "ニーア":
                continue
            slot, _obj = _find_char(cname)
            if slot is None:
                continue
            if _is_slot_lethal(slot, c):
                out.append((slot, c))
        return out

    def _can_bind_rei_s1() -> bool:
        """判断是否安全补按 0妈1→主角(补2动)，彻底杜绝与解绑 Guard 互相乒乓死循环。"""
        if not pf.get("rei_in_front") or pf.get("mc_double_strike") or pf.get("rei_linked"):
            return False
        if halo_sealed_this_turn:
            return False
        unlinked_blocked = bool(advisor.turn_rei_unlinked) and not bool(getattr(advisor, "turn_rei_unlinked_from_oro", False))
        if unlinked_blocked or planned_all_guard or will_eat_super or aurora_bane_attack_danger:
            return False
        if code == "SKILL_5OUGI":
            return False
        rei_sl_chk, _ = _find_char("レイ")
        if rei_sl_chk is not None:
            if rei_sl_chk in planned_guard_slots:
                return False
            if any(sl == rei_sl_chk for sl, _ in _remaining_lethal_slots()):
                return False
        # 光5技能可用不足且本回合准备全员 Guard 时，禁止先套 0妈1 再立刻解绑
        if code == "OUGI_5SKILLS" and advisor.omen_state != "ended":
            need_sk_chk = rem or 5
            non_ult_chk = int(pf.get("usable_non_ult_skills_cnt") or 0)
            red_cd_chk = int(pf.get("red_skills_on_cd") or 0)
            can_mc4_chk = bool(pf.get("mc_ult_ok")) and (non_ult_chk + 1 + red_cd_chk) >= need_sk_chk
            can_last_chk = (not can_mc4_chk) and (bool(pf.get("rei_s4_ok")) or bool(pf.get("nia_s1_ok"))) and (non_ult_chk + 1) == need_sk_chk
            if non_ult_chk < need_sk_chk and not can_mc4_chk and not can_last_chk:
                light_lv_chk = dragons.get("光", 0)
                nxt_hp_chk = 80.0 if 80.0 < hp_pct <= 89.0 else (60.0 if 60.0 < hp_pct <= 69.0 else (40.0 if 40.0 < hp_pct <= 49.0 else 0.0))
                near_x_chk = (nxt_hp_chk > 0 and round(hp_pct - nxt_hp_chk, 2) <= 6.0) or what_off.get("hp_event") in ("切80%龙对", "切60%龙对", "40% 锁血进场")
                must_chk = light_lv_chk >= 2 or near_x_chk or (crucible + sum(dragons.values())) >= 10
                if not (must_chk and (pf.get("s000_black_ready") or pf.get("oro_ult_ready"))):
                    return False
        return True

    def _can_single_guard_safely(slot: int, ougi_on_final: bool) -> bool:
        """判断让该槽位单人 Guard 是否会破坏本回合正在解的予兆。"""
        if damage_forecast.get("is_unrevivable"):
            return False
        if will_eat_super or not advisor.omen_text or advisor.omen_state == "ended":
            return True
        if code == "SKILL_5OUGI" and ougi_on_final:
            return False
        if code == "OUGI_4TA" and not pf.get("mc_double_strike"):
            return False
        if code == "OMEN_DISPEL":
            # 3 驱散时 0 妈(slot 3)不提供驱散可安全单 Guard，时龙(slot 2)需打 TA 驱散除非已补够技能
            return slot == 3
        # 40Hit / 2500w / 满豆 / 90/70/50% / 36Hit / 10DB(0妈期主角2动) 后排 2/3 号位单 Guard 均不影响解予兆
        if slot >= 2 and (cat in ("ct", "hp", "post40") or code in ("OUGI_36HITS", "SKILL_10DB")):
            return True
        return False

    def _apply_deterministic_survival(ougi_on_final: bool) -> None:
        """稳健通关保命序：免费减伤/路西法Q召/单人Guard(不破予兆) → 绿药(单人)/蓝药(多人)/时龙召 → 全员Guard。"""
        # 15% 斩杀段药水不会继承到下一把：即使尚未跌破 4k 致死红线，只要有库存药水且有人残血/承伤余量不足，主动喝药满血冲刺！
        if (
            hp_pct <= 15.0
            and not will_eat_super
            and not aurora_bane_attack_danger
            and (sim_pot_large > 0 or sim_pot_small > 0)
        ):
            f15_low: list[int] = []
            for _c in damage_forecast.get("chars") or []:
                _cn = str(_c.get("name") or "")
                if _cn == "ニーア":
                    continue
                _sl, _ = _find_char(_cn)
                if _sl is None or _sl in planned_guard_slots:
                    continue
                _est = int(_c.get("est_dmg") or 0)
                if planned_ch3 and not pf.get("chatra_counter_active") and not damage_forecast.get("is_unrevivable") and _sl >= 2:
                    _est = 0
                if _est <= 0:
                    continue
                _hp = sim_hp.get(_sl, int(_c.get("hp") or 0))
                _hpmax = sim_hpmax.get(_sl, 1)
                if (_hp - _est) <= 18_000 or _hp <= int(_est * 1.45) or (_hp * 100 // _hpmax) <= 45:
                    f15_low.append(_sl)
            if f15_low:
                other_chipped = any(
                    sim_hp.get(_s, 0) * 100 // sim_hpmax.get(_s, 1) < 70
                    for _s in _alive_slots()
                    if _s not in f15_low
                )
                if sim_pot_large > 0 and (len(f15_low) >= 2 or sim_pot_small == 0 or (sim_pot_large >= 2 and other_chipped)):
                    _add_potion("blue", reason="15%斩杀段主动喝蓝药抬全队血线，不留药水直接全力冲刺")
                elif len(f15_low) == 1 and sim_pot_small > 0:
                    _add_potion("green", target_slot=f15_low[0], reason="15%斩杀段单人血线偏低，主动喂绿药保持满血输出")
                elif sim_pot_large > 0:
                    _add_potion("blue", reason="15%斩杀段主动喝蓝药保持安全血线")

        lethal = _remaining_lethal_slots()
        if not lethal:
            return

        # 1. Q 召路西法（零药水消耗 + 护盾回血）
        if pf.get("luci_ok") and not planned_summon:
            _add_summon("luci", label="Q召 路西法(致死保血)", reason="免费致死急救回血+护盾")
            lethal = _remaining_lethal_slots()
            if not lethal:
                return

        # 2. 暗牛 3 援护（仅限安全窗口：非不可复活白字、不撞 40% 双倍白字、未封技、非省 FC 避反击土FC 回合）
        avoid_ch3_counter = (code == "SKILL_FC" and will_eat_super and not what_off.get("hp_event") and not burst_push.get("can_push"))
        if (
            pf.get("ch_s3_ok")
            and not planned_ch3
            and not halo_sealed_this_turn
            and not damage_forecast.get("is_unrevivable")
            and not avoid_ch3_counter
            and not aurora_bane_attack_danger
            and (hp_pct > 44.5 or (15.0 < hp_pct < 40.0))
            and any(sl >= 2 for sl, _ in lethal)
        ):
            if _add_ability(
                "シャトラ",
                "猛夢丑",
                label="暗牛3(致死援护保后排)",
                reason="免费2T援护保后排0伤",
                fallback_slot=3,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                lethal = _remaining_lethal_slots()
                if not lethal:
                    return

        def _try_consumable_heal() -> list[tuple[int, dict[str, Any]]]:
            cur = _remaining_lethal_slots()
            if len(cur) == 1 and sim_pot_small > 0:
                _add_potion("green", target_slot=cur[0][0], reason="单人致死喂绿药")
                cur = _remaining_lethal_slots()
                if not cur:
                    return cur
            while cur and sim_pot_large > 0:
                if not _add_potion("blue", reason="致死预警喝蓝药抬全队血线"):
                    break
                cur = _remaining_lethal_slots()
                if not cur:
                    return cur
            if cur and pf.get("oro_summon_ok") and not planned_summon and (hp_pct <= 40.0 or len(cur) >= 2):
                _add_summon("oro", label="召 时龙石(全队满血急救)", reason="致死急救全奶")
                cur = _remaining_lethal_slots()
                if not cur:
                    return cur
            while cur and sim_pot_small > 0:
                if not _add_potion("green", target_slot=cur[0][0], reason="补喂绿药脱离致死线"):
                    break
                cur = _remaining_lethal_slots()
            return cur

        # 2b. 15% 斩杀段非硬吃特动：有库存药水/时龙召时优先喝药回血保输出，严禁拆 0妈1 降 DPS 去单人 Guard！
        if hp_pct <= 15.0 and not will_eat_super and not aurora_bane_attack_danger:
            lethal = _try_consumable_heal()
            if not lethal:
                return

        # 3. 单人 Guard（仅对不破予兆且 Guard 本身确实能保命的致死目标；残血到 Guard 仍会死时直接留给下方吃药，避免白蹲防仍暴毙）
        safe_guard_slots = [
            sl for sl, c in lethal
            if _can_single_guard_safely(sl, ougi_on_final) and not _is_slot_lethal(sl, c, assume_guard=True)
        ]
        if safe_guard_slots:
            _add_guard(safe_guard_slots, reason="单人Guard保命且不破坏当前予兆")
            lethal = _remaining_lethal_slots()
            if not lethal:
                return

        # 3b. 40% 后残血/致死保命：非極光の帳且非不可复活白字时，可视情况交 0妈3(白眼視) 让 Boss 属性伤害归 0 省药
        if (
            hp_pct < 40.0
            and pf.get("rei_s3_ok")
            and not halo_sealed_this_turn
            and not has_aurora_veil
            and not boss_has_hakuganshi
            and not damage_forecast.get("is_unrevivable")
        ):
            if _add_ability(
                "レイ",
                "白眼視",
                label="0妈3(40%后残血保命白眼視)",
                reason="40%后残血/致死保命：无极光之账时交白眼视使Boss属性伤归0省药",
                fallback_slot=3,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return

        # 4. 消耗品急救：单人致死优先绿药 → 多人致死或无绿药喝蓝药 → 时龙召全奶
        lethal = _try_consumable_heal()
        if not lethal:
            return

        # 5. 最后兜底：全员 Guard（仅当仍有未 Guard 的致死角色且非不可复活白字时；已全员/目标全在 Guard 内则不再牵连健康前排）
        if any(sl not in planned_guard_slots for sl, _ in lethal) and not damage_forecast.get("is_unrevivable"):
            _add_guard(_alive_slots(), reason="资源不足仍处致死线，全员 Guard 保命")

    # ==========================================================================
    # 按阶段生成确定性动作序列
    # ==========================================================================

    # ---- 分支 1：40% 锁血进场（HP ≈ 40%，无真玉无光轮） ----
    if in_40_entry:
        if not boss_has_hakuganshi:
            if not _add_ability("レイ", "白眼視", label="0妈3(白眼視)", reason="进40%锁血属性伤归0", fallback_slot=3, force_barrier=True):
                return TurnPlan(
                    turn=advisor.turn,
                    eligible=True,
                    ougi_on=False,
                    blocked_reason="进 40% 锁血时 0妈3(白眼視) 不可用",
                    actions=[
                        BotAction(
                            kind=ACTION_PAUSE_ALERT,
                            label="暂停报警：进40%无0妈3(白眼視)",
                            reason="40% 进场特动不可复活且无白眼视，需人工接管",
                            barrier=True,
                            alert_code="MISSING_REI_S3_40",
                        )
                    ],
                    guard_applied_slots=guard_applied_slots,
                    safety_invariants=safety_invariants,
                )
        # 精确校验 40% 不可复活白字血线
        plain_base = max(1, crucible) * 3_000
        def _below_40_line() -> list[int]:
            bad: list[int] = []
            for sl in _alive_slots():
                is_front = (sl == 0 or "シャトラ" in str(party[sl].get("name") or ""))
                need = (plain_base * 2 + 5_000) if (planned_ch3 and is_front) else (0 if (planned_ch3 and not is_front) else (plain_base + 5_000))
                if need > 0 and sim_hp.get(sl, 0) < need:
                    bad.append(sl)
            return bad

        endangered = _below_40_line()
        if endangered and pf.get("luci_ok") and not planned_summon:
            _add_summon("luci", label="Q召 路西法(40%抗白字)", reason="进40%前抬血抗无属性白字")
            endangered = _below_40_line()
        if len(endangered) == 1 and sim_pot_small > 0:
            _add_potion("green", target_slot=endangered[0], reason="进40%单人血量不足抗白字")
            endangered = _below_40_line()
        while endangered and sim_pot_large > 0:
            if not _add_potion("blue", reason="进40%全队抬血抗无属性白字"):
                break
            endangered = _below_40_line()
        if endangered and pf.get("oro_summon_ok") and not planned_summon:
            _add_summon("oro", label="召 时龙石(40%满血)", reason="进40%满血抗白字")
            endangered = _below_40_line()
        while endangered and sim_pot_small > 0:
            if not _add_potion("green", target_slot=endangered[0], reason="进40%补绿药抗白字"):
                break
            endangered = _below_40_line()

        # 若用尽全部治疗后仍有人低于致死白字（不可复活），触发暂停报警！
        fatal_after = [
            sl for sl in _alive_slots()
            if sim_hp.get(sl, 0) <= (
                (plain_base * 2 + 1_000) if (planned_ch3 and (sl == 0 or "シャトラ" in str(party[sl].get("name") or "")))
                else (0 if planned_ch3 else (plain_base + 1_000))
            )
        ]
        if fatal_after:
            who = "、".join(str(party[s].get("name") or f"位{s+1}") for s in fatal_after)
            return TurnPlan(
                turn=advisor.turn,
                eligible=True,
                ougi_on=False,
                blocked_reason=f"进 40% 白字不可复活且补血不足：{who}",
                actions=[
                    BotAction(
                        kind=ACTION_PAUSE_ALERT,
                        label=f"暂停报警：40%白字必死({who})",
                        reason="全部回血资源耗尽仍无法扛住 40% 无属性白字",
                        barrier=True,
                        alert_code="UNSURVIVABLE_40_WHITE",
                    )
                ],
                guard_applied_slots=guard_applied_slots,
                safety_invariants=safety_invariants,
            )
        if pf.get("oro_s3_casa_ok"):
            _add_oro_casa_s3(reason="进40%前时龙3(カーザ・トラクト)CD就绪，给全队技-1CD", force_barrier=True)
        if pf.get("luci_ok") and not planned_summon:
            _add_summon("luci", label="Q召 路西法(好了就点)", reason="进40%前路西法CD就绪，免费加血加盾")
        return _finalize_attack(False, skip_survival=True)

    # ---- 分支 2：40% 真玉试炼进行中（18TA / 18奥义） ----
    if in_active_trial40:
        if allow_backup_at_40 and (not advisor.is_trial_multi) and len(pearls) == 6 and not advisor.backup_sent:
            actions.append(
                BotAction(
                    kind=ACTION_BACKUP_REQUEST,
                    label="40% 自动开救援",
                    reason="六龙真玉已出现且开启了40%放野开关",
                    barrier=True,
                )
            )
        need_ta = rem or 18
        if need_ta <= 4 and non_dark_pearls:
            actions.append(
                BotAction(
                    kind=ACTION_WAIT_PEARLS,
                    label=f"原地等5分消外玉({''.join(non_dark_pearls)})",
                    reason=f"真玉试炼仅剩 {need_ta}TA，等外玉5分钟到期后直接关奥义平A无伤消极光之祸",
                    barrier=True,
                    non_dark_pearls=list(non_dark_pearls),
                    wait_min_sec=_PEARL_WAIT_SEC,
                )
            )
            return TurnPlan(
                turn=advisor.turn,
                eligible=True,
                ougi_on=False,
                actions=actions,
                guard_applied_slots=guard_applied_slots,
                safety_invariants=safety_invariants,
            )
        if need_ta > 4:
            if _can_bind_rei_s1():
                _add_ability(
                    "レイ", "阿頼耶識",
                    label="0妈1→主角(补2动)",
                    reason="真玉试炼确保主角2动刷TA",
                    fallback_slot=1,
                    target_slot_hint=0,
                )
            trial_left = int(ts.get("trial40_turns_left") or 6)
            ta_turns_needed = (need_ta + 3) // 4
            spare_turns = trial_left - ta_turns_needed
            wait_one_turn_for_s2 = (
                (not pf.get("mc_s2_ok"))
                and (not pf.get("mc_ougi_active"))
                and int(pf.get("mc_s2_cd") or 99) == 1
                and spare_turns >= 2
            )
            want_trial_ougi_fc = (
                advisor.fc_gauge < 100
                and spare_turns >= 1
                and int(what_on.get("ougis") or 0) >= 2
                and not wait_one_turn_for_s2
            )
            if want_trial_ougi_fc:
                if pf.get("mc_s2_ok") and not pf.get("mc_ougi_active"):
                    _add_ability(
                        "",
                        "バースト",
                        char_slot_hint=0,
                        label="主角2(真玉期双奥垫FC)",
                        reason=f"真玉试炼余{trial_left}T充裕，借主角2配队友开奥义垫高FC(当前{advisor.fc_gauge}%)方便40%后攒满",
                        fallback_slot=2,
                    )
                if pf.get("mc_s1_blast_ok") and not pf.get("mc_has_oro_s1"):
                    _add_ability("", "エーテルブラスト", char_slot_hint=0, label="主角1(真玉期推暗书)", reason="真玉试炼期无光轮限制，推暗书/刻印层数（严禁按20层主角终极技防锁伤浪费）", fallback_slot=0)
                if pf.get("oro_s1_ok"):
                    _add_ability("オロロジャイア", "ミスティカ", label="时龙1(真玉期续3280)", reason="真玉试炼期无光轮限速，好了就补满3280带进40%后稳解3驱散", fallback_slot=1)
                if pf.get("oro_s3_casa_ok"):
                    _add_oro_casa_s3(reason="真玉试炼期时龙3(カーザ・トラクト)CD就绪，加速全队技能CD", force_barrier=True)
                if pf.get("luci_ok") and not planned_summon:
                    _add_summon("luci", label="Q召 路西法(好了就点)", reason="真玉期路西法CD就绪，免费稳血+护盾")
                return _finalize_attack(True)
            # 仅剩 >=7TA 时才按暗牛 1 / 主角 3，防止 A 前偷跑或全队 2 动在外玉未消时提前解掉真玉试炼
            if need_ta >= 7 and pf.get("ch_s1_ok"):
                _add_ability("シャトラ", "三思九丑", label="暗牛1(刷TA)", reason=f"剩余{need_ta}TA安全加速", fallback_slot=1)
            if pf.get("mc_s3_ok") and int(pf.get("mc_crests") or 0) >= 10 and (not non_dark_pearls or need_ta >= 7):
                _add_ability("", "ハイチェイサー", char_slot_hint=0, label="主角3(刻印10再攻)", reason="加速刷TA", fallback_slot=3)
            # 时龙 3 变身(ヴィンケレ)全场仅 1 次，真玉试炼正常 4TA/回合即可轻松按部就班完成，平时绝不浪费在这里；
            # 仅当剩余 <=2T 且靠常规 4TA/T 算术上已无法完成、又无暗牛1/主角3时才紧急动用时龙 3-2。
            if (
                pf.get("oro_ult_ready")
                and trial_left <= 2
                and need_ta > trial_left * 4
                and not pf.get("ch_s1_ok")
                and not (pf.get("mc_s3_ok") and int(pf.get("mc_crests") or 0) >= 10)
            ):
                _add_ability(
                    "オロロジャイア", "ヴィンケレ",
                    label="时龙3-2→主角(紧急抢TA)",
                    reason=f"真玉仅剩{trial_left}T仍缺{need_ta}TA且无主3/牛1，紧急启用时龙3-2",
                    fallback_slot=3,
                    target_slot_hint=0,
                    sub_choice=2,
                )
            if pf.get("mc_s1_blast_ok") and not pf.get("mc_has_oro_s1"):
                _add_ability("", "エーテルブラスト", char_slot_hint=0, label="主角1(真玉期推暗书)", reason="真玉试炼期无光轮限制，推暗书/刻印层数（严禁按20层主角终极技防锁伤浪费）", fallback_slot=0)
            if pf.get("oro_s1_ok"):
                _add_ability("オロロジャイア", "ミスティカ", label="时龙1(真玉期续3280)", reason="真玉试炼期无光轮限速，好了就补满3280带进40%后稳解3驱散", fallback_slot=1)
            if pf.get("oro_s3_casa_ok"):
                _add_oro_casa_s3(reason="真玉试炼期时龙3(カーザ・トラクト)CD就绪，加速全队技能CD", force_barrier=True)
            if pf.get("luci_ok") and not planned_summon:
                _add_summon("luci", label="Q召 路西法(好了就点)", reason="真玉期路西法CD就绪，免费稳血+护盾")
        else:
            # need_ta <= 4 且外玉已全清：严禁按暗牛 1 偷跑与 20 层主角终极技(锁伤)，
            # 但本回合仍处于无光轮限速窗口，顺手续时龙1(3280进光轮)/主角1/时龙3与 Q 召路西法绝不空转！
            if pf.get("oro_s1_ok"):
                _add_ability("オロロジャイア", "ミスティカ", label="时龙1(真玉收尾续3280)", reason="真玉收尾无光轮限制，续满3280带进光轮备战3驱散", fallback_slot=1)
            if pf.get("mc_s1_blast_ok") and not pf.get("mc_has_oro_s1"):
                _add_ability("", "エーテルブラスト", char_slot_hint=0, label="主角1(真玉收尾推暗书)", reason="真玉收尾无光轮限制，推暗书层数进40%后", fallback_slot=0)
            if pf.get("oro_s3_casa_ok"):
                _add_oro_casa_s3(reason="真玉收尾时龙3(カーザ・トラクト)CD就绪，提前给全队技-1CD", force_barrier=True)
            if pf.get("luci_ok") and not planned_summon:
                _add_summon("luci", label="Q召 路西法(好了就点)", reason="真玉收尾路西法CD就绪，免费稳血+护盾带进光轮")
        return _finalize_attack(False)

    # ---- 分支 2.5：極光の禍(+250%攻)在场且 Boss 本回合将攻击 ----
    if aurora_bane_attack_danger:
        if non_dark_pearls:
            actions.append(
                BotAction(
                    kind=ACTION_WAIT_PEARLS,
                    label=f"原地等5分消外玉({''.join(non_dark_pearls)})",
                    reason="極光の禍在场且外玉未消，先等5分钟外玉消失再 Guard 过回合",
                    barrier=True,
                    non_dark_pearls=list(non_dark_pearls),
                    wait_min_sec=_PEARL_WAIT_SEC,
                )
            )
            return TurnPlan(
                turn=advisor.turn,
                eligible=True,
                ougi_on=False,
                actions=actions,
                guard_applied_slots=guard_applied_slots,
                safety_invariants=safety_invariants,
            )
        if advisor.omen_state != "active" or not advisor.omen_text or cat == "trial40":
            # 无予兆回合：先抬低血再全员 Guard 过回合消极光
            if int(pf.get("min_hp") or 0) < 60_000 and pf.get("luci_ok"):
                _add_summon("luci", label="Q召 路西法(极光保血)", reason="抬血再Guard")
            _add_guard(_alive_slots(), reason="極光の禍(+250%攻)未消，全员 Guard 无伤过回合")
            return _finalize_attack(False)
        else:
            # 顶着極光の禍解 40%~15% 予兆：后排时龙/0妈必须 Guard，3驱散只 Guard 0妈
            if code == "OMEN_DISPEL":
                if not what_off.get("will_clear"):
                    _add_ability("オロロジャイア", "ミスティカ", label="时龙1(补TA驱散)", fallback_slot=1)
                    _add_ability("シャトラ", "噴射水筒", label="暗牛2(+1驱)", fallback_slot=2)
                    _add_ability("オロロジャイア", "イアム", label="时龙2(+1驱)", fallback_slot=2)
                rei_sl, _ = _find_char("レイ")
                if rei_sl is not None:
                    _add_guard([rei_sl], reason="極光の禍在场，0妈单人 Guard 防秒杀")
            else:
                back_slots = [sl for sl in _alive_slots() if sl >= 2]
                if back_slots:
                    _add_guard(back_slots, reason="極光の禍在场，时龙与0妈 Guard 防三连秒杀")
            return _finalize_attack(False)

    def _try_active_eat_halo_crucible(*, for_finisher: bool = False) -> bool:
        """活性已达 5/6 时，主动挑选 1 个最高价值单技吃掉 1 层光轮（降光轮 -1 且重置活性回 0/6）。

        白字安全校验（无牛3全队2w / 有牛3主牛各4w后排0）在 _add_ability 内部自动执行；
        不够血会先尝试 Q 路/吃药抬血，实在抬不动则自动放弃。
        """
        if hp_pct > 40.0 or halo <= 0 or halo_sealed_this_turn:
            return False
        if (activity + planned_halo_abilities) != 5:
            return False

        # 1. 主角终极技（~8500w，压轴吃坩埚性价比最高）
        if pf.get("mc_final_ok"):
            if _add_ability(
                "",
                "アブスティエンス",
                char_slot_hint=0,
                label="主角终极技(压轴吃坩埚)",
                reason="活性5/6：压轴交20层大招打~8500w并吃掉1层光轮重置活性",
                fallback_slot=0,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True

        # 2. 主角 1 恰好触发暗书 3 技 カイロクメタIII（~5500w + 6DB + 1驱）
        if pf.get("mc_s1_blast_ok") and not pf.get("mc_has_oro_s1") and sim_zosimos_cnt == 2:
            if _add_ability(
                "",
                "エーテルブラスト",
                char_slot_hint=0,
                label="主角1(触暗书+吃坩埚)",
                reason="活性5/6：压轴按主角1触发暗书3技并吃掉1层光轮重置活性",
                fallback_slot=0,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True

        # 3. 暗牛 3（高光轮后排偏脆时压轴护航 2T 0伤；内部自动校验主/牛扛4w白字）
        if (
            not for_finisher
            and halo >= 4
            and pf.get("ch_s3_ok")
            and not planned_ch3
            and ((0 < int(pf.get("oro_hp") or 0) < 65_000) or (0 < int(pf.get("rei_hp") or 0) < 65_000))
        ):
            if _add_ability(
                "シャトラ",
                "猛夢丑",
                label="暗牛3(援护+吃坩埚)",
                reason=f"活性5/6：压轴开暗牛3护航2T并吃掉1层光轮重置活性（主牛校验4w白字）",
                fallback_slot=3,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True

        # 4. 暗牛 1（第 3 次起双人偷跑+回主牛血，或补叠层）
        if pf.get("ch_s1_ok"):
            if _add_ability(
                "シャトラ",
                "三思九丑",
                label="暗牛1(偷跑回血+吃坩埚)" if pf.get("ch_s1_has_steal_turn") else "暗牛1(叠层+吃坩埚)",
                reason="活性5/6：压轴按暗牛1打偷跑/回血并吃掉1层光轮重置活性",
                fallback_slot=1,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True

        # 5. 时龙 1 断档补 3280（防止下回合 3 驱散断档）
        if pf.get("oro_s1_ok") and not pf.get("oro_s1_active"):
            if _add_ability(
                "オロロジャイア",
                "ミスティカ",
                label="时龙1(补3280+吃坩埚)",
                reason="活性5/6：压轴补满3280备战3驱散并吃掉1层光轮重置活性",
                fallback_slot=1,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True

        # 6. 主角 1 常规压轴输出
        if pf.get("mc_s1_blast_ok") and not pf.get("mc_has_oro_s1"):
            if _add_ability(
                "",
                "エーテルブラスト",
                char_slot_hint=0,
                label="主角1(压轴吃坩埚)",
                reason="活性5/6：压轴按主角1推暗书输出并吃掉1层光轮重置活性",
                fallback_slot=0,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True

        # 7. 0 妈 4（推进 5T CD） / 斩杀段主角 3 / 红技兜底
        if pf.get("rei_s4_ok") and not in_active_trial40:
            if _add_ability(
                "レイ",
                "天の逆手",
                label="0妈4(推进5TCD+吃坩埚)",
                reason="活性5/6：压轴交0妈4推进5T CD并吃掉1层光轮重置活性",
                fallback_slot=4,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True
        if for_finisher and pf.get("mc_s3_ok") and int(pf.get("mc_crests") or 0) >= 10 and not planned_oro_3_2:
            if _add_ability(
                "",
                "ハイチェイサー",
                char_slot_hint=0,
                label="主角3(斩杀+吃坩埚)",
                reason="15%斩杀活性5/6：压轴交主角3全队2动并吃掉1层光轮",
                fallback_slot=3,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True
        if pf.get("ch_s2_ok") and (pf.get("oro_s1_active") or for_finisher):
            if _add_ability(
                "シャトラ",
                "噴射水筒",
                label="暗牛2(压轴吃坩埚)",
                reason="活性5/6：压轴交暗牛2补伤并吃掉1层光轮重置活性",
                fallback_slot=2,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True
        if pf.get("oro_s2_ok") and (pf.get("oro_s1_active") or for_finisher):
            if _add_ability(
                "オロロジャイア",
                "イアム",
                label="时龙2(压轴吃坩埚)",
                reason="活性5/6：压轴交时龙2补伤并吃掉1层光轮重置活性",
                fallback_slot=2,
                allow_trigger_halo=True,
                halo_mandatory=False,
            ):
                return True
        return False

    def _try_post40_filler_summons() -> None:
        """40% 后常规召唤空档利用：时龙石(按需) > Q 召路西法(好了就点) > 哈迪斯(1074断档) > 000白翼(黑翼已用完补伤)。"""
        if planned_summon:
            return
        if pf.get("luci_ok"):
            _add_summon("luci", label="Q召 路西法(好了就点)", reason="40%后路西法CD就绪，免费稳血+护盾")
            return
        if not pf.get("hades_1074_active") and pf.get("hades_ok"):
            _add_summon("hades", label="召 哈迪斯(1074续杯)", reason="40%后1074断档续杯+补伤，不空转召唤栏")
            return
        if advisor.triple_zero_used_black and pf.get("s000_white_ready"):
            _add_summon("000", label="召 000(白翼补伤)", reason="黑翼强解已用完，白翼12羽就绪顺手补伤")

    # ---- 分支 3：15%~0% 斩杀段（解除 15% 锁血后按固定顺序循环，与血量无关） ----
    if hp_pct <= 15.0:
        # 顺序 2~4 斩杀冲刺判断是否要打「时龙 3-2 → 主角 + 0妈1转套时龙」爆发
        mc_3x_cast_this_turn = any("フォルティス" in nm for nm in advisor.turn_cast_abilities)
        is_f15_rush_omen = (
            code in ("FINAL_SKILL_2000W", "SKILL_10DB")
            or cat == "hp"
            or (code in ("SKILL_FC", "FINAL_CA_2000W") and advisor.omen_state == "ended")
            or (advisor.omen_state != "active")
        )
        want_oro_3_2_burst = (
            is_f15_rush_omen
            and bool(pf.get("oro_ult_ready"))
            and not mc_3x_cast_this_turn
            and not halo_sealed_this_turn
            and (halo > 0 or sum(1 for ok in (pf.get("mc_s1_blast_ok"), pf.get("mc_s2_ok"), pf.get("mc_s3_ok")) if not ok) < 2)
        )

        # 若上一回合因时龙 3-2 把 0 妈 1 留在时龙身上，而本回合不再开 3-2：先解绑时龙准备切回主角
        if (
            not want_oro_3_2_burst
            and not mc_3x_cast_this_turn
            and pf.get("rei_linked")
            and pf.get("oro_double_strike")
            and not pf.get("mc_double_strike")
            and pf.get("rei_s1_ok")
            and not advisor.turn_rei_unlinked
            and not halo_sealed_this_turn
        ):
            _add_ability(
                "レイ",
                "阿頼耶識",
                label="关0妈1(解绑时龙切回主角)",
                reason="上回合时龙3-2结束，先解绑时龙再切回主角2动（0活性）",
                fallback_slot=1,
                toggle_unbind=True,
                force_barrier=True,
            )

        if not want_oro_3_2_burst and not mc_3x_cast_this_turn and _can_bind_rei_s1():
            _add_ability("レイ", "阿頼耶識", label="0妈1→主角(补2动)", fallback_slot=1, target_slot_hint=0)

        if code == "SKILL_FC":
            if advisor.omen_state != "ended":
                if advisor.fc_gauge >= 100:
                    _add_fc(reason="15% 锁血/顺序5交 FC")
                elif pf.get("s000_black_ready") and not planned_summon:
                    _add_summon(
                        "000",
                        label="召 000(黑翼强解15%锁血FC)",
                        reason=f"15%锁血缺FC({advisor.fc_gauge}%)，自动交000黑翼强解救场",
                    )
                elif not dead_core:
                    return TurnPlan(
                        turn=advisor.turn,
                        eligible=True,
                        ougi_on=False,
                        blocked_reason=f"15% 锁血需要 FC 但当前仅 {advisor.fc_gauge}%",
                        actions=[
                            BotAction(
                                kind=ACTION_PAUSE_ALERT,
                                label=f"暂停报警：15%锁血无FC({advisor.fc_gauge}%)",
                                reason="15% 锁血缺 FC 无法解，暂停人工接管",
                                barrier=True,
                                alert_code="MISSING_FC_15",
                            )
                        ],
                        guard_applied_slots=guard_applied_slots,
                        safety_invariants=safety_invariants,
                    )
                _try_post40_filler_summons()
                return _finalize_attack(False)
            # 15% 锁血 FC 已解除 ✓：不再白白直 A，落入下方斩杀输出逻辑全力推进！

        if code == "FINAL_CA_2000W" and advisor.omen_state != "ended":
            if pf.get("s000_black_ready") and not planned_summon:
                _add_summon("000", label="召 000(黑翼强解顺序1奥义)", reason="一键跳过 2000w 奥义")
                return _finalize_attack(False)
            if pf.get("mc_ougi_active"):
                _try_post40_filler_summons()
                return _finalize_attack(True)
            # 必解予兆允许触发第 6 技吃坩埚，并严格校验返回值绝不裸切开奥义送死！
            if pf.get("mc_s2_ok") and _add_ability(
                "",
                "バースト",
                char_slot_hint=0,
                label="主角2(顺序1双奥)",
                reason="15%后顺序1 2000w奥义必解：允许触发第6技吃坩埚保命",
                fallback_slot=2,
                allow_trigger_halo=True,
                halo_mandatory=True,
            ):
                _try_post40_filler_summons()
                return _finalize_attack(True)
            if pf.get("mc_ult_ok") and _add_ability(
                "",
                "ゼノグロシア",
                char_slot_hint=0,
                label="主角4(刷主角2)",
                reason="15%后顺序1 2000w奥义：刷新主角2",
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=True,
            ):
                _try_post40_filler_summons()
                return _finalize_attack(True)
            if pf.get("oro_ult_ready") and _add_ability(
                "オロロジャイア",
                "ヴィンケレ",
                label="时龙3-1→主角(刷主角2)",
                reason="15%后顺序1 2000w奥义急救：只按主角2，其余刷新技留后回合",
                fallback_slot=3,
                target_slot_hint=0,
                sub_choice=1,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=True,
            ):
                _try_post40_filler_summons()
                return _finalize_attack(True)
            if pf.get("rei_s3_ok") and _add_ability(
                "レイ",
                "白眼視",
                label="0妈3(白眼視硬吃顺序1奥义)",
                fallback_slot=3,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=True,
            ):
                _try_post40_filler_summons()
                return _finalize_attack(False)
            if dead_core:
                _try_post40_filler_summons()
                return _finalize_attack(False)
            return TurnPlan(
                turn=advisor.turn,
                eligible=True,
                ougi_on=False,
                blocked_reason="15%后顺序1 2000w奥义缺 000黑翼/主角2/刷新技能/0妈3",
                actions=[
                    BotAction(
                        kind=ACTION_PAUSE_ALERT,
                        label="暂停报警：顺序1 2000w奥义无解",
                        reason="核心资源均不可用或已封技，暂停等待人工判断",
                        barrier=True,
                        alert_code="CANNOT_SOLVE_12_CA",
                    )
                ],
                guard_applied_slots=guard_applied_slots,
                safety_invariants=safety_invariants,
            )

        # 顺序 2(2000w技伤) / 顺序 3(10DB) / 顺序 4(200w×10) / 已解 FC 的全力斩杀冲刺
        # 0 妈 1 (0活性) 换绑必须最先做，绝不能等前面按完会触发第 6 技封技的技能（如 アセンダンス5T）后被封技卡死！
        rei_swap_to_oro_step = False
        if want_oro_3_2_burst:
            rei_sl_b, _ = _find_char("レイ")
            oro_sl_b, _ = _find_char("オロロジャイア")
            can_swap_rei_to_oro = (
                rei_sl_b is not None
                and oro_sl_b is not None
                and rei_sl_b not in planned_guard_slots
                and bool(pf.get("rei_s1_ok"))
                and not halo_sealed_this_turn
            )
            if can_swap_rei_to_oro and pf.get("rei_linked") and not pf.get("oro_double_strike") and not advisor.turn_rei_unlinked:
                rei_swap_to_oro_step = _add_ability(
                    "レイ",
                    "阿頼耶識",
                    label="关0妈1(解绑主角转套时龙)",
                    reason="配合时龙3-2给主角3动，先解绑主角再把0妈2动转给时龙（0活性，须先于封技完成）",
                    fallback_slot=1,
                    toggle_unbind=True,
                    force_barrier=True,
                )
            elif can_swap_rei_to_oro and not pf.get("rei_linked"):
                rei_swap_to_oro_step = _add_ability(
                    "レイ",
                    "阿頼耶識",
                    label="0妈1→时龙(配时龙3-2白嫖2动)",
                    reason="主角本回合吃时龙3-2获3动，0妈2动先转给时龙（0活性，须先于封技完成）",
                    fallback_slot=1,
                    target_kw="オロロジャイア",
                    force_barrier=True,
                )

        if pf.get("mc_has_oro_s1") and not rei_swap_to_oro_step:
            _add_ability(
                "",
                "アセンダンス",
                char_slot_hint=0,
                label="主角1(アセンダンス5T)",
                reason="时龙召赋予1T涯て连接，立刻续上5T爆发Buff",
                fallback_slot=1,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=False,
            )

        # 时龙 3 斩杀期灵活调度：
        #   - 常规有光轮时优先「时龙 3-2 → 主角(3动, +1活性) + 0妈1转套时龙(2动, 0活性)」打 6TA + 触发主牛 4 动破限；
        #   - 光轮已清零且主角主力技大面积 CD 时可选「时龙 3-1 → 主角」刷双轮爆发。
        if want_oro_3_2_burst:
            if not rei_swap_to_oro_step and not any(a.toggle_unbind for a in actions):
                _add_ability(
                    "オロロジャイア",
                    "ヴィンケレ",
                    label="时龙3-2→主角(15%斩杀3动)",
                    reason="仅+1活性打出主角3动(6发暗书+3发时龙自动2技)并触发回合末主牛4动破限",
                    fallback_slot=3,
                    target_slot_hint=0,
                    sub_choice=2,
                    force_barrier=True,
                    allow_trigger_halo=True,
                    halo_mandatory=False,
                )
        elif (
            is_f15_rush_omen
            and pf.get("oro_ult_ready")
            and halo == 0
            and sum(1 for ok in (pf.get("mc_s1_blast_ok"), pf.get("mc_s2_ok"), pf.get("mc_s3_ok")) if not ok) >= 2
        ):
            _add_ability(
                "オロロジャイア",
                "ヴィンケレ",
                label="时龙3-1→主角(0光轮双轮斩杀)",
                reason="光轮已清零且主角技能CD，交时龙3-1刷双轮主角大爆发",
                fallback_slot=3,
                target_slot_hint=0,
                sub_choice=1,
                force_barrier=True,
            )

        # 斩杀段主力技能放开输出（活性 < 5 全部放行，到 5/6 时由压轴吃坩埚统一收口）
        if pf.get("mc_final_ok") and (halo == 0 or (activity + planned_halo_abilities) < 5):
            _add_ability("", "アブスティエンス", char_slot_hint=0, label="主角终极技(15%斩杀爆发)", reason="15%斩杀段单发~8500w全力压血", fallback_slot=0, force_barrier=True)
        if pf.get("mc_s1_blast_ok") and not pf.get("mc_has_oro_s1") and (halo == 0 or (activity + planned_halo_abilities) < 5):
            _add_ability(
                "",
                "エーテルブラスト",
                char_slot_hint=0,
                label="主角1(触暗书斩杀)" if sim_zosimos_cnt == 2 else "主角1(15%斩杀)",
                reason="15%斩杀段全力输出/触暗书",
                fallback_slot=0,
            )
        # 主角 3 (全队2动) 与时龙 3-2 (主角3动) 错开回合施放，连续两回合触发主牛 4 动破限！
        if (
            pf.get("mc_s3_ok")
            and int(pf.get("mc_crests") or 0) >= 10
            and not planned_oro_3_2
            and not mc_3x_cast_this_turn
            and (halo == 0 or (activity + planned_halo_abilities) < 5)
        ):
            _add_ability("", "ハイチェイサー", char_slot_hint=0, label="主角3(15%全队2动斩杀)", reason="与时龙3-2错开回合，全队2动续主牛4动破限", fallback_slot=3)
        if pf.get("ch_s1_ok") and (halo == 0 or (activity + planned_halo_abilities) < 5):
            _add_ability("シャトラ", "三思九丑", label="暗牛1(15%偷跑斩杀)", reason="15%斩杀段双人偷跑+回血抢输出", fallback_slot=1)
        if pf.get("oro_s1_ok") and not pf.get("oro_s1_active") and (halo == 0 or (activity + planned_halo_abilities) < 5):
            _add_ability("オロロジャイア", "ミスティカ", label="时龙1(断档补3280)", reason="15%后3280断档及时补满保自动2技输出", fallback_slot=1)
        if pf.get("oro_s3_casa_ok") and (halo == 0 or (activity + planned_halo_abilities) < 5):
            _add_oro_casa_s3(reason="时龙3(カーザ・トラクト)CD就绪，好了就放给全队技-1CD", force_barrier=True)
        if pf.get("rei_s4_ok") and (halo == 0 or (activity + planned_halo_abilities) < 5):
            _add_ability(
                "レイ",
                "天の逆手",
                label="0妈4(天の逆手-5TCD)",
                reason="推进5T CD加速斩杀循环",
                fallback_slot=4,
                force_barrier=True,
            )
        if cat == "hp" or code in ("FINAL_SKILL_2000W", "SKILL_10DB"):
            if pf.get("ch_s2_ok") and (halo == 0 or (activity + planned_halo_abilities) < 5):
                _add_ability("シャトラ", "噴射水筒", label="暗牛2(15%斩杀)", fallback_slot=2)
            if pf.get("oro_s2_ok") and (halo == 0 or (activity + planned_halo_abilities) < 5):
                _add_ability("オロロジャイア", "イアム", label="时龙2(15%斩杀)", fallback_slot=2)

        # 斩杀段若活性恰好在 5/6，压轴吃掉 1 层光轮重置活性并倾泻高价值大招
        _try_active_eat_halo_crucible(for_finisher=True)

        if pf.get("oro_summon_ok") and not pf.get("mc_ascendance_active") and not planned_summon:
            _add_summon("oro", label="召 时龙石(斩杀+全奶+5T主角1)", reason="15%斩杀段交时龙石全奶并续5Tアセンダンス・ブルー")
        _try_post40_filler_summons()
        return _finalize_attack(target_ougi_on)

    # ---- 分支 4：40%~15% 光轮交替循环（特动 ↔ 无特动） ----
    if hp_pct < 40.0:
        # 0 妈 1 (0活性) 解绑/补绑必须先于任何可能触发第 6 技封技的技能（如 アセンダンス5T / 吃坩埚技）完成！
        if (
            pf.get("rei_linked")
            and pf.get("oro_double_strike")
            and not pf.get("mc_double_strike")
            and pf.get("rei_s1_ok")
            and not advisor.turn_rei_unlinked
            and not halo_sealed_this_turn
        ):
            _add_ability(
                "レイ",
                "阿頼耶識",
                label="关0妈1(解绑时龙切回主角)",
                reason="恢复主角2动（0活性，须先于封技完成）",
                fallback_slot=1,
                toggle_unbind=True,
                force_barrier=True,
            )
        if _can_bind_rei_s1():
            _add_ability("レイ", "阿頼耶識", label="0妈1→主角(补2动)", fallback_slot=1, target_slot_hint=0)

        if pf.get("mc_has_oro_s1") and not any(a.toggle_unbind for a in actions):
            _add_ability(
                "",
                "アセンダンス",
                char_slot_hint=0,
                label="主角1(アセンダンス5T)",
                reason="时龙召赋予1T涯て连接，立刻续上5T爆发Buff",
                fallback_slot=1,
                force_barrier=True,
                allow_trigger_halo=True,
                halo_mandatory=False,
            )

        # 临近 15% 锁血前攒满 FC
        if (
            hp_pct <= 22.0
            and advisor.fc_gauge < 100
            and target_ougi_on
            and pf.get("mc_s2_ok")
            and not pf.get("mc_ougi_active")
            and (halo == 0 or (activity + planned_halo_abilities) < 5)
        ):
            _add_ability("", "バースト", char_slot_hint=0, label="主角2(进15%前双奥补满FC)", reason=f"临近15%锁血且FC仅{advisor.fc_gauge}%，补主角2双奥冲满FC", fallback_slot=2)

        # 3 驱散满豆：必解予兆允许触发第 6 技吃坩埚，绝不因活性卡死吃特动！
        # 按缺口精确补驱散（平 A 暗牛+主角双 TA 稳定追发 1 次噴射水筒 = +1 驱），凑够即停手绝不白烧主角 2！
        if code == "OMEN_DISPEL" and advisor.omen_state != "ended" and not what_off.get("will_clear"):
            need_disp = rem or 3
            flat_disp = int(what_off.get("dispels") or 1)
            gap_disp = max(0, need_disp - flat_disp)
            if not _add_ability("オロロジャイア", "ミスティカ", label="时龙1(补TA驱散)", fallback_slot=1, allow_trigger_halo=True, halo_mandatory=True):
                if gap_disp > 0 and pf.get("ch_s1_ok") and pf.get("ch_s1_has_steal_turn") and pf.get("oro_s1_active"):
                    if _add_ability("シャトラ", "三思九丑", label="暗牛1(偷跑+2驱)", fallback_slot=1, force_barrier=True, allow_trigger_halo=True, halo_mandatory=True):
                        gap_disp -= 2
                if gap_disp > 0 and _add_ability("シャトラ", "噴射水筒", label="暗牛2(+1驱)", fallback_slot=2, allow_trigger_halo=True, halo_mandatory=True):
                    gap_disp -= 1
                if gap_disp > 0 and _add_ability("オロロジャイア", "イアム", label="时龙2(+1驱)", fallback_slot=2, allow_trigger_halo=True, halo_mandatory=True):
                    gap_disp -= 1
                if gap_disp > 0:
                    _add_ability("", "バースト", char_slot_hint=0, label="主角2(+3驱)", fallback_slot=2, allow_trigger_halo=True, halo_mandatory=True)

        # 特动 ↔ 无特动 交替节奏配额：
        #   - 无特动回合：常规点到 3/6 停手（给下回合满豆预留 3 个技能空位兜底最极限的断时龙1补3驱散）；
        #     但若进场已在 5/6，直接由下方 _try_active_eat_halo_crucible 主动吃掉 1 层光轮重置为 0/6 迎接下回合特动！
        #   - 特动回合（40Hit / 2500w / 已解3驱散，下回合固定无特动）：常规放开到 5/6，并可顺手吃坩埚压血提速！
        is_post40_omen_turn = (advisor.omen_state == "active" and bool(advisor.omen_text))
        normal_halo_cap = 5 if is_post40_omen_turn else 3

        def _within_post40_cap() -> bool:
            return halo == 0 or ((not halo_sealed_this_turn) and (activity + planned_halo_abilities) < normal_halo_cap)

        # 主角终极技 (ザ・ファイナル・アブスティエンス)：40% 真玉解完无锁伤，该放就放！
        if pf.get("mc_final_ok") and _within_post40_cap():
            _add_ability("", "アブスティエンス", char_slot_hint=0, label="主角终极技(40%后爆发)", reason="40%后无锁伤，单发~8500w加速压血", fallback_slot=0, force_barrier=True)

        # 0 妈 4 (天の逆手)：试炼结束后推进 5T CD 刷回全队技能与 Q 路
        if pf.get("rei_s4_ok") and not in_active_trial40 and _within_post40_cap():
            _add_ability(
                "レイ",
                "天の逆手",
                label="0妈4(天の逆手-5TCD)",
                reason="40%真玉试炼后无限制，推进5T CD刷回全队技能与召唤",
                fallback_slot=4,
                force_barrier=True,
            )

        # 高光轮主动暗牛 3 保后排血线
        if (
            halo >= 4
            and _within_post40_cap()
            and pf.get("ch_s3_ok")
            and not planned_ch3
            and ((0 < int(pf.get("oro_hp") or 0) < 65_000) or (0 < int(pf.get("rei_hp") or 0) < 65_000))
        ):
            _add_ability("シャトラ", "猛夢丑", label="暗牛3(高光轮2T援护)", reason=f"光轮Lv{halo}保后排0伤省药", fallback_slot=3)

        # 时龙 1（ミスティカ・オーラム＋）：3280 断档及时补满保自动2技输出与后续 3 驱散
        if pf.get("oro_s1_ok") and not pf.get("oro_s1_active") and _within_post40_cap():
            _add_ability(
                "オロロジャイア",
                "ミスティカ",
                label="时龙1(断档补3280)",
                reason="40%后3280断档，及时补满保攻击性能、自动2技与后续3驱散",
                fallback_slot=1,
            )

        # 暗牛 1（叠层或第 3 次起双人偷跑+回主牛血）：40% 后不再闲置，积极压血提速
        if pf.get("ch_s1_ok") and _within_post40_cap():
            _add_ability(
                "シャトラ",
                "三思九丑",
                label="暗牛1(40%后偷跑回血)" if pf.get("ch_s1_has_steal_turn") else f"暗牛1(第{int(pf.get('chatra_s1_casts') or 0) + 1}次叠层)",
                reason="40%后加速压血并顺手给主角/暗牛回血",
                fallback_slot=1,
            )

        # 主角 1 (エーテルブラストIV＋)：推暗书 3 技与输出
        if pf.get("mc_s1_blast_ok") and not pf.get("mc_has_oro_s1") and _within_post40_cap():
            _add_ability(
                "",
                "エーテルブラスト",
                char_slot_hint=0,
                label="主角1(触暗书カイロクメタ)" if sim_zosimos_cnt == 2 else "主角1(40%后推暗书)",
                reason="40%后加速推暗书3技与输出",
                fallback_slot=0,
            )

        # 时龙 3 未变身（カーザ・トラクト）
        if pf.get("oro_s3_casa_ok") and _within_post40_cap():
            _add_oro_casa_s3(reason="时龙3(カーザ・トラクト)CD就绪，好了就放给全队技-1CD", force_barrier=True)

        # 活性已达 5/6 时：不再死卡 5 层，主动放 1 个高价值单技吃掉 1 层光轮重置活性回 0/6！
        _try_active_eat_halo_crucible(for_finisher=False)

        # 时龙石 40%~15% 中后盘防烂手里兜底
        if (
            hp_pct <= 36.0
            and pf.get("oro_summon_ok")
            and not pf.get("mc_ascendance_active")
            and not planned_summon
            and not halo_sealed_this_turn
            and (int(pf.get("min_hp_pct") or 100) < 85 or hp_pct <= 25.0)
        ):
            _add_summon("oro", label="召 时龙石(全奶+续5T主角1)", reason="40%后主动交出时龙石：全队满血解弱体+主角5T爆发提速")

        _try_post40_filler_summons()
        return _finalize_attack(target_ougi_on)

    # ---- 分支 5：前 60%（100%~40%） ----

    # T1 黄金轴（三开局统一暖机 + 表情领免费蓝药）
    if advisor.turn == 1 and cat == "none":
        if not (advisor.chat_temp_claimed or advisor.stamp_sent):
            actions.append(
                BotAction(
                    kind=ACTION_SEND_STAMP,
                    label="发表情领免费蓝药",
                    reason="chat_temporary_flag=0，T1 领取额外蓝药",
                    barrier=True,
                )
            )
        cast_blob = " ".join(advisor.turn_cast_abilities)
        if "アセンダンス" not in cast_blob:
            _add_ability("", "アセンダンス", char_slot_hint=0, label="主角1(变身)", fallback_slot=1, force_barrier=True)
        if "三思九丑" not in cast_blob:
            _add_ability("シャトラ", "三思九丑", label="暗牛1", fallback_slot=1)
        if "ミスティカ" not in cast_blob:
            _add_ability("オロロジャイア", "ミスティカ", label="时龙1", fallback_slot=1)
        if "愛シイ人" not in cast_blob:
            _add_ability("ニーア", "愛シイ人", label="妮娅2→时龙", fallback_slot=2, target_kw="オロロジャイア")
        if "終焉ノ愛" not in cast_blob:
            _add_ability("ニーア", "終焉ノ愛", label="妮娅3→时龙", fallback_slot=3, target_kw="オロロジャイア")
        if "永久ノ誓イ" not in cast_blob:
            _add_ability("ニーア", "永久ノ誓イ", label="妮娅4", fallback_slot=4)
        if "エーテルブラスト" not in cast_blob:
            _add_ability("", "エーテルブラスト", char_slot_hint=0, label="主角1(红技)", fallback_slot=1)
        if not any(k in cast_blob for k in ("ルール・オブ・ディシス", "ハデス", "ローズパレス")):
            _add_summon("hades", label="召 哈迪斯(T1开1074)", reason="T1 黄金轴开启 1074")
        if "猛夢丑" not in cast_blob:
            _add_ability("シャトラ", "猛夢丑", label="暗牛3(T1援护)", reason="覆盖T1~T2保后排0伤", fallback_slot=3)
        if "カーザ" not in cast_blob:
            _add_oro_casa_s3(reason="T1最后施放：给刚交完的全队技能减1T CD并叠攻防", force_barrier=True)
        return _finalize_attack(False)

    # T2+ 刚交完时龙召赋予 1T 涯て连接(7981)：第一时间按主角 1 (アセンダンス・ブルー) 续上 5T 爆发 Buff，绝不过期
    if advisor.turn >= 2 and pf.get("mc_has_oro_s1"):
        _add_ability(
            "",
            "アセンダンス",
            char_slot_hint=0,
            label="主角1(アセンダンス5T)",
            reason="时龙召赋予1T涯て连接，立刻按主角1续上5T爆发Buff",
            fallback_slot=1,
            force_barrier=True,
        )

    # T2+ 常规 0 妈重套主角（非风 5 奥义 / 非 Guard 冲突回合）
    if _can_bind_rei_s1():
        _add_ability("レイ", "阿頼耶識", label="0妈1→主角(套2动)", reason="恢复主角永续2动", fallback_slot=1, target_slot_hint=0)

    # 妮娅在场（T2~T8）轴内固定消耗 Token 控 T8 退场（顺带在关奥义回合把永久双奥 3418 留给时龙）
    if pf.get("nia_in_front") and code not in ("OUGI_5SKILLS",):
        if pf.get("nia_s2_ok") and (not pf.get("oro_has_nia2") or int(pf.get("nia_tokens") or 0) >= 4):
            _add_ability("ニーア", "愛シイ人", label="妮娅2→时龙(控Token)", reason="按轴消耗Token保T8退场", fallback_slot=2, target_kw="オロロジャイア")
        if pf.get("nia_s3_ok") and not pf.get("oro_has_nia3") and not target_ougi_on:
            _add_ability("ニーア", "終焉ノ愛", label="妮娅3→时龙(存双奥)", reason="保留永久双奥给后续火风并消耗Token", fallback_slot=3, target_kw="オロロジャイア")

    # 按具体予兆分支编译确定性动作
    next_phase_hp = 80.0 if 80.0 < hp_pct <= 89.0 else (60.0 if 60.0 < hp_pct <= 69.0 else (40.0 if 40.0 < hp_pct <= 49.0 else 0.0))
    dist_to_phase = round(hp_pct - next_phase_hp, 2) if next_phase_hp > 0 else 99.0
    near_phase_cross = (
        (next_phase_hp > 0 and dist_to_phase <= 6.0)
        or what_off.get("hp_event") in ("切80%龙对", "切60%龙对", "40% 锁血进场")
        or (bool(burst_push.get("can_push")) and burst_push.get("target_label") in ("切80%龙对", "切60%龙对", "40% 锁血进场"))
    )
    proj_cruc_now = crucible + sum(dragons.values())

    if cat == "hp":
        # 90/70/50% 血量特动 (200万×N)：000 白翼固定拿来解第一个 200万×N（不强行切开奥义，因主角被动锁30%奥槽无法靠000放奥义）
        if pf.get("s000_white_ready") and not planned_summon:
            _add_summon("000", label="召 000(白翼解200万×N并解锁黑翼)", reason="000白翼固定用于首个200万×N补5段≥200w并解锁黑翼")
        if target_ougi_on:
            need_feathers_hp = (not pf.get("s000_unlocked")) and int(pf.get("white_feathers") or 0) < 12
            if pf.get("mc_s2_ok") and not pf.get("mc_ougi_active") and (
                int(what_on.get("ougis") or 0) <= 0
                or int(pf.get("ougi_ready_now") or 0) < 4
                or need_feathers_hp
            ):
                _add_ability("", "バースト", char_slot_hint=0, label="主角2(双奥+叠羽)", fallback_slot=2)
        elif burst_push.get("can_push") and burst_push.get("target_label") in ("切80%龙对", "切60%龙对", "40% 锁血进场"):
            _add_burst_skills()

    elif code == "SKILL_FC":
        earth_lv = dragons.get("土", 0)
        min_dist = 3.5 if next_phase_hp == 40.0 else 2.2
        next_turn_fc_guaranteed = (
            advisor.fc_gauge >= 100
            or (advisor.fc_gauge >= 80 and int(what_on.get("ougis") or 0) >= 1 and int(what_on.get("est_fc_after") or 0) >= 100)
        )
        can_bait_next_fc = (
            pair == "水土"
            and advisor.omen_state == "active"
            and min_dist <= dist_to_phase <= 7.0
            and (earth_lv <= 1 or advisor.fc_gauge < 100)
            and next_turn_fc_guaranteed
            and (bool(pf.get("ch_s3_ok")) or planned_ch3)
        )
        will_cross_phase_now = (
            what_off.get("hp_event") in ("切80%龙对", "切60%龙对", "40% 锁血进场")
            or what_on.get("hp_event") in ("切80%龙对", "切60%龙对", "40% 锁血进场")
            or (next_phase_hp > 0 and dist_to_phase <= 4.5)
        )
        if advisor.omen_state == "ended":
            if burst_push.get("can_push") and "土FC" in str(what_off.get("next_omen") or ""):
                _add_burst_skills()
        elif advisor.fc_gauge >= 100 and (
            earth_lv >= 2
            or (will_cross_phase_now and not can_bait_next_fc)
        ):
            # 交 FC 前解：土Lv2+ 吃满-2/-3，或临近换阶段(无法钓鱼)哪怕Lv1也清0防徒增+2永久坩埚
            _add_fc(reason=f"土龙气Lv{earth_lv} 满FC前解({'换阶段前清零' if earth_lv <= 1 else '-3'})")
        elif can_bait_next_fc:
            if not planned_ch3:
                _add_ability("シャトラ", "猛夢丑", label="暗牛3(钓鱼连发土FC)", reason="反击炮钓鱼下回合压线清零土龙气", fallback_slot=3)
        elif advisor.fc_gauge >= 100 and earth_lv <= 1:
            if what_off.get("hp_event") in ("90% 200万×9", "70% 200万×12", "50% 200万×15", "切80%龙对", "切60%龙对", "40% 锁血进场"):
                if not planned_ch3:
                    _add_guard([sl for sl in _alive_slots() if sl >= 2], reason="后排单Guard防天地激震，前排压线")
            elif burst_push.get("can_push"):
                _add_burst_skills()
                if not planned_ch3:
                    _add_guard([sl for sl in _alive_slots() if sl >= 2], reason="后排单Guard防天地激震")
            else:
                _add_guard(_alive_slots(), reason="土Lv1省FC全员Guard硬吃（不开暗牛3防连发）")
        else:
            # 无 FC 分流
            t2_we_ready_now = (advisor.turn == 2 and advisor.fc_gauge < 100 and int(pf.get("ougi_ready_now") or 0) >= 5)
            t2_we_with_sariel = (
                advisor.turn == 2
                and advisor.fc_gauge < 100
                and not t2_we_ready_now
                and bool(pf.get("sariel_ok"))
                and int(pf["ougi_with_sariel_now_detail"]["total"]) >= 5
            )
            need_black_urgent = bool(pf.get("s000_black_ready")) and (
                proj_cruc_now >= 10 or earth_lv >= 3 or (earth_lv >= 2 and near_phase_cross)
            )
            if t2_we_with_sariel:
                _add_summon("sariel", label="召 萨列尔(T2补满5C)", reason="T2水土黄金轴补满5C攒90%FC")
            elif t2_we_ready_now:
                pass
            elif need_black_urgent:
                _add_summon("000", label="召 000(黑翼强解土FC)", reason=f"土Lv{earth_lv} 吃满-3清龙气")
                if burst_push.get("can_push"):
                    _add_burst_skills()
            elif what_off.get("hp_event") in ("90% 200万×9", "70% 200万×12", "50% 200万×15", "切80%龙对", "切60%龙对", "40% 锁血进场"):
                if not planned_ch3:
                    _add_guard([sl for sl in _alive_slots() if sl >= 2], reason="后排单Guard防天地激震，前排压线")
            elif burst_push.get("can_push"):
                if not planned_ch3 and pf.get("ch_s3_ok") and hp_pct > 44.5:
                    _add_ability("シャトラ", "猛夢丑", label="暗牛3(冲线护航)", fallback_slot=3)
                _add_burst_skills()
                if not planned_ch3:
                    _add_guard([sl for sl in _alive_slots() if sl >= 2], reason="后排单Guard防天地激震")
            else:
                _add_guard(_alive_slots(), reason="无FC硬吃土FC，全员Guard防反击连发")

    elif code == "SKILL_5OUGI":
        wind_lv = dragons.get("风", 0)
        d_now = pf["ougi_now_detail"]
        d_unlink_now = pf["ougi_unlink_now_detail"]
        d_pot = pf["ougi_potential_detail"]
        d_s2 = pf["ougi_with_s2_detail"]
        d_ref = pf["ougi_with_refresh_detail"]
        d_ref_keep = pf["ougi_with_refresh_keep_detail"]
        d_sar = pf["ougi_with_sariel_detail"]
        d_sar_keep = pf["ougi_with_sariel_keep_detail"]
        d_had = pf["ougi_with_hades_detail"]
        d_had_keep = pf["ougi_with_hades_keep_detail"]
        d_sar_now = pf["ougi_with_sariel_now_detail"]
        can_ref = bool(pf.get("can_refresh_mc_s2"))
        use_black_5ougi = bool(pf.get("s000_black_ready")) and (
            proj_cruc_now >= 10 or wind_lv >= 2 or (wind_lv >= 1 and near_phase_cross)
        )
        can_reach_5 = (
            d_now["total"] >= 5
            or d_unlink_now["total"] >= 5
            or d_pot["total"] >= 5
            or (bool(pf.get("sariel_ok")) and d_sar_now["total"] >= 5)
            or (can_ref and d_ref["total"] >= 5)
            or (bool(pf.get("sariel_ok")) and d_sar["total"] >= 5)
            or (bool(pf.get("hades_ok")) and d_had["total"] >= 5)
        )
        will_cross_phase_now = (
            what_off.get("hp_event") in ("切80%龙对", "切60%龙对", "40% 锁血进场")
            or what_on.get("hp_event") in ("切80%龙对", "切60%龙对", "40% 锁血进场")
            or (next_phase_hp > 0 and dist_to_phase <= 4.5)
        )
        t2_fw_golden = (advisor.turn == 2 and advisor.is_dark_zosimos)
        free_5ougi_now = (d_now["total"] >= 5 or d_unlink_now["total"] >= 5)
        hold_lv1_wind_res = (
            wind_lv <= 1
            and not will_cross_phase_now
            and not t2_fw_golden
            and not free_5ougi_now
        )

        def _do_refresh_mc_s2() -> bool:
            if pf.get("mc_ult_ok"):
                _dump_ready_red_skills_before_mc4(for_5skills=False)
                return _add_ability("", "ゼノグロシア", char_slot_hint=0, label="主角4(刷主角2)", reason="刷新主角2解风5奥义", force_barrier=True)
            if pf.get("oro_ult_ready"):
                return _add_ability(
                    "オロロジャイア", "ヴィンケレ",
                    label="时龙3-1→主角(刷主角2)",
                    reason="刷新主角2解风5奥义",
                    fallback_slot=3,
                    target_slot_hint=0,
                    sub_choice=1,
                )
            return False

        def _do_unlink_rei() -> bool:
            return _add_ability(
                "レイ", "阿頼耶識",
                label="关0妈1(解绑放奥义)",
                reason="风5奥义需要0妈参与放奥义",
                fallback_slot=1,
                toggle_unbind=True,
                force_barrier=True,
            )

        if advisor.omen_state == "ended":
            if burst_push.get("can_push") and "风5奥义" in str(what_off.get("next_omen") or ""):
                _add_burst_skills()
        elif hold_lv1_wind_res or (wind_lv <= 1 and not can_reach_5 and not use_black_5ougi):
            if (not hold_lv1_wind_res) and burst_push.get("can_push") and (planned_ch3 or (pf.get("ch_s3_ok") and hp_pct > 44.5)):
                if not planned_ch3:
                    _add_ability("シャトラ", "猛夢丑", label="暗牛3(扛风乱击冲线)", fallback_slot=3)
                _add_burst_skills()
            elif not planned_ch3:
                _add_guard(_alive_slots(), reason="风Lv1远离换阶段省资源，全员Guard严禁裸吃36倍乱击")
        elif d_now["total"] >= 5:
            pass
        elif d_unlink_now["total"] >= 5:
            _do_unlink_rei()
        elif d_pot["total"] >= 5:
            need_unlink = bool(pf.get("rei_linked")) and d_s2["total"] < 5
            if pf.get("mc_s2_ok") and not pf.get("mc_ougi_active"):
                _add_ability("", "バースト", char_slot_hint=0, label="主角2(双奥解5奥义)", fallback_slot=2)
            if need_unlink:
                _do_unlink_rei()
            elif pf.get("nia_in_front") and pf.get("nia_s3_ok") and d_s2["total"] < 5:
                _add_ability("ニーア", "終焉ノ愛", label="妮娅3→时龙(补双奥)", fallback_slot=3, target_kw="オロロジャイア")
        elif pf.get("sariel_ok") and d_sar_now["total"] >= 5:
            _add_summon("sariel", label="召 萨列尔(补满5奥)", reason="直凑5奥解风5奥义")
        elif can_ref and d_ref["total"] >= 5:
            need_unlink = bool(pf.get("rei_linked")) and d_ref_keep["total"] < 5
            _do_refresh_mc_s2()
            # 刷新主角2为 barrier：刷新完成后下一次闭环会看到 mc_s2_ok=True 再按主角2与解绑
            if need_unlink and not pf.get("mc_s2_ok"):
                pass
        elif pf.get("sariel_ok") and d_sar["total"] >= 5:
            need_unlink = bool(pf.get("rei_linked")) and d_sar_keep["total"] < 5
            _add_summon("sariel", label="召 萨列尔(+30%奥)", reason="补足后排奥义凑5奥")
            if can_ref:
                _do_refresh_mc_s2()
            elif pf.get("mc_s2_ok") and not pf.get("mc_ougi_active"):
                _add_ability("", "バースト", char_slot_hint=0, label="主角2(双奥)", fallback_slot=2)
            if need_unlink and not can_ref:
                _do_unlink_rei()
        elif pf.get("hades_ok") and d_had["total"] >= 5:
            need_unlink = bool(pf.get("rei_linked")) and d_had_keep["total"] < 5
            _add_summon("hades", label="召 哈迪斯(1074提传能)", reason="链式传能+12%凑满5奥")
            if can_ref:
                _do_refresh_mc_s2()
            elif pf.get("mc_s2_ok") and not pf.get("mc_ougi_active"):
                _add_ability("", "バースト", char_slot_hint=0, label="主角2(双奥)", fallback_slot=2)
            if need_unlink and not can_ref:
                _do_unlink_rei()
        elif use_black_5ougi:
            _add_summon("000", label="召 000(黑翼强解风5奥义)", reason=f"风Lv{wind_lv}吃满-3清龙气")
            if burst_push.get("can_push"):
                _add_burst_skills()
        else:
            if burst_push.get("can_push") and (planned_ch3 or (pf.get("ch_s3_ok") and hp_pct > 44.5)):
                if not planned_ch3:
                    _add_ability("シャトラ", "猛夢丑", label="暗牛3(扛风乱击冲线)", fallback_slot=3)
                _add_burst_skills()
            elif not planned_ch3:
                _add_guard(_alive_slots(), reason="风5奥义资源不足，全员Guard严禁裸吃36倍乱击")

    elif code == "SKILL_10DB":
        if advisor.omen_state != "ended":
            need_db = rem or 10
            safe_flat_db = int(what_off.get("safe_db") or 0)
            db_gap = need_db - safe_flat_db
            if db_gap <= 0:
                # 动态弱体预算已达标（如主角2动无光障壁保底 12DB / 全队2动保底 14DB）：直接关奥义平 A，省下哈迪斯/牛2/时龙2给光5技能
                pass
            elif pf.get("rei_in_front") and not pf.get("mc_double_strike"):
                # 上方已规划 0妈1→主角(套2动, barrier=True)，等回包套上2动后重算即可，绝不提前倾泻技能
                pass
            elif not pf.get("mc_double_strike") and pf.get("mc_s3_ok") and int(pf.get("mc_crests") or 0) >= 10:
                # 妮娅期首个 10DB（如 T2 光暗）：按主角3(刻印10套全队2动+触暗书)即够，
                # 设 barrier=True 等回包重算，省下哈迪斯/暗牛2/时龙2留给后续光5技能！
                _add_ability(
                    "",
                    "ハイチェイサー",
                    char_slot_hint=0,
                    label="主角3(套主角2动破10DB)",
                    reason="刻印10主角3套主角2动(+触暗书)即够解10DB，省下哈迪斯/暗牛2/时龙2留给光5技能",
                    fallback_slot=3,
                    force_barrier=True,
                )
            elif not pf.get("mc_double_strike") and pf.get("nia_in_front") and pf.get("oro_summon_ok") and not planned_summon:
                # 妮娅期 T7+ 无主角3时：交时龙召给主角套2动（保底12DB稳解10DB）+ 顺手续5T主角1爆发 + 全队满血！
                _add_summon(
                    "oro",
                    label="召 时龙石(套主角2动破10DB+续5T主1)",
                    reason="妮娅期10DB无主角3，交时龙石套主角2动稳解并续5T爆发",
                )
            else:
                # 动态闭环补缺口：每次只选最划算的 1 个 barrier 动作，读回真实剩余 rem 达标即停手，杜绝一口气把技能按光！
                picked_db = False
                if sim_zosimos_cnt == 2 and db_gap >= 2:
                    picked_db = (
                        _add_ability("", "エーテルブラスト", char_slot_hint=0, label="主角1(触暗书+6DB)", reason=f"缺{db_gap}DB，按主1触暗书カイロクメタ", fallback_slot=0, force_barrier=True)
                        or _add_ability("", "アブスティエンス", char_slot_hint=0, label="主角终极技(触暗书+7DB)", reason=f"缺{db_gap}DB，触暗书カイロクメタ", fallback_slot=0, force_barrier=True)
                        or _add_ability("", "ハイチェイサー", char_slot_hint=0, label="主角3(触暗书+6DB)", reason=f"缺{db_gap}DB，按主3触暗书カイロクメタ", fallback_slot=3, force_barrier=True)
                        or _add_ability("", "バースト", char_slot_hint=0, label="主角2(触暗书+8DB)", reason=f"缺{db_gap}DB，触暗书カイロクメタ", fallback_slot=2, force_barrier=True)
                    )
                if not picked_db and pf.get("ch_s1_ok") and pf.get("ch_s1_has_steal_turn") and db_gap >= 3:
                    picked_db = _add_ability(
                        "シャトラ",
                        "三思九丑",
                        label="暗牛1(3次偷跑+7DB)",
                        reason=f"缺{db_gap}DB，牛1第3次带双人偷跑直接补足",
                        fallback_slot=1,
                        force_barrier=True,
                    )
                if not picked_db and pf.get("hades_ok") and not planned_summon and (db_gap >= 2 or (not pf.get("oro_s2_ok") and not pf.get("ch_s2_ok"))):
                    picked_db = _add_summon("hades", label="召 哈迪斯(精准补+2DB)", reason=f"弱体缺口{db_gap}DB，先召哈迪斯(+2DB)再看剩余")
                if not picked_db and pf.get("oro_s2_ok"):
                    picked_db = _add_ability("オロロジャイア", "イアム", label="时龙2(精准补+1DB)", reason=f"弱体缺口{db_gap}DB", fallback_slot=2, force_barrier=True)
                if not picked_db and pf.get("ch_s2_ok"):
                    picked_db = _add_ability("シャトラ", "噴射水筒", label="暗牛2(精准补+1DB)", reason=f"弱体缺口{db_gap}DB", fallback_slot=2, force_barrier=True)
                if not picked_db and pf.get("mc_final_ok"):
                    picked_db = _add_ability("", "アブスティエンス", char_slot_hint=0, label="主角终极技(补+1DB)", reason=f"弱体缺口{db_gap}DB", fallback_slot=0, force_barrier=True)
                if not picked_db and pf.get("mc_s2_ok") and db_gap >= 1:
                    picked_db = _add_ability(
                        "",
                        "バースト",
                        char_slot_hint=0,
                        label="主角2(补+2DB解10弱体)",
                        reason=f"常规弱体技均CD且仍缺{db_gap}DB，交主角2补+2DB(防DOWN+命中DOWN)避免硬吃ネクロシスストーム",
                        fallback_slot=2,
                        force_barrier=True,
                    )
                if not picked_db and sim_zosimos_cnt == 2 and pf.get("mc_ult_ok") and db_gap >= 4:
                    _dump_ready_red_skills_before_mc4(for_5skills=False)
                    picked_db = _add_ability("", "ゼノグロシア", char_slot_hint=0, label="主角4(触暗书+6DB)", reason=f"缺{db_gap}DB，触暗书カイロクメタ", fallback_slot=0, force_barrier=True)
                if not picked_db and pf.get("mc_ult_ok") and db_gap >= 1 and int(pf.get("red_skills_on_cd") or 0) >= 2:
                    # 已有主角 2 动且常规弱体技(哈迪斯/暗牛2/时龙2)均 CD 时，海辺の丑神每回合仅限 1 次，
                    # 空按主角 3 不增加平 A 弱体；直接交主角 4 刷新红技补齐缺口！
                    _dump_ready_red_skills_before_mc4(for_5skills=False)
                    _add_ability("", "ゼノグロシア", char_slot_hint=0, label="主角4(刷红技补弱体)", reason=f"光障壁下常规弱体技均CD且仍缺{db_gap}DB，交主角4刷新红技避免硬吃ネクロシスストーム", fallback_slot=0, force_barrier=True)

    elif code == "OUGI_4TA":
        if advisor.omen_state != "ended" and not what_off.get("will_clear"):
            if _add_ability("", "ハイチェイサー", char_slot_hint=0, label="主角3(全队2动稳解4TA)", fallback_slot=3):
                pass
            elif pf.get("ch_s1_ok") and pf.get("ch_s1_has_steal_turn") and _add_ability(
                "シャトラ", "三思九丑", label="暗牛1(3次偷跑+2TA解4TA)", fallback_slot=1, force_barrier=True
            ):
                pass
            elif _add_summon("oro", label="召 时龙石(主角2动解4TA)", reason="妮娅缺必TA，时龙石保底4TA"):
                pass
            elif _add_ability("ニーア", "愛シイ人", label="妮娅2→时龙(补必TA)", fallback_slot=2, target_kw="オロロジャイア"):
                pass
            else:
                _add_guard(_alive_slots(), reason="水4TA缺必TA且无兜底资源，全员Guard扛下")

    elif code == "OUGI_5SKILLS":
        if advisor.omen_state != "ended":
            need_sk = rem or 5
            non_ult_cnt = int(pf.get("usable_non_ult_skills_cnt") or 0)
            red_cd_cnt = int(pf.get("red_skills_on_cd") or 0)
            # 妮娅 1(死ト愛ノ世界＋)领域尽量不开：仅在无主角4且无0妈4、常规技恰好差最后 1 技就能解时，
            # 先按完所有常规清洁技（含妮娅 2/3），最后 1 技才应急按妮娅 1！
            can_mc4_solve = bool(pf.get("mc_ult_ok")) and (non_ult_cnt + 1 + red_cd_cnt) >= need_sk
            use_rei4_last_resort = (not can_mc4_solve) and bool(pf.get("rei_s4_ok")) and (non_ult_cnt + 1) == need_sk
            use_nia1_last_resort = (not can_mc4_solve) and (not use_rei4_last_resort) and bool(pf.get("nia_s1_ok")) and (non_ult_cnt + 1) == need_sk
            if non_ult_cnt < need_sk and not use_rei4_last_resort and not use_nia1_last_resort:
                light_lv = dragons.get("光", 0)
                must_clear_5sk = light_lv >= 2 or near_phase_cross or proj_cruc_now >= 10
                if can_mc4_solve:
                    # 主角4 刷新红技前先把当前可用的红技用完（既计入光5技能又立刻被主4刷新回来，绝不浪费）
                    _dump_ready_red_skills_before_mc4(for_5skills=True)
                    _add_ability(
                        "",
                        "ゼノグロシア",
                        char_slot_hint=0,
                        label="主角4(刷红技凑光5技)",
                        reason=f"常规可用技仅{non_ult_cnt}<{need_sk}，先交可用红技再开主角4刷新{red_cd_cnt}个红技稳解",
                        fallback_slot=0,
                        force_barrier=True,
                    )
                elif must_clear_5sk and pf.get("s000_black_ready") and not planned_summon:
                    # 必须解且主角4也凑不够时，000 黑翼优先于时龙3-1（避免时龙3-1 6次主角技引发巨量技伤溢出）
                    _add_summon("000", label="召 000(黑翼强解光5技)", reason=f"可用技能不足且光Lv{light_lv}必解，优先黑翼防技伤溢出")
                elif must_clear_5sk and pf.get("oro_ult_ready"):
                    _add_ability(
                        "オロロジャイア", "ヴィンケレ",
                        label="时龙3-1→主角(刷技能凑5技)",
                        reason=f"可用技能不足且无黑翼，光Lv{light_lv}必解启用时龙3-1",
                        fallback_slot=3,
                        target_slot_hint=0,
                        sub_choice=1,
                    )
                else:
                    _add_guard(_alive_slots(), reason="可用技能不足5个且无需透支黑翼/时龙3-1，全员Guard硬吃")
            else:
                # 确定性按低副作用顺序挑满常规非 0CD 技能（严格排除 0妈1 / 主角4 / 时龙3变身 / 妮娅1领域 / 临近40%暗牛3）
                pick_order: list[tuple[str, str, int | None, int, str]] = [
                    ("", "エーテルブラスト", 0, 0, ""),
                    ("シャトラ", "三思九丑", None, 1, ""),
                    ("シャトラ", "噴射水筒", None, 2, ""),
                    ("オロロジャイア", "ミスティカ", None, 1, ""),
                    ("オロロジャイア", "イアム", None, 2, ""),
                    ("", "ハイチェイサー", 0, 3, ""),
                    ("", "バースト", 0, 2, ""),
                    ("ニーア", "愛シイ人", None, 2, "オロロジャイア"),
                    ("ニーア", "終焉ノ愛", None, 3, "オロロジャイア"),
                    ("ニーア", "永久ノ誓イ", None, 4, ""),
                    ("オロロジャイア", "カーザ", None, 0, ""),
                    ("", "アブスティエンス", 0, 0, ""),
                    ("", "トレジャー", 0, 4, ""),
                ]
                if hp_pct > 44.5 and not planned_ch3:
                    pick_order.append(("シャトラ", "猛夢丑", None, 3, ""))
                picked = 0
                for c_kw, s_kw, c_hint, f_slot, t_kw in pick_order:
                    if picked >= need_sk:
                        break
                    if _add_ability(
                        c_kw, s_kw,
                        char_slot_hint=c_hint,
                        fallback_slot=f_slot,
                        target_kw=t_kw,
                        reason=f"光5技能凑数({picked+1}/{need_sk})",
                    ):
                        picked += 1
                # 若仍未凑满 need_sk，遍历剩余可用非 0CD 清洁技补足（绝不随意选妮娅1领域 死ト愛ノ世界）
                if picked < need_sk:
                    for sl_idx, p_obj in enumerate(party):
                        if picked >= need_sk or not p_obj.get("alive", True):
                            break
                        pname = str(p_obj.get("name") or "")
                        for sk in p_obj.get("skills") or []:
                            if picked >= need_sk:
                                break
                            sname = str(sk.get("name") or "")
                            if not sk.get("usable") or int(sk.get("base_cd", -1)) == 0:
                                continue
                            if any(
                                ban in sname
                                for ban in ("阿頼耶識", "解脱", "白眼視", "天の逆手", "ヴィンケレ", "ゼノグロシア", "死ト愛ノ世界")
                            ):
                                continue
                            if "猛夢丑" in sname and hp_pct <= 44.5:
                                continue
                            if _add_ability(
                                pname, sname,
                                char_slot_hint=sl_idx,
                                fallback_slot=int(sk.get("slot") or 0),
                                reason=f"光5技能补齐({picked+1}/{need_sk})",
                            ):
                                picked += 1
                # 40% 前连续试炼缺最后 1 技时，优先用 0妈4(天の逆手) 补齐并推进 5T CD
                if use_rei4_last_resort and (need_sk - picked) == 1:
                    _add_ability(
                        "レイ",
                        "天の逆手",
                        label="0妈4(凑光5技+推进5TCD)",
                        reason="40%前连续试炼差最后1技且无主角4，用0妈4凑满并推进5T CD",
                        fallback_slot=4,
                        force_barrier=True,
                    )
                # 严格最后兜底：前面清洁技（含妮娅2/3）已全排完、只差最后 1 技就能解光 5 技能时，才补妮娅 1 领域
                if use_nia1_last_resort and (need_sk - picked) == 1:
                    _add_ability(
                        "ニーア",
                        "死ト愛ノ世界",
                        label="妮娅1(最后1技应急解光5技)",
                        reason="无主角4且常规技恰好差最后1技，排在所有清洁技之后应急解光5技能",
                        fallback_slot=1,
                        force_barrier=True,
                    )

    elif code == "OUGI_36HITS":
        pass

    else:
        # 满豆 2000w / 无予兆常规回合
        need_t3_feathers = (not pf.get("s000_unlocked")) and int(pf.get("white_feathers") or 0) < 12
        t3_golden_fc = (
            advisor.turn == 3
            and cat == "ct"
            and (advisor.fc_gauge < 100 or need_t3_feathers)
            and (bool(pf.get("mc_s2_ok")) or bool(pf.get("mc_ougi_active")))
        )
        ougi_d = {"火风": "火", "水土": "水", "光暗": "光"}.get(pair, "")
        ougi_lv = dragons.get(ougi_d, 0)
        min_bait_ougis = 2 if pf.get("phase_unit") == "rei" else 3
        can_bait_ougi = (
            bool(ougi_d)
            and ougi_lv >= 2
            and int(what_on.get("ougis") or 0) >= min_bait_ougis
            and int(what_on.get("proj_ougi") or 0) >= advisor.THRESH_50M
            and what_on.get("hp_event") == ""
        )
        can_bait_ougi_with_s2 = (
            bool(ougi_d)
            and ougi_lv >= 2
            and not can_bait_ougi
            and bool(pf.get("mc_s2_ok"))
            and not pf.get("mc_ougi_active")
            and (int(what_on.get("ougis") or 0) + 2) >= min_bait_ougis
            and (int(what_on.get("proj_ougi") or 0) + 15_000_000) >= advisor.THRESH_50M
            and what_on.get("hp_event") == ""
        )
        if t3_golden_fc:
            if not pf.get("mc_ougi_active") and pf.get("mc_s2_ok"):
                _add_ability("", "バースト", char_slot_hint=0, label="主角2(T3黄金轴双奥)", fallback_slot=2)
        elif can_bait_ougi_with_s2:
            _add_ability("", "バースト", char_slot_hint=0, label="主角2(骗白送奥义试炼)", fallback_slot=2)
        elif not target_ougi_on:
            if burst_push.get("can_push") and any(k in str(what_off.get("next_omen") or "") for k in ("风5奥义", "土FC")):
                _add_burst_skills()
            # 满豆 2000w 关奥义回合暗牛 3 路线调度（44.5% 以上不撞 40% 双倍白字）
            if cat == "ct" and hp_pct > 44.5 and pf.get("ch_s3_ok") and not planned_ch3:
                risk_unseen = [p for p in unseen_pairs if p in ("火风", "水土")]
                min_hp_pct_val = int(pf.get("min_hp_pct")) if pf.get("min_hp_pct") is not None else 100
                hold_for_risk = (pair == "光暗" and bool(risk_unseen) and min_hp_pct_val >= 60)
                if (not hold_for_risk) and (min_hp_pct_val < 85 or pair in ("火风", "水土")):
                    _add_ability("シャトラ", "猛夢丑", label="暗牛3(满豆维持2T援护)", reason="稳定血线防下回合突袭", fallback_slot=3)

    # 前 60% 动态高价值主角红技调度（主角终极技 ~8500w & 主角 1 ~2500w~3300w）：
    # 综合评估 5000w 控侧（仅水土/火风需防无谓推爆技伤诱发土FC/风5奥义；90/70/50%血量特动与切阶段不忌惮）
    # 与光暗段下回合光 5 技能预留（技能数充裕或主角 4 在手则放心施放），并排在时龙 3(-1CD) 之前吃满减 CD！
    def _can_cast_pre40_mc_nuke(dmg_est: int) -> bool:
        if advisor.turn < 2 or planned_all_guard or will_eat_super or (0 in guard_applied_slots):
            return False
        if code in ("OUGI_5SKILLS", "SKILL_10DB"):
            return False
        what_cur = what_on if target_ougi_on else what_off
        # 1. 光暗段（或即将切 80%/60% 进未知含光暗龙对且开奥义）若下回合可能出光5技能且常规技卡在 <=5 且无主角4兜底，留住主1给光5技能
        crossing_to_unseen_ld = (
            "光暗" in unseen_pairs
            and (
                what_cur.get("hp_event") in ("切80%龙对", "切60%龙对")
                or (next_phase_hp in (80.0, 60.0) and dist_to_phase <= 4.5)
            )
            and (target_ougi_on or int(what_cur.get("proj_ougi") or 0) >= advisor.THRESH_50M)
        )
        if (
            (
                (pair == "光暗" and "光5技能" in str(what_cur.get("next_omen") or ""))
                or crossing_to_unseen_ld
            )
            and int(pf.get("usable_non_ult_skills_cnt") or 0) <= 5
            and not pf.get("mc_ult_ok")
        ):
            return False
        # 2. 水土/火风 5000w 控侧：90/70/50% 血量特动、本回合直踩 90/70/50%/80/60/40%、或技伤本来已超/按完仍不超 5000w 均安全放行
        if pair in ("水土", "火风") and cat != "hp":
            if what_cur.get("hp_event") in ("90% 200万×9", "70% 200万×12", "50% 200万×15", "切80%龙对", "切60%龙对", "40% 锁血进场"):
                return True
            proj_s = int(what_cur.get("proj_skill") or 0)
            if proj_s < advisor.THRESH_50M <= (proj_s + dmg_est):
                # 会把原本不会爆的技伤槽推过 5000w，诱发不想要的土FC/风5奥义 -> 暂缓
                return False
        return True

    if pf.get("mc_final_ok") and _can_cast_pre40_mc_nuke(int(pf.get("mc_final_est_dmg") or 84_000_000)):
        _add_ability(
            "",
            "アブスティエンス",
            char_slot_hint=0,
            label="主角终极技(前60%爆发)",
            reason="40%前已解锁终极技且不误爆5000w侧，单发~8500w加速压血",
            fallback_slot=0,
            force_barrier=True,
        )

    if (
        pf.get("mc_s1_blast_ok")
        and not pf.get("mc_has_oro_s1")
        and _can_cast_pre40_mc_nuke(int(pf.get("mc_s1_est_dmg") or 26_000_000))
    ):
        _add_ability(
            "",
            "エーテルブラスト",
            char_slot_hint=0,
            label="主角1(触暗书カイロクメタ)" if sim_zosimos_cnt == 2 else "主角1(推暗书/叠层)",
            reason="不误爆5000w侧且不饿死光5技能：推进暗书3技、000羽毛与终极技叠层",
            fallback_slot=0,
            force_barrier=(sim_zosimos_cnt == 2),
        )

    # 暗牛 1（三思九丑＋）前两次无偷跑纯暖机叠层：T2+ 好了就交，尽早解锁第 3 次双人偷跑
    if (
        advisor.turn >= 2
        and pf.get("ch_s1_ok")
        and int(pf.get("chatra_s1_casts") or 0) < 2
    ):
        ch_sl, _ = _find_char("シャトラ")
        if ch_sl is None or ch_sl not in guard_applied_slots:
            prev_len = len(actions)
            if _add_ability(
                "シャトラ",
                "三思九丑",
                label=f"暗牛1(第{int(pf.get('chatra_s1_casts') or 0) + 1}次叠层)",
                reason="牛1前两次无偷跑好了就交，加快解锁第3次双人偷跑",
                fallback_slot=1,
            ) and len(actions) == prev_len + 1:
                guard_idx = next((i for i, a in enumerate(actions[:-1]) if a.kind == ACTION_SET_GUARD), None)
                if guard_idx is not None:
                    actions.insert(guard_idx, actions.pop())

    # 时龙 1（ミスティカ・オーラム＋，黄技零技伤不误爆 5000w）：T2+ 好了就按（补全队弱体无效 1 次 + 续满 3280 攻击性能/TA驱散），
    # 排在时龙 3(-1CD) 之前吃满减 CD；仅在 3280 仍在线且光暗段常规技 <=5 无主角 4 需留给下回合光 5 技能时暂留
    if (
        advisor.turn >= 2
        and pf.get("oro_s1_ok")
        and not planned_all_guard
        and not will_eat_super
        and code != "OUGI_5SKILLS"
    ):
        oro_sl_s1, _ = _find_char("オロロジャイア")
        if oro_sl_s1 is None or oro_sl_s1 not in guard_applied_slots:
            what_cur_s1 = what_on if target_ougi_on else what_off
            crossing_ld_s1 = (
                "光暗" in unseen_pairs
                and (
                    what_cur_s1.get("hp_event") in ("切80%龙对", "切60%龙对")
                    or (next_phase_hp in (80.0, 60.0) and dist_to_phase <= 4.5)
                )
                and (target_ougi_on or int(what_cur_s1.get("proj_ougi") or 0) >= advisor.THRESH_50M)
            )
            hold_oro_s1_for_5sk = (
                bool(pf.get("oro_s1_active"))
                and (
                    (pair == "光暗" and "光5技能" in str(what_cur_s1.get("next_omen") or ""))
                    or crossing_ld_s1
                )
                and int(pf.get("usable_non_ult_skills_cnt") or 0) <= 5
                and not pf.get("mc_ult_ok")
            )
            if not hold_oro_s1_for_5sk:
                _add_ability(
                    "オロロジャイア",
                    "ミスティカ",
                    label="时龙1(断档补3280)" if not pf.get("oro_s1_active") else "时龙1(续3280/弱体盾)",
                    reason="黄技零技伤不误爆5000w：续满3280攻击性能/TA驱散与全队弱体无效，排在时龙3前吃满-1CD",
                    fallback_slot=1,
                )

    # 时龙 3 未变身（カーザ・トラクト）：T2+ 好了就放（全队暗属性技 -1T CD + 累攻防；排在同回合其他主动技之后、Guard 之前）
    if advisor.turn >= 2 and pf.get("oro_s3_casa_ok"):
        _add_oro_casa_s3(
            reason="时龙3(カーザ・トラクト)CD就绪，好了就放给全队技-1CD",
            force_barrier=True,
            before_guard=True,
        )

    # 0 妈 4 (天の逆手)：40% 前夕（约 55%~40.5%）若面临连续试炼且关键技能大面积 CD（或 0妈3 未就绪），主动按一次推进 5T CD
    if (
        40.5 < hp_pct <= 55.0
        and pf.get("rei_s4_ok")
        and not planned_all_guard
        and not will_eat_super
        and (
            int(pf.get("rei_s3_cd") or 0) > 1
            or (
                cat in ("omen", "hp")
                and sum(
                    1
                    for ok in (pf.get("mc_s2_ok"), pf.get("mc_s3_ok"), pf.get("ch_s3_ok"), pf.get("oro_s3_ok"))
                    if not ok
                )
                >= 3
            )
        )
    ):
        _add_ability(
            "レイ",
            "天の逆手",
            label="0妈4(40%前夕推进5TCD)",
            reason="40%前夕面临连续试炼/技能CD紧张，交0妈4推进5T CD备战进40%",
            fallback_slot=4,
            force_barrier=True,
        )

    # 000 白翼兜底：常规已固定在首个 200万×N (cat=='hp') 释放；仅在已越过 50% 仍未解锁的极端情况补交（绝不强切开奥义）
    if (
        hp_pct <= 48.0
        and pf.get("s000_white_ready")
        and not planned_summon
        and not planned_all_guard
        and not will_eat_super
    ):
        _add_summon("000", label="召 000(白翼兜底解锁黑翼)", reason="已越过50%仍未解锁白翼，顺手解锁黑翼强解")

    # 时龙石 (因果継ぐ咆哮) T7+ 前 60% 主动提速/抬血窗口：避免从 T7 一路烂在手里到 T25，
    # 在中盘（<=78% 且有非妮娅队友残血 <55%，或 <=76% 推进 80%/60%/50%/40% 阶段切换）主动交出：全队满血解DB + 5T アセンダンス・ブルー爆发！
    if (
        advisor.turn >= 7
        and pf.get("oro_summon_ok")
        and not pf.get("mc_ascendance_active")
        and not planned_summon
        and not planned_all_guard
        and not will_eat_super
        and not target_ougi_on
        and hp_pct <= 78.0
    ):
        non_nia_low = any(
            p.get("alive", True)
            and str(p.get("name") or "") not in ("ニーア", "ティコ")
            and int(p.get("hp_pct") or 100) < 55
            for p in party
        )
        proj_s_oro = int(what_off.get("proj_skill") or 0)
        safe_oro_50m = (
            pair == "光暗"
            or cat == "hp"
            or what_off.get("hp_event") in ("90% 200万×9", "70% 200万×12", "50% 200万×15", "切80%龙对", "切60%龙对", "40% 锁血进场")
            or not (proj_s_oro < advisor.THRESH_50M <= (proj_s_oro + 25_000_000))
        )
        if safe_oro_50m and (non_nia_low or hp_pct <= 76.0):
            _add_summon(
                "oro",
                label="召 时龙石(续5T主角1爆发+全奶)",
                reason="T7+中盘主动交出时龙石：全队满血解弱体+主角5Tアセンダンス・ブルー爆发提速转阶段",
            )

    # 路西法 Q 召：T2+ 好了就点（免费回血+护盾+高伤，优先于非刚需的哈迪斯 1074 续杯）
    if (
        advisor.turn >= 2
        and pf.get("luci_ok")
        and not planned_summon
    ):
        _add_summon("luci", label="Q召 路西法(好了就点)", reason="路西法CD就绪，免费回血+护盾+高伤")

    # 哈迪斯 1074 断档自动续杯（稳健通关优先：无更高优先级召唤时自动续杯）
    if (
        advisor.turn >= 2
        and not pf.get("hades_1074_active")
        and pf.get("hades_ok")
        and not planned_summon
    ):
        _add_summon("hades", label="召 哈迪斯(1074续杯)", reason="1074断档自动续杯(TA/奥义传能UP)")

    return _finalize_attack(target_ougi_on)
