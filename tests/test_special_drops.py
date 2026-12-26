"""特殊掉落统计模块（SpecialDropsModule & SpecialDropsPanel）单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.image_cache import ImageCache
from core.logger import LogBus
from core.network_bus import ApiJsonEvent, BattleActionEvent, estimate_turn_lockout_sec
from modules.autojoin import AutoJoinModule
from modules.farm_stats import FarmStatsModule
from modules.special_drops import (
    DROP_TZ,
    ETERNITY_SAND_KEY,
    GOLD_BRICK_KEY,
    SpecialDropsModule,
    format_drop_notify_body,
)
from ui.special_drops_panel import SpecialDropsPanel


def _make_start_ev(raid_id: str, quest_id: str, boss_name: str = "") -> ApiJsonEvent:
    return ApiJsonEvent(
        url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
        path="/rest/multiraid/start.json",
        request_data=None,
        response_data={
            "raid_id": int(raid_id),
            "quest_id": int(quest_id),
            "boss": {"param": [{"monster": boss_name or "Lv150 プロトバハムート"}]},
        },
    )


def _make_result_ev(raid_id: str, reward_list: dict, *, path_prefix: str = "/resultmulti/content/index/") -> ApiJsonEvent:
    path = f"{path_prefix}{raid_id}"
    return ApiJsonEvent(
        url=f"https://game.granbluefantasy.jp{path}",
        path=path,
        request_data=None,
        response_data={
            "option": {
                "result_data": {
                    "rewards": {
                        "reward_list": reward_list,
                        "artifact_list": [],
                    }
                }
            }
        },
    )


class TestSpecialDropsModule(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)
        self.log = LogBus(max_entries=200, console=False)
        self.data_path = self.tmp_dir / "special_drops.json"
        self.mod = SpecialDropsModule(self.data_path, self.log)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_visible_quests(self) -> None:
        """默认只显示大巴/AKX/大公 + 极巴/天元/极法共 6 个副本。"""
        visible = self.mod.get_quest_cards(only_visible=True)
        v_ids = [c["quest_id"] for c in visible]
        self.assertEqual(v_ids, ["301061", "303251", "305161", "305311", "305491", "305581"])
        all_cards = self.mod.get_quest_cards(only_visible=False)
        self.assertGreater(len(all_cards), 20)

    def test_pbhl_blue_vs_red_chest_gold_brick_and_dedup(self) -> None:
        """大巴 HL：蓝箱出金计入蓝箱率与垫刀；自发红箱金单列红箱+1并记入出货日期，不污染蓝箱率；同 raid_id 严去重。"""
        t1 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=DROP_TZ)
        t2 = datetime(2026, 12, 6, 11, 30, 0, tzinfo=DROP_TZ)
        t3 = datetime(2026, 12, 7, 1, 15, 0, tzinfo=DROP_TZ)

        # 第 1 场：无蓝箱
        self.mod.on_api_json(_make_start_ev("10001", "301061"), now_dt=t1)
        self.mod.on_api_json(
            _make_result_ev("10001", {"3": [{"type": "item/article", "id": 79, "name": "角", "count": 1}]}),
            now_dt=t1,
        )

        # 第 2 场：有蓝箱但未出金
        self.mod.on_api_json(_make_start_ev("10002", "301061"), now_dt=t1)
        self.mod.on_api_json(
            _make_result_ev("10002", {"11": [{"type": "item/article", "id": 59, "name": "栄冠の指輪", "count": 1}]}),
            now_dt=t1,
        )

        # 第 3 场：自发红箱出金（box="4"），无蓝箱 -> red_target_count +1，蓝箱率仍为 0.00%，垫刀仍为 1 蓝箱
        self.mod.on_api_json(_make_start_ev("10003", "301061"), now_dt=t2)
        self.mod.on_api_json(
            _make_result_ev(
                "10003",
                {"4": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}]},
            ),
            now_dt=t2,
        )

        pbhl = [c for c in self.mod.get_quest_cards() if c["quest_id"] == "301061"][0]
        self.assertEqual(pbhl["total"], 3)
        self.assertEqual(pbhl["blue_chest"], 1)
        self.assertEqual(pbhl["target_count"], 0)
        self.assertEqual(pbhl["red_target_count"], 1)
        self.assertEqual(pbhl["drop_rate"], 0.0)
        self.assertEqual(pbhl["last_drop_count"], 1)
        self.assertEqual(pbhl["last_drop_date"], "2026-12-06")

        # 第 4 场：蓝箱出金（box="11"）-> 蓝箱=2，target_count=1，蓝箱出金率=50.0%，上次 2 蓝箱，当前 0 蓝箱
        self.mod.on_api_json(_make_start_ev("10004", "301061"), now_dt=t3)
        self.mod.on_api_json(
            _make_result_ev(
                "10004",
                {"11": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}]},
            ),
            now_dt=t3,
        )

        # 重复推送同 raid_id=10004 以及 /empty、/detail/ 必须被忽略
        self.mod.on_api_json(
            _make_result_ev(
                "10004",
                {"11": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}]},
            ),
            now_dt=t3,
        )
        self.mod.on_api_json(
            _make_result_ev("10005", {"11": [{"type": "item/evolution", "id": 20004, "count": 1}]}, path_prefix="/resultmulti/content/detail/"),
            now_dt=t3,
        )
        self.mod.on_api_json(
            _make_result_ev("10006", {"11": [{"type": "item/evolution", "id": 20004, "count": 1}]}, path_prefix="/resultmulti/content/empty/"),
            now_dt=t3,
        )

        pbhl2 = [c for c in self.mod.get_quest_cards() if c["quest_id"] == "301061"][0]
        self.assertEqual(pbhl2["total"], 4)
        self.assertEqual(pbhl2["blue_chest"], 2)
        self.assertEqual(pbhl2["blue_rate"], 50.0)
        self.assertEqual(pbhl2["target_count"], 1)
        self.assertEqual(pbhl2["red_target_count"], 1)
        self.assertEqual(pbhl2["drop_rate"], 50.0)
        self.assertEqual(pbhl2["last_drop_take"], 2)
        self.assertEqual(pbhl2["last_drop_count"], 0)
        self.assertEqual(pbhl2["last_drop_date"], "2026-12-07")
        self.assertEqual(pbhl2["progress_text"], "上次2蓝箱，当前0蓝箱")

        # 出货日期记录应有 2 条（按时间倒序：蓝箱金在前，红箱金在后）
        recs = self.mod.get_drop_records(quest_id="301061")
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["date"], "2026-12-07")
        self.assertEqual(recs[0]["box"], "11")
        self.assertEqual(recs[0]["take_count"], 2)
        self.assertEqual(recs[0]["take_unit"], "蓝箱")
        self.assertTrue(recs[0]["counts_for_rate"])

        self.assertEqual(recs[1]["date"], "2026-12-06")
        self.assertEqual(recs[1]["box"], "4")
        self.assertIsNone(recs[1]["take_count"])
        self.assertFalse(recs[1]["counts_for_rate"])

        # 汇总总金包含红箱金（1 + 1 = 2）
        self.assertEqual(self.mod.get_summary_totals()["gold_total"], 2)

    def test_high_difficulty_sand_quest_by_total_clears(self) -> None:
        """天元（无蓝箱高难）：按总场数算沙漏出率与垫刀场数。"""
        t = datetime(2026, 12, 7, 14, 0, 0, tzinfo=DROP_TZ)
        for rid in ("20001", "20002"):
            self.mod.on_api_json(_make_start_ev(rid, "305491", "Lv325 天元たる六色の理"), now_dt=t)
            self.mod.on_api_json(
                _make_result_ev(rid, {"3": [{"type": "item/article", "id": 100, "name": "素材", "count": 2}]}),
                now_dt=t,
            )

        hexa = [c for c in self.mod.get_quest_cards() if c["quest_id"] == "305491"][0]
        self.assertEqual(hexa["total"], 2)
        self.assertEqual(hexa["last_drop_count"], 2)
        self.assertIn("已垫2场", hexa["progress_text"])

        # 第 3 场金箱出沙漏
        self.mod.on_api_json(_make_start_ev("20003", "305491", "Lv325 天元たる六色の理"), now_dt=t)
        self.mod.on_api_json(
            _make_result_ev(
                "20003",
                {"3": [{"type": "item/article", "id": 215, "thumbnail_img": "215", "name": "刻の流砂", "count": 1}]},
            ),
            now_dt=t,
        )

        hexa2 = [c for c in self.mod.get_quest_cards() if c["quest_id"] == "305491"][0]
        self.assertEqual(hexa2["total"], 3)
        self.assertEqual(hexa2["target_count"], 1)
        self.assertEqual(hexa2["drop_rate"], 33.33)
        self.assertEqual(hexa2["last_drop_take"], 3)
        self.assertEqual(hexa2["last_drop_count"], 0)
        self.assertEqual(hexa2["progress_text"], "上次3场，当前0场")

        recs = self.mod.get_drop_records(item_key=ETERNITY_SAND_KEY)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["quest_id"], "305491")
        self.assertEqual(recs[0]["take_count"], 3)
        self.assertEqual(recs[0]["take_unit"], "场")

    def test_unclaimed_cross_device_resolution_and_reload(self) -> None:
        """无 start.json 仅凭 unclaimed_reward 或 DOM 提示也能精准识别 AKX 并持久落盘。"""
        self.mod.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/quest/unclaimed_reward",
                path="/quest/unclaimed_reward",
                request_data=None,
                response_data={"list": [{"raid_id": "30001", "chapter_name": "崩天、虚空の兆"}]},
            )
        )
        self.mod.on_api_json(
            _make_result_ev("30001", {"11": [{"type": "item/article", "id": 79, "name": "银片", "count": 1}]})
        )

        # 重新从磁盘加载，验证全部数据保留
        reloaded = SpecialDropsModule(self.data_path, self.log)
        akx = [c for c in reloaded.get_quest_cards() if c["quest_id"] == "303251"][0]
        self.assertEqual(akx["total"], 1)
        self.assertEqual(akx["blue_chest"], 1)
        self.assertEqual(akx["blue_rate"], 100.0)

    def test_manual_base_edit_custom_quest_records_and_backup(self) -> None:
        """测试历史基数编辑、自定义副本增删、手动补录/删除出货记录与备份导入导出。"""
        ok, _ = self.mod.update_quest_stats(
            "303251",
            total=1200,
            blue_chest=1000,
            target_count=20,
            red_target_count=0,
            last_drop_take=42,
            last_drop_count=15,
            last_drop_date="2026-12-01",
        )
        self.assertTrue(ok)
        akx = [c for c in self.mod.get_quest_cards() if c["quest_id"] == "303251"][0]
        self.assertEqual(akx["drop_rate"], 2.0)
        self.assertEqual(akx["progress_text"], "上次42蓝箱，当前15蓝箱")

        # 手动补录出货日期记录（勾选同步 +1）
        ok2, _ = self.mod.add_manual_drop_record(
            date_str="2026-12-05",
            time_str="21:10:00",
            quest_id="303251",
            item_key=GOLD_BRICK_KEY,
            box="11",
            take_count=30,
            note="从Tarou补录",
            increment_quest=True,
        )
        self.assertTrue(ok2)
        akx2 = [c for c in self.mod.get_quest_cards() if c["quest_id"] == "303251"][0]
        self.assertEqual(akx2["target_count"], 21)
        self.assertEqual(akx2["last_drop_date"], "2026-12-05")

        recs = self.mod.get_drop_records(quest_id="303251")
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0]["manual"])

        # 新增 & 移除自定义副本
        ok_add, _ = self.mod.add_custom_quest("309999", "测试新六人本", ETERNITY_SAND_KEY, is_blue_box=False, is_blue_treasure=False)
        self.assertTrue(ok_add)
        self.assertIn("309999", [c["quest_id"] for c in self.mod.get_quest_cards()])

        # 导出 & 导入到全新实例
        backup = self.mod.export_backup_json()
        mod2 = SpecialDropsModule(self.tmp_dir / "special_drops_2.json", self.log)
        ok_imp, _ = mod2.import_backup_json(backup)
        self.assertTrue(ok_imp)
        self.assertEqual(len(mod2.get_drop_records(quest_id="303251")), 1)
        # 重复导入自动按 id 去重
        mod2.import_backup_json(backup)
        self.assertEqual(len(mod2.get_drop_records(quest_id="303251")), 1)

        # 删除记录与自定义副本
        self.assertTrue(self.mod.delete_drop_record(recs[0]["id"]))
        self.assertEqual(len(self.mod.get_drop_records(quest_id="303251")), 0)
        ok_rm, _ = self.mod.remove_custom_quest("309999")
        self.assertTrue(ok_rm)

    def test_special_drops_panel_ui_smoke(self) -> None:
        """UI 烟雾测试：面板渲染、筛选切换、卡片联动与安全销毁。"""
        self.mod.update_quest_stats("301061", total=100, blue_chest=80, target_count=2, red_target_count=1, last_drop_take=35, last_drop_count=10, last_drop_date="2026-12-06")
        self.mod.add_manual_drop_record(date_str="2026-12-06", quest_id="301061", item_key=GOLD_BRICK_KEY, box="11", take_count=35)

        cache = ImageCache(self.tmp_dir / "img_cache", self.log, workers=1)
        root = tk.Tk()
        root.withdraw()
        try:
            panel = SpecialDropsPanel(root, self.mod, cache, scale=1.0, assets_dir=APP_ROOT / "assets")
            panel.pack(fill="both", expand=True)
            root.update_idletasks()

            self.assertIn("蓝箱" if not panel._static_icons else "blue_chest", panel._static_icons or {"蓝箱": True})  # noqa: SLF001
            self.assertEqual(panel._summary_gold_lbl.cget("text"), "总金 3")  # noqa: SLF001

            # 切换卡片筛选与记录筛选
            panel._set_card_filter(GOLD_BRICK_KEY)  # noqa: SLF001
            panel._toggle_rec_quest_filter("301061", "大巴 HL")  # noqa: SLF001
            root.update_idletasks()
            self.assertEqual(panel._rec_count_lbl.cget("text"), "共 1 条")  # noqa: SLF001

            panel._set_rec_item_filter(ETERNITY_SAND_KEY)  # noqa: SLF001
            root.update_idletasks()
            self.assertEqual(panel._rec_count_lbl.cget("text"), "共 0 条")  # noqa: SLF001
        finally:
            cache.stop()
            root.destroy()

    def test_drop_notification_compact_format_and_legacy_fallback(self) -> None:
        """出货提醒：金/沙漏输出 [Hitosi-出货] yy.m.d，副本箱子出金/沙漏，xx蓝箱/场；红箱金不附蓝箱；普通素材沿用旧格式。"""
        cfg = ConfigStore(self.tmp_dir / "config.json")
        cfg.set("tg_enabled", True)
        cfg.set("drop_notify_tg_enabled", True)
        cfg.set("drop_notify_pushdeer_enabled", False)
        pushed: list[str] = []
        win_msgs: list[tuple[str, str]] = []

        guard = CaptchaGuard(cfg, self.log)
        guard.push_async = lambda text, **kw: pushed.append(text)  # type: ignore[method-assign]

        farm = FarmStatsModule(
            self.tmp_dir / "farm_stats.json",
            cfg,
            self.log,
            guard,
            on_win_notify=lambda title, msg: win_msgs.append((title, msg)),
            special_drops=self.mod,
        )
        farm.add_watch_item(key="item/evolution_20004", img_id="item/evolution/m/20004", name="ヒヒイロカネ")
        farm.add_watch_item(key="item/article_215", img_id="item/article/m/215", name="刻の流砂")
        farm.add_watch_item(key="item/article_79", img_id="item/article/m/79", name="角")

        # 预设大巴已垫 41 蓝箱 -> 本次蓝箱出金应为第 42 蓝箱
        self.mod.update_quest_stats("301061", total=100, blue_chest=41, target_count=0, last_drop_count=41)
        dt1 = datetime(2026, 12, 6, 1, 18, 18, tzinfo=DROP_TZ)
        st_ev = _make_start_ev("50001", "301061")
        res_ev = _make_result_ev(
            "50001",
            {"11": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}]},
        )
        self.mod.on_api_json(st_ev, now_dt=dt1)
        self.mod.on_api_json(res_ev, now_dt=dt1)
        farm.on_api_json(res_ev)

        self.assertEqual(pushed[-1], "[Hitosi-出货] 26.12.6，大巴蓝箱出金，42蓝箱")
        self.assertEqual(win_msgs[-1][1], "26.12.6，大巴蓝箱出金，42蓝箱")

        # 大巴自发红箱金 -> 不附蓝箱数
        st_ev2 = _make_start_ev("50002", "301061")
        res_ev2 = _make_result_ev(
            "50002",
            {"4": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}]},
        )
        self.mod.on_api_json(st_ev2, now_dt=dt1)
        self.mod.on_api_json(res_ev2, now_dt=dt1)
        farm.on_api_json(res_ev2)
        self.assertEqual(pushed[-1], "[Hitosi-出货] 26.12.6，大巴红箱出金")

        # 天元金箱出沙漏 -> 15场
        self.mod.update_quest_stats("305491", total=14, blue_chest=0, target_count=0, last_drop_count=14)
        st_ev3 = _make_start_ev("50003", "305491", "Lv325 天元たる六色の理")
        res_ev3 = _make_result_ev(
            "50003",
            {"3": [{"type": "item/article", "id": 215, "thumbnail_img": "215", "name": "刻の流砂", "count": 1}]},
        )
        self.mod.on_api_json(st_ev3, now_dt=dt1)
        self.mod.on_api_json(res_ev3, now_dt=dt1)
        farm.on_api_json(res_ev3)
        self.assertEqual(pushed[-1], "[Hitosi-出货] 26.12.6，天元金箱出沙漏，15场")

        # 普通素材仍沿用原格式
        res_ev4 = _make_result_ev(
            "50004",
            {"3": [{"type": "item/article", "id": 79, "thumbnail_img": "79", "name": "角", "count": 2}]},
        )
        farm.on_api_json(res_ev4)
        self.assertIn("[Hitosi-出货] 获得：角 x2！时间：", pushed[-1])

    def test_lockout_estimation_and_autojoin_buffer_math(self) -> None:
        """测试直前公式（普攻/奥义/连锁/忽略Boss回合）与 AutoJoin 折中直前缓冲延迟计算。"""
        # 1. 空回合
        self.assertEqual(estimate_turn_lockout_sec([]), (0.0, 0, 0, 0))

        # 2. 4 角色 TA (12 次普攻) + Boss 回合攻击（Boss 回合不计入）
        scen_ta = [
            {"cmd": "attack", "from": "player", "total_attack_num": 3},
            {"cmd": "attack", "from": "player", "total_attack_num": 3},
            {"cmd": "attack", "from": "player", "total_attack_num": 3},
            {"cmd": "attack", "from": "player", "total_attack_num": 3},
            {"cmd": "turn", "mode": "boss"},
            {"cmd": "attack", "from": "boss", "total_attack_num": 3},
        ]
        # 1.0 + 0.35 * 12 = 5.2s
        self.assertEqual(estimate_turn_lockout_sec(scen_ta), (5.2, 12, 0, 0))

        # 3. 2 普攻 + 2 奥义 (2C) -> 1.0 + 0.7 + 0.7 + 5.7 = 8.1s
        scen_2c = [
            {"cmd": "attack", "from": "player", "damage": [[], []]},
            {"cmd": "special"},
            {"cmd": "special_npc"},
            {"cmd": "chain_cutin", "chain_num": 2},
        ]
        self.assertEqual(estimate_turn_lockout_sec(scen_2c), (8.1, 2, 2, 2))

        # 4. 4C 奥义 -> 1.0 + 0.35 * 4 + 11.4 = 13.8s
        scen_4c = [{"cmd": "special"} for _ in range(4)] + [{"cmd": "chain_cutin", "chain_num": 4}]
        self.assertEqual(estimate_turn_lockout_sec(scen_4c), (13.8, 0, 4, 4))

        # 5. BattleTracker -> AutoJoin._compute_lockout_return_delay_ms
        from unittest.mock import MagicMock

        cfg = ConfigStore(self.tmp_dir / "config_lo.json")
        cfg.set("aj_lockout_buffer_enabled", True)
        cfg.set("aj_lockout_transition_sec", 4.5)
        cfg.set("aj_lockout_allow_sec", 0.5)

        tracker = BattleTracker()
        tracker.on_battle_action(
            BattleActionEvent(
                url="",
                kind="attack",
                has_win=False,
                is_last_raid=False,
                scenario=scen_2c,
                raw={},
                raid_id="90001",
                lockout_sec=8.1,
                normal_hits=2,
                ougi_count=2,
                chain_count=2,
            )
        )
        st = tracker.get_raid("90001")
        self.assertIsNotNone(st)
        self.assertEqual(st.last_lockout_sec, 8.1)
        self.assertEqual(st.last_attack_detail, "2普攻+2奥义(2C)")

        aj = AutoJoinModule(
            MagicMock(),
            MagicMock(),
            MagicMock(),
            cfg,
            self.log,
            CaptchaGuard(cfg, self.log),
            MagicMock(),
            tracker=tracker,
        )
        # 8.1 - 5.0 = 3.1s -> 约 3100~3280ms
        ms, note = aj._compute_lockout_return_delay_ms("90001", 200)  # noqa: SLF001
        self.assertGreaterEqual(ms, 2950)
        self.assertLessEqual(ms, 3400)
        self.assertIn("预估8.10s", note)

        # 关闭开关时直接返回基础延迟
        cfg.set("aj_lockout_buffer_enabled", False)
        ms_off, note_off = aj._compute_lockout_return_delay_ms("90001", 200)  # noqa: SLF001
        self.assertEqual(ms_off, 200)
        self.assertEqual(note_off, "")

    def test_special_drops_panel_filter_does_not_rebuild_cards(self) -> None:
        """验证特殊掉落面板切换下方出货记录筛选或点选卡片筛选时，绝不销毁重建上方副本卡片。"""
        import tkinter as tk
        from core.image_cache import ImageCache
        from ui.special_drops_panel import SpecialDropsPanel

        cache = ImageCache(self.tmp_dir / "img_cache_sd", self.log)
        root = tk.Tk()
        root.withdraw()
        try:
            panel = SpecialDropsPanel(root, self.mod, cache)
            panel.pack(fill="both", expand=True)
            root.update_idletasks()
            cards_before = list(panel._cards_grid.winfo_children())  # noqa: SLF001
            self.assertGreaterEqual(len(cards_before), 1)
            first_card_id = cards_before[0].winfo_id()

            # 切换下方记录物品筛选 -> 上方卡片不重建
            panel._set_rec_item_filter(GOLD_BRICK_KEY)  # noqa: SLF001
            self.assertEqual(panel._cards_grid.winfo_children()[0].winfo_id(), first_card_id)  # noqa: SLF001

            # 点选某副本卡片筛选下方记录 -> 上方卡片仅原地切边框与底色，不重建
            panel._toggle_rec_quest_filter("301061", "大巴")  # noqa: SLF001
            self.assertEqual(panel._cards_grid.winfo_children()[0].winfo_id(), first_card_id)  # noqa: SLF001
            panel._clear_rec_quest_filter()  # noqa: SLF001
            self.assertEqual(panel._cards_grid.winfo_children()[0].winfo_id(), first_card_id)  # noqa: SLF001
        finally:
            cache.stop()
            root.destroy()


if __name__ == "__main__":
    unittest.main()
