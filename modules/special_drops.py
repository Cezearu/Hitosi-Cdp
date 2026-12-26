"""特殊掉落统计模块（SpecialDropsModule）— 参考 Tarou 的金本/沙漏本掉率追踪 + 出货日期记录。

核心能力：
  1. 双路纯 JSON 采集（零 DOM/XHR 注入）：同时订阅主战斗 Network:main 与后台收菜 Network:collect，
     直接解析 /result(multi)/content/index/<raid_id> 中的 reward_list 箱子键值（"11"=蓝箱、"4"=红箱、"3"=金箱等）；
  2. 持久化 raid_id -> quest_id 备忘表 + settledRaidIds（近 5000 场）严格去重，兼容后台收菜、重启与跨端进战；
  3. 精准出率口径（仿 Tarou 并细化大巴自发红箱）：
     - 蓝箱出货本（大巴 HL / AKX / 大公 HL / 机神六本 / 世界 / 三试炼）：
         蓝箱率 = 蓝箱数 / 总击杀；
         出金/出沙率 = 蓝箱出货数 / 蓝箱数；
         大巴自发红箱出金等非蓝箱出货单独计入 red_target_count（红箱+N），不污染蓝箱出率，但完整记入出货日期记录；
     - 非蓝箱出货本（极巴 / 天元 / 极法 / 超巴 HL / 六龙 / 方阵 3.0 等）：
         出金/出沙率 = 出货数 / 总击杀；有蓝箱的副本仍同时展示蓝箱数与蓝箱率；
     - 垫刀进度文案：未出过 / 上次 X 蓝箱（或场），当前 Y 蓝箱（或场）；
  4. 出货日期记录（UTC+8）：每次出金/出沙自动记录日期时间、副本、掉落物、箱子来源与本次消耗垫刀数；
  5. 完整数据管理：支持勾选显隐与排序、添加自定义副本、手动编辑副本历史基数（便于从 Tarou 迁入数据）、
     手动补录/删除出货日期记录，以及 JSON 备份导入导出。
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from core.logger import LogBus
from core.network_bus import ApiJsonEvent, NetworkBus

__all__ = [
    "SpecialDropsModule",
    "GOLD_BRICK_KEY",
    "ETERNITY_SAND_KEY",
    "SPECIAL_ITEMS",
    "BOX_LABELS",
    "SPECIAL_QUEST_PRESETS",
    "DROP_TZ",
    "box_label",
    "format_drop_notify_body",
]

DROP_TZ = timezone(timedelta(hours=8))  # 北京时间 UTC+8
MAX_DEDUP_IDS = 5000
MAX_RAID_MEMO = 800

GOLD_BRICK_KEY = "17_20004"
ETERNITY_SAND_KEY = "10_215"

SPECIAL_ITEMS: dict[str, dict[str, str]] = {
    GOLD_BRICK_KEY: {
        "key": GOLD_BRICK_KEY,
        "name": "ヒヒイロカネ",
        "short": "金",
        "cn": "绯绯金",
        "img_id": "item/evolution/m/20004",
        "asset": "gold_brick.png",
    },
    ETERNITY_SAND_KEY: {
        "key": ETERNITY_SAND_KEY,
        "name": "刻の流砂",
        "short": "沙漏",
        "cn": "刻之流砂",
        "img_id": "item/article/m/215",
        "asset": "eternity_sand.png",
    },
}

BOX_LABELS: dict[str, str] = {
    "1": "木箱",
    "2": "银箱",
    "3": "金箱",
    "4": "红箱",
    "11": "蓝箱",
    "12": "紫箱",
    "13": "绿箱",
}


def box_label(box: str) -> str:
    b = str(box or "").strip()
    if not b:
        return "未知箱"
    return BOX_LABELS.get(b, f"箱{b}")


_TRAILING_HL_RE = re.compile(r"\s*(?:HL|ＨＬ)$", re.I)


def format_drop_notify_body(rec: dict[str, Any]) -> str:
    """将单条特殊掉落记录格式化为简洁出货文案，例如：'26.12.6，大巴蓝箱出金，42蓝箱'。"""
    raw_date = str(rec.get("date") or "").strip()
    try:
        dt = datetime.strptime(raw_date, "%Y-%m-%d")
        date_short = f"{dt.year % 100}.{dt.month}.{dt.day}"
    except ValueError:
        date_short = raw_date

    q_name = str(rec.get("quest_name") or rec.get("quest_id") or "").strip()
    q_short = _TRAILING_HL_RE.sub("", q_name).strip() or q_name
    b_lbl = box_label(str(rec.get("box") or ""))
    ik = str(rec.get("item_key") or GOLD_BRICK_KEY)
    item_short = SPECIAL_ITEMS.get(ik, SPECIAL_ITEMS[GOLD_BRICK_KEY])["short"]
    cnt = max(1, int(rec.get("count", 1) or 1))
    cnt_suffix = f"x{cnt}" if cnt > 1 else ""

    core = f"{q_short}{b_lbl}出{item_short}{cnt_suffix}"
    tk_val = rec.get("take_count")
    tk_unit = str(rec.get("take_unit") or "").strip()
    if rec.get("counts_for_rate", True) and tk_val is not None and int(tk_val) > 0 and tk_unit:
        return f"{date_short}，{core}，{int(tk_val)}{tk_unit}"
    return f"{date_short}，{core}"


# 预置特殊掉落副本表（quest_id 均已与 data/raid_catalog.json 校验对齐）
# 默认可见（default_visible=True）：大巴 HL / AKX / 大公 HL + 极巴 / 天元 / 极法
SPECIAL_QUEST_PRESETS: list[dict[str, Any]] = [
    # ---- 金本 ----
    {
        "quest_id": "301061",
        "short_name": "大巴 HL",
        "chapter_name": "邂逅、黒銀の翼ＨＬ",
        "boss_names": ["Lv150 プロトバハムート"],
        "target_item_key": GOLD_BRICK_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": True,
        "group": "金本",
    },
    {
        "quest_id": "303251",
        "short_name": "AKX",
        "chapter_name": "崩天、虚空の兆",
        "boss_names": ["Lv200 アーカーシャ"],
        "target_item_key": GOLD_BRICK_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": True,
        "group": "金本",
    },
    {
        "quest_id": "305161",
        "short_name": "大公 HL",
        "chapter_name": "降臨、調停の翼ＨＬ",
        "boss_names": ["Lv200 ジ・オーダー・グランデ"],
        "target_item_key": GOLD_BRICK_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": True,
        "group": "金本",
    },
    {
        "quest_id": "303141",
        "short_name": "超巴 HL",
        "chapter_name": "神撃、究極の竜ＨＬ",
        "boss_names": ["Lv200 アルティメットバハムート"],
        "target_item_key": GOLD_BRICK_KEY,
        "is_blue_box": False,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "金本",
    },
    # ---- 高难沙漏本 ----
    {
        "quest_id": "305311",
        "short_name": "极巴",
        "chapter_name": "神撃せし蒼き究極の竜",
        "boss_names": ["Lv300 スーパーアルティメットバハムート"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": False,
        "is_blue_treasure": False,
        "default_visible": True,
        "group": "高难沙漏本",
    },
    {
        "quest_id": "305491",
        "short_name": "天元",
        "chapter_name": "天元たる六色の理",
        "boss_names": ["Lv325 天元たる六色の理"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": False,
        "is_blue_treasure": False,
        "default_visible": True,
        "group": "高难沙漏本",
    },
    {
        "quest_id": "305581",
        "short_name": "极法",
        "chapter_name": "ダーク・ラプチャー・ゼロ",
        "boss_names": ["Lv325 ルシファー", "ダーク・ラプチャー・ゼロ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": False,
        "is_blue_treasure": False,
        "default_visible": True,
        "group": "高难沙漏本",
    },
    # ---- 机神 / 世界 / 三试炼（蓝箱出沙） ----
    {
        "quest_id": "305381",
        "short_name": "无限 HL",
        "chapter_name": "ムゲンＨＬ",
        "boss_names": ["Lv275 ムゲン"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305391",
        "short_name": "机神 HL",
        "chapter_name": "ディアスポラＨＬ",
        "boss_names": ["Lv275 ディアスポラ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305401",
        "short_name": "齐格飞 HL",
        "chapter_name": "ジークフリートＨＬ",
        "boss_names": ["Lv275 ジークフリート"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305411",
        "short_name": "七剑 HL",
        "chapter_name": "シエテＨＬ",
        "boss_names": ["Lv275 シエテ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305421",
        "short_name": "宇宙 HL",
        "chapter_name": "コスモスＨＬ",
        "boss_names": ["Lv275 コスモス"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305431",
        "short_name": "阿加斯提亚 HL",
        "chapter_name": "アガスティアＨＬ",
        "boss_names": ["Lv275 アガスティア"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305571",
        "short_name": "世界 HL",
        "chapter_name": "ザ・ワールドＨＬ",
        "boss_names": ["Lv250 ザ・ワールド"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305661",
        "short_name": "武极试炼",
        "chapter_name": "武極の試練",
        "boss_names": ["Lv275 武極の試練"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305671",
        "short_name": "魔星试炼",
        "chapter_name": "魔星の試練",
        "boss_names": ["Lv275 魔星の試練"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    {
        "quest_id": "305681",
        "short_name": "神匠试炼",
        "chapter_name": "神匠の試練",
        "boss_names": ["Lv275 神匠の試練"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": True,
        "default_visible": False,
        "group": "机神 / 试炼蓝箱沙",
    },
    # ---- 常规沙漏本（金箱出沙，按场算率；保留蓝箱率展示） ----
    {
        "quest_id": "305191",
        "short_name": "火龙 HL",
        "chapter_name": "ウィルナスＨＬ",
        "boss_names": ["Lv200 ウィルナス"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305201",
        "short_name": "水龙 HL",
        "chapter_name": "ワムデュスＨＬ",
        "boss_names": ["Lv200 ワムデュス"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305211",
        "short_name": "土龙 HL",
        "chapter_name": "ガレヲンＨＬ",
        "boss_names": ["Lv200 ガレヲン"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305221",
        "short_name": "风龙 HL",
        "chapter_name": "イーウィヤＨＬ",
        "boss_names": ["Lv200 イーウィヤ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305231",
        "short_name": "光龙 HL",
        "chapter_name": "ル・オーＨＬ",
        "boss_names": ["Lv200 ル・オー"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305241",
        "short_name": "暗龙 HL",
        "chapter_name": "フェディエルＨＬ",
        "boss_names": ["Lv200 フェディエル"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305611",
        "short_name": "火方 3.0",
        "chapter_name": "コロッサス・イラマグナＨＬ",
        "boss_names": ["Lv200 コロッサス・イラマグナ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305631",
        "short_name": "水方 3.0",
        "chapter_name": "リヴァイアサン・マレマグナＨＬ",
        "boss_names": ["Lv200 リヴァイアサン・マレマグナ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305641",
        "short_name": "土方 3.0",
        "chapter_name": "ユグドラシル・アルボスマグナＨＬ",
        "boss_names": ["Lv200 ユグドラシル・アルボスマグナ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305601",
        "short_name": "风方 3.0",
        "chapter_name": "ティアマト・アウラマグナＨＬ",
        "boss_names": ["Lv200 ティアマト・アウラマグナ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305591",
        "short_name": "光方 3.0",
        "chapter_name": "シュヴァリエ・クレドマグナＨＬ",
        "boss_names": ["Lv200 シュヴァリエ・クレドマグナ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305621",
        "short_name": "暗方 3.0",
        "chapter_name": "セレスト・アーテルマグナＨＬ",
        "boss_names": ["Lv200 セレスト・アーテルマグナ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305321",
        "short_name": "火埃及",
        "chapter_name": "アトゥムＨＬ",
        "boss_names": ["Lv120 アトゥム"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305331",
        "short_name": "水埃及",
        "chapter_name": "テフヌトＨＬ",
        "boss_names": ["Lv120 テフヌト"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305341",
        "short_name": "土埃及",
        "chapter_name": "ベンヌＨＬ",
        "boss_names": ["Lv120 ベンヌ"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305351",
        "short_name": "风埃及",
        "chapter_name": "ラーＨＬ",
        "boss_names": ["Lv120 ラー"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305361",
        "short_name": "光埃及",
        "chapter_name": "ホルスＨＬ",
        "boss_names": ["Lv120 ホルス"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
    {
        "quest_id": "305371",
        "short_name": "暗埃及",
        "chapter_name": "オシリスＨＬ",
        "boss_names": ["Lv120 オシリス"],
        "target_item_key": ETERNITY_SAND_KEY,
        "is_blue_box": True,
        "is_blue_treasure": False,
        "default_visible": False,
        "group": "常规沙漏本",
    },
]

_START_PATH_RE = re.compile(r"/rest/(?:raid|multiraid)/start\.json", re.I)
_RESULT_INDEX_ID_RE = re.compile(r"/result(?:multi)?/content/(?:index|skip_raid)/(\d+)", re.I)
_SUPPORTER_RAID_RE = re.compile(r"#quest/supporter_raid/(\d+)/(\d+)", re.I)
_URL_QID_RE = re.compile(r"(?:quest_id=|supporter(?:_[a-z]+)?/(?:\d+/)?)(\d+)", re.I)
_HTML_DATA_QID_RE = re.compile(r'data-quest-id=["\'](\d+)["\']', re.I)
_HTML_QUEST_NAME_RE = re.compile(
    r'class=["\'][^"\']*\b(?:txt-enemy-name|txt-quest-name|prt-quest-title)\b[^"\']*["\'][^>]*>(.*?)</',
    re.I | re.S,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _iter_reward_group(group: Any) -> list[tuple[str, dict[str, Any]]]:
    """兼容 GBF reward_list 中分组既是 dict 又是 list 的两种 JSON 结构。"""
    out: list[tuple[str, dict[str, Any]]] = []
    if isinstance(group, dict):
        for k, v in group.items():
            if isinstance(v, dict):
                out.append((str(k), v))
    elif isinstance(group, list):
        for idx, v in enumerate(group):
            if isinstance(v, dict):
                out.append((str(idx), v))
    return out


def _match_special_item(item: dict[str, Any], fallback_key: str = "") -> str:
    """识别 GBF reward_list 单个物品是否为金（17_20004）或沙漏（10_215）。"""
    i_type = str(item.get("type", "") or "").strip().lower()
    i_id = str(item.get("id", "") if item.get("id") is not None else "").strip()
    thumb = str(item.get("thumbnail_img", "") or "").strip()
    name = str(item.get("name", "") or "").strip()
    fk = str(fallback_key or "").strip()

    if (
        (i_type == "item/evolution" and (i_id == "20004" or thumb == "20004"))
        or fk in (GOLD_BRICK_KEY, "item/evolution_20004")
        or "ヒヒイロカネ" in name
    ):
        return GOLD_BRICK_KEY

    if (
        (i_type == "item/article" and (i_id == "215" or thumb == "215"))
        or fk in (ETERNITY_SAND_KEY, "item/article_215")
        or "刻の流砂" in name
    ):
        return ETERNITY_SAND_KEY

    return ""


def _make_empty_stat() -> dict[str, Any]:
    return {
        "total": 0,
        "blue_chest": 0,
        "target_count": 0,
        "red_target_count": 0,
        "other_target_count": 0,
        "last_drop_take": 0,
        "last_drop_count": 0,
        "last_drop_date": "",
    }


def _calc_ratio(num: int, den: int) -> float:
    if den <= 0:
        return 0.0
    return round((num / den) * 100.0, 2)


def _format_progress_msg(
    *,
    target_item_key: str,
    target_count: int,
    is_blue_treasure: bool,
    last_drop_take: int,
    last_drop_count: int,
) -> str:
    item_meta = SPECIAL_ITEMS.get(target_item_key, {})
    item_short = item_meta.get("short", "目标")
    unit = "蓝箱" if is_blue_treasure else "场"
    if target_count <= 0:
        if last_drop_count > 0:
            return f"还未出过{item_short} · 已垫{last_drop_count}{unit}"
        return f"还未出过{item_short}"
    prefix = f"上次{last_drop_take}{unit}，" if last_drop_take > 0 else ""
    return f"{prefix}当前{last_drop_count}{unit}"


def _extract_result_quest_meta(
    res: dict[str, Any],
    opt: dict[str, Any],
    rd: dict[str, Any],
) -> tuple[str, str]:
    """从结算响应 JSON 与可选 HTML 片段提取 (quest_id, quest_or_boss_name)。"""
    qid = ""
    for cand in (
        rd.get("quest_id"),
        opt.get("quest_id"),
        res.get("quest_id"),
        (rd.get("quest") or {}).get("quest_id") if isinstance(rd.get("quest"), dict) else None,
        (rd.get("quest_info") or {}).get("quest_id") if isinstance(rd.get("quest_info"), dict) else None,
    ):
        s = str(cand or "").strip()
        if s.isdigit():
            qid = s
            break

    if not qid:
        for url_cand in (rd.get("url"), rd.get("back_url"), opt.get("back_link"), res.get("url")):
            m = _URL_QID_RE.search(str(url_cand or ""))
            if m:
                qid = m.group(1)
                break

    name = ""
    for name_cand in (
        rd.get("chapter_name"),
        rd.get("quest_name"),
        rd.get("enemy_name"),
        rd.get("boss_name"),
        opt.get("chapter_name"),
        opt.get("quest_name"),
    ):
        s = str(name_cand or "").strip()
        if s:
            name = s
            break

    raw_html = res.get("data")
    if isinstance(raw_html, str) and raw_html and (not qid or not name):
        decoded = unquote(raw_html) if "%" in raw_html else raw_html
        if not qid:
            m_q = _HTML_DATA_QID_RE.search(decoded) or _URL_QID_RE.search(decoded)
            if m_q:
                qid = m_q.group(1)
        if not name:
            m_nm = _HTML_QUEST_NAME_RE.search(decoded)
            if m_nm:
                cleaned = _HTML_TAG_RE.sub("", m_nm.group(1)).strip()
                if cleaned:
                    name = cleaned

    return qid, name


class SpecialDropsModule:
    """特殊掉落（金本 / 沙漏本）统计与出货日期记录模块。"""

    def __init__(
        self,
        data_path: str | Path,
        logger: LogBus,
        *,
        raid_db: Any = None,
    ) -> None:
        self.data_path = Path(data_path)
        self.log = logger
        self._raid_db = raid_db

        self._lock = threading.RLock()
        self._version = 0

        # 副本配置列表（保留顺序，含预置 + 用户自定义副本）
        self._quest_configs: list[dict[str, Any]] = []
        # 副本累计统计：quest_id -> stat dict
        self._quest_stats: dict[str, dict[str, Any]] = {}
        # 出货日期记录（按 timestamp 降序）
        self._drop_records: list[dict[str, Any]] = []
        # 持久化去重表 & raid_id -> quest 元数据备忘
        self._settled_raid_ids: list[str] = []
        self._settled_set: set[str] = set()
        self._raid_memo: dict[str, dict[str, str]] = {}

        self._watched_networks: list[NetworkBus] = []

        self._init_default_configs()
        self.load()

    def _init_default_configs(self) -> None:
        self._quest_configs = []
        for p in SPECIAL_QUEST_PRESETS:
            self._quest_configs.append({
                "quest_id": str(p["quest_id"]),
                "short_name": str(p["short_name"]),
                "chapter_name": str(p["chapter_name"]),
                "boss_names": list(p.get("boss_names") or []),
                "target_item_key": str(p["target_item_key"]),
                "is_blue_box": bool(p["is_blue_box"]),
                "is_blue_treasure": bool(p["is_blue_treasure"]),
                "visible": bool(p["default_visible"]),
                "group": str(p.get("group") or "其它"),
                "custom": False,
            })

    @property
    def data_version(self) -> int:
        return self._version

    # ---------------- external wiring ----------------

    def attach_network(self, network: NetworkBus) -> None:
        if network not in self._watched_networks:
            self._watched_networks.append(network)
            network.subscribe_api_json(self.on_api_json)
            network.subscribe_request_sent(self.on_request_sent)
            network.session.add_hash_listener(self.on_hash_changed)

    def _remember_raid_memo(
        self,
        raid_id: str,
        *,
        quest_id: str = "",
        chapter_name: str = "",
        boss_name: str = "",
    ) -> None:
        rid = str(raid_id or "").strip()
        if not rid:
            return
        with self._lock:
            cur = self._raid_memo.get(rid) or {}
            qid = str(quest_id or "").strip() or cur.get("quest_id", "")
            cname = str(chapter_name or "").strip() or cur.get("chapter_name", "")
            bname = str(boss_name or "").strip() or cur.get("boss_name", "")
            self._raid_memo[rid] = {
                "quest_id": qid,
                "chapter_name": cname,
                "boss_name": bname,
            }
            if len(self._raid_memo) > MAX_RAID_MEMO:
                # 淘汰最早加入的 150 条
                for old_k in list(self._raid_memo.keys())[:150]:
                    self._raid_memo.pop(old_k, None)

    def remember_unclaimed_raids(self, items: list[dict[str, str]]) -> None:
        """接收 AutoCollectModule 未领取列表 DOM 提取的元数据。"""
        if not items:
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            rid = str(it.get("raidId") or it.get("raid_id") or "").strip()
            if not rid:
                continue
            self._remember_raid_memo(
                rid,
                quest_id=str(it.get("questId") or it.get("quest_id") or "").strip(),
                chapter_name=str(it.get("chapterName") or it.get("chapter_name") or "").strip(),
            )

    def on_request_sent(self, url: str, path: str, post_data: str | None) -> None:
        if not post_data:
            return
        if "/quest/raid_deck_data_create" in (path or ""):
            try:
                req = json.loads(post_data)
            except ValueError:
                return
            if isinstance(req, dict):
                rid = str(req.get("raid_id") or "").strip()
                qid = str(req.get("quest_id") or "").strip()
                if rid and qid.isdigit():
                    self._remember_raid_memo(rid, quest_id=qid)

    def on_hash_changed(self, old_hash: str, new_hash: str) -> None:
        m = _SUPPORTER_RAID_RE.search(new_hash or "")
        if m:
            self._remember_raid_memo(m.group(1), quest_id=m.group(2))

    # ---------------- persistence ----------------

    def load(self) -> None:
        with self._lock:
            if not self.data_path.exists():
                return
            try:
                raw = json.loads(self.data_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError(f"顶层应为 JSON 对象，实际为 {type(raw).__name__}")

                # 1. 恢复副本配置（合并新增预置副本，保留用户的显隐、排序与自定义副本）
                preset_by_id = {str(p["quest_id"]): p for p in SPECIAL_QUEST_PRESETS}
                saved_cfgs = raw.get("questConfigs")
                new_cfgs = self._quest_configs
                if isinstance(saved_cfgs, list) and saved_cfgs:
                    merged: list[dict[str, Any]] = []
                    seen: set[str] = set()
                    for c in saved_cfgs:
                        if not isinstance(c, dict):
                            continue
                        qid = str(c.get("quest_id") or "").strip()
                        if not qid or qid in seen:
                            continue
                        seen.add(qid)
                        if qid in preset_by_id:
                            p = preset_by_id[qid]
                            merged.append({
                                "quest_id": qid,
                                "short_name": str(c.get("short_name") or p["short_name"]),
                                "chapter_name": str(p["chapter_name"]),
                                "boss_names": list(p.get("boss_names") or []),
                                "target_item_key": str(p["target_item_key"]),
                                "is_blue_box": bool(p["is_blue_box"]),
                                "is_blue_treasure": bool(p["is_blue_treasure"]),
                                "visible": bool(c.get("visible", p["default_visible"])),
                                "group": str(p.get("group") or "其它"),
                                "custom": False,
                            })
                        else:
                            t_key = str(c.get("target_item_key") or GOLD_BRICK_KEY)
                            if t_key not in SPECIAL_ITEMS:
                                t_key = GOLD_BRICK_KEY
                            merged.append({
                                "quest_id": qid,
                                "short_name": str(c.get("short_name") or f"副本 {qid}"),
                                "chapter_name": str(c.get("chapter_name") or ""),
                                "boss_names": list(c.get("boss_names") or []),
                                "target_item_key": t_key,
                                "is_blue_box": bool(c.get("is_blue_box", False)),
                                "is_blue_treasure": bool(c.get("is_blue_treasure", False)),
                                "visible": bool(c.get("visible", True)),
                                "group": str(c.get("group") or "自定义"),
                                "custom": True,
                            })
                    # 补入版本新增的预置副本
                    for p in SPECIAL_QUEST_PRESETS:
                        qid = str(p["quest_id"])
                        if qid not in seen:
                            merged.append({
                                "quest_id": qid,
                                "short_name": str(p["short_name"]),
                                "chapter_name": str(p["chapter_name"]),
                                "boss_names": list(p.get("boss_names") or []),
                                "target_item_key": str(p["target_item_key"]),
                                "is_blue_box": bool(p["is_blue_box"]),
                                "is_blue_treasure": bool(p["is_blue_treasure"]),
                                "visible": bool(p["default_visible"]),
                                "group": str(p.get("group") or "其它"),
                                "custom": False,
                            })
                    new_cfgs = merged

                # 2. 恢复副本统计计数
                new_stats = self._quest_stats
                saved_stats = raw.get("questStats")
                if isinstance(saved_stats, dict):
                    new_stats = {}
                    for qid, st in saved_stats.items():
                        if not isinstance(st, dict):
                            continue
                        new_stats[str(qid)] = {
                            "total": max(0, int(st.get("total", 0) or 0)),
                            "blue_chest": max(0, int(st.get("blue_chest", 0) or 0)),
                            "target_count": max(0, int(st.get("target_count", 0) or 0)),
                            "red_target_count": max(0, int(st.get("red_target_count", 0) or 0)),
                            "other_target_count": max(0, int(st.get("other_target_count", 0) or 0)),
                            "last_drop_take": max(0, int(st.get("last_drop_take", 0) or 0)),
                            "last_drop_count": max(0, int(st.get("last_drop_count", 0) or 0)),
                            "last_drop_date": str(st.get("last_drop_date", "") or ""),
                        }

                # 3. 恢复出货日期记录
                new_records = self._drop_records
                saved_records = raw.get("dropRecords")
                if isinstance(saved_records, list):
                    cleaned_rec: list[dict[str, Any]] = []
                    for rec in saved_records:
                        if not isinstance(rec, dict) or not rec.get("date"):
                            continue
                        cleaned_rec.append(self._normalize_record(rec))
                    cleaned_rec.sort(key=lambda r: (str(r.get("date", "")), str(r.get("time", "")), int(r.get("timestamp", 0))), reverse=True)
                    new_records = cleaned_rec

                # 4. 恢复去重表与 raid 备忘
                s_ids = [str(x) for x in (raw.get("settledRaidIds") or []) if x][-MAX_DEDUP_IDS:]
                new_memo = self._raid_memo
                memo = raw.get("raidMemo")
                if isinstance(memo, dict):
                    new_memo = {}
                    for rid, m in list(memo.items())[-MAX_RAID_MEMO:]:
                        if isinstance(m, dict):
                            new_memo[str(rid)] = {
                                "quest_id": str(m.get("quest_id") or ""),
                                "chapter_name": str(m.get("chapter_name") or ""),
                                "boss_name": str(m.get("boss_name") or ""),
                            }

                self._quest_configs = new_cfgs
                self._quest_stats = new_stats
                self._drop_records = new_records
                self._settled_raid_ids = s_ids
                self._settled_set = set(s_ids)
                self._raid_memo = new_memo
            except (OSError, ValueError, TypeError) as exc:
                from core.config import backup_corrupt_file

                bak = backup_corrupt_file(self.data_path)
                bak_note = f"（已隔离备份至 {bak.name}）" if bak is not None else ""
                self.log.warn("SpecialDrops", f"读取特殊掉落统计失败，使用默认状态{bak_note}: {exc}")
                return

    def save(self) -> None:
        with self._lock:
            self.data_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "questConfigs": self._quest_configs,
                "questStats": self._quest_stats,
                "dropRecords": self._drop_records,
                "settledRaidIds": self._settled_raid_ids[-MAX_DEDUP_IDS:],
                "raidMemo": self._raid_memo,
            }
            tmp = self.data_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.data_path)
            self._version += 1

    @staticmethod
    def _normalize_record(rec: dict[str, Any]) -> dict[str, Any]:
        ik = str(rec.get("item_key") or GOLD_BRICK_KEY)
        if ik not in SPECIAL_ITEMS:
            ik = GOLD_BRICK_KEY
        tk_raw = rec.get("take_count")
        take_count = int(tk_raw) if tk_raw is not None and str(tk_raw).lstrip("-").isdigit() else None
        return {
            "id": str(rec.get("id") or uuid.uuid4().hex[:12]),
            "date": str(rec.get("date") or ""),
            "time": str(rec.get("time") or "00:00:00"),
            "timestamp": int(rec.get("timestamp", 0) or 0),
            "quest_id": str(rec.get("quest_id") or ""),
            "quest_name": str(rec.get("quest_name") or ""),
            "item_key": ik,
            "box": str(rec.get("box") or "11"),
            "count": max(1, int(rec.get("count", 1) or 1)),
            "take_count": take_count,
            "take_unit": str(rec.get("take_unit") or ""),
            "counts_for_rate": bool(rec.get("counts_for_rate", True)),
            "raid_id": str(rec.get("raid_id") or ""),
            "manual": bool(rec.get("manual", False)),
            "note": str(rec.get("note") or ""),
        }

    # ---------------- internal lookup helpers ----------------

    def _get_quest_config_unlocked(self, quest_id: str) -> dict[str, Any] | None:
        qid = str(quest_id or "").strip()
        for c in self._quest_configs:
            if c["quest_id"] == qid:
                return c
        return None

    def _get_or_create_stat_unlocked(self, quest_id: str) -> dict[str, Any]:
        qid = str(quest_id or "").strip()
        if qid not in self._quest_stats:
            self._quest_stats[qid] = _make_empty_stat()
        return self._quest_stats[qid]

    def _record_settled_id_unlocked(self, raid_id: str) -> None:
        self._settled_raid_ids.append(raid_id)
        self._settled_set.add(raid_id)
        if len(self._settled_raid_ids) > MAX_DEDUP_IDS:
            old = self._settled_raid_ids.pop(0)
            if old not in self._settled_raid_ids:
                self._settled_set.discard(old)

    def _resolve_quest_id_unlocked(
        self,
        raid_id: str,
        res: dict[str, Any],
        opt: dict[str, Any],
        rd: dict[str, Any],
    ) -> tuple[str, str]:
        """解析结算场次的 (quest_id, display_name)。"""
        memo = self._raid_memo.pop(raid_id, None) or {}
        qid = str(memo.get("quest_id") or "").strip()
        name = str(memo.get("chapter_name") or memo.get("boss_name") or "").strip()

        ext_qid, ext_name = _extract_result_quest_meta(res, opt, rd)
        if not qid and ext_qid:
            qid = ext_qid
        if not name and ext_name:
            name = ext_name

        # 1. 若已有 quest_id，优先返回预置/自定义简称
        if qid:
            cfg = self._get_quest_config_unlocked(qid)
            if cfg is not None:
                return qid, cfg["short_name"]
            if self._raid_db is not None:
                entry = self._raid_db.get(qid)
                if entry is not None:
                    return qid, str(entry.chapter_name or name or qid)
            return qid, name or qid

        # 2. 按名称匹配预置/自定义副本
        if name:
            for c in self._quest_configs:
                if name == c["chapter_name"] or name == c["short_name"] or name in (c.get("boss_names") or []):
                    return c["quest_id"], c["short_name"]
            # 3. 退回 RaidCatalog 匹配
            if self._raid_db is not None:
                entry = self._raid_db.find_by_chapter_name(name) or self._raid_db.find_by_boss_name(name)
                if entry is not None and entry.quest_id:
                    eqid = str(entry.quest_id)
                    cfg = self._get_quest_config_unlocked(eqid)
                    if cfg is not None:
                        return eqid, cfg["short_name"]
                    return eqid, str(entry.chapter_name or name)

        return "", name

    # ---------------- API event ingestion ----------------

    def on_api_json(self, ev: ApiJsonEvent, *, now_dt: datetime | None = None) -> None:
        """监听双路 NetworkBus 白名单 JSON，捕获战斗元数据与结算特殊掉落。"""
        url = ev.url or ""
        path = ev.path or ""
        res = ev.response_data
        req_raw = ev.request_data
        if not isinstance(res, dict):
            return

        req: dict[str, Any] | None = None
        if isinstance(req_raw, str) and req_raw.strip():
            try:
                parsed = json.loads(req_raw)
                if isinstance(parsed, dict):
                    req = parsed
            except ValueError:
                req = None
        elif isinstance(req_raw, dict):
            req = req_raw

        # 1. 自发建房 /quest/create_quest
        if "/quest/create_quest" in path and req is not None:
            qid = str(req.get("quest_id") or "").strip()
            rid = str(res.get("raid_id") or "").strip()
            if rid and qid.isdigit():
                self._remember_raid_memo(rid, quest_id=qid)
            return

        # 2. 进战 /rest/(raid|multiraid)/start.json
        if _START_PATH_RE.search(path):
            rid = str(res.get("raid_id") or "").strip()
            qid = str(res.get("quest_id") or "").strip()
            boss_name = ""
            boss = res.get("boss") or {}
            params = boss.get("param") if isinstance(boss, dict) else None
            if isinstance(params, list) and params and isinstance(params[0], dict):
                boss_name = str(params[0].get("monster") or "").strip()
            if rid and (qid or boss_name):
                self._remember_raid_memo(rid, quest_id=qid, boss_name=boss_name)
            return

        # 3. 未领取列表 /quest/unclaimed_reward
        if "/quest/unclaimed_reward" in path:
            lst = res.get("list")
            if isinstance(lst, list):
                for b in lst:
                    if not isinstance(b, dict):
                        continue
                    rid = str(b.get("raid_id") or "").strip()
                    cname = str(b.get("chapter_name") or "").strip()
                    qid = str(b.get("quest_id") or "").strip()
                    if rid and (qid or cname):
                        self._remember_raid_memo(rid, quest_id=qid, chapter_name=cname)
            return

        # 4. 战斗结算（排除 /empty 与历史详情 /detail/）
        if "/empty" in path or "/detail/" in path:
            return
        if not _RESULT_INDEX_ID_RE.search(path) and not _RESULT_INDEX_ID_RE.search(url):
            return

        opt = res.get("option")
        rd = opt.get("result_data") if isinstance(opt, dict) else None
        if not isinstance(rd, dict) or not isinstance(rd.get("rewards"), dict):
            return
        rewards_obj = rd["rewards"]
        reward_list = rewards_obj.get("reward_list")
        artifact_list = rewards_obj.get("artifact_list")
        has_any = bool(reward_list) or (isinstance(artifact_list, list) and len(artifact_list) > 0)
        if not has_any:
            return

        m = _RESULT_INDEX_ID_RE.search(path) or _RESULT_INDEX_ID_RE.search(url)
        rid_str = m.group(1) if m else str(res.get("raid_id") or rd.get("raid_id") or "").strip()
        if not rid_str:
            return
        if any(net.is_trial_raid(rid_str) for net in self._watched_networks):
            return

        tz_now = (now_dt or datetime.now(timezone.utc)).astimezone(DROP_TZ)
        date_str = tz_now.strftime("%Y-%m-%d")
        time_str = tz_now.strftime("%H:%M:%S")
        ts_val = int(tz_now.timestamp())

        dirty = False
        log_msgs: list[str] = []

        with self._lock:
            if rid_str in self._settled_set:
                return
            self._record_settled_id_unlocked(rid_str)

            quest_id, quest_name = self._resolve_quest_id_unlocked(rid_str, res, opt, rd)

            # 解析所有箱子：是否有蓝箱 + 所有金/沙漏掉落
            has_blue_chest = False
            found_drops: list[tuple[str, str, int]] = []  # (item_key, box_str, count)
            if isinstance(reward_list, dict):
                for box_k, group in reward_list.items():
                    box_str = str(box_k)
                    items_in_box = _iter_reward_group(group)
                    if box_str == "11" and any(int(it.get("count", 0) or 0) > 0 for _, it in items_in_box):
                        has_blue_chest = True
                    for fallback_k, item in items_in_box:
                        cnt = int(item.get("count", 0) or 0)
                        if cnt <= 0:
                            continue
                        sp_key = _match_special_item(item, fallback_k)
                        if sp_key:
                            found_drops.append((sp_key, box_str, cnt))

            q_cfg = self._get_quest_config_unlocked(quest_id) if quest_id else None

            if q_cfg is not None:
                dirty = True
                st = self._get_or_create_stat_unlocked(quest_id)
                st["total"] = int(st.get("total", 0)) + 1
                if has_blue_chest:
                    st["blue_chest"] = int(st.get("blue_chest", 0)) + 1

                target_key = q_cfg["target_item_key"]
                is_blue_treasure = bool(q_cfg["is_blue_treasure"])

                if is_blue_treasure:
                    # 蓝箱出货口径（大巴 HL / AKX / 大公 HL / 机神六本 / 世界 / 三试炼）
                    if has_blue_chest:
                        st["last_drop_count"] = int(st.get("last_drop_count", 0)) + 1

                    blue_target_drops = [d for d in found_drops if d[0] == target_key and d[1] == "11"]
                    other_target_drops = [d for d in found_drops if d[0] == target_key and d[1] != "11"]
                    non_target_drops = [d for d in found_drops if d[0] != target_key]

                    if blue_target_drops:
                        take = int(st.get("last_drop_count", 0))
                        total_blue_cnt = sum(c for _, _, c in blue_target_drops)
                        st["target_count"] = int(st.get("target_count", 0)) + total_blue_cnt
                        st["last_drop_take"] = take
                        st["last_drop_count"] = 0
                        st["last_drop_date"] = date_str
                        for i_key, b_str, cnt in blue_target_drops:
                            rec = self._normalize_record({
                                "date": date_str,
                                "time": time_str,
                                "timestamp": ts_val,
                                "quest_id": quest_id,
                                "quest_name": q_cfg["short_name"],
                                "item_key": i_key,
                                "box": b_str,
                                "count": cnt,
                                "take_count": take,
                                "take_unit": "蓝箱",
                                "counts_for_rate": True,
                                "raid_id": rid_str,
                            })
                            self._drop_records.insert(0, rec)
                            log_msgs.append(
                                f"★ {q_cfg['short_name']} 蓝箱出{SPECIAL_ITEMS[i_key]['short']} x{cnt}！"
                                f"（本次消耗 {take} 蓝箱，raid={rid_str}）"
                            )

                    # 非蓝箱同目标出货（典型：大巴 HL 自发红箱金）：不污染蓝箱出率，单独计数并完整记录出货日期
                    for i_key, b_str, cnt in other_target_drops:
                        if b_str == "4":
                            st["red_target_count"] = int(st.get("red_target_count", 0)) + cnt
                        else:
                            st["other_target_count"] = int(st.get("other_target_count", 0)) + cnt
                        if not st.get("last_drop_date") or date_str >= str(st["last_drop_date"]):
                            st["last_drop_date"] = date_str
                        rec = self._normalize_record({
                            "date": date_str,
                            "time": time_str,
                            "timestamp": ts_val,
                            "quest_id": quest_id,
                            "quest_name": q_cfg["short_name"],
                            "item_key": i_key,
                            "box": b_str,
                            "count": cnt,
                            "take_count": None,
                            "take_unit": box_label(b_str),
                            "counts_for_rate": False,
                            "raid_id": rid_str,
                        })
                        self._drop_records.insert(0, rec)
                        log_msgs.append(
                            f"★ {q_cfg['short_name']} {box_label(b_str)}出{SPECIAL_ITEMS[i_key]['short']} x{cnt}！"
                            f"（单独记录不计入蓝箱率，raid={rid_str}）"
                        )

                    for i_key, b_str, cnt in non_target_drops:
                        rec = self._normalize_record({
                            "date": date_str,
                            "time": time_str,
                            "timestamp": ts_val,
                            "quest_id": quest_id,
                            "quest_name": q_cfg["short_name"],
                            "item_key": i_key,
                            "box": b_str,
                            "count": cnt,
                            "take_count": None,
                            "take_unit": box_label(b_str),
                            "counts_for_rate": False,
                            "raid_id": rid_str,
                        })
                        self._drop_records.insert(0, rec)
                        log_msgs.append(
                            f"★ {q_cfg['short_name']} {box_label(b_str)}额外出{SPECIAL_ITEMS[i_key]['short']} x{cnt}！"
                            f"（raid={rid_str}）"
                        )
                else:
                    # 非蓝箱/总场数出货口径（极巴 / 天元 / 极法 / 超巴 / 六龙 / 方阵 3.0 等）
                    st["last_drop_count"] = int(st.get("last_drop_count", 0)) + 1
                    target_drops = [d for d in found_drops if d[0] == target_key]
                    non_target_drops = [d for d in found_drops if d[0] != target_key]

                    if target_drops:
                        take = int(st.get("last_drop_count", 0))
                        total_hit = sum(c for _, _, c in target_drops)
                        st["target_count"] = int(st.get("target_count", 0)) + total_hit
                        st["last_drop_take"] = take
                        st["last_drop_count"] = 0
                        st["last_drop_date"] = date_str
                        for i_key, b_str, cnt in target_drops:
                            rec = self._normalize_record({
                                "date": date_str,
                                "time": time_str,
                                "timestamp": ts_val,
                                "quest_id": quest_id,
                                "quest_name": q_cfg["short_name"],
                                "item_key": i_key,
                                "box": b_str,
                                "count": cnt,
                                "take_count": take,
                                "take_unit": "场",
                                "counts_for_rate": True,
                                "raid_id": rid_str,
                            })
                            self._drop_records.insert(0, rec)
                            log_msgs.append(
                                f"★ {q_cfg['short_name']} {box_label(b_str)}出{SPECIAL_ITEMS[i_key]['short']} x{cnt}！"
                                f"（本次消耗 {take} 场，raid={rid_str}）"
                            )

                    for i_key, b_str, cnt in non_target_drops:
                        rec = self._normalize_record({
                            "date": date_str,
                            "time": time_str,
                            "timestamp": ts_val,
                            "quest_id": quest_id,
                            "quest_name": q_cfg["short_name"],
                            "item_key": i_key,
                            "box": b_str,
                            "count": cnt,
                            "take_count": None,
                            "take_unit": box_label(b_str),
                            "counts_for_rate": False,
                            "raid_id": rid_str,
                        })
                        self._drop_records.insert(0, rec)
                        log_msgs.append(
                            f"★ {q_cfg['short_name']} {box_label(b_str)}出{SPECIAL_ITEMS[i_key]['short']} x{cnt}！"
                            f"（raid={rid_str}）"
                        )
            elif found_drops:
                # 即使不在预置副本列表中，出金或出沙也照常记入出货日期记录
                dirty = True
                for i_key, b_str, cnt in found_drops:
                    rec = self._normalize_record({
                        "date": date_str,
                        "time": time_str,
                        "timestamp": ts_val,
                        "quest_id": quest_id,
                        "quest_name": quest_name or (f"副本 {quest_id}" if quest_id else "未知副本"),
                        "item_key": i_key,
                        "box": b_str,
                        "count": cnt,
                        "take_count": None,
                        "take_unit": box_label(b_str),
                        "counts_for_rate": False,
                        "raid_id": rid_str,
                    })
                    self._drop_records.insert(0, rec)
                    log_msgs.append(
                        f"★ {rec['quest_name']} {box_label(b_str)}出{SPECIAL_ITEMS[i_key]['short']} x{cnt}！（raid={rid_str}）"
                    )

            if dirty:
                self._drop_records.sort(
                    key=lambda r: (str(r.get("date", "")), str(r.get("time", "")), int(r.get("timestamp", 0))),
                    reverse=True,
                )
                self.save()

        for msg in log_msgs:
            self.log.info("SpecialDrops", msg)

    # ---------------- query & view models ----------------

    def _build_card_unlocked(self, cfg: dict[str, Any]) -> dict[str, Any]:
        qid = cfg["quest_id"]
        st = self._quest_stats.get(qid) or _make_empty_stat()
        total = int(st.get("total", 0))
        blue = int(st.get("blue_chest", 0))
        target_cnt = int(st.get("target_count", 0))
        red_cnt = int(st.get("red_target_count", 0))
        other_cnt = int(st.get("other_target_count", 0))
        last_take = int(st.get("last_drop_take", 0))
        last_cnt = int(st.get("last_drop_count", 0))
        last_date = str(st.get("last_drop_date") or "")

        is_blue_box = bool(cfg["is_blue_box"])
        is_blue_treasure = bool(cfg["is_blue_treasure"])
        target_key = str(cfg["target_item_key"])
        item_meta = SPECIAL_ITEMS.get(target_key, SPECIAL_ITEMS[GOLD_BRICK_KEY])

        blue_rate = _calc_ratio(blue, total) if is_blue_box else 0.0
        drop_rate = _calc_ratio(target_cnt, blue if is_blue_treasure else total)

        progress_text = _format_progress_msg(
            target_item_key=target_key,
            target_count=target_cnt,
            is_blue_treasure=is_blue_treasure,
            last_drop_take=last_take,
            last_drop_count=last_cnt,
        )

        return {
            "quest_id": qid,
            "short_name": cfg["short_name"],
            "chapter_name": cfg["chapter_name"],
            "group": cfg.get("group") or "其它",
            "visible": bool(cfg.get("visible", False)),
            "custom": bool(cfg.get("custom", False)),
            "target_item_key": target_key,
            "target_item_name": item_meta["name"],
            "target_item_short": item_meta["short"],
            "target_item_img_id": item_meta["img_id"],
            "target_item_asset": item_meta["asset"],
            "is_blue_box": is_blue_box,
            "is_blue_treasure": is_blue_treasure,
            "total": total,
            "blue_chest": blue,
            "target_count": target_cnt,
            "red_target_count": red_cnt,
            "other_target_count": other_cnt,
            "extra_target_count": red_cnt + other_cnt,
            "blue_rate": blue_rate,
            "drop_rate": drop_rate,
            "last_drop_take": last_take,
            "last_drop_count": last_cnt,
            "last_drop_date": last_date,
            "progress_text": progress_text,
        }

    def get_quest_cards(
        self,
        *,
        only_visible: bool = True,
        item_filter: str = "all",
    ) -> list[dict[str, Any]]:
        """返回用于卡片网格展示的副本统计列表。item_filter: 'all' | '17_20004' | '10_215'。"""
        with self._lock:
            out: list[dict[str, Any]] = []
            for cfg in self._quest_configs:
                if only_visible and not cfg.get("visible", False):
                    continue
                if item_filter != "all" and cfg.get("target_item_key") != item_filter:
                    continue
                out.append(self._build_card_unlocked(cfg))
            return out

    def get_summary_totals(self) -> dict[str, int]:
        """汇总全部副本的总出金数、总出沙数（含红箱/其它箱）、总记录条数。"""
        with self._lock:
            gold_total = 0
            sand_total = 0
            for cfg in self._quest_configs:
                st = self._quest_stats.get(cfg["quest_id"])
                if not st:
                    continue
                cnt = (
                    int(st.get("target_count", 0))
                    + int(st.get("red_target_count", 0))
                    + int(st.get("other_target_count", 0))
                )
                if cfg["target_item_key"] == GOLD_BRICK_KEY:
                    gold_total += cnt
                elif cfg["target_item_key"] == ETERNITY_SAND_KEY:
                    sand_total += cnt
            return {
                "gold_total": gold_total,
                "sand_total": sand_total,
                "record_count": len(self._drop_records),
            }

    def get_records_for_raid(self, raid_id: str) -> list[dict[str, Any]]:
        """按 raid_id 查询本次结算刚记录的特殊掉落明细（供出货通知组装文案）。"""
        rid = str(raid_id or "").strip()
        if not rid:
            return []
        with self._lock:
            return [dict(r) for r in self._drop_records if str(r.get("raid_id") or "") == rid]

    @staticmethod
    def format_drop_notify_body(rec: dict[str, Any]) -> str:
        return format_drop_notify_body(rec)

    def get_drop_records(
        self,
        *,
        quest_id: str = "",
        item_key: str = "all",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            qid = str(quest_id or "").strip()
            for r in self._drop_records:
                if qid and str(r.get("quest_id") or "") != qid:
                    continue
                if item_key != "all" and str(r.get("item_key") or "") != item_key:
                    continue
                out.append(dict(r))
                if len(out) >= limit:
                    break
            return out

    # ---------------- quest management & manual editing ----------------

    def set_quest_visible(self, quest_id: str, visible: bool) -> bool:
        with self._lock:
            cfg = self._get_quest_config_unlocked(quest_id)
            if cfg is None:
                return False
            cfg["visible"] = bool(visible)
            self.save()
            return True

    def move_quest(self, quest_id: str, delta: int) -> bool:
        with self._lock:
            idx = next((i for i, c in enumerate(self._quest_configs) if c["quest_id"] == str(quest_id)), -1)
            if idx < 0:
                return False
            new_idx = max(0, min(len(self._quest_configs) - 1, idx + int(delta)))
            if new_idx == idx:
                return False
            item = self._quest_configs.pop(idx)
            self._quest_configs.insert(new_idx, item)
            self.save()
            return True

    def add_custom_quest(
        self,
        quest_id: str,
        short_name: str,
        target_item_key: str,
        *,
        is_blue_box: bool = False,
        is_blue_treasure: bool = False,
        chapter_name: str = "",
    ) -> tuple[bool, str]:
        qid = str(quest_id or "").strip()
        sname = str(short_name or "").strip()
        if not qid.isdigit():
            return False, "请输入纯数字的 Quest ID（例如 305581）"
        if not sname:
            return False, "请输入副本简称"
        t_key = target_item_key if target_item_key in SPECIAL_ITEMS else ETERNITY_SAND_KEY
        if is_blue_treasure:
            is_blue_box = True

        with self._lock:
            existing = self._get_quest_config_unlocked(qid)
            if existing is not None:
                existing["visible"] = True
                self.save()
                return True, f"副本 {existing['short_name']} ({qid}) 已存在，已设为显示"
            self._quest_configs.append({
                "quest_id": qid,
                "short_name": sname,
                "chapter_name": str(chapter_name or sname).strip(),
                "boss_names": [],
                "target_item_key": t_key,
                "is_blue_box": bool(is_blue_box),
                "is_blue_treasure": bool(is_blue_treasure),
                "visible": True,
                "group": "自定义",
                "custom": True,
            })
            self.save()
            self.log.info("SpecialDrops", f"已新增自定义统计副本：{sname} ({qid})")
            return True, f"已添加自定义副本：{sname} ({qid})"

    def remove_custom_quest(self, quest_id: str) -> tuple[bool, str]:
        qid = str(quest_id or "").strip()
        with self._lock:
            cfg = self._get_quest_config_unlocked(qid)
            if cfg is None:
                return False, "未找到该副本"
            if not cfg.get("custom", False):
                return False, "预置副本不可删除，可取消勾选隐藏"
            self._quest_configs = [c for c in self._quest_configs if c["quest_id"] != qid]
            self.save()
            return True, f"已移除自定义副本：{cfg['short_name']}"

    def update_quest_stats(
        self,
        quest_id: str,
        *,
        total: int,
        blue_chest: int,
        target_count: int,
        red_target_count: int = 0,
        last_drop_take: int = 0,
        last_drop_count: int = 0,
        last_drop_date: str | None = None,
    ) -> tuple[bool, str]:
        """手动编辑单个副本的历史基数（如从 Tarou 迁入已有场数/蓝箱/出货数）。"""
        qid = str(quest_id or "").strip()
        with self._lock:
            cfg = self._get_quest_config_unlocked(qid)
            if cfg is None:
                return False, "未找到该副本配置"
            st = self._get_or_create_stat_unlocked(qid)
            st["total"] = max(0, int(total))
            st["blue_chest"] = max(0, int(blue_chest)) if cfg["is_blue_box"] else 0
            st["target_count"] = max(0, int(target_count))
            st["red_target_count"] = max(0, int(red_target_count))
            st["last_drop_take"] = max(0, int(last_drop_take))
            st["last_drop_count"] = max(0, int(last_drop_count))
            if last_drop_date is not None:
                st["last_drop_date"] = str(last_drop_date).strip()
            self.save()
            self.log.info(
                "SpecialDrops",
                f"已更新副本基数 {cfg['short_name']}: 总场={st['total']} 蓝箱={st['blue_chest']} "
                f"出货={st['target_count']} 红箱={st['red_target_count']}",
            )
            return True, f"已保存 {cfg['short_name']} 的统计数据"

    def reset_quest_stats(self, quest_id: str) -> bool:
        qid = str(quest_id or "").strip()
        with self._lock:
            if self._get_quest_config_unlocked(qid) is None:
                return False
            self._quest_stats[qid] = _make_empty_stat()
            self.save()
            return True

    def add_manual_drop_record(
        self,
        *,
        date_str: str,
        quest_id: str,
        item_key: str,
        box: str = "11",
        time_str: str = "00:00:00",
        count: int = 1,
        take_count: int | None = None,
        note: str = "",
        increment_quest: bool = False,
    ) -> tuple[bool, str]:
        """手动补录一条出货日期记录。"""
        d_str = str(date_str or "").strip()
        t_str = str(time_str or "00:00:00").strip() or "00:00:00"
        try:
            dt_obj = datetime.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=DROP_TZ)
        except ValueError:
            try:
                dt_obj = datetime.strptime(d_str, "%Y-%m-%d").replace(tzinfo=DROP_TZ)
                t_str = "00:00:00"
            except ValueError:
                return False, "日期格式须为 YYYY-MM-DD（时间可选 HH:MM:SS）"

        ik = item_key if item_key in SPECIAL_ITEMS else GOLD_BRICK_KEY
        b_str = str(box or "11").strip()
        cnt = max(1, int(count or 1))
        qid = str(quest_id or "").strip()

        with self._lock:
            cfg = self._get_quest_config_unlocked(qid) if qid else None
            q_name = cfg["short_name"] if cfg is not None else (f"副本 {qid}" if qid else "手动补录")
            is_blue_treasure = bool(cfg["is_blue_treasure"]) if cfg is not None else (b_str == "11")
            counts_for_rate = (b_str == "11") if is_blue_treasure else True
            unit = ("蓝箱" if is_blue_treasure else "场") if counts_for_rate else box_label(b_str)

            rec = self._normalize_record({
                "date": dt_obj.strftime("%Y-%m-%d"),
                "time": t_str,
                "timestamp": int(dt_obj.timestamp()),
                "quest_id": qid,
                "quest_name": q_name,
                "item_key": ik,
                "box": b_str,
                "count": cnt,
                "take_count": take_count,
                "take_unit": unit,
                "counts_for_rate": counts_for_rate,
                "raid_id": "",
                "manual": True,
                "note": str(note or "").strip(),
            })
            self._drop_records.insert(0, rec)
            self._drop_records.sort(
                key=lambda r: (str(r.get("date", "")), str(r.get("time", "")), int(r.get("timestamp", 0))),
                reverse=True,
            )

            if cfg is not None:
                st = self._get_or_create_stat_unlocked(qid)
                if not st.get("last_drop_date") or rec["date"] >= str(st["last_drop_date"]):
                    st["last_drop_date"] = rec["date"]
                if increment_quest and ik == cfg["target_item_key"]:
                    if is_blue_treasure and b_str != "11":
                        if b_str == "4":
                            st["red_target_count"] = int(st.get("red_target_count", 0)) + cnt
                        else:
                            st["other_target_count"] = int(st.get("other_target_count", 0)) + cnt
                    else:
                        st["target_count"] = int(st.get("target_count", 0)) + cnt
                        if take_count is not None and take_count > 0:
                            st["last_drop_take"] = int(take_count)

            self.save()
            self.log.info("SpecialDrops", f"已手动补录出货记录：{rec['date']} {q_name} {SPECIAL_ITEMS[ik]['short']} ({box_label(b_str)})")
            return True, "已添加出货日期记录"

    def delete_drop_record(self, record_id: str) -> bool:
        rid = str(record_id or "").strip()
        if not rid:
            return False
        with self._lock:
            before = len(self._drop_records)
            self._drop_records = [r for r in self._drop_records if r.get("id") != rid]
            if len(self._drop_records) == before:
                return False
            self.save()
            return True

    # ---------------- backup import / export ----------------

    def export_backup_json(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": 1,
                "exportedAt": datetime.now(timezone.utc).isoformat(),
                "questConfigs": json.loads(json.dumps(self._quest_configs)),
                "questStats": json.loads(json.dumps(self._quest_stats)),
                "dropRecords": json.loads(json.dumps(self._drop_records)),
            }

    def import_backup_json(self, data: dict[str, Any]) -> tuple[bool, str]:
        if not isinstance(data, dict):
            return False, "无效的 JSON 格式"
        if "questStats" not in data and "dropRecords" not in data and "questConfigs" not in data:
            return False, "文件中未找到特殊掉落备份字段（questStats / dropRecords）"

        with self._lock:
            # 1. 合并副本统计（按最大/导入覆盖已有字段）
            imp_stats = data.get("questStats")
            merged_quests = 0
            if isinstance(imp_stats, dict):
                for qid, st in imp_stats.items():
                    if not isinstance(st, dict):
                        continue
                    self._quest_stats[str(qid)] = {
                        "total": max(0, int(st.get("total", 0) or 0)),
                        "blue_chest": max(0, int(st.get("blue_chest", 0) or 0)),
                        "target_count": max(0, int(st.get("target_count", 0) or 0)),
                        "red_target_count": max(0, int(st.get("red_target_count", 0) or 0)),
                        "other_target_count": max(0, int(st.get("other_target_count", 0) or 0)),
                        "last_drop_take": max(0, int(st.get("last_drop_take", 0) or 0)),
                        "last_drop_count": max(0, int(st.get("last_drop_count", 0) or 0)),
                        "last_drop_date": str(st.get("last_drop_date", "") or ""),
                    }
                    merged_quests += 1

            # 2. 合并副本显隐与自定义副本
            imp_cfgs = data.get("questConfigs")
            if isinstance(imp_cfgs, list):
                existing_ids = {c["quest_id"] for c in self._quest_configs}
                for c in imp_cfgs:
                    if not isinstance(c, dict):
                        continue
                    qid = str(c.get("quest_id") or "").strip()
                    if not qid:
                        continue
                    if qid in existing_ids:
                        cur = self._get_quest_config_unlocked(qid)
                        if cur is not None and "visible" in c:
                            cur["visible"] = bool(c["visible"])
                    else:
                        t_key = str(c.get("target_item_key") or GOLD_BRICK_KEY)
                        if t_key not in SPECIAL_ITEMS:
                            t_key = GOLD_BRICK_KEY
                        self._quest_configs.append({
                            "quest_id": qid,
                            "short_name": str(c.get("short_name") or f"副本 {qid}"),
                            "chapter_name": str(c.get("chapter_name") or ""),
                            "boss_names": list(c.get("boss_names") or []),
                            "target_item_key": t_key,
                            "is_blue_box": bool(c.get("is_blue_box", False)),
                            "is_blue_treasure": bool(c.get("is_blue_treasure", False)),
                            "visible": bool(c.get("visible", True)),
                            "group": str(c.get("group") or "自定义"),
                            "custom": True,
                        })
                        existing_ids.add(qid)

            # 3. 合并出货记录（按 id / raid_id+item_key+box 去重）
            imp_recs = data.get("dropRecords")
            added_recs = 0
            if isinstance(imp_recs, list):
                seen_ids = {str(r.get("id")) for r in self._drop_records if r.get("id")}
                seen_raids = {
                    (str(r.get("raid_id")), str(r.get("item_key")), str(r.get("box")))
                    for r in self._drop_records
                    if r.get("raid_id")
                }
                for raw_r in imp_recs:
                    if not isinstance(raw_r, dict) or not raw_r.get("date"):
                        continue
                    nr = self._normalize_record(raw_r)
                    if nr["id"] in seen_ids:
                        continue
                    rk = (nr["raid_id"], nr["item_key"], nr["box"])
                    if nr["raid_id"] and rk in seen_raids:
                        continue
                    self._drop_records.append(nr)
                    seen_ids.add(nr["id"])
                    if nr["raid_id"]:
                        seen_raids.add(rk)
                    added_recs += 1
                self._drop_records.sort(
                    key=lambda r: (str(r.get("date", "")), str(r.get("time", "")), int(r.get("timestamp", 0))),
                    reverse=True,
                )

            self.save()
            msg = f"导入成功：更新 {merged_quests} 个副本统计，新增 {added_recs} 条出货记录"
            self.log.info("SpecialDrops", msg)
            return True, msg
