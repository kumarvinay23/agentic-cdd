"""Apply the databook migrations to the PostgreSQL 16 database.

The app database is unchanged. The model file runs once. The ontology seed
is safe to run again. A bundle newer than the seed is loaded on top of it:
the seed's reference rows are copied forward to the new version, and record
classes and rules come from the bundle itself.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

_SQL_DIR = Path(__file__).resolve().parent / "databook_sql"
_MODEL = "DiligenceIQ_Databook_Data_Model_v1.sql"
_SEED = "DiligenceIQ_Databook_Ontology_Seed_v1.sql"
_BUNDLE = "DiligenceIQ_Databook_Ontology_v1.json"
_SEED_VERSION = "1.0.0"
# FK order: document types before the authority rows that point at them.
_COPY_FORWARD = (
    "onto_concept",
    "onto_dimension",
    "onto_document_type",
    "onto_authority",
    "onto_schedule",
    "onto_calculation",
    "onto_rule",
    "onto_reason_code",
    "onto_record_class",
)


def ensure_ontology_concepts(database_url: str) -> None:
    """Insert any bundle concept or calculation missing from the loaded ontology version."""
    url = database_url.strip()
    if not url:
        return
    bundle = json.loads((_SQL_DIR / _BUNDLE).read_text())
    sql = "BEGIN;\nSET CONSTRAINTS ALL DEFERRED;\n" + _bundle_concepts_sql(bundle) + "\n" + _bundle_calculations_sql(bundle) + "\nCOMMIT;"
    result = psql(url, sql)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "ontology concept load failed")


def apply_databook_migrations(database_url: str) -> None:
    """Run the data model, then the ontology seed, then the current bundle version."""
    url = database_url.strip()
    if not url:
        raise ValueError("databook database URL is empty")
    if _relation_exists(url, "onto_version"):
        pass
    else:
        _psql_file(url, _SQL_DIR / _MODEL)
    _psql_file(url, _SQL_DIR / _SEED)
    bundle = json.loads((_SQL_DIR / _BUNDLE).read_text())
    if str(bundle["meta"]["version"]) != _SEED_VERSION:
        result = psql(url, bundle_version_sql(bundle))
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "ontology bundle load failed")


def bundle_version_sql(bundle: dict) -> str:
    """SQL that loads the bundle's version on top of the seeded version. Safe to run again."""
    meta = bundle["meta"]
    version = str(meta["version"])
    released = f"DATE {_text(meta['released'])}" if meta.get("released") else "NULL"
    parts = [
        "BEGIN;",
        "SET CONSTRAINTS ALL DEFERRED;",
        "INSERT INTO onto_version (version, released, bundle) VALUES ("
        f"{_text(version)}, {released}, {_text(json.dumps(bundle))}::jsonb) "
        "ON CONFLICT (version) DO UPDATE SET released = EXCLUDED.released, bundle = EXCLUDED.bundle;",
        _copy_forward_sql(version),
        _bundle_concepts_sql(bundle),
        _bundle_calculations_sql(bundle),
    ]
    for record_class, fields in (bundle.get("record_classes") or {}).items():
        parts.append(
            "INSERT INTO onto_record_class (version, record_class, fields) VALUES ("
            f"{_text(version)}, {_text(record_class)}, {_array(fields)}) "
            "ON CONFLICT (version, record_class) DO UPDATE SET fields = EXCLUDED.fields;"
        )
    for rule in bundle.get("rules") or []:
        parts.append(
            "INSERT INTO onto_rule (version, rule_id, rule_type, severity, description, definition) VALUES ("
            f"{_text(version)}, {_text(rule['id'])}, {_text(rule.get('type') or '')}, "
            f"{_text(rule.get('severity') or 'flag')}, {_text(rule.get('description') or rule['id'])}, "
            f"{_text(json.dumps(rule))}::jsonb) "
            "ON CONFLICT (version, rule_id) DO UPDATE SET rule_type = EXCLUDED.rule_type, "
            "severity = EXCLUDED.severity, description = EXCLUDED.description, definition = EXCLUDED.definition;"
        )
    parts.append("COMMIT;")
    return "\n".join(parts)


def _bundle_concepts_sql(bundle: dict) -> str:
    """Insert concepts that exist in the bundle but were not in the seed copy-forward."""
    version = str(bundle["meta"]["version"])
    parts = []
    for concept in bundle.get("concepts") or []:
        parent = concept.get("parent") or concept.get("parent_id")
        parent_sql = "NULL" if not parent else _text(parent)
        split = "NULL" if not concept.get("split_dimension") else _text(concept["split_dimension"])
        parts.append(
            "INSERT INTO onto_concept ("
            "version, concept_id, label, concept_class, statement, parent_id, weight, signed, "
            "period_nature, unit_type, aggregation, split_dimension, dimensions_allowed, dimensions_required, "
            "synonyms, schedules, evidence_doc_types, definition"
            ") VALUES ("
            f"{_text(version)}, {_text(concept['id'])}, {_text(concept.get('label') or concept['id'])}, "
            f"{_text(concept.get('concept_class') or 'line')}, {_text(concept.get('statement') or 'PL')}, "
            f"{parent_sql}, {float(concept.get('weight') or 1)}, {'true' if concept.get('signed') else 'false'}, "
            f"{_text(concept.get('period_nature') or 'duration')}, {_text(concept.get('unit_type') or 'CURRENCY')}, "
            f"{_text(concept.get('aggregation') or 'sum')}, {split}, "
            f"{_array(list(concept.get('dimensions_allowed') or []))}, {_array(list(concept.get('dimensions_required') or []))}, "
            f"{_array(list(concept.get('synonyms') or []))}, {_array(list(concept.get('schedules') or []))}, "
            f"{_array(list(concept.get('evidence_doc_types') or []))}, "
            f"{'NULL' if not concept.get('definition') else _text(concept.get('definition'))}"
            ") ON CONFLICT (version, concept_id) DO NOTHING;"
        )
    return "\n".join(parts)


def _bundle_calculations_sql(bundle: dict) -> str:
    version = str(bundle["meta"]["version"])
    parts = []
    for seq, calc in enumerate(bundle.get("calculations") or [], start=1):
        parts.append(
            "INSERT INTO onto_calculation (version, calc_id, seq, target, expression, period_types, note) VALUES ("
            f"{_text(version)}, {_text(calc['id'])}, {seq}, {_text(calc['target'])}, {_text(calc['expr'])}, "
            f"{_array(list(calc.get('period_types') or []))}, {_text(calc.get('note') or '')}"
            ") ON CONFLICT (version, calc_id) DO UPDATE SET seq = EXCLUDED.seq, target = EXCLUDED.target, "
            "expression = EXCLUDED.expression, period_types = EXCLUDED.period_types, note = EXCLUDED.note;"
        )
    return "\n".join(parts)


def _copy_forward_sql(version: str) -> str:
    tables = ", ".join(_text(name) for name in _COPY_FORWARD)
    return (
        "DO $$ DECLARE t text; cols text; BEGIN "
        f"FOREACH t IN ARRAY ARRAY[{tables}] LOOP "
        "SELECT string_agg(quote_ident(column_name), ', ' ORDER BY ordinal_position) INTO cols "
        "FROM information_schema.columns WHERE table_schema = 'public' AND table_name = t AND column_name <> 'version'; "
        "EXECUTE format('INSERT INTO %I (version, %s) SELECT %L, %s FROM %I WHERE version = %L ON CONFLICT DO NOTHING', "
        f"t, cols, {_text(version)}, cols, t, {_text(_SEED_VERSION)}); "
        "END LOOP; END $$;"
    )


def psql(database_url: str, sql: str) -> subprocess.CompletedProcess[str]:
    """Run SQL against the databook database.

    Scripts go on stdin (not ``-c``) so large reconciliation / register writes
    do not hit the OS argument-list limit.
    """
    return subprocess.run(
        ["psql", database_url, "-v", "ON_ERROR_STOP=1", "-X", "-q", "-f", "-"],
        input=sql,
        check=False,
        capture_output=True,
        text=True,
    )


def _relation_exists(database_url: str, name: str) -> bool:
    result = psql(database_url, f"SELECT to_regclass('public.{name}')")
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "databook database is not reachable")
    return name in result.stdout


def _psql_file(database_url: str, path: Path) -> None:
    result = subprocess.run(
        ["psql", database_url, "-v", "ON_ERROR_STOP=1", "-X", "-q", "-f", str(path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"{path.name} failed")


def _array(values: list) -> str:
    if not values:
        return "ARRAY[]::text[]"
    return "ARRAY[" + ", ".join(_text(item) for item in values) + "]::text[]"


def _text(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"
