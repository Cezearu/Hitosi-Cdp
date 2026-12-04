"""Phase 2 单元测试：方案 R 结算跳、周回助手流转（A 出去/Wave/HELL/弹窗补救）、全局 Boss 刷新。"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, BattleStartEvent, NetworkBus
from core.session import GbfSession
from modules.boss_refresh import BossRefreshModule
from modules.loop import LoopModule


class FakeClient:
    def __init__(self, cur_hash: str = "#raid_multi/1001") -> None:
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
        if "location.hash" in expression:
            return self.cur_hash
        if ".name" in expression:
            return "Lv325 天元たる六色の理"
        return ""

    def close(self) -> None:
        self.alive = False


class Phase2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        # 缩短测试延迟
        self.cfg.set("jump_delay_min", 10)
        self.cfg.set("jump_delay_max", 10)
        self.cfg.set("after_result_min", 10)
        self.cfg.set("after_result_max", 10)
        self.cfg.set("result_wait_timeout_ms", 1000)
        self.cfg.set("attack_win_wait_min", 100)
        self.cfg.set("attack_win_wait_max", 100)
        self.cfg.set("boss_refresh_min", 10)
        self.cfg.set("boss_refresh_max", 10)

        self.log = LogBus(console=False)
        self.sess = GbfSession(self.cfg, self.log)
        self.fake = FakeClient("#raid_multi/1001")
        self.sess._client = self.fake  # noqa: SLF001
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid_multi/1001")

        self.bus = NetworkBus(self.sess, self.log)
        self.guard = CaptchaGuard(self.cfg, self.log)
        self.nav = Navigator(self.sess, self.cfg, self.log, network=self.bus, is_blocked=lambda: self.guard.is_active)
        self.boss = BossRefreshModule(self.sess, self.bus, self.nav, self.cfg, self.log, self.guard)
        self.loop = LoopModule(self.sess, self.bus, self.nav, self.cfg, self.log, self.guard)

        self.target = "https://game.granbluefantasy.jp/#quest/supporter/980521/1"
        self.cfg.set("loop_target_url", self.target)
        self.cfg.set("loop_enabled", True)

    def tearDown(self) -> None:
        self.nav.cancel_pending()
        self._tmp.cleanup()

    def test_reload_event_mode_r_waits_exact_result_index_200(self) -> None:
        """默认方案 R：WIN -> Page.reload() -> 忽略静态 /assets/ -> 收到 /resultmulti/content/index/ 200 -> 跳目标页。"""
        self.assertEqual(self.cfg.get("loop_jump_mode"), "reload_event")

        # 触发 WIN 快通道
        self.loop._on_battle_action(  # noqa: SLF001
            BattleActionEvent(url="x", kind="attack", has_win=True, is_last_raid=True, scenario=[], raw={})
        )
        time.sleep(0.08)
        methods = [m for m, _ in self.fake.calls]
        self.assertIn("Page.reload", methods)
        self.assertNotIn("Page.navigate", methods)

        # 模拟静态资源 /assets/.../result/index-main.js 返回 200：绝不能误触发 Step#2
        self.sess._on_cdp_event({  # noqa: SLF001
            "method": "Network.responseReceived",
            "params": {"requestId": "js1", "response": {"status": 200, "url": "https://game.granbluefantasy.jp/assets/123/js/view/result/index-main.js"}},
        })
        time.sleep(0.06)
        self.assertNotIn("Page.navigate", [m for m, _ in self.fake.calls])

        # 模拟真正的 /resultmulti/content/index/1001 返回 200 → 应立刻跳目标页
        self.fake.cur_hash = "#result_multi/1001"
        self.sess._on_cdp_event({  # noqa: SLF001
            "method": "Network.responseReceived",
            "params": {"requestId": "res1", "response": {"status": 200, "url": "https://game.granbluefantasy.jp/resultmulti/content/index/1001"}},
        })
        deadline = time.monotonic() + 1.0
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        nav_calls = [p["url"] for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(nav_calls, [self.target])

    def test_supporter_route_auto_link_allows_manual_off(self) -> None:
        """切入已锁定选人页自动 ON；停留期间手动关 OFF 不弹回；切到别的选人页自动 OFF。"""
        self.cfg.set("loop_enabled", False)
        self.sess.update_location(url=self.target)
        self.assertTrue(self.cfg.get("loop_enabled"))

        # 停留期间手动关 OFF：反复 on_page_info 也不应弹回 ON
        self.cfg.set("loop_enabled", False)
        self.loop.on_page_info({"page": "supporter", "hash": "#quest/supporter/980521/1", "href": self.target, "popupHeader": ""})
        self.assertFalse(self.cfg.get("loop_enabled"))

        # 切到其他选人页 → 自动关 OFF
        self.cfg.set("loop_enabled", True)
        self.sess.update_location(url="https://game.granbluefantasy.jp/#quest/supporter/999999/1")
        self.assertFalse(self.cfg.get("loop_enabled"))

    def test_attack_dispatched_no_win_reloads_page(self) -> None:
        """非 Wave 本 A 出去后未收到 WIN → 等待后安全 F5 刷新跳过动画。"""
        self.loop.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/1001",
            "href": "https://game.granbluefantasy.jp/#raid_multi/1001",
            "popupHeader": "",
            "attackDispatched": True,
            "wave": {"isWave": False, "current": 0, "max": 0},
        })
        deadline = time.monotonic() + 0.8
        while not any(m == "Page.reload" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual([m for m, _ in self.fake.calls], ["Page.reload"])
        self.assertEqual(self.loop.stats["reloads"], 1)

    def test_multi_wave_mid_wave_single_jump(self) -> None:
        """多 Wave 单人本非最终 Wave A 出去 → 单跳 target_url 且带冷却防重入。"""
        self.loop.on_page_info({
            "page": "raid",
            "hash": "#raid/1001",
            "href": "https://game.granbluefantasy.jp/#raid/1001",
            "popupHeader": "",
            "attackDispatched": True,
            "wave": {"isWave": True, "current": 1, "max": 3},
        })
        deadline = time.monotonic() + 0.6
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        nav_calls = [p["url"] for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(nav_calls, [self.target])

    def test_global_boss_refresh_independent_of_loop_and_deduped(self) -> None:
        """进场 Boss 刷新即使周回关闭也生效，同 raid_id 仅刷一次，且支持一键抓取名称。"""
        self.cfg.set("loop_enabled", False)
        self.cfg.set("boss_refresh_enabled", True)

        ev = BattleStartEvent(
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            raid_id="88888",
            quest_id="1",
            boss_name="Lv325 天元たる六色の理",
            boss_img_id="123",
            raw={},
        )
        self.bus.last_battle_start = ev
        self.boss._on_battle_start(ev)  # noqa: SLF001
        self.boss._on_battle_start(ev)  # 同 raid_id 重复到达不应再刷

        deadline = time.monotonic() + 0.6
        while not any(m == "Page.reload" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len([m for m, _ in self.fake.calls if m == "Page.reload"]), 1)

        ok, captured = self.boss.capture_current_boss_name()
        self.assertTrue(ok)
        self.assertEqual(captured, "Lv325 天元たる六色の理")

    def test_wait_popup_rescue_and_exhaust_hard_jump(self) -> None:
        """処理待機中 弹窗连续重试达上限后硬跳目标 URL。"""
        self.cfg.set("rescue_max_retries", 2)
        self.fake.cur_hash = "#result_multi/1001"
        for _ in range(2):
            self.loop._last_popup_action_at = 0.0  # noqa: SLF001
            self.loop.on_page_info({
                "page": "other",
                "hash": "#result_multi/1001",
                "href": "https://game.granbluefantasy.jp/#result_multi/1001",
                "popupHeader": "処理待機中",
            })
        self.assertEqual(len([m for m, _ in self.fake.calls if m == "Page.reload"]), 2)

        # 第 3 次重试耗尽 → 硬跳目标 URL
        self.loop._last_popup_action_at = 0.0  # noqa: SLF001
        self.loop.on_page_info({
            "page": "other",
            "hash": "#result_multi/1001",
            "href": "https://game.granbluefantasy.jp/#result_multi/1001",
            "popupHeader": "処理待機中",
        })
        deadline = time.monotonic() + 0.6
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(any(m == "Page.navigate" and p["url"] == self.target for m, p in self.fake.calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
