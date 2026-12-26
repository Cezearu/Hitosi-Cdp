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
    parse_scenario_packet,
    render_battle_summary_md,
    should_record_raid,
)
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
        "fatal_chain": 40,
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
        self.assertEqual(classify_tengen_omen("トリプルアタックを4回発動")["category"], "ougi")
        self.assertEqual(classify_tengen_omen("アビリティを5回使用")["category"], "ougi")
        self.assertEqual(classify_tengen_omen("奥義を5回発動")["category"], "skill")
        self.assertEqual(classify_tengen_omen("フェイタルチェインを発動")["category"], "skill")
        self.assertEqual(classify_tengen_omen("弱体効果を10回付与")["category"], "skill")
        self.assertEqual(classify_tengen_omen("200万以上のダメージを9回")["category"], "hp")
        self.assertEqual(classify_tengen_omen("2000万ダメージを与える")["category"], "ct")
        self.assertEqual(classify_tengen_omen("トリプルアタックを18回発動")["category"], "trial40")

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
        2. YunCiaT 模型（扣除 5000w + 上限 9000w）准确预测第 3 回合连发 5 技能，而朴素归零模型漏报；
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
                        {"cmd": "damage", "to": "boss", "list": [{"value": 10_000_000}, {"value": 10_000_000}, {"value": 3_000_000, "color": 6}]},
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

    def test_faa0_time_limit_gauge_in_summary_md(self) -> None:
        packets = [
            {"ts": "2026-12-26T02:10:00+08:00", "raid_id": "888001", "kind": "start", "path": "/rest/multiraid/start.json", "request": {}, "response": _sample_start_json(raid_id="888001", quest_id="305581", boss_name="Lv325 ルシファー", time_limit_s=540)},
        ]
        rep = build_battle_report(packets, chapter_name="ダーク・ラプチャー・ゼロ")
        self.assertEqual(rep["meta"]["raid_kind"], "faa0")
        md = render_battle_summary_md(rep)
        self.assertIn("终末540s", md)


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
            panel.notes_text.delete("1.0", "end")
            panel.notes_text.insert("1.0", "面板保存的轴原理说明")
            panel._on_save_notes()  # noqa: SLF001
            saved_md = (Path(panel._selected_dir) / "battle_summary.md").read_text(encoding="utf-8")  # noqa: SLF001
            self.assertIn("面板保存的轴原理说明", saved_md)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
