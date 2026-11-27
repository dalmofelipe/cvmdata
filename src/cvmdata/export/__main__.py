"""Ponto de entrada da exportação para PostgreSQL.

    python -m cvmdata.export [--db CAMINHO] [--allow-shrink] [-v]
    cvmdata-export           [--db CAMINHO] [--allow-shrink] [-v]

Conexão via PGHOST, PGPORT, PGDATABASE, PGUSER e PGPASSWORD.

Códigos de saída: 0 sucesso, 1 falha na exportação, 2 configuração inválida
(mesma convenção do pipeline principal).
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import duckdb

from cvmdata.config import settings
from cvmdata.export.postgres import (
    DEFAULT_MIN_RATIO,
    MissingPostgresEnvError,
    PostgresExportError,
    export_to_postgres,
)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Exporta indicators e company_classification do DuckDB para o PostgreSQL.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help=f"Banco DuckDB de origem. Padrão: {settings.db_path}.",
    )
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help="Permite publicar um volume bem menor que o atual (desliga a proteção de queda brusca).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Logging detalhado.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)

    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        level=logging.DEBUG if args.verbose or settings.verbose else logging.INFO,
    )

    db_path = args.db or settings.db_path
    min_ratio = 0.0 if args.allow_shrink else DEFAULT_MIN_RATIO

    try:
        result = export_to_postgres(db_path, min_ratio=min_ratio)
    except MissingPostgresEnvError as exc:
        print(exc)
        raise SystemExit(2) from None
    except PostgresExportError as exc:
        print(f"Falha na exportação: {exc}")
        raise SystemExit(1) from None
    except duckdb.Error as exc:
        # Erros do servidor e da conexão chegam aqui. A senha não faz parte dessas mensagens.
        print(f"Falha na exportação: {exc}")
        raise SystemExit(1) from None

    print(
        f"export=postgres indicators={result.indicators} company={result.company} "
        f"elapsed={result.elapsed_seconds:.1f}s"
    )


if __name__ == "__main__":
    main()
