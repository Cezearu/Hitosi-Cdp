"""零页面注入的 CDP Network 事件总线 — 白名单抓包并派发结构化 GBF 事件。

彻底替代旧扩展 inject.js 对 XMLHttpRequest.prototype 的改写：
  - 在 cdp-reader 线程里仅记录 requestId 元数据与入队（绝不阻塞或同步 call）；
  - 独立 net-worker 线程调用 Network.getResponseBody 拉取 JSON；
  - 向下游分发三类清晰事件：
      1. battle_start  — /rest/(raid|multiraid)/start.json（Boss 名/头像/raid_id/quest_id）
      2. battle_action — /rest/.../*.json 含 scenario（含 win、is_last_raid、攻击/技能/召唤分类）
      3. api_json      — 白名单内全部结构化 API（含 quest_data / create_quest / bp / 掉落等）
"""

from __future__ import annotations

import base64
import json
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from .cdp import CdpError
from .logger import LogBus
from .session import GbfSession

__all__ = [
    "BattleStartEvent",
    "BattleActionEvent",
    "ApiJsonEvent",
    "NetworkBus",
    "extract_abilities_from_raw",
    "sum_contributions",
    "estimate_turn_lockout_sec",
    "payload_has_trial_flag",
]

_GBF_HOSTS = ("granbluefantasy.jp", "mbga.jp")
_START_RE = re.compile(r"/rest/(?:raid|multiraid)/start\.json")
_RESULT_INDEX_RE = re.compile(r"^/result(?:multi)?/content/index/")
_LOBBY_ROOM_HASH_RE = re.compile(r"#lobby/room/(\d+)", re.I)
_SUPPORTER_LOBBY_ROOM_RE = re.compile(r"#quest/supporter_lobby/\d+/\d+/\d+/\d+/(\d+)", re.I)
_RAID_MULTI_HASH_RE = re.compile(r"#raid_multi/(\d+)", re.I)
_TRIAL_FLAG_KEYS = (
    "is_trial",
    "trial_flag",
    "trial_mode",
    "is_trial_mode",
    "is_trial_battle",
    "trial_battle_flag",
    "is_practice",
    "practice_flag",
)
_TRIAL_NESTED_KEYS = (
    "lobby_room_data",
    "room_data",
    "room",
    "lobby",
    "option",
    "quest",
    "raid",
    "battle",
)
_TRIAL_PROBE_KEY_RE = re.compile(r"trial|lobby|room|practice|mode|type|free|ap|quest|multi", re.I)

# 白名单路径前缀/子串：只解析和拉取业务真正需要的 JSON，极低开销
_WATCH_SUBSTRINGS = (
    "/rest/",
    "/top/content/newindex",
    "/top/content/index",
    "/user/content/index",
    "/quest/quest_data",
    "/quest/content/supporter",
    "/quest/create_quest",
    "/quest/raid_deck_data_create",
    "/quest/unclaimed_reward",
    "/party/deck",
    "/party/job_equipped",
    "/party/npc/",
    "/npc/npc/",
    "/party/calculate_setting",
    "/party/save_calculate_setting",
    "/result/",
    "/resultmulti/",
    "/chat/",
    "/news/news_list/",
    "/news/news_detail/",
)


@dataclass
class BattleStartEvent:
    url: str
    raid_id: str
    quest_id: str
    boss_name: str
    boss_img_id: str
    raw: dict[str, Any]
    turn: int = 1
    contribution_delta: float = 0.0
    ability_map: dict[str, dict[str, str]] = field(default_factory=dict)
    turn_waiting_ms: int = 0


@dataclass
class BattleActionEvent:
    url: str
    kind: str         # "attack" | "ability" | "summon" | "fc" | "other"
    has_win: bool
    is_last_raid: bool
    scenario: list[dict[str, Any]]
    raw: dict[str, Any]
    request_data: str | None = None
    raid_id: str = ""
    ability_id: str = ""
    ability_name: str = ""
    summon_id: str = ""
    is_quick_summon: bool = False
    contribution_delta: float = 0.0
    turn: int | None = None
    sub_param: list[Any] = field(default_factory=list)
    claimed: bool = False
    has_lose: bool = False
    lockout_sec: float = 0.0
    normal_hits: int = 0
    ougi_count: int = 0
    chain_count: int = 0


@dataclass
class ApiJsonEvent:
    url: str
    path: str
    request_data: str | None
    response_data: dict[str, Any]


def extract_abilities_from_raw(raw_ability: Any, group_gauge: Any = None) -> dict[str, dict[str, str]]:
    """从 start.json / status.ability 及 group_gauge 提取 ability_id -> {icon_id, name} 映射表。"""
    out: dict[str, dict[str, str]] = {}
    if isinstance(raw_ability, dict):
        for char_entry in raw_ability.values():
            if not isinstance(char_entry, dict):
                continue
            ab_list = char_entry.get("list")
            if not isinstance(ab_list, dict):
                continue
            for slot_items in ab_list.values():
                if not isinstance(slot_items, list) or not slot_items:
                    continue
                item = slot_items[0]
                if not isinstance(item, dict):
                    continue
                aid = str(item.get("ability-id") or item.get("ability_id") or "").strip()
                if not aid:
                    continue
                cls_str = str(item.get("class") or "")
                m = re.search(r"ico-ability([^\s]+)", cls_str)
                icon_id = m.group(1) if m else ""
                name = str(
                    item.get("ability-name")
                    or item.get("ability_name")
                    or item.get("name")
                    or ""
                ).strip()
                out[aid] = {"icon_id": icon_id, "name": name}
    if isinstance(group_gauge, dict):
        for a in group_gauge.get("ability_list") or []:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("ability_id") or "").strip()
            if aid:
                out[aid] = {
                    "icon_id": str(a.get("image") or ""),
                    "name": str(a.get("name") or "").strip(),
                }
    return out


def sum_contributions(scenario: Any) -> float:
    """累加 scenario 中所有 cmd == 'contribution' 的 amount。"""
    total = 0.0
    if not isinstance(scenario, list):
        return total
    for step in scenario:
        if isinstance(step, dict) and step.get("cmd") == "contribution":
            try:
                total += float(step.get("amount") or 0)
            except (TypeError, ValueError):
                pass
    return total


def estimate_turn_lockout_sec(scenario: Any) -> tuple[float, int, int, int]:
    """根据 normal_attack_result.json 的 scenario 估算本回合直前硬直时长（秒）。

    公式：1.0 + 0.35 × 普攻次数 + 0.35 × 奥义次数 + 奥义连锁补正
      - 0~1C: +0s | 2C: +5.7s | 3C: +8.55s | 4C: +11.4s | 5C+: +11.4 + (C-4)*0.38s
    返回 (lockout_sec, normal_hits, ougi_count, chain_count)。
    """
    if not isinstance(scenario, list):
        return 0.0, 0, 0, 0
    normal_hits = 0
    ougi_count = 0
    chain_from_cutin = 0

    for step in scenario:
        if not isinstance(step, dict):
            continue
        cmd = str(step.get("cmd") or "")
        if cmd == "turn" and str(step.get("mode") or "") == "boss":
            break
        if cmd == "attack" and str(step.get("from") or "") == "player":
            try:
                n = int(step.get("total_attack_num") or 0)
            except (TypeError, ValueError):
                n = 0
            if n <= 0:
                dmg = step.get("damage")
                if isinstance(dmg, (list, dict)):
                    n = len(dmg)
                else:
                    n = 1
            normal_hits += max(1, n)
        elif cmd in ("special", "special_npc"):
            ougi_count += 1
        elif cmd == "chain_cutin":
            try:
                cn = int(step.get("chain_num") or 0)
            except (TypeError, ValueError):
                cn = 0
            if cn > chain_from_cutin:
                chain_from_cutin = cn

    if normal_hits <= 0 and ougi_count <= 0:
        return 0.0, 0, 0, 0

    chain_count = max(chain_from_cutin, ougi_count) if (chain_from_cutin >= 2 or ougi_count >= 2) else 0
    if chain_count <= 1:
        chain_bonus = 0.0
    elif chain_count == 2:
        chain_bonus = 5.7
    elif chain_count == 3:
        chain_bonus = 8.55
    elif chain_count == 4:
        chain_bonus = 11.4
    else:
        chain_bonus = 11.4 + (chain_count - 4) * 0.38

    lockout = round(1.0 + 0.35 * normal_hits + 0.35 * ougi_count + chain_bonus, 2)
    return lockout, normal_hits, ougi_count, chain_count


def _parse_post_json(post_data: str | None) -> dict[str, Any]:
    if not post_data:
        return {}
    try:
        obj = json.loads(post_data)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def payload_has_trial_flag(obj: Any, *, _depth: int = 0) -> bool:
    """检查 GBF API 请求/响应 JSON 是否携带试炼/训练模式标志位（安全忽略 0 / False / None）。"""
    if not isinstance(obj, dict) or _depth > 2:
        return False
    for k in _TRIAL_FLAG_KEYS:
        if k in obj:
            val = obj.get(k)
            if val is True or val == 1 or str(val).strip().lower() in ("1", "true"):
                return True
    for k in ("room_type", "battle_mode", "lobby_mode"):
        val = obj.get(k)
        if val is not None and str(val).strip().lower() == "trial":
            return True
    if _depth < 2:
        for nk in _TRIAL_NESTED_KEYS:
            sub = obj.get(nk)
            if isinstance(sub, dict) and payload_has_trial_flag(sub, _depth=_depth + 1):
                return True
    return False


def _summarize_trial_probe(obj: Any, *, max_len: int = 240) -> str:
    """提取与试炼/共斗房间相关的精简键值摘要，供实机确认协议字段名（单次去重打印）。"""
    if not isinstance(obj, dict):
        return "{}"
    parts: list[str] = []
    for k, v in obj.items():
        ks = str(k)
        if _TRIAL_PROBE_KEY_RE.search(ks):
            if isinstance(v, (str, int, float, bool)) or v is None:
                parts.append(f"{ks}={v!r}")
            elif isinstance(v, dict):
                sub_parts = [
                    f"{sk}={sv!r}"
                    for sk, sv in v.items()
                    if isinstance(sv, (str, int, float, bool)) or sv is None
                ][:8]
                parts.append(f"{ks}={{{', '.join(sub_parts)}}}")
    text = ", ".join(parts) if parts else f"keys={list(obj.keys())[:12]}"
    return text[:max_len]


def _is_watched_gbf_url(url: str) -> tuple[bool, str]:
    try:
        u = urlparse(url)
    except ValueError:
        return False, ""
    host = (u.hostname or "").lower()
    if not any(h in host for h in _GBF_HOSTS):
        return False, ""
    path = u.path or ""
    # 排除静态图片/音频/JS/CSS
    if path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".js", ".css", ".mp3", ".ogg", ".woff", ".woff2")):
        return False, ""
    if any(s in path for s in _WATCH_SUBSTRINGS):
        return True, path
    return False, ""


def _classify_battle_action(path: str) -> str:
    if "normal_attack_result" in path:
        return "attack"
    if "ability_result" in path or "group_gauge_action_result" in path:
        return "ability"
    if "summon_result" in path:
        return "summon"
    if "fatal_chain_result" in path:
        return "fc"
    return "other"


class NetworkBus:
    MAX_TRACKED = 400

    def __init__(self, session: GbfSession, logger: LogBus, *, log_module: str = "Network") -> None:
        self.session = session
        self.log = logger
        self._log_module = log_module
        self._lock = threading.Lock()
        self._tracked: dict[str, dict[str, Any]] = {}
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=512)
        self._running = False
        self._worker: threading.Thread | None = None

        self._on_battle_start: list[Callable[[BattleStartEvent], None]] = []
        self._on_battle_action: list[Callable[[BattleActionEvent], None]] = []
        self._on_api_json: list[Callable[[ApiJsonEvent], None]] = []
        self._on_request_sent: list[Callable[[str, str, str | None], None]] = []
        self._on_result_index_200: list[Callable[[str], None]] = []
        self._on_asset_url: list[Callable[[str], None]] = []
        self._on_ws_frame: list[Callable[[str], None]] = []

        # 缓存最近一次进场 Boss 信息（供「一键抓取当前 Boss 名」与直奔结算使用）
        self.last_battle_start: BattleStartEvent | None = None

        # 试炼房间（トライアルモード）与试炼战斗 raid_id 追踪表
        self._trial_room_ids: list[str] = []
        self._trial_room_set: set[str] = set()
        self._trial_raid_ids: list[str] = []
        self._trial_raid_set: set[str] = set()
        self._pending_trial_entry_at: float = 0.0
        self._last_lobby_room_id: str = ""
        self._last_lobby_room_at: float = 0.0
        self._probed_trial_keys: set[str] = set()

        self.session.add_cdp_listener(self._on_cdp_event)
        self.session.add_hash_listener(self._on_session_hash_changed)

    # ---------------- trial room / raid tracking ----------------

    def mark_trial_room(self, room_id: str, *, source: str = "") -> bool:
        rid = str(room_id or "").strip()
        if not rid or not rid.isdigit():
            return False
        with self._lock:
            if rid in self._trial_room_set:
                return False
            self._trial_room_ids.append(rid)
            self._trial_room_set.add(rid)
            if len(self._trial_room_ids) > 200:
                old = self._trial_room_ids.pop(0)
                if old not in self._trial_room_ids:
                    self._trial_room_set.discard(old)
        src_note = f"（来源={source}）" if source else ""
        self.log.info("Trial", f"识别到试炼房间 room_id={rid}{src_note}，该房战斗将不计入肝度与自发统计")
        return True

    def mark_trial_raid(self, raid_id: str, *, source: str = "") -> bool:
        rid = str(raid_id or "").strip()
        if not rid or not rid.isdigit():
            return False
        with self._lock:
            if rid in self._trial_raid_set:
                return False
            self._trial_raid_ids.append(rid)
            self._trial_raid_set.add(rid)
            if len(self._trial_raid_ids) > 500:
                old = self._trial_raid_ids.pop(0)
                if old not in self._trial_raid_ids:
                    self._trial_raid_set.discard(old)
        src_note = f"（来源={source}）" if source else ""
        self.log.info("Trial", f"标记试炼战斗 raid_id={rid}{src_note}，跳过肝度与自发统计")
        return True

    def is_trial_room(self, room_id: str) -> bool:
        rid = str(room_id or "").strip()
        if not rid:
            return False
        with self._lock:
            return rid in self._trial_room_set

    def is_trial_raid(self, raid_id: str) -> bool:
        rid = str(raid_id or "").strip()
        if not rid:
            return False
        with self._lock:
            return rid in self._trial_raid_set

    def notify_popup(self, cur_hash: str, header: str, body: str) -> None:
        """接收主页面弹窗通知，识别共斗大厅创建试炼房间的确认弹窗。"""
        h = str(cur_hash or "")
        hdr = str(header or "")
        bd = str(body or "")
        if "トライアルモード" in hdr or "トライアルモードでルームを作成" in bd:
            with self._lock:
                self._pending_trial_entry_at = time.monotonic()
            m = _LOBBY_ROOM_HASH_RE.search(h)
            if m:
                self.mark_trial_room(m.group(1), source="弹窗")

    def notify_trial_lobby_dom(self, cur_hash: str) -> None:
        """当主页面位于 #lobby/room/<id> 且 DOM 显示トライアルモード标识时，立即登记试炼房。"""
        m = _LOBBY_ROOM_HASH_RE.search(str(cur_hash or ""))
        if m:
            self.mark_trial_room(m.group(1), source="房间DOM")

    def _on_session_hash_changed(self, old_hash: str, new_hash: str) -> None:
        oh = str(old_hash or "").strip()
        nh = str(new_hash or "").strip()
        if not nh:
            return
        now = time.monotonic()
        m_room = _LOBBY_ROOM_HASH_RE.search(nh)
        m_sup_lobby = _SUPPORTER_LOBBY_ROOM_RE.search(nh)
        if m_room or m_sup_lobby:
            room_id = m_room.group(1) if m_room else m_sup_lobby.group(1)  # type: ignore[union-attr]
            should_mark = False
            with self._lock:
                self._last_lobby_room_id = room_id
                self._last_lobby_room_at = now
                if m_room and self._pending_trial_entry_at > 0 and (now - self._pending_trial_entry_at) <= 60.0:
                    self._pending_trial_entry_at = 0.0
                    should_mark = True
            if should_mark:
                self.mark_trial_room(room_id, source="建房弹窗")
            return

        m_raid = _RAID_MULTI_HASH_RE.search(nh)
        if m_raid:
            raid_id = m_raid.group(1)
            from_room = ""
            m_old_room = _LOBBY_ROOM_HASH_RE.search(oh)
            if m_old_room:
                from_room = m_old_room.group(1)
            elif not oh or oh.startswith("#lobby/"):
                with self._lock:
                    if self._last_lobby_room_id and (now - self._last_lobby_room_at) <= 20.0:
                        from_room = self._last_lobby_room_id
            if from_room and self.is_trial_room(from_room):
                self.mark_trial_raid(raid_id, source=f"试炼房路由:{from_room}")

    def _log_trial_probe_once(self, tag: str, obj_id: str, detail: str) -> None:
        key = f"{tag}:{obj_id}"
        with self._lock:
            if key in self._probed_trial_keys:
                return
            self._probed_trial_keys.add(key)
            if len(self._probed_trial_keys) > 300:
                self._probed_trial_keys.clear()
        self.log.info("TrialProbe", f"{tag} id={obj_id} | {detail}")

    def _inspect_trial_api(self, path: str, post_data: str | None, data: dict[str, Any]) -> None:
        """在派发 api_json 之前检查共斗房/建房/进战接口的试炼标志与房间关联，确保下游模块同步命中。"""
        req = _parse_post_json(post_data)
        cur_h = str(self.session.current_hash or "")
        m_cur_room = _LOBBY_ROOM_HASH_RE.search(cur_h) or _SUPPORTER_LOBBY_ROOM_RE.search(cur_h)
        cur_room_id = m_cur_room.group(1) if m_cur_room else ""

        req_room_id = ""
        for cand in (
            req.get("room_id"),
            req.get("lobby_id"),
            req.get("lobby_room_id"),
            data.get("room_id"),
            data.get("lobby_id"),
            (data.get("lobby_room_data") or {}).get("room_id") if isinstance(data.get("lobby_room_data"), dict) else None,
        ):
            s = str(cand or "").strip()
            if s.isdigit():
                req_room_id = s
                break

        eff_room_id = req_room_id or cur_room_id

        if "/rest/lobby/" in path:
            has_flag = payload_has_trial_flag(req) or payload_has_trial_flag(data)
            if has_flag:
                if eff_room_id:
                    self.mark_trial_room(eff_room_id, source=f"API:{path}")
                else:
                    with self._lock:
                        self._pending_trial_entry_at = time.monotonic()
            if (eff_room_id and self.is_trial_room(eff_room_id)) or has_flag:
                self._log_trial_probe_once(
                    path,
                    eff_room_id or "-",
                    f"req={_summarize_trial_probe(req, max_len=110)} res={_summarize_trial_probe(data, max_len=160)}",
                )
            return

        if "/quest/create_quest" in path:
            raid_id = str(data.get("raid_id") or "").strip()
            has_flag = payload_has_trial_flag(req) or payload_has_trial_flag(data)
            # 仅当请求显式带房间号或当前页位于共斗房时才归属到房间，避免普通 #quest/supporter 自发误判
            is_normal_supporter = cur_h.startswith("#quest/supporter/") and "supporter_lobby" not in cur_h
            in_trial_room = bool(eff_room_id and not is_normal_supporter and self.is_trial_room(eff_room_id))
            if raid_id and (in_trial_room or has_flag):
                self.mark_trial_raid(raid_id, source=f"create_quest:room={eff_room_id or '-'}")
                self._log_trial_probe_once(
                    "/quest/create_quest",
                    raid_id,
                    f"req={_summarize_trial_probe(req, max_len=120)} res={_summarize_trial_probe(data, max_len=140)}",
                )
            return

        if _START_RE.search(path):
            raid_id = str(data.get("raid_id") or "").strip()
            if raid_id and payload_has_trial_flag(data):
                self.mark_trial_raid(raid_id, source="start.json标志位")
            if raid_id and self.is_trial_raid(raid_id):
                self._log_trial_probe_once(path, raid_id, _summarize_trial_probe(data, max_len=240))
            return

        if "/rest/multiraid/lobby_room_data/" in path:
            m_rid = re.search(r"/lobby_room_data/(\d+)", path)
            raid_id = m_rid.group(1) if m_rid else str(data.get("raid_id") or "").strip()
            if raid_id and payload_has_trial_flag(data):
                self.mark_trial_raid(raid_id, source="lobby_room_data")
            if raid_id and self.is_trial_raid(raid_id):
                self._log_trial_probe_once("lobby_room_data", raid_id, _summarize_trial_probe(data, max_len=240))

    # ---------------- lifecycle ----------------

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._worker = threading.Thread(target=self._worker_loop, name="net-worker", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._running = False
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    # ---------------- subscriptions ----------------

    def subscribe_battle_start(self, fn: Callable[[BattleStartEvent], None]) -> None:
        with self._lock:
            if fn not in self._on_battle_start:
                self._on_battle_start.append(fn)

    def subscribe_battle_action(self, fn: Callable[[BattleActionEvent], None]) -> None:
        with self._lock:
            if fn not in self._on_battle_action:
                self._on_battle_action.append(fn)

    def subscribe_api_json(self, fn: Callable[[ApiJsonEvent], None]) -> None:
        with self._lock:
            if fn not in self._on_api_json:
                self._on_api_json.append(fn)

    def subscribe_request_sent(self, fn: Callable[[str, str, str | None], None]) -> None:
        """fn(url, path, post_data) — 白名单请求发出瞬间触发（不受页面跳转清空响应体影响，回调内严禁同步调用 CDP）。"""
        with self._lock:
            if fn not in self._on_request_sent:
                self._on_request_sent.append(fn)

    def subscribe_result_index_200(self, fn: Callable[[str], None]) -> None:
        """fn(path) — 在 /result(multi)?/content/index/* 响应体拉取并派发完 api_json（即肝度统计与出货通知入账后）回调（加载失败或解析异常时亦放行不阻塞）。"""
        with self._lock:
            if fn not in self._on_result_index_200:
                self._on_result_index_200.append(fn)

    def subscribe_asset_url(self, fn: Callable[[str], None]) -> None:
        """fn(url) — 被动嗅探活动 Banner 等静态图 URL（仅字符串派发，绝不调用 getResponseBody）。"""
        with self._lock:
            if fn not in self._on_asset_url:
                self._on_asset_url.append(fn)

    def subscribe_ws_frame(self, fn: Callable[[str], None]) -> None:
        """fn(payload_text) — 只读被动订阅战斗 WebSocket 文本帧（如 bossUpdate / memberJoin）。"""
        with self._lock:
            if fn not in self._on_ws_frame:
                self._on_ws_frame.append(fn)

    # ---------------- CDP event ingestion (reader thread — non-blocking!) ----------------

    def _on_cdp_event(self, msg: dict) -> None:
        method = msg.get("method", "")
        if not method.startswith("Network."):
            return
        params = msg.get("params") or {}
        if method == "Network.webSocketFrameReceived":
            if self._on_ws_frame:
                resp = params.get("response") or {}
                payload = resp.get("payloadData")
                if isinstance(payload, str) and payload:
                    self._emit(self._on_ws_frame, payload)
            return
        rid = params.get("requestId")
        if not rid:
            return

        if method == "Network.requestWillBeSent":
            req = params.get("request") or {}
            url = str(req.get("url", ""))
            if url:
                u_low = url.lower()
                clean_u = url.split("?", 1)[0]
                if (
                    "granbluefantasy" in u_low
                    and "banner" in u_low
                    and ("/event/" in u_low or "/events/" in u_low)
                    and clean_u.lower().endswith((".png", ".jpg", ".jpeg"))
                ):
                    self._emit(self._on_asset_url, clean_u)
            watched, path = _is_watched_gbf_url(url)
            if not watched:
                return
            with self._lock:
                if len(self._tracked) >= self.MAX_TRACKED:
                    # 淘汰最老的一批
                    oldest = list(self._tracked.keys())[: self.MAX_TRACKED // 4]
                    for k in oldest:
                        self._tracked.pop(k, None)
                self._tracked[rid] = {
                    "rid": rid,
                    "url": url,
                    "path": path,
                    "postData": req.get("postData"),
                    "hasPostData": bool(req.get("hasPostData")),
                    "status": 0,
                    "ts": time.monotonic(),
                }
                req_listeners = list(self._on_request_sent)
            if req_listeners:
                post_data = req.get("postData")
                for fn in req_listeners:
                    try:
                        fn(url, path, post_data)
                    except Exception as exc:  # noqa: BLE001
                        self.log.error(self._log_module, f"request_sent 回调异常: {exc}")
            return

        if method == "Network.responseReceived":
            resp = params.get("response") or {}
            status = int(resp.get("status", 0) or 0)
            url = str(resp.get("url", ""))
            if status == 200 and url:
                u_low = url.lower()
                if (
                    "banner" in u_low
                    and ("/event/" in u_low or "/events/" in u_low)
                    and u_low.split("?", 1)[0].endswith((".png", ".jpg", ".jpeg"))
                ):
                    self._emit(self._on_asset_url, url.split("?", 1)[0])
            result_hit_path = ""
            with self._lock:
                rec = self._tracked.get(rid)
                if rec is None:
                    watched, path = _is_watched_gbf_url(url)
                    if not watched:
                        return
                    rec = {
                        "rid": rid,
                        "url": url,
                        "path": path,
                        "postData": None,
                        "status": status,
                        "ts": time.monotonic(),
                    }
                    self._tracked[rid] = rec
                else:
                    rec["status"] = status
                    if url:
                        rec["url"] = url
                    path = rec["path"]
                if status == 200 and _RESULT_INDEX_RE.match(path):
                    result_hit_path = path
            if result_hit_path:
                self.log.debug(self._log_module, f"结算响应头 200（等待响应体解析）: {result_hit_path}")
            return

        if method == "Network.loadingFinished":
            with self._lock:
                rec = self._tracked.pop(rid, None)
            if rec is None or rec.get("status") != 200:
                return
            try:
                self._queue.put_nowait(rec)
            except queue.Full:
                self.log.warn(self._log_module, "响应解析队列已满，丢弃一条旧响应")
                if _RESULT_INDEX_RE.match(str(rec.get("path") or "")):
                    self._emit(self._on_result_index_200, str(rec["path"]))
            return

        if method == "Network.loadingFailed":
            with self._lock:
                rec = self._tracked.pop(rid, None)
            if rec is not None and rec.get("status") == 200:
                fpath = str(rec.get("path") or "")
                if _RESULT_INDEX_RE.match(fpath):
                    self.log.debug(self._log_module, f"结算加载中断（放行）: {fpath}")
                    self._emit(self._on_result_index_200, fpath)

    # ---------------- worker thread (safe to call Network.getResponseBody) ----------------

    def _worker_loop(self) -> None:
        while self._running:
            try:
                rec = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if rec is None:
                break
            try:
                self._process_record(rec)
            except Exception as exc:  # noqa: BLE001
                self.log.error(
                    self._log_module,
                    f"响应解析线程异常（已自愈，path={rec.get('path', '')}）: {exc}",
                )

    def _process_record(self, rec: dict[str, Any]) -> None:
        rid = rec["rid"]
        url = rec["url"]
        path = rec["path"]
        is_result_index = bool(_RESULT_INDEX_RE.match(path))
        api_emitted = False
        post_data = rec.get("postData")
        data: dict[str, Any] | None = None

        try:
            client = self.session.client
            if client is None or not client.alive:
                return

            if post_data is None and rec.get("hasPostData"):
                try:
                    pd_res = client.call("Network.getRequestPostData", {"requestId": rid}, timeout=3.0)
                    post_data = pd_res.get("postData")
                except (CdpError, OSError):
                    pass

            try:
                body_res = client.call("Network.getResponseBody", {"requestId": rid}, timeout=5.0)
            except (CdpError, OSError):
                return

            raw_body = body_res.get("body")
            if not raw_body:
                return
            if body_res.get("base64Encoded"):
                try:
                    raw_body = base64.b64decode(raw_body).decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    return

            try:
                parsed = json.loads(raw_body)
            except ValueError:
                return
            if isinstance(parsed, list):
                if "/news/news_detail/" in path or "/news/news_list/" in path:
                    parsed = {"items": parsed}
                else:
                    return
            elif not isinstance(parsed, dict):
                return
            data = parsed

            self.log.debug(self._log_module, f"200 {path}")

            # 0. 试炼房/试炼战元数据预检（必须在派发 api_json 之前完成，确保 FarmStats/AutoHost 同步识别）
            self._inspect_trial_api(path, post_data, data)

            # 1. 全量白名单 API 事件
            api_ev = ApiJsonEvent(
                url=url,
                path=path,
                request_data=post_data,
                response_data=data,
            )
            self._emit(self._on_api_json, api_ev)
            api_emitted = True
        finally:
            if is_result_index:
                if api_emitted:
                    self.log.debug(self._log_module, f"结算消费 200（响应体已入账）: {path}")
                else:
                    self.log.debug(self._log_module, f"结算消费 200（响应体未就绪，放行）: {path}")
                self._emit(self._on_result_index_200, path)

        if data is None:
            return

        # 2. 战斗进场 start.json（毫秒级 Boss 识别源 + 技能字典 + 开幕贡献）
        if _START_RE.search(path):
            boss_name = ""
            boss_img_id = ""
            boss = data.get("boss") or {}
            params = boss.get("param") if isinstance(boss, dict) else None
            if isinstance(params, list) and params and isinstance(params[0], dict):
                b0 = params[0]
                boss_name = str(b0.get("monster") or "")
                cjs = str(b0.get("cjs") or "")
                if cjs:
                    boss_img_id = cjs.split("_")[-1]
            start_turn = 1
            try:
                if data.get("turn") is not None:
                    start_turn = int(data.get("turn") or 1)
            except (TypeError, ValueError):
                start_turn = 1
            tw_ms = 0
            try:
                if data.get("turn_waiting"):
                    tw_ms = int(data.get("turn_waiting") or 0)
            except (TypeError, ValueError):
                tw_ms = 0
            start_ev = BattleStartEvent(
                url=url,
                raid_id=str(data.get("raid_id") or ""),
                quest_id=str(data.get("quest_id") or ""),
                boss_name=boss_name,
                boss_img_id=boss_img_id,
                raw=data,
                turn=start_turn,
                contribution_delta=sum_contributions(data.get("scenario")),
                ability_map=extract_abilities_from_raw(data.get("ability"), data.get("group_gauge")),
                turn_waiting_ms=tw_ms,
            )
            self.last_battle_start = start_ev
            tw_hint = ""
            if tw_ms > 0:
                rem_s = (tw_ms - int(time.time() * 1000)) / 1000.0
                if rem_s > 0.05:
                    tw_hint = f" turn_waiting=+{rem_s:.2f}s"
            self.log.debug(
                self._log_module,
                f"battle_start raid={start_ev.raid_id} quest={start_ev.quest_id} boss={boss_name}{tw_hint}",
            )
            self._emit(self._on_battle_start, start_ev)

        # 3. 战斗动作与胜利信号（/rest/.../*.json + scenario）
        scenario = data.get("scenario")
        if "/rest" in path and path.endswith(".json") and not _START_RE.search(path) and isinstance(scenario, list):
            win_item = None
            cmds: list[str] = []
            scen_ab_name = ""
            for step in scenario:
                if isinstance(step, dict):
                    cmd = str(step.get("cmd") or "")
                    if cmd:
                        cmds.append(cmd)
                    if cmd == "win" and win_item is None:
                        win_item = step
                    if cmd == "ability" and not scen_ab_name:
                        scen_ab_name = str(step.get("name") or "").strip()

            payload = _parse_post_json(post_data)
            kind = _classify_battle_action(path)
            ev_raid_id = str(
                payload.get("raid_id")
                or data.get("raid_id")
                or (self.last_battle_start.raid_id if self.last_battle_start else "")
                or ""
            )
            status_obj = data.get("status") if isinstance(data.get("status"), dict) else {}
            ev_turn: int | None = None
            if status_obj.get("turn") is not None:
                try:
                    ev_turn = int(status_obj.get("turn"))
                except (TypeError, ValueError):
                    ev_turn = None
            sub_param_raw = payload.get("ability_sub_param")
            sub_param = list(sub_param_raw) if isinstance(sub_param_raw, list) else []
            lo_sec, n_hits, o_cnt, c_cnt = (
                estimate_turn_lockout_sec(scenario) if kind == "attack" else (0.0, 0, 0, 0)
            )

            act_ev = BattleActionEvent(
                url=url,
                kind=kind,
                has_win=win_item is not None,
                is_last_raid=bool(win_item.get("is_last_raid")) if isinstance(win_item, dict) else False,
                scenario=scenario,
                raw=data,
                request_data=post_data,
                raid_id=ev_raid_id,
                ability_id=str(payload.get("ability_id") or "") if kind == "ability" else "",
                ability_name=str(payload.get("abilityName") or scen_ab_name or "").strip() if kind == "ability" else "",
                summon_id=str(payload.get("summon_id") or "") if kind == "summon" else "",
                is_quick_summon=bool(payload.get("is_quick_summon")) if kind == "summon" else False,
                contribution_delta=sum_contributions(scenario),
                turn=ev_turn,
                sub_param=sub_param,
                has_lose=("lose" in cmds),
                lockout_sec=lo_sec,
                normal_hits=n_hits,
                ougi_count=o_cnt,
                chain_count=c_cnt,
            )
            if act_ev.has_win:
                self.log.debug(
                    self._log_module,
                    f"battle_action WIN! kind={act_ev.kind} is_last_raid={act_ev.is_last_raid} path={path}",
                )
            else:
                # 排查多人本他人击杀：记录含 popup / redirect / finished 等关键线索
                hints: list[str] = []
                if data.get("redirect"):
                    hints.append(f"redirect={data.get('redirect')}")
                if data.get("popup"):
                    hints.append(f"popup={str(data.get('popup'))[:120]}")
                interesting = [c for c in cmds if c in ("finished", "end", "lose", "boss_die", "next", "result")]
                if interesting:
                    hints.append(f"cmds={interesting}")
                if hints:
                    self.log.debug(self._log_module, f"battle_action 异常线索 ({path}): {' | '.join(hints)}")
            self._emit(self._on_battle_action, act_ev)
        elif "/rest/multiraid/" in path or "/rest/raid/" in path:
            # 非 scenario 结构响应（典型：Boss 已死时返回 popup/redirect/error 对象）
            if not _START_RE.search(path):
                hints = []
                if data.get("redirect"):
                    hints.append(f"redirect={data.get('redirect')}")
                if data.get("popup"):
                    hints.append(f"popup={str(data.get('popup'))[:140]}")
                if data.get("message"):
                    hints.append(f"message={str(data.get('message'))[:100]}")
                if hints or "scenario" not in data:
                    keys = list(data.keys())[:8]
                    self.log.debug(
                        self._log_module,
                        f"battle_api 无scenario ({path}) keys={keys} {' | '.join(hints)}",
                    )

    def _emit(self, listeners_ref: list, event: Any) -> None:
        with self._lock:
            listeners = list(listeners_ref)
        for fn in listeners:
            try:
                fn(event)
            except Exception as exc:  # noqa: BLE001
                self.log.error(self._log_module, f"事件回调异常: {exc}")
