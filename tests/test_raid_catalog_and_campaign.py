"""副本库 UI 精简、期次编辑与活动名/备注、减半角标与自发每日上限冲突自动调回单元测试。"""

from __future__ import annotations

import sys
import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import quote

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.network_bus import ApiJsonEvent, BattleStartEvent, _is_watched_gbf_url
from core.raid_db import RaidCatalog, parse_campaign_news_html
from ui.raid_catalog_panel import EditionEditDialog, RaidCatalogPanel


def _all_label_texts(widget: tk.Misc) -> list[str]:
    out: list[str] = []
    for ch in widget.winfo_children():
        if isinstance(ch, tk.Label):
            out.append(str(ch.cget("text") or ""))
        out.extend(_all_label_texts(ch))
    return out


class TestRaidCatalogAndCampaign(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.log = LogBus(max_entries=300, console=False)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stage_detail_campaign_parsing_and_persistence(self) -> None:
        """实机 stage_detail 协议字段解析：AP减半、免门票、每日上限提升与活动结束回落。"""
        cat_path = self.tmp_dir / "raid_catalog.json"
        db = RaidCatalog(cat_path, logger=self.log)

        db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/2",
                path="/rest/quest/multi/stage_list/2",
                request_data=None,
                response_data={
                    "list": [
                        {"stage_id": "12051", "thumbnail_image": "high_astral"},
                        {"stage_id": "12081", "thumbnail_image": "high_ultimate_bahamut"},
                    ]
                },
            )
        )
        # 1. 减半期间：六龙 AP半减 + 免门票(use_item_consume=["0"]) + 次数提升(1->3)；极巴仅次数提升(1->3)不半减
        db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                path="/rest/quest/multi/stage_detail/2/5/12051",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305191",
                            "chapter_name": "ウィルナスＨＬ",
                            "thumbnail_image": "305191",
                            "action_point": 25,
                            "use_action_point": 25,
                            "is_half": True,
                            "is_free": False,
                            "is_adddrop": True,
                            "limited_count": 3,
                            "max_limited_count": 3,
                            "max_default_limited_count": 1,
                            "max_campaign_limited_count": 3,
                            "use_item_id": ["41"],
                            "use_item_name": ["真なる火のアニマ"],
                            "use_item_num": ["3"],
                            "use_item_consume": ["0"],
                        }
                    ]
                },
            )
        )
        db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/8/12081",
                path="/rest/quest/multi/stage_detail/2/8/12081",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305311",
                            "chapter_name": "神撃せし蒼き究極の竜",
                            "thumbnail_image": "305311",
                            "action_point": 100,
                            "use_action_point": 100,
                            "is_half": False,
                            "is_free": False,
                            "is_adddrop": False,
                            "limited_count": 3,
                            "max_limited_count": 3,
                            "max_default_limited_count": 1,
                            "max_campaign_limited_count": 3,
                            "use_item_id": ["138"],
                            "use_item_name": ["オメガユニット"],
                            "use_item_num": ["3"],
                            "use_item_consume": ["3"],
                        }
                    ]
                },
            )
        )

        wilnas = db.get("305191")
        subhl = db.get("305311")
        g_dragons = db.get_group("12051")
        g_subhl = db.get_group("12081")
        assert wilnas and subhl and g_dragons and g_subhl

        self.assertEqual(wilnas.daily_host_limit, 3)
        self.assertEqual(wilnas.default_daily_host_limit, 1)
        self.assertTrue(wilnas.campaign_half_ap)
        self.assertTrue(wilnas.campaign_free_treasure)
        self.assertTrue(wilnas.campaign_host_limit_up)
        self.assertTrue(wilnas.campaign_adddrop)

        self.assertTrue(g_dragons.campaign_half_ap)
        self.assertTrue(g_dragons.campaign_free_treasure)
        self.assertTrue(g_dragons.campaign_host_limit_up)
        self.assertEqual(g_dragons.campaign_max_limit, 3)

        self.assertFalse(subhl.campaign_half_ap)
        self.assertFalse(subhl.campaign_free_treasure)
        self.assertTrue(subhl.campaign_host_limit_up)
        self.assertFalse(g_subhl.campaign_half_ap)
        self.assertFalse(g_subhl.campaign_free_treasure)
        self.assertTrue(g_subhl.campaign_host_limit_up)

        # 落盘重读验证
        db_reloaded = RaidCatalog(cat_path, logger=self.log)
        g_dragons2 = db_reloaded.get_group("12051")
        wilnas2 = db_reloaded.get("305191")
        assert g_dragons2 and wilnas2
        self.assertTrue(g_dragons2.campaign_half_ap)
        self.assertTrue(g_dragons2.campaign_free_treasure)
        self.assertEqual(g_dragons2.campaign_max_limit, 3)
        self.assertEqual(wilnas2.daily_host_limit, 3)
        self.assertEqual(wilnas2.default_daily_host_limit, 1)

        # 2. 活动结束：stage_detail 返回常规值 -> 全部角标清空且上限回落至 1
        db_reloaded.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                path="/rest/quest/multi/stage_detail/2/5/12051",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305191",
                            "chapter_name": "ウィルナスＨＬ",
                            "thumbnail_image": "305191",
                            "action_point": 50,
                            "use_action_point": 50,
                            "is_half": False,
                            "is_free": False,
                            "is_adddrop": False,
                            "limited_count": 1,
                            "max_limited_count": 1,
                            "max_default_limited_count": 1,
                            "max_campaign_limited_count": 0,
                            "use_item_id": ["41"],
                            "use_item_name": ["真なる火のアニマ"],
                            "use_item_num": ["3"],
                            "use_item_consume": ["3"],
                        }
                    ]
                },
            )
        )
        wilnas3 = db_reloaded.get("305191")
        g_dragons3 = db_reloaded.get_group("12051")
        assert wilnas3 and g_dragons3
        self.assertEqual(wilnas3.daily_host_limit, 1)
        self.assertFalse(wilnas3.campaign_half_ap)
        self.assertFalse(wilnas3.campaign_free_treasure)
        self.assertFalse(wilnas3.campaign_host_limit_up)
        self.assertFalse(g_dragons3.campaign_half_ap)
        self.assertFalse(g_dragons3.campaign_free_treasure)
        self.assertFalse(g_dragons3.campaign_host_limit_up)
        self.assertEqual(g_dragons3.campaign_max_limit, 0)

    def test_autohost_auto_reconciles_daily_host_limit_on_campaign_end(self) -> None:
        """减半/次数提升活动结束时，自动将超限的 targetCount 调回当前上限并记日志，绝不动无限周回项。"""
        eng = UnifiedEngine(self.cfg, self.log)
        try:
            # 活动期间：六龙上限 3
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/2",
                    path="/rest/quest/multi/stage_list/2",
                    request_data=None,
                    response_data={"list": [{"stage_id": "12051", "thumbnail_image": "high_astral"}]},
                )
            )
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                    path="/rest/quest/multi/stage_detail/2/5/12051",
                    request_data=None,
                    response_data={
                        "list": [
                            {
                                "quest_id": "305191",
                                "chapter_name": "ウィルナスＨＬ",
                                "action_point": 25,
                                "is_half": True,
                                "limited_count": 3,
                                "max_limited_count": 3,
                                "max_default_limited_count": 1,
                                "max_campaign_limited_count": 3,
                            },
                            {
                                "quest_id": "305201",
                                "chapter_name": "ワムデュスＨＬ",
                                "action_point": 25,
                                "is_half": True,
                                "limited_count": 3,
                                "max_limited_count": 3,
                                "max_default_limited_count": 1,
                                "max_campaign_limited_count": 3,
                            },
                        ]
                    },
                )
            )
            eng.autohost.add_item("305191")
            eng.autohost.add_item("305201")
            eng.autohost.add_item("800011", name="特殊星本", unlimited=True)
            eng.autohost.update_item("800011", {"targetCount": 5, "unlimited": True})
            self.assertEqual(eng.autohost.get_item("305191")["targetCount"], 3)  # type: ignore[index]
            self.assertEqual(eng.autohost.get_item("305201")["targetCount"], 3)  # type: ignore[index]

            # 今日 305191 已打 1 次（尚在 1/3 未完成状态）
            eng.autohost.adjust_done_count("305191", 1)
            self.assertEqual(eng.autohost.get_item_progress("305191")["status"], "pending")

            # 活动结束，游戏 stage_detail 返回上限降回 1（且 305201 limited_count=0 今日已打满）
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                    path="/rest/quest/multi/stage_detail/2/5/12051",
                    request_data=None,
                    response_data={
                        "list": [
                            {
                                "quest_id": "305191",
                                "chapter_name": "ウィルナスＨＬ",
                                "action_point": 50,
                                "is_half": False,
                                "limited_count": 1,
                                "max_limited_count": 1,
                                "max_default_limited_count": 1,
                                "max_campaign_limited_count": 0,
                            },
                            {
                                "quest_id": "305201",
                                "chapter_name": "ワムデュスＨＬ",
                                "action_point": 50,
                                "is_half": False,
                                "limited_count": 0,
                                "max_limited_count": 1,
                                "max_default_limited_count": 1,
                                "max_campaign_limited_count": 0,
                            },
                        ]
                    },
                )
            )
            # 经由 raid_db.subscribe 联动自动将 targetCount 从 3 调回 1
            self.assertEqual(eng.autohost.get_item("305191")["targetCount"], 1)  # type: ignore[index]
            self.assertEqual(eng.autohost.get_item("305201")["targetCount"], 1)  # type: ignore[index]
            # 305191 今日已打 1 次，现已达新上限 1/1 -> 自动标为 done
            self.assertEqual(eng.autohost.get_item_progress("305191")["status"], "done")
            # 无限周回项绝不受影响
            self.assertTrue(eng.autohost.get_item("800011")["unlimited"])  # type: ignore[index]
            self.assertEqual(eng.autohost.get_item("800011")["targetCount"], 5)  # type: ignore[index]
            # 日志里有清晰调回记录
            msgs = [e.message for e in self.log.snapshot()]
            self.assertTrue(any("调回 1 次" in m and "305191" in m for m in msgs), msgs)

            # 同步验证 AutoHost._on_api_json 识别新字段 limited_count=0（且 max_limited_count=0 不误判）
            eng.autohost._on_api_json(  # noqa: SLF001
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                    path="/rest/quest/multi/stage_detail/2/5/12051",
                    request_data=None,
                    response_data={
                        "list": [
                            {"quest_id": "305201", "limited_count": 0, "max_limited_count": 1},
                            {"quest_id": "800011", "limited_count": 0, "max_limited_count": 0},
                        ]
                    },
                )
            )
            self.assertEqual(eng.autohost.get_item_progress("305201")["status"], "done")
            self.assertEqual(eng.autohost.get_item_progress("800011")["status"], "pending")

            # 运行期兜底：未打开多人列表直接跑自发，在第 1 次打完后第 2 次遇到上限弹窗 -> 判定次数提升结束并自动调回 1
            eng.raid_db._entries["305191"].daily_host_limit = 3  # noqa: SLF001
            eng.raid_db._entries["305191"].default_daily_host_limit = 1  # noqa: SLF001
            eng.raid_db._entries["305191"].campaign_host_limit_up = True  # noqa: SLF001
            eng.autohost.update_item("305191", {"targetCount": 3})
            eng.autohost.reset_today_progress("305191")
            eng.autohost.adjust_done_count("305191", 1)
            eng.autohost.run_mode = "queue"
            eng.autohost.phase = "supporter"
            eng.autohost.active_quest_id = "305191"
            eng.autohost._last_popup_act_at = 0.0  # noqa: SLF001
            eng.autohost.on_page_info({
                "page": "supporter",
                "hash": "#quest/supporter/305191/1",
                "popupHeader": "エラー",
                "popupBody": "本日の挑戦回数上限に達しています。",
            })
            self.assertEqual(eng.autohost.get_item("305191")["targetCount"], 1)  # type: ignore[index]
            self.assertFalse(eng.raid_db.get("305191").campaign_host_limit_up)  # type: ignore[union-attr]
        finally:
            eng.image_cache.stop()

    def test_treasureraid_auto_title_default_note_and_manual_edit(self) -> None:
        """月末战货自动提取真实活动名、默认开启年月小字备注、支持编辑且手动改名后锁定不被覆盖。"""
        cat_path = self.tmp_dir / "raid_catalog.json"
        db = RaidCatalog(cat_path, logger=self.log)

        # 先由路由创建通用占位名「月末战货 #180」
        db.on_hash_changed("#mypage", "#event/treasureraid180")
        ed_pre = db.get_edition("treasureraid180")
        assert ed_pre is not None
        self.assertEqual(ed_pre.title, "月末战货 #180")

        # 随后收到真实战货主页回包（含 hidden input title & event_id & period）
        html_body = (
            '<input type="hidden" id="title" value="うおとら絵巻">'
            '<input type="hidden" id="event_id" value="1180">'
            '<input type="hidden" id="period" value="12/29 17:00 ～ 1/6 20:59">'
            '<div data-quest-id="981721" data-chapter-name="色なき厄災" data-ap="20"></div>'
        )
        db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/treasureraid180/top/content/newindex",
                path="/treasureraid180/top/content/newindex",
                request_data=None,
                response_data={"data": quote(html_body), "option": {}},
            )
        )
        ed = db.get_edition("treasureraid180")
        assert ed is not None
        self.assertEqual(ed.title, "うおとら絵巻")
        self.assertEqual(ed.event_id, "1180")
        self.assertEqual(ed.default_note(), "26年12月")
        self.assertEqual(ed.display_note(), "26年12月")

        vh = db.get("981721")
        assert vh is not None
        ctx = db.get_context_label(vh)
        self.assertIn("うおとら絵巻（26年12月）", ctx)
        self.assertIn("VH·门票", ctx)

        # 用户手动编辑期次名与自定义备注 -> 锁定标题，再次进入活动主页不再被覆盖
        db.update_edition("treasureraid180", title="鱼虎绘卷", note="年末战货")
        ed2 = db.get_edition("treasureraid180")
        assert ed2 is not None
        self.assertEqual(ed2.title, "鱼虎绘卷")
        self.assertTrue(ed2.title_locked)
        self.assertEqual(ed2.display_note(), "年末战货")

        db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/treasureraid180/top/content/newindex",
                path="/treasureraid180/top/content/newindex",
                request_data=None,
                response_data={"data": quote(html_body), "option": {}},
            )
        )
        self.assertEqual(db.get_edition("treasureraid180").title, "鱼虎绘卷")  # type: ignore[union-attr]

        # 清空自定义备注 -> 自动回退活动开启年月（26年12月）
        db.update_edition("treasureraid180", note="")
        self.assertEqual(db.get_edition("treasureraid180").display_note(), "26年12月")  # type: ignore[union-attr]

        # 持久化重读保持一致
        db_reloaded = RaidCatalog(cat_path, logger=self.log)
        ed3 = db_reloaded.get_edition("treasureraid180")
        assert ed3 is not None
        self.assertEqual(ed3.title, "鱼虎绘卷")
        self.assertTrue(ed3.title_locked)
        self.assertEqual(ed3.display_note(), "26年12月")

    def test_raid_catalog_panel_ui_optimizations(self) -> None:
        """验证副本库全部 UI 优化：折叠多人、分区减半角标、抽屉无x个副本、副本条点击直跳/无已验链接/仅Boss名、期次编辑与小字备注。"""
        eng = UnifiedEngine(self.cfg, self.log)
        eng.session._client = MagicMock(alive=True)  # noqa: SLF001
        eng.navigator.jump_now = MagicMock(return_value=True)  # type: ignore[method-assign]

        # 构造带减半/免门票/次数提升的多人本与带真实活动名的月末战货期次
        eng.raid_db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/2",
                path="/rest/quest/multi/stage_list/2",
                request_data=None,
                response_data={"list": [{"stage_id": "12051", "thumbnail_image": "high_astral"}]},
            )
        )
        eng.raid_db.update_group_note("12051", "六龙")
        eng.raid_db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                path="/rest/quest/multi/stage_detail/2/5/12051",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305191",
                            "chapter_name": "ウィルナスＨＬ",
                            "thumbnail_image": "305191",
                            "action_point": 25,
                            "use_action_point": 25,
                            "is_half": True,
                            "is_free": False,
                            "limited_count": 3,
                            "max_limited_count": 3,
                            "max_default_limited_count": 1,
                            "max_campaign_limited_count": 3,
                            "use_item_id": ["41"],
                            "use_item_name": ["真なる火のアニマ"],
                            "use_item_num": ["3"],
                            "use_item_consume": ["0"],
                        }
                    ]
                },
            )
        )
        eng.raid_db.on_battle_start(
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                raid_id="1001",
                quest_id="305191",
                boss_name="Lv200 ウィルナス",
                boss_img_id="6205743",
                raw={},
            )
        )
        eng.raid_db.set_host_url("305191", "#quest/supporter/305191/1/0/41", source="game_verified", verified=True)

        # 月末战货期次
        html_body = (
            '<input type="hidden" id="title" value="うおとら絵巻">'
            '<input type="hidden" id="event_id" value="1180">'
            '<input type="hidden" id="period" value="12/29 17:00 ～ 1/6 20:59">'
            '<div data-quest-id="981721" data-chapter-name="色なき厄災" data-ap="20"></div>'
        )
        eng.raid_db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/treasureraid180/top/content/newindex",
                path="/treasureraid180/top/content/newindex",
                request_data=None,
                response_data={"data": quote(html_body), "option": {}},
            )
        )

        # 避免单元测试触发真实网络下载图片导致临时目录竞态
        eng.image_cache.get_quest_png = lambda *a, **kw: None  # type: ignore[method-assign]
        eng.image_cache.get_boss_png = lambda *a, **kw: None  # type: ignore[method-assign]
        eng.image_cache.get_group_png = lambda *a, **kw: None  # type: ignore[method-assign]
        eng.image_cache.get_url_png = lambda *a, **kw: None  # type: ignore[method-assign]

        root = tk.Tk()
        root.withdraw()
        try:
            panel = RaidCatalogPanel(root, eng.raid_db, eng.image_cache, self.cfg, autohost=eng.autohost)
            panel.pack(fill="both", expand=True)
            root.update_idletasks()

            # 1. 分区瓷砖上展示 半减 / 免门票 / ×3 角标
            tile_ref = panel._group_tile_refs["12051"]  # noqa: SLF001
            self.assertEqual(tile_ref["camp_badges"], ("半减", "免门票", "×3"))

            # 2. 点开分区抽屉：标题只有「六龙」，没有「个副本」
            panel._toggle_group_expand("12051")  # noqa: SLF001
            root.update_idletasks()
            self.assertIsNotNone(panel._drawer_title_lbl)  # noqa: SLF001
            self.assertEqual(panel._drawer_title_lbl.cget("text"), "六龙")  # type: ignore[union-attr]  # noqa: SLF001
            self.assertNotIn("个副本", panel._drawer_title_lbl.cget("text"))  # type: ignore[union-attr]  # noqa: SLF001

            # 3. 副本卡片：无「已验链接」，第二行只有 Boss 名（无 #305191 / AP / BP），点击副本名直跳自发
            card_ref = panel._entry_card_refs["multi"]["305191"]  # noqa: SLF001
            card_texts = _all_label_texts(card_ref["row"])  # type: ignore[arg-type]
            self.assertNotIn("已验链接", card_texts)
            self.assertEqual(card_ref["boss_lbl"].cget("text"), "Lv200 ウィルナス")  # type: ignore[union-attr]
            self.assertFalse(any("#305191" in t or "AP " in t or "刷过" in t for t in card_texts), card_texts)

            self.assertEqual(card_ref["title_lbl"].cget("cursor"), "hand2")  # type: ignore[union-attr]
            panel._on_jump_to_quest(eng.raid_db.get("305191"))  # type: ignore[arg-type]  # noqa: SLF001
            eng.navigator.jump_now.assert_called_once()
            self.assertIn("#quest/supporter/305191/1/0/41", eng.navigator.jump_now.call_args[0][0])

            # 4. 上方多人自发支持折叠并持久化
            self.assertTrue(panel._multi_open)  # noqa: SLF001
            self.assertTrue(bool(panel._multi_content.pack_info()))  # noqa: SLF001
            panel._toggle_multi_open()  # noqa: SLF001
            self.assertFalse(panel._multi_open)  # noqa: SLF001
            self.assertFalse(self.cfg.get("raid_catalog_multi_open"))
            self.assertEqual(panel._multi_arrow.cget("text"), "▸")  # noqa: SLF001
            panel._toggle_multi_open()  # noqa: SLF001
            self.assertTrue(panel._multi_open)  # noqa: SLF001
            self.assertTrue(self.cfg.get("raid_catalog_multi_open"))

            # 5. 月末战货期次列表与详情：展示真实活动名与默认年月小字备注，且支持弹窗编辑
            panel._go_coll_level(2, "treasureraid")  # noqa: SLF001
            root.update_idletasks()
            l2_texts = _all_label_texts(panel._coll_body)  # noqa: SLF001
            self.assertIn("うおとら絵巻", l2_texts)
            self.assertIn("26年12月", l2_texts)
            self.assertIn("编", l2_texts)
            self.assertNotIn("#180", l2_texts)

            coll = eng.raid_db.get_collection("treasureraid")
            ed = eng.raid_db.get_edition("treasureraid180")
            assert coll and ed
            dlg = EditionEditDialog(root, eng.raid_db, coll, edition=ed)
            dlg._title_var.set("鱼虎绘卷")  # noqa: SLF001
            dlg._note_var.set("26年12月 · 新年")  # noqa: SLF001
            dlg._save()  # noqa: SLF001

            panel.refresh(force=False)
            root.update_idletasks()
            l2_texts_after = _all_label_texts(panel._coll_body)  # noqa: SLF001
            self.assertIn("鱼虎绘卷", l2_texts_after)
            self.assertIn("26年12月 · 新年", l2_texts_after)

            panel._go_coll_level(3, "treasureraid", "treasureraid180")  # noqa: SLF001
            root.update_idletasks()
            l3_texts = _all_label_texts(panel._coll_body)  # noqa: SLF001
            self.assertIn("鱼虎绘卷", l3_texts)
            self.assertFalse(any("#event/treasureraid180" in t or "展示 " in t for t in l3_texts), l3_texts)
        finally:
            eng.image_cache.stop()
            root.destroy()

    def test_campaign_news_lifecycle_upcoming_active_and_auto_expire(self) -> None:
        """公告减半全生命周期：预公告不误亮 → 开跑自动亮全分区半减/免门票/+2 → 到期自动清标并调回自发次数。"""
        self.assertTrue(_is_watched_gbf_url("https://game.granbluefantasy.jp/news/news_detail/13875")[0])

        news_html = (
            '<div id="prt-half-quest" class="category_title">AP・BP 1/2キャンペーン</div>'
            '<ul><li><div class="list_comment_pb"><div>■期間</div>'
            '2026/12/21(月) 14:00 ～ 2027/2/1(月) 4:59<br></div></li>'
            '<table><tbody>'
            '<tr><td>ティアマト討伐戦 </td><td><font color="#00ff00">AP0</font></td></tr>'
            '<tr><td colspan="3"><hr></td></tr>'
            '<tr><td>ウィルナスＨＬ</td><td>AP25 BP2</td></tr>'
            '</tbody></table></ul>'
            '<div class="category_title">フリークエスト AP 1/2キャンペーン</div>'
            '<ul><li>■期間 2026/12/21(月) 14:00 ～ 2027/2/1(月) 4:59</li></ul>'
            '<div id="prt-half-treasure" class="category_title">マルチバトル  消費トレジャー0キャンペーン</div>'
            '<ul><li><div class="list_comment_pb"><div>■期間</div>'
            '2026/12/21(月) 14:00 ～ 2027/2/1(月) 4:59<br></div>'
            '<div class="list_comment_pb"><div>■対象クエスト</div>'
            'ウィルナスＨＬ<br>邂逅、黒銀の翼ＨＬ<br></div></li></ul>'
            '<div class="category_title">マルチバトル 挑戦可能回数UPキャンペーン</div>'
            '<ul><li><div class="list_comment_pb"><div>■期間</div>'
            '2026/12/21(月) 14:00 ～ 2027/2/1(月) 4:59<br>'
            '<div>■詳細</div>'
            'Pro対象外のマルチバトル：挑戦回数＋2回<br>'
            'Pro対象のマルチバトル：挑戦回数3倍<br></div></li></ul>'
            '<div class="category_title">エンジェル・ヘイロー Pro 挑戦可能回数UPキャンペーン</div>'
            '<ul><li>■期間 2026/12/21(月) 14:00 ～ 2027/2/1(月) 4:59</li></ul>'
        )
        parsed = parse_campaign_news_html("13875", "ゆく年くる年キャンペーン開催！", news_html)
        self.assertEqual([w.kind for w in parsed], ["half_ap", "free_treasure", "host_limit_up"])
        self.assertEqual(parsed[0].quests, ["ティアマト討伐戦", "ウィルナスＨＬ"])
        self.assertEqual(parsed[1].quests, ["ウィルナスＨＬ", "邂逅、黒銀の翼ＨＬ"])
        self.assertTrue(parsed[2].all_multi)
        self.assertEqual(parsed[2].limit_delta, 2)

        eng = UnifiedEngine(self.cfg, self.log)
        try:
            # 预先收录 3 个分区（R岛主、六龙、极巴）
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/1",
                    path="/rest/quest/multi/stage_list/1",
                    request_data=None,
                    response_data={"list": [{"stage_id": "11011", "thumbnail_image": "normal_hard"}]},
                )
            )
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/2",
                    path="/rest/quest/multi/stage_list/2",
                    request_data=None,
                    response_data={
                        "list": [
                            {"stage_id": "12051", "thumbnail_image": "high_astral"},
                            {"stage_id": "12081", "thumbnail_image": "high_ultimate_bahamut"},
                        ]
                    },
                )
            )
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/1/1/11011",
                    path="/rest/quest/multi/stage_detail/1/1/11011",
                    request_data=None,
                    response_data={"list": [{"quest_id": "300041", "chapter_name": "ティアマト討伐戦", "action_point": 10}]},
                )
            )
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                    path="/rest/quest/multi/stage_detail/2/5/12051",
                    request_data=None,
                    response_data={
                        "list": [
                            {
                                "quest_id": "305191",
                                "chapter_name": "ウィルナスＨＬ",
                                "action_point": 50,
                                "is_half": False,
                                "max_limited_count": 1,
                                "max_default_limited_count": 1,
                            }
                        ]
                    },
                )
            )
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/8/12081",
                    path="/rest/quest/multi/stage_detail/2/8/12081",
                    request_data=None,
                    response_data={
                        "list": [
                            {
                                "quest_id": "305311",
                                "chapter_name": "神撃せし蒼き究極の竜",
                                "action_point": 100,
                                "is_half": False,
                                "max_limited_count": 1,
                                "max_default_limited_count": 1,
                            }
                        ]
                    },
                )
            )

            # 1. 活动开启前（2026-12-20 18:00 JST = 09:00 UTC）读到预告公告 -> 不提前亮标，状态为 upcoming
            before_start = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
            eng.raid_db.ingest_news_article("13875", "ゆく年くる年キャンペーン開催！", news_html, now_utc=before_start)
            self.assertTrue(eng.raid_db.has_ingested_news("13875"))
            self.assertEqual(eng.raid_db.campaign_status_summary(now_utc=before_start), ("upcoming", "预告 · 12/21 14:00 开启"))
            self.assertFalse(eng.raid_db.get_group("12051").campaign_half_ap)  # type: ignore[union-attr]
            self.assertFalse(eng.raid_db.get_group("12051").campaign_free_treasure)  # type: ignore[union-attr]
            self.assertFalse(eng.raid_db.get_group("12051").campaign_host_limit_up)  # type: ignore[union-attr]

            # 2. 活动开启后（2026-12-21 14:05 JST = 05:05 UTC）-> 自动全分区生效，六龙上限 1+2=3，极巴仅次数提升
            during = datetime(2026, 12, 21, 5, 5, tzinfo=timezone.utc)
            eng.raid_db.sync_campaign_schedule(now_utc=during)
            self.assertEqual(eng.raid_db.campaign_status_summary(now_utc=during), ("active", "减半中 · 至 02/01 04:59"))
            g_r = eng.raid_db.get_group("11011")
            g_6d = eng.raid_db.get_group("12051")
            g_sub = eng.raid_db.get_group("12081")
            assert g_r and g_6d and g_sub
            self.assertTrue(g_r.campaign_half_ap)
            self.assertFalse(g_r.campaign_free_treasure)
            self.assertTrue(g_r.campaign_host_limit_up)
            self.assertEqual(g_r.campaign_limit_delta, 2)

            self.assertTrue(g_6d.campaign_half_ap)
            self.assertTrue(g_6d.campaign_free_treasure)
            self.assertTrue(g_6d.campaign_host_limit_up)
            self.assertEqual(eng.raid_db.get("305191").daily_host_limit, 3)  # type: ignore[union-attr]

            self.assertFalse(g_sub.campaign_half_ap)
            self.assertFalse(g_sub.campaign_free_treasure)
            self.assertTrue(g_sub.campaign_host_limit_up)
            self.assertEqual(eng.raid_db.get("305311").daily_host_limit, 3)  # type: ignore[union-attr]

            # 实机中 stage_detail 仍会返回 use_item_consume=["3"]，验证绝不冲掉公告的免门票状态
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/5/12051",
                    path="/rest/quest/multi/stage_detail/2/5/12051",
                    request_data=None,
                    response_data={
                        "list": [
                            {
                                "quest_id": "305191",
                                "chapter_name": "ウィルナスＨＬ",
                                "action_point": 25,
                                "is_half": True,
                                "is_free": False,
                                "max_limited_count": 3,
                                "max_default_limited_count": 1,
                                "max_campaign_limited_count": 3,
                                "use_item_id": ["41"],
                                "use_item_num": ["3"],
                                "use_item_consume": ["3"],
                            }
                        ]
                    },
                )
            )
            self.assertTrue(eng.raid_db.get("305191").campaign_free_treasure)  # type: ignore[union-attr]
            self.assertTrue(eng.raid_db.get_group("12051").campaign_free_treasure)  # type: ignore[union-attr]

            # 用户在活动期间将六龙与极巴加入自动自发（目标次数 3）
            eng.autohost.add_item("305191")
            eng.autohost.add_item("305311")
            self.assertEqual(eng.autohost.get_item("305191")["targetCount"], 3)  # type: ignore[index]
            self.assertEqual(eng.autohost.get_item("305311")["targetCount"], 3)  # type: ignore[index]

            # 3. 活动到期（2027-02-01 05:05 JST = 2027-01-31 20:05 UTC），即使不打开多人页也自动回收角标并把自发次数调回 1
            after_end = datetime(2027, 1, 31, 20, 5, tzinfo=timezone.utc)
            eng.raid_db.sync_campaign_schedule(now_utc=after_end)
            self.assertEqual(eng.raid_db.campaign_status_summary(now_utc=after_end), ("", ""))
            self.assertFalse(eng.raid_db.get_group("12051").campaign_half_ap)  # type: ignore[union-attr]
            self.assertFalse(eng.raid_db.get_group("12051").campaign_free_treasure)  # type: ignore[union-attr]
            self.assertFalse(eng.raid_db.get_group("12051").campaign_host_limit_up)  # type: ignore[union-attr]
            self.assertEqual(eng.raid_db.get("305191").daily_host_limit, 1)  # type: ignore[union-attr]
            self.assertEqual(eng.raid_db.get("305311").daily_host_limit, 1)  # type: ignore[union-attr]
            self.assertEqual(eng.autohost.get_item("305191")["targetCount"], 1)  # type: ignore[index]
            self.assertEqual(eng.autohost.get_item("305311")["targetCount"], 1)  # type: ignore[index]

            # 验证通过 /news/news_detail/13875 API JSON 包装格式（{"items": [...]}）也能直接入库
            db_api = RaidCatalog(self.tmp_dir / "api_news_catalog.json", logger=self.log)
            db_api.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/news/news_detail/13875",
                    path="/news/news_detail/13875",
                    request_data=None,
                    response_data={"items": [{"id": 13875, "title": "ゆく年くる年キャンペーン開催！", "contents": news_html}]},
                )
            )
            self.assertTrue(db_api.has_ingested_news("13875"))
            self.assertEqual(len(db_api.campaign_windows()), 3)
        finally:
            eng.image_cache.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
