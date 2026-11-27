-- SOMENTE PoC. Em produção este DDL é do backend (Flyway/Liquibase) e o
-- cvmdata só carrega dados em tabelas que já existem.
-- Roda uma vez, na criação do container, como cvm_owner (superusuário do banco).

-- ── Papel de carga: permissão mínima ─────────────────────────────────────────
CREATE ROLE loader LOGIN PASSWORD 'loader_poc';

-- ── Tabelas de serviço ───────────────────────────────────────────────────────
CREATE TABLE public.company (
    cnpj_cia     text PRIMARY KEY,
    cd_cvm       integer,
    denom_social text,
    denom_comerc text,
    setor_ativ   text,
    profile_id   text NOT NULL,
    rule_applied text
);

CREATE TABLE public.indicators (
    cnpj_cia  text             NOT NULL REFERENCES public.company (cnpj_cia),
    dt_refer  date             NOT NULL,
    indicador text             NOT NULL,
    valor     double precision,          -- NULL = "não aplicável/ausente", mantido de propósito
    PRIMARY KEY (cnpj_cia, dt_refer, indicador)
);

-- rankings e screeners: "todos os ROE de um período"
CREATE INDEX ix_ind_indicador_dt ON public.indicators (indicador, dt_refer);
-- busca por ticker/CVM no backend
CREATE INDEX ix_company_cd_cvm ON public.company (cd_cvm);

CREATE TABLE public.pipeline_run (
    run_id      bigserial PRIMARY KEY,
    finished_at timestamptz NOT NULL,
    years       text,
    rows_loaded jsonb
);

-- ── Permissões do loader ─────────────────────────────────────────────────────
GRANT USAGE ON SCHEMA public TO loader;
GRANT SELECT, INSERT, TRUNCATE ON public.company, public.indicators TO loader;
GRANT SELECT, INSERT ON public.pipeline_run TO loader;
GRANT USAGE ON SEQUENCE public.pipeline_run_run_id_seq TO loader;

-- Staging pertence ao loader: ele cria e derruba tabelas aqui, sem tocar no public.
CREATE SCHEMA staging AUTHORIZATION loader;
