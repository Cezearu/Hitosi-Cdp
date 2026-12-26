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

    def test_hover_bubble_prevents_child_transition_flicker(self) -> None:
        """验证 HoverBubble 在同一卡片子控件间 Leave->Enter 移动时不闪烁，且近顶边自动向下翻转防遮挡。"""
        from ui.theme import HoverBubble

        root = tk.Tk()
        root.withdraw()
        try:
            card = tk.Frame(root, width=200, height=80)
            card.pack()
            root.update_idletasks()

            bubble = HoverBubble(root)
            try:
                bubble.show(card, "大巴\n出率口径：金数 / 蓝箱数 = 2.00%", x_root=300, y_root=300)
                self.assertTrue(bubble.visible)
                self.assertIs(bubble.active_widget, card)

                # 模拟鼠标在卡片子控件间移动：先触发 hide(card)，紧接着触发 show(card, same_text)
                bubble.hide(card)
                # 延迟期间气泡保持显示不闪灭
                self.assertTrue(bubble.visible)
                self.assertIsNotNone(bubble._hide_after_id)  # noqa: SLF001
                bubble.show(card, "大巴\n出率口径：金数 / 蓝箱数 = 2.00%", x_root=300, y_root=300)
                self.assertTrue(bubble.visible)
                self.assertIsNone(bubble._hide_after_id)  # noqa: SLF001

                # 立即隐藏生效
                bubble.hide(immediate=True)
                self.assertFalse(bubble.visible)
                self.assertIsNone(bubble.active_widget)

                # 近顶部位置（y_root=10）时自动向下翻转，避免覆盖卡片本身引发抖动
                bubble.show(card, "顶部翻转测试\n第二行", x_root=300, y_root=10)
                self.assertTrue(bubble.visible)
                assert bubble._last_pos is not None  # noqa: SLF001
                self.assertGreaterEqual(bubble._last_pos[1], card.winfo_rooty() + card.winfo_height())  # noqa: SLF001
            finally:
                bubble.destroy()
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

            app = HubApp(engine, cfg, log, base_dir=APP_ROOT, enable_tray=False, enable_hotkeys=False, start_engine=False)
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

                from ui.theme import VectorIcon

                for key, icon_key, _ in HubApp.TABS:
                    self.assertTrue(icon_key.isascii(), f"侧栏图标应为矢量键名而非 Emoji: {icon_key}")
                    app._switch_tab(key)  # noqa: SLF001
                    app.root.update_idletasks()
                    ic_w = app._nav_items[key][2]  # noqa: SLF001
                    self.assertIsInstance(ic_w, VectorIcon)
                    self.assertEqual(ic_w.icon_name, icon_key)
                    self.assertFalse(ic_w._used_fallback, f"图标 {icon_key} 退化到了兜底圆圈")  # noqa: SLF001
                    self.assertGreaterEqual(len(ic_w.find_all()), 1)
                self.assertEqual(len(HubApp.TABS), 12)
                self.assertIn("autohost", [k for k, _, _ in HubApp.TABS])
                self.assertIn("battle_record", [k for k, _, _ in HubApp.TABS])
                self.assertIn("artifact", [k for k, _, _ in HubApp.TABS])
                self.assertIn("special_drops", [k for k, _, _ in HubApp.TABS])
                self.assertIn("raid_catalog", [k for k, _, _ in HubApp.TABS])

                # 验证 SuperKey 定时倒计时在自动自发插播时显示暂停态并可恢复
                engine.superkey.set_timer(5)
                engine.superkey.pause_timer("测试暂停")
                app._update_sk_countdown()  # noqa: SLF001
                self.assertIn("定时已暂停", app.sk_countdown.cget("text"))
                engine.superkey.resume_timer("测试恢复")
                engine.superkey.clear_timer()

                # 验证邮件/警告/搜索/书本/宝石/旗帜/录像矢量图标也不触发兜底圆圈
                for extra_icon in ("mail", "alert", "search", "book", "gem", "flag", "disc"):
                    vi = VectorIcon(app.root, extra_icon, size=16)
                    self.assertEqual(vi.icon_name, extra_icon)
                    self.assertFalse(vi._used_fallback, f"图标 {extra_icon} 退化到了兜底圆圈")  # noqa: SLF001
                    self.assertGreaterEqual(len(vi.find_all()), 1)
                    vi.destroy()

                # 侧栏活跃模块指示点（开启时绘制圆点，关闭时清空）
                engine.superkey.start("attack")
                app._refresh_ui()  # noqa: SLF001
                self.assertGreater(len(app._nav_items["superkey"][4].find_all()), 0)  # noqa: SLF001
                engine.superkey.stop("测试")
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(len(app._nav_items["superkey"][4].find_all()), 0)  # noqa: SLF001

                # 悬浮条宽度压缩至 ~75%（<=110px @1.0x DPI）、OFF 中性灰、FullAuto 天青蓝、顶栏仅保留标题
                app.floating.update_idletasks()
                self.assertLessEqual(app.floating.winfo_reqwidth(), int(round(110 * app.floating._scale)))  # noqa: SLF001
                self.assertFalse(hasattr(app.floating, "conn_dot"))
                self.assertFalse(hasattr(app.floating, "collapse_btn"))
                hdr_children = app.floating.header_frame.winfo_children()
                self.assertEqual(len(hdr_children), 1)
                self.assertEqual(hdr_children[0].cget("text"), APP_NAME)
                self.assertEqual(app.floating.sk_btn._bg, COLORS["pill_off_bg"])  # noqa: SLF001
                engine.superkey.start("full")
                app.floating.refresh()
                self.assertEqual(app.floating.sk_btn._bg, COLORS["cyan_soft"])  # noqa: SLF001
                engine.superkey.stop("测试")

                # 全局设定检索与分类过滤（不销毁 _setting_widgets）
                app._switch_tab("settings")  # noqa: SLF001
                app._settings_search_var.set("Telegram")  # noqa: SLF001
                app.root.update_idletasks()
                self.assertIn("tg_enabled", app._setting_widgets)  # noqa: SLF001
                app._settings_search_var.set("")  # noqa: SLF001

                # 运行日志级别过滤与关键字检索
                app._switch_tab("logs")  # noqa: SLF001
                log.info("Core", "normal_info_line")
                log.warn("Popup", "warn_popup_line")
                app._drain_logs()  # noqa: SLF001
                app._set_log_level_filter("WARN")  # noqa: SLF001
                txt_warn = app.full_log.get("1.0", "end-1c")
                self.assertIn("warn_popup_line", txt_warn)
                self.assertNotIn("normal_info_line", txt_warn)
                app._set_log_level_filter("ALL")  # noqa: SLF001

                # 肝度统计 KPI 置顶（位于月历卡片之前）
                app._switch_tab("farm")  # noqa: SLF001
                children = app.farm_panel.sf.inner.winfo_children()
                self.assertLess(children.index(app.farm_panel._kpi_row), children.index(app.farm_panel._cal_card))  # noqa: SLF001

                # 河道加入副本清单：无关 raid_db 变动与点击编辑/取消绝不销毁重建行
                app._switch_tab("autojoin")  # noqa: SLF001
                app._refresh_ui()  # noqa: SLF001
                aj_rows_before = list(app.aj_raid_list_frame.winfo_children())
                boss_rows_before = list(app.boss_list_frame.winfo_children())
                self.assertGreaterEqual(len(aj_rows_before), 1)
                first_aj_id = aj_rows_before[0].winfo_id()
                first_boss_id = boss_rows_before[0].winfo_id()

                # 模拟后台无关副本被动收录导致 raid_db.version 自增 -> 清单行保持原对象不重绘
                engine.raid_db.ingest_assist_raids([{"questId": "999888", "chapterName": "无关副本", "bp": 2}])
                app._refresh_ui()  # noqa: SLF001
                self.assertEqual(app.aj_raid_list_frame.winfo_children()[0].winfo_id(), first_aj_id)
                self.assertEqual(app.boss_list_frame.winfo_children()[0].winfo_id(), first_boss_id)

                # 点击进入/取消编辑仅原地高亮，不销毁重建任何行
                app._enter_aj_edit(0)  # noqa: SLF001
                self.assertEqual(app.aj_raid_list_frame.winfo_children()[0].winfo_id(), first_aj_id)
                app._cancel_aj_edit()  # noqa: SLF001
                self.assertEqual(app.aj_raid_list_frame.winfo_children()[0].winfo_id(), first_aj_id)

                app._refresh_ui()  # noqa: SLF001
                app.floating.refresh()
                app.root.update()
            finally:
                app.hotkeys.stop()
                app.root.destroy()

    def test_launcher_files_present(self) -> None:
        """验证零黑框启动入口（Windows/macOS）与快捷方式生成脚本已就位。"""
        self.assertTrue((APP_ROOT / "HitosiCDP.pyw").exists())
        self.assertTrue((APP_ROOT / "HitosiCDP.command").exists())
        self.assertTrue((APP_ROOT / "tools" / "launcher_win.cs").exists())
        self.assertTrue((APP_ROOT / "tools" / "build_win_launcher.cmd").exists())
        self.assertTrue((APP_ROOT / "tools" / "build_macos_app.sh").exists())
        self.assertTrue((APP_ROOT / "tools" / "create_shortcut.cmd").exists())
        self.assertTrue((APP_ROOT / "tools" / "create_shortcut.ps1").exists())
        lnk = APP_ROOT / "Hitosi CDP.lnk"
        if lnk.exists():
            self.assertGreater(lnk.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
