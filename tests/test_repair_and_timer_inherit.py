"""专项回归测试：
1. 自动自发 UI 精简（移除游戏日次要文案）+ 时长继承开关；
2. 自动自发「时长继承」（堵车插播与手动自发不冻结 SuperKey 倒计时；到点本场收尾全停/未进战立刻全停）；
3. 河道修车模式与堵车自动自发严格互斥；
4. 河道修车全链路（缓冲等待、缓冲期腾位直返、切最早在途本、FA 维持与无 FA 自动回落点攻击、屏蔽定制撤退/Q召/技刷并保留速刷 F5、Boss 死回河道、团灭跳过切下一本、3 本全灭回落普通堵车等待、后台收菜腾位提前中止修车）；
5. 后台自动收菜 `listReady` 防未加载完误判空列表清理活跃记录。
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.image_cache import ImageCache
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import BattleActionEvent, BattleStartEvent, NetworkBus
from core.raid_db import RaidCatalog
from core.session import GbfSession
from modules.autocollect import AutoCollectModule
from modules.autohost import AutoHostModule
from modules.autojoin import AutoJoinModule
from modules.loop import LoopModule
from modules.skill_refresh import SkillRefreshModule
from modules.superkey import SuperKeyModule
from ui.autohost_panel import AutoHostPanel


class _FakeCdp:
    def __init__(self) -> None:
        self.alive = True
        self.calls: list[tuple[str, dict]] = []
        self.sends: list[tuple[str, dict]] = []
        self.eval_payload: dict = {}

    def call(self, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
        self.calls.append((method, dict(params or {})))
        if method == "Runtime.evaluate":
            return {"result": {"value": json.dumps(self.eval_payload)}}
        return {}

    def send(self, method: str, params: dict | None = None) -> int:
        self.sends.append((method, dict(params or {})))
        return len(self.sends)

    def evaluate(self, expr: str, timeout: float = 5.0):
        self.calls.append(("Runtime.evaluate", {"expr": expr[:32]}))
        return json.dumps(self.eval_payload)

    def close(self) -> None:
        self.alive = False


class TestRepairAndTimerInherit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.cfg = ConfigStore(self.tmp_dir / "config.json")
        self.log = LogBus(console=False)
        self.fake = _FakeCdp()
        self.sess = GbfSession(self.cfg, self.log)
        self.sess._client = self.fake  # type: ignore[attr-defined]  # noqa: SLF001
        self.sess.update_location(url="https://game.granbluefantasy.jp/#quest/assist")

        self.net = NetworkBus(self.sess, self.log)
        self.captcha = CaptchaGuard(self.cfg, self.log)
        self.nav = Navigator(self.sess, self.cfg, self.log, network=self.net, is_blocked=lambda: self.captcha.is_active)
        self.jumps: list[str] = []
        self.reloads: list[str] = []

        orig_jump = self.nav.jump_now
        def _fake_jump(url: str, *, reason: str = "") -> bool:
            self.jumps.append(url)
            self.sess.update_location(url=url)
            return True

        def _fake_reload(*, expected_hash: str = "", delay_ms: int = 0, reason: str = "") -> bool:
            self.reloads.append(reason)
            return True

        self._orig_jump = orig_jump
        self.nav.jump_now = _fake_jump  # type: ignore[method-assign]
        self.nav.reload = _fake_reload  # type: ignore[method-assign]

        self.tracker = BattleTracker(self.net)
        self.raid_db = RaidCatalog(self.tmp_dir / "raid_catalog.json", logger=self.log)
        self.sk = SuperKeyModule(self.sess, self.cfg, self.log, self.nav, self.captcha, network=self.net)
        self.sk.dry_run = True
        self.loop = LoopModule(self.sess, self.net, self.nav, self.cfg, self.log, self.captcha)
        self.aj = AutoJoinModule(
            self.sess, self.net, self.nav, self.cfg, self.log, self.captcha, self.sk,
            is_loop_locked=lambda: self.loop.is_locked_active,
            tracker=self.tracker,
            raid_db=self.raid_db,
        )
        self.ah = AutoHostModule(
            self.tmp_dir / "autohost_state.json",
            self.sess, self.net, self.nav, self.cfg, self.log, self.captcha,
            self.sk, self.tracker, self.raid_db,
            is_loop_locked=lambda: self.loop.is_locked_active,
            loop=self.loop,
        )
        self.sk.set_autohost_active_checker(lambda: self.ah.is_holding_battle(self.sess.current_hash))
        self.aj.set_autohost_hooks(
            is_autohost_active=lambda: self.ah.is_holding_battle(self.sess.current_hash),
            on_jam_trigger=self.ah.trigger_from_river_jam,
        )
        self.sr = SkillRefreshModule(
            self.sess, self.net, self.nav, self.cfg, self.log, self.captcha, self.tracker,
            is_loop_locked=lambda: self.loop.is_locked_active,
            is_autojoin_active=lambda: self.aj.enabled,
            is_autohost_active=lambda: self.ah.is_active,
            is_repair_active=lambda: self.aj.repair_active,
            is_event_claimed=self.aj.was_event_claimed,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ---------------- 1. Config 互斥 ----------------

    def test_config_repair_mode_and_jam_autohost_mutual_exclusion(self) -> None:
        """开启河道修车模式会自动关闭堵车自动自发，反之亦然；加载含双 True 的损坏配置也会自动消歧。"""
        events: list[tuple[str, object]] = []
        self.cfg.subscribe(lambda k, v: events.append((k, v)))

        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)
        self.assertTrue(self.cfg.get("autohost_jam_trigger_enabled"))
        self.assertFalse(self.cfg.get("autojoin_repair_mode"))

        self.cfg.set("autojoin_repair_mode", True, persist=False)
        self.assertTrue(self.cfg.get("autojoin_repair_mode"))
        self.assertFalse(self.cfg.get("autohost_jam_trigger_enabled"))
        self.assertIn(("autohost_jam_trigger_enabled", False), events)

        self.cfg.set("autohost_jam_trigger_enabled", True, persist=True)
        self.assertTrue(self.cfg.get("autohost_jam_trigger_enabled"))
        self.assertFalse(self.cfg.get("autojoin_repair_mode"))

        # 模拟磁盘配置两个都被手工写成 True，重新加载后自动保持互斥
        raw = json.loads((self.tmp_dir / "config.json").read_text(encoding="utf-8"))
        raw["autojoin_repair_mode"] = True
        raw["autohost_jam_trigger_enabled"] = True
        (self.tmp_dir / "config.json").write_text(json.dumps(raw), encoding="utf-8")
        cfg2 = ConfigStore(self.tmp_dir / "config.json")
        self.assertFalse(cfg2.get("autojoin_repair_mode") and cfg2.get("autohost_jam_trigger_enabled"))

    # ---------------- 2. 自动自发 UI 精简 + 时长继承开关 ----------------

    def test_autohost_panel_removes_summary_lbl_and_has_inherit_toggle(self) -> None:
        """验证自动自发面板不再有 summary_lbl（无游戏日次要文案），且具备「时长继承」开关。"""
        root = tk.Tk()
        root.withdraw()
        try:
            img_cache = ImageCache(self.tmp_dir / "img_cache", self.log)
            panel = AutoHostPanel(root, self.ah, self.aj, self.raid_db, img_cache, self.cfg)
            self.assertFalse(hasattr(panel, "summary_lbl"))
            self.assertTrue(hasattr(panel, "inherit_timer_toggle"))
            self.assertFalse(bool(self.cfg.get("autohost_inherit_sk_timer")))

            self.cfg.set("autohost_inherit_sk_timer", True, persist=False)
            panel.refresh(force=True)
            self.assertTrue(panel.inherit_timer_toggle.value)
        finally:
            root.destroy()

    # ---------------- 3. 自动自发「时长继承」 ----------------

    def test_timer_inherit_does_not_pause_and_drains_current_jam_battle(self) -> None:
        """开启时长继承后：
        1) 堵车插播自发不冻结 SuperKey 倒计时；
        2) 倒计时在自发战斗中归零时进入本场收尾，打完当前场即停止自发与 SuperKey（不再续打无限自发，也不跳回河道）；
        3) 倒计时在未进战（选召/跳转中）归零时立刻停止自发与 SuperKey。
        """
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autohost_jam_trigger_enabled", True, persist=False)
        self.cfg.set("autohost_inherit_sk_timer", True, persist=False)
        self.cfg.set("ah_jam_threshold", 1, persist=False)

        ok, _msg, qid = self.ah.add_item_by_url(
            "https://game.granbluefantasy.jp/#quest/supporter/800011/22",
            name="キャンペーン限定クエスト",
            unlimited=True,
            sk_mode="attack",
        )
        self.assertTrue(ok)
        self.raid_db.set_host_url(qid, "#quest/supporter/800011/22", source="game_verified", verified=True)
        self.ah.set_river_slot_hooks(check_river_slot_freed=lambda: (False, "模拟仍满 3 坑"))

        # 启动 SuperKey（FULL + 10分钟倒计时）
        self.sk.start("full")
        self.sk.set_timer(10)

        # 触发堵车插播无限自发
        jam_url = "https://game.granbluefantasy.jp/#quest/supporter_raid/777001/301061/1/2/0/7"
        self.sess.update_location(url=jam_url)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter_raid/777001/301061/1/2/0/7",
            "href": jam_url,
            "popupHeader": "マルチバトル",
            "popupBody": "救援できるマルチバトルは最大3つまでです。",
        })
        self.assertTrue(self.ah.is_active)
        self.assertEqual(self.ah.run_mode, "jam")
        # 关键校验：SuperKey 倒计时未被冻结！
        rem, paused = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem)
        self.assertFalse(paused)

        # 进入自发战斗
        self.sess.update_location(url="https://game.granbluefantasy.jp/#raid/2107119001")
        self.assertEqual(self.ah.phase, "battle")

        # 模拟倒计时归零：进入本场收尾（SuperKey 与 AutoHost 均暂不停，等待当前这场打完）
        self.sk.clear_timer()
        handled, stopped_now = self.ah.handle_sk_timer_expired("定时到")
        self.assertTrue(handled)
        self.assertFalse(stopped_now)
        self.assertTrue(self.sk.is_draining)
        self.assertTrue(self.ah.is_active)

        # 本场由周回委托完成 → 登记场次，返回空跳转 URL（绝不续开下一场，绝不回河道），同时停止 AutoHost 与 SuperKey
        self.jumps.clear()
        next_url = self.ah._complete_delegated_battle(  # noqa: SLF001
            run_gen=self.ah._run_gen,  # noqa: SLF001
            battle_seq=self.ah._battle_seq,  # noqa: SLF001
            raid_id="2107119001",
            source="Wave 1/1 终局",
        )
        self.assertEqual(next_url, "")
        self.assertFalse(self.ah.is_active)
        self.assertFalse(self.sk.enabled)
        self.assertEqual(self.jumps, [])
        self.assertEqual(self.ah.get_item_progress("800011")["done"], 1)

        # 场景 B：尚未进战（navigating / supporter 未点 OK）时倒计时归零 → 立刻全停
        self.sk.start("full")
        self.sk.set_timer(5)
        ok_start, _ = self.ah.start_queue()
        self.assertTrue(ok_start)
        self.assertTrue(self.ah.is_active)
        rem2, paused2 = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem2)
        self.assertFalse(paused2)

        self.sess.update_location(url="https://game.granbluefantasy.jp/#quest/supporter/800011/22")
        self.sk.clear_timer()
        handled2, stopped_now2 = self.ah.handle_sk_timer_expired("定时到")
        self.assertTrue(handled2)
        self.assertTrue(stopped_now2)
        self.assertFalse(self.ah.is_active)
        self.assertFalse(self.sk.enabled)

    # ---------------- 4. 河道修车模式全链路 ----------------

    def test_repair_mode_grace_delay_and_early_slot_release(self) -> None:
        """修车模式撞堵车先缓冲等待，若缓冲期间后台收菜释放空位则直接回河道，不进修车。"""
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autojoin_repair_mode", True, persist=False)
        self.cfg.set("aj_repair_jam_delay_s", 8, persist=False)

        for rid in ("40001", "40002", "40003"):
            self.aj._mark_assist_raid_active(rid)  # noqa: SLF001

        sup_hash = "#quest/supporter_raid/40009/301061/1/2/0/7"
        sup_url = f"https://game.granbluefantasy.jp/{sup_hash}"
        self.sess.update_location(url=sup_url)
        jam_info = {
            "page": "supporter",
            "hash": sup_hash,
            "href": sup_url,
            "popupHeader": "マルチバトル",
            "popupBody": "救援できるマルチバトルは最大3つまでです。",
        }
        self.aj.on_page_info(jam_info)
        # 尚在缓冲期内：未进入修车，也未跳转
        self.assertFalse(self.aj.repair_active)
        self.assertEqual(self.jumps, [])

        # 缓冲期内后台收菜结算 40001 → 立即回河道，完全不进修车
        self.aj.on_external_raid_finished("40001", stage="result")
        self.assertFalse(self.aj.repair_active)
        self.assertEqual(self.jumps, ["https://game.granbluefantasy.jp/#quest/assist"])

    def test_repair_mode_battle_controls_and_superkey_attack_fallback(self) -> None:
        """修车模式进入最早在途本后：
        1) SuperKey 切至 FULL + 无 FA 按钮回落点攻击（不暂停倒计时）；
        2) 屏蔽定制撤退、Q召刷、技能前X次刷与 SkillRefreshModule；
        3) 保留河道速刷（A 出去 F5）；
        4) Boss 被打死（WIN）→ 退出修车、恢复原 SuperKey 模式（attack）并回河道。
        """
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autojoin_repair_mode", True, persist=False)
        self.cfg.set("autojoin_fast_refresh", True, persist=False)
        self.cfg.set("aj_repair_jam_delay_s", 0, persist=False)
        self.cfg.set("aj_fast_refresh_wait_min", 100, persist=False)
        self.cfg.set("aj_fast_refresh_wait_max", 100, persist=False)
        self.cfg.set("aj_win_return_delay_min", 0, persist=False)
        self.cfg.set("aj_win_return_delay_max", 0, persist=False)
        self.cfg.set("aj_lockout_buffer_enabled", False, persist=False)
        self.cfg.set("skill_refresh_enabled", True, persist=False)
        self.cfg.set("skill_refresh_in_autojoin", True, persist=False)
        self.cfg.set("skill_refresh_list", [{"ability_id": "1234", "enabled": True, "note": "测试技"}], persist=False)
        self.cfg.set("autojoin_raid_configs", [{
            "name": "邂逅、黒銀の翼ＨＬ",
            "questId": "301061",
            "hpMin": 0, "hpMax": 100, "maxPlayers": 18, "enabled": True,
            "summonRefresh": True, "skillRefreshCount": 2, "retreatTurns": 1, "minHonor": 100000,
        }], persist=False)

        # 记录 3 个在途本（50001 最早）
        now = time.monotonic()
        self.aj._active_assist_raids["50001"] = now - 30.0  # noqa: SLF001
        self.aj._active_assist_raids["50002"] = now - 20.0  # noqa: SLF001
        self.aj._active_assist_raids["50003"] = now - 10.0  # noqa: SLF001
        self.tracker.register_raid_binding("50001", "邂逅、黒銀の翼ＨＬ", "301061")

        # 启动 SuperKey（原模式为 attack + 定时倒计时）
        self.sk.start("attack")
        self.sk.set_timer(30)

        # 撞堵车弹窗（缓冲=0s → 立刻进最早在途本 50001 修车）
        sup_hash = "#quest/supporter_raid/50009/301061/1/2/0/7"
        sup_url = f"https://game.granbluefantasy.jp/{sup_hash}"
        self.sess.update_location(url=sup_url)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": sup_hash,
            "href": sup_url,
            "popupHeader": "マルチバトル",
            "popupBody": "救援できるマルチバトルは最大3つまでです。",
        })
        self.assertTrue(self.aj.repair_active)
        self.assertEqual(self.aj.repair_raid_id, "50001")
        self.assertEqual(self.jumps[-1], "https://game.granbluefantasy.jp/#raid_multi/50001")
        self.assertEqual(self.sk.mode, "full")
        self.assertTrue(self.sk._repair_fallback_attack)  # noqa: SLF001
        rem, paused = self.sk.timer_remaining_s()
        self.assertIsNotNone(rem)
        self.assertFalse(paused)

        # 1) 修车战斗中：定制撤退 / Q召刷 / 技能刷新 / SkillRefreshModule 全部被屏蔽
        self.reloads.clear()
        self.jumps.clear()
        self.tracker.on_battle_start(BattleStartEvent(
            url="", raid_id="50001", quest_id="301061", boss_name="大巴", boss_img_id="", raw={},
        ))
        self.aj._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="summon", has_win=False, is_last_raid=False, scenario=[], raw={},
            raid_id="50001", contribution_delta=200000.0,
        ))
        self.aj._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="ability", has_win=False, is_last_raid=False, scenario=[], raw={},
            raid_id="50001", ability_id="1234",
        ))
        self.sr._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="ability", has_win=False, is_last_raid=False, scenario=[], raw={},
            raid_id="50001", ability_id="1234",
        ))
        self.aj._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=False, is_last_raid=False, scenario=[], raw={},
            raid_id="50001", contribution_delta=200000.0,
        ))
        self.assertEqual(self.reloads, [])
        self.assertEqual(self.jumps, [])

        # 2) 验证 SuperKey 修车无 FA 按钮自动回落点攻擊
        raid_info_no_fa = {
            "page": "raid",
            "hash": "#raid_multi/50001",
            "ready": False,
            "auto": False,
            "full": None,
            "attack": {"x": 300, "y": 400, "w": 120, "h": 50},
            "attackDispatched": False,
            "vw": 600,
            "vh": 800,
        }
        self.sk.on_page_info(raid_info_no_fa)
        self.assertEqual(self.sk.stats["attacks"], 0)  # 刚进战还在 0.8s 稳定窗口内
        self.sk.active_battle.waiting_since = time.monotonic() - 1.0  # type: ignore[union-attr]
        self.sk.on_page_info(raid_info_no_fa)
        self.assertEqual(self.sk.stats["attacks"], 1)  # 无 FA 按钮稳定 0.8s 后自动点攻击！

        # 3) 验证修车期间仍保留河道速刷（A 出去后 F5 跳动画，即使该副本配了定制撤退）
        self.aj.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/50001",
            "popupHeader": "",
            "popupBody": "",
            "attackDispatched": True,
        })
        time.sleep(0.25)
        self.assertTrue(any("速刷" in r for r in self.reloads))

        # 4) Boss 被打死（WIN）→ 退出修车、恢复 SuperKey 原模式 attack、回河道
        self.aj._last_fast_reload_at = 0.0  # noqa: SLF001
        self.aj._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=True, is_last_raid=True, scenario=[], raw={}, raid_id="50001",
        ))
        self.assertFalse(self.aj.repair_active)
        self.assertEqual(self.sk.mode, "attack")
        self.assertFalse(self.sk._repair_fallback_attack)  # noqa: SLF001
        self.assertEqual(self.jumps[-1], "https://game.granbluefantasy.jp/#quest/assist")

    def test_repair_mode_wipe_skips_dead_raids_and_falls_back_after_all_three_wiped(self) -> None:
        """修车团灭回河道并标记已团灭；下次堵车自动跳过已团灭的本去修下一本；3 本全灭后回落普通堵车等待。"""
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autojoin_repair_mode", True, persist=False)
        self.cfg.set("aj_repair_jam_delay_s", 0, persist=False)
        self.cfg.set("sk_auto_cheer", False, persist=False)

        now = time.monotonic()
        self.aj._active_assist_raids["60001"] = now - 30.0  # noqa: SLF001
        self.aj._active_assist_raids["60002"] = now - 20.0  # noqa: SLF001
        self.aj._active_assist_raids["60003"] = now - 10.0  # noqa: SLF001

        def trigger_jam(tag: str) -> None:
            sup_hash = f"#quest/supporter_raid/{tag}/301061/1/2/0/7"
            sup_url = f"https://game.granbluefantasy.jp/{sup_hash}"
            self.sess.update_location(url=sup_url)
            self.aj.on_page_info({
                "page": "supporter",
                "hash": sup_hash,
                "href": sup_url,
                "popupHeader": "マルチバトル",
                "popupBody": "救援できるマルチバトルは最大3つまでです。",
            })

        # 第 1 次堵车 → 修 60001 → lose 团灭 → 回河道并标记 60001 已团灭
        trigger_jam("90001")
        self.assertEqual(self.aj.repair_raid_id, "60001")
        self.aj._on_battle_action(BattleActionEvent(  # noqa: SLF001
            url="", kind="attack", has_win=False, is_last_raid=False, scenario=[], raw={},
            raid_id="60001", has_lose=True,
        ))
        self.assertFalse(self.aj.repair_active)
        self.assertIn("60001", self.aj._repair_wiped_ids)  # noqa: SLF001
        self.assertEqual(self.jumps[-1], "https://game.granbluefantasy.jp/#quest/assist")

        # 第 2 次堵车 → 跳过 60001，修 60002 → 遇大红续关弹窗(コンティニュー)判定团灭回河道
        trigger_jam("90002")
        self.assertEqual(self.aj.repair_raid_id, "60002")
        self.aj.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/60002",
            "popupHeader": "コンティニュー",
            "popupBody": "エリクシールを使用して再戦しますか？",
        })
        self.assertFalse(self.aj.repair_active)
        self.assertIn("60002", self.aj._repair_wiped_ids)  # noqa: SLF001

        # 第 3 次堵车 → 跳过 60001/60002，修 60003 → char0Hp=0 持续 6s 判定团灭回河道
        trigger_jam("90003")
        self.assertEqual(self.aj.repair_raid_id, "60003")
        self.aj.on_page_info({"page": "raid", "hash": "#raid_multi/60003", "char0Hp": 0})
        self.aj._wiped_since = time.monotonic() - 7.0  # noqa: SLF001
        self.aj.on_page_info({"page": "raid", "hash": "#raid_multi/60003", "char0Hp": 0})
        self.assertFalse(self.aj.repair_active)
        self.assertIn("60003", self.aj._repair_wiped_ids)  # noqa: SLF001

        # 第 4 次堵车 → 3 个本全部团灭 → 不再进死本，回落普通堵车等待，直到后台结算 1 场释放空位回河道
        self.jumps.clear()
        trigger_jam("90004")
        self.assertFalse(self.aj.repair_active)
        self.assertIsNotNone(self.aj._traffic_jam_since)  # noqa: SLF001
        self.assertEqual(self.jumps, [])

        self.aj.on_external_raid_finished("60001", stage="result")
        self.assertIsNone(self.aj._traffic_jam_since)  # noqa: SLF001
        self.assertEqual(self.jumps[-1], "https://game.granbluefantasy.jp/#quest/assist")

    def test_repair_mode_aborts_immediately_when_background_frees_slot(self) -> None:
        """修车途中若另外 2 个本之一由后台收菜确认结束并腾出参战空位，立刻中止修车回河道抢新本。"""
        self.cfg.set("autojoin_enabled", True, persist=False)
        self.cfg.set("autojoin_repair_mode", True, persist=False)
        self.cfg.set("aj_repair_jam_delay_s", 0, persist=False)

        now = time.monotonic()
        self.aj._active_assist_raids["70001"] = now - 30.0  # noqa: SLF001
        self.aj._active_assist_raids["70002"] = now - 20.0  # noqa: SLF001
        self.aj._active_assist_raids["70003"] = now - 10.0  # noqa: SLF001

        self.sk.start("attack")
        sup_hash = "#quest/supporter_raid/70009/301061/1/2/0/7"
        sup_url = f"https://game.granbluefantasy.jp/{sup_hash}"
        self.sess.update_location(url=sup_url)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": sup_hash,
            "href": sup_url,
            "popupHeader": "マルチバトル",
            "popupBody": "救援できるマルチバトルは最大3つまでです。",
        })
        self.assertTrue(self.aj.repair_active)
        self.assertEqual(self.aj.repair_raid_id, "70001")
        self.assertEqual(self.sk.mode, "full")

        # 正在修 70001 时，后台收菜结算了 70002 → 活跃降至 2/3，立刻中止修车、恢复 SuperKey attack、回河道！
        self.aj.on_external_raid_finished("70002", stage="result")
        self.assertFalse(self.aj.repair_active)
        self.assertEqual(self.sk.mode, "attack")
        self.assertEqual(self.jumps[-1], "https://game.granbluefantasy.jp/#quest/assist")

    # ---------------- 5. AutoCollect listReady 防未加载完误清 ----------------

    def test_autocollect_does_not_reconcile_empty_when_list_not_ready(self) -> None:
        """后台收菜页尚未完成 AJAX 渲染（listReady=False）时，绝不误判未领取为空而清理河道活跃记录。"""
        ac = AutoCollectModule(self.sess, self.cfg, self.log, self.captcha)
        ac_fake = _FakeCdp()
        ac.session._client = ac_fake  # type: ignore[attr-defined]  # noqa: SLF001
        self.cfg.set("autocollect_enabled", True, persist=False)

        reconcile_calls = 0
        def _on_empty() -> None:
            nonlocal reconcile_calls
            reconcile_calls += 1

        ac.set_unclaimed_empty_callback(_on_empty)
        ac._last_reload_at = time.monotonic() - 10.0  # noqa: SLF001
        ac._next_refresh_at = time.monotonic() + 30.0  # noqa: SLF001

        # 1) listReady=False（仍在加载中）→ 不得触发校准
        ac_fake.eval_payload = {
            "hash": "#quest/assist/unclaimed",
            "href": "https://game.granbluefantasy.jp/#quest/assist/unclaimed",
            "conflict": False,
            "firstRaidId": "",
            "unclaimedIds": [],
            "unclaimedMeta": [],
            "unclaimedCount": 0,
            "listReady": False,
            "isEmpty": False,
            "hasBackBtn": False,
        }
        ac.step_once()
        self.assertEqual(reconcile_calls, 0)

        # 2) listReady=True（已渲染完成且确实为空）→ 触发校准一次
        ac_fake.eval_payload["listReady"] = True
        ac.step_once()
        self.assertEqual(reconcile_calls, 1)


if __name__ == "__main__":
    unittest.main()
