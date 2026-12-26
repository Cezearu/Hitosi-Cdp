"""UI 更新需求 1~5 回归测试（紧凑模式缩放、全程序 Quest 图优先、自动自发精简直跳、AP 小红换算、弹窗居中定位）。"""

from __future__ import annotations

import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import MagicMock

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.image_cache import ImageCache
from core.logger import LogBus
from core.raid_db import RaidEntry, RaidGroup
from ui.autohost_panel import AutoHostItemDialog, AutoHostPanel
from ui.farm_panel import FarmPanel, format_ap_with_elixirs
from ui.hub_window import HubApp
from ui.raid_catalog_panel import GroupNoteDialog, RaidEditDialog
from ui.raid_picker import RaidPickerDialog
from ui.theme import ModernButton, place_window_near_parent


def _collect_descendants(widget: tk.Misc) -> list[tk.Misc]:
    out: list[tk.Misc] = []
    for ch in widget.winfo_children():
        out.append(ch)
        out.extend(_collect_descendants(ch))
    return out


class TestUiUpdatesBatch(unittest.TestCase):
    def test_ap_aap_elixir_formatting_and_farm_panel_kpi(self) -> None:
        """需求 4：AP 与 AAP 消耗在数字后追加向上取整的（XX瓶小红），1 瓶 = 75 AP。"""
        self.assertEqual(format_ap_with_elixirs(0), "0（0瓶小红）")
        self.assertEqual(format_ap_with_elixirs(1), "1（1瓶小红）")
        self.assertEqual(format_ap_with_elixirs(75), "75（1瓶小红）")
        self.assertEqual(format_ap_with_elixirs(76), "76（2瓶小红）")
        self.assertEqual(format_ap_with_elixirs(23765), "23,765（317瓶小红）")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = ConfigStore(tmp_dir / "config.json")
            log = LogBus(max_entries=50, console=False)
            eng = UnifiedEngine(cfg, log)
            eng.farm_stats._farm_today["ap"] = 23765  # noqa: SLF001
            eng.farm_stats._farm_today["aap"] = 151  # noqa: SLF001

            root = tk.Tk()
            root.withdraw()
            try:
                panel = FarmPanel(
                    root, eng.farm_stats, eng.image_cache, cfg, raid_db=eng.raid_db
                )
                panel.pack(fill="both", expand=True)
                root.update_idletasks()
                self.assertEqual(panel._kpi_labels["ap"].cget("text"), "23,765（317瓶小红）")  # noqa: SLF001
                self.assertEqual(panel._kpi_labels["aap"].cget("text"), "151（3瓶小红）")  # noqa: SLF001
            finally:
                eng.image_cache.stop()
                root.destroy()

    def test_quest_banner_priority_across_boss_refresh_and_farm_panel(self) -> None:
        """需求 2：除无 quest banner 用 Boss 头像外，进场 Boss 刷新与肝度统计均优先用 quest 图。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = ConfigStore(tmp_dir / "config.json")
            cfg.set("boss_refresh_list", ["Lv150 プロトバハムート", "无Banner测试Boss"])
            log = LogBus(max_entries=100, console=False)
            eng = UnifiedEngine(cfg, log)
            eng.start = MagicMock()  # type: ignore[method-assign]
            eng.stop = MagicMock()  # type: ignore[method-assign]

            eng.raid_db._entries["301061"] = RaidEntry(  # noqa: SLF001
                quest_id="301061",
                chapter_name="邂逅、黒銀の翼ＨＬ",
                boss_names=["Lv150 プロトバハムート"],
                boss_img_id="7300253",
                quest_thumb="301061",
                scope="multi",
                category="high",
            )
            eng.raid_db._entries["990002"] = RaidEntry(  # noqa: SLF001
                quest_id="990002",
                chapter_name="无Banner活动本",
                boss_names=["无Banner测试Boss"],
                boss_img_id="6205743",
                quest_thumb="",
                scope="event",
                category="other",
            )

            quest_calls: list[str] = []
            boss_calls: list[str] = []

            def fake_get_quest(thumb_id: str, *, size=(58, 41), on_ready=None, on_fail=None):
                quest_calls.append(thumb_id)
                if thumb_id == "309999" and on_fail is not None:
                    on_fail()
                return None

            def fake_get_boss(boss_img_id: str, *, size=(44, 44), on_ready=None):
                boss_calls.append(boss_img_id)
                return None

            eng.image_cache.get_quest_png = fake_get_quest  # type: ignore[method-assign]
            eng.image_cache.get_boss_png = fake_get_boss  # type: ignore[method-assign]

            app = HubApp(eng, cfg, log, base_dir=APP_ROOT, enable_tray=False, enable_hotkeys=False, start_engine=False)
            try:
                quest_calls.clear()
                boss_calls.clear()
                app._render_boss_list()  # noqa: SLF001
                self.assertEqual(quest_calls, ["301061"])
                self.assertEqual(boss_calls, ["6205743"])

                # FarmPanel 击杀格：301061 走 quest 图；990002 无 quest 图走 Boss 头像；309999 拉取失败经 on_fail 回退 Boss 头像
                quest_calls.clear()
                boss_calls.clear()
                eng.farm_stats._farm_today["quests"] = [  # noqa: SLF001
                    {"questId": "301061", "bossName": "Lv150 プロトバハムート", "bossImgId": "7300253", "count": 2},
                    {"questId": "990002", "bossName": "无Banner测试Boss", "bossImgId": "6205743", "count": 1},
                    {"questId": "309999", "bossName": "404FallbackBoss", "bossImgId": "4200243", "count": 1},
                ]
                app.farm_panel.refresh(force=True)
                self.assertIn("301061", quest_calls)
                self.assertIn("309999", quest_calls)
                self.assertNotIn("7300253", boss_calls)
                self.assertIn("6205743", boss_calls)
                self.assertIn("4200243", boss_calls)
            finally:
                app.hotkeys.stop()
                eng.image_cache.stop()
                app.root.destroy()

    def test_autohost_row_simplification_shared_wiki_slot_and_title_jump(self) -> None:
        """需求 3：自动自发仅留 F9/F10、无单发按钮、副本名点击直跳、查Wiki与已验证共用槽位。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = ConfigStore(tmp_dir / "config.json")
            log = LogBus(max_entries=100, console=False)
            eng = UnifiedEngine(cfg, log)
            eng.session._client = MagicMock(alive=True)  # noqa: SLF001
            eng.navigator.jump_now = MagicMock(return_value=True)  # type: ignore[method-assign]

            # 1. 已验证副本
            eng.raid_db._entries["301061"] = RaidEntry(  # noqa: SLF001
                quest_id="301061",
                chapter_name="邂逅、黒銀の翼ＨＬ",
                quest_thumb="301061",
                host_url="#quest/supporter/301061/1/0/59",
                host_url_source="game_verified",
                host_url_verified=True,
            )
            # 2. 未配置链接副本
            eng.raid_db._entries["305601"] = RaidEntry(  # noqa: SLF001
                quest_id="305601",
                chapter_name="未配链接测试本",
                quest_thumb="305601",
            )
            eng.autohost.add_item("301061", name="邂逅、黒銀の翼ＨＬ")
            eng.autohost.update_item("301061", {"skMode": "attack"})
            eng.autohost.add_item("305601", name="未配链接测试本")

            root = tk.Tk()
            root.withdraw()
            try:
                panel = AutoHostPanel(root, eng.autohost, eng.autojoin, eng.raid_db, eng.image_cache, cfg)
                panel.pack(fill="both", expand=True)
                root.update_idletasks()

                # 已验证行检查：保留 F10、无 meta_lbl、无「单发」按钮、无「查Wiki」按钮、有弱化「已验证」文案
                ref_v = panel._row_refs["301061"]  # noqa: SLF001
                self.assertEqual(ref_v["mode_badge"].cget("text"), "F10")
                self.assertNotIn("meta_lbl", ref_v)
                self.assertIsNone(ref_v["wiki_btn"])
                self.assertIsNotNone(ref_v["verified_lbl"])
                self.assertEqual(ref_v["verified_lbl"].cget("text"), "已验证")

                v_btns = [w.cget("text") for w in _collect_descendants(ref_v["row"]) if isinstance(w, ModernButton)]
                self.assertNotIn("单发", v_btns)
                self.assertNotIn("查Wiki", v_btns)

                # 点击副本名字直接触发直跳选召页
                panel._on_jump_to_quest("301061")  # noqa: SLF001
                eng.navigator.jump_now.assert_called_once()
                self.assertIn("#quest/supporter/301061/1/0/59", eng.navigator.jump_now.call_args[0][0])

                # 未配链接行检查：共用槽位显示「查Wiki」按钮，无「已验证」
                ref_u = panel._row_refs["305601"]  # noqa: SLF001
                self.assertEqual(ref_u["mode_badge"].cget("text"), "F9")
                self.assertIsNotNone(ref_u["wiki_btn"])
                self.assertEqual(ref_u["wiki_btn"].cget("text"), "查Wiki")
                self.assertIsNone(ref_u["verified_lbl"])
            finally:
                eng.image_cache.stop()
                root.destroy()

    def test_hub_compact_mode_scaling_and_sidebar_collapse(self) -> None:
        """需求 1：主窗口支持窄宽度缩放与一键紧凑模式（贴近 Chrome 宽度），侧栏自动收起且无报错。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = ConfigStore(tmp_dir / "config.json")
            log = LogBus(max_entries=100, console=False)
            eng = UnifiedEngine(cfg, log)
            eng.start = MagicMock()  # type: ignore[method-assign]
            eng.stop = MagicMock()  # type: ignore[method-assign]

            app = HubApp(eng, cfg, log, base_dir=APP_ROOT, enable_tray=False, enable_hotkeys=False, start_engine=False)
            try:
                min_w, min_h = app.root.minsize()
                self.assertLessEqual(min_w, app._s(500))  # noqa: SLF001
                self.assertLessEqual(min_h, app._s(480))  # noqa: SLF001

                # 切换到紧凑模式
                app._apply_responsive_layout(app._compact_target_w)  # noqa: SLF001
                self.assertTrue(app._is_compact)  # noqa: SLF001
                self.assertTrue(app._nav_compact)  # noqa: SLF001
                self.assertEqual(app.compact_toggle_btn.cget("text"), "展开")
                self.assertTrue(app.autohost_panel._compact_mode)  # noqa: SLF001
                self.assertTrue(app.farm_panel._compact_mode)  # noqa: SLF001
                self.assertTrue(app.battle_record_panel._compact_mode)  # noqa: SLF001
                self.assertEqual(app.special_drops_panel._card_cols, 1)  # noqa: SLF001
                # 验证主窗各个折行子行确实已挂载，没有被 TclError 吞掉
                self.assertTrue(app._sk_timer_row.winfo_ismapped() or bool(app._sk_timer_row.pack_info()))  # noqa: SLF001
                self.assertTrue(bool(app.autohost_panel._btn_row2.pack_info()))  # noqa: SLF001
                self.assertTrue(bool(app.farm_panel._top_row2.pack_info()))  # noqa: SLF001
                self.assertTrue(bool(app.special_drops_panel._top_row2.pack_info()))  # noqa: SLF001
                self.assertTrue(bool(app.battle_record_panel._opt2_row2.pack_info()))  # noqa: SLF001

                # 遍历全部 Tab 确认紧凑态切换无异常
                for key, _, _ in HubApp.TABS:
                    app._switch_tab(key)  # noqa: SLF001
                    app.root.update_idletasks()

                # 恢复常规宽窗
                app._apply_responsive_layout(app._s(880))  # noqa: SLF001
                self.assertFalse(app._is_compact)  # noqa: SLF001
                self.assertFalse(app._nav_compact)  # noqa: SLF001
                self.assertEqual(app.compact_toggle_btn.cget("text"), "紧凑")
                self.assertEqual(app.special_drops_panel._card_cols, 2)  # noqa: SLF001
            finally:
                app.hotkeys.stop()
                eng.image_cache.stop()
                app.root.destroy()

    def test_dialogs_position_near_main_window_instead_of_top_left(self) -> None:
        """需求 5：编辑类弹窗（分区备注/编辑副本/副本选择器/自发配置等）全部定位在主窗口附近。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = ConfigStore(tmp_dir / "config.json")
            log = LogBus(max_entries=50, console=False)
            eng = UnifiedEngine(cfg, log)

            root = tk.Tk()
            root.geometry("600x520+420+180")
            root.update_idletasks()
            try:
                grp = RaidGroup(group_id="g1", category="high", group_name="测试分区")
                entry = RaidEntry(quest_id="301061", chapter_name="邂逅、黒銀の翼ＨＬ")
                eng.raid_db._entries["301061"] = entry  # noqa: SLF001
                eng.autohost.add_item("301061", name="邂逅、黒銀の翼ＨＬ")

                def _assert_near_root(win: tk.Toplevel) -> None:
                    win.update_idletasks()
                    geo = win.geometry()
                    # 形如 WxH+X+Y
                    parts = geo.split("+")
                    self.assertGreaterEqual(len(parts), 3, f"缺少窗口坐标: {geo}")
                    x, y = int(parts[1]), int(parts[2])
                    # 必须定位在主窗口附近，绝不落在左上角 (0, 0)
                    self.assertGreater(x, 100, f"弹窗 X 偏移落在了左上角: {geo}")
                    self.assertGreater(y, 80, f"弹窗 Y 偏移落在了左上角: {geo}")

                d1 = GroupNoteDialog(root, eng.raid_db, grp)
                _assert_near_root(d1)
                d1.destroy()

                d2 = RaidEditDialog(root, eng.raid_db, entry)
                _assert_near_root(d2)
                d2.destroy()

                d3 = RaidPickerDialog(root, eng.raid_db, eng.image_cache)
                _assert_near_root(d3)
                d3.destroy()

                item = eng.autohost.get_item("301061")
                assert item is not None
                d4 = AutoHostItemDialog(root, eng.autohost, eng.raid_db, item)
                _assert_near_root(d4)
                d4.destroy()

                # 通用 helper 直接校验
                d5 = tk.Toplevel(root)
                d5.withdraw()
                px, py = place_window_near_parent(d5, root, width=300, height=200)
                self.assertGreater(px, 100)
                self.assertGreater(py, 80)
                d5.destroy()
            finally:
                eng.image_cache.stop()
                root.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
