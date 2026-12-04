"""肝度统计、raidId 严格去重、UTC+9 周期聚合、旧版 JSON 兼容导入与统一出货通知单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.image_cache import convert_to_png_gdiplus, item_img_url
from core.logger import LogBus
from core.network_bus import ApiJsonEvent
from core.tray import _make_png_32x32
from modules.farm_stats import FARM_TZ, FarmStatsModule, parse_watch_input


class FarmStatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg = ConfigStore(Path(self._tmp.name) / "config.json")
        self.log = LogBus(console=False)
        self.guard = CaptchaGuard(self.cfg, self.log)
        self.win_notifies: list[tuple[str, str]] = []
        self.farm = FarmStatsModule(
            Path(self._tmp.name) / "farm_stats.json",
            self.cfg,
            self.log,
            self.guard,
            on_win_notify=lambda t, m: self.win_notifies.append((t, m)),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ap_bp_kills_and_strict_raid_id_reward_dedup(self) -> None:
        """同一 raid_id 重复 start.json（F5刷新）不重计击杀；同一 raid_id 多次结算/回看历史绝不重复计掉落。"""
        # 1. AP 成本 + 建房 + 进战（连续两次 start.json 模拟 F5 刷新）
        self.farm.on_api_json(ApiJsonEvent(
            url="https://game.granbluefantasy.jp/quest/quest_data",
            path="/quest/quest_data",
            request_data=json.dumps({"quest_id": 980541}),
            response_data={"action_point": 30},
        ))
        self.farm.on_api_json(ApiJsonEvent(
            url="https://game.granbluefantasy.jp/quest/create_quest",
            path="/quest/create_quest",
            request_data=json.dumps({"quest_id": 980541}),
            response_data={"raid_id": 47592000001},
        ))
        # 重复 create_quest 同一 raid_id 不重复扣 AP
        self.farm.on_api_json(ApiJsonEvent(
            url="https://game.granbluefantasy.jp/quest/create_quest",
            path="/quest/create_quest",
            request_data=json.dumps({"quest_id": 980541}),
            response_data={"raid_id": 47592000001},
        ))
        for _ in range(2):
            self.farm.on_api_json(ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                path="/rest/multiraid/start.json",
                request_data=None,
                response_data={
                    "raid_id": 47592000001,
                    "quest_id": 980541,
                    "boss": {"param": [{"monster": "Lv100 死なない英雄像", "cjs": "enemy_9001001"}]},
                },
            ))

        # 2. 参战多人本 BP 消耗（需真正进战 start.json 才记账，F5 重复 start.json 不重计）
        self.farm.on_request_sent(
            "https://game.granbluefantasy.jp/quest/raid_deck_data_create",
            "/quest/raid_deck_data_create",
            json.dumps({"raid_id": 47592000002, "select_bp": 3}),
        )
        for _ in range(2):
            self.farm.on_api_json(ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                path="/rest/multiraid/start.json",
                request_data=None,
                response_data={
                    "raid_id": 47592000002,
                    "quest_id": 301061,
                    "boss": {"param": [{"monster": "Lv150 プロトバハムート", "cjs": "enemy_7300263"}]},
                },
            ))

        # 3. 同一 raid_id 结算包被主战页、后台收菜页和手动查看历史反复收到 3 次 → 仅首次入账！
        result_payload = {
            "option": {
                "result_data": {
                    "rewards": {
                        "reward_list": {
                            "1": {"0": {"type": "item/article", "id": 79, "thumbnail_img": "79", "name": "バハムートの角", "count": 2}},
                            "11": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}],
                        },
                        "artifact_list": [{"id": 1}],
                    }
                }
            }
        }
        for _ in range(3):
            self.farm.on_api_json(ApiJsonEvent(
                url="https://game.granbluefantasy.jp/resultmulti/content/index/47592000001",
                path="/resultmulti/content/index/47592000001",
                request_data=None,
                response_data=result_payload,
            ))

        agg = self.farm.aggregate("today")
        self.assertEqual(agg["ap"], 30)
        self.assertEqual(agg["bp"], 3)
        self.assertEqual(agg["total_kills"], 2)
        q_by_id = {q["questId"]: q for q in agg["quests"]}
        self.assertEqual(q_by_id["980541"]["bossImgId"], "9001001")
        self.assertEqual(q_by_id["301061"]["count"], 1)
        rw_by_key = {r["key"]: r["count"] for r in agg["rewards"]}
        self.assertEqual(rw_by_key["item/article_79"], 2)
        self.assertEqual(rw_by_key["item/evolution_20004"], 1)
        self.assertEqual(rw_by_key["artifact"], 1)

    def test_bp_accurate_on_reload_eviction_and_ignores_jammed_joins(self) -> None:
        """回归测试：堵车/满员等未进战失败记 0 BP；参战成功秒重载丢失 responseBody 仍通过 requestWillBeSent / hash 精确入账。"""
        # 1. 堵车失败：拿到 raid_deck_data_create 200 弹窗但无 start.json → 0 BP
        self.farm.on_hash_changed("#quest/assist", "#quest/supporter_raid/47599513638/301061/1/3/0/7")
        self.farm.on_request_sent(
            "https://game.granbluefantasy.jp/quest/raid_deck_data_create",
            "/quest/raid_deck_data_create",
            json.dumps({"raid_id": 47599513638, "select_bp": 3}),
        )
        self.farm.on_api_json(ApiJsonEvent(
            url="https://game.granbluefantasy.jp/quest/raid_deck_data_create",
            path="/quest/raid_deck_data_create",
            request_data=json.dumps({"raid_id": 47599513638, "select_bp": 3}),
            response_data={"popup": {"header": "マルチバトル"}},
        ))
        self.assertEqual(self.farm.aggregate("today")["bp"], 0)

        # 2. 参战成功但整页秒重载清空 responseBody（仅有 request_sent + start.json，且战斗中 F5 了 3 次）→ 精确 +3 BP
        self.farm.on_request_sent(
            "https://game.granbluefantasy.jp/quest/raid_deck_data_create",
            "/quest/raid_deck_data_create",
            json.dumps({"raid_id": 47599503331, "select_bp": 3}),
        )
        for _ in range(3):
            self.farm.on_api_json(ApiJsonEvent(
                url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
                path="/rest/multiraid/start.json",
                request_data=None,
                response_data={"raid_id": 47599503331, "quest_id": 301061, "boss": {"param": [{"monster": "Lv150 プロトバハムート"}]}},
            ))
        self.assertEqual(self.farm.aggregate("today")["bp"], 3)

        # 3. 二级兜底：仅通过 #quest/supporter_raid 路由捕获 5 BP 后直接进战 → +5 BP（累计 8 BP）
        self.farm.on_hash_changed("#quest/assist", "#quest/supporter_raid/47599509999/305001/1/5/0/7")
        self.farm.on_api_json(ApiJsonEvent(
            url="https://game.granbluefantasy.jp/rest/multiraid/start.json",
            path="/rest/multiraid/start.json",
            request_data=None,
            response_data={"raid_id": 47599509999, "quest_id": 305001, "boss": {"param": [{"monster": "Lv325 天元たる六色の理"}]}},
        ))
        self.assertEqual(self.farm.aggregate("today")["bp"], 8)

    def test_tarou_url_parse_and_unified_drop_notification(self) -> None:
        """粘贴 GBF 图片链接自动解析 imgId；出货触发 Windows 通知 + 可选 PushDeer 且按 raid_id 仅推一次。"""
        parsed = parse_watch_input(
            "https://prd-game-a-granbluefantasy.akamaized.net/assets/img/sp/assets/item/evolution/m/20004.jpg",
            name="绯绯金",
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["imgId"], "item/evolution/m/20004")
        ok, _ = self.farm.add_watch_item(key=parsed["key"], img_id=parsed["imgId"], name=parsed["name"])
        self.assertTrue(ok)

        self.cfg.set("drop_notify_win_enabled", True)
        self.cfg.set("drop_notify_pushdeer_enabled", True)
        push_mock = MagicMock()
        self.guard.push_async = push_mock  # type: ignore[method-assign]

        ev = ApiJsonEvent(
            url="https://game.granbluefantasy.jp/resultmulti/content/index/47592009999",
            path="/resultmulti/content/index/47592009999",
            request_data=None,
            response_data={
                "option": {
                    "result_data": {
                        "rewards": {
                            "reward_list": {
                                "11": [{"type": "item/evolution", "id": 20004, "thumbnail_img": "20004", "name": "ヒヒイロカネ", "count": 1}]
                            }
                        }
                    }
                }
            },
        )
        # 连续收到两次同一 raid_id，只应弹出 1 次 Windows 通知和 1 次 PushDeer
        self.farm.on_api_json(ev)
        self.farm.on_api_json(ev)
        self.assertEqual(len(self.win_notifies), 1)
        self.assertIn("ヒヒイロカネ", self.win_notifies[0][1])
        push_mock.assert_called_once()

    def test_legacy_hitosi_json_import_and_utc8_calendar_summary(self) -> None:
        """100% 兼容导入旧版 HitosiScript JSON 备份（自动洗掉 count=0 空壳），并按 UTC+8 计算月历与本周/本月。"""
        legacy_backup = {
            "version": 1,
            "exportedAt": "2026-12-01T10:00:00.000Z",
            "farmToday": {
                "date": "2026-12-01",
                "ap": 120,
                "aap": 20,
                "bp": 15,
                "quests": [
                    {"questId": "980541", "ap": 30, "isReplicard": False, "bossImgId": "9001", "bossName": "像", "count": 4},
                    {"questId": "999999", "ap": 0, "isReplicard": False, "bossImgId": "", "bossName": "", "count": 0},
                ],
                "rewards": [{"key": "10_79", "imgId": "item/article/m/79", "count": 8}],
                "raidIds": [],
            },
            "farmHistory": [
                {
                    "date": "2026-11-30",
                    "ap": 60,
                    "aap": 0,
                    "bp": 5,
                    "quests": [{"questId": "301061", "ap": 0, "isReplicard": False, "bossImgId": "3010", "bossName": "大巴", "count": 2}],
                    "rewards": [{"key": "10_79", "imgId": "item/article/m/79", "count": 3}],
                }
            ],
        }
        ok, _ = self.farm.import_backup_json(legacy_backup)
        self.assertTrue(ok)

        # UTC 2026-12-01 16:30 = 北京时间(UTC+8) 2026-12-02 00:30（周三）；本周一为 2026-11-30，本月为 2026-12
        utc_dt = datetime(2026, 12, 1, 16, 30, tzinfo=timezone.utc)
        week_agg = self.farm.aggregate("week", now_dt=utc_dt)
        month_agg = self.farm.aggregate("month", now_dt=utc_dt)
        self.assertEqual(week_agg["today"], "2026-12-02")
        # 本周包含 11-30(60) + 12-01(120) = 180 AP；且 count=0 垃圾条目已被清洗
        self.assertEqual(week_agg["ap"], 180)
        self.assertEqual(len(week_agg["quests"]), 2)
        # 本月仅包含 12-01(120 AP)，不含 11-30
        self.assertEqual(month_agg["ap"], 120)
        # 验证月历汇总接口
        dec_cal = self.farm.get_month_summary(2026, 12)
        self.assertEqual(dec_cal["2026-12-01"]["ap"], 120)
        self.assertEqual(dec_cal["2026-12-01"]["bp"], 15)

    def test_image_cache_url_and_gdiplus_png_output(self) -> None:
        self.assertEqual(
            item_img_url("item/evolution/m/20004"),
            "https://prd-game-a-granbluefantasy.akamaized.net/assets/img/sp/assets/item/evolution/m/20004.jpg",
        )
        out = Path(self._tmp.name) / "cache" / "icon.png"
        self.assertTrue(convert_to_png_gdiplus(_make_png_32x32(), out, max_w=24, max_h=24))
        self.assertEqual(out.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)
