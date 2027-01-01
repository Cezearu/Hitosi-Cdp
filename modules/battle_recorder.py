"""高难战斗全量录制模块（BattleRecorderModule）。

核心特性：
  1. 默认仅在命中目标高难（天元たる六色の理 / ダーク・ラプチャー・ゼロ）时激活全量录制，
     支持在 UI 中按需勾选目标或开启「不限 Boss（调试）」；
  2. 全天候零开销被动运行 DeckCache，自动沉淀武器盘、召唤石、主角职业与角色技能说明；
  3. 同一 raid_id 中途无论 F5 多少次均无缝续录到同一目录 raw_packets.jsonl；
  4. 「拿完数据后自动 F5」：严格在 normal_attack_result.json（或可选技能/召唤包）完成
     响应体拉取与磁盘 flush 之后才触发安全延迟刷新，WIN/LOSE/验证码/已认领事件绝不误刷；
  5. 战斗结束或手动点「重算战报」自动生成 battle_report.json + battle_summary.md，
     并支持编辑 strategy_notes.md 补充轴原理同步进战报。
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from core.battle_telemetry import (
    STRATEGY_NOTES_TEMPLATE,
    DeckCache,
    analyze_record_dir,
    clean_gbf_text,
    extract_battle_party_from_start,
    should_record_raid,
)
from core.tengen_advisor import TengenLiveAdvisor, backtest_record_dir, render_backtest_md
from core.battle_tracker import BattleTracker
from core.captcha import CaptchaGuard
from core.config import ConfigStore
from core.logger import LogBus
from core.navigator import Navigator
from core.network_bus import ApiJsonEvent, BattleActionEvent, NetworkBus
from core.session import GbfSession

__all__ = ["ActiveRecordingSession", "BattleRecorderModule"]

_BJ_TZ = timezone(timedelta(hours=8))
_REST_BATTLE_RE = re.compile(r"/rest/(?:raid|multiraid)/", re.I)
_STAMP_PATH_RE = re.compile(r"(?:/chat/(?:post_stamp|send|create|comment)|/rest/(?:raid|multiraid)/.*(?:stamp|chat))", re.I)
_START_RE = re.compile(r"/rest/(?:raid|multiraid)/start\.json", re.I)
_SAFE_FS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WS_INTERESTING = ("bossUpdate", "memberJoin", "uniqueGaugeUp", "battleFinish")


def _classify_rest_packet(path: str) -> str:
    p = str(path or "").lower()
    if _START_RE.search(p):
        return "start"
    if "normal_attack_result" in p:
        return "attack"
    if "ability_result" in p or "group_gauge_action_result" in p:
        return "ability"
    if "summon_result" in p:
        return "summon"
    if "fatal_chain_result" in p:
        return "fc"
    if "event_temporary_item_result" in p:
        return "event_temporary"
    if "temporary_item_result" in p:
        return "temporary"
    if "user_recovery" in p:
        return "recovery"
    if "guard_setting" in p:
        return "guard_setting"
    if "special_skill_setting" in p:
        return "special_skill_setting"
    if "get_select_if" in p:
        return "select_if"
    if "get_hiddenweapon" in p:
        return "hiddenweapon"
    if "assist" in p and ("multiraid" in p or "raid" in p):
        return "assist"
    if "retire" in p:
        return "retire"
    if _STAMP_PATH_RE.search(p):
        return "stamp"
    return ""


def _parse_req_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}


def _sanitize_dir_label(name: str) -> str:
    s = _SAFE_FS_RE.sub("_", str(name or "")).strip(" ._")
    return s[:36] or "raid"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone(_BJ_TZ).isoformat(timespec="seconds")


def _extract_ws_event(payload: str) -> dict[str, Any] | None:
    """从 GBF Socket.IO 文本帧（如 42["bossUpdate",{...}]）提取关键房间变更。"""
    if not payload or not any(k in payload for k in _WS_INTERESTING):
        return None
    brace_idx = payload.find("[")
    if brace_idx < 0:
        return None
    try:
        arr = json.loads(payload[brace_idx:])
    except ValueError:
        return None
    if not isinstance(arr, list) or len(arr) < 2:
        return None
    ev_name = str(arr[0] or "")
    body = arr[1]
    if not isinstance(body, dict):
        return None
    if "bossUpdate" in body and isinstance(body["bossUpdate"], dict):
        param = body["bossUpdate"].get("param") or {}
        return {"type": "bossUpdate", "hp": param.get("boss1_hp")}
    if ev_name == "bossUpdate":
        param = body.get("param") or body
        return {"type": "bossUpdate", "hp": param.get("boss1_hp")}
    if "memberJoin" in body and isinstance(body["memberJoin"], dict):
        mem = body["memberJoin"].get("member") or {}
        return {"type": "memberJoin", "nickname": mem.get("nickname", ""), "user_id": mem.get("user_id", "")}
    if ev_name == "memberJoin":
        mem = body.get("member") or body
        return {"type": "memberJoin", "nickname": mem.get("nickname", ""), "user_id": mem.get("user_id", "")}
    if "uniqueGaugeUp" in body or ev_name == "uniqueGaugeUp":
        ug = body.get("uniqueGaugeUp") if isinstance(body.get("uniqueGaugeUp"), dict) else body
        param = ug.get("param") or ug
        return {"type": "uniqueGaugeUp", "after_gauge": param.get("after_gauge")}
    if "battleFinish" in body or ev_name == "battleFinish":
        return {"type": "battleFinish"}
    return None


@dataclass
class ActiveRecordingSession:
    raid_id: str
    quest_id: str
    raid_kind: str
    boss_name: str
    chapter_name: str
    record_dir: Path
    started_at: str
    packet_count: int = 0
    turn: int = 1
    boss_hp_pct: float = 100.0
    omen_text: str = ""
    auto_reloads: int = 0
    finished: bool = False
    result: str = "in_progress"
    has_deck_snapshot: bool = False
    is_trial_multi: bool = False
    last_written_kind: str = ""
    last_written_at: float = field(default_factory=time.monotonic)
    advisor: TengenLiveAdvisor | None = None


class BattleRecorderModule:
    RELOAD_DEBOUNCE_S = 0.40
    MAX_ACTIVE_SESSIONS = 12

    def __init__(
        self,
        records_dir: str | Path,
        deck_cache_path: str | Path,
        session: GbfSession,
        network: NetworkBus,
        navigator: Navigator,
        config: ConfigStore,
        logger: LogBus,
        captcha: CaptchaGuard,
        tracker: BattleTracker,
        *,
        is_event_claimed: Callable[[BattleActionEvent], bool] | None = None,
    ) -> None:
        self.records_dir = Path(records_dir)
        self.deck_cache = DeckCache(deck_cache_path)
        self.session = session
        self.network = network
        self.navigator = navigator
        self.config = config
        self.log = logger
        self.captcha = captcha
        self.tracker = tracker
        self._is_event_claimed = is_event_claimed or (lambda ev: bool(getattr(ev, "claimed", False)))

        self._lock = threading.RLock()
        self._sessions: dict[str, ActiveRecordingSession] = {}
        self._current_raid_id: str = ""
        self._last_reload_at: float = 0.0
        self._backfilling: bool = False
        self._finalizing_dirs: set[str] = set()
        self._finalize_pending: dict[str, str] = {}
        self.state_version: int = 0
        self._advice_listeners: list[Callable[[str, str, dict[str, Any]], None]] = []

        self.network.subscribe_api_json(self._on_api_json)
        self.network.subscribe_battle_action(self._on_battle_action)
        self.network.subscribe_ws_frame(self._on_ws_frame)
        if hasattr(self.session, "add_hash_listener"):
            self.session.add_hash_listener(self._on_hash_changed)

    # ---------------- properties ----------------

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("br_enabled", False))

    @property
    def target_tengen(self) -> bool:
        return bool(self.config.get("br_target_tengen", True))

    @property
    def target_faa0(self) -> bool:
        return bool(self.config.get("br_target_faa0", True))

    @property
    def record_all_raids(self) -> bool:
        return bool(self.config.get("br_record_all_raids", False))

    @property
    def auto_reload_after_attack(self) -> bool:
        return bool(self.config.get("br_auto_reload_after_attack", True))

    @property
    def auto_reload_after_skill(self) -> bool:
        return bool(self.config.get("br_auto_reload_after_skill", False))

    @property
    def capture_ws(self) -> bool:
        return bool(self.config.get("br_capture_ws", True))

    def get_live_status(self) -> dict[str, Any]:
        with self._lock:
            sess = self._sessions.get(self._current_raid_id) if self._current_raid_id else None
            dc = self.deck_cache.summary_counts()
            return {
                "enabled": self.enabled,
                "recording": bool(sess and not sess.finished),
                "raid_id": sess.raid_id if sess else "",
                "raid_kind": sess.raid_kind if sess else "",
                "boss_name": sess.boss_name if sess else "",
                "turn": sess.turn if sess else 0,
                "boss_hp_pct": sess.boss_hp_pct if sess else 0.0,
                "omen_text": sess.omen_text if sess else "",
                "packet_count": sess.packet_count if sess else 0,
                "auto_reloads": sess.auto_reloads if sess else 0,
                "has_deck_snapshot": sess.has_deck_snapshot if sess else False,
                "is_trial_multi": sess.is_trial_multi if sess else False,
                "record_dir": str(sess.record_dir) if sess else "",
                "deck_cache": dc,
                "state_version": self.state_version,
                "deck_cache_version": self.deck_cache.version,
            }

    def is_recording_current_hash(self, cur_hash: str) -> bool:
        """判断当前页面是否处于激活中的高难录制战斗页。"""
        if not self.enabled:
            return False
        h = str(cur_hash or "")
        if "#raid" not in h or "#result" in h:
            return False
        with self._lock:
            sess = self._sessions.get(self._current_raid_id) if self._current_raid_id else None
            if sess is None or sess.finished:
                return False
            return not sess.raid_id or f"/{sess.raid_id}" in h

    def subscribe_advice_updated(self, fn: Callable[[str, str, dict[str, Any]], None]) -> None:
        """订阅实时优化器每次吃包更新后的回调：(raid_id, packet_kind, advice_snapshot)。"""
        with self._lock:
            if fn not in self._advice_listeners:
                self._advice_listeners.append(fn)

    def get_active_raid_id(self) -> str:
        with self._lock:
            return self._current_raid_id

    def get_live_advice(self) -> dict[str, Any] | None:
        """返回当前录制中天元战斗的实时打法优化器建议快照（无激活天元会话时返回 None）。"""
        with self._lock:
            sess = self._sessions.get(self._current_raid_id) if self._current_raid_id else None
            if sess is None or sess.advisor is None or not sess.advisor.initialized:
                return None
            return json.loads(json.dumps(sess.advisor.last_advice))

    def backtest_record(self, record_dir: str | Path) -> tuple[dict[str, Any], Path]:
        """对历史天元录像跑离线优化器回测，并落盘 advisor_backtest.md。"""
        rdir = Path(record_dir)
        bt = backtest_record_dir(rdir)
        md = render_backtest_md(bt)
        out_p = rdir / "advisor_backtest.md"
        tmp = rdir / "advisor_backtest.md.tmp"
        tmp.write_text(md, encoding="utf-8")
        os.replace(tmp, out_p)
        return bt, out_p

    # ---------------- session management ----------------

    def _open_or_resume_session(
        self,
        raid_id: str,
        quest_id: str,
        raid_kind: str,
        boss_name: str,
        chapter_name: str,
        start_raw: dict[str, Any],
    ) -> ActiveRecordingSession:
        prev_to_finalize: ActiveRecordingSession | None = None
        with self._lock:
            existing = self._sessions.get(raid_id)
            if existing is not None:
                # 若玩家只是临时切出又回到同一场未结束战斗，无缝恢复录制并清除撤退标记
                if existing.finished and existing.result == "retreat":
                    existing.finished = False
                    existing.result = "in_progress"
                    self._update_meta_json(existing.record_dir, {"forced_result": ""})
                    self.state_version += 1
                self._current_raid_id = raid_id
                return existing

            # 若上一场战斗尚未封口（如练习房中途撤退后直接开新房），先自动导出上一场战报
            if self._current_raid_id and self._current_raid_id != raid_id:
                old_sess = self._sessions.get(self._current_raid_id)
                if old_sess is not None and not old_sess.finished and old_sess.packet_count > 0:
                    old_sess.finished = True
                    old_sess.result = "retreat"
                    self._update_meta_json(old_sess.record_dir, {"forced_result": "retreat"})
                    prev_to_finalize = old_sess

            self.records_dir.mkdir(parents=True, exist_ok=True)
            ts_tag = datetime.now(timezone.utc).astimezone(_BJ_TZ).strftime("%Y%m%d_%H%M%S")
            label = _sanitize_dir_label(boss_name or chapter_name or raid_kind or "raid")
            rec_dir = self.records_dir / f"{ts_tag}_{raid_id}_{label}"
            rec_dir.mkdir(parents=True, exist_ok=True)

            # 创建默认轴原理模板
            notes_path = rec_dir / "strategy_notes.md"
            if not notes_path.exists():
                notes_path.write_text(STRATEGY_NOTES_TEMPLATE, encoding="utf-8")

            # 融合并固化进本瞬间的 DeckCache 快照（含武器盘、召唤、角色被动与圣遗物）
            battle_party = extract_battle_party_from_start(start_raw)
            npc_ids = {
                str(c.get("pid") or "")
                for c in battle_party.get("characters") or []
                if c.get("pid") and not c.get("is_leader")
            }
            cached_deck = self.deck_cache.resolve_deck_for_raid(raid_id, npc_ids)
            has_deck = bool(cached_deck and cached_deck.get("weapons"))
            if cached_deck is not None:
                (rec_dir / "deck_snapshot.json").write_text(
                    json.dumps(cached_deck, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            now_iso = _now_iso()
            is_trial = bool(start_raw.get("is_trial_multi"))
            meta = {
                "raid_id": raid_id,
                "quest_id": quest_id,
                "raid_kind": raid_kind,
                "boss_name": boss_name,
                "chapter_name": chapter_name,
                "started_at": now_iso,
                "has_deck_snapshot": has_deck,
                "is_trial_multi": is_trial,
            }
            (rec_dir / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            sess = ActiveRecordingSession(
                raid_id=raid_id,
                quest_id=quest_id,
                raid_kind=raid_kind,
                boss_name=boss_name,
                chapter_name=chapter_name,
                record_dir=rec_dir,
                started_at=now_iso,
                has_deck_snapshot=has_deck,
                is_trial_multi=is_trial,
                advisor=TengenLiveAdvisor() if raid_kind == "tengen" else None,
            )
            self._sessions[raid_id] = sess
            self._current_raid_id = raid_id
            while len(self._sessions) > self.MAX_ACTIVE_SESSIONS:
                oldest = next(iter(self._sessions))
                if oldest == raid_id:
                    break
                self._sessions.pop(oldest, None)
            self.state_version += 1

        if prev_to_finalize is not None:
            self._finalize_async(prev_to_finalize.record_dir, reason="AUTO_RETREAT")

        trial_note = " [练习房]" if is_trial else ""
        deck_note = "已关联武器盘/编成快照" if has_deck else "未命中武器盘缓存（将从战内提取角色技能与召唤说明）"
        self.log.info(
            "BattleRec",
            f"开始全量录制 [{raid_kind}]{trial_note} {boss_name or chapter_name} (raid={raid_id}) · {deck_note}",
        )
        return sess

    def _append_packet(self, sess: ActiveRecordingSession, record: dict[str, Any]) -> None:
        jsonl_path = sess.record_dir / "raw_packets.jsonl"
        updated_advice: dict[str, Any] | None = None
        pkt_kind = str(record.get("kind") or "")
        listeners: list[Callable[[str, str, dict[str, Any]], None]] = []
        with self._lock:
            sess.packet_count += 1
            record["seq"] = sess.packet_count
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            with jsonl_path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
            sess.last_written_kind = pkt_kind
            sess.last_written_at = time.monotonic()
            # 同步喂给本地实时打法优化器（纯内存毫秒计算，不阻塞抓包）
            if sess.advisor is not None and pkt_kind != "ws":
                try:
                    sess.advisor.allow_backup_at_40 = bool(self.config.get("tengen_auto_backup_40", False))
                    updated_advice = sess.advisor.feed_packet(
                        pkt_kind,
                        record.get("request") if isinstance(record.get("request"), dict) else None,
                        record.get("response") if isinstance(record.get("response"), dict) else None,
                        ts=str(record.get("ts") or ""),
                    )
                    if self._advice_listeners and isinstance(updated_advice, dict):
                        updated_advice = json.loads(json.dumps(updated_advice))
                        listeners = list(self._advice_listeners)
                except Exception:  # noqa: BLE001
                    pass
            self.state_version += 1

        if updated_advice is not None and listeners:
            for fn in listeners:
                try:
                    fn(sess.raid_id, pkt_kind, updated_advice)
                except Exception as exc:  # noqa: BLE001
                    self.log.error("BattleRec", f"优化器更新回调异常: {exc}")

    # ---------------- NetworkBus handlers ----------------

    def _on_api_json(self, ev: ApiJsonEvent) -> None:
        # 1. 全天候零开销被动缓存编成（武器盘/召唤/主角技能/角色详情/进本绑定）
        hit_cache = self.deck_cache.ingest_api(ev.path, ev.request_data, ev.response_data)
        if hit_cache:
            self.log.debug("BattleRec", f"DeckCache 捕获 {hit_cache} ({ev.path})")
            with self._lock:
                self.state_version += 1

        if not self.enabled:
            return

        path = ev.path or ""
        if not (_REST_BATTLE_RE.search(path) or _STAMP_PATH_RE.search(path)):
            return

        kind = _classify_rest_packet(path)
        if not kind:
            return

        req = _parse_req_json(ev.request_data)
        res = ev.response_data if isinstance(ev.response_data, dict) else {}

        if kind == "start":
            raid_id = str(res.get("raid_id") or "").strip()
            if not raid_id:
                return
            quest_id = str(res.get("quest_id") or "").strip()
            boss_params = (res.get("boss") or {}).get("param") if isinstance(res.get("boss"), dict) else None
            b0 = boss_params[0] if isinstance(boss_params, list) and boss_params and isinstance(boss_params[0], dict) else {}
            boss_name = clean_gbf_text(
                b0.get("monster")
                or (b0.get("name").get("ja") if isinstance(b0.get("name"), dict) else "")
            )
            chapter_name = self.tracker.resolve_chapter_name(raid_id, quest_id)

            matched, raid_kind = should_record_raid(
                quest_id,
                boss_name,
                chapter_name,
                target_tengen=self.target_tengen,
                target_faa0=self.target_faa0,
                record_all=self.record_all_raids,
            )
            if not matched:
                return

            sess = self._open_or_resume_session(raid_id, quest_id, raid_kind, boss_name, chapter_name, res)
            # 更新实时展示态
            hp = int(float(b0.get("hp") or 0))
            hpmax = max(1, int(float(b0.get("hpmax") or 1)))
            ssi = (res.get("status") or {}).get("special_skill_indicate") or res.get("special_skill_indicate")
            omen_txt = ""
            if isinstance(ssi, list) and ssi and isinstance(ssi[0], dict):
                rt = ssi[0].get("interrupt_display_text")
                if isinstance(rt, list):
                    omen_txt = " | ".join(str(x).strip() for x in rt if str(x).strip())
            with self._lock:
                sess.turn = int(float(res.get("turn") or sess.turn or 1))
                sess.boss_hp_pct = round(hp / hpmax * 100.0, 2)
                sess.omen_text = omen_txt

            self._append_packet(
                sess,
                {
                    "ts": _now_iso(),
                    "raid_id": raid_id,
                    "kind": "start",
                    "path": path,
                    "request": req,
                    "response": res,
                },
            )
            return

        # 非 start 包：仅写入已处于录制态的 raid_id
        raid_id = str(req.get("raid_id") or res.get("raid_id") or self._current_raid_id or "").strip()
        with self._lock:
            sess = self._sessions.get(raid_id)
        if sess is None or sess.finished:
            return

        # 更新最新回合/予兆状态用于面板展示
        status = res.get("status") if isinstance(res.get("status"), dict) else {}
        with self._lock:
            if status.get("turn") is not None:
                try:
                    sess.turn = int(status["turn"])
                except (TypeError, ValueError):
                    pass
            ssi = status.get("special_skill_indicate")
            if isinstance(ssi, list) and ssi and isinstance(ssi[0], dict):
                rt = ssi[0].get("interrupt_display_text")
                if isinstance(rt, list):
                    sess.omen_text = " | ".join(str(x).strip() for x in rt if str(x).strip())
            elif kind == "attack":
                sess.omen_text = ""

        self._append_packet(
            sess,
            {
                "ts": _now_iso(),
                "raid_id": raid_id,
                "kind": kind,
                "path": path,
                "request": req,
                "response": res,
            },
        )
        # 收到撤退包（retire）：立即封口并后台自动重算完整战报，无需人工再点重算
        if kind == "retire":
            with self._lock:
                sess.finished = True
                sess.result = "retreat"
                self._update_meta_json(sess.record_dir, {"forced_result": "retreat"})
                self.state_version += 1
            self._finalize_async(sess.record_dir, reason="RETREAT")

    def _on_hash_changed(self, _old_hash: str, new_hash: str) -> None:
        """监听浏览器离开当前高难战斗页（如中途撤退回大厅/换本/结算页），自动后台封口重算战报。"""
        if not self.enabled:
            return
        nh = str(new_hash or "")
        to_finalize: tuple[Path, str] | None = None
        with self._lock:
            sess = self._sessions.get(self._current_raid_id) if self._current_raid_id else None
            if sess is None or sess.finished or sess.packet_count <= 0:
                return
            in_same_raid = (
                "#raid" in nh
                and "#result" not in nh
                and (not sess.raid_id or f"/{sess.raid_id}" in nh)
            )
            if in_same_raid:
                return
            if "#result" in nh:
                sess.finished = True
                to_finalize = (sess.record_dir, "RESULT_PAGE")
            else:
                # 离开战斗页（撤退/回大厅/进新本）：立即后台出报告；若稍后重进同 raid_id 会无缝续录
                sess.finished = True
                sess.result = "retreat"
                self._update_meta_json(sess.record_dir, {"forced_result": "retreat"})
                to_finalize = (sess.record_dir, "LEAVE_RAID")
            self.state_version += 1

        if to_finalize is not None:
            rdir, reason = to_finalize
            self._finalize_async(rdir, reason=reason)

    def _on_ws_frame(self, payload: str) -> None:
        if not self.enabled or not self.capture_ws:
            return
        with self._lock:
            sess = self._sessions.get(self._current_raid_id) if self._current_raid_id else None
        if sess is None or sess.finished:
            return
        ws_ev = _extract_ws_event(payload)
        if ws_ev is None:
            return
        self._append_packet(
            sess,
            {
                "ts": _now_iso(),
                "raid_id": sess.raid_id,
                "kind": "ws",
                "path": "ws",
                "ws_event": ws_ev,
            },
        )

    def _on_battle_action(self, ev: BattleActionEvent) -> None:
        if not self.enabled:
            return
        raid_id = str(ev.raid_id or self._current_raid_id or "").strip()
        with self._lock:
            sess = self._sessions.get(raid_id)
        if sess is None or sess.finished:
            return

        # 1. 战斗结束（WIN / LOSE）：绝不误刷，异步封口生成完整 JSON + Markdown 战报
        if ev.has_win or ev.has_lose:
            with self._lock:
                sess.finished = True
                sess.result = "win" if ev.has_win else "lose"
                self.state_version += 1
            self._finalize_async(sess.record_dir, reason=sess.result.upper())
            return

        # 2. 拿完具体数据并写盘后自动 F5
        want_reload = (
            (ev.kind == "attack" and self.auto_reload_after_attack)
            or (ev.kind in ("ability", "summon", "fc") and self.auto_reload_after_skill)
        )
        if not want_reload:
            return

        if self.captcha.is_active:
            return
        if self._is_event_claimed(ev):
            return

        cur_hash = self.session.current_hash or ""
        if "#raid" not in cur_hash or "#result" in cur_hash:
            return
        if raid_id and f"/{raid_id}" not in cur_hash:
            return

        now = time.monotonic()
        with self._lock:
            if (now - self._last_reload_at) < self.RELOAD_DEBOUNCE_S:
                return
            self._last_reload_at = now
            sess.auto_reloads += 1
            self.state_version += 1

        ev.claimed = True
        d_min = int(self.config.get("br_reload_delay_min", 80))
        d_max = max(d_min, int(self.config.get("br_reload_delay_max", 180)))
        delay_ms = random.randint(max(0, d_min), max(0, d_max))
        self.log.info(
            "BattleRec",
            f"已完整落盘 {ev.kind} 数据(累计 {sess.packet_count} 包) → {delay_ms}ms 后自动 F5",
        )
        self.navigator.reload(
            expected_hash=cur_hash,
            delay_ms=delay_ms,
            reason=f"高难录制收包后自动刷新:{ev.kind}",
        )

    # ---------------- finalization, export & history ----------------

    @staticmethod
    def _update_meta_json(record_dir: Path, patch: dict[str, Any]) -> None:
        meta_path = record_dir / "meta.json"
        data: dict[str, Any] = {}
        if meta_path.exists():
            try:
                obj = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    data = obj
            except Exception:  # noqa: BLE001
                data = {}
        for k, v in patch.items():
            if v == "" and k in ("forced_result", "label"):
                data.pop(k, None)
            else:
                data[k] = v
        try:
            tmp = record_dir / "meta.json.tmp"
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, meta_path)
        except Exception:  # noqa: BLE001
            pass

    def _finalize_async(self, record_dir: Path, *, reason: str = "") -> None:
        key = str(record_dir)
        with self._lock:
            if key in self._finalizing_dirs:
                # 同一目录正在生成战报时（如连续 F5 触发 LEAVE_RAID），合并为一次尾随重算防并发争用
                self._finalize_pending[key] = reason
                return
            self._finalizing_dirs.add(key)

        def _worker() -> None:
            cur_reason = reason
            try:
                while True:
                    try:
                        report = analyze_record_dir(record_dir, deck_cache=self.deck_cache)
                        meta = report.get("meta") or {}
                        if meta.get("raid_kind") == "tengen":
                            try:
                                self.backtest_record(record_dir)
                            except Exception:  # noqa: BLE001
                                pass
                        self.log.info(
                            "BattleRec",
                            f"战报已自动生成({cur_reason})：{meta.get('opening_pair') or meta.get('boss_name', '')} · "
                            f"{meta.get('total_turns', 0)}回合 · 结果={meta.get('result', '')} → {record_dir.name}",
                        )
                        with self._lock:
                            self.state_version += 1
                    except Exception as exc:  # noqa: BLE001
                        self.log.error("BattleRec", f"生成战报失败 ({record_dir.name}): {exc}")

                    with self._lock:
                        next_reason = self._finalize_pending.pop(key, None)
                        if next_reason is None:
                            self._finalizing_dirs.discard(key)
                            return
                        cur_reason = next_reason
            finally:
                with self._lock:
                    self._finalizing_dirs.discard(key)

        threading.Thread(target=_worker, name="battle-rec-export", daemon=True).start()

    def _schedule_auto_backfill(self, stale_dirs: list[Path]) -> None:
        if not stale_dirs:
            return
        with self._lock:
            if self._backfilling:
                return
            self._backfilling = True

        def _worker() -> None:
            try:
                updated = 0
                for d in stale_dirs[:8]:
                    try:
                        rep = analyze_record_dir(d, deck_cache=self.deck_cache)
                        if (rep.get("meta") or {}).get("raid_kind") == "tengen" and not (d / "advisor_backtest.md").exists():
                            try:
                                self.backtest_record(d)
                            except Exception:  # noqa: BLE001
                                pass
                        updated += 1
                    except Exception:  # noqa: BLE001
                        pass
                if updated > 0:
                    with self._lock:
                        self.state_version += 1
            finally:
                with self._lock:
                    self._backfilling = False

        threading.Thread(target=_worker, name="battle-rec-backfill", daemon=True).start()

    def set_record_label(self, record_dir: str | Path, label: str) -> None:
        """为历史战报设置或清除自定义短标签（写入 meta.json）。"""
        rdir = Path(record_dir)
        if not rdir.exists():
            return
        self._update_meta_json(rdir, {"label": str(label or "").strip()[:32]})
        with self._lock:
            self.state_version += 1

    def delete_record(self, record_dir: str | Path) -> bool:
        """安全删除指定战报目录（严格限定在 records_dir 内部）。"""
        try:
            rdir = Path(record_dir).resolve()
            root = self.records_dir.resolve()
        except OSError:
            return False
        if rdir.parent != root or not rdir.is_dir():
            return False
        with self._lock:
            for rid, s in list(self._sessions.items()):
                try:
                    if s.record_dir.resolve() == rdir:
                        self._sessions.pop(rid, None)
                        if self._current_raid_id == rid:
                            self._current_raid_id = ""
                except OSError:
                    pass
        try:
            shutil.rmtree(rdir)
        except OSError as exc:
            self.log.error("BattleRec", f"删除战报失败 ({rdir.name}): {exc}")
            return False
        with self._lock:
            self.state_version += 1
        return True

    def finalize_active(self, raid_id: str | None = None) -> dict[str, Any] | None:
        """同步导出当前（或指定）录制中战斗的完整 JSON + Markdown 战报。"""
        with self._lock:
            rid = str(raid_id or self._current_raid_id or "").strip()
            sess = self._sessions.get(rid)
        if sess is None:
            return None
        report = analyze_record_dir(sess.record_dir, deck_cache=self.deck_cache)
        with self._lock:
            self.state_version += 1
        return report

    def reanalyze(self, record_dir: str | Path) -> dict[str, Any]:
        """从 raw_packets.jsonl + deck_snapshot.json + strategy_notes.md 离线重算战报。"""
        report = analyze_record_dir(record_dir, deck_cache=self.deck_cache)
        with self._lock:
            self.state_version += 1
        return report

    def read_notes(self, record_dir: str | Path) -> str:
        p = Path(record_dir) / "strategy_notes.md"
        if not p.exists():
            return STRATEGY_NOTES_TEMPLATE
        return p.read_text(encoding="utf-8", errors="replace")

    def save_notes_and_reanalyze(self, record_dir: str | Path, text: str) -> dict[str, Any]:
        rdir = Path(record_dir)
        rdir.mkdir(parents=True, exist_ok=True)
        tmp = rdir / "strategy_notes.md.tmp"
        tmp.write_text(str(text or ""), encoding="utf-8")
        os.replace(tmp, rdir / "strategy_notes.md")
        return self.reanalyze(rdir)

    def list_records(self, limit: int = 50, *, auto_backfill: bool = True) -> list[dict[str, Any]]:
        if not self.records_dir.exists():
            return []
        dirs = sorted(
            [d for d in self.records_dir.iterdir() if d.is_dir() and (d / "raw_packets.jsonl").exists()],
            key=lambda p: p.name,
            reverse=True,
        )[: max(1, int(limit))]

        with self._lock:
            active_dirs = {
                str(s.record_dir)
                for s in self._sessions.values()
                if not s.finished
            }

        stale_dirs: list[Path] = []
        out: list[dict[str, Any]] = []
        for d in dirs:
            raw_path = d / "raw_packets.jsonl"
            rep_path = d / "battle_report.json"
            meta_path = d / "meta.json"
            is_active = str(d) in active_dirs

            custom_label = ""
            forced_result = ""
            meta_hint: dict[str, Any] = {}
            if meta_path.exists():
                try:
                    mh = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(mh, dict):
                        meta_hint = mh
                        custom_label = str(mh.get("label") or "").strip()
                        forced_result = str(mh.get("forced_result") or "").strip()
                except Exception:  # noqa: BLE001
                    pass

            needs_reanalyze = False
            if not is_active:
                if not rep_path.exists():
                    needs_reanalyze = True
                else:
                    try:
                        if raw_path.stat().st_mtime > rep_path.stat().st_mtime + 2.0:
                            needs_reanalyze = True
                    except OSError:
                        pass
            if needs_reanalyze:
                stale_dirs.append(d)

            item: dict[str, Any] = {
                "dir": str(d),
                "folder": d.name,
                "raid_id": str(meta_hint.get("raid_id") or ""),
                "raid_kind": str(meta_hint.get("raid_kind") or "other"),
                "boss_name": str(meta_hint.get("boss_name") or d.name),
                "started_at": str(meta_hint.get("started_at") or ""),
                "total_turns": 0,
                "packet_count": 0,
                "result": "recording" if is_active else (forced_result or "raw_only"),
                "has_weapon_grid": (d / "deck_snapshot.json").exists(),
                "is_trial_multi": bool(meta_hint.get("is_trial_multi")),
                "has_report": rep_path.exists(),
                "has_summary_md": (d / "battle_summary.md").exists(),
                "has_backtest": (d / "advisor_backtest.md").exists(),
                "opening_pair": "",
                "route": "",
                "final_hp_pct": 100.0,
                "crucible_at_40": None,
                "final_stage_tag": "",
                "total_damage": 0,
                "label": custom_label,
                "is_active": is_active,
            }
            if rep_path.exists():
                try:
                    rep = json.loads(rep_path.read_text(encoding="utf-8"))
                    m = rep.get("meta") or {}
                    dk = rep.get("deck") or {}
                    res_val = "recording" if is_active else str(m.get("result") or forced_result or "in_progress")
                    if res_val == "in_progress" and forced_result:
                        res_val = forced_result
                    tot_dmg = sum(int(v or 0) for v in (m.get("total_damage_by_bucket") or {}).values())

                    # 兼容旧版 battle_report.json：若 meta 缺少战局指纹，轻量从 turns 兜底提取
                    op_pair = str(m.get("opening_pair") or "")
                    route = str(m.get("route") or "")
                    f_hp = m.get("final_hp_pct")
                    c40 = m.get("crucible_at_40")
                    stage_tag = str(m.get("final_stage_tag") or "")
                    if (not op_pair or f_hp is None) and rep.get("turns"):
                        turns = rep.get("turns") or []
                        sp: list[str] = []
                        last_c = last_h = last_p = 0
                        for t in turns:
                            pre = t.get("pre_state") or {}
                            post = t.get("post_state") or {}
                            ts = pre.get("tengen_state") or {}
                            pr = str(ts.get("pair") or "")
                            if pr in ("火风", "水土", "光暗") and pr not in sp:
                                sp.append(pr)
                            hp_pre = float(pre.get("boss_hp_pct", 100.0))
                            hp_post = float(post.get("boss_hp_pct", hp_pre)) if post.get("boss_hp_pct") is not None else hp_pre
                            f_hp = round(hp_post, 1)
                            last_c = int(ts.get("crucible_lv") or 0)
                            last_h = int(ts.get("halo_lv") or 0)
                            last_p = len(ts.get("pearls") or [])
                            if hp_pre <= 40.0 and c40 is None:
                                c40 = last_c
                        if not op_pair and sp:
                            op_pair = sp[0]
                        if not route and sp:
                            route = "→".join(sp)
                        if not stage_tag:
                            bits = []
                            if last_h > 0:
                                bits.append(f"轮{last_h}")
                            elif c40 is not None:
                                bits.append(f"坩{c40}")
                            elif last_c > 0:
                                bits.append(f"坩{last_c}")
                            if last_p > 0:
                                bits.append(f"玉{last_p}")
                            stage_tag = "·".join(bits)

                    if not op_pair and str(m.get("raid_kind") or "") == "tengen":
                        bn = str(m.get("boss_name") or "")
                        if "朱" in bn or "翠" in bn:
                            op_pair = "火风"
                        elif "碧" in bn or "金" in bn:
                            op_pair = "水土"
                        elif "白" in bn or "黒" in bn:
                            op_pair = "光暗"
                    if not route and op_pair:
                        route = op_pair

                    item.update({
                        "raid_id": str(m.get("raid_id") or item["raid_id"]),
                        "raid_kind": str(m.get("raid_kind") or item["raid_kind"]),
                        "boss_name": str(m.get("boss_name") or d.name),
                        "started_at": str(m.get("started_at") or item["started_at"]),
                        "total_turns": int(m.get("total_turns") or 0),
                        "packet_count": int(m.get("packet_count") or 0),
                        "result": res_val,
                        "has_weapon_grid": bool(dk.get("has_weapon_grid")),
                        "is_trial_multi": bool(m.get("is_trial_multi")),
                        "opening_pair": op_pair,
                        "route": route,
                        "final_hp_pct": float(f_hp) if f_hp is not None else 100.0,
                        "crucible_at_40": c40,
                        "final_stage_tag": stage_tag,
                        "total_damage": tot_dmg,
                    })
                except Exception:  # noqa: BLE001
                    pass
            elif item["raid_kind"] == "tengen":
                bn = item["boss_name"]
                if "朱" in bn or "翠" in bn:
                    item["opening_pair"] = "火风"
                elif "碧" in bn or "金" in bn:
                    item["opening_pair"] = "水土"
                elif "白" in bn or "黒" in bn:
                    item["opening_pair"] = "光暗"
                item["route"] = item["opening_pair"]
            out.append(item)

        if auto_backfill and stale_dirs:
            self._schedule_auto_backfill(stale_dirs)
        return out

    def stop(self) -> None:
        """退出程序前将尚未封口的录制会话落盘导出，确保不丢数据。"""
        with self._lock:
            pending = [s for s in self._sessions.values() if not s.finished and s.packet_count > 0]
        for s in pending:
            try:
                analyze_record_dir(s.record_dir, deck_cache=self.deck_cache)
            except Exception:  # noqa: BLE001
                pass
