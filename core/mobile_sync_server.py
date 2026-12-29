"""手机端 SkyLeap 高难录像公网/局域网 HTTPS 同步接收服务。

沿用工作区 VideoDL 的公网外网交互范式：
  - 纯 Python 标准库 ThreadingHTTPServer + ssl.SSLContext
  - 复用工作区 certs/fullchain.pem 与 certs/privkey.pem（CN=cezearu.top）
  - 支持 Authorization: Bearer <token> / X-Hitosi-Token / HTTP Basic 鉴权 + 防爆破限流
  - 接收 SkyLeap 嵌入式 CDP 模块上传的高难战斗包（支持 gzip 压缩），按 raid_id 幂等合并落盘，
    自动融入 DeckCache、生成 battle_report.json / battle_summary.md / advisor_backtest.md。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import ssl
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from core.tengen_advisor import backtest_record_dir, render_backtest_md

__all__ = [
    "MobileSyncServer",
    "ingest_mobile_upload",
    "resolve_default_tls_paths",
    "load_fallback_workspace_auth",
]

_BJ_TZ = timezone(timedelta(hours=8))
_SAFE_FS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_SAFE_RAID_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_MAX_BODY_BYTES = 32 * 1024 * 1024  # 32 MB


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone(_BJ_TZ).isoformat(timespec="seconds")


def _sanitize_dir_label(name: str) -> str:
    s = _SAFE_FS_RE.sub("_", str(name or "")).strip(" ._")
    return s[:36] or "raid"


def _workspace_root_candidates(base_dir: Path | None = None) -> list[Path]:
    here = Path(__file__).resolve()
    cands: list[Path] = []
    if base_dir is not None:
        cands.append(Path(base_dir))
    # app/hitosi_cdp/core/mobile_sync_server.py -> hitosi_cdp, app, workspace_root
    cands.extend([here.parents[1], here.parents[2], here.parents[3]])
    return cands


def resolve_default_tls_paths(base_dir: Path | None = None) -> tuple[str, str]:
    """自动定位工作区 certs/fullchain.pem 与 certs/privkey.pem。"""
    for root in _workspace_root_candidates(base_dir):
        cert = root / "certs" / "fullchain.pem"
        key = root / "certs" / "privkey.pem"
        if cert.is_file() and key.is_file():
            return str(cert), str(key)
    return "", ""


def load_fallback_workspace_auth(base_dir: Path | None = None) -> tuple[str, str]:
    """从工作区 config.toml 读取与 VideoDL 一致的 [auth] 账号密码作为兜底鉴权凭据。"""
    for root in _workspace_root_candidates(base_dir):
        for rel in ("config.toml", "deploy/VideoDL/config.toml", "app/VideoDL/config.toml"):
            p = root / rel
            if not p.is_file():
                continue
            try:
                data = tomllib.loads(p.read_text(encoding="utf-8-sig"))
                auth = data.get("auth") if isinstance(data, dict) else None
                if isinstance(auth, dict):
                    u = str(auth.get("username") or "").strip()
                    pw = str(auth.get("password") or "").strip()
                    if u or pw:
                        return u, pw
            except Exception:  # noqa: BLE001
                continue
    return "", ""


def _find_existing_raid_dir(records_dir: Path, raid_id: str) -> Path | None:
    if not records_dir.exists():
        return None
    needle = f"_{raid_id}_"
    matches = sorted(
        [
            d for d in records_dir.iterdir()
            if d.is_dir() and (needle in d.name or d.name.endswith(f"_{raid_id}"))
        ],
        key=lambda p: p.name,
        reverse=True,
    )
    return matches[0] if matches else None


def _packet_fingerprint(rec: dict[str, Any]) -> str:
    """生成稳定去重指纹，防止断网重传导致 raw_packets.jsonl 出现重复行。"""
    kind = str(rec.get("kind") or "")
    path = str(rec.get("path") or "")
    ts = str(rec.get("ts") or "")
    seq = rec.get("seq")
    req = rec.get("request")
    res = rec.get("response")
    ws_ev = rec.get("ws_event")
    payload = json.dumps(
        {"seq": seq, "ts": ts, "kind": kind, "path": path, "req": req, "ws": ws_ev,
         "res_turn": (res.get("status") or {}).get("turn") if isinstance(res, dict) and isinstance(res.get("status"), dict) else (res.get("turn") if isinstance(res, dict) else None),
         "res_len": len(json.dumps(res, ensure_ascii=False, separators=(",", ":"))) if isinstance(res, dict) else 0},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()


def ingest_mobile_upload(
    records_dir: Path,
    deck_cache: DeckCache,
    payload: dict[str, Any],
    *,
    lock: threading.RLock | None = None,
) -> dict[str, Any]:
    """将手机端上传的战斗数据包幂等合并写入 battle_records 并生成完整战报/回测。"""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    # 1. 先消费随包附带的 DeckCache API（武器盘 / 召唤 / 角色被动）
    deck_hits = 0
    for item in payload.get("deck_apis") or []:
        if not isinstance(item, dict):
            continue
        p = str(item.get("path") or "")
        req_raw = item.get("request")
        if isinstance(req_raw, dict):
            req_str = json.dumps(req_raw, ensure_ascii=False)
        else:
            req_str = str(req_raw) if req_raw is not None else None
        res_obj = item.get("response")
        if p and isinstance(res_obj, dict):
            if deck_cache.ingest_api(p, req_str, res_obj):
                deck_hits += 1

    # 2. 解析数据包列表（兼容 packets 数组与 raw_packets_jsonl 字符串）
    packets: list[dict[str, Any]] = []
    if isinstance(payload.get("packets"), list):
        for pkt in payload["packets"]:
            if isinstance(pkt, dict):
                packets.append(dict(pkt))
    raw_jsonl = payload.get("raw_packets_jsonl")
    if isinstance(raw_jsonl, str) and raw_jsonl.strip():
        for line in raw_jsonl.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    packets.append(obj)
            except ValueError:
                continue

    if not packets:
        raise ValueError("no valid battle packets in upload")

    # 3. 从首包 / payload 提取元数据
    start_pkt = next((p for p in packets if p.get("kind") == "start" and isinstance(p.get("response"), dict)), None)
    start_res = start_pkt.get("response") if start_pkt else {}
    raid_id = str(payload.get("raid_id") or (start_res.get("raid_id") if isinstance(start_res, dict) else "") or packets[0].get("raid_id") or "").strip()
    if not raid_id or not _SAFE_RAID_ID_RE.match(raid_id):
        raise ValueError(f"invalid raid_id: {raid_id!r}")

    quest_id = str(payload.get("quest_id") or (start_res.get("quest_id") if isinstance(start_res, dict) else "") or "").strip()
    boss_name = clean_gbf_text(payload.get("boss_name") or "")
    if not boss_name and isinstance(start_res, dict):
        bp = (start_res.get("boss") or {}).get("param") if isinstance(start_res.get("boss"), dict) else None
        if isinstance(bp, list) and bp and isinstance(bp[0], dict):
            b0 = bp[0]
            boss_name = clean_gbf_text(
                b0.get("monster") or (b0.get("name").get("ja") if isinstance(b0.get("name"), dict) else "")
            )
    chapter_name = clean_gbf_text(payload.get("chapter_name") or "")
    raid_kind = str(payload.get("raid_kind") or "").strip()
    if not raid_kind:
        _, raid_kind = should_record_raid(
            quest_id, boss_name, chapter_name,
            target_tengen=True, target_faa0=True, record_all=True,
        )

    started_at = str(payload.get("started_at") or packets[0].get("ts") or _now_iso())
    forced_result = str(payload.get("forced_result") or "").strip()
    source = str(payload.get("source") or "skyleap").strip() or "skyleap"
    label = str(payload.get("label") or "SkyLeap").strip()[:32]

    guard = lock if lock is not None else threading.RLock()
    with guard:
        records_dir.mkdir(parents=True, exist_ok=True)
        rec_dir = _find_existing_raid_dir(records_dir, raid_id)
        created_new = False
        if rec_dir is None:
            try:
                dt = datetime.fromisoformat(started_at.replace("Z", "+00:00")).astimezone(_BJ_TZ)
                ts_tag = dt.strftime("%Y%m%d_%H%M%S")
            except Exception:  # noqa: BLE001
                ts_tag = datetime.now(timezone.utc).astimezone(_BJ_TZ).strftime("%Y%m%d_%H%M%S")
            dir_label = _sanitize_dir_label(boss_name or chapter_name or raid_kind or "raid")
            rec_dir = records_dir / f"{ts_tag}_{raid_id}_{dir_label}"
            rec_dir.mkdir(parents=True, exist_ok=True)
            created_new = True

        notes_path = rec_dir / "strategy_notes.md"
        if not notes_path.exists():
            notes_path.write_text(STRATEGY_NOTES_TEMPLATE, encoding="utf-8")

        # 融合武器盘/召唤快照（若尚无快照）
        deck_snap_path = rec_dir / "deck_snapshot.json"
        has_deck = deck_snap_path.exists()
        if not has_deck and isinstance(start_res, dict) and start_res:
            battle_party = extract_battle_party_from_start(start_res)
            npc_ids = {
                str(c.get("pid") or "")
                for c in battle_party.get("characters") or []
                if c.get("pid") and not c.get("is_leader")
            }
            cached_deck = deck_cache.resolve_deck_for_raid(raid_id, npc_ids)
            if cached_deck is not None:
                deck_snap_path.write_text(
                    json.dumps(cached_deck, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                has_deck = bool(cached_deck.get("weapons"))

        # 读取已有 raw_packets.jsonl 指纹以幂等去重
        jsonl_path = rec_dir / "raw_packets.jsonl"
        existing_fps: set[str] = set()
        existing_count = 0
        if jsonl_path.exists():
            for line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s:
                    continue
                existing_count += 1
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        existing_fps.add(_packet_fingerprint(obj))
                except ValueError:
                    pass

        added = 0
        seq_cursor = existing_count
        with jsonl_path.open("a", encoding="utf-8") as f:
            for pkt in packets:
                pkt.setdefault("raid_id", raid_id)
                pkt.setdefault("ts", _now_iso())
                fp = _packet_fingerprint(pkt)
                if fp in existing_fps:
                    continue
                existing_fps.add(fp)
                seq_cursor += 1
                if not pkt.get("seq"):
                    pkt["seq"] = seq_cursor
                f.write(json.dumps(pkt, ensure_ascii=False, separators=(",", ":")) + "\n")
                added += 1
            f.flush()

        # 更新 meta.json
        meta_path = rec_dir / "meta.json"
        meta: dict[str, Any] = {}
        if meta_path.exists():
            try:
                old = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(old, dict):
                    meta = old
            except Exception:  # noqa: BLE001
                meta = {}
        meta.update({
            "raid_id": raid_id,
            "quest_id": quest_id or meta.get("quest_id", ""),
            "raid_kind": raid_kind or meta.get("raid_kind", "other"),
            "boss_name": boss_name or meta.get("boss_name", ""),
            "chapter_name": chapter_name or meta.get("chapter_name", ""),
            "started_at": meta.get("started_at") or started_at,
            "has_deck_snapshot": bool(has_deck or meta.get("has_deck_snapshot")),
            "is_trial_multi": bool(start_res.get("is_trial_multi")) if isinstance(start_res, dict) and "is_trial_multi" in start_res else bool(meta.get("is_trial_multi")),
            "source": source,
            "synced_at": _now_iso(),
        })
        if label and not meta.get("label"):
            meta["label"] = label
        if forced_result:
            meta["forced_result"] = forced_result
        tmp_meta = rec_dir / "meta.json.tmp"
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_meta, meta_path)

    # 4. 离线重算完整战报 + 天元回测
    report = analyze_record_dir(rec_dir, deck_cache=deck_cache)
    rep_meta = report.get("meta") or {}
    has_backtest = False
    if rep_meta.get("raid_kind") == "tengen":
        try:
            bt = backtest_record_dir(rec_dir)
            md = render_backtest_md(bt)
            tmp_bt = rec_dir / "advisor_backtest.md.tmp"
            tmp_bt.write_text(md, encoding="utf-8")
            os.replace(tmp_bt, rec_dir / "advisor_backtest.md")
            has_backtest = True
        except Exception:  # noqa: BLE001
            pass

    return {
        "ok": True,
        "created_new": created_new,
        "raid_id": raid_id,
        "raid_kind": str(rep_meta.get("raid_kind") or raid_kind),
        "boss_name": str(rep_meta.get("boss_name") or boss_name),
        "folder": rec_dir.name,
        "packets_added": added,
        "total_packets": existing_count + added,
        "deck_hits": deck_hits,
        "total_turns": int(rep_meta.get("total_turns") or 0),
        "result": str(rep_meta.get("result") or forced_result or "in_progress"),
        "has_backtest": has_backtest,
    }


class MobileSyncServer:
    """后台 HTTPS/HTTP 接收服务器，供手机端 SkyLeap（公网或局域网）上传高难录像。"""

    def __init__(
        self,
        records_dir: str | Path,
        deck_cache: DeckCache,
        *,
        bind: str = "0.0.0.0",
        port: int = 8098,
        tls_cert: str = "",
        tls_key: str = "",
        token: str = "",
        basic_user: str = "",
        basic_pass: str = "",
        on_ingested: Callable[[dict[str, Any]], None] | None = None,
        log_fn: Callable[[str, str], None] | None = None,
    ) -> None:
        self.records_dir = Path(records_dir)
        self.deck_cache = deck_cache
        self.bind = str(bind or "0.0.0.0")
        self.port = int(port)
        self.tls_cert = str(tls_cert or "")
        self.tls_key = str(tls_key or "")
        self.token = str(token or "")
        self.basic_user = str(basic_user or "")
        self.basic_pass = str(basic_pass or "")
        self._on_ingested = on_ingested
        self._log_fn = log_fn or (lambda level, msg: None)

        self._ingest_lock = threading.RLock()
        self._fail_lock = threading.Lock()
        self._auth_fails: dict[str, list[float]] = {}
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.scheme: str = "http"
        self.actual_port: int = self.port
        self.running: bool = False

    def _verify_auth(self, headers: Any, client_ip: str) -> tuple[bool, int, str]:
        now = time.time()
        with self._fail_lock:
            fails = self._auth_fails.setdefault(client_ip, [])
            fails[:] = [t for t in fails if t > now - 900.0]
            if len(fails) >= 10:
                return False, 429, "too_many_auth_failures"

        # 若未配置任何密钥且没有兜底密码，拒绝外网裸奔（仅允许本机环回）
        has_secret = bool(self.token or self.basic_pass)
        if not has_secret:
            if client_ip in ("127.0.0.1", "::1"):
                return True, 200, ""
            return False, 403, "server_auth_not_configured"

        # 1. X-Hitosi-Token 或 Authorization: Bearer <token>
        tok = str(headers.get("X-Hitosi-Token") or "").strip()
        auth_hdr = str(headers.get("Authorization") or "").strip()
        if not tok and auth_hdr.lower().startswith("bearer "):
            tok = auth_hdr[7:].strip()

        if tok:
            if self.token and hmac.compare_digest(tok, self.token):
                return True, 200, ""
            if self.basic_pass and hmac.compare_digest(tok, self.basic_pass):
                return True, 200, ""

        # 2. HTTP Basic（兼容与 VideoDL 相同的用户名密码）
        if auth_hdr.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8", "strict")
                u, sep, p = decoded.partition(":")
                if sep:
                    if self.basic_pass and hmac.compare_digest(p, self.basic_pass):
                        if not self.basic_user or hmac.compare_digest(u, self.basic_user):
                            return True, 200, ""
                    if self.token and hmac.compare_digest(p, self.token):
                        return True, 200, ""
            except Exception:  # noqa: BLE001
                pass

        with self._fail_lock:
            self._auth_fails.setdefault(client_ip, []).append(now)
        return False, 401, "unauthorized"

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        srv = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, obj: dict[str, Any]) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                ip = self.client_address[0]
                ok, code, err = srv._verify_auth(self.headers, ip)
                if not ok:
                    self._send_json(code, {"ok": False, "error": err})
                    return
                path = self.path.split("?", 1)[0]
                if path in ("/api/hitosi/ping", "/ping"):
                    self._send_json(200, {
                        "ok": True,
                        "service": "hitosi-mobile-sync",
                        "version": "1.0.0",
                        "scheme": srv.scheme,
                        "time": _now_iso(),
                    })
                    return
                if path == "/api/hitosi/records":
                    items: list[dict[str, Any]] = []
                    if srv.records_dir.exists():
                        dirs = sorted(
                            [d for d in srv.records_dir.iterdir() if d.is_dir() and (d / "raw_packets.jsonl").exists()],
                            key=lambda p: p.name,
                            reverse=True,
                        )[:30]
                        for d in dirs:
                            meta_p = d / "meta.json"
                            m: dict[str, Any] = {}
                            if meta_p.exists():
                                try:
                                    m = json.loads(meta_p.read_text(encoding="utf-8"))
                                except Exception:  # noqa: BLE001
                                    m = {}
                            items.append({
                                "folder": d.name,
                                "raid_id": str(m.get("raid_id") or ""),
                                "boss_name": str(m.get("boss_name") or d.name),
                                "source": str(m.get("source") or "pc"),
                                "started_at": str(m.get("started_at") or ""),
                            })
                    self._send_json(200, {"ok": True, "records": items})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                ip = self.client_address[0]
                ok, code, err = srv._verify_auth(self.headers, ip)
                if not ok:
                    self._send_json(code, {"ok": False, "error": err})
                    return
                path = self.path.split("?", 1)[0]
                if path != "/api/hitosi/upload":
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return

                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                if clen <= 0 or clen > _MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "body_size_out_of_range"})
                    return

                raw = self.rfile.read(clen)
                if str(self.headers.get("Content-Encoding") or "").strip().lower() == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except Exception as exc:  # noqa: BLE001
                        self._send_json(400, {"ok": False, "error": f"bad_gzip: {exc}"})
                        return

                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    self._send_json(400, {"ok": False, "error": f"bad_json: {exc}"})
                    return

                try:
                    res = ingest_mobile_upload(
                        srv.records_dir,
                        srv.deck_cache,
                        payload,
                        lock=srv._ingest_lock,
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                except Exception as exc:  # noqa: BLE001
                    srv._log_fn("error", f"手机战报入库失败: {exc}")
                    self._send_json(500, {"ok": False, "error": f"ingest_failed: {exc}"})
                    return

                srv._log_fn(
                    "info",
                    f"收到手机录像 [{res['raid_kind']}] {res['boss_name']} (raid={res['raid_id']}) · "
                    f"+{res['packets_added']}包/{res['total_turns']}T/{res['result']} → {res['folder']}",
                )
                if srv._on_ingested is not None:
                    try:
                        srv._on_ingested(res)
                    except Exception:  # noqa: BLE001
                        pass
                self._send_json(200, res)

        return _Handler

    def start(self) -> bool:
        if self.running:
            return True
        try:
            httpd = ThreadingHTTPServer((self.bind, self.port), self._make_handler())
            httpd.daemon_threads = True
            self.scheme = "http"
            if self.tls_cert and self.tls_key and os.path.isfile(self.tls_cert) and os.path.isfile(self.tls_key):
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(self.tls_cert, self.tls_key)
                httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
                self.scheme = "https"
            self._httpd = httpd
            self.actual_port = int(httpd.server_address[1])
            self.running = True
            self._thread = threading.Thread(
                target=httpd.serve_forever,
                kwargs={"poll_interval": 0.5},
                name="hitosi-mobile-sync",
                daemon=True,
            )
            self._thread.start()
            self._log_fn(
                "info",
                f"手机同步接收服务已启动：{self.scheme}://{self.bind}:{self.actual_port}/api/hitosi/upload",
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self._log_fn("error", f"手机同步接收服务启动失败 ({self.bind}:{self.port}): {exc}")
            self.running = False
            return False

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        self.running = False
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
