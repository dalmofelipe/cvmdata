-- PoC: exporta indicators + company_classification do DuckDB para o Postgres.
-- SQL puro: ainda não é o módulo export/postgres.py.
--
-- Conexão com o Postgres: o ATTACH '' lê PGHOST, PGPORT, PGDATABASE, PGUSER e
-- PGPASSWORD (mesmo mecanismo que o CI usaria com secrets).
--
--   export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=cvm PGUSER=loader PGPASSWORD=loader_poc
--   uv run python -c "import duckdb; c = duckdb.connect(); c.execute(open('docker/postgres-poc/export_poc.sql', encoding='utf-8').read())"
--
-- Rode da raiz do projeto: o caminho do .duckdb abaixo é relativo ao diretório atual.
-- Qualquer erro (inclusive os error() de validação) levanta exceção e encerra
-- com código != 0. O script é reexecutável: o staging é recriado a cada rodada.

INSTALL postgres;
LOAD postgres;

ATTACH 'data/db/cvmdata.duckdb' AS src (READ_ONLY);
ATTACH '' AS pg (TYPE postgres);

-- ── 0) Preflight: a migration rodou? ────────────────────────────────────────
-- Falha cedo e com mensagem clara se as tabelas do backend não existem.
SELECT CASE
    WHEN (SELECT count(*) FROM pg.information_schema.tables
          WHERE table_schema = 'public'
            AND table_name IN ('company', 'indicators')) <> 2
    THEN error('Tabelas public.company/public.indicators ausentes: rode a migration do backend antes do export')
END;

-- ── 1) Staging: mesma forma das finais, sem FKs ─────────────────────────────
CALL postgres_execute('pg', '
    DROP TABLE IF EXISTS staging.indicators;
    DROP TABLE IF EXISTS staging.company;
    CREATE TABLE staging.company    (LIKE public.company);
    CREATE TABLE staging.indicators (LIKE public.indicators);
');
CALL pg_clear_cache();   -- a extensão cacheia o catálogo do Postgres

-- ── 2) Carga (COPY binário por baixo) ───────────────────────────────────────
INSERT INTO pg.staging.company
SELECT cnpj_cia,
       TRY_CAST(cd_cvm AS INTEGER),
       denom_social, denom_comerc, setor_ativ, profile_id, rule_applied
FROM src.company_classification;

INSERT INTO pg.staging.indicators
SELECT cnpj_cia, dt_refer, indicador, valor
FROM src.indicators;

-- ── 3) Validação: aborta antes de tocar no public ───────────────────────────
SELECT CASE
    WHEN (SELECT count(*) FROM src.indicators) = 0
        THEN error('Origem vazia: indicators sem linhas, nada a publicar')
    WHEN (SELECT count(*) FROM pg.staging.indicators) <> (SELECT count(*) FROM src.indicators)
        THEN error('staging.indicators: contagem difere da origem')
    WHEN (SELECT count(*) FROM pg.staging.company) <> (SELECT count(*) FROM src.company_classification)
        THEN error('staging.company: contagem difere da origem')
END;

-- CNPJ em indicators sem cadastro = bug de pipeline (a FK do public barraria igual)
SELECT CASE
    WHEN (SELECT count(*) FROM pg.staging.indicators i
          WHERE NOT EXISTS (SELECT 1 FROM pg.staging.company c WHERE c.cnpj_cia = i.cnpj_cia)) > 0
    THEN error('staging.indicators tem cnpj_cia sem linha em staging.company')
END;

-- ── 4) Publicação ───────────────────────────────────────────────────────────
-- Confirmado na PoC com DuckDB 1.4.4 + extensão postgres: BEGIN..COMMIT em um
-- único postgres_execute é atômico. O teste do caminho de falha abaixo foi
-- executado: a publicação falhou e o public ficou com a carga anterior. Os
-- BEGIN/COMMIT explícitos permanecem como defesa se o comportamento mudar em
-- outra versão da extensão.
CALL postgres_execute('pg', '
    BEGIN;
    TRUNCATE public.indicators, public.company;
    INSERT INTO public.company    SELECT * FROM staging.company;
    INSERT INTO public.indicators SELECT * FROM staging.indicators;
    COMMIT;
');

-- ── 5) Conferência final ────────────────────────────────────────────────────
SELECT
    (SELECT count(*) FROM src.indicators)            AS duck_indicators,
    (SELECT count(*) FROM pg.public.indicators)      AS pg_indicators,
    (SELECT count(*) FROM src.company_classification) AS duck_company,
    (SELECT count(*) FROM pg.public.company)         AS pg_company;
