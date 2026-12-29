"""页面崩溃、浏览器错页与 GBF 版本更新弹窗自愈单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.captcha import CaptchaGuard
from core.cdp import CdpError
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.recovery import (
    ReloadBackoff,
    classify_gbf_popup,
    is_browser_error_url,
    is_crash_cdp_error,
    is_recoverable_pinned_url,
)
from core.session import GbfSession
from modules.autocollect import AutoCollectModule, DETECT_COLLECT_JS
from modules.superkey import DETECT_PAGE_JS


class _FakeClient:
    def __init__(self, payload: dict | None = None) -> None:
        self.alive = True
        self.calls: list[tuple[str, dict]] = []
        self.payload: dict = payload if payload is not None else {}

    def call(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        self.calls.append((method, dict(params or {})))
        return {}

    def evaluate(self, expression: str, timeout: float = 10.0):
        return json.dumps(self.payload)

    def close(self) -> None:
        self.alive = False


class RecoveryHelperTests(unittest.TestCase):
    def test_popup_classification(self) -> None:
        # 版本更新（日文 / 英文多种变体）
        self.assertEqual(classify_gbf_popup("アップデート", "最新バージョンがあります。OKを押してください。"), "version_update")
        self.assertEqual(classify_gbf_popup("お知らせ", "ゲームの更新が行われました。TOPページへ戻ります。"), "version_update")
        self.assertEqual(classify_gbf_popup("確認", "データの更新があります。再読み込みを行ってください。"), "version_update")
        self.assertEqual(classify_gbf_popup("Version Update", "A new version is available. Please reload."), "version_update")
        self.assertEqual(classify_gbf_popup("", "バージョンが異なります。最新の状態に更新してください。"), "version_update")

        # 验证码最高优先级（即使正文带更新字样也绝不误判为版本更新）
        self.assertEqual(classify_gbf_popup("画像認証", "アップデート後に画像認証を行ってください"), "captcha")

        # 维护提示绝不触发硬刷
        self.assertEqual(classify_gbf_popup("メンテナンス", "現在メンテナンス中です。"), "maintenance")
        self.assertEqual(classify_gbf_popup("Notice", "Under maintenance"), "maintenance")

        # 冲突与网络错误
        self.assertEqual(classify_gbf_popup("確認", "処理待機中です"), "conflict")
        self.assertEqual(classify_gbf_popup("エラー", "エラーコード：F-001-70362通信エラーNetwork Error"), "network_error")

        # 普通业务弹窗零误报
        self.assertEqual(classify_gbf_popup("獲得経験値", "+2469 (ボーナス +2469)"), "")
        self.assertEqual(classify_gbf_popup("マルチバトル", "救援できるマルチバトルは最大3つまでです。"), "")
        self.assertEqual(classify_gbf_popup("確認", "編成を更新しました。"), "")
        self.assertEqual(classify_gbf_popup("アイテム使用完了", "BPを回復しました。"), "")

    def test_url_and_crash_error_predicates(self) -> None:
        self.assertTrue(is_browser_error_url("chrome-error://chromewebdata/"))
        self.assertTrue(is_browser_error_url("chrome://crash/"))
        self.assertFalse(is_browser_error_url("https://game.granbluefantasy.jp/#quest/assist/unclaimed"))
        self.assertTrue(is_recoverable_pinned_url(""))
        self.assertTrue(is_recoverable_pinned_url("about:blank"))
        self.assertTrue(is_recoverable_pinned_url("chrome-error://chromewebdata/"))
        self.assertFalse(is_recoverable_pinned_url("https://example.com/"))

        self.assertTrue(is_crash_cdp_error(CdpError("timeout waiting for Runtime.evaluate")))
        self.assertTrue(is_crash_cdp_error("Inspector.targetCrashed: Target crashed"))
        self.assertFalse(is_crash_cdp_error("没有匹配 'granbluefantasy' 的 Chrome 页面"))

    def test_reload_backoff_progression_and_healthy_reset(self) -> None:
        b = ReloadBackoff(delays=(4.0, 10.0, 20.0), healthy_reset_s=15.0)
        self.assertTrue(b.can_attempt(100.0))
        self.assertEqual(b.record_attempt(100.0), 1)
        self.assertFalse(b.can_attempt(103.9))
        self.assertTrue(b.can_attempt(104.0))

        self.assertEqual(b.record_attempt(104.0), 2)
        self.assertFalse(b.can_attempt(113.0))
        self.assertTrue(b.can_attempt(114.0))

        # 持续健康达标后自动归零
        b.note_healthy(120.0)
        self.assertEqual(b.attempts, 2)
        b.note_healthy(135.1)
        self.assertEqual(b.attempts, 0)
        self.assertTrue(b.can_attempt(135.1))

    def test_detect_scripts_include_browser_error_and_popup_fallback(self) -> None:
        self.assertIn("chrome-error:", DETECT_PAGE_JS)
        self.assertIn("#main-frame-error", DETECT_PAGE_JS)
        self.assertIn(".pop-usual.pop-show", DETECT_PAGE_JS)
        self.assertIn("chrome-error:", DETECT_COLLECT_JS)
        self.assertIn("popupHeader", DETECT_COLLECT_JS)
        self.assertIn("popupBody", DETECT_COLLECT_JS)


class SessionCrashRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.log = LogBus(console=False)
        self.sess = GbfSession(self.cfg, self.log, role="main")

    def tearDown(self) -> None:
        self.sess.close()
        self._tmp.cleanup()

    def test_target_crashed_event_marks_crashed_and_frame_navigated_clears(self) -> None:
        events: list[str] = []
        self.sess.add_crash_listener(events.append)

        self.sess._on_cdp_event({"method": "Inspector.targetCrashed", "params": {}})  # noqa: SLF001
        self.assertTrue(self.sess.crashed)
        self.assertEqual(events, ["Inspector.targetCrashed"])

        self.sess._on_cdp_event({  # noqa: SLF001
            "method": "Page.frameNavigated",
            "params": {"frame": {"url": "https://game.granbluefantasy.jp/#quest/assist"}},
        })
        self.assertFalse(self.sess.crashed)

    def test_pinned_target_preserved_on_chrome_error_url(self) -> None:
        self.sess.pin_target("TAB_PINNED")
        all_targets = [
            {
                "id": "TAB_PINNED",
                "type": "page",
                "url": "chrome-error://chromewebdata/",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_PINNED",
            }
        ]
        with patch("core.session.list_targets", side_effect=[[], all_targets]):
            picked = self.sess._pick_target("http://127.0.0.1:9222", "granbluefantasy")  # noqa: SLF001
        self.assertEqual(picked["id"], "TAB_PINNED")
        self.assertEqual(self.sess.pinned_target_id, "TAB_PINNED")

    def test_recover_crashed_page_on_live_and_disconnected_session(self) -> None:
        # 1. 已有连接时直接发 Page.reload 并关闭旧会话等下一拍重建域
        fake = _FakeClient()
        self.sess._client = fake  # noqa: SLF001
        self.sess.mark_crashed("Inspector.targetCrashed")
        self.assertTrue(self.sess.recover_crashed_page(reason="test"))
        self.assertEqual(fake.calls, [("Page.reload", {"ignoreCache": False})])
        self.assertFalse(self.sess.crashed)
        self.assertIsNone(self.sess.client)

        # 2. 断开状态且目标落入 chrome-error:// 时，直连发 Page.navigate(fallback_url) 且不调 Runtime.enable
        recorded: list[tuple[str, dict]] = []

        class _TempClient:
            def __init__(self, ws_url: str, recv_timeout: float = 3.0) -> None:
                self.ws_url = ws_url

            def connect(self, timeout: float = 6.0) -> None:
                pass

            def call(self, method: str, params: dict | None = None, timeout: float = 8.0) -> dict:
                recorded.append((method, dict(params or {})))
                return {}

            def close(self) -> None:
                pass

        self.sess.pin_target("TAB_DEAD")
        err_target = {
            "id": "TAB_DEAD",
            "type": "page",
            "url": "chrome-error://chromewebdata/",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_DEAD",
        }
        with patch("core.session.list_targets", side_effect=[[], [err_target]]), \
             patch("core.session.CdpClient", _TempClient):
            ok = self.sess.recover_crashed_page(
                fallback_url="https://game.granbluefantasy.jp/#quest/assist/unclaimed",
                reason="chrome-error",
            )
        self.assertTrue(ok)
        methods = [m for m, _ in recorded]
        self.assertNotIn("Runtime.enable", methods)
        self.assertIn(("Page.navigate", {"url": "https://game.granbluefantasy.jp/#quest/assist/unclaimed"}), recorded)


class EngineAndAutoCollectRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.cfg.set("auto_page_recovery", True)
        self.cfg.set("autocollect_enabled", True)
        self.cfg.set("ac_action_delay_min", 100)
        self.cfg.set("ac_action_delay_max", 100)
        self.log = LogBus(console=False)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_engine_recovers_version_update_browser_error_and_crash(self) -> None:
        eng = UnifiedEngine(self.cfg, self.log)
        fake = _FakeClient()
        eng.session._client = fake  # noqa: SLF001
        eng.session._target_id = "MAIN_1"  # noqa: SLF001
        eng.last_url = "https://game.granbluefantasy.jp/#quest/assist"
        eng.session.update_location(url=eng.last_url)

        # 1. 版本更新弹窗 → 强制刷新 ignoreCache=True
        fake.payload = {
            "page": "other",
            "hash": "#quest/assist",
            "href": "https://game.granbluefantasy.jp/#quest/assist",
            "popupHeader": "アップデート",
            "popupBody": "最新バージョンがあります。OKを押してください。",
            "popupBtns": ["btn-usual-ok"],
            "captcha": False,
        }
        eng._step()  # noqa: SLF001
        self.assertEqual(fake.calls, [("Page.reload", {"ignoreCache": True})])
        self.assertEqual(eng.recovery_stats["version_updates"], 1)

        # 2. 维护弹窗 → 绝不刷新
        fake.calls.clear()
        eng._recovery_backoff.reset()  # noqa: SLF001
        fake.payload["popupHeader"] = "メンテナンス"
        fake.payload["popupBody"] = "現在メンテナンス中です。"
        eng._step()  # noqa: SLF001
        self.assertEqual(fake.calls, [])

        # 3. 浏览器错误页：第 1 次 Page.reload，第 2 次导航回 last_url（且不污染 last_url）
        fake.calls.clear()
        eng._recovery_backoff.reset()  # noqa: SLF001
        fake.payload = {
            "page": "error",
            "hash": "",
            "href": "chrome-error://chromewebdata/",
            "browserError": True,
            "popupHeader": "",
            "popupBody": "",
            "popupBtns": [],
            "captcha": False,
        }
        eng._step()  # noqa: SLF001
        self.assertEqual(fake.calls, [("Page.reload", {"ignoreCache": False})])
        self.assertEqual(eng.last_url, "https://game.granbluefantasy.jp/#quest/assist")

        fake.calls.clear()
        eng._recovery_backoff._next_allowed_at = 0.0  # noqa: SLF001
        eng._step()  # noqa: SLF001
        self.assertEqual(fake.calls, [("Page.navigate", {"url": "https://game.granbluefantasy.jp/#quest/assist"})])
        self.assertEqual(eng.recovery_stats["browser_errors"], 2)

        # 4. 验证码激活时严禁刷新崩溃页
        fake.calls.clear()
        eng._recovery_backoff.reset()  # noqa: SLF001
        eng.captcha.update(url=eng.last_url, hash_str="#quest/assist", captcha_visible=True, owner="Autojoin")
        eng.session.mark_crashed("Inspector.targetCrashed")
        eng._step()  # noqa: SLF001
        self.assertEqual(fake.calls, [])

    def test_autocollect_recovers_browser_error_version_update_and_top_redirect(self) -> None:
        guard = CaptchaGuard(self.cfg, self.log)
        main_sess = GbfSession(self.cfg, self.log, role="main")
        main_sess.update_location(url="https://game.granbluefantasy.jp/#quest/assist")
        ac = AutoCollectModule(main_sess, self.cfg, self.log, guard)
        fake = _FakeClient()
        ac.session._client = fake  # noqa: SLF001
        ac.session._target_id = "COLLECT_1"  # noqa: SLF001
        ac.session.update_location(url="https://game.granbluefantasy.jp/#quest/assist/unclaimed")

        try:
            # 1. 断网错页 chrome-error:// → 自动导航回 #quest/assist/unclaimed，绝不静默待机
            fake.payload = {
                "hash": "",
                "href": "chrome-error://chromewebdata/",
                "browserError": True,
                "popupHeader": "",
                "popupBody": "",
                "conflict": False,
                "firstRaidId": "",
                "unclaimedIds": [],
                "unclaimedCount": 0,
                "isEmpty": False,
                "hasBackBtn": False,
            }
            ac.step_once()
            deadline = time.monotonic() + 1.5
            while not any(m == "Page.navigate" for m, _ in fake.calls) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn(
                ("Page.navigate", {"url": "https://game.granbluefantasy.jp/#quest/assist/unclaimed"}),
                fake.calls,
            )
            self.assertEqual(ac.stats["recoveries"], 1)

            # 2. 版本更新弹窗 → 强制刷新 ignoreCache=True
            fake.calls.clear()
            ac._recovery_backoff.reset()  # noqa: SLF001
            fake.payload = {
                "hash": "#quest/assist/unclaimed",
                "href": "https://game.granbluefantasy.jp/#quest/assist/unclaimed",
                "browserError": False,
                "popupHeader": "ゲームの更新",
                "popupBody": "最新バージョンがあります。更新してください。",
                "conflict": False,
                "firstRaidId": "",
                "unclaimedIds": [],
                "unclaimedCount": 0,
                "isEmpty": False,
                "hasBackBtn": False,
            }
            ac.step_once()
            deadline = time.monotonic() + 1.5
            while not any(m == "Page.reload" for m, _ in fake.calls) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn(("Page.reload", {"ignoreCache": True}), fake.calls)

            # 3. 刚自愈刷新后若落到 #top → 自动拉回未领取页
            fake.calls.clear()
            ac._recovery_backoff._next_allowed_at = 0.0  # noqa: SLF001
            fake.payload["hash"] = "#top"
            fake.payload["href"] = "https://game.granbluefantasy.jp/#top"
            fake.payload["popupHeader"] = ""
            fake.payload["popupBody"] = ""
            ac.step_once()
            deadline = time.monotonic() + 1.5
            while not any(m == "Page.navigate" for m, _ in fake.calls) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn(
                ("Page.navigate", {"url": "https://game.granbluefantasy.jp/#quest/assist/unclaimed"}),
                fake.calls,
            )

            # 4. 正常状态下用户手动切到 #mypage（非自愈窗口）→ 保持静默待机不抢页面
            fake.calls.clear()
            ac._expect_unclaimed_after_recovery_until = 0.0  # noqa: SLF001
            fake.payload["hash"] = "#mypage"
            fake.payload["href"] = "https://game.granbluefantasy.jp/#mypage"
            ac.step_once()
            time.sleep(0.15)
            self.assertEqual(fake.calls, [])
            self.assertIn("静默待机", ac.status_text)

            # 5. 后台收菜页遇到通信エラー弹窗 → 自动刷新恢复
            fake.calls.clear()
            ac._recovery_backoff.reset()  # noqa: SLF001
            fake.payload["hash"] = "#quest/assist/unclaimed"
            fake.payload["href"] = "https://game.granbluefantasy.jp/#quest/assist/unclaimed"
            fake.payload["popupHeader"] = "エラー"
            fake.payload["popupBody"] = "エラーコード：F-001-70362通信エラー"
            ac.step_once()
            deadline = time.monotonic() + 1.5
            while not any(m == "Page.reload" for m, _ in fake.calls) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn(("Page.reload", {"ignoreCache": False}), fake.calls)
        finally:
            ac.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
