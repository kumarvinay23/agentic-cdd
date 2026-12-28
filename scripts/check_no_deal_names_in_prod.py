#!/usr/bin/env python3
"""CI: ban deal names in production modules (fixtures/tests only).

Scans apps/api/src/agetic_cdd_api for Umoja / VHP / CalFoods / Compost Crew.
Exit 1 when any match is found.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROD = ROOT / "apps" / "api" / "src" / "agetic_cdd_api"
PATTERN = re.compile(r"\b(Umoja|VHP|CalFoods|Compost\s*Crew)\b", re.I)


def main() -> int:
    if not PROD.is_dir():
        print(f"missing product tree: {PROD}", file=sys.stderr)
        return 2
    offenders: list[str] = []
    for path in sorted(PROD.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if PATTERN.search(text):
            offenders.append(str(path.relative_to(ROOT)))
    if offenders:
        print("Deal names found in production code (fixtures only):", file=sys.stderr)
        for item in offenders:
            print(f"  {item}", file=sys.stderr)
        return 1
    print("ok: no deal names in production modules")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
