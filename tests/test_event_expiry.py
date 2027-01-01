"""活动期时间捕获、结束识别与自动清理（自发清单 / 周回目标 / 进场刷新）单元测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.network_bus import ApiJsonEvent, NetworkBus, _is_watched_gbf_url
from core.raid_db import RaidCatalog, parse_gbf_period_range
from core.session import GbfSession
from modules.autohost import AutoHostModule
from modules.superkey import SuperKeyModule


class _DummyNav:
    def __init__(self) -> None:
        self.jumps: list[str] = []
        self.reloads: list[str] = []

    def jump_now(self, url: str, reason: str = "") -> None:
        self.jumps.append(url)

    def jump_single(self, url: str, reason: str = "") -> None:
        self.jumps.append(url)

    def reload(self, expected_hash: str | None = None, reason: str = "", delay_ms: int = 0) -> None:
        self.reloads.append(reason)

    def cancel_pending(self) -> None:
        pass


class EventExpiryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.log = LogBus(max_entries=300, console=False)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")
        self.db = RaidCatalog(self.tmp_dir / "raid_catalog.json", logger=self.log)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_network_bus_watches_mypage_and_event_top_index(self) -> None:
        self.assertTrue(_is_watched_gbf_url("https://game.granbluefantasy.jp/user/content/index")[0])
        self.assertTrue(_is_watched_gbf_url("https://game.granbluefantasy.jp/godslayer/top/content/index")[0])
        self.assertTrue(_is_watched_gbf_url("https://game.granbluefantasy.jp/treasureraid180/top/content/newindex")[0])

    def test_parse_gbf_period_range_cross_year_and_kanji(self) -> None:
        ref_dec = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        st, en = parse_gbf_period_range("12/29 17:00 ～ 1/6 20:59", ref_utc=ref_dec)
        self.assertEqual(st, "2026-12-29T17:00:00+09:00")
        self.assertEqual(en, "2027-01-06T20:59:59+09:00")

        # 跨年后的 1 月初仍应还原为 2026-12-29 ~ 2027-01-06
        ref_jan = datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc)
        st2, en2 = parse_gbf_period_range("12/29 17:00 ～ 1/6 20:59", ref_utc=ref_jan)
        self.assertEqual(st2, "2026-12-29T17:00:00+09:00")
        self.assertEqual(en2, "2027-01-06T20:59:59+09:00")

        # 汉字日期格式（战货抽卡期）
        st3, en3 = parse_gbf_period_range("期間12月29日 17:00 ～ 1月13日 21:00", ref_utc=ref_dec)
        self.assertEqual(st3, "2026-12-29T17:00:00+09:00")
        self.assertEqual(en3, "2027-01-13T21:00:59+09:00")

    def test_ingest_treasureraid_active_period_vs_gacha_period(self) -> None:
        html_body = (
            '<input type="hidden" id="period" value="12/29 17:00 ～ 1/6 20:59">'
            '<div class="prt-gacha-period"><span class="prt-gacha-period-label">期間</span>'
            '12月29日 17:00 ～ 1月13日 21:00</div>'
            '<div data-quest-id="981721" data-chapter-name="色なき厄災" data-ap="30"></div>'
        )
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/treasureraid180/top/content/newindex",
                path="/treasureraid180/top/content/newindex",
                request_data=None,
                response_data={"data": quote(html_body), "option": {}},
            )
        )
        ed = self.db.get_edition("treasureraid180")
        assert ed is not None
        self.assertEqual(ed.period_text, "12/29 17:00 ～ 1/6 20:59")
        self.assertTrue(ed.battle_end_at.endswith("-01-06T20:59:59+09:00"))
        self.assertTrue(ed.reward_end_at.endswith("-01-13T21:00:59+09:00"))

        # 战斗期内未过期；超过 1/6 20:59 JST（即使仍在 1/13 抽卡期内）必须判为已过期
        end_year = int(ed.battle_end_at[:4])
        during = datetime(end_year, 1, 5, 10, 0, tzinfo=timezone.utc)
        in_gacha_only = datetime(end_year, 1, 6, 12, 5, tzinfo=timezone.utc)  # 21:05 JST
        self.assertFalse(self.db.is_quest_expired("981721", now_utc=during)[0])
        self.assertTrue(self.db.is_quest_expired("981721", now_utc=in_gacha_only)[0])

    def test_ingest_godslayer_and_revival_ended_do_not_misread_reward_period(self) -> None:
        # 预先建立 godslayer1（与实机一致：banner 含 godslayer18001）
        self.db.create_or_update_edition(
            "terra",
            "godslayer1",
            edition_no=1,
            title="风神灭战 #3",
            banner_url="https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/godslayer18001/banner_event_start_1.png",
        )
        self.db.archive_quest_to_collection("903871", collection_id="terra", edition_id="godslayer1", chapter_name="エクス・サジタリウス神滅戦")

        # 访问已结束的神灭战主页：event_status=4 + is-event-end，event_period 是兑换期，不能当作战斗未结束
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/godslayer/top/content/index",
                path="/godslayer/top/content/index",
                request_data=None,
                response_data={
                    "data": quote('<div class="prt-period is-event-end"><div class="txt-period">12/29 19:00 ～ 1/5 18:59</div></div>'),
                    "option": {
                        "event_id": 18001,
                        "event_status": 4,
                        "event_period": "12/29 19:00 ～ 1/5 18:59",
                        "title": "エクス・サジタリウス神滅戦",
                    },
                },
            )
        )
        ed = self.db.get_edition("godslayer1")
        assert ed is not None
        self.assertEqual(ed.event_status, "ended")
        self.assertEqual(ed.event_id, "18001")
        self.assertEqual(ed.battle_end_at, "")
        self.assertTrue(ed.reward_end_at.endswith("-01-05T18:59:59+09:00"))
        self.assertTrue(self.db.is_quest_expired("903871")[0])

        # 访问已结束的 revival017（報酬受け取り期間 + event_status=4）
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/revival017/top/content/newindex",
                path="/revival017/top/content/newindex",
                request_data=None,
                response_data={
                    "data": quote('<div class="prt-period"><div class="txt-period">報酬受け取り期間：12/29 19:00 ～ 1/5 18:59</div></div>'),
                    "option": {"event_id": 13019, "event_status": 4, "title": "年年歳歳"},
                },
            )
        )
        ed_rev = self.db.get_edition("revival017")
        assert ed_rev is not None
        self.assertEqual(ed_rev.event_status, "ended")
        self.assertEqual(ed_rev.battle_end_at, "")

    def test_mypage_topic_and_end_banner_mark_exact_edition_only(self) -> None:
        # 两个神灭战期次：18001（旧）与 18002（新）
        self.db.create_or_update_edition(
            "terra",
            "godslayer1",
            edition_no=1,
            title="风神灭战",
            banner_url="https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/godslayer18001/banner_event_start_1.png",
        )
        self.db.create_or_update_edition(
            "terra",
            "godslayer18002",
            edition_no=2,
            title="水神灭战",
            banner_url="https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/godslayer18002/banner_event_start_1.png",
        )
        self.db.create_or_update_edition("treasureraid", "treasureraid179", edition_no=179, title="月末战货 #179")

        # 主页 /user/content/index 的 topic 只标 18001 和 treasureraid179 结束，绝不误伤 18002
        self.db.on_api_json(
            ApiJsonEvent(
                url="https://game.granbluefantasy.jp/user/content/index",
                path="/user/content/index",
                request_data=None,
                response_data={
                    "option": {
                        "topic": {
                            "1": [
                                {"topic_id": 1179, "image": "banner/events/treasureraid179/banner_event_end_s.png", "url": "#event/treasureraid179/end"},
                                {"topic_id": 18001, "image": "banner/events/godslayer18001/banner_event_end_s.png", "url": "#event/godslayer"},
                            ]
                        }
                    }
                },
            )
        )
        self.assertTrue(self.db.get_edition("godslayer1").is_battle_ended())  # type: ignore[union-attr]
        self.assertTrue(self.db.get_edition("treasureraid179").is_battle_ended())  # type: ignore[union-attr]
        self.assertFalse(self.db.get_edition("godslayer18002").is_battle_ended())  # type: ignore[union-attr]

        # on_asset_url 嗅探到 banner_event_end 也能标记对应期次且绝不写入 banner_url
        self.db.on_asset_url(
            "https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/godslayer18002/banner_event_end_s.png"
        )
        ed2 = self.db.get_edition("godslayer18002")
        assert ed2 is not None
        self.assertTrue(ed2.is_battle_ended())
        self.assertNotIn("banner_event_end", ed2.banner_url)

    def test_engine_auto_cleans_autohost_loop_and_exclusive_boss_refresh(self) -> None:
        # 准备配置：含 1 个常驻本 + 1 个已结束活动本（自发 + 周回目标 + 进场刷新）
        cfg = ConfigStore(self.tmp_dir / "eng_config.json")
        cfg.set("autohost_items", [
            {"questId": "301061", "name": "邂逅、黒銀の翼ＨＬ", "enabled": True, "targetCount": 3, "hostUrl": "#quest/supporter/301061/1/0/59"},
            {"questId": "903871", "name": "エクス・サジタリウス神滅戦", "enabled": True, "targetCount": 1, "hostUrl": "#quest/supporter/903871/3"},
        ])
        cfg.set("loop_enabled", True)
        cfg.set("loop_target_url", "https://game.granbluefantasy.jp/#quest/supporter/903871/3")
        cfg.set("loop_target_meta", {"quest_id": "903871", "api_quest_name": "エクス・サジタリウス神滅戦"})
        cfg.set("boss_refresh_list", ["Lv325 天元たる六色の理", "Lv175 エクス・サジタリウス"])

        eng = UnifiedEngine(cfg, self.log)
        try:
            # 构造常驻本 + 活动本
            eng.raid_db._merge_entry_unlocked(
                {"quest_id": "301061", "chapter_name": "邂逅、黒銀の翼ＨＬ", "boss_names": ["Lv150 プロトバハムート"], "scope": "multi", "category": "high", "group_id": "12061"},
                source="game_api",
                priority=3,
            )
            eng.raid_db._merge_entry_unlocked(
                {"quest_id": "305601", "chapter_name": "天元たる六色の理", "boss_names": ["Lv325 天元たる六色の理"], "scope": "multi", "category": "high", "group_id": "12091"},
                source="game_api",
                priority=3,
            )
            eng.raid_db.create_or_update_edition(
                "terra",
                "godslayer1",
                edition_no=1,
                title="风神灭战 #3",
                banner_url="https://prd-game-a-granbluefantasy.akamaized.net/assets/img_low/sp/banner/events/godslayer18001/banner_event_start_1.png",
            )
            eng.raid_db.archive_quest_to_collection("903871", collection_id="terra", edition_id="godslayer1", chapter_name="エクス・サジタリウス神滅戦")
            eng.raid_db.update_user_fields("903871", boss_names=["Lv175 エクス・サジタリウス"])

            # 尚未结束时不应清理
            res0 = eng.cleanup_expired_event_targets()
            self.assertEqual(res0["autohost_removed"], [])
            self.assertFalse(res0["loop_cleared"])
            self.assertEqual(res0["boss_refresh_removed"], [])

            # 触发主页 topic 识别神灭战 18001 结束 -> 自动通过 raid_db.subscribe 联动清理三处
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/user/content/index",
                    path="/user/content/index",
                    request_data=None,
                    response_data={
                        "option": {
                            "topic": {
                                "1": [
                                    {"topic_id": 18001, "image": "banner/events/godslayer18001/banner_event_end_s.png", "url": "#event/godslayer"}
                                ]
                            }
                        }
                    },
                )
            )
            ah_qids = [x["questId"] for x in eng.autohost.get_items()]
            self.assertEqual(ah_qids, ["301061"])
            self.assertEqual(cfg.get("loop_target_url"), "")
            self.assertEqual(cfg.get("loop_target_meta"), {})
            self.assertFalse(bool(cfg.get("loop_enabled")))
            self.assertEqual(cfg.get("boss_refresh_list"), ["Lv325 天元たる六色の理"])
        finally:
            eng.raid_db.save()

    def test_autohost_runtime_popup_distinguishes_ended_vs_period_closed(self) -> None:
        session = GbfSession(self.cfg, self.log)
        net = NetworkBus(session, self.log)
        nav = _DummyNav()
        cap = CaptchaGuard(self.cfg, self.log)
        tracker = BattleTracker(net)
        sk = SuperKeyModule(session, self.cfg, self.log, nav, cap, network=net)
        ah = AutoHostModule(
            self.tmp_dir / "ah_state.json",
            session, net, nav, self.cfg, self.log, cap, sk, tracker, self.db,
        )

        # 古战场本（未结束）遇到「開催期間外」(如休战/未解锁难度) -> 仅今日跳过，绝不删除
        self.db.create_or_update_edition("teamraid", "teamraid076", edition_no=76, title="古战场 #76")
        self.db.archive_quest_to_collection("750011", collection_id="teamraid", edition_id="teamraid076", chapter_name="Lv150 HELL")
        self.db.set_host_url("750011", "#quest/supporter/750011/1", source="game_verified", verified=True)
        ah.add_item("750011")
        ah.run_mode = "queue"
        ah.phase = "supporter"
        ah.active_quest_id = "750011"
        ah.on_page_info({"page": "supporter", "hash": "#quest/supporter/750011/1", "popupHeader": "エラー", "popupBody": "開催期間外です。"})
        self.assertTrue(ah.is_in_list("750011"))
        self.assertEqual(ah.get_item_progress("750011")["status"], "skipped")
        self.assertFalse(self.db.get_edition("teamraid076").is_battle_ended())  # type: ignore[union-attr]

        # 活动明确结束弹窗 -> 标为 ended 并自动移出自发清单
        self.db.create_or_update_edition("treasureraid", "treasureraid180", edition_no=180, title="月末战货 #180")
        self.db.archive_quest_to_collection("981721", collection_id="treasureraid", edition_id="treasureraid180", chapter_name="色なき厄災")
        self.db.set_host_url("981721", "#quest/supporter/981721/1", source="game_verified", verified=True)
        ah.add_item("981721")
        ah.run_mode = "queue"
        ah.phase = "supporter"
        ah.active_quest_id = "981721"
        ah._last_popup_act_at = 0.0
        ah.on_page_info({"page": "supporter", "hash": "#quest/supporter/981721/1", "popupHeader": "お知らせ", "popupBody": "このイベントは終了しました。"})
        self.assertFalse(ah.is_in_list("981721"))
        self.assertTrue(self.db.get_edition("treasureraid180").is_battle_ended())  # type: ignore[union-attr]


if __name__ == "__main__":
    unittest.main(verbosity=2)
