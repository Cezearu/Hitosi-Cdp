"""End-to-end tests for Phase 1 Remote Control Gateway, RemoteController, and Mobile PWA endpoints."""

from __future__ import annotations

import base64
import json
import ssl
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.config import ConfigStore
from core.engine import UnifiedEngine
from core.logger import LogBus
from core.mobile_sync_server import MobileSyncServer, resolve_default_tls_paths
from core.remote_control import RemoteController, normalize_gbf_url


class _FakeCdpClient:
    def __init__(self, *, vw: float = 400.0, vh: float = 800.0) -> None:
        self.alive = True
        self.vw = vw
        self.vh = vh
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.jpeg_bytes = b"\xff\xd8\xff\xe0FAKEJPEGDATA\xff\xd9"

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        p = dict(params or {})
        self.calls.append((method, p))
        if method == "Page.getLayoutMetrics":
            return {
                "cssVisualViewport": {"clientWidth": self.vw, "clientHeight": self.vh},
                "cssLayoutViewport": {"clientWidth": self.vw, "clientHeight": self.vh},
            }
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(self.jpeg_bytes).decode("ascii")}
        return {}

    def send(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.calls.append((method, dict(params or {})))

    def evaluate(self, expression: str, timeout: float = 5.0) -> Any:
        self.calls.append(("Runtime.evaluate", {"expression": expression}))
        return json.dumps({"vw": self.vw, "vh": self.vh})

    def close(self) -> None:
        self.alive = False


def _make_engine(tmp_dir: Path) -> tuple[UnifiedEngine, _FakeCdpClient]:
    cfg = ConfigStore(tmp_dir / "config.json")
    cfg.set("mobile_sync_enabled", False, persist=False)
    cfg.set("auto_launch_chrome", False, persist=False)
    log = LogBus(max_entries=300)
    engine = UnifiedEngine(cfg, log)
    fake_client = _FakeCdpClient(vw=400.0, vh=800.0)
    engine.session._client = fake_client  # type: ignore[assignment]
    engine.session._target_id = "MAIN_TARGET_001"
    engine.session.update_location(url="https://game.granbluefantasy.jp/#mypage")
    engine.last_page = "other"
    engine.last_hash = "#mypage"
    engine.last_url = "https://game.granbluefantasy.jp/#mypage"
    return engine, fake_client


class TestRemoteControl(unittest.TestCase):
    def test_normalize_gbf_url_validation(self) -> None:
        full, frag = normalize_gbf_url("https://game.granbluefantasy.jp/#quest/supporter/305491/1")
        self.assertEqual(full, "https://game.granbluefantasy.jp/#quest/supporter/305491/1")
        self.assertEqual(frag, "#quest/supporter/305491/1")

        full2, frag2 = normalize_gbf_url("#quest/supporter/800011/22")
        self.assertEqual(full2, "https://game.granbluefantasy.jp/#quest/supporter/800011/22")
        self.assertEqual(frag2, "#quest/supporter/800011/22")

        full3, frag3 = normalize_gbf_url("quest/assist")
        self.assertEqual(full3, "https://game.granbluefantasy.jp/#quest/assist")
        self.assertEqual(frag3, "#quest/assist")

        # SkyLeap / Mobage domain must adapt cleanly to PC target origin
        skyleap_full, skyleap_frag = normalize_gbf_url(
            "https://gbf.game.mbga.jp/#quest/supporter/981741/1/0/10691",
            origin="https://game.granbluefantasy.jp",
        )
        self.assertEqual(skyleap_full, "https://game.granbluefantasy.jp/#quest/supporter/981741/1/0/10691")
        self.assertEqual(skyleap_frag, "#quest/supporter/981741/1/0/10691")

        # Reverse adaptation when target origin is mbga.jp
        rev_full, _ = normalize_gbf_url(
            "https://game.granbluefantasy.jp/#artifact/detail/12345",
            origin="https://gbf.game.mbga.jp",
        )
        self.assertEqual(rev_full, "https://gbf.game.mbga.jp/#artifact/detail/12345")

        for bad in (
            "",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://evil.example.com/#quest/supporter/305491/1",
        ):
            with self.assertRaises(ValueError):
                normalize_gbf_url(bad)

    def test_loop_set_target_timer_and_headlines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine, fake_client = _make_engine(Path(tmp))
            rc = RemoteController(engine)

            # Register a known raid in raid_db so display name enrichment works
            engine.raid_db.set_host_url("305491", "#quest/supporter/305491/1", source="manual", verified=True)
            engine.raid_db.update_user_fields("305491", note="天元")

            # Reject one-time assist link
            res_bad = rc.execute_command("loop.set_target", {
                "url": "https://game.granbluefantasy.jp/#quest/supporter_raid/123456/305491",
            })
            self.assertFalse(res_bad["ok"])
            self.assertIn("supporter_raid", res_bad["message"])

            # Update loop target + jump + start SuperKey FullAuto + 30m timer in one command
            jumped: list[str] = []
            engine.navigator.jump_single = lambda url, reason="": jumped.append(url)  # type: ignore[assignment]

            res = rc.execute_command("loop.set_target", {
                "url": "#quest/supporter/305491/1",
                "enable": True,
                "jump": True,
                "start_superkey": True,
                "sk_mode": "full",
                "timer_minutes": 30,
            })
            self.assertTrue(res["ok"], res)
            self.assertEqual(engine.config.get("loop_target_url"), "https://game.granbluefantasy.jp/#quest/supporter/305491/1")
            self.assertTrue(engine.loop.is_locked_active)
            self.assertEqual(jumped, ["https://game.granbluefantasy.jp/#quest/supporter/305491/1"])
            self.assertTrue(engine.superkey.enabled)
            self.assertEqual(engine.superkey.mode, "full")

            st = res["status"]
            self.assertEqual(st["headline"]["kind"], "loop")
            self.assertIn("天元", st["headline"]["title"])
            self.assertIsNotNone(st["superkey"]["timer_remaining_s"])
            self.assertGreater(st["superkey"]["timer_remaining_s"], 1700)

            # Adjust timer +15m -> ~45m remaining
            res_add = rc.execute_command("superkey.timer", {"mode": "add", "minutes": 15})
            self.assertTrue(res_add["ok"])
            self.assertGreater(res_add["status"]["superkey"]["timer_remaining_s"], 2600)

            # Pause timer (simulating AutoHost jam interrupt) and update timer while paused
            engine.superkey.pause_timer("自发插播")
            res_set = rc.execute_command("superkey.timer", {"mode": "set", "minutes": 20})
            self.assertTrue(res_set["ok"])
            self.assertTrue(res_set["status"]["superkey"]["timer_paused"])
            self.assertAlmostEqual(res_set["status"]["superkey"]["timer_remaining_s"], 1200.0, delta=2.0)

            # Resume and force timer expiry inside engine._check_sk_timer_expiry()
            engine.superkey.resume_timer("回归")
            with engine.superkey._timer_lock:
                engine.superkey._timer_deadline = time.monotonic() - 1.0
            engine._check_sk_timer_expiry()
            self.assertFalse(engine.superkey.enabled)
            self.assertEqual(engine.superkey.last_stop_reason, "定时到")

            # Idle headline should clearly state previous SuperKey end reason
            st_idle = rc.get_status()
            self.assertEqual(st_idle["headline"]["kind"], "loop_ready")
            self.assertIn("上一轮 SuperKey", st_idle["headline"]["detail"])
            self.assertIn("定时到", st_idle["headline"]["detail"])

            # While SuperKey is OFF, setting or adding timer must ONLY preset sk_timer_minutes (NO live countdown!)
            res_preset = rc.execute_command("superkey.timer", {"mode": "set", "minutes": 30})
            self.assertTrue(res_preset["ok"])
            self.assertFalse(engine.superkey.enabled)
            self.assertEqual(res_preset["status"]["superkey"]["timer_minutes"], 30)
            self.assertTrue(res_preset["status"]["superkey"]["timer_enabled"])
            self.assertIsNone(res_preset["status"]["superkey"]["timer_remaining_s"])

            res_preset_add = rc.execute_command("superkey.timer", {"mode": "add", "minutes": 15})
            self.assertTrue(res_preset_add["ok"])
            self.assertEqual(res_preset_add["status"]["superkey"]["timer_minutes"], 45)
            self.assertIsNone(res_preset_add["status"]["superkey"]["timer_remaining_s"])

            # Starting SuperKey now starts the live 45m countdown
            res_start_after_preset = rc.execute_command("superkey.start", {"mode": "full"})
            self.assertTrue(res_start_after_preset["ok"])
            self.assertIsNotNone(res_start_after_preset["status"]["superkey"]["timer_remaining_s"])
            self.assertGreater(res_start_after_preset["status"]["superkey"]["timer_remaining_s"], 2650)

            # Verify 大巴 HL (301061) monthly gold & blue chest progress payload
            engine.special_drops.update_quest_stats(
                "301061",
                total=120,
                blue_chest=100,
                target_count=2,
                last_drop_take=42,
                last_drop_count=17,
                last_drop_date="2026-12-28",
            )
            today_str = time.strftime("%Y-%m-%d")
            engine.special_drops.add_manual_drop_record(
                date_str=today_str, quest_id="301061", item_key="17_20004", box="11", count=1
            )
            engine.special_drops.add_manual_drop_record(
                date_str="2025-01-15", quest_id="301061", item_key="17_20004", box="11", count=1
            )
            st_pbhl = rc.get_status()["pbhl"]
            self.assertEqual(st_pbhl["quest_id"], "301061")
            self.assertEqual(st_pbhl["current_blue"], 17)
            self.assertEqual(st_pbhl["last_blue"], 42)
            self.assertEqual(st_pbhl["month_gold"], 1)

            # SkyLeap URL pasted via loop.set_target & browser.navigate must adapt to PC origin
            res_sl = rc.execute_command("loop.set_target", {
                "url": "https://gbf.game.mbga.jp/#quest/supporter/981741/1/0/10691",
                "enable": True,
                "jump": True,
            })
            self.assertTrue(res_sl["ok"], res_sl)
            self.assertEqual(
                engine.config.get("loop_target_url"),
                "https://game.granbluefantasy.jp/#quest/supporter/981741/1/0/10691",
            )
            self.assertEqual(
                jumped[-1],
                "https://game.granbluefantasy.jp/#quest/supporter/981741/1/0/10691",
            )

            # Even if config already holds a stale mbga.jp loop_target_url, jump_to_locked_url heals it
            engine.config.set("loop_target_url", "https://gbf.game.mbga.jp/#quest/supporter/981741/1/0/10691")
            engine.jump_to_locked_url()
            self.assertEqual(
                engine.config.get("loop_target_url"),
                "https://game.granbluefantasy.jp/#quest/supporter/981741/1/0/10691",
            )
            self.assertEqual(
                jumped[-1],
                "https://game.granbluefantasy.jp/#quest/supporter/981741/1/0/10691",
            )

            # browser.navigate also adapts SkyLeap URL to PC origin
            fake_client.calls.clear()
            nav_res = rc.execute_command("browser.navigate", {
                "tab": "main",
                "url": "https://gbf.game.mbga.jp/#artifact/detail/99999",
            })
            self.assertTrue(nav_res["ok"], nav_res)
            self.assertIn(
                ("Page.navigate", {"url": "https://game.granbluefantasy.jp/#artifact/detail/99999"}),
                fake_client.calls,
            )

            # Switch to AutoJoin in 1 tap (disables loop, jumps to assist, starts SuperKey)
            assist_jumps: list[str] = []
            engine.navigator.jump_now = lambda url, reason="": assist_jumps.append(url)  # type: ignore[assignment]
            res_aj = rc.execute_command("autojoin.toggle", {
                "enabled": True,
                "disable_loop": True,
                "jump_assist": True,
                "start_superkey": True,
                "sk_mode": "attack",
                "timer_minutes": 45,
            })
            self.assertTrue(res_aj["ok"])
            self.assertFalse(engine.loop.enabled)
            self.assertTrue(engine.autojoin.enabled)
            self.assertTrue(assist_jumps and "#quest/assist" in assist_jumps[-1])
            self.assertEqual(res_aj["status"]["headline"]["kind"], "autojoin")

            # Captcha overrides everything at top priority
            engine.captcha.update(
                url="https://game.granbluefantasy.jp/#quest/supporter/305491/1",
                hash_str="#quest/supporter/305491/1",
                captcha_visible=True,
                owner="Autojoin",
            )
            st_cap = rc.get_status()
            self.assertEqual(st_cap["headline"]["kind"], "captcha")
            self.assertTrue(st_cap["captcha"]["active"])

            # Quick quests should include locked/raid_db quest
            qq = rc.get_quick_quests(query="天元")
            self.assertTrue(qq["ok"])
            self.assertTrue(any(item["quest_id"] == "305491" for item in qq["quests"]))

            # Disallowed config option key is rejected
            bad_opt = rc.execute_command("autojoin.set_option", {"key": "mobile_sync_token", "value": True})
            self.assertFalse(bad_opt["ok"])

            # Screen capture + normalized remote click + text input (pure CDP)
            shot = rc.capture_screen(tab="main", quality=60)
            self.assertEqual(shot["vw"], 400.0)
            self.assertEqual(shot["vh"], 800.0)
            self.assertEqual(shot["jpeg_bytes"], fake_client.jpeg_bytes)

            fake_client.calls.clear()
            click_res = rc.dispatch_input({"tab": "main", "action": "click", "nx": 0.5, "ny": 0.25})
            self.assertTrue(click_res["ok"])
            self.assertEqual(click_res["x"], 200.0)
            self.assertEqual(click_res["y"], 200.0)
            mouse_types = [p["type"] for m, p in fake_client.calls if m == "Input.dispatchMouseEvent"]
            self.assertEqual(mouse_types, ["mouseMoved", "mousePressed", "mouseReleased"])

            fake_client.calls.clear()
            txt_res = rc.dispatch_input({"tab": "main", "action": "text", "text": "あいう", "submit": True})
            self.assertTrue(txt_res["ok"])
            methods = [m for m, _ in fake_client.calls]
            self.assertEqual(methods, ["Input.insertText", "Input.dispatchKeyEvent", "Input.dispatchKeyEvent"])

            # Unsupported key rejected
            with self.assertRaises(ValueError):
                rc.dispatch_input({"tab": "main", "action": "key", "key": "F12"})

    def test_https_pwa_and_remote_api_endpoints(self) -> None:
        cert, key = resolve_default_tls_paths(ROOT)
        self.assertTrue(cert and Path(cert).is_file())

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            engine, fake_client = _make_engine(tdir)
            rc = RemoteController(engine)

            srv = MobileSyncServer(
                engine.battle_recorder.records_dir,
                engine.battle_recorder.deck_cache,
                bind="127.0.0.1",
                port=0,
                tls_cert=cert,
                tls_key=key,
                token="remote-tok-999",
                remote_controller=rc,
            )
            self.assertTrue(srv.start())
            self.addCleanup(srv.stop)
            base = f"https://127.0.0.1:{srv.actual_port}"

            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ctx),
            )

            # 1. Static PWA shell accessible without auth (contains zero private data)
            for path, expected_ct in (
                ("/", "text/html"),
                ("/manifest.webmanifest", "application/manifest+json"),
                ("/sw.js", "application/javascript"),
                ("/icon-192.png", "image/png"),
                ("/favicon.ico", "image/x-icon"),
            ):
                with opener.open(urllib.request.Request(base + path)) as resp:
                    self.assertEqual(resp.status, 200, path)
                    self.assertIn(expected_ct, resp.headers.get("Content-Type", ""))
                    body = resp.read()
                    self.assertGreater(len(body), 10)
                    if path == "/":
                        self.assertIn(b"Hitosi CDP", body)
                        self.assertIn(b"btnTgToggle", body)
                        self.assertIn(b"btnTgCopyCode", body)
                        self.assertNotIn(b"remote-tok-999", body)

            # 2. Protected remote APIs reject unauthenticated access with 401
            for api_path in ("/api/hitosi/status", "/api/hitosi/logs", "/api/hitosi/quests", "/api/hitosi/screen"):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    opener.open(urllib.request.Request(base + api_path))
                self.assertEqual(cm.exception.code, 401, api_path)
                cm.exception.close()

            auth_h = {"Authorization": "Bearer remote-tok-999"}

            # 3. GET /api/hitosi/ping reports remote_enabled=True
            with opener.open(urllib.request.Request(base + "/api/hitosi/ping", headers=auth_h)) as resp:
                ping = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ping["ok"])
                self.assertTrue(ping["remote_enabled"])

            # 4. GET /api/hitosi/status
            with opener.open(urllib.request.Request(base + "/api/hitosi/status", headers=auth_h)) as resp:
                st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st["ok"])
                self.assertTrue(st["connection"]["connected"])
                self.assertEqual(st["headline"]["kind"], "idle")
                self.assertIn("tengen", st)

            # 5. POST /api/hitosi/command -> start SuperKey with 25m timer
            cmd_req = urllib.request.Request(
                base + "/api/hitosi/command",
                data=json.dumps({
                    "action": "superkey.start",
                    "params": {"mode": "full", "timer_minutes": 25},
                }).encode("utf-8"),
                method="POST",
                headers={**auth_h, "Content-Type": "application/json"},
            )
            with opener.open(cmd_req) as resp:
                cmd_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(cmd_res["ok"])
                self.assertTrue(cmd_res["status"]["superkey"]["enabled"])
                self.assertEqual(cmd_res["status"]["superkey"]["mode"], "full")

            # 6. GET /api/hitosi/screen -> binary JPEG + viewport headers
            with opener.open(urllib.request.Request(base + "/api/hitosi/screen?tab=main&quality=60", headers=auth_h)) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Type"), "image/jpeg")
                self.assertEqual(resp.headers.get("X-Viewport-Width"), "400.0")
                self.assertEqual(resp.headers.get("X-Viewport-Height"), "800.0")
                self.assertEqual(resp.read(), fake_client.jpeg_bytes)

            # 7. POST /api/hitosi/input -> click
            in_req = urllib.request.Request(
                base + "/api/hitosi/input",
                data=json.dumps({"tab": "main", "action": "click", "nx": 0.25, "ny": 0.5}).encode("utf-8"),
                method="POST",
                headers={**auth_h, "Content-Type": "application/json"},
            )
            with opener.open(in_req) as resp:
                in_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(in_res["ok"])
                self.assertEqual(in_res["x"], 100.0)
                self.assertEqual(in_res["y"], 400.0)

            # 8. GET /api/hitosi/logs
            with opener.open(urllib.request.Request(base + "/api/hitosi/logs?limit=20", headers=auth_h)) as resp:
                lg = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(lg["ok"])
                self.assertGreaterEqual(len(lg["logs"]), 1)


if __name__ == "__main__":
    unittest.main()
