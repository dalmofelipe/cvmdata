"""Testes unitários do exportador PostgreSQL: só as partes puras, sem servidor."""

from __future__ import annotations

import json

import pytest

from cvmdata.export import postgres as export

pytestmark = pytest.mark.unit


# ── Variáveis de ambiente ─────────────────────────────────────────────────────


def test_require_env_reports_only_missing_names() -> None:
    env = {"PGHOST": "db.example.test", "PGPASSWORD": "s3cr3t"}

    with pytest.raises(export.MissingPostgresEnvError) as exc_info:
        export.require_postgres_env(env)

    assert exc_info.value.missing == ("PGDATABASE", "PGUSER")


def test_require_env_message_never_leaks_values() -> None:
    env = {"PGHOST": "db.example.test", "PGPASSWORD": "s3cr3t"}

    with pytest.raises(export.MissingPostgresEnvError) as exc_info:
        export.require_postgres_env(env)

    message = str(exc_info.value)
    assert "s3cr3t" not in message
    assert "db.example.test" not in message


def test_require_env_treats_empty_value_as_missing() -> None:
    env = {"PGHOST": "", "PGDATABASE": "cvm", "PGUSER": "loader"}

    with pytest.raises(export.MissingPostgresEnvError) as exc_info:
        export.require_postgres_env(env)

    assert exc_info.value.missing == ("PGHOST",)


def test_require_env_accepts_complete_env_without_password() -> None:
    export.require_postgres_env({"PGHOST": "h", "PGDATABASE": "d", "PGUSER": "u"})


# ── Quoting ───────────────────────────────────────────────────────────────────


def test_quote_escapes_single_quotes() -> None:
    assert export._quote("o'brien") == "'o''brien'"


# ── SQL de publicação ─────────────────────────────────────────────────────────


def test_publish_sql_is_one_explicit_transaction() -> None:
    sql = export._publish_sql("public", "staging", None)
    statements = [s.strip() for s in sql.split(";") if s.strip()]

    assert statements[0] == "BEGIN"
    assert statements[-1] == "COMMIT"


def test_publish_sql_truncates_before_inserting() -> None:
    sql = export._publish_sql("public", "staging", None)

    assert sql.index("TRUNCATE") < sql.index("INSERT INTO public.company")
    assert sql.index("INSERT INTO public.company") < sql.index("INSERT INTO public.indicators")


def test_publish_sql_places_audit_inside_transaction() -> None:
    audit = export._audit_sql("public", 10, 2, "2011-2026")
    sql = export._publish_sql("public", "staging", audit)

    assert sql.index("INSERT INTO public.indicators") < sql.index("pipeline_run") < sql.index("COMMIT")


def test_publish_sql_without_audit_has_no_pipeline_run() -> None:
    assert "pipeline_run" not in export._publish_sql("public", "staging", None)


# ── Auditoria ─────────────────────────────────────────────────────────────────


def test_audit_sql_embeds_valid_json_counts() -> None:
    sql = export._audit_sql("public", 428724, 737, "2011-2026")

    payload = sql.split("VALUES (now(), ")[1].split(", '", 1)[1].rsplit("'::jsonb", 1)[0]
    assert json.loads(payload.replace("''", "'")) == {"indicators": 428724, "company": 737}


def test_audit_sql_accepts_unknown_years() -> None:
    assert "VALUES (now(), NULL," in export._audit_sql("public", 1, 1, None)
