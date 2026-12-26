"""离线重算与检视高难战斗录制目录的 CLI 工具（零依赖）。

用法示例：
  python tools/analyze_battle_record.py data/battle_records/20261226_020000_123456_Lv325_天元たる六色の理
  python tools/analyze_battle_record.py --all
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from core.battle_telemetry import DeckCache, analyze_record_dir  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离线从 raw_packets.jsonl 重算高难战斗 JSON/Markdown 战报")
    parser.add_argument("record_dir", nargs="?", help="单场战斗录制目录路径")
    parser.add_argument("--all", action="store_true", help="重算 data/battle_records 下所有录制目录")
    parser.add_argument(
        "--deck-cache",
        default=str(APP_ROOT / "data" / "deck_cache.json"),
        help="可选 DeckCache JSON 路径（默认 data/deck_cache.json）",
    )
    args = parser.parse_args(argv)

    dc_path = Path(args.deck_cache)
    dc = DeckCache(dc_path) if dc_path.exists() else None

    targets: list[Path] = []
    if args.all:
        root = APP_ROOT / "data" / "battle_records"
        if root.exists():
            targets = sorted([d for d in root.iterdir() if d.is_dir() and (d / "raw_packets.jsonl").exists()])
    elif args.record_dir:
        targets = [Path(args.record_dir)]
    else:
        parser.print_help()
        return 2

    if not targets:
        print("未找到包含 raw_packets.jsonl 的录制目录。")
        return 1

    for t in targets:
        rep = analyze_record_dir(t, deck_cache=dc)
        meta = rep.get("meta") or {}
        t50 = rep.get("tengen_50m_summary") or {}
        extra = ""
        if t50:
            extra = (
                f" | 5000w验算 Y={t50.get('yunciat_cap90m_hits', 0)}/{t50.get('yunciat_cap90m_total', 0)}"
                f" vs 朴素={t50.get('naive_reset_hits', 0)}/{t50.get('naive_reset_total', 0)}"
            )
        print(
            f"[OK] {t.name} -> {meta.get('boss_name', '')} | {meta.get('total_turns', 0)}T"
            f" | {meta.get('result', '')}{extra}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
