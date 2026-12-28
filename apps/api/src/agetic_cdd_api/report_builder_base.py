"""Abstract report builder — the generation pipeline skeleton.

Every concrete report builder (ops_dashboard, ic_memo, …) subclasses
``ReportBuilder`` and implements the ``build_sections`` and
``export_artifact`` hooks.  The base class drives the stage sequence that
mirrors the live DiligenceIQ SSE events:

    workflows → start → ingest → profile → storyline → build → done

Each stage yields SSE-compatible event dicts that the router streams to
the client.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from agetic_cdd_api.report_store import (
    REPORT_TYPES,
    finish_report,
    report_artifact_dir,
    start_report,
)
from agetic_cdd_api.report_decision_chain import build_agent_decision_chain
from agetic_cdd_api.report_storyline import (
    StorylineSection,
    all_source_agents,
    default_storyline,
    storyline_as_dicts,
)
from agetic_cdd_api.services_deals import deals_root, resolve_sector

# Live Sources tab uses storyline slugs; Verdict Store uses some different keys.
_AGENT_OUTPUT_ALIASES: dict[str, tuple[str, ...]] = {
    "recommendations": ("recommendation", "recommendations"),
    "recommendation": ("recommendation", "recommendations"),
    "executive_summary": ("ic_synthesis", "executive_summary"),
    "final_valuation_range": ("valuation_modeling", "final_valuation_range"),
    "valuation_model": ("valuation_modeling", "valuation_model"),
    "sensitivity_analysis": ("valuation_modeling", "sensitivity_analysis", "recommendation"),
    "appendices": ("appendices", "scope_and_methodology"),
}

_VDR_SUFFIXES = {
    ".pdf", ".docx", ".doc", ".xlsx", ".xls", ".csv", ".pptx", ".txt",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff",
}
_VDR_POINTER_RE = re.compile(r"(?i)please\s+see")

# Active deal company while a report is generating — used by prose sanitizers.
_REPORT_COMPANY: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "report_company", default=None
)
_REPORT_PRINT_CTX: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "report_print_ctx", default=None
)
_RECOVERY_CORPUS: dict[int, list[str]] = {}
_RECOVERY_RESULT: dict[tuple[int, str], str] = {}
# Data-room source rows for upgrading generic DOC: tags during report build.
_REPORT_SOURCES: contextvars.ContextVar[list[Any] | None] = contextvars.ContextVar(
    "report_sources", default=None
)

# Keyword hints → sector id when deal metadata is still "generic".
_SECTOR_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("ev", (
        "electric vehicle", "e-scooter", "two-wheeler", "2w market",
        "ev penetration", "ev ", "battery swapping", "electric mobility",
    )),
    ("saas", ("saas", "arr ", "mrr ", "nrr ", "software subscription", "software as a service")),
    ("payments", ("payments", "fintech", "merchant acquiring", "payment gateway")),
    ("healthcare", ("healthcare", "life sciences", "pharma", "biotech", "medtech")),
    ("manufacturing", (
        "manufacturing", "industrials", "factory", "plant capacity",
        "automotive oem", "auto components", "passenger vehicle",
    )),
    ("waste_organics", (
        "compost", "composting", "organics", "organic waste", "food scrap",
        "food scraps", "organics collection", "waste recycling",
    )),
    ("logistics", ("logistics & freight", "freight forwarding", "warehousing", "last-mile delivery")),
    ("energy", ("energy & power", "renewable", "power generation", "oil & gas")),
    ("consumer", ("consumer retail", "e-commerce", "fmcg", "brick-and-mortar")),
    ("finserv", ("financial services", "banking", "insurance", "asset management")),
]


def _infer_sector_from_text(corpus: str) -> str:
    from agetic_cdd_api.services_accounts_extract import infer_sector_id_from_corpus

    # Prefer organics/composting over bare "Logistics (Hauling)" market labels
    specialized = infer_sector_id_from_corpus(corpus)
    if specialized != "generic":
        return specialized
    t = (corpus or "").lower()
    if not t.strip():
        return "generic"
    scored: list[tuple[int, str]] = []
    for sid, hints in _SECTOR_HINTS:
        score = sum(1 for h in hints if h in t)
        if score:
            scored.append((score, sid))
    if not scored:
        return "generic"
    scored.sort(key=lambda x: (-x[0], x[1]))
    return scored[0][1]


def _is_placeholder_company(name: str, slug: str) -> bool:
    from agetic_cdd_api.services_accounts_extract import is_placeholder_company

    return is_placeholder_company(name, slug)


def _clean_legal_name(raw: Any, *, fallback: str | None = None) -> str | None:
    """Keep a corporate legal name — strip cap-table / invented jurisdiction parentheticals."""
    if raw is None:
        text = ""
    else:
        text = str(raw).strip()
    if not text:
        return fallback
    # "Target (issuing common equity and options under 2023 Stock Option Plan)"
    text = re.sub(
        r"\s*\((?:issuing|grant(?:ing)?|under).{0,80}(?:stock\s+option|equity|option\s+plan)[^)]*\)\s*",
        "",
        text,
        flags=re.I,
    ).strip()
    # "Target (operating entity under Maryland / D.C. jurisdictions)" — not evidenced
    text = re.sub(
        r"\s*\([^)]*(?:operating entity|organized in|under .{0,40}jurisdiction)[^)]*\)\s*",
        "",
        text,
        flags=re.I,
    ).strip()
    # "Target (registered under Maryland and District of Columbia securities exemptions)"
    text = re.sub(
        r"\s*\([^)]*(?:registered under|securities\s+exemption|securities\s+exemptions)[^)]*\)\s*",
        "",
        text,
        flags=re.I,
    ).strip()
    text = re.sub(r"\s*\(DOC:\s*\[[^\]]+\]\)\s*", "", text, flags=re.I).strip()
    text = re.sub(r"\s+", " ", text).strip(" ·|-.,;")
    # Reject if it still looks like a prose clause, not a name
    if re.search(
        r"(?i)issuing common|stock option plan|outstanding shares|jurisdiction|organized in|"
        r"securities\s+exemption|registered under",
        text,
    ):
        return fallback
    if len(text) < 2 or len(text) > 120:
        return fallback
    return text


_CORP_BOILERPLATE_PAREN = re.compile(
    r"\s*\([^)]*(?:"
    r"registered under|securities\s+exemptions?|issuing common equity|"
    r"stock option plan|organized in|operating entity under|"
    r"under .{0,40}jurisdiction"
    r")[^)]*\)",
    re.I,
)
_UNSUPPORTED_ENTITY_SUFFIX = (
    r"(?:Inc\.?|Incorporated|LLC|L\.L\.C\.|Corp\.?|Corporation|Ltd\.?|Limited|"
    r"Benefit\s+Corporation|Public\s+Benefit\s+Corporation)"
)


def strip_corporate_boilerplate(text: str) -> str:
    """Remove invented registration / cap-table parentheticals stuck onto any prose."""
    t = _CORP_BOILERPLATE_PAREN.sub("", str(text or ""))
    return re.sub(r"\s{2,}", " ", t).strip(" ,;")


def strip_unsupported_entity_suffixes(text: str, *, company: str | None = None) -> str:
    """Drop Inc./LLC only when clearly invented; keep Benefit Corporation when present.

    Cap-table titles often read ``Target Inc., A Benefit Corporation`` —
    those suffixes are evidenced and must survive. Invented jurisdiction
    parentheticals are handled by ``strip_corporate_boilerplate``.
    """
    t = str(text or "")
    if not t:
        return t
    company = (company or "").strip()
    if company and re.search(_UNSUPPORTED_ENTITY_SUFFIX, company, flags=re.I):
        return t  # evidenced on the deal name — keep matching uses
    # Keep Inc. / Benefit Corporation — only strip bare LLC/Ltd when the deal
    # name itself has no corporate suffix (legacy invented-entity hygiene).
    if company and not re.search(r"(?i)\b(?:Inc|LLC|Ltd|Corp|Corporation)\b", company):
        t = re.sub(
            rf"(?i)\b({re.escape(company)})\s+(?:LLC|L\.L\.C\.|Ltd\.?|Limited)\b\.?",
            r"\1",
            t,
        )
    return t


_FINANCIAL_CITE_HINTS = (
    "financial",
    "workbook",
    "p&l",
    "pnl",
    "income",
    "balance",
    "cash flow",
    "cashflow",
    "cim",
    "management account",
    "monthly pack",
    "databook",
    "trading",
    "qbo",
    "ledger",
)


def _cite_source_names(sources: list[Any] | dict[str, Any] | None) -> list[str]:
    """Flatten source rows / report sources dict into unique basenames."""
    from pathlib import Path

    rows: list[Any] = []
    if isinstance(sources, dict):
        rows.extend(sources.get("cited_files") or [])
        rows.extend(sources.get("files") or [])
    elif isinstance(sources, list):
        rows = sources
    names: list[str] = []
    seen: set[str] = set()
    for src in rows:
        raw = ""
        if isinstance(src, str) and src.strip():
            raw = src.strip()
        elif isinstance(src, dict):
            name = src.get("filename") or src.get("name") or src.get("title")
            if isinstance(name, str) and name.strip():
                raw = name.strip()
        if not raw:
            continue
        short = Path(raw).name or raw
        key = short.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(short)
    return names


def agent_cite_source_names(agent: dict[str, Any] | None, *, limit: int = 3) -> list[str]:
    """Filenames from an agent payload for DOC: upgrades."""
    if not isinstance(agent, dict):
        return []
    names: list[str] = []
    seen: set[str] = set()
    spec = agent.get("spec") if isinstance(agent.get("spec"), dict) else {}
    for s in list(agent.get("sources") or []) + list(spec.get("sources") or []):
        raw = ""
        if isinstance(s, str) and s.strip():
            raw = s.strip()
        elif isinstance(s, dict):
            name = s.get("filename") or s.get("name") or s.get("title")
            if isinstance(name, str) and name.strip():
                raw = name.strip()
        if not raw:
            continue
        short = Path(raw).name or raw
        key = short.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(short)
        if len(names) >= limit:
            break
    return names


def ctx_cite_source_names(
    ctx: BuildContext,
    *agent_keys: str,
    limit: int = 3,
) -> list[str]:
    """Collect cite filenames from agents, falling back to the VDR inventory."""
    names: list[str] = []
    seen: set[str] = set()
    for key in agent_keys:
        if not key:
            continue
        resolved_key, agent = _resolve_agent_output(ctx.agent_outputs or {}, key)
        _ = resolved_key
        for n in agent_cite_source_names(agent, limit=limit):
            if n.lower() in seen:
                continue
            seen.add(n.lower())
            names.append(n)
            if len(names) >= limit:
                return names
    if not names and getattr(ctx, "deal_slug", None):
        try:
            inv = _data_room_inventory(str(ctx.deal_slug))
            for f in (inv.get("files") or [])[:limit]:
                n = Path(str(f)).name if f else ""
                if n and n.lower() not in seen:
                    seen.add(n.lower())
                    names.append(n)
                if len(names) >= limit:
                    break
        except Exception:  # noqa: BLE001
            pass
    return names


def upgrade_generic_doc_cites(
    text: str,
    sources: list[Any] | dict[str, Any] | None,
    *,
    limit: int = 3,
) -> str:
    """Replace 'DOC: data room financials' with specific document filenames.

    Prefer short basenames so the committee can reopen the VDR file — never
    leave the generic placeholder, and avoid opaque ``DOC: [n]`` indexes.
    Prefer financial / workbook-looking names when available.
    """
    t = str(text or "")
    if not t or not re.search(r"(?i)DOC:\s*data room financials", t):
        return t
    names = _cite_source_names(sources)
    if not names:
        return t

    def _score(name: str) -> tuple[int, str]:
        low = name.lower()
        hit = any(h in low for h in _FINANCIAL_CITE_HINTS)
        return (0 if hit else 1, low)

    ranked = sorted(names, key=_score)[:limit]
    cites = ", ".join(f"DOC: {n}" for n in ranked)
    # Parenthesised form first, then bare tags.
    t = re.sub(r"(?i)\(DOC:\s*data room financials\)", f"({cites})", t)
    t = re.sub(r"(?i)(?<!\()DOC:\s*data room financials", cites, t)
    return t


def coerce_percent_points(value: float, *, family: str = "", unit: str = "") -> float:
    """Convert ratio-form retention/margins (0.87 / 1.07) to percent points (87 / 107).

    Values already in percent points are left unchanged. Generic — not deal-specific.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return value
    fam = (family or "").lower()
    unt = (unit or "").lower()
    is_pct = (
        unt in {"%", "pp", "pct", "percent", "percent_points"}
        or "margin" in fam
        or fam in {"nrr", "grr", "retention", "wacc"}
        or fam.endswith("_pct")
        or "share" in fam
    )
    if not is_pct:
        return v
    # Retention can exceed 1.0 (NRR 1.07); margins sit in 0–1 as ratios.
    if fam in {"nrr", "grr", "retention"} or "retention" in fam:
        return v * 100.0 if abs(v) <= 3.0 + 1e-9 else v
    if "margin" in fam or fam.endswith("_pct") or unt in {"%", "pp", "pct", "percent"}:
        return v * 100.0 if abs(v) <= 1.5 + 1e-9 else v
    return v


def sanitize_chart_label_paste(text: str) -> str:
    """Rewrite jammed CIM/slide chart chrome into readable clauses.

    Detects ALL-CAPS label runs (CONTRACT POTENTIAL / MODEL ASSUMPTION / …)
    mixed with home counts — never invents figures, only re-punctuates.
    """
    t = str(text or "")
    if not t:
        return t
    caps = re.findall(r"\b[A-Z]{3,}\b", t)
    chartish = bool(
        re.search(
            r"(?i)\b(?:CONTRACT\s+POTENTIAL|MODEL\s+ASSUMPTION|HOMES?\s+TODAY|"
            r"WAITLIST|HOMES?\s+BY\s+\d{4})\b",
            t,
        )
    )
    if not chartish and len(caps) < 4:
        return t
    out = t
    out = re.sub(r"(?i)\bOUR\s+MODEL\s+ASSUMPTION\b", "Model assumption:", out)
    out = re.sub(r"(?i)\bMODEL\s+ASSUMPTION\b", "Model assumption:", out)
    out = re.sub(r"(?i)\bCONTRACT\s+POTENTIAL\b", "Contract potential:", out)
    out = re.sub(r"(?i)\bWAITLIST\s*=\s*", "waitlist ", out)
    out = re.sub(r":\s*:", ": ", out)
    out = re.sub(
        r"(?i)\b([\d,]+)\s+HOMES?\s+TODAY\b",
        r"\1 homes today;",
        out,
    )
    out = re.sub(
        r"(?i)\b([\d,]+)\s+HOMES?\s+BY\s+(\d{4})\b",
        r"\1 homes by \2;",
        out,
    )
    # Drop residual ALL-CAPS chrome tokens (keep mixed-case / numbers / $).
    out = re.sub(r"\b[A-Z]{4,}(?:\s+[A-Z]{4,})+\b", " ", out)
    out = re.sub(r"\s{2,}", " ", out)
    out = re.sub(r"\s*;\s*", "; ", out)
    out = re.sub(r"\s*:\s*", ": ", out)
    out = out.strip(" ;.,")
    if out and out[-1] not in ".!?":
        out += "."
    return out


def sanitize_dc_contract_framing(text: str) -> str:
    """Structural cleanup for contract/homes framing — never invents deal-specific figures.

    Relabels dollars using cues already in the same string (FY…A / plan / projected).
    Does not inject baselines that are absent from the text.
    """
    t = str(text or "")
    if not t:
        return t
    t = re.sub(
        r"(?i)municipal\s+revenuely\b",
        "municipal revenue",
        t,
    )
    # Un-nest "homes ($XM (vs $YM …) revenue)" using the same figures in-text.
    t = re.sub(
        r"(?i)([\d,]+)\s*[-–—]\s*([\d,]+)\s+homes?\s*"
        r"\(\s*(\$[\d.]+M)\s*\(\s*vs\s*(\$[\d.]+M)[^)]*\)\s*revenue\s*\)",
        r"\1–\2 homes generating \3 to \4",
        t,
        count=1,
    )
    t = re.sub(
        r"(?i)(\$[\d.]+M)\s*\(\s*vs\s*(\$[\d.]+M)\s+full-contract\s+potential\s*\)\s*revenue",
        r"\1 to \2",
        t,
        count=1,
    )
    t = re.sub(
        r"(?i)generating\s+(\$[\d.]+M)\s*\(\s*vs\s*(\$[\d.]+M)\s+full-contract\s+potential\s*\)",
        r"generating \1 to \2",
        t,
        count=1,
    )
    # If the same string already carries a labeled FY…A / actual dollar AND an
    # unlabeled "~$XM revenue" beside homes, prefer the labeled actual phrase.
    actual = re.search(
        r"(?i)(\$[\d.]+M)\s*(?:\(?\s*)?(FY\d{4}A|FY\d{4}\s+actual)(?:\s+municipal\s+revenue)?",
        t,
    )
    if actual:
        labeled = actual.group(0).strip()
        if not re.search(r"(?i)municipal\s+revenue", labeled):
            labeled = f"{labeled} municipal revenue"
        t = re.sub(
            r"(?i)\(~?\$[\d.]+M\s+revenue\)",
            f"({labeled})",
            t,
            count=1,
        )
        t = re.sub(
            r"(?i)~?\$[\d.]+M\s+revenue(?!\s*\([^)]*FY)(?!\s+FY)",
            labeled,
            t,
            count=1,
        )
    return t


def _sanitize_ownership_totals(text: str) -> str:
    """Re-sum ownership lines from share quantities present in the text.

    Does not invent holders, titles, or totals from another deal. Thin one-holder
    lines stay thin unless the same string already carries the other components.
    """
    t = str(text or "")
    if not t:
        return t
    if not re.search(
        r"(?i)(?:Total evidenced|common equity|cap table|ownership|"
        r"shares?\s+outstanding|\d{1,3}(?:,\d{3}){2,})",
        t,
    ):
        return t
    from agetic_cdd_api.agent_document_company_background import (
        _canonicalize_cap_table_text,
    )

    fixed = _canonicalize_cap_table_text(t)
    return fixed if fixed else t


def bind_report_print_ctx(ctx: Any) -> Any:
    """Bind the active BuildContext so printers can recover truncated source strings."""
    _RECOVERY_CORPUS.clear()
    _RECOVERY_RESULT.clear()
    return _REPORT_PRINT_CTX.set(ctx)


def current_report_print_ctx() -> Any:
    return _REPORT_PRINT_CTX.get()


def _iter_recovery_strings(value: Any, *, depth: int = 0) -> Iterator[str]:
    if depth > 7 or value is None:
        return
    if isinstance(value, str):
        text = re.sub(r"\s+", " ", value).strip()
        if text:
            yield text
        return
    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_recovery_strings(item, depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_recovery_strings(item, depth=depth + 1)


def _ingest_recovery_text(text: str, seen: set[str], out: list[str]) -> None:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return
    if "…" in text or "\u2026" in text:
        head = re.split(r"…|\u2026", text, maxsplit=1)[0].strip(" -*\t")
        if head and len(head) >= 36 and head not in seen:
            seen.add(head)
            out.append(head)
        for part in re.split(r"(?<=[.!?])\s+", text):
            part = part.strip(" -*\t")
            if part and "…" not in part and len(part) >= 36 and part not in seen:
                seen.add(part)
                out.append(part)
        return
    if len(text) >= 36 and text not in seen:
        seen.add(text)
        out.append(text)
    for part in re.split(r"(?<=[.!?])\s+", text):
        part = part.strip(" -*\t")
        if part and "…" not in part and len(part) >= 36 and part not in seen:
            seen.add(part)
            out.append(part)


def _library_recovery_blobs(ctx: Any) -> Iterator[Any]:
    slug = str(getattr(ctx, "deal_slug", "") or "").strip()
    if not slug:
        return
    try:
        from agetic_cdd_api.services_deals import deals_root

        root = deals_root() / slug / "library" / "documents"
    except Exception:
        return
    if not root.is_dir():
        return
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        chunks = data.get("chunks")
        if isinstance(chunks, list) and chunks:
            for chunk in chunks:
                if isinstance(chunk, dict):
                    yield chunk.get("text")
                elif isinstance(chunk, str):
                    yield chunk
        elif data.get("excerpt"):
            yield data.get("excerpt")
        elif data.get("text"):
            yield data.get("text")


def recovery_corpus(ctx: Any) -> list[str]:
    if ctx is None:
        return []
    key = id(ctx)
    cached = _RECOVERY_CORPUS.get(key)
    if cached is not None:
        return cached
    seen: set[str] = set()
    out: list[str] = []
    outputs = getattr(ctx, "agent_outputs", None) or {}
    for agent in outputs.values():
        if not isinstance(agent, dict):
            continue
        blobs: list[Any] = [
            agent.get("findings"),
            agent.get("document"),
            agent.get("summary"),
            agent.get("spec"),
        ]
        for blob in blobs:
            for text in _iter_recovery_strings(blob):
                _ingest_recovery_text(text, seen, out)
    for blob in _library_recovery_blobs(ctx):
        for text in _iter_recovery_strings(blob):
            _ingest_recovery_text(text, seen, out)
    _RECOVERY_CORPUS[key] = out
    return out


def _repair_truncated_agent_slugs(text: str, ctx: Any | None) -> str:
    if ctx is None:
        return text
    outputs = getattr(ctx, "agent_outputs", None) or {}
    keys = [str(k) for k in outputs.keys() if "_" in str(k)]
    repaired = text
    for key in sorted(keys, key=len, reverse=True):
        for n in range(len(key) - 1, 11, -1):
            frag = key[:n]
            if frag in repaired and key not in repaired:
                repaired = repaired.replace(frag, key)
                break
    return repaired


def _close_truncated_brackets(text: str) -> str:
    return re.sub(r"\[([A-Za-z][A-Za-z0-9_ ]+)$", r"[\1]", str(text or "").rstrip())


def _is_sentence_stop(cand: str, index: int) -> bool:
    ch = cand[index]
    if ch in "!?":
        return True
    if ch != ".":
        return False
    prev = cand[index - 1] if index else ""
    nxt = cand[index + 1] if index + 1 < len(cand) else ""
    if prev.isdigit() and nxt.isdigit():
        return False
    if prev.isalpha() and nxt.isalpha():
        return False
    if prev.isupper() and (index < 2 or not cand[index - 2].isalpha()):
        return False
    if nxt and not nxt.isspace() and nxt not in {")", '"', "'", "]"}:
        return False
    token = re.search(r"([A-Za-z0-9/]+)$", cand[:index])
    last = token.group(1) if token else ""
    if last and ("/" in last or last.lower() in {"yr", "mo", "qtr", "approx"}):
        rest = cand[index + 1 :].lstrip()
        if rest and (rest[0].isalnum() or rest[0] in {"(", "$"}):
            return False
    return True


def _continue_truncated_clause(stem: str, cand: str) -> str:
    idx = cand.find(stem)
    if idx < 0:
        return ""
    end = idx + len(stem)
    while end < len(cand) and (cand[end].isalnum() or cand[end] in {"'", "’", "-"}):
        end += 1
    while end < len(cand):
        ch = cand[end]
        if _is_sentence_stop(cand, end):
            end += 1
            break
        if end > idx + len(stem) and cand[end - 1] == " " and ch.isupper():
            prev = cand[idx:end].rstrip()
            last = prev.split()[-1] if prev.split() else ""
            nxt_words = cand[end:].split()
            nxt = nxt_words[0] if nxt_words else ""
            nxt2 = nxt_words[1] if len(nxt_words) > 1 else ""
            nxt_core = re.sub(r"[^A-Za-z]", "", nxt)
            nxt2_core = re.sub(r"[^A-Za-z]", "", nxt2)
            last_core = last.strip(".,;:")
            if last_core.lower() in {
                "and", "or", "of", "the", "for", "to", "in", "on", "a", "an", "with",
                "through", "into", "onto", "from", "by", "until", "via", "across",
                "toward", "towards", "covering", "including",
            } or "/" in last_core or last_core.lower() in {"yr", "mo"}:
                pass
            elif (
                last
                and last[0].islower()
                and last[-1].islower()
                and nxt_core[:1].isupper()
                and bool(nxt_core[1:])
                and nxt_core[1:].islower()
                and (not nxt2_core or nxt2_core[0].islower())
            ):
                break
        end += 1
        if end - (idx + len(stem)) > 280:
            break
    return cand[idx:end].strip()


def _recovery_candidate_ok(cand: str) -> bool:
    text = str(cand or "")
    if not text or len(text) > 2500:
        return False
    if _RECOVERY_DUMP_RE.search(text):
        return False
    if re.search(r"(?i)(?:\*\*\s*sector\s*:|\*\*\s*geography\s*:|##\s+\d)", text):
        return False
    return True


def _clip_recovery_markup(text: str) -> str:
    cleaned = str(text or "")
    cleaned = re.split(r"\s+\*\*[A-Za-z][^*]{0,40}\*\*", cleaned, maxsplit=1)[0]
    cleaned = re.split(r"\s+##\s+\d", cleaned, maxsplit=1)[0]
    cleaned = re.sub(
        r"(?i)\s+Sector:\s*\S+(?:\s+Geography:\s+\S+)?(?:\s+##\s*\d+\.?)?.*$",
        "",
        cleaned,
    )
    return cleaned.strip(" -;")


def _unclosed_print_cut(text: str) -> bool:
    """True when a printed clause stops inside an open parenthesis or decimal."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return False
    if raw.count("(") > raw.count(")") or raw.count("[") > raw.count("]"):
        return True
    return bool(re.search(r"[,(\[]\s*\$?\d+(?:\.\d+)?\.?$", raw))


def _period_terminated_cut(text: str) -> bool:
    """True when a trailing period hides a dangling or unclosed print cut."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return False
    stem = raw.rstrip(" .!?")
    if _unclosed_print_cut(raw) or _unclosed_print_cut(stem):
        return True
    if _DANGLING_END_RE.search(stem) or _INTERNAL_GAP_RE.search(raw):
        return True
    return False


def _stored_sentence_continues(stem: str, corpus: list[str]) -> bool:
    """True when a stored sentence keeps going after this printed stem."""
    raw = re.sub(r"\s+", " ", str(stem or "")).strip().rstrip(" .")
    if len(raw) < 28 or not corpus:
        return False
    last = raw.split()[-1]
    last_core = last.strip(").]")
    suspicious = (
        last_core.lower() in {"through", "yr", "ton/yr"}
        or last.endswith(")")
        or "/" in last_core
    )
    if not suspicious:
        return False
    for cand in corpus:
        idx = cand.find(raw)
        if idx < 0:
            continue
        rest = cand[idx + len(raw) :].lstrip()
        if rest.startswith("."):
            rest = rest[1:].lstrip()
        if rest and (rest[0].isalnum() or rest[0] in {"(", "$"}):
            return True
    return False


def _midword_print_cut(stem: str, corpus: list[str]) -> bool:
    """True when the last token is a prefix of a longer stored word."""
    raw = re.sub(r"\s+", " ", str(stem or "")).strip()
    if not raw or not corpus:
        return False
    last = raw.split()[-1]
    if len(last) < 4 or not last.isalpha():
        return False
    complete = False
    continued = False
    for cand in corpus:
        idx = cand.find(raw)
        if idx < 0:
            continue
        nxt = cand[idx + len(raw) : idx + len(raw) + 1]
        if not nxt or not nxt.isalpha():
            complete = True
        elif nxt.isalpha():
            continued = True
    return continued and not complete


def _recover_gapped_clause(stem: str, corpus: list[str]) -> str:
    """Fill a printed clause that skips the object after a preposition."""
    raw = re.sub(r"\s+", " ", str(stem or "")).strip()
    if not raw or not _INTERNAL_GAP_RE.search(raw) or not corpus:
        return ""
    stem_words = re.findall(r"[A-Za-z0-9$%+-]+", raw.lower())
    if len(stem_words) < 4:
        return ""
    best = ""
    for cand in corpus:
        if len(cand) > 2500 or _RECOVERY_DUMP_RE.search(cand):
            continue
        for sentence in _recovery_sentence_candidates(cand):
            if len(sentence) > 420 or _RECOVERY_DUMP_RE.search(sentence):
                continue
            words = re.findall(r"[A-Za-z0-9$%+-]+", sentence.lower())
            cursor = 0
            matched = 0
            for word in words:
                if cursor < len(stem_words) and word == stem_words[cursor]:
                    cursor += 1
                    matched += 1
            if cursor < len(stem_words) or len(sentence) <= len(raw) + 3:
                continue
            cleaned = sentence if sentence.endswith((".", "!", "?")) else sentence.rstrip(" ,;") + "."
            if len(cleaned) > len(best):
                best = cleaned
    return best


def _restates_stem(stem: str, cand: str) -> bool:
    """True when recovery would paste the same clause back under a second label."""
    needle = re.sub(r"\s+", " ", str(stem or "")).strip().rstrip(" .")
    hay = re.sub(r"\s+", " ", str(cand or "")).strip()
    if len(needle) < 24 or not hay:
        return False
    if hay.lower().count(needle.lower()) >= 2:
        return True
    return bool(
        re.search(
            re.escape(needle) + r"\s+[—–-]\s+[^:]{3,48}:\s+" + re.escape(needle),
            hay,
            flags=re.I,
        )
    )


def collapse_restated_label(text: str) -> str:
    """Drop a trailing restatement such as 'X — Competitive moat: X'."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    match = re.match(
        r"^(.+?)\s+[—–-]\s+[^:]{3,48}:\s+\1\.?$",
        raw,
        flags=re.I,
    )
    if match:
        kept = match.group(1).strip()
        if kept and not kept.endswith((".", "!", "?")):
            kept = kept.rstrip(" ,;") + "."
        return collapse_repeated_clauses(kept)
    return collapse_repeated_clauses(raw)


def collapse_repeated_clauses(text: str) -> str:
    """Keep the first copy of a clause that is restated after an em dash."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if "—" not in raw and "–" not in raw:
        return raw
    parts = [part.strip(" .") for part in re.split(r"\s+[—–]\s+", raw) if part.strip(" .")]
    if len(parts) < 2:
        return raw
    kept: list[str] = []
    seen: set[str] = set()
    for part in parts:
        key = part
        for _ in range(3):
            key = re.sub(r"(?i)^(hypothesis|competitive moat)\s*:\s*", "", key).strip()
        key = re.sub(r"\s+", " ", key).lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(part)
    if len(kept) == len(parts):
        return raw
    out = " — ".join(kept)
    if raw.endswith((".", "!", "?")) and not out.endswith((".", "!", "?")):
        out += raw[-1]
    return out


def polish_printed_insight(text: str) -> str:
    """Last-pass printer cleanup after recovery may restore stored chrome."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return t
    try:
        from agetic_cdd_api.services_metric_hygiene import (
            drop_bracket_agent_tags,
            humanize_missing_kpi_phrase,
            humanize_status_tokens,
            scrub_insight_text,
        )

        t = humanize_status_tokens(t)
        t = drop_bracket_agent_tags(t)
        t = humanize_missing_kpi_phrase(t)
    except Exception:
        t = re.sub(r"\bNOT_PROVIDED\b", "Not provided in VDR", t)
    t = re.sub(
        r"(?i)\bthe\s+n/?a\s*\(data room did not provide it\)\s+market sustains growth"
        r"(?:\s+at or above\s+[\d.]+%\s+cagr)?",
        "Market growth is N/A (data room did not provide it)",
        t,
    )
    try:
        from agetic_cdd_api.services_metric_hygiene import scrub_insight_text

        t = scrub_insight_text(t) or t
    except Exception:
        pass
    try:
        from agetic_cdd_api.report_market_deck import humanize_agent_slugs

        t = humanize_agent_slugs(t)
    except Exception:
        pass
    t = collapse_pipe_cells(t)
    t = collapse_restated_label(t)
    t = re.sub(r"(?i)\bTest\s+(?:PASS|FAIL|UNTESTED|INCONCLUSIVE)\s*:\s*", "", t)
    t = re.sub(r"\(\s*\)", "", t)
    return re.sub(r"\s{2,}", " ", t).strip()


def collapse_pipe_cells(text: str) -> str:
    """Turn leaked table-cell pipes into readable clauses."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    raw = re.sub(r"\s*\|\s*(Counter:)", r". \1", raw)
    if raw.count("|") < 2:
        return raw
    parts = [part.strip() for part in re.split(r"\s*\|\s*", raw) if part.strip()]
    if len(parts) < 2:
        return raw
    rebuilt: list[str] = []
    idx = 0
    while idx < len(parts):
        label = parts[idx]
        nxt = parts[idx + 1] if idx + 1 < len(parts) else ""
        if (
            nxt
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9 /&'-]{1,40}", label)
            and not re.search(r"[.!?]$", label)
            and len(label.split()) <= 6
        ):
            rebuilt.append(f"{label}: {nxt}")
            idx += 2
            continue
        rebuilt.append(label)
        idx += 1
    out: list[str] = []
    for piece in rebuilt:
        cleaned = piece.strip(" .")
        if not cleaned:
            continue
        if not cleaned.endswith((".", "!", "?")):
            cleaned += "."
        out.append(cleaned)
    return " ".join(out) if out else raw


def _recovery_needles(stem: str) -> tuple[str, ...]:
    raw = re.sub(r"\s+", " ", str(stem or "")).strip()
    needles: list[str] = []
    if len(raw) >= 16:
        needles.append(raw[:32])
        if len(raw) > 32:
            needles.append(raw[-32:])
    elif raw:
        needles.append(raw)
    return tuple(needles)


def _candidate_may_recover(stem: str, cand: str) -> bool:
    needles = _recovery_needles(stem)
    if not needles:
        return False
    return any(needle in cand for needle in needles)


def _best_recovery(stem: str, corpus: list[str]) -> str:
    best = ""
    if len(stem) < 24:
        return ""
    for cand in corpus:
        if (
            not _candidate_may_recover(stem, cand)
            or not _recovery_candidate_ok(cand)
            or _restates_stem(stem, cand)
        ):
            continue
        if cand.startswith(stem) and len(cand) > len(stem) + 4 and len(cand) > len(best):
            best = cand
    if best:
        hit = _continue_truncated_clause(stem, best)
        if hit and len(hit) > len(stem) + 3:
            return hit
        if len(best) <= 420:
            return best
        return hit or best
    tail = re.split(r"(?<![A-Z])\.\s+", stem)[-1].strip()
    if len(tail) >= 24:
        for cand in corpus:
            if (
                not _candidate_may_recover(tail, cand)
                or not _recovery_candidate_ok(cand)
                or _restates_stem(tail, cand)
            ):
                continue
            if cand.startswith(tail) and len(cand) > len(tail) + 4 and len(cand) > len(best):
                best = cand
        if best:
            clipped = _continue_truncated_clause(tail, best)
            if not clipped or len(clipped) <= len(tail) + 3:
                clipped = best if len(best) <= 420 else (clipped or best)
            head = stem[: len(stem) - len(tail)].rstrip()
            return f"{head} {clipped}".strip() if head else clipped
    continued = ""
    for cand in corpus:
        if (
            not _candidate_may_recover(stem, cand)
            or not _recovery_candidate_ok(cand)
            or _restates_stem(stem, cand)
        ):
            continue
        hit = _continue_truncated_clause(stem, cand)
        if len(hit) > len(continued):
            continued = hit
    if continued and len(continued) > len(stem) + 3:
        return continued
    suffix = stem[-56:] if len(stem) >= 56 else ""
    if suffix and " " in suffix:
        suffix = suffix[suffix.find(" ") + 1 :]
    if suffix:
        for cand in corpus:
            if (
                suffix not in cand
                or not _recovery_candidate_ok(cand)
                or _restates_stem(stem, cand)
            ):
                continue
            idx = cand.find(suffix)
            if idx < 0:
                continue
            tail = _continue_truncated_clause(suffix, cand)
            if not tail:
                continue
            prefix = stem[: len(stem) - len(suffix)]
            hit = (prefix + tail).strip()
            if len(hit) > len(continued):
                continued = hit
    return continued


_ELLIPSIS_RE = re.compile(r"(?:…|\u2026|\.\.\.)+")
_DANGLING_END_RE = re.compile(
    r"(?i)\b(from|to|of|at|in|into|onto|upon|across|for|with|by|and|or|than|"
    r"until|unless|toward|towards|via|covering|including)\s*$"
)
_INTERNAL_GAP_RE = re.compile(
    r"(?i)\b(from|to|of|with|for)\s+(could|would|will|may|can|shall|might)\b"
)
_RECOVERY_STOP = {
    "from", "into", "onto", "over", "under", "with", "that", "this",
    "than", "then", "when", "were", "been", "have", "has", "had",
    "will", "would", "could", "should", "across", "after", "before",
}
_RECOVERY_DUMP_RE = re.compile(
    r"(?i)("
    r"questions and inputs required"
    r"|records:\s"
    r"|qa\s*pass"
    r"|mandatory_pre_decision"
    r"|---\s*##"
    r"|\*\*"
    r"|class:\s*`?"
    r"|agent:\s*`?"
    r")"
)


def _token_root(word: str) -> str:
    token = re.sub(r"[^a-z]", "", str(word or "").lower())
    for suffix in ("ing", "ed", "es", "s"):
        if token.endswith(suffix) and len(token) > len(suffix) + 3:
            return token[: -len(suffix)]
    return token


def _recovery_topic_keys(text: str) -> list[str]:
    """Content-word roots used to match a dangling clause to a stored sentence."""
    keys: list[str] = []
    for word in re.findall(r"[A-Za-z]{4,}", str(text or "")):
        root = _token_root(word)
        if not root or root in _RECOVERY_STOP or word.lower() in _RECOVERY_STOP:
            continue
        if root not in keys:
            keys.append(root)
    return keys[-2:]


def _recovery_sentence_candidates(text: str) -> list[str]:
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return []
    parts = [part.strip() for part in re.split(r"(?<=[.!?])\s+", raw) if part.strip()]
    return parts or [raw]


def _complete_dangling_clause(stem: str, corpus: list[str]) -> str:
    """Finish a clause that stops on a preposition, using a stored numbered sentence."""
    raw = re.sub(r"\s+", " ", str(stem or "")).strip()
    if not raw or not _DANGLING_END_RE.search(raw):
        return ""
    head = _DANGLING_END_RE.sub("", raw).rstrip(" ,;")
    keys = _recovery_topic_keys(head)
    if not keys:
        return ""
    best = ""
    best_score = (-1, 0, 0)
    for cand in corpus:
        if len(cand) > 2500 or _RECOVERY_DUMP_RE.search(cand):
            continue
        for sentence in _recovery_sentence_candidates(cand):
            if len(sentence) > 420:
                continue
            if not re.search(r"\d", sentence) and not sentence.lower().startswith(head.lower()[:24]):
                continue
            if _RECOVERY_DUMP_RE.search(sentence) or sentence.count("|") >= 2:
                continue
            roots = {_token_root(word) for word in re.findall(r"[A-Za-z]{4,}", sentence)}
            overlap = sum(1 for key in keys if key in roots)
            if overlap < len(keys):
                continue
            cleaned = sentence if sentence.endswith((".", "!", "?")) else sentence.rstrip(" ,;") + "."
            if cleaned.lower().rstrip(".") in raw.lower() or raw.lower().rstrip(".") in cleaned.lower():
                continue
            score = (overlap, -abs(len(cleaned) - 120), -len(cleaned))
            if score > best_score:
                best = cleaned
                best_score = score
    if not best:
        return ""
    if head and best.lower().rstrip(".") in raw.lower():
        return ""
    if head and not best.lower().startswith(head.lower()[:24]):
        joined = f"{head}. {best}".strip()
        if joined.lower().count(best.lower().rstrip(".")) > 1:
            return ""
        return joined
    return best


def _close_incomplete_clause(text: str) -> str:
    cleaned = _ELLIPSIS_RE.sub("", str(text or "")).strip()
    cleaned = re.sub(r"\(DOC:\s*$", "", cleaned).rstrip(" (")
    if cleaned and not cleaned.endswith((".", "!", "?", ":")):
        cleaned = cleaned.rstrip(" ,;") + "."
    return cleaned


def _recover_one_clause(text: str, ctx: Any | None, *, split_label: bool = True) -> str:
    """Recover a single truncated clause from stored sources."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return raw
    owner = ""
    owner_match = re.search(r"(\s*[·•]\s*Owner:\s+.+)$", raw, flags=re.I)
    if owner_match:
        owner = owner_match.group(1)
        raw = raw[: owner_match.start()].rstrip(" ·•")
    truncated = bool(_ELLIPSIS_RE.search(raw)) or bool(
        re.search(r"\[[a-z][a-z0-9_]*$", raw.rstrip(" .*"))
    )
    incomplete = (
        _unclosed_print_cut(raw)
        or _period_terminated_cut(raw)
        or bool(re.search(r"(?i)\bbecause\s*$", raw.rstrip(" .")))
    )
    prefix = ""
    body = raw
    labelled = re.match(r"^([^:]{1,80}):\s+(.*)$", raw) if split_label else None
    if labelled and (". " in labelled.group(1) or len(labelled.group(1)) > 24):
        labelled = None
    if labelled:
        prefix = labelled.group(1) + ": "
        body = labelled.group(2)
    stem = _ELLIPSIS_RE.sub("", body).rstrip(" .")
    stem = re.sub(r"\s*\[[a-z][a-z0-9_]*\]?$", "", stem).rstrip(" .")
    stem = re.sub(r"\(DOC:\s*$", "", stem).rstrip(" (")
    corpus = recovery_corpus(ctx) if ctx is not None else []
    midword = _midword_print_cut(stem, corpus)
    continued = _stored_sentence_continues(stem, corpus)
    incomplete = incomplete or continued
    finished = (
        str(body).rstrip().endswith((".", "!", "?"))
        and not incomplete
        and not midword
    )
    dangling = (not finished) and (
        bool(_DANGLING_END_RE.search(stem)) or incomplete or midword
    )
    needs = truncated or dangling or incomplete or midword or (
        len(stem) >= 40 and not finished
    )
    if not needs or len(stem) < 28:
        closed = raw if not truncated else _close_incomplete_clause(raw)
        return (closed + owner).strip() if owner else closed
    if ctx is None:
        closed = _close_incomplete_clause(raw) if truncated or incomplete else raw
        return (closed + owner).strip() if owner else closed
    best = _best_recovery(stem, corpus)
    if not best:
        best = _recover_gapped_clause(stem, corpus)
    cleaned = _close_incomplete_clause(raw) if truncated or incomplete else raw
    cleaned = _close_truncated_brackets(_repair_truncated_agent_slugs(cleaned, ctx))
    recovered = ""
    if best and len(best) > len(stem) + 3:
        recovered = best
        if prefix and not recovered.lower().startswith(prefix.strip().lower()):
            recovered = prefix + recovered
    still_dangling = bool(
        _DANGLING_END_RE.search(_ELLIPSIS_RE.sub("", recovered or stem).rstrip(" ."))
    )
    if (not recovered or still_dangling) and (dangling or incomplete or still_dangling):
        dangling_hit = _complete_dangling_clause(stem, corpus)
        if dangling_hit and len(dangling_hit) > len(stem) + 3:
            recovered = dangling_hit
            if prefix and not recovered.lower().startswith(prefix.strip().lower()):
                recovered = prefix + recovered
    if recovered:
        recovered = _close_truncated_brackets(_repair_truncated_agent_slugs(recovered, ctx))
        recovered = _clip_recovery_markup(_ELLIPSIS_RE.sub("", recovered).strip())
        recovered = collapse_restated_label(recovered)
        if recovered and not recovered.endswith((".", "!", "?")):
            recovered = recovered.rstrip(" ,;") + "."
        if recovered and len(recovered) > len(_ELLIPSIS_RE.sub("", stem)):
            return (recovered + owner).strip() if owner else recovered
    if labelled and split_label:
        retried = _recover_one_clause(raw, ctx, split_label=False)
        if retried and len(retried) > len(raw) + 3:
            return (retried + owner).strip() if owner else retried
    if truncated or incomplete or _DANGLING_END_RE.search(stem):
        closed = _close_incomplete_clause(prefix + stem if prefix else stem)
        return (closed + owner).strip() if owner else closed
    return (cleaned + owner).strip() if owner else cleaned


def recover_truncated_report_text(text: str, ctx: Any | None = None) -> str:
    """Replace a printer-truncated analysis string with a longer stored source sentence."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return raw
    ctx = ctx if ctx is not None else current_report_print_ctx()
    cache_key = (id(ctx), raw) if ctx is not None else None
    if cache_key is not None:
        cached = _RECOVERY_RESULT.get(cache_key)
        if cached is not None:
            return cached
    recovered = _recover_truncated_report_text_uncached(raw, ctx)
    if cache_key is not None:
        _RECOVERY_RESULT[cache_key] = recovered
        if recovered and recovered != raw:
            _RECOVERY_RESULT[(id(ctx), recovered)] = recovered
    return recovered


def _recover_truncated_report_text_uncached(text: str, ctx: Any | None) -> str:
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    raw = _close_truncated_brackets(_repair_truncated_agent_slugs(raw, ctx))
    match = _ELLIPSIS_RE.search(raw)
    if match and raw[match.end() :].strip():
        head = raw[: match.start()].rstrip()
        tail = raw[match.end() :].strip()
        recovered_head = _recover_one_clause((head + "…") if head else raw, ctx)
        recovered_tail = recover_truncated_report_text(tail, ctx)
        if recovered_head and recovered_tail:
            if not recovered_head.endswith((".", "!", "?", ":")):
                recovered_head = recovered_head.rstrip(" ,;") + "."
            return f"{recovered_head} {recovered_tail}".strip()
        return recovered_head or recovered_tail or _close_incomplete_clause(raw)
    if _ELLIPSIS_RE.search(raw) and len(_ELLIPSIS_RE.findall(raw)) >= 2:
        parts = [part.strip() for part in _ELLIPSIS_RE.split(raw)]
        recovered: list[str] = []
        last = len(parts) - 1
        for idx, part in enumerate(parts):
            if not part:
                continue
            piece = part + ("…" if idx < last or not part.endswith((".", "!", "?")) else "")
            recovered.append(_recover_one_clause(piece, ctx))
        out = ""
        for piece in recovered:
            if not piece:
                continue
            if out and not out.endswith((".", "!", "?", ":")):
                out += "."
            out = f"{out} {piece}".strip()
        return out or _close_incomplete_clause(raw)
    return _recover_one_clause(raw, ctx)


def sanitize_report_prose(
    text: str,
    *,
    company: str | None = None,
    sources: list[Any] | None = None,
) -> str:
    """Stable report-time cleanup for DC framing, boilerplate, entity suffixes, cites."""
    t = str(text or "")
    if not t:
        return t
    company = company or _REPORT_COMPANY.get()
    cite_sources = sources if sources is not None else _REPORT_SOURCES.get()
    try:
        from agetic_cdd_api.services_metric_hygiene import scrub_insight_text

        t = scrub_insight_text(t)
    except Exception:
        pass
    if not t:
        return t
    t = strip_corporate_boilerplate(t)
    t = strip_unsupported_entity_suffixes(t, company=company)
    # Keep ledger Job Titles when present in the text; do not invent them.
    t = sanitize_chart_label_paste(t)
    t = sanitize_dc_contract_framing(t)
    t = _sanitize_ownership_totals(t)
    t = upgrade_generic_doc_cites(t, cite_sources)
    # Ownership finding already leads with "Total evidenced…" — drop redundant label
    t = re.sub(
        r"(?i)^(Ownership:\s*)+(Total evidenced common equity/option shares:)",
        r"\2",
        t,
    )
    t = re.sub(
        r"(?i)(Total evidenced common equity/option shares:[^.]*\.)\s*"
        r"(?:Ownership:\s*)?Total evidenced common equity/option shares:[^.]*\.\s*",
        r"\1 ",
        t,
    )
    # Collapse repeated gap notes from re-sanitize loops.
    t = re.sub(
        r"(?i)(\s*Stated common outstanding:\s*[\d,]+\.)(?:\s*Stated common outstanding:\s*[\d,]+\.)+",
        r"\1",
        t,
    )
    t = re.sub(
        r"(?i)(\s*Attributed certificates sum to [\d,]+ \(stated common outstanding [\d,]+\).)"
        r"(?:\s*Attributed certificates sum to [\d,]+ \(stated common outstanding [\d,]+\).)+",
        r"\1",
        t,
    )
    t = collapse_pipe_cells(t)
    t = collapse_restated_label(t)
    return re.sub(r"\s{2,}", " ", t).strip()


def _recover_legal_name(raw: Any) -> str | None:
    """Pull a clean legal name out of company-background / CIM paste fields."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = re.search(r"Legal\s+Name\s+(.+?)(?:\s+CIN\b|\s+Founded\b|\s+Parameter\b|$)", text, re.I)
    if m:
        name = _clean_legal_name(m.group(1))
        if name:
            return name
    cleaned = _clean_legal_name(text)
    if cleaned and len(cleaned) <= 90 and "parameter" not in cleaned.lower() and "insight snapshot" not in cleaned.lower():
        return cleaned
    return None


def _agent_text_blob(agent: dict[str, Any], *, limit: int = 4000) -> str:
    bits: list[str] = []
    for key in ("summary", "agentName", "target_company"):
        val = agent.get(key)
        if isinstance(val, str) and val.strip():
            bits.append(val)
    spec = agent.get("spec") if isinstance(agent.get("spec"), dict) else {}
    for k, v in list(spec.items())[:40]:
        if isinstance(v, str) and v.strip():
            bits.append(v)
        elif isinstance(v, (int, float)):
            bits.append(f"{k}={v}")
        elif isinstance(v, dict):
            bits.append(json.dumps(v, default=str)[:400])
        elif isinstance(v, list):
            bits.append(json.dumps(v[:8], default=str)[:600])
    for item in (agent.get("findings") or [])[:12]:
        if isinstance(item, str):
            bits.append(item)
        elif isinstance(item, dict):
            bits.append(str(item.get("finding") or item.get("note") or item.get("name") or ""))
    blob = "\n".join(bits)
    return blob[:limit]


def _agent_spec(agent: dict[str, Any]) -> dict[str, Any]:
    s = agent.get("spec")
    return s if isinstance(s, dict) else {}


@dataclass
class DealProfile:
    """Lightweight deal profile assembled during the ``profile`` stage."""
    deal_slug: str
    company: str = ""
    sector: str = "generic"
    years: list[int] = field(default_factory=list)
    metrics: list[str] = field(default_factory=list)
    has_segments: bool = False
    has_pricing: bool = False
    has_acquisitions: bool = False


@dataclass
class BuildContext:
    """Mutable context threaded through the build pipeline."""
    deal_slug: str
    report_type: str
    profile: DealProfile | None = None
    storyline: list[StorylineSection] = field(default_factory=list)
    sources: dict[str, Any] = field(default_factory=dict)
    agent_outputs: dict[str, Any] = field(default_factory=dict)
    artifact_path: str | None = None
    # Optional PDF twin (e.g. FDD Report writes DOCX + PDF).
    pdf_artifact_path: str | None = None


def _evt(stage: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"stage": stage, "message": message, "t": time.time(), **extra}


def _resolve_agent_output(
    agent_outputs: dict[str, Any], key: str
) -> tuple[str, dict[str, Any]]:
    """Return (resolved_key, payload) for a storyline agent slug."""
    for cand in _AGENT_OUTPUT_ALIASES.get(key, (key,)):
        data = agent_outputs.get(cand)
        if isinstance(data, dict) and data:
            return cand, data
    data = agent_outputs.get(key)
    return key, data if isinstance(data, dict) else {}


def _agent_source_files(agent: dict[str, Any], *, limit: int = 8) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    spec = agent.get("spec") if isinstance(agent.get("spec"), dict) else {}
    for s in list(agent.get("sources") or []) + list(spec.get("sources") or []):
        if isinstance(s, str) and s.strip() and s not in seen:
            seen.add(s)
            files.append(s)
        if len(files) >= limit:
            break
    return files


def _data_room_inventory(deal_slug: str) -> dict[str, Any]:
    """Union of on-disk VDR uploads + library / evidence-graph document names."""
    deal_dir = deals_root() / deal_slug
    names: set[str] = set()

    docs_dir = deal_dir / "documents"
    if docs_dir.is_dir():
        for f in docs_dir.iterdir():
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in _VDR_SUFFIXES:
                names.add(f.name)

    idx_path = deal_dir / "library" / "index.json"
    if idx_path.exists():
        try:
            idx = json.loads(idx_path.read_text())
            for doc in idx.get("documents") or []:
                if isinstance(doc, dict):
                    name = doc.get("filename") or doc.get("name") or doc.get("original_name")
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip())
                elif isinstance(doc, str) and doc.strip():
                    names.add(doc.strip())
        except (json.JSONDecodeError, OSError):
            pass

    eg_path = deal_dir / "library" / "evidence_graph.json"
    if eg_path.exists():
        try:
            eg = json.loads(eg_path.read_text())
            vdr = eg.get("vdr")
            if isinstance(vdr, list):
                for name in vdr:
                    if isinstance(name, str) and name.strip():
                        names.add(name.strip())
        except (json.JSONDecodeError, OSError):
            pass

    files = sorted(names)
    stubs = [f for f in files if _VDR_POINTER_RE.search(Path(f).name)]
    return {
        "count": len(files),
        "files": files,
        "stub_count": len(stubs),
        "content_count": len(files) - len(stubs),
    }


class ReportBuilder(ABC):
    """Base class for all report builders.

    Subclasses MUST implement:
    - ``build_sections(ctx)`` — populate section content from agent outputs.
    - ``export_artifact(ctx)`` — write the final file and return its path.
    """

    report_type: str

    def __init__(self, deal_slug: str, report_type: str | None = None):
        self.deal_slug = deal_slug
        self.report_type = report_type or getattr(self, "report_type", "")
        self.ctx = BuildContext(deal_slug=deal_slug, report_type=self.report_type)

    # ------------------------------------------------------------------
    # Stage hooks — subclasses may override for richer behaviour
    # ------------------------------------------------------------------

    def discover_workflows(self) -> dict[str, Any]:
        """Read available pipeline agent outputs from the deal's outputs dir."""
        outputs_dir = deals_root() / self.deal_slug / "outputs"
        agents: list[str] = []
        agent_data: dict[str, Any] = {}
        if outputs_dir.is_dir():
            for f in sorted(outputs_dir.glob("*.json")):
                key = f.stem
                agents.append(key)
                try:
                    agent_data[key] = json.loads(f.read_text())
                except (json.JSONDecodeError, OSError):
                    agent_data[key] = {}
        self.ctx.agent_outputs = agent_data
        return {"agents": agents, "count": len(agents)}

    def ingest_data_room(self) -> dict[str, Any]:
        """Reads VDR documents and returns inventory counts."""
        inv = _data_room_inventory(self.deal_slug)
        return {"docs": inv["count"], "files": inv["files"]}

    def build_profile(self) -> DealProfile:
        """Assemble a lightweight company profile from available data."""
        deal_dir = deals_root() / self.deal_slug
        profile = DealProfile(deal_slug=self.deal_slug)

        idx_path = deal_dir / "library" / "index.json"
        if idx_path.exists():
            try:
                idx = json.loads(idx_path.read_text())
                profile.company = idx.get("company", idx.get("name", self.deal_slug))
                profile.sector = resolve_sector(str(idx.get("sector") or "generic"))
            except (json.JSONDecodeError, OSError):
                pass

        # Prefer deal-row metadata when the library index is thin / placeholder.
        try:
            from sqlalchemy import select

            from agetic_cdd_api.db import SessionLocal
            from agetic_cdd_api.models import Deal

            db = SessionLocal()
            try:
                deal = db.scalar(select(Deal).where(Deal.slug == self.deal_slug))
                if deal is not None:
                    if deal.company and (
                        not profile.company or _is_placeholder_company(profile.company, self.deal_slug)
                    ):
                        profile.company = deal.company
                    if deal.sector and (
                        not profile.sector or profile.sector == "generic"
                    ):
                        profile.sector = resolve_sector(deal.sector)
            finally:
                db.close()
        except Exception:
            pass

        if not self.ctx.agent_outputs:
            self.discover_workflows()

        # Recover legal name when the deal card still says Test2 / slug.
        bg = self.ctx.agent_outputs.get("company_background")
        if isinstance(bg, dict):
            legal = _recover_legal_name(_agent_spec(bg).get("legal_name"))
            if legal and _is_placeholder_company(profile.company, self.deal_slug):
                profile.company = legal

        # Infer sector from market / thesis corpus when still generic — and override
        # weak/wrong deal-card sectors when compost/organics evidence is decisive.
        corpus_parts: list[str] = []
        if profile.company:
            corpus_parts.append(str(profile.company))
        inv = _data_room_inventory(self.deal_slug)
        corpus_parts.extend(inv.get("files") or [])
        for key in (
            "market_definition",
            "market_volume_and_growth",
            "strategic_direction",
            "company_background",
            "demand_drivers",
            "ic_synthesis",
            "deal_context_and_objectives",
        ):
            agent = self.ctx.agent_outputs.get(key)
            if isinstance(agent, dict) and agent:
                corpus_parts.append(_agent_text_blob(agent))
        inferred = _infer_sector_from_text("\n".join(corpus_parts))
        if inferred != "generic":
            # Never keep finserv/generic when VDR/company clearly say organics.
            if (
                not profile.sector
                or profile.sector == "generic"
                or (inferred == "waste_organics" and profile.sector in {"finserv", "saas", "generic"})
            ):
                profile.sector = inferred

        hist = self.ctx.agent_outputs.get("historical_performance", {})
        if isinstance(hist, dict):
            metrics = hist.get("metrics")
            if not isinstance(metrics, dict):
                metrics = _agent_spec(hist).get("metrics")
            profile.metrics = list(metrics.keys()) if isinstance(metrics, dict) else []

        if not profile.company:
            profile.company = self.deal_slug
        if not profile.sector:
            profile.sector = "generic"

        self.ctx.profile = profile
        return profile

    def resolve_storyline(self) -> list[StorylineSection]:
        """Return the default storyline (callers may have set a custom one)."""
        if not self.ctx.storyline:
            self.ctx.storyline = default_storyline(self.report_type)
        return self.ctx.storyline

    @abstractmethod
    def build_sections(self, ctx: BuildContext) -> Iterator[dict[str, Any]]:
        """Populate report content section-by-section, yielding SSE events."""
        ...

    @abstractmethod
    def export_artifact(self, ctx: BuildContext) -> str:
        """Write the export file and return its path relative to deal folder."""
        ...

    # ------------------------------------------------------------------
    # Build sources summary (for Sources tab)
    # ------------------------------------------------------------------

    def build_sources(self) -> dict[str, Any]:
        storyline = self.ctx.storyline or self.resolve_storyline()
        if not self.ctx.agent_outputs:
            self.discover_workflows()

        inv = _data_room_inventory(self.deal_slug)
        agent_keys = all_source_agents(storyline)
        cited: list[str] = []
        cited_seen: set[str] = set()
        sections_detail: list[dict[str, Any]] = []

        for s in storyline:
            if not s.included:
                continue
            section_files: list[str] = []
            section_seen: set[str] = set()
            decision_chain: list[dict[str, Any]] = []
            for key in s.agents:
                resolved_key, agent = _resolve_agent_output(self.ctx.agent_outputs, key)
                files = _agent_source_files(agent)
                for f in files:
                    if f not in section_seen:
                        section_seen.add(f)
                        section_files.append(f)
                    if f not in cited_seen:
                        cited_seen.add(f)
                        cited.append(f)
                decision_chain.append(
                    build_agent_decision_chain(
                        agent_key=key,
                        resolved_key=resolved_key,
                        agent=agent,
                        source_files=files,
                    )
                )
            sections_detail.append({
                "title": s.title,
                "agents": s.agents,
                "source_files": section_files[:12],
                "decision_chain": decision_chain,
            })

        # Live chip is "data-room files". Prefer on-disk/index inventory; if agents
        # cite additional VDR filenames not present locally, include them so the
        # Sources tab reflects what the workflow actually grounded on.
        data_room_names = set(inv["files"])
        for f in cited:
            if Path(f).suffix.lower() in _VDR_SUFFIXES:
                data_room_names.add(Path(f).name if "/" in f else f)
        data_room_files = sorted(data_room_names)

        sources = {
            "data_room_files": len(data_room_files) or inv["count"],
            "files": data_room_files or inv["files"],
            "cited_files": cited,
            "cited_file_count": len(cited),
            "web_research": False,
            "workflow_agents": len(agent_keys),
            "agent_keys": agent_keys,
            "sections": sections_detail,
            "analyst_document": False,
        }
        self.ctx.sources = sources
        return sources

    # ------------------------------------------------------------------
    # Main generation loop — yields SSE event dicts
    # ------------------------------------------------------------------

    def generate(self) -> Iterator[dict[str, Any]]:
        """Run the full generation pipeline, yielding SSE events."""

        start_report(self.deal_slug, self.report_type)

        try:
            # 1. workflows
            wf = self.discover_workflows()
            yield _evt("workflows", f"workflow output found: {wf['count']} agent(s)",
                       level="info", workflows={"ran": True, **wf})

            # 1b. Cross-pack consistency + IC brief (soft — never blocks export)
            consistency_summary: dict[str, Any] | None = None
            try:
                from agetic_cdd_api.services_export_consistency import (
                    run_export_consistency,
                )
                from agetic_cdd_api.services_ic_brief import build_ic_brief

                consistency = run_export_consistency(self.deal_slug)
                consistency_summary = {
                    "ok": consistency.ok,
                    "issue_count": consistency.issue_count,
                    "high_count": consistency.high_count,
                    "moderate_count": consistency.moderate_count,
                }
                level = "warning" if consistency.high_count else "info"
                yield _evt(
                    "consistency",
                    (
                        f"export consistency: {consistency.issue_count} issue(s) "
                        f"({consistency.high_count} high)"
                        if consistency.issue_count
                        else "export consistency: packs aligned on core KPIs"
                    ),
                    level=level,
                    **consistency_summary,
                )
                brief = build_ic_brief(
                    self.deal_slug,
                    consistency=consistency,
                    polish_llm=False,
                )
                yield _evt(
                    "ic_brief",
                    f"IC brief: {brief.headline[:120]}",
                    level="info",
                    go_no_go=brief.go_no_go,
                    risk_count=len(brief.top_risks),
                    open_count=len(brief.open_items),
                )
            except Exception:
                logger.exception(
                    "export consistency / IC brief skipped for %s", self.deal_slug
                )

            # 2. ingest & profile (resolve company metadata before start event)
            ingest = self.ingest_data_room()
            profile = self.build_profile()
            _REPORT_COMPANY.set((profile.company or "").strip() or None)
            # Prefetch sources so sanitize_report_prose can upgrade DOC: tags mid-build.
            early_sources = self.build_sources()
            _REPORT_SOURCES.set(early_sources or None)

            # 3. start (now has resolved company name)
            rt_label = REPORT_TYPES.get(self.report_type, {}).get("label", self.report_type)
            yield _evt("start", f"Generating {rt_label} for {profile.company or self.deal_slug}",
                       report_type=self.report_type)

            yield _evt("ingest", f"retrieval-augmented extraction ({ingest['docs']} docs)")

            # 4. profile
            yield _evt("profile",
                       f"Company: {profile.company} (sector: {profile.sector})",
                       company=profile.company, sector=profile.sector)

            # 5. storyline
            storyline = self.resolve_storyline()
            enabled = sum(1 for s in storyline if s.included)
            yield _evt("storyline",
                       f"storyline: {enabled} of {len(storyline)} sections enabled",
                       sections=len(storyline))

            # 6. build (delegated to subclass)
            yield _evt("build", f"composing {rt_label}")
            yield from self.build_sections(self.ctx)

            # 7. sources (reuse early prefetch)
            sources = early_sources if early_sources else self.build_sources()
            if consistency_summary:
                sources = dict(sources or {})
                sources["export_consistency"] = consistency_summary
            self.ctx.sources = sources

            # 8. export
            artifact = self.export_artifact(self.ctx)
            self.ctx.artifact_path = artifact
            from agetic_cdd_api.services_ungated_hygiene import (
                UNGATED_REPORTS,
                assert_ungated_hygiene,
            )

            if self.report_type in UNGATED_REPORTS:
                from agetic_cdd_api.services_deals import deals_root

                artifact_path = Path(artifact)
                if not artifact_path.is_absolute():
                    artifact_path = deals_root() / self.deal_slug / artifact
                assert_ungated_hygiene(
                    self.report_type,
                    artifact_path,
                    deal_slug=self.deal_slug,
                )

            # 8b. databook contract gate (FDD / CDD) — never ship incomplete as ready
            from agetic_cdd_api.services_report_contract import (
                CONTRACT_GATED_REPORTS,
                ReportContractBlockedError,
                apply_report_contract_gate,
                gate_as_event,
            )

            report_status = "ready"
            reliability: dict[str, Any] | None = None
            if self.report_type in CONTRACT_GATED_REPORTS:
                try:
                    gate = apply_report_contract_gate(
                        self.deal_slug, self.report_type, artifact
                    )
                except ReportContractBlockedError as blocked:
                    yield _evt(
                        "validation",
                        str(blocked),
                        level="error",
                        reliable=False,
                    )
                    raise
                reliability = {
                    "reliable": gate.reliable,
                    "draft_mode": gate.draft_mode,
                    "g6_blocked": gate.g6_blocked,
                    "contract_complete": gate.contract_complete,
                    "blockers": gate.blockers,
                    "reasons": gate.reasons[:12],
                    "source": gate.source,
                }
                gate_evt = gate_as_event(gate)
                yield _evt(
                    "validation",
                    str(gate_evt.get("message") or gate.summary()),
                    **{
                        key: value
                        for key, value in gate_evt.items()
                        if key not in {"type", "message"}
                    },
                )
                if not gate.reliable:
                    report_status = "unreliable"

            from agetic_cdd_api.services_step_log import record_report

            record_report(
                self.deal_slug,
                report_type=self.report_type,
                artifact=artifact,
                status=report_status,
                source_files=list((sources or {}).get("cited_files") or []),
                agent_keys=list((sources or {}).get("agent_keys") or []),
                extra_parents=list(getattr(self.ctx, "lineage_step_ids", []) or []),
            )

            # 9. done
            finish_report(
                self.deal_slug,
                self.report_type,
                storyline=storyline_as_dicts(storyline),
                sources=sources,
                artifact_path=artifact,
                pdf_artifact_path=getattr(self.ctx, "pdf_artifact_path", None),
                status=report_status,
                reliability=reliability,
            )
            export_fmt = REPORT_TYPES.get(self.report_type, {}).get("export", "")
            if report_status == "unreliable":
                yield _evt(
                    "done",
                    f"{rt_label} — UNRELIABLE (databook contract incomplete); "
                    f"{enabled} sections, export: .{export_fmt}",
                    level="warning",
                    status=report_status,
                )
            else:
                yield _evt(
                    "done",
                    f"{rt_label} — {enabled} sections, export: .{export_fmt}",
                    status=report_status,
                )

        except Exception as exc:
            try:
                from agetic_cdd_api.services_step_log import record_report

                record_report(
                    self.deal_slug,
                    report_type=self.report_type,
                    artifact=self.ctx.artifact_path,
                    status="failed",
                    error=str(exc),
                    source_files=list((self.ctx.sources or {}).get("cited_files") or []),
                    agent_keys=list((self.ctx.sources or {}).get("agent_keys") or []),
                    extra_parents=list(getattr(self.ctx, "lineage_step_ids", []) or []),
                )
            except Exception:
                logger.exception("step log failed")
            finish_report(self.deal_slug, self.report_type, error=str(exc))
            yield _evt("error", str(exc), level="error")
            raise
