"""高难战斗全量遥测解析与复盘分析引擎（纯标准库，支持实时录制与离线重算）。

核心职责：
  1. 目标高难识别：精准匹配天元たる六色の理（305491）与ダーク・ラプチャー・ゼロ（305581），
     兼容单人练习/试炼房，且避免误触发旧版 Lv150/Lv250 超法。
  2. DeckCache（参照 Tarou 编成抓包）：被动缓存 /party/deck、/party/job_equipped、/party/npc/、
     /quest/content/supporter*、/quest/create_quest、/quest/raid_deck_data_create，
     并与战内 start.json / status.ability 的完整技能/召唤日文效果说明深度融合。
  3. 精细 scenario 解析：按时间轴精确切分「予兆激活期间 vs 予兆解除/发动之后」，细拆 9 类伤害
     （普攻/奥义/CB/主动技伤/回合内自动技伤/回合末与反击技伤/召唤/FC/白字与DoT）、
     Hit、单段 ≥200万 Hit、SA/DA/TA、Boss Debuff 增量、极法终末条与角色/Boss Buff 变动。
  4. 天元前 60% 5000万 累积对照引擎：内置 NGA tid=43280605（YunCiaT 假说实测修正版：特动期内单侧暂停、
     触发按 %5000w 取余，等价于每跨过 5000w 整数倍触发）与朴素归零模型双轨对照，支持离线直接验算。
  5. AI 友好复盘报告生成：输出 battle_report.json 与 battle_summary.md（含用户轴原理备注、
     武器/召唤/角色技能全表、逐回合总览、伤害时机切分与予兆解法聚类）。
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import backup_corrupt_file

__all__ = [
    "TENGEN_QUEST_IDS",
    "FAA0_QUEST_IDS",
    "DAMAGE_BUCKETS",
    "TENGEN_DRAGON_NAMES",
    "STRATEGY_NOTES_TEMPLATE",
    "clean_gbf_text",
    "classify_high_diff_raid",
    "should_record_raid",
    "classify_tengen_omen",
    "extract_tengen_boss_state",
    "DeckCache",
    "extract_battle_party_from_start",
    "merge_deck_with_battle",
    "parse_scenario_packet",
    "build_battle_report",
    "render_battle_summary_md",
    "load_raw_packets_jsonl",
    "analyze_record_dir",
]

TENGEN_QUEST_IDS: frozenset[str] = frozenset({"305491"})
FAA0_QUEST_IDS: frozenset[str] = frozenset({"305581"})

TENGEN_DRAGON_NAMES: dict[str, str] = {
    "1": "火",
    "2": "水",
    "3": "土",
    "4": "风",
    "5": "光",
    "6": "暗",
}

DAMAGE_BUCKETS: tuple[str, ...] = (
    "normal",
    "ougi",
    "chain_burst",
    "active_skill",
    "auto_skill",
    "eot_or_counter_skill",
    "summon",
    "fatal_chain",
    "plain_or_dot",
)

SKILL_ICON_TYPE_LABELS: dict[str, str] = {
    "1": "红(攻击/伤害)",
    "2": "绿(回复)",
    "3": "黄(强化)",
    "4": "蓝(弱体)",
    "5": "紫(场地)",
}

STRATEGY_NOTES_TEMPLATE = """# 轴原理与打法备注（可自由补充，保存后点「重算战报」自动同步进 AI 分析报告）

## 1. 配队思路与核心定位
- 属性 / 主角职业 / 体系（如：光奥义、水阴阳、暗技伤等）：
- 关键角色分工（谁负责解哪几个予兆 / 谁负责保命 / 谁负责拉条）：

## 2. 前半程 Solo 核心节奏
- 开局暖机步骤（1~3T 固定起手）：
- 各阶段 / 予兆应对原则（如：控奥义/控技伤 5000w 的意图、哪些予兆故意蹲防、哪些技能必须预留给 40% / 20%）：

## 3. 后半程发码与收尾
- 发码时机（如：天元 40% 后 / 极法 20% 后）：
- 发码前后需要注意的细节或容易翻车的点：
"""

_BJ_TZ = timezone(timedelta(hours=8))
_TAG_BR_RE = re.compile(r"<br\s*/?>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\n]+")
_CALC_SET_RE = re.compile(r"calculate_setting/(\d+)/(\d+)")
_ICON_CLASS_RE = re.compile(r"ico-ability([^\s]+)")
_HIDDEN_WEAPON_ABILITY_IDS = {"7241", "201581"}


def clean_gbf_text(raw: Any) -> str:
    """清洗 GBF API 返回的技能/武器/召唤说明中的 HTML 标签与多余空白。"""
    if raw is None:
        return ""
    s = str(raw)
    if not s:
        return ""
    s = _TAG_BR_RE.sub(" / ", s)
    s = _TAG_RE.sub("", s)
    s = html.unescape(s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_json_str(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _now_iso_bj() -> str:
    return datetime.now(timezone.utc).astimezone(_BJ_TZ).isoformat(timespec="seconds")


def _fmt_wan(val: int | float) -> str:
    n = float(val or 0)
    if abs(n) >= 100_000_000:
        return f"{n / 100_000_000:.2f}亿"
    if abs(n) >= 10_000:
        return f"{n / 10_000:.1f}w"
    return str(int(round(n)))


# ==============================================================================
# 1. 目标高难识别 & 天元予兆分类
# ==============================================================================

def classify_high_diff_raid(
    quest_id: str = "",
    boss_name: str = "",
    chapter_name: str = "",
) -> str:
    """识别是否为天元（'tengen'）或极法（'faa0'）；其他副本返回 ''。"""
    qid = str(quest_id or "").strip()
    if qid in TENGEN_QUEST_IDS:
        return "tengen"
    if qid in FAA0_QUEST_IDS:
        return "faa0"
    joined = f"{boss_name or ''} {chapter_name or ''}"
    if "天元たる六色の理" in joined or "天元" in joined:
        return "tengen"
    if "ダーク・ラプチャー・ゼロ" in joined or "ダークラプチャーゼロ" in joined or "ルシゼロ" in joined:
        return "faa0"
    if "ルシファー" in joined and ("325" in joined or "ゼロ" in joined):
        return "faa0"
    return ""


def should_record_raid(
    quest_id: str = "",
    boss_name: str = "",
    chapter_name: str = "",
    *,
    target_tengen: bool = True,
    target_faa0: bool = True,
    record_all: bool = False,
) -> tuple[bool, str]:
    """判断本场战斗是否命中全量录制规则，返回 (是否录制, 分类标签)。"""
    kind = classify_high_diff_raid(quest_id, boss_name, chapter_name)
    if kind == "tengen" and target_tengen:
        return True, "tengen"
    if kind == "faa0" and target_faa0:
        return True, "faa0"
    if record_all:
        return True, kind or "other"
    return False, kind


def classify_tengen_omen(omen_text: str) -> dict[str, str]:
    """将天元予兆日文文本归类到具体触发侧（ougi / skill / hp / ct / trial40 / post40 / final15 / unknown）。"""
    txt = str(omen_text or "").strip()
    if not txt:
        return {"category": "none", "code": "", "label": ""}
    norm = txt.replace(",", "")

    # 1. 40% 真玉试炼（18次TA / 18次奥义，含中途递减态 如 3回攻撃12回/奥義18回）
    if ("3回攻撃" in txt or "トリプルアタック" in txt) and "奥義" in txt and "/" in txt:
        return {"category": "trial40", "code": "TRIAL_18", "label": "40%真玉试炼(18次)"}
    if "18回" in txt and ("3回攻撃" in txt or "トリプルアタック" in txt or "奥義" in txt):
        return {"category": "trial40", "code": "TRIAL_18", "label": "40%真玉试炼(18次)"}

    # 2. 90/70/50% 血量特动（200万伤害×9/12/15）与 15% 斩杀段 200万×10
    if "200万" in norm:
        m = re.search(r"(\d+)\s*(?:回|ヒット)", norm)
        cnt = m.group(1) if m else "N"
        return {"category": "hp", "code": f"HP_200W_{cnt}", "label": f"200万×{cnt}"}

    # 3. 15% 斩杀段 2000万奥义 / 2000万技伤
    if ("2000万" in norm or "20000000" in norm) and "奥義" in norm:
        return {"category": "final15", "code": "FINAL_CA_2000W", "label": "奥义2000万"}
    if ("2000万" in norm or "20000000" in norm) and ("アビ" in norm or "アビリティ" in norm):
        return {"category": "final15", "code": "FINAL_SKILL_2000W", "label": "技伤2000万"}

    # 4. 40%~15% 常规三选一满豆（2500万 / 40Hit / 3驱散）
    if "2500万" in norm or "25000000" in norm:
        return {"category": "post40", "code": "POST40_2500W", "label": "40后·2500万"}
    if "40ヒット" in norm or "40回" in norm:
        return {"category": "post40", "code": "POST40_40HIT", "label": "40后·40Hit"}
    if "ディスペル" in norm:
        return {"category": "post40", "code": "OMEN_DISPEL", "label": "40后·3驱散"}

    # 5. 奥义侧 5000w 试炼（火 36Hit / 水 4TA / 光 5技能）
    if "36ヒット" in norm or "36回" in norm or "36 hit" in norm.lower():
        return {"category": "ougi", "code": "OUGI_36HITS", "label": "奥义侧·火36Hit"}
    if ("3回攻撃" in norm or "トリプルアタック" in norm) and "4回" in norm:
        return {"category": "ougi", "code": "OUGI_4TA", "label": "奥义侧·水4TA"}
    if ("アビリティ" in norm or "アビ" in norm) and "5回" in norm:
        return {"category": "ougi", "code": "OUGI_5SKILLS", "label": "奥义侧·光5技能"}

    # 6. 技伤侧 5000w 试炼（风 5奥义 / 土 FC / 暗 10DB）
    if "奥義" in norm and "5回" in norm:
        return {"category": "skill", "code": "SKILL_5OUGI", "label": "技伤侧·风5奥义"}
    if "フェイタルチェイン" in norm or "FC" in norm.upper():
        return {"category": "skill", "code": "SKILL_FC", "label": "技伤侧·土FC"}
    if "弱体効果" in norm:
        return {"category": "skill", "code": "SKILL_10DB", "label": "技伤侧·暗10DB"}

    # 7. 前 60% 满豆特动（20,000,000ダメージ / 2000万ダメージ）
    if "2000万" in norm or "20000000" in norm:
        return {"category": "ct", "code": "CT_2000W", "label": "满豆·2000万"}

    # 8. 其他（40% 进场特动、15% FC/终末、解除不可等）
    if "解除不可" in norm or "ガード" in norm:
        return {"category": "uncancelable", "code": "UNCANCELABLE", "label": "不可解除特动"}

    return {"category": "other", "code": "OTHER", "label": txt[:24]}


def extract_tengen_boss_state(boss_name: str, boss_cond: dict[str, Any] | None) -> dict[str, Any]:
    """从天元 Boss 名称与 condition.buff 解码龙对、单龙龙气、坩埚/光轮、光轮活性与六龙真玉。"""
    bn = str(boss_name or "")
    pair_code = ""
    if "朱" in bn and "翠" in bn:
        pair_code = "火风"
    elif "碧" in bn and "金" in bn:
        pair_code = "水土"
    elif "白" in bn and "黒" in bn:
        pair_code = "光暗"
    elif "天元" in bn:
        pair_code = "天元本体"

    dragons: dict[str, int] = {}
    barriers: list[str] = []
    crucible_lv = 0
    halo_lv = 0
    halo_activity = 0
    pearls: list[str] = []
    trial40_turns_left = 0
    crucible_perks: list[str] = []
    has_aurora_bane = False
    has_aurora_veil = False

    buffs = (boss_cond or {}).get("buff") if isinstance(boss_cond, dict) else []
    for b in buffs or []:
        st = str(b.get("status") or "") if isinstance(b, dict) else str(b or "")
        if not st:
            continue
        if st.startswith("7636_"):
            parts = st.split("_")
            if len(parts) >= 3:
                el = TENGEN_DRAGON_NAMES.get(parts[1], parts[1])
                dragons[el] = max(dragons.get(el, 0), _safe_int(parts[2], 0))
        elif st.startswith("7637_1_"):
            crucible_lv = max(crucible_lv, _safe_int(st.split("_")[-1], 0))
        elif st.startswith("7637_2_"):
            halo_lv = max(halo_lv, _safe_int(st.split("_")[-1], 0))
        elif st.startswith("7696_"):
            halo_activity = max(halo_activity, _safe_int(st.split("_")[-1], 0))
        elif st.startswith("7667_"):
            el = TENGEN_DRAGON_NAMES.get(st.split("_")[-1], st.split("_")[-1])
            if el not in pearls:
                pearls.append(el)
        elif st.startswith("3228_"):
            trial40_turns_left = max(trial40_turns_left, _safe_int(st.split("_")[-1], 0))
        elif st in ("3214", "3215", "3216", "3217", "3218", "3219"):
            idx = str(int(st) - 3213)
            el = TENGEN_DRAGON_NAMES.get(idx, idx)
            if el not in barriers:
                barriers.append(el)
        elif st == "7674":
            has_aurora_bane = True
        elif st == "3226":
            has_aurora_veil = True
        elif st == "6360_5":
            crucible_perks.append("无视减免")
        elif st == "3128":
            crucible_perks.append("天命眼")
        elif st == "7670":
            crucible_perks.append("弱体抵抗")
        elif st == "7671":
            crucible_perks.append("防UP无效")
        elif st == "6107_1":
            crucible_perks.append("再攻击")

    return {
        "pair": pair_code,
        "dragons": dragons,
        "barriers": barriers,
        "crucible_lv": crucible_lv,
        "halo_lv": halo_lv,
        "halo_activity": halo_activity,
        "pearls": pearls,
        "trial40_turns_left": trial40_turns_left,
        "has_aurora_bane": has_aurora_bane,
        "has_aurora_veil": has_aurora_veil,
        "crucible_perks": crucible_perks,
    }


# ==============================================================================
# 2. DeckCache：被动抓取武器盘、召唤石、主角职业与角色技能说明（参照 Tarou）
# ==============================================================================

def _parse_party_deck_payload(deck: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(deck, dict):
        return None
    pc = deck.get("pc")
    if not isinstance(pc, dict):
        return None
    priority = str(deck.get("priority") or "").strip()
    if not priority:
        return None

    # 1. 武器盘（1~13 格：主手 + 9 常规 + 3 Extra）
    weapons_raw = pc.get("weapons") or {}
    weapons: list[dict[str, Any]] = []
    main_attr = 0
    for slot in range(1, 14):
        w = weapons_raw.get(str(slot)) if isinstance(weapons_raw, dict) else None
        if not isinstance(w, dict) or not w.get("master"):
            continue
        master = w.get("master") or {}
        param = w.get("param") or {}
        if slot == 1:
            main_attr = _safe_int(master.get("attribute"), 0)
        arousal = param.get("arousal") if isinstance(param.get("arousal"), dict) else {}
        odiant = param.get("odiant") if isinstance(param.get("odiant"), dict) else {}
        aug_imgs = param.get("augment_skill_icon_image")
        aug_info = param.get("augment_skill_info")
        skills: list[dict[str, str]] = []
        for s_idx in (1, 2, 3):
            sk = w.get(f"skill{s_idx}")
            if isinstance(sk, dict) and (sk.get("name") or sk.get("description")):
                skills.append({
                    "slot": f"skill{s_idx}",
                    "name": clean_gbf_text(sk.get("name")),
                    "description": clean_gbf_text(sk.get("description")),
                    "image": str(sk.get("image") or ""),
                })
        weapons.append({
            "slot": slot,
            "is_main": slot == 1,
            "master_id": str(master.get("id") or ""),
            "series_id": str(master.get("series_id") or ""),
            "name": clean_gbf_text(master.get("name")),
            "attribute": _safe_int(master.get("attribute"), 0),
            "level": _safe_int(param.get("level"), 0),
            "uncap": _safe_int(param.get("evolution"), 0),
            "arousal_form": _safe_int(arousal.get("form"), 0),
            "arousal_level": _safe_int(arousal.get("level"), 0),
            "is_odiant": bool(odiant.get("is_odiant_weapon")),
            "augment_skill_image": str(aug_imgs[0]) if isinstance(aug_imgs, list) and aug_imgs else "",
            "augment_skill_info": aug_info if isinstance(aug_info, (dict, list)) else None,
            "skills": skills,
        })

    # 2. 召唤石（主召 1 + 子召 2~5 + Sub 加护 1~2 + Q 召标记）
    summons_raw = pc.get("summons") or {}
    sub_summons_raw = pc.get("sub_summons") or {}
    quick_id = str(pc.get("quick_user_summon_id") or "").strip()

    def _parse_summon(raw_s: Any, slot_label: str, is_main: bool) -> dict[str, Any] | None:
        if not isinstance(raw_s, dict) or not raw_s.get("master"):
            return None
        master = raw_s.get("master") or {}
        param = raw_s.get("param") or {}
        pid = str(param.get("id") or "").strip()
        skill_obj = raw_s.get("skill") if isinstance(raw_s.get("skill"), dict) else {}
        sub_skill_obj = raw_s.get("sub_skill") if isinstance(raw_s.get("sub_skill"), dict) else {}
        return {
            "slot": slot_label,
            "is_main": is_main,
            "is_quick": bool(quick_id and pid and pid == quick_id),
            "param_id": pid,
            "master_id": str(master.get("id") or ""),
            "name": clean_gbf_text(master.get("name")),
            "attribute": _safe_int(master.get("attribute"), 0),
            "level": _safe_int(param.get("level"), 0),
            "uncap": _safe_int(param.get("evolution"), 0),
            "call_name": clean_gbf_text(raw_s.get("special_skill", {}).get("name") if isinstance(raw_s.get("special_skill"), dict) else ""),
            "call_comment": clean_gbf_text(raw_s.get("special_skill", {}).get("comment") if isinstance(raw_s.get("special_skill"), dict) else ""),
            "aura_description": clean_gbf_text(skill_obj.get("comment") or skill_obj.get("description")),
            "sub_aura_description": clean_gbf_text(sub_skill_obj.get("comment") or sub_skill_obj.get("description")),
        }

    summons: list[dict[str, Any]] = []
    if isinstance(summons_raw, dict):
        s_main = _parse_summon(summons_raw.get("1"), "main", True)
        if s_main:
            summons.append(s_main)
        for idx in (2, 3, 4, 5):
            s_sub = _parse_summon(summons_raw.get(str(idx)), f"sub{idx - 1}", False)
            if s_sub:
                summons.append(s_sub)
    if isinstance(sub_summons_raw, dict):
        for idx in (1, 2):
            s_aura = _parse_summon(sub_summons_raw.get(str(idx)), f"sub_aura{idx}", False)
            if s_aura:
                summons.append(s_aura)

    # 3. 主角职业、子技能与面板预估
    job = pc.get("job") if isinstance(pc.get("job"), dict) else {}
    job_master = job.get("master") if isinstance(job.get("master"), dict) else {}
    job_param = job.get("param") if isinstance(job.get("param"), dict) else {}
    pc_param = pc.get("param") if isinstance(pc.get("param"), dict) else {}
    after_dmg = pc.get("after_damage_info")
    dmg_info = after_dmg if isinstance(after_dmg, dict) and after_dmg else (pc.get("damage_info") or {})
    if not isinstance(dmg_info, dict):
        dmg_info = {}

    set_actions: list[dict[str, Any]] = []
    for act in pc.get("set_action") or []:
        if isinstance(act, dict) and act.get("set_action_id"):
            set_actions.append({
                "action_id": str(act.get("set_action_id") or ""),
                "name": clean_gbf_text(act.get("name")),
                "description": clean_gbf_text(act.get("comment") or act.get("description")),
            })

    effect_values: list[dict[str, Any]] = []
    for ev in dmg_info.get("effect_value_info") or []:
        if isinstance(ev, dict):
            effect_values.append({
                "icon_img": str(ev.get("icon_img") or ""),
                "value": str(ev.get("value") or ""),
                "is_max": bool(ev.get("is_max")),
            })

    leader = {
        "job_master_id": str(job_master.get("id") or ""),
        "job_param_id": str(job_param.get("id") or ""),
        "job_name": clean_gbf_text(job_master.get("name")),
        "image_id": str(pc_param.get("image") or ""),
        "familiar_id": str(pc.get("familiar_id") or ""),
        "set_actions": set_actions,
        "assumed_normal_damage": _safe_int(dmg_info.get("assumed_normal_damage"), 0),
        "assumed_advantage_damage": _safe_int(dmg_info.get("assumed_advantage_damage"), 0),
        "effect_values": effect_values,
    }

    # 4. 编成内角色列表（1~8 位，通常 1~3 前排 + 4~5 后排）
    npc_raw = deck.get("npc") or {}
    npcs: list[dict[str, Any]] = []
    if isinstance(npc_raw, dict):
        for slot in range(1, 9):
            item = npc_raw.get(str(slot))
            if not isinstance(item, dict) or not item.get("param"):
                continue
            nm = item.get("master") or {}
            np_p = item.get("param") or {}
            npcs.append({
                "slot": slot,
                "param_id": str(np_p.get("id") or ""),
                "master_id": str(nm.get("id") or ""),
                "name": clean_gbf_text(nm.get("name")),
                "attribute": _safe_int(nm.get("attribute"), 0),
                "level": _safe_int(np_p.get("level"), 0),
                "arousal_form": _safe_int(np_p.get("npc_arousal_form"), 0),
                "has_ring": bool(np_p.get("has_npcaugment_constant")),
            })

    return {
        "priority": priority,
        "name": clean_gbf_text(deck.get("name")),
        "attr": main_attr,
        "leader": leader,
        "weapons": weapons,
        "summons": summons,
        "npcs": npcs,
        "updated_at": _now_iso_bj(),
    }


def _parse_npc_detail_payload(data: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    master = data.get("master")
    if not isinstance(master, dict) or not master.get("id"):
        return None
    param = data.get("param") if isinstance(data.get("param"), dict) else {}
    param_id = str(data.get("id") or param.get("id") or "").strip()
    master_id = str(master.get("id") or "").strip()

    abilities: list[dict[str, Any]] = []
    raw_ab = data.get("ability")
    if isinstance(raw_ab, dict):
        for slot in range(1, 5):
            a = raw_ab.get(str(slot))
            if not isinstance(a, dict):
                continue
            abilities.append({
                "slot": slot,
                "action_id": str(a.get("action_id") or a.get("id") or ""),
                "name": clean_gbf_text(a.get("name")),
                "description": clean_gbf_text(a.get("comment") or a.get("description") or a.get("text")),
                "recast": str(a.get("recast") or a.get("recast_interval_comment") or ""),
                "icon_type": str(a.get("icon_type") or ""),
                "fa_enabled": bool(a.get("user_full_auto_setting_flag")),
            })

    support_abilities: list[dict[str, str]] = []
    for sa_key in ("support_ability", "support_ability1", "support_ability2", "support_ability3"):
        sa = data.get(sa_key) or master.get(sa_key)
        if isinstance(sa, dict) and (sa.get("name") or sa.get("comment")):
            support_abilities.append({
                "name": clean_gbf_text(sa.get("name")),
                "description": clean_gbf_text(sa.get("comment") or sa.get("description")),
            })
        elif isinstance(sa, list):
            for item in sa:
                if isinstance(item, dict) and (item.get("name") or item.get("comment")):
                    support_abilities.append({
                        "name": clean_gbf_text(item.get("name")),
                        "description": clean_gbf_text(item.get("comment") or item.get("description")),
                    })

    artifacts: list[dict[str, Any]] = []
    raw_art = data.get("artifact")
    if isinstance(raw_art, dict):
        for slot in range(1, 5):
            sk = raw_art.get(f"skill{slot}_info")
            if isinstance(sk, dict) and (sk.get("name") or sk.get("skill_id")):
                artifacts.append({
                    "slot": slot,
                    "skill_id": str(sk.get("skill_id") or ""),
                    "name": clean_gbf_text(sk.get("name")),
                    "level": _safe_int(sk.get("level"), 0),
                    "value": str(sk.get("effect_value") or ""),
                })

    special_skill = data.get("special_skill") if isinstance(data.get("special_skill"), dict) else {}
    return {
        "param_id": param_id,
        "master_id": master_id,
        "name": clean_gbf_text(master.get("name")),
        "attribute": _safe_int(master.get("attribute"), 0),
        "arousal_form": _safe_int(data.get("npc_arousal_form") or param.get("npc_arousal_form"), 0),
        "has_ring": bool(data.get("has_npcaugment_constant") or param.get("has_npcaugment_constant")),
        "ougi_name": clean_gbf_text(special_skill.get("name")),
        "ougi_description": clean_gbf_text(special_skill.get("comment") or special_skill.get("description")),
        "abilities": abilities,
        "support_abilities": support_abilities,
        "artifacts": artifacts,
        "updated_at": _now_iso_bj(),
    }


def _parse_job_equipped_payload(data: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    job = data.get("job")
    if not isinstance(job, dict):
        return None
    master = job.get("master") if isinstance(job.get("master"), dict) else {}
    param = job.get("param") if isinstance(job.get("param"), dict) else {}
    ab_raw = job.get("ability")
    abilities: list[dict[str, Any]] = []
    if isinstance(ab_raw, dict):
        for slot in range(1, 5):
            a = ab_raw.get(str(slot))
            if not isinstance(a, dict):
                continue
            abilities.append({
                "slot": slot,
                "action_id": str(a.get("action_id") or a.get("id") or ""),
                "name": clean_gbf_text(a.get("name")),
                "description": clean_gbf_text(a.get("comment") or a.get("description") or a.get("text")),
                "recast": str(a.get("recast") or a.get("recast_interval_comment") or ""),
                "icon_type": str(a.get("icon_type") or ""),
                "fa_enabled": bool(a.get("user_full_auto_setting_flag")),
            })
    return {
        "job_param_id": str(param.get("id") or ""),
        "job_master_id": str(master.get("id") or ""),
        "job_name": clean_gbf_text(master.get("name")),
        "abilities": abilities,
        "updated_at": _now_iso_bj(),
    }


class DeckCache:
    """被动缓存编成（武器/召唤/主角职业与子技能/角色详情）与 raid_id 编成绑定。"""

    MAX_DECKS = 40
    MAX_NPCS = 240
    MAX_JOBS = 80
    MAX_RAID_BINDINGS = 120

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._decks: dict[str, dict[str, Any]] = {}
        self._npcs_by_param: dict[str, dict[str, Any]] = {}
        self._npcs_by_master: dict[str, dict[str, Any]] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._job_actions: dict[str, dict[str, Any]] = {}
        self._raid_bindings: dict[str, dict[str, Any]] = {}
        self._last_priority: str = ""
        self._version: int = 0
        self.load()

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def summary_counts(self) -> dict[str, Any]:
        with self._lock:
            return {
                "decks": len(self._decks),
                "npcs": len(self._npcs_by_master),
                "jobs": len(self._jobs),
                "last_priority": self._last_priority,
            }

    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("deck_cache 顶层应为 JSON 对象")
                self._decks = dict(raw.get("decks") or {})
                self._npcs_by_param = dict(raw.get("npcs_by_param") or {})
                self._npcs_by_master = dict(raw.get("npcs_by_master") or {})
                self._jobs = dict(raw.get("jobs") or {})
                self._job_actions = dict(raw.get("job_actions") or {})
                self._raid_bindings = dict(raw.get("raid_bindings") or {})
                self._last_priority = str(raw.get("last_priority") or "")
            except Exception:  # noqa: BLE001
                backup_corrupt_file(self.path)
                self._decks = {}
                self._npcs_by_param = {}
                self._npcs_by_master = {}
                self._jobs = {}
                self._job_actions = {}
                self._raid_bindings = {}
                self._last_priority = ""

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "decks": self._decks,
                "npcs_by_param": self._npcs_by_param,
                "npcs_by_master": self._npcs_by_master,
                "jobs": self._jobs,
                "job_actions": self._job_actions,
                "raid_bindings": self._raid_bindings,
                "last_priority": self._last_priority,
            }
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def _trim_dict(self, d: dict[str, Any], max_size: int) -> None:
        while len(d) > max_size:
            first_key = next(iter(d))
            d.pop(first_key, None)

    def ingest_api(self, path: str, request_data: str | None, response_data: dict[str, Any]) -> str:
        """被动消费白名单 API 响应，返回命中的缓存类型（未命中返回 ''）。"""
        if not isinstance(response_data, dict):
            return ""
        p = str(path or "")
        req = _parse_json_str(request_data)
        changed_kind = ""

        with self._lock:
            if "/party/deck" in p:
                deck_raw = response_data.get("deck") if isinstance(response_data.get("deck"), dict) else response_data
                parsed = _parse_party_deck_payload(deck_raw)
                if parsed:
                    prio = parsed["priority"]
                    old = self._decks.get(prio)
                    if isinstance(old, dict) and old.get("supporter") and not parsed.get("supporter"):
                        parsed["supporter"] = old["supporter"]
                    self._decks.pop(prio, None)
                    self._decks[prio] = parsed
                    self._trim_dict(self._decks, self.MAX_DECKS)
                    self._last_priority = prio
                    changed_kind = "deck"

            elif "/party/job_equipped" in p:
                parsed = _parse_job_equipped_payload(response_data)
                if parsed:
                    jp = parsed["job_param_id"] or parsed["job_master_id"]
                    if jp:
                        self._jobs.pop(jp, None)
                        self._jobs[jp] = parsed
                        self._trim_dict(self._jobs, self.MAX_JOBS)
                    for ab in parsed["abilities"]:
                        aid = ab.get("action_id")
                        if aid:
                            self._job_actions[aid] = dict(ab)
                    changed_kind = "job"

            elif "/party/npc/" in p or "/npc/npc/" in p:
                parsed = _parse_npc_detail_payload(response_data)
                if parsed:
                    if parsed["param_id"]:
                        self._npcs_by_param.pop(parsed["param_id"], None)
                        self._npcs_by_param[parsed["param_id"]] = parsed
                        self._trim_dict(self._npcs_by_param, self.MAX_NPCS)
                    if parsed["master_id"]:
                        self._npcs_by_master.pop(parsed["master_id"], None)
                        self._npcs_by_master[parsed["master_id"]] = parsed
                        self._trim_dict(self._npcs_by_master, self.MAX_NPCS)
                    changed_kind = "npc"

            elif "/party/calculate_setting" in p or "/party/save_calculate_setting" in p:
                m = _CALC_SET_RE.search(p)
                prio = f"{m.group(1)}{m.group(2)}" if m else str(req.get("priority") or "")
                setting = response_data if "/party/calculate_setting" in p else req
                if prio and prio in self._decks and isinstance(setting, dict):
                    sid = str(setting.get("summon_id") or "")
                    if sid:
                        self._decks[prio]["supporter"] = {
                            "summon_id": sid,
                            "image_id": str(setting.get("image_id") or ""),
                            "name": clean_gbf_text(setting.get("name")),
                        }
                        changed_kind = "supporter_preset"

            elif "/quest/content/supporter" in p:
                opt = response_data.get("option") if isinstance(response_data.get("option"), dict) else {}
                auto_sel = opt.get("auto_select") if isinstance(opt.get("auto_select"), dict) else {}
                di = auto_sel.get("decks_info") if isinstance(auto_sel.get("decks_info"), dict) else {}
                gp = str(di.get("last_used_group_priority") or "")
                dp = str(di.get("last_used_deck_priority") or "")
                if gp and dp:
                    prio = f"{gp}{dp}"
                    self._last_priority = prio
                    sup = di.get("supporter") if isinstance(di.get("supporter"), dict) else {}
                    if prio in self._decks and sup.get("summon_id"):
                        self._decks[prio]["supporter"] = {
                            "summon_id": str(sup.get("summon_id") or ""),
                            "image_id": str(sup.get("summon_image_id") or ""),
                            "name": clean_gbf_text(sup.get("name")),
                        }
                    changed_kind = "supporter_auto"

            elif "/quest/create_quest" in p or "/quest/raid_deck_data_create" in p:
                raid_id = str(response_data.get("raid_id") or req.get("raid_id") or "").strip()
                prio = str(
                    req.get("user_deck_priority")
                    or req.get("deck_priority")
                    or self._last_priority
                    or ""
                ).strip()
                if raid_id:
                    self._raid_bindings.pop(raid_id, None)
                    self._raid_bindings[raid_id] = {
                        "priority": prio,
                        "quest_id": str(req.get("quest_id") or response_data.get("quest_id") or ""),
                        "supporter_id": str(req.get("supporter_id") or ""),
                        "at": _now_iso_bj(),
                    }
                    self._trim_dict(self._raid_bindings, self.MAX_RAID_BINDINGS)
                    if prio:
                        self._last_priority = prio
                    changed_kind = "raid_binding"

            if changed_kind:
                self._version += 1

        if changed_kind:
            try:
                self.save()
            except OSError:
                pass
        return changed_kind

    def resolve_deck_for_raid(
        self,
        raid_id: str = "",
        battle_npc_master_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        """优先按 raid_id 绑定查编成；若未绑定则按参战角色 master_id 交集匹配最近编成。"""
        with self._lock:
            binding = self._raid_bindings.get(str(raid_id or "").strip())
            prio = str(binding.get("priority") or "") if isinstance(binding, dict) else ""
            chosen: dict[str, Any] | None = None
            match_source = ""

            if prio and prio in self._decks:
                chosen = json.loads(json.dumps(self._decks[prio]))
                match_source = f"raid_binding:{prio}"
            elif battle_npc_master_ids:
                best_score = 0
                best_deck: dict[str, Any] | None = None
                for deck in reversed(list(self._decks.values())):
                    d_ids = {str(n.get("master_id") or "") for n in deck.get("npcs") or [] if n.get("master_id")}
                    overlap = len(d_ids & battle_npc_master_ids)
                    if overlap > best_score:
                        best_score = overlap
                        best_deck = deck
                if best_deck is not None and best_score >= 2:
                    chosen = json.loads(json.dumps(best_deck))
                    match_source = f"npc_overlap:{best_score}"

            if chosen is None and self._last_priority and self._last_priority in self._decks:
                chosen = json.loads(json.dumps(self._decks[self._last_priority]))
                match_source = f"last_priority:{self._last_priority}"

            if chosen is None:
                return None

            # 补齐主角职业技能详情
            leader = chosen.get("leader") or {}
            jp = str(leader.get("job_param_id") or leader.get("job_master_id") or "")
            if jp and jp in self._jobs:
                leader["job_abilities"] = list(self._jobs[jp].get("abilities") or [])
            for act in leader.get("set_actions") or []:
                aid = str(act.get("action_id") or "")
                cached_ab = self._job_actions.get(aid)
                if cached_ab:
                    if not act.get("description") and cached_ab.get("description"):
                        act["description"] = cached_ab["description"]
                    act["recast"] = cached_ab.get("recast") or ""
                    act["icon_type"] = cached_ab.get("icon_type") or ""
                    act["fa_enabled"] = bool(cached_ab.get("fa_enabled"))

            # 补齐每个角色的技能详情、被动与圣遗物词条
            for npc in chosen.get("npcs") or []:
                detail = (
                    self._npcs_by_param.get(str(npc.get("param_id") or ""))
                    or self._npcs_by_master.get(str(npc.get("master_id") or ""))
                )
                if detail:
                    npc["ougi_name"] = detail.get("ougi_name") or ""
                    npc["ougi_description"] = detail.get("ougi_description") or ""
                    npc["abilities"] = list(detail.get("abilities") or [])
                    npc["support_abilities"] = list(detail.get("support_abilities") or [])
                    npc["artifacts"] = list(detail.get("artifacts") or [])

            chosen["match_source"] = match_source
            return chosen


# ==============================================================================
# 3. 战内 start.json 队伍、技能说明、召唤石与状态快照解析
# ==============================================================================

def _parse_ability_dict(raw_ability: Any) -> dict[int, list[dict[str, Any]]]:
    """解析 start.json / status.ability：返回 character_pos(int) -> [技能明细...]"""
    out: dict[int, list[dict[str, Any]]] = {}
    if not isinstance(raw_ability, dict):
        return out
    for key, char_entry in raw_ability.items():
        if not isinstance(char_entry, dict):
            continue
        pos = _safe_int(char_entry.get("pos"), _safe_int(key, -1))
        if pos < 0:
            continue
        ab_list = char_entry.get("list")
        if not isinstance(ab_list, dict):
            continue
        skills: list[dict[str, Any]] = []
        for slot_key in sorted(ab_list.keys(), key=lambda x: _safe_int(x, 99)):
            slot_items = ab_list.get(slot_key)
            if not isinstance(slot_items, list) or not slot_items:
                continue
            item = slot_items[0]
            if not isinstance(item, dict):
                continue
            aid = str(item.get("ability-id") or item.get("ability_id") or "").strip()
            cls_str = str(item.get("class") or "")
            m_ic = _ICON_CLASS_RE.search(cls_str)
            icon_type = str(item.get("icon-type") or item.get("icon_type") or "").strip()
            skills.append({
                "slot": _safe_int(slot_key, len(skills) + 1),
                "ability_id": aid,
                "name": clean_gbf_text(
                    item.get("ability-name") or item.get("ability_name") or item.get("name")
                ),
                "description": clean_gbf_text(
                    item.get("text-data")
                    or item.get("comment")
                    or item.get("ability-detail")
                    or item.get("description")
                ),
                "recast": _safe_int(item.get("ability-recast") or item.get("recast"), 0),
                "duration": str(item.get("duration") or ""),
                "icon_type": icon_type,
                "icon_type_label": SKILL_ICON_TYPE_LABELS.get(icon_type, icon_type),
                "icon_id": m_ic.group(1) if m_ic else "",
                "usable": _safe_int(item.get("ability-recast") or item.get("recast"), 0) == 0
                and "disabled" not in cls_str.lower(),
            })
        out[pos] = skills
    return out


def _extract_conditions(cond: Any, *, my_uid: str = "") -> dict[str, list[dict[str, Any]]]:
    if not isinstance(cond, dict):
        return {"buff": [], "debuff": []}

    def _norm_list(items: Any, uid_key: str) -> list[dict[str, Any]]:
        if not isinstance(items, list):
            return []
        res: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for it in items:
            if not isinstance(it, dict):
                continue
            p_uid = str(it.get(uid_key) or "").strip()
            if my_uid and p_uid and p_uid != my_uid:
                continue
            st = str(it.get("status") or "").strip()
            if not st:
                continue
            turn = str(it.get("turn") if it.get("turn") is not None else "")
            val = str(it.get("value") if it.get("value") is not None else (it.get("lv") or ""))
            sig = (st, turn, val)
            if sig in seen:
                continue
            seen.add(sig)
            entry: dict[str, Any] = {"status": st}
            if turn != "":
                entry["turn"] = turn
            if val != "":
                entry["value"] = val
            if p_uid:
                entry["personal"] = True
            res.append(entry)
        return res

    return {
        "buff": _norm_list(cond.get("buff"), "personal_buff_user_id"),
        "debuff": _norm_list(cond.get("debuff"), "personal_debuff_user_id"),
    }


def extract_battle_party_from_start(start_raw: dict[str, Any]) -> dict[str, Any]:
    """从 start.json 提取战内 6 名角色、各角色技能完整说明、召唤石（含友召）效果说明。"""
    player_obj = start_raw.get("player") if isinstance(start_raw.get("player"), dict) else {}
    params = player_obj.get("param") if isinstance(player_obj.get("param"), list) else []
    ab_by_pos = _parse_ability_dict(start_raw.get("ability"))

    # start.json 中 ability 的键顺序即开局前排 formation
    formation = [
        _safe_int(v.get("pos"), -1)
        for v in (start_raw.get("ability") or {}).values()
        if isinstance(v, dict) and _safe_int(v.get("pos"), -1) >= 0
    ]

    characters: list[dict[str, Any]] = []
    for idx, p in enumerate(params):
        if not isinstance(p, dict):
            continue
        pid_full = str(p.get("pid") or "")
        pid_base = pid_full.split("_")[0] if pid_full else ""
        cjs = str(p.get("cjs") or "")
        characters.append({
            "pos": idx,
            "pid": pid_base,
            "pid_full": pid_full,
            "name": clean_gbf_text(p.get("name")),
            "is_leader": idx == 0 or not cjs.startswith("npc"),
            "attr": _safe_int(p.get("attr"), 0),
            "hp": _safe_int(p.get("hp"), 0),
            "hpmax": _safe_int(p.get("hpmax"), 0),
            "recast": _safe_int(p.get("recast"), 0),
            "alive": bool(p.get("alive", True)),
            "abilities": ab_by_pos.get(idx, []),
        })

    summons: list[dict[str, Any]] = []
    for s_idx, s in enumerate(start_raw.get("summon") or []):
        if not isinstance(s, dict):
            continue
        if not s.get("id") and not s.get("name"):
            continue
        summons.append({
            "slot": f"slot{s_idx + 1}",
            "id": str(s.get("id") or ""),
            "name": clean_gbf_text(s.get("name")),
            "comment": clean_gbf_text(s.get("comment") or s.get("special_skill_comment")),
            "recast": _safe_int(s.get("recast"), 0),
            "is_quick": bool(s.get("is_quick") or s.get("quick_summon")),
        })
    sup = start_raw.get("supporter")
    if isinstance(sup, dict) and (sup.get("id") or sup.get("name")):
        summons.append({
            "slot": "supporter",
            "id": str(sup.get("id") or ""),
            "name": clean_gbf_text(sup.get("name")),
            "comment": clean_gbf_text(sup.get("comment") or sup.get("special_skill_comment")),
            "recast": _safe_int(sup.get("recast"), 0),
            "is_quick": False,
        })

    return {
        "formation": formation,
        "characters": characters,
        "battle_summons": summons,
    }


def merge_deck_with_battle(
    cached_deck: dict[str, Any] | None,
    battle_party: dict[str, Any],
    extra_abilities_by_pos: dict[int, list[dict[str, Any]]] | None = None,
    sub_abilities: dict[str, dict[str, dict[str, str]]] | None = None,
) -> dict[str, Any]:
    """融合 DeckCache（武器盘/觉醒/圣遗物/角色被动）与战内实时技能/召唤说明。"""
    extra_ab = extra_abilities_by_pos or {}
    sub_ab = sub_abilities or {}

    cached_npcs = (cached_deck.get("npcs") or []) if isinstance(cached_deck, dict) else []
    cached_by_master = {str(n.get("master_id") or ""): n for n in cached_npcs if n.get("master_id")}
    cached_leader = (cached_deck.get("leader") or {}) if isinstance(cached_deck, dict) else {}

    merged_chars: list[dict[str, Any]] = []
    for ch in battle_party.get("characters") or []:
        pos = _safe_int(ch.get("pos"), -1)
        pid = str(ch.get("pid") or "")
        # 合并 start.json 技能 + 战斗中途换人补录到的技能
        ab_list = list(extra_ab.get(pos) or ch.get("abilities") or [])
        c_npc = cached_by_master.get(pid)

        # 用 DeckCache 的详情补充空说明或后排未上场角色的技能
        if ch.get("is_leader"):
            cached_abs = list(cached_leader.get("job_abilities") or [])
            if not cached_abs and cached_leader.get("set_actions"):
                cached_abs = [
                    {"slot": i + 2, **a} for i, a in enumerate(cached_leader.get("set_actions") or [])
                ]
        else:
            cached_abs = list((c_npc or {}).get("abilities") or [])

        if ab_list and cached_abs:
            by_slot = {_safe_int(a.get("slot"), -1): a for a in cached_abs}
            by_name = {str(a.get("name") or ""): a for a in cached_abs if a.get("name")}
            for a in ab_list:
                ref = by_slot.get(_safe_int(a.get("slot"), -1)) or by_name.get(str(a.get("name") or ""))
                if ref:
                    if not a.get("description") and ref.get("description"):
                        a["description"] = ref["description"]
                    if not a.get("recast_comment") and ref.get("recast"):
                        a["recast_comment"] = str(ref["recast"])
        elif not ab_list and cached_abs:
            ab_list = list(cached_abs)

        # 挂载子技能/暗器表
        for a in ab_list:
            aid = str(a.get("ability_id") or "")
            if aid and aid in sub_ab:
                a["sub_abilities"] = list(sub_ab[aid].values())

        entry: dict[str, Any] = {
            "pos": pos,
            "pid": pid,
            "name": ch.get("name") or (c_npc.get("name") if c_npc else "") or f"角色#{pos + 1}",
            "is_leader": bool(ch.get("is_leader")),
            "attr": ch.get("attr", 0),
            "maxhp": ch.get("hpmax", 0),
            "abilities": ab_list,
        }
        if ch.get("is_leader") and cached_leader:
            entry["job_name"] = cached_leader.get("job_name") or ""
            entry["job_master_id"] = cached_leader.get("job_master_id") or ""
        if c_npc:
            entry["arousal_form"] = c_npc.get("arousal_form", 0)
            entry["has_ring"] = bool(c_npc.get("has_ring"))
            if c_npc.get("ougi_name") or c_npc.get("ougi_description"):
                entry["ougi_name"] = c_npc.get("ougi_name") or ""
                entry["ougi_description"] = c_npc.get("ougi_description") or ""
            if c_npc.get("support_abilities"):
                entry["support_abilities"] = c_npc["support_abilities"]
            if c_npc.get("artifacts"):
                entry["artifacts"] = c_npc["artifacts"]
        merged_chars.append(entry)

    # 合并召唤石（保留缓存中的主/Sub加护 + 战内实时召唤说明）
    battle_summons = list(battle_party.get("battle_summons") or [])
    cached_summons = list((cached_deck.get("summons") or []) if isinstance(cached_deck, dict) else [])

    return {
        "deck_priority": (cached_deck.get("priority") if isinstance(cached_deck, dict) else "") or "",
        "deck_name": (cached_deck.get("name") if isinstance(cached_deck, dict) else "") or "",
        "match_source": (cached_deck.get("match_source") if isinstance(cached_deck, dict) else "battle_only"),
        "has_weapon_grid": bool(isinstance(cached_deck, dict) and cached_deck.get("weapons")),
        "leader": cached_leader,
        "characters": merged_chars,
        "weapons": list((cached_deck.get("weapons") or []) if isinstance(cached_deck, dict) else []),
        "summons_grid": cached_summons,
        "battle_summons": battle_summons,
    }


# ==============================================================================
# 4. 精细 scenario 解析（伤害分类、Hit、200万、TA、DB 与予兆解除前后切分）
# ==============================================================================

def _empty_bucket_map() -> dict[str, int]:
    return {k: 0 for k in DAMAGE_BUCKETS}


def _is_plain_hit(item: dict[str, Any], step: dict[str, Any]) -> bool:
    """判定是否为无属性白字/DoT伤害。GBF 实包 color 1~6 为火水土风光暗，98 为破坏追击，白字为 "" / 0 / None / "plain"。"""
    if str(step.get("type") or "").lower() in ("plain", "slip", "dot"):
        return True
    for obj in (item, step):
        if str(obj.get("attr") or "").lower() == "plain":
            return True
    has_item_col = "color" in item and item.get("color") is not None
    if has_item_col:
        return item.get("color") in ("", 0, "0", "plain")
    if "color" in step:
        return step.get("color") in (None, "", 0, "0", "plain")
    if step.get("turn_end"):
        return True
    return False


def _classify_damage_step(
    packet_kind: str,
    step_idx: int,
    scenario: list[dict[str, Any]],
    *,
    in_boss_turn: bool,
) -> tuple[str, str]:
    """根据动作包类型与前驱 scenario 上下文，判断 damage/loop_damage 属于哪一类伤害。"""
    if packet_kind == "summon":
        return "summon", "summon"
    if packet_kind == "fc":
        return "fatal_chain", "fc"
    if packet_kind == "ability":
        return "active_skill", "ability_result"

    # normal_attack_result / start 等：向前溯源最多 6 步
    prev_cmds: list[str] = []
    for back in range(1, min(7, step_idx + 1)):
        prev = scenario[step_idx - back]
        if not isinstance(prev, dict):
            continue
        pcmd = str(prev.get("cmd") or "")
        prev_cmds.append(pcmd)
        if pcmd in ("wait", "turn"):
            break
        if pcmd == "chain_cutin":
            return "chain_burst", "chain_cutin"
        if pcmd in ("ability", "special", "special_npc") and prev.get("to") != "boss":
            if in_boss_turn:
                return "eot_or_counter_skill", f"boss_turn_after_{pcmd}"
            return "auto_skill", f"after_{pcmd}"

    if in_boss_turn:
        return "eot_or_counter_skill", "boss_turn_damage"
    return "auto_skill", (prev_cmds[0] if prev_cmds else "in_turn_damage")


def parse_scenario_packet(
    packet_kind: str,
    response_data: dict[str, Any],
    *,
    active_omen_before: bool = False,
    omen_state: str = "",
    my_uid: str = "",
) -> dict[str, Any]:
    """解析单个战斗响应包（含 scenario + status），产出伤害分段、Hit、200万、TA、予兆与状态更新。

    omen_state:
      - "none"   : 本回合开局无予兆
      - "active" : 本回合开局有予兆且进入本包时尚未解除/发动
      - "ended"  : 本回合开局有予兆且已在本回合更早的动作包中解除/发动（本包全部伤害记入 after_omen_end）
    """
    eff_omen_state = omen_state or ("active" if active_omen_before else "none")
    scenario = response_data.get("scenario")
    if not isinstance(scenario, list):
        scenario = []
    status = response_data.get("status") if isinstance(response_data.get("status"), dict) else {}

    dmg_total = _empty_bucket_map()
    dmg_before_omen_end = _empty_bucket_map()
    dmg_after_omen_end = _empty_bucket_map()
    hits_by_bucket = _empty_bucket_map()
    hits_ge_2m_by_bucket = _empty_bucket_map()

    plain_breakdown = {"active": 0, "in_attack": 0, "eot_boss": 0}
    per_char_damage: dict[int, dict[str, int]] = {}
    attack_multi = {"sa": 0, "da": 0, "ta": 0, "ta_chars": []}
    ougi_count = 0
    chain_count = 0
    normal_plain_bonus = 0

    in_boss_turn = False
    omen_ended = eff_omen_state == "ended"
    omen_interrupted = False
    boss_super_fired = False
    has_win = False
    has_lose = False
    died_players: list[int] = []
    boss_damage_to_players = 0
    contribution_delta = 0.0

    latest_boss_hp: int | None = None
    latest_boss_hpmax: int | None = None
    latest_boss_cond: dict[str, list[dict[str, Any]]] | None = None
    latest_player_conds: dict[int, dict[str, Any]] = {}
    latest_unique_gauge: dict[str, Any] | None = None
    latest_fc_gauge: int | None = None
    debuff_events_count = 0
    debuffs_landed = 0
    dispels_landed = 0

    def _add_dmg(
        bucket: str,
        val: int,
        *,
        is_hit: bool = True,
        char_num: int | None = None,
        plain_origin: str = "",
    ) -> None:
        if val <= 0:
            return
        dmg_total[bucket] += val
        if eff_omen_state != "none":
            if omen_ended:
                dmg_after_omen_end[bucket] += val
            else:
                dmg_before_omen_end[bucket] += val
        if is_hit:
            hits_by_bucket[bucket] += 1
            if val >= 2_000_000:
                hits_ge_2m_by_bucket[bucket] += 1
        if bucket == "plain_or_dot" and plain_origin in plain_breakdown:
            plain_breakdown[plain_origin] += val
        if char_num is not None and char_num >= 0:
            slot_d = per_char_damage.setdefault(char_num, _empty_bucket_map())
            slot_d[bucket] += val

    for idx, step in enumerate(scenario):
        if not isinstance(step, dict):
            continue
        cmd = str(step.get("cmd") or "")

        if cmd == "win":
            has_win = True
        elif cmd == "lose":
            has_lose = True
        elif cmd == "contribution":
            contribution_delta += _safe_float(step.get("amount"), 0.0)
        elif cmd == "turn":
            if str(step.get("mode") or "") == "boss":
                in_boss_turn = True
        elif cmd == "special_skill_interrupt":
            omen_interrupted = True
            omen_ended = True
        elif cmd == "super":
            # Boss 发动特动 → 退出予兆激活态，此后反击炮/回合末炮恢复累积
            if str(step.get("from") or "boss") != "player":
                boss_super_fired = True
                omen_ended = True
        elif cmd == "boss_gauge":
            if _safe_int(step.get("pos"), 0) == 0:
                if step.get("hp") is not None:
                    latest_boss_hp = _safe_int(step.get("hp"), 0)
                if step.get("hpmax") is not None:
                    latest_boss_hpmax = _safe_int(step.get("hpmax"), 0)
        elif cmd == "unique_gauge":
            latest_unique_gauge = {
                "id": str(step.get("id") or ""),
                "value": step.get("value"),
            }
        elif cmd == "die":
            if step.get("to") == "boss" and _safe_int(step.get("pos"), 0) == 0:
                latest_boss_hp = 0
            elif step.get("to") == "player":
                died_players.append(_safe_int(step.get("pos"), -1))
        elif cmd == "condition":
            to_side = str(step.get("to") or "")
            pos = _safe_int(step.get("pos"), -1)
            cond = step.get("condition")
            if to_side == "boss" and pos == 0 and isinstance(cond, dict):
                latest_boss_cond = _extract_conditions(cond, my_uid=my_uid)
            elif to_side == "player" and pos >= 0 and isinstance(cond, dict):
                latest_player_conds[pos] = {
                    **_extract_conditions(cond, my_uid=my_uid),
                    "coating_value": _safe_int(cond.get("coating_value"), 0),
                }
        elif cmd == "effect" and step.get("to") == "boss":
            # 部分弱体落地会发出 kind=debuff 效果步
            if "debuff" in str(step.get("kind") or "").lower():
                debuff_events_count += 1
        elif cmd == "message":
            bm = (step.get("data") or {}).get("boss") if isinstance(step.get("data"), dict) else None
            if bm:
                groups = bm if isinstance(bm, list) else [bm]
                for grp in groups:
                    items = grp if isinstance(grp, list) else [grp]
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        if it.get("type") == 2 and not it.get("miss"):
                            debuffs_landed += 1
                        if it.get("dispel"):
                            dispels_landed += 1
        elif cmd == "chain_burst_gauge":
            if step.get("value") is not None:
                latest_fc_gauge = _safe_int(step.get("value"), 0)
        elif cmd == "attack":
            if str(step.get("from") or "") == "player":
                cnum = _safe_int(step.get("num"), -1)
                raw_dmg = step.get("damage")
                hit_lists: list[list[Any]] = []
                if isinstance(raw_dmg, dict):
                    hit_lists = [v for v in raw_dmg.values() if isinstance(v, list)]
                elif isinstance(raw_dmg, list):
                    hit_lists = [v if isinstance(v, list) else [v] for v in raw_dmg]
                for group in hit_lists:
                    for hit_item in group:
                        if not isinstance(hit_item, dict):
                            continue
                        val = _safe_int(hit_item.get("value"), 0)
                        if val <= 0:
                            continue
                        if _is_plain_hit(hit_item, step):
                            normal_plain_bonus += val
                        _add_dmg("normal", val, is_hit=True, char_num=cnum)

                # SA / DA / TA 判定（仅在紧邻 normal_attack_end 的末段计 1 次，避免 TA 拆 3 步被乘 3）
                if not in_boss_turn and not step.get("effect"):
                    t_num = _safe_int(step.get("total_attack_num"), 0)
                    next_cmd = str(scenario[idx + 1].get("cmd") or "") if (idx + 1 < len(scenario) and isinstance(scenario[idx + 1], dict)) else ""
                    if t_num in (1, 2, 3) and next_cmd == "normal_attack_end":
                        if t_num == 1:
                            attack_multi["sa"] += 1
                        elif t_num == 2:
                            attack_multi["da"] += 1
                        elif t_num == 3:
                            attack_multi["ta"] += 1
                            attack_multi["ta_chars"].append(cnum)
            elif str(step.get("from") or "") == "boss":
                raw_dmg = step.get("damage")
                if isinstance(raw_dmg, dict):
                    for group in raw_dmg.values():
                        if isinstance(group, list):
                            for it in group:
                                if isinstance(it, dict):
                                    boss_damage_to_players += _safe_int(it.get("value"), 0)
        elif cmd in ("special", "special_npc"):
            cnum = _safe_int(step.get("num"), -1)
            # 无伤奥义（如 0 妈五眼顿悟 list=None）同样计 1 次奥义
            ougi_count += 1
            tot_list = step.get("total")
            counted_from_total = False
            if isinstance(tot_list, list) and tot_list:
                for seg in tot_list:
                    if not isinstance(seg, dict):
                        continue
                    sp = seg.get("split")
                    if isinstance(sp, list) and sp:
                        val = _safe_int("".join(str(x) for x in sp), 0)
                        if val > 0:
                            counted_from_total = True
                            _add_dmg("ougi", val, is_hit=True, char_num=cnum)
            if not counted_from_total:
                s_list = step.get("list")
                if isinstance(s_list, list):
                    for seg in s_list:
                        if not isinstance(seg, dict):
                            continue
                        for d_item in seg.get("damage") or []:
                            if not isinstance(d_item, dict):
                                continue
                            val = _safe_int(d_item.get("value"), 0)
                            _add_dmg("ougi", val, is_hit=True, char_num=cnum)
        elif cmd == "summon":
            s_list = step.get("list")
            if isinstance(s_list, list):
                for seg in s_list:
                    if not isinstance(seg, dict):
                        continue
                    for d_item in seg.get("damage") or []:
                        if not isinstance(d_item, dict):
                            continue
                        val = _safe_int(d_item.get("value"), 0)
                        if val > 0:
                            bkt = "plain_or_dot" if _is_plain_hit(d_item, step) else "summon"
                            _add_dmg(bkt, val, is_hit=True, plain_origin="active")
        elif cmd == "chain_cutin":
            cn = _safe_int(step.get("chain_num"), 0)
            if cn > chain_count:
                chain_count = cn
        elif cmd == "damage":
            if step.get("to") == "boss":
                d_list = step.get("list")
                if isinstance(d_list, list):
                    base_bucket, _origin = _classify_damage_step(
                        packet_kind, idx, scenario, in_boss_turn=in_boss_turn
                    )
                    p_origin = (
                        "active"
                        if packet_kind in ("ability", "summon", "fc")
                        else ("eot_boss" if in_boss_turn else "in_attack")
                    )
                    for d_item in d_list:
                        if not isinstance(d_item, dict):
                            continue
                        val = _safe_int(d_item.get("value"), 0)
                        if val <= 0:
                            continue
                        bucket = "plain_or_dot" if _is_plain_hit(d_item, step) else base_bucket
                        _add_dmg(bucket, val, is_hit=True, plain_origin=p_origin)
            elif step.get("to") == "player":
                for d_item in step.get("list") or []:
                    if isinstance(d_item, dict):
                        boss_damage_to_players += _safe_int(d_item.get("value"), 0)
        elif cmd == "loop_damage":
            if step.get("to") == "boss":
                d_list = step.get("list")
                if isinstance(d_list, list):
                    base_bucket, _origin = _classify_damage_step(
                        packet_kind, idx, scenario, in_boss_turn=in_boss_turn
                    )
                    p_origin = (
                        "active"
                        if packet_kind in ("ability", "summon", "fc")
                        else ("eot_boss" if in_boss_turn else "in_attack")
                    )
                    for sub_group in d_list:
                        items = sub_group if isinstance(sub_group, list) else [sub_group]
                        for d_item in items:
                            if not isinstance(d_item, dict):
                                continue
                            val = _safe_int(d_item.get("value"), 0)
                            if val <= 0:
                                continue
                            bucket = "plain_or_dot" if _is_plain_hit(d_item, step) else base_bucket
                            _add_dmg(bucket, val, is_hit=True, plain_origin=p_origin)
        elif cmd == "slip":
            # DoT 跳伤（灼热/毒/裂伤等白字）
            if step.get("to") == "boss":
                val = _safe_int(step.get("damage") or step.get("value"), 0)
                if val > 0:
                    _add_dmg("plain_or_dot", val, is_hit=True, plain_origin="eot_boss")

    # 解析响应中的 status 快照（下一回合予兆、极法终末条、召唤/技能最新 CD）
    next_omens: list[str] = []
    ssi = status.get("special_skill_indicate")
    if isinstance(ssi, list) and ssi and isinstance(ssi[0], dict):
        raw_txt = ssi[0].get("interrupt_display_text")
        if isinstance(raw_txt, list):
            next_omens = [str(x).strip() for x in raw_txt if str(x).strip()]
        elif isinstance(raw_txt, str) and raw_txt.strip():
            next_omens = [raw_txt.strip()]

    time_limit_obj = status.get("unique_gauge_time_limit")
    unique_time_limit_s: float | None = None
    if isinstance(time_limit_obj, dict) and time_limit_obj.get("rest_time") is not None:
        unique_time_limit_s = _safe_float(time_limit_obj.get("rest_time"), 0.0)

    summon_recasts: list[int] = []
    if isinstance(status.get("summon"), list):
        summon_recasts = [_safe_int(s.get("recast"), 99) for s in status["summon"] if isinstance(s, dict)]
    sup_recast = None
    if isinstance(status.get("supporter"), dict) and status["supporter"].get("recast") is not None:
        sup_recast = _safe_int(status["supporter"].get("recast"), 0)

    status_formation = [
        _safe_int(x, -1) for x in (status.get("formation") or []) if _safe_int(x, -1) >= 0
    ]

    return {
        "damage_total": dmg_total,
        "damage_before_omen_end": dmg_before_omen_end,
        "damage_after_omen_end": dmg_after_omen_end,
        "plain_breakdown": plain_breakdown,
        "normal_plain_bonus": normal_plain_bonus,
        "hits_by_bucket": hits_by_bucket,
        "hits_total": sum(hits_by_bucket.values()),
        "hits_ge_2m_by_bucket": hits_ge_2m_by_bucket,
        "hits_ge_2m_total": sum(hits_ge_2m_by_bucket.values()),
        "per_char_damage": per_char_damage,
        "attack_multi": attack_multi,
        "ougi_count": ougi_count,
        "chain_count": max(chain_count, ougi_count) if (chain_count >= 2 or ougi_count >= 2) else 0,
        "omen_interrupted": omen_interrupted,
        "omen_ended": omen_ended,
        "boss_super_fired": boss_super_fired,
        "has_win": has_win,
        "has_lose": has_lose,
        "died_players": died_players,
        "boss_damage_to_players": boss_damage_to_players,
        "contribution_delta": contribution_delta,
        "debuff_events_count": debuff_events_count,
        "debuffs_landed": debuffs_landed,
        "dispels_landed": dispels_landed,
        "latest_boss_hp": latest_boss_hp,
        "latest_boss_hpmax": latest_boss_hpmax,
        "latest_boss_cond": latest_boss_cond,
        "latest_player_conds": latest_player_conds,
        "latest_unique_gauge": latest_unique_gauge,
        "status_turn": _safe_int(status.get("turn"), 0) if status.get("turn") is not None else None,
        "status_timer": _safe_int(status.get("timer"), 0) if status.get("timer") is not None else None,
        "status_fellow": _safe_int(status.get("fellow"), 0) if status.get("fellow") is not None else None,
        "status_formation": status_formation,
        "status_abilities": _parse_ability_dict(status.get("ability")) if status.get("ability") else {},
        "status_next_omens": next_omens,
        "status_unique_time_limit_s": unique_time_limit_s,
        "status_summon_recasts": summon_recasts,
        "status_supporter_recast": sup_recast,
        "status_fatal_chain": (
            latest_fc_gauge
            if latest_fc_gauge is not None
            else (
                _safe_int(status.get("chain_burst_gauge"), -1)
                if status.get("chain_burst_gauge") is not None
                else (
                    _safe_int(status.get("special_gauge"), -1)
                    if status.get("special_gauge") is not None
                    else (
                        _safe_int(status.get("fatal_chain"), -1)
                        if isinstance(status.get("fatal_chain"), (int, float, str))
                        else -1
                    )
                )
            )
        ),
    }


# ==============================================================================
# 5. 整场战报聚合 + 天元 5000w 双轨验算 + 予兆聚类 + Markdown 导出
# ==============================================================================

def _merge_add_dict(dst: dict[str, int], src: dict[str, int]) -> None:
    for k, v in src.items():
        dst[k] = dst.get(k, 0) + int(v or 0)


def _skill_dmg_sum(buckets: dict[str, int], *, include_plain: bool = False) -> int:
    """汇总技伤侧口径（主动技伤 + 回合内自动技伤 + 回合末/反击技伤；可选含白字）。"""
    base = (
        int(buckets.get("active_skill", 0))
        + int(buckets.get("auto_skill", 0))
        + int(buckets.get("eot_or_counter_skill", 0))
    )
    if include_plain:
        base += int(buckets.get("plain_or_dot", 0))
    return base


def _simulate_tengen_50m(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """逐回合跑两套天元前 60%（HP > 40%）5000万累积对照模型：
      - Model A (YunCiaT 余数制 / %5000w)：对应侧特动触发态暂停累积，解除/发动后恢复；触发时按 acc %= 50_000_000 取余（等价于无上限累积、每跨过 5000w 整数倍触发一次）
      - Model B (朴素清零)：触发对应侧试炼直接清零
    同时记录每回合白字单独增量与下回合实际观测予兆是否吻合预测。
    """
    y_ougi = 0
    y_skill = 0
    y_ougi_uncapped = 0
    y_skill_uncapped = 0
    n_ougi = 0
    n_skill = 0
    plain_cum = 0

    rows: list[dict[str, Any]] = []
    for idx, t in enumerate(turns):
        pre = t.get("pre_state") or {}
        hp_pct = _safe_float(pre.get("boss_hp_pct"), 100.0)
        omen_text = str(pre.get("omen_text") or "")
        omen_info = classify_tengen_omen(omen_text)
        cat = omen_info["category"]

        # 40% 及以后不再属于前 60% 5000w 机制
        if hp_pct <= 40.0 or cat in ("trial40", "final15"):
            t["tengen_50m"] = {
                "active_phase": False,
                "omen_category": cat,
                "omen_label": omen_info["label"],
            }
            continue

        # 1. 回合开始：若本回合实际触发了奥义侧或技伤侧试炼，先按模型取余/清零
        if cat == "ougi":
            y_ougi %= 50_000_000
            y_ougi_uncapped = max(0, y_ougi_uncapped - 50_000_000)
            n_ougi = 0
        elif cat == "skill":
            y_skill %= 50_000_000
            y_skill_uncapped = max(0, y_skill_uncapped - 50_000_000)
            n_skill = 0

        metrics = t.get("combat_metrics") or {}
        d_all = metrics.get("damage") or {}
        d_after = metrics.get("damage_after_omen_end") or {}

        turn_ougi_all = int(d_all.get("ougi", 0))
        turn_skill_all = _skill_dmg_sum(d_all, include_plain=False)
        turn_plain_all = int(d_all.get("plain_or_dot", 0))
        turn_ougi_after = int(d_after.get("ougi", 0))
        turn_skill_after = _skill_dmg_sum(d_after, include_plain=False)

        # 2. 按 YunCiaT 规则计入本回合有效增量
        if cat == "ougi":
            eff_ougi = turn_ougi_after
            eff_skill = turn_skill_all
        elif cat == "skill":
            eff_ougi = turn_ougi_all
            eff_skill = turn_skill_after
        else:
            # 无予兆 / 满豆 / 90/70/50% 血量特动：两侧照常计入
            eff_ougi = turn_ougi_all
            eff_skill = turn_skill_all

        y_ougi_uncapped += eff_ougi
        y_skill_uncapped += eff_skill
        y_ougi += eff_ougi
        y_skill += eff_skill
        n_ougi += eff_ougi
        n_skill += eff_skill
        plain_cum += turn_plain_all

        # 3. 预测下一回合侧（不抢占血量特动）
        if y_ougi >= 50_000_000:
            pred_y = "ougi"
        elif y_skill >= 50_000_000:
            pred_y = "skill"
        else:
            pred_y = "ct_or_none"

        if n_ougi >= 50_000_000:
            pred_n = "ougi"
        elif n_skill >= 50_000_000:
            pred_n = "skill"
        else:
            pred_n = "ct_or_none"

        next_actual = ""
        next_hp_pct = 100.0
        if idx + 1 < len(turns):
            nxt_pre = turns[idx + 1].get("pre_state") or {}
            next_hp_pct = _safe_float(nxt_pre.get("boss_hp_pct"), 100.0)
            nxt_omen = str(nxt_pre.get("omen_text") or "")
            next_actual = classify_tengen_omen(nxt_omen)["category"]

        # 下一回合若仍在 >40% 且非血量/40%特动，比对模型预测命中情况
        y_match: bool | None = None
        n_match: bool | None = None
        if next_hp_pct > 40.0 and next_actual in ("ougi", "skill", "ct", "none"):
            norm_actual = next_actual if next_actual in ("ougi", "skill") else "ct_or_none"
            y_match = (pred_y == norm_actual)
            n_match = (pred_n == norm_actual)

        info = {
            "active_phase": True,
            "omen_category": cat,
            "omen_label": omen_info["label"],
            "effective_ougi_added": eff_ougi,
            "effective_skill_added": eff_skill,
            "turn_plain_damage": turn_plain_all,
            "yunciat_cap90m": {
                "ougi": y_ougi,
                "skill": y_skill,
                "ougi_uncapped": y_ougi_uncapped,
                "skill_uncapped": y_skill_uncapped,
                "predict_next": pred_y,
                "match_next": y_match,
            },
            "naive_reset": {
                "ougi": n_ougi,
                "skill": n_skill,
                "predict_next": pred_n,
                "match_next": n_match,
            },
            "plain_cumulative": plain_cum,
            "next_actual_category": next_actual,
        }
        t["tengen_50m"] = info
        rows.append({"turn": t.get("turn"), **info})
    return rows


def _summarize_omen_solvers(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把整场战斗遇到过的予兆按原文聚类，汇总每次解法、解除结果与关键指标。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for t in turns:
        pre = t.get("pre_state") or {}
        omen_text = str(pre.get("omen_text") or "").strip()
        if not omen_text:
            continue
        post = t.get("post_state") or {}
        metrics = t.get("combat_metrics") or {}
        action_labels = [a.get("summary") or a.get("kind") for a in (t.get("actions") or [])]
        grouped.setdefault(omen_text, []).append({
            "turn": t.get("turn"),
            "boss_hp_pct": pre.get("boss_hp_pct"),
            "cleared": bool(post.get("omen_interrupted")),
            "boss_super_fired": bool(post.get("boss_super_fired")),
            "actions": action_labels,
            "hits_total": metrics.get("hits_total", 0),
            "hits_ge_2m": metrics.get("hits_ge_2m_total", 0),
            "ta_count": (metrics.get("attack_multi") or {}).get("ta", 0),
            "ougi_count": metrics.get("ougi_count", 0),
            "debuffs_new": max(
                int(metrics.get("debuffs_landed") or 0),
                len(metrics.get("boss_debuffs_added") or []),
            ),
            "dispels": int(metrics.get("dispels_landed") or 0),
            "total_damage": sum((metrics.get("damage") or {}).values()),
        })

    out: list[dict[str, Any]] = []
    for omen_text, cases in grouped.items():
        cleared_cnt = sum(1 for c in cases if c["cleared"])
        out.append({
            "omen_text": omen_text,
            "tengen_tag": classify_tengen_omen(omen_text).get("label", ""),
            "count": len(cases),
            "cleared_count": cleared_cnt,
            "cases": cases,
        })
    return out


def _extract_start_snapshot(start_raw: dict[str, Any], my_uid: str = "") -> dict[str, Any]:
    boss_params = (start_raw.get("boss") or {}).get("param") or []
    b0 = boss_params[0] if isinstance(boss_params, list) and boss_params and isinstance(boss_params[0], dict) else {}
    hp = _safe_int(b0.get("hp"), 0)
    hpmax = max(1, _safe_int(b0.get("hpmax"), 1))
    hp_pct = round(hp / hpmax * 100.0, 2)

    ssi = (start_raw.get("status") or {}).get("special_skill_indicate") or start_raw.get("special_skill_indicate")
    omens: list[str] = []
    if isinstance(ssi, list) and ssi and isinstance(ssi[0], dict):
        rt = ssi[0].get("interrupt_display_text")
        if isinstance(rt, list):
            omens = [str(x).strip() for x in rt if str(x).strip()]
        elif isinstance(rt, str) and rt.strip():
            omens = [rt.strip()]

    ug = start_raw.get("unique_gauge") if isinstance(start_raw.get("unique_gauge"), dict) else None
    ug_tl = start_raw.get("unique_gauge_time_limit") if isinstance(start_raw.get("unique_gauge_time_limit"), dict) else None

    ab_by_pos = _parse_ability_dict(start_raw.get("ability"))
    formation = [
        _safe_int(v.get("pos"), -1)
        for v in (start_raw.get("ability") or {}).values()
        if isinstance(v, dict) and _safe_int(v.get("pos"), -1) >= 0
    ]

    p_params = (start_raw.get("player") or {}).get("param") or []
    party_status: list[dict[str, Any]] = []
    for pos in formation:
        if 0 <= pos < len(p_params) and isinstance(p_params[pos], dict):
            pp = p_params[pos]
            party_status.append({
                "pos": pos,
                "name": clean_gbf_text(pp.get("name")),
                "hp": _safe_int(pp.get("hp"), 0),
                "hpmax": _safe_int(pp.get("hpmax"), 0),
                "recast": _safe_int(pp.get("recast"), 0),
                "alive": bool(pp.get("alive", True)),
                "condition": _extract_conditions(pp.get("condition"), my_uid=my_uid),
                "skills_recast": [
                    {"id": a["ability_id"], "name": a["name"], "recast": a["recast"], "usable": a["usable"]}
                    for a in ab_by_pos.get(pos, [])
                ],
            })

    temp = start_raw.get("temporary") if isinstance(start_raw.get("temporary"), dict) else {}
    potions = {
        "small": _safe_int(temp.get("small"), 0),
        "large": _safe_int(temp.get("large"), 0),
    }

    members = start_raw.get("multi_raid_member_info")
    member_count = len(members) if isinstance(members, list) else 1

    b_name = clean_gbf_text(
        b0.get("monster")
        or (b0.get("name") or {}).get("ja")
        if isinstance(b0.get("name"), dict)
        else b0.get("monster")
    )
    b_cond = _extract_conditions(b0.get("condition"), my_uid=my_uid)
    fc_val = 0
    if start_raw.get("chain_burst_gauge") is not None:
        fc_val = _safe_int(start_raw.get("chain_burst_gauge"), 0)
    elif start_raw.get("special_gauge") is not None:
        fc_val = _safe_int(start_raw.get("special_gauge"), 0)
    elif isinstance(start_raw.get("fatal_chain"), (int, float, str)):
        fc_val = _safe_int(start_raw.get("fatal_chain"), 0)

    return {
        "turn": _safe_int(start_raw.get("turn"), 1),
        "timer": _safe_int(start_raw.get("timer"), 0),
        "boss_name": b_name,
        "boss_hp": hp,
        "boss_hpmax": hpmax,
        "boss_hp_pct": hp_pct,
        "boss_ct": _safe_int(b0.get("recast"), 0),
        "boss_ct_max": _safe_int(b0.get("recastmax"), 0),
        "boss_condition": b_cond,
        "tengen_state": extract_tengen_boss_state(b_name, b_cond),
        "omen_list": omens,
        "omen_text": " | ".join(omens),
        "unique_gauge": {"id": str(ug.get("id") or ""), "value": ug.get("value")} if ug else None,
        "unique_time_limit_s": _safe_float(ug_tl.get("rest_time"), 0.0) if ug_tl and ug_tl.get("rest_time") is not None else None,
        "formation": formation,
        "party_status": party_status,
        "fatal_chain": fc_val,
        "special_skill_flag": _safe_int(start_raw.get("special_skill_flag"), 1),
        "potions": potions,
        "fellow": member_count,
        "is_trial_multi": bool(start_raw.get("is_trial_multi")),
    }


def load_raw_packets_jsonl(jsonl_path: str | Path) -> list[dict[str, Any]]:
    """读取无损原始包 JSONL 文件（容错跳过尾部不完整行）。"""
    p = Path(jsonl_path)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    with p.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
            except ValueError:
                continue
    return out


def build_battle_report(
    packets: list[dict[str, Any]],
    *,
    cached_deck: dict[str, Any] | None = None,
    strategy_notes: str = "",
    chapter_name: str = "",
    forced_result: str = "",
) -> dict[str, Any]:
    """将整场无损 raw_packets 聚合为完整的结构化高难战斗报告。"""
    if not packets:
        return {
            "schema_version": 1,
            "meta": {"raid_id": "", "boss_name": "", "total_turns": 0, "result": "empty"},
            "deck": {},
            "strategy_notes": strategy_notes,
            "turns": [],
            "omen_solvers": [],
            "tengen_50m_summary": {},
        }

    raid_id = ""
    quest_id = ""
    boss_name = ""
    raid_kind = ""
    started_at = ""
    ended_at = ""
    result = "in_progress"
    backup_sent_at_turn: int | None = None
    backup_sent_at_hp_pct: float | None = None
    max_fellow = 1
    reload_count = 0
    is_trial_multi = False

    first_battle_party: dict[str, Any] = {"formation": [], "characters": [], "battle_summons": []}
    extra_abilities_by_pos: dict[int, list[dict[str, Any]]] = {}
    ability_name_map: dict[str, str] = {}
    summon_name_map: dict[str, str] = {}
    sub_abilities: dict[str, dict[str, dict[str, str]]] = {}

    cur_state: dict[str, Any] = {
        "turn": 1,
        "timer": 0,
        "boss_hp": 0,
        "boss_hpmax": 1,
        "boss_hp_pct": 100.0,
        "boss_ct": 0,
        "boss_ct_max": 0,
        "boss_condition": {"buff": [], "debuff": []},
        "omen_list": [],
        "omen_text": "",
        "unique_gauge": None,
        "unique_time_limit_s": None,
        "formation": [],
        "party_status": [],
        "fatal_chain": 0,
        "special_skill_flag": 1,
        "guard_status": {},
        "potions": {"small": 0, "large": 0},
        "fellow": 1,
    }

    turns: list[dict[str, Any]] = []
    cur_turn: dict[str, Any] | None = None
    turn_omen_state = "none"

    def _register_abilities(ab_by_pos: dict[int, list[dict[str, Any]]]) -> None:
        for pos, skills in ab_by_pos.items():
            if skills:
                extra_abilities_by_pos[pos] = skills
                for s in skills:
                    if s.get("ability_id") and s.get("name"):
                        ability_name_map[s["ability_id"]] = s["name"]

    def _new_turn_entry(turn_no: int, snapshot: dict[str, Any]) -> dict[str, Any]:
        nonlocal turn_omen_state
        turn_omen_state = "active" if snapshot.get("omen_text") else "none"
        return {
            "turn": turn_no,
            "pre_state": json.loads(json.dumps(snapshot)),
            "actions": [],
            "combat_metrics": {
                "damage": _empty_bucket_map(),
                "damage_before_omen_end": _empty_bucket_map(),
                "damage_after_omen_end": _empty_bucket_map(),
                "plain_breakdown": {"active": 0, "in_attack": 0, "eot_boss": 0},
                "normal_plain_bonus": 0,
                "hits_by_bucket": _empty_bucket_map(),
                "hits_total": 0,
                "hits_ge_2m_by_bucket": _empty_bucket_map(),
                "hits_ge_2m_total": 0,
                "attack_multi": {"sa": 0, "da": 0, "ta": 0, "ta_chars": []},
                "ougi_count": 0,
                "chain_count": 0,
                "boss_damage_to_players": 0,
                "contribution_delta": 0.0,
                "boss_debuffs_added": [],
                "debuff_events_count": 0,
                "debuffs_landed": 0,
                "dispels_landed": 0,
            },
            "post_state": {
                "omen_interrupted": False,
                "omen_cleared_before_attack": False,
                "boss_super_fired": False,
                "boss_hp": snapshot.get("boss_hp", 0),
                "boss_hp_pct": snapshot.get("boss_hp_pct", 100.0),
                "next_omen_text": "",
                "boss_buffs_added": [],
                "boss_buffs_removed": [],
                "died_players": [],
                "unique_time_limit_s": snapshot.get("unique_time_limit_s"),
                "reloaded": False,
            },
        }

    def _ensure_turn() -> dict[str, Any]:
        nonlocal cur_turn
        if cur_turn is None:
            cur_turn = _new_turn_entry(_safe_int(cur_state.get("turn"), 1), cur_state)
            turns.append(cur_turn)
        return cur_turn

    def _finalize_turn_diffs(t_obj: dict[str, Any]) -> None:
        pre_cond = (t_obj.get("pre_state") or {}).get("boss_condition") or {}
        pre_buffs = {b.get("status") for b in pre_cond.get("buff") or [] if b.get("status")}
        pre_debuffs = {
            (d.get("status"), d.get("turn", ""), d.get("value", ""))
            for d in pre_cond.get("debuff") or []
            if d.get("status")
        }
        post_cond = cur_state.get("boss_condition") or {}
        post_buffs = {b.get("status") for b in post_cond.get("buff") or [] if b.get("status")}
        post_debuffs_added = [
            d.get("status")
            for d in post_cond.get("debuff") or []
            if d.get("status") and (d.get("status"), d.get("turn", ""), d.get("value", "")) not in pre_debuffs
        ]
        t_obj["post_state"]["boss_buffs_added"] = sorted(post_buffs - pre_buffs)
        t_obj["post_state"]["boss_buffs_removed"] = sorted(pre_buffs - post_buffs)
        t_obj["post_state"]["boss_hp"] = cur_state.get("boss_hp", 0)
        t_obj["post_state"]["boss_hp_pct"] = cur_state.get("boss_hp_pct", 0.0)
        t_obj["post_state"]["next_omen_text"] = cur_state.get("omen_text", "")
        t_obj["post_state"]["unique_time_limit_s"] = cur_state.get("unique_time_limit_s")
        t_obj["combat_metrics"]["boss_debuffs_added"] = post_debuffs_added

    for pkt in packets:
        ts = str(pkt.get("ts") or "")
        if ts and not started_at:
            started_at = ts
        if ts:
            ended_at = ts

        kind = str(pkt.get("kind") or "")
        path = str(pkt.get("path") or "")
        req = pkt.get("request") if isinstance(pkt.get("request"), dict) else _parse_json_str(pkt.get("request_raw"))
        res = pkt.get("response") if isinstance(pkt.get("response"), dict) else {}

        if not raid_id:
            raid_id = str(pkt.get("raid_id") or res.get("raid_id") or req.get("raid_id") or "").strip()

        # 1. start.json（开局或 F5 重载同步）
        if kind == "start":
            if not quest_id:
                quest_id = str(res.get("quest_id") or "")
            snap = _extract_start_snapshot(res)
            if snap["boss_name"] and not boss_name:
                boss_name = snap["boss_name"]
            if snap.get("is_trial_multi"):
                is_trial_multi = True
            if snap["fellow"] > max_fellow:
                max_fellow = snap["fellow"]

            b_party = extract_battle_party_from_start(res)
            if not first_battle_party["characters"]:
                first_battle_party = b_party
                for s in b_party.get("battle_summons") or []:
                    if s.get("name"):
                        if s.get("id"):
                            summon_name_map[s["id"]] = s["name"]
                        slot_k = str(s.get("slot") or "")
                        if slot_k == "supporter":
                            summon_name_map["supporter"] = s["name"]
                        elif slot_k.startswith("slot"):
                            summon_name_map[slot_k[4:]] = s["name"]
            _register_abilities(_parse_ability_dict(res.get("ability")))

            is_reload = cur_turn is not None
            if is_reload:
                reload_count += 1

            # 更新当前状态快照
            cur_state.update(snap)
            if is_reload and cur_turn is not None:
                if snap["turn"] == cur_turn["turn"]:
                    cur_turn["post_state"]["reloaded"] = True
                    if not cur_turn["actions"]:
                        # A 出去推进到新回合后立刻 F5：用更完整的 start.json 刷新本回合 pre_state
                        cur_turn["pre_state"] = json.loads(json.dumps(cur_state))
                        turn_omen_state = "active" if cur_state.get("omen_text") else "none"
                    cur_turn["actions"].append({
                        "kind": "reload",
                        "ts": ts,
                        "summary": f"F5刷新同步(HP:{snap['boss_hp_pct']}%)",
                    })
                else:
                    # F5 跨进了新回合（比如上一回合 A 出去但未抓到 attack 包或刚结束）
                    _finalize_turn_diffs(cur_turn)
                    cur_turn = _new_turn_entry(snap["turn"], cur_state)
                    turns.append(cur_turn)
            else:
                cur_turn = _new_turn_entry(snap["turn"], cur_state)
                turns.append(cur_turn)
                # 开幕 scenario（极法 Paradise Lost 等开幕伤害）
                if isinstance(res.get("scenario"), list) and res["scenario"]:
                    parsed = parse_scenario_packet("start", res, active_omen_before=False)
                    if parsed["latest_boss_hp"] is not None:
                        cur_state["boss_hp"] = parsed["latest_boss_hp"]
                        cur_state["boss_hp_pct"] = round(cur_state["boss_hp"] / max(1, cur_state["boss_hpmax"]) * 100.0, 2)
                    if parsed["latest_boss_cond"]:
                        cur_state["boss_condition"] = parsed["latest_boss_cond"]
            continue

        # 2. 子技能 / 暗器元数据
        if kind == "select_if":
            aid = str(req.get("ability_id") or "").strip()
            sel = res.get("select_ability_info")
            if aid and isinstance(sel, dict):
                sub_map: dict[str, dict[str, str]] = {}
                for item in sel.values():
                    if isinstance(item, dict):
                        idx_k = str(item.get("index") or "")
                        if idx_k:
                            sub_map[idx_k] = {
                                "id": str(item.get("action_id") or ""),
                                "name": clean_gbf_text(item.get("name")),
                                "description": clean_gbf_text(item.get("comment") or item.get("text")),
                            }
                if sub_map:
                    sub_abilities[aid] = sub_map
            continue

        if kind == "hiddenweapon":
            hw = ((res.get("hiddenweapon_info") or {}).get("set_hidden_weapon")) or {}
            if isinstance(hw, dict):
                sub_map = {}
                for item in hw.values():
                    if isinstance(item, dict):
                        pos_k = str(item.get("set_pos") or "")
                        hid = str(item.get("hiddenweapon_id") or "")
                        if pos_k and hid:
                            sub_map[pos_k] = {
                                "id": hid,
                                "name": clean_gbf_text(item.get("name")),
                                "description": clean_gbf_text(item.get("comment") or item.get("text")),
                            }
                if sub_map:
                    for hw_aid in _HIDDEN_WEAPON_ABILITY_IDS:
                        sub_abilities[hw_aid] = dict(sub_map)
            continue

        # 3. 辅助设置动作（Guard、奥义开关、发码救援）
        if kind == "guard_setting":
            t_obj = _ensure_turn()
            gs = res.get("guard_status")
            summary = "切换Guard"
            if isinstance(gs, dict):
                flags = []
                for v in gs.values():
                    if isinstance(v, dict):
                        tnum = _safe_int(v.get("target_num"), -1)
                        on = bool(_safe_int(v.get("is_guard_status"), 0))
                        cur_state["guard_status"][str(tnum)] = on
                        flags.append(f"{tnum}:{'G' if on else 'off'}")
                if flags:
                    summary = f"Guard({','.join(flags)})"
            t_obj["actions"].append({"kind": "guard", "ts": ts, "summary": summary, "guard_status": gs})
            continue

        if kind == "special_skill_setting":
            t_obj = _ensure_turn()
            flag = _safe_int(req.get("value"), 1)
            cur_state["special_skill_flag"] = flag
            t_obj["actions"].append({
                "kind": "ougi_toggle",
                "ts": ts,
                "value": flag,
                "summary": "开奥义" if flag == 0 else "关奥义",
            })
            continue

        if kind == "assist":
            t_obj = _ensure_turn()
            if backup_sent_at_turn is None:
                backup_sent_at_turn = t_obj["turn"]
                backup_sent_at_hp_pct = cur_state.get("boss_hp_pct")
            t_obj["actions"].append({
                "kind": "assist",
                "ts": ts,
                "path": path,
                "summary": f"发码/救援(HP:{cur_state.get('boss_hp_pct')}%)",
            })
            continue

        if kind == "ws":
            # 只读 WS 帧：记录路人进场与后半程血量跳变
            ws_ev = pkt.get("ws_event") if isinstance(pkt.get("ws_event"), dict) else {}
            if ws_ev.get("type") == "memberJoin":
                max_fellow += 1
                t_obj = _ensure_turn()
                nick = str(ws_ev.get("nickname") or "路人")
                t_obj["actions"].append({
                    "kind": "member_join",
                    "ts": ts,
                    "summary": f"路人进场({nick})",
                })
            elif ws_ev.get("type") == "bossUpdate":
                hp_val = _safe_int(ws_ev.get("hp"), -1)
                if hp_val >= 0 and cur_state["boss_hpmax"] > 0:
                    cur_state["boss_hp"] = hp_val
                    cur_state["boss_hp_pct"] = round(hp_val / cur_state["boss_hpmax"] * 100.0, 2)
            continue

        # 4. 核心战斗动作包（ability / summon / fc / temporary / recovery / attack）
        if kind in ("ability", "summon", "fc", "temporary", "event_temporary", "recovery", "attack"):
            t_obj = _ensure_turn()
            parsed = parse_scenario_packet(
                kind,
                res,
                omen_state=turn_omen_state,
            )

            # 更新技能字典（换人/变身时）
            if parsed["status_abilities"]:
                _register_abilities(parsed["status_abilities"])

            # 组装人类可读动作摘要
            action_rec: dict[str, Any] = {
                "kind": kind,
                "ts": ts,
                "damage": sum(parsed["damage_total"].values()),
                "hits": parsed["hits_total"],
                "hits_ge_2m": parsed["hits_ge_2m_total"],
                "omen_interrupted": parsed["omen_interrupted"],
            }
            if kind == "ability":
                aid = str(req.get("ability_id") or "").strip()
                sub_p = req.get("ability_sub_param")
                cnum = _safe_int(req.get("ability_character_num"), -1)
                aim_raw = req.get("ability_aim_num")
                # 优先取 scenario 里真实发动名（如 アセンダンス・ブルー / ザ・ファイナル・アブスティエンス）
                sc_aname = ""
                for stp in res.get("scenario") or []:
                    if isinstance(stp, dict) and stp.get("cmd") == "ability" and stp.get("name"):
                        sc_aname = clean_gbf_text(stp.get("name"))
                        break
                aname = sc_aname or ability_name_map.get(aid) or ""
                sub_name = ""
                if isinstance(sub_p, list) and sub_p and aid in sub_abilities:
                    sub_hit = sub_abilities[aid].get(str(sub_p[0]))
                    if sub_hit:
                        sub_name = sub_hit.get("name") or str(sub_p[0])
                cname = ""
                chars = first_battle_party.get("characters") or []
                if 0 <= cnum < len(chars):
                    cname = chars[cnum].get("name") or f"P{cnum + 1}"
                aim_s = ""
                if aim_raw is not None and str(aim_raw) != "":
                    aim_idx = _safe_int(aim_raw, -1)
                    if 0 <= aim_idx < len(chars):
                        aim_s = f"->{chars[aim_idx].get('name') or f'P{aim_idx + 1}'}"
                    elif aim_idx >= 0:
                        aim_s = f"->P{aim_idx + 1}"
                label_ab = f"{aname or aid}" + (f"[{sub_name}]" if sub_name else "") + aim_s
                action_rec.update({
                    "ability_id": aid,
                    "ability_name": aname,
                    "character_num": cnum,
                    "character_name": cname,
                    "sub_param": sub_p,
                    "aim_num": aim_raw,
                    "summary": f"{cname}:{label_ab}" if cname else label_ab,
                })
            elif kind == "summon":
                sid = str(req.get("summon_id") or "").strip()
                is_q = bool(req.get("is_quick_summon"))
                sname = summon_name_map.get(sid) or sid or "召唤"
                call_name = ""
                for stp in res.get("scenario") or []:
                    if isinstance(stp, dict) and stp.get("cmd") == "summon" and stp.get("name"):
                        call_name = clean_gbf_text(stp.get("name"))
                        break
                wing_tag = ""
                if sname == "トリプルゼロ":
                    if "アイン" in call_name:
                        wing_tag = "(白翼)"
                    elif "パラダイス" in call_name:
                        wing_tag = "(黑翼强解)"
                action_rec.update({
                    "summon_id": sid,
                    "summon_name": sname,
                    "call_name": call_name,
                    "is_quick_summon": is_q,
                    "summary": f"{'Q召:' if is_q else '召:'}{sname}{wing_tag}",
                })
            elif kind == "fc":
                action_rec["summary"] = "FC(FatalChain)"
            elif kind in ("temporary", "event_temporary", "recovery"):
                iid = str(req.get("item_id") or "").strip()
                cnum = req.get("character_num")
                chars = first_battle_party.get("characters") or []
                if cnum is not None and str(cnum) != "":
                    ci = _safe_int(cnum, -1)
                    target_name = chars[ci].get("name") if 0 <= ci < len(chars) else f"P{ci + 1}"
                    item_label = f"绿药(->{target_name})"
                elif iid == "1":
                    item_label = "绿药"
                elif iid == "2" or kind == "temporary":
                    item_label = "蓝药(全队)"
                else:
                    item_label = f"道具{iid or kind}"
                action_rec["summary"] = item_label
            elif kind == "attack":
                ougi_flag = _safe_int(req.get("lock"), cur_state.get("special_skill_flag", 1))
                cur_state["special_skill_flag"] = ougi_flag
                action_rec["summary"] = (
                    f"A({'奥义ON' if ougi_flag == 0 else '奥义OFF'}"
                    f" {parsed['ougi_count']}奥/{parsed['attack_multi']['ta']}TA"
                    f" {_fmt_wan(sum(parsed['damage_total'].values()))})"
                )

            t_obj["actions"].append(action_rec)

            # 累加本回合战斗指标
            cm = t_obj["combat_metrics"]
            _merge_add_dict(cm["damage"], parsed["damage_total"])
            _merge_add_dict(cm["damage_before_omen_end"], parsed["damage_before_omen_end"])
            _merge_add_dict(cm["damage_after_omen_end"], parsed["damage_after_omen_end"])
            _merge_add_dict(cm["plain_breakdown"], parsed["plain_breakdown"])
            cm["normal_plain_bonus"] += parsed["normal_plain_bonus"]
            _merge_add_dict(cm["hits_by_bucket"], parsed["hits_by_bucket"])
            cm["hits_total"] += parsed["hits_total"]
            _merge_add_dict(cm["hits_ge_2m_by_bucket"], parsed["hits_ge_2m_by_bucket"])
            cm["hits_ge_2m_total"] += parsed["hits_ge_2m_total"]
            cm["attack_multi"]["sa"] += parsed["attack_multi"]["sa"]
            cm["attack_multi"]["da"] += parsed["attack_multi"]["da"]
            cm["attack_multi"]["ta"] += parsed["attack_multi"]["ta"]
            cm["attack_multi"]["ta_chars"].extend(parsed["attack_multi"]["ta_chars"])
            cm["ougi_count"] += parsed["ougi_count"]
            cm["chain_count"] = max(cm["chain_count"], parsed["chain_count"])
            cm["boss_damage_to_players"] += parsed["boss_damage_to_players"]
            cm["contribution_delta"] += parsed["contribution_delta"]
            cm["debuff_events_count"] += parsed["debuff_events_count"]
            cm["debuffs_landed"] += parsed["debuffs_landed"]
            cm["dispels_landed"] += parsed["dispels_landed"]

            # 予兆解除 / 特动发动状态推进（关键：攻击前解除后，同回合后续动作切为 ended → after_omen_end！）
            if parsed["omen_interrupted"]:
                t_obj["post_state"]["omen_interrupted"] = True
                if kind != "attack":
                    t_obj["post_state"]["omen_cleared_before_attack"] = True
                if turn_omen_state == "active":
                    turn_omen_state = "ended"
            if parsed["boss_super_fired"]:
                t_obj["post_state"]["boss_super_fired"] = True
                if turn_omen_state == "active":
                    turn_omen_state = "ended"
            if parsed["died_players"]:
                t_obj["post_state"]["died_players"].extend(parsed["died_players"])

            # 用响应更新最新 cur_state
            if parsed["latest_boss_hpmax"] and parsed["latest_boss_hpmax"] > 0:
                cur_state["boss_hpmax"] = parsed["latest_boss_hpmax"]
            if parsed["latest_boss_hp"] is not None:
                cur_state["boss_hp"] = parsed["latest_boss_hp"]
                cur_state["boss_hp_pct"] = round(
                    cur_state["boss_hp"] / max(1, cur_state["boss_hpmax"]) * 100.0, 2
                )
            if parsed["latest_boss_cond"] is not None:
                cur_state["boss_condition"] = parsed["latest_boss_cond"]
            if parsed["latest_unique_gauge"] is not None:
                cur_state["unique_gauge"] = parsed["latest_unique_gauge"]
            if parsed["status_unique_time_limit_s"] is not None:
                cur_state["unique_time_limit_s"] = parsed["status_unique_time_limit_s"]
            if parsed["status_timer"] is not None:
                cur_state["timer"] = parsed["status_timer"]
            if parsed["status_fellow"] is not None and parsed["status_fellow"] > max_fellow:
                max_fellow = parsed["status_fellow"]
                cur_state["fellow"] = parsed["status_fellow"]
            if parsed["status_formation"]:
                cur_state["formation"] = parsed["status_formation"]
            if parsed["status_fatal_chain"] >= 0:
                cur_state["fatal_chain"] = parsed["status_fatal_chain"]
            if parsed["status_next_omens"]:
                cur_state["omen_list"] = parsed["status_next_omens"]
                cur_state["omen_text"] = " | ".join(parsed["status_next_omens"])
            elif kind == "attack":
                # A 出去后若 status 未返回新予兆，清空上一回合予兆
                cur_state["omen_list"] = []
                cur_state["omen_text"] = ""

            if parsed["has_win"]:
                result = "win"
            elif parsed["has_lose"]:
                result = "lose"

            # Attack 回合结算完成 → 封口本回合，并推进到下一回合
            if kind == "attack":
                _finalize_turn_diffs(t_obj)
                if not parsed["has_win"] and not parsed["has_lose"]:
                    next_turn_no = (
                        parsed["status_turn"]
                        if (parsed["status_turn"] and parsed["status_turn"] > t_obj["turn"])
                        else (t_obj["turn"] + 1)
                    )
                    cur_state["turn"] = next_turn_no
                    cur_turn = _new_turn_entry(next_turn_no, cur_state)
                    turns.append(cur_turn)

    # 清理末尾空占位回合（无动作且非战斗中）
    if len(turns) >= 2 and not turns[-1]["actions"] and result in ("win", "lose"):
        turns.pop()
    elif turns:
        _finalize_turn_diffs(turns[-1])

    raid_kind = classify_high_diff_raid(quest_id, boss_name, chapter_name)
    deck_merged = merge_deck_with_battle(
        cached_deck,
        first_battle_party,
        extra_abilities_by_pos=extra_abilities_by_pos,
        sub_abilities=sub_abilities,
    )

    tengen_rows: list[dict[str, Any]] = []
    tengen_summary: dict[str, Any] = {}
    if raid_kind == "tengen":
        tengen_rows = _simulate_tengen_50m(turns)
        y_checked = [r for r in tengen_rows if r["yunciat_cap90m"]["match_next"] is not None]
        n_checked = [r for r in tengen_rows if r["naive_reset"]["match_next"] is not None]
        tengen_summary = {
            "model": "mod50m",
            "tracked_turns": len(tengen_rows),
            "yunciat_cap90m_hits": sum(1 for r in y_checked if r["yunciat_cap90m"]["match_next"]),
            "yunciat_cap90m_total": len(y_checked),
            "naive_reset_hits": sum(1 for r in n_checked if r["naive_reset"]["match_next"]),
            "naive_reset_total": len(n_checked),
        }

    omen_solvers = _summarize_omen_solvers(turns)
    total_damage_all = _empty_bucket_map()
    for t in turns:
        _merge_add_dict(total_damage_all, (t.get("combat_metrics") or {}).get("damage") or {})

    # 若包内未出现 win/lose，结合撤退包或外部封口原因标为 retreat
    if result == "in_progress":
        if any(str(p.get("kind") or "") == "retire" for p in packets):
            result = "retreat"
        elif forced_result in ("retreat", "win", "lose"):
            result = forced_result

    # 提炼高辨识度战局指纹（开局龙对 / 路线 / 终态血量 / 40%坩埚 / 终态短标）
    seen_pairs: list[str] = []
    crucible_at_40: int | None = None
    final_hp_pct: float = 100.0
    final_crucible_lv: int = 0
    final_halo_lv: int = 0
    final_pearls_cnt: int = 0
    for t in turns:
        pre = t.get("pre_state") or {}
        post = t.get("post_state") or {}
        ts = pre.get("tengen_state") or {}
        pr = str(ts.get("pair") or "")
        if pr in ("火风", "水土", "光暗") and pr not in seen_pairs:
            seen_pairs.append(pr)
        hp_pre = float(pre.get("boss_hp_pct", 100.0))
        hp_post = float(post.get("boss_hp_pct", hp_pre)) if post.get("boss_hp_pct") is not None else hp_pre
        final_hp_pct = round(hp_post, 1)
        c_lv = int(ts.get("crucible_lv") or 0)
        h_lv = int(ts.get("halo_lv") or 0)
        p_cnt = len(ts.get("pearls") or [])
        if hp_pre <= 40.0 and crucible_at_40 is None:
            crucible_at_40 = c_lv
        final_crucible_lv = c_lv
        final_halo_lv = h_lv
        final_pearls_cnt = p_cnt

    if not seen_pairs and raid_kind == "tengen":
        bn = boss_name or ""
        if "朱" in bn or "翠" in bn:
            seen_pairs.append("火风")
        elif "碧" in bn or "金" in bn:
            seen_pairs.append("水土")
        elif "白" in bn or "黒" in bn:
            seen_pairs.append("光暗")
    opening_pair = seen_pairs[0] if seen_pairs else ""
    route = "→".join(seen_pairs) if seen_pairs else ""
    stage_bits: list[str] = []
    if final_halo_lv > 0:
        stage_bits.append(f"轮{final_halo_lv}")
    elif crucible_at_40 is not None:
        stage_bits.append(f"坩{crucible_at_40}")
    elif final_crucible_lv > 0:
        stage_bits.append(f"坩{final_crucible_lv}")
    if final_pearls_cnt > 0:
        stage_bits.append(f"玉{final_pearls_cnt}")
    final_stage_tag = "·".join(stage_bits)

    return {
        "schema_version": 1,
        "meta": {
            "raid_id": raid_id,
            "quest_id": quest_id,
            "raid_kind": raid_kind or "other",
            "boss_name": boss_name or chapter_name or "未知Boss",
            "chapter_name": chapter_name,
            "started_at": started_at,
            "ended_at": ended_at,
            "result": result,
            "total_turns": len(turns),
            "packet_count": len(packets),
            "reload_count": reload_count,
            "is_trial_multi": is_trial_multi,
            "max_fellow": max_fellow,
            "is_solo_start": backup_sent_at_turn is None and max_fellow <= 1,
            "backup_sent_at_turn": backup_sent_at_turn,
            "backup_sent_at_hp_pct": backup_sent_at_hp_pct,
            "total_damage_by_bucket": total_damage_all,
            "opening_pair": opening_pair,
            "route": route,
            "final_hp_pct": final_hp_pct,
            "crucible_at_40": crucible_at_40,
            "final_crucible_lv": final_crucible_lv,
            "final_halo_lv": final_halo_lv,
            "final_pearls_cnt": final_pearls_cnt,
            "final_stage_tag": final_stage_tag,
        },
        "deck": deck_merged,
        "strategy_notes": strategy_notes,
        "turns": turns,
        "omen_solvers": omen_solvers,
        "tengen_50m_summary": tengen_summary,
    }


def render_battle_summary_md(report: dict[str, Any]) -> str:
    """将结构化战报渲染为人类 & AI 友好的 Markdown 复盘报告。"""
    meta = report.get("meta") or {}
    deck = report.get("deck") or {}
    turns = report.get("turns") or []
    solvers = report.get("omen_solvers") or []
    t50 = report.get("tengen_50m_summary") or {}
    notes = str(report.get("strategy_notes") or "").strip()

    lines: list[str] = []
    title_boss = meta.get("boss_name") or "未知副本"
    raid_kind = meta.get("raid_kind") or "other"
    lines.append(f"# 高难战斗全量复盘：{title_boss} (`raid_id={meta.get('raid_id', '')}`)")
    lines.append("")
    lines.append("## 1. 对局概览")
    trial_tag = " · `[练习房]`" if meta.get("is_trial_multi") else ""
    lines.append(f"- **副本类型**：`{raid_kind}` | `quest_id={meta.get('quest_id', '')}`{trial_tag}")
    lines.append(f"- **时间**：{meta.get('started_at', '')} → {meta.get('ended_at', '')}")
    lines.append(
        f"- **结果 / 回合 / 刷新**：`{meta.get('result', '')}` | 共 **{meta.get('total_turns', 0)}** 回合"
        f" | F5 同步 {meta.get('reload_count', 0)} 次 | 原始包 {meta.get('packet_count', 0)} 条"
    )
    if meta.get("backup_sent_at_turn") is not None:
        lines.append(
            f"- **发码救援节点**：第 **{meta['backup_sent_at_turn']}** 回合（Boss HP {meta.get('backup_sent_at_hp_pct')}%），最大人数 {meta.get('max_fellow', 1)}"
        )
    else:
        lines.append(f"- **参战形态**：全程 Solo（最大人数 {meta.get('max_fellow', 1)}）")

    tot_d = meta.get("total_damage_by_bucket") or {}
    grand_dmg = sum(tot_d.values())
    if grand_dmg > 0:
        lines.append(
            f"- **总伤害拆解（合计 {_fmt_wan(grand_dmg)}）**："
            f"普攻 {_fmt_wan(tot_d.get('normal', 0))} | "
            f"奥义 {_fmt_wan(tot_d.get('ougi', 0))} | "
            f"CB {_fmt_wan(tot_d.get('chain_burst', 0))} | "
            f"主动技 {_fmt_wan(tot_d.get('active_skill', 0))} | "
            f"自动技 {_fmt_wan(tot_d.get('auto_skill', 0))} | "
            f"回合末/反击技 {_fmt_wan(tot_d.get('eot_or_counter_skill', 0))} | "
            f"召唤 {_fmt_wan(tot_d.get('summon', 0))} | "
            f"FC {_fmt_wan(tot_d.get('fatal_chain', 0))} | "
            f"白字/DoT {_fmt_wan(tot_d.get('plain_or_dot', 0))}"
        )
    lines.append("")

    # 2. 用户轴原理备注
    lines.append("## 2. 轴原理与人工打法备注")
    if notes and notes != STRATEGY_NOTES_TEMPLATE.strip():
        lines.append(notes)
    else:
        lines.append("> （尚未填写：可在「高难录像」面板中补充本场轴的大致原理，然后点「重算战报」同步至此。）")
    lines.append("")

    # 3. 角色与技能说明、武器盘、召唤石
    lines.append("## 3. 编成快照（角色技能作用 / 武器盘 / 召唤石）")
    lines.append(
        f"- **编成来源**：`{deck.get('match_source', 'battle_only')}`"
        + (f"（编成号 `{deck.get('deck_priority')}`）" if deck.get("deck_priority") else "")
        + (" · 已含完整武器盘" if deck.get("has_weapon_grid") else " · 未缓存武器盘，仅含战内角色技能与召唤")
    )
    lines.append("")

    lines.append("### 3.1 参战角色与技能说明")
    for ch in deck.get("characters") or []:
        role_tag = f"主角·{ch.get('job_name')}" if ch.get("is_leader") and ch.get("job_name") else ("主角" if ch.get("is_leader") else f"位{ch.get('pos', 0) + 1}")
        ring_tag = " · 婚戒" if ch.get("has_ring") else ""
        lines.append(f"#### [{role_tag}] {ch.get('name', '')} (`pid={ch.get('pid', '')}`, MaxHP={ch.get('maxhp', 0)}{ring_tag})")
        if ch.get("ougi_name") or ch.get("ougi_description"):
            lines.append(f"- **奥义**：{ch.get('ougi_name', '')} — {ch.get('ougi_description', '')}")
        for ab in ch.get("abilities") or []:
            cd_str = ab.get("recast_comment") or (f"CD:{ab.get('recast')}" if ab.get("recast") else "")
            tp = ab.get("icon_type_label") or ab.get("icon_type") or ""
            desc = ab.get("description") or "（无说明）"
            lines.append(f"- **技能{ab.get('slot', '')}** `{ab.get('name', '')}` (ID:`{ab.get('ability_id', ab.get('action_id', ''))}` {tp} {cd_str})：{desc}")
            for sub in ab.get("sub_abilities") or []:
                lines.append(f"  - 子技能 `{sub.get('name', '')}` (`{sub.get('id', '')}`)：{sub.get('description', '')}")
        for sa in ch.get("support_abilities") or []:
            lines.append(f"- **被动**：`{sa.get('name', '')}` — {sa.get('description', '')}")
        if ch.get("artifacts"):
            art_txt = " / ".join(f"{a.get('name', '')} Lv{a.get('level', 0)}({a.get('value', '')})" for a in ch["artifacts"])
            lines.append(f"- **圣遗物**：{art_txt}")
        lines.append("")

    weapons = deck.get("weapons") or []
    if weapons:
        lines.append("### 3.2 武器盘")
        lines.append("| 格 | 武器名 | 等级/觉醒 | 技能与说明 |")
        lines.append("|---|---|---|---|")
        for w in weapons:
            slot_lbl = "主手" if w.get("is_main") else f"格{w.get('slot', '')}"
            sk_str = "；".join(
                f"{s.get('name', '')}({s.get('description', '')})" for s in (w.get("skills") or [])
            ) or "-"
            ar_str = f"Lv{w.get('level', 0)}" + (f" 觉醒{w.get('arousal_form')}Lv{w.get('arousal_level', 0)}" if w.get("arousal_form") else "")
            lines.append(f"| {slot_lbl} | {w.get('name', '')} | {ar_str} | {sk_str} |")
        lines.append("")

    summons_grid = deck.get("summons_grid") or []
    battle_summons = deck.get("battle_summons") or []
    if summons_grid or battle_summons:
        lines.append("### 3.3 召唤石")
        if battle_summons:
            for s in battle_summons:
                q_tag = " [Q召]" if s.get("is_quick") else ""
                lines.append(f"- **{s.get('slot', '')}** `{s.get('name', '')}`{q_tag} (ID:`{s.get('id', '')}`)：{s.get('comment', '')}")
        if summons_grid:
            sub_auras = [s for s in summons_grid if str(s.get("slot", "")).startswith("sub_aura")]
            if sub_auras:
                for s in sub_auras:
                    lines.append(f"- **{s.get('slot', '')}** `{s.get('name', '')}` (Lv{s.get('level', 0)})：{s.get('sub_aura_description') or s.get('aura_description') or ''}")
        lines.append("")

    # 4. 天元 5000w 假说验算汇总
    if t50:
        lines.append("## 4. 天元前 60% 5000万累积机制实机验算（对照 NGA tid=43280605）")
        lines.append(
            f"- 追踪前 60% 回合数：**{t50.get('tracked_turns', 0)}**"
            f" | **YunCiaT 假说（特动期暂停 + %5000w 取余）命中**：`{t50.get('yunciat_cap90m_hits', 0)}/{t50.get('yunciat_cap90m_total', 0)}`"
            f" | **朴素清零模型命中**：`{t50.get('naive_reset_hits', 0)}/{t50.get('naive_reset_total', 0)}`"
        )
        lines.append("")

    # 5. 逐回合总览表
    lines.append("## 5. 逐回合详细记录")
    if raid_kind == "tengen":
        lines.append("| T | HP% / 龙气坩埚 | 予兆 & 解除 | 动作序列 | 普攻 / 奥义 / 技伤(主+自+末) / 白字 | Hit(≥200w) / TA / DB / 驱 | 解除后增量(奥/技) | 5000w状态(Y模型 奥/技) |")
        lines.append("|---:|---|---|---|---|---|---|---|")
    else:
        lines.append("| T | HP% | 终末条/槽 | 予兆 & 解除 | 动作序列 | 普攻 / 奥义 / 技伤(主+自+末) / 白字 | Hit(≥200w) / TA / DB |")
        lines.append("|---:|---:|---|---|---|---|---|")

    for t in turns:
        pre = t.get("pre_state") or {}
        post = t.get("post_state") or {}
        cm = t.get("combat_metrics") or {}
        d = cm.get("damage") or {}
        da = cm.get("damage_after_omen_end") or {}
        omen_txt = str(pre.get("omen_text") or "-")
        if omen_txt != "-":
            omen_status = "✓解" if post.get("omen_interrupted") else ("✕吃" if post.get("boss_super_fired") else "…")
            if post.get("omen_cleared_before_attack"):
                omen_status = "✓A前解"
            omen_cell = f"{omen_txt} ({omen_status})"
        else:
            omen_cell = "-"

        acts = " → ".join(str(a.get("summary") or a.get("kind") or "") for a in (t.get("actions") or [])) or "-"
        acts = acts.replace("|", "/")
        omen_cell = omen_cell.replace("|", "/")

        dmg_cell = (
            f"{_fmt_wan(d.get('normal', 0))} / {_fmt_wan(d.get('ougi', 0))} / "
            f"{_fmt_wan(d.get('active_skill', 0))}+{_fmt_wan(d.get('auto_skill', 0))}+{_fmt_wan(d.get('eot_or_counter_skill', 0))} / "
            f"{_fmt_wan(d.get('plain_or_dot', 0))}"
        )
        db_cnt = max(int(cm.get("debuffs_landed") or 0), len(cm.get("boss_debuffs_added") or []))
        disp_cnt = int(cm.get("dispels_landed") or 0)
        hit_cell = (
            f"{cm.get('hits_total', 0)}({cm.get('hits_ge_2m_total', 0)}) / "
            f"{(cm.get('attack_multi') or {}).get('ta', 0)}TA / "
            f"{db_cnt}DB"
            + (f" / {disp_cnt}驱" if raid_kind == "tengen" else "")
        )

        if raid_kind == "tengen":
            ts = pre.get("tengen_state") or {}
            st_parts = [f"{pre.get('boss_hp_pct', 0):.1f}%"]
            if ts.get("pair"):
                st_parts.append(str(ts["pair"]))
            if ts.get("dragons"):
                st_parts.append("".join(f"{k}{v}" for k, v in ts["dragons"].items()))
            if ts.get("crucible_lv"):
                st_parts.append(f"坩{ts['crucible_lv']}")
            if ts.get("halo_lv"):
                act_s = f"活{ts.get('halo_activity', 0)}/6" if ts.get("halo_activity") else ""
                st_parts.append(f"轮{ts['halo_lv']}{act_s}")
            if ts.get("pearls"):
                st_parts.append(f"玉{len(ts['pearls'])}")
            hp_cell = " ".join(st_parts)

            after_cell = f"{_fmt_wan(da.get('ougi', 0))} / {_fmt_wan(_skill_dmg_sum(da))}"
            ti = t.get("tengen_50m") or {}
            if ti.get("active_phase"):
                yc = ti.get("yunciat_cap90m") or {}
                m_flag = ""
                if yc.get("match_next") is True:
                    m_flag = " ✓"
                elif yc.get("match_next") is False:
                    m_flag = f" ✕(实:{ti.get('next_actual_category')})"
                t50_cell = f"{_fmt_wan(yc.get('ougi', 0))}/{_fmt_wan(yc.get('skill', 0))}{m_flag}"
            else:
                t50_cell = "40%后"
            lines.append(
                f"| {t.get('turn')} | {hp_cell} | {omen_cell} | {acts} | {dmg_cell} | {hit_cell} | {after_cell} | {t50_cell} |"
            )
        else:
            tl = pre.get("unique_time_limit_s")
            ug = pre.get("unique_gauge")
            gauge_parts = []
            if tl is not None:
                gauge_parts.append(f"终末{int(round(tl))}s")
            if isinstance(ug, dict) and ug.get("value") is not None:
                gauge_parts.append(f"{ug.get('id') or '槽'}:{ug.get('value')}")
            gauge_cell = " ".join(gauge_parts) or "-"
            lines.append(
                f"| {t.get('turn')} | {pre.get('boss_hp_pct', 0):.1f}% | {gauge_cell} | {omen_cell} | {acts} | {dmg_cell} | {hit_cell} |"
            )
    lines.append("")

    # 6. 予兆解法聚类汇总（给下一阶段自动化 Playbook 直接用）
    if solvers:
        lines.append("## 6. 予兆解法聚类汇总（用于沉淀自动化 Playbook）")
        for s in solvers:
            tag = f" [{s['tengen_tag']}]" if s.get("tengen_tag") else ""
            lines.append(f"### {s['omen_text']}{tag}（遇到 {s['count']} 次，解除 {s['cleared_count']} 次）")
            for c in s.get("cases") or []:
                st = "✓解除" if c["cleared"] else ("✕吃特动" if c["boss_super_fired"] else "未结算")
                act_txt = " → ".join(c.get("actions") or [])
                lines.append(
                    f"- **T{c['turn']} ({c['boss_hp_pct']}%) [{st}]**：{act_txt}"
                    f" ｜ Hit={c['hits_total']} (≥200w:{c['hits_ge_2m']}), {c['ta_count']}TA, {c['ougi_count']}奥, +{c['debuffs_new']}DB"
                )
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


_REPORT_WRITE_LOCK = threading.Lock()


def _atomic_write_text(path: Path, text: str) -> None:
    """线程安全原子写盘：独立临时文件名 + Windows 并发 replace 退避重试，避免 [WinError 5]。"""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _REPORT_WRITE_LOCK:
        try:
            tmp.write_text(text, encoding="utf-8")
            for attempt in range(4):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt >= 3:
                        raise
                    time.sleep(0.06 * (attempt + 1))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass


def analyze_record_dir(
    record_dir: str | Path,
    *,
    deck_cache: DeckCache | None = None,
) -> dict[str, Any]:
    """从已有录制目录的 raw_packets.jsonl + deck_snapshot.json + strategy_notes.md 离线重算并落盘战报。"""
    rdir = Path(record_dir)
    packets = load_raw_packets_jsonl(rdir / "raw_packets.jsonl")

    cached_deck: dict[str, Any] | None = None
    deck_snap_path = rdir / "deck_snapshot.json"
    if deck_snap_path.exists():
        try:
            obj = json.loads(deck_snap_path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                cached_deck = obj
        except Exception:  # noqa: BLE001
            cached_deck = None

    meta_hint_path = rdir / "meta.json"
    chapter_name = ""
    forced_result = ""
    if meta_hint_path.exists():
        try:
            mh = json.loads(meta_hint_path.read_text(encoding="utf-8"))
            if isinstance(mh, dict):
                chapter_name = str(mh.get("chapter_name") or "")
                forced_result = str(mh.get("forced_result") or "")
        except Exception:  # noqa: BLE001
            pass

    if cached_deck is None and deck_cache is not None and packets:
        first_start = next((p.get("response") for p in packets if p.get("kind") == "start" and isinstance(p.get("response"), dict)), None)
        rid = str((packets[0].get("raid_id") or "") if packets else "")
        npc_ids: set[str] = set()
        if isinstance(first_start, dict):
            bp = extract_battle_party_from_start(first_start)
            npc_ids = {str(c.get("pid") or "") for c in bp.get("characters") or [] if c.get("pid") and not c.get("is_leader")}
        cached_deck = deck_cache.resolve_deck_for_raid(rid, npc_ids)
        if cached_deck is not None:
            deck_snap_path.write_text(json.dumps(cached_deck, ensure_ascii=False, indent=2), encoding="utf-8")

    notes_path = rdir / "strategy_notes.md"
    if not notes_path.exists():
        notes_path.write_text(STRATEGY_NOTES_TEMPLATE, encoding="utf-8")
    notes_txt = notes_path.read_text(encoding="utf-8", errors="replace")

    report = build_battle_report(
        packets,
        cached_deck=cached_deck,
        strategy_notes=notes_txt,
        chapter_name=chapter_name,
        forced_result=forced_result,
    )
    report_path = rdir / "battle_report.json"
    _atomic_write_text(report_path, json.dumps(report, ensure_ascii=False, indent=2))

    md_text = render_battle_summary_md(report)
    md_path = rdir / "battle_summary.md"
    _atomic_write_text(md_path, md_text)

    return report
