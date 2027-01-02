#!/usr/bin/env python3
"""CI: ban deal names, account labels and fixed periods in production.

Scans production code, prompts, YAML and JSON. Fixtures, tests and worked
examples may name a deal. Exit 1 when any match is found.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROD = ROOT / "apps" / "api" / "src" / "agetic_cdd_api"
SKILL = ROOT / "tools" / "cdd-report-builder"
ONTOLOGY = PROD / "databook_sql" / "DiligenceIQ_Databook_Ontology_v1.json"
DEAL_NAMES = re.compile(r"\b(Umoja|VHP|CalFoods|Compost\s*Crew|Baytown|Compost\s*Cab)\b", re.I)
FIXED_PERIOD = re.compile(r"\b(?:20\d{2}-\d{2}-\d{2}|FY\d{2})\b")
SCAN_SUFFIXES = {".py", ".yaml", ".yml", ".json", ".md"}
REASONING_MODULES = {
    "services_comparisons.py",
    "services_insights.py",
    "services_composer.py",
    "services_review.py",
    "services_release.py",
    "services_record_insights.py",
    "services_exhibit_bind.py",
    "services_deck_inspector.py",
    "services_figures.py",
    "services_deck_pipeline.py",
    "services_deck_pages.py",
}
SKIP_PARTS = {"examples", "tests", "fixtures", "__pycache__", "node_modules"}
RECIPE_SECTIONS = [
    "insight_recipes",
    "insight_policy",
    "comparison_policy",
    "comparison_selectors",
    "composer_policy",
    "layout_policy",
    "review_policy",
    "release_policy",
]


def _skip(path: Path) -> bool:
    return any(part in SKIP_PARTS for part in path.parts)


def _files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in SCAN_SUFFIXES and not _skip(path))


def _account_labels() -> set[str]:
    if not ONTOLOGY.is_file():
        return set()
    onto = json.loads(ONTOLOGY.read_text(encoding="utf-8"))
    labels = set()
    for concept in onto.get("concepts") or []:
        label = str(concept.get("label") or "").strip()
        if len(label) >= 12 and " " in label:
            labels.add(label)
    return labels


def faults() -> list[str]:
    found: list[str] = []
    labels = _account_labels()
    trees = [PROD, SKILL / "config", SKILL / "scripts", SKILL / "ontology"]
    for tree in trees:
        for path in _files(tree):
            text = path.read_text(encoding="utf-8", errors="ignore")
            rel = str(path.relative_to(ROOT))
            if DEAL_NAMES.search(text):
                found.append(f"{rel}: names a deal")
            reasoning = path.name in REASONING_MODULES or "prompt_book" in path.parts or path.suffix.lower() in {".yaml", ".yml", ".json", ".md"}
            if reasoning and path.name != "DiligenceIQ_Databook_Ontology_v1.json":
                if FIXED_PERIOD.search(text):
                    found.append(f"{rel}: names a fixed period")
            if path.name in REASONING_MODULES:
                for label in labels:
                    if re.search(rf'["\']{re.escape(label)}["\']', text):
                        found.append(f"{rel}: hard-codes account label {label!r}")
    if ONTOLOGY.is_file():
        onto = json.loads(ONTOLOGY.read_text(encoding="utf-8"))
        blob = json.dumps({key: onto.get(key) for key in RECIPE_SECTIONS})
        if DEAL_NAMES.search(blob):
            found.append("ontology recipe sections name a deal")
        if FIXED_PERIOD.search(blob):
            found.append("ontology recipe sections name a fixed period")
    packs = PROD / "databook_sql" / "sector_packs"
    for path in _files(packs):
        text = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        if DEAL_NAMES.search(text):
            found.append(f"{rel}: names a deal")
        if FIXED_PERIOD.search(text):
            found.append(f"{rel}: names a fixed period")
    return found


def main() -> int:
    if not PROD.is_dir():
        print(f"missing product tree: {PROD}", file=sys.stderr)
        return 2
    found = faults()
    if found:
        print("Production code, prompts, YAML or JSON are not generic:", file=sys.stderr)
        for item in found:
            print(f"  {item}", file=sys.stderr)
        return 1
    print("ok: no deal names, account labels or fixed periods in production")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
