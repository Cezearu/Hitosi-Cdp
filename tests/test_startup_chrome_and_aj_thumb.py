"""启动自动拉起 Chrome + 绑定主战页并新建收菜页，以及河道加入副本图替换测试。"""

from __future__ import annotations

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

from core.chrome_launcher import (
    DEFAULT_CHROME_START_URL,
    build_chrome_launch_command,
    extract_cdp_port,
    is_local_cdp_endpoint,
    resolve_chrome_executable,
)
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.raid_db import RaidEntry
from core.session import GbfSession


def _make_tiny_png(w: int = 48, h: int = 34, rgb: tuple[int, int, int] = (78, 199, 165)) -> bytes:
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


class TestChromeLauncherHelpers(unittest.TestCase):
    def test_port_and_local_endpoint_detection(self) -> None:
        self.assertEqual(extract_cdp_port("http://127.0.0.1:9222"), 9222)
        self.assertEqual(extract_cdp_port("http://localhost:9333/"), 9333)
        self.assertEqual(extract_cdp_port("invalid", default=9222), 9222)

        self.assertTrue(is_local_cdp_endpoint("http://127.0.0.1:9222"))
        self.assertTrue(is_local_cdp_endpoint("http://localhost:9222"))
        self.assertTrue(is_local_cdp_endpoint("http://[::1]:9222"))
        self.assertFalse(is_local_cdp_endpoint("http://192.168.1.50:9222"))

    def test_build_chrome_launch_command_matches_shortcut(self) -> None:
        cmd = build_chrome_launch_command(
            r'"C:\Program Files\Google\Chrome\Application\chrome.exe"',
            port=9222,
            user_data_dir=r"C:\Users\chrono\GBFAgent",
            profile_dir="Default",
            start_url=DEFAULT_CHROME_START_URL,
        )
        self.assertEqual(
            cmd,
            [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                "--remote-debugging-port=9222",
                r"--user-data-dir=C:\Users\chrono\GBFAgent",
                "--profile-directory=Default",
                "--disk-cache-size=1073741824",
                "--no-first-run",
                "--no-default-browser-check",
                "--new-window",
                "https://game.granbluefantasy.jp/",
            ],
        )

    def test_resolve_chrome_executable_explicit_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "chrome.exe"
            fake_exe.write_bytes(b"MZ")
            self.assertEqual(resolve_chrome_executable(f'"{fake_exe}"'), str(fake_exe))
            self.assertIsNone(resolve_chrome_executable(str(Path(tmp) / "missing.exe")))


class TestStartupChromeBootstrap(unittest.TestCase):
    def _make_engine(self, tmp: str) -> UnifiedEngine:
        cfg = ConfigStore(Path(tmp) / "config.json")
        log = LogBus(max_entries=200, console=False)
        return UnifiedEngine(cfg, log)

    def test_launches_chrome_binds_main_and_creates_collect_tab_when_unreachable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            eng.config.set("chrome_user_data_dir", r"C:\Users\chrono\GBFAgent")
            eng.config.set("chrome_profile_dir", "Default")
            eng.config.set("chrome_start_url", "https://game.granbluefantasy.jp/")

            main_target = {
                "id": "MAIN_NEW_001",
                "type": "page",
                "url": "https://game.granbluefantasy.jp/#mypage",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/MAIN_NEW_001",
            }
            calls = {"n": 0}

            def fake_list_targets(endpoint: str, url_match: str = "", timeout: float = 3.0):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise OSError("connection refused")
                if calls["n"] == 2:
                    return []
                return [main_target]

            fake_client = MagicMock()
            fake_client.alive = True

            def fake_main_ensure_connected():
                eng.session._client = fake_client  # noqa: SLF001
                eng.session._target_id = eng.session.pinned_target_id  # noqa: SLF001
                return fake_client

            eng.session.ensure_connected = fake_main_ensure_connected  # type: ignore[method-assign]
            eng.autocollect.open_or_bind_collect_tab = MagicMock(return_value=(True, "已新建并绑定后台收菜页 (COL_001…)"))  # type: ignore[method-assign]
            eng.autocollect.session.ensure_connected = MagicMock(return_value=MagicMock())  # type: ignore[method-assign]

            launched_cmds: list[list[str]] = []
            with patch("core.engine.list_targets", side_effect=fake_list_targets), patch(
                "core.engine.resolve_chrome_executable",
                return_value=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            ), patch(
                "core.engine.launch_chrome_process",
                side_effect=lambda cmd: launched_cmds.append(cmd) or MagicMock(),
            ):
                ok = eng.ensure_startup_chrome(wait_timeout_s=2.0, poll_interval_s=0.01)

            self.assertTrue(ok)
            self.assertEqual(len(launched_cmds), 1)
            self.assertEqual(
                launched_cmds[0],
                [
                    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    "--remote-debugging-port=9222",
                    r"--user-data-dir=C:\Users\chrono\GBFAgent",
                    "--profile-directory=Default",
                    "--disk-cache-size=1073741824",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--new-window",
                    "https://game.granbluefantasy.jp/",
                ],
            )
            self.assertEqual(eng.session.pinned_target_id, "MAIN_NEW_001")
            self.assertEqual(eng.session.target_id, "MAIN_NEW_001")
            eng.autocollect.open_or_bind_collect_tab.assert_called_once()
            eng.autocollect.session.ensure_connected.assert_called_once()

    def test_skips_launch_when_main_battle_tab_already_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            existing = [
                {
                    "id": "MAIN_EXIST",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/supporter/301061/1",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/MAIN_EXIST",
                }
            ]
            eng.autocollect.open_or_bind_collect_tab = MagicMock()  # type: ignore[method-assign]
            with patch("core.engine.list_targets", return_value=existing), patch(
                "core.engine.launch_chrome_process"
            ) as mock_launch:
                ok = eng.ensure_startup_chrome(wait_timeout_s=1.0, poll_interval_s=0.01)

            self.assertFalse(ok)
            mock_launch.assert_not_called()
            eng.autocollect.open_or_bind_collect_tab.assert_not_called()

    def test_opens_main_tab_in_running_debug_chrome_when_only_collect_tab_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            only_collect = [
                {
                    "id": "COLLECT_ONLY",
                    "type": "page",
                    "url": "https://game.granbluefantasy.jp/#quest/assist/unclaimed",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/COLLECT_ONLY",
                }
            ]
            fake_client = MagicMock()
            fake_client.alive = True
            eng.session.ensure_connected = lambda: (  # type: ignore[method-assign]
                setattr(eng.session, "_client", fake_client)
                or setattr(eng.session, "_target_id", eng.session.pinned_target_id)
                or fake_client
            )
            eng.autocollect.open_or_bind_collect_tab = MagicMock(return_value=(True, "已绑定已有收菜页"))  # type: ignore[method-assign]
            eng.autocollect.session.ensure_connected = MagicMock()  # type: ignore[method-assign]

            with patch("core.engine.list_targets", return_value=only_collect), patch(
                "core.engine.create_target",
                return_value={"id": "MAIN_CREATED", "url": "https://game.granbluefantasy.jp/"},
            ) as mock_create, patch("core.engine.launch_chrome_process") as mock_launch:
                ok = eng.ensure_startup_chrome(wait_timeout_s=1.0, poll_interval_s=0.01)

            self.assertTrue(ok)
            mock_launch.assert_not_called()
            mock_create.assert_called_once()
            self.assertEqual(eng.session.pinned_target_id, "MAIN_CREATED")
            eng.autocollect.open_or_bind_collect_tab.assert_called_once()

    def test_respects_auto_launch_disabled_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = self._make_engine(tmp)
            eng.config.set("auto_launch_chrome", False)
            with patch("core.engine.list_targets") as mock_list, patch(
                "core.engine.launch_chrome_process"
            ) as mock_launch:
                ok = eng.ensure_startup_chrome()
            self.assertFalse(ok)
            mock_list.assert_not_called()
            mock_launch.assert_not_called()

    def test_session_pick_target_keeps_newly_created_blank_pinned_tab(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigStore(Path(tmp) / "config.json")
            log = LogBus(max_entries=100, console=False)
            sess = GbfSession(cfg, log, role="collect", log_module="AutoCollect")
            sess.pin_target("NEW_TAB_99")

            blank_tab = {
                "id": "NEW_TAB_99",
                "type": "page",
                "url": "about:blank",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/NEW_TAB_99",
            }

            def fake_list(endpoint: str, url_match: str = "", timeout: float = 3.0):
                if url_match:
                    return []
                return [blank_tab]

            with patch("core.session.list_targets", side_effect=fake_list):
                picked = sess._pick_target("http://127.0.0.1:9222", "granbluefantasy")  # noqa: SLF001

            self.assertEqual(picked["id"], "NEW_TAB_99")
            self.assertEqual(sess.pinned_target_id, "NEW_TAB_99")


class TestAutoJoinQuestThumbOnly(unittest.TestCase):
    def test_autojoin_list_uses_quest_thumb_only_and_ignores_boss_img_id(self) -> None:
        from ui.hub_window import HubApp

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = ConfigStore(tmp_dir / "config.json")
            cfg.set(
                "autojoin_raid_configs",
                [
                    {
                        "name": "邂逅、黒銀の翼ＨＬ",
                        "hpMin": 75,
                        "hpMax": 100,
                        "maxPlayers": 7,
                        "enabled": True,
                        "questId": "301061",
                        "summonRefresh": False,
                        "skillRefreshCount": 0,
                        "retreatTurns": 0,
                        "minHonor": 0,
                    },
                    {
                        "name": "仅有Boss图无副本图测试本",
                        "hpMin": 0,
                        "hpMax": 100,
                        "maxPlayers": 18,
                        "enabled": True,
                        "questId": "999901",
                        "summonRefresh": False,
                        "skillRefreshCount": 0,
                        "retreatTurns": 0,
                        "minHonor": 0,
                    },
                ],
            )
            log = LogBus(max_entries=100, console=False)
            eng = UnifiedEngine(cfg, log)
            eng.start = MagicMock()  # type: ignore[method-assign]
            eng.stop = MagicMock()  # type: ignore[method-assign]

            # 注入测试条目：301061 同时拥有 boss_img_id 与 quest_thumb；999901 只有 boss_img_id 无 quest_thumb
            eng.raid_db._entries["301061"] = RaidEntry(  # noqa: SLF001
                quest_id="301061",
                chapter_name="邂逅、黒銀の翼ＨＬ",
                boss_names=["Lv150 プロトバハムート"],
                boss_img_id="7300253",
                quest_thumb="301061",
                scope="multi",
                category="high",
            )
            eng.raid_db._entries["999901"] = RaidEntry(  # noqa: SLF001
                quest_id="999901",
                chapter_name="仅有Boss图无副本图测试本",
                boss_names=["Lv200 テスト"],
                boss_img_id="8888883",
                quest_thumb="",
                scope="multi",
                category="high",
            )

            quest_png = tmp_dir / "quest_301061.png"
            quest_png.write_bytes(_make_tiny_png(48, 34))

            quest_calls: list[tuple[str, tuple[int, int]]] = []
            boss_calls: list[str] = []

            def fake_get_quest_png(thumb_id: str, *, size=(58, 41), on_ready=None, on_fail=None):
                quest_calls.append((thumb_id, size))
                return quest_png if thumb_id == "301061" else None

            def fake_get_boss_png(boss_img_id: str, *, size=(44, 44), on_ready=None):
                boss_calls.append(boss_img_id)
                return None

            eng.image_cache.get_quest_png = fake_get_quest_png  # type: ignore[method-assign]
            eng.image_cache.get_boss_png = fake_get_boss_png  # type: ignore[method-assign]

            app = HubApp(eng, cfg, log, base_dir=APP_ROOT, enable_tray=False, enable_hotkeys=False, start_engine=False)
            try:
                quest_calls.clear()
                boss_calls.clear()
                app._render_aj_raid_list()  # noqa: SLF001

                # 有 quest_thumb 的副本（301061）必须用 quest 图（48:34），绝不拉取其 boss 头像；
                # 仅在无 quest_thumb 时（999901）回退 boss 头像
                self.assertEqual(len(quest_calls), 1)
                self.assertEqual(quest_calls[0][0], "301061")
                self.assertEqual(quest_calls[0][1], (app._s(48), app._s(34)))  # noqa: SLF001
                self.assertEqual(boss_calls, ["8888883"])

                # boss_img_id 变动不应改变河道清单展示签名，也不应重建行控件
                sig_before = app._aj_list_display_sig()  # noqa: SLF001
                first_row_id = app.aj_raid_list_frame.winfo_children()[0].winfo_id()
                eng.raid_db._entries["301061"].boss_img_id = "7300293"  # noqa: SLF001
                eng.raid_db._version += 1  # noqa: SLF001
                self.assertEqual(app._aj_list_display_sig(), sig_before)  # noqa: SLF001
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(app.aj_raid_list_frame.winfo_children()[0].winfo_id(), first_row_id)
            finally:
                app.hotkeys.stop()
                app.root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
