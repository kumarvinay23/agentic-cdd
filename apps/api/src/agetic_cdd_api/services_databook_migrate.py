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
