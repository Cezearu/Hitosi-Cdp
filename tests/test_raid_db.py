"""副本数据库（RaidCatalog）与全链路交互单元测试（严格隔离至 TemporaryDirectory）。"""

from __future__ import annotations

import json
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import MagicMock

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.image_cache import ImageCache, group_thumb_url, quest_thumb_url
from core.logger import LogBus
from core.network_bus import ApiJsonEvent, BattleStartEvent, NetworkBus
from core.raid_db import (
    RaidCatalog,
    is_exact_boss_name,
    normalize_text,
    parse_wiki_raid_wikitext,
)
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


class RaidDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.seed_path = APP_ROOT / "data_seed" / "raid_seed.json"
        self.log = LogBus(max_entries=200, console=False)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")
        self.db = RaidCatalog(self.tmp_dir / "raid_catalog.json", logger=self.log, seed_path=self.seed_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_seed_load_and_nfkc_chinese_search(self) -> None:
        """基线加载 + 全半角 NFKC 检索 + 中文俗称检索。"""
        self.assertIsNotNone(self.db.get("301061"))
        self.assertIsNotNone(self.db.get("305701"))

        # 半角 HL 命中全角 ＨＬ
        hl_hits = self.db.search("シエテHL")
        self.assertTrue(any(e.quest_id == "305411" for e in hl_hits))

        # 中文俗称检索
        self.assertTrue(any(e.quest_id == "301061" for e in self.db.search("大巴")))
        self.assertTrue(any(e.quest_id == "305501" for e in self.db.search("极法")))
        self.assertTrue(any(e.quest_id == "305411" for e in self.db.search("风机神")))
        self.assertTrue(any(e.quest_id == "305701" for e in self.db.search("破坏神", category="unlimited")))

    def test_passive_game_capture_stage_list_detail_setting_and_battle(self) -> None:
        """验证纯被动监听 stage_list/4(Unlimited)、stage_detail、quest_setting 与 start.json 权威覆盖。"""
        # 1. stage_list/4 -> unlimited
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_list/4",
                path="/rest/quest/multi/stage_list/4",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "stage_id": "12101",
                            "name": "破壊の化身",
                            "thumbnail_image": "unlimited_versusia",
                        }
                    ]
                },
            )
        )
        grps = self.db.all_groups("unlimited")
        self.assertEqual(len(grps), 1)
        self.assertEqual(grps[0].group_thumb, "unlimited_versusia")
        self.assertIn("unlimited_versusia", group_thumb_url(grps[0].group_thumb))
        self.assertIn("305701.png", quest_thumb_url("305701"))

        # 2. stage_detail/4/1/12101 (包含新副本)
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/multi/stage_detail/4/1/12101",
                path="/rest/quest/multi/stage_detail/4/1/12101",
                request_data=None,
                response_data={
                    "list": [
                        {
                            "quest_id": "305709",
                            "chapter_name": "新たなテスト破壊戦",
                            "thumbnail_image": "305709",
                            "thumbnail_img": "2900099000_unlimited",
                            "action_point": 100,
                            "level": "350",
                            "limited_count": 1,
                        }
                    ]
                },
            )
        )
        new_e = self.db.get("305709")
        self.assertIsNotNone(new_e)
        assert new_e is not None
        self.assertEqual(new_e.category, "unlimited")
        self.assertEqual(new_e.chapter_name, "新たなテスト破壊戦")
        self.assertEqual(new_e.ap, 100)
        self.assertEqual(new_e.quest_thumb, "305709")

        # 3. assist/search/quest_setting
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/quest/assist/search/quest_setting",
                path="/rest/quest/assist/search/quest_setting",
                request_data=None,
                response_data={"slot1": {"quest_id": "309999", "quest_name": "設定スロットＨＬ"}},
            )
        )
        slot_e = self.db.get("309999")
        self.assertIsNotNone(slot_e)
        assert slot_e is not None
        self.assertEqual(slot_e.chapter_name, "設定スロットＨＬ")

        # 4. start.json 战内权威 Boss 名置顶
        self.db.on_battle_start(
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                raid_id="1001",
                quest_id="305709",
                boss_name="Lv350 テスト破壊神",
                boss_img_id="9900113",
                raw={},
            )
        )
        new_e = self.db.get("305709")
        assert new_e is not None
        self.assertEqual(new_e.primary_boss_name, "Lv350 テスト破壊神")
        self.assertEqual(new_e.boss_img_id, "9900113")

    def test_wiki_parser_and_tweetdeck_pitfall_guard(self) -> None:
        """验证 gbf.wiki Wikitext 解析及 tweetdeck 非 LvXXX 简称不污染主 Boss 名。"""
        wt_tengen = """
        {{Raid
        |gamelink=#quest/supporter/305491/1
        |participants=6
        |cost_join=Rank 200+, 5 EP
        |tweetdeck=Lv325 天元たる六色の理;天元
        }}
        {{BattleEnemy
        |id=9103003
        |lvl=325
        |element=null
        |name=Hexachromatic Hierarch
        }}
        """
        p1 = parse_wiki_raid_wikitext("Raids:Hexachromatic Hierarch", wt_tengen)
        self.assertIsNotNone(p1)
        assert p1 is not None
        self.assertEqual(p1["quest_id"], "305491")
        self.assertEqual(p1["max_players"], 6)
        self.assertEqual(p1["bp"], 5)
        self.assertEqual(p1["boss_img_id"], "9103003")
        self.assertEqual(p1["boss_names"], ["Lv325 天元たる六色の理"])
        self.assertIn("天元", p1["aliases"])

        # 极法坑点：tweetdeck 写的是玩家简称而不是 Lv325 ...
        wt_drz = """
        {{Raid
        |gamelink=#quest/supporter/305501/1
        |participants=6
        |cost_join=Rank 200+, 5 EP
        |tweetdeck=ルシファー (Lucilius);スパルシ
        }}
        """
        p2 = parse_wiki_raid_wikitext("Raids:Dark Rapture Zero Impossible", wt_drz)
        self.assertIsNotNone(p2)
        assert p2 is not None
        self.assertEqual(p2["quest_id"], "305501")
        self.assertEqual(p2["boss_names"], [])
        self.assertIn("スパルシ", p2["aliases"])
        self.assertIn("ルシファー (Lucilius)", p2["aliases"])
        self.assertTrue(is_exact_boss_name("Lv325 ダーク・ラプチャー・ゼロ"))
        self.assertFalse(is_exact_boss_name("スパルシ"))

        # 离线 mock sync_from_gbf_wiki
        def _fake_fetch(url: str) -> dict:
            if "list=allpages" in url:
                return {"query": {"allpages": [{"title": "Raids:Dark Rapture Zero Impossible"}]}}
            return {
                "query": {
                    "pages": [
                        {
                            "title": "Raids:Dark Rapture Zero Impossible",
                            "revisions": [{"slots": {"main": {"content": wt_drz}}}],
                        }
                    ]
                }
            }

        stats = self.db.sync_from_gbf_wiki(fetch_json=_fake_fetch)
        self.assertEqual(stats["parsed"], 1)
        drz = self.db.get("305501")
        assert drz is not None
        # 基线已有精确 Lv325 名，不得被 Wiki 简称污染
        self.assertEqual(drz.primary_boss_name, "Lv325 ダーク・ラプチャー・ゼロ")
        self.assertIn("スパルシ", drz.aliases)

    def test_user_locked_protection_and_batch_tags_and_farm_import(self) -> None:
        """验证 user_locked 锁不被覆盖、批量打标以及 farm_stats 导入进活动与周回。"""
        captcha = CaptchaGuard(self.cfg, self.log)
        farm = FarmStatsModule(self.tmp_dir / "farm_stats.json", self.cfg, self.log, captcha)
        # 写入一个历史活动副本
        farm._farm_today["quests"].append({  # noqa: SLF001
            "questId": "980541",
            "ap": 40,
            "isReplicard": False,
            "bossImgId": "9103583",
            "bossName": "Lv100 死なない英雄像",
            "count": 865,
        })
        farm.save()

        imported = self.db.import_from_farm_stats(farm)
        self.assertGreaterEqual(imported, 1)
        ev_entry = self.db.get("980541")
        self.assertIsNotNone(ev_entry)
        assert ev_entry is not None
        self.assertEqual(ev_entry.category, "event")
        self.assertEqual(ev_entry.farm_count, 865)

        # 用户编辑备注、标签与 Boss 名（自动上锁）
        self.db.update_user_fields(
            "980541",
            note="26年11月末战货 HL",
            tags=["月末战货"],
            boss_names=["自定义英雄像"],
        )
        # 再次被动捕获 start.json 与 stage_detail，绝不覆盖 locked 字段
        self.db.on_battle_start(
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/raid/start.json",
                raid_id="9001",
                quest_id="980541",
                boss_name="Lv100 死なない英雄像",
                boss_img_id="9103583",
                raw={},
            )
        )
        ev_entry = self.db.get("980541")
        assert ev_entry is not None
        self.assertEqual(ev_entry.note, "26年11月末战货 HL")
        self.assertEqual(ev_entry.boss_names, ["自定义英雄像"])

        # 批量打标 + 标签过滤
        cnt = self.db.batch_update_tags(["980541", "301061"], add_tag="常刷")
        self.assertEqual(cnt, 2)
        tagged = self.db.search("", tag="常刷")
        self.assertEqual({e.quest_id for e in tagged}, {"980541", "301061"})

        # 重启重新从磁盘读取验证持久化
        reloaded = RaidCatalog(self.tmp_dir / "raid_catalog.json", logger=self.log, seed_path=self.seed_path)
        ev2 = reloaded.get("980541")
        assert ev2 is not None
        self.assertEqual(ev2.note, "26年11月末战货 HL")
        self.assertIn("常刷", ev2.tags)
        self.assertTrue(ev2.user_locked.get("note"))

    def test_boss_refresh_autojoin_and_battle_tracker_integration(self) -> None:
        """验证 BossRefresh（按 quest_id/NFKC）、AutoJoin（按 questId/NFKC）及 BattleTracker 预加载。"""
        sess = GbfSession(self.cfg, self.log)
        sess.update_location(hash_str="#raid_multi/5555")
        net = NetworkBus(sess, self.log)
        nav = _DummyNav()
        captcha = CaptchaGuard(self.cfg, self.log)

        # 1. BossRefresh：测试 qid:、半角 HL 命中全角 ＨＬ、以及仅凭 chapter_name 命中
        self.cfg.set("boss_refresh_enabled", True)
        self.cfg.set("boss_refresh_min", 0)
        self.cfg.set("boss_refresh_max", 0)
        self.cfg.set("boss_refresh_list", ["シエテHL", "qid:305701"])
        br = BossRefreshModule(sess, net, nav, self.cfg, self.log, captcha, raid_db=self.db)  # type: ignore[arg-type]

        # start.json 进战：シエテ（quest_id=305411, boss_name=Lv275 シエテ），名单写的是半角 "シエテHL"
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
        # qid:305701 即使 boss_name 与条目不同也精确命中
        br._on_battle_start(  # noqa: SLF001
            BattleStartEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                raid_id="5556",
                quest_id="305701",
                boss_name="Lv300 破壊の化身",
                boss_img_id="2",
                raw={},
            )
        )
        self.assertEqual(br.refresh_count, 2)

        # 2. BattleTracker 预加载 + AutoJoin NFKC / questId 匹配
        tracker = BattleTracker(net)
        tracker.preload_raid_catalog(self.db.all_entries())
        self.assertEqual(tracker.resolve_chapter_name(quest_id="305411"), "シエテＨＬ")

        from core.navigator import Navigator
        real_nav = Navigator(sess, self.cfg, self.log)
        sk = SuperKeyModule(sess, self.cfg, self.log, real_nav, captcha, network=net)
        self.cfg.set("autojoin_raid_configs", [
            {"name": "シエテHL", "hpMin": 50, "hpMax": 100, "maxPlayers": 6, "enabled": True, "questId": ""},
            {"name": "别名占位", "hpMin": 0, "hpMax": 100, "maxPlayers": 6, "enabled": True, "questId": "305491"},
        ])
        aj = AutoJoinModule(sess, net, real_nav, self.cfg, self.log, captcha, sk, tracker=tracker, raid_db=self.db)
        # 半角 "シエテHL" 匹配游戏全角 "シエテＨＬ"
        self.assertTrue(aj.should_join_raid({"chapterName": "シエテHL" if False else "シエテＨＬ", "questId": "305411", "hp": 80, "players": 2}))
        # 按 questId=305491 匹配
        self.assertTrue(aj.should_join_raid({"chapterName": "天元たる六色の理", "questId": "305491", "hp": 30, "players": 3}))

    def test_farm_panel_bubble_and_catalog_ui_smoke(self) -> None:
        """验证 FarmPanel 纯只读悬停气泡、RaidCatalogPanel 与 RaidPickerDialog UI 冒烟。"""
        from ui.farm_panel import FarmPanel
        from ui.raid_catalog_panel import RaidCatalogPanel
        from ui.raid_picker import RaidPickerDialog

        self.db.update_user_fields("301061", note="测试大巴备注", tags=["金本", "测试标"])
        captcha = CaptchaGuard(self.cfg, self.log)
        farm = FarmStatsModule(self.tmp_dir / "farm_stats.json", self.cfg, self.log, captcha)
        cache = ImageCache(self.tmp_dir / "img_cache", self.log)
        try:
            root = tk.Tk()
            root.withdraw()
            try:
                fp = FarmPanel(root, farm, cache, self.cfg, raid_db=self.db)
                txt = fp._make_boss_bubble_text({"questId": "301061", "bossName": "Lv150 プロトバハムート", "count": 12})  # noqa: SLF001
                self.assertIn("备注：测试大巴备注", txt)
                self.assertIn("[金本 测试标]", txt)

                cp = RaidCatalogPanel(root, self.db, cache, self.cfg)
                cp.pack(fill="both", expand=True)
                cp._search_var.set("大巴")  # noqa: SLF001
                cp._render_list()  # noqa: SLF001
                self.assertIn("301061", cp._visible_qids)  # noqa: SLF001

                picked_out: list[str] = []
                dlg = RaidPickerDialog(
                    root,
                    self.db,
                    cache,
                    multi_select=True,
                    on_confirm=lambda items: picked_out.extend(x.quest_id for x in items),
                )
                dlg._selected_qids.add("301061")  # noqa: SLF001
                dlg._confirm()  # noqa: SLF001
                self.assertEqual(picked_out, ["301061"])
            finally:
                root.destroy()
        finally:
            cache.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
