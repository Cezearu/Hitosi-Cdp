"""Phase 1 底座与 SuperKey 集成自测（零外部依赖，支持离线跑通）。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import ApiJsonEvent, BattleActionEvent, BattleStartEvent, NetworkBus
from core.session import GbfSession
from modules.superkey import SuperKeyModule


class FakeClient:
    def __init__(self, responses: dict[str, dict] | None = None, cur_hash: str = "#quest/supporter/1") -> None:
        self.alive = True
        self.responses = responses or {}
        self.cur_hash = cur_hash
        self.calls: list[tuple[str, dict]] = []

    def call(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        params = params or {}
        self.calls.append((method, params))
        if method == "Network.getResponseBody":
            rid = params["requestId"]
            return {"body": json.dumps(self.responses[rid]), "base64Encoded": False}
        if method == "Runtime.evaluate":
            return {"result": {"value": self.cur_hash}}
        return {}

    def evaluate(self, expression: str, timeout: float = 10.0):
        return self.cur_hash

    def close(self) -> None:
        self.alive = False


class Phase1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = Path(self._tmp.name) / "config.json"
        self.cfg = ConfigStore(self.cfg_path)
        self.log = LogBus(console=False)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_config_clamp_and_persist(self) -> None:
        changed = []
        self.cfg.subscribe(lambda k, v: changed.append((k, v)))
        # 超出上限被钳制
        saved = self.cfg.set("jump_delay_min", 99999)
        self.assertEqual(saved, 2000)
        self.assertEqual(changed[-1], ("jump_delay_min", 2000))
        # 重新加载仍一致
        cfg2 = ConfigStore(self.cfg_path)
        self.assertEqual(cfg2.get("jump_delay_min"), 2000)

    def test_logger_debug_gate(self) -> None:
        q = self.log.subscribe()
        self.log.debug_enabled = False
        self.log.debug("Core", "hidden")
        self.assertTrue(q.empty())
        self.log.debug_enabled = True
        self.log.debug("Core", "visible")
        entry = q.get_nowait()
        self.assertIn("visible", entry.format())

    def test_network_bus_parses_start_and_win(self) -> None:
        sess = GbfSession(self.cfg, self.log)
        fake = FakeClient(
            responses={
                "r1": {
                    "raid_id": 123456,
                    "quest_id": 946111,
                    "boss": {"param": [{"monster": "Lv325 天元たる六色の理", "cjs": "enemy_999001"}]},
                },
                "r2": {
                    "scenario": [{"cmd": "attack"}, {"cmd": "win", "is_last_raid": 1}],
                },
            }
        )
        sess._client = fake  # noqa: SLF001

        bus = NetworkBus(sess, self.log)
        starts: list[BattleStartEvent] = []
        actions: list[BattleActionEvent] = []
        apis: list[ApiJsonEvent] = []
        bus.subscribe_battle_start(starts.append)
        bus.subscribe_battle_action(actions.append)
        bus.subscribe_api_json(apis.append)
        bus.start()
        try:
            # 1. 静态资源应被忽略
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.requestWillBeSent",
                "params": {"requestId": "img1", "request": {"url": "https://game.granbluefantasy.jp/assets/a.png"}},
            })
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.loadingFinished",
                "params": {"requestId": "img1"},
            })

            # 2. start.json
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.requestWillBeSent",
                "params": {"requestId": "r1", "request": {"url": "https://game.granbluefantasy.jp/rest/multiraid/start.json"}},
            })
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.responseReceived",
                "params": {"requestId": "r1", "response": {"status": 200, "url": "https://game.granbluefantasy.jp/rest/multiraid/start.json"}},
            })
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.loadingFinished",
                "params": {"requestId": "r1"},
            })

            # 3. ability_result.json (WIN)
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.requestWillBeSent",
                "params": {"requestId": "r2", "request": {"url": "https://game.granbluefantasy.jp/rest/multiraid/ability_result.json", "postData": "{}"}},
            })
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.responseReceived",
                "params": {"requestId": "r2", "response": {"status": 200, "url": "https://game.granbluefantasy.jp/rest/multiraid/ability_result.json"}},
            })
            sess._on_cdp_event({  # noqa: SLF001
                "method": "Network.loadingFinished",
                "params": {"requestId": "r2"},
            })

            deadline = time.monotonic() + 2.0
            while (len(starts) < 1 or len(actions) < 1) and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            bus.stop()

        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0].boss_name, "Lv325 天元たる六色の理")
        self.assertEqual(starts[0].boss_img_id, "999001")
        self.assertEqual(bus.last_battle_start.raid_id, "123456")

        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].kind, "ability")
        self.assertTrue(actions[0].has_win)
        self.assertTrue(actions[0].is_last_raid)
        self.assertEqual(len(apis), 2)

    def test_captcha_highest_priority_and_owner_gate(self) -> None:
        pushed: list[str] = []
        guard = CaptchaGuard(self.cfg, self.log)
        guard.push_async = lambda text, force=False: pushed.append(text)  # type: ignore[method-assign]

        # 手动游玩（owner=None）：冻结但不推送
        blocked = guard.update(
            url="https://game.granbluefantasy.jp/#quest/supporter/1",
            hash_str="#quest/supporter/1",
            captcha_visible=True,
            owner=None,
        )
        self.assertTrue(blocked)
        self.assertTrue(guard.is_active)
        self.assertEqual(len(pushed), 0)

        # 自动化流程（owner=Loop）：立即推送一次，短时间内不重复推
        guard.update(
            url="https://game.granbluefantasy.jp/#quest/supporter/1",
            hash_str="#quest/supporter/1",
            captcha_visible=True,
            owner="Loop",
        )
        guard.update(
            url="https://game.granbluefantasy.jp/#quest/supporter/1",
            hash_str="#quest/supporter/1",
            captcha_visible=True,
            owner="Loop",
        )
        self.assertEqual(len(pushed), 1)
        self.assertTrue(pushed[0].startswith("[Hitosi-Loop]弹验证码啦！时间："))

        # 弹窗消失后复位
        blocked2 = guard.update(
            url="https://game.granbluefantasy.jp/#quest/supporter/1",
            hash_str="#quest/supporter/1",
            captcha_visible=False,
            owner="Loop",
        )
        self.assertFalse(blocked2)
        self.assertFalse(guard.is_active)

    def test_navigator_expected_hash_and_superkey_interrupt(self) -> None:
        sess = GbfSession(self.cfg, self.log)
        fake = FakeClient(cur_hash="#raid_multi/999")
        sess._client = fake  # noqa: SLF001

        guard = CaptchaGuard(self.cfg, self.log)
        nav = Navigator(sess, self.cfg, self.log, is_blocked=lambda: guard.is_active)
        sk = SuperKeyModule(sess, self.cfg, self.log, nav, guard)
        sk.start("attack")
        self.assertFalse(sk.is_interrupted())

        # expected_hash 不一致时不执行 Page.reload
        nav.reload(expected_hash="#raid_multi/111", delay_ms=0)
        reload_calls = [c for c in fake.calls if c[0] == "Page.reload"]
        self.assertEqual(len(reload_calls), 0)

        # expected_hash 一致时执行 Page.reload
        nav.reload(expected_hash="#raid_multi/999", delay_ms=0)
        reload_calls = [c for c in fake.calls if c[0] == "Page.reload"]
        self.assertEqual(len(reload_calls), 1)
        # 导航期间 SuperKey 自动避让
        self.assertTrue(sk.is_interrupted())

        # 取消导航静默窗后恢复，但验证码一旦出现立刻冻结
        nav.cancel_pending()
        self.assertFalse(sk.is_interrupted())
        guard.push_async = lambda text, force=False: None  # type: ignore[method-assign]
        guard.update(
            url="https://game.granbluefantasy.jp/#quest/supporter/1",
            hash_str="#quest/supporter/1",
            captcha_visible=True,
            owner="SuperKey",
        )
        self.assertTrue(sk.is_interrupted())

    def test_session_no_deadlock_on_runtime_enable_event(self) -> None:
        """回归测试：Runtime.enable 期间模拟 cdp-reader 并发回调事件 + GUI 读取 connected，绝不死锁。"""
        import threading
        from unittest.mock import patch

        sess = GbfSession(self.cfg, self.log)
        gui_reads: list[bool] = []
        event_done = threading.Event()

        class ConcurrentMockClient:
            def __init__(self, ws_url: str) -> None:
                self.ws_url = ws_url
                self.alive = False
                self._listeners = []

            def add_event_listener(self, fn) -> None:
                self._listeners.append(fn)

            def connect(self, timeout: float = 8.0) -> None:
                self.alive = True

            def close(self) -> None:
                self.alive = False

            def call(self, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
                if method == "Runtime.enable":
                    # 模拟 Chrome：在 Runtime.enable 返回前，cdp-reader 线程先派发事件；
                    # 同时模拟 GUI 主线程读取 sess.connected
                    def reader_thread() -> None:
                        for fn in list(self._listeners):
                            fn({"method": "Runtime.executionContextCreated", "params": {"context": {"id": 1}}})
                            fn({"method": "Page.navigatedWithinDocument", "params": {"url": "https://game.granbluefantasy.jp/#mypage"}})
                        gui_reads.append(sess.connected)
                        event_done.set()

                    t = threading.Thread(target=reader_thread, daemon=True)
                    t.start()
                    # 如果这里死锁，wait 会直接超时失败
                    assert event_done.wait(2.0), "deadlock detected during Runtime.enable!"
                return {}

        fake_target = {
            "id": "DEADLOCK_TEST_1234",
            "type": "page",
            "url": "https://game.granbluefantasy.jp/#mypage",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1",
        }
        with patch("core.session.discover_target", return_value=fake_target), \
             patch("core.session.CdpClient", ConcurrentMockClient):
            client = sess.ensure_connected()
            self.assertTrue(sess.connected)
            self.assertEqual(len(gui_reads), 1)
            self.assertEqual(sess.current_hash, "#mypage")
            client.close()

    def test_ui_smoke(self) -> None:
        """实例化主窗口和悬浮条、切换全部 Tab、未回车切页自动保存参数并干净销毁。"""
        from core.tray import ensure_default_ico
        from ui.hub_window import HubApp

        ico = ensure_default_ico(Path(self._tmp.name) / "app.ico")
        self.assertTrue(ico.exists())
        self.assertGreater(ico.stat().st_size, 50)

        engine = UnifiedEngine(self.cfg, self.log)
        engine.start = MagicMock()  # type: ignore[method-assign]
        engine.stop = MagicMock()  # type: ignore[method-assign]

        app = HubApp(engine, self.cfg, self.log, base_dir=Path(self._tmp.name), enable_tray=False)
        try:
            for key, _, _ in HubApp.TABS:
                app._switch_tab(key)  # noqa: SLF001
            # 模拟在全局设定输入框修改值后，不按回车直接切到别的 Tab → 应自动提交并落盘
            app._switch_tab("settings")  # noqa: SLF001
            var = app._setting_widgets["jump_delay_min"]  # noqa: SLF001
            var.set("222")
            app._switch_tab("superkey")  # noqa: SLF001
            self.assertEqual(self.cfg.get("jump_delay_min"), 222)
            # 重新从磁盘读取验证已持久化
            self.assertEqual(ConfigStore(self.cfg_path).get("jump_delay_min"), 222)

            app._refresh_ui()  # noqa: SLF001
            app.root.update()
        finally:
            app.hotkeys.stop()
            app.root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
