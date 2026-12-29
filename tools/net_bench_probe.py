#!/usr/bin/env python3
"""GBF 网络与加速缓存对比测速探针（纯只读 CDP + 零第三方依赖 + 精简切换 UI）。

用法：
  1. 图形界面采集：python tools/net_bench_probe.py（或双击 tools/net_bench.cmd）
  2. 命令行汇总分析：python tools/net_bench_probe.py --analyze data/logs/net_bench_xxx.jsonl

安全边界：
  - 纯只读订阅 CDP Network.* 与 Page.*，绝不注入 DOM/XHR，绝不调用 Fetch 拦截或 getResponseBody；
  - 可与 Hitosi CDP 同时挂载到同一个 Chrome 调试端口（默认 http://127.0.0.1:9222），互不干扰。
"""

from __future__ import annotations

import argparse
import collections
import ctypes
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.cdp import CdpClient, CdpError, list_targets

GROUPS: list[tuple[str, str, str]] = [
    ("A", "A  直连 · 无加速", "关加速 + ZeroOmega直连"),
    ("B", "B  代理 · 无加速", "关加速 + ZeroOmega系统代理"),
    ("C", "C  直连 · GBF加速", "开加速(直连模式) + 浏览器走加速端口"),
    ("D", "D  代理 · GBF加速", "开加速(上游走代理) + 浏览器走加速端口"),
]
GROUP_MAP = {k: (btn, desc) for k, btn, desc in GROUPS}

_GBF_HOST_KEYWORDS = (
    "granbluefantasy.jp",
    "granbluefantasy.akamaized.net",
    "akamaized.net",
    "cloudfront.net",
    "mbga.jp",
    "cygames",
)

_STATIC_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|svg|ico|mp3|ogg|m4a|wav|js|css|woff2?|ttf|otf|atlas|mp4|webm)$",
    re.I,
)

_WATCH_HEADER_KEYS = {
    "server",
    "via",
    "x-cache",
    "x-amz-cf-pop",
    "x-amz-cf-id",
    "cache-control",
    "age",
    "etag",
    "content-encoding",
    "cf-cache-status",
}


def _enable_high_dpi() -> None:
    if sys.platform != "win32":
        return
    for fn in (
        lambda: ctypes.windll.shcore.SetProcessDpiAwareness(2),
        lambda: ctypes.windll.shcore.SetProcessDpiAwareness(1),
        lambda: ctypes.windll.user32.SetProcessDPIAware(),
    ):
        try:
            fn()
            return
        except Exception:  # noqa: BLE001
            continue


def _load_default_endpoint() -> str:
    cfg_path = BASE_DIR / "data" / "config.json"
    try:
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            ep = str(raw.get("cdp_endpoint") or "").strip()
            if ep:
                return ep
    except Exception:  # noqa: BLE001
        pass
    return "http://127.0.0.1:9222"


def _is_gbf_related_url(url: str) -> tuple[bool, str, str]:
    try:
        u = urlparse(url)
    except ValueError:
        return False, "", ""
    if u.scheme not in ("http", "https"):
        return False, "", ""
    host = (u.hostname or "").lower()
    if not host:
        return False, "", ""
    if any(kw in host for kw in _GBF_HOST_KEYWORDS):
        return True, host, u.path or "/"
    return False, host, u.path or "/"


def _classify_request(host: str, path: str, resource_type: str) -> tuple[str, str]:
    """返回 (category, api_name)。"""
    p = path or "/"
    p_low = p.lower()
    rt = (resource_type or "").lower()

    if "akamaized.net" in host or host.startswith("prd-game-a") or _STATIC_EXT_RE.search(p_low):
        return "static_cdn", ""
    if rt in ("image", "media", "font", "stylesheet", "script"):
        return "static_cdn", ""
    if rt == "document":
        return "document", "document"

    if "/rest/" in p_low:
        if "start.json" in p_low:
            return "api_battle", "start.json"
        if "normal_attack_result" in p_low:
            return "api_battle", "normal_attack"
        if "ability_result" in p_low or "group_gauge_action_result" in p_low:
            return "api_battle", "ability"
        if "summon_result" in p_low:
            return "api_battle", "summon"
        if "fatal_chain_result" in p_low:
            return "api_battle", "fatal_chain"
        if "temporary_item_result" in p_low:
            return "api_battle", "item"
        return "api_battle", "rest_other"

    if p_low.startswith("/result") or "/resultmulti/" in p_low:
        if "/content/index" in p_low:
            return "api_result", "result_index"
        return "api_result", "result_other"

    if "/quest/" in p_low:
        if "supporter" in p_low:
            return "api_quest", "supporter"
        if "raid_deck_data_create" in p_low or "create_quest" in p_low:
            return "api_quest", "enter_raid"
        if "assist" in p_low:
            return "api_quest", "assist_list"
        return "api_quest", "quest_other"

    if "/party/" in p_low or "/lobby/" in p_low:
        return "api_quest", "party_lobby"

    return "api_other", ""


def _filter_headers(headers: Any) -> dict[str, str]:
    if not isinstance(headers, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in headers.items():
        kl = str(k).lower().strip()
        if kl in _WATCH_HEADER_KEYS or kl.startswith(("x-gbf-", "x-accel-", "x-proxy-", "x-cache", "x-akamai")):
            out[kl] = str(v)[:180]
    return out


def _extract_timing(timing: Any) -> dict[str, Any]:
    if not isinstance(timing, dict):
        return {}

    def _span(a: str, b: str) -> float | None:
        va = timing.get(a)
        vb = timing.get(b)
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and va >= 0 and vb >= va:
            return round(float(vb - va), 2)
        return None

    conn_start = timing.get("connectStart")
    reused = bool(isinstance(conn_start, (int, float)) and conn_start < 0)

    ttfb = _span("sendEnd", "receiveHeadersEnd")
    if ttfb is None:
        ttfb = _span("sendStart", "receiveHeadersEnd")

    return {
        "dns_ms": _span("dnsStart", "dnsEnd"),
        "connect_ms": _span("connectStart", "connectEnd"),
        "ssl_ms": _span("sslStart", "sslEnd"),
        "send_ms": _span("sendStart", "sendEnd"),
        "ttfb_ms": ttfb,
        "reused_conn": reused,
        "req_time": timing.get("requestTime"),
    }


def _select_main_gbf_target(endpoint: str) -> dict | None:
    targets = list_targets(endpoint, "granbluefantasy", timeout=2.5)
    if not targets:
        return None
    for t in targets:
        u = str(t.get("url") or "")
        if "#quest/assist/unclaimed" in u or "#artifact/detail/" in u:
            continue
        return t
    return targets[0]


def _classify_route_label(ip: str, port: int | None) -> str:
    if not ip:
        return "-"
    p = int(port or 0)
    if ip in ("127.0.0.1", "::1", "localhost"):
        if p == 8124:
            return f"127.0.0.1:8124 (GBF加速)"
        if p:
            return f"127.0.0.1:{p} (本地代理)"
        return "127.0.0.1 (本地)"
    return f"{ip}:{p}" if p else ip


class NetBenchCollector:
    """后台只读 CDP 采集器，按当前激活组别将事件写入 JSONL。"""

    def __init__(self, endpoint: str, log_path: Path) -> None:
        self.endpoint = endpoint
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._group: str = "PAUSE"
        self._running = False
        self._thread: threading.Thread | None = None
        self._client: CdpClient | None = None
        self._target_id: str = ""
        self._target_url: str = ""
        self._conn_status: str = "等待连接 Chrome CDP..."
        self._connected: bool = False

        self._inflight: dict[str, dict[str, Any]] = {}
        self._nav_seq: int = 0
        self._active_nav: dict[str, Any] | None = None

        # 实时 UI 展示快照
        self._stats: dict[str, dict[str, Any]] = {
            k: {
                "f5_count": 0,
                "api_count": 0,
                "static_count": 0,
                "static_304": 0,
                "static_cache": 0,
                "static_net200": 0,
                "failed": 0,
                "last_api_ttfb": None,
                "api_ttfbs": collections.deque(maxlen=40),
            }
            for k, _, _ in GROUPS
        }
        self._last_api_route: str = "-"
        self._last_api_proto: str = "-"
        self._last_cdn_route: str = "-"
        self._last_cdn_proto: str = "-"
        self._last_cdn_host: str = "-"
        self._last_event_text: str = "已就绪，请先点选 A/B/C/D 组后再打本"

        self._fp = open(self.log_path, "a", encoding="utf-8", buffering=1)
        self._write_record({
            "event": "session_start",
            "endpoint": self.endpoint,
            "groups": {k: desc for k, _, desc in GROUPS},
        })

    def _write_record(self, rec: dict[str, Any]) -> None:
        payload = {
            "ts": round(time.time(), 3),
            "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mono": round(time.monotonic(), 4),
            "group": self._group,
            **rec,
        }
        line = json.dumps(payload, ensure_ascii=False)
        try:
            self._fp.write(line + "\n")
        except OSError:
            pass

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, name="bench-cdp", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        with self._lock:
            self._flush_active_nav_locked(reason="session_stop")
            c = self._client
            self._client = None
        if c is not None:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            self._write_record({"event": "session_end"})
            self._fp.close()
        except Exception:  # noqa: BLE001
            pass

    def set_group(self, group: str) -> None:
        g = group if group in GROUP_MAP else "PAUSE"
        with self._lock:
            if g == self._group:
                return
            self._flush_active_nav_locked(reason="group_switch")
            prev = self._group
            self._group = g
            self._inflight.clear()
            self._last_api_route = "-"
            self._last_api_proto = "-"
            self._last_cdn_route = "-"
            self._last_cdn_proto = "-"
            self._last_cdn_host = "-"
            self._last_event_text = (
                f"已切换至 {GROUP_MAP[g][0]}（请确认代理设置匹配后开始打本）"
                if g in GROUP_MAP
                else "已暂停记录"
            )
            self._write_record({
                "event": "group_switch",
                "from_group": prev,
                "to_group": g,
                "label": GROUP_MAP[g][1] if g in GROUP_MAP else "暂停",
            })

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            per_group: dict[str, dict[str, Any]] = {}
            for k, st in self._stats.items():
                ttfbs = list(st["api_ttfbs"])
                p50 = round(statistics.median(ttfbs), 1) if ttfbs else None
                per_group[k] = {
                    "f5_count": st["f5_count"],
                    "api_count": st["api_count"],
                    "static_count": st["static_count"],
                    "static_304": st["static_304"],
                    "static_cache": st["static_cache"],
                    "static_net200": st["static_net200"],
                    "failed": st["failed"],
                    "last_api_ttfb": st["last_api_ttfb"],
                    "api_p50": p50,
                }
            return {
                "group": self._group,
                "connected": self._connected,
                "conn_status": self._conn_status,
                "target_url": self._target_url,
                "api_route": self._last_api_route,
                "api_proto": self._last_api_proto,
                "cdn_route": self._last_cdn_route,
                "cdn_proto": self._last_cdn_proto,
                "cdn_host": self._last_cdn_host,
                "last_event": self._last_event_text,
                "stats": per_group,
            }

    def _run_loop(self) -> None:
        while self._running:
            c = self._client
            if c is not None and c.alive:
                # 若导航已触发 loadEvent 且静置超过 2.5s，自动收口 page_load 摘要
                with self._lock:
                    nav = self._active_nav
                    if nav is not None:
                        load_at = nav.get("load_mono")
                        if load_at and (time.monotonic() - load_at) >= 2.5:
                            self._flush_active_nav_locked(reason="settled")
                time.sleep(0.5)
                continue

            with self._lock:
                self._connected = False
                self._conn_status = f"搜索 GBF 页面 ({self.endpoint})..."
            try:
                target = _select_main_gbf_target(self.endpoint)
                if not target:
                    with self._lock:
                        self._conn_status = "未发现 GBF 页面（请确保 Chrome 调试端口已开）"
                    time.sleep(1.5)
                    continue
                ws_url = target["webSocketDebuggerUrl"]
                client = CdpClient(ws_url, recv_timeout=5.0)
                client.add_event_listener(self._on_cdp_event)
                client.connect(timeout=6.0)
                client.call("Page.enable", timeout=5.0)
                client.call("Network.enable", timeout=5.0)
                with self._lock:
                    self._client = client
                    self._target_id = str(target.get("id") or "")
                    self._target_url = str(target.get("url") or "")
                    self._connected = True
                    self._conn_status = f"已连接 CDP ({self._target_id[:10]}…)"
                self._write_record({
                    "event": "cdp_connected",
                    "target_id": self._target_id,
                    "url": self._target_url,
                })
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._connected = False
                    self._conn_status = f"连接重试中: {exc}"
                time.sleep(1.5)

    def _flush_active_nav_locked(self, *, reason: str) -> None:
        nav = self._active_nav
        if nav is None:
            return
        self._active_nav = None
        if nav.get("group") not in GROUP_MAP:
            return
        self._write_record({
            "event": "page_load",
            "group": nav["group"],
            "nav_id": nav["nav_id"],
            "url": nav.get("url", ""),
            "reason": reason,
            "doc_ttfb_ms": nav.get("doc_ttfb_ms"),
            "doc_total_ms": nav.get("doc_total_ms"),
            "dom_content_ms": nav.get("dom_content_ms"),
            "load_event_ms": nav.get("load_event_ms"),
            "start_json_ms": nav.get("start_json_ms"),
            "sub_total": nav["sub_total"],
            "sub_static": nav["sub_static"],
            "sub_mem_cache": nav["sub_mem_cache"],
            "sub_disk_cache": nav["sub_disk_cache"],
            "sub_304": nav["sub_304"],
            "sub_net_200": nav["sub_net_200"],
            "sub_failed": nav["sub_failed"],
            "wire_bytes": nav["wire_bytes"],
        })

    def _on_cdp_event(self, msg: dict) -> None:
        method = msg.get("method") or ""
        params = msg.get("params") or {}
        now_m = time.monotonic()

        with self._lock:
            grp = self._group
            if grp not in GROUP_MAP:
                return

            if method == "Page.domContentEventFired":
                nav = self._active_nav
                if nav and nav.get("dom_content_ms") is None:
                    nav["dom_content_ms"] = round((now_m - nav["start_mono"]) * 1000.0, 1)
                return

            if method == "Page.loadEventFired":
                nav = self._active_nav
                if nav and nav.get("load_event_ms") is None:
                    nav["load_event_ms"] = round((now_m - nav["start_mono"]) * 1000.0, 1)
                    nav["load_mono"] = now_m
                return

            if method == "Page.frameNavigated":
                frame = params.get("frame") or {}
                if not frame.get("parentId"):
                    self._target_url = str(frame.get("url") or self._target_url)
                return

            if not method.startswith("Network."):
                return

            rid = params.get("requestId")
            if not rid:
                return

            if method == "Network.requestWillBeSent":
                req = params.get("request") or {}
                url = str(req.get("url") or "")
                ok, host, path = _is_gbf_related_url(url)
                if not ok:
                    return
                rtype = str(params.get("type") or "")
                cat, api_name = _classify_request(host, path, rtype)

                # 主文档加载视为一次 F5 / 整页跳转周期
                if rtype == "Document" and "granbluefantasy.jp" in host:
                    self._flush_active_nav_locked(reason="next_nav")
                    self._nav_seq += 1
                    self._active_nav = {
                        "nav_id": self._nav_seq,
                        "group": grp,
                        "url": url,
                        "start_mono": now_m,
                        "doc_ttfb_ms": None,
                        "doc_total_ms": None,
                        "dom_content_ms": None,
                        "load_event_ms": None,
                        "load_mono": None,
                        "start_json_ms": None,
                        "sub_total": 0,
                        "sub_static": 0,
                        "sub_mem_cache": 0,
                        "sub_disk_cache": 0,
                        "sub_304": 0,
                        "sub_net_200": 0,
                        "sub_failed": 0,
                        "wire_bytes": 0,
                    }
                    self._stats[grp]["f5_count"] += 1

                if len(self._inflight) > 1500:
                    oldest = list(self._inflight.keys())[:400]
                    for k in oldest:
                        self._inflight.pop(k, None)

                self._inflight[rid] = {
                    "group": grp,
                    "nav_id": self._active_nav["nav_id"] if self._active_nav else 0,
                    "url": url,
                    "host": host,
                    "path": path,
                    "method": str(req.get("method") or "GET"),
                    "rtype": rtype,
                    "category": cat,
                    "api_name": api_name,
                    "start_mono": now_m,
                    "cdp_start_ts": params.get("timestamp"),
                    "cache_source": "network",
                    "status": 0,
                    "protocol": "",
                    "remote_ip": "",
                    "remote_port": None,
                    "timing": {},
                    "headers": {},
                }
                return

            if method == "Network.requestServedFromCache":
                rec = self._inflight.get(rid)
                if rec is not None:
                    rec["cache_source"] = "memory"
                return

            if method == "Network.responseReceived":
                rec = self._inflight.get(rid)
                if rec is None:
                    return
                resp = params.get("response") or {}
                rec["status"] = int(resp.get("status") or 0)
                rec["protocol"] = str(resp.get("protocol") or "")
                rec["remote_ip"] = str(resp.get("remoteIPAddress") or "")
                rec["remote_port"] = resp.get("remotePort")
                rec["timing"] = _extract_timing(resp.get("timing"))
                rec["headers"] = _filter_headers(resp.get("headers"))

                if rec["cache_source"] != "memory":
                    if resp.get("fromDiskCache"):
                        rec["cache_source"] = "disk"
                    elif resp.get("fromPrefetchCache"):
                        rec["cache_source"] = "prefetch"
                    elif resp.get("fromServiceWorker"):
                        rec["cache_source"] = "sw"
                    else:
                        rec["cache_source"] = "network"

                # 更新实时路由指示（仅在非本地浏览器缓存命中时刷新，避免 disk cache 盖掉真实出口）
                if rec["cache_source"] == "network" and rec["remote_ip"]:
                    r_label = _classify_route_label(rec["remote_ip"], rec["remote_port"])
                    proto = rec["protocol"] or "-"
                    if rec["category"].startswith("api_") or rec["category"] == "document":
                        self._last_api_route = r_label
                        self._last_api_proto = proto
                    elif rec["category"] == "static_cdn":
                        self._last_cdn_route = r_label
                        self._last_cdn_proto = proto
                        self._last_cdn_host = rec["host"]
                return

            if method == "Network.loadingFinished":
                rec = self._inflight.pop(rid, None)
                if rec is None:
                    return
                r_grp = rec["group"]
                if r_grp not in GROUP_MAP:
                    return

                end_ts = params.get("timestamp")
                start_ts = rec.get("cdp_start_ts")
                if isinstance(end_ts, (int, float)) and isinstance(start_ts, (int, float)) and end_ts >= start_ts:
                    total_ms = round((end_ts - start_ts) * 1000.0, 1)
                else:
                    total_ms = round((now_m - rec["start_mono"]) * 1000.0, 1)

                wire_bytes = int(params.get("encodedDataLength") or 0)
                ttfb_ms = rec["timing"].get("ttfb_ms")
                cat = rec["category"]
                status = rec["status"]
                cs = rec["cache_source"]

                # 归属到当前 page_load 窗口
                nav = self._active_nav
                if nav is not None and nav["nav_id"] == rec["nav_id"]:
                    if cat == "document":
                        nav["doc_ttfb_ms"] = ttfb_ms
                        nav["doc_total_ms"] = total_ms
                    else:
                        nav["sub_total"] += 1
                        nav["wire_bytes"] += max(0, wire_bytes)
                        if cat == "static_cdn":
                            nav["sub_static"] += 1
                            if cs == "memory":
                                nav["sub_mem_cache"] += 1
                            elif cs in ("disk", "prefetch", "sw"):
                                nav["sub_disk_cache"] += 1
                            elif status == 304:
                                nav["sub_304"] += 1
                            elif status == 200:
                                nav["sub_net_200"] += 1
                        if rec["api_name"] == "start.json" and nav.get("start_json_ms") is None:
                            nav["start_json_ms"] = round((now_m - nav["start_mono"]) * 1000.0, 1)

                # 更新组级实时计数
                st = self._stats[r_grp]
                if cat.startswith("api_"):
                    st["api_count"] += 1
                    if isinstance(ttfb_ms, (int, float)) and ttfb_ms >= 0:
                        st["last_api_ttfb"] = ttfb_ms
                        st["api_ttfbs"].append(ttfb_ms)
                        if rec["api_name"]:
                            self._last_event_text = (
                                f"[{r_grp}] {rec['api_name']}  TTFB {ttfb_ms:.0f}ms / 总 {total_ms:.0f}ms "
                                f"({rec['protocol'] or '-'} · {_classify_route_label(rec['remote_ip'], rec['remote_port'])})"
                            )
                elif cat == "static_cdn":
                    st["static_count"] += 1
                    if cs in ("memory", "disk", "prefetch", "sw"):
                        st["static_cache"] += 1
                    elif status == 304:
                        st["static_304"] += 1
                    elif status == 200:
                        st["static_net200"] += 1

                self._write_record({
                    "event": "http_req",
                    "group": r_grp,
                    "nav_id": rec["nav_id"],
                    "host": rec["host"],
                    "path": rec["path"][:180],
                    "method": rec["method"],
                    "rtype": rec["rtype"],
                    "category": cat,
                    "api_name": rec["api_name"],
                    "status": status,
                    "protocol": rec["protocol"],
                    "cache_source": cs,
                    "remote_ip": rec["remote_ip"],
                    "remote_port": rec["remote_port"],
                    "wire_bytes": wire_bytes,
                    "total_ms": total_ms,
                    "timing": rec["timing"],
                    "headers": rec["headers"],
                    "failed": False,
                })
                return

            if method == "Network.loadingFailed":
                rec = self._inflight.pop(rid, None)
                if rec is None:
                    return
                r_grp = rec["group"]
                if r_grp not in GROUP_MAP:
                    return
                canceled = bool(params.get("canceled"))
                if not canceled:
                    self._stats[r_grp]["failed"] += 1
                    nav = self._active_nav
                    if nav is not None and nav["nav_id"] == rec["nav_id"]:
                        nav["sub_failed"] += 1
                self._write_record({
                    "event": "http_req",
                    "group": r_grp,
                    "nav_id": rec["nav_id"],
                    "host": rec["host"],
                    "path": rec["path"][:180],
                    "method": rec["method"],
                    "rtype": rec["rtype"],
                    "category": rec["category"],
                    "api_name": rec["api_name"],
                    "status": rec["status"],
                    "protocol": rec["protocol"],
                    "cache_source": rec["cache_source"],
                    "remote_ip": rec["remote_ip"],
                    "remote_port": rec["remote_port"],
                    "wire_bytes": 0,
                    "total_ms": round((now_m - rec["start_mono"]) * 1000.0, 1),
                    "timing": rec["timing"],
                    "headers": rec["headers"],
                    "failed": True,
                    "canceled": canceled,
                    "error_text": str(params.get("errorText") or ""),
                })


# ---------------- 分析汇总模块 ----------------


def _pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    idx = (len(s) - 1) * p
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    frac = idx - lo
    return round(s[lo] * (1.0 - frac) + s[hi] * frac, 1)


def analyze_log_file(log_path: Path) -> str:
    """读取 JSONL 测速日志并输出 A/B/C/D 对比汇总报告。"""
    reqs_by_g: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    navs_by_g: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    hosts_counter: collections.Counter[str] = collections.Counter()

    with open(log_path, "r", encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            ev = obj.get("event")
            grp = str(obj.get("group") or "")
            if grp not in GROUP_MAP:
                continue
            if ev == "http_req":
                reqs_by_g[grp].append(obj)
                if obj.get("host"):
                    hosts_counter[str(obj["host"])] += 1
            elif ev == "page_load":
                navs_by_g[grp].append(obj)

    lines: list[str] = []
    lines.append(f"# GBF 网络对比测速分析：{log_path.name}")
    lines.append("")
    lines.append("## 1. 现网域名分布（按请求数 Top 12）")
    for h, cnt in hosts_counter.most_common(12):
        lines.append(f"- `{h}`: {cnt}")
    lines.append("")

    lines.append("## 2. A/B/C/D 核心指标总览")
    lines.append(
        "| 组别 | 路由(Top) | 协议(Top) | F5次数 | F5→start.json P50/P95 | 动态API TTFB P50/P95 | 静态总数 | 浏览器缓存% | 304数 | 走网200 | 走网200 TTFB P50 | 走网流量(MB) | 失败 |"
    )
    lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")

    for k, btn, _ in GROUPS:
        reqs = reqs_by_g.get(k, [])
        navs = navs_by_g.get(k, [])
        if not reqs and not navs:
            lines.append(f"| {btn} | - | - | 0 | - | - | 0 | - | 0 | 0 | - | 0 | 0 |")
            continue

        routes = collections.Counter()
        protos = collections.Counter()
        api_ttfbs: list[float] = []
        static_net200_ttfbs: list[float] = []
        static_total = 0
        static_browser_cache = 0
        static_304 = 0
        static_net200 = 0
        wire_bytes = 0
        failed = 0

        for r in reqs:
            if r.get("failed"):
                if not r.get("canceled"):
                    failed += 1
                continue
            wire_bytes += int(r.get("wire_bytes") or 0)
            cs = r.get("cache_source")
            cat = str(r.get("category") or "")
            ttfb = (r.get("timing") or {}).get("ttfb_ms")
            if cs == "network":
                rl = _classify_route_label(str(r.get("remote_ip") or ""), r.get("remote_port"))
                if rl != "-":
                    routes[rl] += 1
                if r.get("protocol"):
                    protos[str(r["protocol"])] += 1
            if cat.startswith("api_") and isinstance(ttfb, (int, float)) and ttfb >= 0:
                api_ttfbs.append(float(ttfb))
            elif cat == "static_cdn":
                static_total += 1
                if cs in ("memory", "disk", "prefetch", "sw"):
                    static_browser_cache += 1
                elif r.get("status") == 304:
                    static_304 += 1
                elif r.get("status") == 200:
                    static_net200 += 1
                    if isinstance(ttfb, (int, float)) and ttfb >= 0:
                        static_net200_ttfbs.append(float(ttfb))

        start_ms_list = [float(n["start_json_ms"]) for n in navs if isinstance(n.get("start_json_ms"), (int, float))]
        top_route = routes.most_common(1)[0][0] if routes else "-"
        top_proto = protos.most_common(1)[0][0] if protos else "-"
        f5_str = (
            f"{_pct(start_ms_list, 0.5)} / {_pct(start_ms_list, 0.95)} ms"
            if start_ms_list
            else "-"
        )
        api_str = (
            f"{_pct(api_ttfbs, 0.5)} / {_pct(api_ttfbs, 0.95)} ms"
            if api_ttfbs
            else "-"
        )
        cache_pct = f"{(static_browser_cache / static_total * 100.0):.1f}%" if static_total else "-"
        s200_p50 = f"{_pct(static_net200_ttfbs, 0.5)} ms" if static_net200_ttfbs else "-"
        mb = round(wire_bytes / (1024 * 1024), 2)

        lines.append(
            f"| {btn} | `{top_route}` | `{top_proto}` | {len(navs)} | {f5_str} | {api_str} | "
            f"{static_total} | {cache_pct} | {static_304} | {static_net200} | {s200_p50} | {mb} | {failed} |"
        )

    lines.append("")
    lines.append("## 3. 关键动态 API 分项 TTFB (P50 / P95 ms)")
    api_names = ("start.json", "ability", "normal_attack", "summon", "result_index", "enter_raid")
    lines.append("| 组别 | " + " | ".join(api_names) + " |")
    lines.append("|---|" + "---:|" * len(api_names))
    for k, btn, _ in GROUPS:
        reqs = reqs_by_g.get(k, [])
        row = [btn]
        for an in api_names:
            vals = [
                float((r.get("timing") or {}).get("ttfb_ms"))
                for r in reqs
                if not r.get("failed")
                and r.get("api_name") == an
                and isinstance((r.get("timing") or {}).get("ttfb_ms"), (int, float))
            ]
            if vals:
                row.append(f"{_pct(vals, 0.5)}/{_pct(vals, 0.95)} (n={len(vals)})")
            else:
                row.append("-")
        lines.append("| " + " | ".join(row) + " |")

    return "\n".join(lines)


# ---------------- 精简 Tkinter 切换面板 ----------------


def run_gui(endpoint: str) -> int:
    _enable_high_dpi()
    import tkinter as tk

    try:
        from ui.theme import COLORS, FONT_MONO, FONT_UI, apply_dark_titlebar
    except Exception:  # noqa: BLE001
        FONT_UI = "Microsoft YaHei UI"
        FONT_MONO = "Consolas"
        COLORS = {
            "bg": "#090a0d",
            "card": "#111318",
            "border": "#1e232d",
            "fg": "#f1f5f9",
            "fg_sub": "#cbd5e1",
            "muted": "#8b97ad",
            "accent": "#4ec7a5",
            "accent_fg": "#041a13",
            "pill_off_bg": "#141822",
            "pill_off_fg": "#cbd5e1",
            "green": "#22c55e",
            "cyan": "#38bdf8",
        }

        def apply_dark_titlebar(_win: Any) -> None:
            pass

    log_dir = BASE_DIR / "data" / "logs"
    log_path = log_dir / f"net_bench_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"
    collector = NetBenchCollector(endpoint, log_path)
    collector.start()

    root = tk.Tk()
    root.title("GBF 网络对比测速探针 (A/B/C/D)")
    root.configure(bg=COLORS["bg"])
    root.geometry("560x360")
    root.minsize(520, 340)
    topmost_var = tk.BooleanVar(value=True)
    root.attributes("-topmost", True)
    apply_dark_titlebar(root)

    # 顶部状态栏
    top = tk.Frame(root, bg=COLORS["bg"], padx=14, pady=10)
    top.pack(fill="x")

    conn_dot = tk.Label(top, text="●", bg=COLORS["bg"], fg="#f59e0b", font=(FONT_UI, 10, "bold"))
    conn_dot.pack(side="left")
    conn_lbl = tk.Label(top, text="连接中...", bg=COLORS["bg"], fg=COLORS["fg_sub"], font=(FONT_UI, 9))
    conn_lbl.pack(side="left", padx=(6, 0))

    def _toggle_topmost() -> None:
        root.attributes("-topmost", bool(topmost_var.get()))

    def _open_log_dir() -> None:
        try:
            if sys.platform == "win32":
                os.startfile(str(log_dir))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(log_dir)])
            else:
                subprocess.Popen(["xdg-open", str(log_dir)])
        except Exception:  # noqa: BLE001
            pass

    btn_dir = tk.Button(
        top,
        text="日志目录",
        command=_open_log_dir,
        bg=COLORS["card"],
        fg=COLORS["fg_sub"],
        activebackground="#1d2230",
        activeforeground=COLORS["fg"],
        relief="flat",
        bd=0,
        padx=10,
        pady=3,
        font=(FONT_UI, 8),
        cursor="hand2",
    )
    btn_dir.pack(side="right")

    chk_top = tk.Checkbutton(
        top,
        text="置顶",
        variable=topmost_var,
        command=_toggle_topmost,
        bg=COLORS["bg"],
        fg=COLORS["muted"],
        selectcolor=COLORS["card"],
        activebackground=COLORS["bg"],
        activeforeground=COLORS["fg"],
        font=(FONT_UI, 8),
        bd=0,
        highlightthickness=0,
    )
    chk_top.pack(side="right", padx=(0, 8))

    # A/B/C/D + 暂停 按钮区
    grid_frame = tk.Frame(root, bg=COLORS["bg"], padx=14, pady=2)
    grid_frame.pack(fill="x")
    grid_frame.columnconfigure(0, weight=1)
    grid_frame.columnconfigure(1, weight=1)

    group_buttons: dict[str, tk.Button] = {}

    def _pick(g: str) -> None:
        collector.set_group(g)
        _refresh_button_styles(g)

    for idx, (k, label, _desc) in enumerate(GROUPS):
        r, c = divmod(idx, 2)
        btn = tk.Button(
            grid_frame,
            text=label,
            command=lambda key=k: _pick(key),
            bg=COLORS["card"],
            fg=COLORS["fg"],
            activebackground="#1d2230",
            activeforeground=COLORS["fg"],
            relief="flat",
            bd=1,
            highlightthickness=1,
            highlightbackground=COLORS["border"],
            pady=9,
            font=(FONT_UI, 10, "bold"),
            cursor="hand2",
        )
        btn.grid(row=r, column=c, sticky="ew", padx=(0 if c == 0 else 4, 4 if c == 0 else 0), pady=4)
        group_buttons[k] = btn

    pause_btn = tk.Button(
        grid_frame,
        text="暂停记录",
        command=lambda: _pick("PAUSE"),
        bg=COLORS["card"],
        fg=COLORS["muted"],
        activebackground="#1d2230",
        activeforeground=COLORS["fg"],
        relief="flat",
        bd=1,
        highlightthickness=1,
        highlightbackground=COLORS["border"],
        pady=5,
        font=(FONT_UI, 9),
        cursor="hand2",
    )
    pause_btn.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 2))
    group_buttons["PAUSE"] = pause_btn

    def _refresh_button_styles(active: str) -> None:
        for k, b in group_buttons.items():
            if k == active:
                if k == "PAUSE":
                    b.configure(bg="#262c38", fg=COLORS["fg"], highlightbackground="#475569")
                else:
                    b.configure(bg=COLORS["accent"], fg=COLORS["accent_fg"], highlightbackground=COLORS["accent"])
            else:
                b.configure(
                    bg=COLORS["card"],
                    fg=COLORS["muted"] if k == "PAUSE" else COLORS["fg"],
                    highlightbackground=COLORS["border"],
                )

    _refresh_button_styles("PAUSE")

    # 实时路由监测卡片（一眼确认是否真的走直连 / Sparkle / 8124）
    route_card = tk.Frame(root, bg=COLORS["card"], padx=12, pady=8, highlightbackground=COLORS["border"], highlightthickness=1)
    route_card.pack(fill="x", padx=14, pady=(8, 4))

    route_lbl = tk.Label(
        route_card,
        text="API 出口: -   |   CDN 出口: -",
        bg=COLORS["card"],
        fg=COLORS["cyan"],
        font=(FONT_MONO, 9),
        anchor="w",
    )
    route_lbl.pack(fill="x")

    event_lbl = tk.Label(
        route_card,
        text="等待切换组别...",
        bg=COLORS["card"],
        fg=COLORS["muted"],
        font=(FONT_MONO, 8),
        anchor="w",
    )
    event_lbl.pack(fill="x", pady=(3, 0))

    # 4 组实时统计表
    table_card = tk.Frame(root, bg=COLORS["card"], padx=12, pady=8, highlightbackground=COLORS["border"], highlightthickness=1)
    table_card.pack(fill="both", expand=True, padx=14, pady=(4, 8))

    headers = ("组别", "F5", "API", "API P50", "静态", "304", "失败")
    for ci, h in enumerate(headers):
        tk.Label(
            table_card,
            text=h,
            bg=COLORS["card"],
            fg=COLORS["muted"],
            font=(FONT_UI, 8, "bold"),
            anchor="w" if ci == 0 else "e",
        ).grid(row=0, column=ci, sticky="ew", padx=4, pady=(0, 3))
    table_card.columnconfigure(0, weight=2)
    for ci in range(1, len(headers)):
        table_card.columnconfigure(ci, weight=1)

    row_labels: dict[str, list[tk.Label]] = {}
    for ri, (k, label, _) in enumerate(GROUPS, start=1):
        cells: list[tk.Label] = []
        for ci in range(len(headers)):
            lbl = tk.Label(
                table_card,
                text=label if ci == 0 else "0",
                bg=COLORS["card"],
                fg=COLORS["fg_sub"] if ci == 0 else COLORS["fg"],
                font=(FONT_MONO, 8),
                anchor="w" if ci == 0 else "e",
            )
            lbl.grid(row=ri, column=ci, sticky="ew", padx=4, pady=2)
            cells.append(lbl)
        row_labels[k] = cells

    # 底部日志文件路径
    foot = tk.Label(
        root,
        text=f"日志: {log_path}",
        bg=COLORS["bg"],
        fg=COLORS["muted"],
        font=(FONT_MONO, 8),
        anchor="w",
        padx=14,
        pady=4,
    )
    foot.pack(fill="x")

    def _poll() -> None:
        snap = collector.get_snapshot()
        conn_dot.configure(fg=COLORS["green"] if snap["connected"] else "#f59e0b")
        conn_lbl.configure(text=snap["conn_status"])
        route_lbl.configure(
            text=f"API: {snap['api_route']} ({snap['api_proto']})  |  CDN: {snap['cdn_route']} ({snap['cdn_proto']})"
        )
        event_lbl.configure(text=snap["last_event"])

        for k, cells in row_labels.items():
            st = snap["stats"][k]
            p50 = f"{st['api_p50']:.0f}ms" if st["api_p50"] is not None else "-"
            cells[1].configure(text=str(st["f5_count"]))
            cells[2].configure(text=str(st["api_count"]))
            cells[3].configure(text=p50)
            cells[4].configure(text=str(st["static_count"]))
            cells[5].configure(text=str(st["static_304"]))
            cells[6].configure(text=str(st["failed"]))

        root.after(400, _poll)

    def _on_close() -> None:
        collector.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)
    root.after(200, _poll)
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="GBF 网络与缓存加速对比测速探针")
    p.add_argument("--endpoint", default=_load_default_endpoint(), help="Chrome CDP 地址")
    p.add_argument("--analyze", default="", help="分析指定 JSONL 日志并打印对比报告")
    args = p.parse_args(argv)

    if args.analyze:
        print(analyze_log_file(Path(args.analyze)))
        return 0
    return run_gui(args.endpoint)


if __name__ == "__main__":
    sys.exit(main())
