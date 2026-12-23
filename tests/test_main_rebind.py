"""主战页手动重绑（仅限前台可见选召页 + 10s 截图确认弹窗）与收菜联动回调签名修复测试。"""

from __future__ import annotations

import base64
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus


def _make_tiny_png(w: int = 8, h: int = 8, rgb: tuple[int, int, int] = (78, 199, 165)) -> bytes:
    """生成合法最小 PNG 字节流，零外部依赖。"""
    raw_rows = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw_rows))
        + chunk(b"IEND", b"")
    )


class TestExternalRaidFinishedCallback(unittest.TestCase):
    def test_autocollect_notify_passes_raid_id_and_stage_without_error(self) -> None:
        """修复 _on_external_raid_finished(raid_id, stage) 签名不匹配，确保 AutoJoin 与 SuperKey 收尾均收到通知。"""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigStore(Path(tmp) / "config.json")
            log = LogBus(max_entries=200, console=False)
            log.debug_enabled = True
            q = log.subscribe()
            eng = UnifiedEngine(cfg, log)

            # 模拟 AutoJoin 监听 & SuperKey 定时收尾中
            aj_spy = MagicMock()
            eng.autojoin.on_external_raid_finished = aj_spy  # type: ignore[method-assign]

            eng.session.update_location(hash_str="#raid_multi/47618271399")
            eng.superkey.start("attack")
            self.assertFalse(eng.superkey.request_graceful_stop("定时到"))
            self.assertTrue(eng.superkey.is_draining)

            eng.autocollect._notify_raid_finished("47618271399", "unclaimed")  # noqa: SLF001

            aj_spy.assert_called_once_with("47618271399", "unclaimed")
            self.assertFalse(eng.superkey.enabled)
            self.assertFalse(eng.superkey.is_draining)

            # 确认无任何「联动回调异常」日志
            emitted: list[str] = []
            while not q.empty():
                emitted.append(q.get_nowait().message)
            self.assertFalse(any("联动回调异常" in m for m in emitted), f"不应出现回调异常: {emitted}")


class TestRebindMainTab(unittest.TestCase):
    def _make_engine(self, tmp: str) -> UnifiedEngine:
        cfg = ConfigStore(Path(tmp) / "config.json")
        log = LogBus(max_entries=200, console=False)
        return UnifiedEngine(cfg, log)

    def test_rebind_rejects_when_no_supporter_tab(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            eng.session.pin_target("OLD_STALE_TAB")
            eng.superkey.start("attack")

            targets = [
                {
                    "id": "OLD_STALE_TAB",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#raid_multi/47614231310",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/OLD_STALE_TAB",
                },
                {
                    "id": "COLLECT_TAB",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/assist/unclaimed",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/COLLECT_TAB",
                },
            ]
            with patch("core.engine.list_targets", return_value=targets):
                res = eng.rebind_main_tab(capture_screenshot=True)

            self.assertFalse(res["ok"])
            self.assertIn("选召页", res["message"])
            self.assertEqual(eng.session.pinned_target_id, "")
            self.assertFalse(eng.superkey.enabled)
            self.assertIsNone(res["screenshot_png"])

    def test_rebind_rejects_hidden_supporter_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            targets = [
                {
                    "id": "BG_SUPPORTER",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/BG_SUPPORTER",
                },
            ]
            probe_map = {
                "BG_SUPPORTER": {
                    "visible": False,
                    "focused": False,
                    "hash": "#quest/supporter/980521/1",
                    "href": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                }
            }
            with patch("core.engine.list_targets", return_value=targets), patch.object(
                UnifiedEngine, "_probe_target_state", side_effect=lambda t: probe_map.get(t["id"])
            ):
                res = eng.rebind_main_tab(capture_screenshot=True)

            self.assertFalse(res["ok"])
            self.assertIn("后台或已最小化", res["message"])
            self.assertEqual(eng.session.pinned_target_id, "")

    def test_rebind_picks_visible_focused_supporter_and_captures_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            png_bytes = _make_tiny_png()
            b64_png = base64.b64encode(png_bytes).decode("ascii")

            fake_client = MagicMock()
            fake_client.alive = True
            fake_client.call.return_value = {"data": b64_png}

            def fake_ensure_connected():
                eng.session._client = fake_client  # noqa: SLF001
                eng.session._target_id = eng.session.pinned_target_id  # noqa: SLF001
                return fake_client

            eng.session.ensure_connected = fake_ensure_connected  # type: ignore[method-assign]

            # 模拟后台收菜页曾误占该标签页，重绑时应自动让出
            eng.autocollect.session._target_id = "TAB_FOCUSED"  # noqa: SLF001
            eng.autocollect.rebind_collect_tab = MagicMock()  # type: ignore[method-assign]

            targets = [
                {
                    "id": "TAB_BG_OLD",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_BG_OLD",
                },
                {
                    "id": "TAB_VIS_UNFOCUSED",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_VIS_UNFOCUSED",
                },
                {
                    "id": "TAB_FOCUSED",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/supporter/301061/1",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_FOCUSED",
                },
            ]
            probe_map = {
                "TAB_BG_OLD": {
                    "visible": False,
                    "focused": False,
                    "hash": "#quest/supporter/980521/1",
                    "href": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                },
                "TAB_VIS_UNFOCUSED": {
                    "visible": True,
                    "focused": False,
                    "hash": "#quest/supporter/980521/1",
                    "href": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                },
                "TAB_FOCUSED": {
                    "visible": True,
                    "focused": True,
                    "hash": "#quest/supporter/301061/1",
                    "href": "https://game.granbluefantasy.jp/#quest/supporter/301061/1",
                },
            }

            with patch("core.engine.list_targets", return_value=targets), patch.object(
                UnifiedEngine, "_probe_target_state", side_effect=lambda t: probe_map.get(t["id"])
            ):
                res = eng.rebind_main_tab(capture_screenshot=True)

            self.assertTrue(res["ok"])
            self.assertEqual(res["target_id"], "TAB_FOCUSED")
            self.assertEqual(eng.session.pinned_target_id, "TAB_FOCUSED")
            self.assertEqual(eng.last_page, "supporter")
            self.assertEqual(eng.last_hash, "#quest/supporter/301061/1")
            self.assertEqual(res["screenshot_png"], png_bytes)
            eng.autocollect.rebind_collect_tab.assert_called_once()

    def test_rebind_falls_back_to_visible_tab_when_desktop_app_has_os_focus(self) -> None:
        """点击桌面客户端按钮时 Chrome 失焦（hasFocus=False），只要选召页 visible=True 仍应绑定成功。"""
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            fake_client = MagicMock()
            fake_client.alive = True
            fake_client.call.return_value = {"data": base64.b64encode(_make_tiny_png()).decode("ascii")}
            eng.session.ensure_connected = lambda: (  # type: ignore[method-assign]
                setattr(eng.session, "_client", fake_client)
                or setattr(eng.session, "_target_id", eng.session.pinned_target_id)
                or fake_client
            )

            targets = [
                {
                    "id": "TAB_HIDDEN",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_HIDDEN",
                },
                {
                    "id": "TAB_VISIBLE_ACTIVE",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/supporter/980521/1",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_VISIBLE_ACTIVE",
                },
            ]
            probe_map = {
                "TAB_HIDDEN": {"visible": False, "focused": False, "hash": "#quest/supporter/980521/1", "href": targets[0]["url"]},
                "TAB_VISIBLE_ACTIVE": {"visible": True, "focused": False, "hash": "#quest/supporter/980521/1", "href": targets[1]["url"]},
            }
            with patch("core.engine.list_targets", return_value=targets), patch.object(
                UnifiedEngine, "_probe_target_state", side_effect=lambda t: probe_map.get(t["id"])
            ):
                res = eng.rebind_main_tab(capture_screenshot=True)

            self.assertTrue(res["ok"])
            self.assertEqual(res["target_id"], "TAB_VISIBLE_ACTIVE")
            self.assertFalse(res["focused"])


class TestSuperKeyRebindUiPopup(unittest.TestCase):
    def test_superkey_tab_rebind_button_and_auto_destroy_popup(self) -> None:
        from ui.hub_window import HubApp

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigStore(Path(tmp) / "config.json")
            log = LogBus(max_entries=100, console=False)
            eng = UnifiedEngine(cfg, log)
            eng.start = MagicMock()  # type: ignore[method-assign]
            eng.stop = MagicMock()  # type: ignore[method-assign]

            app = HubApp(eng, cfg, log, base_dir=APP_ROOT, enable_tray=False, enable_hotkeys=False, start_engine=False)
            try:
                self.assertEqual(app.sk_rebind_btn.cget("text"), "取消并重新绑定")
                # 自动连接刷新不弹出截图窗
                app._refresh_ui()  # noqa: SLF001
                self.assertIsNone(app._rebind_preview_win)  # noqa: SLF001

                # 手动重绑失败时显示反馈且不弹窗
                app._finish_rebind_main_tab(  # noqa: SLF001
                    {"ok": False, "message": "未找到选召页", "target_id": "", "hash": "", "screenshot_png": None}
                )
                self.assertIsNone(app._rebind_preview_win)  # noqa: SLF001
                self.assertIn("未找到选召页", app.sk_bind_info_lbl.cget("text"))

                # 手动重绑成功时弹出截图确认窗并按倒计时自动销毁
                win = app._show_rebind_screenshot_popup(  # noqa: SLF001
                    _make_tiny_png(32, 32),
                    target_id="TAB_FOCUSED_1234",
                    hash_str="#quest/supporter/980521/1",
                    ttl_s=1,
                )
                self.assertIsNotNone(win)
                self.assertIs(app._rebind_preview_win, win)  # noqa: SLF001
                self.assertIsNotNone(app._rebind_preview_photo)  # noqa: SLF001

                # 等待 1.2s 让 after 倒计时触发自动销毁
                done = [False]
                app.root.after(1250, lambda: done.__setitem__(0, True))
                while not done[0]:
                    app.root.update()

                self.assertIsNone(app._rebind_preview_win)  # noqa: SLF001
                self.assertIsNone(app._rebind_preview_photo)  # noqa: SLF001
            finally:
                app.hotkeys.stop()
                app.root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
