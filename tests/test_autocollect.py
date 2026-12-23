"""自动收菜模块单元测试：双标签页角色隔离、未领取扫描/刷新、结算宝箱识别、冲突恢复与验证码暂停。"""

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
from core.session import GbfSession
from modules.autocollect import AutoCollectModule, select_collect_target


class FakeCollectClient:
    def __init__(self) -> None:
        self.alive = True
        self.calls: list[tuple[str, dict]] = []
        self.payload: dict = {}

    def call(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        params = params or {}
        self.calls.append((method, params))
        return {}

    def evaluate(self, expression: str, timeout: float = 10.0):
        return json.dumps(self.payload)

    def close(self) -> None:
        self.alive = False


class AutoCollectTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.cfg.set("autocollect_enabled", True)
        self.cfg.set("ac_action_delay_min", 100)
        self.cfg.set("ac_action_delay_max", 100)
        self.cfg.set("ac_refresh_base", 3000)
        self.cfg.set("ac_refresh_range_min", 0)
        self.cfg.set("ac_refresh_range_max", 0)

        self.log = LogBus(console=False)
        self.guard = CaptchaGuard(self.cfg, self.log)
        self.main_sess = GbfSession(self.cfg, self.log, role="main")
        self.main_sess._target_id = "TAB_MAIN_1"  # noqa: SLF001
        self.main_sess.update_location(url="https://game.granbluefantasy.jp/#quest/assist")

        self.ac = AutoCollectModule(self.main_sess, self.cfg, self.log, self.guard)
        self.fake = FakeCollectClient()
        self.ac.session._client = self.fake  # noqa: SLF001
        self.ac.session._target_id = "TAB_COLLECT_2"  # noqa: SLF001
        self.ac.session.update_location(url="https://game.granbluefantasy.jp/#quest/assist/unclaimed")

    def tearDown(self) -> None:
        self.ac.stop()
        self._tmp.cleanup()

    def test_dual_tab_target_isolation(self) -> None:
        """双标签页角色隔离：主会话选战斗页，收菜会话只选 unclaimed/result_multi，绝不互相抢占。"""
        targets = [
            {"id": "TAB_COLLECT_2", "url": "https://game.granbluefantasy.jp/#quest/assist/unclaimed", "webSocketDebuggerUrl": "ws://2"},
            {"id": "TAB_MAIN_1", "url": "https://game.granbluefantasy.jp/#raid_multi/999", "webSocketDebuggerUrl": "ws://1"},
        ]
        # 收菜选择器绝不选主战斗页，且精准命中 unclaimed 页
        chosen_collect = select_collect_target(targets, main_target_id="TAB_MAIN_1")
        self.assertIsNotNone(chosen_collect)
        self.assertEqual(chosen_collect["id"], "TAB_COLLECT_2")

        # 单页场景下（只有主战斗页）收菜选择器返回 None，不抢主战页
        only_main = select_collect_target([targets[1]], main_target_id="TAB_MAIN_1")
        self.assertIsNone(only_main)

        # UnifiedEngine 主会话选择器避开 unclaimed 页，精准命中战斗页
        eng = UnifiedEngine(self.cfg, self.log)
        chosen_main = eng._select_main_target(targets)  # noqa: SLF001
        self.assertIsNotNone(chosen_main)
        self.assertEqual(chosen_main["id"], "TAB_MAIN_1")

    def test_unclaimed_enters_result_and_empty_list_refreshes(self) -> None:
        """未领取页发现副本自动进入结算；无副本时按定时器自动刷新。"""
        # 1. 发现待结算副本 → 跳转 #result_multi/<id>
        self.fake.payload = {
            "hash": "#quest/assist/unclaimed",
            "href": "https://game.granbluefantasy.jp/#quest/assist/unclaimed",
            "conflict": False,
            "firstRaidId": "47591999999",
            "unclaimedCount": 2,
            "isEmpty": False,
            "hasBackBtn": False,
            "treasureKeys": [],
        }
        self.ac.step_once()
        deadline = time.monotonic() + 1.0
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        navs = [p["url"] for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, ["https://game.granbluefantasy.jp/#result_multi/47591999999"])

        # 2. 列表为空 → 排程定时刷新并触发 Page.reload
        self.fake.calls.clear()
        self.fake.payload["firstRaidId"] = ""
        self.fake.payload["unclaimedCount"] = 0
        self.ac.session.update_location(url="https://game.granbluefantasy.jp/#quest/assist/unclaimed")
        self.ac.step_once()
        self.assertIsNotNone(self.ac._next_refresh_at)  # noqa: SLF001
        # 把到期时间拨到过去立即触发刷新
        self.ac._next_refresh_at = time.monotonic() - 1.0  # noqa: SLF001
        self.ac.step_once()
        self.assertTrue(any(m == "Page.reload" for m, _ in self.fake.calls))

    def test_result_confirm_and_return_to_unclaimed(self) -> None:
        """结算页不再依赖加载确认宝箱 ID，凭返回按钮/空页/结算200确认后平稳回未领取页。"""
        self.fake.payload = {
            "hash": "#result_multi/47591999999",
            "href": "https://game.granbluefantasy.jp/#result_multi/47591999999",
            "conflict": False,
            "firstRaidId": "",
            "unclaimedIds": [],
            "unclaimedCount": 0,
            "isEmpty": False,
            "hasBackBtn": True,
        }
        self.ac.step_once()
        deadline = time.monotonic() + 2.5
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.03)
        navs = [p["url"] for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, ["https://game.granbluefantasy.jp/#quest/assist/unclaimed"])
        self.assertEqual(self.ac.stats["collected"], 1)

    def test_cross_tab_unclaimed_notifies_callback(self) -> None:
        """后台收菜在未领取页扫到多个 raidId 时，立即全部通过回调通知主战斗页联动。"""
        notified: list[tuple[str, str]] = []
        self.ac._on_raid_finished = lambda rid, st: notified.append((rid, st))  # noqa: SLF001
        self.fake.payload = {
            "hash": "#quest/assist/unclaimed",
            "href": "https://game.granbluefantasy.jp/#quest/assist/unclaimed",
            "conflict": False,
            "firstRaidId": "47591991726",
            "unclaimedIds": ["47591991726", "47592003003"],
            "unclaimedCount": 2,
            "isEmpty": False,
            "hasBackBtn": False,
            "treasureKeys": [],
        }
        self.ac.step_once()
        self.assertEqual(notified, [("47591991726", "unclaimed"), ("47592003003", "unclaimed")])

    def test_conflict_reload_and_captcha_freeze(self) -> None:
        """処理待機中 冲突弹窗自动刷新；主窗触发画像認証时收菜自动暂停。"""
        self.fake.payload = {
            "hash": "#quest/assist/unclaimed",
            "href": "https://game.granbluefantasy.jp/#quest/assist/unclaimed",
            "conflict": True,
            "firstRaidId": "",
            "unclaimedCount": 0,
            "isEmpty": False,
            "hasBackBtn": False,
            "treasureKeys": [],
        }
        self.ac.step_once()
        deadline = time.monotonic() + 1.5
        while not any(m == "Page.reload" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.03)
        self.assertEqual(self.ac.stats["conflicts"], 1)
        self.assertTrue(any(m == "Page.reload" for m, _ in self.fake.calls))

        # 验证码激活后应彻底冻结，不发任何导航/刷新
        self.fake.calls.clear()
        self.guard.update(url="https://game.granbluefantasy.jp/#quest/supporter/1/1", hash_str="#quest/supporter/1/1", captcha_visible=True, owner="Autojoin")
        self.fake.payload["conflict"] = False
        self.fake.payload["firstRaidId"] = "47591999999"
        self.ac.step_once()
        time.sleep(0.2)
        self.assertEqual(self.fake.calls, [])

    def test_ignores_result_multi_detail_history_page(self) -> None:
        """翻看历史结算详情 #result_multi/detail/... 时保持静默待机，绝不误认 raid_id='detail' 或强行跳回未领取页。"""
        targets = [
            {"id": "TAB_MAIN", "type": "page", "url": "https://game.granbluefantasy.jp/#raid_multi/100"},
            {"id": "TAB_DETAIL", "type": "page", "url": "https://game.granbluefantasy.jp/#result_multi/detail/47619250839/7/0/0"},
        ]
        self.assertIsNone(select_collect_target(targets, main_target_id="TAB_MAIN"))

        notified: list[tuple[str, str]] = []
        self.ac._on_raid_finished = lambda rid, st: notified.append((rid, st))  # noqa: SLF001
        self.fake.payload = {
            "hash": "#result_multi/detail/47619250839/7/0/0",
            "href": "https://game.granbluefantasy.jp/#result_multi/detail/47619250839/7/0/0",
            "conflict": False,
            "firstRaidId": "",
            "unclaimedCount": 0,
            "isEmpty": False,
            "hasBackBtn": True,
        }
        self.ac.step_once()
        time.sleep(0.2)
        self.assertEqual(notified, [])
        self.assertEqual(self.fake.calls, [])
        self.assertIn("静默待机", self.ac.status_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
