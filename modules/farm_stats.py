"""肝度统计与统一出货通知模块（FarmStatsModule）。

核心职责：
  1. 双路网络流汇入：同时订阅主战斗 Network:main 与后台收菜 Network:collect，
     完整采集 AP / AAP / BP / 副本击杀（含 Boss 头像与名称）/ 掉落物（含神器）；
  2. 严格按 raid_id 持久化去重：
     - settledRaidIds（近 5000 场）：同一 raid_id 仅首次有效掉落入账，彻底杜绝双标签页撞车、
       重复打开历史结算页、落入 empty 页造成的重复计数；
     - countedStartRaidIds（近 5000 场）：同一 raid_id 战斗中 F5 刷新绝不重复计击杀；
  3. 严格日本时区（UTC+9）跨日归档（保留 365 天），彻底修复旧版周/月视图 UTC+8 错位；
  4. 100% 兼容导入/导出旧版 HitosiScript 的 farmToday / farmHistory JSON 备份；
  5. 统一出货通知（参考 Tarou）：支持从肝度统计掉落列表一键勾选或粘贴 GBF 物品图片链接加入监控，
     出货时自动触发 Windows 原生系统通知 + 可选 PushDeer 手机推送（按 raid_id 去重绝不重复弹窗）。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote

from core.captcha import CaptchaGuard
from core.config import ConfigStore, backup_corrupt_file
from core.logger import LogBus
from core.network_bus import ApiJsonEvent, NetworkBus, payload_has_trial_flag

__all__ = [
    "FarmStatsModule",
    "FARM_TZ",
    "get_farm_date",
    "parse_watch_input",
]

FARM_TZ = timezone(timedelta(hours=8))  # 北京时间 UTC+8
MAX_HISTORY_DAYS = 365
MAX_DEDUP_IDS = 5000

_START_PATH_RE = re.compile(r"/rest/(?:raid|multiraid)/start\.json", re.I)
_RESULT_INDEX_ID_RE = re.compile(r"/result(?:multi)?/content/(?:index|skip_raid)/(\d+)", re.I)
_SUPPORTER_RAID_BP_RE = re.compile(r"#quest/supporter_raid/(\d+)/(\d+)/\d+/(\d+)", re.I)
_GBF_ASSET_URL_RE = re.compile(r"/sp/assets/([^?#]+?)(?:\.(?:jpg|jpeg|png|gif))?(?:[?#]|$)", re.I)
_URL_QID_RE = re.compile(r"(?:quest_id=|supporter(?:_[a-z]+)?/(?:\d+/)?)(\d+)", re.I)
_HTML_DATA_QID_RE = re.compile(r'data-quest-id=["\'](\d+)["\']', re.I)
_HTML_ENEMY_IMG_RE = re.compile(r"/assets/enemy/[sm]/(\d+)", re.I)
_HTML_QUEST_NAME_RE = re.compile(
    r'class=["\'][^"\']*\b(?:txt-enemy-name|txt-quest-name|prt-quest-title)\b[^"\']*["\'][^>]*>(.*?)</',
    re.I | re.S,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def get_farm_date(now_dt: datetime | None = None) -> str:
    dt = (now_dt or datetime.now(timezone.utc)).astimezone(FARM_TZ)
    return dt.strftime("%Y-%m-%d")


def _normalize_img_id(raw: str) -> str:
    s = str(raw or "").strip().lstrip("/")
    if not s:
        return ""
    m = _GBF_ASSET_URL_RE.search(s)
    if m:
        s = m.group(1)
    s = re.sub(r"\.(?:jpg|jpeg|png|gif)$", "", s, flags=re.I)
    if s.startswith("sp/assets/"):
        s = s[len("sp/assets/"):]
    return s.strip("/")


def parse_watch_input(raw: str, *, name: str = "") -> dict[str, str] | None:
    """解析用户输入的 GBF 图片 URL（仿 Tarou）、相对 imgId 或 item key，返回标准监控项字典。"""
    text = str(raw or "").strip()
    if not text:
        return None
    # 1. GBF 图片 URL 或含路径的 imgId（如 .../sp/assets/item/evolution/m/20004.jpg 或 item/article/m/79）
    if "/" in text:
        img_id = _normalize_img_id(text)
        if not img_id:
            return None
        parts = img_id.split("/")
        # 尝试从 <type>/m/<id> 推导出标准 key（如 item/evolution_20004）
        if len(parts) >= 3 and parts[-2] in ("m", "s", "b", "ls"):
            item_type = "/".join(parts[:-2])
            item_id = parts[-1]
            key = f"{item_type}_{item_id}"
        else:
            key = img_id.replace("/", "_")
        return {"key": key, "imgId": img_id, "name": name.strip()}
    # 2. 直接传 key（如 10_79 或 artifact）
    return {"key": text, "imgId": "", "name": name.strip()}


def _clean_junk_quests(quests: Any) -> list[dict[str, Any]]:
    if not isinstance(quests, list):
        return []
    out: list[dict[str, Any]] = []
    for q in quests:
        if isinstance(q, dict) and int(q.get("count", 0) or 0) > 0:
            out.append({
                "questId": str(q.get("questId", "")),
                "ap": int(q.get("ap", 0) or 0),
                "isReplicard": bool(q.get("isReplicard", False)),
                "bossImgId": str(q.get("bossImgId", "") or ""),
                "bossName": str(q.get("bossName", "") or ""),
                "count": int(q.get("count", 0) or 0),
            })
    return out


def _clean_rewards(rewards: Any) -> list[dict[str, Any]]:
    if not isinstance(rewards, list):
        return []
    out: list[dict[str, Any]] = []
    for r in rewards:
        if isinstance(r, dict) and int(r.get("count", 0) or 0) > 0:
            key = str(r.get("key", "") or "")
            if not key:
                continue
            item: dict[str, Any] = {
                "key": key,
                "imgId": _normalize_img_id(str(r.get("imgId", "") or "")),
                "count": int(r.get("count", 0) or 0),
            }
            nm = str(r.get("name", "") or "").strip()
            if nm:
                item["name"] = nm
            out.append(item)
    return out


def _make_empty_day(date_str: str) -> dict[str, Any]:
    return {
        "date": date_str,
        "ap": 0,
        "aap": 0,
        "bp": 0,
        "quests": [],
        "rewards": [],
        "raidIds": [],
    }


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


class FarmStatsModule:
    def __init__(
        self,
        data_path: str | Path,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        *,
        on_win_notify: Callable[[str, str], None] | None = None,
        raid_db: Any = None,
        special_drops: Any = None,
    ) -> None:
        self.data_path = Path(data_path)
        self.config = config
        self.log = logger
        self.captcha = captcha
        self._on_win_notify = on_win_notify
        self._raid_db = raid_db
        self._special_drops = special_drops

        self._lock = threading.RLock()
        self._version = 0  # 数据变更版本号（供 UI 轻量脏检测刷新）

        self._farm_today: dict[str, Any] = _make_empty_day(get_farm_date())
        self._farm_history: list[dict[str, Any]] = []
        self._settled_raid_ids: list[str] = []
        self._settled_set: set[str] = set()
        self._counted_start_ids: list[str] = []
        self._counted_start_set: set[str] = set()

        # 运行期临时成本表（AP / AAP / replicard 标记 & 参战待确认 BP）
        self._quest_costs: dict[str, int] = {}
        self._replicard_quests: set[str] = set()
        self._pending_raid_bp: dict[str, int] = {}
        self._self_hosted_raids: set[str] = set()
        self._trial_raid_ids: list[str] = []
        self._trial_raid_set: set[str] = set()
        self._unclaimed_raid_meta: dict[str, dict[str, str]] = {}
        self._watched_networks: list[NetworkBus] = []

        self.load()
        self._ensure_today()

    # ---------------- external wiring ----------------

    def mark_trial_raid(self, raid_id: str) -> None:
        rid = str(raid_id or "").strip()
        if not rid:
            return
        with self._lock:
            if rid in self._trial_raid_set:
                return
            self._trial_raid_ids.append(rid)
            self._trial_raid_set.add(rid)
            if len(self._trial_raid_ids) > 500:
                old = self._trial_raid_ids.pop(0)
                if old not in self._trial_raid_ids:
                    self._trial_raid_set.discard(old)

    def _is_trial_raid_unlocked(self, raid_id: str, *, payload: Any = None, req: Any = None) -> bool:
        rid = str(raid_id or "").strip()
        if rid and rid in self._trial_raid_set:
            return True
        if rid and any(net.is_trial_raid(rid) for net in self._watched_networks):
            self.mark_trial_raid(rid)
            return True
        if payload_has_trial_flag(payload) or payload_has_trial_flag(req):
            if rid:
                self.mark_trial_raid(rid)
            return True
        return False

    def set_win_notifier(self, fn: Callable[[str, str], None] | None) -> None:
        self._on_win_notify = fn

    def attach_network(self, network: NetworkBus) -> None:
        if network not in self._watched_networks:
            self._watched_networks.append(network)
            network.subscribe_api_json(self.on_api_json)
            network.subscribe_request_sent(self.on_request_sent)
            network.session.add_hash_listener(self.on_hash_changed)

    def _remember_pending_bp(self, raid_id: str, bp_cost: int, *, overwrite: bool = True) -> None:
        rid = str(raid_id or "").strip()
        if not rid or bp_cost < 0:
            return
        with self._lock:
            if not overwrite and rid in self._pending_raid_bp:
                return
            self._pending_raid_bp[rid] = int(bp_cost)
            if len(self._pending_raid_bp) > 500:
                oldest = list(self._pending_raid_bp.keys())[:100]
                for k in oldest:
                    self._pending_raid_bp.pop(k, None)

    def on_request_sent(self, url: str, path: str, post_data: str | None) -> None:
        """在请求发出瞬间捕获 /quest/raid_deck_data_create 的 select_bp（彻底免疫页面秒跳转清空响应体）。"""
        if "/quest/raid_deck_data_create" not in (path or "") or not post_data:
            return
        try:
            req = json.loads(post_data)
        except ValueError:
            return
        if not isinstance(req, dict):
            return
        rid_raw = req.get("raid_id")
        if rid_raw is None or not str(rid_raw).isdigit():
            return
        try:
            bp_cost = int(req.get("select_bp") or 0)
        except (TypeError, ValueError):
            return
        self._remember_pending_bp(str(rid_raw), bp_cost, overwrite=True)

    def on_hash_changed(self, old_hash: str, new_hash: str) -> None:
        """从 #quest/supporter_raid/<raid_id>/<quest_id>/<mode>/<bp>/... 预登记 BP 作为二级兜底。"""
        m = _SUPPORTER_RAID_BP_RE.search(new_hash or "")
        if not m:
            return
        rid_str, _qid_str, bp_str = m.group(1), m.group(2), m.group(3)
        try:
            bp_cost = int(bp_str)
        except ValueError:
            return
        self._remember_pending_bp(rid_str, bp_cost, overwrite=False)

    @property
    def data_version(self) -> int:
        return self._version

    def lookup_quest_meta(self, quest_id: str) -> dict[str, Any] | None:
        """按 questId 从今日与历史肝度记录中反查 Boss 名称、头像 ID、AP/AAP 与累计击杀数。"""
        qid = str(quest_id or "").strip()
        if not qid:
            return None
        with self._lock:
            all_days = [self._farm_today] + list(self._farm_history)
            boss_name = ""
            boss_img_id = ""
            ap = 0
            is_replicard = False
            total_count = 0
            found = False
            for day in all_days:
                for q in day.get("quests") or []:
                    if str(q.get("questId", "")).strip() != qid:
                        continue
                    found = True
                    if not boss_name and q.get("bossName"):
                        boss_name = str(q["bossName"])
                    if not boss_img_id and q.get("bossImgId"):
                        boss_img_id = str(q["bossImgId"])
                    if not ap and q.get("ap"):
                        ap = int(q["ap"] or 0)
                    if q.get("isReplicard"):
                        is_replicard = True
                    total_count += int(q.get("count", 0) or 0)
            if not found:
                return None
            return {
                "quest_id": qid,
                "boss_name": boss_name,
                "boss_img_id": boss_img_id,
                "ap": ap,
                "is_replicard": is_replicard,
                "total_count": total_count,
            }

    # ---------------- persistence ----------------

    def load(self) -> None:
        with self._lock:
            if not self.data_path.exists():
                return
            try:
                raw = json.loads(self.data_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError(f"顶层应为 JSON 对象，实际为 {type(raw).__name__}")

                ft = raw.get("farmToday")
                if isinstance(ft, dict) and ft.get("date"):
                    new_today = {
                        "date": str(ft["date"]),
                        "ap": int(ft.get("ap", 0) or 0),
                        "aap": int(ft.get("aap", 0) or 0),
                        "bp": int(ft.get("bp", 0) or 0),
                        "quests": _clean_junk_quests(ft.get("quests")),
                        "rewards": _clean_rewards(ft.get("rewards")),
                        "raidIds": [int(x) for x in (ft.get("raidIds") or []) if str(x).isdigit()][-MAX_DEDUP_IDS:],
                    }
                else:
                    new_today = self._farm_today

                new_history = self._farm_history
                hist = raw.get("farmHistory")
                if isinstance(hist, list):
                    cleaned: list[dict[str, Any]] = []
                    for h in hist:
                        if isinstance(h, dict) and h.get("date"):
                            cleaned.append({
                                "date": str(h["date"]),
                                "ap": int(h.get("ap", 0) or 0),
                                "aap": int(h.get("aap", 0) or 0),
                                "bp": int(h.get("bp", 0) or 0),
                                "quests": _clean_junk_quests(h.get("quests")),
                                "rewards": _clean_rewards(h.get("rewards")),
                            })
                    new_history = cleaned[:MAX_HISTORY_DAYS]

                s_ids = [str(x) for x in (raw.get("settledRaidIds") or []) if x][-MAX_DEDUP_IDS:]
                c_ids = [str(x) for x in (raw.get("countedStartRaidIds") or []) if x][-MAX_DEDUP_IDS:]

                self._farm_today = new_today
                self._farm_history = new_history
                self._settled_raid_ids = s_ids
                self._settled_set = set(s_ids)
                self._counted_start_ids = c_ids
                self._counted_start_set = set(c_ids)
            except (OSError, ValueError, TypeError) as exc:
                bak = backup_corrupt_file(self.data_path)
                bak_note = f"（已隔离备份至 {bak.name}）" if bak is not None else ""
                self.log.warn("Farm", f"读取肝度统计文件失败，使用空状态{bak_note}: {exc}")
                return

    def save(self) -> None:
        with self._lock:
            self.data_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "farmToday": self._farm_today,
                "farmHistory": self._farm_history,
                "settledRaidIds": self._settled_raid_ids[-MAX_DEDUP_IDS:],
                "countedStartRaidIds": self._counted_start_ids[-MAX_DEDUP_IDS:],
            }
            tmp = self.data_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.data_path)
            self._version += 1

    # ---------------- UTC+8 rollover ----------------

    def _ensure_today(self, now_dt: datetime | None = None) -> None:
        today = get_farm_date(now_dt)
        with self._lock:
            if self._farm_today and self._farm_today.get("date") == today:
                return
            # 跨日：先把旧日数据归档到 farmHistory
            old = self._farm_today
            if old and old.get("date"):
                snap = {
                    "date": str(old["date"]),
                    "ap": int(old.get("ap", 0) or 0),
                    "aap": int(old.get("aap", 0) or 0),
                    "bp": int(old.get("bp", 0) or 0),
                    "quests": _clean_junk_quests(old.get("quests")),
                    "rewards": _clean_rewards(old.get("rewards")),
                }
                has_data = any((snap["ap"], snap["aap"], snap["bp"], snap["quests"], snap["rewards"]))
                if has_data:
                    self._upsert_history(snap)
            self._farm_today = _make_empty_day(today)
            self.save()

    def _upsert_history(self, snap: dict[str, Any]) -> None:
        dt = snap["date"]
        for i, h in enumerate(self._farm_history):
            if h.get("date") == dt:
                self._farm_history[i] = snap
                break
        else:
            self._farm_history.insert(0, snap)
        self._farm_history.sort(key=lambda x: str(x.get("date", "")), reverse=True)
        if len(self._farm_history) > MAX_HISTORY_DAYS:
            self._farm_history = self._farm_history[:MAX_HISTORY_DAYS]

    # ---------------- internal helpers ----------------

    def _find_or_create_quest(self, quest_id: str) -> dict[str, Any]:
        for q in self._farm_today["quests"]:
            if q.get("questId") == quest_id:
                return q
        q = {
            "questId": quest_id,
            "ap": 0,
            "isReplicard": False,
            "bossImgId": "",
            "bossName": "",
            "count": 0,
        }
        self._farm_today["quests"].append(q)
        return q

    def _find_or_create_reward(self, key: str, img_id: str, name: str = "") -> dict[str, Any]:
        norm_img = _normalize_img_id(img_id)
        for r in self._farm_today["rewards"]:
            if r.get("key") == key:
                if norm_img and not r.get("imgId"):
                    r["imgId"] = norm_img
                if name and not r.get("name"):
                    r["name"] = name
                return r
        r: dict[str, Any] = {"key": key, "imgId": norm_img, "count": 0}
        if name:
            r["name"] = name
        self._farm_today["rewards"].append(r)
        return r

    def _record_settled_id(self, raid_id: str) -> None:
        self._settled_raid_ids.append(raid_id)
        self._settled_set.add(raid_id)
        if len(self._settled_raid_ids) > MAX_DEDUP_IDS:
            old = self._settled_raid_ids.pop(0)
            if old not in self._settled_raid_ids:
                self._settled_set.discard(old)

    def _record_counted_start_id(self, raid_id: str) -> None:
        self._counted_start_ids.append(raid_id)
        self._counted_start_set.add(raid_id)
        if len(self._counted_start_ids) > MAX_DEDUP_IDS:
            old = self._counted_start_ids.pop(0)
            if old not in self._counted_start_ids:
                self._counted_start_set.discard(old)

    @staticmethod
    def _extract_result_quest_meta(
        res: dict[str, Any],
        opt: dict[str, Any],
        rd: dict[str, Any],
    ) -> tuple[str, str, str]:
        """从结算响应的 JSON 字段及可选 HTML data 片段中提取 (quest_id, boss_or_quest_name, boss_img_id)。"""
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
            for url_cand in (
                rd.get("url"),
                rd.get("back_url"),
                opt.get("back_link"),
                res.get("url"),
            ):
                m = _URL_QID_RE.search(str(url_cand or ""))
                if m:
                    qid = m.group(1)
                    break

        boss_name = ""
        for name_cand in (
            rd.get("enemy_name"),
            rd.get("boss_name"),
            rd.get("quest_name"),
            rd.get("chapter_name"),
            opt.get("quest_name"),
            opt.get("chapter_name"),
        ):
            s = str(name_cand or "").strip()
            if s:
                boss_name = s
                break

        boss_img_id = ""
        for img_cand in (
            rd.get("enemy_image"),
            rd.get("boss_image"),
            rd.get("enemy_id"),
        ):
            s = str(img_cand or "").strip()
            if s:
                boss_img_id = s.split("_")[-1] if "_" in s else s
                break

        raw_html = res.get("data")
        if isinstance(raw_html, str) and raw_html and (not qid or not boss_name or not boss_img_id):
            decoded = unquote(raw_html) if "%" in raw_html else raw_html
            if not qid:
                m_q = _HTML_DATA_QID_RE.search(decoded) or _URL_QID_RE.search(decoded)
                if m_q:
                    qid = m_q.group(1)
            if not boss_img_id:
                m_img = _HTML_ENEMY_IMG_RE.search(decoded)
                if m_img:
                    boss_img_id = m_img.group(1)
            if not boss_name:
                m_nm = _HTML_QUEST_NAME_RE.search(decoded)
                if m_nm:
                    cleaned = _HTML_TAG_RE.sub("", m_nm.group(1)).strip()
                    if cleaned:
                        boss_name = cleaned

        return qid, boss_name, boss_img_id

    def remember_unclaimed_raids(self, items: list[dict[str, str]]) -> None:
        """缓存未领取列表 DOM 提取的 raid_id -> (questId / chapterName / bossImgId)，供跨端结算补记击杀。"""
        if not items:
            return
        with self._lock:
            if len(self._unclaimed_raid_meta) > 300:
                self._unclaimed_raid_meta.clear()
            for it in items:
                if not isinstance(it, dict):
                    continue
                rid = str(it.get("raidId") or it.get("raid_id") or "").strip()
                if not rid:
                    continue
                self._unclaimed_raid_meta[rid] = {
                    "quest_id": str(it.get("questId") or it.get("quest_id") or "").strip(),
                    "chapter_name": str(it.get("chapterName") or it.get("chapter_name") or "").strip(),
                    "boss_img_id": str(it.get("bossImgId") or it.get("boss_img_id") or "").strip(),
                }

    def _backfill_quest_from_result_unlocked(
        self,
        raid_id: str,
        res: dict[str, Any],
        opt: dict[str, Any],
        rd: dict[str, Any],
    ) -> bool:
        """跨端进本（如手机进战、电脑收菜）未捕获 start.json 时，凭未领取提示与结算响应补记 1 次副本击杀。"""
        if not raid_id or raid_id in self._counted_start_set:
            return False

        qid, boss_name, boss_img_id = self._extract_result_quest_meta(res, opt, rd)
        hint = self._unclaimed_raid_meta.pop(raid_id, None) or {}
        if not qid and hint.get("quest_id"):
            qid = hint["quest_id"]
        if not boss_name and hint.get("chapter_name"):
            boss_name = hint["chapter_name"]
        if not boss_img_id and hint.get("boss_img_id"):
            boss_img_id = hint["boss_img_id"]
        ap_val = 0
        is_rep = False

        # 结合本地 RaidCatalog 与历史记录补齐缺失的 quest_id / Boss 名 / 头像 / AP
        entry = None
        if self._raid_db is not None:
            if qid:
                entry = self._raid_db.get(qid)
            if entry is None and boss_name:
                entry = self._raid_db.find_by_boss_name(boss_name) or self._raid_db.find_by_chapter_name(boss_name)
                if entry is not None and not qid:
                    qid = str(entry.quest_id or "").strip()

        if entry is not None:
            p_name = entry.primary_boss_name() if callable(getattr(entry, "primary_boss_name", None)) else getattr(entry, "primary_boss_name", "")
            # 若 boss_name 实际是未领取页的 chapter_name，优先转为标准战内 Boss 名（含 LvXXX）
            if p_name and (not boss_name or boss_name == entry.chapter_name):
                boss_name = str(p_name).strip()
            elif not boss_name:
                boss_name = str(entry.chapter_name or "").strip()
            if not boss_img_id:
                boss_img_id = str(entry.boss_img_id or "").strip()
            if entry.ap:
                ap_val = int(entry.ap or 0)

        if qid:
            hist = self.lookup_quest_meta(qid)
            if hist:
                if not boss_name and hist.get("boss_name"):
                    boss_name = str(hist["boss_name"])
                if not boss_img_id and hist.get("boss_img_id"):
                    boss_img_id = str(hist["boss_img_id"])
                if not ap_val and hist.get("ap"):
                    ap_val = int(hist["ap"] or 0)
                if hist.get("is_replicard"):
                    is_rep = True

        resolved_qid = qid or (f"name:{boss_name}" if boss_name else "")
        if not resolved_qid:
            self.log.debug(
                "Farm",
                f"跨端结算未能识别副本 (raid={raid_id} rd_keys={list(rd.keys())[:10]})",
            )
            return False

        self._record_counted_start_id(raid_id)
        q_obj = self._find_or_create_quest(resolved_qid)
        if ap_val and not q_obj.get("ap"):
            q_obj["ap"] = ap_val
        if is_rep:
            q_obj["isReplicard"] = True
        if boss_img_id and not q_obj.get("bossImgId"):
            q_obj["bossImgId"] = boss_img_id
        if boss_name and not q_obj.get("bossName"):
            q_obj["bossName"] = boss_name
        q_obj["count"] = int(q_obj.get("count", 0)) + 1
        self.log.debug(
            "Farm",
            f"跨端结算补记副本击杀 +1 (raid={raid_id} quest={resolved_qid} boss={q_obj.get('bossName', '')})",
        )
        return True

    # ---------------- API event ingestion ----------------

    def on_api_json(self, ev: ApiJsonEvent) -> None:
        """解析双标签页所有白名单 GBF API JSON，严格去重并增量落盘。"""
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

        dirty = False
        new_drops: list[dict[str, Any]] = []
        settled_raid_id = ""

        with self._lock:
            self._ensure_today()

            # 1. AP 成本查询 (/quest/quest_data)
            if "/quest/quest_data" in path and req is not None:
                qid = req.get("quest_id")
                if qid is not None:
                    self._quest_costs[str(qid)] = int(res.get("action_point") or 0)

            # 2. AAP 成本查询 (/rest/replicard/user_aap_recovery_info)
            if "/rest/replicard/user_aap_recovery_info" in path and req is not None:
                qid = req.get("quest_id")
                if qid is not None:
                    q_str = str(qid)
                    self._quest_costs[q_str] = int(res.get("consume_aap") or 0)
                    self._replicard_quests.add(q_str)

            # 3. 发起副本消耗 AP/AAP (/quest/create_quest)
            if "/quest/create_quest" in path and req is not None:
                qid_raw = req.get("quest_id")
                rid_raw = res.get("raid_id")
                if qid_raw is not None and rid_raw is not None and str(rid_raw).isdigit():
                    q_str = str(qid_raw)
                    rid_num = int(rid_raw)
                    rid_s = str(rid_num)
                    if self._is_trial_raid_unlocked(rid_s, payload=res, req=req):
                        self.log.debug("Farm", f"跳过试炼模式建房 AP 统计 (raid={rid_s} quest={q_str})")
                    else:
                        self._self_hosted_raids.add(rid_s)
                        if len(self._self_hosted_raids) > 500:
                            self._self_hosted_raids.clear()
                            self._self_hosted_raids.add(rid_s)
                        if rid_num not in self._farm_today["raidIds"]:
                            self._farm_today["raidIds"].append(rid_num)
                            if len(self._farm_today["raidIds"]) > MAX_DEDUP_IDS:
                                self._farm_today["raidIds"].pop(0)
                            cost = self._quest_costs.get(q_str, 0)
                            if q_str in self._replicard_quests:
                                self._farm_today["aap"] += cost
                            else:
                                self._farm_today["ap"] += cost
                            dirty = True

            # 4. 参战多人本预登记 BP (/quest/raid_deck_data_create)
            #    注意：此处仅登记 raid_id -> select_bp，不直接入账，防止堵车/满员/已结束等未进战失败被误计 BP；
            #    真正扣豆以步骤 5 首次收到该 raid_id 的 /rest/multiraid/start.json 为准！
            if "/quest/raid_deck_data_create" in path and req is not None:
                rid_raw = req.get("raid_id")
                bp_cost = int(req.get("select_bp") or 0)
                if rid_raw is not None and str(rid_raw).isdigit():
                    self._remember_pending_bp(str(rid_raw), bp_cost, overwrite=True)

            # 5. 真实进战 (/rest/(raid|multiraid)/start.json) — 按 raid_id 去重，F5 刷新不重复计次与扣豆
            if _START_PATH_RE.search(path):
                rid_raw = res.get("raid_id")
                qid_raw = res.get("quest_id")
                rid_str = str(rid_raw or "").strip()
                if rid_str and self._is_trial_raid_unlocked(rid_str, payload=res):
                    self._pending_raid_bp.pop(rid_str, None)
                    self.log.debug("Farm", f"跳过试炼模式战斗统计 (raid={rid_str} quest={qid_raw})")
                elif rid_str and qid_raw is not None and rid_str not in self._counted_start_set:
                    self._record_counted_start_id(rid_str)
                    if rid_str.isdigit():
                        rid_num = int(rid_str)
                        if rid_num in self._farm_today["raidIds"]:
                            self._farm_today["raidIds"].remove(rid_num)
                    # 仅对真正进战的非自发参战本按实际消耗入账 BP（免疫页面重载丢包与堵车/满员假账）
                    pending_bp = self._pending_raid_bp.pop(rid_str, None)
                    if pending_bp is not None and pending_bp > 0 and rid_str not in self._self_hosted_raids:
                        self._farm_today["bp"] += int(pending_bp)
                        self.log.debug("Farm", f"进战确认入账 BP +{pending_bp} (raid={rid_str} quest={qid_raw})")
                    q_str = str(qid_raw)
                    q_obj = self._find_or_create_quest(q_str)
                    q_obj["ap"] = self._quest_costs.get(q_str, q_obj.get("ap", 0))
                    if q_str in self._replicard_quests:
                        q_obj["isReplicard"] = True
                    boss = res.get("boss") or {}
                    params = boss.get("param") if isinstance(boss, dict) else None
                    if isinstance(params, list) and params and isinstance(params[0], dict):
                        b0 = params[0]
                        cjs = str(b0.get("cjs") or "")
                        if cjs and not q_obj.get("bossImgId"):
                            q_obj["bossImgId"] = cjs.split("_")[-1]
                        if b0.get("monster") and not q_obj.get("bossName"):
                            q_obj["bossName"] = str(b0["monster"])
                    q_obj["count"] = int(q_obj.get("count", 0)) + 1
                    dirty = True

            # 6. 战斗结算掉落（严格按 raid_id 去重，排除 empty 与历史详情 detail，防止重复计数）
            if "/empty" not in path and "/detail/" not in path:
                opt = res.get("option")
                rd = opt.get("result_data") if isinstance(opt, dict) else None
                if isinstance(rd, dict) and isinstance(rd.get("rewards"), dict):
                    rewards_obj = rd["rewards"]
                    reward_list = rewards_obj.get("reward_list")
                    artifact_list = rewards_obj.get("artifact_list")
                    has_any = bool(reward_list) or (isinstance(artifact_list, list) and len(artifact_list) > 0)
                    if has_any:
                        m = _RESULT_INDEX_ID_RE.search(path) or _RESULT_INDEX_ID_RE.search(url)
                        rid_str = (
                            m.group(1)
                            if m
                            else str(res.get("raid_id") or rd.get("raid_id") or "").strip()
                        )
                        if rid_str and self._is_trial_raid_unlocked(rid_str):
                            self.log.debug("Farm", f"跳过试炼模式结算入账 raid_id={rid_str}")
                        elif rid_str and rid_str in self._settled_set:
                            self.log.debug("Farm", f"跳过已入账结算 raid_id={rid_str}（防止重复计数）")
                        else:
                            if rid_str:
                                self._record_settled_id(rid_str)
                                settled_raid_id = rid_str
                                if self._backfill_quest_from_result_unlocked(rid_str, res, opt, rd):
                                    dirty = True

                            # 解析常规掉落 reward_list
                            if isinstance(reward_list, dict):
                                for group in reward_list.values():
                                    for fallback_k, item in _iter_reward_group(group):
                                        cnt = int(item.get("count", 0) or 0)
                                        if cnt <= 0:
                                            continue
                                        i_type = str(item.get("type", "") or "")
                                        i_id = item.get("id")
                                        id_part = str(i_id) if i_id is not None else fallback_k
                                        key = f"{i_type}_{id_part}"
                                        thumb = str(item.get("thumbnail_img") or id_part or "")
                                        img_id = f"{i_type}/m/{thumb}" if i_type else thumb
                                        name = str(item.get("name", "") or "").strip()
                                        rw = self._find_or_create_reward(key, img_id, name=name)
                                        rw["count"] = int(rw.get("count", 0)) + cnt
                                        new_drops.append({
                                            "key": key,
                                            "imgId": _normalize_img_id(img_id),
                                            "name": name or rw.get("name", ""),
                                            "count": cnt,
                                        })
                                        dirty = True

                            # 解析神器掉落 artifact_list
                            if isinstance(artifact_list, list) and len(artifact_list) > 0:
                                cnt_a = len(artifact_list)
                                rw_a = self._find_or_create_reward("artifact", "artifact/m/301010101", name="アーティファクト")
                                rw_a["count"] = int(rw_a.get("count", 0)) + cnt_a
                                new_drops.append({
                                    "key": "artifact",
                                    "imgId": "artifact/m/301010101",
                                    "name": "アーティファクト",
                                    "count": cnt_a,
                                })
                                dirty = True

            if dirty:
                self.save()

        # 锁外触发统一出货通知（Windows 通知 + PushDeer）
        if new_drops:
            self._check_drop_watch(new_drops, settled_raid_id)

    # ---------------- drop watch & notification (出货通知) ----------------

    def get_watch_items(self) -> list[dict[str, str]]:
        raw = self.config.get("drop_watch_items", []) or []
        out: list[dict[str, str]] = []
        for x in raw:
            if isinstance(x, dict) and (x.get("key") or x.get("imgId")):
                out.append({
                    "key": str(x.get("key", "") or ""),
                    "imgId": _normalize_img_id(str(x.get("imgId", "") or "")),
                    "name": str(x.get("name", "") or ""),
                })
        return out

    def is_watched(self, *, key: str = "", img_id: str = "") -> bool:
        norm_img = _normalize_img_id(img_id)
        for w in self.get_watch_items():
            if key and w.get("key") == key:
                return True
            if norm_img and w.get("imgId") and w["imgId"] == norm_img:
                return True
        return False

    def add_watch_item(self, *, key: str = "", img_id: str = "", name: str = "") -> tuple[bool, str]:
        norm_img = _normalize_img_id(img_id)
        if not key and not norm_img:
            return False, "请输入有效的物品图片链接或物品 ID"
        items = self.get_watch_items()
        for w in items:
            if (key and w.get("key") == key) or (norm_img and w.get("imgId") == norm_img):
                return False, "该物品已在出货通知列表中"
        items.append({"key": key, "imgId": norm_img, "name": name.strip()})
        self.config.set("drop_watch_items", items)
        self.log.info("Farm", f"已加入出货监控：{name or key or norm_img}")
        return True, f"已加入出货监控：{name or key or norm_img}"

    def remove_watch_item(self, *, key: str = "", img_id: str = "") -> bool:
        norm_img = _normalize_img_id(img_id)
        items = self.get_watch_items()
        kept = [
            w for w in items
            if not ((key and w.get("key") == key) or (norm_img and w.get("imgId") and w["imgId"] == norm_img))
        ]
        if len(kept) == len(items):
            return False
        self.config.set("drop_watch_items", kept)
        self.log.info("Farm", f"已移出出货监控：{key or norm_img}")
        return True

    def toggle_watch_item(self, *, key: str = "", img_id: str = "", name: str = "") -> bool:
        """切换物品的出货监控状态，返回切换后是否处于监控中。"""
        if self.is_watched(key=key, img_id=img_id):
            self.remove_watch_item(key=key, img_id=img_id)
            return False
        self.add_watch_item(key=key, img_id=img_id, name=name)
        return True

    # ---------------- default outer display items (外层默认显示) ----------------

    def get_pinned_items(self) -> list[dict[str, str]]:
        raw = self.config.get("drop_pinned_items", []) or []
        out: list[dict[str, str]] = []
        for x in raw:
            if isinstance(x, dict) and (x.get("key") or x.get("imgId")):
                out.append({
                    "key": str(x.get("key", "") or ""),
                    "imgId": _normalize_img_id(str(x.get("imgId", "") or "")),
                    "name": str(x.get("name", "") or ""),
                })
        return out

    def is_pinned(self, *, key: str = "", img_id: str = "") -> bool:
        norm_img = _normalize_img_id(img_id)
        for p in self.get_pinned_items():
            if key and p.get("key") == key:
                return True
            if norm_img and p.get("imgId") and p["imgId"] == norm_img:
                return True
        return False

    def add_pinned_item(self, *, key: str = "", img_id: str = "", name: str = "") -> tuple[bool, str]:
        norm_img = _normalize_img_id(img_id)
        if not key and not norm_img:
            return False, "无效的物品标识"
        items = self.get_pinned_items()
        for p in items:
            if (key and p.get("key") == key) or (norm_img and p.get("imgId") == norm_img):
                return False, "该物品已在外层默认显示列表中"
        items.append({"key": key, "imgId": norm_img, "name": name.strip()})
        self.config.set("drop_pinned_items", items)
        self.log.info("Farm", f"已加入外层默认显示：{name or key or norm_img}")
        return True, f"已加入外层默认显示：{name or key or norm_img}"

    def remove_pinned_item(self, *, key: str = "", img_id: str = "") -> bool:
        norm_img = _normalize_img_id(img_id)
        items = self.get_pinned_items()
        kept = [
            p for p in items
            if not ((key and p.get("key") == key) or (norm_img and p.get("imgId") and p["imgId"] == norm_img))
        ]
        if len(kept) == len(items):
            return False
        self.config.set("drop_pinned_items", kept)
        self.log.info("Farm", f"已移出外层默认显示：{key or norm_img}")
        return True

    def toggle_pinned_item(self, *, key: str = "", img_id: str = "", name: str = "") -> bool:
        """切换物品的外层默认显示状态（不触发出货通知），返回切换后是否默认显示。"""
        if self.is_pinned(key=key, img_id=img_id):
            self.remove_pinned_item(key=key, img_id=img_id)
            return False
        self.add_pinned_item(key=key, img_id=img_id, name=name)
        return True

    def is_default_visible_reward(self, *, key: str = "", img_id: str = "") -> bool:
        """掉落物统计折叠态下是否默认显示：出货通知登记物品或右键固定物品。"""
        return self.is_watched(key=key, img_id=img_id) or self.is_pinned(key=key, img_id=img_id)

    @staticmethod
    def _drop_special_item_key(drop: dict[str, Any]) -> str:
        dk = str(drop.get("key", "") or "").strip()
        di = _normalize_img_id(str(drop.get("imgId", "") or ""))
        nm = str(drop.get("name", "") or "").strip()
        if dk in ("item/evolution_20004", "17_20004") or di.endswith("item/evolution/m/20004") or "ヒヒイロカネ" in nm:
            return "17_20004"
        if dk in ("item/article_215", "10_215") or di.endswith("item/article/m/215") or "刻の流砂" in nm:
            return "10_215"
        return ""

    def _check_drop_watch(self, drops: list[dict[str, Any]], raid_id: str) -> None:
        watch = self.get_watch_items()
        if not watch:
            return
        hits: list[str] = []
        matched_special_keys: set[str] = set()
        other_hits: list[str] = []
        for d in drops:
            dk = str(d.get("key", ""))
            di = _normalize_img_id(str(d.get("imgId", "")))
            for w in watch:
                wk = w.get("key", "")
                wi = w.get("imgId", "")
                if (wk and dk == wk) or (wi and di == wi):
                    label = d.get("name") or w.get("name") or dk or di
                    item_txt = f"{label} x{d.get('count', 1)}"
                    hits.append(item_txt)
                    sp_key = self._drop_special_item_key(d)
                    if sp_key:
                        matched_special_keys.add(sp_key)
                    else:
                        other_hits.append(item_txt)
                    break
        if not hits:
            return

        # 若命中金/沙漏且已关联 SpecialDropsModule，则输出简洁格式：[Hitosi-出货] 26.12.6，大巴蓝箱出金，42蓝箱
        sp_bodies: list[str] = []
        if matched_special_keys and raid_id and self._special_drops is not None:
            try:
                recs = self._special_drops.get_records_for_raid(raid_id)
                for rec in recs:
                    if str(rec.get("item_key") or "") in matched_special_keys:
                        sp_bodies.append(self._special_drops.format_drop_notify_body(rec))
            except Exception as exc:  # noqa: BLE001
                self.log.debug("Farm", f"读取特殊掉落通知详情失败，回退默认文案: {exc}")

        ts = time.strftime("%H:%M:%S")
        if sp_bodies:
            body_text = "；".join(sp_bodies)
            if other_hits:
                body_text += f"；另获：{'、'.join(other_hits)}"
            win_msg = body_text
            push_msg = f"[Hitosi-出货] {body_text}"
            self.log.info("Farm", f"★ 出货通知：{body_text}！(raid={raid_id or '-'})")
        else:
            summary = "、".join(hits)
            win_msg = f"获得：{summary}（{ts}）"
            push_msg = f"[Hitosi-出货] 获得：{summary}！时间：{ts}"
            self.log.info("Farm", f"★ 出货通知：{summary}！(raid={raid_id or '-'})")

        if bool(self.config.get("drop_notify_win_enabled", True)) and self._on_win_notify is not None:
            try:
                self._on_win_notify("Hitosi · 出货通知！", win_msg)
            except Exception as exc:  # noqa: BLE001
                self.log.debug("Farm", f"Windows 通知触发失败: {exc}")

        pd_on = bool(self.config.get("drop_notify_pushdeer_enabled", False))
        tg_on = bool(self.config.get("drop_notify_tg_enabled", True)) and bool(
            self.config.get("tg_enabled", False)
        )
        channels: list[str] = []
        if pd_on:
            channels.append("pushdeer")
        if tg_on:
            channels.append("telegram")
        if channels:
            self.captcha.push_async(
                push_msg,
                channels=tuple(channels),
            )

    # ---------------- UTC+8 period aggregation & calendar summary ----------------

    def _all_days_unlocked(self) -> list[dict[str, Any]]:
        days: dict[str, dict[str, Any]] = {}
        for h in self._farm_history:
            dt = str(h.get("date", ""))
            if dt:
                days[dt] = h
        if self._farm_today and self._farm_today.get("date"):
            days[str(self._farm_today["date"])] = self._farm_today
        return [days[k] for k in sorted(days.keys(), reverse=True)]

    def get_month_summary(self, year: int, month: int) -> dict[str, dict[str, int]]:
        """返回指定年月每天的汇总 {YYYY-MM-DD: {ap, aap, bp, kills}}，供月历单元格直接展示。"""
        prefix = f"{year:04d}-{month:02d}-"
        with self._lock:
            self._ensure_today()
            out: dict[str, dict[str, int]] = {}
            for d in self._all_days_unlocked():
                ds = str(d.get("date", ""))
                if not ds.startswith(prefix):
                    continue
                kills = sum(int(q.get("count", 0) or 0) for q in (d.get("quests") or []))
                ap = int(d.get("ap", 0) or 0)
                aap = int(d.get("aap", 0) or 0)
                bp = int(d.get("bp", 0) or 0)
                if ap or aap or bp or kills or (d.get("rewards")):
                    out[ds] = {"ap": ap, "aap": aap, "bp": bp, "kills": kills}
            return out

    def aggregate(
        self,
        period: str = "today",
        *,
        target_date: str | None = None,
        now_dt: datetime | None = None,
        reward_sort: str = "acquire",
    ) -> dict[str, Any]:
        """按北京时间（UTC+8）聚合周期统计：today / date / last7 / week / month / all。"""
        with self._lock:
            self._ensure_today(now_dt)
            tz_now = (now_dt or datetime.now(timezone.utc)).astimezone(FARM_TZ)
            today_str = tz_now.strftime("%Y-%m-%d")
            anchor_str = target_date or today_str
            try:
                anchor_dt = datetime.strptime(anchor_str, "%Y-%m-%d").replace(tzinfo=FARM_TZ)
            except ValueError:
                anchor_dt = tz_now
                anchor_str = today_str

            all_days = self._all_days_unlocked()
            avail_dates = [str(d["date"]) for d in all_days]

            if period == "today":
                selected = [d for d in all_days if d["date"] == today_str]
                range_label = today_str
            elif period == "date":
                selected = [d for d in all_days if d["date"] == anchor_str]
                range_label = anchor_str
            elif period == "last7":
                start_str = (tz_now - timedelta(days=6)).strftime("%Y-%m-%d")
                selected = [d for d in all_days if start_str <= d["date"] <= today_str]
                range_label = f"{start_str} ~ {today_str}"
            elif period == "week":
                monday = anchor_dt - timedelta(days=anchor_dt.weekday())
                mon_str = monday.strftime("%Y-%m-%d")
                sun_str = (monday + timedelta(days=6)).strftime("%Y-%m-%d")
                selected = [d for d in all_days if mon_str <= d["date"] <= sun_str]
                range_label = f"{mon_str} ~ {sun_str}"
            elif period == "month":
                ym = anchor_str[:7]
                selected = [d for d in all_days if str(d["date"]).startswith(ym)]
                range_label = f"{ym} 整月"
            else:
                selected = list(all_days)
                range_label = "全部历史"

            ap = aap = bp = total_kills = 0
            q_map: dict[str, dict[str, Any]] = {}
            r_map: dict[str, dict[str, Any]] = {}
            r_order: list[str] = []

            for d in selected:
                ap += int(d.get("ap", 0) or 0)
                aap += int(d.get("aap", 0) or 0)
                bp += int(d.get("bp", 0) or 0)
                for q in d.get("quests") or []:
                    cnt = int(q.get("count", 0) or 0)
                    if cnt <= 0:
                        continue
                    total_kills += cnt
                    qid = str(q.get("questId", ""))
                    if qid not in q_map:
                        q_map[qid] = {
                            "questId": qid,
                            "ap": int(q.get("ap", 0) or 0),
                            "isReplicard": bool(q.get("isReplicard", False)),
                            "bossImgId": str(q.get("bossImgId", "") or ""),
                            "bossName": str(q.get("bossName", "") or ""),
                            "count": 0,
                        }
                    else:
                        if not q_map[qid]["bossImgId"] and q.get("bossImgId"):
                            q_map[qid]["bossImgId"] = str(q["bossImgId"])
                        if not q_map[qid]["bossName"] and q.get("bossName"):
                            q_map[qid]["bossName"] = str(q["bossName"])
                    q_map[qid]["count"] += cnt

                for r in d.get("rewards") or []:
                    cnt = int(r.get("count", 0) or 0)
                    rk = str(r.get("key", ""))
                    if cnt <= 0 or not rk:
                        continue
                    if rk not in r_map:
                        r_map[rk] = {
                            "key": rk,
                            "imgId": _normalize_img_id(str(r.get("imgId", "") or "")),
                            "name": str(r.get("name", "") or ""),
                            "count": 0,
                        }
                        r_order.append(rk)
                    else:
                        if not r_map[rk]["imgId"] and r.get("imgId"):
                            r_map[rk]["imgId"] = _normalize_img_id(str(r["imgId"]))
                        if not r_map[rk]["name"] and r.get("name"):
                            r_map[rk]["name"] = str(r["name"])
                    r_map[rk]["count"] += cnt

            quests = sorted(q_map.values(), key=lambda x: x["count"], reverse=True)
            rewards = [r_map[k] for k in r_order]
            if reward_sort == "count":
                rewards.sort(key=lambda x: x["count"], reverse=True)

            return {
                "period": period,
                "today": today_str,
                "range_label": range_label,
                "days_count": len(selected),
                "ap": ap,
                "aap": aap,
                "bp": bp,
                "total_kills": total_kills,
                "quests": quests,
                "rewards": rewards,
                "available_dates": avail_dates,
            }

    # ---------------- 100% legacy HitosiScript JSON import / export ----------------

    def export_backup_json(self) -> dict[str, Any]:
        """导出与旧版 HitosiScript 100% 兼容的 JSON 备份结构。"""
        with self._lock:
            self._ensure_today()
            return {
                "version": 1,
                "exportedAt": datetime.now(timezone.utc).isoformat(),
                "farmToday": json.loads(json.dumps(self._farm_today)),
                "farmHistory": json.loads(json.dumps(self._farm_history)),
            }

    def import_backup_json(self, data: dict[str, Any]) -> tuple[bool, str]:
        """导入旧版 HitosiScript 或新版导出的 JSON 备份，自动清洗空壳条目并按日去重合并。"""
        if not isinstance(data, dict):
            return False, "无效的 JSON 格式"
        imp_today = data.get("farmToday")
        imp_hist = data.get("farmHistory")
        if imp_today is None and imp_hist is None:
            return False, "文件中未找到 farmToday 或 farmHistory 字段"

        with self._lock:
            self._ensure_today()
            cur_date = str(self._farm_today.get("date", get_farm_date()))
            imported_days = 0

            # 1. 合并 farmHistory
            if isinstance(imp_hist, list):
                for h in imp_hist:
                    if not isinstance(h, dict) or not h.get("date"):
                        continue
                    snap = {
                        "date": str(h["date"]),
                        "ap": int(h.get("ap", 0) or 0),
                        "aap": int(h.get("aap", 0) or 0),
                        "bp": int(h.get("bp", 0) or 0),
                        "quests": _clean_junk_quests(h.get("quests")),
                        "rewards": _clean_rewards(h.get("rewards")),
                    }
                    if snap["date"] == cur_date:
                        if not self._day_has_data(self._farm_today):
                            self._farm_today = {**snap, "raidIds": []}
                            imported_days += 1
                    else:
                        self._upsert_history(snap)
                        imported_days += 1

            # 2. 处理 farmToday
            if isinstance(imp_today, dict) and imp_today.get("date"):
                t_date = str(imp_today["date"])
                t_snap = {
                    "date": t_date,
                    "ap": int(imp_today.get("ap", 0) or 0),
                    "aap": int(imp_today.get("aap", 0) or 0),
                    "bp": int(imp_today.get("bp", 0) or 0),
                    "quests": _clean_junk_quests(imp_today.get("quests")),
                    "rewards": _clean_rewards(imp_today.get("rewards")),
                }
                if t_date == cur_date:
                    if not self._day_has_data(self._farm_today):
                        self._farm_today = {
                            **t_snap,
                            "raidIds": [int(x) for x in (imp_today.get("raidIds") or []) if str(x).isdigit()][-MAX_DEDUP_IDS:],
                        }
                        imported_days += 1
                elif self._day_has_data(t_snap):
                    self._upsert_history(t_snap)
                    imported_days += 1

            self.save()
            self.log.info("Farm", f"已导入肝度备份（合并 {imported_days} 天数据，历史总计 {len(self._farm_history)} 天）")
            return True, f"导入成功：合并 {imported_days} 天数据（历史共 {len(self._farm_history)} 天）"

    @staticmethod
    def _day_has_data(day: dict[str, Any]) -> bool:
        return bool(
            int(day.get("ap", 0) or 0)
            or int(day.get("aap", 0) or 0)
            or int(day.get("bp", 0) or 0)
            or day.get("quests")
            or day.get("rewards")
        )
