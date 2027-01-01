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

    def test_logger_retention_and_cleanup(self) -> None:
        import datetime
        log_dir = Path(self._tmp.name) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.date.today()
        old_tag = (today - datetime.timedelta(days=23)).strftime("%Y%m%d")
        recent_tag = (today - datetime.timedelta(days=2)).strftime("%Y%m%d")
        today_tag = today.strftime("%Y%m%d")
        old1 = log_dir / f"hitosi_{old_tag}.log"
        old2 = log_dir / f"hitosi_{old_tag}.log.1"
        recent = log_dir / f"hitosi_{recent_tag}.log"
        unrelated = log_dir / "other.log"
        for f in (old1, old2, recent, unrelated):
            f.write_text("x\n", encoding="utf-8")
        today_file = log_dir / f"hitosi_{today_tag}.log"
        bus = LogBus(log_file=today_file, retention_days=7)
        removed = bus.cleanup_old_logs(today=today)
        self.assertFalse(old1.exists())
        self.assertFalse(old2.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(unrelated.exists())
        self.assertGreaterEqual(removed, 0)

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

        app = HubApp(engine, self.cfg, self.log, base_dir=Path(self._tmp.name), enable_tray=False, enable_hotkeys=False, start_engine=False)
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

            # 验证 SuperKey 面板「实时动态」(mini_log) 仅输出 SuperKey 相关日志，full_log 保留全量
            self.log.info("SuperKey", "仅SuperKey可见测试")
            self.log.info("Loop", "周回测试日志")
            self.log.info("AutoCollect", "收菜测试日志")
            self.log.info("Network:main", "网络测试日志")
            app._drain_logs()  # noqa: SLF001
            mini_text = app.mini_log.get("1.0", "end")
            full_text = app.full_log.get("1.0", "end")
            self.assertIn("仅SuperKey可见测试", mini_text)
            self.assertNotIn("周回测试日志", mini_text)
            self.assertNotIn("收菜测试日志", mini_text)
            self.assertNotIn("网络测试日志", mini_text)
            for msg in ("仅SuperKey可见测试", "周回测试日志", "收菜测试日志", "网络测试日志"):
                self.assertIn(msg, full_text)
        finally:
            app.hotkeys.stop()
            app.root.destroy()

    def _make_superkey(self) -> tuple[GbfSession, NetworkBus, Navigator, SuperKeyModule]:
        sess = GbfSession(self.cfg, self.log)
        net = NetworkBus(sess, self.log)
        cap = CaptchaGuard(self.cfg, self.log)
        nav = Navigator(sess, self.cfg, self.log, network=net, is_blocked=lambda: cap.is_active)
        sk = SuperKeyModule(sess, self.cfg, self.log, nav, cap, network=net)
        sk.dry_run = True
        return sess, net, nav, sk

    def test_superkey_timer_graceful_stop_outside_raid(self) -> None:
        """定时结束时若不在战斗中（且非刚点完 OK），直接停止 SuperKey。"""
        sess, _net, _nav, sk = self._make_superkey()
        sess.update_location(hash_str="#quest/supporter/980521/5")
        sk.start("attack")
        sk.on_page_info({"page": "supporter", "hash": "#quest/supporter/980521/5"})
        self.assertTrue(sk.request_graceful_stop("定时到"))
        self.assertFalse(sk.enabled)
        self.assertFalse(sk.is_draining)

    def test_superkey_timer_graceful_stop_waits_ready_and_finishes_on_leave_or_signals(self) -> None:
        """定时结束时若卡在 READY 或战斗中（仅Auto / FullAuto），继续收尾直至确认结束。"""
        # 1. attack 模式卡在 READY：到期后继续连点 READY，离开战斗页才彻底停止，且不误点新选人页 OK
        sess, _net, _nav, sk = self._make_superkey()
        sk.click = MagicMock()  # type: ignore[method-assign]
        sk._phase1 = MagicMock()  # type: ignore[method-assign]
        sk._phase2 = MagicMock()  # type: ignore[method-assign]
        sess.update_location(hash_str="#raid_multi/55001122")
        sk.start("attack")
        sk.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/55001122",
            "ready": True,
            "auto": False,
            "tap": {"x": 100, "y": 200, "w": 80, "h": 80},
            "vw": 1280,
            "vh": 720,
        })
        self.assertFalse(sk.request_graceful_stop("定时到"))
        self.assertTrue(sk.enabled)
        self.assertTrue(sk.is_draining)

        # 收尾期间继续触发 READY 点击（真实引擎在 READY_TAP 态调用 step_ready_tap）
        self.assertTrue(sk.is_in_ready_tap())
        sk._phase2.reset_mock()  # type: ignore[attr-defined]
        sess.eval_json = MagicMock(return_value={  # type: ignore[method-assign]
            "hash": "#raid_multi/55001122",
            "ready": True,
            "auto": False,
            "tap": {"x": 100, "y": 200, "w": 80, "h": 80},
            "vw": 1280,
            "vh": 720,
        })
        sk.step_ready_tap()
        self.assertTrue(sk.enabled)
        sk._phase2.assert_called_once()  # type: ignore[attr-defined]

        # 跳回选人页（周回自动结算跳）→ 立刻停止且不点选人页 OK
        sess.update_location(hash_str="#quest/supporter/980521/5")
        sk.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/980521/5",
            "ok": {"x": 500, "y": 500, "w": 100, "h": 40},
        })
        self.assertFalse(sk.enabled)
        self.assertFalse(sk.is_draining)
        sk._phase1.assert_not_called()  # type: ignore[attr-defined]

        # 2. full 模式多 Wave：中途 Wave WIN 不停，终局 is_last_raid WIN 才停
        sess2, _net2, _nav2, sk2 = self._make_superkey()
        sess2.update_location(hash_str="#raid/770011")
        sk2.start("full")
        sk2.on_page_info({
            "page": "raid",
            "hash": "#raid/770011",
            "ready": False,
            "wave": {"isWave": True, "current": 1, "max": 2},
        })
        self.assertFalse(sk2.request_graceful_stop("定时到"))
        sk2._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/raid/normal_attack_result.json",
            kind="attack",
            has_win=True,
            is_last_raid=False,
            scenario=[{"cmd": "win", "is_last_raid": 0}],
            raw={},
            raid_id="770011",
        ))
        self.assertTrue(sk2.enabled)
        self.assertTrue(sk2.is_draining)

        sk2._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/raid/normal_attack_result.json",
            kind="attack",
            has_win=True,
            is_last_raid=True,
            scenario=[{"cmd": "win", "is_last_raid": 1}],
            raw={},
            raid_id="770011",
        ))
        self.assertFalse(sk2.enabled)
        self.assertFalse(sk2.is_draining)

        # 3. 团灭 / redirect / 结束弹窗 / 后台收菜结算 / 切换副本 / 手动 F8 停止
        for trigger_fn in (
            lambda s: s._on_battle_action(BattleActionEvent(  # noqa: SLF001
                url="https://game.granbluefantasy.jp/rest/multiraid/normal_attack_result.json",
                kind="attack", has_win=False, is_last_raid=False,
                scenario=[{"cmd": "lose"}], raw={}, raid_id="880011", has_lose=True,
            )),
            lambda s: s._on_battle_action(BattleActionEvent(  # noqa: SLF001
                url="https://game.granbluefantasy.jp/rest/multiraid/ability_result.json",
                kind="ability", has_win=False, is_last_raid=False,
                scenario=[], raw={"redirect": "#result_multi/880011"}, raid_id="880011",
            )),
            lambda s: s.on_page_info({
                "page": "raid", "hash": "#raid_multi/880011",
                "popupHeader": "確認", "popupBody": "このマルチバトルは終了しました。",
            }),
            lambda s: s.on_external_raid_finished("880011"),
            lambda s: s._on_hash_changed("#raid_multi/880011", "#raid_multi/999999"),  # noqa: SLF001
            lambda s: s.stop("F8"),
        ):
            sess3, _net3, _nav3, sk3 = self._make_superkey()
            sess3.update_location(hash_str="#raid_multi/880011")
            sk3.start("full")
            sk3.on_page_info({"page": "raid", "hash": "#raid_multi/880011", "ready": False})
            self.assertFalse(sk3.request_graceful_stop("定时到"))
            self.assertTrue(sk3.is_draining)
            trigger_fn(sk3)
            self.assertFalse(sk3.enabled)
            self.assertFalse(sk3.is_draining)

    def test_superkey_timer_graceful_stop_just_clicked_ok(self) -> None:
        """刚点完选人页 OK 正在进本瞬间定时到：等待进本并完成该场后停止，绝不重新点 OK。"""
        sess, _net, _nav, sk = self._make_superkey()
        sk._phase1 = MagicMock()  # type: ignore[method-assign]
        sess.update_location(hash_str="#quest/supporter/980521/5")
        sk.start("attack")
        sk._last_page = "supporter"  # noqa: SLF001
        sk._supporter_ok_clicked = True  # noqa: SLF001
        sk._last_ok_at = time.monotonic()  # noqa: SLF001

        self.assertFalse(sk.request_graceful_stop("定时到"))
        self.assertTrue(sk.is_draining)
        # 仍在选人页加载期间不会再次点 OK
        sk.on_page_info({"page": "supporter", "hash": "#quest/supporter/980521/5", "ok": {"x": 1, "y": 1, "w": 10, "h": 10}})
        sk._phase1.assert_not_called()  # type: ignore[attr-defined]
        self.assertTrue(sk.enabled)

        # 进本后正常等待结束，离开后停止
        sess.update_location(hash_str="#raid/661122")
        sk.on_page_info({"page": "raid", "hash": "#raid/661122", "ready": True})
        self.assertTrue(sk.enabled)
        self.assertTrue(sk.is_draining)

        sess.update_location(hash_str="#result/661122")
        sk.on_page_info({"page": "other", "hash": "#result/661122"})
        self.assertFalse(sk.enabled)
        self.assertFalse(sk.is_draining)

    def test_superkey_full_button_score_no_clip_scales_and_throttles(self) -> None:
        """FULL 像素检测采用无 clip 整屏截图 + 视口缩放换算，A 出去时跳过，且亮起后降频到 2s。"""
        import base64
        import struct
        import zlib
        from core.pngmini import decode_png, png_rect_average_rgb

        def make_png_with_rect(
            w: int,
            h: int,
            bg: tuple[int, int, int],
            rect: tuple[int, int, int, int],
            fg: tuple[int, int, int],
            *,
            rgba: bool = False,
            filter_cycle: bool = False,
        ) -> bytes:
            def chunk(ctype: bytes, data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

            rx0, ry0, rx1, ry1 = rect
            bpp = 4 if rgba else 3
            ctype_flag = 6 if rgba else 2
            ihdr = struct.pack(">IIBBBBB", w, h, 8, ctype_flag, 0, 0, 0)
            raw_rows = bytearray()
            prev = bytearray(w * bpp)
            for y in range(h):
                cur = bytearray()
                for x in range(w):
                    r, g, b = fg if (rx0 <= x < rx1 and ry0 <= y < ry1) else bg
                    if rgba:
                        cur.extend((r, g, b, 255))
                    else:
                        cur.extend((r, g, b))
                ftype = (y % 5) if filter_cycle else 0
                raw_rows.append(ftype)
                if ftype == 0:
                    raw_rows.extend(cur)
                elif ftype == 1:
                    for i in range(len(cur)):
                        left = cur[i - bpp] if i >= bpp else 0
                        raw_rows.append((cur[i] - left) & 0xFF)
                elif ftype == 2:
                    for i in range(len(cur)):
                        raw_rows.append((cur[i] - prev[i]) & 0xFF)
                elif ftype == 3:
                    for i in range(len(cur)):
                        left = cur[i - bpp] if i >= bpp else 0
                        raw_rows.append((cur[i] - ((left + prev[i]) >> 1)) & 0xFF)
                elif ftype == 4:
                    for i in range(len(cur)):
                        a = cur[i - bpp] if i >= bpp else 0
                        b = prev[i]
                        c = prev[i - bpp] if i >= bpp else 0
                        p = a + b - c
                        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                        pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                        raw_rows.append((cur[i] - pr) & 0xFF)
                prev = cur
            idat = zlib.compress(bytes(raw_rows))
            return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")

        # 模拟 1.5x DPI/zoom：视口宽 200，实际截图宽 300；按钮视口坐标 (20, 40, 40, 20) -> 像素 (30..90, 60..90)
        # 按钮内部 70%×55% 区域为暖金色 (206, 167, 88)，周边背景为暗紫 (40, 35, 50)
        png_bytes = make_png_with_rect(
            300,
            160,
            bg=(40, 35, 50),
            rect=(30, 60, 90, 90),
            fg=(206, 167, 88),
            rgba=True,
            filter_cycle=True,
        )
        # 交叉校验：png_rect_average_rgb 在 5 种滤波与 RGBA 下结果与整图解码完全一致
        dw, dh, drgb = decode_png(png_bytes)
        self.assertEqual((dw, dh), (300, 160))
        rect_avg, rect_bright = png_rect_average_rgb(png_bytes, 39, 68, 81, 84)
        self.assertEqual(rect_avg, (206, 167, 88))
        self.assertEqual(rect_bright, 154)

        png_b64 = base64.b64encode(png_bytes).decode("ascii")
        sess, _net, _nav, sk = self._make_superkey()
        fake = FakeClient(cur_hash="#raid_multi/777")
        orig_call = fake.call

        def fake_call(method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
            res = orig_call(method, params, timeout)
            if method == "Page.captureScreenshot":
                return {"data": png_b64}
            return res

        fake.call = fake_call  # type: ignore[method-assign]
        sess._client = fake  # noqa: SLF001

        rgb, bright = sk.full_button_score(
            {"x": 20.0, "y": 40.0, "w": 40.0, "h": 20.0, "sx": 999.0, "sy": 999.0},
            viewport_w=200.0,
        )
        self.assertEqual(rgb, (206, 167, 88))
        self.assertEqual(bright, 154)
        shot_calls = [p for m, p in fake.calls if m == "Page.captureScreenshot"]
        self.assertEqual(len(shot_calls), 1)
        # 严禁带 clip 参数（防止 Chrome 闪屏与 CSS zoom 坐标偏移）
        self.assertNotIn("clip", shot_calls[0])

        # 按钮完全滚出视口外时安全返回 0（外层 bright < 30 跳过，绝不误点）
        out_rgb, out_bright = sk.full_button_score(
            {"x": 20.0, "y": -50.0, "w": 40.0, "h": 20.0},
            viewport_w=200.0,
        )
        self.assertEqual((out_rgb, out_bright), ((0, 0, 0), 0))

        # 验证 _handle_raid：attackDispatched=True 跳过截图；full_state=='on' 后 0.6s 内不再截图，满 2s 才复查
        fake.calls.clear()
        sess.update_location(hash_str="#raid_multi/777")
        sk.start("full")
        full_box = {"x": 20.0, "y": 40.0, "w": 40.0, "h": 20.0, "sx": 0.0, "sy": 0.0}
        # 先进入 FIGHTING 态
        sk.on_page_info({"page": "raid", "hash": "#raid_multi/777", "ready": False, "full": full_box, "vw": 200.0})
        ctx = sk.active_battle
        assert ctx is not None
        ctx.full_vis_since = time.monotonic() - 1.0

        # 已 A 出去时不截图
        sk.on_page_info({"page": "raid", "hash": "#raid_multi/777", "ready": False, "full": full_box, "vw": 200.0, "attackDispatched": True})
        self.assertEqual(len([m for m, _ in fake.calls if m == "Page.captureScreenshot"]), 0)

        # 未 A 出去且 full_state 未亮：首次检测触发截图并置 full_state="on"
        sk.on_page_info({"page": "raid", "hash": "#raid_multi/777", "ready": False, "full": full_box, "vw": 200.0, "attackDispatched": False})
        self.assertEqual(len([m for m, _ in fake.calls if m == "Page.captureScreenshot"]), 1)
        self.assertEqual(ctx.full_state, "on")

        # 仅过 0.6s（< 2.0s）不触发第二次截图
        ctx.full_probe_at = time.monotonic() - 0.6
        sk.on_page_info({"page": "raid", "hash": "#raid_multi/777", "ready": False, "full": full_box, "vw": 200.0, "attackDispatched": False})
        self.assertEqual(len([m for m, _ in fake.calls if m == "Page.captureScreenshot"]), 1)

        # 超过 2.0s 后允许降频复查，且复查仍保持 full_state="on"
        ctx.full_probe_at = time.monotonic() - 2.1
        sk.on_page_info({"page": "raid", "hash": "#raid_multi/777", "ready": False, "full": full_box, "vw": 200.0, "attackDispatched": False})
        self.assertEqual(len([m for m, _ in fake.calls if m == "Page.captureScreenshot"]), 2)
        self.assertEqual(ctx.full_state, "on")

    def test_superkey_phase2_stays_inside_safe_tap_region(self) -> None:
        """READY 连点严格内缩在 .main-tap-area 中央安全区，绝不误点左侧 Mobage 栏或底部导航栏。"""
        from modules.superkey import BattleCtx

        sess, _net, _nav, sk = self._make_superkey()
        sk.dry_run = False
        clicks: list[tuple[float, float]] = []
        sk.click = lambda x, y, hold_ms=0.0: clicks.append((x, y))  # type: ignore[method-assign]
        sk.sleep_jitter = MagicMock()  # type: ignore[method-assign]
        sess.update_location(hash_str="#raid_multi/777")
        sk.start("full")
        ctx = BattleCtx("#raid_multi/777")
        tap = {"x": 64.0, "y": 180.0, "w": 480.0, "h": 260.0}

        for _ in range(200):
            sk._phase2(ctx, tap, vw=657.0, vh=720.0)  # noqa: SLF001

        self.assertEqual(len(clicks), 200)
        for px, py in clicks:
            self.assertGreaterEqual(px, 131.0)
            self.assertLessEqual(px, 477.0)
            self.assertGreaterEqual(py, 212.0)
            self.assertLessEqual(py, 408.0)

    def test_detect_page_js_supports_deck_silent_ok_button(self) -> None:
        """选召页 OK 探测同时兼容 .btn-usual-ok.se-quest-start 与神灭战等 .prt-btn-deck .btn-usual-ok。"""
        from modules.superkey import DETECT_PAGE_JS

        self.assertIn(".btn-usual-ok.se-quest-start", DETECT_PAGE_JS)
        self.assertIn(".prt-btn-deck .btn-usual-ok", DETECT_PAGE_JS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
