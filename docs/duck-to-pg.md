## Exportação para PostgreSQL

O `cvmdata-export` publica o resultado do pipeline em um **snapshot completo** no PostgreSQL. Ele substitui `company` e `indicators` por inteiro — não é incremental — e registra uma linha em `pipeline_run` quando a tabela de auditoria existe. É esse banco que o futuro `cvm-backend` consome para servir a webapp.

O fluxo é:

1. `cvmdata` gera `data/db/cvmdata.duckdb`;
2. `cvmdata-export` lê esse arquivo em modo somente-leitura e carrega o Postgres;
3. `TRUNCATE` + `INSERT` + auditoria rodam em **uma única transação**: se algo falhar, os dados anteriores continuam intactos.

### Como executar

```sh
# origem padrão: settings.db_path (data/db/cvmdata.duckdb)
uv run cvmdata-export

# origem alternativa (útil para retry a partir de um artifact)
uv run cvmdata-export --db /caminho/cvmdata.duckdb

# equivalente sem o script instalado
python -m cvmdata.export
```

A proteção contra queda brusca de volume rejeita snapshots com menos de 90% do volume atual do destino. Para uma redução intencional:

```sh
uv run cvmdata-export --allow-shrink
```

Códigos de saída: `0` sucesso, `1` falha na exportação, `2` configuração inválida (variáveis `PG*` ausentes).

### Conexão

A conexão usa as variáveis padrão do libpq, lidas pela extensão `postgres` do DuckDB. A senha nunca aparece em SQL, argumento ou log.

| Variável | Obrigatória | Observação |
|---|---|---|
| `PGHOST` | sim | host do Postgres |
| `PGDATABASE` | sim | nome do banco |
| `PGUSER` | sim | usuário de carga |
| `PGPORT` | não | padrão `5432` |
| `PGPASSWORD` | não | depende da autenticação do servidor |

Exemplo local:

```sh
export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=cvm PGUSER=loader PGPASSWORD=loader_poc
uv run cvmdata-export
```

O destino precisa ter as tabelas criadas pelo backend e o schema `staging` pertencente ao usuário de carga. O DDL usado na PoC está em [docker/postgres-poc/init/01_schema.sql](../docker/postgres-poc/init/01_schema.sql).

### Agendamento semanal (GitHub Actions)

O workflow [.github/workflows/weekly.yml](../.github/workflows/weekly.yml) roda toda segunda-feira às **14:00 UTC (11:00 BRT)**, já encadeando as duas etapas no mesmo job:

1. `uv run cvmdata`
2. `uv run cvmdata-export`

Configure em **Settings → Secrets and variables → Actions → New repository secret**: `PGHOST`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` e, opcionalmente, `PGPORT` (o workflow usa `5432` quando ausente). O `concurrency` do workflow impede que uma execução manual ou um retry entre em paralelo com a agendada.

Se o export falhar por rede, baixe o artifact `cvmdata-duckdb` e repita apenas a publicação:

```sh
uv run cvmdata-export --db cvmdata-duckdb/cvmdata.duckdb
```

### PoC local

```sh
docker compose -f docker/postgres-poc/docker-compose.yml up -d --wait

# credenciais descartáveis da PoC (owner roda os testes; loader faz o export)
export PGHOST=127.0.0.1 PGPORT=5432 PGDATABASE=cvm PGUSER=cvm_owner PGPASSWORD=owner_poc
uv run pytest tests/unit/test_export_postgres.py tests/integration/test_export_postgres.py -v

export PGUSER=loader PGPASSWORD=loader_poc
uv run cvmdata-export
```

O roteiro SQL equivalente está em [docker/postgres-poc/export_poc.sql](../docker/postgres-poc/export_poc.sql).

