"""高难战斗全量录制、DeckCache、伤害细分、天元5000w假说验算与收包自动F5 单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_telemetry import (
    DeckCache,
    analyze_record_dir,
    build_battle_report,
    classify_high_diff_raid,
    classify_tengen_omen,
    clean_gbf_text,
    extract_tengen_boss_state,
    parse_scenario_packet,
    render_battle_summary_md,
    should_record_raid,
)
from core.tengen_advisor import TengenLiveAdvisor, backtest_record_dir, render_backtest_md
from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import ApiJsonEvent, BattleActionEvent, NetworkBus
from core.session import GbfSession
from modules.battle_recorder import BattleRecorderModule


def _sample_start_json(
    raid_id: str = "777001",
    quest_id: str = "305491",
    boss_name: str = "Lv325 天元たる六色の理",
    turn: int = 1,
    hp: int = 6_000_000_000,
    hpmax: int = 6_000_000_000,
    omens: list[str] | None = None,
    time_limit_s: int | None = None,
) -> dict:
    payload: dict = {
        "raid_id": int(raid_id),
        "quest_id": int(quest_id),
        "turn": turn,
        "timer": 1800,
        "special_skill_flag": 1,
        "chain_burst_gauge": 40,
        "fatal_chain": {"attribute": "6", "name": "フェイタルパニッシュ", "limit": 100},
        "temporary": {"small": 2, "large": 1},
        "boss": {
            "param": [
                {
                    "monster": boss_name,
                    "cjs": "enemy_7300843",
                    "hp": hp,
                    "hpmax": hpmax,
                    "recast": 1,
                    "recastmax": 2,
                    "condition": {
                        "buff": [{"status": "9001", "turn": "99", "value": "2"}],
                        "debuff": [],
                    },
                }
            ]
        },
        "player": {
            "param": [
                {"pid": "100101_01", "name": "グラン", "cjs": "leader_1", "attr": 5, "hp": 80000, "hpmax": 80000, "recast": 100, "alive": 1, "condition": {"buff": [], "debuff": []}},
                {"pid": "3040001_01", "name": "コスモス", "cjs": "npc_3040001", "attr": 5, "hp": 75000, "hpmax": 75000, "recast": 100, "alive": 1, "condition": {"buff": [], "debuff": []}},
                {"pid": "3040002_01", "name": "ホルス", "cjs": "npc_3040002", "attr": 5, "hp": 72000, "hpmax": 72000, "recast": 100, "alive": 1, "condition": {"buff": [], "debuff": []}},
                {"pid": "3040003_01", "name": "フュンフ", "cjs": "npc_3040003", "attr": 5, "hp": 70000, "hpmax": 70000, "recast": 100, "alive": 1, "condition": {"buff": [], "debuff": []}},
            ]
        },
        "ability": {
            "1": {
                "pos": 0,
                "list": {
                    "1": [{"ability-id": "101", "ability-name": "主1", "text-data": "敵に光属性ダメージ<br><span>ディスペル</span>", "ability-recast": 0, "icon-type": "1", "class": "ico-ability101"}],
                },
            },
            "2": {
                "pos": 1,
                "list": {
                    "1": [{"ability-id": "201", "ability-name": "コスモス1", "text-data": "10回光属性ダメージ", "ability-recast": 0, "icon-type": "1", "class": "ico-ability201"}],
                },
            },
        },
        "summon": [
            {"id": "2040001", "name": "ベルゼバブ", "comment": "無属性300万ダメージ/ディスペル3回", "recast": 0, "is_quick": True},
        ],
        "supporter": {"id": "2040002", "name": "ゼウス", "comment": "光属性ダメージ/バリア", "recast": 0},
        "multi_raid_member_info": [{"user_id": "1", "nickname": "SoloPlayer"}],
    }
    if omens:
        payload["special_skill_indicate"] = [{"interrupt_display_text": omens}]
    if time_limit_s is not None:
        payload["unique_gauge_time_limit"] = {"rest_time": time_limit_s}
    return payload


class TestBattleTelemetryPure(unittest.TestCase):
    def test_raid_classification_strictly_matches_tengen_and_faa0(self) -> None:
        self.assertEqual(classify_high_diff_raid("305491", "Lv325 天元たる六色の理", ""), "tengen")
        self.assertEqual(classify_high_diff_raid("999001", "Lv325 天元たる六色の理", ""), "tengen")
        self.assertEqual(classify_high_diff_raid("305581", "", "ダーク・ラプチャー・ゼロ"), "faa0")
        self.assertEqual(classify_high_diff_raid("999002", "Lv325 ルシファー", "ダーク・ラプチャー・ゼロ"), "faa0")
        # 老超法 HL 与普通大巴绝不能误识别
        self.assertEqual(classify_high_diff_raid("303291", "Lv250 ルシファー", "ダーク・ラプチャー(HARD)"), "")
        self.assertEqual(classify_high_diff_raid("303141", "Lv150 プロトバハムート", "邂逅、黒銀の翼ＨＬ"), "")

        ok, kind = should_record_raid("303291", "Lv250 ルシファー", target_tengen=True, target_faa0=True, record_all=False)
        self.assertFalse(ok)
        self.assertEqual(kind, "")

        ok_all, kind_all = should_record_raid("303141", "Lv150 プロトバハムート", record_all=True)
        self.assertTrue(ok_all)
        self.assertEqual(kind_all, "other")

    def test_tengen_omen_classification(self) -> None:
        self.assertEqual(classify_tengen_omen("36回ダメージを与える")["category"], "ougi")
        self.assertEqual(classify_tengen_omen("36ヒット")["category"], "ougi")
        self.assertEqual(classify_tengen_omen("トリプルアタックを4回発動")["category"], "ougi")
        self.assertEqual(classify_tengen_omen("3回攻撃4回")["category"], "ougi")
        self.assertEqual(classify_tengen_omen("アビリティを5回使用")["category"], "ougi")
        self.assertEqual(classify_tengen_omen("奥義を5回発動")["category"], "skill")
        self.assertEqual(classify_tengen_omen("奥義5回")["category"], "skill")
        self.assertEqual(classify_tengen_omen("フェイタルチェインを発動")["category"], "skill")
        self.assertEqual(classify_tengen_omen("弱体効果を10回付与")["category"], "skill")
        self.assertEqual(classify_tengen_omen("弱体効果10回")["category"], "skill")
        self.assertEqual(classify_tengen_omen("200万以上のダメージを9回")["category"], "hp")
        self.assertEqual(classify_tengen_omen("200万ダメ15ヒット")["code"], "HP_200W_15")
        self.assertEqual(classify_tengen_omen("2000万ダメージを与える")["category"], "ct")
        self.assertEqual(classify_tengen_omen("20,000,000ダメージ")["category"], "ct")
        self.assertEqual(classify_tengen_omen("25,000,000ダメージ")["category"], "post40")
        self.assertEqual(classify_tengen_omen("40ヒット")["category"], "post40")
        self.assertEqual(classify_tengen_omen("20,000,000奥義ダメ")["category"], "final15")
        self.assertEqual(classify_tengen_omen("20,000,000アビダメ")["category"], "final15")
        self.assertEqual(classify_tengen_omen("トリプルアタックを18回発動")["category"], "trial40")
        self.assertEqual(classify_tengen_omen("3回攻撃12回/奥義18回")["category"], "trial40")

    def test_real_packet_fixes_dark_color_summon_ta_ougi_and_messages(self) -> None:
        # 1. color=6 属于暗属性而非白字，空字符串 "" 才是白字；summon 伤害读 cmd=summon.list[].damage[]
        ab_parsed = parse_scenario_packet(
            "ability",
            {
                "scenario": [
                    {"cmd": "damage", "to": "boss", "color": "6", "list": [{"value": 8_000_000, "color": "6"}]},
                    {"cmd": "damage", "to": "boss", "color": 6, "list": [{"value": 800_000, "color": 6}]},
                    {"cmd": "damage", "to": "boss", "color": "", "turn_end": True, "list": [{"value": 20_000}]},
                ]
            },
        )
        self.assertEqual(ab_parsed["damage_total"]["active_skill"], 8_800_000)
        self.assertEqual(ab_parsed["damage_total"]["plain_or_dot"], 20_000)

        sum_parsed = parse_scenario_packet(
            "summon",
            {
                "scenario": [
                    {"cmd": "summon", "name": "ルール・オブ・ディシス＋", "list": [{"damage": [{"value": 13_100_000, "color": "6"}]}]},
                ]
            },
        )
        self.assertEqual(sum_parsed["damage_total"]["summon"], 13_100_000)
        self.assertEqual(sum_parsed["hits_ge_2m_total"], 1)

        # 2. TA 三段只记 1 次，无伤奥义（list=None）仍记 1 次，message 弱体/驱散精确统计
        atk_parsed = parse_scenario_packet(
            "attack",
            {
                "scenario": [
                    {"cmd": "attack", "from": "player", "num": 0, "total_attack_num": 3, "damage": {"0": [{"value": 1_000_000, "color": "6"}]}},
                    {"cmd": "attack", "from": "player", "num": 0, "total_attack_num": 3, "damage": {"0": [{"value": 1_000_000, "color": "6"}]}},
                    {"cmd": "attack", "from": "player", "num": 0, "total_attack_num": 3, "damage": {"0": [{"value": 1_000_000, "color": "6"}]}},
                    {"cmd": "normal_attack_end"},
                    {"cmd": "special_npc", "num": 5, "name": "五眼頓悟・安穏祈願", "list": None},
                    {"cmd": "message", "data": {"boss": [[{"type": 2, "text": "攻撃DOWN"}, {"type": 2, "text": "防御DOWN"}, {"dispel": 1, "text": "障壁"}]]}},
                ]
            },
        )
        self.assertEqual(atk_parsed["attack_multi"]["ta"], 1)
        self.assertEqual(atk_parsed["ougi_count"], 1)
        self.assertEqual(atk_parsed["debuffs_landed"], 2)
        self.assertEqual(atk_parsed["dispels_landed"], 1)

        # 3. 天元 Boss 状态解码（龙对、龙气、坩埚、光轮活性、六龙真玉）
        st = extract_tengen_boss_state(
            "Lv325 天元たる六色の理",
            {"buff": [{"status": "7637_2_9"}, {"status": "7696_5"}, {"status": "7667_1"}, {"status": "7667_6"}, {"status": "3228_4"}, {"status": "7671"}]},
        )
        self.assertEqual(st["halo_lv"], 9)
        self.assertEqual(st["halo_activity"], 5)
        self.assertEqual(st["pearls"], ["火", "暗"])
        self.assertEqual(st["trial40_turns_left"], 4)
        self.assertIn("防UP无效", st["crucible_perks"])

    def test_deck_cache_captures_party_weapons_npc_job_and_fuses_with_battle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dc = DeckCache(Path(td) / "deck_cache.json")

            dc.ingest_api(
                "/party/job_equipped",
                None,
                {
                    "job": {
                        "master": {"id": "190401", "name": "ヤマト"},
                        "param": {"id": "7701"},
                        "ability": {
                            "1": {"action_id": "101", "name": "主1", "comment": "全体强化", "recast": "6ターン", "icon_type": "2", "user_full_auto_setting_flag": 1},
                        },
                    }
                },
            )
            dc.ingest_api(
                "/party/npc/50001",
                None,
                {
                    "id": "50001",
                    "master": {"id": "3040001", "name": "コスモス", "attribute": 5},
                    "param": {"npc_arousal_form": 3, "has_npcaugment_constant": True},
                    "special_skill": {"name": "調停の光", "comment": "光属性特大ダメージ/アビCT短縮"},
                    "ability": {
                        "1": {"action_id": "201", "name": "コスモス1", "comment": "10回光属性ダメージ/弱体", "recast": "5ターン", "icon_type": "1", "user_full_auto_setting_flag": 1},
                    },
                    "support_ability": [{"name": "調停の化身", "comment": "アビ使用時に追加ダメージ"}],
                    "artifact": {
                        "skill1_info": {"skill_id": "10", "name": "奥義上限", "level": 5, "effect_value": "5%"},
                    },
                },
            )
            dc.ingest_api(
                "/party/deck",
                None,
                {
                    "deck": {
                        "priority": "23",
                        "name": "光天元Solo",
                        "pc": {
                            "job": {"master": {"id": "190401", "name": "ヤマト"}, "param": {"id": "7701"}},
                            "param": {"image": "190401_sw_0_01"},
                            "set_action": [{"set_action_id": "101", "name": "主1"}],
                            "damage_info": {"assumed_normal_damage": 1200000, "assumed_advantage_damage": 1800000, "effect_value_info": []},
                            "after_damage_info": {},
                            "quick_user_summon_id": "8801",
                            "weapons": {
                                "1": {
                                    "master": {"id": "1040001", "name": "極星剣", "series_id": "40", "attribute": 5},
                                    "param": {"level": 150, "evolution": 4, "arousal": {"form": 2, "level": 20}, "odiant": {}},
                                    "skill1": {"name": "光神威", "description": "光属性キャラの攻撃力と最大HPが上昇(大)"},
                                }
                            },
                            "summons": {
                                "1": {"master": {"id": "2040002", "name": "ゼウス", "attribute": 5}, "param": {"id": "8800", "level": 250, "evolution": 6}},
                                "2": {"master": {"id": "2040001", "name": "ベルゼバブ", "attribute": 6}, "param": {"id": "8801", "level": 150, "evolution": 4}},
                            },
                            "sub_summons": {
                                "1": {"master": {"id": "2040099", "name": "ル・オー", "attribute": 5}, "param": {"id": "8802", "level": 150}, "sub_skill": {"comment": "光加護20%UP"}},
                            },
                        },
                        "npc": {
                            "1": {"master": {"id": "3040001", "name": "コスモス", "attribute": 5}, "param": {"id": "50001", "level": 100, "npc_arousal_form": 3, "has_npcaugment_constant": True}},
                        },
                    }
                },
            )
            dc.ingest_api("/quest/create_quest", json.dumps({"quest_id": "305491", "user_deck_priority": "23"}), {"raid_id": "777001"})

            # 重新从磁盘加载验证持久化
            dc2 = DeckCache(Path(td) / "deck_cache.json")
            resolved = dc2.resolve_deck_for_raid("777001")
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved["priority"], "23")
            self.assertEqual(resolved["weapons"][0]["name"], "極星剣")
            self.assertIn("光属性キャラ", resolved["weapons"][0]["skills"][0]["description"])
            self.assertTrue(any(s["is_quick"] and s["name"] == "ベルゼバブ" for s in resolved["summons"]))
            self.assertEqual(resolved["npcs"][0]["artifacts"][0]["name"], "奥義上限")
            self.assertEqual(resolved["npcs"][0]["support_abilities"][0]["name"], "調停の化身")
            self.assertEqual(clean_gbf_text("A<br><span>B</span>"), "A / B")

    def test_scenario_omen_phase_split_and_tengen_50m_yunciat_model(self) -> None:
        """验证：
        1. 5技能予兆在 A 出去前解除 → 同回合后续奥义记入 damage_after_omen_end；
        2. YunCiaT 余数模型（触发按 %5000w 取余）准确预测第 3 回合连发 5 技能，而朴素归零模型漏报；
        3. Boss 行动后反击炮/回合末自动炮归类为 eot_or_counter_skill，白字单列 plain_or_dot，≥200万 Hit & TA 精确计数。
        """
        packets = [
            # T1 start（无予兆）
            {"ts": "2026-12-26T02:00:00+08:00", "raid_id": "777001", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(turn=1)},
            # T1 主动技伤 2000w（含 2 段 200w+ 与 1 段白字 300w）
            {
                "ts": "2026-12-26T02:00:05+08:00",
                "raid_id": "777001",
                "kind": "ability",
                "path": "/rest/multiraid/ability_result.json",
                "request": {"raid_id": "777001", "ability_id": "201", "ability_character_num": "1"},
                "response": {
                    "scenario": [
                        {"cmd": "ability", "name": "コスモス1", "num": 1},
                        {"cmd": "damage", "to": "boss", "color": "5", "list": [{"value": 10_000_000, "color": "5"}, {"value": 10_000_000, "color": "5"}]},
                        {"cmd": "damage", "to": "boss", "color": "", "list": [{"value": 3_000_000}]},
                    ],
                    "status": {"turn": 1},
                },
            },
            # T1 Attack：奥义 6000w（60M -> 下回合必出奥义侧 5技能）+ 回合内自动技伤 1500w
            {
                "ts": "2026-12-26T02:00:10+08:00",
                "raid_id": "777001",
                "kind": "attack",
                "path": "/rest/multiraid/normal_attack_result.json",
                "request": {"raid_id": "777001"},
                "response": {
                    "scenario": [
                        {"cmd": "special", "num": 0, "list": [{"damage": [{"value": 30_000_000}]}]},
                        {"cmd": "special_npc", "num": 1, "list": [{"damage": [{"value": 30_000_000}]}]},
                        {"cmd": "ability", "num": 1},
                        {"cmd": "damage", "to": "boss", "list": [{"value": 15_000_000}]},
                        {"cmd": "turn", "mode": "boss"},
                        {"cmd": "boss_gauge", "pos": 0, "hp": 5_850_000_000, "hpmax": 6_000_000_000},
                    ],
                    "status": {
                        "turn": 2,
                        "special_skill_indicate": [{"interrupt_display_text": ["アビリティを5回使用"]}],
                    },
                },
            },
            # T2 F5 刷新同步
            {"ts": "2026-12-26T02:00:12+08:00", "raid_id": "777001", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(turn=2, hp=5_850_000_000, omens=["アビリティを5回使用"])},
            # T2 技能解除 5技能予兆（A 出去前触发 special_skill_interrupt！）
            {
                "ts": "2026-12-26T02:00:18+08:00",
                "raid_id": "777001",
                "kind": "ability",
                "path": "/rest/multiraid/ability_result.json",
                "request": {"raid_id": "777001", "ability_id": "101", "ability_character_num": "0"},
                "response": {
                    "scenario": [
                        {"cmd": "ability", "name": "主1", "num": 0},
                        {"cmd": "special_skill_interrupt"},
                    ],
                    "status": {"turn": 2},
                },
            },
            # T2 Attack：此时 5技能已解除，造成 4500w 奥义！
            # YunCiaT 模型：60M - 50M = 10M，加上解除后 45M = 55M >= 50M → 预测 T3 继续出 5技能！
            # 朴素清零模型：0 + 45M = 45M < 50M → 错误预测 ct_or_none！
            {
                "ts": "2026-12-26T02:00:22+08:00",
                "raid_id": "777001",
                "kind": "attack",
                "path": "/rest/multiraid/normal_attack_result.json",
                "request": {"raid_id": "777001"},
                "response": {
                    "scenario": [
                        {"cmd": "special", "num": 0, "list": [{"damage": [{"value": 45_000_000}]}]},
                        {"cmd": "turn", "mode": "boss"},
                        {"cmd": "boss_gauge", "pos": 0, "hp": 5_750_000_000, "hpmax": 6_000_000_000},
                    ],
                    "status": {
                        "turn": 3,
                        "special_skill_indicate": [{"interrupt_display_text": ["アビリティを5回使用"]}],
                    },
                },
            },
            # T3 未解 5技能，蹲防吃特动 + Boss 特动后反击炮 1200w + 4TA 测试 + 发码 + WIN
            {
                "ts": "2026-12-26T02:00:28+08:00",
                "raid_id": "777001",
                "kind": "assist",
                "path": "/rest/multiraid/assist_check.json",
                "request": {"raid_id": "777001"},
                "response": {"result": True},
            },
            {
                "ts": "2026-12-26T02:00:32+08:00",
                "raid_id": "777001",
                "kind": "attack",
                "path": "/rest/multiraid/normal_attack_result.json",
                "request": {"raid_id": "777001"},
                "response": {
                    "scenario": [
                        {"cmd": "attack", "from": "player", "num": 0, "total_attack_num": 3, "damage": {"0": [{"value": 2_500_000}, {"value": 2_500_000}, {"value": 2_500_000}]}},
                        {"cmd": "normal_attack_end"},
                        {"cmd": "turn", "mode": "boss"},
                        {"cmd": "super", "from": "boss"},
                        {"cmd": "damage", "to": "boss", "list": [{"value": 12_000_000}]},
                        {"cmd": "condition", "to": "boss", "pos": 0, "condition": {"buff": [], "debuff": [{"status": "1101", "turn": "3"}, {"status": "1102", "turn": "3"}]}},
                        {"cmd": "win", "is_last_raid": 1},
                    ],
                    "status": {"turn": 3},
                },
            },
        ]

        report = build_battle_report(packets, strategy_notes="光剑豪Solo，靠主1控5技能连发")
        self.assertEqual(report["meta"]["raid_kind"], "tengen")
        self.assertEqual(report["meta"]["result"], "win")
        self.assertEqual(report["meta"]["total_turns"], 3)
        self.assertEqual(report["meta"]["backup_sent_at_turn"], 3)

        t1, t2, t3 = report["turns"]
        # T1 伤害分类校验
        self.assertEqual(t1["combat_metrics"]["damage"]["active_skill"], 20_000_000)
        self.assertEqual(t1["combat_metrics"]["damage"]["plain_or_dot"], 3_000_000)
        self.assertEqual(t1["combat_metrics"]["damage"]["ougi"], 60_000_000)
        self.assertEqual(t1["combat_metrics"]["damage"]["auto_skill"], 15_000_000)
        self.assertEqual(t1["combat_metrics"]["hits_ge_2m_total"], 6)

        # T2 予兆在 A 前解除，45M 奥义归入 damage_after_omen_end
        self.assertTrue(t2["post_state"]["omen_interrupted"])
        self.assertTrue(t2["post_state"]["omen_cleared_before_attack"])
        self.assertEqual(t2["combat_metrics"]["damage_after_omen_end"]["ougi"], 45_000_000)

        # YunCiaT 模型 T1->T2 & T2->T3 均命中（2/2），朴素清零仅 1/2
        t50 = report["tengen_50m_summary"]
        self.assertEqual(t50["yunciat_cap90m_hits"], 2)
        self.assertEqual(t50["yunciat_cap90m_total"], 2)
        self.assertEqual(t50["naive_reset_hits"], 1)

        # T3 反击炮归入 eot_or_counter_skill 且位于 super 之后（damage_after_omen_end）
        self.assertEqual(t3["combat_metrics"]["damage"]["eot_or_counter_skill"], 12_000_000)
        self.assertEqual(t3["combat_metrics"]["damage_after_omen_end"]["eot_or_counter_skill"], 12_000_000)
        self.assertEqual(t3["combat_metrics"]["attack_multi"]["ta"], 1)
        self.assertEqual(len(t3["combat_metrics"]["boss_debuffs_added"]), 2)

        md = render_battle_summary_md(report)
        self.assertIn("光剑豪Solo，靠主1控5技能连发", md)
        self.assertIn("YunCiaT 假说", md)
        self.assertIn("予兆解法聚类汇总", md)
        self.assertIn("コスモス1", md)
        self.assertIn("ベルゼバブ", md)

    def test_tengen_50m_modulo_model_telemetry_and_advisor(self) -> None:
        """验证实机对照实验实锤的 acc % 50,000,000（5000w 整数倍余数制）模型：
        - T1 打 175.27M 技伤 → T2 触发技伤侧后余数为 175.27M % 50M = 25.27M（非旧版 cap90m 的 40M）；
        - T3 满豆 2000w 不暂停技伤累积、且奥义 11M 不扣减技伤槽：25.27M + 22.94M = 48.21M < 50M → T4 不触发技伤试炼；
        - T4 再补 7.17M 技伤 → 48.21M + 7.17M = 55.38M >= 50M → T5 触发技伤试炼，且 T5 开头取余为 5.38M。
        同时校验 battle_telemetry 与 TengenLiveAdvisor 100% 一致。
        """
        packets = [
            # T1 start（无予兆）
            {"ts": "2026-12-29T15:55:00+08:00", "raid_id": "777002", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(raid_id="777002", turn=1, hp=6_000_000_000)},
            # T1 主动技伤 175.27M
            {
                "ts": "2026-12-29T15:55:05+08:00",
                "raid_id": "777002",
                "kind": "ability",
                "path": "/rest/multiraid/ability_result.json",
                "request": {"raid_id": "777002", "ability_id": "101", "ability_character_num": "0"},
                "response": {
                    "scenario": [
                        {"cmd": "ability", "name": "主1", "num": 0},
                        {"cmd": "damage", "to": "boss", "color": "6", "list": [{"value": 175_270_000, "color": "6"}]},
                    ],
                    "status": {"turn": 1},
                },
            },
            # T1 Attack -> T2 出土 FC（技伤侧）
            {
                "ts": "2026-12-29T15:55:10+08:00",
                "raid_id": "777002",
                "kind": "attack",
                "path": "/rest/multiraid/normal_attack_result.json",
                "request": {"raid_id": "777002"},
                "response": {
                    "scenario": [
                        {"cmd": "turn", "mode": "boss"},
                        {"cmd": "boss_gauge", "pos": 0, "hp": 5_820_000_000, "hpmax": 6_000_000_000},
                    ],
                    "status": {
                        "turn": 2,
                        "special_skill_indicate": [{"interrupt_display_text": ["フェイタルチェイン"]}],
                    },
                },
            },
            # T2 start（技伤侧土FC，175.27M % 50M = 25.27M）
            {"ts": "2026-12-29T15:55:12+08:00", "raid_id": "777002", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(raid_id="777002", turn=2, hp=5_820_000_000, omens=["フェイタルチェイン"])},
            # T2 Guard 硬吃（技伤侧暂停且无反击，eff_skill=0）-> T3 出满豆 2000w
            {
                "ts": "2026-12-29T15:55:15+08:00",
                "raid_id": "777002",
                "kind": "attack",
                "path": "/rest/multiraid/normal_attack_result.json",
                "request": {"raid_id": "777002"},
                "response": {
                    "scenario": [
                        {"cmd": "turn", "mode": "boss"},
                        {"cmd": "super", "from": "boss"},
                        {"cmd": "boss_gauge", "pos": 0, "hp": 5_820_000_000, "hpmax": 6_000_000_000},
                    ],
                    "status": {
                        "turn": 3,
                        "special_skill_indicate": [{"interrupt_display_text": ["20,000,000ダメージ"]}],
                    },
                },
            },
            # T3 start（满豆 2000w，不暂停技伤；此时余数应为 25.27M）
            {"ts": "2026-12-29T15:55:18+08:00", "raid_id": "777002", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(raid_id="777002", turn=3, hp=5_820_000_000, omens=["20,000,000ダメージ"])},
            # T3 主动技伤 22.94M + 奥义 11M -> 25.27M + 22.94M = 48.21M < 50M -> T4 无试炼
            {
                "ts": "2026-12-29T15:55:20+08:00",
                "raid_id": "777002",
                "kind": "ability",
                "path": "/rest/multiraid/ability_result.json",
                "request": {"raid_id": "777002", "ability_id": "101", "ability_character_num": "0"},
                "response": {
                    "scenario": [
                        {"cmd": "ability", "name": "主1", "num": 0},
                        {"cmd": "damage", "to": "boss", "color": "6", "list": [{"value": 22_940_000, "color": "6"}]},
                        {"cmd": "special_skill_interrupt"},
                    ],
                    "status": {"turn": 3},
                },
            },
            {
                "ts": "2026-12-29T15:55:25+08:00",
                "raid_id": "777002",
                "kind": "attack",
                "path": "/rest/multiraid/normal_attack_result.json",
                "request": {"raid_id": "777002"},
                "response": {
                    "scenario": [
                        {"cmd": "special_npc", "num": 1, "list": [{"damage": [{"value": 11_000_000}]}]},
                        {"cmd": "turn", "mode": "boss"},
                        {"cmd": "boss_gauge", "pos": 0, "hp": 5_786_000_000, "hpmax": 6_000_000_000},
                    ],
                    "status": {"turn": 4, "special_skill_indicate": []},
                },
            },
            # T4 start（无予兆；此时余数应为 48.21M）
            {"ts": "2026-12-29T15:55:28+08:00", "raid_id": "777002", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(raid_id="777002", turn=4, hp=5_786_000_000, omens=[])},
            # T4 再补 7.17M 技伤 -> 48.21M + 7.17M = 55.38M >= 50M -> T5 触发土FC！
            {
                "ts": "2026-12-29T15:55:30+08:00",
                "raid_id": "777002",
                "kind": "ability",
                "path": "/rest/multiraid/ability_result.json",
                "request": {"raid_id": "777002", "ability_id": "202", "ability_character_num": "1"},
                "response": {
                    "scenario": [
                        {"cmd": "ability", "name": "暗牛2", "num": 1},
                        {"cmd": "damage", "to": "boss", "color": "6", "list": [{"value": 7_170_000, "color": "6"}]},
                    ],
                    "status": {"turn": 4},
                },
            },
            {
                "ts": "2026-12-29T15:55:35+08:00",
                "raid_id": "777002",
                "kind": "attack",
                "path": "/rest/multiraid/normal_attack_result.json",
                "request": {"raid_id": "777002"},
                "response": {
                    "scenario": [
                        {"cmd": "turn", "mode": "boss"},
                        {"cmd": "boss_gauge", "pos": 0, "hp": 5_778_000_000, "hpmax": 6_000_000_000},
                    ],
                    "status": {
                        "turn": 5,
                        "special_skill_indicate": [{"interrupt_display_text": ["フェイタルチェイン"]}],
                    },
                },
            },
            # T5 start（触发土FC，55.38M % 50M = 5.38M）
            {"ts": "2026-12-29T15:55:38+08:00", "raid_id": "777002", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(raid_id="777002", turn=5, hp=5_778_000_000, omens=["フェイタルチェイン"])},
        ]

        rep = build_battle_report(packets)
        t50 = rep["tengen_50m_summary"]
        self.assertEqual(t50["model"], "mod50m")
        self.assertEqual(t50["yunciat_cap90m_hits"], 4)
        self.assertEqual(t50["yunciat_cap90m_total"], 4)

        turns = rep["turns"]
        self.assertEqual(turns[0]["tengen_50m"]["yunciat_cap90m"]["skill"], 175_270_000)
        self.assertEqual(turns[1]["tengen_50m"]["yunciat_cap90m"]["skill"], 25_270_000)
        self.assertEqual(turns[2]["tengen_50m"]["yunciat_cap90m"]["skill"], 48_210_000)
        self.assertEqual(turns[2]["tengen_50m"]["yunciat_cap90m"]["predict_next"], "ct_or_none")
        self.assertEqual(turns[3]["tengen_50m"]["yunciat_cap90m"]["skill"], 55_380_000)
        self.assertEqual(turns[3]["tengen_50m"]["yunciat_cap90m"]["predict_next"], "skill")
        self.assertEqual(turns[4]["tengen_50m"]["yunciat_cap90m"]["skill"], 5_380_000)

        # 实时状态机 TengenLiveAdvisor 必须与离线引擎 100% 同步
        adv = TengenLiveAdvisor()
        start_snaps: dict[int, dict] = {}
        for pkt in packets:
            snap = adv.feed_packet(pkt["kind"], pkt["request"], pkt["response"], ts=pkt["ts"])
            if pkt["kind"] == "start":
                start_snaps[snap["turn"]] = snap
        self.assertEqual(start_snaps[2]["hidden_gauges"]["skill"], 25_270_000)
        self.assertEqual(start_snaps[3]["hidden_gauges"]["skill"], 25_270_000)
        self.assertEqual(start_snaps[4]["hidden_gauges"]["skill"], 48_210_000)
        self.assertEqual(start_snaps[4]["hidden_gauges"]["skill_rem"], 1_790_000)
        self.assertEqual(start_snaps[5]["hidden_gauges"]["skill"], 5_380_000)

    def test_faa0_time_limit_gauge_in_summary_md(self) -> None:
        packets = [
            {"ts": "2026-12-26T02:10:00+08:00", "raid_id": "888001", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(raid_id="888001", quest_id="305581", boss_name="Lv325 ルシファー", time_limit_s=540)},
        ]
        rep = build_battle_report(packets, chapter_name="ダーク・ラプチャー・ゼロ")
        self.assertEqual(rep["meta"]["raid_kind"], "faa0")
        md = render_battle_summary_md(rep)
        self.assertIn("终末540s", md)

    def test_tengen_live_advisor_core_rules(self) -> None:
        adv = TengenLiveAdvisor()
        # 1. 40% 光轮活性 5/6 红字预警
        start_post40 = _sample_start_json(
            raid_id="999100",
            quest_id="305491",
            boss_name="Lv325 天元たる六色の理",
            turn=25,
            hp=1_500_000_000,
            hpmax=6_000_000_000,
            omens=["40ヒット"],
        )
        start_post40["boss"]["param"][0]["condition"]["buff"] = [
            {"status": "7637_2_10"},
            {"status": "7696_5"},
        ]
        snap = adv.feed_packet("start", {}, start_post40)
        self.assertEqual(snap["halo_lv"], 10)
        self.assertEqual(snap["halo_activity"], 5)
        self.assertTrue(any("光轮活性 5/6" in w for w in snap["recommendation"]["warnings"]))

        # 2. 40% 进场：按完 0妈3(白眼視 6802_1) 后虽然技能进 CD，但应识别已生效，绝不误报“不在手”
        adv_40 = TengenLiveAdvisor()
        start_40 = _sample_start_json(
            raid_id="999102",
            quest_id="305491",
            boss_name="Lv325 天元たる六色の理",
            turn=18,
            hp=2_400_000_000,
            hpmax=6_000_000_000,
            omens=[],
        )
        start_40["boss"]["param"][0]["condition"]["buff"] = [{"status": "7637_1_6"}]
        start_40["player"]["param"][3]["name"] = "レイ"
        start_40["ability"]["4"] = {
            "pos": 3,
            "list": {"3": [{"ability-id": "220341", "ability-name": "白眼視", "ability-recast": 0, "class": "ico-ability"}]},
        }
        snap_40_before = adv_40.feed_packet("start", {}, start_40)
        self.assertIn("开 0妈3", snap_40_before["recommendation"]["headline"])
        snap_40_after = adv_40.feed_packet(
            "ability",
            {},
            {
                "scenario": [
                    {"cmd": "ability", "name": "白眼視", "pos": 3},
                    {"cmd": "condition", "to": "boss", "pos": 0, "condition": {"buff": [{"status": "7637_1_6"}], "debuff": [{"status": "6802_1"}]}},
                ],
                "status": {
                    "turn": 18,
                    "ability": {"4": {"pos": 3, "list": {"3": [{"ability-id": "220341", "ability-name": "白眼視", "ability-recast": 6, "class": "ico-ability disabled"}]}}},
                },
            },
        )
        self.assertTrue(snap_40_after["hidden_gauges"]["boss_has_hakuganshi"])
        self.assertIn("已生效", snap_40_after["recommendation"]["headline"])
        self.assertFalse(any("白眼视不在手" in w for w in snap_40_after["recommendation"]["warnings"]))

        # 3. 40% 18TA 仅剩 4TA 且外属性龙玉仍在场：
        #    (a) 000 黑翼就绪时提示严禁按 000 黑翼；
        #    (b) 用过黑翼强解后不再弹出禁用黑翼警告；
        #    (c) A 前偷跑提前解试炼且 極光の禍(7674)+極光の帳(3226) 仍在场 → 立刻拉红警报要求全员 Guard
        adv2 = TengenLiveAdvisor()
        start_trial = _sample_start_json(
            raid_id="999101",
            quest_id="305491",
            boss_name="Lv325 天元たる六色の理",
            turn=22,
            hp=2_200_000_000,
            hpmax=6_000_000_000,
            omens=["3回攻撃4回/奥義18回"],
        )
        start_trial["boss"]["param"][0]["condition"]["buff"] = [
            {"status": "7637_1_8"},
            {"status": "7667_1"},
            {"status": "7667_6"},
            {"status": "7674"},
            {"status": "3226"},
            {"status": "3228_4"},
        ]
        start_trial["player"]["param"][0]["condition"]["buff"] = [{"status": "7742_12"}]
        start_trial["summon"] = [{"id": "2040425000", "name": "トリプルゼロ", "recast": 0}]
        snap2 = adv2.feed_packet("start", {}, start_trial)
        self.assertIn("等待龙玉消失", snap2["recommendation"]["headline"])
        self.assertTrue(any("严禁按 000 黑翼" in w for w in snap2["recommendation"]["warnings"]))
        self.assertTrue(any("暗牛1偷跑" in s for s in snap2["recommendation"]["steps"]))

        # 模拟已用过黑翼强解的独立会话，不再提示禁用黑翼
        adv3 = TengenLiveAdvisor()
        adv3.feed_packet("start", {}, start_trial)
        adv3.feed_packet("summon", {}, {"scenario": [{"cmd": "summon", "kind": "summon_2040425000_01_b_attack", "name": "パラダイス・ロスト"}]})
        start_trial_used = json.loads(json.dumps(start_trial))
        start_trial_used["turn"] = 23
        start_trial_used["player"]["param"][0]["condition"]["buff"] = [{"status": "7743_12"}]
        snap3 = adv3.feed_packet("start", {}, start_trial_used)
        self.assertEqual(snap3["hidden_gauges"]["s000_state"], "强解已用")
        self.assertFalse(any("黑翼" in w for w in snap3["recommendation"]["warnings"]))

        # 模拟 A 前偷跑提前解掉真玉试炼但 極光の禍(7674)/極光の帳(3226) 仍未消除
        snap3_pre_clear = adv3.feed_packet(
            "ability",
            {},
            {
                "scenario": [
                    {"cmd": "ability", "name": "三思九丑＋", "pos": 1},
                    {"cmd": "special_skill_interrupt", "pos": 0},
                    {
                        "cmd": "condition",
                        "to": "boss",
                        "pos": 0,
                        "condition": {
                            "buff": [{"status": "7674"}, {"status": "3226"}, {"status": "7637_2_8"}, {"status": "7696_1"}],
                            "debuff": [],
                        },
                    },
                ],
                "status": {"turn": 23},
            },
        )
        self.assertTrue(snap3_pre_clear["hidden_gauges"]["aurora_bane_attack_danger"])
        self.assertIn("Guard", snap3_pre_clear["recommendation"]["headline"])
        self.assertTrue(any("極光の禍" in w for w in snap3_pre_clear["recommendation"]["warnings"]))
        self.assertTrue(any("勿交 0妈3" in s for s in snap3_pre_clear["recommendation"]["steps"]))

        # 4. Boss 伤害致死预测：
        #    (a) 40% 后光轮 Lv1，0妈 3.9w 血面对 ~3.9w 普攻 → 精准拉响红色致死预测；
        #    (b) 真玉试炼进行中仅扣 1w 白字，4w 血（35%）角色完全安全，不再误报绿药预警；
        #    (c) 15% 后 2000w 奥义且 000 黑翼就绪 → 第一优先直接推荐黑翼强解跳过！
        adv_dmg = TengenLiveAdvisor()
        start_halo_low = _sample_start_json(
            raid_id="999103",
            quest_id="305491",
            boss_name="Lv325 天元たる六色の理",
            turn=24,
            hp=1_830_000_000,
            hpmax=6_000_000_000,
            omens=[],
        )
        start_halo_low["formation"] = [0, 1, 2, 3]
        start_halo_low["boss"]["param"][0]["condition"]["buff"] = [{"status": "7637_2_1"}]
        start_halo_low["player"]["param"][3]["name"] = "レイ"
        start_halo_low["player"]["param"][3]["hp"] = 39_000
        start_halo_low["player"]["param"][3]["hpmax"] = 130_840
        snap_lethal = adv_dmg.feed_packet("start", {}, start_halo_low)
        self.assertTrue(any(c["name"] == "レイ" for c in snap_lethal["damage_forecast"]["lethal_chars"]))
        self.assertTrue(any("致死预测" in w and "レイ" in w for w in snap_lethal["recommendation"]["warnings"]))

        adv_safe = TengenLiveAdvisor()
        start_trial_low = json.loads(json.dumps(start_trial))
        start_trial_low["formation"] = [0, 1, 2, 3]
        start_trial_low["player"]["param"][2]["name"] = "オロロジャイア"
        start_trial_low["player"]["param"][2]["hp"] = 40_000
        start_trial_low["player"]["param"][2]["hpmax"] = 113_660
        snap_safe = adv_safe.feed_packet("start", {}, start_trial_low)
        self.assertEqual(snap_safe["damage_forecast"]["max_est_dmg"], 10_000)
        self.assertEqual(snap_safe["damage_forecast"]["lethal_chars"], [])
        self.assertFalse(any("绿药" in w for w in snap_safe["recommendation"]["warnings"]))

        adv_f15 = TengenLiveAdvisor()
        start_f15 = _sample_start_json(
            raid_id="999104",
            quest_id="305491",
            boss_name="Lv325 天元たる六色の理",
            turn=35,
            hp=600_000_000,
            hpmax=6_000_000_000,
            omens=["20,000,000奥義ダメ"],
        )
        start_f15["player"]["param"][0]["condition"]["buff"] = [{"status": "7742_12"}]
        start_f15["summon"] = [{"id": "2040425000", "name": "トリプルゼロ", "recast": 0}]
        snap_f15 = adv_f15.feed_packet("start", {}, start_f15)
        self.assertIn("000 黑翼强解跳过", snap_f15["recommendation"]["headline"])

        # 5. T1 ティコ(2.4w) 绝不误报致死；T1 黄金轴按完部分技能动态过滤；6 路线自动推断 + 6111 TA DOWN 追踪
        adv_open = TengenLiveAdvisor()
        start_t1 = _sample_start_json(
            raid_id="999105",
            quest_id="305491",
            boss_name="Lv325 六竜の「碧」と「金」",
            turn=1,
            hp=6_000_000_000,
            hpmax=6_000_000_000,
            omens=[],
        )
        start_t1["formation"] = [0, 1, 2, 3]
        start_t1["player"]["param"][0]["attr"] = 6
        start_t1["player"]["param"][1]["name"] = "シャトラ"
        start_t1["player"]["param"][2]["name"] = "オロロジャイア"
        start_t1["player"]["param"][3]["name"] = "ティコ"
        start_t1["player"]["param"][3]["hp"] = 24_000
        start_t1["player"]["param"][3]["hpmax"] = 24_000
        start_t1["ability"]["1"] = {
            "pos": 0,
            "list": {
                "1": [{"ability-id": "204202", "ability-name": "アセンダンス・ブルー", "ability-recast": 0, "class": "ico-ability"}],
                "2": [{"ability-id": "8000", "ability-name": "バースト・リフレイン", "ability-recast": 2, "class": "ico-ability disabled"}],
                "3": [{"ability-id": "8001", "ability-name": "ハイチェイサー", "ability-recast": 0, "class": "ico-ability"}],
            },
        }
        snap_t1 = adv_open.feed_packet("start", {}, start_t1)
        self.assertEqual(snap_t1["damage_forecast"]["lethal_chars"], [])
        self.assertEqual(snap_t1["hidden_gauges"]["route_label"], "水土开")
        self.assertIn("T1 黄金轴", snap_t1["recommendation"]["headline"])
        snap_t1_mid = adv_open.feed_packet("ability", {}, {"scenario": [{"cmd": "ability", "name": "アセンダンス・ブルー", "pos": 0}]})
        self.assertIn("T1 黄金轴", snap_t1_mid["recommendation"]["headline"])
        self.assertNotIn("主角1(变身)", snap_t1_mid["recommendation"]["steps"][0])

        # 6. 奥义链式充能 + 3 开局 T2/T3 黄金轴 + T4 水4TA 主3/时龙石兜底
        def _make_zosimos_start(turn: int, boss_name: str, omens: list[str], *, fc: int = 0, mc_s2_cd: int = 0, mc_s3_cd: int = 0, oro_sum_cd: int = 6) -> dict:
            st = _sample_start_json(raid_id="999106", quest_id="305491", boss_name=boss_name, turn=turn, hp=5_800_000_000, hpmax=6_000_000_000, omens=omens)
            st["formation"] = [0, 1, 2, 3]
            st["chain_burst_gauge"] = fc
            st["player"]["param"][0]["attr"] = 6
            st["player"]["param"][0]["recast"] = 30
            st["player"]["param"][1].update({"name": "シャトラ", "hp": 135_000, "hpmax": 149_000, "recast": 100, "condition": {"buff": [{"status": "1074"}], "debuff": []}})
            st["player"]["param"][2].update({"name": "オロロジャイア", "hp": 94_000, "hpmax": 112_000, "recast": 93, "condition": {"buff": [{"status": "1074"}, {"status": "3418"}, {"status": "6417"}], "debuff": []}})
            st["player"]["param"][3].update({"name": "ニーア", "hp": 105_000, "hpmax": 110_000, "recast": 81, "condition": {"buff": [{"status": "1074"}, {"status": "3418"}, {"status": "6417"}], "debuff": []}})
            st["ability"]["1"] = {
                "pos": 0,
                "list": {
                    "2": [{"ability-id": "8000", "ability-name": "バースト・リフレイン", "ability-recast": mc_s2_cd, "class": "ico-ability" if mc_s2_cd == 0 else "ico-ability disabled"}],
                    "3": [{"ability-id": "8001", "ability-name": "ハイチェイサー", "ability-recast": mc_s3_cd, "class": "ico-ability" if mc_s3_cd == 0 else "ico-ability disabled"}],
                },
            }
            st["summon"] = [{"id": "2040429000", "name": "オロロジャイア", "recast": oro_sum_cd}]
            return st

        # (a) 火风 T2：暗牛100%/时龙93%双奥/妮娅81%双奥 + 哈迪斯1074 → 链式推算 5C，省主3直开
        adv_fw = TengenLiveAdvisor()
        snap_fw2 = adv_fw.feed_packet("start", {}, _make_zosimos_start(2, "Lv325 六竜の「朱」と「翠」", ["奥義5回"], mc_s2_cd=1))
        self.assertEqual(snap_fw2["recommendation"]["ougi_mode"], "开奥义")
        self.assertIn("T2 火风黄金轴", snap_fw2["recommendation"]["headline"])
        self.assertEqual(snap_fw2["what_if_on"]["ougis"], 5)

        # (b) 水土 T2：省主3直开5C攒90%FC，如实提示 T2 无降攻天地激震 ~11.5w 时龙会触发渇望复活；T3 满豆 FC=90% → 主2双奥补满100%
        adv_we = TengenLiveAdvisor()
        snap_we2 = adv_we.feed_packet("start", {}, _make_zosimos_start(2, "Lv325 六竜の「碧」と「金」", ["フェイタルチェイン"], mc_s2_cd=1))
        self.assertEqual(snap_we2["recommendation"]["ougi_mode"], "开奥义")
        self.assertIn("T2 水土黄金轴", snap_we2["recommendation"]["headline"])
        self.assertIn("渇望", snap_we2["recommendation"]["headline"])
        self.assertTrue(any(c["name"] == "オロロジャイア" and c["est_dmg"] >= 110_000 for c in snap_we2["damage_forecast"]["lethal_chars"]))

        snap_we3 = adv_we.feed_packet("start", {}, _make_zosimos_start(3, "Lv325 六竜の「碧」と「金」", ["20,000,000ダメージ"], fc=90, mc_s2_cd=0))
        self.assertEqual(snap_we3["recommendation"]["ougi_mode"], "开奥义")
        self.assertIn("T3 黄金轴", snap_we3["recommendation"]["headline"])

        # (c) T4/T5 水4TA 妮娅复活无 6417：有主3优先交主3，且按完主3获得全队 6107 后立刻消警；主3 CD 且时龙石就绪交时龙石
        st_4ta = _make_zosimos_start(4, "Lv325 六竜の「碧」と「金」", ["3回攻撃4回"], fc=100, mc_s3_cd=0, oro_sum_cd=3)
        st_4ta["player"]["param"][3]["condition"]["buff"] = [{"status": "6415_13"}]
        snap_4ta_s3 = adv_we.feed_packet("start", {}, st_4ta)
        self.assertIn("交主3全队2动", snap_4ta_s3["recommendation"]["headline"])
        snap_4ta_after_s3 = adv_we.feed_packet(
            "ability",
            {},
            {
                "scenario": [
                    {"cmd": "ability", "name": "ハイチェイサー", "pos": 0},
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"buff": [{"status": "6107"}], "debuff": []}},
                    {"cmd": "condition", "to": "player", "pos": 1, "condition": {"buff": [{"status": "6107"}], "debuff": []}},
                    {"cmd": "condition", "to": "player", "pos": 2, "condition": {"buff": [{"status": "6107"}], "debuff": []}},
                    {"cmd": "condition", "to": "player", "pos": 3, "condition": {"buff": [{"status": "6107"}, {"status": "6415_13"}], "debuff": []}},
                ],
                "status": {"turn": 4},
            },
        )
        self.assertIn("水4TA：关奥义平 A 白送", snap_4ta_after_s3["recommendation"]["headline"])
        self.assertFalse(any("妮娅当前无" in w for w in snap_4ta_after_s3["recommendation"]["warnings"]))

        st_4ta_oro = _make_zosimos_start(7, "Lv325 六竜の「碧」と「金」", ["3回攻撃4回"], fc=100, mc_s3_cd=4, oro_sum_cd=0)
        st_4ta_oro["player"]["param"][3]["condition"]["buff"] = [{"status": "6415_13"}]
        snap_4ta_oro = adv_we.feed_packet("start", {}, st_4ta_oro)
        self.assertIn("召时龙石主角2动", snap_4ta_oro["recommendation"]["headline"])

        # (d) 切第 2 阶段自动补全 6 路线 + 光5技 6111 TA DOWN 追踪预警
        st_stage2 = _make_zosimos_start(9, "Lv325 六竜の「白」と「黒」", ["3回攻撃4回"], fc=100)
        adv_we.feed_packet("start", {}, st_stage2)
        snap_ta_down = adv_we.feed_packet(
            "attack",
            {},
            {
                "scenario": [
                    {"cmd": "message", "data": {"player": [[{"pos": 2, "status": "6111", "text": "トリプルアタック確率DOWN(累積)"}]]}},
                ],
                "status": {"turn": 10, "special_skill_indicate": [{"interrupt_display_text": ["3回攻撃4回"]}]},
            },
        )
        self.assertEqual(snap_ta_down["hidden_gauges"]["route_label"], "水土→光暗→火风")
        self.assertEqual(snap_ta_down["hidden_gauges"]["ta_down_stacks"].get("オロロジャイア"), 1)
        self.assertTrue(any("TA DOWN(6111)" in w for w in snap_ta_down["recommendation"]["warnings"]))

        # (e) T11 风5奥义全链路验证：召萨列尔实时同步 CA -> 按主角4刷主角2不误报致死 -> 按主角2后仍强提示关0妈1 -> 关0妈1后确认 5/5 奥就绪
        adv_5o = TengenLiveAdvisor()
        st_5o = _make_zosimos_start(11, "Lv325 六竜の「朱」と「翠」", ["奥義5回"], fc=0, mc_s2_cd=3, mc_s3_cd=4)
        st_5o["boss"]["param"][0]["hp"] = 4_333_800_000
        st_5o["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_1_1"}, {"status": "7636_4_3"}, {"status": "7637_1_1"}]
        st_5o["player"]["param"][0].update({"recast": 30, "condition": {"buff": [{"status": "6107"}, {"status": "653210"}], "debuff": []}})
        st_5o["player"]["param"][1].update({"recast": 100, "condition": {"buff": [], "debuff": []}})
        st_5o["player"]["param"][2].update({"hp": 96_000, "recast": 100, "condition": {"buff": [{"status": "7928_4"}], "debuff": []}})
        st_5o["player"]["param"][3].update({"name": "レイ", "hp": 129_000, "hpmax": 129_000, "recast": 50, "condition": {"buff": [], "debuff": []}})
        st_5o["ability"]["1"]["list"]["4"] = [{"ability-id": "8002", "ability-name": "エーテル・ゼノグロシア", "ability-recast": 0, "class": "ico-ability"}]
        st_5o["ability"]["3"] = {"pos": 2, "list": {"3": [{"ability-id": "240711", "ability-name": "ヴィンケレ・カルクルス", "ability-recast": 0, "class": "ico-ability"}]}}
        st_5o["summon"] = [{"id": "2040328000", "name": "サリエル", "recast": 0}]
        snap_5o_0 = adv_5o.feed_packet("start", {}, st_5o)
        self.assertIn("召萨列尔", snap_5o_0["recommendation"]["headline"])
        self.assertTrue(any("务必先关 0妈1" in w for w in snap_5o_0["recommendation"]["warnings"]))

        # 召萨列尔：0妈 CA 50% -> 80% 实时同步
        snap_5o_sar = adv_5o.feed_packet(
            "summon",
            {},
            {
                "scenario": [
                    {"cmd": "summon", "name": "刑死の鎌"},
                    {"cmd": "recast", "to": "player", "pos": 1, "value": 100},
                    {"cmd": "recast", "to": "player", "pos": 2, "value": 100},
                    {"cmd": "recast", "to": "player", "pos": 3, "value": 80},
                ],
                "status": {"turn": 11, "summon": [{"recast": 9}]},
            },
        )
        self.assertEqual(adv_5o.party[3]["ca"], 80)
        self.assertEqual(snap_5o_sar["damage_forecast"]["lethal_chars"], [])

        # 按主角4刷新主角2：绝不误判资源不足或弹出致死红警！
        snap_5o_s4 = adv_5o.feed_packet(
            "ability",
            {},
            {
                "scenario": [{"cmd": "ability", "name": "エーテル・ゼノグロシア", "pos": 0}],
                "status": {
                    "turn": 11,
                    "ability": {
                        "1": {
                            "pos": 0,
                            "list": {
                                "2": [{"ability-id": "8000", "ability-name": "バースト・リフレイン", "ability-recast": 0, "class": "ico-ability"}],
                                "4": [{"ability-id": "8002", "ability-name": "エーテル・ゼノグロシア", "ability-recast": 12, "class": "ico-ability disabled"}],
                            },
                        }
                    },
                },
            },
        )
        self.assertEqual(snap_5o_s4["recommendation"]["ougi_mode"], "开奥义")
        self.assertEqual(snap_5o_s4["damage_forecast"]["lethal_chars"], [])
        self.assertTrue(any("务必先关 0妈1" in w for w in snap_5o_s4["recommendation"]["warnings"]))

        # 按主角2挂上 1540+6410 双奥：依然强提醒关 0妈1，显示主角双奥已挂✓ 且 0妈可达 120%
        snap_5o_s2 = adv_5o.feed_packet(
            "ability",
            {},
            {
                "scenario": [
                    {"cmd": "ability", "name": "バースト・リフレイン", "pos": 0},
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"buff": [{"status": "6107"}, {"status": "1540"}, {"status": "6410"}], "debuff": []}},
                ],
                "status": {
                    "turn": 11,
                    "ability": {"1": {"pos": 0, "list": {"2": [{"ability-id": "8000", "ability-name": "バースト・リフレイン", "ability-recast": 6, "class": "ico-ability disabled"}]}}},
                },
            },
        )
        self.assertIn("主角双奥已挂✓", snap_5o_s2["recommendation"]["headline"])
        self.assertIn("务必先关 0妈1", snap_5o_s2["recommendation"]["headline"])
        self.assertTrue(any("120%" in w and "0妈1" in w for w in snap_5o_s2["recommendation"]["warnings"]))

        # 关掉 0妈1（主角移除 6107）：红警消失，直接确认 5/5 奥就绪！
        snap_5o_unlinked = adv_5o.feed_packet(
            "ability",
            {},
            {
                "scenario": [
                    {"cmd": "ability", "name": "阿頼耶識＋", "pos": 3},
                    {"cmd": "condition", "to": "player", "pos": 0, "condition": {"buff": [{"status": "1540"}, {"status": "6410"}], "debuff": []}},
                ],
                "status": {"turn": 11},
            },
        )
        self.assertIn("5/5 奥已就绪", snap_5o_unlinked["recommendation"]["headline"])
        self.assertFalse(any("5奥义提醒" in w for w in snap_5o_unlinked["recommendation"]["warnings"]))

        # (f) 水土临近切 80%(84.8%) 土Lv1 + 满FC + 暗牛3就绪 → 主动推荐开暗牛3钓鱼连发土FC 清零！
        adv_fc_bait = TengenLiveAdvisor()
        st_fc_bait = _make_zosimos_start(7, "Lv325 六竜の「碧」と「金」", ["フェイタルチェイン"], fc=100, mc_s2_cd=2)
        st_fc_bait["boss"]["param"][0]["hp"] = 5_088_000_000  # 84.8%
        st_fc_bait["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_3_1"}, {"status": "7637_1_1"}]
        st_fc_bait["ability"]["2"] = {"pos": 1, "list": {"3": [{"ability-id": "245921", "ability-name": "猛夢丑", "ability-recast": 0, "class": "ico-ability"}]}}
        snap_fc_bait = adv_fc_bait.feed_packet("start", {}, st_fc_bait)
        self.assertIn("开暗牛3", snap_fc_bait["recommendation"]["headline"])
        self.assertIn("钓鱼下回合连发土FC", snap_fc_bait["recommendation"]["headline"])

        # (g) 血量特动 0 人满奥 + 主角2 CD → 不再误推开奥义；0妈期 2 奥即可触发战术骗 光5技能
        adv_hp0 = TengenLiveAdvisor()
        st_hp0 = _make_zosimos_start(17, "Lv325 六竜の「白」と「黒」", ["200万ダメ15ヒット"], fc=73, mc_s2_cd=3)
        st_hp0["boss"]["param"][0]["hp"] = 2_880_000_000  # 48.0%
        st_hp0["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_5_2"}, {"status": "7637_1_5"}]
        st_hp0["player"]["param"][0]["condition"]["buff"] = [{"status": "6107"}]
        st_hp0["player"]["param"][1]["recast"] = 51
        st_hp0["player"]["param"][2]["recast"] = 47
        st_hp0["player"]["param"][3].update({"name": "レイ", "recast": 100})
        snap_hp0 = adv_hp0.feed_packet("start", {}, st_hp0)
        self.assertEqual(snap_hp0["recommendation"]["ougi_mode"], "关奥义")

        adv_bait2 = TengenLiveAdvisor()
        adv_bait2.y_ougi = 38_000_000
        st_bait2 = _make_zosimos_start(15, "Lv325 六竜の「白」と「黒」", ["20,000,000ダメージ"], fc=50, mc_s2_cd=3)
        st_bait2["boss"]["param"][0]["hp"] = 3_270_000_000  # 54.5%（不跨 50% 血量线）
        st_bait2["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_5_2"}, {"status": "7637_1_5"}]
        st_bait2["player"]["param"][0]["condition"]["buff"] = [{"status": "6107"}]
        st_bait2["player"]["param"][1]["recast"] = 100
        st_bait2["player"]["param"][2]["recast"] = 100
        st_bait2["player"]["param"][3].update({"name": "レイ", "recast": 100})
        snap_bait2 = adv_bait2.feed_packet("start", {}, st_bait2)
        self.assertEqual(snap_bait2["recommendation"]["ougi_mode"], "开奥义")
        self.assertIn("骗出白送 光5技能", snap_bait2["recommendation"]["headline"])

        # (h) 40% 真玉试炼回合末随机 6111 标明来源（非光5技），1层降级为温和提示，≥2层才弹黄警
        adv_t40 = TengenLiveAdvisor()
        st_t40 = _make_zosimos_start(21, "Lv325 天元たる六色の理", ["3回攻撃14回/奥義18回"], fc=60, mc_s2_cd=0)
        st_t40["boss"]["param"][0]["hp"] = 2_319_000_000  # 38.65%
        st_t40["boss"]["param"][0]["condition"]["buff"] = [
            {"status": "7637_1_6"}, {"status": "7667_1"}, {"status": "7667_6"}, {"status": "3228_5"},
        ]
        st_t40["player"]["param"][0]["condition"]["buff"] = [{"status": "6107"}, {"status": "653210"}]
        st_t40["player"]["param"][3].update({"name": "レイ", "recast": 36, "condition": {"buff": [], "debuff": []}})
        adv_t40.feed_packet("start", {}, st_t40)
        snap_t40_1 = adv_t40.feed_packet(
            "attack",
            {},
            {
                "scenario": [
                    {"cmd": "message", "data": {"player": [[{"pos": 2, "status": "6111", "text": "トリプルアタック確率DOWN(累積)"}]]}},
                ],
                "status": {"turn": 22, "special_skill_indicate": [{"interrupt_display_text": ["3回攻撃10回/奥義18回"]}]},
            },
        )
        self.assertEqual(snap_t40_1["hidden_gauges"]["ta_down_sources"].get("オロロジャイア"), ["40%真玉试炼随机弱体"])
        self.assertFalse(any("光5技" in w for w in snap_t40_1["recommendation"]["warnings"]))
        self.assertFalse(any("TA DOWN(6111)" in w for w in snap_t40_1["recommendation"]["warnings"]))
        self.assertTrue(any("40%真玉试炼随机弱体" in t for t in snap_t40_1["recommendation"]["tips"]))

        snap_t40_2 = adv_t40.feed_packet(
            "attack",
            {},
            {
                "scenario": [
                    {"cmd": "message", "data": {"player": [[{"pos": 2, "status": "6111", "text": "トリプルアタック確率DOWN(累積)"}]]}},
                ],
                "status": {"turn": 23, "special_skill_indicate": [{"interrupt_display_text": ["3回攻撃6回/奥義18回"]}]},
            },
        )
        self.assertTrue(any("40%真玉试炼随机弱体" in w and "(-20%)" in w for w in snap_t40_2["recommendation"]["warnings"]))

        # (i) 时龙保留妮娅双奥(3418)进入火风5奥义：主2+牛1+时2(双奥)=5/5 明确提示无需解绑0妈1，不再误把0妈算进6/5
        adv_dbl = TengenLiveAdvisor()
        st_dbl = _make_zosimos_start(15, "Lv325 六竜の「朱」と「翠」", ["奥義5回"], fc=90, mc_s2_cd=0)
        st_dbl["boss"]["param"][0]["hp"] = 3_516_000_000  # 58.6%
        st_dbl["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_1_1"}, {"status": "7636_4_2"}, {"status": "7637_1_5"}]
        st_dbl["player"]["param"][0]["condition"]["buff"] = [{"status": "6107"}, {"status": "653210"}]
        st_dbl["player"]["param"][1]["recast"] = 100
        st_dbl["player"]["param"][2].update({"recast": 100, "condition": {"buff": [{"status": "3418"}, {"status": "7928_4"}], "debuff": []}})
        st_dbl["player"]["param"][3].update({"name": "レイ", "recast": 76, "condition": {"buff": [], "debuff": []}})
        snap_dbl = adv_dbl.feed_packet("start", {}, st_dbl)
        self.assertIn("5/5", snap_dbl["recommendation"]["headline"])
        self.assertIn("无需解绑0妈1", snap_dbl["recommendation"]["headline"])
        self.assertIn("时2(双奥)", snap_dbl["recommendation"]["headline"])
        self.assertNotIn("0妈1(", snap_dbl["recommendation"]["headline"])
        self.assertFalse(any("5奥义提醒" in w for w in snap_dbl["recommendation"]["warnings"]))

        # (j) 15% 锁血 FC 前解后（omen_state == "ended" & fc_gauge == 0）绝不误报 15% 后硬吃 FC 致死红警；26% 未满 FC 提前提醒攒 FC
        adv_f15_fc = TengenLiveAdvisor()
        st_26 = _make_zosimos_start(27, "Lv325 天元たる六色の理", [], fc=83, mc_s2_cd=0)
        st_26["boss"]["param"][0]["hp"] = 1_560_000_000  # 26.0%
        st_26["boss"]["param"][0]["condition"]["buff"] = [{"status": "7637_2_6"}]
        st_26["player"]["param"][0]["condition"]["buff"] = [{"status": "6107"}]
        st_26["player"]["param"][1]["recast"] = 100
        st_26["player"]["param"][2]["recast"] = 100
        st_26["player"]["param"][3].update({"name": "レイ", "recast": 100})
        snap_26 = adv_f15_fc.feed_packet("start", {}, st_26)
        self.assertEqual(snap_26["recommendation"]["ougi_mode"], "开奥义")
        self.assertTrue(any("临近 15% 锁血" in w for w in snap_26["recommendation"]["warnings"]))

        st_15_fc = _make_zosimos_start(29, "Lv325 天元たる六色の理", ["フェイタルチェイン"], fc=100, mc_s2_cd=2)
        st_15_fc["boss"]["param"][0]["hp"] = 900_000_000  # 15.0%
        st_15_fc["boss"]["param"][0]["condition"]["buff"] = [{"status": "7637_2_6"}]
        st_15_fc["player"]["param"][0]["condition"]["buff"] = [{"status": "6107"}]
        st_15_fc["player"]["param"][3].update({"name": "レイ", "recast": 100})
        adv_f15_fc.feed_packet("start", {}, st_15_fc)
        snap_15_after_fc = adv_f15_fc.feed_packet(
            "fc",
            {},
            {
                "scenario": [{"cmd": "special_skill_interrupt", "to": "boss"}],
                "status": {"turn": 29, "fatal_chain": {"chain_burst_gauge": 0}},
            },
        )
        self.assertIn("已解除", snap_15_after_fc["recommendation"]["headline"])
        self.assertEqual(snap_15_after_fc["damage_forecast"]["lethal_chars"], [])

        # (k) T1 暖机包含暗牛3；T3 满豆即使 FC=0% 且 000 白翼羽<12 仍固定推荐开主2双奥开奥义；已挂 1540 关奥义防浪费拦截
        self.assertIn("暗牛3(猛夢丑)", snap_t1["recommendation"]["steps"][0])

        adv_t3_0fc = TengenLiveAdvisor()
        st_t3_0fc = _make_zosimos_start(3, "Lv325 六竜の「白」と「黒」", ["20,000,000ダメージ"], fc=0, mc_s2_cd=0)
        st_t3_0fc["player"]["param"][0]["condition"]["buff"] = [{"status": "7743_6"}, {"status": "653210"}]
        snap_t3_0fc = adv_t3_0fc.feed_packet("start", {}, st_t3_0fc)
        self.assertEqual(snap_t3_0fc["recommendation"]["ougi_mode"], "开奥义")
        self.assertIn("T3 黄金轴", snap_t3_0fc["recommendation"]["headline"])
        self.assertIn("6/12", snap_t3_0fc["recommendation"]["headline"])

        # T4 暗10DB 剩余4DB 时已按主2挂上 1540 且缺 000 羽毛 → 强制提醒固定开奥义防过期浪费
        adv_1540 = TengenLiveAdvisor()
        st_1540 = _make_zosimos_start(4, "Lv325 六竜の「白」と「黒」", ["弱体効果4回"], fc=90, mc_s2_cd=12)
        st_1540["player"]["param"][0]["condition"]["buff"] = [{"status": "1540"}, {"status": "6410"}, {"status": "7743_8"}, {"status": "653210"}]
        snap_1540 = adv_1540.feed_packet("start", {}, st_1540)
        self.assertEqual(snap_1540["recommendation"]["ougi_mode"], "开奥义")
        self.assertTrue(any("奥义焕发(1540)" in w for w in snap_1540["recommendation"]["warnings"]))

        # (l) 光暗段 90% 血量特动 光Lv1 + FC=90% → 不再无谓建议开奥义骗光5技能；满豆2000w 关奥义可选暗牛3稳血线
        adv_ld_hp = TengenLiveAdvisor()
        st_ld_hp = _make_zosimos_start(5, "Lv325 六竜の「白」と「黒」", ["200万ダメ9ヒット"], fc=90, mc_s2_cd=6)
        st_ld_hp["boss"]["param"][0]["hp"] = 5_304_000_000  # 88.4%
        st_ld_hp["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_5_1"}, {"status": "7636_6_1"}, {"status": "7637_1_1"}]
        st_ld_hp["player"]["param"][0]["condition"]["buff"] = [{"status": "7743_12"}, {"status": "653210"}]
        snap_ld_hp = adv_ld_hp.feed_packet("start", {}, st_ld_hp)
        self.assertEqual(snap_ld_hp["recommendation"]["ougi_mode"], "关奥义")

        adv_ct_ch3 = TengenLiveAdvisor()
        st_ct_ch3 = _make_zosimos_start(9, "Lv325 六竜の「朱」と「翠」", ["20,000,000ダメージ"], fc=90, mc_s2_cd=6)
        st_ct_ch3["boss"]["param"][0]["hp"] = 4_794_000_000  # 79.9%
        st_ct_ch3["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_1_1"}, {"status": "7636_4_1"}, {"status": "7637_1_2"}]
        st_ct_ch3["player"]["param"][2]["hp"] = 50_000  # 44% HP
        st_ct_ch3["ability"]["2"] = {"pos": 1, "list": {"3": [{"ability-id": "245921", "ability-name": "猛夢丑", "ability-recast": 0, "class": "ico-ability"}]}}
        snap_ct_ch3 = adv_ct_ch3.feed_packet("start", {}, st_ct_ch3)
        self.assertEqual(snap_ct_ch3["recommendation"]["ougi_mode"], "关奥义")
        self.assertTrue(any("暗牛3(猛夢丑" in s for s in snap_ct_ch3["recommendation"]["steps"]))

        # (m) 激进 000 黑翼：火风 61.5% 临近切60% 风Lv2 无资源 → 主动推荐交 000 黑翼强解清零压进 60%；水土无FC 土Lv3 亦主动推荐黑翼
        adv_blk = TengenLiveAdvisor()
        st_blk = _make_zosimos_start(13, "Lv325 六竜の「朱」と「翠」", ["奥義5回"], fc=100, mc_s2_cd=6)
        st_blk["boss"]["param"][0]["hp"] = 3_690_000_000  # 61.5%
        st_blk["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_4_2"}, {"status": "7637_1_2"}]
        st_blk["player"]["param"][0]["condition"]["buff"] = [{"status": "6107"}, {"status": "7742_12"}, {"status": "653210"}]
        st_blk["player"]["param"][1]["recast"] = 50
        st_blk["player"]["param"][2].update({"recast": 50, "condition": {"buff": [{"status": "7928_4"}], "debuff": []}})
        st_blk["player"]["param"][3].update({"name": "レイ", "recast": 50, "condition": {"buff": [], "debuff": []}})
        st_blk["summon"] = [{"id": "2040425000", "name": "トリプルゼロ", "recast": 0}]
        snap_blk = adv_blk.feed_packet("start", {}, st_blk)
        self.assertIn("000 黑翼强解", snap_blk["recommendation"]["headline"])

        # (n) T2 火风开暗牛3后缺奥义(85/75/75)：优先召萨列尔补满5C，绝不浪费一次性主角4大招
        adv_fw_sar = TengenLiveAdvisor()
        st_fw_sar = _make_zosimos_start(2, "Lv325 六竜の「朱」と「翠」", ["奥義5回"], fc=0, mc_s2_cd=1)
        st_fw_sar["player"]["param"][1]["recast"] = 85
        st_fw_sar["player"]["param"][2]["recast"] = 75
        st_fw_sar["player"]["param"][3]["recast"] = 75
        st_fw_sar["ability"]["1"]["list"]["4"] = [{"ability-id": "8002", "ability-name": "エーテル・ゼノグロシア", "ability-recast": 0, "class": "ico-ability"}]
        st_fw_sar["summon"] = [{"id": "2040328000", "name": "サリエル", "recast": 0}]
        snap_fw_sar = adv_fw_sar.feed_packet("start", {}, st_fw_sar)
        self.assertIn("召萨列尔", snap_fw_sar["recommendation"]["headline"])
        self.assertNotIn("用主角4", snap_fw_sar["recommendation"]["headline"])

        # (o) 即时差值与攻击伤害预估 + 双哈迪斯(ルール・オブ・ディシス＋)续杯提醒 + 路线感知暗牛3留存/真空期预警/后40高光轮保命
        adv_live = TengenLiveAdvisor()
        st_live = _make_zosimos_start(4, "Lv325 六竜の「白」と「黒」", ["20,000,000ダメージ"], fc=100, mc_s2_cd=10)
        st_live["boss"]["param"][0]["hp"] = 5_400_000_000  # 90.0%
        st_live["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_5_1"}, {"status": "7636_6_1"}, {"status": "7637_1_1"}]
        st_live["player"]["param"][1]["recast"] = 12  # 暗牛刚被拉出奥义
        st_live["player"]["param"][2]["recast"] = 100  # 时龙满奥义用于校验开奥义预估伤害
        for p in st_live["player"]["param"]:
            p["condition"]["buff"] = [b for b in p["condition"]["buff"] if b.get("status") != "1074"]
        st_live["ability"]["2"] = {"pos": 1, "list": {"3": [{"ability-id": "245921", "ability-name": "猛夢丑", "ability-recast": 0, "class": "ico-ability"}]}}
        st_live["summon"] = [{"id": "2040090000", "name": "ハデス", "recast": 4}]
        st_live["supporter"] = {"id": "2040090000", "name": "ハデス", "recast": 0}
        snap_live = adv_live.feed_packet("start", {}, st_live)
        hg_live = snap_live["hidden_gauges"]
        self.assertEqual(hg_live["ougi_rem"], 50_000_000)
        self.assertEqual(hg_live["skill_rem"], 50_000_000)
        self.assertGreaterEqual(snap_live["what_if_off"]["est_skill_dmg"], 60_000_000)
        self.assertGreater(snap_live["what_if_on"]["est_ougi_dmg"], 0)
        # 光暗满豆血量健康时应提示留存暗牛3，而非无脑交掉
        self.assertTrue(any("暗牛3留存" in t for t in snap_live["recommendation"]["tips"]))
        # 无 1074 且友召哈迪斯就绪 → 轻量提醒 友召哈迪斯(ルール・オブ・ディシス＋)
        self.assertTrue(any("友召哈迪斯(ルール・オブ・ディシス＋)" in t and "T6卡96%" in t for t in snap_live["recommendation"]["tips"]))

        # 暗牛3 CD 真空期硬吃土FC → 明确黄色真空期 Guard 预警
        adv_vac = TengenLiveAdvisor()
        st_vac = _make_zosimos_start(16, "Lv325 六竜の「碧」と「金」", ["フェイタルチェイン"], fc=0, mc_s2_cd=6)
        st_vac["boss"]["param"][0]["hp"] = 2_724_000_000  # 45.4%
        st_vac["boss"]["param"][0]["condition"]["buff"] = [{"status": "7636_3_2"}, {"status": "7636_2_1"}, {"status": "7637_1_3"}]
        st_vac["ability"]["2"] = {"pos": 1, "list": {"3": [{"ability-id": "245921", "ability-name": "猛夢丑", "ability-recast": 4, "class": "ico-ability"}]}}
        snap_vac = adv_vac.feed_packet("start", {}, st_vac)
        self.assertTrue(any("暗牛3(猛夢丑) CD:4 真空期" in w for w in snap_vac["recommendation"]["warnings"]))

        # 40%~15% 高光轮(Lv6) 且时龙残血 + 暗牛3就绪 + 活性<5 → 主动推荐暗牛3保后排0伤
        adv_p40_ch3 = TengenLiveAdvisor()
        st_p40_ch3 = _make_zosimos_start(26, "Lv325 天元たる六色の理", ["40ヒット"], fc=50, mc_s2_cd=6)
        st_p40_ch3["boss"]["param"][0]["hp"] = 1_700_000_000  # 28.3%
        st_p40_ch3["boss"]["param"][0]["condition"]["buff"] = [{"status": "7637_2_6"}, {"status": "7696_2"}]
        st_p40_ch3["player"]["param"][2]["hp"] = 48_000
        st_p40_ch3["ability"]["2"] = {"pos": 1, "list": {"3": [{"ability-id": "245921", "ability-name": "猛夢丑", "ability-recast": 0, "class": "ico-ability"}]}}
        snap_p40_ch3 = adv_p40_ch3.feed_packet("start", {}, st_p40_ch3)
        self.assertTrue(any("暗牛3(猛夢丑" in s for s in snap_p40_ch3["recommendation"]["steps"]))


class TestBattleRecorderModuleAndUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root_dir = Path(self._tmp.name)
        self.cfg = ConfigStore(self.root_dir / "config.json")
        self.log = LogBus(console=False)
        self.sess = GbfSession(self.cfg, self.log)
        self.net = NetworkBus(self.sess, self.log)
        self.captcha = CaptchaGuard(self.cfg, self.log)
        self.nav = Navigator(self.sess, self.cfg, self.log, self.net, is_blocked=lambda: self.captcha.is_active)
        self.tracker = BattleTracker(self.net)
        self.reloads: list[tuple[str | None, int, str]] = []
        self.nav.reload = lambda *, expected_hash=None, delay_ms=0, reason="": self.reloads.append((expected_hash, delay_ms, reason))  # type: ignore[method-assign]

        self.rec = BattleRecorderModule(
            self.root_dir / "battle_records",
            self.root_dir / "deck_cache.json",
            self.sess,
            self.net,
            self.nav,
            self.cfg,
            self.log,
            self.captcha,
            self.tracker,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_filters_non_target_and_auto_reloads_only_after_flush_on_tengen(self) -> None:
        self.cfg.set("br_enabled", True)
        self.cfg.set("br_auto_reload_after_attack", True)

        # 1. 非目标 Boss（大巴）不创建任何录制目录且不刷新
        self.sess.update_location(hash_str="#raid_multi/111111")
        self.rec._on_api_json(ApiJsonEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            path="/rest/multiraid/start.json",
            request_data=None,
            response_data=_sample_start_json(raid_id="111111", quest_id="303141", boss_name="Lv150 プロトバハムート"),
        ))
        self.assertEqual(self.rec.list_records(), [])
        self.assertEqual(self.reloads, [])

        # 2. 命中天元 → start 落盘；A 出去先落盘 flush 再触发自动 F5
        self.sess.update_location(hash_str="#raid_multi/777001")
        start_payload = _sample_start_json(raid_id="777001", quest_id="305491", boss_name="Lv325 天元たる六色の理")
        self.rec._on_api_json(ApiJsonEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            path="/rest/multiraid/start.json",
            request_data=None,
            response_data=start_payload,
        ))
        atk_payload = {
            "scenario": [{"cmd": "special", "num": 0, "list": [{"damage": [{"value": 25_000_000}]}]}],
            "status": {"turn": 2},
        }
        self.rec._on_api_json(ApiJsonEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/multiraid/normal_attack_result.json",
            path="/rest/multiraid/normal_attack_result.json",
            request_data=json.dumps({"raid_id": "777001"}),
            response_data=atk_payload,
        ))
        # 验证触发 F5 前 raw_packets.jsonl 已实际落盘 2 条包
        recs = self.rec.list_records()
        self.assertEqual(len(recs), 1)
        jsonl_lines = (Path(recs[0]["dir"]) / "raw_packets.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(jsonl_lines), 2)

        atk_ev = BattleActionEvent(
            url="https://game.granbluefantasy.jp/rest/multiraid/normal_attack_result.json",
            kind="attack",
            has_win=False,
            is_last_raid=False,
            scenario=atk_payload["scenario"],
            raw=atk_payload,
            raid_id="777001",
        )
        self.rec._on_battle_action(atk_ev)  # noqa: SLF001
        self.assertEqual(len(self.reloads), 1)
        self.assertEqual(self.reloads[0][0], "#raid_multi/777001")
        self.assertTrue(atk_ev.claimed)

        # 3. 验证码激活期间绝不自动 F5
        self.rec._last_reload_at = 0.0  # noqa: SLF001
        self.captcha.update(url="https://game.granbluefantasy.jp/#raid_multi/777001", hash_str="#raid_multi/777001", captcha_visible=True, owner="SuperKey")
        atk_ev2 = BattleActionEvent(url="u", kind="attack", has_win=False, is_last_raid=False, scenario=[], raw={}, raid_id="777001")
        self.rec._on_battle_action(atk_ev2)  # noqa: SLF001
        self.assertEqual(len(self.reloads), 1)
        self.captcha.update(url="https://game.granbluefantasy.jp/#raid_multi/777001", hash_str="#raid_multi/777001", captcha_visible=False, owner="SuperKey")

        # 4. WIN 事件绝不自动 F5，且支持同步导出与轴原理保存重算
        win_ev = BattleActionEvent(url="u", kind="attack", has_win=True, is_last_raid=True, scenario=[{"cmd": "win", "is_last_raid": 1}], raw={}, raid_id="777001")
        self.rec._on_battle_action(win_ev)  # noqa: SLF001
        self.assertEqual(len(self.reloads), 1)

        rep = self.rec.save_notes_and_reanalyze(recs[0]["dir"], "自发Solo前40%，40后发码收尾")
        self.assertEqual(rep["strategy_notes"], "自发Solo前40%，40后发码收尾")
        md_content = (Path(recs[0]["dir"]) / "battle_summary.md").read_text(encoding="utf-8")
        self.assertIn("自发Solo前40%，40后发码收尾", md_content)

    def test_auto_finalize_on_retreat_leave_resume_and_archive_management(self) -> None:
        self.cfg.set("br_enabled", True)
        self.sess.update_location(hash_str="#raid_multi/777020")
        start_we = _sample_start_json(
            raid_id="777020",
            quest_id="305491",
            boss_name="Lv325 六竜の「碧」と「金」",
        )
        self.rec._on_api_json(ApiJsonEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            path="/rest/multiraid/start.json",
            request_data=None,
            response_data=start_we,
        ))
        # 中途撤退返回大厅（hash 离开战斗页）→ 自动后台封口并生成 battle_report.json / battle_summary.md / advisor_backtest.md
        self.sess.update_location(hash_str="#quest/index")
        rdir = Path(self.rec.list_records(auto_backfill=False)[0]["dir"])
        import time as _t
        for _ in range(40):
            if (rdir / "battle_report.json").exists() and (rdir / "advisor_backtest.md").exists():
                break
            _t.sleep(0.05)
        self.assertTrue((rdir / "battle_report.json").exists())
        self.assertTrue((rdir / "battle_summary.md").exists())
        self.assertTrue((rdir / "advisor_backtest.md").exists())

        recs = self.rec.list_records(auto_backfill=False)
        self.assertEqual(recs[0]["result"], "retreat")
        self.assertEqual(recs[0]["opening_pair"], "水土")
        self.assertEqual(recs[0]["route"], "水土")

        # 若玩家只是切出去看一眼又重新进回同一场 raid_id → 无缝恢复录制
        self.sess.update_location(hash_str="#raid_multi/777020")
        self.rec._on_api_json(ApiJsonEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            path="/rest/multiraid/start.json",
            request_data=None,
            response_data=start_we,
        ))
        self.assertTrue(self.rec.get_live_status()["recording"])

        # 支持打短标签与安全删除归档
        self.rec.set_record_label(rdir, "水土新轴测试")
        self.assertEqual(self.rec.list_records(auto_backfill=False)[0]["label"], "水土新轴测试")
        self.assertTrue(self.rec.delete_record(rdir))
        self.assertEqual(self.rec.list_records(auto_backfill=False), [])

    def test_battle_record_panel_ui_smoke(self) -> None:
        from ui.battle_record_panel import BattleRecordPanel

        self.cfg.set("br_enabled", True)
        self.sess.update_location(hash_str="#raid_multi/777009")
        self.rec._on_api_json(ApiJsonEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            path="/rest/multiraid/start.json",
            request_data=None,
            response_data=_sample_start_json(raid_id="777009", quest_id="305491"),
        ))
        self.rec.finalize_active("777009")

        root = tk.Tk()
        root.withdraw()
        try:
            panel = BattleRecordPanel(root, self.rec, self.cfg)
            panel.pack(fill="both", expand=True)
            root.update_idletasks()
            self.assertEqual(len(panel._records), 1)  # noqa: SLF001
            self.assertIsNotNone(self.rec.get_live_advice())
            bt, bt_md = self.rec.backtest_record(panel._selected_dir)  # noqa: SLF001
            self.assertGreaterEqual(bt["turns_count"], 1)
            self.assertTrue(bt_md.exists())
            panel.notes_text.delete("1.0", "end")
            panel.notes_text.insert("1.0", "面板保存的轴原理说明")
            panel._on_save_notes()  # noqa: SLF001
            saved_md = (Path(panel._selected_dir) / "battle_summary.md").read_text(encoding="utf-8")  # noqa: SLF001
            self.assertIn("面板保存的轴原理说明", saved_md)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
