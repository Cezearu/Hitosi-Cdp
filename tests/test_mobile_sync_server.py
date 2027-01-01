"""End-to-end tests for MobileSyncServer (TLS, auth, gzip upload, idempotent merge, report generation)."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import ssl
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.battle_telemetry import DeckCache
from core.mobile_sync_server import (
    MobileSyncServer,
    ingest_mobile_upload,
    resolve_default_tls_paths,
)


def _sample_tengen_packets(raid_id: str = "9988776655") -> list[dict]:
    start_pkt = {
        "ts": "2026-12-29T01:10:00+08:00",
        "raid_id": raid_id,
        "seq": 1,
        "kind": "start",
        "path": "/rest/multiraid/start.json",
        "request": {"raid_id": raid_id, "action": "start"},
        "response": {
            "raid_id": int(raid_id),
            "quest_id": "305491",
            "turn": 1,
            "is_trial_multi": True,
            "boss": {
                "param": [{
                    "monster": "Lv325 六竜の「白」と「黒」",
                    "hp": "6000000000",
                    "hpmax": 6000000000,
                    "recast": "3",
                    "recastmax": "3",
                    "condition": {"buff": [
                        {"status": "7636_5_1"},
                        {"status": "7636_6_1"},
                        {"status": "7637_1_1"},
                    ]},
                }]
            },
            "player": {
                "param": [{
                    "name": "リリン",
                    "pid": "130401_wa_1_01",
                    "hp": "160000",
                    "hpmax": 160000,
                    "recast": 30,
                    "leader": 1,
                    "alive": 1,
                    "condition": {"buff": []},
                }]
            },
            "ability": {},
            "summon": [],
            "scenario": [],
        },
    }
    atk_pkt = {
        "ts": "2026-12-29T01:10:15+08:00",
        "raid_id": raid_id,
        "seq": 2,
        "kind": "attack",
        "path": "/rest/multiraid/normal_attack_result.json",
        "request": {"raid_id": raid_id},
        "response": {
            "status": {"turn": 2},
            "scenario": [
                {"cmd": "turn", "mode": "player"},
                {"cmd": "attack", "from": "player", "pos": 0, "damage": [[{"value": 1200000}]]},
                {"cmd": "win"},
            ],
        },
    }
    return [start_pkt, atk_pkt]


class TestMobileSyncServer(unittest.TestCase):
    def test_https_auth_gzip_upload_and_idempotency(self) -> None:
        cert, key = resolve_default_tls_paths(ROOT)
        self.assertTrue(cert and Path(cert).is_file(), "workspace fullchain.pem missing")
        self.assertTrue(key and Path(key).is_file(), "workspace privkey.pem missing")

        # Verify Java HitosiConfig pinned SHA-256 matches actual cezearu.top cert
        java_cfg = (ROOT / "android_skyleap" / "src" / "com" / "hitosi" / "skyleap" / "HitosiConfig.java").read_text(encoding="utf-8")
        pem_der = ssl.PEM_cert_to_DER_cert(Path(cert).read_text(encoding="utf-8"))
        actual_fp = hashlib.sha256(pem_der).hexdigest()
        self.assertIn(actual_fp, java_cfg, f"Pinned SHA-256 mismatch: expected {actual_fp} in HitosiConfig.java")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            records_dir = tdir / "battle_records"
            dc = DeckCache(tdir / "deck_cache.json")
            ingested_events: list[dict] = []

            srv = MobileSyncServer(
                records_dir,
                dc,
                bind="127.0.0.1",
                port=0,
                tls_cert=cert,
                tls_key=key,
                token="secret-tok-123",
                basic_user="cezearu",
                basic_pass="test-pass-456",
                on_ingested=ingested_events.append,
            )
            self.assertTrue(srv.start())
            self.addCleanup(srv.stop)
            self.assertEqual(srv.scheme, "https")
            base_url = f"https://127.0.0.1:{srv.actual_port}"

            # Client SSL context (unverified hostname for 127.0.0.1 loopback test)
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

            # 1. Unauthorized ping -> 401
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(f"{base_url}/api/hitosi/ping"), context=ctx)
            self.assertEqual(cm.exception.code, 401)

            # 2. Authorized ping with Bearer token -> 200
            req = urllib.request.Request(
                f"{base_url}/api/hitosi/ping",
                headers={"Authorization": "Bearer secret-tok-123"},
            )
            with urllib.request.urlopen(req, context=ctx) as resp:
                self.assertEqual(resp.status, 200)
                ping_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ping_data["ok"])
                self.assertEqual(ping_data["scheme"], "https")

            # 3. Authorized ping with Basic user:pass -> 200
            b64 = base64.b64encode(b"cezearu:test-pass-456").decode("ascii")
            req_basic = urllib.request.Request(
                f"{base_url}/api/hitosi/ping",
                headers={"Authorization": f"Basic {b64}"},
            )
            with urllib.request.urlopen(req_basic, context=ctx) as resp:
                self.assertEqual(resp.status, 200)

            # 4. Gzip upload of Tengen battle record -> creates report + summary + backtest
            pkts = _sample_tengen_packets("9988776655")
            payload = {
                "raid_id": "9988776655",
                "quest_id": "305491",
                "raid_kind": "tengen",
                "boss_name": "Lv325 六竜の「白」と「黒」",
                "started_at": "2026-12-29T01:10:00+08:00",
                "source": "skyleap",
                "label": "SkyLeap",
                "raw_packets_jsonl": "\n".join(json.dumps(p, ensure_ascii=False) for p in pkts) + "\n",
            }
            gz_body = gzip.compress(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            up_req = urllib.request.Request(
                f"{base_url}/api/hitosi/upload",
                data=gz_body,
                method="POST",
                headers={
                    "X-Hitosi-Token": "secret-tok-123",
                    "Content-Type": "application/json; charset=utf-8",
                    "Content-Encoding": "gzip",
                },
            )
            with urllib.request.urlopen(up_req, context=ctx) as resp:
                self.assertEqual(resp.status, 200)
                res1 = json.loads(resp.read().decode("utf-8"))

            self.assertTrue(res1["ok"])
            self.assertTrue(res1["created_new"])
            self.assertEqual(res1["packets_added"], 2)
            self.assertEqual(res1["raid_kind"], "tengen")
            self.assertEqual(len(ingested_events), 1)

            rec_dir = records_dir / res1["folder"]
            self.assertTrue((rec_dir / "raw_packets.jsonl").is_file())
            self.assertTrue((rec_dir / "meta.json").is_file())
            self.assertTrue((rec_dir / "battle_report.json").is_file())
            self.assertTrue((rec_dir / "battle_summary.md").is_file())
            self.assertTrue((rec_dir / "advisor_backtest.md").is_file())

            meta = json.loads((rec_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["source"], "skyleap")
            self.assertEqual(meta["label"], "SkyLeap")

            # 5. Idempotent re-upload -> 0 duplicate packets added
            with urllib.request.urlopen(up_req, context=ctx) as resp:
                res2 = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(res2["ok"])
            self.assertFalse(res2["created_new"])
            self.assertEqual(res2["packets_added"], 0)
            self.assertEqual(res2["total_packets"], 2)

            lines = [ln for ln in (rec_dir / "raw_packets.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2)

    def test_pc_longer_record_takes_precedence_over_shorter_mobile_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            records_dir = root / "records"
            dc = DeckCache(root / "deck_cache.json")
            pc_dir = records_dir / "20270101_212636_47714317953_Lv325_tengen"
            pc_dir.mkdir(parents=True, exist_ok=True)
            pc_lines = [
                json.dumps({"seq": i + 1, "ts": f"2027-01-01T21:26:{i:02d}+08:00", "kind": "start" if i == 0 else "ability", "raid_id": "47714317953", "request": {"n": i}, "response": {"turn": i + 1}})
                for i in range(10)
            ]
            (pc_dir / "raw_packets.jsonl").write_text("\n".join(pc_lines) + "\n", encoding="utf-8")
            (pc_dir / "meta.json").write_text(
                json.dumps({"raid_id": "47714317953", "raid_kind": "tengen", "boss_name": "Lv325 六竜の「碧」と「金」"}),
                encoding="utf-8",
            )
            (pc_dir / "battle_report.json").write_text(
                json.dumps({"meta": {"raid_kind": "tengen", "boss_name": "Lv325 六竜の「碧」と「金」", "total_turns": 35, "result": "win"}}),
                encoding="utf-8",
            )

            mobile_payload = {
                "raid_id": "47714317953",
                "quest_id": "305491",
                "raid_kind": "tengen",
                "source": "skyleap",
                "packets": [
                    {"seq": 1, "ts": "2027-01-01T21:40:20+08:00", "kind": "start", "raid_id": "47714317953", "response": {"turn": 35}},
                    {"seq": 2, "ts": "2027-01-01T21:40:22+08:00", "kind": "attack", "raid_id": "47714317953", "response": {"turn": 35}},
                ],
            }
            res = ingest_mobile_upload(records_dir, dc, mobile_payload)
            self.assertTrue(res["ok"])
            self.assertTrue(res.get("skipped"))
            self.assertEqual(res.get("skip_reason"), "pc_record_longer")
            self.assertEqual(res["packets_added"], 0)
            self.assertEqual(res["total_packets"], 10)
            self.assertEqual(res["total_turns"], 35)
            after_lines = [ln for ln in (pc_dir / "raw_packets.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(after_lines), 10)
            meta_after = json.loads((pc_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertNotEqual(meta_after.get("source"), "skyleap")


if __name__ == "__main__":
    unittest.main()
