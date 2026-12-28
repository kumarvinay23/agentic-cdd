"""Umoja harness: fixture presence, must-fail catalogue, no deal names in prod."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
API_SRC = ROOT / "apps" / "api" / "src" / "agetic_cdd_api"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "cdd" / "umoja_must_fail_cases.json"

# Fixture / test-only tokens — banned from production module bodies.
_DEAL_NAME_RE = re.compile(
    r"\b(Umoja|VHP|CalFoods|Compost\s*Crew)\b",
    re.I,
)

# Production modules may mention the tokens only inside this allowlist of paths
# (none — fixtures and tests live outside agetic_cdd_api).
_PROD_GLOBS = ("*.py",)


def test_umoja_fixture_catalogue_exists():
    assert FIXTURE.is_file()
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert data["fixture_deal"] == "umoja_fixture"
    ids = {case["id"] for case in data["must_fail"]}
    required = {
        "wrong-entity-revenue",
        "check-row-ebitda",
        "raw-million-scale",
        "plan-as-actual",
        "forecast-as-ytd",
        "established-on-generic",
        "program-text-market-slot",
        "swapped-org-titles",
        "filing-as-history-start",
        "withheld-only-counts",
        "survey-n-lt-30",
        "cross-entity-scale",
    }
    assert required <= ids


def test_ci_no_deal_names_in_production_modules():
    """CI ban: deal names belong in fixtures/tests only — never product code."""
    offenders: list[str] = []
    for path in sorted(API_SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        # Skip module docstrings that only reference the brief abstractly? No — ban all.
        if _DEAL_NAME_RE.search(text):
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == [], f"Deal names found in production code: {offenders}"


def test_check_no_deal_names_script_exists():
    script = ROOT / "scripts" / "check_no_deal_names_in_prod.py"
    assert script.is_file()
