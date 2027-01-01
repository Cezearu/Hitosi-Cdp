"""天元（暗书起源法师 Solo）确定性回合计划编译器与硬安全红线单元测试（含 28 场真实战报逐包检验）。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_telemetry import load_raw_packets_jsonl
from core.tengen_actions import (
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
    validate_turn_plan,
)
from core.tengen_advisor import TengenLiveAdvisor


def _dark_zosimos_start(
    *,
    turn: int = 1,
    hp: int = 6_000_000_000,
    boss_name: str = "Lv325 六竜の「碧」と「金」",
    boss_buffs: list[str] | None = None,
    boss_debuffs: list[str] | None = None,
    omens: list[str] | None = None,
    fc_gauge: int = 0,
    special_skill_flag: int = 1,
    summon_enable: int = 1,
    chat_temp_flag: str = "0",
    pot_small: int = 2,
    pot_large: int = 1,
    is_trial_multi: bool = True,
    slot3_unit: str = "ニーア",  # "ティコ" | "ニーア" | "レイ"
    mc_buffs: list[str] | None = None,
    oro_buffs: list[str] | None = None,
    party_hp: tuple[int, int, int, int] = (160_000, 148_000, 112_000, 110_000),
    party_ca: tuple[int, int, int, int] = (30, 40, 30, 30),
    mc_transformed: bool = False,
    mc_s2_cd: int = 5,
    mc_s3_cd: int = 0,
    mc_ult_cd: int = 0,
    ch_s1_cd: int = 0,
    ch_s3_cd: int = 0,
    oro_s1_cd: int = 0,
    oro_s3_cd: int = 0,
    rei_s3_cd: int = 0,
    rei_s4_cd: int = 9,
    hades_cd: int = 0,
    hades_sup_cd: int = 0,
    s000_cd: int = 3,
    oro_sum_cd: int = 6,
    sariel_cd: int = 0,
    luci_cd: int = 0,
) -> dict:
    slot3_pos = 3 if slot3_unit == "ティコ" else (4 if slot3_unit == "ニーア" else 5)
    mc_ab1 = (
        {"ability-id": "204202", "ability-name": "エーテルブラストIV＋", "ability-recast": 0, "class": "ico-ability"}
        if mc_transformed
        else {"ability-id": "204202", "ability-name": "アセンダンス・ブルー", "ability-recast": 0, "class": "ico-ability"}
    )
    mc_ab4 = {"ability-id": "204299", "ability-name": "エーテル・ゼノグロシア", "ability-recast": mc_ult_cd, "class": "ico-ability" + (" disabled" if mc_ult_cd else "")}

    slot3_abilities: dict[str, list[dict]] = {}
    if slot3_unit == "ニーア":
        slot3_abilities = {
            "1": [{"ability-id": "236221", "ability-name": "死ト愛ノ世界＋", "ability-recast": 0, "class": "ico-ability"}],
            "2": [{"ability-id": "236231", "ability-name": "愛シイ人＋", "ability-recast": 0, "class": "ico-ability"}],
            "3": [{"ability-id": "250011", "ability-name": "終焉ノ愛", "ability-recast": 0, "class": "ico-ability"}],
            "4": [{"ability-id": "236251", "ability-name": "永久ノ誓イ", "ability-recast": 0, "class": "ico-ability"}],
        }
    elif slot3_unit == "レイ":
        slot3_abilities = {
            "1": [{"ability-id": "220311", "ability-name": "阿頼耶識＋", "ability-recast": 0, "ability-recast-max": 0, "class": "ico-ability"}],
            "2": [{"ability-id": "220331", "ability-name": "解脱＋", "ability-recast": 0, "class": "ico-ability"}],
            "3": [{"ability-id": "220341", "ability-name": "白眼視", "ability-recast": rei_s3_cd, "class": "ico-ability" + (" disabled" if rei_s3_cd else "")}],
            "4": [{"ability-id": "220352", "ability-name": "天の逆手", "ability-recast": rei_s4_cd, "class": "ico-ability" + (" disabled" if rei_s4_cd else "")}],
        }

    # player.param 长度 6 以兼容 formation=[0,1,2,slot3_pos]
    params = [
        {"pid": "370901_01", "name": "リリン", "attr": 6, "hp": party_hp[0], "hpmax": 161_000, "recast": party_ca[0], "alive": 1, "condition": {"buff": [{"status": b} for b in (mc_buffs or ["65328"])], "debuff": []}},
        {"pid": "3040610_01", "name": "シャトラ", "attr": 6, "hp": party_hp[1], "hpmax": 149_000, "recast": party_ca[1], "alive": 1, "condition": {"buff": [], "debuff": []}},
        {"pid": "3040536_01", "name": "オロロジャイア", "attr": 6, "hp": party_hp[2], "hpmax": 113_000, "recast": party_ca[2], "alive": 1, "condition": {"buff": [{"status": b} for b in (oro_buffs or [])], "debuff": []}},
        {"pid": "3040337_01", "name": "ティコ", "attr": 5, "hp": party_hp[3] if slot3_unit == "ティコ" else 0, "hpmax": 24_000, "recast": 30, "alive": 1 if slot3_unit == "ティコ" else 0, "condition": {"buff": [], "debuff": []}},
        {"pid": "3040169_01", "name": "ニーア", "attr": 6, "hp": party_hp[3] if slot3_unit == "ニーア" else 0, "hpmax": 110_000, "recast": party_ca[3], "alive": 1 if slot3_unit == "ニーア" else 0, "condition": {"buff": [{"status": "6415_13"}], "debuff": []}},
        {"pid": "3040265_01", "name": "レイ", "attr": 6, "hp": party_hp[3] if slot3_unit == "レイ" else 130_840, "hpmax": 130_840, "recast": party_ca[3], "alive": 1 if slot3_unit == "レイ" else 0, "condition": {"buff": [], "debuff": []}},
    ]
    oro_s3_name = "ヴィンケレ・カルクルス" if any(b == "7928_4" for b in (oro_buffs or [])) else "カーザ・トラクト"
    payload = {
        "raid_id": 47699900001,
        "quest_id": 305491,
        "turn": turn,
        "is_trial_multi": is_trial_multi,
        "special_skill_flag": special_skill_flag,
        "chain_burst_gauge": fc_gauge,
        "summon_enable": summon_enable,
        "chat_temporary_flag": chat_temp_flag,
        "temporary": {"small": str(pot_small), "large": str(pot_large)},
        "formation": [0, 1, 2, slot3_pos],
        "boss": {
            "param": [
                {
                    "monster": boss_name,
                    "hp": hp,
                    "hpmax": 6_000_000_000,
                    "recast": 1,
                    "recastmax": 3,
                    "condition": {
                        "buff": [{"status": b} for b in (boss_buffs or ["7636_2_1", "7636_3_1", "7637_1_1"])],
                        "debuff": [{"status": d} for d in (boss_debuffs or [])],
                    },
                }
            ]
        },
        "player": {"param": params},
        "ability": {
            "1": {
                "pos": 0,
                "list": {
                    "1": [mc_ab1],
                    "2": [{"ability-id": "204203", "ability-name": "バースト・リフレイン", "ability-recast": mc_s2_cd, "class": "ico-ability" + (" disabled" if mc_s2_cd else "")}],
                    "3": [{"ability-id": "8001", "ability-name": "ハイチェイサー", "ability-recast": mc_s3_cd, "class": "ico-ability" + (" disabled" if mc_s3_cd else "")}],
                    "4": [mc_ab4],
                },
            },
            "2": {
                "pos": 1,
                "list": {
                    "1": [{"ability-id": "245891", "ability-name": "三思九丑＋", "ability-recast": ch_s1_cd, "class": "ico-ability" + (" disabled" if ch_s1_cd else "")}],
                    "2": [{"ability-id": "245892", "ability-name": "噴射水筒＋", "ability-recast": 0, "class": "ico-ability"}],
                    "3": [{"ability-id": "245893", "ability-name": "猛夢丑", "ability-recast": ch_s3_cd, "class": "ico-ability" + (" disabled" if ch_s3_cd else "")}],
                },
            },
            "3": {
                "pos": 2,
                "list": {
                    "1": [{"ability-id": "240681", "ability-name": "ミスティカ・オーラム＋", "ability-recast": oro_s1_cd, "class": "ico-ability" + (" disabled" if oro_s1_cd else "")}],
                    "2": [{"ability-id": "240682", "ability-name": "イアム・ディプラーヴォ＋", "ability-recast": 0, "class": "ico-ability"}],
                    "3": [{"ability-id": "240711", "ability-name": oro_s3_name, "ability-recast": oro_s3_cd, "class": "ico-ability" + (" disabled" if oro_s3_cd else "")}],
                },
            },
            "4": {"pos": slot3_pos, "list": slot3_abilities},
        },
        "summon": [
            {"id": "2040090000", "name": "ハデス", "recast": hades_cd, "is_quick_summon": False},
            {"id": "2040425000", "name": "トリプルゼロ", "recast": s000_cd, "is_quick_summon": False},
            {"id": "2040433000", "name": "オロロジャイア", "recast": oro_sum_cd, "is_quick_summon": False},
            {"id": "2040328000", "name": "サリエル", "recast": sariel_cd, "is_quick_summon": False},
            {"id": "2040056000", "name": "ルシフェル", "recast": luci_cd, "is_quick_summon": True},
        ],
        "supporter": {"id": "2040090000", "name": "ハデス", "recast": hades_sup_cd},
    }
    if omens:
        payload["special_skill_indicate"] = [{"interrupt_display_text": omens}]
    return payload


class TestTengenPlanner(unittest.TestCase):
    def test_t1_waits_for_tico_swap_then_runs_golden_axis_with_stamp(self) -> None:
        adv = TengenLiveAdvisor()
        # 进场 ティコ 仍在 4 号位 -> 等待交换
        snap_tico = adv.feed_packet("start", {}, _dark_zosimos_start(turn=1, slot3_unit="ティコ"))
        plan_tico = snap_tico["action_plan"]
        self.assertEqual(validate_turn_plan(plan_tico, snap_tico), [])
        self.assertEqual(plan_tico["next_action"]["kind"], ACTION_WAIT_ENTRY)

        # ニーア 上场后 -> 先发表情领蓝药 + T1 黄金轴（绝不按主3）
        snap_nia = adv.feed_packet("start", {}, _dark_zosimos_start(turn=1, slot3_unit="ニーア", chat_temp_flag="0"))
        plan = snap_nia["action_plan"]
        self.assertEqual(validate_turn_plan(plan, snap_nia), [])
        kinds = [a["kind"] for a in plan["actions"]]
        self.assertEqual(kinds[0], ACTION_SEND_STAMP)
        self.assertEqual(kinds[-1], ACTION_ATTACK)
        # 校验混合队列标记：主角1变身/选目标/召唤为 barrier=True，暗牛1/时龙1/妮娅4为 barrier=False
        by_lbl = {a["label"]: a for a in plan["actions"]}
        self.assertTrue(by_lbl["主角1(变身)"]["barrier"])
        self.assertFalse(by_lbl["暗牛1"]["barrier"])
        self.assertFalse(by_lbl["时龙1"]["barrier"])
        self.assertTrue(by_lbl["妮娅2→时龙"]["barrier"])
        self.assertEqual(by_lbl["妮娅2→时龙"]["target_slot"], 2)
        self.assertIn("召 哈迪斯(T1开1074)", by_lbl)
        self.assertEqual(by_lbl["召 哈迪斯(T1开1074)"]["kind"], ACTION_SUMMON)
        # 时龙3 (カーザ・トラクト) 必须在 T1 所有其他主动技之后、Attack 之前最后施放
        self.assertIn("时龙3(全队-1CD)", by_lbl)
        self.assertEqual(by_lbl["时龙3(全队-1CD)"]["skill_name"], "カーザ・トラクト")
        self.assertIsNone(by_lbl["时龙3(全队-1CD)"]["sub_choice"])
        self.assertTrue(by_lbl["时龙3(全队-1CD)"]["barrier"])
        labels = [a["label"] for a in plan["actions"]]
        self.assertGreater(labels.index("时龙3(全队-1CD)"), labels.index("暗牛3(T1援护)"))
        self.assertLess(labels.index("时龙3(全队-1CD)"), labels.index("点击 Attack"))
        self.assertFalse(any("ハイチェイサー" in (a.get("skill_name") or "") for a in plan["actions"]))

        # 收到表情回包后不再重复发表情
        snap_after_stamp = adv.feed_packet("stamp", {}, {"temporary": {"large": "2"}})
        self.assertEqual(validate_turn_plan(snap_after_stamp["action_plan"], snap_after_stamp), [])
        self.assertNotIn(ACTION_SEND_STAMP, [a["kind"] for a in snap_after_stamp["action_plan"]["actions"]])

    def test_mid_turn_heal_sync_prevents_infinite_potion_loop(self) -> None:
        adv = TengenLiveAdvisor()
        # 40% 后光轮 Lv2，0妈 3.9w 血处于致死线；暗牛3/路西法/时龙召均 CD，应单人 Guard 或绿药急救
        # 设 0妈 在 40% 后 3 驱散外常规回合且已提前设成 15% 斩杀前不可单 Guard（如 OUGI_4TA 或设无路西法+绿药验证）
        start = _dark_zosimos_start(
            turn=24,
            hp=1_500_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_5", "7696_2"],
            omens=["40ヒット"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "3280"],
            party_hp=(150_000, 140_000, 100_000, 35_000),
            ch_s3_cd=5,
            luci_cd=5,
            oro_sum_cd=5,
            pot_small=2,
            pot_large=1,
        )
        # 在 40Hit 回合先让 0妈 无法单 Guard？不对，0妈在 40Hit 可单人 Guard 免费保命！验证优先单人 Guard 省绿药！
        snap = adv.feed_packet("start", {}, start)
        plan = snap["action_plan"]
        self.assertEqual(validate_turn_plan(plan, snap), [])
        self.assertIn(ACTION_SET_GUARD, [a["kind"] for a in plan["actions"]])
        self.assertNotIn(ACTION_USE_POTION, [a["kind"] for a in plan["actions"]])

        # 切换到 40% 进场不可复活白字场景（不能 Guard，必须吃绿药，吃完回包更新血量后绝不再吃第二瓶）
        adv2 = TengenLiveAdvisor()
        start_40 = _dark_zosimos_start(
            turn=18,
            hp=2_400_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_10"],
            boss_debuffs=["6802_1"],  # 白眼视已生效
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            oro_buffs=["7928_4"],
            party_hp=(150_000, 140_000, 100_000, 28_000),  # 仅 0妈 < 35000 白字线
            luci_cd=5,
            oro_sum_cd=5,
            pot_small=2,
            pot_large=1,
        )
        snap_before = adv2.feed_packet("start", {}, start_40)
        plan_before = snap_before["action_plan"]
        self.assertEqual(validate_turn_plan(plan_before, snap_before), [])
        pot_acts = [a for a in plan_before["actions"] if a["kind"] == ACTION_USE_POTION]
        self.assertEqual(len(pot_acts), 1)
        self.assertEqual(pot_acts[0]["potion_kind"], "green")
        self.assertEqual(pot_acts[0]["target_slot"], 3)

        # 模拟吃绿药回包（cmd="heal" 将 slot 3 血量抬回 130,840，small: 2 -> 1）
        snap_after = adv2.feed_packet(
            "temporary",
            {},
            {
                "scenario": [
                    {"cmd": "heal", "to": "player", "list": [{"pos": 3, "value": 102_840, "hp": 130_840}]},
                    {"cmd": "temporary", "small": "1", "large": "1"},
                ],
                "status": {"turn": 18},
            },
        )
        plan_after = snap_after["action_plan"]
        self.assertEqual(validate_turn_plan(plan_after, snap_after), [])
        self.assertEqual([a["kind"] for a in plan_after["actions"]], [ACTION_ATTACK])

    def test_guard_setting_sync_avoids_redundant_guard_loop(self) -> None:
        adv = TengenLiveAdvisor()
        # 土 Lv1 且满 FC（远离切阶段且无加速冲线资源）-> 省 FC 全员 Guard 硬吃
        start = _dark_zosimos_start(
            turn=6,
            hp=5_800_000_000,
            boss_name="Lv325 六竜の「碧」と「金」",
            boss_buffs=["7636_2_1", "7636_3_1", "7637_1_1"],
            omens=["フェイタルチェイン"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            mc_s3_cd=5,
            ch_s1_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        snap1 = adv.feed_packet("start", {}, start)
        plan1 = snap1["action_plan"]
        self.assertEqual(validate_turn_plan(plan1, snap1), [])
        g_acts = [a for a in plan1["actions"] if a["kind"] == ACTION_SET_GUARD]
        self.assertEqual(len(g_acts), 1)
        self.assertEqual(g_acts[0]["guard_mode"], "all")

        # 收到 guard_setting 回包后，所有 4 人（pos 0,1,2,5）已处于 Guard 态 -> 下次重算仅剩 ATTACK
        snap2 = adv.feed_packet(
            "guard_setting",
            {"is_all": True, "target_num": 0},
            {
                "guard_status": {
                    "0": {"target_num": 0, "is_guard_status": 1},
                    "1": {"target_num": 1, "is_guard_status": 1},
                    "2": {"target_num": 2, "is_guard_status": 1},
                    "5": {"target_num": 5, "is_guard_status": 1},
                }
            },
        )
        plan2 = snap2["action_plan"]
        self.assertEqual(validate_turn_plan(plan2, snap2), [])
        self.assertEqual([a["kind"] for a in plan2["actions"]], [ACTION_ATTACK])

    def test_trial40_safety_wait_pearls_and_backup_gate(self) -> None:
        adv = TengenLiveAdvisor()
        adv.allow_backup_at_40 = True
        # 剩 18TA 且有外玉 -> 绝不提前原地等待，应积极打 TA 推进（如 暗牛1 / 主角3 / Attack）
        start_trial_18 = _dark_zosimos_start(
            turn=18,
            hp=2_400_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_6", "7667_1", "7667_2", "7667_3", "7667_4", "7667_5", "7667_6", "7674", "3226", "3228_6"],
            omens=["3回攻撃18回/奥義18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            s000_cd=0,
            ch_s1_cd=0,
            mc_s3_cd=0,
            is_trial_multi=True,
        )
        snap_18 = adv.feed_packet("start", {}, start_trial_18)
        plan_18 = snap_18["action_plan"]
        self.assertEqual(validate_turn_plan(plan_18, snap_18), [])
        self.assertNotIn(ACTION_WAIT_PEARLS, [a["kind"] for a in plan_18["actions"]])
        self.assertEqual(plan_18["actions"][-1]["kind"], ACTION_ATTACK)
        self.assertTrue(any("三思九丑" in (a.get("skill_name") or "") for a in plan_18["actions"]))

        # 练习房：即使 allow_backup_at_40=True 也绝不放野；剩 4TA 且有外玉 -> 原地等 5 分钟，严禁暗牛1与000黑翼
        start_trial = _dark_zosimos_start(
            turn=21,
            hp=2_300_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_6", "7667_1", "7667_2", "7667_3", "7667_4", "7667_5", "7667_6", "7674", "3226", "3228_4"],
            omens=["3回攻撃4回/奥義18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            s000_cd=0,
            ch_s1_cd=0,
            is_trial_multi=True,
        )
        snap = adv.feed_packet("start", {}, start_trial)
        plan = snap["action_plan"]
        self.assertEqual(validate_turn_plan(plan, snap), [])
        self.assertEqual([a["kind"] for a in plan["actions"]], [ACTION_WAIT_PEARLS])

        # 真实自发且 allow_backup_at_40=True -> 先开救援再等外玉
        adv_real = TengenLiveAdvisor()
        adv_real.allow_backup_at_40 = True
        start_real = dict(start_trial)
        start_real["is_trial_multi"] = False
        snap_real = adv_real.feed_packet("start", {}, start_real)
        self.assertEqual(validate_turn_plan(snap_real["action_plan"], snap_real), [])
        self.assertEqual([a["kind"] for a in snap_real["action_plan"]["actions"]], [ACTION_BACKUP_REQUEST, ACTION_WAIT_PEARLS])

        # 外玉全清后剩 4TA -> 严禁按暗牛 1 偷跑与 20 层主角终极技，但可白嫖 Q 召路西法 / 时龙 1(续3280) / 主角 1
        start_cleared = _dark_zosimos_start(
            turn=21,
            hp=2_300_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_6", "7667_6", "7674", "3226", "3228_4"],
            omens=["3回攻撃4回/奥義18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            s000_cd=0,
            ch_s1_cd=0,
            luci_cd=0,
        )
        snap_clr = adv.feed_packet("start", {}, start_cleared)
        plan_clr = snap_clr["action_plan"]
        self.assertEqual(validate_turn_plan(plan_clr, snap_clr), [])
        self.assertFalse(any("三思九丑" in (a.get("skill_name") or "") for a in plan_clr["actions"]))
        self.assertFalse(any("アブスティエンス" in (a.get("skill_name") or "") for a in plan_clr["actions"]))
        self.assertTrue(any(a["kind"] == ACTION_SUMMON and "ルシフェル" in (a.get("summon_name") or "") for a in plan_clr["actions"]))
        self.assertEqual(plan_clr["actions"][-1]["kind"], ACTION_ATTACK)

    def test_aurora_bane_halo_cap_and_15pct_redlines(self) -> None:
        # 1. 極光の禍 + 極光の帳 在场：全员 Guard 且绝不交 0妈3
        adv = TengenLiveAdvisor()
        start_ab = _dark_zosimos_start(
            turn=22,
            hp=2_200_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_6", "7696_5", "7674", "3226"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            rei_s3_cd=0,
            luci_cd=5,
        )
        snap_ab = adv.feed_packet("start", {}, start_ab)
        plan_ab = snap_ab["action_plan"]
        self.assertEqual(validate_turn_plan(plan_ab, snap_ab), [])
        self.assertIn(ACTION_SET_GUARD, [a["kind"] for a in plan_ab["actions"]])
        # 绝不交 0妈3(白眼視)；0妈1(阿頼耶識＋)不计光轮活性，允许先解绑以便 0妈一起 Guard 防极光秒杀
        ab_names = [a.get("skill_name") or "" for a in plan_ab["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertFalse(any("白眼視" in nm for nm in ab_names))
        self.assertTrue(all("阿頼耶識" in nm for nm in ab_names))

        # 2. 15% 锁血无 FC -> PAUSE_ALERT；有 FC -> CAST_FC
        adv15 = TengenLiveAdvisor()
        start_15_nofc = _dark_zosimos_start(
            turn=29,
            hp=900_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_4", "7696_1"],
            omens=["フェイタルチェイン"],
            fc_gauge=80,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
        )
        snap_nofc = adv15.feed_packet("start", {}, start_15_nofc)
        self.assertEqual(snap_nofc["action_plan"]["next_action"]["kind"], ACTION_PAUSE_ALERT)
        self.assertEqual(snap_nofc["action_plan"]["next_action"]["alert_code"], "MISSING_FC_15")

        start_15_fc = _dark_zosimos_start(
            turn=29,
            hp=900_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_4", "7696_1"],
            omens=["フェイタルチェイン"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
        )
        snap_fc = adv15.feed_packet("start", {}, start_15_fc)
        self.assertEqual(validate_turn_plan(snap_fc["action_plan"], snap_fc), [])
        self.assertEqual(snap_fc["action_plan"]["next_action"]["kind"], ACTION_CAST_FC)

        # 3. 12% 2000w 奥义：000 黑翼就绪 -> 召 000 + 关奥义；无 000 -> 主角 2 + 开奥义
        start_12_b = _dark_zosimos_start(
            turn=30,
            hp=720_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_4", "7696_1"],
            omens=["20,000,000奥義ダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            s000_cd=0,
            mc_s2_cd=0,
        )
        snap_12b = adv15.feed_packet("start", {}, start_12_b)
        self.assertEqual(validate_turn_plan(snap_12b["action_plan"], snap_12b), [])
        self.assertEqual(snap_12b["action_plan"]["next_action"]["kind"], ACTION_SUMMON)
        self.assertEqual(snap_12b["action_plan"]["next_action"]["summon_name"], "トリプルゼロ")
        self.assertFalse(snap_12b["action_plan"]["ougi_on"])

        start_12_s2 = _dark_zosimos_start(
            turn=30,
            hp=720_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_4", "7696_1"],
            omens=["20,000,000奥義ダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            s000_cd=5,
            mc_s2_cd=0,
        )
        snap_12s2 = adv15.feed_packet("start", {}, start_12_s2)
        self.assertEqual(validate_turn_plan(snap_12s2["action_plan"], snap_12s2), [])
        self.assertEqual(snap_12s2["action_plan"]["next_action"]["kind"], ACTION_CAST_ABILITY)
        self.assertIn("バースト", snap_12s2["action_plan"]["next_action"]["skill_name"])
        self.assertTrue(snap_12s2["action_plan"]["ougi_on"])
        self.assertIn(ACTION_SET_OUGI, [a["kind"] for a in snap_12s2["action_plan"]["actions"]])

    def test_wind_5_ougi_unlink_and_next_turn_relink(self) -> None:
        adv = TengenLiveAdvisor()
        # 风 5 奥义：主角2就绪(+2奥)，暗牛100%(+1奥)，时龙90%(链后120% +1奥)，0妈绑定时仅4奥，解绑后链式充能可达100%凑5奥！
        start_5o = _dark_zosimos_start(
            turn=12,
            hp=4_000_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_1", "7636_4_2", "7637_1_2"],
            omens=["奥義5回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            party_ca=(30, 100, 90, 60),
            mc_s2_cd=0,
            hades_cd=5,
            hades_sup_cd=5,
        )
        snap = adv.feed_packet("start", {}, start_5o)
        plan = snap["action_plan"]
        self.assertEqual(validate_turn_plan(plan, snap), [])
        self.assertTrue(plan["ougi_on"])
        unbinds = [a for a in plan["actions"] if a.get("toggle_unbind")]
        self.assertEqual(len(unbinds), 1)
        self.assertTrue(unbinds[0]["barrier"])

        # 下回合 0妈 未绑定主角 -> 自动重套 0妈1→主角
        start_next = _dark_zosimos_start(
            turn=13,
            hp=3_800_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_2", "7636_4_0", "7637_1_2"],
            omens=["20,000,000ダメージ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "1074"],  # 无 6107
            hades_cd=5,
            hades_sup_cd=5,
        )
        snap2 = adv.feed_packet("start", {}, start_next)
        plan2 = snap2["action_plan"]
        self.assertEqual(validate_turn_plan(plan2, snap2), [])
        relinks = [a for a in plan2["actions"] if a["kind"] == ACTION_CAST_ABILITY and a.get("target_slot") == 0 and "阿頼耶識" in (a.get("skill_name") or "")]
        self.assertEqual(len(relinks), 1)

    def test_unexpected_core_death_pauses_with_alert(self) -> None:
        adv = TengenLiveAdvisor()
        start_dead = _dark_zosimos_start(
            turn=14,
            hp=3_500_000_000,
            slot3_unit="レイ",
            party_hp=(150_000, 140_000, 0, 120_000),
        )
        start_dead["player"]["param"][2]["alive"] = 0
        snap = adv.feed_packet("start", {}, start_dead)
        plan = snap["action_plan"]
        self.assertEqual(validate_turn_plan(plan, snap), [])
        self.assertEqual(plan["next_action"]["kind"], ACTION_PAUSE_ALERT)
        self.assertEqual(plan["next_action"]["alert_code"], "UNEXPECTED_DEATH")

    def test_15_percent_death_keeps_fighting_and_wipe_pauses_and_telemetry(self) -> None:
        # 1. 40%~15% 核心阵亡依然暂停报警
        adv_mid = TengenLiveAdvisor()
        st_mid = _dark_zosimos_start(
            turn=25,
            hp=1_500_000_000,  # 25%
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_4", "7696_1"],
            slot3_unit="レイ",
            party_hp=(120_000, 120_000, 100_000, 0),
        )
        st_mid["player"]["param"][3]["alive"] = 0
        st_mid["twitter"] = {"battle_id": "ABCD1234"}
        st_mid["timer"] = 1400  # elapsed 400s (>=5m)
        snap_mid = adv_mid.feed_packet("start", {}, st_mid)
        self.assertEqual(snap_mid["battle_id"], "ABCD1234")
        self.assertGreaterEqual(snap_mid["elapsed_sec"], 399)
        self.assertEqual(snap_mid["phase_label"], "40~15% 光轮")
        self.assertEqual(len(snap_mid["party"]), 4)
        self.assertEqual(snap_mid["action_plan"]["next_action"]["alert_code"], "UNEXPECTED_DEATH")

        # 2. 进 15% 后有人阵亡（0妈死）不暂停，继续尽力打
        adv_15 = TengenLiveAdvisor()
        st_15 = _dark_zosimos_start(
            turn=34,
            hp=720_000_000,  # 12%
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_3", "7696_1"],
            omens=["20,000,000アビダメ"],
            slot3_unit="レイ",
            party_hp=(120_000, 120_000, 100_000, 0),
            mc_buffs=["653210"],
        )
        st_15["player"]["param"][3]["alive"] = 0
        snap_15 = adv_15.feed_packet("start", {}, st_15)
        self.assertEqual(snap_15["phase_label"], "15% 斩杀")
        self.assertEqual(validate_turn_plan(snap_15["action_plan"], snap_15), [])
        self.assertNotEqual(snap_15["action_plan"]["next_action"]["kind"], ACTION_PAUSE_ALERT)
        self.assertEqual(snap_15["action_plan"]["actions"][-1]["kind"], ACTION_ATTACK)

        # 3. 15% 全队团灭 -> PARTY_WIPED 暂停报警
        adv_wipe = TengenLiveAdvisor()
        st_wipe = _dark_zosimos_start(
            turn=36,
            hp=300_000_000,  # 5%
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_3", "7696_1"],
            slot3_unit="レイ",
            party_hp=(0, 0, 0, 0),
        )
        for p in st_wipe["player"]["param"]:
            p["alive"] = 0
        snap_wipe = adv_wipe.feed_packet("start", {}, st_wipe)
        self.assertEqual(snap_wipe["action_plan"]["next_action"]["kind"], ACTION_PAUSE_ALERT)
        self.assertEqual(snap_wipe["action_plan"]["next_action"]["alert_code"], "PARTY_WIPED")

    def test_lucifer_q_summon_and_chatra_s1_cadence_and_stage3_we_fc_hold(self) -> None:
        # 1. T2+ 路西法 Q 召好了就点 + 暗牛 1 第 2 次（casts=1<2）好了就交
        adv = TengenLiveAdvisor()
        adv.chatra_s1_casts = 1
        start_t9 = _dark_zosimos_start(
            turn=9,
            hp=4_600_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_1", "7636_4_1", "7637_1_2"],
            omens=["20,000,000ダメージ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            ch_s1_cd=0,
            luci_cd=0,
            hades_cd=0,
        )
        snap9 = adv.feed_packet("start", {}, start_t9)
        plan9 = snap9["action_plan"]
        self.assertEqual(validate_turn_plan(plan9, snap9), [])
        self.assertTrue(any("三思九丑" in (a.get("skill_name") or "") for a in plan9["actions"]))
        sum_acts = [a for a in plan9["actions"] if a["kind"] == ACTION_SUMMON]
        self.assertEqual(len(sum_acts), 1)
        self.assertEqual(sum_acts[0]["summon_name"], "ルシフェル")
        self.assertTrue(sum_acts[0]["use_quick"])

        # 2. 暗牛 1 第 3 次（casts=2）带双人偷跑：常规回合保留，遇 暗10DB 需补弱体时主动施放并设为同步屏障
        adv.chatra_s1_casts = 2
        start_db = _dark_zosimos_start(
            turn=10,
            hp=4_900_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_1", "7636_6_2", "7637_1_1"],
            omens=["弱体効果10回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074"],
            ch_s1_cd=0,
            mc_s3_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        snap_db = adv.feed_packet("start", {}, start_db)
        plan_db = snap_db["action_plan"]
        self.assertEqual(validate_turn_plan(plan_db, snap_db), [])
        ch1_db = [a for a in plan_db["actions"] if "三思九丑" in (a.get("skill_name") or "")]
        self.assertEqual(len(ch1_db), 1)
        self.assertTrue(ch1_db[0]["barrier"])

        # 3. 土FC 与 风5奥义统一标准：
        #    - 段初/段中（57.7% 远离40%换阶段）且 Lv1：不交 FC / 不烧稀缺 CD，省资源 Guard 硬吃；
        #    - 临近换阶段（42.5% 本回合即跨40%且无法钓鱼）且 Lv1：有条件解必须立刻解掉清0过阶段，绝不硬吃徒增 +2 永久坩埚！
        adv_we = TengenLiveAdvisor()
        adv_we.chatra_s1_casts = 2
        start_we_mid = _dark_zosimos_start(
            turn=16,
            hp=3_462_000_000,  # 57.7%（远离40%换阶段）
            boss_name="Lv325 六竜の「碧」と「金」",
            boss_buffs=["7636_2_1", "7636_3_1", "7637_1_4", "3215", "3216"],
            omens=["フェイタルチェイン"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            ch_s1_cd=5,
            mc_s3_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=6,
        )
        snap_we_mid = adv_we.feed_packet("start", {}, start_we_mid)
        plan_we_mid = snap_we_mid["action_plan"]
        self.assertEqual(validate_turn_plan(plan_we_mid, snap_we_mid), [])
        self.assertNotIn(ACTION_CAST_FC, [a["kind"] for a in plan_we_mid["actions"]])
        self.assertIn("可放掉省 FC", snap_we_mid["recommendation"]["headline"])

        start_we_cross = _dark_zosimos_start(
            turn=19,
            hp=2_550_000_000,  # 42.5%（本回合即将切40%，无法再钓鱼）
            boss_name="Lv325 六竜の「碧」と「金」",
            boss_buffs=["7636_2_1", "7636_3_1", "7637_1_4"],
            omens=["フェイタルチェイン"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            ch_s1_cd=5,
            mc_s3_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=6,
        )
        snap_we_cross = adv_we.feed_packet("start", {}, start_we_cross)
        plan_we_cross = snap_we_cross["action_plan"]
        self.assertEqual(validate_turn_plan(plan_we_cross, snap_we_cross), [])
        self.assertIn(ACTION_CAST_FC, [a["kind"] for a in plan_we_cross["actions"]])
        self.assertIn("换阶段前土FC", snap_we_cross["recommendation"]["headline"])

        # 风5奥义同标准：段中（76.4%）风Lv1 且需烧主角4刷主角2 -> 省资源 Guard；临近换阶段（62.0%）风Lv1 且可解 -> 立刻解掉清0
        adv_fw = TengenLiveAdvisor()
        start_fw_mid = _dark_zosimos_start(
            turn=10,
            hp=4_584_000_000,  # 76.4%（远离60%）
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_2", "7636_4_1", "7637_1_2"],
            omens=["奥義5回"],
            slot3_unit="レイ",
            party_ca=(30, 100, 100, 100),
            mc_buffs=["653210", "6107", "1074"],
            mc_s2_cd=3,
            mc_ult_cd=0,
            ch_s1_cd=5,
            luci_cd=6,
            hades_cd=7,
            hades_sup_cd=7,
        )
        snap_fw_mid = adv_fw.feed_packet("start", {}, start_fw_mid)
        self.assertEqual(validate_turn_plan(snap_fw_mid["action_plan"], snap_fw_mid), [])
        self.assertIn(ACTION_SET_GUARD, [a["kind"] for a in snap_fw_mid["action_plan"]["actions"]])
        self.assertFalse(any("ゼノグロシア" in (a.get("skill_name") or "") for a in snap_fw_mid["action_plan"]["actions"]))

        start_fw_cross = _dark_zosimos_start(
            turn=14,
            hp=3_720_000_000,  # 62.0%（本回合即将切60%）
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_2", "7636_4_1", "7637_1_2"],
            omens=["奥義5回"],
            slot3_unit="レイ",
            party_ca=(30, 100, 100, 100),
            mc_buffs=["653210", "6107", "1074"],
            mc_s2_cd=3,
            mc_ult_cd=0,
            ch_s1_cd=5,
            luci_cd=6,
            hades_cd=7,
            hades_sup_cd=7,
        )
        snap_fw_cross = adv_fw.feed_packet("start", {}, start_fw_cross)
        self.assertEqual(validate_turn_plan(snap_fw_cross["action_plan"], snap_fw_cross), [])
        self.assertTrue(any("ゼノグロシア" in (a.get("skill_name") or "") for a in snap_fw_cross["action_plan"]["actions"]))

        # 4. 时龙召压线换阶段：T6+ 无 7980 Buff 时将「召时龙+主角1(5T爆发)」纳入压线计算；交完挂 7981 自动第一时间按 アセンダンス・ブルー；再召唤不可(recast=99999)绝不再选
        adv_oro = TengenLiveAdvisor()
        adv_oro.chatra_s1_casts = 2
        start_push = _dark_zosimos_start(
            turn=14,
            hp=3_852_000_000,  # 64.2%，裸 A 3.1% 到 61.1%（差 1.1% 进 60% 切阶段）
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_2", "7636_4_1", "7637_1_2"],
            omens=["20,000,000ダメージ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            ch_s1_cd=5,
            mc_s2_cd=5,
            mc_s3_cd=5,
            hades_cd=7,
            hades_sup_cd=7,
            luci_cd=6,
        )
        # 确保主角1/暗牛2/时龙2也在 CD，迫使 burst_push 选用时龙召 (+1.35%) 跨过 60% 换阶段
        start_push["ability"]["1"]["list"]["1"][0]["ability-name"] = "エーテルブラストIV＋"
        start_push["ability"]["1"]["list"]["1"][0]["ability-recast"] = 5
        for p_idx in ("2", "3"):
            for ab_list in start_push["ability"][p_idx]["list"].values():
                for ab_item in ab_list:
                    if ab_item["ability-name"] in ("噴射水筒＋", "イアム・ディプラーヴォ＋"):
                        ab_item["ability-recast"] = 5
        start_push["summon"][2]["recast"] = "0"  # オロロジャイア 就绪
        snap_push = adv_oro.feed_packet("start", {}, start_push)
        self.assertTrue(snap_push["burst_push"]["can_push"])
        self.assertTrue(any("召时龙" in s for s in snap_push["burst_push"]["skills"]))
        # 交完时龙召后挂上 7981 且 recast=99999 -> 立刻按 アセンダンス・ブルー，且 oro_summon_ok 永久为 False
        adv_oro.feed_packet(
            "summon",
            {"summon_id": "3"},
            {"scenario": [{"cmd": "summon", "kind": "summon_2040433000_01_attack", "name": "因果継ぐ咆哮"}]},
        )
        start_after_oro = _dark_zosimos_start(
            turn=14,
            hp=3_840_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_2", "7636_4_1", "7637_1_2"],
            omens=["20,000,000ダメージ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074", "7981"],
            ch_s1_cd=5,
            luci_cd=6,
            hades_cd=7,
            hades_sup_cd=7,
        )
        start_after_oro["ability"]["1"]["list"]["1"][0]["ability-name"] = "アセンダンス・ブルー"
        start_after_oro["ability"]["1"]["list"]["1"][0]["ability-recast"] = 0
        start_after_oro["summon"][2]["recast"] = "99999"
        start_after_oro["summon"][2]["special_once_flag"] = True
        snap_after_oro = adv_oro.feed_packet("start", {}, start_after_oro)
        self.assertTrue(adv_oro.oro_summon_used)
        self.assertFalse(adv_oro._inspect_party_flags()["oro_summon_ok"])
        self.assertEqual(snap_after_oro["action_plan"]["next_action"]["skill_name"], "アセンダンス・ブルー")

    def test_oro_s3_casa_t2_cadence_and_no_vincere_misclick(self) -> None:
        # 1. T6 未变身时龙3 (カーザ・トラクト) CD 就绪：好了就放，且排在同回合其他主动技之后、Guard 之前
        adv = TengenLiveAdvisor()
        adv.chatra_s1_casts = 1
        start_t6 = _dark_zosimos_start(
            turn=6,
            hp=5_800_000_000,
            boss_name="Lv325 六竜の「碧」と「金」",
            boss_buffs=["7636_2_1", "7636_3_1", "7637_1_1"],
            omens=["フェイタルチェイン"],
            fc_gauge=100,
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074"],
            oro_buffs=["7928_2", "6417", "3418"],
            ch_s1_cd=0,
            ch_s3_cd=5,
            oro_s3_cd=0,
            mc_s3_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        snap6 = adv.feed_packet("start", {}, start_t6)
        plan6 = snap6["action_plan"]
        self.assertEqual(validate_turn_plan(plan6, snap6), [])
        acts6 = plan6["actions"]
        ch1_idx = next((i for i, a in enumerate(acts6) if "三思九丑" in (a.get("skill_name") or "")), -1)
        casa_idx = next((i for i, a in enumerate(acts6) if "カーザ" in (a.get("skill_name") or "")), -1)
        guard_idx = next((i for i, a in enumerate(acts6) if a["kind"] == ACTION_SET_GUARD), -1)
        self.assertGreaterEqual(ch1_idx, 0)
        self.assertGreater(casa_idx, ch1_idx)
        self.assertGreater(guard_idx, casa_idx)
        self.assertIsNone(acts6[casa_idx]["sub_choice"])

        # 2. 因果 Lv4 变身 ヴィンケレ・カルクルス 后：常规回合与光5技能绝不会无 sub_choice 误点
        adv_lv4 = TengenLiveAdvisor()
        start_lv4 = _dark_zosimos_start(
            turn=10,
            hp=4_500_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_1", "7636_6_1", "7637_1_2"],
            omens=["アビリティ5回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            oro_buffs=["7928_4"],
            oro_s3_cd=0,
            ch_s1_cd=0,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
        )
        snap_lv4 = adv_lv4.feed_packet("start", {}, start_lv4)
        plan_lv4 = snap_lv4["action_plan"]
        self.assertEqual(validate_turn_plan(plan_lv4, snap_lv4), [])
        self.assertFalse(adv_lv4._inspect_party_flags()["oro_s3_casa_ok"])
        self.assertTrue(adv_lv4._inspect_party_flags()["oro_ult_ready"])
        self.assertFalse(
            any("ヴィンケレ" in (a.get("skill_name") or "") and a.get("sub_choice") is None for a in plan_lv4["actions"])
        )

    def test_first_10db_uses_only_mc_double_strike_and_saves_hades_ch2_oro2(self) -> None:
        # T2 光暗首个 10DB（带暗障壁 7635_6）：刻印10主角3套主角2动即够，
        # 按主角3前/后均绝不额外倾泻哈迪斯、暗牛2、时龙2（留技能解后续光5技能）！
        adv = TengenLiveAdvisor()
        adv.chatra_s1_casts = 1
        start_t2_before = _dark_zosimos_start(
            turn=2,
            hp=5_866_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_1", "7636_6_2", "7637_1_1", "7635_6"],
            omens=["弱体効果10回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074", "74582"],
            oro_buffs=["7928_2", "6417", "3418", "3280"],
            mc_s3_cd=0,
            ch_s1_cd=5,
            oro_s1_cd=8,
            oro_s3_cd=4,
            hades_cd=7,
            hades_sup_cd=0,
            luci_cd=6,
        )
        snap_before = adv.feed_packet("start", {}, start_t2_before)
        plan_before = snap_before["action_plan"]
        self.assertEqual(validate_turn_plan(plan_before, snap_before), [])
        acts_before = plan_before["actions"]
        self.assertTrue(any("ハイチェイサー" in (a.get("skill_name") or "") for a in acts_before))
        self.assertFalse(any("噴射水筒" in (a.get("skill_name") or "") for a in acts_before))
        self.assertFalse(any("イアム" in (a.get("skill_name") or "") for a in acts_before))
        self.assertFalse(any(a["kind"] == ACTION_SUMMON and "ハデス" in (a.get("summon_name") or "") for a in acts_before))

        # 按完主角3后：全队获得 6107(主角2动)，剩余 弱体効果4回，虽有暗障壁仍直接平 A，绝不按哈迪斯/暗牛2/时龙2
        start_t2_after = _dark_zosimos_start(
            turn=2,
            hp=5_858_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_1", "7636_6_2", "7637_1_1", "7635_6"],
            omens=["弱体効果4回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074", "6107"],
            oro_buffs=["7928_2", "6417", "3418", "6107", "3280"],
            mc_s3_cd=14,
            ch_s1_cd=5,
            oro_s1_cd=8,
            oro_s3_cd=4,
            hades_cd=7,
            hades_sup_cd=0,
            luci_cd=6,
        )
        start_t2_after["player"]["param"][1]["condition"]["buff"].append({"status": "6107"})
        start_t2_after["player"]["param"][4]["condition"]["buff"].append({"status": "6107"})
        # 模拟 T1 已交完妮娅 2/3/4 处于冷却态
        for sk_list in start_t2_after["ability"]["4"]["list"].values():
            for sk in sk_list:
                sk["ability-recast"] = 4
                sk["class"] = "ico-ability disabled"
        snap_after = adv.feed_packet("start", {}, start_t2_after)
        plan_after = snap_after["action_plan"]
        self.assertEqual(validate_turn_plan(plan_after, snap_after), [])
        self.assertEqual([a["kind"] for a in plan_after["actions"]], [ACTION_ATTACK])

    def test_dynamic_db_budget_oro_summon_5skill_mc4_and_mc_s1_50m_guard(self) -> None:
        # 1. 妮娅期 T7 10DB 且无主角3、时龙召就绪 -> 交时龙石套主角2动稳解 10DB + 续5T主角1
        adv_t7 = TengenLiveAdvisor()
        start_t7 = _dark_zosimos_start(
            turn=7,
            hp=5_180_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_3", "7636_6_2", "7637_1_1"],
            omens=["弱体効果10回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074"],
            oro_buffs=["7928_3", "3280", "6417", "3418"],
            mc_transformed=True,
            mc_s3_cd=10,
            ch_s1_cd=5,
            oro_s3_cd=4,
            oro_sum_cd=0,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        for sk_list in start_t7["ability"]["4"]["list"].values():
            for sk in sk_list:
                sk["ability-recast"] = 4
                sk["class"] = "ico-ability disabled"
        snap_t7 = adv_t7.feed_packet("start", {}, start_t7)
        plan_t7 = snap_t7["action_plan"]
        self.assertEqual(validate_turn_plan(plan_t7, snap_t7), [])
        self.assertTrue(any(a["kind"] == ACTION_SUMMON and "オロロジャイア" in (a.get("summon_name") or "") for a in plan_t7["actions"]))

        # 2. 光5技能常规不足5技但主角4就绪 + 红技在 CD -> 优先开主角4刷新红技（绝不直接 Guard）
        adv_5sk = TengenLiveAdvisor()
        start_5sk = _dark_zosimos_start(
            turn=4,
            hp=5_400_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_2", "7636_6_1", "7637_1_1"],
            omens=["アビリティ5回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074"],
            oro_buffs=["7928_2", "3280", "6417"],
            mc_transformed=True,
            mc_s2_cd=9,
            mc_s3_cd=10,
            mc_ult_cd=0,
            ch_s1_cd=3,
            ch_s3_cd=4,
            oro_s1_cd=5,
            oro_s3_cd=2,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        start_5sk["ability"]["2"]["list"]["2"][0]["ability-recast"] = 3
        start_5sk["ability"]["2"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_5sk["ability"]["3"]["list"]["2"][0]["ability-recast"] = 5
        start_5sk["ability"]["3"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_5sk["ability"]["4"]["list"]["2"][0]["ability-recast"] = 1
        start_5sk["ability"]["4"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_5sk["ability"]["4"]["list"]["4"][0]["ability-recast"] = 9999
        start_5sk["ability"]["4"]["list"]["4"][0]["class"] = "ico-ability disabled"
        snap_5sk = adv_5sk.feed_packet("start", {}, start_5sk)
        plan_5sk = snap_5sk["action_plan"]
        self.assertEqual(validate_turn_plan(plan_5sk, snap_5sk), [])
        cast_5sk = [a.get("skill_name") or "" for a in plan_5sk["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertTrue(any("エーテルブラスト" in s for s in cast_5sk))
        self.assertTrue(any("ゼノグロシア" in s for s in cast_5sk))
        # 主角4 刷新红技前必须先用完当前就绪的红技（主角1），避免白白浪费刷新
        self.assertLess(
            next(i for i, s in enumerate(cast_5sk) if "エーテルブラスト" in s),
            next(i for i, s in enumerate(cast_5sk) if "ゼノグロシア" in s),
        )

        # 3. 光5技能连主角4也不在且必须解（光Lv2）：000 黑翼优先于时龙 3-1（防时龙 3-1 6技伤溢出）
        adv_5sk_b = TengenLiveAdvisor()
        start_5sk_b = _dark_zosimos_start(
            turn=12,
            hp=4_100_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_2", "7636_6_1", "7637_1_2"],
            omens=["アビリティ5回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s2_cd=9,
            mc_s3_cd=10,
            mc_ult_cd=9999,
            ch_s1_cd=5,
            ch_s3_cd=5,
            oro_s1_cd=5,
            oro_s3_cd=0,
            rei_s3_cd=5,
            s000_cd=0,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        start_5sk_b["ability"]["2"]["list"]["2"][0]["ability-recast"] = 3
        start_5sk_b["ability"]["2"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_5sk_b["ability"]["3"]["list"]["2"][0]["ability-recast"] = 5
        start_5sk_b["ability"]["3"]["list"]["2"][0]["class"] = "ico-ability disabled"
        snap_5sk_b = adv_5sk_b.feed_packet("start", {}, start_5sk_b)
        plan_5sk_b = snap_5sk_b["action_plan"]
        self.assertEqual(validate_turn_plan(plan_5sk_b, snap_5sk_b), [])
        self.assertEqual(plan_5sk_b["next_action"]["kind"], ACTION_SUMMON)
        self.assertEqual(plan_5sk_b["next_action"]["summon_name"], "トリプルゼロ")

        # 4. 主角 1 (エーテルブラストIV＋) 在光暗安全回合主动施放；40% 后主角终极技该放就放
        adv_s1 = TengenLiveAdvisor()
        adv_s1.chatra_s1_casts = 2
        start_s1_ld = _dark_zosimos_start(
            turn=6,
            hp=5_300_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_1", "7636_6_1", "7637_1_1"],
            omens=["20,000,000ダメージ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            ch_s1_cd=5,
            ch_s3_cd=5,
            oro_s3_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        snap_s1_ld = adv_s1.feed_packet("start", {}, start_s1_ld)
        self.assertEqual(validate_turn_plan(snap_s1_ld["action_plan"], snap_s1_ld), [])
        self.assertTrue(any("エーテルブラスト" in (a.get("skill_name") or "") for a in snap_s1_ld["action_plan"]["actions"]))

        adv_fin = TengenLiveAdvisor()
        adv_fin.chatra_s1_casts = 2
        start_fin_post40 = _dark_zosimos_start(
            turn=24,
            hp=1_800_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_2", "7696_1"],
            omens=["25,000,000ダメージ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074", "3403"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            ch_s1_cd=5,
            ch_s3_cd=5,
            oro_s3_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        start_fin_post40["ability"]["1"]["list"]["1"][0]["ability-name"] = "ザ・ファイナル・アブスティエンス"
        start_fin_post40["ability"]["1"]["list"]["1"][0]["ability-recast"] = 0
        snap_fin = adv_fin.feed_packet("start", {}, start_fin_post40)
        self.assertEqual(validate_turn_plan(snap_fin["action_plan"], snap_fin), [])
        self.assertTrue(any("アブスティエンス" in (a.get("skill_name") or "") for a in snap_fin["action_plan"]["actions"]))

    def test_guard_unlinks_rei_before_full_guard_and_respects_guard_unavailable(self) -> None:
        # 1. T10 风 5 奥义(风Lv1 远离换阶段) + 0妈绑定主角：先关 0妈1 解绑（barrier=True），再全员 Guard！
        adv = TengenLiveAdvisor()
        start_t10 = _dark_zosimos_start(
            turn=10,
            hp=4_400_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_4_1", "7637_1_1"],
            omens=["奥義5回"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074"],
            oro_buffs=["7928_3"],
            mc_transformed=True,
            mc_s3_cd=3,
            ch_s1_cd=1,
            ch_s3_cd=5,
            oro_s3_cd=1,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        snap1 = adv.feed_packet("start", {}, start_t10)
        plan1 = snap1["action_plan"]
        self.assertEqual(validate_turn_plan(plan1, snap1), [])
        self.assertEqual(plan1["next_action"]["kind"], ACTION_CAST_ABILITY)
        self.assertIn("阿頼耶識", plan1["next_action"]["skill_name"])
        self.assertTrue(plan1["next_action"]["toggle_unbind"])
        self.assertTrue(plan1["next_action"]["barrier"])
        g_acts = [a for a in plan1["actions"] if a["kind"] == ACTION_SET_GUARD]
        self.assertEqual(len(g_acts), 1)
        self.assertEqual(g_acts[0]["guard_mode"], "all")

        # 关掉 0妈1 收到回包（主角失去 6107）后 -> 直接全员 Guard（4人都可防御）
        snap2 = adv.feed_packet(
            "ability",
            {"ability_id": "220311", "ability_character_num": "5"},
            {
                "scenario": [
                    {"cmd": "ability", "name": "阿頼耶識＋", "to": "player"},
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"buff": [{"status": "653210"}, {"status": "1074"}], "debuff": []}},
                ],
                "status": {"turn": 10},
            },
        )
        plan2 = snap2["action_plan"]
        self.assertEqual(validate_turn_plan(plan2, snap2), [])
        self.assertEqual([a["kind"] for a in plan2["actions"]], [ACTION_SET_GUARD, ACTION_ATTACK])
        self.assertEqual(plan2["actions"][0]["guard_slots"], [0, 1, 2, 3])

        # 2. 兜底：当 0妈(pos=5)因技封/技能不可用未能解绑且服务器返回 is_guard_unavailable=1，绝不死循环重复下发 Guard
        adv_u = TengenLiveAdvisor()
        start_ab = _dark_zosimos_start(
            turn=22,
            hp=2_200_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_6", "7696_5", "7674", "3226"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            rei_s3_cd=0,
            luci_cd=5,
        )
        # 模拟 0妈 1 技能处于不可用（如技封/disabled）无法解绑
        start_ab["ability"]["4"]["list"]["1"][0]["class"] = "btn-ability-available disabled"
        adv_u.feed_packet("start", {}, start_ab)
        snap_g = adv_u.feed_packet(
            "guard_setting",
            {"is_all": True, "target_num": 0},
            {
                "guard_status": {
                    "0": {"target_num": 0, "is_guard_unavailable": 0, "is_guard_status": 1},
                    "1": {"target_num": 1, "is_guard_unavailable": 0, "is_guard_status": 1},
                    "2": {"target_num": 2, "is_guard_unavailable": 0, "is_guard_status": 1},
                    "5": {"target_num": 5, "is_guard_unavailable": 1, "is_guard_status": 0},
                }
            },
        )
        plan_g = snap_g["action_plan"]
        self.assertEqual(validate_turn_plan(plan_g, snap_g), [])
        self.assertEqual([a["kind"] for a in plan_g["actions"]], [ACTION_ATTACK])
        self.assertIn(5, snap_g["hidden_gauges"]["guard_unavailable_positions"])

        # 兼容 GBF 单人切换 guard_setting 返回 list 结构的 guard_status
        snap_un = adv_u.feed_packet(
            "guard_setting",
            {"is_all": False, "target_num": 0},
            {"guard_status": [{"target_num": 0, "is_guard_unavailable": 0, "is_guard_status": 0}]},
        )
        self.assertNotIn(0, snap_un["action_plan"]["guard_applied_slots"])
        self.assertIn(1, snap_un["action_plan"]["guard_applied_slots"])

    def test_trial40_saves_oro_s3_and_prevents_early_mc3_clear(self) -> None:
        adv = TengenLiveAdvisor()
        # 1. 40% 18TA 试炼剩 6T 且时龙 3 已变身(ヴィンケレ)：绝不浪费时龙 3-2 在真玉试炼
        start_18 = _dark_zosimos_start(
            turn=20,
            hp=2_400_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_1", "7667_1", "7667_2", "7667_3", "7667_4", "7667_5", "7667_6", "7674", "3226", "3228_6"],
            omens=["3回攻撃18回/奥義18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s3_cd=5,
            ch_s1_cd=0,
            oro_s3_cd=0,
            luci_cd=0,
        )
        snap_18 = adv.feed_packet("start", {}, start_18)
        plan_18 = snap_18["action_plan"]
        self.assertEqual(validate_turn_plan(plan_18, snap_18), [])
        self.assertFalse(any("ヴィンケレ" in (a.get("skill_name") or "") for a in plan_18["actions"]))

        # 2. 外玉仍在场且仅剩 6TA：不按主角 3(全队2动=6TA)，防止在外玉未消前提前打完真玉试炼
        start_6 = _dark_zosimos_start(
            turn=22,
            hp=2_350_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_1", "7667_1", "7667_2", "7667_3", "7667_4", "7667_5", "7667_6", "7674", "3226", "3228_4"],
            omens=["3回攻撃6回/奥義18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s3_cd=0,
            ch_s1_cd=0,
            oro_s3_cd=0,
            luci_cd=5,
        )
        snap_6 = adv.feed_packet("start", {}, start_6)
        plan_6 = snap_6["action_plan"]
        self.assertEqual(validate_turn_plan(plan_6, snap_6), [])
        self.assertFalse(any("ハイチェイサー" in (a.get("skill_name") or "") for a in plan_6["actions"]))
        self.assertFalse(any("三思九丑" in (a.get("skill_name") or "") for a in plan_6["actions"]))
        self.assertFalse(any("ヴィンケレ" in (a.get("skill_name") or "") for a in plan_6["actions"]))

        # 3. 真正紧急情况（仅剩 2T 仍缺 10TA 且无主3/暗牛1）：才允许紧急启用时龙 3-2
        start_em = _dark_zosimos_start(
            turn=24,
            hp=2_350_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_1", "7667_6", "7674", "3226", "3228_2"],
            omens=["3回攻撃10回/奥義18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s3_cd=5,
            ch_s1_cd=5,
            oro_s3_cd=0,
            luci_cd=5,
        )
        snap_em = adv.feed_packet("start", {}, start_em)
        self.assertEqual(validate_turn_plan(snap_em["action_plan"], snap_em), [])
        self.assertTrue(any("ヴィンケレ" in (a.get("skill_name") or "") for a in snap_em["action_plan"]["actions"]))

    def test_nier_s1_domain_excluded_from_regular_5skills_and_only_last_resort(self) -> None:
        # 1. T4 光5技能：4 个常规技 + 妮娅 1(死ト愛ノ世界＋) + 主角 4 就绪 -> 优先主角 4，绝不把妮娅 1 算常规技
        adv1 = TengenLiveAdvisor()
        start_t4 = _dark_zosimos_start(
            turn=4,
            hp=5_420_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_6_2", "7637_1_1"],
            omens=["アビリティ5回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074"],
            oro_buffs=["7928_2", "3280", "6417"],
            mc_transformed=True,
            mc_s2_cd=9,
            mc_s3_cd=10,
            mc_ult_cd=0,
            ch_s1_cd=3,
            ch_s3_cd=4,
            oro_s1_cd=5,
            oro_s3_cd=2,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        start_t4["ability"]["4"]["list"]["2"][0]["ability-recast"] = 1
        start_t4["ability"]["4"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_t4["ability"]["4"]["list"]["4"][0]["ability-recast"] = 9999
        start_t4["ability"]["4"]["list"]["4"][0]["class"] = "ico-ability disabled"
        snap1 = adv1.feed_packet("start", {}, start_t4)
        plan1 = snap1["action_plan"]
        self.assertEqual(validate_turn_plan(plan1, snap1), [])
        cast1 = [a.get("skill_name") or "" for a in plan1["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertTrue(any("ゼノグロシア" in s for s in cast1))
        # 先把当前就绪的红技（主1/牛2/时2）用完再按主角4刷新，绝不浪费刷新且绝不开妮娅1领域
        self.assertLess(
            next(i for i, s in enumerate(cast1) if "エーテルブラスト" in s),
            next(i for i, s in enumerate(cast1) if "ゼノグロシア" in s),
        )
        self.assertFalse(any("死ト愛ノ世界" in s for s in cast1))

        # 2. 主角 4 已用且恰好差最后 1 技（4 常规技 + 妮娅 1）：先排完 4 个常规清洁技（含妮娅 3），妮娅 1 放最后第 5 技应急
        adv2 = TengenLiveAdvisor()
        start_last1 = _dark_zosimos_start(
            turn=6,
            hp=5_000_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_2", "7637_1_1"],
            omens=["アビリティ5回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074"],
            oro_buffs=["7928_2", "3280", "6417"],
            mc_transformed=True,
            mc_s2_cd=9,
            mc_s3_cd=10,
            mc_ult_cd=9999,
            ch_s1_cd=3,
            ch_s3_cd=4,
            oro_s1_cd=5,
            oro_s3_cd=2,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        start_last1["ability"]["4"]["list"]["2"][0]["ability-recast"] = 1
        start_last1["ability"]["4"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_last1["ability"]["4"]["list"]["4"][0]["ability-recast"] = 9999
        start_last1["ability"]["4"]["list"]["4"][0]["class"] = "ico-ability disabled"
        snap2 = adv2.feed_packet("start", {}, start_last1)
        plan2 = snap2["action_plan"]
        self.assertEqual(validate_turn_plan(plan2, snap2), [])
        cast_names = [a["skill_name"] for a in plan2["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertEqual(len(cast_names), 5)
        self.assertIn("死ト愛ノ世界", cast_names[-1])
        self.assertTrue(any("終焉ノ愛" in nm for nm in cast_names[:-1]))

        # 3. 缺 >=2 个常规技（仅 3 常规技 + 妮娅 1，无主角 4）：按妮娅 1 也解不了，绝不乱开领域
        adv3 = TengenLiveAdvisor()
        start_short2 = _dark_zosimos_start(
            turn=6,
            hp=5_000_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_1", "7637_1_1"],
            omens=["アビリティ5回"],
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074"],
            oro_buffs=["7928_2", "3280", "6417"],
            mc_transformed=True,
            mc_s2_cd=9,
            mc_s3_cd=10,
            mc_ult_cd=9999,
            ch_s1_cd=3,
            ch_s3_cd=4,
            oro_s1_cd=5,
            oro_s3_cd=2,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        start_short2["ability"]["2"]["list"]["2"][0]["ability-recast"] = 3
        start_short2["ability"]["2"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_short2["ability"]["4"]["list"]["2"][0]["ability-recast"] = 1
        start_short2["ability"]["4"]["list"]["2"][0]["class"] = "ico-ability disabled"
        start_short2["ability"]["4"]["list"]["4"][0]["ability-recast"] = 9999
        start_short2["ability"]["4"]["list"]["4"][0]["class"] = "ico-ability disabled"
        snap3 = adv3.feed_packet("start", {}, start_short2)
        plan3 = snap3["action_plan"]
        self.assertEqual(validate_turn_plan(plan3, snap3), [])
        self.assertFalse(any("死ト愛ノ世界" in (a.get("skill_name") or "") for a in plan3["actions"]))

    def test_rei_s2_s3_s4_rules_000_white_on_200n_and_mc4_dump_reds(self) -> None:
        """回归测试：
        1. 0妈2(解脱＋)永不计入光5技能、永不施放（防无活后排死循环）；
        2. 0妈3(白眼視) 40%前绝不拿去凑光5技，40%后残血致死且无极光之账时可用于保命；
        3. 0妈4(天の逆手) 40% 18TA/真玉试炼严格禁止，40%前光5技差1技无主4时可凑齐并推进5T CD，40%后无限制；
        4. 000白翼固定用于首个 200万×N（不强切开奥义），普通T5风5奥义不再提前交白翼；
        5. 主角4刷新红技前先消耗当前可用红技（主1/牛2/时2）；切80%进未知光暗且无主4时留住主1。
        """
        # 1. T10 光5技能：只有4个常规清洁技（牛2+时1+时2+主3），0妈2(解脱)+0妈3(白眼視)均可用但绝不计入/绝不按
        adv_t10 = TengenLiveAdvisor()
        st_t10 = _dark_zosimos_start(
            turn=10,
            hp=4_730_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_1", "7636_6_1", "7637_1_2"],
            omens=["アビリティ5回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074", "7742_12"],
            oro_buffs=["7928_3", "3280"],
            mc_transformed=True,
            mc_s2_cd=5,
            mc_s3_cd=0,
            mc_ult_cd=9999,
            ch_s1_cd=4,
            ch_s3_cd=5,
            oro_s1_cd=0,
            oro_s3_cd=2,
            rei_s3_cd=0,
            rei_s4_cd=9,
            hades_cd=5,
            hades_sup_cd=5,
            s000_cd=2,
            luci_cd=5,
        )
        # 主1也在CD -> 常规技仅剩 4 个（牛2 + 时1 + 时2 + 主3），不足5技
        st_t10["ability"]["1"]["list"]["1"][0]["ability-recast"] = 3
        st_t10["ability"]["1"]["list"]["1"][0]["class"] = "ico-ability disabled"
        snap_t10 = adv_t10.feed_packet("start", {}, st_t10)
        plan_t10 = snap_t10["action_plan"]
        self.assertEqual(validate_turn_plan(plan_t10, snap_t10), [])
        self.assertFalse(any("解脱" in (a.get("skill_name") or "") for a in plan_t10["actions"]))
        self.assertFalse(any("白眼視" in (a.get("skill_name") or "") for a in plan_t10["actions"]))
        # 光Lv1 且仅4技无主4 -> 应全员Guard（先解绑0妈1），绝不死循环点解脱
        rec_t10 = snap_t10.get("recommendation") or {}
        self.assertIn("仅 4 < 5", " ".join(rec_t10.get("warnings") or []))

        # 1b. 同场景若 0妈4(天の逆手)已暖好（40%前夕连续试炼差最后1技）-> 先按4个清洁技再按0妈4解掉
        adv_r4 = TengenLiveAdvisor()
        st_r4 = _dark_zosimos_start(
            turn=16,
            hp=2_800_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7636_5_2", "7636_6_1", "7637_1_2"],
            omens=["アビリティ5回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074", "7742_12"],
            oro_buffs=["7928_3", "3280"],
            mc_transformed=True,
            mc_s2_cd=5,
            mc_s3_cd=0,
            mc_ult_cd=9999,
            ch_s1_cd=4,
            ch_s3_cd=5,
            oro_s1_cd=0,
            oro_s3_cd=2,
            rei_s3_cd=0,
            rei_s4_cd=0,
            hades_cd=5,
            hades_sup_cd=5,
            s000_cd=2,
            luci_cd=5,
        )
        st_r4["ability"]["1"]["list"]["1"][0]["ability-recast"] = 3
        st_r4["ability"]["1"]["list"]["1"][0]["class"] = "ico-ability disabled"
        snap_r4 = adv_r4.feed_packet("start", {}, st_r4)
        plan_r4 = snap_r4["action_plan"]
        self.assertEqual(validate_turn_plan(plan_r4, snap_r4), [])
        casts_r4 = [a.get("skill_name") or "" for a in plan_r4["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertIn("天の逆手", casts_r4[-1])
        self.assertFalse(any("解脱" in s or "白眼視" in s for s in casts_r4))

        # 2. 40% 18TA 真玉试炼期间：即使 0妈4(天の逆手) 就绪也严格禁止按！
        adv_t40 = TengenLiveAdvisor()
        st_t40 = _dark_zosimos_start(
            turn=19,
            hp=2_400_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7637_1_2", "7673_6"],
            omens=["トリプルアタック18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            rei_s4_cd=0,
            s000_cd=0,
        )
        snap_t40 = adv_t40.feed_packet("start", {}, st_t40)
        plan_t40 = snap_t40["action_plan"]
        self.assertEqual(validate_turn_plan(plan_t40, snap_t40), [])
        self.assertIn("FORBID_REI_S4_TRIAL40", plan_t40["safety_invariants"])
        self.assertFalse(any("天の逆手" in (a.get("skill_name") or "") for a in plan_t40["actions"]))
        # 校验器必须主动拦截人工塞入的 解脱＋ 与 18TA 期 天の逆手
        bad_plan = {
            "eligible": True,
            "actions": [
                {"kind": ACTION_CAST_ABILITY, "char_name": "レイ", "skill_slot": 2, "skill_name": "解脱＋", "barrier": True},
                {"kind": ACTION_CAST_ABILITY, "char_name": "レイ", "skill_slot": 4, "skill_name": "天の逆手", "barrier": True},
            ],
        }
        bad_viols = validate_turn_plan(bad_plan, snap_t40)
        self.assertTrue(any("解脱" in v for v in bad_viols))
        self.assertTrue(any("天の逆手" in v for v in bad_viols))

        # 2b. 40% 试炼结束后：0妈4无限制可释放，且 40% 后残血致死（无极光之账）可用 0妈3(白眼視) 保命
        adv_p40 = TengenLiveAdvisor()
        st_p40 = _dark_zosimos_start(
            turn=24,
            hp=1_800_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7638_1_5", "7639_1_1"],  # 光轮Lv5, 活性1
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1074", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            party_hp=(150_000, 140_000, 12_000, 120_000),  # 时龙残血面临普攻致死
            mc_transformed=True,
            ch_s3_cd=5,
            rei_s3_cd=0,
            rei_s4_cd=0,
            luci_cd=5,
            oro_sum_cd=99,
            pot_small=1,
            pot_large=0,
        )
        snap_p40 = adv_p40.feed_packet("start", {}, st_p40)
        plan_p40 = snap_p40["action_plan"]
        self.assertEqual(validate_turn_plan(plan_p40, snap_p40), [])
        casts_p40 = [a.get("skill_name") or "" for a in plan_p40["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertTrue(any("天の逆手" in s for s in casts_p40))

        # 3. 000 白翼固定在首个 200万×N 召唤（即使关奥义，绝不强翻开奥义），T5 风5奥义不再提前交白翼
        adv_w1 = TengenLiveAdvisor()
        st_w_hp = _dark_zosimos_start(
            turn=6,
            hp=5_280_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_1", "7636_4_1", "7637_1_1"],
            omens=["200万ダメ9ヒット"],
            fc_gauge=100,
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074", "7743_12"],
            oro_buffs=["7928_2", "3280", "6417"],
            party_ca=(30, 20, 20, 10),
            mc_transformed=True,
            s000_cd=0,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
        )
        snap_w_hp = adv_w1.feed_packet("start", {}, st_w_hp)
        plan_w_hp = snap_w_hp["action_plan"]
        self.assertEqual(validate_turn_plan(plan_w_hp, snap_w_hp), [])
        self.assertFalse(plan_w_hp["ougi_on"])
        self.assertTrue(any(a["kind"] == ACTION_SUMMON and "トリプルゼロ" in (a.get("summon_name") or "") for a in plan_w_hp["actions"]))

        adv_w2 = TengenLiveAdvisor()
        st_w_t5 = _dark_zosimos_start(
            turn=5,
            hp=5_440_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_1", "7637_1_1"],
            omens=["奥義5回"],
            fc_gauge=100,
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074", "7743_12"],
            oro_buffs=["7928_2", "3280", "6417", "3418"],
            party_ca=(30, 100, 100, 100),
            mc_transformed=True,
            s000_cd=0,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
        )
        snap_w_t5 = adv_w2.feed_packet("start", {}, st_w_t5)
        plan_w_t5 = snap_w_t5["action_plan"]
        self.assertEqual(validate_turn_plan(plan_w_t5, snap_w_t5), [])
        self.assertFalse(any(a["kind"] == ACTION_SUMMON and "トリプルゼロ" in (a.get("summon_name") or "") for a in plan_w_t5["actions"]))

        # 4. T9 风5奥义交主角4刷主角2前，先消耗已就绪的红技（主1/牛2/时2），绝不浪费刷新
        adv_t9 = TengenLiveAdvisor()
        st_t9 = _dark_zosimos_start(
            turn=9,
            hp=5_020_000_000,
            boss_name="Lv325 六竜の「朱」と「翠」",
            boss_buffs=["7636_1_1", "7636_4_2", "7637_1_1"],
            omens=["奥義5回"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "1074", "7742_12"],
            oro_buffs=["7928_3", "3280", "3418"],
            party_ca=(30, 100, 100, 30),
            mc_transformed=True,
            mc_s2_cd=3,
            mc_ult_cd=0,
            s000_cd=2,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
        )
        snap_t9 = adv_t9.feed_packet("start", {}, st_t9)
        plan_t9 = snap_t9["action_plan"]
        self.assertEqual(validate_turn_plan(plan_t9, snap_t9), [])
        casts_t9 = [a.get("skill_name") or "" for a in plan_t9["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertTrue(any("ゼノグロシア" in s for s in casts_t9))
        mc4_idx = next(i for i, s in enumerate(casts_t9) if "ゼノグロシア" in s)
        for red_kw in ("エーテルブラスト", "噴射水筒", "イアム"):
            self.assertTrue(any(red_kw in s for s in casts_t9[:mc4_idx]), f"{red_kw} 应在主角4前先消耗: {casts_t9}")

    def test_recent_audit_fixes_rei_guard_ch3_trial40_fc_and_oro_summon(self) -> None:
        """回归验证 2026-12-31 战报自检挖出的 5 项核心修复。"""
        # 1. rei_linked 误判修复（#1 T15）：主角3 挂上 6107 后解绑 0妈1，rei_linked 必须立刻转 False 不再无限重按解绑
        adv1 = TengenLiveAdvisor()
        st15 = _dark_zosimos_start(
            turn=15,
            hp=3_370_000_000,
            boss_name="Lv325 六竜の「碧」と「金」",
            boss_buffs=["7637_1_5", "3215", "3216", "7636_2_1", "7636_3_1"],
            omens=["フェイタルチェイン"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "6107"],
            oro_buffs=["7928_4"],
            party_hp=(155_000, 101_000, 85_000, 129_000),
            mc_transformed=True,
            mc_s3_cd=5,
            ch_s1_cd=5,
            ch_s3_cd=7,
            oro_s3_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            luci_cd=5,
        )
        st15["guard_status"] = {
            "0": {"target_num": 0, "is_guard_unavailable": 0, "is_guard_status": 0},
            "1": {"target_num": 1, "is_guard_unavailable": 0, "is_guard_status": 0},
            "2": {"target_num": 2, "is_guard_unavailable": 0, "is_guard_status": 0},
            "5": {"target_num": 5, "is_guard_unavailable": 1, "is_guard_status": 0},
        }
        snap15_a = adv1.feed_packet("start", {}, st15)
        self.assertTrue(adv1._inspect_party_flags()["rei_linked"])
        # 关掉 0妈1，但主角身上仍有主角3 的 6107
        snap15_b = adv1.feed_packet(
            "ability",
            {"ability_id": "220311", "ability_character_num": "5"},
            {
                "scenario": [
                    {"cmd": "ability", "name": "阿頼耶識＋", "to": "player"},
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"buff": [{"status": "653210"}, {"status": "6107"}], "debuff": []}},
                ],
                "status": {"turn": 15},
            },
        )
        self.assertFalse(adv1._inspect_party_flags()["rei_linked"])
        self.assertFalse(any("阿頼耶識" in (a.get("skill_name") or "") for a in snap15_b["action_plan"]["actions"]))
        # 中途 F5 重同步（服务器返回 is_guard_unavailable=0，主角仍有 6107）仍保持 rei_linked=False
        st15_f5 = dict(st15)
        st15_f5["guard_status"] = {
            "0": {"target_num": 0, "is_guard_unavailable": 0, "is_guard_status": 0},
            "1": {"target_num": 1, "is_guard_unavailable": 0, "is_guard_status": 0},
            "2": {"target_num": 2, "is_guard_unavailable": 0, "is_guard_status": 0},
            "5": {"target_num": 5, "is_guard_unavailable": 0, "is_guard_status": 0},
        }
        snap15_c = adv1.feed_packet("start", {}, st15_f5)
        self.assertFalse(adv1._inspect_party_flags()["rei_linked"])
        self.assertFalse(any("阿頼耶識" in (a.get("skill_name") or "") for a in snap15_c["action_plan"]["actions"]))

        # 2. 40%~15% 0妈残血解绑 Guard 不再与“补2动”互相乒乓（#2 T34 / #3 T36）
        adv2 = TengenLiveAdvisor()
        st34 = _dark_zosimos_start(
            turn=34,
            hp=1_206_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_6", "7696_4"],
            omens=[],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            oro_buffs=["7928_4", "3280"],
            party_hp=(120_000, 95_000, 85_000, 28_000),
            mc_transformed=True,
            ch_s3_cd=5,
            rei_s3_cd=5,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            pot_small=0,
            pot_large=3,
        )
        snap34_a = adv2.feed_packet("start", {}, st34)
        self.assertEqual(snap34_a["action_plan"]["next_action"]["kind"], ACTION_CAST_ABILITY)
        self.assertTrue(snap34_a["action_plan"]["next_action"]["toggle_unbind"])
        snap34_b = adv2.feed_packet(
            "ability",
            {"ability_id": "220311", "ability_character_num": "5"},
            {
                "scenario": [
                    {"cmd": "ability", "name": "阿頼耶識＋", "to": "player"},
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"buff": [{"status": "653210"}], "debuff": []}},
                ],
                "status": {"turn": 34},
            },
        )
        plan34_b = snap34_b["action_plan"]
        self.assertEqual(validate_turn_plan(plan34_b, snap34_b), [])
        self.assertFalse(any("阿頼耶識" in (a.get("skill_name") or "") for a in plan34_b["actions"]))
        self.assertEqual(plan34_b["next_action"]["kind"], ACTION_SET_GUARD)

        # 3. 暗牛3(猛夢丑) 施放回包即使未带 3229 buff，chatra_counter_active 也立刻转 True，不再白喂绿药（#2 T31）
        adv3 = TengenLiveAdvisor()
        st31 = _dark_zosimos_start(
            turn=31,
            hp=1_850_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_7", "7696_2"],
            omens=["ディスペル3回"],
            fc_gauge=50,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            oro_buffs=["7928_4", "3280"],
            party_hp=(147_000, 70_000, 44_000, 59_000),
            mc_transformed=True,
            ch_s3_cd=0,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            pot_small=2,
            pot_large=3,
        )
        adv3.feed_packet("start", {}, st31)
        snap31_ch3 = adv3.feed_packet(
            "ability",
            {"ability_id": "245921", "ability_character_num": "1"},
            {
                "scenario": [{"cmd": "ability", "name": "猛夢丑", "to": "player"}],
                "status": {"turn": 31},
            },
        )
        self.assertTrue(adv3._inspect_party_flags()["chatra_counter_active"])
        self.assertFalse(
            any(a["kind"] == ACTION_USE_POTION for a in snap31_ch3["action_plan"]["actions"]),
            f"暗牛3已开后排0伤，不应再浪费药水: {snap31_ch3['action_plan']['actions']}",
        )

        # 4. 40%真玉试炼空闲回合开主角2+全队奥义攒满 FC（#2 T22），以及 15%锁血缺 FC 时 000黑翼自动强解（#2 T36）
        adv4 = TengenLiveAdvisor()
        st22 = _dark_zosimos_start(
            turn=22,
            hp=2_298_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_7", "7667_1", "7667_2", "7667_3", "7667_4", "7667_5", "7667_6", "7674", "3226", "3228_5"],
            omens=["3回攻撃12回/奥義18回"],
            fc_gauge=50,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            party_ca=(30, 100, 100, 100),
            mc_transformed=True,
            mc_s2_cd=0,
            mc_s3_cd=0,
            ch_s1_cd=0,
            luci_cd=5,
        )
        snap22 = adv4.feed_packet("start", {}, st22)
        plan22 = snap22["action_plan"]
        self.assertEqual(validate_turn_plan(plan22, snap22), [])
        self.assertTrue(plan22["ougi_on"])
        self.assertTrue(any("バースト" in (a.get("skill_name") or "") for a in plan22["actions"]))
        self.assertFalse(any("三思九丑" in (a.get("skill_name") or "") for a in plan22["actions"]))

        # 主角2 CD 较长（如 CD=3）时不硬等，直接开队友奥义先垫 FC（2奥按实测 +23% 估算而非虚高 +40%）
        adv4_cd = TengenLiveAdvisor()
        st22_cd = _dark_zosimos_start(
            turn=22,
            hp=2_298_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_7", "7667_1", "7667_2", "7667_3", "7667_4", "7667_5", "7667_6", "7674", "3226", "3228_5"],
            omens=["3回攻撃12回/奥義18回"],
            fc_gauge=50,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            party_ca=(30, 100, 100, 100),
            mc_transformed=True,
            mc_s2_cd=3,
            mc_s3_cd=0,
            ch_s1_cd=0,
            luci_cd=5,
        )
        snap22_cd = adv4_cd.feed_packet("start", {}, st22_cd)
        self.assertTrue(snap22_cd["action_plan"]["ougi_on"])
        self.assertEqual(snap22_cd["what_if_on"]["est_fc_after"], 73)

        adv5 = TengenLiveAdvisor()
        st36 = _dark_zosimos_start(
            turn=36,
            hp=900_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_6", "7696_1"],
            omens=["フェイタルチェイン"],
            fc_gauge=96,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            s000_cd=0,
        )
        snap36 = adv5.feed_packet("start", {}, st36)
        plan36 = snap36["action_plan"]
        self.assertEqual(validate_turn_plan(plan36, snap36), [])
        self.assertEqual(plan36["next_action"]["kind"], ACTION_SUMMON)
        self.assertIn("トリプルゼロ", plan36["next_action"]["summon_name"])

        # 5. 时龙石中盘主动提速/抬血（#2 T13 场景：66.7% 70%血量特动 + 时龙35%残血 + 时龙石就绪）
        adv6 = TengenLiveAdvisor()
        st13 = _dark_zosimos_start(
            turn=13,
            hp=4_000_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7637_1_3", "7636_5_1", "7636_6_2"],
            omens=["200万ダメ12ヒット"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            party_hp=(158_000, 99_000, 39_000, 113_000),
            mc_transformed=True,
            oro_sum_cd=0,
            luci_cd=0,
            hades_cd=0,
        )
        snap13 = adv6.feed_packet("start", {}, st13)
        plan13 = snap13["action_plan"]
        self.assertEqual(validate_turn_plan(plan13, snap13), [])
        self.assertTrue(
            any(a["kind"] == ACTION_SUMMON and "オロロジャイア" in (a.get("summon_name") or "") for a in plan13["actions"]),
            f"T13 中盘时龙残血应主动交时龙石全奶+续5T主1: {plan13['actions']}",
        )

        # 6. 时龙1 (ミスティカ・オーラム＋) 好了就补（前60%/真玉期）与 40% 后断档提前补（3280在线时不浪费光轮活性）
        adv7 = TengenLiveAdvisor()
        st25_down = _dark_zosimos_start(
            turn=25,
            hp=2_050_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_6", "7696_1"],
            omens=["25,000,000ダメージ"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            oro_buffs=["7928_4"],  # 无 3280！
            mc_transformed=True,
            oro_s1_cd=0,
            luci_cd=5,
        )
        snap25_down = adv7.feed_packet("start", {}, st25_down)
        self.assertTrue(
            any("ミスティカ" in (a.get("skill_name") or "") for a in snap25_down["action_plan"]["actions"]),
            f"40%后3280断档且光轮活性<4时应提前补时龙1: {snap25_down['action_plan']['actions']}",
        )
        st25_up = _dark_zosimos_start(
            turn=25,
            hp=2_050_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_2_6", "7696_1"],
            omens=["25,000,000ダメージ"],
            fc_gauge=100,
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            oro_buffs=["7928_4", "3280"],  # 3280 已在线
            mc_transformed=True,
            oro_s1_cd=0,
            luci_cd=5,
        )
        snap25_up = TengenLiveAdvisor().feed_packet("start", {}, st25_up)
        self.assertFalse(
            any("ミスティカ" in (a.get("skill_name") or "") for a in snap25_up["action_plan"]["actions"]),
            f"40%后3280仍在线时不应浪费光轮活性重按时龙1: {snap25_up['action_plan']['actions']}",
        )

    def test_post40_halo_eat_crucible_trial40_no_final_and_f15_burst(self) -> None:
        """回归验证后 40% 新策略：真玉锁伤禁大招、T41 5/6必解主角2、牛3吃4w白字校验、无特动留3空位/5/6吃坩埚、15%时龙3-2+0妈1转时龙。"""
        # 1. 真玉试炼期（锁伤）严禁按暗书 20 层主角终极技 (アブスティエンス)
        adv_tr = TengenLiveAdvisor()
        st_tr = _dark_zosimos_start(
            turn=23,
            hp=2_350_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["7637_1_6", "7667_1", "7667_2", "7667_3", "7667_4", "7667_5", "7667_6", "7674", "3226", "3228_5"],
            omens=["3回攻撃14回/奥義18回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "3403"],
            mc_transformed=True,
            luci_cd=0,
        )
        st_tr["ability"]["1"]["list"]["1"][0]["ability-name"] = "ザ・ファイナル・アブスティエンス"
        snap_tr = adv_tr.feed_packet("start", {}, st_tr)
        self.assertEqual(validate_turn_plan(snap_tr["action_plan"], snap_tr), [])
        self.assertFalse(any("アブスティエンス" in (a.get("skill_name") or "") for a in snap_tr["action_plan"]["actions"]))

        # 2. T41 回归：15%后顺序1 2000万奥义 + 光轮活性 5/6，主角2就绪必须穿破5/6施放主角2并开奥义（且封技后不再按技，Q路照常点）
        adv_t41 = TengenLiveAdvisor()
        st_t41 = _dark_zosimos_start(
            turn=41,
            hp=776_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_6", "7696_5"],
            boss_debuffs=["1428"],
            omens=["20,000,000奥義ダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7743_12"],
            s000_cd=0,
            mc_s2_cd=0,
            luci_cd=0,
            party_hp=(145_000, 99_000, 59_000, 50_000),
        )
        adv_t41.triple_zero_used_black = True
        snap_t41 = adv_t41.feed_packet("start", {}, st_t41)
        plan_t41 = snap_t41["action_plan"]
        self.assertEqual(validate_turn_plan(plan_t41, snap_t41), [])
        self.assertTrue(plan_t41["ougi_on"])
        self.assertTrue(any("バースト" in (a.get("skill_name") or "") for a in plan_t41["actions"]))
        self.assertTrue(any(a["kind"] == ACTION_SUMMON and "ルシフェル" in (a.get("summon_name") or "") for a in plan_t41["actions"]))

        # 3. 吃坩埚暗牛3援护4w白字精确校验：
        #    (a) 有暗牛3援护、主角血35k(<4w)且无药无Q路 -> 绝不主动吃坩埚把主角炸死；
        adv_ch3_bad = TengenLiveAdvisor()
        st_ch3_bad = _dark_zosimos_start(
            turn=34,
            hp=1_680_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_6", "7696_5"],
            boss_debuffs=["1428"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "3229"],
            mc_transformed=True,
            luci_cd=5,
            oro_sum_cd=99999,
            pot_small=0,
            pot_large=0,
            party_hp=(35_000, 95_000, 110_000, 120_000),
        )
        snap_bad = adv_ch3_bad.feed_packet("start", {}, st_ch3_bad)
        self.assertEqual(validate_turn_plan(snap_bad["action_plan"], snap_bad), [])
        self.assertFalse(any(a["kind"] == ACTION_CAST_ABILITY for a in snap_bad["action_plan"]["actions"]))

        #    (b) 有暗牛3援护、主角/暗牛血95k(>4w)、0妈仅15k（后排吃0白字+援护0普攻） -> 安全主动吃坩埚释放终极技！
        adv_ch3_ok = TengenLiveAdvisor()
        st_ch3_ok = _dark_zosimos_start(
            turn=34,
            hp=1_680_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_6", "7696_5"],
            boss_debuffs=["1428"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "3229", "3403"],
            mc_transformed=True,
            luci_cd=5,
            oro_sum_cd=99999,
            pot_small=0,
            pot_large=0,
            party_hp=(95_000, 95_000, 15_000, 15_000),
        )
        st_ch3_ok["ability"]["1"]["list"]["1"][0]["ability-name"] = "ザ・ファイナル・アブスティエンス"
        snap_ok = adv_ch3_ok.feed_packet("start", {}, st_ch3_ok)
        self.assertEqual(validate_turn_plan(snap_ok["action_plan"], snap_ok), [])
        self.assertTrue(any("アブスティエンス" in (a.get("skill_name") or "") for a in snap_ok["action_plan"]["actions"]))

        # 4. 40%~15% 无特动回合(活性1/6)：最多点到 3/6 停手，预留 3 空位给下回合满豆特动
        adv_cap3 = TengenLiveAdvisor()
        st_cap3 = _dark_zosimos_start(
            turn=30,
            hp=1_900_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_6", "7696_1"],
            boss_debuffs=["1428"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            oro_buffs=["7928_4"],
            mc_transformed=True,
            ch_s1_cd=0,
            oro_s1_cd=0,
            rei_s4_cd=0,
            luci_cd=5,
        )
        snap_cap3 = adv_cap3.feed_packet("start", {}, st_cap3)
        plan_cap3 = snap_cap3["action_plan"]
        self.assertEqual(validate_turn_plan(plan_cap3, snap_cap3), [])
        cast_cnt = sum(1 for a in plan_cap3["actions"] if a["kind"] == ACTION_CAST_ABILITY and "阿頼耶識" not in (a.get("skill_name") or ""))
        self.assertEqual(cast_cnt, 2, f"无特动活性1/6应恰好点2技到3/6预留3空位，实际: {plan_cap3['actions']}")

        # 5. 15%后顺序2(2000w技伤) 斩杀期：时龙3-2→主角 + 0妈1转套时龙(3步闭环) + 错开主角3
        adv_32 = TengenLiveAdvisor()
        st_32 = _dark_zosimos_start(
            turn=38,
            hp=650_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_5", "7696_1"],
            boss_debuffs=["1428", "1010_13"],
            omens=["20,000,000アビダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s3_cd=0,
            oro_s3_cd=0,
            luci_cd=5,
        )
        # Step 1: 0妈当前绑定主角 -> 先解绑 0妈1 (0活性)
        snap_s1 = adv_32.feed_packet("start", {}, st_32)
        self.assertEqual(validate_turn_plan(snap_s1["action_plan"], snap_s1), [])
        self.assertTrue(snap_s1["action_plan"]["next_action"]["toggle_unbind"])
        # 模拟关 0妈1 回包
        snap_s2 = adv_32.feed_packet(
            "ability",
            {"ability_id": "220311"},
            {
                "scenario": [
                    {"cmd": "ability", "name": "阿頼耶識＋"},
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"buff": [{"status": "653210"}]}},
                ],
                "guard_status": {"5": {"target_num": 5, "is_guard_unavailable": 0, "is_guard_status": 0}},
            },
        )
        # Step 2: 0妈已解绑 -> 0妈1 转套时龙 (0活性)
        self.assertEqual(validate_turn_plan(snap_s2["action_plan"], snap_s2), [])
        nxt2 = snap_s2["action_plan"]["next_action"]
        self.assertIn("阿頼耶識", nxt2["skill_name"])
        self.assertEqual(nxt2["target_name"], "オロロジャイア")
        # 模拟 0妈1→时龙 回包
        snap_s3 = adv_32.feed_packet(
            "ability",
            {"ability_id": "220311"},
            {
                "scenario": [
                    {"cmd": "ability", "name": "阿頼耶識＋"},
                    {"cmd": "condition", "to": "player", "pos": 2, "condition": {"buff": [{"status": "7928_4"}, {"status": "3280"}, {"status": "6107"}]}},
                ],
                "guard_status": {"5": {"target_num": 5, "is_guard_unavailable": 1, "is_guard_status": 0}},
            },
        )
        # Step 3: 0妈已绑时龙 -> 施放时龙 3-2 → 主角，且本回合错开主角 3 不重叠！
        self.assertEqual(validate_turn_plan(snap_s3["action_plan"], snap_s3), [])
        nxt3 = snap_s3["action_plan"]["next_action"]
        self.assertIn("ヴィンケレ", nxt3["skill_name"])
        self.assertEqual(nxt3["sub_choice"], 2)
        self.assertEqual(nxt3["target_slot"], 0)
        self.assertFalse(any("ハイチェイサー" in (a.get("skill_name") or "") for a in snap_s3["action_plan"]["actions"]))

    def test_finisher15_heals_before_guard_crucible_seal_hp_sync_and_guard_merge(self) -> None:
        """回归验证 20270101_010358 斩杀段 4 大核心修复：
        1. 15% 斩杀段有药水优先喝药回血，绝不拆 0妈1 去单人 Guard；
        2. 吃光轮第 6 技后实时同步 cmd=damage 扣血与 1111/7643 封技（跨重算/F5 绝不再点技能，直奔喝药+Attack）；
        3. 单人 guard_setting 局部 dict 增量合并 + start.json player.param.is_guard_status 回填，杜绝 Guard F5 死循环；
        4. 光障壁 10DB 常规技 CD 缺口时交主角 3(全队2动) 补弱体避免硬吃。
        """
        # 1. T37 回归：1.58% HP、200万×10、后排致死且库存有 2 蓝 1 绿 -> 优先喝蓝药保 0妈1 输出，严禁拆 0妈1 单人 Guard
        adv_t37 = TengenLiveAdvisor()
        st_t37 = _dark_zosimos_start(
            turn=37,
            hp=95_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_3", "7696_3"],
            boss_debuffs=["1428", "1010_12"],
            omens=["200万ダメ10ヒット"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7743_12"],
            oro_buffs=["7928_4"],
            mc_transformed=True,
            mc_s2_cd=0,
            mc_s3_cd=4,
            ch_s1_cd=4,
            oro_s1_cd=4,
            oro_s3_cd=9999,
            rei_s4_cd=4,
            luci_cd=4,
            hades_cd=0,
            oro_sum_cd=99999,
            pot_small=1,
            pot_large=2,
            party_hp=(136_000, 53_000, 23_000, 25_000),
        )
        st_t37["ability"]["1"]["list"]["1"][0]["ability-recast"] = 4
        st_t37["ability"]["2"]["list"]["2"][0]["ability-recast"] = 4
        st_t37["ability"]["3"]["list"]["2"][0]["ability-recast"] = 4
        adv_t37.triple_zero_used_black = True
        snap_t37 = adv_t37.feed_packet("start", {}, st_t37)
        plan_t37 = snap_t37["action_plan"]
        self.assertEqual(validate_turn_plan(plan_t37, snap_t37), [])
        self.assertTrue(any(a["kind"] == ACTION_USE_POTION and a.get("potion_kind") == "blue" for a in plan_t37["actions"]))
        self.assertFalse(any(a["kind"] == ACTION_SET_GUARD for a in plan_t37["actions"]))
        self.assertFalse(any(a.get("toggle_unbind") for a in plan_t37["actions"]))

        # 2. T35 回归：吃光轮第 6 技后 cmd=damage 扣血 + 1111 封技必须实时同步，重算绝不点被封技能且立刻喝蓝药急救
        adv_t35 = TengenLiveAdvisor()
        st_t35 = _dark_zosimos_start(
            turn=35,
            hp=558_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_4", "7696_5"],
            boss_debuffs=["1428"],
            omens=["20,000,000アビダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7743_12"],
            oro_buffs=["7928_4"],
            mc_transformed=True,
            luci_cd=5,
            oro_sum_cd=99999,
            pot_small=1,
            pot_large=3,
            party_hp=(89_733, 31_050, 23_759, 29_077),
        )
        st_t35["ability"]["1"]["list"]["1"][0]["ability-recast"] = 5
        adv_t35.triple_zero_used_black = True
        adv_t35.feed_packet("start", {}, st_t35)
        # 模拟第 6 技噴射水筒触发吃坩埚：全队扣 2w 白字 + 挂 1111 封技 + 光轮 4->3 活性归零
        snap_post6 = adv_t35.feed_packet(
            "ability",
            {"ability_id": "245911"},
            {
                "scenario": [
                    {"cmd": "ability", "name": "噴射水筒＋"},
                    {
                        "cmd": "damage",
                        "to": "player",
                        "list": [
                            {"pos": 0, "num": 0, "value": 20000, "hp": 69733},
                            {"pos": 1, "num": 1, "value": 20000, "hp": 11050},
                            {"pos": 2, "num": 2, "value": 20000, "hp": 3759},
                            {"pos": 3, "num": 5, "value": 20000, "hp": 9077},
                        ],
                    },
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"debuff": [{"status": "1111"}, {"status": "7643"}]}},
                    {"cmd": "condition", "to": "player", "pos": 1, "condition": {"debuff": [{"status": "1111"}, {"status": "7643"}]}},
                    {"cmd": "condition", "to": "player", "pos": 2, "condition": {"debuff": [{"status": "1111"}, {"status": "7643"}]}},
                    {"cmd": "condition", "to": "player", "pos": 3, "condition": {"debuff": [{"status": "1111"}, {"status": "7643"}]}},
                    {"cmd": "condition", "to": "boss", "pos": 0, "condition": {"buff": [{"status": "6360_5"}, {"status": "3128"}, {"status": "7637_2_3"}]}},
                ],
                "status": {"ability": {}},
            },
        )
        self.assertEqual(adv_t35.party[2]["hp"], 3759)
        self.assertTrue(adv_t35.turn_halo_sealed)
        plan_post6 = snap_post6["action_plan"]
        self.assertEqual(validate_turn_plan(plan_post6, snap_post6), [])
        # 绝不再排任何主动技能（如时龙 2 イアム），且直接喝蓝药救活 3.7k/9k/11k 血线
        self.assertFalse(any(a["kind"] == ACTION_CAST_ABILITY for a in plan_post6["actions"]))
        self.assertTrue(any(a["kind"] == ACTION_USE_POTION and a.get("potion_kind") == "blue" for a in plan_post6["actions"]))

        # T29 回归：F5 后的 start.json 携带 1111 封技，依然严禁点任何主动技能；仅携带 7643(非封技) 不得误拦截！
        st_f5_sealed = _dark_zosimos_start(
            turn=29,
            hp=1_736_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_4"],
            boss_debuffs=["1428"],
            omens=["26ヒット"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            mc_transformed=True,
            oro_s1_cd=0,
            ch_s1_cd=0,
        )
        for pp in st_f5_sealed["player"]["param"]:
            pp["condition"]["debuff"] = [{"status": "1111"}, {"status": "7643"}]
        adv_t29 = TengenLiveAdvisor()
        snap_t29 = adv_t29.feed_packet("start", {}, st_f5_sealed)
        self.assertEqual(validate_turn_plan(snap_t29["action_plan"], snap_t29), [])
        self.assertFalse(any(a["kind"] == ACTION_CAST_ABILITY for a in snap_t29["action_plan"]["actions"]))

        # 对照验证：仅持有 7643（无 1111）时属于正常可施法态，绝不可误封技能！
        st_no_seal = _dark_zosimos_start(
            turn=30,
            hp=1_554_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_4"],
            boss_debuffs=["1428"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            mc_transformed=True,
            oro_s1_cd=0,
            ch_s1_cd=0,
        )
        for pp in st_no_seal["player"]["param"]:
            pp["condition"]["debuff"] = [{"status": "7643"}]
        adv_t30 = TengenLiveAdvisor()
        snap_t30 = adv_t30.feed_packet("start", {}, st_no_seal)
        self.assertFalse(adv_t30.turn_halo_sealed)
        self.assertTrue(any(a["kind"] == ACTION_CAST_ABILITY for a in snap_t30["action_plan"]["actions"]))

        # 3. 单人 guard_setting 局部回包合并 + F5 start.json player.param.is_guard_status 回填防死锁
        adv_gd = TengenLiveAdvisor()
        st_gd = _dark_zosimos_start(
            turn=37,
            hp=95_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_3", "7696_3"],
            omens=["200万ダメ10ヒット"],
            slot3_unit="レイ",
            mc_buffs=["653210"],
            mc_transformed=True,
            pot_small=0,
            pot_large=0,
            luci_cd=5,
            oro_sum_cd=99999,
            party_hp=(136_000, 53_000, 23_000, 25_000),
        )
        adv_gd.feed_packet("start", {}, st_gd)
        adv_gd.feed_packet(
            "guard_setting",
            {"target_num": 2, "is_all": False},
            {"guard_status": {"2": {"target_num": 2, "is_guard_unavailable": 0, "is_guard_status": 1}}},
        )
        adv_gd.feed_packet(
            "guard_setting",
            {"target_num": 5, "is_all": False},
            {"guard_status": {"5": {"target_num": 5, "is_guard_unavailable": 0, "is_guard_status": 1}}},
        )
        self.assertEqual(adv_gd.turn_guard_positions, {2, 5})
        # 模拟 F5 重刷 start.json（顶层无 guard_status，仅 player.param 携带 is_guard_status='1'）
        st_gd_f5 = _dark_zosimos_start(
            turn=37,
            hp=95_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_3", "7696_3"],
            omens=["200万ダメ10ヒット"],
            slot3_unit="レイ",
            mc_buffs=["653210"],
            mc_transformed=True,
            pot_small=0,
            pot_large=0,
            luci_cd=5,
            oro_sum_cd=99999,
            party_hp=(136_000, 53_000, 23_000, 25_000),
        )
        st_gd_f5["player"]["param"][2]["is_guard_status"] = "1"
        st_gd_f5["player"]["param"][2]["is_guard_unavailable"] = "0"
        st_gd_f5["player"]["param"][5]["is_guard_status"] = "1"
        st_gd_f5["player"]["param"][5]["is_guard_unavailable"] = "0"
        snap_gd_f5 = adv_gd.feed_packet("start", {}, st_gd_f5)
        self.assertEqual(adv_gd.turn_guard_positions, {2, 5})
        self.assertFalse(any(a["kind"] == ACTION_SET_GUARD for a in snap_gd_f5["action_plan"]["actions"]))

        # 4. T14 回归：已有 0妈1 主角2动 + 光障壁在场 10DB 缺 2DB 且常规弱体技(牛2/时龙2/哈迪斯)均 CD 时，
        #    不空按无弱体收益的主角 3，直接交主角 4 刷新红技补齐缺口！
        adv_t14 = TengenLiveAdvisor()
        st_t14 = _dark_zosimos_start(
            turn=14,
            hp=3_444_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7637_1_3", "3218", "3219", "7636_5_1", "7636_6_1"],
            omens=["弱体効果9回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107"],
            mc_transformed=True,
            mc_s2_cd=7,
            mc_s3_cd=0,
            ch_s1_cd=1,
            oro_s1_cd=2,
            hades_cd=4,
            hades_sup_cd=4,
            luci_cd=0,
        )
        st_t14["ability"]["1"]["list"]["1"][0]["ability-recast"] = 5
        st_t14["ability"]["2"]["list"]["2"][0]["ability-recast"] = 6
        st_t14["ability"]["3"]["list"]["2"][0]["ability-recast"] = 2
        snap_t14 = adv_t14.feed_packet("start", {}, st_t14)
        self.assertEqual(validate_turn_plan(snap_t14["action_plan"], snap_t14), [])
        self.assertTrue(any("ゼノグロシア" in (a.get("skill_name") or "") for a in snap_t14["action_plan"]["actions"]))

        # 5. T34 回归：15% 斩杀段未破致死红线但全队 30%~40% 残血 + 库存 3 蓝药 -> 主动喝蓝药满血冲刺，且 000 黑翼强解后不白白直 A，继续倾泻斩杀技
        adv_t34 = TengenLiveAdvisor()
        st_t34 = _dark_zosimos_start(
            turn=34,
            hp=723_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_4", "7696_3"],
            boss_debuffs=["1428"],
            omens=["20,000,000奥義ダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7742_12"],
            oro_buffs=["7928_4"],
            mc_transformed=True,
            oro_s3_cd=9999,
            s000_cd=0,
            luci_cd=5,
            oro_sum_cd=99999,
            pot_small=1,
            pot_large=3,
            party_hp=(97_000, 46_000, 40_000, 51_000),
        )
        snap_t34 = adv_t34.feed_packet("start", {}, st_t34)
        self.assertEqual(validate_turn_plan(snap_t34["action_plan"], snap_t34), [])
        self.assertTrue(any(a["kind"] == ACTION_USE_POTION and a.get("potion_kind") == "blue" for a in snap_t34["action_plan"]["actions"]))
        # 模拟 000 黑翼强解顺序 1 奥义回包后，继续释放主角 1 斩杀输出（不再直接直 A 空转）
        snap_t34_post = adv_t34.feed_packet(
            "summon",
            {"summon_id": "2040425000"},
            {"scenario": [{"cmd": "summon", "name": "トリプルゼロ"}, {"cmd": "special_skill_interrupt"}]},
        )
        self.assertEqual(validate_turn_plan(snap_t34_post["action_plan"], snap_t34_post), [])
        self.assertTrue(any("エーテルブラスト" in (a.get("skill_name") or "") for a in snap_t34_post["action_plan"]["actions"]))

    def test_20270101_audit_10db_mc2_fallback_blue_pot_35pct_and_mc1_halo5_barrier(self) -> None:
        """回归验证 2027-01-01 战报优化：10DB 主角2 兜底、40% 后蓝药 35% 回复估算、活性4->5主1设barrier。"""
        # 1. 光暗 10DB 常规弱体技(哈迪斯/牛2/时龙2)均 CD、主角 2 就绪时，补交主角 2 (+2DB) 防止 9/10 硬吃特动
        adv_db = TengenLiveAdvisor()
        st_db = _dark_zosimos_start(
            turn=6,
            hp=4_980_000_000,
            boss_name="Lv325 六竜の「白」と「黒」",
            boss_buffs=["7637_1_1", "7636_6_1"],
            omens=["弱体効果9回"],
            fc_gauge=100,
            slot3_unit="ニーア",
            mc_buffs=["653210", "1074", "74581", "3280", "7742_12"],
            oro_buffs=["7928_2", "3280"],
            mc_transformed=True,
            mc_s2_cd=0,
            mc_s3_cd=8,
            mc_ult_cd=9999,
            ch_s1_cd=10,
            oro_s3_cd=5,
            hades_cd=2,
            hades_sup_cd=2,
            oro_sum_cd=1,
            luci_cd=1,
        )
        # 将主1/牛2/时龙2设为 CD，还原 14:32 场次 T6 [44] 状态
        st_db["ability"]["1"]["list"]["1"][0]["ability-recast"] = 5
        st_db["ability"]["2"]["list"]["2"][0]["ability-recast"] = 6
        st_db["ability"]["3"]["list"]["2"][0]["ability-recast"] = 7
        snap_db = adv_db.feed_packet("start", {}, st_db)
        plan_db = snap_db["action_plan"]
        self.assertEqual(validate_turn_plan(plan_db, snap_db), [])
        self.assertTrue(
            any("バースト" in (a.get("skill_name") or "") for a in plan_db["actions"] if a["kind"] == ACTION_CAST_ABILITY),
            f"缺2DB且常规技全CD时应补主角2: {plan_db['actions']}",
        )
        self.assertFalse(plan_db["ougi_on"])

        # 2. 15% 活性 4/6 按主角 1 (エーテルブラストIV＋) 时必须带 barrier=True，避免盲排主角 3 吃坩埚而错过终极技变身
        adv_h4 = TengenLiveAdvisor()
        st_h4 = _dark_zosimos_start(
            turn=34,
            hp=900_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_5", "7696_4"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "74581", "3280", "7742_12"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s3_cd=0,
            ch_s1_cd=5,
            oro_s3_cd=9999,
            rei_s4_cd=5,
            luci_cd=5,
            oro_sum_cd=99999,
            pot_small=1,
            pot_large=3,
            party_hp=(106_000, 65_000, 61_000, 79_000),
        )
        st_h4["ability"]["2"]["list"]["2"][0]["ability-recast"] = 5
        st_h4["ability"]["3"]["list"]["2"][0]["ability-recast"] = 5
        snap_h4 = adv_h4.feed_packet("start", {}, st_h4)
        plan_h4 = snap_h4["action_plan"]
        self.assertEqual(validate_turn_plan(plan_h4, snap_h4), [])
        mc1_act = next((a for a in plan_h4["actions"] if a["kind"] == ACTION_CAST_ABILITY and "エーテルブラスト" in (a.get("skill_name") or "")), None)
        self.assertIsNotNone(mc1_act)
        self.assertTrue(mc1_act["barrier"])

        # 3. 40% 后受 1524(回复性能DOWN) 影响，单瓶蓝药仅回 35% HPMax：
        #    20% 光轮 Lv6 3驱散回合时龙(5k/113k)不可单 Guard 且面临 ~45k 普攻，
        #    按 35% 算 1 瓶蓝药仅抬到 ~44.5k (仍 <= 45k*1.08)，必须规划连喝 2 瓶蓝药（若误按 50% 则只喝 1 瓶会阵亡）！
        adv_p35 = TengenLiveAdvisor()
        st_p35 = _dark_zosimos_start(
            turn=30,
            hp=1_200_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_6", "7696_2"],
            omens=["ディスペル3回"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "3280"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s2_cd=5,
            mc_s3_cd=5,
            ch_s1_cd=5,
            ch_s3_cd=5,
            oro_s1_cd=5,
            oro_s3_cd=9999,
            rei_s3_cd=5,
            rei_s4_cd=5,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            s000_cd=9999,
            oro_sum_cd=99999,
            pot_small=0,
            pot_large=3,
            party_hp=(120_000, 15_000, 5_000, 80_000),
        )
        st_p35["ability"]["1"]["list"]["1"][0]["ability-recast"] = 5
        st_p35["ability"]["2"]["list"]["2"][0]["ability-recast"] = 5
        st_p35["ability"]["3"]["list"]["2"][0]["ability-recast"] = 5
        for pp in st_p35["player"]["param"]:
            if pp.get("hp", 0) > 0:
                pp["condition"]["debuff"].append({"status": "1524_2"})
        snap_p35 = adv_p35.feed_packet("start", {}, st_p35)
        plan_p35 = snap_p35["action_plan"]
        self.assertEqual(validate_turn_plan(plan_p35, snap_p35), [])
        blue_pots = [a for a in plan_p35["actions"] if a["kind"] == ACTION_USE_POTION and a.get("potion_kind") == "blue"]
        self.assertGreaterEqual(len(blue_pots), 1)
        # 无暗牛3/路西法/绿药且按 35% 算单瓶蓝药抬到 ~44k 仍低于光轮6致死线，应继续补第2瓶蓝药或安全脱离致死
        self.assertEqual(len(blue_pots), 2)

        # 4. 活性 5/6 时 0妈1 换绑/补绑必须排在任何可能触发第 6 技封技的技能（如 アセンダンス5T / 吃坩埚技）之前
        adv_swap = TengenLiveAdvisor()
        st_swap = _dark_zosimos_start(
            turn=37,
            hp=820_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_5", "7696_5"],
            omens=["20,000,000アビダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "7981", "3280"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=False,
            oro_s3_cd=0,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            oro_sum_cd=99999,
            party_hp=(140_000, 120_000, 100_000, 110_000),
        )
        # 时龙 3 已变身为 ヴィンケレ・カルクルス
        st_swap["ability"]["3"]["list"]["3"][0]["ability-name"] = "ヴィンケレ・カルクルス"
        snap_swap = adv_swap.feed_packet("start", {}, st_swap)
        plan_swap = snap_swap["action_plan"]
        self.assertEqual(validate_turn_plan(plan_swap, snap_swap), [])
        casts_swap = [a for a in plan_swap["actions"] if a["kind"] == ACTION_CAST_ABILITY]
        self.assertTrue(casts_swap and "阿頼耶識" in (casts_swap[0].get("skill_name") or ""), f"活性5/6应先换绑0妈1: {casts_swap}")
        self.assertTrue(casts_swap[0].get("toggle_unbind"))
        self.assertFalse(any("アセンダンス" in (a.get("skill_name") or "") or "ヴィンケレ" in (a.get("skill_name") or "") for a in casts_swap))

    def test_20270101_t38_mc_s2_active_guard_lethal_ch3_and_resurrection_to_none(self) -> None:
        """回归验证 2027-01-01 160110/161904/165725 四大实战根因修复：
        1. 15% 后顺序1(2000万奥义) 按完主角 2 后 mc_ougi_active=True，绝不能误判 will_eat_super 导致自杀式全员 Guard；
        2. 40% 后光轮普攻 Guard 仅约减伤 45%(承伤 55%)，残血 Guard 仍会死时优先喝绿/蓝药而非白蹲防暴毙；
        3. 40%~15% 暗牛 3(3229) 援护生效时，后排普攻预计承伤归 0，不再误报致死与冗余 Guard；
        4. GBF 渇望复活回包 cmd=resurrection 的 to 字段为 None，必须正确恢复 alive=True 防误报 UNEXPECTED_DEATH 暂停。
        """
        # 1. T38 回归：15%后顺序1 2000w奥义，按完主角2后 mc_s2_cd=7 且主角持有 1540(mc_ougi_active=True)
        adv_t38 = TengenLiveAdvisor()
        st_t38 = _dark_zosimos_start(
            turn=38,
            hp=647_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_4"],
            boss_debuffs=["1428"],
            omens=["20,000,000奥義ダメ"],
            slot3_unit="レイ",
            mc_buffs=["653210", "6107", "1540", "6410", "7742_12"],
            oro_buffs=["7928_4"],
            mc_transformed=True,
            mc_s2_cd=7,
            mc_ult_cd=9999,
            oro_s3_cd=9999,
            luci_cd=5,
            oro_sum_cd=99999,
            pot_small=2,
            pot_large=3,
            party_hp=(141_407, 100_358, 55_204, 69_411),
        )
        adv_t38.triple_zero_used_black = True
        snap_t38 = adv_t38.feed_packet("start", {}, st_t38)
        plan_t38 = snap_t38["action_plan"]
        self.assertEqual(validate_turn_plan(plan_t38, snap_t38), [])
        self.assertNotIn("硬吃", str((snap_t38.get("damage_forecast") or {}).get("threat_label") or ""))
        self.assertTrue(plan_t38["ougi_on"])
        self.assertFalse(any(a["kind"] == ACTION_SET_GUARD for a in plan_t38["actions"]), f"主角2已生效绝不可切Guard: {plan_t38['actions']}")
        self.assertFalse(any(a.get("toggle_unbind") for a in plan_t38["actions"]), f"主角2已生效绝不可拆0妈1: {plan_t38['actions']}")

        # 2. T34/T33 回归：光轮 Lv5/Lv6 下暗牛仅 11.3k 血(Guard 后仍吃 ~16.5k 会死) + 库存有药 -> 优先喝药而非单人 Guard 送死
        adv_gd = TengenLiveAdvisor()
        st_gd = _dark_zosimos_start(
            turn=34,
            hp=1_265_000_000,
            boss_name="Lv325 天元たる六色の理",
            boss_buffs=["6360_5", "3128", "7637_2_5", "7696_3"],
            boss_debuffs=["1428"],
            omens=[],
            slot3_unit="レイ",
            mc_buffs=["653210", "3229", "3280"],
            oro_buffs=["7928_4", "3280"],
            mc_transformed=True,
            mc_s2_cd=5,
            mc_s3_cd=5,
            ch_s1_cd=5,
            ch_s3_cd=5,
            oro_s1_cd=5,
            oro_s3_cd=9999,
            rei_s3_cd=5,
            rei_s4_cd=5,
            luci_cd=5,
            hades_cd=5,
            hades_sup_cd=5,
            s000_cd=9999,
            oro_sum_cd=99999,
            pot_small=2,
            pot_large=3,
            party_hp=(75_000, 11_340, 12_475, 28_218),
        )
        st_gd["ability"]["1"]["list"]["1"][0]["ability-recast"] = 5
        st_gd["ability"]["2"]["list"]["2"][0]["ability-recast"] = 5
        st_gd["ability"]["3"]["list"]["2"][0]["ability-recast"] = 5
        # 暗牛 3(3229) 在场：后排时龙/0妈普攻承伤归 0；暗牛 11.3k 残血 Guard 仍必死 -> 必须喂绿药而不是单人 Guard！
        snap_gd = adv_gd.feed_packet("start", {}, st_gd)
        plan_gd = snap_gd["action_plan"]
        self.assertEqual(validate_turn_plan(plan_gd, snap_gd), [])
        self.assertEqual((snap_gd.get("damage_forecast") or {}).get("est_p23"), 0)
        self.assertTrue(
            any(a["kind"] == ACTION_USE_POTION and a.get("potion_kind") == "green" and a.get("target_slot") == 1 for a in plan_gd["actions"]),
            f"11.3k 暗牛 Guard 仍致死时应直接喂绿药: {plan_gd['actions']}",
        )
        self.assertFalse(
            any(a["kind"] == ACTION_SET_GUARD and 1 in (a.get("guard_slots") or []) for a in plan_gd["actions"]),
            f"喂绿药可救活暗牛时不应白蹲 Guard: {plan_gd['actions']}",
        )

        # 3. 渇望复活 cmd=resurrection 且 to=None 必须恢复 alive=True，避免 attack 包误触发 UNEXPECTED_DEATH 暂停
        snap_rev = adv_gd.feed_packet(
            "attack",
            {"lock": 1, "turn": 34},
            {
                "scenario": [
                    {"cmd": "die", "to": "player", "pos": 1},
                    {"cmd": "resurrection", "to": None, "index": 1, "pos": 1, "hp": 97083, "name": "渇望"},
                ],
                "status": {"turn": 35},
            },
        )
        self.assertTrue(adv_gd.party[1]["alive"])
        self.assertEqual(adv_gd.party[1]["hp"], 97083)
        self.assertFalse(
            any(a.get("alert_code") == "UNEXPECTED_DEATH" for a in (snap_rev.get("action_plan") or {}).get("actions", [])),
            f"渇望已复活不应误报 UNEXPECTED_DEATH: {snap_rev.get('action_plan')}",
        )

    def test_all_recorded_tengen_battles_satisfy_hard_invariants(self) -> None:
        """全量回放本地所有真实天元录像，逐包验证 TurnPlan 零安全违规、零死循环。"""
        records_root = APP_ROOT / "data" / "battle_records"
        if not records_root.exists():
            self.skipTest("无本地天元录像目录")

        checked_records = 0
        checked_packets = 0
        all_violations: list[str] = []

        for rdir in sorted(records_root.iterdir()):
            jsonl_path = rdir / "raw_packets.jsonl"
            if not jsonl_path.is_file():
                continue
            # Skip non-Tengen recordings (e.g. Faa0 / 305581) so adding Faa0 logs never breaks Tengen invariants
            meta_rk = ""
            for mf, nested in (("meta.json", False), ("battle_report.json", True)):
                mp = rdir / mf
                if mp.is_file():
                    try:
                        import json as _json
                        _obj = _json.loads(mp.read_text(encoding="utf-8", errors="replace"))
                        meta_rk = str(((_obj.get("meta") or {}) if nested else _obj).get("raid_kind") or "").lower()
                        if meta_rk:
                            break
                    except Exception:
                        pass
            if meta_rk and meta_rk != "tengen":
                continue
            if not meta_rk and any(k in rdir.name for k in ("ルシファー", "ルシゼロ", "ダーク・ラプチャー")):
                continue
            packets = load_raw_packets_jsonl(jsonl_path)
            if not packets:
                continue
            adv = TengenLiveAdvisor()
            checked_records += 1
            for seq_idx, pkt in enumerate(packets):
                k = str(pkt.get("kind") or "")
                if k == "ws":
                    continue
                req = pkt.get("request") if isinstance(pkt.get("request"), dict) else {}
                res = pkt.get("response") if isinstance(pkt.get("response"), dict) else {}
                ts = str(pkt.get("ts") or "")
                advice = adv.feed_packet(k, req, res, ts=ts)
                plan = advice.get("action_plan") or {}
                checked_packets += 1
                viols = validate_turn_plan(plan, advice)
                for v in viols:
                    all_violations.append(f"{rdir.name} seq={seq_idx} T{advice.get('turn')} ({k}): {v}")

        self.assertGreater(checked_records, 0)
        self.assertEqual(
            all_violations,
            [],
            f"在 {checked_records} 场 / {checked_packets} 个实时快照中发现 {len(all_violations)} 处安全红线违规:\n"
            + "\n".join(all_violations[:20]),
        )


if __name__ == "__main__":
    unittest.main()
