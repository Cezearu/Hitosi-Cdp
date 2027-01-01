"""天元 Phase 3 执行器单元测试（练习房建房状态机、正式自发入口、安全红线与拟人 CDP 模拟执行）。"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path
from typing import Any

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from modules.tengen_auto import (
    TengenAutoModule,
    build_deck_fingerprint,
    choose_guard_clicks,
    classify_battle_popup,
    compare_deck_anchor,
    decide_daily_host_step,
    decide_practice_room_step,
    pick_250_hades_supporter,
)


def _box(x: float = 100.0, y: float = 200.0, w: float = 80.0, h: float = 40.0, cls: str = "", text: str = "") -> dict[str, Any]:
    return {"x": x, "y": y, "w": w, "h": h, "inView": True, "hitSelf": True, "cls": cls, "text": text}


class TestTengenAutoPureLogic(unittest.TestCase):
    def test_pick_250_hades_rejects_230_and_non_hades(self) -> None:
        sups = [
            {"userId": "1", "attribute": "6", "evolution": "6", "supMax": "0", "text": "Rank 350 Lv 230 ハデス", "box": _box()},
            {"userId": "2", "attribute": "16", "evolution": "6", "supMax": "1", "text": "Rank 425 Lv 250 バハムート", "box": _box()},
            {"userId": "3", "attribute": "6", "evolution": "6", "supMax": "0", "text": "Rank 425 Lv 220 ハデス", "box": _box()},
            {"userId": "4", "attribute": "6", "evolution": "6", "supMax": "1", "text": "Rank 425 +99 Lv 250 ハデス スキル「闇」", "box": _box()},
        ]
        picked = pick_250_hades_supporter(sups)
        self.assertIsNotNone(picked)
        self.assertEqual(picked["userId"], "4")

        # 全列表无 250 哈迪斯必须返回 None（严禁降级选 230/220）
        self.assertIsNone(pick_250_hades_supporter(sups[:3]))

        # 若上方 250 哈迪斯在视口外而下方已有视口内可点击的 250 哈迪斯，优先选可直点项；若全在视口外则仍返回供自动翻页
        off_box = {"x": 80.0, "y": 1565.0, "w": 420.0, "h": 110.0, "inView": False, "hitSelf": False}
        on_box = {"x": 80.0, "y": 520.0, "w": 420.0, "h": 110.0, "inView": True, "hitSelf": True}
        mixed = [
            {"userId": "10", "attribute": "6", "evolution": "6", "supMax": "1", "text": "Rank 425 Lv 250 ハデス", "box": off_box},
            {"userId": "11", "attribute": "6", "evolution": "6", "supMax": "1", "text": "Rank 425 Lv 250 ハデス", "box": on_box},
        ]
        self.assertEqual(pick_250_hades_supporter(mixed)["userId"], "11")
        self.assertEqual(pick_250_hades_supporter(mixed[:1])["userId"], "10")

    def test_practice_room_entry_enforces_all_required_fields(self) -> None:
        # 1. 从主页跳共斗
        step = decide_practice_room_step({"hash": "#mypage", "popups": []})
        self.assertEqual(step["op"], "navigate")
        self.assertEqual(step["hash"], "#coopraid")

        # 2. 共斗页先关历史解散弹窗，再切マルチバトル，再点建房
        step = decide_practice_room_step({
            "hash": "#coopraid",
            "popups": [{"rootCls": "pop-usual pop-notice pop-show", "okBtn": _box()}],
        })
        self.assertEqual(step["op"], "click")
        self.assertIn("解散", step["reason"])

        step = decide_practice_room_step({
            "hash": "#coopraid",
            "popups": [],
            "coop": {
                "lobbyTab": _box(cls="btn-tabs btn-lobby"),
                "createRoomBtn": _box(cls="btn-create-room"),
            },
        })
        self.assertEqual(step["op"], "click")
        self.assertIn("マルチバトル", step["reason"])

        # 3. 建房表单逐项强校验：HL -> 不可连车 -> 6人 -> 属性重复あり -> 取消募集列表 -> 勾TrialMode -> 提交
        base_entry = {
            "levelHigh": _box(cls="btn-room-level high"),
            "selContinue": {"exists": True, "value": "5"},
            "selNumber": {"exists": True, "value": "0"},
            "selAttr": {"exists": True, "value": "1"},
            "postWanted": _box(cls="btn-post-wanted checked"),
            "postGuild": _box(cls="btn-post-guild checked"),
            "trialCheckbox": _box(cls="btn-checkbox-trial-mode"),
            "entryBtn": _box(cls="btn-entry-room"),
        }
        s1 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual(s1["op"], "click")
        self.assertIn("HL", s1["reason"])

        base_entry["levelHigh"] = _box(cls="btn-room-level high active")
        s2 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual((s2["op"], s2["selector"], s2["value"]), ("set_select", "select.frm-list-select-continue", "0"))

        base_entry["selContinue"] = {"exists": True, "value": "0"}
        s3 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual((s3["op"], s3["selector"], s3["value"]), ("set_select", "select.frm-list-select-number", "2"))

        base_entry["selNumber"] = {"exists": True, "value": "2"}
        s4 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual((s4["op"], s4["selector"], s4["value"]), ("set_select", "select.frm-list-select-specified-attribute", "0"))

        base_entry["selAttr"] = {"exists": True, "value": "0"}
        s5 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual(s5["op"], "click")
        self.assertIn("募集リスト", s5["reason"])

        base_entry["postWanted"] = _box(cls="btn-post-wanted")
        s6 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual(s6["op"], "click")
        self.assertIn("骑空团", s6["reason"])

        base_entry["postGuild"] = _box(cls="btn-post-guild")
        s7 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual(s7["op"], "click")
        self.assertIn("Trial Mode", s7["reason"])

        base_entry["trialCheckbox"] = _box(cls="btn-checkbox-trial-mode checked")
        s8 = decide_practice_room_step({"hash": "#lobby/room/entry", "popups": [], "roomEntry": dict(base_entry)})
        self.assertEqual(s8["op"], "click")
        self.assertIn("募集する", s8["reason"])

        # Trial 确认弹窗
        s9 = decide_practice_room_step({
            "hash": "#lobby/room/entry",
            "popups": [{"rootCls": "pop-usual pop-trial-mode-confirm pop-show", "header": "トライアルモード", "okBtn": _box()}],
            "roomEntry": base_entry,
        })
        self.assertEqual(s9["op"], "click")
        self.assertIn("Trial Mode", s9["reason"])

    def test_supporter_gate_pauses_on_missing_250_hades_or_deck_mismatch(self) -> None:
        # 无 250 哈迪斯 -> 立刻报停
        s_no = decide_practice_room_step({
            "hash": "#quest/supporter_lobby/305491/1/99/0/63226792/21002",
            "popups": [],
            "supporter": {
                "friendTab": _box(cls="btn-tabs active", text="フレンド・他"),
                "darkTab": _box(cls="icon-supporter-type-6 btn-type selected"),
                "supporters": [{"userId": "1", "attribute": "6", "evolution": "6", "supMax": "0", "text": "Lv 230 ハデス", "box": _box()}],
                "okStartBtn": None,
            },
        })
        self.assertEqual(s_no["op"], "pause")
        self.assertEqual(s_no["code"], "NO_250_HADES")

        # 编成编号与锚定不符 -> 立刻报停
        s_deck = decide_practice_room_step(
            {
                "hash": "#quest/supporter_lobby/305491/1/99/0/63226792/21002",
                "popups": [],
                "supporter": {
                    "okStartBtn": _box(cls="btn-usual-ok se-quest-start"),
                    "activeDeck": {"deckId": "213", "deckName": "暗书极法"},
                    "selectedSupText": "",
                },
            },
            anchor_deck_id="214",
        )
        self.assertEqual(s_deck["op"], "pause")
        self.assertEqual(s_deck["code"], "ANCHOR_DECK_MISMATCH")

        # 编成一致 -> 放行确认
        s_ok = decide_practice_room_step(
            {
                "hash": "#quest/supporter_lobby/305491/1/99/0/63226792/21002",
                "popups": [],
                "supporter": {
                    "okStartBtn": _box(cls="btn-usual-ok se-quest-start"),
                    "activeDeck": {"deckId": "214", "deckName": "水兽王极法"},
                    "selectedSupText": "",
                },
            },
            anchor_deck_id="214",
        )
        self.assertEqual(s_ok["op"], "click")

    def test_daily_host_flow_and_auto_supporter_guard(self) -> None:
        s1 = decide_daily_host_step({
            "hash": "#quest/multi/0",
            "popups": [{"offerBtn": _box(text="捧げる")}],
        })
        self.assertEqual(s1["op"], "click")
        self.assertIn("捧げる", s1["reason"])

        # 自发页若自动选召选了巴哈姆特而非 250 哈迪斯 -> 退回列表重选
        s2 = decide_daily_host_step(
            {
                "hash": "#quest/supporter/305491/1/0/549",
                "popups": [],
                "supporter": {
                    "okStartBtn": _box(),
                    "cancelDeckBtn": _box(),
                    "selectedSupText": "Lv 250 バハムート",
                    "activeDeck": {"deckId": "214", "deckName": "水兽王极法"},
                },
            },
            anchor_deck_id="214",
        )
        self.assertEqual(s2["op"], "click")
        self.assertIn("退回", s2["reason"])

    def test_guard_click_planner_prevents_toggle_inversion(self) -> None:
        # 常规全关（0妈 pos3 disabled）-> 长按 pos0
        g_none = [
            {"slot": 0, "disabled": False, "displayOn": False, "box": _box(x=76)},
            {"slot": 1, "disabled": False, "displayOn": False, "box": _box(x=157)},
            {"slot": 2, "disabled": False, "displayOn": False, "box": _box(x=238)},
            {"slot": 3, "disabled": True, "displayOn": False, "box": _box(x=319)},
        ]
        self.assertEqual(choose_guard_clicks("all", [0, 1, 2], g_none), [("long", 0)])

        # 若 pos0 已处于 Guard ON 而 pos1/pos2 未亮 -> 绝不长按 pos0（防反向全关），改长按 pos1！
        g_pos0_on = [
            {"slot": 0, "disabled": False, "displayOn": True, "box": _box(x=76)},
            {"slot": 1, "disabled": False, "displayOn": False, "box": _box(x=157)},
            {"slot": 2, "disabled": False, "displayOn": False, "box": _box(x=238)},
            {"slot": 3, "disabled": True, "displayOn": False, "box": _box(x=319)},
        ]
        self.assertEqual(choose_guard_clicks("all", [0, 1, 2], g_pos0_on), [("long", 1)])

        # 全部可防御槽位已亮 -> 幂等跳过
        g_all_on = [
            {"slot": 0, "disabled": False, "displayOn": True, "box": _box(x=76)},
            {"slot": 1, "disabled": False, "displayOn": True, "box": _box(x=157)},
            {"slot": 2, "disabled": False, "displayOn": True, "box": _box(x=238)},
            {"slot": 3, "disabled": True, "displayOn": False, "box": _box(x=319)},
        ]
        self.assertEqual(choose_guard_clicks("all", [0, 1, 2], g_all_on), [])

        # 单人 Guard 跳过 disabled 与已亮槽位
        self.assertEqual(choose_guard_clicks("single", [2, 3], g_none), [("short", 2)])

    def test_deck_fingerprint_catches_missing_000_summon(self) -> None:
        fp = build_deck_fingerprint({
            "npcs": [{"name": "シャトラ"}, {"name": "オロロジャイア"}, {"name": "レイ"}],
            "summons": [
                {"slot": "main", "master_id": "2040090000"},
                {"slot": "sub1", "master_id": "2040425000"},
                {"slot": "sub2", "master_id": "2040056000"},
                {"slot": "sub_aura1", "master_id": "2040418000"},
                {"slot": "sub_aura2", "master_id": "2040065000"},
            ],
        })
        # 纯加护位 sub_aura1/2 绝不混入战内校验召唤集
        self.assertEqual(fp["summons"], ["2040056000", "2040090000", "2040425000"])
        self.assertEqual(fp["sub_aura_summons"], ["2040065000", "2040418000"])

        # 战内 start.json 仅返回主召+常规副召，不含 sub_aura1/2，必须校验通过
        ok_pass, err_pass = compare_deck_anchor(
            "214",
            fp,
            live_summon_ids=["2040090000", "2040425000", "2040056000"],
            is_dark_zosimos=True,
        )
        self.assertTrue(ok_pass, err_pass)

        ok, err = compare_deck_anchor(
            "214",
            fp,
            live_summon_ids=["2040090000", "2040056000"],  # 缺少 000 (2040425000)
            is_dark_zosimos=True,
        )
        self.assertFalse(ok)
        self.assertIn("2040425000", err)

    def test_supporter_cancel_circuit_breaker_and_verified_pick(self) -> None:
        # 1. 刚刚点击过已校验的 Lv250 ハデス，弹层仅显示「ハデス」无「250」字样 -> 放行不取消
        s_ok = decide_practice_room_step(
            {
                "hash": "#quest/supporter_lobby/305491/1/99/0/63227212/21002",
                "popups": [],
                "supporter": {
                    "okStartBtn": _box(),
                    "cancelDeckBtn": _box(),
                    "selectedSupText": "ハデス",
                    "activeDeck": {"deckId": "214", "deckName": "水兽王极法"},
                },
            },
            anchor_deck_id="214",
            picked_verified_hades=True,
        )
        self.assertEqual(s_ok["op"], "click")
        self.assertIn("确认编成", s_ok["reason"])

        # 2. 若多次取消仍不匹配 -> 熔断暂停，防止无限点取消死循环
        s_break = decide_practice_room_step(
            {
                "hash": "#quest/supporter_lobby/305491/1/99/0/63227212/21002",
                "popups": [],
                "supporter": {
                    "okStartBtn": _box(),
                    "cancelDeckBtn": _box(),
                    "selectedSupText": "Lv 250 バハムート",
                    "activeDeck": {"deckId": "214", "deckName": "水兽王极法"},
                },
            },
            anchor_deck_id="214",
            cancel_count=2,
        )
        self.assertEqual(s_break["op"], "pause")
        self.assertEqual(s_break["code"], "NO_250_HADES")
        self.assertIn("死循环", s_break["reason"])

    def test_popup_classifier_prioritizes_captcha_and_continue_redline(self) -> None:
        kind, _ = classify_battle_popup([
            {"header": "バトルに勝利！", "body": "", "rootCls": ""},
            {"header": "コンティニュー", "body": "エリクシールを使用して再戦しますか？", "rootCls": ""},
        ])
        self.assertEqual(kind, "continue_redline")

        kind2, _ = classify_battle_popup([
            {"header": "コンティニュー", "body": "", "rootCls": ""},
            {"header": "画像認証", "body": "認証文字", "rootCls": ""},
        ])
        self.assertEqual(kind2, "captcha")


class _FakeClient:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def send(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.events.append((method, dict(params or {})))


class _FakeSession:
    def __init__(self, dom_sequence: list[dict[str, Any]]) -> None:
        self.connected = True
        self.current_hash = "#raid_multi/47693353891"
        self.origin = "https://game.granbluefantasy.jp"
        self.client = _FakeClient()
        self._seq = list(dom_sequence)
        self._idx = 0

    def ensure_connected(self) -> _FakeClient:
        return self.client

    def eval_json(self, expression: str, timeout: float = 4.0) -> dict[str, Any]:
        if self._idx < len(self._seq):
            val = self._seq[self._idx]
            self._idx += 1
            return val
        return self._seq[-1] if self._seq else {}


class _FakeConfig:
    def __init__(self) -> None:
        self._d: dict[str, Any] = {
            "tengen_anchor_deck_id": "",
            "tengen_anchor_deck_name": "",
            "tengen_anchor_signature": {},
            "tengen_auto_backup_40": False,
            "tengen_auto_fast_queue": True,
            "tengen_auto_notify_pause": False,
        }

    def get(self, k: str, default: Any = None) -> Any:
        return self._d.get(k, default)

    def set(self, k: str, v: Any) -> None:
        self._d[k] = v


class _DummyLogger:
    def info(self, *_a: Any) -> None: ...
    def warn(self, *_a: Any) -> None: ...
    def error(self, *_a: Any) -> None: ...
    def debug(self, *_a: Any) -> None: ...


class _DummyNetwork:
    def subscribe_battle_action(self, _fn: Any) -> None: ...


class _DummyNavigator:
    def __init__(self) -> None:
        self.is_navigating = False
        self.reloads: list[dict[str, Any]] = []
    def reload(self, **kw: Any) -> None:
        self.reloads.append(kw)
    def jump_now(self, *_a: Any, **_kw: Any) -> bool: return True


class _DummyCaptcha:
    is_active = False
    notifier = None


class _DummyRecorder:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, Any] = {}
        self._current_raid_id = "47693353891"
        self.auto_reload_after_attack = True
    def subscribe_advice_updated(self, _fn: Any) -> None: ...
    def get_live_advice(self) -> dict[str, Any] | None: return None
    def get_active_raid_id(self) -> str: return self._current_raid_id


class TestTengenAutoMockExecution(unittest.TestCase):
    def _make_mod(self, dom_seq: list[dict[str, Any]]) -> tuple[TengenAutoModule, _FakeSession]:
        sess = _FakeSession(dom_seq)
        mod = TengenAutoModule(
            sess,  # type: ignore[arg-type]
            _DummyNetwork(),  # type: ignore[arg-type]
            _DummyNavigator(),  # type: ignore[arg-type]
            _DummyRecorder(),  # type: ignore[arg-type]
            _FakeConfig(),  # type: ignore[arg-type]
            _DummyLogger(),  # type: ignore[arg-type]
            _DummyCaptcha(),  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]
        )
        mod._mode = "battle_auto"
        mod._run_gen = 1
        return mod, sess

    def test_blue_potion_clicks_btn_usual_use_and_never_elixir(self) -> None:
        dom_initial = {"openCharSlot": None, "summons": [], "potionBtn": _box(x=200, y=660)}
        dom_item_list = {
            "popups": [{
                "rootCls": "pop-usual pop-raid-item pop-show",
                "largePotBtn": _box(x=260, y=200, text="オールポーション 所持数 3"),
            }]
        }
        dom_confirm = {
            "popups": [{
                "rootCls": "pop-usual pop-raid-item pop-show",
                "body": "オールポーションを使用します 所持数 3→2",
                "hasLargePrompt": True,
                "useBtn": _box(x=380, y=580),
            }]
        }
        mod, sess = self._make_mod([dom_item_list, dom_confirm])
        ok = mod._exec_use_potion({"potion_kind": "blue"}, dom_initial, gen=1)
        self.assertTrue(ok)
        presses = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses), 3)
        # 第三次点击必须落在 btn-usual-use 的盒内 (380..460, 580..620)
        self.assertTrue(380 <= presses[2]["x"] <= 460 and 580 <= presses[2]["y"] <= 620)

    def test_cast_ability_targets_formation_pos_not_visual_slot(self) -> None:
        dom_panel = {
            "hash": "#raid_multi/47693353891",
            "openCharSlot": 3,
            "openAbilities": [{
                "slot": 1,
                "abilityId": "220311",
                "charPos": 5,
                "name": "阿頼耶識＋",
                "available": True,
                "box": _box(x=210, y=550),
            }],
        }
        dom_member_pop = {
            "popups": [{
                "rootCls": "pop-usual pop-select-member",
                "members": [
                    {"pos": 0, "masked": False, "box": _box(x=100, y=350)},
                    {"pos": 3, "masked": True, "box": _box(x=200, y=350)},  # 阵亡缇可
                    {"pos": 5, "masked": False, "box": _box(x=350, y=350)},  # 0 妈编成原位 pos=5
                ],
            }]
        }
        mod, sess = self._make_mod([dom_member_pop])
        ok = mod._exec_cast_ability(
            {
                "char_slot": 3,
                "char_pos": 5,
                "skill_slot": 1,
                "skill_id": "220311",
                "skill_name": "阿頼耶識＋",
                "target_slot": 3,
                "target_pos": 5,
            },
            dom_panel,
            gen=1,
        )
        self.assertTrue(ok)
        presses = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses), 2)
        # 第二次点击落在 pos=5 (x in 350..430) 而非 pos=3 (x in 200..280)
        self.assertTrue(350 <= presses[1]["x"] <= 430)

    def test_orologia_s3_forbids_3_3_on_mc(self) -> None:
        mod, _ = self._make_mod([])
        ok = mod._exec_cast_ability(
            {"char_slot": 2, "char_pos": 2, "skill_slot": 3, "skill_id": "240711", "sub_choice": 3, "target_slot": 0, "target_pos": 0},
            {"openCharSlot": 2, "openAbilities": []},
            gen=1,
        )
        self.assertFalse(ok)
        self.assertTrue(mod.is_paused)
        self.assertEqual(mod.get_status()["pause_code"], "FORBID_ORO_3_3_MC")

    def test_retreat_sequence_clicks_withdrow_then_withdraw(self) -> None:
        dom0 = {"menuBtn": _box(x=490, y=20)}
        dom1 = {"popups": [{"withdrawMenuBtn": _box(x=310, y=700)}]}
        dom2 = {"popups": [{"withdrawConfirmBtn": _box(x=360, y=520)}]}
        dom3 = {"hash": "#raid_multi/47693353891", "canvasTapArea": _box(x=64, y=0, w=480, h=490)}
        dom4 = {"hash": "#result_multi/empty/47693353891"}
        dom5 = {"result": {"emptyRoomLink": _box(x=198, y=250, w=211, h=54)}}
        mod, sess = self._make_mod([dom0, dom1, dom2, dom3, dom4, dom5])
        mod._do_retreat_sequence()
        presses = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        # 菜单 -> btn-withdrow -> btn-withdraw -> 撤退后点击画布 Next -> 点击空结算页「ルームへ」
        self.assertEqual(len(presses), 5)
        self.assertTrue(310 <= presses[1]["x"] <= 390)
        self.assertTrue(360 <= presses[2]["x"] <= 440)
        self.assertTrue(198 <= presses[4]["x"] <= 410)
        self.assertEqual(mod.get_status()["mode"], "idle")

    def test_exec_summon_opens_drawer_and_clicks_card_then_ok(self) -> None:
        dom_closed = {
            "hash": "#raid_multi/47693626171",
            "openCharSlot": None,
            "summonToggleBtn": _box(x=413, y=457, w=73, h=150),
            "summons": [],
            "quickSummon": {"box": _box(x=350, y=450), "ready": False},
        }
        dom_sliding = {
            "hash": "#raid_multi/47693626171",
            "summons": [
                {"pos": 1, "summonIdAttr": "1", "summonCode": "2040090000", "available": True, "box": _box(x=190, y=457, w=73, h=150)},
            ],
        }
        dom_opened = {
            "hash": "#raid_multi/47693626171",
            "summons": [
                {"pos": 1, "summonIdAttr": "1", "summonCode": "2040090000", "available": True, "box": _box(x=76, y=457, w=73, h=150)},
            ],
        }
        dom_confirm = {
            "hash": "#raid_multi/47693626171",
            "popups": [{"isSummonDetail": True, "summonUseId": "1", "summonUseBtn": _box(x=304, y=568, w=211, h=54)}],
        }
        # 必须等到召唤抽屉滑入停止（连续两次稳定在 x=76）才点击，绝不能点半途中的 x=190！
        mod, sess = self._make_mod([dom_sliding, dom_opened, dom_opened, dom_confirm])
        ok = mod._exec_summon({"summon_slot": 1, "summon_id": "2040090000", "summon_name": "ハデス", "use_quick": False}, dom_closed, gen=1)
        self.assertTrue(ok)
        presses = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses), 3)
        self.assertTrue(413 <= presses[0]["x"] <= 486)  # 先点召唤抽屉开关
        self.assertTrue(76 <= presses[1]["x"] <= 149)   # 再点停稳后的哈迪斯召唤卡片（绝不是 190）
        self.assertTrue(304 <= presses[2]["x"] <= 515)  # 最后点召唤确认 OK

    def test_exec_summon_cancels_wrong_or_unavailable_popup_immediately(self) -> None:
        dom_closed = {
            "hash": "#raid_multi/47695723484",
            "openCharSlot": None,
            "summonToggleBtn": _box(x=413, y=457, w=73, h=150),
            "summons": [],
        }
        dom_opened = {
            "hash": "#raid_multi/47695723484",
            "summons": [
                {"pos": 1, "summonIdAttr": "1", "summonCode": "2040090000", "available": True, "box": _box(x=76, y=457, w=73, h=150)},
            ],
        }
        # 场景1：误点到冷却中的 000（无 summonUseBtn，仅有 cancelBtn）-> 立刻点 cancel 关闭并返回 False
        dom_wrong_cd = {
            "hash": "#raid_multi/47695723484",
            "popups": [{
                "isSummonDetail": True,
                "header": "召喚石情報",
                "body": "トリプルゼロ 召喚 アイン・ソフ・オウル",
                "summonUseBtn": None,
                "cancelBtn": _box(x=90, y=568, w=180, h=50),
            }],
        }
        mod1, sess1 = self._make_mod([dom_opened, dom_opened, dom_wrong_cd])
        ok1 = mod1._exec_summon({"summon_slot": 1, "summon_id": "2040090000", "summon_name": "ハデス", "use_quick": False}, dom_closed, gen=1)
        self.assertFalse(ok1)
        presses1 = [e[1] for e in sess1.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses1), 3)
        self.assertTrue(90 <= presses1[2]["x"] <= 270)  # 点击取消关闭错误弹窗

        # 场景2：误点到另一块可用召唤（summonUseId="2" != "1"）-> 绝不误按确认，立刻点 cancel 关闭
        dom_wrong_avail = {
            "hash": "#raid_multi/47695723484",
            "popups": [{
                "isSummonDetail": True,
                "header": "召喚石情報",
                "body": "トリプルゼロ 召喚",
                "summonUseId": "2",
                "summonUseBtn": _box(x=304, y=568, w=211, h=54),
                "cancelBtn": _box(x=90, y=568, w=180, h=50),
            }],
        }
        mod2, sess2 = self._make_mod([dom_opened, dom_opened, dom_wrong_avail])
        ok2 = mod2._exec_summon({"summon_slot": 1, "summon_id": "2040090000", "summon_name": "ハデス", "use_quick": False}, dom_closed, gen=1)
        self.assertFalse(ok2)
        presses2 = [e[1] for e in sess2.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses2), 3)
        self.assertTrue(90 <= presses2[2]["x"] <= 270)  # 点击取消，绝不点 x=304 的确认按钮

    def test_exec_summon_prefers_quick_summon_when_ready(self) -> None:
        dom_qs = {
            "hash": "#raid_multi/47693626171",
            "openCharSlot": None,
            "summons": [],
            "quickSummon": {"box": _box(x=350, y=610, w=50, h=50), "ready": True},
        }
        mod, sess = self._make_mod([])
        ok = mod._exec_summon({"summon_slot": 5, "summon_id": "2040056000", "summon_name": "ルシフェル", "use_quick": True}, dom_qs, gen=1)
        self.assertTrue(ok)
        presses = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses), 1)
        self.assertTrue(350 <= presses[0]["x"] <= 400 and 610 <= presses[0]["y"] <= 660)

    def test_out_of_view_click_uses_pagedown_then_wheel_then_container_fallback(self) -> None:
        mod, sess = self._make_mod([
            {"focused": True, "container": "SdEyhW_kE0xoDznTZ5Wr-"},
            {"scrollY": 1200, "container": "SdEyhW_kE0xoDznTZ5Wr-"},
        ])
        offscreen_btn = {"x": 200.0, "y": 2100.0, "w": 210.0, "h": 54.0, "inView": False, "hitSelf": False}
        # 第 1 次视口外：聚焦滚动壳并发送真实 CDP PageDown
        clicked1 = mod._click_box(offscreen_btn, gen=1, vw=905, vh=1212)
        self.assertFalse(clicked1)
        key_downs = [e[1] for e in sess.client.events if e[0] == "Input.dispatchKeyEvent" and e[1]["type"] == "rawKeyDown"]
        self.assertEqual(len(key_downs), 1)
        self.assertEqual(key_downs[0]["key"], "PageDown")

        # 第 2 次若 y 未移动（stall=1）：自动降级为游戏列内 CDP mouseWheel
        clicked2 = mod._click_box(offscreen_btn, gen=1, vw=905, vh=1212)
        self.assertFalse(clicked2)
        wheels = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mouseWheel"]
        self.assertEqual(len(wheels), 1)
        self.assertGreater(wheels[0]["deltaY"], 0)
        self.assertGreaterEqual(wheels[0]["x"], 80.0)

        # 第 3 次若 y 仍未移动（stall=2）：兜底直调滚动容器 JS，不死卡顶部
        clicked3 = mod._click_box(offscreen_btn, gen=1, vw=905, vh=1212)
        self.assertFalse(clicked3)
        self.assertEqual(sess._idx, 2)

        # 顶栏遮挡（hitSelf=False 且 y < 72）也会先轻微上滚而不是盲点
        occluded_sup = {"x": 80.0, "y": 24.0, "w": 420.0, "h": 110.0, "inView": True, "hitSelf": False}
        clicked4 = mod._click_box(occluded_sup, gen=1, vw=905, vh=1212)
        self.assertFalse(clicked4)
        wheels_after = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mouseWheel"]
        self.assertEqual(len(wheels_after), 2)
        self.assertLess(wheels_after[1]["deltaY"], 0)

    def test_verify_battle_anchor_auto_migrates_legacy_sub_aura_and_respects_manual_resume(self) -> None:
        class _DummyDeckCache:
            def __init__(self) -> None:
                self._lock = threading.RLock()
                self._decks = {
                    "214": {
                        "summons": [
                            {"slot": "main", "master_id": "2040090000"},
                            {"slot": "sub1", "master_id": "2040425000"},
                            {"slot": "sub2", "master_id": "2040433000"},
                            {"slot": "sub3", "master_id": "2040327000"},
                            {"slot": "sub4", "master_id": "2040056000"},
                            {"slot": "sub_aura1", "master_id": "2040418000"},
                            {"slot": "sub_aura2", "master_id": "2040065000"},
                        ]
                    }
                }

        class _DummyAdv:
            summons = [
                {"id": "2040090000"},
                {"id": "2040425000"},
                {"id": "2040433000"},
                {"id": "2040327000"},
                {"id": "2040056000"},
            ]

        class _DummySess:
            advisor = _DummyAdv()

        mod, _ = self._make_mod([])
        mod._active_raid_id = "47693526917"
        mod.recorder.deck_cache = _DummyDeckCache()  # type: ignore[attr-defined]
        mod.recorder._sessions["47693526917"] = _DummySess()
        # 模拟旧版 config.json 中已落盘的 7 块召唤石锚定（含 sub_aura1/2）
        mod.config.set("tengen_anchor_deck_id", "214")
        mod.config.set(
            "tengen_anchor_signature",
            {
                "chars": ["シャトラ"],
                "summons": [
                    "2040056000", "2040065000", "2040090000",
                    "2040327000", "2040418000", "2040425000", "2040433000",
                ],
                "main_weapon": "ゾーシモス",
            },
        )
        # 应自动剔除 2040418000 & 2040065000 并直接通过校验
        self.assertTrue(mod._verify_battle_anchor({"is_dark_zosimos": True}))
        migrated = mod.config.get("tengen_anchor_signature")
        self.assertEqual(len(migrated["summons"]), 5)
        self.assertEqual(migrated["sub_aura_summons"], ["2040065000", "2040418000"])

        # 若真缺关键召触发暂停，人工 resume() 后应放行本场，不再原地重复暂停
        mod.recorder._sessions["47693526917"].advisor.summons = [{"id": "2040090000"}]
        self.assertFalse(mod._verify_battle_anchor({"is_dark_zosimos": True}))
        self.assertTrue(mod.is_paused)
        ok_res, _ = mod.resume()
        self.assertTrue(ok_res)
        self.assertTrue(mod._verify_battle_anchor({"is_dark_zosimos": True}))

    def test_wait_advice_advance_matches_ability_id_and_real_packet_kinds(self) -> None:
        mod, _ = self._make_mod([])

        # 1. 在途旧技能 (245921 猛夢丑) 回包不能错位唤醒正在等 220311(阿頼耶識＋) 的屏障
        prev = mod._advice_seq

        def _feeder() -> None:
            import time as _t
            _t.sleep(0.03)
            mod._on_advice_updated("r1", "ability", {"hidden_gauges": {"last_pkt_ability_id": "245921"}})
            _t.sleep(0.04)
            mod._on_advice_updated("r1", "ability", {"hidden_gauges": {"last_pkt_ability_id": "220311"}})

        th = threading.Thread(target=_feeder, daemon=True)
        th.start()
        ok = mod._wait_advice_advance(
            prev,
            gen=1,
            timeout_s=1.0,
            want_kinds=("ability", "start"),
            want_ability_id="220311",
        )
        th.join(timeout=1.0)
        self.assertTrue(ok)
        self.assertEqual(mod._last_pkt_ability_id, "220311")

        # 2. 切奥义 (special_skill_setting) 与喝药 (temporary) 立即匹配真实 pkt_kind，绝不白等超时
        prev2 = mod._advice_seq
        mod._on_advice_updated("r1", "special_skill_setting", {"hidden_gauges": {}})
        self.assertTrue(
            mod._wait_advice_advance(prev2, gen=1, timeout_s=0.3, want_kinds=("special_skill_setting", "start"))
        )

        prev3 = mod._advice_seq
        mod._on_advice_updated(
            "r1",
            "temporary",
            {"hidden_gauges": {"last_pkt_has_steal_attack": True, "last_attack_had_ougi": True}},
        )
        self.assertTrue(
            mod._wait_advice_advance(prev3, gen=1, timeout_s=0.3, want_kinds=("temporary", "event_temporary", "recovery", "start"))
        )
        self.assertTrue(mod._last_pkt_has_steal_attack)
        self.assertTrue(mod._last_attack_had_ougi)


    def test_mc1_morph_waits_for_dom_name_before_f5_and_blue_pot_body_fallback(self) -> None:
        # 1. 主角 1 (204202) 刚变身时 DOM 仍短暂显示旧形态名：应等待 DOM 更新为新形态再点击，而非立刻 F5
        dom_stale_morph = {
            "hash": "#raid_multi/47710434229",
            "openCharSlot": 0,
            "openAbilities": [{
                "slot": 1,
                "abilityId": "204202",
                "charPos": 0,
                "name": "エーテルブラストIV＋",
                "available": True,
                "box": _box(x=120, y=550),
            }],
        }
        dom_morphed = {
            "hash": "#raid_multi/47710434229",
            "openCharSlot": 0,
            "openAbilities": [{
                "slot": 1,
                "abilityId": "204202",
                "charPos": 0,
                "name": "ザ・ファイナル・アブスティエンス",
                "available": True,
                "box": _box(x=120, y=550),
            }],
        }
        mod, sess = self._make_mod([dom_morphed])
        ok = mod._exec_cast_ability(
            {
                "label": "主角终极技(压轴吃坩埚)",
                "char_slot": 0,
                "char_pos": 0,
                "skill_slot": 1,
                "skill_id": "204202",
                "skill_name": "ザ・ファイナル・アブスティエンス",
            },
            dom_stale_morph,
            gen=1,
        )
        self.assertTrue(ok)
        self.assertEqual(mod.navigator.reloads, [])

        # 2. 蓝药确认窗即使未带 .prt-item-large，只要正文明确为 オールポーション 且非 エリクシール 也能安全确认
        dom_initial = {"openCharSlot": None, "summons": [], "potionBtn": _box(x=200, y=660)}
        dom_item_list = {
            "popups": [{
                "rootCls": "pop-usual pop-show",
                "header": "アイテムを使用",
                "largePotBtn": _box(x=260, y=200, text="オールポーション 所持数 3"),
            }]
        }
        dom_confirm_body_only = {
            "popups": [{
                "rootCls": "pop-usual pop-show",
                "header": "アイテムを使用",
                "body": "オールポーションを使用します 所持数 3→2 戦闘に参加しているメンバー全員が回復します",
                "hasLargePrompt": False,
                "useBtn": _box(x=380, y=580),
            }]
        }
        mod2, sess2 = self._make_mod([dom_item_list, dom_confirm_body_only])
        ok2 = mod2._exec_use_potion({"potion_kind": "blue"}, dom_initial, gen=1)
        self.assertTrue(ok2)
        presses2 = [e[1] for e in sess2.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses2), 3)

    def test_rei_rail_reset_popup_auto_dismisses_and_unsettled_practice_loop_collects(self) -> None:
        # 1. classify_battle_popup 识别「アビリティレールをリセットしました」为可自动确认的 rail_reset
        kind, pop = classify_battle_popup([{
            "header": "アビリティ使用",
            "body": "使用アビリティの効果が変更されたため、アビリティレールをリセットしました",
            "okBtn": _box(x=240, y=500),
        }])
        self.assertEqual(kind, "rail_reset")
        self.assertIsNotNone(pop)

        # 2. 0妈1 选队友时若意外弹出队列重置弹窗，自动点 OK 返回 False 重试，绝不触发 TARGET_MEMBER_TIMEOUT 暂停
        dom_panel = {
            "hash": "#raid_multi/47710751317",
            "openCharSlot": 3,
            "openAbilities": [{
                "slot": 1,
                "abilityId": "220311",
                "charPos": 5,
                "name": "阿頼耶識＋",
                "available": True,
                "box": _box(x=210, y=550),
            }],
        }
        dom_rail_reset = {
            "popups": [{
                "header": "アビリティ使用",
                "body": "使用アビリティの効果が変更されたため、アビリティレールをリセットしました",
                "okBtn": _box(x=240, y=500),
            }]
        }
        mod, sess = self._make_mod([dom_rail_reset])
        ok = mod._exec_cast_ability(
            {
                "label": "0妈1→时龙(配时龙3-2白嫖2动)",
                "char_slot": 3,
                "char_pos": 5,
                "skill_slot": 1,
                "skill_id": "220311",
                "skill_name": "阿頼耶識＋",
                "target_slot": 2,
                "target_pos": 2,
            },
            dom_panel,
            gen=1,
        )
        self.assertFalse(ok)
        self.assertFalse(mod.is_paused)
        presses = [e[1] for e in sess.client.events if e[0] == "Input.dispatchMouseEvent" and e[1]["type"] == "mousePressed"]
        self.assertEqual(len(presses), 2)  # 第1次点技能，第2次点队列重置弹窗的 OK

        # 3. 练习房连打遇到上一把未结算拦截弹窗 → 点 OK 并标记跳转未确认列表 → 收菜页进入结算 → 结算完毕回原房间
        d_block = decide_practice_room_step(
            {
                "hash": "#lobby/room/63271816",
                "popups": [{
                    "header": "クエストを開始できません",
                    "body": "自分が発見したマルチバトルが進行中のため、クエストを設定できません。",
                    "okBtn": _box(x=250, y=510),
                }],
                "room": {"stage9Lobby": _box(x=200, y=300)},
            },
            active_room_id="63271816",
        )
        self.assertEqual(d_block["op"], "click")
        self.assertTrue(d_block.get("goto_unclaimed_after"))

        d_unc_has = decide_practice_room_step(
            {
                "hash": "#quest/assist/unclaimed",
                "popups": [],
                "unclaimed": {
                    "ready": True,
                    "items": [{"raidId": "47710751317", "href": "result_multi/47710751317", "box": _box(x=200, y=300)}],
                },
            },
            active_room_id="63271816",
        )
        self.assertEqual(d_unc_has["op"], "navigate")
        self.assertEqual(d_unc_has["hash"], "#result_multi/47710751317")

        d_res_loading = decide_practice_room_step(
            {"hash": "#result_multi/47710751317", "popups": [], "result": {"ready": False, "isEmpty": False}},
            active_room_id="63271816",
        )
        self.assertEqual(d_res_loading["op"], "wait")

        d_res_done = decide_practice_room_step(
            {"hash": "#result_multi/47710751317", "popups": [], "result": {"ready": True, "isEmpty": False}},
            active_room_id="63271816",
        )
        self.assertEqual(d_res_done["op"], "navigate")
        self.assertEqual(d_res_done["hash"], "#lobby/room/63271816")

        d_unc_empty = decide_practice_room_step(
            {"hash": "#quest/assist/unclaimed", "popups": [], "unclaimed": {"ready": True, "items": []}},
            active_room_id="63271816",
        )
        self.assertEqual(d_unc_empty["op"], "navigate")
        self.assertEqual(d_unc_empty["hash"], "#lobby/room/63271816")

    def test_daily_host_limit_reached_and_battle_ctx_format(self) -> None:
        d_zero = decide_daily_host_step({
            "hash": "#quest/multi/0",
            "popups": [{
                "header": "",
                "body": "天元たる六色の理",
                "multiTengenBtn": _box(x=200, y=300),
                "multiTengenLimitedCount": "0",
                "multiTengenDisabled": True,
            }],
        })
        self.assertEqual(d_zero["op"], "pause")
        self.assertEqual(d_zero["code"], "DAILY_LIMIT_REACHED")

        d_pop = decide_daily_host_step({
            "hash": "#quest/multi/0",
            "popups": [{"header": "エラー", "body": "本日の挑戦回数上限に達しています"}],
        })
        self.assertEqual(d_pop["op"], "pause")
        self.assertEqual(d_pop["code"], "DAILY_LIMIT_REACHED")

        mod, _ = self._make_mod([])
        ctx_ready = mod._format_battle_ctx({
            "initialized": True,
            "turn": 14,
            "phase_label": "60~40% 光暗",
            "boss_hp_pct": 52.3,
            "battle_id": "F476544B",
            "elapsed_sec": 345,
        })
        self.assertIn("F476544B", ctx_ready)
        self.assertIn("已满5分可解散", ctx_ready)

        ctx_wait = mod._format_battle_ctx({
            "initialized": True,
            "turn": 4,
            "phase_label": "100~80% 水土",
            "boss_hp_pct": 91.0,
            "battle_id": "F476544B",
            "elapsed_sec": 120,
        })
        self.assertIn("差3分00秒满5分", ctx_wait)


if __name__ == "__main__":
    unittest.main()
