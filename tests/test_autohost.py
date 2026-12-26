"""自动自发模块（AutoHostModule）与河道堵车联动、SuperKey 定时暂停恢复、Wiki 核对全链路测试。"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, BattleStartEvent, NetworkBus
from core.raid_db import RaidCatalog, RaidEntry
from core.session import GbfSession
from core.wiki_host_lookup import extract_supporter_hash_from_text, normalize_host_hash
from modules.autohost import AutoHostModule, current_gbf_day
from modules.autojoin import AutoJoinModule
from modules.skill_refresh import SkillRefreshModule
from modules.superkey import SuperKeyModule


class _FakeSession(GbfSession):
    def __init__(self, config: ConfigStore, logger: LogBus) -> None:
        super().__init__(config, logger, role="main")
        self._fake_connected = True
        self._current_url = "https://game.granbluefantasy.jp/#quest/assist"
        self._current_hash = "#quest/assist"

    @property
    def connected(self) -> bool:
        return self._fake_connected

    def ensure_connected(self):  # type: ignore[override]
        return MagicMock()


class TestAutoHost(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_dir = Path(self._tmp.name)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")
        self.cfg.set("jump_delay_min", 0, persist=False)
        self.cfg.set("jump_delay_max", 0, persist=False)
        self.cfg.set("after_result_min", 0, persist=False)
        self.cfg.set("after_result_max", 0, persist=False)
        self.cfg.set("ah_between_delay_min", 100, persist=False)
        self.cfg.set("ah_between_delay_max", 100, persist=False)

        self.log = LogBus(max_entries=300, console=False)
        self.sess = _FakeSession(self.cfg, self.log)
        self.net = NetworkBus(self.sess, self.log)
        self.tracker = BattleTracker(self.net)
        self.captcha = CaptchaGuard(self.cfg, self.log)
        self.captcha.push_async = MagicMock()  # type: ignore[method-assign]
        self.nav = Navigator(self.sess, self.cfg, self.log, network=self.net)
        self.jumps: list[str] = []
        self.reloads: list[str] = []

        def _fake_jump(url: str, reason: str = "") -> bool:
            self.jumps.append(url)
            if "#" in url:
                self.sess.update_location(url=url)
            return True

        def _fake_reload(**kwargs) -> bool:
            self.reloads.append(str(kwargs.get("reason") or ""))
            return True

        self.nav.jump_now = _fake_jump  # type: ignore[method-assign]
        self.nav.reload = _fake_reload  # type: ignore[method-assign]

        self.raid_db = RaidCatalog(self.tmp_dir / "raid_catalog.json", logger=self.log)
        self.raid_db.attach_session(self.sess)
        self.raid_db._merge_entry_unlocked(  # noqa: SLF001
            {"quest_id": "305601", "chapter_name": "ティアマト・アウラマグナHL", "scope": "multi", "category": "high"},
            source="game_api",
            priority=3,
        )
        self.raid_db._merge_entry_unlocked(  # noqa: SLF001
            {"quest_id": "305611", "chapter_name": "コロッサス・イラマグナHL", "scope": "multi", "category": "high"},
            source="game_api",
            priority=3,
        )
        self.raid_db.save()

        self.sk = SuperKeyModule(self.sess, self.cfg, self.log, self.nav, self.captcha, network=self.net)
        self.sk.dry_run = True

        self.now_utc = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)  # 北京 10:00
        self.ah = AutoHostModule(
            self.tmp_dir / "autohost_state.json",
            self.sess,
            self.net,
            self.nav,
            self.cfg,
            self.log,
            self.captcha,
            self.sk,
            self.tracker,
            self.raid_db,
            now_utc_fn=lambda: self.now_utc,
        )
        self.aj = AutoJoinModule(
            self.sess,
            self.net,
            self.nav,
            self.cfg,
            self.log,
            self.captcha,
            self.sk,
            is_autohost_active=lambda: self.ah.is_active,
            on_jam_trigger=self.ah.trigger_from_river_jam,
            tracker=self.tracker,
            raid_db=self.raid_db,
        )
        self.sk.set_autohost_active_checker(lambda: self.ah.is_active)

    def tearDown(self) -> None:
        self.ah.stop("teardown", restore_superkey=False)
        self._tmp.cleanup()

    def test_wiki_url_normalization_and_extraction(self) -> None:
        self.assertEqual(
            normalize_host_hash("http://game.granbluefantasy.jp/#quest/supporter/305601/1/0/525"),
            "#quest/supporter/305601/1/0/525",
        )
        self.assertEqual(normalize_host_hash("#quest/supporter_raid/12345/305601/1/3/0/7"), "")
        self.assertEqual(normalize_host_hash("#quest/supporter/980511/1?skip_count=1"), "")

        sample = (
            "[http://game.granbluefantasy.jp/#quest/supporter/305601/1/0/525 Start Quest] "
            "and unrelated #quest/supporter/999999/1"
        )
        self.assertEqual(
            extract_supporter_hash_from_text(sample, quest_id="305601"),
            "#quest/supporter/305601/1/0/525",
        )
        self.assertEqual(extract_supporter_hash_from_text(sample, quest_id="111111"), "")

    def test_passive_capture_and_strict_wiki_verification(self) -> None:
        # 1. Wiki 预填链接标为未验证，严格拒绝进入自动执行队列
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="wiki_unverified", verified=False)
        self.ah.add_item("305601")
        self.assertFalse(self.ah.has_eligible_tasks())

        # 仅发生路由变化不能把 wiki_unverified 提前标正（防止错误链接弹报错框还被标正）
        self.sess.update_location(hash_str="#quest/supporter/305601/1/0/525")
        self.assertFalse(self.raid_db.get("305601").host_url_verified)

        # 2. 试跳验证：若出现错误弹窗，验证失败且保持未验证
        ok, _ = self.ah.start_verify_host_url("305601")
        self.assertTrue(ok)
        self.ah.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/305601/1/0/525",
            "popupHeader": "エラー",
            "popupBody": "該当するクエストが見つかりません",
            "ok": None,
        })
        self.assertFalse(self.raid_db.get("305601").host_url_verified)
        self.assertFalse(self.ah.verify_feedback_ok)

        # 3. 试跳验证：干净选召页出现 OK 按钮后自动转正，立即可参与自动队列
        ok2, _ = self.ah.start_verify_host_url("305601")
        self.assertTrue(ok2)
        self.ah.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/305601/1/0/525",
            "popupHeader": "",
            "popupBody": "",
            "ok": {"x": 100, "y": 200, "w": 80, "h": 30},
        })
        self.assertTrue(self.raid_db.get("305601").host_url_verified)
        self.assertTrue(self.ah.has_eligible_tasks())

        # 4. 普通游戏浏览进入未记录过的选召页 → 被动实测捕获并标已验证
        self.sess.update_location(hash_str="#quest/supporter/305611/1/0/526")
        e2 = self.raid_db.get("305611")
        self.assertEqual(e2.host_url, "#quest/supporter/305611/1/0/526")
        self.assertTrue(e2.host_url_verified)

    def test_gbf_daily_reset_at_04_bjt(self) -> None:
        self.assertEqual(current_gbf_day(datetime(2026, 12, 22, 19, 59, tzinfo=timezone.utc)), "2026-12-22")  # 03:59 BJT
        self.assertEqual(current_gbf_day(datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)), "2026-12-23")   # 04:00 BJT

        self.ah.add_item("305601")
        self.ah._record_completed_raid("305601", "90001", source="test")  # noqa: SLF001
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)

        # 跨越次日 04:00 BJT 后自动清零
        self.now_utc = datetime(2026, 12, 23, 20, 1, 0, tzinfo=timezone.utc)  # 12-24 04:01 BJT
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 0)

    def test_queue_repeat_until_limit_dedup_and_material_skip(self) -> None:
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.raid_db.set_host_url("305611", "#quest/supporter/305611/1/0/526", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.ah.add_item("305611")
        # 默认每日目标次数为 1（防止直跳选召页超出次数弹 B-001 通用エラー）
        self.assertEqual(self.ah.get_item("305601")["targetCount"], 1)
        self.ah.update_item("305601", {"targetCount": 3})

        ok, _ = self.ah.start_queue()
        self.assertTrue(ok)
        self.assertEqual(self.ah.active_quest_id, "305601")
        self.assertEqual(self.sk.mode, "full")

        # 进本 -> WIN -> 主窗结算 200 -> 记 +1 并重复自发同一本（1/3 未满）
        self.sess.update_location(hash_str="#raid_multi/777001")
        self.ah._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=True, is_last_raid=True, scenario=[], raw={}, raid_id="777001",
        ))
        time.sleep(0.05)
        self.ah._on_result_index_200("/resultmulti/content/index/777001")  # noqa: SLF001
        time.sleep(0.25)

        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)
        # 后台收菜重复上报同一 raid_id 时严格去重
        self.ah.on_external_raid_finished("777001", stage="result")
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)
        self.assertEqual(self.ah.active_quest_id, "305601")

        # 下一轮选召页弹出「今日自发次数已满」→ 自动标已完成并跳至第二本 305611
        self.ah.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/305601/1/0/525",
            "popupHeader": "確認",
            "popupBody": "本日の挑戦回数上限に達しています。",
        })
        time.sleep(0.25)
        self.assertEqual(self.ah.get_item_progress("305601")["status"], "done")
        self.assertEqual(self.ah.active_quest_id, "305611")

        # 第二本弹出「素材不足」→ 标跳过且全部结束自动停机
        self.ah._last_popup_act_at = 0.0  # noqa: SLF001
        self.ah.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/305611/1/0/526",
            "popupHeader": "確認",
            "popupBody": "必要トレジャーが不足しています。",
        })
        self.assertEqual(self.ah.get_item_progress("305611")["status"], "skipped")
        self.assertFalse(self.ah.is_active)
        self.assertFalse(self.sk.enabled)

    def test_target_count_enforced_reopened_on_raise_and_supporter_error_fast_pause(self) -> None:
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.assertEqual(self.ah.get_item("305601")["targetCount"], 1)

        # 完成 1 次即达到默认 1/1 上限，自动标为 done，不再继续直跳
        self.ah._record_completed_raid("305601", "810001", source="test")  # noqa: SLF001
        self.assertTrue(self.ah.is_item_completed_today(self.ah.get_item("305601")))
        self.assertEqual(self.ah.get_item_progress("305601")["status"], "done")
        self.assertFalse(self.ah.has_eligible_tasks())

        # 将每日次数从 1 调高到 3：自动从「已达目标次数」恢复为 pending，继续打剩余 2 次
        self.ah.update_item("305601", {"targetCount": 3})
        self.assertEqual(self.ah.get_item_progress("305601")["status"], "pending")
        self.assertTrue(self.ah.has_eligible_tasks())

        # 若直跳选召页出现 GBF 通用エラー（例如 B-001-16952 无剩余次数），立即暂停并通知而非干等 35s
        ok, _ = self.ah.start_queue()
        self.assertTrue(ok)
        self.ah.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/305601/1/0/525",
            "popupHeader": "エラー",
            "popupBody": "エラーコード：B-001-16952通信エラーError Code: B-001-16952Network Error",
        })
        self.assertTrue(self.ah.is_paused)
        self.assertIn("选召页报错", self.ah.last_pause_reason)
        self.assertGreaterEqual(self.captcha.push_async.call_count, 1)

    def test_wipe_and_ap_shortage_pause_and_notify(self) -> None:
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.cfg.set("sk_auto_cheer", True, persist=False)

        self.ah.start_queue()
        self.sess.update_location(hash_str="#raid_multi/888001")

        # 团灭事件：自动胜利信被屏蔽，自动自发立即暂停并推送通知
        ev_lose = BattleActionEvent(
            url="", kind="attack", has_win=False, is_last_raid=False,
            scenario=[{"cmd": "lose"}], raw={}, raid_id="888001", has_lose=True,
        )
        self.sk._on_battle_action(ev_lose)  # noqa: SLF001
        self.assertEqual(len(self.reloads), 0)  # 自动胜利信未抢跑刷新

        self.ah._on_battle_action(ev_lose)  # noqa: SLF001
        self.assertTrue(self.ah.is_paused)
        self.assertFalse(self.sk.enabled)
        self.assertGreaterEqual(self.captcha.push_async.call_count, 1)

        # AP 不足弹窗同样暂停并通知
        self.ah.start_queue()
        self.ah._last_popup_act_at = 0.0  # noqa: SLF001
        self.ah.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/305601/1/0/525",
            "popupHeader": "AP回復",
            "popupBody": "APが不足しています",
        })
        self.assertTrue(self.ah.is_paused)
        self.assertIn("AP", self.ah.last_pause_reason)

    def test_auto_backup_triggers_by_turn_or_honor(self) -> None:
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.ah.update_item("305601", {"autoBackup": True, "backupTurn": 3, "backupHonor": 500000})
        self.sk.request_backup = MagicMock(return_value=True)  # type: ignore[method-assign]

        self.ah.start_queue()
        self.sess.update_location(hash_str="#raid_multi/555001")
        self.tracker.on_battle_start(BattleStartEvent(
            url="", raid_id="555001", quest_id="305601", boss_name="Boss", boss_img_id="", raw={}, turn=1,
        ))

        # T1 贡献 0：不触发
        self.ah.on_page_info({"page": "raid", "hash": "#raid_multi/555001", "ready": False, "char0Hp": 10000})
        time.sleep(0.05)
        self.assertEqual(self.sk.request_backup.call_count, 0)

        # 贡献达 60 万（尚未到 T3，但满足「或」条件）→ 立即放野且每场仅 1 次
        self.tracker.on_battle_action(BattleActionEvent(
            url="", kind="ability", has_win=False, is_last_raid=False,
            scenario=[{"cmd": "contribution", "amount": 600000}], raw={}, raid_id="555001", contribution_delta=600000,
        ))
        self.ah.on_page_info({"page": "raid", "hash": "#raid_multi/555001", "ready": False, "char0Hp": 10000})
        time.sleep(0.1)
        self.assertEqual(self.sk.request_backup.call_count, 1)

        # 再次 tick 不重复放野
        self.ah.on_page_info({"page": "raid", "hash": "#raid_multi/555001", "ready": False, "char0Hp": 10000})
        time.sleep(0.05)
        self.assertEqual(self.sk.request_backup.call_count, 1)

    def test_superkey_request_backup_scrolls_and_confirms_done_popup(self) -> None:
        self.sk.dry_run = False
        clicks: list[tuple[float, float]] = []
        scroll_calls: list[str] = []

        self.sk.move_smooth = lambda x, y, ms: None  # type: ignore[method-assign]
        self.sk.click = lambda x, y, hold_ms=0.0: clicks.append((x, y))  # type: ignore[method-assign]

        fake_client = MagicMock()
        fake_client.evaluate = lambda js, timeout=3.0: scroll_calls.append(js) or True
        self.sess.ensure_connected = lambda: fake_client  # type: ignore[method-assign]

        # 模拟：1) 弹窗已开；1.5) 动画稳定重读仍 y=772 超出 vh=750；2) 滚入视口后 y=520；3) 点击后出现「救援依頼を送りました！」
        out_of_view_frame = {
            "hash": "#raid_multi/47630726705",
            "entryBtn": None,
            "popup": {
                "header": "救援依頼",
                "body": "参戦ID：2BCFB86F",
                "isDone": False,
                "confirmBtn": {"x": 350, "y": 772, "w": 120, "h": 40, "cls": "btn-usual-text with-potion"},
                "closeBtn": None,
                "btns": [],
            },
            "vw": 500,
            "vh": 750,
        }
        seq = iter([
            out_of_view_frame,
            out_of_view_frame,
            {
                "hash": "#raid_multi/47630726705",
                "entryBtn": None,
                "popup": {
                    "header": "救援依頼",
                    "body": "参戦ID：2BCFB86F",
                    "isDone": False,
                    "confirmBtn": {"x": 350, "y": 520, "w": 120, "h": 40, "cls": "btn-usual-text with-potion"},
                    "closeBtn": None,
                    "btns": [],
                },
                "vw": 500,
                "vh": 750,
            },
            {
                "hash": "#raid_multi/47630726705",
                "entryBtn": None,
                "popup": {
                    "header": "救援依頼",
                    "body": "救援依頼を送りました！",
                    "isDone": True,
                    "confirmBtn": {"x": 200, "y": 420, "w": 100, "h": 36, "cls": "btn-usual-ok"},
                    "closeBtn": None,
                    "btns": [],
                },
                "vw": 500,
                "vh": 750,
            },
        ])
        self.sess.eval_json = lambda js, timeout=4.0: next(seq)  # type: ignore[method-assign]

        ok = self.sk.request_backup(expected_raid_id="47630726705")
        self.assertTrue(ok)
        self.assertEqual(len(scroll_calls), 1)
        self.assertEqual(len(clicks), 2)
        # 第一次点击在滚动后的按钮区内（y 约 520~560，而非越界的 772）
        self.assertGreaterEqual(clicks[0][1], 520.0)
        self.assertLessEqual(clicks[0][1], 560.0)

    def test_river_jam_triggers_one_autohost_pauses_and_resumes_sk_timer_and_keeps_jam_count(self) -> None:
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.ah.update_item("305601", {"targetCount": 3})
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)
        self.cfg.set("ah_jam_window_min", 10, persist=False)
        self.cfg.set("ah_jam_threshold", 3, persist=False)

        # 河道运行时 SuperKey 处于 F10 仅Auto 且带 10 分钟定时倒计时
        self.sk.start("attack")
        self.sk.set_timer(10)

        # 连续 3 次不同选人页堵车弹窗
        for idx in range(1, 4):
            url = f"https://game.granbluefantasy.jp/#quest/supporter_raid/1000{idx}/301061/1/3/0/7"
            self.sess.update_location(url=url)
            self.aj.on_page_info({
                "page": "supporter",
                "hash": f"#quest/supporter_raid/1000{idx}/301061/1/3/0/7",
                "href": url,
                "popupHeader": "マルチバトル",
                "popupBody": "参加中のマルチバトルが上限に達しています",
            })

        # 第 3 次堵车触发自动自发插播：切 F9、定时倒计时冻结暂停、AutoJoin 让位
        self.assertTrue(self.ah.is_active)
        self.assertEqual(self.ah.run_mode, "jam")
        self.assertEqual(self.sk.mode, "full")
        rem_paused, is_paused = self.sk.timer_remaining_s()
        self.assertTrue(is_paused)
        self.assertIsNotNone(rem_paused)
        self.assertGreater(rem_paused or 0.0, 590.0)

        # 暂停期间等待一点时间，剩余秒数严格冻结不变
        time.sleep(0.15)
        rem_paused2, is_paused2 = self.sk.timer_remaining_s()
        self.assertTrue(is_paused2)
        self.assertEqual(rem_paused, rem_paused2)

        # 自发进本并由后台收菜兜底完成 1 场 → 自动跳回河道、恢复 F10、恢复倒计时、保留堵车计数
        self.sess.update_location(hash_str="#raid_multi/666001")
        self.ah.on_external_raid_finished("666001", stage="result")

        self.assertFalse(self.ah.is_active)
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)
        self.assertTrue(self.jumps[-1].endswith("/#quest/assist"))
        self.assertEqual(self.sk.mode, "attack")
        self.assertTrue(self.sk.enabled)
        rem_resumed, is_paused_after = self.sk.timer_remaining_s()
        self.assertFalse(is_paused_after)
        self.assertIsNotNone(rem_resumed)

        # 关键校验：堵车滑动窗计数未被清空（仍为 3/3），回去若再遇 1 次堵车立即再次插播
        jam_cnt, jam_th, _ = self.aj.get_jam_window_status()
        self.assertEqual(jam_cnt, 3)
        self.assertEqual(jam_th, 3)

        url4 = "https://game.granbluefantasy.jp/#quest/supporter_raid/10004/301061/1/3/0/7"
        self.sess.update_location(url=url4)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter_raid/10004/301061/1/3/0/7",
            "href": url4,
            "popupHeader": "マルチバトル",
            "popupBody": "参加中のマルチバトルが上限に達しています",
        })
        self.assertTrue(self.ah.is_active)
        self.assertEqual(self.ah.run_mode, "jam")
        self.assertEqual(self.ah.stats["jam_triggers"], 2)

    def test_mc_death_does_not_false_wipe_and_queue_wipe_holds_battle(self) -> None:
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.aj.set_autohost_hooks(
            is_autohost_active=lambda: self.ah.is_holding_battle(self.sess.current_hash),
            on_jam_trigger=self.ah.trigger_from_river_jam,
        )

        # 手动队列模式启动自发
        ok, _ = self.ah.start_queue()
        self.assertTrue(ok)
        self.sess.update_location(hash_str="#raid_multi/47630750761")

        # 1. 仅 1号位(主角) HP=0（无 lose / 无全灭弹窗）不应误判团灭
        self.ah.on_page_info({"page": "raid", "hash": "#raid_multi/47630750761", "char0Hp": 0})
        self.assertTrue(self.ah.is_active)
        self.assertFalse(self.ah.is_paused)

        # 2. 手动队列模式真实团灭（cmd='lose'）→ 暂停并停 SuperKey，同时阻止 AutoJoin 与 sk_auto_cheer 抢占本场战斗
        self.cfg.set("sk_auto_cheer", True, persist=False)
        self.sk.set_autohost_active_checker(lambda: self.ah.is_holding_battle(self.sess.current_hash))
        self.ah._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=False, is_last_raid=False,
            scenario=[{"cmd": "lose"}], raw={}, raid_id="47630750761", has_lose=True,
        ))
        self.assertTrue(self.ah.is_paused)
        self.assertFalse(self.sk.enabled)
        self.assertTrue(self.ah.is_holding_battle("#raid_multi/47630750761"))

        # sk_auto_cheer 此时绝不得点击胜利信并把页面踢回河道
        cheered = self.sk._handle_auto_cheer({  # noqa: SLF001
            "page": "raid",
            "hash": "#raid_multi/47630750761",
            "popupHeader": "参戦メンバーの応援",
            "popupBody": "※自分が全滅した場合でも…",
            "cheerBtn": {"x": 200, "y": 400, "w": 100, "h": 40, "cls": "btn-cheer"},
            "vw": 500,
            "vh": 750,
        })
        self.assertFalse(cheered)

        # AutoJoin 此时 tick 不得接管本场
        self.aj.on_page_info({"page": "raid", "hash": "#raid_multi/47630750761", "char0Hp": 0})
        self.assertFalse(self.aj.cycle_active)

        # 3. 随后路人打死 Boss（主窗出现 バトルに勝利！）→ 自动入账并解除暂停
        self.ah.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/47630750761",
            "popupHeader": "バトルに勝利！",
            "popupBody": "敵が倒されたため、このバトルは終了しました。",
        })
        self.assertFalse(self.ah.is_paused)
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)

    def test_skill_refresh_scope_during_autohost(self) -> None:
        sr = SkillRefreshModule(
            self.sess,
            self.net,
            self.nav,
            self.cfg,
            self.log,
            self.captcha,
            self.tracker,
            is_autojoin_active=lambda: True,
            is_autohost_active=lambda: True,
        )
        self.cfg.set("skill_refresh_enabled", True, persist=False)
        self.cfg.set("skill_refresh_in_autojoin", True, persist=False)
        self.cfg.set("autohost_skill_refresh_enabled", False, persist=False)
        self.assertFalse(sr.is_scope_active("#raid_multi/123"))

        self.cfg.set("autohost_skill_refresh_enabled", True, persist=False)
        self.assertTrue(sr.is_scope_active("#raid_multi/123"))

    def test_autohost_panel_picker_adds_selected_raids_and_renders_list(self) -> None:
        import tkinter as tk
        from core.image_cache import ImageCache
        from ui.autohost_panel import AutoHostPanel
        from ui.raid_picker import RaidPickerDialog

        # 给副本加上 quest_thumb，确保 _load_thumb 走真实 ImageCache.get_quest_png 路径不报错
        self.raid_db._merge_entry_unlocked(  # noqa: SLF001
            {"quest_id": "305601", "quest_thumb": "305601"},
            source="game_api",
            priority=3,
        )
        self.raid_db.save()

        img_cache = ImageCache(self.tmp_dir / "img_cache", self.log)
        root = tk.Tk()
        root.withdraw()
        try:
            panel = AutoHostPanel(root, self.ah, self.aj, self.raid_db, img_cache, self.cfg)
            panel.pack()
            root.update_idletasks()

            panel._on_pick_from_catalog()  # noqa: SLF001
            pickers = [w for w in panel.winfo_children() if isinstance(w, RaidPickerDialog)]
            self.assertEqual(len(pickers), 1)
            picker = pickers[0]

            # 勾选 2 个副本并确认：验证原地高亮不重建整表，且确认后立即加入自发清单
            row_before = picker._row_widgets["305601"]["row"]  # noqa: SLF001
            picker._selected_qids.add("305601")  # noqa: SLF001
            picker._apply_row_visual("305601")  # noqa: SLF001
            picker._selected_qids.add("305611")  # noqa: SLF001
            picker._apply_row_visual("305611")  # noqa: SLF001
            self.assertIs(picker._row_widgets["305601"]["row"], row_before)  # noqa: SLF001

            picker._confirm()  # noqa: SLF001
            root.update_idletasks()

            qids = [it["questId"] for it in self.ah.get_items()]
            self.assertEqual(qids, ["305601", "305611"])
            self.assertEqual(len(panel.list_frame.winfo_children()), 2)

            # 校验配置弹窗的数值输入框为左对齐且步进/快捷按钮可直接调整每日次数
            from ui.autohost_panel import AutoHostItemDialog
            dlg = AutoHostItemDialog(panel, self.ah, self.raid_db, self.ah.get_item("305601"))
            root.update_idletasks()
            self.assertEqual(str(dlg._ent_target.cget("justify")), "left")  # noqa: SLF001
            self.assertEqual(str(dlg._ent_bturn.cget("justify")), "left")  # noqa: SLF001
            self.assertEqual(str(dlg._ent_bhonor.cget("justify")), "left")  # noqa: SLF001
            dlg._set_target(3)  # noqa: SLF001
            self.assertEqual(dlg._target_var.get(), "3")  # noqa: SLF001
            dlg._step_target(-1)  # noqa: SLF001
            self.assertEqual(dlg._target_var.get(), "2")  # noqa: SLF001
            dlg._save()  # noqa: SLF001
            self.assertEqual(self.ah.get_item("305601")["targetCount"], 2)

            # 验证防闪烁：无关 raid_db 变动、堵车计数变动与状态文案变动绝不销毁重建 list_frame 行
            panel.refresh(force=False)
            first_row_id = panel.list_frame.winfo_children()[0].winfo_id()
            self.raid_db.ingest_assist_raids([{"questId": "999777", "chapterName": "无关副本", "bp": 2}])
            self.ah.status_text = "测试状态变更"
            panel._set_feedback("无关提示文案", ok=True)  # noqa: SLF001
            panel.refresh(force=False)
            self.assertEqual(panel.list_frame.winfo_children()[0].winfo_id(), first_row_id)

            # 切换单行启用开关仅原地改色，不重建列表
            panel._on_toggle_item("305601", False)  # noqa: SLF001
            self.assertEqual(panel.list_frame.winfo_children()[0].winfo_id(), first_row_id)
        finally:
            img_cache.stop()
            root.destroy()

    def test_jam_pause_resume_preserves_jam_mode_and_returns_to_river(self) -> None:
        """河道堵车插播暂停后，人手接管进入战斗再点恢复：原地接管不跳离、打完本场回河道并恢复 SuperKey 倒计时。"""
        import tkinter as tk
        from core.image_cache import ImageCache
        from ui.autohost_panel import AutoHostPanel

        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.raid_db.set_host_url("305611", "#quest/supporter/305611/1/0/526", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.ah.add_item("305611")
        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)

        # 模拟河道正在刷本且 SuperKey 有 60 分钟定时倒计时
        self.sk.start("full")
        self.sk.set_timer(60)
        self.assertTrue(self.ah.trigger_from_river_jam(3, 10))
        self.assertEqual(self.ah.run_mode, "jam")
        rem, paused = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem)
        self.assertTrue(paused)

        # 选召页超时暂停
        self.ah._phase_entered_at = time.monotonic() - 100.0  # noqa: SLF001
        self.ah.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter/305601/1/0/525",
            "popupHeader": "",
            "popupBody": "",
        })
        self.assertTrue(self.ah.is_paused)
        self.assertEqual(self.ah.get_summary()["paused_run_mode"], "jam")

        # 验证面板在 jam 暂停态显示「继续本场插播（打完回河道）」与「放弃插播回河道」
        img_cache = ImageCache(self.tmp_dir / "img_cache_jam", self.log)
        root = tk.Tk()
        root.withdraw()
        try:
            panel = AutoHostPanel(root, self.ah, self.aj, self.raid_db, img_cache, self.cfg)
            panel.pack()
            root.update_idletasks()
            self.assertEqual(panel.start_btn.cget("text"), "继续本场插播（打完回河道）")
            self.assertTrue(bool(panel.abort_jam_btn.winfo_manager()))
        finally:
            img_cache.stop()
            root.destroy()

        # 人手修复选召后手动进入战斗 #raid_multi/888001 -> 自动绑定到 _paused_raid_id 并阻止 AutoJoin 抢占
        self.sess.update_location(hash_str="#quest/supporter/305601/1/2/525")
        self.sess.update_location(hash_str="#raid_multi/888001")
        self.assertTrue(self.ah.is_holding_battle("#raid_multi/888001"))

        # 人手点「继续本场插播」-> 原地接管战斗（不跳离回 supporter），保留 run_mode == "jam"
        jumps_before = len(self.jumps)
        ok, msg = self.ah.resume_paused()
        self.assertTrue(ok, msg)
        self.assertEqual(self.ah.run_mode, "jam")
        self.assertEqual(self.ah.phase, "battle")
        self.assertEqual(self.ah.active_raid_id, "888001")
        self.assertEqual(len(self.jumps), jumps_before)

        # 本场战斗胜利并结算 -> 必须回河道并恢复 SuperKey 倒计时，绝不继续启动第二本 305611！
        self.ah._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=True, is_last_raid=True, scenario=[], raw={}, raid_id="888001",
        ))
        time.sleep(0.05)
        self.ah._on_result_index_200("/resultmulti/content/index/888001")  # noqa: SLF001
        time.sleep(0.15)

        self.assertFalse(self.ah.is_active)
        self.assertEqual(self.sess.current_hash, "#quest/assist")
        rem_after, paused_after = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem_after)
        self.assertFalse(paused_after)
        self.assertTrue(self.sk.enabled)
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)
        self.assertEqual(self.ah.get_item_progress("305611")["done"], 0)

    def test_jam_pause_abort_to_river_and_quest_index_escape_guard(self) -> None:
        """验证放弃插播直接回河道恢复倒计时、between 阶段不误触发超时、结算跳 #quest/index 秒醒、以及选召偏离 #quest/index 兜底。"""
        from core.network_bus import ApiJsonEvent

        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)

        # 1. 放弃插播回河道（若已进战带 raid_id，则同步保留为待回访/待结算场次）
        self.sk.start("full")
        self.sk.set_timer(30)
        self.assertTrue(self.ah.trigger_from_river_jam(3, 10))
        self.sess.update_location(hash_str="#raid_multi/47635999001")
        self.ah._pause_and_notify("手动测试暂停")  # noqa: SLF001
        ok, _ = self.ah.abort_paused_to_river()
        self.assertTrue(ok)
        self.assertFalse(self.ah.is_paused)
        self.assertEqual(self.sess.current_hash, "#quest/assist")
        self.assertEqual(self.ah.get_summary()["wiped_jam_raid_id"], "47635999001")
        rem, paused = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem)
        self.assertFalse(paused)
        # 清理以便后续用例测试正常队列流程
        self.ah.reset_today_progress()

        # 2. 选召跳转后被游戏重定向到 #quest/index -> 先重试 1 次，再次偏离立刻暂停告警（不干等 35s 也不乱飞）
        self.ah.update_item("305601", {"targetCount": 2})
        ok2, _ = self.ah.start_queue()
        self.assertTrue(ok2)
        self.sess.update_location(hash_str="#quest/index")
        self.ah._phase_entered_at = time.monotonic() - 3.0  # noqa: SLF001
        jumps_before = len(self.jumps)
        self.ah.on_page_info({"page": "other", "hash": "#quest/index", "popupHeader": "", "popupBody": ""})
        # 第 1 次偏离触发重试跳转
        self.assertEqual(len(self.jumps), jumps_before + 1)
        self.assertTrue(self.ah.is_active)

        # 再次偏离 #quest/index -> 快速暂停并推送告警
        self.sess.update_location(hash_str="#quest/index")
        self.ah._phase_entered_at = time.monotonic() - 3.0  # noqa: SLF001
        self.ah.on_page_info({"page": "other", "hash": "#quest/index", "popupHeader": "", "popupBody": ""})
        self.assertTrue(self.ah.is_paused)
        self.assertIn("#quest/index", self.ah.last_pause_reason)

        # 3. 结算期被后台收菜抢先结算导致主窗跳到 #quest/index -> 立即唤醒结算，且 between 阶段绝不误触发 35s 选召超时
        self.ah.stop("reset", restore_superkey=False)
        ok3, _ = self.ah.start_queue()
        self.assertTrue(ok3)
        self.sess.update_location(hash_str="#raid_multi/888099")
        # 模拟手动已放野 API 响应 -> 记入 _backup_sent_raids 防止重复刷放野
        self.ah._on_api_json(ApiJsonEvent(  # noqa: SLF001
            url="https://game.granbluefantasy.jp/rest/multiraid/assist.json",
            path="/rest/multiraid/assist.json",
            request_data=None,
            response_data={"result": True},
        ))
        self.assertIn("888099", self.ah._backup_sent_raids)  # noqa: SLF001

        # 结算中主窗被游戏重定向至 #quest/index -> 立即唤醒 _settle_wait_ev 并进入下一场而不报超时
        self.ah._phase_entered_at = time.monotonic() - 200.0  # noqa: SLF001
        self.ah._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="ability", has_win=False, is_last_raid=True,
            scenario=[{"cmd": "finished"}], raw={}, raid_id="888099",
        ))
        time.sleep(0.03)
        self.sess.update_location(hash_str="#quest/index")
        # 在 between 过渡期间触发 on_page_info，不应误判 35s 超时
        self.ah.on_page_info({"page": "other", "hash": "#quest/index", "popupHeader": "", "popupBody": ""})
        time.sleep(0.25)
        self.assertFalse(self.ah.is_paused)
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)

    def test_jam_wipe_returns_to_river_revisits_same_raid_retries_backup_and_accepts_failure(self) -> None:
        """河道插播团灭新规则：
        1) 团灭先返回河道继续并恢复 SuperKey 与倒计时，绝不阻塞河道；
        2) 下次堵车插播绝不跳过开下一本（GBF 仅允许 1 个进行中自发），而是回访原房并尝试补点 1 次救援后再回河道；
        3) 允许接受副本失败/超时结局：无论后台收菜结算还是回访确认已结束，均扣计自发次数并解锁下一本。
        """
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.raid_db.set_host_url("305611", "#quest/supporter/305611/1/0/526", source="game_verified", verified=True)
        self.ah.add_item("305601")
        self.ah.add_item("305611")
        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)
        self.ah.REVISIT_SETTLE_DELAY_S = 0.0
        self.ah.REVISIT_REDIRECT_CONFIRM_S = 0.0

        backup_calls: list[tuple[str, bool]] = []

        def fake_request_backup(*, expected_raid_id: str = "", dismiss_cheer_popup: bool = False) -> bool:
            backup_calls.append((expected_raid_id, dismiss_cheer_popup))
            return True

        self.sk.request_backup = fake_request_backup  # type: ignore[method-assign]

        # 河道开启 F10 仅Auto + 30 分钟倒计时
        self.sk.start("attack")
        self.sk.set_timer(30)
        self.assertTrue(self.ah.trigger_from_river_jam(3, 10))
        self.assertEqual(self.ah.run_mode, "jam")
        self.sess.update_location(hash_str="#raid_multi/47634346043")

        # 1. 插播自发团灭 → 先回河道继续、恢复 F10 与倒计时、记录待回访/待结算场次、绝不进入 paused 阻塞
        self.ah._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=False, is_last_raid=False,
            scenario=[{"cmd": "lose"}], raw={}, raid_id="47634346043", has_lose=True,
        ))
        self.assertFalse(self.ah.is_active)
        self.assertFalse(self.ah.is_paused)
        self.assertEqual(self.sess.current_hash, "#quest/assist")
        self.assertTrue(self.sk.enabled)
        self.assertEqual(self.sk.mode, "attack")
        rem1, paused1 = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem1)
        self.assertFalse(paused1)
        self.assertEqual(self.ah.get_summary()["wiped_jam_quest_id"], "305601")
        self.assertEqual(self.ah.get_summary()["wiped_jam_raid_id"], "47634346043")

        # 2. 下次满足堵车插播 → 绝不跳过 305601 去开 305611，而是回访原房 #raid_multi/47634346043
        self.assertTrue(self.ah.trigger_from_river_jam(3, 10))
        self.assertEqual(self.ah.phase, "revisit")
        self.assertEqual(self.ah.active_quest_id, "305601")
        self.assertTrue(self.jumps[-1].endswith("/#raid_multi/47634346043"))
        # 回访期间 SuperKey 暂时停用（不乱点 READY/选召 OK）且倒计时冻结
        self.assertFalse(self.sk.enabled)
        _rem_rev, paused_rev = self.sk.timer_remaining_s()
        self.assertTrue(paused_rev)

        # 原房仍未打完（即使弹窗为「参戦メンバーの応援」）→ 补充尝试点 1 次救援，随后回河道并恢复 F10 与倒计时
        self.ah.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/47634346043",
            "popupHeader": "参戦メンバーの応援",
            "popupBody": "※自分が全滅した場合でも残りのメンバーがバトルに勝利することで…",
        })
        time.sleep(0.15)
        self.assertEqual(backup_calls, [("47634346043", True)])
        self.assertFalse(self.ah.is_active)
        self.assertFalse(self.ah.is_paused)
        self.assertEqual(self.sess.current_hash, "#quest/assist")
        self.assertTrue(self.sk.enabled)
        self.assertEqual(self.sk.mode, "attack")
        _rem2, paused2 = self.sk.timer_remaining_s()
        self.assertFalse(paused2)
        self.assertEqual(self.ah.get_summary()["wiped_jam_raid_id"], "47634346043")

        # 3a. 模拟正在河道抢本（页面在别人选人页）时，后台收菜结算了该场（含失败/超时结局）→ 静默计入今日次数且绝不打断主窗跳回河道
        self.sess.update_location(hash_str="#quest/supporter_raid/999001/301061/1/2/0/7")
        jumps_before_bg = len(self.jumps)
        self.ah.on_external_raid_finished("47634346043", stage="result")
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)
        self.assertEqual(self.ah.get_item_progress("305601")["status"], "done")
        self.assertEqual(self.ah.get_summary()["wiped_jam_quest_id"], "")
        self.assertEqual(len(self.jumps), jumps_before_bg)

        # 3b. 已结清后再次插播 → 正常顺延到第二本 305611；若 305611 团灭且后续回访时已被游戏重定向回 #quest/index（失败过期）→ 接受失败结局计入次数并回河道
        self.assertTrue(self.ah.trigger_from_river_jam(3, 10))
        self.assertEqual(self.ah.active_quest_id, "305611")
        self.sess.update_location(hash_str="#raid_multi/47634399999")
        self.ah.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/47634399999",
            "popupHeader": "コンティニュー",
            "popupBody": "エリクシールを使用して再戦しますか？",
        })
        self.assertFalse(self.ah.is_active)
        self.assertEqual(self.ah.get_summary()["wiped_jam_raid_id"], "47634399999")

        # 再次插播回访 47634399999，但该房已失败过期被 GBF 重定向到 #quest/index
        self.assertTrue(self.ah.trigger_from_river_jam(3, 10))
        self.assertEqual(self.ah.phase, "revisit")
        self.sess.update_location(hash_str="#quest/index")
        self.ah.on_page_info({"page": "other", "hash": "#quest/index", "popupHeader": "", "popupBody": ""})
        self.assertFalse(self.ah.is_active)
        self.assertEqual(self.ah.get_item_progress("305611")["done"], 1)
        self.assertEqual(self.ah.get_summary()["wiped_jam_quest_id"], "")
        self.assertEqual(self.sess.current_hash, "#quest/assist")
        self.assertTrue(self.sk.enabled)

    def test_superkey_request_backup_dismisses_cheer_blocks_continue_and_respects_cooldown(self) -> None:
        self.sk.dry_run = False
        clicks: list[tuple[float, float]] = []
        self.sk.move_smooth = lambda x, y, ms: None  # type: ignore[method-assign]
        self.sk.click = lambda x, y, hold_ms=0.0: clicks.append((x, y))  # type: ignore[method-assign]

        # 1. 存在大红续关弹窗（コンティニュー）时，严禁任何点击并直接返回 False
        self.sess.eval_json = lambda js, timeout=4.0: {  # type: ignore[method-assign]
            "hash": "#raid_multi/47634346043",
            "continuePopup": True,
            "cheerDismissBtn": None,
            "entryBtn": {"x": 20, "y": 500, "w": 80, "h": 30, "cls": "btn-assist"},
            "popup": None,
            "vw": 500,
            "vh": 750,
        }
        self.assertFalse(self.sk.request_backup(expected_raid_id="47634346043", dismiss_cheer_popup=True))
        self.assertEqual(len(clicks), 0)

        # 2. 存在「参戦メンバーの応援」弹窗时，先点取消关闭，再点 .btn-assist 并确认发送救援
        seq = iter([
            {
                "hash": "#raid_multi/47634346043",
                "continuePopup": False,
                "cheerDismissBtn": {"x": 120, "y": 420, "w": 100, "h": 36, "cls": "btn-usual-cancel"},
                "entryBtn": {"x": 20, "y": 500, "w": 80, "h": 30, "cls": "btn-assist"},
                "popup": None,
                "vw": 500,
                "vh": 750,
            },
            {
                "hash": "#raid_multi/47634346043",
                "continuePopup": False,
                "cheerDismissBtn": None,
                "entryBtn": {"x": 20, "y": 500, "w": 80, "h": 30, "cls": "btn-assist"},
                "popup": None,
                "vw": 500,
                "vh": 750,
            },
            {
                "hash": "#raid_multi/47634346043",
                "continuePopup": False,
                "cheerDismissBtn": None,
                "entryBtn": None,
                "popup": {
                    "header": "救援依頼",
                    "body": "参戦ID：ABCD1234",
                    "isDone": False,
                    "unavailable": False,
                    "confirmBtn": {"x": 300, "y": 500, "w": 120, "h": 40, "cls": "btn-usual-text"},
                    "closeBtn": None,
                    "btns": [],
                },
                "vw": 500,
                "vh": 750,
            },
            {
                "hash": "#raid_multi/47634346043",
                "continuePopup": False,
                "cheerDismissBtn": None,
                "entryBtn": None,
                "popup": {
                    "header": "救援依頼",
                    "body": "参戦ID：ABCD1234",
                    "isDone": False,
                    "unavailable": False,
                    "confirmBtn": {"x": 300, "y": 500, "w": 120, "h": 40, "cls": "btn-usual-text"},
                    "closeBtn": None,
                    "btns": [],
                },
                "vw": 500,
                "vh": 750,
            },
            {
                "hash": "#raid_multi/47634346043",
                "continuePopup": False,
                "cheerDismissBtn": None,
                "entryBtn": None,
                "popup": {
                    "header": "救援依頼",
                    "body": "救援依頼を送りました！",
                    "isDone": True,
                    "unavailable": False,
                    "confirmBtn": {"x": 200, "y": 420, "w": 100, "h": 36, "cls": "btn-usual-ok"},
                    "closeBtn": None,
                    "btns": [],
                },
                "vw": 500,
                "vh": 750,
            },
        ])
        self.sess.eval_json = lambda js, timeout=4.0: next(seq)  # type: ignore[method-assign]
        self.assertTrue(self.sk.request_backup(expected_raid_id="47634346043", dismiss_cheer_popup=True))
        # 4 次点击：关应援取消 → 点 .btn-assist → 点确认发送 → 点完成 OK
        self.assertEqual(len(clicks), 4)

        # 3. 救援弹窗提示冷却中（unavailable=True）→ 不误点确认并返回 False
        clicks.clear()
        self.sess.eval_json = lambda js, timeout=4.0: {  # type: ignore[method-assign]
            "hash": "#raid_multi/47634346043",
            "continuePopup": False,
            "cheerDismissBtn": None,
            "entryBtn": None,
            "popup": {
                "header": "救援依頼",
                "body": "あと5分間は救援依頼できません。",
                "isDone": False,
                "unavailable": True,
                "confirmBtn": None,
                "closeBtn": {"x": 200, "y": 420, "w": 100, "h": 36, "cls": "btn-usual-close"},
                "btns": [],
            },
            "vw": 500,
            "vh": 750,
        }
        self.assertFalse(self.sk.request_backup(expected_raid_id="47634346043", dismiss_cheer_popup=True))
        self.assertEqual(len(clicks), 0)

    def test_unlimited_mode_removes_cap_reorders_to_tail_and_never_auto_completes(self) -> None:
        """取消 20 次上限；开启无限的副本不限周回次数且默认排在队列末尾，新增有限副本自动排在无限项之前。"""
        import tkinter as tk
        from core.image_cache import ImageCache
        from ui.autohost_panel import AutoHostItemDialog, AutoHostPanel

        self.raid_db._merge_entry_unlocked(  # noqa: SLF001
            {"quest_id": "305621", "chapter_name": "セレスト・アーテルマグナHL", "scope": "multi", "category": "high"},
            source="game_api",
            priority=3,
        )
        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.raid_db.set_host_url("305611", "#quest/supporter/305611/1/0/526", source="game_verified", verified=True)
        self.raid_db.set_host_url("305621", "#quest/supporter/305621/1/0/527", source="game_verified", verified=True)

        self.ah.add_item("305601")
        self.ah.add_item("305611")

        # 1. 取消 20 次上限：设定 50 次正常持久化
        self.ah.update_item("305601", {"targetCount": 50})
        self.assertEqual(self.ah.get_item("305601")["targetCount"], 50)
        self.assertEqual(self.cfg.get("autohost_items")[0]["targetCount"], 50)

        # 2. 对首项开启无限：默认排到队尾 [305611, 305601(无限)]
        self.ah.update_item("305601", {"unlimited": True})
        self.assertEqual([x["questId"] for x in self.ah.get_items()], ["305611", "305601"])
        self.assertTrue(self.ah.get_item("305601")["unlimited"])

        # 3. 再新增有限副本 305621：自动插在无限项之前 [305611, 305621, 305601(无限)]
        self.ah.add_item("305621")
        self.assertEqual([x["questId"] for x in self.ah.get_items()], ["305611", "305621", "305601"])

        # 4. 无限副本连打多次永不因次数达标标为 done，且先打完前面的有限项才轮到队尾的无限项
        self.assertEqual(self.ah.next_eligible_item()["questId"], "305611")
        self.ah._record_completed_raid("305611", "910001", source="test")  # noqa: SLF001
        self.ah._record_completed_raid("305621", "910002", source="test")  # noqa: SLF001
        self.assertEqual(self.ah.next_eligible_item()["questId"], "305601")

        for idx in range(5):
            self.ah._record_completed_raid("305601", f"91010{idx}", source="test")  # noqa: SLF001
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 5)
        self.assertFalse(self.ah.is_item_completed_today(self.ah.get_item("305601")))
        self.assertTrue(self.ah.is_item_eligible(self.ah.get_item("305601")))

        # 5. 对已因目标次数标为 done 的 305611 开启无限：自动恢复 pending 并移至队尾 [305621, 305601(无限), 305611(无限)]
        self.ah.update_item("305611", {"unlimited": True})
        self.assertEqual([x["questId"] for x in self.ah.get_items()], ["305621", "305601", "305611"])
        self.assertEqual(self.ah.get_item_progress("305611")["status"], "pending")

        # 6. 关闭 305601 的无限并设目标 100 次：回到有限组末尾 [305621, 305601(100), 305611(无限)]
        self.ah.update_item("305601", {"unlimited": False, "targetCount": 100})
        self.assertEqual([x["questId"] for x in self.ah.get_items()], ["305621", "305601", "305611"])
        self.assertEqual(self.ah.get_item("305601")["targetCount"], 100)

        # 7. UI 弹窗与面板渲染验证：可输入 >20 数值、可勾选无限并展示 ∞
        img_cache = ImageCache(self.tmp_dir / "img_cache_unlim", self.log)
        root = tk.Tk()
        root.withdraw()
        try:
            panel = AutoHostPanel(root, self.ah, self.aj, self.raid_db, img_cache, self.cfg)
            panel.pack()
            root.update_idletasks()
            dlg = AutoHostItemDialog(panel, self.ah, self.raid_db, self.ah.get_item("305621"))
            root.update_idletasks()
            dlg._set_target(35)  # noqa: SLF001
            self.assertEqual(dlg._target_var.get(), "35")  # noqa: SLF001
            dlg._set_unlimited(True)  # noqa: SLF001
            dlg._save()  # noqa: SLF001
            self.assertTrue(self.ah.get_item("305621")["unlimited"])
            self.assertEqual([x["questId"] for x in self.ah.get_items()][-1], "305621")
        finally:
            img_cache.stop()
            root.destroy()

    def test_trial_raid_not_counted_as_manual_autohost(self) -> None:
        """浏览过自发选召页后进入试炼房战斗，AutoHost 绝不把试炼战斗误计为手动自发完成。"""
        self.raid_db._merge_entry_unlocked(  # noqa: SLF001
            {"quest_id": "303281", "chapter_name": "ダーク・ラプチャー(HARD)", "scope": "multi", "category": "high"},
            source="game_api",
            priority=3,
        )
        self.ah.add_item("303281")

        # 先看过正常选召页，再转到共斗大厅建试炼房并进战
        self.sess.update_location(hash_str="#quest/supporter/303281/1/0/537")
        self.sess.update_location(hash_str="#coopraid")
        self.sess.update_location(hash_str="#lobby/room/entry")
        self.net.notify_popup("#lobby/room/entry", "トライアルモード", "トライアルモードでルームを作成します。 よろしいですか？")
        self.sess.update_location(hash_str="#lobby/room/63113106")
        self.sess.update_location(hash_str="#raid_multi/47634254323")
        self.assertTrue(self.net.is_trial_raid("47634254323"))

        self.ah._on_battle_start(BattleStartEvent(  # noqa: SLF001
            url="", raid_id="47634254323", quest_id="303281", boss_name="Lv250 ルシファー", boss_img_id="9101323", raw={},
        ))
        self.ah._on_result_index_200("/resultmulti/content/index/47634254323")  # noqa: SLF001
        self.ah.on_external_raid_finished("47634254323", stage="result")
        self.assertEqual(self.ah.get_item_progress("303281")["done"], 0)

    def test_unlimited_jam_tracks_active_assist_set_ignores_predead_and_returns_on_first_real_slot(self) -> None:
        """精确验证 5 只参战（2 只堵车前已死 + 3 只占坑）场景：
        1) 堵车瞬间快照 5 场并唤醒收菜；
        2) 收菜先清掉 2 只旧未领取，剩余 3 场未释放真坑位 → 无限自发原地连打不白跑回河道；
        3) 任意 1 只真占坑副本死亡（剩余降至 2/3 且未领取 < 5）→ 当前无限自发一结算立刻回河道恢复倒计时；
        4) 未领取达 5/5 时继续等待；触达保底连打上限时必回河道校准。
        """
        from modules.autocollect import AutoCollectModule

        self.raid_db.set_host_url("305601", "#quest/supporter/305601/1/0/525", source="game_verified", verified=True)
        self.ah.add_item("305601", unlimited=True)
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)
        self.cfg.set("ah_jam_window_min", 10, persist=False)
        self.cfg.set("ah_jam_threshold", 1, persist=False)

        wake_reasons: list[str] = []
        unclaimed_state = {"count": 0}
        self.aj.set_autocollect_wake_hook(lambda r="": wake_reasons.append(r))
        self.ah.set_river_slot_hooks(
            check_river_slot_freed=lambda: self.aj.is_jam_slot_freed(unclaimed_count=unclaimed_state["count"]),
            wake_autocollect=lambda r="": wake_reasons.append(r),
        )

        # 1. 模拟通过河道连续进战 5 只大巴（50001..50005），收菜暂未刷新
        for rid in ("50001", "50002", "50003", "50004", "50005"):
            self.sess.update_location(hash_str=f"#quest/supporter_raid/{rid}/301061/1/2/0/7")
            self.aj._on_battle_start(BattleStartEvent(  # noqa: SLF001
                url="", raid_id=rid, quest_id="301061", boss_name="Lv150 プロトバハムート", boss_img_id="", raw={},
            ))
        self.assertEqual(self.aj.get_active_assist_count(), 5)

        # 2. 抢第 6 只弹堵车窗 → 快照 5 场、立即唤醒收菜、启动无限自发插播
        self.sk.start("attack")
        self.sk.set_timer(30)
        jam_url = "https://game.granbluefantasy.jp/#quest/supporter_raid/50006/301061/1/2/0/7"
        self.sess.update_location(url=jam_url)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter_raid/50006/301061/1/2/0/7",
            "href": jam_url,
            "popupHeader": "マルチバトル",
            "popupBody": "救援できるマルチバトルは最大3つまでです。",
        })
        self.assertTrue(self.ah.is_active)
        self.assertEqual(self.ah.run_mode, "jam")
        self.assertTrue(self.ah.is_waiting_river_slot)
        self.assertGreaterEqual(len(wake_reasons), 1)

        # 3. 后台收菜刷出堵车前早已死掉的 50001、50002 并结算 → 快照仍剩 3 场（真占坑全满）
        self.aj.on_external_raid_finished("50001", stage="unclaimed")
        self.aj.on_external_raid_finished("50002", stage="unclaimed")
        self.aj.on_external_raid_finished("50001", stage="result")
        self.aj.on_external_raid_finished("50002", stage="result")
        freed, _ = self.aj.is_jam_slot_freed(unclaimed_count=0)
        self.assertFalse(freed)

        # 无限自发第 1 场打完结算 → 河道仍无真空位 → 不回河道，留在 jam 模式原地连打第 2 场
        self.sess.update_location(hash_str="#raid_multi/990001")
        self.ah.on_external_raid_finished("990001", stage="result")
        time.sleep(0.2)
        self.assertTrue(self.ah.is_active)
        self.assertEqual(self.ah.run_mode, "jam")
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 1)
        self.assertFalse(self.jumps[-1].endswith("/#quest/assist"))

        # 4. 第 3 只（真占坑 50003）死亡进入未领取：若此时未领取满 5/5 仍暂不放行；降到 < 5 立即放行
        self.aj.on_external_raid_finished("50003", stage="unclaimed")
        self.assertFalse(self.aj.is_jam_slot_freed(unclaimed_count=5)[0])
        self.assertTrue(self.aj.is_jam_slot_freed(unclaimed_count=1)[0])

        # 无限自发第 2 场打完结算 → 已释放≥1个真坑位 → 立即回河道并恢复 SuperKey 与倒计时
        unclaimed_state["count"] = 1
        self.sess.update_location(hash_str="#raid_multi/990002")
        self.ah.on_external_raid_finished("990002", stage="result")
        self.assertFalse(self.ah.is_active)
        self.assertEqual(self.ah.get_item_progress("305601")["done"], 2)
        self.assertTrue(self.jumps[-1].endswith("/#quest/assist"))
        self.assertEqual(self.sk.mode, "attack")
        rem, paused = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem)
        self.assertFalse(paused)

        # 5. 验证保底连打上限（未见新空位时连打 JAM_UNLIMITED_MAX_RUNS 场必回河道校准）
        self.ah.JAM_UNLIMITED_MAX_RUNS = 2
        self.ah.set_river_slot_hooks(check_river_slot_freed=lambda: (False, "模拟始终满坑"))
        self.assertTrue(self.ah.trigger_from_river_jam(2, 10))
        self.sess.update_location(hash_str="#raid_multi/990011")
        self.ah.on_external_raid_finished("990011", stage="result")
        time.sleep(0.2)
        self.assertTrue(self.ah.is_active)  # 第 1 场未达保底上限，继续连打
        self.sess.update_location(hash_str="#raid_multi/990012")
        self.ah.on_external_raid_finished("990012", stage="result")
        self.assertFalse(self.ah.is_active)  # 第 2 场触发保底回探，回河道
        self.assertTrue(self.jumps[-1].endswith("/#quest/assist"))

        # 6. 验证 AutoCollect 加速轮询与立即唤醒防频刷
        ac = AutoCollectModule(self.sess, self.cfg, self.log, self.captcha)
        ac.set_fast_poll_checker(lambda: True)
        fast_delay = ac._rand_refresh_delay_s()  # noqa: SLF001
        self.assertGreaterEqual(fast_delay, ac.FAST_POLL_MIN_S)
        self.assertLessEqual(fast_delay, ac.FAST_POLL_MAX_S)
        ac.session._client = MagicMock(alive=True)  # type: ignore[attr-defined]  # noqa: SLF001
        self.cfg.set("autocollect_enabled", True, persist=False)
        ac._next_refresh_at = time.monotonic() + 20.0  # noqa: SLF001
        ac.request_immediate_refresh("unit_test")
        self.assertEqual(ac._next_refresh_at, 0.0)  # noqa: SLF001

    def test_main_result_clears_active_assist_reconciles_ghosts_and_guards_reload(self) -> None:
        """回归测试：主窗直达 #result_multi 移出活跃池、空未领取自愈超限幽灵、以及收菜防打断刷新节拍。"""
        from modules.autocollect import AutoCollectModule

        self.cfg.set("autojoin_enabled", True, persist=False)

        # 1. 主窗从选人页进战后直接落入 #result_multi/<id>（及 /empty/<id>），必须准确移出活跃参战池
        for rid, res_hash in (
            ("47650987365", "#result_multi/47650987365"),
            ("47650987366", "#result_multi/empty/47650987366"),
        ):
            self.sess.update_location(hash_str=f"#quest/supporter_raid/{rid}/305751/1/1/0/7")
            self.aj._on_battle_start(BattleStartEvent(  # noqa: SLF001
                url="", raid_id=rid, quest_id="305751", boss_name="Lv200 ナロフィルミダス", boss_img_id="", raw={},
            ))
            self.assertEqual(self.aj.get_active_assist_count(), 1)
            self.sess.update_location(hash_str=res_hash)
            self.assertEqual(self.aj.get_active_assist_count(), 0)

        # 翻看历史详情页 #result_multi/detail/<id> 不得误判为新结算
        self.assertEqual(self.aj.extract_result_raid_id("#result_multi/detail/47650987367"), "")

        # 2. 若因手机端手动结算等外部操作残留了第 4 条旧记录，收菜确认空列表后应自愈裁剪至 3/3，
        #    随后任一真占坑场次死掉即立刻释放空位
        for rid in ("60001", "60002", "60003", "60004"):
            self.sess.update_location(hash_str=f"#quest/supporter_raid/{rid}/305751/1/1/0/7")
            self.aj._on_battle_start(BattleStartEvent(  # noqa: SLF001
                url="", raid_id=rid, quest_id="305751", boss_name="Lv200 パパルクルヴァ", boss_img_id="", raw={},
            ))
            time.sleep(0.005)
        self.assertEqual(self.aj.get_active_assist_count(), 4)
        self.aj.begin_jam_slot_watch()
        self.assertEqual(self.aj.reconcile_empty_unclaimed(), 1)
        self.assertEqual(self.aj.get_active_assist_count(), 3)
        # 仍为 3/3 满坑，不提前误放行
        self.assertFalse(self.aj.is_jam_slot_freed(unclaimed_count=0)[0])
        # 任意 1 场真占坑死亡 → 立刻降到 2/3 放行回河道
        self.aj.on_external_raid_finished("60004", stage="unclaimed")
        freed, note = self.aj.is_jam_slot_freed(unclaimed_count=1)
        self.assertTrue(freed)
        self.assertIn("2/3", note)

        # 3. AutoCollect 刚执行过 Page.reload 不足 MIN_RELOAD_INTERVAL_S 时，外部唤醒不得强置 0.0 打断当前渲染
        ac = AutoCollectModule(self.sess, self.cfg, self.log, self.captcha)
        ac.session._client = MagicMock(alive=True)  # type: ignore[attr-defined]  # noqa: SLF001
        self.cfg.set("autocollect_enabled", True, persist=False)
        now = time.monotonic()
        ac._last_reload_at = now - 1.0  # noqa: SLF001
        ac._next_refresh_at = now + 15.0  # noqa: SLF001
        ac.request_immediate_refresh("fast_star_run")
        self.assertGreater(ac._next_refresh_at, now)  # noqa: SLF001
        self.assertAlmostEqual(
            ac._next_refresh_at,  # noqa: SLF001
            ac._last_reload_at + ac.MIN_RELOAD_INTERVAL_S,  # noqa: SLF001
            places=2,
        )

    def test_autohost_delegates_execution_to_loop_module_and_recovers_from_wait_popup(self) -> None:
        """端到端测试：自动自发委托周回助手执行（直前弹窗F5恢复、A出去刷新、河道满坑周回、空位直返河道、零污染用户周回配置）。"""
        from core.navigator import Navigator
        from modules.loop import LoopModule

        # 预设用户自己的手动周回锁定（委托运行全程绝不可覆盖或改写）
        user_saved_url = "https://game.granbluefantasy.jp/#quest/supporter/903871/3"
        self.cfg.set("loop_target_url", user_saved_url, persist=False)
        self.cfg.set("loop_enabled", False, persist=False)
        self.cfg.set("jump_delay_min", 10, persist=False)
        self.cfg.set("jump_delay_max", 20, persist=False)
        self.cfg.set("after_result_min", 10, persist=False)
        self.cfg.set("after_result_max", 20, persist=False)
        self.cfg.set("attack_win_wait_min", 50, persist=False)
        self.cfg.set("attack_win_wait_max", 60, persist=False)
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)
        self.cfg.set("ah_jam_window_min", 10, persist=False)
        self.cfg.set("ah_jam_threshold", 1, persist=False)

        nav_events: list[tuple[str, str]] = []
        fake_client = MagicMock()
        fake_client.alive = True

        def fake_cdp_call(method: str, params: dict | None = None, timeout: float = 8.0):
            if method == "Page.navigate":
                u = str((params or {}).get("url") or "")
                nav_events.append(("navigate", u))
                self.sess.update_location(url=u)
                return {}
            if method == "Page.reload":
                nav_events.append(("reload", self.sess.current_hash))
                return {}
            return {}

        fake_client.call.side_effect = fake_cdp_call
        self.sess.ensure_connected = lambda: fake_client  # type: ignore[method-assign]
        self.sess.fetch_hash = lambda timeout=2.5: self.sess.current_hash  # type: ignore[method-assign]

        real_nav = Navigator(self.sess, self.cfg, self.log, network=self.net, is_blocked=lambda: False)
        loop_mod = LoopModule(self.sess, self.net, real_nav, self.cfg, self.log, self.captcha)

        ah_del = AutoHostModule(
            self.tmp_dir / "autohost_del.json",
            self.sess,
            self.net,
            real_nav,
            self.cfg,
            self.log,
            self.captcha,
            self.sk,
            self.tracker,
            self.raid_db,
            is_loop_locked=lambda: loop_mod.is_locked_active,
            loop=loop_mod,
        )
        ok_add, msg_add, _qid = ah_del.add_item_by_url(
            "#quest/supporter/800011/22",
            name="キャンペーン限定クエスト",
            unlimited=True,
            sk_mode="attack",
        )
        self.assertTrue(ok_add, msg_add)
        self.aj.set_autohost_hooks(
            is_autohost_active=lambda: ah_del.is_holding_battle(self.sess.current_hash),
            on_jam_trigger=ah_del.trigger_from_river_jam,
        )
        ah_del.set_river_slot_hooks(
            check_river_slot_freed=lambda: self.aj.is_jam_slot_freed(unclaimed_count=0),
        )

        # 1. 模拟 3 场真实河道参战并触发堵车插播星本
        for rid in ("70001", "70002", "70003"):
            self.sess.update_location(hash_str=f"#quest/supporter_raid/{rid}/305721/1/1/0/7")
            self.aj._on_battle_start(BattleStartEvent(  # noqa: SLF001
                url="", raid_id=rid, quest_id="305721", boss_name="Lv200 ニフイヴィンテ", boss_img_id="", raw={},
            ))
        self.sk.start("full")
        self.sk.set_timer(30)
        jam_url = "https://game.granbluefantasy.jp/#quest/supporter_raid/70004/305721/1/1/0/7"
        self.sess.update_location(url=jam_url)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter_raid/70004/305721/1/1/0/7",
            "href": jam_url,
            "popupHeader": "マルチバトル",
            "popupBody": "救援できるマルチバトルは最大3つまでです。",
        })
        self.assertTrue(ah_del.is_active)
        self.assertTrue(loop_mod.is_delegated)
        self.assertEqual(loop_mod.delegate_owner, "AutoHost")
        self.assertEqual(loop_mod.effective_target_url, "https://game.granbluefantasy.jp/#quest/supporter/800011/22")
        # 用户自己的周回配置丝毫未被改动
        self.assertEqual(self.cfg.get("loop_target_url"), user_saved_url)
        self.assertFalse(self.cfg.get("loop_enabled"))

        # 2. 进入星本战斗 #raid/21090001，模拟手机操作导致电脑弹出「ターン処理待機」→ LoopModule 立即 F5 重试
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid/21090001")
        nav_events.clear()
        wait_info = {
            "page": "raid",
            "hash": "#raid/21090001",
            "href": "https://game.granbluefantasy.jp/#raid/21090001",
            "popupHeader": "ターン処理待機",
            "popupBody": "直前のターンを処理中です",
            "attackDispatched": False,
        }
        loop_mod.on_page_info(wait_info)
        ah_del.on_page_info(wait_info)
        self.assertTrue(any(ev[0] == "reload" for ev in nav_events), f"应由周回助手 F5 恢复直前弹窗: {nav_events}")

        # 3. 模拟 A 出去未胜 → LoopModule 在 attack_win_wait 后自动 F5 跳过动画
        nav_events.clear()
        real_nav.cancel_pending()
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid/21090001")
        loop_mod._acted = False  # noqa: SLF001
        loop_mod.on_page_info({
            "page": "raid",
            "hash": "#raid/21090001",
            "href": "https://game.granbluefantasy.jp/#raid/21090001",
            "popupHeader": "",
            "popupBody": "",
            "attackDispatched": True,
        })
        time.sleep(0.18)
        self.assertTrue(any(ev[0] == "reload" for ev in nav_events), f"A 出去未胜应由周回助手 F5 跳动画: {nav_events}")

        # 4. 模拟第 1 场星本 WIN（河道仍 3/3 满坑）→ LoopModule 走结算 200 → Step#2 直接续打下一场星本
        nav_events.clear()
        real_nav.cancel_pending()
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid/21090001")
        loop_mod._acted = False  # noqa: SLF001
        loop_mod._reloaded_for_turn = False  # noqa: SLF001
        win1 = BattleActionEvent(
            kind="attack",
            url="",
            raid_id="21090001",
            has_win=True,
            is_last_raid=True,
            scenario=[{"cmd": "win"}],
            raw={},
        )
        loop_mod._on_battle_action(win1)  # noqa: SLF001
        ah_del._on_battle_action(win1)  # noqa: SLF001
        time.sleep(0.08)
        real_nav._on_result_index_200("/result/content/index/21090001")  # noqa: SLF001
        time.sleep(0.12)
        self.assertEqual(ah_del.get_item_progress("800011")["done"], 1)
        self.assertTrue(ah_del.is_active)
        self.assertTrue(loop_mod.is_delegated)
        self.assertEqual(nav_events[-1], ("navigate", "https://game.granbluefantasy.jp/#quest/supporter/800011/22"))

        # 5. 第 2 场星本战斗期间，后台收菜扫出 70001（河道 3/3 → 2/3）→ 第 2 场 WIN 结算后 Step#2 直返 #quest/assist
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid/21090002")
        self.aj.on_external_raid_finished("70001", stage="unclaimed")
        nav_events.clear()
        win2 = BattleActionEvent(
            kind="attack",
            url="",
            raid_id="21090002",
            has_win=True,
            is_last_raid=True,
            scenario=[{"cmd": "win"}],
            raw={},
        )
        loop_mod._on_battle_action(win2)  # noqa: SLF001
        ah_del._on_battle_action(win2)  # noqa: SLF001
        time.sleep(0.08)
        real_nav._on_result_index_200("/result/content/index/21090002")  # noqa: SLF001
        time.sleep(0.12)
        self.assertEqual(ah_del.get_item_progress("800011")["done"], 2)
        self.assertFalse(ah_del.is_active)
        self.assertFalse(loop_mod.is_delegated)
        self.assertEqual(nav_events[-1], ("navigate", "https://game.granbluefantasy.jp/#quest/assist"))
        self.assertEqual(self.sk.mode, "full")
        rem, paused = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem)
        self.assertFalse(paused)
        # 用户自己的周回锁定配置依然完整保留
        self.assertEqual(self.cfg.get("loop_target_url"), user_saved_url)
        self.assertFalse(self.cfg.get("loop_enabled"))

    def test_autohost_panel_inplace_updates_and_boss_img_stability(self) -> None:
        """大巴等多阶段 Boss 的 boss_img_id 变动、完成次数变化与插播高亮切换不得重建清单行控件。"""
        import tkinter as tk
        from core.image_cache import ImageCache
        from ui.autohost_panel import AutoHostPanel

        # 1. RaidCatalog 不再因多阶段 boss_img_id 覆写已有 boss_img_id
        self.raid_db._entries["301061"] = RaidEntry(  # noqa: SLF001
            quest_id="301061",
            chapter_name="邂逅、黒銀の翼ＨＬ",
            quest_thumb="301061",
            boss_img_id="7300253",
            scope="multi",
            category="high",
            host_url="#quest/supporter/301061/1/0/59",
            host_url_source="game_verified",
            host_url_verified=True,
        )
        ver_before = self.raid_db.version
        self.raid_db.on_battle_start(
            BattleStartEvent(
                url="",
                raid_id="555100",
                quest_id="301061",
                boss_name="Lv150 プロトバハムート",
                boss_img_id="7300263",
                raw={},
                turn=1,
            )
        )
        # 已有 boss_img_id 保持不变（不因阶段换图反复覆写）
        self.assertEqual(self.raid_db.get("301061").boss_img_id, "7300253")  # type: ignore[union-attr]
        # 再次以相同 boss 名但新阶段 boss_img_id 进入也不再触发版本号递增
        ver_after_first = self.raid_db.version
        self.raid_db.on_battle_start(
            BattleStartEvent(
                url="",
                raid_id="555101",
                quest_id="301061",
                boss_name="Lv150 プロトバハムート",
                boss_img_id="7300273",
                raw={},
                turn=1,
            )
        )
        self.assertEqual(self.raid_db.version, ver_after_first)
        self.assertGreaterEqual(ver_after_first, ver_before)

        # 2. AutoJoin._on_request_sent 正确解析 JSON 不报 NameError
        self.aj._on_request_sent(  # noqa: SLF001
            "https://game.granbluefantasy.jp/quest/raid_deck_data_create",
            "/quest/raid_deck_data_create",
            '{"raid_id": "47644999999"}',
        )
        self.assertIn("47644999999", self.aj._pending_assist_join_ids)  # noqa: SLF001

        # 3. AutoHostPanel 原地更新校验
        import gc

        self.ah.add_item("301061", name="邂逅、黒銀の翼ＨＬ")
        self.ah.update_item("301061", {"targetCount": 3})
        self.ah.add_item("305601", name="305601 测试本")
        self.ah.update_item("305601", {"targetCount": 1, "unlimited": True})
        root = tk.Tk()
        root.withdraw()
        panel = None
        img_cache = ImageCache(self.tmp_dir / "img_cache")
        try:
            panel = AutoHostPanel(root, self.ah, self.aj, self.raid_db, img_cache, self.cfg)
            panel.pack(fill="both", expand=True)
            root.update_idletasks()

            row_301061 = panel._row_refs["301061"]["row"]  # noqa: SLF001
            row_305601 = panel._row_refs["305601"]["row"]  # noqa: SLF001
            prog_lbl = panel._row_refs["301061"]["prog_badge"]  # noqa: SLF001
            self.assertIn("0/3次", prog_lbl.cget("text"))

            # 即使外部强行改掉 boss_img_id，因为已有 quest_thumb，也不应触发重建
            self.raid_db.get("301061").boss_img_id = "7300293"  # type: ignore[union-attr]
            panel.refresh()
            self.assertIs(panel._row_refs["301061"]["row"], row_301061)  # noqa: SLF001

            # 完成次数变更 → 仅原地更新徽章，不销毁行控件
            self.ah.adjust_done_count("301061", 1)
            panel.refresh()
            self.assertIs(panel._row_refs["301061"]["row"], row_301061)  # noqa: SLF001
            self.assertIs(panel._row_refs["305601"]["row"], row_305601)  # noqa: SLF001
            self.assertIn("1/3次", prog_lbl.cget("text"))

            # 执行中高亮切换 → 仅原地改背景/边框，不销毁行控件
            self.ah.run_mode = "jam"
            self.ah.phase = "battling"
            self.ah.active_quest_id = "301061"
            panel.refresh()
            self.assertIs(panel._row_refs["301061"]["row"], row_301061)  # noqa: SLF001
            self.assertIn("执行中", prog_lbl.cget("text"))

            self.ah.run_mode = ""
            self.ah.phase = "idle"
            self.ah.active_quest_id = ""
            panel.refresh()
            self.assertIs(panel._row_refs["301061"]["row"], row_301061)  # noqa: SLF001
            self.assertIn("待执行", prog_lbl.cget("text"))
        finally:
            img_cache.stop()
            panel = None
            row_301061 = None
            row_305601 = None
            prog_lbl = None
            root.destroy()
            gc.collect()

    def test_cdp_restart_command_and_hub_restart_flag(self) -> None:
        """验证重启命令参数构造、spawn_restart_process 调用与 HubApp.restart() 状态流转。"""
        import gc
        from unittest.mock import patch
        import main as app_main
        from core.engine import UnifiedEngine
        from ui.hub_window import HubApp

        cmd = app_main.build_restart_command(
            Path(self.tmp_dir),
            ["--debug", "--wait-restart", "--config", "custom.json"],
            executable="C:/Python/pythonw.exe",
        )
        self.assertEqual(
            cmd,
            [
                "C:/Python/pythonw.exe",
                str(Path(self.tmp_dir) / "main.py"),
                "--debug",
                "--config",
                "custom.json",
                "--wait-restart",
            ],
        )

        with patch.object(app_main.subprocess, "Popen") as mock_popen:
            ok = app_main.spawn_restart_process(
                Path(self.tmp_dir),
                ["--debug"],
                executable="C:/Python/pythonw.exe",
            )
            self.assertTrue(ok)
            mock_popen.assert_called_once()
            popen_args, popen_kwargs = mock_popen.call_args
            self.assertEqual(popen_args[0][0], "C:/Python/pythonw.exe")
            self.assertIn("--wait-restart", popen_args[0])
            self.assertEqual(popen_kwargs["cwd"], str(self.tmp_dir))

        engine = UnifiedEngine(self.cfg, self.log)
        app = HubApp(
            engine,
            self.cfg,
            self.log,
            base_dir=APP_ROOT,
            enable_tray=False,
            enable_hotkeys=False,
            start_engine=False,
        )
        root = app.root
        try:
            self.assertFalse(app.restart_requested)
            self.assertTrue(hasattr(app, "restart_btn"))
            with patch.object(app.root, "after"):
                app.restart()
            self.assertTrue(app.restart_requested)
            self.assertFalse(app._running)  # noqa: SLF001
        finally:
            try:
                engine.stop()
            except Exception:  # noqa: BLE001
                pass
            app = None
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass
            root = None
            gc.collect()

    def test_extra_quest_routing_no_event_bleed_and_migration(self) -> None:
        """验证离开活动页清空上下文、#quest/extra 自动归入「Extra / 特殊本」及旧数据 800011 一次性迁移。"""
        import json as _json

        # 1. 先进入神灭战，再切去 #quest/extra 后点进特殊星本 800011/22 → 不得串台进神灭战，应归入 extra 扁平合集
        self.raid_db.on_hash_changed("", "#event/godslayer")
        self.raid_db.on_hash_changed("#event/godslayer", "#quest/extra")
        self.raid_db.on_hash_changed("#quest/extra", "#quest/supporter/800011/22")
        e800 = self.raid_db.get("800011")
        self.assertIsNotNone(e800)
        assert e800 is not None
        self.assertEqual(e800.scope, "event")
        self.assertEqual(e800.collection_id, "extra")
        self.assertEqual(e800.edition_id, "")
        self.assertEqual(e800.host_url, "#quest/supporter/800011/22")
        self.assertTrue(e800.host_url_verified)

        # 2. 从活动页回 #mypage 再进入普通选召页 → 也不得串台进神灭战
        self.raid_db.on_hash_changed("", "#event/godslayer")
        self.raid_db.on_hash_changed("#event/godslayer", "#mypage")
        self.raid_db.on_hash_changed("#mypage", "#quest/supporter/777001/1")
        e777 = self.raid_db.get("777001")
        self.assertIsNotNone(e777)
        assert e777 is not None
        self.assertNotEqual(e777.collection_id, "terra")
        self.assertEqual(e777.scope, "unclassified")

        # 3. 模拟旧版 raid_catalog.json（无 extra 合集、800011 误归神灭战）加载时自动补齐并修正，且用户删除后不复活
        mig_path = self.tmp_dir / "mig_catalog.json"
        mig_path.write_text(
            _json.dumps(
                {
                    "version": 2,
                    "groups": [],
                    "collections": [
                        {
                            "collection_id": "terra",
                            "name": "神灭战",
                            "mode": "editions",
                            "hash_prefixes": ["godslayer", "terra"],
                            "order": 40,
                        }
                    ],
                    "editions": [
                        {
                            "edition_id": "godslayer1",
                            "collection_id": "terra",
                            "edition_no": 1,
                            "title": "神灭战 #1",
                        }
                    ],
                    "raids": [
                        {
                            "quest_id": "800011",
                            "chapter_name": "キャンペーン限定クエスト",
                            "scope": "event",
                            "category": "event",
                            "collection_id": "terra",
                            "edition_id": "godslayer1",
                            "host_url": "#quest/supporter/800011/22",
                            "host_url_source": "game_verified",
                            "host_url_verified": True,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        db2 = RaidCatalog(mig_path, logger=self.log)
        self.assertIn("extra", {c.collection_id for c in db2.all_collections()})
        m800 = db2.get("800011")
        self.assertIsNotNone(m800)
        assert m800 is not None
        self.assertEqual(m800.collection_id, "extra")
        self.assertEqual(m800.edition_id, "")

        # 用户显式删除 extra 合集后，再次重载不应强制复活
        db2.delete_collection("extra")
        db3 = RaidCatalog(mig_path, logger=self.log)
        self.assertNotIn("extra", {c.collection_id for c in db3.all_collections()})

    def test_autohost_add_item_by_url_and_dialog(self) -> None:
        """验证通过完整 URL 直接添加未收录的特殊星本到自动自发（含弹窗与清单展示）。"""
        import gc
        import tkinter as tk
        from core.image_cache import ImageCache
        from ui.autohost_panel import AutoHostAddUrlDialog, AutoHostPanel

        # 拒绝救援链接与无效文本
        ok_bad, _, q_bad = self.ah.add_item_by_url("https://game.granbluefantasy.jp/#quest/supporter_raid/12345/301061/1")
        self.assertFalse(ok_bad)
        self.assertEqual(q_bad, "")

        # 粘贴完整 URL 直接添加未收录的特殊星本（含自定义名 + 无限开关）
        ok, msg, qid = self.ah.add_item_by_url(
            "https://game.granbluefantasy.jp/#quest/supporter/800011/22",
            name="特殊星本",
            target_count=1,
            unlimited=True,
            sk_mode="attack",
        )
        self.assertTrue(ok, msg)
        self.assertEqual(qid, "800011")
        it = self.ah.get_item("800011")
        self.assertIsNotNone(it)
        assert it is not None
        self.assertTrue(it["unlimited"])
        self.assertEqual(it["skMode"], "attack")
        self.assertEqual(it["hostUrl"], "#quest/supporter/800011/22")
        self.assertTrue(self.ah.is_item_eligible(it))

        # 副本库同步建档、标记已验证并自动归入「Extra / 特殊本」
        ent = self.raid_db.get("800011")
        self.assertIsNotNone(ent)
        assert ent is not None
        self.assertEqual(ent.collection_id, "extra")
        self.assertTrue(ent.host_url_verified)

        # UI 校验：自定义名称不被空的 raid_db.display_title("副本 #800011") 盖掉；弹窗可提交新链接
        root = tk.Tk()
        root.withdraw()
        panel = None
        dlg = None
        img_cache = ImageCache(self.tmp_dir / "img_cache_url")
        try:
            panel = AutoHostPanel(root, self.ah, self.aj, self.raid_db, img_cache, self.cfg)
            panel.pack(fill="both", expand=True)
            root.update_idletasks()
            self.assertEqual(panel._row_refs["800011"]["title_lbl"].cget("text"), "特殊星本")  # noqa: SLF001

            added_events: list[tuple[str, str]] = []
            dlg = AutoHostAddUrlDialog(
                panel,
                self.ah,
                self.raid_db,
                on_added=lambda q, m: added_events.append((q, m)),
            )
            dlg._url_var.set("https://game.granbluefantasy.jp/#quest/supporter/800021/5")  # noqa: SLF001
            dlg._name_var.set("自定义Extra本")  # noqa: SLF001
            dlg._target_var.set("5")  # noqa: SLF001
            dlg._submit()  # noqa: SLF001
            self.assertEqual(len(added_events), 1)
            self.assertEqual(added_events[0][0], "800021")
            it2 = self.ah.get_item("800021")
            self.assertIsNotNone(it2)
            assert it2 is not None
            self.assertEqual(it2["targetCount"], 5)
            self.assertEqual(it2["hostUrl"], "#quest/supporter/800021/5")
        finally:
            img_cache.stop()
            dlg = None
            panel = None
            root.destroy()
            gc.collect()


if __name__ == "__main__":
    unittest.main(verbosity=2)
