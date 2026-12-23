"""针对 2026-12-09 Code Review 核实缺陷的回归测试套件。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.cdp import CdpClient, CdpError
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, NetworkBus
from core.raid_db import RaidCatalog
from core.session import GbfSession
from modules.artifact import ArtifactEnhanceModule, decide_artifact_action
from modules.autojoin import AutoJoinModule
from modules.farm_stats import FarmStatsModule
from modules.loop import LoopModule
from modules.special_drops import SpecialDropsModule
from modules.superkey import BattleCtx, SuperKeyModule


class _NavFakeClient:
    def __init__(self, *, nav_result: dict | None = None, on_eval=None) -> None:
        self.alive = True
        self.calls: list[tuple[str, dict]] = []
        self._nav_result = nav_result if nav_result is not None else {"frameId": "F1"}
        self._on_eval = on_eval

    def call(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        self.calls.append((method, params or {}))
        if method == "Page.navigate":
            return dict(self._nav_result)
        if method == "Runtime.evaluate":
            val = self._on_eval() if self._on_eval else ""
            return {"result": {"value": val}}
        return {}

    def evaluate(self, expression: str, timeout: float = 10.0):
        return self._on_eval() if self._on_eval else ""

    def send(self, method: str, params: dict | None = None) -> None:
        self.calls.append((method, params or {}))


class TestCdpAndThreadResilience(unittest.TestCase):
    def test_cdp_write_frame_after_close_raises_cdp_error_not_assertion(self) -> None:
        c = CdpClient("ws://127.0.0.1:9222/devtools/page/fake")
        c.close()
        with self.assertRaises(CdpError):
            c.send("Page.reload")
        with self.assertRaises(CdpError):
            c._write_frame(0x1, b"{}")  # noqa: SLF001

    def test_engine_loop_recovers_from_unexpected_exception_and_stops_on_5_fatals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = ConfigStore(Path(td) / "config.json")
            log = LogBus(console=False)
            eng = UnifiedEngine(cfg, log)
            pushed: list[str] = []
            eng.captcha.push_async = lambda text, **kw: pushed.append(text)  # type: ignore[method-assign]

            calls = {"n": 0}

            def flaky_step() -> None:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise KeyError("simulated dom change")
                eng._running = False  # noqa: SLF001

            eng._step = flaky_step  # type: ignore[method-assign]
            eng._running = True  # noqa: SLF001
            eng._loop()  # noqa: SLF001
            # 第一次未预期 KeyError 后应自愈继续跑第二次，而非直接崩溃
            self.assertEqual(calls["n"], 2)
            self.assertEqual(pushed, [])

            # 连续 5 次未预期异常应熔断停止并触发通知
            eng._step = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
            eng._running = True  # noqa: SLF001
            orig_sleep = time.sleep
            try:
                time.sleep = lambda _s: None  # type: ignore[assignment]
                eng._loop()  # noqa: SLF001
            finally:
                time.sleep = orig_sleep  # type: ignore[assignment]
            self.assertFalse(eng._running)  # noqa: SLF001
            self.assertEqual(len(pushed), 1)

    def test_network_bus_worker_survives_unexpected_exception(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = ConfigStore(Path(td) / "config.json")
            log = LogBus(console=False)
            sess = GbfSession(cfg, log)
            bus = NetworkBus(sess, log)
            seen: list[str] = []

            def fake_process(rec: dict) -> None:
                if rec.get("rid") == "bad":
                    raise KeyError("malformed payload")
                seen.append(str(rec.get("rid")))

            bus._process_record = fake_process  # type: ignore[method-assign]
            bus.start()
            try:
                bus._queue.put_nowait({"rid": "bad", "path": "/bad"})  # noqa: SLF001
                bus._queue.put_nowait({"rid": "good", "path": "/good"})  # noqa: SLF001
                deadline = time.monotonic() + 2.0
                while "good" not in seen and time.monotonic() < deadline:
                    time.sleep(0.02)
            finally:
                bus.stop()
            self.assertEqual(seen, ["good"])


class TestCorruptDataBackup(unittest.TestCase):
    def test_corrupt_files_are_backed_up_before_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = LogBus(console=False)

            # 1. ConfigStore 截断 JSON
            cfg_path = root / "config.json"
            cfg_path.write_text("{broken json", encoding="utf-8")
            cfg = ConfigStore(cfg_path)
            self.assertTrue(cfg.last_load_warning)
            self.assertTrue(list(root.glob("config.corrupt-*.json")))

            guard = CaptchaGuard(cfg, log)

            # 2. FarmStatsModule 字段转型失败（ap="abc"）不崩溃且留备份
            farm_path = root / "farm_stats.json"
            farm_path.write_text(
                json.dumps({"farmToday": {"date": "2026-12-09", "ap": "abc"}}),
                encoding="utf-8",
            )
            FarmStatsModule(farm_path, cfg, log, guard)
            self.assertTrue(list(root.glob("farm_stats.corrupt-*.json")))

            # 3. SpecialDropsModule 字段转型失败不崩溃且留备份
            sd_path = root / "special_drops.json"
            sd_path.write_text(
                json.dumps({"questStats": {"305171": {"total": "not_an_int"}}}),
                encoding="utf-8",
            )
            SpecialDropsModule(sd_path, log)
            self.assertTrue(list(root.glob("special_drops.corrupt-*.json")))

            # 4. RaidCatalog 截断 JSON 不崩溃且留备份
            rdb_path = root / "raid_catalog.json"
            rdb_path.write_text("[not a dict]", encoding="utf-8")
            RaidCatalog(rdb_path, logger=log)
            self.assertTrue(list(root.glob("raid_catalog.corrupt-*.json")))


class TestGuardsAndGameplayFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.log = LogBus(console=False)
        self.captcha = CaptchaGuard(self.cfg, self.log)
        self.sess = GbfSession(self.cfg, self.log)
        self.net = NetworkBus(self.sess, self.log)
        self.nav = Navigator(
            self.sess,
            self.cfg,
            self.log,
            self.net,
            is_blocked=lambda: self.captcha.is_active,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bp_override_respects_stop_and_navigating(self) -> None:
        sk = SuperKeyModule(self.sess, self.cfg, self.log, self.nav, self.captcha, network=self.net)
        sk.stop("pre-stop")
        sk._bp_stop_requested = False  # noqa: SLF001
        sk._bp_override_enabled = True  # noqa: SLF001
        # 允许在 SuperKey 未启用时执行补豆
        self.assertFalse(sk.is_interrupted())
        # 补豆期间按 F8 停止必须立即打断
        sk.stop("F8")
        self.assertTrue(sk.is_interrupted())
        # 补豆期间触发导航也必须立即打断
        sk._bp_stop_requested = False  # noqa: SLF001
        self.nav._navigating_until = time.monotonic() + 5.0  # noqa: SLF001
        self.assertTrue(sk.is_interrupted())

    def test_captcha_freezes_on_any_page_and_during_ready_tap(self) -> None:
        sk = SuperKeyModule(self.sess, self.cfg, self.log, self.nav, self.captcha, network=self.net)
        sk.start("attack")
        ctx = BattleCtx("#raid_multi/999")
        ctx.state = BattleCtx.READY_TAP
        sk.active_battle = ctx
        fake = _NavFakeClient(
            on_eval=lambda: json.dumps({
                "hash": "#raid_multi/999",
                "href": "https://game.granbluefantasy.jp/#raid_multi/999",
                "ready": True,
                "tap": {"x": 100, "y": 100, "w": 100, "h": 100},
                "auto": False,
                "captcha": True,
                "vw": 600,
                "vh": 900,
            })
        )
        self.sess._client = fake  # noqa: SLF001
        sk.step_ready_tap()
        self.assertTrue(self.captcha.is_active)
        # 绝不能发出鼠标点击
        mouse_calls = [m for m, _ in fake.calls if m == "Input.dispatchMouseEvent"]
        self.assertEqual(mouse_calls, [])

    def test_navigator_rejects_error_text_and_checks_captcha_after_fetch_hash(self) -> None:
        fake = _NavFakeClient(nav_result={"errorText": "net::ERR_ABORTED"})
        self.sess._client = fake  # noqa: SLF001
        ok = self.nav.jump_now("https://game.granbluefantasy.jp/#quest/assist", reason="test")
        self.assertFalse(ok)
        self.assertEqual(self.sess.current_url, "")

        # fetch_hash 阻塞期间弹验证码 → 不得继续发 Page.navigate
        def trigger_captcha() -> str:
            self.captcha.update(
                url="https://game.granbluefantasy.jp/#quest/supporter/1/1",
                hash_str="#quest/supporter/1/1",
                captcha_visible=True,
                owner="Loop",
            )
            return "#result_multi/123"

        fake2 = _NavFakeClient(on_eval=trigger_captcha)
        self.sess._client = fake2  # noqa: SLF001
        gen = self.nav._next_gen(guard_s=2.0)  # noqa: SLF001
        self.nav._result_ev.set()  # noqa: SLF001
        self.nav._wait_result_and_jump(gen, "https://game.granbluefantasy.jp/#quest/supporter/1/1", 0, 1.0)  # noqa: SLF001
        nav_calls = [m for m, _ in fake2.calls if m == "Page.navigate"]
        self.assertEqual(nav_calls, [])

    def test_artifact_target_lv_cap_and_fail_closed(self) -> None:
        # 目标 Lv4 且词条已 Lv3 时只需升到 Lv4，不再白买 Lv5
        self.assertEqual(decide_artifact_action(3, 3, 4, "two_stage"), ("enhance", 4))
        # 目标 Lv4 且词条 Lv2 时仍需升到 Lv5（保留现有语义）
        self.assertEqual(decide_artifact_action(3, 2, 4, "two_stage"), ("enhance", 5))
        # 目标 Lv2 且当前 Lv1 时只需升到 Lv2
        self.assertEqual(decide_artifact_action(1, 1, 2, "two_stage"), ("enhance", 2))
        self.assertEqual(decide_artifact_action(3, 1, 2, "two_stage"), ("enhance", 4))

        # 武器杯余量无法解析时 fail-closed 停机
        art = ArtifactEnhanceModule(self.sess, self.cfg, self.log, self.captcha)
        art._bound = True  # noqa: SLF001
        art._enhancing = True  # noqa: SLF001
        art._locked_artifact_id = "16573525"  # noqa: SLF001
        art.cup_count = -1
        art._sleep_interruptible = lambda _s: None  # type: ignore[method-assign]
        st = {
            "hash": "#artifact/detail/16573525/prev=list",
            "vw": 600,
            "vh": 900,
            "safeTop": 40,
            "safeBottom": 880,
            "level": 1,
            "skills": [
                {"idx": 1, "lv": 1, "text": "s1"},
                {"idx": 2, "lv": 1, "text": "s2"},
                {"idx": 3, "lv": 1, "text": "s3"},
                {"idx": 4, "lv": 1, "text": "s4"},
            ],
            "select": {
                "idx": 1,
                "options": [{"v": "3", "t": "Lv 1 → 2"}, {"v": "9", "t": "Lv 1 → 3"}],
                "previewText": "truncated text without cup count Lv 1 → 3",
                "box": {"x": 100, "y": 400, "w": 160, "h": 40, "inSafeView": True, "unobstructed": True},
            },
            "useMat": {"disabled": False, "box": {"x": 200, "y": 500, "w": 160, "h": 40, "inSafeView": True, "unobstructed": True}},
            "popups": [],
        }
        art._step_enhance(st)  # noqa: SLF001
        self.assertFalse(art.enhancing)

    def test_autojoin_traffic_jam_survives_empty_hash_and_retreat_rolls_back(self) -> None:
        tracker = BattleTracker(self.net)
        sk = SuperKeyModule(self.sess, self.cfg, self.log, self.nav, self.captcha, network=self.net)
        aj = AutoJoinModule(
            self.sess, self.net, self.nav, self.cfg, self.log, self.captcha, sk, tracker=tracker
        )

        # 1. 空 hash（F5 瞬间）不应清空堵车状态
        aj._traffic_jam_url = "https://game.granbluefantasy.jp/#quest/supporter_raid/111/222/1/3/0/7"  # noqa: SLF001
        aj._traffic_jam_since = time.monotonic()  # noqa: SLF001
        aj._traffic_jam_settled_ids.add("9001")  # noqa: SLF001
        aj._on_hash_changed("#quest/supporter_raid/111/222/1/3/0/7", "")  # noqa: SLF001
        self.assertTrue(aj._traffic_jam_url)  # noqa: SLF001
        self.assertIn("9001", aj._traffic_jam_settled_ids)  # noqa: SLF001

        # 2. 延迟回河道不应把已抢入的新场次踢出
        self.assertFalse(aj._is_same_or_non_battle_hash("#raid_multi/22222", "11111"))  # noqa: SLF001
        self.assertFalse(aj._is_same_or_non_battle_hash("#quest/supporter_raid/22222/305171/1/3/0/7", "11111"))  # noqa: SLF001
        self.assertTrue(aj._is_same_or_non_battle_hash("#raid_multi/11111", "11111"))  # noqa: SLF001

        # 3. 撤退跳转失败应回滚 retreat_triggered
        aj.cfg_delay = 0
        self.cfg.set("custom_retreat_delay_min", 0, persist=False)
        self.cfg.set("custom_retreat_delay_max", 0, persist=False)
        self.cfg.set("aj_lockout_buffer_enabled", False, persist=False)
        cst = aj._get_custom_state("11111")  # noqa: SLF001
        cst["retreat_triggered"] = True
        self.nav.jump_now = lambda *a, **kw: False  # type: ignore[method-assign]
        aj._schedule_custom_retreat(  # noqa: SLF001
            cur_id="11111",
            boss_label="TestBoss",
            cur_turns=1,
            req_turns=1,
            cur_honor=1000000,
            req_honor=500000,
        )
        self.assertFalse(cst["retreat_triggered"])

    def test_loop_result_stuck_respects_result_wait_timeout(self) -> None:
        self.cfg.set("loop_target_url", "https://game.granbluefantasy.jp/#quest/supporter/305171/1", persist=False)
        self.cfg.set("loop_enabled", True, persist=False)
        self.cfg.set("result_wait_timeout_ms", 6000, persist=False)
        loop = LoopModule(self.sess, self.net, self.nav, self.cfg, self.log, self.captcha)
        jumped: list[str] = []
        self.nav.jump_single = lambda url, **kw: jumped.append(url)  # type: ignore[method-assign]

        # 滞留 4.0s（> 旧 3.0s，但 < 配置的 6.0s）不得盲跳
        loop._result_entered_at = time.monotonic() - 4.0  # noqa: SLF001
        loop._handle_result_stuck("#result_multi/55555")  # noqa: SLF001
        self.assertEqual(jumped, [])

        # 超过 6.0s 才触发兜底补跳
        loop._result_entered_at = time.monotonic() - 6.5  # noqa: SLF001
        loop._handle_result_stuck("#result_multi/55555")  # noqa: SLF001
        self.assertEqual(len(jumped), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
