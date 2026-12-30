"""Descobertas assistidas: máquina de estados, rodadas de entrevista, PRD/ADR e retomada.

Uma **descoberta** é o trabalho que vem antes da tarefa: a pessoa chega com uma ideia vaga,
responde rodadas de perguntas e, dessas respostas, nascem um PRD (o que será feito) e um ADR
(como será feito). Só depois disso a descoberta é quebrada em tarefas do backlog. Nesta
versão nada é gerado por LLM: as perguntas, o PRD, o ADR e a quebra em tarefas chegam nas
próximas entregas; aqui existe apenas a base de servidor (registro, estados, documentos
versionados e espera por pessoa).

**Uma descoberta NÃO é uma run.** Ela tem registro próprio em memória (``DISCOVERIES``,
separado de ``engine.RUNS``), não grava linha em ``runs``, não aparece no quadro
(``GET /api/runs``), não entra nos contadores de fase/status das tarefas e não ocupa vaga de
execução (nunca toca o semáforo do engine). O que ela reusa da esteira é só o barramento de
eventos (um ``EventBus`` por descoberta mais o ``global_bus``), os anexos
(``app/processes/attachments.py``, que gravam em ``data/runs/<id>/attachments``) e o formato
de ``attention``, para o sino somar descobertas e tarefas sem mudança nenhuma no front.

Máquina de estados (``TRANSITIONS``), sempre validada no servidor:

``rascunho`` → ``prd_entrevista`` → ``prd_revisao`` → ``adr_entrevista`` → ``adr_revisao``
→ ``quebra`` → ``concluida``.

A revisão pode voltar para a entrevista da mesma fase (mais uma rodada de perguntas) e
``abandonada`` fica reservada — nenhuma rota desta entrega leva a ela. O corpo das
requisições nunca traz ``status``: quem muda o estado é só este módulo.

**Espera por pessoa:** nos estados de ``WAITING_STATUSES`` a descoberta está parada
esperando alguém responder uma rodada ou revisar um documento. O momento em que a espera
começou fica em ``wait_since`` (regravado a cada espera nova) e vira
``attention = {kind: 'discovery', since, step}``, o mesmo formato de ``RunContext.attention``.

**Retomada após reinício:** ``restore_discoveries`` recarrega do banco as descobertas não
encerradas com rodadas, documentos, ``wait_since`` e um barramento novo, sem iniciar nada
sozinho. Um registro corrompido só é pulado com log: ele nunca impede o servidor de subir.

Todas as funções são síncronas (menos ``delete``) e publicam eventos no laço de eventos: nada
de ``offload`` em volta delas, senão o evento do quadro sairia de outra thread.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional

from app import database
from app.events import EventBus, global_bus
from app.models import (
    Discovery,
    DiscoveryAnswersRequest,
    DiscoveryDoc,
    DiscoveryDocRequest,
    DiscoveryPhase,
    DiscoveryRequest,
    DiscoveryRound,
    DiscoveryStatus,
)
from app.processes import attachments, connections, repos, storage
from app.processes.runner import offload

logger = logging.getLogger(__name__)

# Registro em memória próprio, separado de ``engine.RUNS``: uma descoberta não é uma run e
# não pode vazar para o quadro, para os contadores nem para a vaga de execução.
DISCOVERIES: dict[str, "DiscoveryContext"] = {}

# Tipo de espera da descoberta. Não colide com os das tarefas (budget/plan/review/error) e o
# front ignora kind desconhecido sem quebrar.
ATTENTION_KIND = "discovery"

# Valor do campo ``phase`` nas notificações (as tarefas mandam a fase do quadro ali).
PHASE_LABEL = "descoberta"

_S = DiscoveryStatus  # alias curto: só para a tabela de transições caber em uma linha

# Transições permitidas, explícitas: de cada status, para quais ele pode ir.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    _S.RASCUNHO.value: (_S.PRD_ENTREVISTA.value, _S.ABANDONADA.value),
    _S.PRD_ENTREVISTA.value: (_S.PRD_REVISAO.value, _S.ABANDONADA.value),
    _S.PRD_REVISAO.value: (_S.PRD_ENTREVISTA.value, _S.ADR_ENTREVISTA.value,
                           _S.ABANDONADA.value),
    _S.ADR_ENTREVISTA.value: (_S.ADR_REVISAO.value, _S.ABANDONADA.value),
    _S.ADR_REVISAO.value: (_S.ADR_ENTREVISTA.value, _S.QUEBRA.value, _S.ABANDONADA.value),
    _S.QUEBRA.value: (_S.CONCLUIDA.value, _S.ABANDONADA.value),
    _S.CONCLUIDA.value: (),
    # 'abandonada' não é alcançável por nenhuma rota desta entrega: ela fica na máquina de
    # estados para a tarefa da quebra em tarefas do backlog.
    _S.ABANDONADA.value: (),
}

# Estados em que a descoberta está parada esperando uma pessoa (responder ou revisar).
WAITING_STATUSES = (_S.PRD_ENTREVISTA.value, _S.PRD_REVISAO.value,
                    _S.ADR_ENTREVISTA.value, _S.ADR_REVISAO.value)

# Estados finais: a descoberta já foi encerrada e não aceita mais mudança de conteúdo.
_CLOSED_STATUSES = (_S.CONCLUIDA.value, _S.ABANDONADA.value)

# Para onde a descoberta vai quando a rodada de entrevista da fase é respondida.
_REVIEW_AFTER_ANSWERS: dict[str, DiscoveryStatus] = {
    _S.PRD_ENTREVISTA.value: _S.PRD_REVISAO,
    _S.ADR_ENTREVISTA.value: _S.ADR_REVISAO,
}

# Em que estados cada documento pode ser escrito (o kind tem de casar com a fase atual).
_DOC_STATUSES: dict[str, tuple[str, ...]] = {
    DiscoveryPhase.PRD.value: (_S.PRD_ENTREVISTA.value, _S.PRD_REVISAO.value),
    DiscoveryPhase.ADR.value: (_S.ADR_ENTREVISTA.value, _S.ADR_REVISAO.value),
}

_NOT_FOUND = "descoberta não encontrada"
_ROUND_NOT_FOUND = "rodada não encontrada"
_ROUND_CLOSED = "esta rodada não está aberta: responda a rodada atual da descoberta"
_ALREADY_STARTED = "esta descoberta já foi iniciada: não dá mais para editar os dados dela"
_NO_CONNECTION = "Escolha uma conexão de LLM para esta descoberta antes de iniciá-la."
_CONNECTION_GONE = "A conexão desta descoberta não existe mais: escolha outra antes de iniciar."
_DOC_NOT_FOUND = "documento não encontrado: use prd ou adr"
_CLOSED = "esta descoberta já foi encerrada"
_REPO_NOT_FOUND = "Repositório não cadastrado: escolha um repositório da lista."


class DiscoveryError(Exception):
    """Falha de uma operação com descoberta, com o status HTTP correspondente.

    ``field`` diz qual campo do corpo causou a falha (``repo_id``, ``connection_id``), para a
    interface mostrar a mensagem junto dele; fica ``''`` quando a falha não é de um campo.
    A mensagem é sempre em português, no estilo de ``AttachmentError``/``RepoError``/
    ``ConnectionsError``.
    """

    def __init__(self, status_code: int, message: str, field: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.field = field


class DiscoveryContext:
    """Estado vivo de uma descoberta: registro, rodadas, documentos e barramento de eventos.

    Tudo o que está aqui também está no banco: é o que permite ``restore_discoveries``
    recarregar a descoberta depois de reiniciar o servidor.
    """

    def __init__(self, record: Discovery, rounds: Optional[list[DiscoveryRound]] = None,
                 docs: Optional[list[DiscoveryDoc]] = None,
                 tasks: Optional[list[dict]] = None) -> None:
        self.record = record
        self.rounds: list[DiscoveryRound] = list(rounds or [])
        self.docs: list[DiscoveryDoc] = list(docs or [])
        self.tasks: list[dict] = list(tasks or [])
        self.bus = EventBus()

    # ---- leitura ----
    def current_round(self) -> Optional[DiscoveryRound]:
        """A rodada aberta (sem resposta) de maior ``n``, ou ``None``."""
        open_rounds = [r for r in self.rounds if r.answered_at is None]
        return max(open_rounds, key=lambda r: r.n, default=None)

    def attention(self) -> Optional[dict[str, Any]]:
        """A descoberta espera por uma pessoa? ``None`` ou ``{kind, since, step}``.

        Mesmo formato de ``RunContext.attention``: ``since`` é a hora em que a espera começou
        e ``step`` é o status atual (a "etapa" da descoberta).
        """
        record = self.record
        if record.status.value not in WAITING_STATUSES:
            return None
        return {
            "kind": ATTENTION_KIND,
            "since": record.wait_since or record.started_at or record.created_at,
            "step": record.status.value,
        }

    def summary(self) -> dict[str, Any]:
        """Resumo da descoberta devolvido pela API e publicado nos eventos."""
        record = self.record
        current = self.current_round()
        return {
            # ``task_id`` repete o ``id``: é o que faz a notificação e a chave ``task_id || id``
            # do front funcionarem sem nenhuma mudança na tela.
            "id": record.id,
            "task_id": record.id,
            "title": record.title,
            "description": record.description,
            "status": record.status.value,
            "repo_id": record.repo_id,
            "repo_url": record.repo_url,
            "base_branch": record.base_branch,
            "model": record.model,
            "effort": record.effort,
            "connection_id": record.connection_id,
            "connection_name": record.connection_name,
            "connection_kind": record.connection_kind,
            "attachments": list(record.attachments),
            "token_budget": record.token_budget,
            "tokens": record.tokens,
            "wait_since": record.wait_since,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "started_at": record.started_at,
            "ended_at": record.ended_at,
            "current_round": current.n if current is not None else None,
            # Os três campos a seguir existem só para a notificação reusar _NOTIFICATION_KEYS.
            "phase": PHASE_LABEL,
            "pr_url": "",
            "failed_step": "",
            "attention": self.attention(),
        }

    def detail(self) -> dict[str, Any]:
        """Resumo + rodadas, documentos e tarefas geradas (a tabela nasce vazia)."""
        return {
            **self.summary(),
            "rounds": [r.model_dump(mode="json") for r in self.rounds],
            "docs": [d.model_dump(mode="json") for d in self.docs],
            "tasks": [dict(t) for t in self.tasks],
        }

    # ---- emissão de eventos ----
    def emit(self) -> None:
        """Publica o resumo no barramento da descoberta e no do quadro.

        O front ignora tipos de evento desconhecidos: ``discovery_updated`` no ``global_bus``
        não muda nada nas telas atuais.
        """
        summary = self.summary()
        self.bus.publish({"type": "discovery", "discovery": summary})
        global_bus.publish({"type": "discovery_updated", "discovery": summary})


# ────────────────────────── leitura ──────────────────────────
def require(discovery_id: str) -> DiscoveryContext:
    """Descoberta viva em memória; 404 quando o id não existe."""
    ctx = DISCOVERIES.get(discovery_id)
    if ctx is None:
        raise DiscoveryError(404, _NOT_FOUND)
    return ctx


# ────────────────────────── criação e edição ──────────────────────────
def _persist(ctx: DiscoveryContext) -> None:
    """Grava o registro no banco e atualiza ``updated_at`` na memória."""
    ctx.record.updated_at = time.time()
    database.save_discovery(ctx.record.model_dump())


def _bind(body: DiscoveryRequest) -> tuple[DiscoveryRequest, dict[str, str]]:
    """Resolve o repositório e a conexão da descoberta.

    Com ``repo_id``, o repositório precisa existir (422 no campo ``repo_id``) e ``repo_url``
    passa a ser a URL canônica dele. Sem ``repo_id``, tenta vincular pela URL; URL vazia ou
    de repositório não cadastrado segue sem vínculo. Sem ``connection_id``, herda a conexão
    padrão do repositório vinculado; havendo id, ``connections.snapshot`` traz o nome e o tipo
    do servidor (um id inexistente vira 422 no campo ``connection_id``). ``base_branch`` vazia
    herda a branch base do repositório vinculado, com o mesmo fallback ``'main'`` das runs.

    Devolve o corpo já ajustado e a cópia ``{connection_name, connection_kind}``.
    """
    repo: Optional[dict] = None
    if body.repo_id is not None:
        repo = database.get_repo(body.repo_id)
        if repo is None:
            raise DiscoveryError(422, _REPO_NOT_FOUND, field="repo_id")
        body = body.model_copy(update={"repo_url": repo["url"]})
    else:
        try:
            ref = repos.parse_repo_url(body.repo_url)
        except repos.RepoError:
            ref = None
        if ref is not None:
            repo = database.get_repo_by_slug(ref.slug)
            if repo:
                body = body.model_copy(update={"repo_id": repo["id"]})

    connection_id = (body.connection_id or "").strip() or None
    if connection_id is None and repo:
        connection_id = (repo.get("connection_id") or "") or None
    copy = connections.snapshot(connection_id)
    # A fase do Arquiteto lê o repositório: a descoberta precisa saber de qual branch ler.
    base_branch = (body.base_branch or "").strip()
    if not base_branch and repo:
        base_branch = (repo.get("base_branch") or "").strip()
    return body.model_copy(update={"connection_id": connection_id,
                                   "base_branch": base_branch or "main"}), copy


def create(body: DiscoveryRequest) -> DiscoveryContext:
    """Cria uma descoberta em rascunho, grava no banco, registra em memória e emite."""
    bound, copy = _bind(body)
    record = Discovery(**bound.model_dump(), **copy,
                       status=DiscoveryStatus.RASCUNHO, created_at=time.time())
    ctx = DiscoveryContext(record)
    _persist(ctx)
    DISCOVERIES[record.id] = ctx
    ctx.emit()
    return ctx


def update(ctx: DiscoveryContext, body: DiscoveryRequest) -> DiscoveryContext:
    """Edita os dados de uma descoberta que ainda está em rascunho (409 depois disso).

    O ``status`` nunca é lido do corpo: ele não existe em ``DiscoveryRequest``. Os anexos já
    gravados são mantidos quando o corpo não traz nenhum.
    """
    if ctx.record.status != DiscoveryStatus.RASCUNHO:
        raise DiscoveryError(409, _ALREADY_STARTED)
    bound, copy = _bind(body)
    data = bound.model_dump()
    if not data["attachments"]:
        data["attachments"] = list(ctx.record.attachments)
    ctx.record = ctx.record.model_copy(update={**data, **copy})
    _persist(ctx)
    ctx.emit()
    return ctx


# ─────────────────────── máquina de estados ───────────────────────
def _check_transition(ctx: DiscoveryContext, new_status: DiscoveryStatus) -> None:
    """Confere em ``TRANSITIONS`` se a descoberta pode passar para ``new_status`` (409).

    Fica separada de ``_transition`` para a precondição poder ser validada ANTES de qualquer
    escrita, como ``lifecycle._ensure_startable`` faz com as runs: um pedido repetido responde
    409 sem deixar nada gravado pela metade.
    """
    current = ctx.record.status
    if new_status.value not in TRANSITIONS.get(current.value, ()):
        raise DiscoveryError(
            409,
            f"esta descoberta está em '{current.value}' e não pode passar "
            f"para '{new_status.value}'",
        )


def _transition(ctx: DiscoveryContext, new_status: DiscoveryStatus, wait: bool = False) -> None:
    """Muda o status da descoberta, validando a transição em ``TRANSITIONS`` (409).

    Com ``wait``, grava a hora em que a espera por uma pessoa começou (``wait_since``);
    senão, limpa a espera. Grava no banco e emite o estado novo.
    """
    _check_transition(ctx, new_status)
    now = time.time()
    wait_since = now if wait else None
    ctx.record.status = new_status
    ctx.record.wait_since = wait_since
    ctx.record.ended_at = now if new_status.value in _CLOSED_STATUSES else None
    ctx.record.updated_at = now
    database.set_discovery_status(ctx.record.id, new_status, wait_since)
    ctx.emit()


def _new_round(ctx: DiscoveryContext, phase: DiscoveryPhase, asked_at: float) -> DiscoveryRound:
    """Abre a rodada seguinte (``n`` continua contando ao trocar de fase).

    A rodada nasce sem perguntas: elas chegam com o agente de Produto numa tarefa posterior.
    """
    n = max((r.n for r in ctx.rounds), default=0) + 1
    row = database.save_discovery_round(ctx.record.id, n, phase, [], asked_at)
    round_ = DiscoveryRound(**row)
    ctx.rounds.append(round_)
    return round_


def start(ctx: DiscoveryContext) -> DiscoveryContext:
    """Inicia a descoberta: rascunho → ``prd_entrevista``, com a rodada 1 da fase de PRD.

    Exige uma conexão de LLM que exista (409), grava ``started_at`` e marca a espera pela
    pessoa que vai responder a rodada.

    A precondição de estado é conferida ANTES de qualquer escrita: um segundo start (duplo
    clique ou retry do cliente) responde 409 sem reescrever ``started_at`` e sem abrir uma
    rodada extra, que passaria a ser a "rodada atual" e impediria a resposta da rodada aberta.
    """
    record = ctx.record
    _check_transition(ctx, DiscoveryStatus.PRD_ENTREVISTA)
    if not record.connection_id:
        raise DiscoveryError(409, _NO_CONNECTION)
    if database.get_connection(record.connection_id) is None:
        raise DiscoveryError(409, _CONNECTION_GONE)
    now = time.time()
    record.started_at = now
    _persist(ctx)
    _new_round(ctx, DiscoveryPhase.PRD, now)
    _transition(ctx, DiscoveryStatus.PRD_ENTREVISTA, wait=True)
    return ctx


def answer_round(ctx: DiscoveryContext, n: int, body: DiscoveryAnswersRequest) -> dict:
    """Grava as respostas da rodada aberta e leva a descoberta para a revisão da fase.

    404 quando a rodada não existe; 409 quando ``n`` não é a rodada aberta atual ou quando
    ela já foi respondida (quem decide isso é o próprio UPDATE do banco). Como começa uma
    espera nova (a revisão do documento), ``wait_since`` é regravado.
    """
    record = ctx.record
    target = next((r for r in ctx.rounds if r.n == n), None)
    if target is None:
        raise DiscoveryError(404, _ROUND_NOT_FOUND)
    current = ctx.current_round()
    if current is None or current.n != n:
        raise DiscoveryError(409, _ROUND_CLOSED)
    next_status = _REVIEW_AFTER_ANSWERS.get(record.status.value)
    if next_status is None:
        raise DiscoveryError(
            409, f"esta descoberta não está em uma rodada de entrevista: '{record.status.value}'")
    answered_at = time.time()
    answers = list(body.answers)
    if not database.answer_discovery_round(record.id, n, answers, body.notes, answered_at):
        raise DiscoveryError(409, _ROUND_CLOSED)
    target.answers = answers
    target.notes = body.notes
    target.answered_at = answered_at
    _transition(ctx, next_status, wait=True)
    return target.model_dump(mode="json")


def write_doc(ctx: DiscoveryContext, kind: str, body: DiscoveryDocRequest) -> dict:
    """Escreve (ou aprova) o PRD ou o ADR da descoberta.

    ``kind`` fora de ``prd``/``adr`` responde 404 e um documento fora da fase atual responde
    409. A versão corrente é editada até ser aprovada; depois disso a próxima edição nasce
    como versão nova (ver ``database.write_discovery_doc``). Aprovar o PRD na revisão leva a
    ``adr_entrevista`` abrindo a rodada seguinte, e aprovar o ADR na revisão leva a
    ``quebra``, que não espera por ninguém.
    """
    allowed = _DOC_STATUSES.get(str(kind))
    if allowed is None:
        raise DiscoveryError(404, _DOC_NOT_FOUND)
    record = ctx.record
    if record.status.value not in allowed:
        raise DiscoveryError(
            409,
            f"esta descoberta está em '{record.status.value}': não dá para escrever "
            f"o {kind} agora",
        )
    row = database.write_discovery_doc(record.id, kind, body.content, body.approve)
    doc = DiscoveryDoc(**row)
    ctx.docs = [d for d in ctx.docs if not (d.kind == doc.kind and d.version == doc.version)]
    ctx.docs.append(doc)
    ctx.docs.sort(key=lambda d: (d.kind.value, d.version))
    approved_prd = (body.approve and kind == DiscoveryPhase.PRD.value
                    and record.status == DiscoveryStatus.PRD_REVISAO)
    approved_adr = (body.approve and kind == DiscoveryPhase.ADR.value
                    and record.status == DiscoveryStatus.ADR_REVISAO)
    if approved_prd:
        _new_round(ctx, DiscoveryPhase.ADR, time.time())
        _transition(ctx, DiscoveryStatus.ADR_ENTREVISTA, wait=True)
    elif approved_adr:
        _transition(ctx, DiscoveryStatus.QUEBRA)
    else:
        ctx.emit()
    return doc.model_dump(mode="json")


def add_attachments(ctx: DiscoveryContext, files: list[tuple[str, bytes]]) -> list[str]:
    """Grava anexos da descoberta e devolve a lista completa de nomes.

    Reusa ``attachments.save``: os arquivos ficam em ``data/runs/<discovery_id>/attachments``
    e valem os limites de ``settings``. Uma descoberta já encerrada responde 409.
    """
    record = ctx.record
    if record.status.value in _CLOSED_STATUSES:
        raise DiscoveryError(409, f"{_CLOSED}: não dá mais para anexar arquivos")
    current = list(record.attachments)
    names = attachments.save(record.id, current, files)
    all_names = current + names
    record.attachments = all_names
    _persist(ctx)
    ctx.emit()
    return all_names


# ─────────────────────── exclusão e espera ────────────────────────
async def delete(discovery_id: str) -> bool:
    """Exclui a descoberta, as linhas filhas e o que ela deixou em disco. False se não existe.

    A descoberta não tem workspace nem imagem Docker: ``storage.remove_run`` é reusada só
    para limpar ``data/runs/<id>`` (os anexos).
    """
    if database.get_discovery(discovery_id) is None:
        return False
    DISCOVERIES.pop(discovery_id, None)
    database.delete_discovery(discovery_id)
    global_bus.publish({"type": "discovery_deleted", "discovery_id": discovery_id})
    await offload(storage.remove_run, discovery_id)
    return True


def pending_attention() -> list[tuple[DiscoveryContext, dict[str, Any]]]:
    """Descobertas em memória que esperam por uma pessoa, da espera mais antiga para a mais nova.

    Mesma regra do engine: todas as descobertas, sem limite; empate na hora, pelo id.
    """
    pending: list[tuple[DiscoveryContext, dict[str, Any]]] = []
    for ctx in list(DISCOVERIES.values()):
        attention = ctx.attention()
        if attention is not None:
            pending.append((ctx, attention))
    pending.sort(key=lambda item: (item[1]["since"] or 0, item[0].record.id))
    return pending


# ────────────────────── reinício do servidor ──────────────────────
def _restore(row: dict[str, Any]) -> DiscoveryContext:
    """Recria o ``DiscoveryContext`` a partir do banco (rodadas, documentos e espera)."""
    record = Discovery(
        id=row["id"],
        title=row["title"],
        description=row["description"] or "",
        status=DiscoveryStatus(row["status"]),
        repo_id=row["repo_id"],
        repo_url=row["repo_url"] or "",
        base_branch=row.get("base_branch") or "main",
        connection_id=row["connection_id"],
        connection_name=row["connection_name"] or "",
        connection_kind=row["connection_kind"] or "",
        model=row["model"] or "default",
        effort=row["effort"] or "medium",
        attachments=list(row["attachments"] or []),
        token_budget=row["token_budget"],
        tokens=row["tokens"] or 0,
        wait_since=row["wait_since"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
    )
    return DiscoveryContext(
        record,
        rounds=[DiscoveryRound(**r) for r in row.get("rounds") or []],
        docs=[DiscoveryDoc(**d) for d in row.get("docs") or []],
        tasks=list(row.get("tasks") or []),
    )


def restore_discoveries() -> None:
    """Recarrega do banco as descobertas não encerradas. Nada é iniciado sem o usuário pedir.

    Tudo (a listagem e o laço) está protegido: um registro corrompido ou uma falha de leitura
    não pode impedir o servidor de subir. A descoberta que falhar só fica fora da memória,
    com log, sem mudar o status dela no banco.
    """
    try:
        discovery_ids = database.unfinished_discovery_ids()
        for discovery_id in discovery_ids:
            try:
                row = database.get_discovery_full(discovery_id)
                if row is None:
                    continue
                DISCOVERIES[discovery_id] = _restore(row)
            except Exception:
                logger.exception("não foi possível restaurar a descoberta %s", discovery_id)
                DISCOVERIES.pop(discovery_id, None)
    except Exception:
        logger.exception("não foi possível restaurar as descobertas")
