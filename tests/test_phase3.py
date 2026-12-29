"""Phase 3 单元测试：河道自动加入闭区间匹配、相关性刷新、选人页弹窗、一体化补豆闭环、周回让位与真实心跳。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import ApiJsonEvent, BattleActionEvent, NetworkBus
from core.session import GbfSession
from modules.autojoin import AutoJoinModule
from modules.superkey import SuperKeyModule


class FakeClient:
    def __init__(self, cur_hash: str = "#quest/assist") -> None:
        self.alive = True
        self.cur_hash = cur_hash
        self.calls: list[tuple[str, dict]] = []
        self.assist_payload: dict = {}
        self.extra_payload: dict = {
            "page": "extra",
            "hash": "#quest/extra",
            "bp": 2,
            "bpBox": {"x": 10, "y": 10, "w": 20, "h": 20},
            "vw": 600,
            "vh": 800,
        }

    def call(self, method: str, params: dict | None = None, timeout: float = 10.0) -> dict:
        params = params or {}
        self.calls.append((method, params))
        if method == "Page.navigate":
            url = str(params.get("url", ""))
            if "#" in url:
                self.cur_hash = "#" + url.split("#", 1)[1]
        return {}

    def send(self, method: str, params: dict | None = None) -> None:
        self.calls.append((method, params or {}))

    def evaluate(self, expression: str, timeout: float = 10.0):
        expr = expression.strip()
        if expr.startswith("location.hash"):
            return self.cur_hash
        if expr.startswith("location.href"):
            return f"https://gbf.game.mbga.jp/{self.cur_hash}"
        if "onAssist" in expr:
            return json.dumps(self.assist_payload)
        if "prt-user-bp-value" in expr:
            return json.dumps(self.extra_payload)
        if "chapterName" in expr:
            return "邂逅、黒銀の翼ＨＬ"
        return "{}"

    def close(self) -> None:
        self.alive = False


class Phase3Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.cfg.set("autojoin_enabled", True)
        self.cfg.set("autojoin_auto_return", True)
        self.cfg.set("aj_scan_min", 100)
        self.cfg.set("aj_scan_max", 100)
        self.cfg.set("aj_jump_delay_min", 0)
        self.cfg.set("aj_jump_delay_max", 0)
        self.cfg.set("aj_supporter_popup_delay_min", 10)
        self.cfg.set("aj_supporter_popup_delay_max", 10)
        self.cfg.set("aj_win_return_delay_min", 0)
        self.cfg.set("aj_win_return_delay_max", 0)
        self.cfg.set("aj_cycle_raid_timeout", 5)

        self.log = LogBus(console=False)
        self.sess = GbfSession(self.cfg, self.log)
        self.fake = FakeClient("#quest/assist")
        self.sess._client = self.fake  # noqa: SLF001
        self.sess.update_location(url="https://gbf.game.mbga.jp/#quest/assist")

        self.bus = NetworkBus(self.sess, self.log)
        self.guard = CaptchaGuard(self.cfg, self.log)
        self.nav = Navigator(self.sess, self.cfg, self.log, network=self.bus, is_blocked=lambda: self.guard.is_active)
        self.sk = SuperKeyModule(self.sess, self.cfg, self.log, self.nav, self.guard, network=self.bus)
        self.loop_locked = False
        self.aj = AutoJoinModule(
            self.sess, self.bus, self.nav, self.cfg, self.log, self.guard, self.sk,
            is_loop_locked=lambda: self.loop_locked,
        )

    def tearDown(self) -> None:
        self.nav.cancel_pending()
        self._tmp.cleanup()

    def test_closed_interval_hp_and_legacy_101_compat(self) -> None:
        # 旧配置写入 hpMax=101 应自动归一化为 100 且闭区间命中 75 和 100
        self.cfg.set("autojoin_raid_configs", [
            {"name": "邂逅、黒銀の翼ＨＬ", "hpMin": 75, "hpMax": 101, "maxPlayers": 7, "enabled": True}
        ])
        saved = self.cfg.get("autojoin_raid_configs")
        self.assertEqual(saved[0]["hpMax"], 100)

        self.assertTrue(self.aj.should_join_raid({"chapterName": "邂逅、黒銀の翼ＨＬ", "hp": 75, "players": 6}))
        self.assertTrue(self.aj.should_join_raid({"chapterName": "邂逅、黒銀の翼ＨＬ", "hp": 100, "players": 1}))
        self.assertFalse(self.aj.should_join_raid({"chapterName": "邂逅、黒銀の翼ＨＬ", "hp": 74, "players": 1}))
        self.assertFalse(self.aj.should_join_raid({"chapterName": "邂逅、黒銀の翼ＨＬ", "hp": 100, "players": 7}))

    def test_assist_scan_uses_dynamic_origin_and_disable_resets(self) -> None:
        self.fake.assist_payload = {
            "onAssist": True,
            "hash": "#quest/assist",
            "activeSlots": ["slot1"],
            "hasNoRaidsEl": False,
            "hasNoRaidsMsg": False,
            "raids": [{
                "raidId": "555001", "questId": "715571", "bp": "5",
                "chapterName": "邂逅、黒銀の翼ＨＬ", "hp": 100, "players": 2,
            }],
        }
        self.aj.on_page_info({"page": "other", "hash": "#quest/assist", "href": "https://gbf.game.mbga.jp/#quest/assist"})
        deadline = time.monotonic() + 0.8
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        navs = [p["url"] for m, p in self.fake.calls if m == "Page.navigate"]
        # 验证动态沿用 mbga.jp 域名，无硬编码
        self.assertEqual(navs, ["https://gbf.game.mbga.jp/#quest/supporter_raid/555001/715571/1/5/0/7"])
        self.assertTrue(self.aj.cycle_active)
        self.assertEqual(self.aj.cycle_raid_id, "555001")

        # 禁用即重置
        self.cfg.set("autojoin_enabled", False)
        self.assertFalse(self.aj.cycle_active)
        self.assertFalse(self.aj.auto_return_pending)
        self.assertEqual(self.aj.cycle_raid_id, "")

    def test_supporter_raid_ended_ignores_auto_return_toggle(self) -> None:
        """选人页「副本已结束」属于不受自动回归开关控制项，总开关开即回河道。"""
        self.cfg.set("autojoin_auto_return", False)
        self.sess.update_location(url="https://gbf.game.mbga.jp/#quest/supporter_raid/555001/715571/1/5/0/7")
        self.aj.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter_raid/555001/715571/1/5/0/7",
            "href": "https://gbf.game.mbga.jp/#quest/supporter_raid/555001/715571/1/5/0/7",
            "popupHeader": "確認",
            "popupBody": "このバトルは終了しました。",
            "staminaAfter": 5,
        })
        deadline = time.monotonic() + 0.6
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(any(p.get("url", "").endswith("#quest/assist") for m, p in self.fake.calls if m == "Page.navigate"))

    def test_assist_inplace_bp_refill_beats_raid_join(self) -> None:
        """河道页 BP ≤ 2 时优先原地补豆（不进本、不跳 Extra），补完后刷新一次河道。"""
        refill_mock = MagicMock(return_value=True)
        self.sk.refill_bp = refill_mock  # type: ignore[method-assign]

        self.fake.assist_payload = {
            "onAssist": True,
            "hash": "#quest/assist",
            "bp": 2,
            "bpBox": {"x": 120, "y": 20, "w": 50, "h": 24},
            "vw": 600,
            "vh": 800,
            "activeSlots": ["slot1"],
            "hasNoRaidsEl": False,
            "hasNoRaidsMsg": False,
            "raids": [{
                "raidId": "555001", "questId": "715571", "bp": "5",
                "chapterName": "邂逅、黒銀の翼ＨＬ", "hp": 100, "players": 2,
            }],
        }
        self.aj.on_page_info({"page": "other", "hash": "#quest/assist", "href": "https://gbf.game.mbga.jp/#quest/assist"})
        deadline = time.monotonic() + 3.0
        while self.aj.is_refilling_bp and time.monotonic() < deadline:
            time.sleep(0.03)

        self.assertFalse(self.aj.is_refilling_bp)
        refill_mock.assert_called_once()
        # 确认优先补豆，未抢本进 supporter_raid，也未跳转 extra
        navs = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, [])
        self.assertFalse(self.aj.cycle_active)
        # 确认补豆完成后执行了一次河道刷新
        reloads = [m for m, _ in self.fake.calls if m == "Page.reload"]
        self.assertGreaterEqual(len(reloads), 1)

    def test_supporter_bp_shortage_returns_to_assist_for_inplace_refill(self) -> None:
        """选人页 BP 不足兜底（如 3BP 进 5BP 本）：直接回河道清弹窗并原地补豆，不再绕道 Extra。"""
        refill_mock = MagicMock(return_value=True)
        self.sk.refill_bp = refill_mock  # type: ignore[method-assign]
        self.fake.assist_payload = {
            "onAssist": True,
            "hash": "#quest/assist",
            "bp": 3,
            "bpBox": {"x": 120, "y": 20, "w": 50, "h": 24},
            "vw": 600,
            "vh": 800,
            "activeSlots": ["slot1"],
            "hasNoRaidsEl": False,
            "hasNoRaidsMsg": False,
            "raids": [],
        }

        self.sess.update_location(url="https://gbf.game.mbga.jp/#quest/supporter_raid/555001/715571/1/5/0/7")
        self.aj.on_page_info({
            "page": "supporter",
            "hash": "#quest/supporter_raid/555001/715571/1/5/0/7",
            "href": "https://gbf.game.mbga.jp/#quest/supporter_raid/555001/715571/1/5/0/7",
            "popupHeader": "",
            "popupBody": "",
            "staminaAfter": -2,
        })
        deadline = time.monotonic() + 5.0
        while self.aj.is_refilling_bp and time.monotonic() < deadline:
            time.sleep(0.05)

        self.assertFalse(self.aj.is_refilling_bp)
        refill_mock.assert_called_once()
        seq = [(m, p.get("url", "")) for m, p in self.fake.calls if m in ("Page.navigate", "Page.reload")]
        self.assertEqual(seq[0][0], "Page.navigate")
        self.assertTrue(seq[0][1].endswith("#quest/assist"))
        self.assertFalse(any("#quest/extra" in url for _, url in seq))
        # 清残留弹窗 reload + 补豆后刷新 reload
        self.assertGreaterEqual(sum(1 for m, _ in seq if m == "Page.reload"), 2)

    def test_log_bus_disk_persistence(self) -> None:
        """LogBus 传入 log_file 后自动落盘，便于后续排查。"""
        log_path = Path(self._tmp.name) / "logs" / "test.log"
        lb = LogBus(console=False, log_file=log_path)
        lb.info("AutoJoin", "测试落盘日志一行")
        content = log_path.read_text(encoding="utf-8")
        self.assertIn("测试落盘日志一行", content)

    def test_loop_lock_yields_and_multiplayer_redirect_return(self) -> None:
        """周回锁定时 AutoJoin 让位；非锁定时多人本 redirect 结算信号触发回河道。"""
        self.sess.update_location(url="https://gbf.game.mbga.jp/#raid_multi/555001")
        self.aj.auto_return_pending = True
        self.aj.cycle_active = True
        self.aj.cycle_raid_id = "555001"

        # 1. 周回锁定 → 让位并清空标记
        self.loop_locked = True
        self.aj._on_battle_action(  # noqa: SLF001
            BattleActionEvent(url="x", kind="attack", has_win=True, is_last_raid=True, scenario=[], raw={})
        )
        self.assertFalse(self.aj.cycle_active)
        self.assertEqual(len(self.fake.calls), 0)

        # 2. 解锁周回 → 多人本 API 返回 redirect:#result_multi/555001 → 自动回河道
        self.loop_locked = False
        self.aj.auto_return_pending = True
        self.aj.cycle_active = True
        self.aj.cycle_raid_id = "555001"
        self.aj._on_api_json(  # noqa: SLF001
            ApiJsonEvent(
                url="https://gbf.game.mbga.jp/rest/multiraid/normal_attack_result.json",
                path="/rest/multiraid/normal_attack_result.json",
                request_data=None,
                response_data={"redirect": "#result_multi/555001"},
            )
        )
        self.assertTrue(any(p.get("url", "").endswith("#quest/assist") for m, p in self.fake.calls if m == "Page.navigate"))

    def test_raid_true_heartbeat_and_timeout_return(self) -> None:
        """战斗页仅真实状态变化刷新心跳；停滞超时自动兜底回河道。"""
        self.sess.update_location(url="https://gbf.game.mbga.jp/#raid_multi/555001")
        self.aj.cycle_active = True
        self.aj.cycle_raid_id = "555001"
        self.aj.cycle_phase = "raid"

        base_info = {
            "page": "raid",
            "hash": "#raid_multi/555001",
            "href": "https://gbf.game.mbga.jp/#raid_multi/555001",
            "popupHeader": "",
            "char0Hp": 10000,
            "bossHpSig": "80%",
            "turnSig": "num-1",
            "attackDispatched": False,
        }
        self.aj.on_page_info(base_info)
        # 人为把心跳拨回 6 秒前（超过 5s 超时），且状态指纹完全没变 → 应触发兜底回河道
        self.aj._last_heartbeat = time.monotonic() - 6.0  # noqa: SLF001
        self.aj.on_page_info(base_info)
        self.assertTrue(any(p.get("url", "").endswith("#quest/assist") for m, p in self.fake.calls if m == "Page.navigate"))
        self.assertFalse(self.aj.cycle_active)

    def test_result_empty_bounce_back_recovery(self) -> None:
        """复现 11:02:01 竞态：回河道后被在途 XHR 弹回 #result_multi/empty/<id> → 仍能认领拉回河道。"""
        self.sess.update_location(url="https://gbf.game.mbga.jp/#raid_multi/47591789445")
        self.aj.auto_return_pending = True
        self.aj.cycle_active = True
        self.aj.cycle_raid_id = "47591789445"

        # 1. 战斗结束触发回河道，随后闪回到 #quest/assist（清空 cycle_active）
        self.aj._handle_battle_win(source="WIN:attack")  # noqa: SLF001
        self.sess.update_location(url="https://gbf.game.mbga.jp/#quest/assist")
        self.assertFalse(self.aj.cycle_active)
        self.fake.calls.clear()

        # 2. 200ms 后在途 XHR 把页面弹回 #result_multi/empty/47591789445（模拟引擎每 100ms 持续轮询）
        self.sess.update_location(url="https://gbf.game.mbga.jp/#result_multi/empty/47591789445")
        deadline = time.monotonic() + 1.5
        while not any(m == "Page.navigate" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            self.aj.on_page_info({
                "page": "other",
                "hash": "#result_multi/empty/47591789445",
                "href": "https://gbf.game.mbga.jp/#result_multi/empty/47591789445",
            })
            time.sleep(0.05)
        navs = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, ["https://gbf.game.mbga.jp/#quest/assist"])

    def test_strict_result_raid_id_protects_manual_history(self) -> None:
        """严格按 raidId 归属判断：手动翻看历史结算页绝不拉回河道；后台联动确认的战斗立刻拉回。"""
        # 1. 手动打开一个不归属 AutoJoin 的历史结算页 → 不得跳走
        self.sess.update_location(url="https://gbf.game.mbga.jp/#result_multi/99999999999")
        self.aj.on_page_info({
            "page": "other",
            "hash": "#result_multi/99999999999",
            "href": "https://gbf.game.mbga.jp/#result_multi/99999999999",
        })
        time.sleep(0.2)
        self.assertEqual(self.fake.calls, [])

        # 2. 主战斗页在 #raid_multi/47591991726，后台收菜通知该 raidId 已进未领取列表 → 立即回河道
        self.sess.update_location(url="https://gbf.game.mbga.jp/#raid_multi/47591991726")
        self.aj.on_external_raid_finished("47591991726", "unclaimed")
        navs = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, ["https://gbf.game.mbga.jp/#quest/assist"])

    def test_battle_ended_popup_and_api_popup_return(self) -> None:
        """战斗页出现非エラー的「終了しました」弹窗或 API popup 提示已结束 → 回河道。"""
        self.sess.update_location(url="https://gbf.game.mbga.jp/#raid_multi/47592003003")
        self.aj.cycle_active = True
        self.aj.cycle_raid_id = "47592003003"
        self.aj.auto_return_pending = True
        self.aj._on_api_json(  # noqa: SLF001
            ApiJsonEvent(
                url="https://gbf.game.mbga.jp/rest/multiraid/ability_result.json",
                path="/rest/multiraid/ability_result.json",
                request_data=None,
                response_data={"popup": {"header": "確認", "body": "このバトルは終了しました。"}},
            )
        )
        navs = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, ["https://gbf.game.mbga.jp/#quest/assist"])

    def test_fast_refresh_mode_and_external_finish_arbitration(self) -> None:
        """河道速刷模式：A 出去无结束信号→F5刷新；若等待期间收到后台收菜结束通知→立刻中止刷新转回河道。"""
        self.cfg.set("autojoin_fast_refresh", True)
        self.cfg.set("aj_fast_refresh_wait_min", 120)
        self.cfg.set("aj_fast_refresh_wait_max", 120)

        # 场景 1：Boss 存活（无 WIN / 无后台通知）→ 到期执行一次 F5 刷新
        self.fake.cur_hash = "#raid_multi/47592100001"
        self.sess.update_location(url="https://gbf.game.mbga.jp/#raid_multi/47592100001")
        self.aj.cycle_active = True
        self.aj.cycle_raid_id = "47592100001"
        self.aj.auto_return_pending = True
        self.aj.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/47592100001",
            "href": "https://gbf.game.mbga.jp/#raid_multi/47592100001",
            "popupHeader": "",
            "popupBody": "",
            "attackDispatched": True,
        })
        deadline = time.monotonic() + 1.0
        while not any(m == "Page.reload" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(sum(1 for m, _ in self.fake.calls if m == "Page.reload"), 1)
        self.assertEqual(self.aj.stats["fast_reloads"], 1)

        # 场景 2：新回合 A 出去正在等待 400ms，期间后台收菜发来结束通知 → 中止刷新，直接回河道不打架
        self.fake.calls.clear()
        self.cfg.set("aj_fast_refresh_wait_min", 400)
        self.cfg.set("aj_fast_refresh_wait_max", 400)
        self.aj._fast_refresh_lock = False  # noqa: SLF001
        self.aj._last_fast_reload_at = 0.0  # noqa: SLF001
        self.aj.on_page_info({
            "page": "raid",
            "hash": "#raid_multi/47592100001",
            "href": "https://gbf.game.mbga.jp/#raid_multi/47592100001",
            "popupHeader": "",
            "popupBody": "",
            "attackDispatched": True,
        })
        time.sleep(0.06)
        self.aj.on_external_raid_finished("47592100001", "unclaimed")
        time.sleep(0.5)
        reloads = [m for m, _ in self.fake.calls if m == "Page.reload"]
        navs = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(reloads, [])
        self.assertEqual(navs, ["https://gbf.game.mbga.jp/#quest/assist"])

    def test_traffic_jam_early_return_on_slot_freed(self) -> None:
        """堵车等待 180s 触发后：
        1) 快照 < 3 场时，unclaimed 阶段不误触发，后台收菜完成 1 场结算（stage='result'）即释放空位提前回河道；
        2) 快照 == 3 场时，快照内任 1 场结算完成（活跃降至 2/3）即提前回河道；
        3) 快照 == 5 场（含 2 场堵车前已死）时，清完前 2 场不误返，清第 3 场降至 2/3 时立刻回河道。
        """
        sup_hash = "#quest/supporter_raid/999001/301061/1/3/0/7"
        sup_url = f"https://gbf.game.mbga.jp/{sup_hash}"
        self.fake.cur_hash = sup_hash
        self.sess.update_location(url=sup_url)
        self.cfg.set("aj_traffic_jam_timeout_s", 180)
        # 即使关闭 autojoin_auto_return，堵车机制仍应生效
        self.cfg.set("autojoin_auto_return", False)

        # 场景 1：无活跃快照时，unclaimed 不放行，结算 1 场即回河道
        self.aj.on_page_info({
            "page": "supporter",
            "hash": sup_hash,
            "href": sup_url,
            "popupHeader": "マルチバトル",
            "popupBody": "同時に参加できるマルチバトルは3つまでです",
        })
        self.assertIsNotNone(self.aj._traffic_jam_since)  # noqa: SLF001

        self.aj.on_external_raid_finished("111", "unclaimed")
        self.assertEqual(self.fake.calls, [])

        self.aj.on_external_raid_finished("111", "result")
        self.assertIsNone(self.aj._traffic_jam_since)  # noqa: SLF001
        navs = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, ["https://gbf.game.mbga.jp/#quest/assist"])

        # 场景 2：活跃池满 3 场 → 结算快照内 1 场即降至 2/3 提前回河道
        self.nav.cancel_pending()
        self.fake.calls.clear()
        for rid in ("20001", "20002", "20003"):
            self.aj._mark_assist_raid_active(rid)  # noqa: SLF001
        sup_hash2 = "#quest/supporter_raid/999002/301061/1/3/0/7"
        sup_url2 = f"https://gbf.game.mbga.jp/{sup_hash2}"
        self.fake.cur_hash = sup_hash2
        self.sess.update_location(url=sup_url2)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": sup_hash2,
            "href": sup_url2,
            "popupHeader": "マルチバトル",
            "popupBody": "同時に参加できるマルチバトルは3つまでです",
        })
        self.aj.on_external_raid_finished("20001", "result")
        self.assertIsNone(self.aj._traffic_jam_since)  # noqa: SLF001
        navs2 = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs2, ["https://gbf.game.mbga.jp/#quest/assist"])

        # 场景 3：活跃池 5 场（2 场旧死本 + 3 场真占坑）→ 结完前 2 场仍满 3 坑不误返，结第 3 场立刻回河道
        self.nav.cancel_pending()
        self.fake.calls.clear()
        self.aj._active_assist_raids.clear()  # noqa: SLF001
        for rid in ("30001", "30002", "30003", "30004", "30005"):
            self.aj._mark_assist_raid_active(rid)  # noqa: SLF001
        sup_hash3 = "#quest/supporter_raid/999003/301061/1/3/0/7"
        sup_url3 = f"https://gbf.game.mbga.jp/{sup_hash3}"
        self.fake.cur_hash = sup_hash3
        self.sess.update_location(url=sup_url3)
        self.aj.on_page_info({
            "page": "supporter",
            "hash": sup_hash3,
            "href": sup_url3,
            "popupHeader": "マルチバトル",
            "popupBody": "同時に参加できるマルチバトルは3つまでです",
        })
        self.aj.on_external_raid_finished("30001", "result")
        self.aj.on_external_raid_finished("30002", "result")
        self.assertEqual(self.fake.calls, [])
        self.assertIsNotNone(self.aj._traffic_jam_since)  # noqa: SLF001
        self.aj.on_external_raid_finished("30003", "result")
        self.assertIsNone(self.aj._traffic_jam_since)  # noqa: SLF001
        navs3 = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs3, ["https://gbf.game.mbga.jp/#quest/assist"])

    def test_raid_wipe_auto_cheer_and_return_without_touching_continue(self) -> None:
        """自动胜利信独立全链路：未启动 SuperKey、未开启 AutoJoin 时，仅开 sk_auto_cheer 即可完成 lose→F5→应援→回河道，同 raid_id 防重复，且严禁碰大红续关弹窗。"""
        raid_hash = "#raid_multi/47600126028"
        raid_url = f"https://gbf.game.mbga.jp/{raid_hash}"
        self.fake.cur_hash = raid_hash
        self.sess.update_location(url=raid_url)

        # 关闭 SuperKey（未按 F8/F9/F10）并关闭 AutoJoin，验证完全独立解耦运行
        self.sk.enabled = False
        self.sk.dry_run = False
        self.cfg.set("autojoin_enabled", False)

        # 0. 自动胜利信开关关闭时，不触发刷新、点击或跳回
        self.cfg.set("sk_auto_cheer", False)
        lose_ev_off = BattleActionEvent(
            kind="attack",
            url="https://gbf.game.mbga.jp/rest/multiraid/normal_attack_result.json",
            has_win=False,
            is_last_raid=True,
            scenario=[{"cmd": "lose"}],
            raw={"scenario": [{"cmd": "lose"}]},
            has_lose=True,
            raid_id="47600126028",
        )
        self.sk._on_battle_action(lose_ev_off)  # noqa: SLF001
        self.assertFalse(lose_ev_off.claimed)
        self.assertEqual(self.fake.calls, [])

        # 1. 开启「自动胜利信」→ 收到 cmd="lose" 自动触发一次 F5（350~650ms）弹出应援窗
        self.cfg.set("sk_auto_cheer", True)
        lose_ev = BattleActionEvent(
            kind="attack",
            url="https://gbf.game.mbga.jp/rest/multiraid/normal_attack_result.json",
            has_win=False,
            is_last_raid=True,
            scenario=[{"cmd": "lose"}],
            raw={"scenario": [{"cmd": "lose"}]},
            has_lose=True,
            raid_id="47600126028",
        )
        self.sk._on_battle_action(lose_ev)  # noqa: SLF001
        self.assertTrue(lose_ev.claimed)
        deadline = time.monotonic() + 1.2
        while not any(m == "Page.reload" for m, _ in self.fake.calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(sum(1 for m, _ in self.fake.calls if m == "Page.reload"), 1)
        # 模拟 F5 刷新落地完成（解除 Navigator 0.5s 导航护栏）
        self.nav.cancel_pending()

        # 2. 刷新后出现「参戦メンバーの応援」弹窗 → 无需启动 SuperKey，自动点击 cheerBtn 一次（2s 冷却防连点）
        self.fake.calls.clear()
        cheer_info = {
            "page": "raid",
            "hash": raid_hash,
            "href": raid_url,
            "popupHeader": "参戦メンバーの応援",
            "popupBody": "このマルチバトルの参戦メンバーを応援することで、残りのメンバーに以下の強化効果が得られます。",
            "cheerBtn": {"x": 220, "y": 460, "w": 160, "h": 44, "cls": "btn-cheer"},
            "ready": False,
            "char0Hp": 0,
            "vw": 600,
            "vh": 800,
        }
        self.sk.on_page_info(cheer_info)
        self.sk.on_page_info(cheer_info)  # 2s 冷却期内不重复点
        clicks = [p for m, p in self.fake.calls if m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed"]
        self.assertEqual(len(clicks), 1)
        self.assertEqual(self.sk.stats["cheers"], 1)

        # 3. 出现「応援 / 応援しました！」确认弹窗 → 记录 raid_id 并直接跳回河道
        self.fake.calls.clear()
        done_info = {
            "page": "raid",
            "hash": raid_hash,
            "href": raid_url,
            "popupHeader": "応援",
            "popupBody": "このマルチバトルの参戦メンバーを応援しました！ エリクシールを使用して再挑戦するか、他のメンバーが勝利するのを待ち、報酬を確認しましょう！",
            "cheerBtn": None,
            "ready": False,
            "char0Hp": 0,
            "vw": 600,
            "vh": 800,
        }
        self.sk.on_page_info(done_info)
        navs = [p.get("url", "") for m, p in self.fake.calls if m == "Page.navigate"]
        self.assertEqual(navs, ["https://gbf.game.mbga.jp/#quest/assist"])
        self.assertTrue(self.sk._is_raid_cheered("47600126028"))  # noqa: SLF001

        # 4. 防重复机制：手动重新回到同一个 raid_id，不再重复 F5 / 不再重复点应援 / 不再自动跳走
        self.nav.cancel_pending()
        self.fake.calls.clear()
        self.fake.cur_hash = raid_hash
        self.sess.update_location(url=raid_url)
        self.sk._last_cheer_click_at = 0.0  # noqa: SLF001
        lose_ev_dup = BattleActionEvent(
            kind="attack",
            url="https://gbf.game.mbga.jp/rest/multiraid/normal_attack_result.json",
            has_win=False,
            is_last_raid=True,
            scenario=[{"cmd": "lose"}],
            raw={"scenario": [{"cmd": "lose"}]},
            has_lose=True,
            raid_id="47600126028",
        )
        self.sk._on_battle_action(lose_ev_dup)  # noqa: SLF001
        self.sk.on_page_info(cheer_info)
        self.sk.on_page_info(done_info)
        self.assertFalse(lose_ev_dup.claimed)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.sk.stats["cheers"], 1)

        # 5. 安全红线：即使开启 SuperKey，出现「コンティニュー」（大红续关弹窗）时绝不产生任何点击
        self.sk.enabled = True
        self.fake.calls.clear()
        continue_info = {
            "page": "raid",
            "hash": raid_hash,
            "href": raid_url,
            "popupHeader": "コンティニュー",
            "popupBody": "エリクシールを使用して再戦しますか？",
            "cheerBtn": {"x": 220, "y": 460, "w": 160, "h": 44, "cls": "btn-usual-ok"},
            "attack": {"x": 300, "y": 500, "w": 100, "h": 50},
            "ready": False,
            "char0Hp": 0,
            "vw": 600,
            "vh": 800,
        }
        self.sk.on_page_info(continue_info)
        self.assertEqual(self.fake.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
