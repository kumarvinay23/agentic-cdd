#!/usr/bin/env python3
"""CI: comparison recipes and the composer stay generic (Reasoning Layer RL-2, RL-3).

Fails when recipe code or recipe configuration names a company, an account
label or a deal figure:

* the schedule comparisons, recipes and sector pack files must pass the
  ontology's closed-list checks (``comparison_config_faults``): only recipe,
  selector, concept, dimension, closed-member and basis ids, with numbers only
  in ``params`` and ``top``;
* sentence templates name only their recipe's inputs and results, with no figures;
* the recipe modules may not hard-code a concept id or a number other than a
  small index or tolerance;
* no deal name appears in the recipe modules, the ontology recipe sections or
  any pack file.

Exit 1 when anything is found.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API_SRC = ROOT / "apps" / "api" / "src"
PROD = API_SRC / "agetic_cdd_api"
RECIPE_MODULES = [PROD / "services_comparisons.py", PROD / "services_insights.py", PROD / "services_composer.py"]
ONTOLOGY = PROD / "databook_sql" / "DiligenceIQ_Databook_Ontology_v1.json"
RECIPE_SECTIONS = ["insight_recipes", "insight_policy", "comparison_policy", "comparison_selectors", "comparison_reason_codes", "composer_policy", "layout_policy", "review_policy"]
DEAL_NAMES = re.compile(r"\b(Umoja|VHP|CalFoods|Compost\s*Crew)\b", re.I)
SMALL_INT = 16
UNIT_SCALES = {100, 1e3, 1e6, 1e9}
ALLOWED_FLOATS = {1e-9}


def _code_faults(path: Path, namespaces: list[str], concepts: set[str]) -> list[str]:
    faults: list[str] = []
    text = path.read_text(encoding="utf-8")
    rel = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
    if DEAL_NAMES.search(text):
        faults.append(f"{rel}: names a deal")
    prefix = re.compile(r"^(" + "|".join(re.escape(item) for item in namespaces) + r")\.[a-z_]")
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.Constant):
            continue
        value = node.value
        if isinstance(value, str) and (value in concepts or prefix.match(value)):
            faults.append(f"{rel}:{node.lineno}: hard-codes concept {value!r}; name it in schedule config")
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        elif abs(value) <= SMALL_INT and float(value).is_integer():
            continue
        elif value not in UNIT_SCALES and value not in ALLOWED_FLOATS:
            faults.append(f"{rel}:{node.lineno}: number {value} in recipe code")
    return faults


def faults() -> list[str]:
    sys.path.insert(0, str(API_SRC))
    from agetic_cdd_api.services_comparisons import comparison_config_faults, sector_pack_files

    onto = json.loads(ONTOLOGY.read_text(encoding="utf-8"))
    namespaces = list((onto.get("meta") or {}).get("namespaces") or {})
    concepts = {item["id"] for item in onto.get("concepts") or []}
    from agetic_cdd_api.services_composer import template_faults

    found = list(comparison_config_faults()) + template_faults()
    for path in RECIPE_MODULES:
        found.extend(_code_faults(path, namespaces, concepts))
    sections = {key: onto.get(key) for key in RECIPE_SECTIONS}
    sections["required_comparisons"] = [item.get("required_comparisons") for item in onto.get("schedules") or []]
    if DEAL_NAMES.search(json.dumps(sections)):
        found.append("ontology recipe sections name a deal")
    for pack_id, pack in sector_pack_files().items():
        if DEAL_NAMES.search(json.dumps({key: value for key, value in pack.items() if key != "path"})):
            found.append(f"sector pack {pack_id} names a deal")
    return found


def main() -> int:
    found = faults()
    if found:
        print("Comparison recipes are not generic:", file=sys.stderr)
        for item in found:
            print(f"  {item}", file=sys.stderr)
        return 1
    print("ok: comparison recipes name no company, account label or deal figure")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
