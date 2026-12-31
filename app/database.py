"""Persistência SQLite dos repositórios cadastrados, das issues importadas, das conexões de LLM
e das runs.

Camada de dados do multi-run: guarda repositórios (``repos``), as issues do GitHub
vistas no cadastro e nas buscas (``repo_issues``), as conexões de LLM (``connections``),
runs, steps e logs em um banco SQLite usando apenas ``sqlite3`` da stdlib, sem ORM. Há uma
única conexão compartilhada (``check_same_thread=False``), protegida por um ``Lock`` para uso
seguro pelas threads do engine. As escritas usam ``with conn:`` (commit/rollback).

Enums são gravados como string (``.value``) e campos JSON são desserializados
na leitura. Os upserts usam ``INSERT ... ON CONFLICT DO UPDATE`` — nunca
``INSERT OR REPLACE``, que apagaria steps e logs em cascata.

A coluna ``runs.repo_id`` (vínculo da tarefa com o repositório) é criada por uma
migração idempotente em ``init_db``: bancos antigos ganham a coluna sem recriar tabelas.
A tabela ``repo_issues`` usa ``CREATE TABLE IF NOT EXISTS``: bancos antigos também a
ganham sem perder nada. Cada issue aparece uma vez por repositório
(``UNIQUE(repo_id, issue_number)``) e fica ``imported`` (virou tarefa), ``ignored``
(desmarcada no cadastro) ou ``deleted`` (a tarefa foi excluída).

A busca de issues novas usa colunas criadas pela mesma migração aditiva
(``_ensure_column``, sem recriar tabelas): ``repos.sync_issues`` (opção "Continuar
trazendo issues novas", desligada por padrão: DEFAULT 0 nos repositórios já cadastrados),
``repos.last_sync_at`` e ``repos.last_sync_error`` (hora e erro da última busca) e
``repo_issues.seen_hash`` (hash do título e do corpo da issue na última vez que a
esteira a viu; NULL nos registros antigos, que a primeira busca só preenche).

Conexões de LLM: a tabela ``connections`` (``CREATE TABLE IF NOT EXISTS``) guarda tipo,
nome, endereço, datas e o resultado do último teste. Ela não tem coluna de chave: as chaves
ficam no keystore (``app/processes/keystore.py``). A coluna ``connections.num_ctx`` (tamanho
do contexto, só nos tipos que usam contexto) vem da migração aditiva e fica NULL nas conexões
existentes. A conexão padrão de cada repositório fica em ``repos.connection_id``, criada pela
migração aditiva. A conexão de cada tarefa fica no ``task_input_json`` (``connection_id`` e a
cópia ``connection_name``/``connection_kind``), consultada com ``json_extract``.
``migrate_initial_connection`` cria, uma única vez, a conexão inicial das instalações antigas
e vincula a ela as tarefas e os repositórios existentes.

Teto de tokens: o padrão de cada repositório fica em ``repos.token_budget`` (inteiro, NULL =
sem limite), criada pela mesma migração aditiva e NULL nos repositórios já cadastrados. O
teto de cada tarefa fica no ``task_input_json`` (``settings.token_budget``).

Descobertas: quatro tabelas estritamente aditivas (``CREATE TABLE IF NOT EXISTS``, nenhuma
coluna das tabelas antigas muda), que um banco já existente ganha sem perder nada:
``discoveries`` (o registro, com o status controlado por um CHECK), ``discovery_rounds`` (as
rodadas de entrevista, ``n`` sequencial por descoberta), ``discovery_docs`` (o PRD e o ADR
versionados; a versão corrente é a de maior ``version`` e ``approved_at`` preenchido a
congela) e ``discovery_tasks`` (as tarefas geradas pela quebra, uma linha por tarefa, com o
payload calculado pelo servidor e o ``run_id`` preenchido quando a tarefa vira run no cadastro
do backlog). As chaves
estrangeiras usam ``ON DELETE CASCADE`` (linhas filhas) e ``ON DELETE SET NULL``
(repositório, conexão e run), para apagar um deles nunca quebrar com
``PRAGMA foreign_keys = ON``.

A tabela ``meta`` (``key``/``value``, ``CREATE TABLE IF NOT EXISTS``) guarda marcas internas
do banco. A marca ``INITIAL_CONNECTION_MARK`` registra que a migração da conexão inicial já foi
decidida (criando a conexão ou não): ela é gravada na primeira subida com o schema novo e, a
partir daí, a migração nunca é reavaliada.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from app.config import settings
from app.models import DiscoveryStatus, LogLine, RunState, RunStatus, StepState, TaskInput

_conn: Optional[sqlite3.Connection] = None
_lock = threading.Lock()

# Status de run considerados finais (gravam ended_at).
_FINAL_STATUSES = (RunStatus.DONE.value, RunStatus.ERROR.value)

_SECONDS_PER_DAY = 86400

# Situação de uma issue do GitHub vista no cadastro do repositório.
ISSUE_IMPORTED = "imported"
ISSUE_IGNORED = "ignored"
ISSUE_DELETED = "deleted"

# Artefato com o resultado do fechamento da issue de origem depois do merge do PR.
ISSUE_CLOSE_OUTPUT = "issue_close.json"

# Marca (tabela meta) de que a migração da conexão inicial já foi decidida. Valores:
# MIGRATION_CREATED (a conexão inicial foi criada) ou MIGRATION_SKIPPED (nada a migrar).
INITIAL_CONNECTION_MARK = "initial_connection"
MIGRATION_CREATED = "created"
MIGRATION_SKIPPED = "skipped"

# Padrões das tarefas de um repositório (colunas editáveis de ``repos``).
_REPO_DEFAULTS: dict[str, Any] = {
    "base_branch": "main",
    "model": "default",
    "effort": "medium",
    "checkpoint_enabled": True,
    "lint_enabled": True,
    "retry_max": 3,
    "cognitive_base_url": "",
    "sync_issues": False,
    "connection_id": None,
    "token_budget": None,
}
_REPO_BOOL_FIELDS = ("checkpoint_enabled", "lint_enabled", "sync_issues")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'idle',
    phase           TEXT NOT NULL DEFAULT 'backlog',
    model           TEXT,
    repo_url        TEXT,
    base_branch     TEXT DEFAULT 'main',
    tokens          INTEGER DEFAULT 0,
    created_at      REAL NOT NULL,
    started_at      REAL,
    ended_at        REAL,
    task_input_json TEXT,
    outputs_json    TEXT
);

CREATE TABLE IF NOT EXISTS steps (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    step_id    TEXT NOT NULL,
    phase      TEXT,
    title      TEXT,
    "desc"     TEXT,
    "type"     TEXT,
    status     TEXT DEFAULT 'pending',
    attempt    INTEGER DEFAULT 1,
    started_at REAL,
    ended_at   REAL,
    extra_json TEXT,
    UNIQUE (run_id, step_id)
);

CREATE TABLE IF NOT EXISTS logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    step_id    TEXT NOT NULL,
    ts         TEXT,
    level      TEXT,
    msg        TEXT,
    created_at REAL DEFAULT (strftime('%s', 'now'))
);

-- slug = 'dono/repo' em minúsculas (chave única); url = forma canônica.
CREATE TABLE IF NOT EXISTS repos (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    slug               TEXT NOT NULL UNIQUE,
    full_name          TEXT NOT NULL,
    url                TEXT NOT NULL,
    base_branch        TEXT NOT NULL DEFAULT 'main',
    model              TEXT NOT NULL DEFAULT 'default',
    effort             TEXT NOT NULL DEFAULT 'medium',
    checkpoint_enabled INTEGER NOT NULL DEFAULT 1,
    lint_enabled       INTEGER NOT NULL DEFAULT 1,
    retry_max          INTEGER NOT NULL DEFAULT 3,
    cognitive_base_url TEXT NOT NULL DEFAULT '',
    created_at         REAL NOT NULL,
    updated_at         REAL
);

-- Issues do GitHub vistas no cadastro do repositório: importadas (viraram tarefa),
-- ignoradas (desmarcadas) ou excluídas (a tarefa foi apagada; o registro fica).
CREATE TABLE IF NOT EXISTS repo_issues (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_id      INTEGER NOT NULL REFERENCES repos(id),
    issue_number INTEGER NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    url          TEXT NOT NULL DEFAULT '',
    state        TEXT NOT NULL CHECK (state IN ('imported', 'ignored', 'deleted')),
    run_id       TEXT REFERENCES runs(id) ON DELETE SET NULL,
    created_at   REAL NOT NULL,
    updated_at   REAL,
    UNIQUE (repo_id, issue_number)
);

-- Conexões de LLM. Sem coluna de chave: as chaves ficam no keystore, fora do banco.
CREATE TABLE IF NOT EXISTS connections (
    id                TEXT PRIMARY KEY,
    kind              TEXT NOT NULL,
    name              TEXT NOT NULL,
    base_url          TEXT NOT NULL DEFAULT '',
    created_at        REAL NOT NULL,
    updated_at        REAL,
    last_test_at      REAL,
    last_test_ok      INTEGER,
    last_test_message TEXT NOT NULL DEFAULT ''
);

-- Marcas internas do banco (ex.: migração da conexão inicial já decidida).
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Descobertas: o trabalho que vem antes da tarefa (ideia vaga → PRD → ADR → quebra). Não é
-- uma run: não tem linha em ``runs``, não entra no quadro e não ocupa vaga de execução. O
-- status é mudado só pelo servidor, e o CHECK garante isso no próprio banco.
CREATE TABLE IF NOT EXISTS discoveries (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'rascunho' CHECK (status IN (
                         'rascunho', 'prd_entrevista', 'prd_revisao', 'adr_entrevista',
                         'adr_revisao', 'quebra', 'concluida', 'abandonada')),
    repo_id          INTEGER REFERENCES repos(id) ON DELETE SET NULL,
    repo_url         TEXT NOT NULL DEFAULT '',
    -- Branch de onde a fase do Arquiteto lê o repositório (herdada do repositório vinculado).
    base_branch      TEXT NOT NULL DEFAULT 'main',
    connection_id    TEXT REFERENCES connections(id) ON DELETE SET NULL,
    connection_name  TEXT NOT NULL DEFAULT '',
    connection_kind  TEXT NOT NULL DEFAULT '',
    model            TEXT NOT NULL DEFAULT 'default',
    effort           TEXT NOT NULL DEFAULT 'medium',
    attachments_json TEXT,
    token_budget     INTEGER,
    tokens           INTEGER NOT NULL DEFAULT 0,
    -- A chave 'juntar numa tarefa só' da tela da quebra, marcada pela pessoa e gravada pelo
    -- servidor: com ela ligada, as tarefas marcadas viram UMA run só no backlog.
    join_tasks       INTEGER NOT NULL DEFAULT 0,
    wait_since       REAL,
    created_at       REAL NOT NULL,
    updated_at       REAL,
    started_at       REAL,
    ended_at         REAL
);

-- Rodadas de entrevista da descoberta: as perguntas da fase e as respostas da pessoa. ``n``
-- é sequencial dentro da descoberta e continua contando ao trocar de fase (prd → adr).
CREATE TABLE IF NOT EXISTS discovery_rounds (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    discovery_id   TEXT NOT NULL REFERENCES discoveries(id) ON DELETE CASCADE,
    n              INTEGER NOT NULL,
    phase          TEXT NOT NULL CHECK (phase IN ('prd', 'adr')),
    questions_json TEXT NOT NULL DEFAULT '[]',
    answers_json   TEXT,
    -- Avaliação da rodada calculada pelo SERVIDOR (JSON), nunca pelo modelo. O que vai aqui
    -- depende da fase da rodada: nas de fase 'prd' é o scorecard da rubrica (itens,
    -- porcentagem, pilares, fechados, pronto, travada, abertos) e nas de fase 'adr' é o
    -- **card do ADR** (secoes, opcoes, conflitos — com a decisão do usuário e o horário dela
    -- —, trechos, perguntas_pendentes, faltando, pronto e travada). Tudo JSON dentro desta
    -- coluna que já existia: a fase do ADR não acrescentou coluna nenhuma e não precisa de
    -- _ensure_column, para um banco antigo continuar abrindo. Nasce NULL: NULL não é
    -- "avaliada e vazia".
    scorecard_json TEXT,
    notes          TEXT NOT NULL DEFAULT '',
    asked_at       REAL NOT NULL,
    answered_at    REAL,
    UNIQUE (discovery_id, n)
);

-- Documentos da descoberta (PRD e ADR), versionados: a versão corrente é a de maior
-- ``version`` e ``approved_at`` preenchido congela a versão (a edição seguinte vira a
-- próxima versão).
CREATE TABLE IF NOT EXISTS discovery_docs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    discovery_id TEXT NOT NULL REFERENCES discoveries(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('prd', 'adr')),
    version      INTEGER NOT NULL,
    markdown     TEXT NOT NULL DEFAULT '',
    approved_at  REAL,
    created_at   REAL NOT NULL,
    updated_at   REAL,
    -- NULL = texto escrito pelo agente; preenchido = versão editada à mão na tela de revisão,
    -- que as rodadas seguintes não sobrescrevem.
    manual_at    REAL,
    UNIQUE (discovery_id, kind, version)
);

-- Tarefas do backlog geradas pela quebra da descoberta. A tabela nasce vazia e é preenchida
-- pela fase 3: ``replace_discovery_tasks`` regrava a lista inteira (``ordem`` de 1 a N pela
-- posição) e ``save_discovery_task_runs`` liga cada linha à run criada no cadastro.
CREATE TABLE IF NOT EXISTS discovery_tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    discovery_id TEXT NOT NULL REFERENCES discoveries(id) ON DELETE CASCADE,
    ordem        INTEGER NOT NULL,
    -- Payload inteiro da tarefa do backlog, calculado pelo SERVIDOR em breakdown_rubric
    -- (ordem, titulo, contexto, o_que_fazer, criterios, criterios_total, depende_de, tamanho,
    -- marcada e a descrição pronta): título e descrição soltos não comportariam tudo isso.
    payload_json TEXT,
    run_id       TEXT REFERENCES runs(id) ON DELETE SET NULL,
    created_at   REAL NOT NULL,
    updated_at   REAL,
    UNIQUE (discovery_id, ordem)
);

CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE INDEX IF NOT EXISTS idx_runs_phase ON runs(phase);
CREATE INDEX IF NOT EXISTS idx_steps_run ON steps(run_id);
CREATE INDEX IF NOT EXISTS idx_logs_run_step ON logs(run_id, step_id);
-- Índice extra: list_runs ordena por created_at DESC.
CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at);
CREATE INDEX IF NOT EXISTS idx_repo_issues_run ON repo_issues(run_id);
-- Descobertas: filtros da lista e leitura das linhas filhas por descoberta.
CREATE INDEX IF NOT EXISTS idx_discoveries_status ON discoveries(status);
CREATE INDEX IF NOT EXISTS idx_discoveries_repo ON discoveries(repo_id);
CREATE INDEX IF NOT EXISTS idx_discovery_rounds_disc ON discovery_rounds(discovery_id, n);
CREATE INDEX IF NOT EXISTS idx_discovery_docs_disc ON discovery_docs(discovery_id, kind, version);
CREATE INDEX IF NOT EXISTS idx_discovery_tasks_disc ON discovery_tasks(discovery_id, ordem);
CREATE INDEX IF NOT EXISTS idx_discovery_tasks_run ON discovery_tasks(run_id);
"""


# ──────────────────────────── infraestrutura ────────────────────────────
def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """Acrescenta a coluna à tabela só se ela ainda não existir (migração idempotente)."""
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db(db_path: str | None = None) -> sqlite3.Connection:
    """Abre (ou reabre) a conexão única e garante o schema.

    ``db_path`` tem precedência sobre ``settings.db_path``; ``':memory:'`` é
    aceito (útil em testes). O diretório pai é criado quando necessário e uma
    conexão já aberta é fechada antes, permitindo reinicializar o banco.
    Bancos antigos ganham a coluna ``runs.repo_id``, a tabela ``repo_issues``, as
    colunas da busca de issues (``repos.sync_issues``, ``repos.last_sync_at``,
    ``repos.last_sync_error`` e ``repo_issues.seen_hash``), a tabela ``connections``, a
    coluna ``connections.num_ctx`` (NULL nas conexões existentes), a coluna
    ``repos.connection_id``, a coluna ``repos.token_budget`` (NULL = sem limite nos
    repositórios existentes) e a tabela ``meta`` sem perder dados. As marcas já gravadas em
    ``meta`` são preservadas.

    As quatro tabelas da descoberta (``discoveries``, ``discovery_rounds``,
    ``discovery_docs`` e ``discovery_tasks``) também são estritamente aditivas: um banco já
    existente as ganha sem perder nada e sem nenhuma coluna das tabelas antigas mudar. As
    colunas ``discoveries.wait_since``, ``discoveries.token_budget`` e
    ``discoveries.base_branch`` passam por ``_ensure_column``, para um banco criado por uma
    versão intermediária ganhá-las sem recriar a tabela. A coluna ``discovery_docs.manual_at``
    (marca da edição manual do documento na tela de revisão) entra pelo mesmo caminho: a
    migração é estritamente aditiva e idempotente — nada é recriado, nada é apagado e rodar
    ``init_db`` de novo sobre o mesmo banco não muda coisa alguma. A coluna
    ``discoveries.join_tasks`` (a chave 'juntar numa tarefa só' da tela da quebra, desligada nas
    descobertas já gravadas) entra pelo mesmo caminho: migração estritamente aditiva e
    idempotente, e um banco existente continua abrindo sem nada recriado. A fase do ADR não exigiu migração
    nenhuma: o card do ADR (seções, opções, conflitos com a decisão do usuário, trechos e
    perguntas pendentes) mora em ``discovery_rounds.scorecard_json``, a mesma coluna que a
    fase do PRD já usava para o scorecard da rubrica.
    """
    global _conn
    path = db_path or settings.db_path
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(_SCHEMA)
        with conn:
            # O índice fica fora do _SCHEMA: num banco antigo a coluna ainda não existe lá.
            _ensure_column(conn, "runs", "repo_id", "INTEGER REFERENCES repos(id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_repo ON runs(repo_id)")
            # Busca de issues novas: desligada nos repositórios já cadastrados.
            _ensure_column(conn, "repos", "sync_issues", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(conn, "repos", "last_sync_at", "REAL")
            _ensure_column(conn, "repos", "last_sync_error", "TEXT NOT NULL DEFAULT ''")
            _ensure_column(conn, "repo_issues", "seen_hash", "TEXT")
            # Conexão padrão do repositório (NULL nos repositórios já cadastrados).
            _ensure_column(conn, "repos", "connection_id", "TEXT REFERENCES connections(id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_repos_connection ON repos(connection_id)")
            # Tamanho do contexto da conexão (NULL nas existentes e nos tipos sem contexto).
            _ensure_column(conn, "connections", "num_ctx", "INTEGER")
            # Teto de tokens padrão das tarefas novas (NULL = sem limite nos já cadastrados).
            _ensure_column(conn, "repos", "token_budget", "INTEGER")
            # Um banco criado por uma versão intermediária da descoberta ganha as colunas
            # novas sem recriar a tabela (nas instalações novas o _SCHEMA já as cria).
            _ensure_column(conn, "discoveries", "wait_since", "REAL")
            _ensure_column(conn, "discoveries", "token_budget", "INTEGER")
            _ensure_column(conn, "discoveries", "base_branch", "TEXT NOT NULL DEFAULT 'main'")
            # Marca da edição manual do documento (NULL nos documentos já gravados pelo agente).
            _ensure_column(conn, "discovery_docs", "manual_at", "REAL")
            # Chave 'juntar numa tarefa só' da tela da quebra (desligada nas descobertas já
            # gravadas): aditiva e idempotente, como as colunas acima.
            _ensure_column(conn, "discoveries", "join_tasks", "INTEGER NOT NULL DEFAULT 0")
        _conn = conn
    return conn


def _get_conn() -> sqlite3.Connection:
    """Devolve a conexão única, inicializando-a sob demanda (lazy)."""
    if _conn is None:
        return init_db()
    return _conn


def _val(x: Any) -> Any:
    """Converte um Enum no seu ``.value``; outros valores passam intactos."""
    return x.value if isinstance(x, Enum) else x


def _dumps(obj: Any) -> str:
    """Serializa para JSON preservando acentos e tolerando tipos não nativos."""
    return json.dumps(obj, ensure_ascii=False, default=str)


def _loads(raw: Optional[str]) -> Any:
    """Desserializa JSON; ``None`` continua ``None``."""
    return json.loads(raw) if raw is not None else None


def _fetchall(sql: str, params: Any = ()) -> list[sqlite3.Row]:
    """Executa uma consulta de leitura sob o lock e devolve todas as linhas."""
    conn = _get_conn()
    with _lock:
        return conn.execute(sql, params).fetchall()


# ──────────────────────────── marcas internas ────────────────────────────
def get_meta(key: str) -> str | None:
    """Valor da marca ``key`` da tabela ``meta``, ou ``None`` quando ela não foi gravada."""
    rows = _fetchall("SELECT value FROM meta WHERE key = ?", (key,))
    return rows[0][0] if rows else None


# ──────────────────────── fechamento da issue de origem ────────────────────────
def issue_close_fields(outputs: Optional[dict]) -> dict:
    """Indicador do fechamento da issue de origem, lido dos artefatos da run.

    ``issue_closed`` só é verdadeiro quando o fechamento foi confirmado (a esteira fechou
    a issue ou ela já estava fechada). ``issue_close_error`` traz o motivo da falha, ou
    texto vazio. Sem artefato (tarefa manual ou PR sem merge), os dois ficam desligados.
    """
    info = outputs.get(ISSUE_CLOSE_OUTPUT) if isinstance(outputs, dict) else None
    if not isinstance(info, dict):
        info = {}
    return {
        "issue_closed": bool(info.get("closed") or info.get("already_closed")),
        "issue_close_error": str(info.get("error") or ""),
    }


# ──────────────────────── conexão gravada na tarefa ────────────────────────
def run_connection_fields(task_input: Any) -> dict:
    """Conexão da tarefa no formato devolvido pela API.

    Devolve ``{'connection_id', 'connection_name', 'connection_kind'}``, a mesma
    representação de ``RunContext.summary()`` nas runs vivas: ``connection_id`` é um texto
    não vazio ou ``None``, e o nome e o tipo são textos (``''`` quando faltam). Quando
    ``task_input`` não é dict (tarefa sem ``task_input``) ou não traz algum dos campos, o
    campo correspondente sai vazio. Nunca lança.
    """
    if not isinstance(task_input, dict):
        task_input = {}
    connection_id = task_input.get("connection_id")
    name = task_input.get("connection_name")
    kind = task_input.get("connection_kind")
    return {
        "connection_id": connection_id if isinstance(connection_id, str) and connection_id else None,
        "connection_name": name if isinstance(name, str) else "",
        "connection_kind": kind if isinstance(kind, str) else "",
    }


# ──────────────────────────── escritas: runs ────────────────────────────
def _write_run(
    conn: sqlite3.Connection, run: RunState, task_input: TaskInput | None, phase: str | None = None
) -> None:
    """Upsert da run na transação de quem chama (não abre nem fecha transação)."""
    task_input_json = task_input.model_dump_json() if task_input is not None else None
    params = (
        run.task_id,
        run.title,
        _val(run.status),
        phase or "backlog",
        run.model,
        run.repo_url,
        run.base_branch,
        run.tokens,
        task_input_json,
        _dumps(run.outputs),
        run.started_at,
        run.ended_at,
        run.started_at or time.time(),
        run.repo_id,
        phase,
    )
    conn.execute(
        """
        INSERT INTO runs (id, title, status, phase, model, repo_url, base_branch,
                          tokens, task_input_json, outputs_json, started_at,
                          ended_at, created_at, repo_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            title = excluded.title,
            status = excluded.status,
            phase = COALESCE(?, runs.phase),
            model = excluded.model,
            repo_url = excluded.repo_url,
            repo_id = COALESCE(excluded.repo_id, runs.repo_id),
            base_branch = excluded.base_branch,
            tokens = excluded.tokens,
            task_input_json = COALESCE(excluded.task_input_json, runs.task_input_json),
            outputs_json = excluded.outputs_json,
            started_at = excluded.started_at,
            ended_at = excluded.ended_at
        """,
        params,
    )


def save_run(
    run: RunState, task_input: TaskInput | None = None, phase: str | None = None
) -> None:
    """Insere ou atualiza uma run (upsert).

    Preserva ``created_at``, a ``phase`` (quando ``phase`` não é informada), o
    ``task_input_json`` (quando ``task_input`` não é informado), o ``repo_id`` já
    gravado (quando ``run.repo_id`` é ``None``) e as linhas filhas em ``steps`` e
    ``logs``. Na inserção, a phase padrão é ``'backlog'``.
    """
    conn = _get_conn()
    with _lock, conn:
        _write_run(conn, run, task_input, phase)


def update_run_status(
    run_id: str, status: Any, phase: str | None = None, started_at: float | None = None
) -> None:
    """Atualiza o status da run (e ``phase``/``started_at``, se informados).

    ``ended_at`` acompanha o status: status finais gravam o horário atual e os demais o
    limpam, senão uma run retomada seria apagada pela retenção no meio do trabalho.
    """
    status_value = _val(status)
    sets = ["status = ?", "ended_at = ?"]
    params: list[Any] = [status_value, time.time() if status_value in _FINAL_STATUSES else None]
    if started_at is not None:
        sets.append("started_at = ?")
        params.append(started_at)
    if phase is not None:
        sets.append("phase = ?")
        params.append(_val(phase))
    params.append(run_id)
    conn = _get_conn()
    with _lock, conn:
        conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE id = ?", params)


def update_run_tokens(run_id: str, tokens: int) -> None:
    """Atualiza o total de tokens consumidos pela run."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute("UPDATE runs SET tokens = ? WHERE id = ?", (tokens, run_id))


def update_run_outputs(run_id: str, outputs: dict) -> None:
    """Grava os artefatos da run (planos, diff, PR), para sobreviverem a um restart."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute("UPDATE runs SET outputs_json = ? WHERE id = ?", (_dumps(outputs), run_id))


# ──────────────────────── escritas: steps e logs ────────────────────────
def save_step(run_id: str, step: StepState) -> None:
    """Insere ou atualiza o estado de um step (upsert). ``step.logs`` não é gravado."""
    params = (
        run_id,
        step.id,
        step.phase,
        step.title,
        step.desc,
        step.type,
        _val(step.status),
        step.attempt,
        step.started_at,
        step.ended_at,
        _dumps(step.extra),
    )
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            """
            INSERT INTO steps (run_id, step_id, phase, title, "desc", "type", status,
                               attempt, started_at, ended_at, extra_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, step_id) DO UPDATE SET
                phase = excluded.phase,
                title = excluded.title,
                "desc" = excluded."desc",
                "type" = excluded."type",
                status = excluded.status,
                attempt = excluded.attempt,
                started_at = excluded.started_at,
                ended_at = excluded.ended_at,
                extra_json = excluded.extra_json
            """,
            params,
        )


def save_log(run_id: str, step_id: str, line: LogLine) -> None:
    """Acrescenta uma linha de log (append-only, ordenada por ``id``).

    ``step_id`` é obrigatório (coluna ``NOT NULL``); ``created_at`` é preenchido
    pelo próprio banco.
    """
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            "INSERT INTO logs (run_id, step_id, ts, level, msg) VALUES (?, ?, ?, ?, ?)",
            (run_id, step_id, line.ts, _val(line.level), line.msg),
        )


def delete_step_logs(run_id: str, step_id: str) -> None:
    """Descarta os logs de uma etapa que vai ser refeita."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute("DELETE FROM logs WHERE run_id = ? AND step_id = ?", (run_id, step_id))


# ──────────────────────────────── leituras ────────────────────────────────
def _run_row_to_dict(row: sqlite3.Row) -> dict:
    """Converte uma linha de ``runs`` em dict, desserializando os campos JSON."""
    data = dict(row)
    data["task_input"] = _loads(data.pop("task_input_json"))
    data["outputs"] = _loads(data.pop("outputs_json"))
    return data


def _step_row_to_dict(row: sqlite3.Row) -> dict:
    """Converte uma linha de ``steps`` em dict, desserializando ``extra``."""
    data = dict(row)
    data["extra"] = _loads(data.pop("extra_json")) or {}
    return data


def get_run(run_id: str) -> dict | None:
    """Retorna a run como dict, ou ``None`` se o id não existir."""
    rows = _fetchall("SELECT * FROM runs WHERE id = ?", (run_id,))
    return _run_row_to_dict(rows[0]) if rows else None


def get_run_full(run_id: str) -> dict | None:
    """Retorna a run com ``steps`` e ``logs``, ambos na ordem de inserção (``id``).

    Cada log traz também ``created_at`` (gravado pelo banco). Devolve ``None``
    se o id não existir.
    """
    run = get_run(run_id)
    if run is None:
        return None
    step_rows = _fetchall("SELECT * FROM steps WHERE run_id = ? ORDER BY id", (run_id,))
    log_rows = _fetchall(
        "SELECT id, run_id, step_id, ts, level, msg, created_at FROM logs "
        "WHERE run_id = ? ORDER BY id",
        (run_id,),
    )
    run["steps"] = [_step_row_to_dict(r) for r in step_rows]
    run["logs"] = [dict(r) for r in log_rows]
    return run


def _task_input_field(field: str) -> str:
    """Campo do ``task_input_json`` da run; NULL quando o JSON é inválido ou não tem o campo."""
    return (
        "CASE WHEN json_valid(task_input_json) "
        f"THEN json_extract(task_input_json, '$.{field}') END"
    )


# Conexão gravada no task_input da run (protegida por json_valid: um JSON inválido vira NULL).
_RUN_CONNECTION = _task_input_field("connection_id")
_RUN_CONNECTION_NAME = _task_input_field("connection_name")
_RUN_CONNECTION_KIND = _task_input_field("connection_kind")
_RUN_CONNECTION_KEYS = ("connection_id", "connection_name", "connection_kind")


def _list_row_to_dict(row: sqlite3.Row) -> dict:
    """Linha do quadro: ``issue`` desserializada, ``needs_completion`` e ``issue_closed`` como
    ``bool`` e a conexão normalizada por ``run_connection_fields``."""
    data = dict(row)
    issue_json = data.pop("issue_json")
    data["issue"] = json.loads(issue_json) if issue_json else None
    data["needs_completion"] = bool(data["needs_completion"])
    data["issue_closed"] = bool(data["issue_closed"])
    connection = {key: data.pop(key, None) for key in _RUN_CONNECTION_KEYS}
    data.update(run_connection_fields(connection))
    return data


def list_runs(
    status: Any = None,
    phase: str | None = None,
    repo_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """Resumo das runs para o quadro (mais recentes primeiro), sem os artefatos.

    Com ``repo_id``, só as runs vinculadas a esse repositório. Sem ``repo_id``, todas
    as runs, inclusive as que ainda não têm vínculo com nenhum repositório. Cada linha
    traz também a ``issue`` de origem (ou ``None``), a marca ``needs_completion``,
    ``issue_closed`` (verdadeiro só quando o artefato ``issue_close.json`` confirma que a
    issue de origem foi fechada ou já estava fechada) e a conexão da tarefa
    (``connection_id``, ``connection_name`` e ``connection_kind``, a cópia gravada no
    ``task_input``), inclusive nas tarefas concluídas. Sem conexão, os campos vêm vazios
    (``None``, ``''`` e ``''``), como em ``run_connection_fields``.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(_val(status))
    if phase is not None:
        clauses.append("phase = ?")
        params.append(_val(phase))
    if repo_id is not None:
        clauses.append("repo_id = ?")
        params.append(repo_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = _fetchall(
        f"""SELECT id, title, status, phase, model, repo_url, repo_id, base_branch, tokens,
                   created_at, started_at, ended_at,
                   COALESCE(json_extract(outputs_json, '$."pr_result.json".pr_url'), '') AS pr_url,
                   json_extract(task_input_json, '$.issue') AS issue_json,
                   COALESCE(json_extract(task_input_json, '$.needs_completion'), 0)
                       AS needs_completion,
                   (COALESCE(json_extract(outputs_json, '$."issue_close.json".closed'), 0)
                    OR COALESCE(json_extract(outputs_json, '$."issue_close.json".already_closed'), 0))
                       AS issue_closed,
                   {_RUN_CONNECTION} AS connection_id,
                   {_RUN_CONNECTION_NAME} AS connection_name,
                   {_RUN_CONNECTION_KIND} AS connection_kind
            FROM runs{where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    )
    return [_list_row_to_dict(r) for r in rows]


def unfinished_run_ids() -> list[str]:
    """Runs que ainda podem ser iniciadas ou retomadas (tudo menos ``done``)."""
    rows = _fetchall("SELECT id FROM runs WHERE status != ? ORDER BY created_at",
                     (RunStatus.DONE.value,))
    return [row[0] for row in rows]


def count_by_phase() -> dict[str, int]:
    """Conta as runs agrupadas por phase."""
    rows = _fetchall("SELECT phase, COUNT(*) FROM runs GROUP BY phase")
    return {row[0]: row[1] for row in rows}


def count_by_status() -> dict[str, int]:
    """Conta as runs agrupadas por status."""
    return {row[0]: row[1] for row in _fetchall("SELECT status, COUNT(*) FROM runs GROUP BY status")}


# ──────────────────────────────── remoção ────────────────────────────────
def expired_run_ids(days: int) -> list[str]:
    """Runs finalizadas há mais de ``days`` dias. ``days <= 0`` = manter para sempre."""
    if days <= 0:
        return []
    rows = _fetchall(
        "SELECT id FROM runs WHERE status IN (?, ?) AND ended_at < ?",
        (*_FINAL_STATUSES, time.time() - days * _SECONDS_PER_DAY),
    )
    return [row[0] for row in rows]


def delete_run(run_id: str) -> None:
    """Apaga a run; steps e logs saem em cascata.

    Na mesma transação, a issue de origem (se houver) fica marcada como ``deleted`` e
    sem ``run_id``: ela não volta sozinha para o backlog. Vale para a exclusão manual
    e para a retenção.
    """
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            "UPDATE repo_issues SET state = ?, run_id = NULL, updated_at = ? WHERE run_id = ?",
            (ISSUE_DELETED, time.time(), run_id),
        )
        conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))


# ──────────────────────────── repositórios ────────────────────────────
_REPO_SELECT = (
    "SELECT repos.*, "
    "(SELECT COUNT(*) FROM runs WHERE runs.repo_id = repos.id) AS task_count "
    "FROM repos"
)


def _repo_row_to_dict(row: sqlite3.Row) -> dict:
    """Converte uma linha de ``repos`` em dict, com os interruptores como ``bool``."""
    data = dict(row)
    for key in _REPO_BOOL_FIELDS:
        data[key] = bool(data[key])
    return data


def _insert_repo(conn: sqlite3.Connection, data: dict) -> int:
    """INSERT do repositório na transação de quem chama. Devolve o id gravado."""
    values = {key: data.get(key, default) for key, default in _REPO_DEFAULTS.items()}
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    cursor = conn.execute(
        f"INSERT INTO repos (slug, full_name, url, {columns}, created_at) "
        f"VALUES (?, ?, ?, {marks}, ?)",
        (data["slug"], data["full_name"], data["url"], *values.values(), time.time()),
    )
    return cursor.lastrowid


def create_repo(data: dict) -> dict:
    """Cadastra um repositório e devolve o registro gravado.

    ``data`` traz ``slug``, ``full_name`` e ``url``; os padrões ausentes usam os valores
    de fábrica (o teto de tokens ausente fica sem limite). Um slug repetido levanta
    ``sqlite3.IntegrityError``.
    """
    conn = _get_conn()
    with _lock, conn:
        repo_id = _insert_repo(conn, data)
    return get_repo(repo_id)


def issue_fingerprint(title: str, body: str) -> str:
    """Hash (sha256 hex) do título e do corpo de uma issue, para detectar mudanças."""
    return hashlib.sha256(f"{title}\0{body}".encode("utf-8")).hexdigest()


_INSERT_REPO_ISSUE = (
    "INSERT INTO repo_issues (repo_id, issue_number, title, url, state, run_id, created_at, "
    "seen_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


def create_repo_with_issues(
    data: dict,
    build_runs: Callable[[int], list[tuple[RunState, TaskInput]]],
    ignored: list[dict],
) -> dict:
    """Cadastra o repositório, as runs das issues importadas e o registro de cada issue.

    Tudo numa única transação: ``build_runs(repo_id)`` monta as runs (cada uma com a
    ``issue`` de origem), que são gravadas junto com o registro ``imported`` (com o
    ``seen_hash`` do título e da descrição); as issues de ``ignored`` ficam registradas
    como ``ignored`` (sem hash). Qualquer exceção (inclusive slug repetido ou a mesma
    issue duas vezes, ``sqlite3.IntegrityError``) desfaz tudo. Devolve o repositório
    gravado, lido depois do commit. ``build_runs`` roda com o lock do banco: ele não pode
    consultar o banco.
    """
    conn = _get_conn()
    now = time.time()
    with _lock, conn:
        repo_id = _insert_repo(conn, data)
        for run, task_input in build_runs(repo_id):
            if task_input.issue is None:
                raise ValueError("tarefa importada sem a issue de origem")
            _write_run(conn, run, task_input)
            conn.execute(
                _INSERT_REPO_ISSUE,
                (repo_id, task_input.issue.number, task_input.title, task_input.issue.url,
                 ISSUE_IMPORTED, run.task_id, now,
                 issue_fingerprint(task_input.title, task_input.description)),
            )
        for issue in ignored:
            conn.execute(
                _INSERT_REPO_ISSUE,
                (repo_id, int(issue["number"]), str(issue.get("title") or ""),
                 str(issue.get("url") or ""), ISSUE_IGNORED, None, now, None),
            )
    return get_repo(repo_id)


def import_repo_issues(
    repo_id: int, items: list[tuple[RunState, TaskInput, str]]
) -> list[str]:
    """Grava as runs das issues novas e o registro ``imported`` de cada uma. Devolve os ids.

    Uma transação só, sob o lock global: cada issue que já tem registro em
    ``repo_issues`` (``imported``, ``ignored`` ou ``deleted``) é pulada. A run e o
    registro são gravados juntos; um ``sqlite3.IntegrityError`` no registro conta como
    "já existe" e a run recém-gravada é apagada na mesma transação. Assim, duas buscas
    simultâneas nunca criam a mesma tarefa duas vezes.
    """
    conn = _get_conn()
    now = time.time()
    saved: list[str] = []
    with _lock, conn:
        for run, task_input, seen_hash in items:
            if task_input.issue is None:
                raise ValueError("tarefa importada sem a issue de origem")
            number = task_input.issue.number
            exists = conn.execute(
                "SELECT 1 FROM repo_issues WHERE repo_id = ? AND issue_number = ?",
                (repo_id, number),
            ).fetchone()
            if exists:
                continue
            _write_run(conn, run, task_input)
            try:
                conn.execute(
                    _INSERT_REPO_ISSUE,
                    (repo_id, number, task_input.title, task_input.issue.url,
                     ISSUE_IMPORTED, run.task_id, now, seen_hash),
                )
            except sqlite3.IntegrityError:
                conn.execute("DELETE FROM runs WHERE id = ?", (run.task_id,))
                continue
            saved.append(run.task_id)
    return saved


def update_repo_issue_seen(repo_id: int, issue_number: int, title: str, seen_hash: str) -> None:
    """Guarda o título e o hash da issue como vistos na última busca."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            "UPDATE repo_issues SET title = ?, seen_hash = ?, updated_at = ? "
            "WHERE repo_id = ? AND issue_number = ?",
            (title, seen_hash, time.time(), repo_id, issue_number),
        )


def set_repo_sync_result(repo_id: int, at: float, error: str) -> None:
    """Grava a hora e o erro (vazio = sem erro) da última busca de issues do repositório."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            "UPDATE repos SET last_sync_at = ?, last_sync_error = ? WHERE id = ?",
            (at, error, repo_id),
        )


def list_repo_issues(repo_id: int) -> list[dict]:
    """Issues registradas no cadastro do repositório, por número."""
    rows = _fetchall(
        "SELECT * FROM repo_issues WHERE repo_id = ? ORDER BY issue_number", (repo_id,)
    )
    return [dict(r) for r in rows]


def get_repo(repo_id: int) -> dict | None:
    """Repositório pelo id, ou ``None``."""
    rows = _fetchall(f"{_REPO_SELECT} WHERE repos.id = ?", (repo_id,))
    return _repo_row_to_dict(rows[0]) if rows else None


def get_repo_by_slug(slug: str) -> dict | None:
    """Repositório pela chave ``dono/repo`` em minúsculas, ou ``None``."""
    rows = _fetchall(f"{_REPO_SELECT} WHERE repos.slug = ?", (slug.lower(),))
    return _repo_row_to_dict(rows[0]) if rows else None


def list_repos() -> list[dict]:
    """Repositórios cadastrados em ordem alfabética, com ``task_count``."""
    rows = _fetchall(f"{_REPO_SELECT} ORDER BY full_name COLLATE NOCASE, repos.id")
    return [_repo_row_to_dict(r) for r in rows]


def list_sync_repos() -> list[dict]:
    """Repositórios com a busca automática de issues ligada (``sync_issues``)."""
    rows = _fetchall(
        f"{_REPO_SELECT} WHERE repos.sync_issues = 1 ORDER BY full_name COLLATE NOCASE, repos.id"
    )
    return [_repo_row_to_dict(r) for r in rows]


def update_repo_defaults(repo_id: int, data: dict) -> dict | None:
    """Atualiza só os padrões das tarefas; slug, url e full_name nunca mudam.

    Só as chaves presentes em ``data`` mudam (``token_budget`` presente e ``None`` grava
    sem limite). Devolve o registro atualizado, ou ``None`` se o id não existir.
    """
    fields = [key for key in _REPO_DEFAULTS if key in data]
    sets = [f"{key} = ?" for key in fields] + ["updated_at = ?"]
    params = [data[key] for key in fields] + [time.time(), repo_id]
    conn = _get_conn()
    with _lock, conn:
        cursor = conn.execute(f"UPDATE repos SET {', '.join(sets)} WHERE id = ?", params)
        changed = cursor.rowcount
    return get_repo(repo_id) if changed else None


def count_repo_runs(repo_id: int) -> int:
    """Quantas runs estão vinculadas ao repositório."""
    rows = _fetchall("SELECT COUNT(*) FROM runs WHERE repo_id = ?", (repo_id,))
    return rows[0][0]


def delete_repo(repo_id: int) -> None:
    """Apaga o cadastro do repositório e os registros das issues dele (nada muda no GitHub)."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute("DELETE FROM repo_issues WHERE repo_id = ?", (repo_id,))
        conn.execute("DELETE FROM repos WHERE id = ?", (repo_id,))


def runs_without_repo() -> list[dict]:
    """Runs ainda sem vínculo, da mais recente para a mais antiga."""
    rows = _fetchall(
        "SELECT id, repo_url, task_input_json, created_at FROM runs "
        "WHERE repo_id IS NULL ORDER BY created_at DESC, rowid DESC"
    )
    result = []
    for row in rows:
        data = dict(row)
        data["task_input"] = _loads(data.pop("task_input_json"))
        result.append(data)
    return result


def link_run_repo(run_id: str, repo_id: int) -> bool:
    """Vincula a run ao repositório só se ela ainda não tiver vínculo."""
    conn = _get_conn()
    with _lock, conn:
        cursor = conn.execute(
            "UPDATE runs SET repo_id = ? WHERE id = ? AND repo_id IS NULL", (repo_id, run_id)
        )
        return cursor.rowcount == 1


# ──────────────────────────── conexões de LLM ────────────────────────────
_CONNECTION_SELECT = (
    "SELECT id, kind, name, base_url, num_ctx, created_at, updated_at, last_test_at, "
    "last_test_ok, last_test_message FROM connections"
)
# _RUN_CONNECTION (connection_id gravado no task_input da run) fica junto de list_runs.


def _connection_row_to_dict(row: sqlite3.Row) -> dict:
    """Linha de ``connections`` como dict, com ``last_test_ok`` como ``bool`` ou ``None``."""
    data = dict(row)
    ok = data.get("last_test_ok")
    data["last_test_ok"] = None if ok is None else bool(ok)
    data["last_test_message"] = data.get("last_test_message") or ""
    return data


def _insert_connection(conn: sqlite3.Connection, connection_id: str, kind: str, name: str,
                       base_url: str, now: float, num_ctx: Optional[int] = None) -> None:
    """INSERT da conexão na transação de quem chama."""
    conn.execute(
        "INSERT INTO connections (id, kind, name, base_url, num_ctx, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (connection_id, kind, name, base_url or "", num_ctx, now),
    )


def create_connection(data: dict) -> dict:
    """Grava uma conexão (``id``, ``kind``, ``name``, ``base_url`` e, opcional, ``num_ctx``)
    e devolve o registro."""
    conn = _get_conn()
    with _lock, conn:
        _insert_connection(conn, data["id"], data["kind"], data["name"],
                           data.get("base_url", ""), time.time(), num_ctx=data.get("num_ctx"))
    return get_connection(data["id"])


def get_connection(connection_id: str) -> dict | None:
    """Conexão pelo id, ou ``None``."""
    rows = _fetchall(f"{_CONNECTION_SELECT} WHERE id = ?", (connection_id,))
    return _connection_row_to_dict(rows[0]) if rows else None


def list_connections() -> list[dict]:
    """Conexões em ordem alfabética do nome."""
    rows = _fetchall(f"{_CONNECTION_SELECT} ORDER BY name COLLATE NOCASE, created_at")
    return [_connection_row_to_dict(r) for r in rows]


def update_connection(connection_id: str, data: dict, reset_test: bool = False) -> dict | None:
    """Atualiza só ``name``, ``base_url`` e ``num_ctx`` (o tipo nunca muda) e grava
    ``updated_at``.

    Com ``reset_test``, limpa também o resultado do último teste (``last_test_at`` e
    ``last_test_ok`` viram NULL e ``last_test_message`` vira ``''``), no mesmo
    ``UPDATE ... WHERE id = ?``: só a linha desta conexão muda.

    Devolve o registro atualizado, ou ``None`` se o id não existir.
    """
    fields = [key for key in ("name", "base_url", "num_ctx") if key in data]
    sets = [f"{key} = ?" for key in fields] + ["updated_at = ?"]
    params: list[Any] = [data[key] for key in fields] + [time.time()]
    if reset_test:
        sets += ["last_test_at = NULL", "last_test_ok = NULL", "last_test_message = ''"]
    params.append(connection_id)
    conn = _get_conn()
    with _lock, conn:
        cursor = conn.execute(f"UPDATE connections SET {', '.join(sets)} WHERE id = ?", params)
        changed = cursor.rowcount
    return get_connection(connection_id) if changed else None


def set_connection_test(connection_id: str, at: float, ok: bool, message: str) -> None:
    """Grava a hora, o resultado e o motivo do último teste da conexão."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            "UPDATE connections SET last_test_at = ?, last_test_ok = ?, last_test_message = ? "
            "WHERE id = ?",
            (at, 1 if ok else 0, message or "", connection_id),
        )


def delete_connection(connection_id: str) -> None:
    """Apaga a conexão (quem chama confere antes se ela está em uso)."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute("DELETE FROM connections WHERE id = ?", (connection_id,))


def count_connections() -> int:
    """Quantas conexões estão cadastradas."""
    return _fetchall("SELECT COUNT(*) FROM connections")[0][0]


def connection_usage(connection_id: str) -> dict:
    """Quem usa a conexão: ``{'runs': [{id, title}], 'repos': [{id, full_name}]}``.

    Só contam as runs não concluídas (``status != 'done'``) com ``connection_id`` no
    ``task_input_json`` e os repositórios com a conexão padrão.
    """
    runs = _fetchall(
        f"SELECT id, title FROM runs WHERE status != ? AND {_RUN_CONNECTION} = ? "
        "ORDER BY created_at, rowid",
        (RunStatus.DONE.value, connection_id),
    )
    repos = _fetchall(
        "SELECT id, full_name FROM repos WHERE connection_id = ? "
        "ORDER BY full_name COLLATE NOCASE, id",
        (connection_id,),
    )
    return {"runs": [dict(r) for r in runs], "repos": [dict(r) for r in repos]}


def _mark_initial_connection(conn: sqlite3.Connection, value: str) -> None:
    """Grava, na transação de quem chama, que a migração da conexão inicial foi decidida."""
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (INITIAL_CONNECTION_MARK, value))


def migrate_initial_connection(connection_id: str, name: str, kind: str) -> dict | None:
    """Cria a conexão inicial de uma instalação antiga e vincula tudo a ela, uma única vez.

    Numa única transação, sob o lock:

    * se a marca ``INITIAL_CONNECTION_MARK`` já existe em ``meta``, a migração já foi
      decidida numa subida anterior: devolve ``None`` sem reavaliar nada. Assim, uma
      instalação nova que depois ganha tarefas ou repositórios sem conexão, ou uma
      instalação migrada cujas conexões foram removidas, nunca ganha uma conexão que o
      usuário não pediu;
    * senão, se já existe alguma conexão ou se não há nenhuma run nem repositório
      (instalação nova), grava a marca ``MIGRATION_SKIPPED`` e devolve ``None``;
    * senão, grava a conexão, copia ``connection_id``, ``connection_name`` e
      ``connection_kind`` para o ``task_input_json`` das runs que ainda não têm conexão, a
      torna padrão dos repositórios sem conexão, grava a marca ``MIGRATION_CREATED`` e
      devolve a conexão criada.
    """
    conn = _get_conn()
    with _lock, conn:
        decided = conn.execute(
            "SELECT 1 FROM meta WHERE key = ?", (INITIAL_CONNECTION_MARK,)
        ).fetchone()
        if decided:
            return None
        has_connections = conn.execute("SELECT 1 FROM connections LIMIT 1").fetchone()
        has_runs = conn.execute("SELECT 1 FROM runs LIMIT 1").fetchone()
        has_repos = conn.execute("SELECT 1 FROM repos LIMIT 1").fetchone()
        if has_connections or (not has_runs and not has_repos):
            _mark_initial_connection(conn, MIGRATION_SKIPPED)
            return None
        _insert_connection(conn, connection_id, kind, name, "", time.time())
        conn.execute(
            "UPDATE runs SET task_input_json = json_set(task_input_json, "
            "'$.connection_id', ?, '$.connection_name', ?, '$.connection_kind', ?) "
            f"WHERE task_input_json IS NOT NULL AND json_valid(task_input_json) "
            f"AND {_RUN_CONNECTION} IS NULL",
            (connection_id, name, kind),
        )
        conn.execute("UPDATE repos SET connection_id = ? WHERE connection_id IS NULL",
                     (connection_id,))
        _mark_initial_connection(conn, MIGRATION_CREATED)
    return get_connection(connection_id)


# ──────────────────────────── descobertas ────────────────────────────
# Status de descoberta considerados finais (gravam ended_at), como _FINAL_STATUSES nas runs.
_DISCOVERY_FINAL_STATUSES = (DiscoveryStatus.CONCLUIDA.value, DiscoveryStatus.ABANDONADA.value)


def _discovery_row_to_dict(row: sqlite3.Row) -> dict:
    """Linha de ``discoveries`` como dict, com ``attachments`` desserializado ([] quando NULL).

    ``join_tasks`` volta como booleano: no banco ela é um inteiro (0/1) e quem a lê é o registro
    em memória da descoberta.
    """
    data = dict(row)
    data["attachments"] = _loads(data.pop("attachments_json")) or []
    data["join_tasks"] = bool(data.get("join_tasks"))
    return data


def _discovery_round_to_dict(row: sqlite3.Row) -> dict:
    """Linha de ``discovery_rounds`` como dict, com perguntas e respostas desserializadas.

    A lista de perguntas volta exatamente como está no banco, sem conversão nenhuma: hoje cada
    pergunta é um objeto ``{item, texto, tipo, opcoes, sugestao}`` e as linhas antigas, com
    perguntas gravadas como strings, continuam voltando como strings (quem normaliza as duas
    formas é ``DiscoveryQuestion``).

    ``scorecard`` volta como o dict que foi gravado, sem conversão: nas rodadas de fase ``prd``
    ele é o scorecard da rubrica e nas de fase ``adr`` é o **card do ADR**. É daqui que
    ``discoveries`` remonta o card depois de reiniciar o servidor, inclusive os conflitos com a
    decisão que a pessoa já tomou.
    """
    data = dict(row)
    data["questions"] = _loads(data.pop("questions_json")) or []
    data["answers"] = _loads(data.pop("answers_json")) or []
    # O scorecard traz o cálculo do servidor: na fase ``prd``, itens/porcentagem/pilares; na
    # fase ``adr``, secoes/opcoes/conflitos/trechos/perguntas_pendentes. Fica NULL enquanto
    # ninguém o preenche: None não é "avaliação vazia".
    data["scorecard"] = _loads(data.pop("scorecard_json"))
    return data


def _discovery_task_to_dict(row: sqlite3.Row) -> dict:
    """Linha de ``discovery_tasks`` como dict, com o ``payload`` desserializado."""
    data = dict(row)
    data["payload"] = _loads(data.pop("payload_json"))
    return data


def save_discovery(data: dict) -> None:
    """Insere ou atualiza a descoberta (upsert por ``id``).

    ``created_at`` só entra na inserção: um salvamento posterior nunca o reescreve.
    ``updated_at`` recebe sempre o horário atual.
    """
    now = time.time()
    values: dict[str, Any] = {
        "title": data.get("title") or "",
        "description": data.get("description") or "",
        "status": _val(data.get("status") or DiscoveryStatus.RASCUNHO),
        "repo_id": data.get("repo_id"),
        "repo_url": data.get("repo_url") or "",
        "base_branch": data.get("base_branch") or "main",
        "connection_id": data.get("connection_id") or None,
        "connection_name": data.get("connection_name") or "",
        "connection_kind": data.get("connection_kind") or "",
        "model": data.get("model") or "default",
        "effort": data.get("effort") or "medium",
        "attachments_json": _dumps(list(data.get("attachments") or [])),
        "token_budget": data.get("token_budget"),
        "tokens": int(data.get("tokens") or 0),
        # A chave 'juntar numa tarefa só' é gravada como inteiro (0/1).
        "join_tasks": 1 if data.get("join_tasks") else 0,
        "wait_since": data.get("wait_since"),
        "started_at": data.get("started_at"),
        "ended_at": data.get("ended_at"),
    }
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    sets = ", ".join(f"{key} = excluded.{key}" for key in values)
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            f"""
            INSERT INTO discoveries (id, {columns}, created_at, updated_at)
            VALUES (?, {marks}, ?, ?)
            ON CONFLICT(id) DO UPDATE SET {sets}, updated_at = excluded.updated_at
            """,
            (data["id"], *values.values(), data.get("created_at") or now, now),
        )


def set_discovery_status(discovery_id: str, status: Any, wait_since: float | None = None) -> None:
    """Grava o status da descoberta, a espera por pessoa e ``ended_at``.

    Como em ``update_run_status``, os status finais gravam o horário atual em ``ended_at`` e
    os demais o limpam.
    """
    status_value = _val(status)
    now = time.time()
    ended_at = now if status_value in _DISCOVERY_FINAL_STATUSES else None
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            "UPDATE discoveries SET status = ?, wait_since = ?, updated_at = ?, ended_at = ? "
            "WHERE id = ?",
            (status_value, wait_since, now, ended_at, discovery_id),
        )


def get_discovery(discovery_id: str) -> dict | None:
    """Descoberta pelo id, ou ``None``."""
    rows = _fetchall("SELECT * FROM discoveries WHERE id = ?", (discovery_id,))
    return _discovery_row_to_dict(rows[0]) if rows else None


def list_discovery_rounds(discovery_id: str) -> list[dict]:
    """Rodadas da descoberta, na ordem em que foram abertas (``n``)."""
    rows = _fetchall("SELECT * FROM discovery_rounds WHERE discovery_id = ? ORDER BY n",
                     (discovery_id,))
    return [_discovery_round_to_dict(r) for r in rows]


def get_discovery_round(discovery_id: str, n: int) -> dict | None:
    """Uma rodada da descoberta pelo número, ou ``None``."""
    rows = _fetchall("SELECT * FROM discovery_rounds WHERE discovery_id = ? AND n = ?",
                     (discovery_id, n))
    return _discovery_round_to_dict(rows[0]) if rows else None


def current_discovery_round(discovery_id: str) -> dict | None:
    """A rodada aberta (sem resposta) de maior ``n``, ou ``None``."""
    rows = _fetchall(
        "SELECT * FROM discovery_rounds WHERE discovery_id = ? AND answered_at IS NULL "
        "ORDER BY n DESC LIMIT 1",
        (discovery_id,),
    )
    return _discovery_round_to_dict(rows[0]) if rows else None


def save_discovery_round(discovery_id: str, n: int, phase: Any, questions: Sequence[Any],
                         asked_at: float, scorecard: dict | None = None) -> dict:
    """Insere ou atualiza uma rodada (upsert por ``(discovery_id, n)``) e devolve a linha.

    Esta camada é neutra quanto ao formato das perguntas: cada pergunta é hoje um objeto
    ``{item, texto, tipo, opcoes, sugestao}`` serializado dentro de ``questions_json`` (o
    vínculo pergunta↔item não precisa de coluna nova nem de migração), e as linhas antigas,
    com perguntas gravadas como strings, continuam válidas — quem normaliza as duas formas é
    ``DiscoveryQuestion``.

    ``scorecard`` é a avaliação da rodada calculada pelo servidor — nas rodadas de fase ``prd``
    o scorecard da rubrica e nas de fase ``adr`` o **card do ADR** (``secoes``, ``opcoes``,
    ``conflitos`` com a decisão do usuário, ``trechos`` e ``perguntas_pendentes``). Os dois
    moram no mesmo ``scorecard_json``, sem coluna nova e sem migração. Fica NULL enquanto
    ninguém a preenche e um upsert sem ela nunca apaga a que já estava gravada (``COALESCE``).
    É por isso que regravar o card do ADR (a decisão de um conflito, por exemplo) é um upsert
    desta mesma função, na linha da rodada em que o card está.
    """
    conn = _get_conn()
    with _lock, conn:
        conn.execute(
            """
            INSERT INTO discovery_rounds (discovery_id, n, phase, questions_json,
                                          scorecard_json, asked_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(discovery_id, n) DO UPDATE SET
                phase = excluded.phase,
                questions_json = excluded.questions_json,
                scorecard_json = COALESCE(excluded.scorecard_json,
                                          discovery_rounds.scorecard_json),
                asked_at = excluded.asked_at
            """,
            (discovery_id, n, _val(phase), _dumps(list(questions or [])),
             _dumps(scorecard) if scorecard is not None else None, asked_at),
        )
    return get_discovery_round(discovery_id, n)


def answer_discovery_round(discovery_id: str, n: int, answers: list[str], notes: str,
                           answered_at: float, scorecard: dict | None = None) -> bool:
    """Grava as respostas só se a rodada ainda estiver aberta. Devolve se gravou.

    O ``WHERE answered_at IS NULL`` é o que permite ao chamador distinguir uma rodada já
    respondida (devolve False) de uma rodada aberta (True), sem corrida entre dois pedidos.

    ``scorecard`` é o cálculo do servidor para a rodada que está sendo fechada: o scorecard da
    rubrica nas rodadas de fase ``prd`` e o **card do ADR** (``secoes``, ``opcoes``,
    ``conflitos``, ``trechos`` e ``perguntas_pendentes``) nas de fase ``adr`` — tudo JSON na
    coluna ``scorecard_json`` que já existe. Sem ele, o ``COALESCE`` preserva o que já estava
    gravado.
    """
    conn = _get_conn()
    with _lock, conn:
        cursor = conn.execute(
            "UPDATE discovery_rounds SET answers_json = ?, notes = ?, "
            "scorecard_json = COALESCE(?, scorecard_json), answered_at = ? "
            "WHERE discovery_id = ? AND n = ? AND answered_at IS NULL",
            (_dumps(list(answers or [])), notes or "",
             _dumps(scorecard) if scorecard is not None else None,
             answered_at, discovery_id, n),
        )
        return cursor.rowcount == 1


def list_discovery_docs(discovery_id: str) -> list[dict]:
    """Documentos da descoberta (PRD e ADR), por tipo e versão."""
    rows = _fetchall(
        "SELECT * FROM discovery_docs WHERE discovery_id = ? ORDER BY kind, version",
        (discovery_id,),
    )
    return [dict(r) for r in rows]


def get_discovery_doc(discovery_id: str, kind: Any, version: int | None = None) -> dict | None:
    """Um documento da descoberta; sem ``version``, a corrente (a de maior versão do tipo)."""
    kind_value = _val(kind)
    if version is None:
        rows = _fetchall(
            "SELECT * FROM discovery_docs WHERE discovery_id = ? AND kind = ? "
            "ORDER BY version DESC LIMIT 1",
            (discovery_id, kind_value),
        )
    else:
        rows = _fetchall(
            "SELECT * FROM discovery_docs WHERE discovery_id = ? AND kind = ? AND version = ?",
            (discovery_id, kind_value, version),
        )
    return dict(rows[0]) if rows else None


def write_discovery_doc(discovery_id: str, kind: Any, markdown: str,
                        approve: bool = False, manual: bool = False) -> dict:
    """Grava o documento da descoberta e devolve a linha gravada.

    Tudo numa única transação, por três caminhos:

    * **editar a corrente** (``approve=False``, ``manual=False``): a versão de maior
      ``version`` ainda não aprovada é atualizada no lugar; quando ela não existe ou já foi
      aprovada, nasce a versão seguinte. O UPDATE toca só em ``markdown``, ``approved_at`` e
      ``updated_at`` — **nunca** em ``manual_at``, para uma versão editada à mão continuar
      marcada depois de regravada.
    * **aprovar** (``approve=True``): o mesmo caminho acima, com ``approved_at`` recebendo o
      horário atual e congelando a versão (a edição seguinte vira a próxima versão). Uma
      versão editada à mão que é aprovada segue com a marca manual intacta.
    * **edição manual** (``manual=True``): SEMPRE nasce a versão seguinte
      (``current['version'] + 1``, ou 1 quando ainda não há nenhuma), com ``manual_at`` no
      horário atual. A versão anterior fica guardada intacta, e a marca diz às rodadas
      seguintes do agente para não sobrescrever o texto escrito pela pessoa.
    """
    kind_value = _val(kind)
    now = time.time()
    approved_at = now if approve else None
    conn = _get_conn()
    with _lock, conn:
        current = conn.execute(
            "SELECT version, approved_at FROM discovery_docs "
            "WHERE discovery_id = ? AND kind = ? ORDER BY version DESC LIMIT 1",
            (discovery_id, kind_value),
        ).fetchone()
        if current is not None and current["approved_at"] is None and not manual:
            version = current["version"]
            conn.execute(
                "UPDATE discovery_docs SET markdown = ?, approved_at = ?, updated_at = ? "
                "WHERE discovery_id = ? AND kind = ? AND version = ?",
                (markdown, approved_at, now, discovery_id, kind_value, version),
            )
        else:
            version = (current["version"] + 1) if current is not None else 1
            conn.execute(
                "INSERT INTO discovery_docs (discovery_id, kind, version, markdown, "
                "approved_at, manual_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (discovery_id, kind_value, version, markdown, approved_at,
                 now if manual else None, now),
            )
    return get_discovery_doc(discovery_id, kind_value, version)


def approve_discovery_doc(discovery_id: str, kind: Any) -> dict | None:
    """Carimba ``approved_at`` na versão corrente do documento, sem criar versão nova.

    É a aprovação de carona (o PRD quando o ADR é aprovado): numa transação, a versão de
    maior ``version`` do tipo recebe ``approved_at`` e ``updated_at`` **só quando ainda está
    com ``approved_at`` NULL**; se ela já estava aprovada, nada é gravado. Devolve a linha
    corrente, ou ``None`` quando a descoberta não tem documento deste tipo.
    """
    kind_value = _val(kind)
    now = time.time()
    conn = _get_conn()
    with _lock, conn:
        current = conn.execute(
            "SELECT version, approved_at FROM discovery_docs "
            "WHERE discovery_id = ? AND kind = ? ORDER BY version DESC LIMIT 1",
            (discovery_id, kind_value),
        ).fetchone()
        if current is None:
            return None
        version = current["version"]
        if current["approved_at"] is None:
            conn.execute(
                "UPDATE discovery_docs SET approved_at = ?, updated_at = ? "
                "WHERE discovery_id = ? AND kind = ? AND version = ?",
                (now, now, discovery_id, kind_value, version),
            )
    return get_discovery_doc(discovery_id, kind_value, version)


def adr_number(discovery_id: str) -> int:
    """Número determinístico do ADR da descoberta (o NNNN de ``docs/adr/NNNN-<slug>.md``).

    É a posição da descoberta na fila dos ADRs já criados, contada pelo ``created_at`` da
    **versão 1** do documento: esse horário nunca muda depois de gravado, então o número é
    estável mesmo que o ADR seja reescrito ou ganhe versões novas. O desempate entre dois
    ADRs criados no mesmo instante é pelo ``discovery_id``. Devolve 0 quando a descoberta
    ainda não tem ADR nenhum.
    """
    rows = _fetchall(
        "SELECT created_at FROM discovery_docs "
        "WHERE discovery_id = ? AND kind = 'adr' AND version = 1",
        (discovery_id,),
    )
    if not rows:
        return 0
    created_at = rows[0]["created_at"]
    counted = _fetchall(
        "SELECT COUNT(*) AS n FROM discovery_docs WHERE kind = 'adr' AND version = 1 "
        "AND (created_at < ? OR (created_at = ? AND discovery_id <= ?))",
        (created_at, created_at, discovery_id),
    )
    return int(counted[0]["n"])


def list_discovery_tasks(discovery_id: str) -> list[dict]:
    """Tarefas da quebra da descoberta, por ``ordem``, com o ``payload`` desserializado."""
    rows = _fetchall("SELECT * FROM discovery_tasks WHERE discovery_id = ? ORDER BY ordem",
                     (discovery_id,))
    return [_discovery_task_to_dict(r) for r in rows]


def replace_discovery_tasks(discovery_id: str, payloads: Sequence[Any]) -> list[dict]:
    """Regrava a lista inteira de tarefas da descoberta, numa ÚNICA transação.

    Apaga as linhas da descoberta e insere uma por payload, com ``ordem`` de 1 a N **pela
    posição na lista** — é o que faz a reordenação feita na tela virar numeração nova — e o
    payload serializado por ``_dumps`` em ``payload_json``, com ``created_at``/``updated_at``
    no horário atual. Devolve a lista relida por ``list_discovery_tasks``.

    **Só serve para a lista ainda NÃO cadastrada no backlog:** apagar as linhas descarta o
    vínculo ``run_id``, então quem confere se alguma tarefa já virou run é o chamador (ver
    ``count_registered_discovery_tasks``).
    """
    conn = _get_conn()
    now = time.time()
    with _lock, conn:
        conn.execute("DELETE FROM discovery_tasks WHERE discovery_id = ?", (discovery_id,))
        for index, payload in enumerate(payloads or ()):
            conn.execute(
                "INSERT INTO discovery_tasks (discovery_id, ordem, payload_json, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?)",
                (discovery_id, index + 1, _dumps(payload), now, now),
            )
    return list_discovery_tasks(discovery_id)


def count_registered_discovery_tasks(discovery_id: str) -> int:
    """Quantas tarefas da descoberta já viraram run (``run_id`` preenchido).

    É a precondição de idempotência do cadastro no backlog: maior que zero significa que a
    descoberta já foi cadastrada, e um segundo pedido responde 409 sem duplicar run nenhuma.
    """
    rows = _fetchall(
        "SELECT COUNT(*) FROM discovery_tasks WHERE discovery_id = ? AND run_id IS NOT NULL",
        (discovery_id,),
    )
    return int(rows[0][0])


def save_discovery_task_runs(
    discovery_id: str, items: Sequence[tuple[int, RunState, TaskInput]]
) -> None:
    """Grava as runs da quebra e liga cada tarefa à sua run, numa ÚNICA transação.

    Cada item é ``(ordem, run, task_input)``: a run é gravada com o mesmo ``_write_run`` das
    demais (nasce parada, em ``backlog``, sem ``started_at``) e ``discovery_tasks.run_id`` é
    preenchido pela chave ``discovery_id`` + ``ordem``, junto de ``updated_at``. A mesma run
    pode aparecer em mais de uma ordem — é a chave 'juntar numa tarefa só' — e nesse caso ela é
    gravada uma vez só e vinculada a todas elas.

    Mesmo padrão de ``create_repo_with_issues``: **nada é publicado aqui**. Quem chama publica
    as runs (``engine.publish_run``) depois do commit, para nunca sobrar metade das runs no ar
    sem o vínculo com a tarefa da descoberta.
    """
    conn = _get_conn()
    now = time.time()
    written: set[str] = set()
    with _lock, conn:
        for ordem, run, task_input in items:
            if run.task_id not in written:
                _write_run(conn, run, task_input)
                written.add(run.task_id)
            conn.execute(
                "UPDATE discovery_tasks SET run_id = ?, updated_at = ? "
                "WHERE discovery_id = ? AND ordem = ?",
                (run.task_id, now, discovery_id, int(ordem)),
            )


def get_discovery_full(discovery_id: str) -> dict | None:
    """A descoberta com ``rounds``, ``docs`` e ``tasks``, ou ``None`` se o id não existir."""
    discovery = get_discovery(discovery_id)
    if discovery is None:
        return None
    discovery["rounds"] = list_discovery_rounds(discovery_id)
    discovery["docs"] = list_discovery_docs(discovery_id)
    discovery["tasks"] = list_discovery_tasks(discovery_id)
    return discovery


def list_discoveries(status: Any = None, repo_id: int | None = None, limit: int = 50,
                     offset: int = 0) -> list[dict]:
    """Descobertas para a lista (mais recentes primeiro), com filtros opcionais."""
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(_val(status))
    if repo_id is not None:
        clauses.append("repo_id = ?")
        params.append(repo_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = _fetchall(
        f"SELECT * FROM discoveries{where} ORDER BY created_at DESC, rowid DESC "
        "LIMIT ? OFFSET ?",
        [*params, limit, offset],
    )
    return [_discovery_row_to_dict(r) for r in rows]


def count_discoveries() -> int:
    """Quantas descobertas existem no banco."""
    return _fetchall("SELECT COUNT(*) FROM discoveries")[0][0]


def unfinished_discovery_ids() -> list[str]:
    """Descobertas que ainda podem continuar (tudo menos ``concluida`` e ``abandonada``)."""
    rows = _fetchall(
        "SELECT id FROM discoveries WHERE status NOT IN (?, ?) ORDER BY created_at",
        _DISCOVERY_FINAL_STATUSES,
    )
    return [row[0] for row in rows]


def delete_discovery(discovery_id: str) -> None:
    """Apaga a descoberta; rodadas, documentos e tarefas saem em cascata."""
    conn = _get_conn()
    with _lock, conn:
        conn.execute("DELETE FROM discoveries WHERE id = ?", (discovery_id,))
