#!/usr/bin/env python3
"""Measure the reasoning layer on each release room's finished decks.

Usage:
  cd apps/api && .venv/bin/python scripts/run_reasoning_baseline.py
  cd apps/api && .venv/bin/python scripts/run_reasoning_baseline.py --room <slug> --out <dir>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_API_ROOT / "src"))

import yaml  # noqa: E402

from agetic_cdd_api.services_deals import deals_root  # noqa: E402
from agetic_cdd_api.services_release import deal_baseline, load_answer_key  # noqa: E402

_KEYS = _API_ROOT / "tests" / "fixtures" / "release"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--room", action="append", help="room id from rooms.yaml; repeatable")
    parser.add_argument("--out", type=Path, default=_API_ROOT / "data" / "reasoning_baseline")
    args = parser.parse_args()

    rooms = (yaml.safe_load((_KEYS / "rooms.yaml").read_text(encoding="utf-8")) or {}).get("rooms") or []
    args.out.mkdir(parents=True, exist_ok=True)
    summary = []
    for room in rooms:
        slug = str(room["id"])
        if args.room and slug not in args.room:
            continue
        if not (deals_root() / slug / "reports").is_dir():
            continue
        result = deal_baseline(slug, str(room["deal_id"]), load_answer_key(_KEYS / room["key"]),
                               sector_packs=room.get("sector_packs") or None)
        (args.out / f"{slug}.json").write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
        coverage = result["comparison_coverage"]
        row = {
            "deal": slug,
            "rendered_recall": result["rendered_recall"]["recall"],
            "composed_recall": result["composed_recall"]["recall"],
            "inspection": {kind: item.get("counts", item.get("missing")) for kind, item in result["inspection"].items()},
            "comparisons": {k: coverage[k] for k in ("required", "computed", "not_computable_count", "by_reason")},
        }
        summary.append(row)
        print(json.dumps(row, ensure_ascii=False))
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
