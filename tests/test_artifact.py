"""圣遗物自动强化模块（ArtifactEnhanceModule）单元测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from modules.artifact import (
    ArtifactEnhanceModule,
    decide_artifact_action,
    find_option_index_for_target_lv,
    next_checkpoint_lv,
    parse_artifact_id,
    parse_int_from_text,
    parse_preview_cup_remaining,
    parse_reset_treasure_counts,
    select_artifact_target,
)


class _FakeCdpClient:
    """严格对齐 core.cdp.CdpClient 真实接口。"""

    def __init__(self) -> None:
        self.alive = True
        self.sent: list[tuple[str, dict]] = []
        self.evals: list[str] = []

    def send(self, method: str, params: dict | None = None) -> None:
        self.sent.append((method, params or {}))

    def evaluate(self, expression: str, timeout: float = 15.0):
        self.evals.append(expression)
        return None


class _FakeArtifactSession:
    """严格对齐 core.session.GbfSession 真实接口（无虚构的 evaluate/send/click_xy）。"""

    def __init__(self) -> None:
        self.connected = True
        self.target_id = "ART_TAB_1"
        self.pinned_target_id = "ART_TAB_1"
        self.client = _FakeCdpClient()
        self.next_eval_json: dict = {}

    @property
    def clicks(self) -> list[tuple[float, float]]:
        return [
            (float(p["x"]), float(p["y"]))
            for m, p in self.client.sent
            if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"
        ]

    @property
    def sent(self) -> list[tuple[str, dict]]:
        return self.client.sent

    def ensure_connected(self) -> _FakeCdpClient:
        return self.client

    def eval_json(self, expression: str, timeout: float = 4.0) -> dict:
        self.client.evals.append(expression)
        return dict(self.next_eval_json)

    def close(self) -> None:
        self.connected = False

    def pin_target(self, target_id: str) -> None:
        self.pinned_target_id = target_id
        self.target_id = target_id


def _box(x: int = 100, y: int = 400, w: int = 160, h: int = 48, *, in_safe: bool = True, unob: bool = True) -> dict:
    return {"x": x, "y": y, "w": w, "h": h, "inSafeView": in_safe, "unobstructed": unob}


def _base_state(**overrides) -> dict:
    st = {
        "hash": "#artifact/detail/16573525/prev=list",
        "href": "https://game.granbluefantasy.jp/#artifact/detail/16573525/prev=list",
        "vw": 625,
        "vh": 1194,
        "safeTop": 44,
        "safeBottom": 1180,
        "name": "オミナス・ホーン",
        "level": 1,
        "skills": [
            {"idx": 1, "lv": 1, "text": "クリティカル確率 +13.2%"},
            {"idx": 2, "lv": 1, "text": "弱体耐性 +7.8%"},
            {"idx": 3, "lv": 1, "text": "奥義ダメージ上限 +6.6%"},
            {"idx": 4, "lv": 1, "text": "バトル開始時にランダムな強化効果 1個"},
        ],
        "cjs": None,
        "captcha": False,
        "tabEnhance": {"active": True, "box": _box(65, 90, 238, 72)},
        "tabItem": {"active": True, "box": _box(70, 680, 210, 46)},
        "cup": None,
        "select": None,
        "useMat": None,
        "selMat": None,
        "continueBtn": None,
        "resetBtn": {"disabled": True, "box": _box(98, 300, 174, 36)},
        "popups": [],
    }
    st.update(overrides)
    return st


class TestArtifactPureHelpers(unittest.TestCase):
    def test_parsers(self) -> None:
        self.assertEqual(
            parse_artifact_id("#artifact/detail/16573525/prev=list!-1!1!16573525!4"),
            "16573525",
        )
        self.assertEqual(parse_artifact_id("#quest/assist"), "")
        self.assertEqual(parse_int_from_text("121,148個"), 121148)
        self.assertEqual(parse_int_from_text("Lv 3"), 3)
        self.assertEqual(
            parse_reset_treasure_counts("必要トレジャー トレジャーの所持数 9950 →9945 リセットする"),
            (9950, 9945),
        )
        self.assertEqual(
            parse_preview_cup_remaining("獲得経験値 90000 Lv 1 → 3 所持数 121148 → 121139"),
            (121148, 121139),
        )

    def test_find_option_index_for_target_lv(self) -> None:
        opts = [
            {"v": "3", "t": "Lv 1 → 2"},
            {"v": "9", "t": "Lv 1 → 3"},
            {"v": "18", "t": "Lv 1 → 4"},
            {"v": "30", "t": "Lv 1 → 5"},
        ]
        self.assertEqual(find_option_index_for_target_lv(opts, 3), (1, 9))
        self.assertEqual(find_option_index_for_target_lv(opts, 5), (3, 30))
        self.assertIsNone(find_option_index_for_target_lv(opts[:2], 5))

    def test_decide_artifact_action_two_stage_lv5(self) -> None:
        self.assertEqual(decide_artifact_action(1, 1, 5, "two_stage"), ("enhance", 3))
        self.assertEqual(decide_artifact_action(3, 1, 5, "two_stage"), ("reset", 1))
        self.assertEqual(decide_artifact_action(3, 2, 5, "two_stage"), ("reset", 1))
        self.assertEqual(decide_artifact_action(3, 3, 5, "two_stage"), ("enhance", 5))
        self.assertEqual(decide_artifact_action(5, 4, 5, "two_stage"), ("reset", 1))
        self.assertEqual(decide_artifact_action(5, 5, 5, "two_stage"), ("done", 5))

    def test_decide_artifact_action_lv4_and_other_strategies(self) -> None:
        # 目标 Lv 4 允许歪 1 次：Lv 3 时若词条已到 Lv 2（2+2=4），仍有希望继续升到 Lv 5
        self.assertEqual(decide_artifact_action(3, 1, 4, "two_stage"), ("reset", 1))
        self.assertEqual(decide_artifact_action(3, 2, 4, "two_stage"), ("enhance", 5))
        self.assertEqual(decide_artifact_action(5, 4, 4, "two_stage"), ("done", 5))
        # 逐级省杯 & 一步到位
        self.assertEqual(next_checkpoint_lv(1, "step_by_step"), 2)
        self.assertEqual(next_checkpoint_lv(3, "step_by_step"), 4)
        self.assertEqual(next_checkpoint_lv(1, "one_shot"), 5)

    def test_select_artifact_target(self) -> None:
        targets = [
            {"id": "T_MAIN", "url": "https://game.granbluefantasy.jp/#raid_multi/123"},
            {"id": "T_COLL", "url": "https://game.granbluefantasy.jp/#quest/assist/unclaimed"},
            {"id": "T_ART", "url": "https://game.granbluefantasy.jp/#artifact/detail/16573525"},
        ]
        t = select_artifact_target(targets, excluded_ids={"T_COLL"})
        self.assertIsNotNone(t)
        self.assertEqual(t["id"], "T_ART")
        self.assertIsNone(select_artifact_target(targets, excluded_ids={"T_ART"}))


class TestArtifactStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.cfg.set("artifact_action_delay_min", 150, persist=False)
        self.cfg.set("artifact_action_delay_max", 150, persist=False)
        self.log = LogBus()
        self.captcha = CaptchaGuard(self.cfg, self.log)
        self.fake_main = _FakeArtifactSession()
        self.fake_main.target_id = "MAIN_TAB"
        self.mod = ArtifactEnhanceModule(self.fake_main, self.cfg, self.log, self.captcha)
        self.fake_sess = _FakeArtifactSession()
        self.mod.session = self.fake_sess
        self.mod._bound = True
        self.mod._enhancing = True
        self.mod._locked_artifact_id = "16573525"
        self.mod._sleep_interruptible = lambda _s: None  # 测试零等待
        self.notified: list[tuple[str, str]] = []
        self.mod.set_win_notifier(lambda title, msg: self.notified.append((title, msg)))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_skips_cjs_animation_overlay(self) -> None:
        st = _base_state(cjs={"x": 80, "y": 100, "w": 440, "h": 600})
        self.mod._step_enhance(st)
        self.assertEqual(len(self.fake_sess.clicks), 1)
        self.assertTrue(self.mod.enhancing)

    def test_switches_dropdown_option_at_lv3_to_lv5(self) -> None:
        # Lv 3 词条 4 已中 Lv 3，下拉框默认停在 idx=0 (Lv 3→4)，应先选 idx=1 (Lv 3→5) 且暂不点強化する
        st = _base_state(
            level=3,
            skills=[
                {"idx": 1, "lv": 1, "text": "s1"},
                {"idx": 2, "lv": 1, "text": "s2"},
                {"idx": 3, "lv": 1, "text": "s3"},
                {"idx": 4, "lv": 3, "text": "s4"},
            ],
            select={
                "val": "9",
                "idx": 0,
                "options": [{"v": "9", "t": "Lv 3 → 4"}, {"v": "21", "t": "Lv 3 → 5"}],
                "previewText": "獲得経験値 90000 Lv 3 → 4 所持数 121100 → 121091",
                "box": _box(192, 977, 223, 43),
            },
            useMat={"disabled": False, "box": _box(304, 1050, 211, 54)},
        )
        self.mod._step_enhance(st)
        self.assertEqual(len(self.fake_sess.clicks), 0)
        keys = [p.get("key") for m, p in self.fake_sess.sent if m == "Input.dispatchKeyEvent" and p.get("type") == "rawKeyDown"]
        self.assertEqual(keys, ["ArrowDown", "Tab"])
        self.assertEqual(self.mod.stats["enhances"], 0)

    def test_clicks_continue_enhance_when_stage1_hit(self) -> None:
        st = _base_state(
            level=3,
            skills=[
                {"idx": 1, "lv": 1, "text": "s1"},
                {"idx": 2, "lv": 1, "text": "s2"},
                {"idx": 3, "lv": 1, "text": "s3"},
                {"idx": 4, "lv": 3, "text": "s4"},
            ],
            continueBtn={"box": _box(198, 1092, 211, 54)},
            resetBtn={"disabled": False, "box": _box(98, 300, 174, 36)},
        )
        self.mod._step_enhance(st)
        self.assertEqual(len(self.fake_sess.clicks), 1)
        cx, cy = self.fake_sess.clicks[0]
        self.assertTrue(198 <= cx <= 409 and 1092 <= cy <= 1146)

    def test_stops_and_notifies_when_target_lv5_reached(self) -> None:
        st = _base_state(
            level=5,
            skills=[
                {"idx": 1, "lv": 1, "text": "s1"},
                {"idx": 2, "lv": 1, "text": "s2"},
                {"idx": 3, "lv": 1, "text": "s3"},
                {"idx": 4, "lv": 5, "text": "神词条"},
            ],
        )
        self.mod._step_enhance(st)
        self.assertFalse(self.mod.enhancing)
        self.assertEqual(len(self.notified), 1)
        self.assertIn("达标", self.notified[0][0])

    def test_cancels_reset_when_treasure_below_reserve(self) -> None:
        self.cfg.set("artifact_min_reset_treasure", 100, persist=False)
        st = _base_state(
            level=3,
            skills=[
                {"idx": 1, "lv": 2, "text": "s1"},
                {"idx": 2, "lv": 2, "text": "s2"},
                {"idx": 3, "lv": 1, "text": "s3"},
                {"idx": 4, "lv": 1, "text": "s4"},
            ],
            popups=[{
                "header": "Lvリセット確認",
                "body": "トレジャーの所持数 102 →97 リセットする",
                "check": {"selected": False, "box": _box(204, 698, 201, 42)},
                "ok": {"disabled": True, "box": _box(304, 771, 211, 54)},
                "cancel": {"box": _box(93, 771, 211, 54)},
                "close": None,
            }],
        )
        self.mod._step_enhance(st)
        self.assertFalse(self.mod.enhancing)
        # 应点击取消按钮而非勾选/OK
        self.assertEqual(len(self.fake_sess.clicks), 1)
        cx, _ = self.fake_sess.clicks[0]
        self.assertTrue(93 <= cx <= 304)
        self.assertEqual(len(self.notified), 1)

    def test_stops_if_page_leaves_locked_artifact_id(self) -> None:
        st = _base_state(hash="#artifact/detail/99999999/prev=list")
        self.mod._step_enhance(st)
        self.assertFalse(self.mod.enhancing)
        self.assertEqual(len(self.fake_sess.clicks), 0)

    def test_engine_main_target_isolates_artifact_tab(self) -> None:
        eng = UnifiedEngine(self.cfg, self.log)
        eng.artifact._bound = True
        eng.artifact.session.pin_target("T_ART")
        targets = [
            {"id": "T_ART", "url": "https://game.granbluefantasy.jp/#artifact/detail/16573525"},
            {"id": "T_BATTLE", "url": "https://game.granbluefantasy.jp/#raid_multi/555"},
        ]
        chosen = eng._select_main_target(targets)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["id"], "T_BATTLE")

        # 仅剩已绑定的圣遗物标签页时，主会话不抢占
        self.assertIsNone(eng._select_main_target([targets[0]]))

    def test_stats_bound_to_artifact_id_across_restarts_and_reset_on_switch(self) -> None:
        """同一圣遗物未达成目标前刷新/重启保持累计消耗；切换另一件圣遗物时自动重置。"""
        st1 = _base_state(hash="#artifact/detail/16573525/prev=list", level=1)
        self.mod._bound = True
        self.mod.session._client = type("C", (), {"alive": True})()  # noqa: SLF001
        self.mod._probe = lambda: st1  # type: ignore[method-assign]

        # 第一次启动并模拟消耗
        self.mod._enhancing = False
        ok, _ = self.mod.start_enhance()
        self.assertTrue(ok)
        self.mod.stats["enhances"] = 7
        self.mod.stats["resets"] = 2
        self.mod.stats["cups_used"] = 35
        self.mod.stats["treasure_used"] = 10
        self.mod._persist_stats()

        # 停止（例如刷新页面中断）后再重新启动同一圣遗物 → 消耗记录必须保留！
        self.mod.stop_enhance("页面刷新中断")
        ok2, _ = self.mod.start_enhance()
        self.assertTrue(ok2)
        self.assertEqual(self.mod.stats["enhances"], 7)
        self.assertEqual(self.mod.stats["resets"], 2)
        self.assertEqual(self.mod.stats["cups_used"], 35)
        self.assertEqual(self.mod.stats["treasure_used"], 10)

        # 切换到另一件圣遗物 ID → 自动重置为 0
        self.mod.stop_enhance("切换目标")
        st2 = _base_state(hash="#artifact/detail/99887766/prev=list", level=1)
        self.mod._probe = lambda: st2  # type: ignore[method-assign]
        ok3, _ = self.mod.start_enhance()
        self.assertTrue(ok3)
        self.assertEqual(self.mod.stats, {"enhances": 0, "resets": 0, "cups_used": 0, "treasure_used": 0})


class TestHubArtifactSettingsSync(unittest.TestCase):
    """回归测试：访问过「全局设定」页后，在圣遗物卡片切换目标词条/参数点开始强化不得被旧值覆盖。"""

    def setUp(self) -> None:
        import tkinter as tk
        from core.config import ARTIFACT_STRATEGIES, LOOP_JUMP_MODES
        from ui.hub_window import HubApp

        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.root = tk.Tk()
        self.root.withdraw()

        app = HubApp.__new__(HubApp)
        app.root = self.root
        app.config = self.cfg
        app._active_tab = "artifact"
        app._settings_built = True
        app._art_strat_label_by_key = {k: lbl for k, lbl in ARTIFACT_STRATEGIES}
        app._art_strat_key_by_label = {lbl: k for k, lbl in ARTIFACT_STRATEGIES}
        app._jump_mode_label_by_key = {k: lbl for k, lbl in LOOP_JUMP_MODES}
        app._art_skill_var = tk.IntVar(master=self.root, value=4)
        app._art_target_lv_var = tk.StringVar(master=self.root, value="Lv 5")
        app._art_strat_var = tk.StringVar(master=self.root, value=ARTIFACT_STRATEGIES[0][1])
        app._art_param_vars = {
            "artifact_min_cups": tk.StringVar(master=self.root, value="50"),
            "artifact_min_reset_treasure": tk.StringVar(master=self.root, value="50"),
        }
        # 模拟「全局设定」页已渲染并缓存了旧值 4 / 5 / 50
        app._setting_widgets = {
            "artifact_target_skill": tk.StringVar(master=self.root, value="4"),
            "artifact_target_level": tk.StringVar(master=self.root, value="5"),
            "artifact_strategy": tk.StringVar(master=self.root, value=ARTIFACT_STRATEGIES[0][1]),
            "artifact_min_cups": tk.StringVar(master=self.root, value="50"),
            "artifact_min_reset_treasure": tk.StringVar(master=self.root, value="50"),
        }
        self.app = app

    def tearDown(self) -> None:
        self.root.destroy()
        self._tmp.cleanup()

    def test_select_skill3_not_overwritten_on_start_commit(self) -> None:
        self.app._art_skill_var.set(3)
        self.app._on_artifact_skill_selected(3)
        self.app._art_target_lv_var.set("Lv 4")
        self.app._on_artifact_target_lv_selected()
        self.app._art_param_vars["artifact_min_cups"].set("88")

        # 模拟点「开始强化」前调用 _commit_all_settings()
        self.app._commit_all_settings()

        self.assertEqual(self.cfg.get("artifact_target_skill"), 3)
        self.assertEqual(self.cfg.get("artifact_target_level"), 4)
        self.assertEqual(self.cfg.get("artifact_min_cups"), 88)
        self.assertEqual(self.app._setting_widgets["artifact_target_skill"].get(), "3")
        self.assertEqual(self.app._setting_widgets["artifact_target_level"].get(), "4")
        self.assertEqual(self.app._setting_widgets["artifact_min_cups"].get(), "88")

    def test_stale_settings_cache_cannot_overwrite_from_superkey_tab(self) -> None:
        self.cfg.set("artifact_target_skill", 3, persist=False)
        self.app._setting_widgets["artifact_target_skill"].set("4")
        for tab_name in ("superkey", "artifact"):
            self.app._active_tab = tab_name
            self.app._commit_all_settings()
            self.assertEqual(self.cfg.get("artifact_target_skill"), 3)

    def test_settings_tab_commit_syncs_back_to_artifact_card(self) -> None:
        self.app._active_tab = "settings"
        self.app._setting_widgets["artifact_target_skill"].set("2")
        self.app._setting_widgets["artifact_min_cups"].set("120")

        self.app._commit_all_settings("settings")

        self.assertEqual(self.cfg.get("artifact_target_skill"), 2)
        self.assertEqual(self.app._art_skill_var.get(), 2)
        self.assertEqual(self.cfg.get("artifact_min_cups"), 120)
        self.assertEqual(self.app._art_param_vars["artifact_min_cups"].get(), "120")


if __name__ == "__main__":
    unittest.main()
