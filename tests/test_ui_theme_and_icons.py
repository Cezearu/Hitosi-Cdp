"""UI 曜石黑主题、现代圆角控件、多尺寸图标与启动器完整性测试。"""

from __future__ import annotations

import struct
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import MagicMock

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))


class TestUiThemeAndIcons(unittest.TestCase):
    def test_multi_resolution_icon_assets(self) -> None:
        """验证 assets/app.ico 含多尺寸帧（含 16/32/256），且 PNG 图标可被 Tk 正常加载。"""
        ico_path = APP_ROOT / "assets" / "app.ico"
        icon_png = APP_ROOT / "assets" / "app_icon.png"
        brand_png = APP_ROOT / "assets" / "app_brand.png"

        self.assertTrue(ico_path.exists(), "assets/app.ico 缺失")
        self.assertTrue(icon_png.exists(), "assets/app_icon.png 缺失")
        self.assertTrue(brand_png.exists(), "assets/app_brand.png 缺失")

        raw = ico_path.read_bytes()
        reserved, img_type, count = struct.unpack_from("<HHH", raw, 0)
        self.assertEqual(reserved, 0)
        self.assertEqual(img_type, 1)  # ICO
        self.assertGreaterEqual(count, 6)

        dims = set()
        for i in range(count):
            w, h = struct.unpack_from("<BB", raw, 6 + i * 16)
            dims.add((256 if w == 0 else w, 256 if h == 0 else h))
        self.assertIn((16, 16), dims)
        self.assertIn((32, 32), dims)
        self.assertIn((256, 256), dims)

        root = tk.Tk()
        root.withdraw()
        try:
            p1 = tk.PhotoImage(file=str(icon_png))
            p2 = tk.PhotoImage(file=str(brand_png))
            self.assertEqual((p1.width(), p1.height()), (256, 256))
            self.assertEqual((p2.width(), p2.height()), (36, 36))
        finally:
            root.destroy()

    def test_modern_button_and_toggle_behavior(self) -> None:
        """验证 ModernButton 与 ToggleButton 的交互、状态切换、动态改文案与禁用拦截。"""
        from ui.theme import COLORS, ModernButton, ToggleButton, configure_ttk_theme

        root = tk.Tk()
        root.withdraw()
        root.configure(bg=COLORS["bg"])
        try:
            configure_ttk_theme(root, 1.0)
            clicks: list[int] = []
            btn = ModernButton(root, text="添加", command=lambda: clicks.append(1), variant="primary")
            btn.pack()
            root.update_idletasks()
            self.assertEqual(btn.cget("text"), "添加")

            # 动态切换文本与语义样式
            btn.configure(text="保存", variant="danger")
            self.assertEqual(btn.cget("text"), "保存")

            # 正常点击触发回调
            btn._on_press()  # noqa: SLF001
            btn._on_release()  # noqa: SLF001
            self.assertEqual(len(clicks), 1)

            # 禁用态屏蔽点击
            btn.configure(state="disabled")
            btn._on_press()  # noqa: SLF001
            btn._on_release()  # noqa: SLF001
            self.assertEqual(len(clicks), 1)

            # 滑动拨动开关状态与回调
            toggled: list[bool] = []
            sw = ToggleButton(root, value=False, on_toggle=lambda v: toggled.append(v))
            sw.pack()
            self.assertFalse(sw.value)
            sw._clicked()  # noqa: SLF001
            self.assertTrue(sw.value)
            self.assertEqual(toggled, [True])
            sw.set_value(True)  # 幂等，不触发回调
            self.assertEqual(toggled, [True])
            sw.set_value(False)
            self.assertFalse(sw.value)
        finally:
            root.destroy()

    def test_hub_window_loads_brand_icons_and_all_tabs_in_dark_theme(self) -> None:
        """以真实 assets 图标 + 隔离临时 data 目录启动 HubApp，遍历全部 7 个 Tab 并安全销毁。"""
        from core.config import ConfigStore
        from core.engine import UnifiedEngine
        from core.logger import LogBus
        from ui.hub_window import HubApp
        from ui.theme import COLORS

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = ConfigStore(tmp_dir / "config.json")
            log = LogBus(max_entries=100, console=False)
            engine = UnifiedEngine(cfg, log)
            engine.start = MagicMock()  # type: ignore[method-assign]
            engine.stop = MagicMock()  # type: ignore[method-assign]

            app = HubApp(engine, cfg, log, base_dir=APP_ROOT, enable_tray=False)
            try:
                from core.version import APP_NAME, APP_SUBTITLE, __version__
                from ui.theme import ToggleButton

                self.assertEqual(app.root.cget("bg"), COLORS["bg"])
                self.assertIsNotNone(app._app_icon_photo)  # noqa: SLF001
                self.assertIsNotNone(app._brand_icon_photo)  # noqa: SLF001

                # 品牌名称、小标题与版本号校验
                self.assertEqual(app.root.title(), f"{APP_SUBTITLE} v{__version__}")
                self.assertEqual(app.brand_name_lbl.cget("text"), APP_NAME)
                self.assertEqual(app.brand_ver_lbl.cget("text"), f"v{__version__}")

                # 三个主控制按钮与胶囊定时开关校验
                self.assertEqual(app.sk_btn_attack.cget("text"), "F10（仅Auto）")
                self.assertEqual(app.sk_btn_full.cget("text"), "F9（FullAuto）")
                self.assertEqual(app.sk_btn_stop.cget("text"), "F8（停止）")
                self.assertIsInstance(app.sk_timer_toggle, ToggleButton)

                # 当前页面行与统计行已移除
                self.assertFalse(hasattr(app, "route_lbl"))
                self.assertFalse(hasattr(app, "sk_stats_lbl"))

                # 自动胜利信文案与绿色独立运行标签移除校验
                self.assertEqual(
                    app.sk_cheer_desc_lbl.cget("text"),
                    "多人本团灭时刷新并自动发送胜利信后回归河道。",
                )

                # 运行状态括号文案同步校验
                engine.superkey.start("attack")
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(app.sk_status.cget("text"), "超级按键 · 运行中（仅Auto）")
                engine.superkey.start("full")
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(app.sk_status.cget("text"), "超级按键 · 运行中（FullAuto）")
                engine.superkey.stop("测试")
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(app.sk_status.cget("text"), "超级按键 · 已停止")

                # 定时停止输入校验（仅允许 1~360）与提交钳制
                self.assertTrue(app._validate_sk_timer_input(""))  # noqa: SLF001
                self.assertTrue(app._validate_sk_timer_input("1"))  # noqa: SLF001
                self.assertTrue(app._validate_sk_timer_input("360"))  # noqa: SLF001
                self.assertFalse(app._validate_sk_timer_input("0"))  # noqa: SLF001
                self.assertFalse(app._validate_sk_timer_input("361"))  # noqa: SLF001
                self.assertFalse(app._validate_sk_timer_input("-5"))  # noqa: SLF001
                self.assertFalse(app._validate_sk_timer_input("abc"))  # noqa: SLF001

                app._sk_timer_minutes.set("500")  # noqa: SLF001
                self.assertEqual(app._commit_sk_timer_minutes(), 360)  # noqa: SLF001
                self.assertEqual(cfg.get("sk_timer_minutes"), 360)
                app._sk_timer_minutes.set("0")  # noqa: SLF001
                self.assertEqual(app._commit_sk_timer_minutes(), 1)  # noqa: SLF001
                self.assertEqual(cfg.get("sk_timer_minutes"), 1)

                app.sk_timer_toggle._clicked()  # noqa: SLF001
                self.assertTrue(cfg.get("sk_timer_enabled"))

                # 定时收尾中状态展示校验
                engine.session.update_location(hash_str="#raid_multi/99887766")
                engine.superkey.start("attack")
                engine.superkey.request_graceful_stop("定时到")
                self.assertTrue(engine.superkey.is_draining)
                app._update_sk_countdown()  # noqa: SLF001
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(app.sk_countdown.cget("text"), "定时到 · 等待本场结束")
                self.assertEqual(app.sk_status.cget("text"), "超级按键 · 收尾中（仅Auto）")

                engine.superkey.mode = "full"
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(app.sk_status.cget("text"), "超级按键 · 收尾中（FullAuto）")

                engine.session.update_location(hash_str="#quest/supporter/980521/5")
                app._update_sk_countdown()  # noqa: SLF001
                app._refresh_ui()  # noqa: SLF001
                self.assertFalse(engine.superkey.enabled)
                self.assertFalse(engine.superkey.is_draining)
                self.assertEqual(app.sk_status.cget("text"), "超级按键 · 已停止")
                self.assertEqual(app.sk_countdown.cget("text"), "")

                # 周回助手卡片精简与临时抓取信息框移除校验
                self.assertEqual(app.loop_title_lbl.cget("text"), "周回助手")
                self.assertFalse(hasattr(app, "loop_target_lbl"))
                self.assertFalse(hasattr(app, "loop_stats_lbl"))
                self.assertFalse(hasattr(app, "_loop_mode_var"))
                self.assertFalse(hasattr(app, "loop_meta_box"))
                self.assertFalse(hasattr(app, "loop_meta_text_lbl"))
                self.assertEqual(app.boss_desc_lbl.cget("text"), "识别到指定boss后自动刷新，全局启用。")
                self.assertEqual(app.skill_aj_lbl.cget("text"), "在「河道加入」中也生效。")

                # Boss 名单与技能名单双列网格紧凑布局校验
                boss_children = app.boss_list_frame.winfo_children()
                self.assertGreaterEqual(len(boss_children), 2)
                self.assertEqual(int(boss_children[0].grid_info()["column"]), 0)
                self.assertEqual(int(boss_children[1].grid_info()["column"]), 1)

                cfg.set("skill_refresh_list", [
                    {"ability_id": "1001", "icon_id": "", "name": "技1", "note": "技1", "enabled": True},
                    {"ability_id": "1002", "icon_id": "", "name": "技2", "note": "技2", "enabled": True},
                ])
                app._render_skill_list()  # noqa: SLF001
                skill_children = app.skill_list_frame.winfo_children()
                self.assertEqual(len(skill_children), 2)
                self.assertEqual(int(skill_children[0].grid_info()["column"]), 0)
                self.assertEqual(int(skill_children[1].grid_info()["column"]), 1)

                for key, _, _ in HubApp.TABS:
                    app._switch_tab(key)  # noqa: SLF001
                    app.root.update_idletasks()
                app._refresh_ui()  # noqa: SLF001
                app.floating.refresh()
                app.root.update()
            finally:
                app.hotkeys.stop()
                app.root.destroy()

    def test_launcher_files_present(self) -> None:
        """验证零黑框启动入口与快捷方式生成脚本已就位。"""
        self.assertTrue((APP_ROOT / "HitosiCDP.pyw").exists())
        self.assertTrue((APP_ROOT / "create_shortcut.cmd").exists())
        self.assertTrue((APP_ROOT / "tools" / "create_shortcut.ps1").exists())
        self.assertTrue((APP_ROOT / "Hitosi CDP.lnk").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
