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
from core.raid_db import RaidCatalog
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
        self._tmp = tempfile.TemporaryDirectory()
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

        # 2. 手动队列模式真实团灭（cmd='lose'）→ 暂停并停 SuperKey，同时阻止 AutoJoin 抢占本场战斗
        self.ah._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=False, is_last_raid=False,
            scenario=[{"cmd": "lose"}], raw={}, raid_id="47630750761", has_lose=True,
        ))
        self.assertTrue(self.ah.is_paused)
        self.assertFalse(self.sk.enabled)
        self.assertTrue(self.ah.is_holding_battle("#raid_multi/47630750761"))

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

        # 1. 放弃插播回河道
        self.sk.start("full")
        self.sk.set_timer(30)
        self.assertTrue(self.ah.trigger_from_river_jam(3, 10))
        self.ah._pause_and_notify("手动测试暂停")  # noqa: SLF001
        ok, _ = self.ah.abort_paused_to_river()
        self.assertTrue(ok)
        self.assertFalse(self.ah.is_paused)
        self.assertEqual(self.sess.current_hash, "#quest/assist")
        rem, paused = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem)
        self.assertFalse(paused)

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
