"""Testes de integração do exportador contra um PostgreSQL real.

Ficam pulados quando PGHOST/PGDATABASE/PGUSER não estão definidos. Com o Postgres da PoC
(docker/postgres-poc), use o dono do schema, porque os testes criam e removem schemas próprios:

    export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=cvm PGUSER=cvm_owner PGPASSWORD=owner_poc
    uv run pytest tests/integration/test_export_postgres.py -v

Cada teste usa schemas dedicados (export_test_*), sem tocar no public.
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pytest

from cvmdata.export.postgres import (
    ExportValidationError,
    TargetSchemaError,
    export_to_postgres,
)

_REQUIRED = ("PGHOST", "PGDATABASE", "PGUSER")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not all(os.environ.get(name) for name in _REQUIRED),
        reason="PostgreSQL de teste não configurado (PGHOST/PGDATABASE/PGUSER)",
    ),
]

TARGET = "export_test_target"
STAGING = "export_test_staging"

_DDL = f"""
DROP SCHEMA IF EXISTS {TARGET} CASCADE;
DROP SCHEMA IF EXISTS {STAGING} CASCADE;
CREATE SCHEMA {TARGET};
CREATE SCHEMA {STAGING};
CREATE TABLE {TARGET}.company (
    cnpj_cia text PRIMARY KEY, cd_cvm integer, denom_social text, denom_comerc text,
    setor_ativ text, profile_id text NOT NULL, rule_applied text
);
CREATE TABLE {TARGET}.indicators (
    cnpj_cia text NOT NULL REFERENCES {TARGET}.company (cnpj_cia),
    dt_refer date NOT NULL, indicador text NOT NULL, valor double precision,
    PRIMARY KEY (cnpj_cia, dt_refer, indicador)
);
CREATE TABLE {TARGET}.pipeline_run (
    run_id bigserial PRIMARY KEY, finished_at timestamptz NOT NULL,
    years text, rows_loaded jsonb
);
"""


# ── Helpers ───────────────────────────────────────────────────────────────────


def _pg_run(sql: str) -> None:
    """Executa SQL no Postgres de teste pela mesma extensão que o exportador usa."""
    conn = duckdb.connect()
    try:
        conn.execute("INSTALL postgres")
        conn.execute("LOAD postgres")
        conn.execute("ATTACH '' AS pg (TYPE postgres)")
        conn.execute("CALL postgres_execute('pg', '" + sql.replace("'", "''") + "')")
    finally:
        conn.close()


def _pg_count(table: str, where: str = "TRUE") -> int:
    conn = duckdb.connect()
    try:
        conn.execute("INSTALL postgres")
        conn.execute("LOAD postgres")
        conn.execute("ATTACH '' AS pg (TYPE postgres)")
        return conn.execute(f"SELECT count(*) FROM pg.{TARGET}.{table} WHERE {where}").fetchone()[0]
    finally:
        conn.close()


def _make_source(path: Path, companies: list[tuple], indicators: list[tuple]) -> Path:
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            """
            CREATE TABLE company_classification (
                cnpj_cia VARCHAR PRIMARY KEY, cd_cvm VARCHAR, denom_social VARCHAR,
                denom_comerc VARCHAR, setor_ativ VARCHAR, profile_id VARCHAR NOT NULL,
                rule_applied VARCHAR, updated_at TIMESTAMPTZ
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE indicators (
                cnpj_cia VARCHAR NOT NULL, dt_refer DATE NOT NULL,
                indicador VARCHAR NOT NULL, valor DOUBLE
            )
            """
        )
        conn.executemany(
            "INSERT INTO company_classification VALUES (?, ?, ?, ?, ?, ?, ?, current_timestamp)",
            companies,
        )
        conn.executemany("INSERT INTO indicators VALUES (?, ?, ?, ?)", indicators)
    finally:
        conn.close()
    return path


def _companies(*profiles: str) -> list[tuple]:
    return [
        (f"{i:02d}.000.000/0001-00", str(100 + i), f"EMPRESA {i}", "", "Setor", profile, "regra")
        for i, profile in enumerate(profiles, start=1)
    ]


def _indicators(n_per_company: int, n_companies: int) -> list[tuple]:
    rows: list[tuple] = []
    for i in range(1, n_companies + 1):
        for k in range(n_per_company):
            valor = None if k == 0 else float(k)
            rows.append((f"{i:02d}.000.000/0001-00", "2024-12-31", f"ind_{k}", valor))
    return rows


@pytest.fixture
def target():
    _pg_run(_DDL)
    yield
    _pg_run(f"DROP SCHEMA IF EXISTS {TARGET} CASCADE; DROP SCHEMA IF EXISTS {STAGING} CASCADE;")


def _export(source: Path, **kwargs):
    return export_to_postgres(source, schema=TARGET, staging_schema=STAGING, **kwargs)


# ── Caminho feliz ─────────────────────────────────────────────────────────────


def test_export_copies_rows_and_preserves_nulls(tmp_path, target):
    source = _make_source(tmp_path / "src.duckdb", _companies("default", "banking"), _indicators(3, 2))

    result = _export(source)

    assert (result.indicators, result.company) == (6, 2)
    assert _pg_count("company") == 2
    assert _pg_count("indicators") == 6
    assert _pg_count("indicators", "valor IS NULL") == 2


def test_export_casts_cd_cvm_to_integer(tmp_path, target):
    source = _make_source(tmp_path / "src.duckdb", _companies("default"), _indicators(2, 1))

    _export(source)

    assert _pg_count("company", "cd_cvm = 101") == 1


def test_export_records_audit_row(tmp_path, target):
    source = _make_source(tmp_path / "src.duckdb", _companies("default"), _indicators(2, 1))

    _export(source)

    assert _pg_count("pipeline_run") == 1
    assert _pg_count("pipeline_run", "years = '2024-2024'") == 1


def test_export_is_a_full_refresh(tmp_path, target):
    first = _make_source(tmp_path / "a.duckdb", _companies("default", "default"), _indicators(3, 2))
    second = _make_source(tmp_path / "b.duckdb", _companies("default", "default"), _indicators(3, 2))

    _export(first)
    _export(second)

    assert _pg_count("company") == 2
    assert _pg_count("indicators") == 6
    assert _pg_count("pipeline_run") == 2


def test_export_works_without_audit_table(tmp_path, target):
    _pg_run(f"DROP TABLE {TARGET}.pipeline_run")
    source = _make_source(tmp_path / "src.duckdb", _companies("default"), _indicators(2, 1))

    result = _export(source)

    assert result.indicators == 2


# ── Falhas: o destino anterior sobrevive ──────────────────────────────────────


def test_failed_publish_keeps_previous_data(tmp_path, target):
    """O staging não herda CHECK; a violação só aparece no INSERT final, dentro da transação."""
    good = _make_source(tmp_path / "good.duckdb", _companies("default", "default"), _indicators(3, 2))
    _export(good)
    _pg_run(f"ALTER TABLE {TARGET}.company ADD CONSTRAINT no_banking CHECK (profile_id <> 'banking')")
    bad = _make_source(
        tmp_path / "bad.duckdb", _companies("default", "default", "banking"), _indicators(3, 3)
    )

    with pytest.raises(duckdb.Error):
        _export(bad)

    assert _pg_count("company") == 2
    assert _pg_count("indicators") == 6


def test_sharp_volume_drop_is_refused(tmp_path, target):
    big = _make_source(tmp_path / "big.duckdb", _companies("default", "default"), _indicators(5, 2))
    small = _make_source(tmp_path / "small.duckdb", _companies("default"), _indicators(2, 1))
    _export(big)

    with pytest.raises(ExportValidationError, match="Queda brusca"):
        _export(small)

    assert _pg_count("indicators") == 10


def test_sharp_volume_drop_can_be_allowed(tmp_path, target):
    big = _make_source(tmp_path / "big.duckdb", _companies("default", "default"), _indicators(5, 2))
    small = _make_source(tmp_path / "small.duckdb", _companies("default"), _indicators(2, 1))
    _export(big)

    _export(small, min_ratio=0.0)

    assert _pg_count("indicators") == 2


def test_missing_backend_table_fails_before_any_write(tmp_path, target):
    _pg_run(f"DROP TABLE {TARGET}.pipeline_run; DROP TABLE {TARGET}.indicators; DROP TABLE {TARGET}.company")
    source = _make_source(tmp_path / "src.duckdb", _companies("default"), _indicators(2, 1))

    with pytest.raises(TargetSchemaError, match="migration"):
        _export(source)


def test_missing_column_is_reported(tmp_path, target):
    _pg_run(f"ALTER TABLE {TARGET}.company DROP COLUMN rule_applied")
    source = _make_source(tmp_path / "src.duckdb", _companies("default"), _indicators(2, 1))

    with pytest.raises(TargetSchemaError, match="rule_applied"):
        _export(source)
