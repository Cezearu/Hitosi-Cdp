"""阶段 0 只读实机 CDP 探针脚本 — 零写入、零点击、零刷新，纯观察 GBF 战斗网络包与状态。

用途：
  在正式开发「特定技能刷新」与「河道定制化刷新」之前，连接本地 Chrome CDP（默认 http://127.0.0.1:9222），
  实时监听并落盘以下 6 项核心数据供人工核对（可直接与 Tarou 战斗信息面板逐条比对）：
    1. 河道 chapterName ↔ raid_id ↔ quest_id ↔ start.json Boss 信息绑定
    2. 召唤（summon_result.json）抓包、postData、耗时、直前字段与贡献增量
    3. 技能（ability_result.json / group_gauge_action_result.json）抓包、精确 ability_id、技能名、图标 icon_id 与官方 CDN 连通校验
    4. 全战斗包（召/技/FC/药/普攻/开幕）contribution 实时累加，对标 Tarou 贡献数值
    5. 战斗中途手动 F5 刷新后，同 raid_id 状态保留与 start.json 潜在贡献字段探测
    6. 回合结算、WIN 信号及模拟定制化刷新/撤退仲裁输出（仅打印，绝不操作页面）

运行示例：
  python tools/probe_battle_cdp.py
  python tools/probe_battle_cdp.py --summon-refresh 1 --skill-refresh 1 --turns 1 --honor-wan 140
"""

from __future__ import annotations

import argparse
import base64
import collections
import datetime
import json
import queue
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.cdp import CdpClient, CdpError, list_targets  # noqa: E402
from core.image_cache import IMG_BASE  # noqa: E402

_GBF_HOSTS = ("granbluefantasy.jp", "mbga.jp")
_START_RE = re.compile(r"/rest/(?:raid|multiraid)/start\.json")
_BATTLE_ACTION_RE = re.compile(
    r"/rest/(?:raid|multiraid)/("
    r"normal_attack_result|summon_result|ability_result|"
    r"group_gauge_action_result|fatal_chain_result|"
    r"temporary_item_result|event_temporary_item_result|user_recovery|"
    r"get_select_if|get_hiddenweapon"
    r")\.json"
)

_ASSIST_SCAN_JS = r"""
(() => {
  const hash = location.hash || '';
  if (hash.indexOf('#quest/assist') === -1) return JSON.stringify({ onAssist: false, hash });
  const raids = [];
  for (const r of document.querySelectorAll('.btn-multi-raid.lis-raid.search')) {
    const hpEl = r.querySelector('.prt-raid-gauge-inner');
    const plEl = r.querySelector('.prt-flees-in');
    raids.push({
      raidId: r.dataset.raidId || '',
      questId: r.dataset.questId || '',
      chapterName: r.dataset.chapterName || '',
      hp: hpEl ? (parseInt(hpEl.style.width, 10) || 0) : 0,
      players: plEl ? (parseInt((plEl.textContent || '').split('/')[0], 10) || 0) : 0,
    });
  }
  return JSON.stringify({ onAssist: true, hash, raids });
})()
"""

_RAID_DOM_HONOR_PROBE_JS = r"""
(() => {
  const hash = location.hash || '';
  if (hash.indexOf('#raid') === -1) return JSON.stringify({ onRaid: false, hash });
  const hits = {};
  const sels = [
    '.txt-point', '.prt-point', '.txt-contribution', '.prt-contribution',
    '.prt-mvp-list', '.txt-turn-num', '.prt-turn-info', '.prt-battle-point',
    '.prt-user-point', '.txt-total-point'
  ];
  for (const sel of sels) {
    const el = document.querySelector(sel);
    if (el) {
      hits[sel] = (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120);
    }
  }
  return JSON.stringify({ onRaid: true, hash, domHits: hits });
})()
"""


def _ability_icon_url(icon_id: str) -> str:
    clean = str(icon_id or "").strip()
    if not clean:
        return ""
    if clean.startswith("http://") or clean.startswith("https://"):
        return clean
    if clean.startswith("/sp/"):
        return f"{IMG_BASE}{clean}"
    if clean.startswith("sp/"):
        return f"{IMG_BASE}/{clean}"
    return f"{IMG_BASE}/sp/ui/icon/ability/m/{clean}.png"


def _fmt_honor(val: float) -> str:
    iv = int(val)
    return f"{iv:,} ({val / 10000.0:.2f}万)"


def _parse_json_safe(text: str | None) -> dict[str, Any]:
    if not text:
        return {}
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _extract_abilities_from_raw(raw_ability: Any, group_gauge: Any = None) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """解析 start.json / status.ability 中的技能字典，并返回第一条原始样本供核对字段名。"""
    out: dict[str, dict[str, Any]] = {}
    sample: dict[str, Any] | None = None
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
                if sample is None:
                    sample = dict(item)
                aid = str(item.get("ability-id") or item.get("ability_id") or "")
                if not aid:
                    continue
                cls_str = str(item.get("class") or "")
                icon_id = ""
                m = re.search(r"ico-ability([^\s]+)", cls_str)
                if m:
                    icon_id = m.group(1)
                name = str(
                    item.get("ability-name")
                    or item.get("ability_name")
                    or item.get("name")
                    or ""
                ).strip()
                out[aid] = {
                    "id": aid,
                    "icon_id": icon_id,
                    "name": name,
                    "class": cls_str,
                }
    if isinstance(group_gauge, dict):
        for a in group_gauge.get("ability_list") or []:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("ability_id") or "")
            if aid:
                out[aid] = {
                    "id": aid,
                    "icon_id": str(a.get("image") or ""),
                    "name": str(a.get("name") or ""),
                    "class": "group_gauge",
                }
    return out, sample


@dataclass
class RaidProbeState:
    raid_id: str
    quest_id: str = ""
    chapter_name: str = ""
    boss_name: str = ""
    start_count: int = 0
    total_honor: float = 0.0
    completed_turns: int = 0
    server_turn: int = 1
    summon_count: int = 0
    skill_count: int = 0
    sim_summon_refreshed: bool = False
    sim_skill_refreshes: int = 0
    sim_retreated: bool = False
    ability_catalog: dict[str, dict[str, Any]] = field(default_factory=dict)
    sub_abilities: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)


class ProbeLogger:
    def __init__(self, log_path: Path) -> None:
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fp = log_path.open("a", encoding="utf-8")

    def log(self, tag: str, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        line = f"[{ts}][{tag}] {msg}"
        with self._lock:
            print(line, flush=True)
            self._fp.write(line + "\n")
            self._fp.flush()

    def close(self) -> None:
        with self._lock:
            try:
                self._fp.close()
            except OSError:
                pass


class BattleCdpProbe:
    def __init__(
        self,
        *,
        endpoint: str,
        url_match: str,
        sim_summon_refresh: bool,
        sim_skill_refresh: int,
        sim_turns: int,
        sim_honor_wan: float,
        logger: ProbeLogger,
    ) -> None:
        self.endpoint = endpoint
        self.url_match = url_match
        self.sim_summon_refresh = sim_summon_refresh
        self.sim_skill_refresh = max(0, sim_skill_refresh)
        self.sim_turns = max(0, sim_turns)
        self.sim_honor = max(0.0, sim_honor_wan * 10000.0)
        self.log = logger

        self._lock = threading.Lock()
        self._running = True
        self._client: CdpClient | None = None
        self._tracked: dict[str, dict[str, Any]] = {}
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=512)

        # 河道列表映射缓存（测试项 1）
        self._assist_raid_map: dict[str, dict[str, Any]] = {}
        self._quest_chapter_map: dict[str, str] = {}
        self._seen_chapters: set[str] = set()

        # 按 raid_id 持久保存场次状态（LRU 30 场，F5 不清零）
        self._raids: collections.OrderedDict[str, RaidProbeState] = collections.OrderedDict()
        self._current_raid_id: str = ""
        self._last_hash: str = ""
        self._checked_icons: set[str] = set()
        self._last_ws_mvp_log: float = 0.0
        self._dom_probed_raids: set[str] = set()

    # ---------------- lifecycle ----------------

    def stop(self) -> None:
        self._running = False
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass

    def _select_target(self) -> dict | None:
        targets = list_targets(self.endpoint, self.url_match, timeout=3.0)
        if not targets:
            return None
        preferred = [
            t for t in targets
            if "#quest/assist/unclaimed" not in str(t.get("url", ""))
            and "#artifact/detail/" not in str(t.get("url", ""))
        ]
        return preferred[0] if preferred else targets[0]

    def _connect(self) -> CdpClient:
        t = self._select_target()
        if not t:
            raise CdpError(f"未找到包含 '{self.url_match}' 的 Chrome GBF 标签页（端点 {self.endpoint}）")
        ws_url = str(t["webSocketDebuggerUrl"])
        client = CdpClient(ws_url, recv_timeout=5.0)
        client.connect(timeout=8.0)
        client.add_event_listener(self._on_cdp_event)
        client.call("Network.enable", {}, timeout=5.0)
        client.call("Page.enable", {}, timeout=5.0)
        self._client = client
        self.log.log("Conn", f"已连接只读探针 -> {t.get('title', '')} | {t.get('url', '')}")
        return client

    def run(self) -> None:
        worker = threading.Thread(target=self._worker_loop, name="probe-worker", daemon=True)
        worker.start()

        poller = threading.Thread(target=self._poll_loop, name="probe-poller", daemon=True)
        poller.start()

        self.log.log(
            "Init",
            "阶段 0 只读探针启动（绝不点击、绝不刷新、绝不跳转）\n"
            f"        模拟配置：Q召刷新={'ON' if self.sim_summon_refresh else 'OFF'} | "
            f"技能前X次刷新={self.sim_skill_refresh} | 撤退回合={self.sim_turns} | "
            f"最低贡献={self.sim_honor / 10000.0:.2f}万\n"
            f"        日志文件：{self.log.log_path}",
        )

        last_err = 0.0
        while self._running:
            if self._client is None or not self._client.alive:
                try:
                    self._connect()
                except (CdpError, OSError, urllib.error.URLError) as exc:
                    now = time.monotonic()
                    if now - last_err > 5.0:
                        last_err = now
                        self.log.log("Wait", f"等待连接 Chrome GBF 页面: {exc}")
                    time.sleep(1.0)
                    continue
            time.sleep(0.4)

        self._print_summary()

    # ---------------- read-only DOM observer (assist list + raid honor DOM probe) ----------------

    def _poll_loop(self) -> None:
        while self._running:
            time.sleep(1.2)
            client = self._client
            if client is None or not client.alive:
                continue
            try:
                cur_hash = client.evaluate("location.hash || ''", timeout=2.5)
            except (CdpError, OSError):
                continue
            if not isinstance(cur_hash, str):
                continue
            if cur_hash != self._last_hash:
                self.log.log("Route", f"Hash 变化: {self._last_hash or '(init)'} -> {cur_hash}")
                self._last_hash = cur_hash

            if "#quest/assist" in cur_hash and "unclaimed" not in cur_hash:
                try:
                    raw = client.evaluate(_ASSIST_SCAN_JS, timeout=2.5)
                    info = json.loads(raw) if isinstance(raw, str) else {}
                except Exception:  # noqa: BLE001
                    continue
                if info.get("onAssist"):
                    raids = info.get("raids") or []
                    new_names: list[str] = []
                    with self._lock:
                        for r in raids:
                            rid = str(r.get("raidId") or "")
                            qid = str(r.get("questId") or "")
                            cname = str(r.get("chapterName") or "")
                            if rid:
                                self._assist_raid_map[rid] = r
                            if qid and cname:
                                self._quest_chapter_map[qid] = cname
                            if cname and cname not in self._seen_chapters:
                                self._seen_chapters.add(cname)
                                new_names.append(f"{cname}(questId={qid})")
                    if new_names:
                        self.log.log("Assist", f"河道列表扫描到新副本映射: {', '.join(new_names)}")

            elif "#raid" in cur_hash and "#result" not in cur_hash:
                rid = self._current_raid_id
                if rid and rid not in self._dom_probed_raids:
                    self._dom_probed_raids.add(rid)
                    try:
                        raw = client.evaluate(_RAID_DOM_HONOR_PROBE_JS, timeout=2.5)
                        info = json.loads(raw) if isinstance(raw, str) else {}
                        hits = info.get("domHits") or {}
                        self.log.log("DOM", f"战斗页贡献/回合 DOM 探测 (raid={rid}): {json.dumps(hits, ensure_ascii=False)}")
                    except Exception:  # noqa: BLE001
                        pass

    # ---------------- CDP event listener (non-blocking) ----------------

    def _on_cdp_event(self, msg: dict) -> None:
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "Network.webSocketFrameReceived":
            payload = str((params.get("response") or {}).get("payloadData") or "")
            if payload.startswith("42"):
                self._handle_ws_frame(payload[2:])
            return

        if not method.startswith("Network."):
            return
        rid = params.get("requestId")
        if not rid:
            return

        if method == "Network.requestWillBeSent":
            req = params.get("request") or {}
            url = str(req.get("url", ""))
            ok, path = self._is_watched(url)
            if not ok:
                return
            with self._lock:
                if len(self._tracked) > 300:
                    for k in list(self._tracked.keys())[:80]:
                        self._tracked.pop(k, None)
                self._tracked[rid] = {
                    "rid": rid,
                    "url": url,
                    "path": path,
                    "postData": req.get("postData"),
                    "hasPostData": bool(req.get("hasPostData")),
                    "status": 0,
                    "t_req": time.monotonic(),
                }
            return

        if method == "Network.responseReceived":
            resp = params.get("response") or {}
            status = int(resp.get("status", 0) or 0)
            url = str(resp.get("url", ""))
            with self._lock:
                rec = self._tracked.get(rid)
                if rec is None:
                    ok, path = self._is_watched(url)
                    if not ok:
                        return
                    rec = {
                        "rid": rid,
                        "url": url,
                        "path": path,
                        "postData": None,
                        "hasPostData": False,
                        "status": status,
                        "t_req": time.monotonic(),
                    }
                    self._tracked[rid] = rec
                else:
                    rec["status"] = status
                    if url:
                        rec["url"] = url
            return

        if method == "Network.loadingFinished":
            with self._lock:
                rec = self._tracked.pop(rid, None)
            if rec is None or rec.get("status") != 200:
                return
            rec["t_done"] = time.monotonic()
            try:
                self._queue.put_nowait(rec)
            except queue.Full:
                self.log.log("Warn", "响应队列已满，丢弃旧记录")
            return

        if method == "Network.loadingFailed":
            with self._lock:
                self._tracked.pop(rid, None)

    @staticmethod
    def _is_watched(url: str) -> tuple[bool, str]:
        try:
            u = urlparse(url)
        except ValueError:
            return False, ""
        host = (u.hostname or "").lower()
        if not any(h in host for h in _GBF_HOSTS):
            return False, ""
        path = u.path or ""
        if "/rest/" in path and path.endswith(".json"):
            return True, path
        return False, ""

    def _handle_ws_frame(self, body: str) -> None:
        try:
            arr = json.loads(body)
            if not isinstance(arr, list) or len(arr) < 2 or not isinstance(arr[1], dict):
                return
            data = arr[1]
        except ValueError:
            return
        if "battleFinish" in data:
            self.log.log("WS", f"收到 WebSocket battleFinish: {json.dumps(data['battleFinish'], ensure_ascii=False)[:160]}")
        elif "mvpUpdate" in data:
            now = time.monotonic()
            if now - self._last_ws_mvp_log >= 2.0:
                self._last_ws_mvp_log = now
                mvps = (data.get("mvpUpdate") or {}).get("mvpList") or []
                summary = [(m.get("rank"), m.get("user_id"), m.get("point")) for m in mvps[:5]]
                self.log.log("WS", f"收到 WebSocket mvpUpdate (top5): {summary}")

    # ---------------- worker thread ----------------

    def _worker_loop(self) -> None:
        while self._running:
            try:
                rec = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if rec is None:
                break
            self._process_record(rec)

    def _process_record(self, rec: dict[str, Any]) -> None:
        client = self._client
        if client is None or not client.alive:
            return
        rid = rec["rid"]
        path = rec["path"]
        latency_ms = int((rec.get("t_done", time.monotonic()) - rec.get("t_req", time.monotonic())) * 1000)

        post_data = rec.get("postData")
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
            data = json.loads(raw_body)
        except ValueError:
            return
        if not isinstance(data, dict):
            return

        if _START_RE.search(path):
            self._handle_start(path, data, latency_ms)
            return

        m = _BATTLE_ACTION_RE.search(path)
        if m:
            kind = m.group(1)
            payload = _parse_json_safe(post_data)
            self._handle_battle_api(kind, path, payload, data, latency_ms)
            return

        # 其余 /rest/*.json 简要记录（方便发现意料之外的接口或弹窗）
        keys = list(data.keys())[:10]
        self.log.log("RestOther", f"{path} ({latency_ms}ms) keys={keys}")

    def _get_or_create_raid(self, raid_id: str) -> tuple[RaidProbeState, bool]:
        with self._lock:
            existing = self._raids.get(raid_id)
            if existing is not None:
                self._raids.move_to_end(raid_id)
                return existing, False
            st = RaidProbeState(raid_id=raid_id)
            self._raids[raid_id] = st
            while len(self._raids) > 30:
                self._raids.popitem(last=False)
            return st, True

    def _handle_start(self, path: str, data: dict[str, Any], latency_ms: int) -> None:
        raid_id = str(data.get("raid_id") or "")
        quest_id = str(data.get("quest_id") or "")
        boss_name = ""
        boss = data.get("boss") or {}
        params = boss.get("param") if isinstance(boss, dict) else None
        if isinstance(params, list) and params and isinstance(params[0], dict):
            boss_name = str(params[0].get("monster") or "")

        st, created = self._get_or_create_raid(raid_id or "__unknown__")
        self._current_raid_id = st.raid_id
        st.start_count += 1
        if quest_id:
            st.quest_id = quest_id
        if boss_name:
            st.boss_name = boss_name
        if data.get("turn") is not None:
            st.server_turn = int(data.get("turn") or 1)

        # 测试项 1：河道 chapterName 关联核对
        with self._lock:
            assist_hit = self._assist_raid_map.get(raid_id)
            mapped_chapter = (
                str(assist_hit.get("chapterName") or "")
                if assist_hit
                else self._quest_chapter_map.get(quest_id, "")
            )
        if mapped_chapter:
            st.chapter_name = mapped_chapter

        # 解析技能表
        ab_map, ab_sample = _extract_abilities_from_raw(data.get("ability"), data.get("group_gauge"))
        st.ability_catalog.update(ab_map)

        # 检查 start.json 顶层和成员字段中是否自带 chapter / point / contribution / honor
        interesting_fields: dict[str, Any] = {}
        for k, v in data.items():
            kl = k.lower()
            if any(w in kl for w in ("chapter", "point", "contrib", "honor", "mvp", "turn_waiting", "quest_name", "battle_point")):
                interesting_fields[k] = v if not isinstance(v, (dict, list)) else str(v)[:140]
        # 检查 multi_raid_member_info 第一条里是否带 point
        members = data.get("multi_raid_member_info")
        if isinstance(members, list) and members and isinstance(members[0], dict):
            interesting_fields["member0_keys"] = list(members[0].keys())

        # 检查开幕 scenario 中的贡献
        open_contrib_items, open_delta = self._sum_contributions(data.get("scenario"))
        if open_delta:
            st.total_honor += open_delta

        if created:
            self.log.log(
                "START",
                f"=== 新战斗进场 ({path}, {latency_ms}ms) ===\n"
                f"        raid_id={raid_id} | quest_id={quest_id} | server_turn={st.server_turn}\n"
                f"        start.json Boss名={boss_name!r} | 河道映射 chapterName={st.chapter_name!r} "
                f"(来源={'河道raidId直接命中' if assist_hit else ('questId缓存命中' if mapped_chapter else '未经过河道列表')})\n"
                f"        技能表解析={len(ab_map)} 个 | 开幕贡献增量={open_delta} ({open_contrib_items})\n"
                f"        start.json 关键探测字段={json.dumps(interesting_fields, ensure_ascii=False)}",
            )
            if ab_sample:
                self.log.log("AbilitySample", f"start.json 技能对象原始字段样例: {json.dumps(ab_sample, ensure_ascii=False)}")
        else:
            # 测试项 5：同 raid_id 二次 start.json（中途 F5 刷新！）
            self.log.log(
                "RELOAD_OK",
                f"=== [测试项5] 同场中途 F5 重载确认 (第 {st.start_count} 次 start.json, {latency_ms}ms) ===\n"
                f"        raid_id={raid_id} | server_turn={st.server_turn} | "
                f"状态完整保留: 已打回合={st.completed_turns} | 累计贡献={_fmt_honor(st.total_honor)} | "
                f"已放召={st.summon_count} | 已放技={st.skill_count}\n"
                f"        重载 start.json 关键探测字段={json.dumps(interesting_fields, ensure_ascii=False)}",
            )

    @staticmethod
    def _sum_contributions(scenario: Any) -> tuple[list[dict[str, Any]], float]:
        items: list[dict[str, Any]] = []
        total = 0.0
        if not isinstance(scenario, list):
            return items, total
        for step in scenario:
            if isinstance(step, dict) and step.get("cmd") == "contribution":
                items.append(step)
                try:
                    total += float(step.get("amount") or 0)
                except (TypeError, ValueError):
                    pass
        return items, total

    def _verify_icon_cdn_async(self, ability_id: str, icon_id: str) -> None:
        url = _ability_icon_url(icon_id)
        if not url or url in self._checked_icons:
            return
        self._checked_icons.add(url)

        def _fetch() -> None:
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0.0.0"},
                )
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    body = resp.read()
                    self.log.log(
                        "IconCDN",
                        f"✅ 技能图标校验成功 ability_id={ability_id} icon_id={icon_id} "
                        f"HTTP {resp.status} ({len(body)} bytes) -> {url}",
                    )
            except Exception as exc:  # noqa: BLE001
                self.log.log(
                    "IconCDN",
                    f"❌ 技能图标校验失败 ability_id={ability_id} icon_id={icon_id} -> {url} ({exc})",
                )

        threading.Thread(target=_fetch, name="probe-icon", daemon=True).start()

    def _handle_battle_api(
        self,
        kind: str,
        path: str,
        payload: dict[str, Any],
        data: dict[str, Any],
        latency_ms: int,
    ) -> None:
        raid_id = str(payload.get("raid_id") or data.get("raid_id") or self._current_raid_id or "__unknown__")
        st, _ = self._get_or_create_raid(raid_id)
        self._current_raid_id = st.raid_id

        # 子技能 / 暗器信息缓存（对照 Tarou useDataCenter.ts）
        if kind == "get_select_if":
            aid = str(payload.get("ability_id") or "")
            sel = data.get("select_ability_info") or {}
            if aid and isinstance(sel, dict):
                sub_map: dict[str, dict[str, Any]] = {}
                for item in sel.values():
                    if isinstance(item, dict):
                        sub_map[str(item.get("index") or "")] = {
                            "id": str(item.get("action_id") or ""),
                            "icon_id": f"/sp/assets/item/ability/s/{item.get('image')}.jpg",
                            "name": str(item.get("name") or ""),
                        }
                st.sub_abilities[aid] = sub_map
                self.log.log("SubAbility", f"捕获子技能表 ability_id={aid}: {sub_map}")
            return

        if kind == "get_hiddenweapon":
            hw = ((data.get("hiddenweapon_info") or {}).get("set_hidden_weapon")) or {}
            self.log.log("HiddenWeapon", f"捕获暗器配置 keys={list(hw.keys())[:8]}")
            return

        scenario = data.get("scenario")
        if not isinstance(scenario, list):
            self.log.log(
                "NoScenario",
                f"{kind} ({path}, {latency_ms}ms) 无 scenario | keys={list(data.keys())[:10]} "
                f"redirect={data.get('redirect')!r} popup={str(data.get('popup') or '')[:100]!r}",
            )
            return

        status = data.get("status") if isinstance(data.get("status"), dict) else {}
        if status.get("turn") is not None:
            st.server_turn = int(status.get("turn") or st.server_turn)
        turn_waiting = status.get("turn_waiting")

        # 实时刷新技能字典（应对角色换人/形态变化）
        if status.get("ability"):
            new_ab, _ = _extract_abilities_from_raw(status.get("ability"))
            st.ability_catalog.update(new_ab)

        # WIN / 贡献提取
        win_step = next((s for s in scenario if isinstance(s, dict) and s.get("cmd") == "win"), None)
        has_win = win_step is not None
        is_last_raid = bool(win_step.get("is_last_raid")) if isinstance(win_step, dict) else False
        contrib_items, contrib_delta = self._sum_contributions(scenario)
        st.total_honor += contrib_delta

        # 分类详细打印
        if kind == "summon_result":
            st.summon_count += 1
            sid = str(payload.get("summon_id") or "")
            self.log.log(
                "SUMMON",
                f"[测试项2] 释放召唤 ({latency_ms}ms) raid={raid_id} | summon_id={sid!r} | "
                f"turn={st.server_turn} | turn_waiting={turn_waiting!r} | has_win={has_win}\n"
                f"        postData={json.dumps(payload, ensure_ascii=False)}\n"
                f"        贡献增量={_fmt_honor(contrib_delta)} (raw={contrib_items}) | "
                f"【累计总贡献】={_fmt_honor(st.total_honor)}",
            )
            self._log_simulated_decision(st, action_kind="summon", has_win=has_win, is_last_raid=is_last_raid)

        elif kind in ("ability_result", "group_gauge_action_result"):
            st.skill_count += 1
            aid = str(payload.get("ability_id") or "")
            sub_param = payload.get("ability_sub_param")
            ab_meta = st.ability_catalog.get(aid) or {}
            icon_id = str(ab_meta.get("icon_id") or "")
            ab_name = str(ab_meta.get("name") or "")

            # 子技能修正
            effective_id = aid
            if isinstance(sub_param, list) and sub_param and aid in st.sub_abilities:
                sub_hit = st.sub_abilities[aid].get(str(sub_param[0]))
                if sub_hit:
                    effective_id = sub_hit.get("id") or aid
                    icon_id = sub_hit.get("icon_id") or icon_id
                    ab_name = sub_hit.get("name") or ab_name

            # 同时从 scenario 中核对 cmd=="ability" 的名字/id
            scen_ab = next((s for s in scenario if isinstance(s, dict) and s.get("cmd") == "ability"), None)
            scen_name = str(scen_ab.get("name") or "") if isinstance(scen_ab, dict) else ""
            if not ab_name and scen_name:
                ab_name = scen_name

            self.log.log(
                "ABILITY",
                f"[测试项3] 释放技能 ({latency_ms}ms) raid={raid_id} | ability_id={effective_id!r} "
                f"(raw_id={aid!r}) | 技能名={ab_name!r} (scenario名={scen_name!r}) | icon_id={icon_id!r}\n"
                f"        postData={json.dumps(payload, ensure_ascii=False)}\n"
                f"        turn={st.server_turn} | turn_waiting={turn_waiting!r} | has_win={has_win}\n"
                f"        贡献增量={_fmt_honor(contrib_delta)} (raw={contrib_items}) | "
                f"【累计总贡献】={_fmt_honor(st.total_honor)}",
            )
            if icon_id:
                self._verify_icon_cdn_async(effective_id, icon_id)
            else:
                self.log.log("IconCDN", f"⚠️ 未解析到 icon_id（ability_id={effective_id}），请检查 start.json 技能样例")
            self._log_simulated_decision(st, action_kind="ability", has_win=has_win, is_last_raid=is_last_raid, ability_id=effective_id, ability_name=ab_name)

        elif kind == "normal_attack_result":
            st.completed_turns += 1
            self.log.log(
                "ATTACK",
                f"[测试项4/6] A 出去回合结算 ({latency_ms}ms) raid={raid_id} | "
                f"已打回合 completed_turns={st.completed_turns} | 服务端 next_turn={st.server_turn} | "
                f"turn_waiting={turn_waiting!r} | has_win={has_win} (is_last_raid={is_last_raid})\n"
                f"        贡献增量={_fmt_honor(contrib_delta)} (raw={contrib_items}) | "
                f"【累计总贡献】={_fmt_honor(st.total_honor)}",
            )
            self._log_simulated_decision(st, action_kind="attack", has_win=has_win, is_last_raid=is_last_raid)

        else:
            self.log.log(
                "ACTION",
                f"{kind} ({latency_ms}ms) raid={raid_id} | turn={st.server_turn} | has_win={has_win} | "
                f"贡献增量={_fmt_honor(contrib_delta)} | 【累计总贡献】={_fmt_honor(st.total_honor)}",
            )
            self._log_simulated_decision(st, action_kind="other", has_win=has_win, is_last_raid=is_last_raid)

    def _meets_retreat(self, st: RaidProbeState) -> tuple[bool, str]:
        if self.sim_turns <= 0 and self.sim_honor <= 0:
            return False, "未配置提前撤退 (T=0, H=0)"
        turn_ok = (self.sim_turns <= 0) or (st.completed_turns >= self.sim_turns)
        honor_ok = (self.sim_honor <= 0) or (st.total_honor >= self.sim_honor)
        desc = (
            f"回合 {st.completed_turns}/{self.sim_turns if self.sim_turns > 0 else '∞'}, "
            f"贡献 {st.total_honor / 10000.0:.2f}万/{self.sim_honor / 10000.0:.2f}万"
        )
        return (turn_ok and honor_ok), desc

    def _log_simulated_decision(
        self,
        st: RaidProbeState,
        *,
        action_kind: str,
        has_win: bool,
        is_last_raid: bool,
        ability_id: str = "",
        ability_name: str = "",
    ) -> None:
        if has_win:
            self.log.log("SimJudge", f"[模拟仲裁 P1] 收到 WIN (is_last_raid={is_last_raid}) → 走常规结束流程，绝不触发刷新")
            return

        should_retreat, desc = self._meets_retreat(st)
        if should_retreat:
            st.sim_retreated = True
            self.log.log("SimJudge", f"[模拟仲裁 P2] ✅ 满足撤退条件 ({desc}) → 将打断速刷并直接跳回 #quest/assist！")
            return

        if action_kind == "summon":
            if self.sim_summon_refresh and not st.sim_summon_refreshed:
                st.sim_summon_refreshed = True
                self.log.log("SimJudge", "[模拟仲裁 P3] Q召刷新=ON → 将延迟 150~300ms 执行 F5 跳过召唤动画")
            else:
                self.log.log("SimJudge", f"[模拟仲裁 P3] Q召不刷新 (开关={'ON' if self.sim_summon_refresh else 'OFF'}, 已刷={st.sim_summon_refreshed})")
        elif action_kind == "ability":
            if self.sim_skill_refresh > 0 and st.sim_skill_refreshes < self.sim_skill_refresh:
                st.sim_skill_refreshes += 1
                self.log.log(
                    "SimJudge",
                    f"[模拟仲裁 P3] 技能前X次刷新命中 ({st.sim_skill_refreshes}/{self.sim_skill_refresh}) "
                    f"ability={ability_id}({ability_name}) → 将延迟 50~150ms 执行 F5",
                )
            else:
                self.log.log(
                    "SimJudge",
                    f"[模拟仲裁 P3] 技能配额已用完/为0 ({st.sim_skill_refreshes}/{self.sim_skill_refresh}) → "
                    f"若 ability_id={ability_id} 在「特定技能刷新」名单且开启则刷，否则放行",
                )
        elif action_kind == "attack":
            if self.sim_turns > 0 or self.sim_honor > 0:
                self.log.log("SimJudge", f"[模拟仲裁 P4] ⏳ 未达撤退条件 ({desc}) → 确认无 WIN，将短延迟 F5 进入下一回合补刀")
            else:
                self.log.log("SimJudge", "[模拟仲裁 P4] 未设定提前撤退 → 交由河道速刷/常规监控处理")

    def _print_summary(self) -> None:
        self.log.log("Summary", "================ 阶段 0 探针测试汇总 ================")
        if not self._raids:
            self.log.log("Summary", "本次未捕获到任何战斗场次。")
        for rid, st in self._raids.items():
            self.log.log(
                "Summary",
                f"raid={rid} | quest={st.quest_id} | chapter={st.chapter_name!r} | boss={st.boss_name!r} | "
                f"start次数={st.start_count} | 已打回合={st.completed_turns} | "
                f"召={st.summon_count} | 技={st.skill_count} | 累计贡献={_fmt_honor(st.total_honor)}",
            )
        self.log.log("Summary", f"完整日志已保存至: {self.log.log_path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="阶段 0 只读 CDP 战斗探针（绝不操作页面）")
    ap.add_argument("--endpoint", default="http://127.0.0.1:9222", help="Chrome CDP 端点")
    ap.add_argument("--url-match", default="granbluefantasy", help="目标标签页 URL 匹配子串")
    ap.add_argument("--summon-refresh", type=int, default=1, help="模拟 Q 召刷新开关 (1=ON, 0=OFF)")
    ap.add_argument("--skill-refresh", type=int, default=1, help="模拟技能前 X 次刷新次数")
    ap.add_argument("--turns", type=int, default=1, help="模拟撤退回合数 (0=不限)")
    ap.add_argument("--honor-wan", type=float, default=140.0, help="模拟最低贡献（单位：万，0=不限）")
    args = ap.parse_args()

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = ROOT_DIR / "data" / "logs" / f"probe_battle_{ts}.log"
    logger = ProbeLogger(log_path)

    probe = BattleCdpProbe(
        endpoint=args.endpoint,
        url_match=args.url_match,
        sim_summon_refresh=bool(args.summon_refresh),
        sim_skill_refresh=args.skill_refresh,
        sim_turns=args.turns,
        sim_honor_wan=args.honor_wan,
        logger=logger,
    )

    def _on_sig(_signum, _frame) -> None:
        logger.log("Exit", "收到退出信号，正在汇总并关闭只读探针…")
        probe.stop()

    signal.signal(signal.SIGINT, _on_sig)
    try:
        probe.run()
    finally:
        logger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
