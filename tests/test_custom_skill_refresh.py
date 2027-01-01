"""特定技能刷新（SkillRefreshModule）、战斗追踪（BattleTracker）与河道定制化刷新（AutoJoin CustomRefresh）单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, BattleStartEvent, NetworkBus, extract_abilities_from_raw, sum_contributions
from core.session import GbfSession
from modules.autojoin import AutoJoinModule
from modules.skill_refresh import SkillRefreshModule
from modules.superkey import SuperKeyModule


class _FakeClient:
    def __init__(self, cur_hash: str = "#raid_multi/47598876273") -> None:
        self.alive = True
        self.cur_hash = cur_hash
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        params = params or {}
        self.calls.append((method, params))
        if method == "Page.navigate":
            url = str(params.get("url", ""))
            if "#" in url:
                self.cur_hash = "#" + url.split("#", 1)[1]
        return {}

    def evaluate(self, expression: str, timeout: float = 10.0):
        expr = expression.strip()
        if expr.startswith("location.hash"):
            return self.cur_hash
        if expr.startswith("location.href"):
            return f"https://game.granbluefantasy.jp/{self.cur_hash}"
        return "{}"

    def close(self) -> None:
        self.alive = False


_SAMPLE_START_ABILITY = {
    "1": {
        "pos": 0,
        "list": {
            "1": [{
                "class": "ico-ability2900_1 ability-character-num-1-1",
                "ability-id": "204202",
                "ability-name": "エーテルブラストIV＋",
            }],
            "2": [{
                "class": "ico-ability2902_3 ability-character-num-1-2",
                "ability-id": "8000",
                "ability-name": "ハイチェイサー",
            }],
        },
    },
    "2": {
        "pos": 1,
        "list": {
            "1": [{
                "class": "ico-ability3105_2 ability-character-num-2-1",
                "ability-id": "9001",
                "ability-name": "長アニメスキル",
            }],
        },
    },
}


class CustomAndSkillRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        # 测试中延迟置 0，确保同步/快速断言不脆弱
        self.cfg.set("skill_refresh_delay_min", 0)
        self.cfg.set("skill_refresh_delay_max", 0)
        self.cfg.set("summon_refresh_delay_min", 0)
        self.cfg.set("summon_refresh_delay_max", 0)
        self.cfg.set("custom_retreat_delay_min", 0)
        self.cfg.set("custom_retreat_delay_max", 0)
        self.cfg.set("aj_win_return_delay_min", 0)
        self.cfg.set("aj_win_return_delay_max", 0)

        self.log = LogBus(console=False)
        self.sess = GbfSession(self.cfg, self.log)
        self.fake = _FakeClient("#raid_multi/47598876273")
        self.sess._client = self.fake  # noqa: SLF001
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid_multi/47598876273")

        self.net = NetworkBus(self.sess, self.log)
        self.tracker = BattleTracker(self.net)
        self.captcha = CaptchaGuard(self.cfg, self.log)
        self.nav = Navigator(self.sess, self.cfg, self.log, network=self.net, is_blocked=lambda: self.captcha.is_active)
        self.sk = SuperKeyModule(self.sess, self.cfg, self.log, self.nav, self.captcha)

        self.loop_locked = False
        self.aj = AutoJoinModule(
            self.sess, self.net, self.nav, self.cfg, self.log, self.captcha, self.sk,
            is_loop_locked=lambda: self.loop_locked,
            tracker=self.tracker,
        )
        self.sr = SkillRefreshModule(
            self.sess, self.net, self.nav, self.cfg, self.log, self.captcha, self.tracker,
            is_loop_locked=lambda: self.loop_locked,
            is_autojoin_active=lambda: self.aj.enabled,
            is_event_claimed=self.aj.was_event_claimed,
        )
        # 放宽去抖以便在毫秒级单测里连续验证多次动作
        self.aj.CUSTOM_RELOAD_DEBOUNCE_S = 0.0
        self.sr.RELOAD_DEBOUNCE_S = 0.0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _emit_start(self, raid_id: str = "47598876273", quest_id: str = "301061", turn: int = 1) -> None:
        ev = BattleStartEvent(
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            raid_id=raid_id,
            quest_id=quest_id,
            boss_name="Lv150 プロトバハムート",
            boss_img_id="101001",
            raw={"raid_id": raid_id, "quest_id": quest_id, "turn": turn, "ability": _SAMPLE_START_ABILITY},
            turn=turn,
            contribution_delta=0.0,
            ability_map=extract_abilities_from_raw(_SAMPLE_START_ABILITY),
        )
        self.net._emit(self.net._on_battle_start, ev)  # noqa: SLF001

    def _emit_action(
        self,
        kind: str,
        *,
        raid_id: str = "47598876273",
        ability_id: str = "",
        ability_name: str = "",
        summon_id: str = "",
        contribution: float = 0.0,
        has_win: bool = False,
        turn: int | None = None,
        scenario: list[dict] | None = None,
    ) -> BattleActionEvent:
        scen = list(scenario) if scenario else []
        if contribution:
            scen.append({"cmd": "contribution", "amount": contribution})
        if has_win:
            scen.append({"cmd": "win", "is_last_raid": True})
        ev = BattleActionEvent(
            url=f"https://game.granbluefantasy.jp/rest/multiraid/{kind}_result.json",
            kind=kind,
            has_win=has_win,
            is_last_raid=has_win,
            scenario=scen,
            raw={"scenario": scen, "status": {"turn": turn} if turn is not None else {}},
            raid_id=raid_id,
            ability_id=ability_id,
            ability_name=ability_name,
            summon_id=summon_id,
            is_quick_summon=(kind == "summon"),
            contribution_delta=sum_contributions(scen),
            turn=turn,
        )
        self.net._emit(self.net._on_battle_action, ev)  # noqa: SLF001
        return ev

    # ---------------- 1. BattleTracker & F5 状态保留 ----------------

    def test_tracker_preserves_state_across_mid_battle_reloads(self) -> None:
        self.tracker.register_assist_raids([
            {"raidId": "47598876273", "questId": "301061", "chapterName": "邂逅、黒銀の翼ＨＬ"}
        ])
        self._emit_start("47598876273", "301061", turn=1)
        self._emit_action("summon", summon_id="2", contribution=29028)
        # 模拟战斗中途手动/自动 F5 两次
        self._emit_start("47598876273", "301061", turn=1)
        self._emit_start("47598876273", "301061", turn=1)
        self._emit_action("ability", ability_id="8000", ability_name="ハイチェイサー", contribution=0)
        self._emit_action("attack", contribution=2174291, turn=2)
        self._emit_start("47598876273", "301061", turn=2)

        st = self.tracker.get_raid("47598876273")
        self.assertIsNotNone(st)
        self.assertEqual(st.chapter_name, "邂逅、黒銀の翼ＨＬ")
        self.assertEqual(st.start_count, 4)
        self.assertEqual(st.completed_turns, 1)
        self.assertEqual(int(st.total_honor), 2203319)
        aid, icon_id, name = self.tracker.resolve_ability_meta("47598876273", "8000")
        self.assertEqual((aid, icon_id, name), ("8000", "2902_3", "ハイチェイサー"))

    # ---------------- 2. 特定技能刷新：单次录制、作用域与独立开关 ----------------

    def test_skill_single_shot_recording_and_dedup(self) -> None:
        self._emit_start()
        self.sr.start_recording(timeout_s=30.0)
        self.assertTrue(self.sr.is_recording)

        # 释放技能 8000 → 自动入列并立即停止录制（且不触发刷新）
        self._emit_action("ability", ability_id="8000", ability_name="ハイチェイサー")
        self.assertFalse(self.sr.is_recording)
        skills = self.cfg.get("skill_refresh_list", [])
        self.assertEqual(len(skills), 1)
        self.assertEqual(skills[0]["ability_id"], "8000")
        self.assertEqual(skills[0]["icon_id"], "2902_3")
        self.assertEqual(skills[0]["note"], "ハイチェイサー")
        self.assertTrue(skills[0]["enabled"])
        self.assertEqual(self.fake.calls, [])

        # 再次录制同技能不产生重复条目
        self.sr.start_recording(timeout_s=30.0)
        self._emit_action("ability", ability_id="8000")
        self.assertFalse(self.sr.is_recording)
        self.assertEqual(len(self.cfg.get("skill_refresh_list", [])), 1)

    def test_skill_refresh_scope_and_win_guard(self) -> None:
        self._emit_start()
        self.cfg.set("skill_refresh_list", [
            {"ability_id": "8000", "icon_id": "2902_3", "name": "ハイチェイサー", "note": "追伤", "enabled": True},
            {"ability_id": "9001", "icon_id": "3105_2", "name": "長アニメ", "note": "长动画", "enabled": False},
        ])
        self.cfg.set("skill_refresh_enabled", True)
        self.cfg.set("skill_refresh_in_autojoin", False)
        self.cfg.set("autojoin_enabled", True)

        # 周回未锁定、河道未开技能同步 → 不刷新
        self._emit_action("ability", ability_id="8000")
        self.assertEqual(self.fake.calls, [])

        # 开启周回锁定 → 命中启用技能 8000 触发刷新；禁用技能 9001 不触发
        self.loop_locked = True
        self._emit_action("ability", ability_id="9001")
        self.assertEqual(self.fake.calls, [])

        self._emit_action("ability", ability_id="8000")
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])

        # 天元自动执行器运行期间，SkillRefresh 必须让位（即使高难录制处于激活态也不得抢刷暗书3技引发竞态）
        self.loop_locked = False
        self.sr._is_battle_recorder_active = lambda: True  # noqa: SLF001
        self.sr._is_tengen_auto_active = lambda: True  # noqa: SLF001
        self.fake.calls.clear()
        self.cfg.set("skill_refresh_zosimos_enabled", True)
        self._emit_action(
            "ability",
            ability_id="204202",
            ability_name="エーテルブラストIV＋",
            scenario=[{"cmd": "ability", "name": "カイロクメタIII", "to": "player"}],
        )
        self.assertEqual(self.fake.calls, [])
        self.sr._is_tengen_auto_active = lambda: False  # noqa: SLF001
        self.sr._is_battle_recorder_active = lambda: False  # noqa: SLF001
        self.loop_locked = True

        # 技能直接炸死 Boss (has_win=True) → 绝不刷新
        self.fake.calls.clear()
        self._emit_action("ability", ability_id="8000", has_win=True)
        self.assertEqual(self.fake.calls, [])

        # 切到河道模式并开启 skill_refresh_in_autojoin → 河道内也生效
        self.loop_locked = False
        self.cfg.set("skill_refresh_in_autojoin", True)
        self._emit_action("ability", ability_id="8000")
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])

    def test_mc_sub_skill_slot_ids_prevent_cross_job_false_refresh(self) -> None:
        """主角 2/3/4 号槽位共用固定 ID (8000/8001/8002)：必须校验 icon_id/技能名，防止起源枪 3 技误刷暗书起源法师 3/4 技。"""
        self.cfg.set("skill_refresh_enabled", True)
        self.loop_locked = True
        self.cfg.set("skill_refresh_list", [
            {
                "ability_id": "8001",
                "icon_id": "9999_1",
                "name": "起源枪偷跑原名",
                "note": "起源枪偷跑",
                "enabled": True,
            },
        ])

        # 场景 1：暗书起源法师把 ハイチェイサー 放在主角 3 号位（同样是 ability_id="8001"）→ 绝不误触发刷新！
        self._emit_start("47697870438", "305491", turn=10)
        self.tracker._raids["47697870438"].ability_catalog["8001"] = {  # noqa: SLF001
            "icon_id": "2902_3",
            "name": "ハイチェイサー",
        }
        self._emit_action("ability", raid_id="47697870438", ability_id="8001", ability_name="ハイチェイサー")
        self.assertEqual(self.fake.calls, [])

        # 场景 2：即使把 エーテル・ゼノグロシア 换到主角 3 号位（ability_id="8001"）→ 同样绝不误触发刷新！
        self.tracker._raids["47697870438"].ability_catalog["8001"] = {  # noqa: SLF001
            "icon_id": "3888_2",
            "name": "エーテル・ゼノグロシア",
        }
        self._emit_action("ability", raid_id="47697870438", ability_id="8001", ability_name="エーテル・ゼノグロシア")
        self.assertEqual(self.fake.calls, [])

        # 场景 3：真正切回起源枪施放「起源枪偷跑」(8001 + 匹配 icon_id/name) → 正常触发刷新！
        self.tracker._raids["47697870438"].ability_catalog["8001"] = {  # noqa: SLF001
            "icon_id": "9999_1",
            "name": "起源枪偷跑原名",
        }
        self._emit_action("ability", raid_id="47697870438", ability_id="8001", ability_name="起源枪偷跑原名")
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])

        # 场景 4：同为 8001 槽位录制不同职业技能时可共存，不互相覆盖
        self.fake.calls.clear()
        self.tracker._raids["47697870438"].ability_catalog["8001"] = {  # noqa: SLF001
            "icon_id": "2902_3",
            "name": "ハイチェイサー",
        }
        self.sr.start_recording(timeout_s=30.0)
        self._emit_action("ability", raid_id="47697870438", ability_id="8001", ability_name="ハイチェイサー")
        skills = self.cfg.get("skill_refresh_list", [])
        self.assertEqual(len(skills), 2)
        self.assertEqual({s["name"] for s in skills}, {"起源枪偷跑原名", "ハイチェイサー"})

    def test_fc_and_zosimos_fixed_switches(self) -> None:
        self._emit_start()
        self.cfg.set("skill_refresh_enabled", True)
        self.cfg.set("skill_refresh_fc_enabled", False)
        self.cfg.set("skill_refresh_zosimos_enabled", False)
        self.loop_locked = True

        # 1. FC 刷新开关关闭时不刷，开启后 FC 收包立即 F5（WIN 除外，录制态不误录）
        self._emit_action("fc")
        self.assertEqual(self.fake.calls, [])

        self.cfg.set("skill_refresh_fc_enabled", True)
        self._emit_action("fc")
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])

        self.fake.calls.clear()
        self.sr._last_reload_at = 0.0  # noqa: SLF001
        self._emit_action("fc", has_win=True)
        self.assertEqual(self.fake.calls, [])

        # 录制态放 FC 既不刷也不把 FC 录进技能表
        self.sr.start_recording(timeout_s=30.0)
        self._emit_action("fc")
        self.assertTrue(self.sr.is_recording)
        self.assertEqual(self.cfg.get("skill_refresh_list", []), [])
        self.sr.stop_recording("")

        # 2. 暗书3技刷新：第 1/2 技（74581/74582）不误刷，第 3 技触发 カイロクメタIII / 74583 立即刷
        self.cfg.set("skill_refresh_zosimos_enabled", True)
        self.sr._last_reload_at = 0.0  # noqa: SLF001
        self._emit_action(
            "ability",
            ability_id="204202",
            scenario=[
                {"cmd": "ability", "name": "エーテルブラストIV＋"},
                {"cmd": "message", "data": {"player": [[{"pos": 0, "status": "74582", "text": "カイロクメタ"}]]}},
            ],
        )
        self.assertEqual(self.fake.calls, [])

        self._emit_action(
            "ability",
            ability_id="8001",
            scenario=[
                {"cmd": "ability", "name": "ハイチェイサー"},
                {"cmd": "message", "data": {"player": [[{"pos": 0, "status": "74583", "text": "カイロクメタ"}]]}},
                {"cmd": "ability", "name": "カイロクメタIII"},
            ],
        )
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])

        # 暗书3技开关关闭时不刷
        self.fake.calls.clear()
        self.sr._last_reload_at = 0.0  # noqa: SLF001
        self.cfg.set("skill_refresh_zosimos_enabled", False)
        self._emit_action(
            "ability",
            ability_id="8001",
            scenario=[{"cmd": "ability", "name": "カイロクメタIII"}],
        )
        self.assertEqual(self.fake.calls, [])

    # ---------------- 3. 河道定制化刷新：大巴 1召+1技 1T ≥140万 + 防双刷仲裁 ----------------

    def test_custom_refresh_pbhl_full_flow_and_no_double_reload(self) -> None:
        self.cfg.set("autojoin_enabled", True)
        self.cfg.set("autojoin_raid_configs", [{
            "name": "邂逅、黒銀の翼ＨＬ",
            "hpMin": 75, "hpMax": 100, "maxPlayers": 7, "enabled": True,
            "questId": "301061",
            "summonRefresh": True,
            "skillRefreshCount": 1,
            "retreatTurns": 1,
            "minHonor": 1400000,
        }])
        # 同时把 8000 放进特定技能刷新且开启河道生效，验证绝不会双刷！
        self.cfg.set("skill_refresh_enabled", True)
        self.cfg.set("skill_refresh_in_autojoin", True)
        self.cfg.set("skill_refresh_list", [
            {"ability_id": "8000", "icon_id": "2902_3", "name": "ハイチェイサー", "note": "追伤", "enabled": True},
        ])

        self._emit_start("47598876273", "301061", turn=1)

        # 1) Q 召 → 触发 1 次 F5
        self._emit_action("summon", summon_id="2", contribution=29028)
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.fake.calls.clear()

        # 2) 放技能 8000 → 命中定制化技能刷新 (1/1)，并认领事件阻止 SkillRefreshModule 重复发 F5！
        self._emit_action("ability", ability_id="8000", ability_name="ハイチェイサー")
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.assertEqual(self.sr.refresh_count, 0)
        self.fake.calls.clear()

        # 3) A 出去打 217.4万 (累计 220.3万 >= 140万, 回合 1/1) → P2 达标直接跳回河道，不发 F5！
        self._emit_action("attack", contribution=2174291, turn=2)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.fake.calls[0][0], "Page.navigate")
        self.assertIn("#quest/assist", self.fake.calls[0][1]["url"])
        self.assertEqual(self.aj.stats["custom_retreats"], 1)

    def test_custom_refresh_honor_shortfall_continues_to_turn2_then_retreats(self) -> None:
        self.cfg.set("autojoin_enabled", True)
        self.cfg.set("autojoin_raid_configs", [{
            "name": "邂逅、黒銀の翼ＨＬ",
            "hpMin": 75, "hpMax": 100, "maxPlayers": 7, "enabled": True,
            "questId": "301061",
            "summonRefresh": False,
            "skillRefreshCount": 0,
            "retreatTurns": 1,
            "minHonor": 3000000,  # 300万门槛
        }])
        self._emit_start("47598876273", "301061", turn=1)

        # T1 只打了 220万 < 300万 → 不撤退，走 P4 F5 刷新进 T2 补刀
        self._emit_action("attack", contribution=2200000, turn=2)
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.assertEqual(self.aj.stats["custom_retreats"], 0)
        self.fake.calls.clear()

        # T2 补刀 +100万 (累计 320万 >= 300万) → 立即撤退回河道
        self._emit_action("attack", contribution=1000000, turn=3)
        self.assertEqual(self.fake.calls[0][0], "Page.navigate")
        self.assertIn("#quest/assist", self.fake.calls[0][1]["url"])
        self.assertEqual(self.aj.stats["custom_retreats"], 1)

    def test_custom_refresh_turn_only_and_honor_only_modes(self) -> None:
        self.cfg.set("autojoin_enabled", True)
        # 模式 A：只看回合 (T=2, H=0)
        self.cfg.set("autojoin_raid_configs", [{
            "name": "邂逅、黒銀の翼ＨＬ", "hpMin": 0, "hpMax": 100, "maxPlayers": 18, "enabled": True,
            "questId": "301061", "summonRefresh": False, "skillRefreshCount": 0, "retreatTurns": 2, "minHonor": 0,
        }])
        self._emit_start("47598876273", "301061", turn=1)
        self._emit_action("attack", contribution=500000, turn=2)
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.fake.calls.clear()
        self._emit_action("attack", contribution=500000, turn=3)
        self.assertEqual(self.fake.calls[0][0], "Page.navigate")

        # 模式 B：只看贡献 (T=0, H=100万) — 技能炸够 100万 不等 A 出去即撤
        self.fake.calls.clear()
        self.fake.cur_hash = "#raid_multi/47598899999"
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid_multi/47598899999")
        self.cfg.set("autojoin_raid_configs", [{
            "name": "邂逅、黒銀の翼ＨＬ", "hpMin": 0, "hpMax": 100, "maxPlayers": 18, "enabled": True,
            "questId": "301061", "summonRefresh": False, "skillRefreshCount": 1, "retreatTurns": 0, "minHonor": 1000000,
        }])
        self._emit_start("47598899999", "301061", turn=1)
        self._emit_action("ability", raid_id="47598899999", ability_id="8000", contribution=1100000)
        self.assertEqual(self.fake.calls[0][0], "Page.navigate")
        self.assertIn("#quest/assist", self.fake.calls[0][1]["url"])

    def test_custom_quota_zero_falls_through_to_specific_skill_refresh(self) -> None:
        """1召 + 3技场景：Q召刷=ON、技刷前=0，仅第3技在特定技能名单里 → 精准刷 Q 召和第 3 技，不刷第 1、2 技。"""
        self.cfg.set("autojoin_enabled", True)
        self.cfg.set("autojoin_raid_configs", [{
            "name": "邂逅、黒銀の翼ＨＬ", "hpMin": 0, "hpMax": 100, "maxPlayers": 18, "enabled": True,
            "questId": "301061", "summonRefresh": True, "skillRefreshCount": 0, "retreatTurns": 1, "minHonor": 0,
        }])
        self.cfg.set("skill_refresh_enabled", True)
        self.cfg.set("skill_refresh_in_autojoin", True)
        self.cfg.set("skill_refresh_list", [
            {"ability_id": "9001", "icon_id": "3105_2", "name": "長アニメスキル", "note": "长动画", "enabled": True},
        ])
        self._emit_start("47598876273", "301061", turn=1)

        self._emit_action("summon", summon_id="2")
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.fake.calls.clear()

        # 短技能 204202 与 8000 均不刷新
        self._emit_action("ability", ability_id="204202")
        self._emit_action("ability", ability_id="8000")
        self.assertEqual(self.fake.calls, [])

        # 长动画技能 9001 命中特定技能刷新
        self._emit_action("ability", ability_id="9001")
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.assertEqual(self.sr.refresh_count, 1)

    def test_chatra_s1_steal_turn_refreshes_only_when_attack_triggers(self) -> None:
        """暗牛 1(三思九丑＋)前 2 次无偷跑不刷新，第 3 次起含我方 attack 偷跑自动触发 F5 刷新。"""
        self.loop_locked = True
        self.cfg.set("skill_refresh_enabled", True)
        self.cfg.set("skill_refresh_chatra_s1_enabled", True)
        self._emit_start("47598876273", "305491", turn=1)

        # 第 1/2 次施放：无 cmd=attack -> 绝不 F5
        self._emit_action(
            "ability",
            ability_id="245891",
            ability_name="三思九丑＋",
            scenario=[{"cmd": "ability", "name": "三思九丑＋", "to": "player"}],
        )
        self.assertEqual(self.fake.calls, [])

        # 第 3 次起偷跑：scenario 含我方 cmd=attack -> 立刻 F5 跳过超长双人偷跑动画
        self._emit_action(
            "ability",
            ability_id="245891",
            ability_name="三思九丑＋",
            scenario=[
                {"cmd": "ability", "name": "三思九丑＋", "to": "player"},
                {"cmd": "attack", "from": "player", "pos": 0},
            ],
        )
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.assertEqual(self.sr.refresh_count, 1)

        # 关闭快捷开关后不再触发
        self.fake.calls.clear()
        self.cfg.set("skill_refresh_chatra_s1_enabled", False)
        self._emit_action(
            "ability",
            ability_id="245891",
            ability_name="三思九丑＋",
            scenario=[
                {"cmd": "ability", "name": "三思九丑＋", "to": "player"},
                {"cmd": "attack", "from": "player", "pos": 0},
            ],
        )
        self.assertEqual(self.fake.calls, [])

    def test_dom_fast_refresh_does_not_race_custom_retreat(self) -> None:
        """开启河道速刷模式 + 定制撤退时，DOM attackDispatched 绝不抢跑启动旧版速刷 F5。"""
        self.cfg.set("autojoin_enabled", True)
        self.cfg.set("autojoin_fast_refresh", True)
        self.cfg.set("aj_fast_refresh_wait_min", 50)
        self.cfg.set("aj_fast_refresh_wait_max", 50)
        self.cfg.set("autojoin_raid_configs", [{
            "name": "邂逅、黒銀の翼ＨＬ", "hpMin": 0, "hpMax": 100, "maxPlayers": 18, "enabled": True,
            "questId": "301061", "summonRefresh": False, "skillRefreshCount": 0, "retreatTurns": 1, "minHonor": 0,
        }])
        self._emit_start("47598876273", "301061", turn=1)
        self.aj.cycle_active = True
        self.aj.cycle_raid_id = "47598876273"

        self.aj.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/47598876273",
            "attackDispatched": True,
            "turnSig": "1",
            "bossHpSig": "90%",
            "char0Hp": 50000,
        })
        time.sleep(0.12)
        self.assertEqual(self.fake.calls, [])

    # ---------------- 4. UI 烟雾测试（不触碰真实配置） ----------------

    def test_hub_window_ui_smoke_with_custom_and_skill_refresh(self) -> None:
        import tkinter as tk
        from ui.hub_window import HubApp

        with tempfile.TemporaryDirectory() as td:
            cfg = ConfigStore(Path(td) / "config.json")
            log = LogBus(console=False)
            eng = UnifiedEngine(cfg, log)
            try:
                win = HubApp(eng, cfg, log, enable_tray=False, enable_hotkeys=False, start_engine=False)
            except tk.TclError:
                self.skipTest("headless environment without Tk display")
                return
            try:
                # 1. 验证编辑并保存河道定制化刷新配置（含 万 -> 精确贡献换算）
                win._enter_aj_edit(0)  # noqa: SLF001
                win._aj_summon_ref_val = True  # noqa: SLF001
                win._aj_skref_var.set("1")  # noqa: SLF001
                win._aj_turns_var.set("1")  # noqa: SLF001
                win._aj_honor_wan_var.set("145.5")  # noqa: SLF001
                win._submit_aj_raid()  # noqa: SLF001

                saved = cfg.get("autojoin_raid_configs")[0]
                self.assertTrue(saved["summonRefresh"])
                self.assertEqual(saved["skillRefreshCount"], 1)
                self.assertEqual(saved["retreatTurns"], 1)
                self.assertEqual(saved["minHonor"], 1455000)

                # 2. 验证特定技能刷新列表渲染与刷新周期无异常
                cfg.set("skill_refresh_list", [
                    {"ability_id": "8000", "icon_id": "2902_3", "name": "ハイチェイサー", "note": "追伤", "enabled": True}
                ])
                win._render_skill_list()  # noqa: SLF001
                win._refresh_ui()  # noqa: SLF001
            finally:
                win._running = False  # noqa: SLF001
                win.floating.destroy()
                win.root.destroy()
                eng.image_cache.stop()


if __name__ == "__main__":
    unittest.main()
