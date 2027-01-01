"""官网日程协议、副本库预告预填、1 小时空闲门控与零点击公告巡检状态机单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.network_bus import ApiJsonEvent, _is_watched_gbf_url
from core.news_scanner import CampaignNewsScanner, is_safe_idle_scan_page
from core.official_schedule import (
    OfficialScheduleStore,
    PendingCampaignCheck,
    PlannedEvent,
    classify_official_news_subject,
    html_to_clean_text,
    infer_collection_id_from_text,
)
from core.raid_db import RaidCatalog

_JST = timezone(timedelta(hours=9))

_SAMPLE_CAMPAIGN_HTML = (
    '<div id="prt-half-quest" class="category_title">AP・BP 1/2キャンペーン</div>'
    '<ul><li><div class="list_comment_pb"><div>■期間</div>'
    '2026/12/21(月) 14:00 ～ 2027/2/1(月) 4:59<br></div></li>'
    '<table><tbody>'
    '<tr><td>ウィルナスＨＬ</td><td>AP25 BP2</td></tr>'
    '</tbody></table></ul>'
    '<div id="prt-half-treasure" class="category_title">マルチバトル 消費トレジャー0キャンペーン</div>'
    '<ul><li><div class="list_comment_pb"><div>■期間</div>'
    '2026/12/21(月) 14:00 ～ 2027/2/1(月) 4:59<br></div>'
    '<div class="list_comment_pb"><div>■対象クエスト</div>'
    'ウィルナスＨＬ<br></div></li></ul>'
)


class TestOfficialScheduleAndScanner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.log = LogBus(max_entries=300, console=False)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_official_classifiers_and_html_clean(self) -> None:
        self.assertEqual(
            classify_official_news_subject("これからの『グランブルーファンタジー』2027年1月号"),
            "koregra",
        )
        self.assertEqual(
            classify_official_news_subject("グラブルニューイヤーキャンペーン開催のお知らせ"),
            "campaign",
        )
        self.assertEqual(
            classify_official_news_subject("「編成スターターセットプレゼントキャンペーン」開催のお知らせ"),
            "other",
        )
        self.assertEqual(
            classify_official_news_subject("イベント「うおとら絵巻」開催のお知らせ"),
            "event",
        )
        self.assertEqual(
            classify_official_news_subject("「グランブルーファンタジー 緊急生放送」で発表した情報のまとめ"),
            "schedule_update",
        )
        self.assertEqual(
            classify_official_news_subject("12/7(月)より実施中の緊急メンテナンスに関するご報告ならびにお詫びと補てんに関するお知らせ"),
            "schedule_update",
        )
        self.assertEqual(infer_collection_id_from_text("四象降臨"), "advent")
        self.assertEqual(infer_collection_id_from_text("決戦！星の古戦場"), "teamraid")
        self.assertEqual(infer_collection_id_from_text("エクス・イフリート神滅戦"), "terra")

        cleaned = html_to_clean_text(
            '<h1>イベント「四象降臨」開催</h1><figure><img src="a.png"></figure>'
            '<p>1/7（木）より開催予定！<br>1/7 17:00 ～ 1/14 16:59</p>'
        )
        self.assertIn("# イベント「四象降臨」開催", cleaned)
        self.assertIn("1/7 17:00 ～ 1/14 16:59", cleaned)
        self.assertNotIn("a.png", cleaned)

    def test_schedule_store_due_expiry_and_title_matching(self) -> None:
        sched_path = self.tmp_dir / "official_schedule.json"
        store = OfficialScheduleStore(sched_path)
        chk = PendingCampaignCheck(
            check_id="koregra:9900:ny",
            source="koregra",
            source_topics_id="9900",
            title_hint="ニューイヤーキャンペーン",
            keywords=["ニューイヤー", "キャンペーン"],
            earliest_check_at="2027-01-05T12:00:00+09:00",
            expires_at="2027-01-12T05:00:00+09:00",
        )
        store.upsert_campaign_check(chk)
        store.save()

        # 未到时间不触发
        t_before = datetime(2027, 1, 5, 11, 0, tzinfo=_JST).astimezone(timezone.utc)
        self.assertEqual(store.due_campaign_checks(now_utc=t_before), [])

        # 到点后触发
        t_due = datetime(2027, 1, 5, 12, 30, tzinfo=_JST).astimezone(timezone.utc)
        due = store.due_campaign_checks(now_utc=t_due)
        self.assertEqual([c.check_id for c in due], ["koregra:9900:ny"])

        # 标题匹配（命中正主，排除沙盒月常与周边促销）
        self.assertTrue(chk.matches_game_title("グラブルニューイヤーキャンペーン開催！"))
        self.assertFalse(chk.matches_game_title("「レプリカルド・サンドボックス マンスリーキャンペーン」更新！"))
        self.assertFalse(chk.matches_game_title("「編成スターターセットプレゼントキャンペーン」開催のお知らせ"))

        # 记录尝试后进入 2 小时冷却
        store.mark_check_attempt(["koregra:9900:ny"], now_utc=t_due)
        self.assertEqual(store.due_campaign_checks(now_utc=t_due + timedelta(minutes=30)), [])
        self.assertEqual(
            [c.check_id for c in store.due_campaign_checks(now_utc=t_due + timedelta(hours=3))],
            ["koregra:9900:ny"],
        )

        # 外部写入后 reload_if_changed 生效
        store2 = OfficialScheduleStore(sched_path)
        store2.upsert_planned_event(
            PlannedEvent(
                event_key="2027-01:advent:四象降臨",
                collection_id="advent",
                title="四象降臨",
                note="27年1月 · 四象",
                period_month="2027-01",
                period_text="1/7 17:00 ～ 1/14 16:59",
                start_at="2027-01-07T17:00:00+09:00",
                end_at="2027-01-14T16:59:00+09:00",
            )
        )
        store2.save()
        # 强制推进 mtime 差异以兼容低精度文件系统时间戳
        raw = json.loads(sched_path.read_text(encoding="utf-8"))
        self.assertEqual(len(raw["planned_events"]), 1)
        store._mtime_ns = -1  # noqa: SLF001
        self.assertTrue(store.reload_if_changed())
        self.assertEqual(len(store.planned_events()), 1)

        # 超过 expires_at 自动过期
        t_after = datetime(2027, 1, 13, 0, 0, tzinfo=_JST).astimezone(timezone.utc)
        self.assertEqual(store.due_campaign_checks(now_utc=t_after), [])
        self.assertEqual(store.pending_checks()[0].status, "expired")

    def test_raid_db_prefill_from_official_schedule(self) -> None:
        db = RaidCatalog(self.tmp_dir / "raid_catalog.json", logger=self.log)
        cur_ym = datetime.now(_JST).strftime("%Y-%m")
        planned = [
            PlannedEvent(
                event_key=f"{cur_ym}:treasureraid:新月戦貨テスト",
                collection_id="treasureraid",
                title="新月戦貨テスト",
                note="官网预告 · 火有利",
                period_month=cur_ym,
                period_text="1/29 17:00 ～ 2/6 20:59",
                start_at="2027-01-29T17:00:00+09:00",
                end_at="2027-02-06T20:59:00+09:00",
            ),
            PlannedEvent(
                event_key=f"{cur_ym}:advent:四象降臨",
                collection_id="advent",
                title="四象降臨",
                note="官网预告 · 四象",
                period_month=cur_ym,
                period_text="1/7 17:00 ～ 1/14 16:59",
                start_at="2027-01-07T17:00:00+09:00",
                end_at="2027-01-14T16:59:00+09:00",
            ),
        ]
        # 1. 先载入官网预告，之后在游戏里进入 #event/treasureraid181 -> 自动用官网预告补齐标题/时间/备注
        db.apply_official_schedule(planned)
        db.on_hash_changed("#mypage", "#event/treasureraid181")
        ed = db.get_edition("treasureraid181")
        assert ed is not None
        self.assertEqual(ed.title, "新月戦貨テスト")
        self.assertEqual(ed.period_text, "1/29 17:00 ～ 2/6 20:59")
        self.assertEqual(ed.note, "官网预告 · 火有利")
        self.assertEqual(ed.battle_end_at, "2027-02-06T20:59:00+09:00")

        # 2. 用户手动改名锁定后，重新应用官网日程绝不覆盖
        db.update_edition("treasureraid181", title="我的自定义名", note="手写备注")
        db.apply_official_schedule(planned)
        ed2 = db.get_edition("treasureraid181")
        assert ed2 is not None
        self.assertEqual(ed2.title, "我的自定义名")
        self.assertEqual(ed2.note, "手写备注")

        # 3. 标记为 postponed/cancelled 的活动绝不误填副本库
        db.apply_official_schedule([
            PlannedEvent(
                event_key=f"{cur_ym}:terra:延期神灭",
                collection_id="terra",
                title="延期神灭",
                period_month=cur_ym,
                status="postponed",
                fuzzy_window="延期至2月",
            )
        ])
        db.on_hash_changed("#mypage", "#event/godslayer")
        terra_eds = [e for e in db.all_editions() if e.collection_id == "terra"]
        self.assertTrue(all(e.title != "延期神灭" for e in terra_eds))

    def test_zero_click_scanner_1h_idle_and_full_flow(self) -> None:
        self.assertTrue(_is_watched_gbf_url("https://game.granbluefantasy.jp/news/news_list/1/1")[0])
        self.assertFalse(is_safe_idle_scan_page("battle", "#raid_multi/12345"))
        self.assertFalse(is_safe_idle_scan_page("other", "#party/top/detail_weapon"))
        self.assertTrue(is_safe_idle_scan_page("other", "#mypage"))

        eng = UnifiedEngine(self.cfg, self.log)
        try:
            eng.session._client = MagicMock(alive=True)  # noqa: SLF001
            jumped: list[str] = []
            eng.navigator.jump_now = lambda url, reason="": (jumped.append(url) or True)  # type: ignore[method-assign]

            # 回归校验：真实调用 UnifiedEngine._is_idle_news_scan_allowed() 与 _step() 绝不抛 AttributeError
            self.assertTrue(eng._is_idle_news_scan_allowed())  # noqa: SLF001
            eng.session.eval_json = MagicMock(return_value={  # type: ignore[method-assign]
                "page": "other",
                "hash": "#mypage",
                "href": "https://game.granbluefantasy.jp/#mypage",
                "captcha": False,
                "popupHeader": "",
                "popupBody": "",
                "popupBtns": [],
            })
            eng._step()  # noqa: SLF001

            # 写入一条到期的待抓减半任务
            now_u = datetime(2026, 12, 21, 5, 10, tzinfo=timezone.utc)
            eng.official_schedule.upsert_campaign_check(
                PendingCampaignCheck(
                    check_id="official:9792:yearend",
                    source="koregra",
                    source_topics_id="9792",
                    title_hint="ゆく年くる年キャンペーン",
                    keywords=["ゆく年くる年", "キャンペーン"],
                    earliest_check_at="2026-12-20T12:00:00+09:00",
                    expires_at="2027-01-05T05:00:00+09:00",
                    max_pages=2,
                )
            )
            eng.official_schedule.save()

            scanner: CampaignNewsScanner = eng.news_scanner
            mypage_info = {"page": "other", "hash": "#mypage", "href": "https://game.granbluefantasy.jp/#mypage"}

            # 1. 空闲 59 分钟（< 1h）绝不启动
            self.assertFalse(
                scanner.step(mypage_info, idle_seconds=3540.0, can_scan=True, now_mono=100.0, now_utc=now_u, force_poll=True)
            )
            self.assertEqual(scanner.state, "idle")
            self.assertEqual(jumped, [])

            # 2. 空闲 >= 60 分钟但停在战斗页，绝不启动
            battle_info = {"page": "battle", "hash": "#raid_multi/999", "href": "https://game.granbluefantasy.jp/#raid_multi/999"}
            self.assertFalse(
                scanner.step(battle_info, idle_seconds=4000.0, can_scan=True, now_mono=110.0, now_utc=now_u, force_poll=True)
            )
            self.assertEqual(scanner.state, "idle")

            # 3. 空闲 >= 60 分钟且停在 #mypage -> 启动零点击跳 #news/1/1
            self.assertTrue(
                scanner.step(mypage_info, idle_seconds=3605.0, can_scan=True, now_mono=120.0, now_utc=now_u, force_poll=True)
            )
            self.assertEqual(scanner.state, "wait_list")
            self.assertEqual(jumped[-1], "https://game.granbluefantasy.jp/#news/1/1")

            # 4. 第 1 页未命中（经 DOM 返回普通卡池公告）-> 自动翻页到 #news/1/2
            eng.session.eval_json = MagicMock(return_value={  # type: ignore[method-assign]
                "ready": True,
                "hash": "#news/1/1",
                "items": [
                    {"id": "13900", "date": "12/28", "title": "12/28(月) レジェンドガチャ更新のお知らせ"},
                ],
            })
            list_p1_info = {"page": "other", "hash": "#news/1/1", "href": "https://game.granbluefantasy.jp/#news/1/1"}
            self.assertTrue(scanner.step(list_p1_info, idle_seconds=3610.0, can_scan=True, now_mono=121.0, now_utc=now_u))
            self.assertEqual(scanner.state, "nav_list")
            self.assertTrue(scanner.step(list_p1_info, idle_seconds=3615.0, can_scan=True, now_mono=125.0, now_utc=now_u))
            self.assertEqual(scanner.state, "wait_list")
            self.assertEqual(jumped[-1], "https://game.granbluefantasy.jp/#news/1/2")

            # 5. 第 2 页经 NetworkBus 被动捕获 /news/news_list/2/1 命中 #13875 -> 零点击直跳 #news/detail/13875
            scanner.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/news/news_list/2/1",
                    path="/news/news_list/2/1",
                    request_data=None,
                    response_data={
                        "items": [
                            {"id": 13875, "date": "12/21", "title": "ゆく年くる年キャンペーン開催！"},
                        ]
                    },
                )
            )
            list_p2_info = {"page": "other", "hash": "#news/1/2", "href": "https://game.granbluefantasy.jp/#news/1/2"}
            self.assertTrue(scanner.step(list_p2_info, idle_seconds=3620.0, can_scan=True, now_mono=126.0, now_utc=now_u))
            self.assertEqual(scanner.state, "nav_detail")
            self.assertTrue(scanner.step(list_p2_info, idle_seconds=3625.0, can_scan=True, now_mono=130.0, now_utc=now_u))
            self.assertEqual(scanner.state, "wait_detail")
            self.assertEqual(jumped[-1], "https://game.granbluefantasy.jp/#news/detail/13875")

            # 6. 详情页经被动抓包 /news/news_detail/13875 入库 -> 核销任务并跳回 #mypage
            eng.raid_db.on_api_json(
                ApiJsonEvent(
                    url="https://game.granbluefantasy.jp/news/news_detail/13875",
                    path="/news/news_detail/13875",
                    request_data=None,
                    response_data={
                        "items": [{"id": 13875, "title": "ゆく年くる年キャンペーン開催！", "contents": _SAMPLE_CAMPAIGN_HTML}]
                    },
                )
            )
            detail_info = {"page": "other", "hash": "#news/detail/13875", "href": "https://game.granbluefantasy.jp/#news/detail/13875"}
            self.assertTrue(scanner.step(detail_info, idle_seconds=3630.0, can_scan=True, now_mono=132.0, now_utc=now_u))
            self.assertEqual(scanner.state, "returning")
            self.assertFalse(scanner.step(detail_info, idle_seconds=3635.0, can_scan=True, now_mono=136.0, now_utc=now_u))
            self.assertEqual(scanner.state, "idle")
            self.assertEqual(jumped[-1], "https://game.granbluefantasy.jp/#mypage")

            # 验证任务已标记 done 且减半日程已入库
            done_chk = eng.official_schedule.pending_checks()[0]
            self.assertEqual(done_chk.status, "done")
            self.assertEqual(done_chk.matched_game_news_id, "13875")
            self.assertTrue(eng.raid_db.has_ingested_news("13875"))
        finally:
            eng.image_cache.stop()

    def test_scanner_aborts_immediately_if_user_interacts(self) -> None:
        eng = UnifiedEngine(self.cfg, self.log)
        try:
            eng.session._client = MagicMock(alive=True)  # noqa: SLF001
            eng.navigator.jump_now = MagicMock(return_value=True)  # type: ignore[method-assign]
            now_u = datetime(2026, 12, 21, 5, 10, tzinfo=timezone.utc)
            eng.official_schedule.upsert_campaign_check(
                PendingCampaignCheck(
                    check_id="official:abort_test",
                    title_hint="ウィンターキャンペーン",
                    keywords=["ウィンター"],
                    earliest_check_at="2026-12-20T12:00:00+09:00",
                )
            )
            eng.official_schedule.save()

            mypage_info = {"page": "other", "hash": "#mypage", "href": "https://game.granbluefantasy.jp/#mypage"}
            self.assertTrue(
                eng.news_scanner.step(mypage_info, idle_seconds=4000.0, can_scan=True, now_mono=10.0, now_utc=now_u, force_poll=True)
            )
            self.assertEqual(eng.news_scanner.state, "wait_list")

            # 用户手动切到 #quest/index -> 立刻中止让权
            user_info = {"page": "other", "hash": "#quest/index", "href": "https://game.granbluefantasy.jp/#quest/index"}
            self.assertFalse(
                eng.news_scanner.step(user_info, idle_seconds=1.0, can_scan=True, now_mono=15.0, now_utc=now_u)
            )
            self.assertEqual(eng.news_scanner.state, "idle")
        finally:
            eng.image_cache.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
