#!/usr/bin/env python3
"""独立后台运行的 HitosiCDP 手机录像 HTTPS 接收服务。

用于在未打开 HitosiCDP 主界面时（例如人在外面打 SkyLeap），依然可通过公网域名
（如 https://cezearu.top:44498 -> 本机 0.0.0.0:8098）持续接收并自动生成高难战报与天元回测。
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.battle_telemetry import DeckCache
from core.config import ConfigStore
from core.mobile_sync_server import (
    MobileSyncServer,
    load_fallback_workspace_auth,
    resolve_default_tls_paths,
)


def main() -> int:
    ap = argparse.ArgumentParser(description="HitosiCDP 手机端 SkyLeap 录像 HTTPS 同步服务")
    ap.add_argument("--bind", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--token", default="")
    ap.add_argument("--cert", default="")
    ap.add_argument("--key", default="")
    args = ap.parse_args()

    data_dir = ROOT / "data"
    cfg = ConfigStore(data_dir / "config.json")
    deck_cache = DeckCache(data_dir / "deck_cache.json")

    bind = args.bind or str(cfg.get("mobile_sync_bind", "0.0.0.0") or "0.0.0.0")
    port = args.port or int(cfg.get("mobile_sync_port", 8098) or 8098)
    token = args.token or str(cfg.get("mobile_sync_token", "") or "")
    cert = args.cert or str(cfg.get("mobile_sync_tls_cert", "") or "")
    key = args.key or str(cfg.get("mobile_sync_tls_key", "") or "")
    if not cert or not key:
        d_cert, d_key = resolve_default_tls_paths(ROOT)
        cert = cert or d_cert
        key = key or d_key
    fb_user, fb_pass = load_fallback_workspace_auth(ROOT)

    def _log(level: str, msg: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{ts}] [{level.upper()}] {msg}", flush=True)

    srv = MobileSyncServer(
        data_dir / "battle_records",
        deck_cache,
        bind=bind,
        port=port,
        tls_cert=cert,
        tls_key=key,
        token=token,
        basic_user=fb_user,
        basic_pass=fb_pass,
        log_fn=_log,
    )
    if not srv.start():
        return 1

    stop_flag = {"stop": False}

    def _sig(_signum, _frame):
        stop_flag["stop"] = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    _log("info", f"鉴权状态：token={'已设置' if token else '未单设'} / 工作区账号密码={'已加载(' + fb_user + ')' if fb_pass else '未加载'}")
    _log("info", "按 Ctrl+C 停止服务。")
    try:
        while not stop_flag["stop"]:
            time.sleep(0.5)
    finally:
        srv.stop()
        _log("info", "服务已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
