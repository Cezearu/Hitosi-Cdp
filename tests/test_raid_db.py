"""副本数据库 v2（RaidCatalog）与全链路交互单元测试（严格隔离至 TemporaryDirectory）。"""

from __future__ import annotations

import json
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.image_cache import ImageCache, group_thumb_url, quest_thumb_url
from core.logger import LogBus
from core.network_bus import ApiJsonEvent, BattleStartEvent, NetworkBus
from core.raid_db import RaidCatalog, is_exact_boss_name
from core.session import GbfSession
from modules.autojoin import AutoJoinModule
from modules.boss_refresh import BossRefreshModule
from modules.farm_stats import FarmStatsModule
from modules.superkey import SuperKeyModule


class _DummyNav:
    def __init__(self) -> None:
        self.reloads: list[dict] = []

    def reload(self, **kwargs) -> None:
        self.reloads.append(kwargs)


class RaidDbV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.log = LogBus(max_entries=200, console=False)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")
        self.db = RaidCatalog(self.tmp_dir / "raid_catalog.json", logger=self.log)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_sample_multi(self) -> None:
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/2",
                path="/rest/quest/multi/stage_list/2",
                request_data=None,
                response_data={
                    "list": [
                        {"stage_id": "12061", "thumbnail_image": "high_proto_bahamut"},
                        {"stage_id": "12072", "thumbnail_image": "high_diaspora_2"},
                        {"stage_id": "12081", "thumbnail_image": "high_ultimate_bahamut"},
                    ]
                },
            )
        )
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/1/12061",
                path="/rest/quest/multi/stage_detail/2/1/12061",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "301061",
                            "chapter_name": "邂逅、黒銀の翼ＨＬ",
                            "thumbnail_image": "301061",
                            "action_point": 90,
                        }
                    ]
                },
            )
        )
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/1/12072",
                path="/rest/quest/multi/stage_detail/2/1/12072",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305411",
                            "chapter_name": "シエテＨＬ",
                            "thumbnail_image": "305411",
                            "action_point": 100,
                        }
                    ]
                },
            )
        )
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/4",
                path="/rest/quest/multi/stage_list/4",
                request_data=None,
                response_data={
                    "list": [{"stage_id": "12101", "thumbnail_image": "unlimited_versusia"}]
                },
            )
        )
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/4/1/12101",
                path="/rest/quest/multi/stage_detail/4/1/12101",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305701",
                            "chapter_name": "顕現せし破壊の化身",
                            "thumbnail_image": "305701",
                            "action_point": 100,
                        }
                    ]
                },
            )
        )

    def test_v1_to_v2_migration_cleanup_and_backup(self) -> None:
        """验证 v1 -> v2 自动备份、清除纯 Wiki 垃圾与错配别名/Boss，并归档 9805xx 至月末战货 #179。"""
        v1_path = self.tmp_dir / "legacy_catalog.json"
        v1_payload = {
            "version": 1,
            "groups": [
                {"group_id": "12061", "category": "high", "group_name": "旧错配名", "group_thumb": "high_proto_bahamut", "order": 8},
            ],
            "raids": [
                # 纯 wiki 废记录 -> 必须清除
                {"quest_id": "100001", "chapter_name": "", "category": "event", "sources": ["wiki"], "aliases": ["Siero's Request"]},
                # 纯 seed 幻影记录 -> 必须清除
                {"quest_id": "305501", "chapter_name": "旧极法", "category": "high", "sources": ["seed"], "aliases": ["极法"]},
                # 真实游戏多人本（含旧错配 boss_name 和备注）-> 保留并洗净
                {
                    "quest_id": "305161",
                    "chapter_name": "降臨、調停の翼ＨＬ",
                    "quest_thumb": "305161",
                    "boss_names": ["Lv250 ベルゼバブ", "Lv200 ジ・オーダー・グランデ<!--"],
                    "category": "high",
                    "group_id": "12061",
                    "note": "旧备注",
                    "aliases": ["巴布"],
                    "sources": ["seed", "game_api"],
                },
                # 战货 179 副本 -> 自动归档至 treasureraid179
                {
                    "quest_id": "980521",
                    "chapter_name": "魔に隷属する獣",
                    "boss_names": ["Lv30 魔族に従属せし凶獣"],
                    "boss_img_id": "1300253",
                    "category": "event",
                    "sources": ["farm_stats", "game_api", "game_battle"],
                },
                # 木人 -> 归入未分类
                {
                    "quest_id": "990011",
                    "chapter_name": "",
                    "boss_names": ["オールド・木人"],
                    "category": "event",
                    "sources": ["farm_stats"],
                },
            ],
        }
        v1_path.write_text(json.dumps(v1_payload, ensure_ascii=False), encoding="utf-8")

        migrated = RaidCatalog(v1_path, logger=self.log)
        self.assertTrue((self.tmp_dir / "legacy_catalog.v1.bak.json").exists())
        self.assertIsNone(migrated.get("100001"))
        self.assertIsNone(migrated.get("305501"))

        gohl = migrated.get("305161")
        self.assertIsNotNone(gohl)
        assert gohl is not None
        self.assertEqual(gohl.scope, "multi")
        self.assertEqual(gohl.display_title, "降臨、調停の翼ＨＬ")
        self.assertEqual(gohl.note, "")
        self.assertEqual(gohl.aliases, [])
        self.assertEqual(gohl.boss_names, ["Lv200 ジ・オーダー・グランデ"])

        vh = migrated.get("980521")
        assert vh is not None
        self.assertEqual(vh.scope, "event")
        self.assertEqual(vh.collection_id, "treasureraid")
        self.assertEqual(vh.edition_id, "treasureraid179")
        self.assertEqual(vh.difficulty_tag, "VH·门票")
        self.assertIn("月末战货 #179", migrated.get_context_label(vh))

        dummy = migrated.get("990011")
        assert dummy is not None
        self.assertEqual(dummy.scope, "unclassified")

    def test_new_multi_group_insert_preserves_user_notes_without_shift(self) -> None:
        """验证游戏中间插入新分区（如 6人禁祸 HARD）时自动标 NEW 且已有分区的 user_note 按 group_id 绑定绝不串位。"""
        self._seed_sample_multi()
        self.db.update_group_note("12081", "极巴")
        self.db.update_group_note("12061", "大巴超巴")

        # 模拟游戏在 12072 与 12081 之间插入新分区 12074
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/2",
                path="/rest/quest/multi/stage_list/2",
                request_data=None,
                response_data={
                    "list": [
                        {"stage_id": "12061", "thumbnail_image": "high_proto_bahamut"},
                        {"stage_id": "12072", "thumbnail_image": "high_diaspora_2"},
                        {"stage_id": "12074", "thumbnail_image": "high_odiant_hard_2"},
                        {"stage_id": "12081", "thumbnail_image": "high_ultimate_bahamut"},
                    ]
                },
            )
        )
        grps = self.db.all_groups("high")
        self.assertEqual([g.group_id for g in grps], ["12061", "12072", "12074", "12081"])
        g_new = self.db.get_group("12074")
        g_sub = self.db.get_group("12081")
        assert g_new is not None and g_sub is not None
        self.assertTrue(g_new.is_new)
        self.assertEqual(g_sub.order, 4)
        self.assertEqual(g_sub.user_note, "极巴")
        self.assertIn("unlimited_versusia", group_thumb_url("unlimited_versusia"))
        self.assertIn("305701.png", quest_thumb_url("305701"))

    def test_event_route_auto_capture_banner_sniffing_merge_and_flat_collection(self) -> None:
        """验证活动路由上下文归档、Banner 零开销嗅探、未知前缀合并学习、扁平自建合集与安全删除。"""
        # 1. 进入新一期战货 #event/treasureraid180 -> 嗅探 Banner（含杂图与重复 start 变体） -> 跳入选召页 980641
        self.db.on_hash_changed("#quest/index", "#event/treasureraid180")
        b_sr = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/event/treasureraid180/assets/other/sr_banner.png"
        b_proud = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/event/treasureraid180/assets/other/98060/banner_proud.png"
        b_hell = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/event/treasureraid180/assets/other/banner_hell.png"
        b_multi = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/event/treasureraid180/assets/other/98063/banner_multi.png"
        b_start = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/treasureraid180/banner_event_start_1.png"
        b_start_dup = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/treasureraid180/banner_event_start_12.png"
        for u in (b_sr, b_proud, b_hell, b_multi, b_start, b_start_dup):
            self.db.on_asset_url(u)
        self.db.on_hash_changed("#event/treasureraid180", "#quest/supporter/980641/1")

        ed180 = self.db.get_edition("treasureraid180")
        self.assertIsNotNone(ed180)
        assert ed180 is not None
        self.assertEqual(ed180.banner_url, b_start)
        self.assertEqual(ed180.candidate_banners, [b_multi, b_start])
        tr_coll = self.db.get_collection("treasureraid")
        assert tr_coll is not None
        self.assertEqual(tr_coll.banner_url, b_start)
        q641 = self.db.get("980641")
        assert q641 is not None
        self.assertEqual(q641.scope, "event")
        self.assertEqual(q641.edition_id, "treasureraid180")
        self.assertEqual(q641.difficulty_tag, "HL")

        # 2. 遇到未知前缀 #event/subjugation008 -> 自动新建待整理项 -> 合并进神灭战(terra)并自动学会新前缀
        self.db.on_hash_changed("#quest/index", "#event/subjugation008")
        self.db.on_hash_changed("#event/subjugation008", "#quest/supporter/989101/1")
        auto_c = self.db.get_collection("auto_subjugation")
        self.assertIsNotNone(auto_c)
        assert auto_c is not None
        self.assertTrue(auto_c.auto_discovered)

        merged = self.db.merge_collection("auto_subjugation", "terra")
        assert merged is not None
        self.assertIn("subjugation", merged.hash_prefixes)
        self.assertIsNone(self.db.get_collection("auto_subjugation"))
        ed_sub = self.db.get_edition("subjugation008")
        assert ed_sub is not None
        self.assertEqual(ed_sub.collection_id, "terra")

        # 3. 扁平自建合集（特殊星本，不绑 #event/*）+ 隐藏过滤 + 安全删除退回未分类
        halo = self.db.create_collection("特殊星本合集", mode="flat", hash_prefixes=[])
        assert halo is not None
        self.db.archive_quest_to_collection(
            "500131",
            collection_id=halo.collection_id,
            difficulty_tag="次元星本",
            chapter_name="ディメンション・ヘイロー",
        )
        q_halo = self.db.get("500131")
        assert q_halo is not None
        self.assertEqual(self.db.get_context_label(q_halo), "特殊星本合集 · 次元星本")

        # 隐藏一次性副本：默认搜索/列表过滤，include_hidden=True 可见
        self.db.set_quest_hidden("500131", True)
        self.assertEqual(self.db.entries_for_collection(halo.collection_id, include_hidden=False), [])
        self.assertEqual(len(self.db.entries_for_collection(halo.collection_id, include_hidden=True)), 1)
        self.assertFalse(any(e.quest_id == "500131" for e in self.db.search("ヘイロー")))

        # 删除合集 -> 副本安全退回未分类不丢失
        moved = self.db.delete_collection(halo.collection_id)
        self.assertEqual(moved, 1)
        q_halo_after = self.db.get("500131")
        assert q_halo_after is not None
        self.assertEqual(q_halo_after.scope, "unclassified")

    def test_cross_device_unclaimed_meta_backfills_boss_kill(self) -> None:
        """验证手机打本（如天元）、电脑收菜页结算时凭未领取页元数据精准补记 Boss 击杀。"""
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/2/1/12091",
                path="/rest/quest/multi/stage_detail/2/1/12091",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305491",
                            "chapter_name": "天元たる六色の理",
                            "thumbnail_image": "305491",
                            "action_point": 100,
                        }
                    ]
                },
            )
        )
        self.db.on_battle_start(
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                raid_id="100",
                quest_id="305491",
                boss_name="Lv325 天元たる六色の理",
                boss_img_id="7300843",
                raw={},
            )
        )
        captcha = CaptchaGuard(self.cfg, self.log)
        farm = FarmStatsModule(self.tmp_dir / "farm_stats.json", self.cfg, self.log, captcha, raid_db=self.db)

        # AutoCollect 在未领取页看到手机打完的天元（47623666808），传入 DOM 元数据
        farm.remember_unclaimed_raids([
            {"raidId": "47623666808", "questId": "", "chapterName": "天元たる六色の理", "bossImgId": ""}
        ])
        # 结算 JSON 故意不包含 quest_id / enemy_name，仅含掉落
        farm.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/resultmulti/content/index/47623666808",
                path="/resultmulti/content/index/47623666808",
                request_data=None,
                response_data={
                    "option": {
                        "result_data": {
                            "rewards": {
                                "reward_list": {
                                    "1": [{"type": "10", "id": "591", "name": "天元の結晶", "count": 2}]
                                }
                            }
                        }
                    }
                },
            )
        )
        agg = farm.aggregate("all")
        q_hit = next((q for q in agg["quests"] if q["questId"] == "305491"), None)
        self.assertIsNotNone(q_hit)
        assert q_hit is not None
        self.assertEqual(q_hit["count"], 1)
        self.assertEqual(q_hit["bossName"], "Lv325 天元たる六色の理")
        self.assertEqual(q_hit["bossImgId"], "7300843")

    def test_boss_refresh_autojoin_and_ui_smoke(self) -> None:
        """验证 NFKC 检索、BossRefresh/AutoJoin 联动、FarmPanel 气泡继承与新版 UI 冒烟。"""
        self._seed_sample_multi()
        self.db.on_battle_start(
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                raid_id="1",
                quest_id="305411",
                boss_name="Lv275 シエテ",
                boss_img_id="6205773",
                raw={},
            )
        )
        self.db.update_user_fields("301061", aliases=["大巴"], note="日常金本")
        self.assertTrue(any(e.quest_id == "305411" for e in self.db.search("シエテHL")))
        self.assertTrue(any(e.quest_id == "301061" for e in self.db.search("大巴")))
        self.assertTrue(is_exact_boss_name("Lv325 ダーク・ラプチャー・ゼロ"))
        self.assertFalse(is_exact_boss_name("スパルシ"))

        sess = GbfSession(self.cfg, self.log)
        sess.update_location(hash_str="#raid_multi/5555")
        net = NetworkBus(sess, self.log)
        nav = _DummyNav()
        captcha = CaptchaGuard(self.cfg, self.log)
        self.cfg.set("boss_refresh_enabled", True)
        self.cfg.set("boss_refresh_min", 0)
        self.cfg.set("boss_refresh_max", 0)
        self.cfg.set("boss_refresh_list", ["シエテHL", "qid:305701"])
        br = BossRefreshModule(sess, net, nav, self.cfg, self.log, captcha, raid_db=self.db)  # type: ignore[arg-type]
        br._on_battle_start(  # noqa: SLF001
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                raid_id="5555",
                quest_id="305411",
                boss_name="Lv275 シエテ",
                boss_img_id="1",
                raw={},
            )
        )
        self.assertEqual(br.refresh_count, 1)

        tracker = BattleTracker(net)
        tracker.preload_raid_catalog(self.db.all_entries())
        self.assertEqual(tracker.resolve_chapter_name(quest_id="305411"), "シエテＨＬ")

        from core.navigator import Navigator
        real_nav = Navigator(sess, self.cfg, self.log)
        sk = SuperKeyModule(sess, self.cfg, self.log, real_nav, captcha, network=net)
        self.cfg.set("autojoin_raid_configs", [
            {"name": "シエテHL", "hpMin": 50, "hpMax": 100, "maxPlayers": 6, "enabled": True, "questId": ""},
        ])
        aj = AutoJoinModule(sess, net, real_nav, self.cfg, self.log, captcha, sk, tracker=tracker, raid_db=self.db)
        self.assertTrue(aj.should_join_raid({"chapterName": "シエテＨＬ", "questId": "305411", "hp": 80, "players": 2}))

        # UI 冒烟：FarmPanel 气泡继承 + RaidCatalogPanel v2 + RaidPickerDialog
        from ui.farm_panel import FarmPanel
        from ui.raid_catalog_panel import RaidCatalogPanel
        from ui.raid_picker import RaidPickerDialog

        self.db.on_hash_changed("#quest/index", "#event/treasureraid179")
        self.db.on_hash_changed("#event/treasureraid179", "#quest/supporter/980521/1")
        self.db.update_user_fields("980521", chapter_name="魔に隷属する獣", boss_names=["Lv30 魔族に従属せし凶獣"])

        farm = FarmStatsModule(self.tmp_dir / "farm_stats.json", self.cfg, self.log, captcha, raid_db=self.db)
        cache = ImageCache(self.tmp_dir / "img_cache", self.log)
        try:
            root = tk.Tk()
            root.withdraw()
            try:
                fp = FarmPanel(root, farm, cache, self.cfg, raid_db=self.db)
                txt_ev = fp._make_boss_bubble_text({"questId": "980521", "bossName": "Lv30 魔族に従属せし凶獣", "count": 42})  # noqa: SLF001
                self.assertIn("月末战货 #179", txt_ev)
                self.assertIn("VH·门票", txt_ev)

                txt_pb = fp._make_boss_bubble_text({"questId": "301061", "bossName": "Lv150 プロトバハムート", "count": 5})  # noqa: SLF001
                self.assertIn("备注：日常金本", txt_pb)

                cp = RaidCatalogPanel(root, self.db, cache, self.cfg)
                cp.pack(fill="both", expand=True)
                root.update_idletasks()

                # 验证局部更新不销毁重绘无关区块与持久骨架
                tab_bar_id = cp._multi_tab_bar.winfo_id()  # noqa: SLF001
                coll_card_id = cp._coll_card.winfo_id()  # noqa: SLF001
                unclass_card_id = cp._unclass_card.winfo_id()  # noqa: SLF001
                tile_before = cp._group_tile_refs["12061"]["tile"]  # noqa: SLF001

                cp._toggle_group_expand("12061")  # noqa: SLF001
                self.assertIs(cp._group_tile_refs["12061"]["tile"], tile_before)  # noqa: SLF001
                self.assertEqual(cp._multi_tab_bar.winfo_id(), tab_bar_id)  # noqa: SLF001
                self.assertEqual(cp._coll_card.winfo_id(), coll_card_id)  # noqa: SLF001
                self.assertEqual(cp._unclass_card.winfo_id(), unclass_card_id)  # noqa: SLF001

                # 切换自发原地更新按钮，不销毁卡片
                entry_pb = self.db.get("301061")
                assert entry_pb is not None
                ah_btn_before = cp._entry_card_refs["multi"]["301061"]["ah_btn"]  # noqa: SLF001
                cp._toggle_autohost_item(entry_pb)  # noqa: SLF001
                self.assertIs(cp._entry_card_refs["multi"]["301061"]["ah_btn"], ah_btn_before)  # noqa: SLF001
                self.assertEqual(ah_btn_before.cget("text"), "移出自发")  # type: ignore[union-attr]

                # 活动下钻与未分类折叠互不干扰多人瓷砖
                cp._go_coll_level(2, "treasureraid")  # noqa: SLF001
                cp._go_coll_level(3, "treasureraid", "treasureraid179")  # noqa: SLF001
                cp._toggle_unclassified_open()  # noqa: SLF001
                self.assertIs(cp._group_tile_refs["12061"]["tile"], tile_before)  # noqa: SLF001

                cp._search_var.set("大巴")  # noqa: SLF001
                cp._apply_search_mode()  # noqa: SLF001
                cp._search_var.set("")  # noqa: SLF001
                cp._apply_search_mode()  # noqa: SLF001
                self.assertIs(cp._group_tile_refs["12061"]["tile"], tile_before)  # noqa: SLF001

                picked_out: list[str] = []
                dlg = RaidPickerDialog(
                    root, self.db, cache, multi_select=True,
                    on_confirm=lambda items: picked_out.extend(x.quest_id for x in items),
                )
                dlg._selected_qids.add("301061")  # noqa: SLF001
                dlg._confirm()  # noqa: SLF001
                self.assertEqual(picked_out, ["301061"])
            finally:
                root.destroy()
        finally:
            cache.stop()

    def test_godslayer_numberless_event_route_api_and_banner_sniffing(self) -> None:
        """验证神灭战无数字期号路由 #event/godslayer、/rest/godslayer/top/quest_list、选召页反推与 godslayer18001 Banner 嗅探。"""
        # 1. 默认神灭战模板包含 godslayer 前缀
        terra = self.db.get_collection("terra")
        self.assertIsNotNone(terra)
        assert terra is not None
        self.assertIn("godslayer", terra.hash_prefixes)

        # 2. 进入无期号路由 #event/godslayer -> 自动建期 -> 嗅探带数字目录 godslayer18001 的 Banner -> 跳入选召页自动归档
        self.db.on_hash_changed("#quest/assist", "#event/godslayer")
        self.assertTrue(self.db.active_event_edition_id.startswith("godslayer"))
        banner_url = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/godslayer18001/banner_event_start_1.png"
        self.db.on_asset_url(banner_url)
        self.db.on_hash_changed("#event/godslayer", "#quest/supporter/903871/3")
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/quest/quest_data",
                path="/quest/quest_data",
                request_data=json.dumps({"quest_id": "903871"}),
                response_data={"chapter_name": "神滅戦 Lv200", "action_point": 50},
            )
        )

        terra_after = self.db.get_collection("terra")
        assert terra_after is not None
        self.assertEqual(terra_after.banner_url, banner_url)
        eds = self.db.editions_for_collection("terra")
        self.assertEqual(len(eds), 1)
        self.assertEqual(eds[0].banner_url, banner_url)
        self.assertIn(banner_url, eds[0].candidate_banners)

        q = self.db.get("903871")
        self.assertIsNotNone(q)
        assert q is not None
        self.assertEqual(q.scope, "event")
        self.assertEqual(q.collection_id, "terra")
        self.assertEqual(q.edition_id, eds[0].edition_id)

        # 3. 场景 B：未经过活动页，直接进选召页（/quest/content/supporter/903861/3/0 含 is_godslayer_orb_bonus）也能自动识别神灭战并复用当期
        db2 = RaidCatalog(self.tmp_dir / "raid_catalog_2.json", logger=self.log)
        # 模拟用户已手动建好当月期次 godslayer1
        manual_ed = db2.create_or_update_edition("terra", "godslayer1", title="风神灭战 #3", edition_no=1, period_month="12")
        self.assertIsNotNone(manual_ed)
        db2.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/quest/content/supporter/903861/3/0",
                path="/quest/content/supporter/903861/3/0",
                request_data=None,
                response_data={"option": {"is_godslayer_orb_bonus": 1}},
            )
        )
        db2.on_asset_url(banner_url)
        q2 = db2.get("903861")
        assert q2 is not None
        self.assertEqual(q2.scope, "event")
        self.assertEqual(q2.collection_id, "terra")
        self.assertEqual(q2.edition_id, "godslayer1")
        ed_reused = db2.get_edition("godslayer1")
        assert ed_reused is not None
        self.assertEqual(ed_reused.banner_url, banner_url)

        # 4. 场景 C：/rest/godslayer/top/quest_list 也能主动激活并收录列表内副本
        db3 = RaidCatalog(self.tmp_dir / "raid_catalog_3.json", logger=self.log)
        db3.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/godslayer/top/quest_list",
                path="/rest/godslayer/top/quest_list",
                request_data=None,
                response_data={
                    "list": [
                        {"quest_id": "903851", "chapter_name": "神滅戦 Lv150", "action_point": 40},
                    ]
                },
            )
        )
        q3 = db3.get("903851")
        assert q3 is not None
        self.assertEqual(q3.scope, "event")
        self.assertEqual(q3.collection_id, "terra")
        self.assertEqual(q3.chapter_name, "神滅戦 Lv150")

    def test_treasureraid_top_content_supporter_meta_sanitization_and_no_leak(self) -> None:
        """验证战货主页批量收录、选召页未开打补全名/AP、防木人/转世串台、以及启动时历史脏数据自愈。"""
        from urllib.parse import quote

        # 1. 战货主页 /treasureraid180/top/content/newindex 批量收录 VH/EX/HL + 难度标签
        top_html = (
            '<div class="btn-quest" data-quest-id="981721" data-chapter-name="色なき厄災" data-ap="20"></div>'
            '<div class="btn-quest" data-quest-id="981731" data-chapter-name="島に満ちる厄の元凶" data-ap="30"></div>'
            '<div class="btn-quest" data-quest-id="981741" data-chapter-name="島に満ちる厄の元凶ＨＬ" data-ap="40"></div>'
        )
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/treasureraid180/top/content/newindex",
                path="/treasureraid180/top/content/newindex",
                request_data=None,
                response_data={"data": quote(top_html)},
            )
        )
        for qid, cname, ap, diff in (
            ("981721", "色なき厄災", 20, "VH·门票"),
            ("981731", "島に満ちる厄の元凶", 30, "EX"),
            ("981741", "島に満ちる厄の元凶ＨＬ", 40, "HL"),
        ):
            e = self.db.get(qid)
            assert e is not None
            self.assertEqual(e.edition_id, "treasureraid180")
            self.assertEqual(e.chapter_name, cname)
            self.assertEqual(e.ap, ap)
            self.assertEqual(e.difficulty_tag, diff)

        # 2. 直接点进选召页（未开打）仍凭 /quest/content/supporter HTML 补全副本名和 AP，不留空壳
        db_sup = RaidCatalog(self.tmp_dir / "raid_catalog_sup.json", logger=self.log)
        db_sup.on_hash_changed("#event/treasureraid180", "#quest/supporter/981741/1/0/10691")
        sup_html = '<div class="txt-quest-title">島に満ちる厄の元凶ＨＬ</div><div class="prt-ap">消費AP 40</div>'
        db_sup.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/quest/content/supporter/981741/1/0/10691",
                path="/quest/content/supporter/981741/1/0/10691",
                request_data=None,
                response_data={"data": quote(sup_html), "option": {"back_link": "#event/treasureraid180"}},
            )
        )
        q_hl = db_sup.get("981741")
        assert q_hl is not None
        self.assertEqual(q_hl.chapter_name, "島に満ちる厄の元凶ＨＬ")
        self.assertEqual(q_hl.ap, 40)
        self.assertEqual(q_hl.edition_id, "treasureraid180")
        self.assertEqual(q_hl.difficulty_tag, "HL")

        # 3. 活跃活动上下文中进入木人(/17)、转世(800xxx)、常驻多人(30xxxx)绝不串台进活动期
        db_sup.on_hash_changed("#event/treasureraid180", "#quest/supporter/990071/17")
        q_dummy = db_sup.get("990071")
        assert q_dummy is not None
        self.assertEqual(q_dummy.scope, "unclassified")
        db_sup.on_hash_changed("#quest/index", "#event/godslayer")
        db_sup.on_battle_start(
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/raid/start.json",
                raid_id="99",
                quest_id="800271",
                boss_name="Lv90 ザ・ムーン",
                boss_img_id="8101913",
                raw={},
            )
        )
        q_arc = db_sup.get("800271")
        assert q_arc is not None
        self.assertEqual(q_arc.scope, "unclassified")

        # 4. 启动自愈：清洗 18 张重复 start Banner + 杂图 + 大类封面落后 + 漏标难度 + 历史串台
        dirty_path = self.tmp_dir / "dirty_v2.json"
        b179 = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/treasureraid179/banner_event_start_4.png"
        b180_2 = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/treasureraid180/banner_event_start_2.png"
        b180_5 = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/treasureraid180/banner_event_start_5.png"
        b180_sr = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/event/treasureraid180/assets/other/sr_banner.png"
        b180_multi = "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/event/treasureraid180/assets/other/98173/banner_multi.png"
        dirty_payload = {
            "version": 2,
            "extra_default_seeded": True,
            "groups": [],
            "collections": [
                {"collection_id": "treasureraid", "name": "月末战货", "mode": "editions", "hash_prefixes": ["treasureraid"], "banner_url": b179, "banner_locked": False, "order": 10},
                {"collection_id": "terra", "name": "神灭战", "mode": "editions", "hash_prefixes": ["godslayer"], "banner_url": "", "banner_locked": False, "order": 40},
                {"collection_id": "auto_revival", "name": "年年岁岁", "mode": "editions", "hash_prefixes": ["revival"], "banner_url": "", "banner_locked": False, "order": 60, "auto_discovered": False},
            ],
            "editions": [
                {"edition_id": "treasureraid179", "collection_id": "treasureraid", "edition_no": 179, "title": "月末战货 #179", "banner_url": b179, "candidate_banners": [b179], "banner_locked": True},
                {"edition_id": "treasureraid180", "collection_id": "treasureraid", "edition_no": 180, "title": "月末战货 #180", "banner_url": b180_2, "candidate_banners": [b180_sr, b180_multi, b180_2, b180_5], "banner_locked": True},
                {"edition_id": "revival017", "collection_id": "auto_revival", "edition_no": 17, "title": "新活动: revival #17", "banner_url": "", "candidate_banners": [], "banner_locked": False},
            ],
            "raids": [
                {"quest_id": "981721", "chapter_name": "色なき厄災", "scope": "event", "category": "event", "collection_id": "treasureraid", "edition_id": "treasureraid180", "difficulty_tag": "", "sources": ["game_api"]},
                {"quest_id": "990071", "chapter_name": "オールド・木人", "scope": "event", "category": "event", "collection_id": "terra", "edition_id": "godslayer1", "host_url": "#quest/supporter/990071/17", "sources": ["game_api"]},
                {"quest_id": "800271", "chapter_name": "", "boss_names": ["Lv90 ザ・ムーン"], "scope": "event", "category": "event", "collection_id": "terra", "edition_id": "godslayer1", "sources": ["game_battle"]},
            ],
        }
        dirty_path.write_text(json.dumps(dirty_payload, ensure_ascii=False), encoding="utf-8")
        cleaned_db = RaidCatalog(dirty_path, logger=self.log)
        tr_c = cleaned_db.get_collection("treasureraid")
        ed_180 = cleaned_db.get_edition("treasureraid180")
        ed_rev = cleaned_db.get_edition("revival017")
        assert tr_c is not None and ed_180 is not None and ed_rev is not None
        self.assertEqual(tr_c.banner_url, b180_2)
        self.assertEqual(ed_180.candidate_banners, [b180_2, b180_multi])
        self.assertEqual(ed_rev.title, "年年岁岁 #17")
        self.assertEqual(cleaned_db.get("981721").difficulty_tag, "VH·门票")  # type: ignore[union-attr]
        self.assertEqual(cleaned_db.get("990071").scope, "unclassified")  # type: ignore[union-attr]
        self.assertEqual(cleaned_db.get("800271").scope, "unclassified")  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main(verbosity=2)
