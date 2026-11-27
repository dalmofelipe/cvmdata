"""Exportação full refresh do DuckDB para o PostgreSQL.

Fluxo, o mesmo validado na PoC (docker/postgres-poc/export_poc.sql):

1. preflight: schemas e tabelas do backend existem, com as colunas esperadas;
2. staging: tabelas com a mesma forma das finais, recriadas a cada execução;
3. carga do ``.duckdb`` (anexado como READ_ONLY) para o staging;
4. validação: contagens, CNPJs órfãos e queda brusca de volume, antes de tocar nas finais;
5. publicação: ``TRUNCATE`` + ``INSERT`` em uma única transação.

O DDL das tabelas finais é do backend (Flyway/Liquibase): este módulo só carrega dados.
O schema de staging pertence ao usuário de carga e precisa existir antes da exportação.

A conexão vem das variáveis padrão do libpq (``PGHOST``, ``PGPORT``, ``PGDATABASE``,
``PGUSER``, ``PGPASSWORD``), lidas pela própria extensão ``postgres`` do DuckDB. A senha
nunca passa por argumento, SQL ou log.

A atomicidade da publicação foi confirmada na PoC: a extensão envolve o bloco em uma
transação própria, e o ``BEGIN``/``COMMIT`` explícito garante o mesmo caso esse
comportamento mude em outra versão. ``test_failed_publish_keeps_previous_data`` cobre
o cenário.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import duckdb

from cvmdata.ingestion.tables import (
    PG_SCHEMA_PUBLIC,
    PG_SCHEMA_STAGING,
    PG_TB_COMPANY,
    PG_TB_INDICATORS,
    PG_TB_PIPELINE_RUN,
    TB_COMPANY_CLASSIFICATION,
    TB_INDICATORS,
)

logger = logging.getLogger(__name__)

# Nomes dos catálogos anexados à conexão DuckDB.
SRC = "src"
PG = "pg"

REQUIRED_ENV: tuple[str, ...] = ("PGHOST", "PGDATABASE", "PGUSER")

# Abaixo dessa fração do volume atual do destino, a publicação é recusada: protege contra
# exportar um banco parcial (ex.: pipeline rodado com CVM_CNPJ ou poucos anos).
DEFAULT_MIN_RATIO = 0.9

# Colunas que o backend precisa ter. A ordem da SELECT list em _load_staging acompanha estas.
COMPANY_COLUMNS: tuple[str, ...] = (
    "cnpj_cia",
    "cd_cvm",
    "denom_social",
    "denom_comerc",
    "setor_ativ",
    "profile_id",
    "rule_applied",
)
INDICATORS_COLUMNS: tuple[str, ...] = ("cnpj_cia", "dt_refer", "indicador", "valor")


# ── Erros ─────────────────────────────────────────────────────────────────────


class PostgresExportError(RuntimeError):
    """Base dos erros previstos da exportação."""


class MissingPostgresEnvError(PostgresExportError):
    """Faltam variáveis de ambiente de conexão. Só os nomes entram na mensagem."""

    def __init__(self, missing: tuple[str, ...]) -> None:
        self.missing = missing
        super().__init__(
            "Variáveis de ambiente do PostgreSQL ausentes: "
            + ", ".join(missing)
            + " (PGPORT e PGPASSWORD são opcionais)"
        )


class TargetSchemaError(PostgresExportError):
    """O destino não tem o que o backend deveria ter criado (migration não rodou?)."""


class ExportValidationError(PostgresExportError):
    """A carga em staging não passou na validação. As tabelas finais não foram tocadas."""


@dataclass(frozen=True)
class ExportResult:
    indicators: int
    company: int
    elapsed_seconds: float


# ── Helpers ───────────────────────────────────────────────────────────────────


def _quote(value: str) -> str:
    """Literal SQL entre aspas simples, com escape."""
    return "'" + value.replace("'", "''") + "'"


def require_postgres_env(environ: Mapping[str, str] | None = None) -> None:
    """Falha cedo se faltar variável de conexão. Nunca imprime valores."""
    env = os.environ if environ is None else environ
    missing = tuple(name for name in REQUIRED_ENV if not env.get(name))
    if missing:
        raise MissingPostgresEnvError(missing)


def _postgres_execute(conn: duckdb.DuckDBPyConnection, sql: str) -> None:
    conn.execute(f"CALL postgres_execute('{PG}', {_quote(sql)})")


def _count(conn: duckdb.DuckDBPyConnection, qualified_table: str) -> int:
    row = conn.execute(f"SELECT count(*) FROM {qualified_table}").fetchone()
    return int(row[0]) if row else 0


def _pg_columns(conn: duckdb.DuckDBPyConnection, schema: str, table: str) -> set[str]:
    rows = conn.execute(
        f"SELECT column_name FROM {PG}.information_schema.columns"
        " WHERE table_schema = ? AND table_name = ?",
        [schema, table],
    ).fetchall()
    return {row[0] for row in rows}


# ── Etapas ────────────────────────────────────────────────────────────────────


def _preflight(conn: duckdb.DuckDBPyConnection, schema: str, staging: str) -> bool:
    """Valida o destino antes de qualquer escrita.

    Returns:
        Se a tabela de auditoria (``pipeline_run``) existe. Ela é opcional.
    """
    schemas = {
        row[0]
        for row in conn.execute(f"SELECT schema_name FROM {PG}.information_schema.schemata").fetchall()
    }
    for name in (schema, staging):
        if name not in schemas:
            raise TargetSchemaError(
                f"Schema '{name}' ausente no PostgreSQL: rode a migration/infra antes da exportação"
            )

    required = {PG_TB_COMPANY: COMPANY_COLUMNS, PG_TB_INDICATORS: INDICATORS_COLUMNS}
    for table, columns in required.items():
        found = _pg_columns(conn, schema, table)
        if not found:
            raise TargetSchemaError(
                f"Tabela {schema}.{table} ausente no PostgreSQL: "
                "rode a migration do backend antes da exportação"
            )
        missing = [column for column in columns if column not in found]
        if missing:
            raise TargetSchemaError(
                f"Tabela {schema}.{table} sem as colunas esperadas: {', '.join(missing)}"
            )

    return bool(_pg_columns(conn, schema, PG_TB_PIPELINE_RUN))


def _create_staging(conn: duckdb.DuckDBPyConnection, schema: str, staging: str) -> None:
    statements = [
        f"DROP TABLE IF EXISTS {staging}.{PG_TB_INDICATORS}",
        f"DROP TABLE IF EXISTS {staging}.{PG_TB_COMPANY}",
        f"CREATE TABLE {staging}.{PG_TB_COMPANY} (LIKE {schema}.{PG_TB_COMPANY} INCLUDING DEFAULTS)",
        f"CREATE TABLE {staging}.{PG_TB_INDICATORS} (LIKE {schema}.{PG_TB_INDICATORS} INCLUDING DEFAULTS)",
    ]
    _postgres_execute(conn, ";\n".join(statements) + ";")
    # A extensão cacheia o catálogo do Postgres; sem isto não enxerga o staging recém-criado.
    conn.execute("CALL pg_clear_cache()")


def _load_staging(conn: duckdb.DuckDBPyConnection, staging: str) -> None:
    company_columns = ", ".join(COMPANY_COLUMNS)
    indicators_columns = ", ".join(INDICATORS_COLUMNS)

    # cd_cvm é VARCHAR no DuckDB e INTEGER no Postgres; o cast fica aqui, na fronteira.
    conn.execute(
        f"INSERT INTO {PG}.{staging}.{PG_TB_COMPANY} ({company_columns})"
        " SELECT cnpj_cia, TRY_CAST(cd_cvm AS INTEGER), denom_social, denom_comerc,"
        "        setor_ativ, profile_id, rule_applied"
        f" FROM {SRC}.{TB_COMPANY_CLASSIFICATION}"
    )
    conn.execute(
        f"INSERT INTO {PG}.{staging}.{PG_TB_INDICATORS} ({indicators_columns})"
        " SELECT cnpj_cia, dt_refer, indicador, valor"
        f" FROM {SRC}.{TB_INDICATORS}"
    )


def _validate(
    conn: duckdb.DuckDBPyConnection,
    schema: str,
    staging: str,
    min_ratio: float,
) -> tuple[int, int]:
    """Aborta antes de publicar se o staging não espelha a origem.

    Returns:
        ``(linhas de indicators, linhas de company)`` validadas.
    """
    src_indicators = _count(conn, f"{SRC}.{TB_INDICATORS}")
    src_company = _count(conn, f"{SRC}.{TB_COMPANY_CLASSIFICATION}")
    if src_indicators == 0 or src_company == 0:
        raise ExportValidationError(
            f"Origem vazia (indicators={src_indicators}, company={src_company}): nada a publicar"
        )

    stg_indicators = _count(conn, f"{PG}.{staging}.{PG_TB_INDICATORS}")
    stg_company = _count(conn, f"{PG}.{staging}.{PG_TB_COMPANY}")
    if (stg_indicators, stg_company) != (src_indicators, src_company):
        raise ExportValidationError(
            "Contagem do staging difere da origem: "
            f"indicators {stg_indicators}/{src_indicators}, company {stg_company}/{src_company}"
        )

    orphans = conn.execute(
        f"SELECT count(*) FROM {PG}.{staging}.{PG_TB_INDICATORS} i"
        f" WHERE NOT EXISTS (SELECT 1 FROM {PG}.{staging}.{PG_TB_COMPANY} c"
        "                    WHERE c.cnpj_cia = i.cnpj_cia)"
    ).fetchone()[0]
    if orphans:
        raise ExportValidationError(f"{orphans} linha(s) de indicators com cnpj_cia sem cadastro")

    current = _count(conn, f"{PG}.{schema}.{PG_TB_INDICATORS}")
    if current and src_indicators < current * min_ratio:
        raise ExportValidationError(
            f"Queda brusca de volume: destino tem {current} linhas e a origem {src_indicators} "
            f"(mínimo aceito: {min_ratio:.0%}). Se for intencional, use --allow-shrink"
        )

    return src_indicators, src_company


def _years_label(conn: duckdb.DuckDBPyConnection) -> str | None:
    row = conn.execute(
        f"SELECT min(year(dt_refer)), max(year(dt_refer)) FROM {SRC}.{TB_INDICATORS}"
    ).fetchone()
    if not row or row[0] is None:
        return None
    return f"{row[0]}-{row[1]}"


def _audit_sql(schema: str, indicators: int, company: int, years: str | None) -> str:
    payload = json.dumps({"indicators": indicators, "company": company})
    years_sql = "NULL" if years is None else _quote(years)
    return (
        f"INSERT INTO {schema}.{PG_TB_PIPELINE_RUN} (finished_at, years, rows_loaded)"
        f" VALUES (now(), {years_sql}, {_quote(payload)}::jsonb)"
    )


def _publish_sql(schema: str, staging: str, audit_sql: str | None) -> str:
    """Bloco atômico que troca o conteúdo das tabelas finais pelo do staging."""
    statements = [
        "BEGIN",
        f"TRUNCATE {schema}.{PG_TB_INDICATORS}, {schema}.{PG_TB_COMPANY}",
        f"INSERT INTO {schema}.{PG_TB_COMPANY} SELECT * FROM {staging}.{PG_TB_COMPANY}",
        f"INSERT INTO {schema}.{PG_TB_INDICATORS} SELECT * FROM {staging}.{PG_TB_INDICATORS}",
    ]
    if audit_sql:
        statements.append(audit_sql)
    statements.append("COMMIT")
    return ";\n".join(statements) + ";"


# ── API pública ───────────────────────────────────────────────────────────────


def export_to_postgres(
    duckdb_path: Path,
    *,
    schema: str = PG_SCHEMA_PUBLIC,
    staging_schema: str = PG_SCHEMA_STAGING,
    min_ratio: float = DEFAULT_MIN_RATIO,
) -> ExportResult:
    """Publica ``indicators`` e ``company_classification`` no PostgreSQL (full refresh).

    O arquivo ``duckdb_path`` é aberto só para leitura. Qualquer falha antes da publicação
    deixa as tabelas finais intactas; a publicação em si é uma transação única.

    Args:
        duckdb_path: Banco gerado pelo pipeline (``data/db/cvmdata.duckdb``).
        schema: Schema das tabelas finais, criadas pelo backend.
        staging_schema: Schema de trabalho, pertencente ao usuário de carga.
        min_ratio: Fração mínima do volume atual do destino. ``0`` desliga a proteção.

    Raises:
        MissingPostgresEnvError: Variáveis ``PG*`` de conexão ausentes.
        TargetSchemaError: Destino sem as tabelas/colunas esperadas.
        ExportValidationError: Staging não espelha a origem.
        PostgresExportError: ``duckdb_path`` não existe.
    """
    require_postgres_env()
    if not duckdb_path.exists():
        raise PostgresExportError(f"Banco DuckDB não encontrado: {duckdb_path}")

    started = time.monotonic()
    conn = duckdb.connect()
    try:
        conn.execute("INSTALL postgres")
        conn.execute("LOAD postgres")
        conn.execute(f"ATTACH {_quote(duckdb_path.as_posix())} AS {SRC} (READ_ONLY)")
        conn.execute(f"ATTACH '' AS {PG} (TYPE postgres)")

        has_audit = _preflight(conn, schema, staging_schema)
        _create_staging(conn, schema, staging_schema)
        _load_staging(conn, staging_schema)
        indicators, company = _validate(conn, schema, staging_schema, min_ratio)

        audit = _audit_sql(schema, indicators, company, _years_label(conn)) if has_audit else None
        _postgres_execute(conn, _publish_sql(schema, staging_schema, audit))
    finally:
        conn.close()

    elapsed = time.monotonic() - started
    logger.info("Exportação concluída: indicators=%d company=%d (%.1fs)", indicators, company, elapsed)
    return ExportResult(indicators=indicators, company=company, elapsed_seconds=elapsed)
