"""Descobertas assistidas: máquina de estados, rodadas de entrevista, PRD/ADR e retomada.

Uma **descoberta** é o trabalho que vem antes da tarefa: a pessoa chega com uma ideia vaga,
responde rodadas de perguntas e, dessas respostas, nascem um PRD (o que será feito) e um ADR
(como será feito). Só depois disso a descoberta é quebrada em tarefas do backlog.

Na fase de Produto (``prd_entrevista``/``prd_revisao``) as perguntas e o PRD **são gerados**
pelo 5º agente (``agents/product/CLAUDE.md``, chamado por ``app/processes/product_agent.py``,
uma única chamada ao modelo por rodada).

Na fase de Arquitetura (``adr_entrevista``/``adr_revisao``) quem responde é o 6º agente
(``agents/architect/CLAUDE.md``, chamado por ``app/processes/architect_agent.py``, também uma
única chamada por rodada). Ela tem três coisas que a fase 1 não tem:

* um **clone só leitura** do repositório vinculado em ``data/workspaces/<discovery_id>``: raso,
  de uma branch só, sem branch nova, sem commit, sem push e sem Docker. Ele nasce quando a
  fase 2 começa, é reaproveitado entre as rodadas e é apagado ao fim da fase e no DELETE. É
  com ele que o Arquiteto roda COM as ferramentas de leitura do harness (Read/Grep/Glob);
  sem repositório vinculado, a rodada vai sem ferramenta nenhuma;
* o **ADR em formato MADR**, montado e validado pelo servidor em
  ``app/processes/adr_rubric.py``: sete seções obrigatórias e pelo menos duas opções com prós
  **e** contras, senão aprovar o documento responde 409;
* o **conflito com o PRD**: dúvida de produto não vira pergunta, vira um conflito apontando o
  pilar do PRD. A pessoa decide entre reabrir só aquela seção — e aí a descoberta volta para
  ``prd_entrevista`` com perguntas apenas dos 4 itens do pilar, preservando as respostas das
  outras seções — ou aceitar e seguir.

Na fase de Quebra (``quebra``) entra o 7º agente (``agents/breakdown/CLAUDE.md``, chamado por
``app/processes/breakdown_agent.py``): UMA única chamada ao modelo, **sem clone e sem ferramenta
nenhuma** (o clone da fase 2 foi apagado na aprovação do ADR), devolvendo as tarefas na ordem de
execução. Numeração, ordem, validade da dependência, contagem de critérios e o texto final de
cada tarefa são recalculados pelo servidor em ``app/processes/breakdown_rubric.py``. Cadastrar no
backlog cria uma run **parada** por tarefa marcada (o mesmo caminho de ``POST /api/runs``, com
PRD.md e ADR.md nos anexos da própria run) e leva a descoberta para ``concluida``: **nenhuma
issue é aberta no GitHub** e nenhuma run inicia sozinha (sem ``lifecycle.start`` e sem tocar o
semáforo).

O que o modelo responde nunca decide sozinho: o vínculo pergunta↔item vem das perguntas
gravadas em ``discovery_rounds.questions_json``, e a porcentagem de cobertura, os pilares, o
corte da fase 2 e a validação das perguntas são recalculados aqui, pelo servidor, com
``app/processes/prd_rubric.py``. Uma porcentagem afirmada pelo modelo é ignorada.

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

As funções são síncronas (menos ``delete``, ``start``, ``answer_round``, ``write_doc``,
``decide_conflict``, ``generate_breakdown`` e ``register_backlog``, que chamam o modelo ou tocam
o disco)
e publicam eventos no laço de eventos: nada de ``offload`` em volta delas, senão o evento do
quadro sairia de outra thread.
"""
from __future__ import annotations

import logging
import time
from datetime import date
from pathlib import Path
from typing import Any, Optional

from app import config, database
from app.config import settings
from app.events import EventBus, global_bus
from app.models import (
    Discovery,
    DiscoveryAnswersRequest,
    DiscoveryBreakdownRequest,
    DiscoveryConflictRequest,
    DiscoveryDoc,
    DiscoveryDocRequest,
    DiscoveryPhase,
    DiscoveryRequest,
    DiscoveryRound,
    DiscoveryStatus,
    TaskInput,
    TaskInputRequest,
    TaskSettings,
)
from app.pipeline import engine
from app.pipeline.llm.errors import FormatNotDeliveredError, ProviderError
from app.pipeline.retry import retry_git
from app.processes import (
    adr_rubric,
    architect_agent,
    attachments,
    breakdown_agent,
    breakdown_rubric,
    connections,
    git_ops,
    prd_rubric,
    product_agent,
    repos,
    storage,
)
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
    # ``prd_entrevista`` é destino das DUAS fases do Arquiteto: é a reabertura de uma seção do
    # PRD pedida pelo usuário diante de um conflito (ver ``decide_conflict``).
    _S.ADR_ENTREVISTA.value: (_S.ADR_REVISAO.value, _S.PRD_ENTREVISTA.value,
                              _S.ABANDONADA.value),
    _S.ADR_REVISAO.value: (_S.ADR_ENTREVISTA.value, _S.QUEBRA.value, _S.PRD_ENTREVISTA.value,
                           _S.ABANDONADA.value),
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
# O PRD também aceita ``adr_revisao``: na revisão dos documentos ele só pode ser **editado à
# mão** (``manual``), nunca aprovado de novo e nunca chamando o Arquiteto.
_DOC_STATUSES: dict[str, tuple[str, ...]] = {
    DiscoveryPhase.PRD.value: (_S.PRD_ENTREVISTA.value, _S.PRD_REVISAO.value,
                               _S.ADR_REVISAO.value),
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
_BUDGET_REACHED = ("o teto de tokens desta descoberta foi atingido: a entrevista foi "
                   "encerrada com o que já havia sido respondido")
_AGENT_FAILED = "o agente de Produto não conseguiu responder esta rodada"
# Mensagem do 409 de quem tenta aprovar o PRD abaixo do corte da fase 2.
_PRD_BELOW_CUT = (
    "O PRD ainda não atingiu o corte para a fase do Arquiteto: {porcentagem}% de cobertura "
    "(mínimo {minimo}%){pilares}. Responda mais uma rodada de perguntas ou libere "
    "manualmente com 'force', que grava as lacunas como perguntas em aberto no próprio PRD."
)
# Mensagem do 409 de quem tenta reescrever o PRD na revisão dos documentos sem marcar a edição
# manual: ali o PRD já foi aprovado, e só a edição à mão grava uma versão nova do documento.
_PRD_NEEDS_MANUAL = ("o PRD desta descoberta já foi aprovado: marque a edição manual para "
                     "gravar uma versão nova do documento")
_ADR_AGENT_FAILED = "o agente de Arquitetura não conseguiu responder esta rodada"
_CLONE_FAILED = ("não foi possível clonar o repositório desta descoberta para o Arquiteto ler: "
                 "confira a URL e a branch base e tente aprovar o PRD de novo")
# Mensagem do 409 de quem tenta aprovar o ADR incompleto. Ao contrário do PRD, aqui não há
# 'force': o caminho é responder mais uma rodada de perguntas do Arquiteto.
_ADR_BELOW_CUT = (
    "O ADR ainda não pode ser aprovado.{faltando}{opcoes} Responda mais uma rodada de "
    "perguntas do Arquiteto antes de aprovar o ADR."
)
_NO_CONFLICT = "esta descoberta não tem conflito em aberto nesse pilar do PRD"
_CONFLICT_WRONG_STATUS = ("esta descoberta está em '{status}': a decisão sobre o conflito só "
                          "vale nas fases do Arquiteto")
# ---- fase 3: a quebra em tarefas do backlog ----
_BREAKDOWN_WRONG_STATUS = ("esta descoberta está em '{status}': a quebra em tarefas só acontece "
                           "com o PRD e o ADR aprovados")
_BREAKDOWN_EMPTY = "a quebra ainda não foi gerada: gere a lista de tarefas antes"
_ALREADY_REGISTERED = "esta descoberta já foi cadastrada no backlog"
# Mesmo texto, com o nome que a trava usa nas precondições da geração e do salvamento.
_BREAKDOWN_LOCKED = _ALREADY_REGISTERED
_NO_MARKED = "marque pelo menos uma tarefa antes de cadastrar no backlog"
_BREAKDOWN_AGENT_FAILED = "o agente de Quebra não conseguiu responder"
_BREAKDOWN_NO_REPO = ("esta descoberta não tem repositório vinculado: escolha um repositório "
                      "antes de cadastrar as tarefas no backlog")

# Os dois documentos da descoberta que acompanham cada run criada pela quebra.
_PRD_ATTACHMENT = "PRD.md"
_ADR_ATTACHMENT = "ADR.md"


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
        # Cobertura do PRD sempre do scorecard VALIDADO da última rodada processada, nunca do
        # que o modelo afirmou na resposta.
        entries = _current_entries(self)
        # O card do ADR é igualmente validado pelo servidor: o que o Arquiteto afirmou sobre
        # estar 'pronto' não entra aqui. As chaves novas não quebram o front atual, que ignora
        # o que não conhece.
        card = _last_adr_card(self)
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
            # A chave 'juntar numa tarefa só' da tela da quebra, gravada pelo servidor.
            "juntar": bool(record.join_tasks),
            "token_budget": record.token_budget,
            "tokens": record.tokens,
            "wait_since": record.wait_since,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "started_at": record.started_at,
            "ended_at": record.ended_at,
            "current_round": current.n if current is not None else None,
            # Fração 0..1 dos itens fechados, os fechados por pilar, se o corte da fase 2 foi
            # atingido e se a entrevista foi encerrada pela trava ou pelo teto de tokens.
            "prd_coverage": round(prd_rubric.coverage(entries), 4),
            "prd_pillars": prd_rubric.pillar_scores(entries),
            "prd_ready": prd_rubric.is_ready(entries),
            "prd_blocked": bool(_last_scorecard(self).get("travada")),
            # Fase do ADR: se o documento já pode ser aprovado, se a fase foi travada pelo teto
            # de tokens e os conflitos com o PRD ainda sem decisão da pessoa.
            "adr_ready": bool(card.get("pronto")),
            "adr_blocked": bool(card.get("travada")),
            "adr_conflitos": adr_rubric.open_conflicts(card.get("conflitos")),
            # Os três campos a seguir existem só para a notificação reusar _NOTIFICATION_KEYS.
            "phase": PHASE_LABEL,
            "pr_url": "",
            "failed_step": "",
            "attention": self.attention(),
        }

    def detail(self) -> dict[str, Any]:
        """Resumo + rodadas, documentos e as tarefas da quebra.

        Cada item de ``tasks`` é a linha de ``discovery_tasks`` (``ordem``, ``run_id`` e o
        ``payload`` calculado pelo servidor: título, contexto, o que fazer, critérios,
        ``criterios_total``, a dependência já validada, tamanho, marcação e a descrição pronta).
        A lista nasce vazia e só é preenchida depois de gerar a quebra.
        """
        record = self.record
        return {
            **self.summary(),
            "rounds": [r.model_dump(mode="json") for r in self.rounds],
            "docs": [d.model_dump(mode="json") for d in self.docs],
            "tasks": [dict(t) for t in self.tasks],
            # O nome do ADR no formato MADR é calculado pelo SERVIDOR (número determinístico de
            # ``database.adr_number`` + slug do título): o cliente só o exibe no cabeçalho do
            # painel e no arquivo baixado. Fica só no detalhe de propósito — ``summary()``
            # continua sem nenhuma consulta ao banco, para o evento SSE não pagar uma query a
            # cada emissão.
            "adr_filename": adr_rubric.adr_filename(database.adr_number(record.id),
                                                    record.title),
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


def _new_round(ctx: DiscoveryContext, phase: DiscoveryPhase, asked_at: float,
               questions: Optional[list[dict]] = None,
               scorecard: Optional[dict[str, Any]] = None) -> DiscoveryRound:
    """Abre a rodada seguinte (``n`` continua contando ao trocar de fase).

    ``questions`` são as perguntas já validadas por ``prd_rubric.validate_questions``: cada uma
    é um objeto ``{item, texto, tipo, opcoes, sugestao}`` e é o ``item`` dela, gravado em
    ``questions_json``, que liga a resposta da pessoa ao item da rubrica na rodada seguinte.
    ``scorecard`` é a avaliação calculada pelo servidor: o scorecard da rubrica nas rodadas de
    fase ``prd`` e o **card do ADR** nas de fase ``adr``, cujas perguntas vêm validadas por
    ``adr_rubric.validate_questions`` e têm como ``item`` a chave da seção do ADR.
    """
    n = max((r.n for r in ctx.rounds), default=0) + 1
    row = database.save_discovery_round(ctx.record.id, n, phase, list(questions or []), asked_at,
                                        scorecard=scorecard)
    round_ = DiscoveryRound(**row)
    ctx.rounds.append(round_)
    return round_


# ─────────────────── dados e cálculo da rodada de Produto ───────────────────
def _budget_reached(record: Discovery) -> bool:
    """O gasto da descoberta chegou ao teto de tokens? Sem teto, nunca."""
    limit = record.token_budget
    return limit is not None and (record.tokens or 0) >= limit


def _prd_markdown(ctx: DiscoveryContext) -> str:
    """O markdown da versão corrente do PRD (a de maior ``version``), ou ``''``."""
    docs = [d for d in ctx.docs if d.kind == DiscoveryPhase.PRD]
    if not docs:
        return ""
    return max(docs, key=lambda d: d.version).markdown or ""


def _prd_rounds(rounds: list[DiscoveryRound]) -> list[DiscoveryRound]:
    """As rodadas da fase de PRD, da primeira para a última."""
    return sorted((r for r in rounds if r.phase == DiscoveryPhase.PRD), key=lambda r: r.n)


def _rounds_with(ctx: DiscoveryContext,
                 answers_now: dict[int, list[str]]) -> list[DiscoveryRound]:
    """As rodadas com as respostas desta requisição aplicadas em memória, sem gravar nada.

    A chamada ao modelo acontece ANTES de fechar a rodada no banco (uma falha do provedor não
    pode deixar a rodada fechada pela metade). Para o prompt e para o vínculo pergunta↔item
    enxergarem as respostas recém-enviadas, elas entram numa cópia da rodada.
    """
    if not answers_now:
        return list(ctx.rounds)
    return [r.model_copy(update={"answers": list(answers_now[r.n])}) if r.n in answers_now else r
            for r in ctx.rounds]


def _answers_by_item(rounds: list[DiscoveryRound]) -> dict[str, str]:
    """Item da rubrica → resposta da pessoa, pareada pelo ÍNDICE da pergunta gravada.

    O vínculo SAI DO BANCO (``questions[i].item`` da rodada, com ``answers[i]``), nunca da
    afirmação do modelo de que respondeu um item. Pergunta sem ``item`` é ignorada, resposta
    sobrando é descartada, resposta faltante conta como vazia e, quando o mesmo item aparece em
    mais de uma rodada, vale a resposta mais recente.
    """
    out: dict[str, str] = {}
    for round_ in _prd_rounds(rounds):
        answers = list(round_.answers or [])
        if not answers:
            continue
        for index, question in enumerate(round_.questions):
            item = (question.item or "").strip()
            if not item:
                continue
            out[item] = answers[index] if index < len(answers) else ""
    return out


def _questions_by_item(rounds: list[DiscoveryRound]) -> dict[str, str]:
    """Item da rubrica → a última pergunta feita para ele (para listar as lacunas)."""
    out: dict[str, str] = {}
    for round_ in _prd_rounds(rounds):
        for question in round_.questions:
            item = (question.item or "").strip()
            if item:
                out[item] = question.texto
    return out


def _asked_questions_by_item(rounds: list[DiscoveryRound]) -> dict[str, dict[str, Any]]:
    """Item da rubrica → a última pergunta GRAVADA para ele, inteira.

    Ao contrário de ``_questions_by_item``, que devolve só o texto para montar a lista de
    lacunas, aqui volta o objeto completo (``item``, ``texto``, ``tipo``, ``opcoes`` e
    ``sugestao``). É o que permite reabrir uma seção do PRD **sem nenhuma chamada ao modelo**:
    as perguntas dos 4 itens do pilar são as que já foram feitas, com o mesmo tipo e as mesmas
    opções de escolha (ver ``decide_conflict``).
    """
    out: dict[str, dict[str, Any]] = {}
    for round_ in _prd_rounds(rounds):
        for question in round_.questions:
            item = (question.item or "").strip()
            if not item:
                continue
            out[item] = {
                "item": item,
                "texto": question.texto,
                "tipo": getattr(question.tipo, "value", question.tipo),
                "opcoes": list(question.opcoes or []),
                "sugestao": question.sugestao,
            }
    return out


def _last_scorecard(ctx: DiscoveryContext) -> dict[str, Any]:
    """O scorecard da última rodada **da fase de PRD** processada pelo servidor, ou ``{}``.

    Só as rodadas de fase ``prd`` são percorridas (mais o filtro por ``itens``): o card do ADR
    mora na mesma coluna ``scorecard_json``, e deixá-lo entrar aqui contaminaria a cobertura, os
    pilares, o corte da fase 2 e o ``prd_blocked`` com dados de outra fase.
    """
    for round_ in reversed(_prd_rounds(ctx.rounds)):
        scorecard = round_.scorecard
        if isinstance(scorecard, dict) and scorecard.get("itens"):
            return scorecard
    return {}


def _current_entries(ctx: DiscoveryContext) -> list[dict[str, Any]]:
    """Os 24 itens da rubrica com o estado atual, já validados pelo servidor.

    Vêm do ``itens`` do scorecard da última rodada processada; antes da primeira rodada, da
    rubrica zerada (``prd_rubric.normalize({}, {}, ())``, 24 itens em ``aberto``). A lista já
    passou por ``normalize``: ela não é revalidada aqui, senão os itens ``respondido`` seriam
    rebaixados por falta do mapa de respostas.
    """
    entries = _last_scorecard(ctx).get("itens")
    if isinstance(entries, list) and entries:
        return [dict(entry) for entry in entries if isinstance(entry, dict)]
    return prd_rubric.normalize({}, {}, ())


def _coverage_history(ctx: DiscoveryContext) -> list[float]:
    """As porcentagens das rodadas de PRD já respondidas, na ordem em que foram respondidas."""
    history: list[float] = []
    for round_ in _prd_rounds(ctx.rounds):
        scorecard = round_.scorecard
        if round_.answered_at is None or not isinstance(scorecard, dict):
            continue
        value = scorecard.get("porcentagem")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            history.append(float(value))
    return history


def _stalled(ctx: DiscoveryContext, porcentagem: float) -> bool:
    """A porcentagem deixou de subir em DUAS rodadas seguidas?

    A série começa em 0.0 (antes da primeira rodada) e termina na porcentagem desta rodada, que
    ainda não está gravada. Duas comparações seguidas sem aumento significam que a entrevista
    parou de progredir: não adianta gastar outra rodada de perguntas.
    """
    series = [0.0] + _coverage_history(ctx) + [float(porcentagem)]
    if len(series) < 3:
        return False
    return series[-1] <= series[-2] and series[-2] <= series[-3]


def _scorecard(entries: list[dict[str, Any]], questions_by_item: dict[str, str],
               travada: bool = False) -> dict[str, Any]:
    """A avaliação da rodada, inteiramente calculada pelo servidor.

    ``porcentagem`` é uma fração 0..1 vinda de ``prd_rubric.coverage`` (nunca da resposta do
    modelo), ``pilares`` traz os fechados por pilar, ``pronto`` é o corte da fase 2 e
    ``abertos`` lista o que ficou em aberto, com a última pergunta feita para cada item.
    """
    return {
        "itens": entries,
        "porcentagem": round(prd_rubric.coverage(entries), 4),
        "pilares": prd_rubric.pillar_scores(entries),
        "fechados": prd_rubric.closed_items(entries),
        "pronto": prd_rubric.is_ready(entries),
        "travada": bool(travada),
        "abertos": prd_rubric.open_entries(entries, questions_by_item),
    }


def _below_cut_message(entries: list[dict[str, Any]]) -> str:
    """Mensagem do 409 de aprovação abaixo do corte, com a porcentagem e os pilares fracos."""
    weak = prd_rubric.weak_pillars(entries)
    detail = ""
    if weak:
        names = ", ".join(f"{p['titulo']} ({p['fechados']}/{prd_rubric.ITEMS_PER_PILLAR})"
                          for p in weak)
        detail = (f" e estes pilares estão abaixo de {prd_rubric.MIN_PER_PILLAR}"
                  f"/{prd_rubric.ITEMS_PER_PILLAR}: {names}")
    return _PRD_BELOW_CUT.format(
        porcentagem=round(prd_rubric.coverage(entries) * 100),
        minimo=round(prd_rubric.MIN_COVERAGE * 100),
        pilares=detail,
    )


# ─────────────────── dados e cálculo da rodada do Arquiteto ───────────────────
# Os itens do PRD que descrevem o escopo e o fora de escopo da solução. São eles que o
# Arquiteto precisa ler para decidir COMO fazer sem extrapolar o que foi combinado.
_SCOPE_ITEMS: tuple[str, ...] = ("5a", "5b", "5c", "5d")
_NO_SCOPE_ANSWER = "(sem resposta gravada para este item)"


def _adr_rounds(rounds: list[DiscoveryRound]) -> list[DiscoveryRound]:
    """As rodadas da fase do ADR, da primeira para a última."""
    return sorted((r for r in rounds if r.phase == DiscoveryPhase.ADR), key=lambda r: r.n)


def _last_adr_card(ctx: DiscoveryContext) -> dict[str, Any]:
    """O card da última rodada de ADR processada pelo servidor, ou ``{}``.

    'Processada' é a rodada de maior ``n`` cujo ``scorecard`` é um dict com ``secoes``: é essa
    chave que distingue o card do ADR do scorecard da rubrica, já que os dois dividem a coluna
    ``discovery_rounds.scorecard_json``. É daqui que o card é remontado depois de reiniciar o
    servidor — inclusive os conflitos com a decisão que a pessoa já tomou.
    """
    round_ = _last_adr_round(ctx)
    card = round_.scorecard if round_ is not None else None
    return card if isinstance(card, dict) else {}


def _last_adr_round(ctx: DiscoveryContext) -> Optional[DiscoveryRound]:
    """A rodada de ADR que carrega o card validado pelo servidor, ou ``None``.

    Mesma regra de ``_last_adr_card`` (a de maior ``n`` cujo ``scorecard`` é um dict com
    ``secoes``), mas devolvendo a RODADA: a decisão de um conflito precisa regravar o card
    exatamente na linha em que ele está, para a escolha da pessoa sobreviver ao reinício do
    servidor (ver ``decide_conflict``).
    """
    for round_ in reversed(_adr_rounds(ctx.rounds)):
        card = round_.scorecard
        if isinstance(card, dict) and "secoes" in card:
            return round_
    return None


def _adr_card(sections: Any, options: Any, conflicts: Any, excerpts: Any, questions: Any,
              travada: bool = False) -> dict[str, Any]:
    """O card da rodada do ADR, inteiramente calculado pelo servidor.

    Guarda o conteúdo validado (``secoes``, ``opcoes``, ``conflitos``, ``trechos`` e as
    ``perguntas_pendentes``) e, junto dele, o que **só o servidor** decide: as seções
    obrigatórias vazias (``faltando``), as opções sem prós e contras (``opcoes_incompletas``),
    se o ADR já pode ser aprovado (``pronto``) e se a fase foi travada pelo teto de tokens
    (``travada``). Nada do que o modelo afirmou sobre progresso entra aqui.
    """
    return {
        "secoes": dict(sections or {}),
        "opcoes": [dict(option) for option in (options or [])],
        "conflitos": [dict(conflict) for conflict in (conflicts or [])],
        "trechos": [dict(excerpt) for excerpt in (excerpts or [])],
        "perguntas_pendentes": [dict(question) for question in (questions or [])],
        "faltando": adr_rubric.missing_sections(sections),
        "opcoes_incompletas": adr_rubric.options_without_pros_and_cons(options),
        "pronto": adr_rubric.is_ready(sections, options),
        "travada": bool(travada),
    }


def _adr_scope(ctx: DiscoveryContext) -> str:
    """O bloco 'escopo e fora de escopo' do prompt do Arquiteto.

    Montado a partir das respostas GRAVADAS dos itens ``5a``/``5b``/``5c``/``5d`` do PRD (o
    vínculo pergunta↔item vem do banco, via ``_answers_by_item``) com os títulos de
    ``prd_rubric.ITEMS_BY_ID``. Item sem resposta aparece com um aviso em vez de sumir: o
    Arquiteto precisa saber o que ainda não foi combinado.
    """
    answers = _answers_by_item(ctx.rounds)
    lines: list[str] = []
    for item_id in _SCOPE_ITEMS:
        definition = prd_rubric.ITEMS_BY_ID.get(item_id) or {}
        title = definition.get("title") or item_id
        answer = (answers.get(item_id) or "").strip()
        lines.append(f"- {item_id} — {title}: {answer or _NO_SCOPE_ANSWER}")
    return "\n".join(lines)


def _approved_prd_markdown(ctx: DiscoveryContext) -> str:
    """O markdown do PRD **aprovado** de maior versão, ou ``''``.

    Quando nenhuma versão foi aprovada ainda (o Arquiteto é chamado dentro da própria aprovação,
    antes de o documento ser gravado como aprovado), cai na versão corrente: é o mesmo texto que
    a pessoa acabou de revisar.
    """
    docs = [d for d in ctx.docs if d.kind == DiscoveryPhase.PRD]
    chosen = [d for d in docs if d.approved_at] or docs
    if not chosen:
        return ""
    return max(chosen, key=lambda d: d.version).markdown or ""


def _adr_below_cut_message(card: dict[str, Any]) -> str:
    """Mensagem do 409 de aprovar o ADR incompleto, a partir do card validado pelo servidor.

    Lista as seções obrigatórias ainda vazias (``faltando``) e, quando faltam alternativas de
    verdade, avisa que o ADR precisa de ao menos duas opções com prós e contras, citando as que
    estão pela metade (``opcoes_incompletas``).
    """
    faltando = [str(title).strip() for title in (card.get("faltando") or []) if str(title).strip()]
    incompletas = [str(title).strip() for title in (card.get("opcoes_incompletas") or [])
                   if str(title).strip()]
    completas = len(adr_rubric.complete_options(card.get("opcoes")))
    missing_text = ""
    if faltando:
        missing_text = (" Estas seções obrigatórias ainda estão vazias: "
                        + ", ".join(faltando) + ".")
    options_text = ""
    if completas < adr_rubric.MIN_OPTIONS:
        options_text = " O ADR precisa de ao menos duas opções com prós e contras"
        options_text += (f" (estas estão incompletas: {', '.join(incompletas)})." if incompletas
                         else f", e hoje há {completas}.")
    return _ADR_BELOW_CUT.format(faltando=missing_text, opcoes=options_text)


def _wait_again(ctx: DiscoveryContext) -> None:
    """Regrava ``wait_since`` para uma espera NOVA dentro do mesmo status.

    A rodada seguinte da entrevista é uma espera nova por uma pessoa, mas
    ``prd_entrevista → prd_entrevista`` não é uma transição válida: por isso o status é
    regravado como está, só com a hora da espera, em vez de passar por ``_transition``.
    """
    now = time.time()
    ctx.record.wait_since = now
    ctx.record.updated_at = now
    database.set_discovery_status(ctx.record.id, ctx.record.status, now)
    ctx.emit()


async def _product_round(ctx: DiscoveryContext,
                         answers_now: dict[int, list[str]]) -> tuple[list[dict], dict[str, Any]]:
    """Uma rodada do agente de Produto: UMA chamada ao modelo e todo o cálculo no servidor.

    O teto de tokens é conferido ANTES de chamar: no teto, devolve o sinal ``travada`` sem
    gastar nada (é por isso que ``product_agent.run_round`` não recebe ``before_call``).

    Depois da chamada, NADA do que o modelo afirmou é aceito direto: as perguntas passam por
    ``prd_rubric.validate_questions``, o scorecard por ``prd_rubric.normalize`` — com o vínculo
    pergunta↔item vindo do BANCO (``_answers_by_item``) — e a porcentagem, os pilares e o corte
    são recalculados aqui. O PRD é gravado como versão corrente, sem aprovar, já com o documento
    COMPLETO (os 6 pilares, escopo, fora de escopo e as premissas assumidas, montados por
    ``prd_rubric.prd_markdown`` a partir das respostas gravadas e do scorecard validado).

    A gravação só acontece quando a versão corrente NÃO foi editada à mão na tela de revisão
    (``_is_manual``): com a marca da edição manual o texto da pessoa é preservado e a rodada
    apenas registra em log que o PRD não foi regravado.

    Devolve ``(perguntas, scorecard)``. Os tokens entram em ``record.tokens`` assim que são
    contados, inclusive quando a chamada falha; a falha do provedor vira
    ``DiscoveryError(502, ...)`` com a mensagem em português do próprio provedor (que nunca
    leva a chave da conexão).
    """
    record = ctx.record
    rounds = _rounds_with(ctx, answers_now)
    answers_by_item = _answers_by_item(rounds)
    questions_by_item = _questions_by_item(rounds)
    if _budget_reached(record):
        logger.info("descoberta %s: %s", record.id, _BUDGET_REACHED)
        entries = prd_rubric.normalize(_current_entries(ctx), answers_by_item, ())
        return [], _scorecard(entries, questions_by_item, travada=True)

    prompt = product_agent.build_prompt(record, rounds, _prd_markdown(ctx),
                                        _current_entries(ctx))

    def count(amount: int) -> None:
        record.tokens = (record.tokens or 0) + max(0, int(amount or 0))

    try:
        data, _tokens = await product_agent.run_round(record, prompt, on_tokens=count)
    except (FormatNotDeliveredError, ProviderError) as exc:
        # Os tokens gastos na tentativa que falhou não se perdem.
        _persist(ctx)
        ctx.emit()
        raise DiscoveryError(502, str(exc) or _AGENT_FAILED) from exc
    _persist(ctx)

    questions = prd_rubric.validate_questions(data.get("perguntas"), _current_entries(ctx))
    entries = prd_rubric.normalize(data.get("scorecard"), answers_by_item,
                                   {q["item"] for q in questions})
    if not _is_manual(ctx, DiscoveryPhase.PRD.value):
        _store_doc(ctx, database.write_discovery_doc(
            record.id, DiscoveryPhase.PRD.value,
            prd_rubric.prd_markdown(data.get("prd"), answers_by_item=answers_by_item,
                                    entries=entries)))
    else:
        logger.info("descoberta %s: o PRD foi editado à mão e não é regravado pelo agente",
                    record.id)
    questions_by_item.update({q["item"]: q["texto"] for q in questions})
    return questions, _scorecard(entries, questions_by_item)


# ─────────────── o clone só leitura e a rodada do Arquiteto ───────────────
def _today() -> str:
    """A data de hoje em ``aaaa-mm-dd``, o formato que o cabeçalho MADR exige."""
    return date.today().isoformat()


def _store_doc(ctx: DiscoveryContext, row: dict[str, Any]) -> DiscoveryDoc:
    """Guarda em ``ctx.docs`` a versão recém-gravada de um documento e a devolve.

    A versão regravada substitui a que estava em memória (mesmo ``kind`` e mesma ``version``),
    para a memória nunca divergir do banco entre duas rodadas.
    """
    doc = DiscoveryDoc(**row)
    ctx.docs = [d for d in ctx.docs if not (d.kind == doc.kind and d.version == doc.version)]
    ctx.docs.append(doc)
    ctx.docs.sort(key=lambda d: (d.kind.value, d.version))
    return doc


def _current_doc(ctx: DiscoveryContext, kind: str) -> Optional[DiscoveryDoc]:
    """A versão CORRENTE do documento ``kind`` (a de maior ``version``), ou ``None``.

    ``kind`` pode vir como ``DiscoveryPhase`` ou como o valor dele em texto, porque é assim que
    as duas rodadas de agente e as rotas chamam.
    """
    wanted = str(getattr(kind, "value", kind))
    docs = [d for d in ctx.docs if d.kind.value == wanted]
    if not docs:
        return None
    return max(docs, key=lambda d: d.version)


def _is_manual(ctx: DiscoveryContext, kind: str) -> bool:
    """A versão corrente do documento foi **editada à mão** na tela de revisão?

    É esta marca (``discovery_docs.manual_at``) que protege o texto da pessoa: com ela, as
    rodadas seguintes do agente de Produto e do de Arquitetura deixam de regravar o documento,
    e o conteúdo editado sobrevive a mais uma rodada ou à decisão de um conflito.
    """
    doc = _current_doc(ctx, kind)
    return bool(doc is not None and doc.manual_at)


def _close_round(ctx: DiscoveryContext, round_: DiscoveryRound,
                 scorecard: Optional[dict[str, Any]] = None) -> None:
    """Fecha no banco uma rodada que não tem o que perguntar, guardando o card nela.

    Acontece quando o Arquiteto já entregou o ADR inteiro (ou o teto de tokens travou a fase)
    logo na primeira rodada: a rodada nasce só para carregar o card validado pelo servidor —
    é de ``discovery_rounds.scorecard_json`` que ele é remontado depois — e é encerrada sem
    resposta nenhuma, em vez de ficar aberta esperando alguém que não tem o que responder.
    """
    now = time.time()
    database.answer_discovery_round(ctx.record.id, round_.n, [], "", now, scorecard=scorecard)
    round_.answers = []
    round_.answered_at = now
    if scorecard is not None:
        round_.scorecard = scorecard


def _clone_path(record: Discovery) -> Path:
    """Onde mora o clone só leitura desta descoberta: ``data/workspaces/<discovery_id>``."""
    return config.WORKSPACES_DIR / record.id


async def _ensure_clone(ctx: DiscoveryContext) -> Optional[Path]:
    """Garante o clone **só leitura** do repositório da descoberta e devolve o caminho.

    Sem ``repo_url`` não há o que clonar: devolve ``None`` e a fase 2 roda assim mesmo, com o
    Arquiteto **sem ferramenta nenhuma** (``architect_agent.run_round`` manda ``no_tools``).

    Com URL, o clone é raso e de uma branch só (``git_ops.clone_readonly``): ele existe apenas
    para o agente LER o código com Read/Grep/Glob. Nunca ganha branch nova, nunca recebe commit
    ou push e nunca vira imagem Docker. Ele é **reaproveitado** entre as rodadas da mesma
    descoberta — já havendo ``.git`` na pasta, nada é clonado de novo — e é apagado ao fim da
    fase 2 (aprovação do ADR) e no DELETE da descoberta, por ``_drop_clone``/``delete``.

    Uma falha de clone vira ``DiscoveryError(502, _CLONE_FAILED)`` depois das tentativas de
    ``retry_git``: o erro é de rede ou de URL/branch, e a mensagem em português diz o que fazer.
    """
    record = ctx.record
    if not (record.repo_url or "").strip():
        return None
    dest = _clone_path(record)
    if (dest / ".git").is_dir():
        return dest

    def on_retry(attempt: int, maximum: int, wait: float) -> None:
        logger.warning("descoberta %s: falha passageira ao clonar — aguardando %.0fs "
                       "(tentativa %d/%d)", record.id, wait, attempt, maximum)

    ok, out = await retry_git(
        lambda: git_ops.clone_readonly(record.repo_url, dest,
                                       branch=record.base_branch or "main"),
        max_attempts=settings.max_retries,
        wait_s=settings.retry_git_wait_s,
        on_retry=on_retry,
    )
    if not ok:
        logger.warning("descoberta %s: clone só leitura falhou: %s", record.id, out)
        raise DiscoveryError(502, _CLONE_FAILED)
    return dest


async def _drop_clone(ctx: DiscoveryContext) -> None:
    """Apaga o clone só leitura da descoberta (fim da fase 2), fora do event loop.

    Usa ``storage.remove_discovery_workspace``, que não chama ``docker_ops``: a descoberta
    nunca teve imagem nem container para recuperar.
    """
    await offload(storage.remove_discovery_workspace, ctx.record.id)


def _merge_conflicts(previous: Any, fresh: Any) -> list[dict[str, Any]]:
    """Os conflitos desta rodada, com as decisões que a pessoa JÁ tomou preservadas.

    O que a pessoa decidiu não volta atrás porque o modelo repetiu (ou esqueceu) o conflito na
    rodada seguinte: os conflitos já decididos do card anterior entram primeiro, com a decisão
    intacta, e dos novos (que nascem sempre sem decisão, por ``adr_rubric.normalize_conflicts``)
    só passam os que ainda não existem — mesmo pilar e mesma descrição contam como o mesmo
    conflito.
    """
    out = [dict(conflict) for conflict in adr_rubric.decided_conflicts(previous)]
    seen = {(str(c.get("pilar")), str(c.get("descricao"))) for c in out}
    for conflict in fresh or []:
        key = (str(conflict.get("pilar")), str(conflict.get("descricao")))
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(conflict))
    return out


async def _architect_round(ctx: DiscoveryContext,
                           answers_now: dict[int, list[str]]) -> tuple[list[dict], dict[str, Any]]:
    """Uma rodada do agente de Arquitetura: UMA chamada ao modelo e todo o cálculo no servidor.

    Espelho exato de ``_product_round``, com a mesma economia: o teto de tokens é conferido
    ANTES de qualquer chamada e, no teto, a função devolve o card atual marcado como
    ``travada`` sem gastar nada (é por isso que ``architect_agent.run_round`` não recebe
    ``before_call``). O clone só leitura é garantido (ou dispensado, quando não há repositório
    vinculado) e o prompt é montado dentro de ``offload``, porque ele lê o disco.

    Depois da chamada, NADA do que o modelo afirmou é aceito direto: as seções passam por
    ``adr_rubric.normalize_sections``, as opções por ``normalize_options``, os conflitos por
    ``normalize_conflicts`` (com as decisões já tomadas preservadas por ``_merge_conflicts``),
    as perguntas por ``adr_rubric.validate_questions`` e os trechos são conferidos contra o
    clone por ``architect_agent.validate_excerpts``. O ADR é gravado como versão corrente, sem
    aprovar, no MADR que o **servidor** monta (``adr_rubric.adr_markdown``).

    A gravação só acontece quando a versão corrente NÃO foi editada à mão na tela de revisão
    (``_is_manual``): com a marca da edição manual o texto da pessoa é preservado e a rodada
    apenas registra em log que o ADR não foi regravado. O card continua sendo calculado e
    devolvido igual — só o texto do documento é preservado.

    Devolve ``(perguntas, card)``. Os tokens entram em ``record.tokens`` assim que são contados,
    inclusive quando a chamada falha; a falha do provedor vira ``DiscoveryError(502, ...)`` com
    a mensagem em português do próprio provedor (que nunca leva a chave da conexão).
    """
    record = ctx.record
    previous = _last_adr_card(ctx)
    if _budget_reached(record):
        logger.info("descoberta %s: %s", record.id, _BUDGET_REACHED)
        return [], _adr_card(previous.get("secoes"), previous.get("opcoes"),
                             previous.get("conflitos"), previous.get("trechos"),
                             previous.get("perguntas_pendentes"), travada=True)

    workspace = await _ensure_clone(ctx)
    prompt = await offload(architect_agent.build_prompt, record, _approved_prd_markdown(ctx),
                           _adr_scope(ctx), _rounds_with(ctx, answers_now), workspace)

    def count(amount: int) -> None:
        record.tokens = (record.tokens or 0) + max(0, int(amount or 0))

    try:
        data, _tokens = await architect_agent.run_round(record, prompt, workspace,
                                                        on_tokens=count)
    except (FormatNotDeliveredError, ProviderError) as exc:
        # Os tokens gastos na tentativa que falhou não se perdem.
        _persist(ctx)
        ctx.emit()
        raise DiscoveryError(502, str(exc) or _ADR_AGENT_FAILED) from exc
    _persist(ctx)

    secoes = adr_rubric.normalize_sections(data.get("adr"))
    opcoes = adr_rubric.normalize_options(data.get("opcoes"))
    conflitos = _merge_conflicts(previous.get("conflitos"),
                                 adr_rubric.normalize_conflicts(data.get("conflitos")))
    perguntas = adr_rubric.validate_questions(data.get("perguntas"))
    trechos = await offload(architect_agent.validate_excerpts, workspace, data.get("trechos"))
    if not _is_manual(ctx, DiscoveryPhase.ADR.value):
        _store_doc(ctx, database.write_discovery_doc(
            record.id,
            DiscoveryPhase.ADR.value,
            adr_rubric.adr_markdown(secoes, opcoes, conflitos,
                                    status=adr_rubric.STATUS_PROPOSTA, date=_today()),
        ))
    else:
        logger.info("descoberta %s: o ADR foi editado à mão e não é regravado pelo agente",
                    record.id)
    return perguntas, _adr_card(secoes, opcoes, conflitos, trechos, perguntas)


async def start(ctx: DiscoveryContext) -> DiscoveryContext:
    """Inicia a descoberta: rascunho → ``prd_entrevista``, com a rodada 1 da fase de PRD.

    Exige uma conexão de LLM que exista (409), grava ``started_at`` e marca a espera pela
    pessoa que vai responder a rodada. A rodada 1 já nasce com as perguntas do agente de
    Produto e com o scorecard calculado pelo servidor (``_product_round``).

    A precondição de estado é conferida ANTES de qualquer escrita: um segundo start (duplo
    clique ou retry do cliente) responde 409 sem reescrever ``started_at`` e sem abrir uma
    rodada extra, que passaria a ser a "rodada atual" e impediria a resposta da rodada aberta.

    Se o modelo falhar, a descoberta não fica pela metade: o status continua em ``rascunho``,
    nenhuma rodada é aberta e o 502 sobe para quem chamou tentar de novo.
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
    questions, scorecard = await _product_round(ctx, {})
    _new_round(ctx, DiscoveryPhase.PRD, now, questions=questions, scorecard=scorecard)
    _transition(ctx, DiscoveryStatus.PRD_ENTREVISTA, wait=True)
    return ctx


async def answer_round(ctx: DiscoveryContext, n: int, body: DiscoveryAnswersRequest) -> dict:
    """Grava as respostas da rodada aberta e decide o rumo da entrevista.

    As precondições são exatamente as de sempre, nesta ordem: 404 quando a rodada não existe,
    409 quando ``n`` não é a rodada aberta atual e 409 quando a descoberta não está em uma
    rodada de entrevista.

    Só depois vem a chamada ao modelo, e ela acontece ANTES de fechar a rodada no banco, de
    propósito: uma falha do provedor deixa a rodada aberta para a pessoa responder de novo, em
    vez de criar um beco sem saída. O UPDATE ainda pode devolver False (rodada já respondida
    por outro pedido) e virar 409, descartando o resultado.

    Na fase do PRD a rodada é avaliada pelo agente de Produto (uma única chamada) e o servidor
    recalcula tudo. A entrevista é encerrada — ``prd_revisao``, com ``travada`` e as lacunas no
    scorecard gravado — quando o corte foi atingido, quando o teto de tokens chegou, quando a
    porcentagem não subiu em duas rodadas seguidas ou quando não sobrou pergunta para fazer;
    senão, a rodada ``n+1`` é aberta na mesma fase com as perguntas novas e ``wait_since`` é
    regravado por ``_wait_again`` (o status continua ``prd_entrevista``).

    Na fase do ADR quem responde é o agente de Arquitetura (também uma única chamada) e o
    servidor valida tudo. Havendo **conflito com o PRD em aberto**, a rodada é fechada com o
    card, nenhuma rodada nova é aberta e a descoberta CONTINUA em ``adr_entrevista``: as
    perguntas ficam guardadas em ``card['perguntas_pendentes']`` até a pessoa decidir o
    conflito (``decide_conflict``). Sem conflito, a fase é encerrada em ``adr_revisao`` quando
    o ADR já está pronto, quando o teto de tokens chegou ou quando não sobrou pergunta; senão,
    a rodada ``n+1`` nasce na mesma fase com as perguntas novas e o card.

    Devolve o ``model_dump`` da rodada respondida: é nele que vai o scorecard com ``abertos``,
    ou seja, o que ficou em aberto.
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
    answers = list(body.answers)
    is_prd = record.status == DiscoveryStatus.PRD_ENTREVISTA
    phase = DiscoveryPhase.PRD if is_prd else DiscoveryPhase.ADR
    questions: list[dict] = []
    scorecard: Optional[dict[str, Any]] = None
    # Conflitos com o PRD ainda sem decisão da pessoa: eles SEGURAM a fase do Arquiteto.
    held: list[dict[str, Any]] = []
    ended = True
    if is_prd:
        questions, scorecard = await _product_round(ctx, {n: answers})
        budget = _budget_reached(record)
        stalled = _stalled(ctx, scorecard.get("porcentagem") or 0.0)
        if budget:
            logger.info("descoberta %s: %s", record.id, _BUDGET_REACHED)
        scorecard["travada"] = bool(budget or stalled)
        ended = bool(scorecard.get("pronto")) or budget or stalled or not questions
    else:
        questions, card = await _architect_round(ctx, {n: answers})
        budget = _budget_reached(record)
        if budget:
            logger.info("descoberta %s: %s", record.id, _BUDGET_REACHED)
        card["travada"] = bool(budget)
        scorecard = card
        held = adr_rubric.open_conflicts(card.get("conflitos"))
        ended = not held and (bool(card.get("pronto")) or budget or not questions)
    answered_at = time.time()
    if not database.answer_discovery_round(record.id, n, answers, body.notes, answered_at,
                                          scorecard=scorecard):
        raise DiscoveryError(409, _ROUND_CLOSED)
    target.answers = answers
    target.notes = body.notes
    target.answered_at = answered_at
    if scorecard is not None:
        target.scorecard = scorecard
    if held:
        # Conflito com o PRD esperando a decisão da pessoa: a rodada fecha com o card e a
        # descoberta continua em ``adr_entrevista``, sem abrir rodada nova. As perguntas desta
        # rodada ficam em ``card['perguntas_pendentes']`` até ``decide_conflict``.
        _wait_again(ctx)
    elif ended:
        _transition(ctx, next_status, wait=True)
    else:
        _new_round(ctx, phase, time.time(), questions=questions,
                   scorecard=scorecard if phase == DiscoveryPhase.ADR else None)
        _wait_again(ctx)
    return target.model_dump(mode="json")


async def write_doc(ctx: DiscoveryContext, kind: str, body: DiscoveryDocRequest) -> dict:
    """Escreve (ou aprova) o PRD ou o ADR da descoberta.

    ``kind`` fora de ``prd``/``adr`` responde 404 e um documento fora da fase atual responde
    409. A versão corrente é editada até ser aprovada; depois disso a próxima edição nasce
    como versão nova (ver ``database.write_discovery_doc``). Aprovar o ADR na revisão leva a
    ``quebra``, que não espera por ninguém, e apaga o clone só leitura (fim da fase 2).

    **A edição manual da tela de revisão** (``manual: true``) grava SEMPRE uma versão nova do
    documento, deixando a anterior guardada intacta, e marca o texto como editado à mão: a
    partir daí as rodadas do agente de Produto e do de Arquitetura deixam de sobrescrevê-lo.
    Ela não aprova nada — vindo junto de ``approve``, a aprovação vence e a marca manual é
    descartada (``manual = body.manual and not body.approve``).

    **O PRD em ``adr_revisao``** só pode ser escrito como edição manual: sem ``manual`` a
    resposta é 409 em português (``_PRD_NEEDS_MANUAL``). Esse caminho não chama o Arquiteto e
    não muda o status da descoberta.

    **O corte da fase 2:** aprovar o PRD só passa para ``adr_entrevista`` com a cobertura
    mínima (``prd_rubric.is_ready``: ≥ 85% e nenhum pilar abaixo de 2 de 4). Abaixo disso a
    resposta é 409 e a descoberta continua em ``prd_revisao``. Com ``force`` no corpo (a
    liberação manual do usuário), o documento é gravado com as lacunas anexadas como a seção
    'Perguntas em aberto', para nada se perder ao seguir mesmo assim.

    **Aprovar o PRD chama o Arquiteto** (por isso a função é assíncrona): a rodada 1 do ADR é
    gerada ANTES de o documento ser gravado como aprovado, de propósito — uma falha do provedor
    (502) deixa a descoberta em ``prd_revisao`` com o PRD ainda NÃO aprovado, em vez de pela
    metade. Só depois da resposta do agente o PRD é aprovado, a rodada do ADR é aberta com as
    perguntas e o card, e a descoberta passa para ``adr_entrevista``.

    **O corte do ADR:** aprovar o ADR exige ``adr_rubric.is_ready`` sobre o card validado pelo
    servidor (nenhuma das sete seções obrigatórias vazia e pelo menos duas opções com prós E
    contras). Abaixo disso a resposta é 409 em português — e aqui não há ``force``: o caminho é
    responder mais uma rodada de perguntas do Arquiteto. Aprovando, o que é gravado não é o
    conteúdo cru e sim ``adr_rubric.finalize_markdown``, que põe ``status: aceita`` e a data no
    cabeçalho MADR e garante as decisões de conflito registradas em 'Mais informações', sem
    apagar o texto que a pessoa editou.

    **A aprovação é dos DOIS documentos:** aprovar o ADR carimba ``approved_at`` também na
    versão corrente do PRD (``database.approve_discovery_doc``), sem criar versão nova dele —
    é o 'Aprovar e quebrar' da tela de revisão, que leva a descoberta para ``quebra``.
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
    # Na revisão dos documentos o PRD só pode ser EDITADO À MÃO: sem a marca, a escrita é
    # recusada em português em vez de regravar o documento que já foi aprovado.
    if (kind == DiscoveryPhase.PRD.value
            and record.status == DiscoveryStatus.ADR_REVISAO and not body.manual):
        raise DiscoveryError(409, _PRD_NEEDS_MANUAL)
    # A edição manual nunca aprova: vindo junto de ``approve``, a aprovação é que vale.
    manual = bool(body.manual) and not body.approve
    content = body.content
    approved_prd = (body.approve and kind == DiscoveryPhase.PRD.value
                    and record.status == DiscoveryStatus.PRD_REVISAO)
    approved_adr = (body.approve and kind == DiscoveryPhase.ADR.value
                    and record.status == DiscoveryStatus.ADR_REVISAO)
    if approved_prd:
        entries = _current_entries(ctx)
        if not prd_rubric.is_ready(entries):
            if not body.force:
                raise DiscoveryError(409, _below_cut_message(entries))
            # Liberação manual abaixo do corte: as lacunas ficam registradas no próprio PRD.
            lacunas = prd_rubric.open_items_markdown(
                prd_rubric.open_entries(entries, _questions_by_item(ctx.rounds)))
            if lacunas:
                content = content.rstrip() + "\n\n" + lacunas
    card: dict[str, Any] = {}
    questions: list[dict] = []
    if approved_adr:
        # O corte do ADR é conferido ANTES de gravar: nada é aprovado pela metade.
        card = _last_adr_card(ctx)
        if not adr_rubric.is_ready(card.get("secoes"), card.get("opcoes")):
            raise DiscoveryError(409, _adr_below_cut_message(card))
        content = adr_rubric.finalize_markdown(content, adr_rubric.STATUS_ACEITA, _today(),
                                               card.get("conflitos"))
    if approved_prd:
        # O Arquiteto responde antes de a aprovação ser gravada: 502 aqui deixa a descoberta
        # em ``prd_revisao`` com o PRD ainda não aprovado e sem nenhuma rodada de ADR.
        questions, card = await _architect_round(ctx, {})
    row = database.write_discovery_doc(record.id, kind, content, body.approve, manual=manual)
    doc = _store_doc(ctx, row)
    if approved_prd:
        budget = _budget_reached(record)
        if budget:
            logger.info("descoberta %s: %s", record.id, _BUDGET_REACHED)
        card["travada"] = bool(budget)
        held = adr_rubric.open_conflicts(card.get("conflitos"))
        round_ = _new_round(ctx, DiscoveryPhase.ADR, time.time(), questions=questions,
                            scorecard=card)
        _transition(ctx, DiscoveryStatus.ADR_ENTREVISTA, wait=True)
        if not held and (bool(card.get("pronto")) or budget or not questions):
            # Não há o que perguntar: a rodada nasce só para guardar o card validado e já se
            # fecha, e a descoberta segue direto para a revisão do ADR.
            _close_round(ctx, round_, card)
            _transition(ctx, DiscoveryStatus.ADR_REVISAO, wait=True)
    elif approved_adr:
        # 'Aprovar e quebrar' grava ``approved_at`` nos DOIS documentos: o PRD é carimbado na
        # própria versão corrente, sem nascer versão nova.
        prd_row = database.approve_discovery_doc(record.id, DiscoveryPhase.PRD.value)
        if prd_row is not None:
            _store_doc(ctx, prd_row)
        _transition(ctx, DiscoveryStatus.QUEBRA)
        # Fim da fase 2: o clone só leitura não tem mais para que existir.
        await _drop_clone(ctx)
    else:
        ctx.emit()
    return doc.model_dump(mode="json")


def _pillar_questions(ctx: DiscoveryContext, pilar: str) -> list[dict[str, Any]]:
    """As perguntas dos 4 itens de um pilar do PRD, montadas **sem chamar o modelo**.

    Reabrir uma seção por causa de um conflito não gasta token nenhum: cada item do pilar
    volta com a última pergunta já gravada para ele (com o mesmo tipo e as mesmas opções de
    escolha, via ``_asked_questions_by_item``) e, quando o item nunca foi perguntado, com uma
    pergunta de tipo ``texto`` derivada do título dele em ``prd_rubric.ITEMS_BY_ID``.

    A lista ainda passa por ``prd_rubric.validate_questions``, para o vínculo pergunta↔item
    gravado em ``questions_json`` ter exatamente o mesmo formato das rodadas do agente.
    """
    asked = _asked_questions_by_item(ctx.rounds)
    questions: list[dict[str, Any]] = []
    for definition in prd_rubric.ITEMS_BY_PILLAR.get(pilar, []):
        item = definition["id"]
        previous = asked.get(item)
        if previous is not None:
            questions.append(dict(previous))
            continue
        questions.append({
            "item": item,
            "texto": (f"Revisando o item {item} do PRD — {definition['title']}: o que vale "
                      f"agora?"),
            "tipo": prd_rubric.TIPO_TEXTO,
            "opcoes": [],
            "sugestao": "",
        })
    return prd_rubric.validate_questions(questions, _current_entries(ctx))


async def decide_conflict(ctx: DiscoveryContext, body: DiscoveryConflictRequest) -> dict:
    """Registra a decisão da pessoa sobre um conflito entre o ADR e o PRD.

    O Arquiteto não pergunta coisa de produto: ele emite um conflito apontando o pilar do PRD,
    e a fase fica parada até alguém escolher um dos dois caminhos:

    * ``reabrir`` — a descoberta volta para ``prd_entrevista`` com uma rodada nova contendo
      **apenas os 4 itens daquele pilar**. Nada das outras seções é apagado: as rodadas e as
      respostas já gravadas continuam no banco e só os itens reperguntados voltam a ``aberto``
      (``prd_rubric`` faz isso pelos ``asked_now``);
    * ``aceitar`` — segue na fase do Arquiteto: havendo perguntas guardadas no card, elas viram
      a rodada de ADR seguinte; não havendo, a descoberta vai para ``adr_revisao``.

    Erros, nesta ordem: 409 quando a descoberta não está em ``adr_entrevista`` nem em
    ``adr_revisao`` e 409 quando não há conflito EM ABERTO naquele pilar.

    Nos dois caminhos a escolha é gravada no card da rodada de ADR (``scorecard_json``) **e**
    no próprio ADR, em 'Mais informações': ela sobrevive ao reinício do servidor sem coluna
    nova. Nenhuma chamada ao modelo acontece aqui.

    **O cuidado com o documento editado à mão:** quando a versão corrente do ADR tem a marca da
    edição manual, o corpo escrito pela pessoa é preservado — a decisão entra por
    ``adr_rubric.finalize_markdown``, que só reescreve o cabeçalho MADR e acrescenta a linha do
    conflito em 'Mais informações', em vez de remontar o documento a partir do card. Nos dois
    casos a gravação é da própria versão corrente (sem ``manual=True``): decidir um conflito
    não infla a versão do documento.
    """
    record = ctx.record
    if record.status.value not in (_S.ADR_ENTREVISTA.value, _S.ADR_REVISAO.value):
        raise DiscoveryError(409, _CONFLICT_WRONG_STATUS.format(status=record.status.value))
    round_ = _last_adr_round(ctx)
    card = dict(round_.scorecard) if round_ is not None and isinstance(round_.scorecard, dict) \
        else {}
    pilar = (body.pilar or "").strip()
    pending = [c for c in adr_rubric.open_conflicts(card.get("conflitos"))
               if str(c.get("pilar") or "").strip() == pilar]
    if round_ is None or not pending:
        raise DiscoveryError(409, _NO_CONFLICT)

    now = time.time()
    conflitos: list[dict[str, Any]] = []
    for raw in card.get("conflitos") or []:
        conflict = dict(raw)
        decided = str(conflict.get("decisao") or "").strip()
        if not decided and str(conflict.get("pilar") or "").strip() == pilar:
            conflict["decisao"] = body.decisao
            conflict["decidido_em"] = now
        conflitos.append(conflict)
    card["conflitos"] = conflitos
    database.save_discovery_round(
        record.id, round_.n, round_.phase,
        [q.model_dump(mode="json") for q in round_.questions],
        round_.asked_at or now, scorecard=card)
    round_.scorecard = card
    # A escolha fica escrita no próprio documento, não só no card. Com a versão corrente editada
    # à mão, o corpo da pessoa é preservado: ``finalize_markdown`` só refaz o cabeçalho MADR e
    # acrescenta a linha da decisão em 'Mais informações'.
    if _is_manual(ctx, DiscoveryPhase.ADR.value):
        current = _current_doc(ctx, DiscoveryPhase.ADR.value)
        markdown = adr_rubric.finalize_markdown(current.markdown if current else "",
                                                adr_rubric.STATUS_PROPOSTA, _today(), conflitos)
    else:
        markdown = adr_rubric.adr_markdown(card.get("secoes"), card.get("opcoes"), conflitos,
                                           status=adr_rubric.STATUS_PROPOSTA, date=_today())
    # Sem ``manual=True``: é regravação da própria versão corrente, que não deve inflar a versão.
    _store_doc(ctx, database.write_discovery_doc(record.id, DiscoveryPhase.ADR.value, markdown))

    opened: Optional[DiscoveryRound] = None
    if body.decisao == adr_rubric.DECISION_REOPEN:
        opened = _new_round(ctx, DiscoveryPhase.PRD, time.time(),
                            questions=_pillar_questions(ctx, pilar))
        _transition(ctx, DiscoveryStatus.PRD_ENTREVISTA, wait=True)
    else:
        pendentes = [dict(q) for q in card.get("perguntas_pendentes") or []]
        if pendentes:
            opened = _new_round(ctx, DiscoveryPhase.ADR, time.time(), questions=pendentes,
                                scorecard=card)
            _wait_again(ctx)
        elif record.status == DiscoveryStatus.ADR_REVISAO:
            # Já estava na revisão: só a espera é renovada (não há transição para si mesmo).
            _wait_again(ctx)
        else:
            _transition(ctx, DiscoveryStatus.ADR_REVISAO, wait=True)
    return {
        "discovery": ctx.summary(),
        "round": opened.model_dump(mode="json") if opened is not None else None,
    }


# ─────────────────── a quebra em tarefas do backlog (fase 3) ───────────────────
def _check_breakdown(ctx: DiscoveryContext) -> None:
    """Precondições da fase 3, conferidas ANTES de qualquer escrita (409 em português).

    Duas, nesta ordem: a descoberta ainda NÃO pode ter sido cadastrada no backlog e precisa
    estar em ``quebra`` (o PRD e o ADR já aprovados). A marca do cadastro é a linha de
    ``discovery_tasks`` com ``run_id`` preenchido — é ela que faz um segundo pedido virar 409
    em vez de um lote de runs duplicadas.

    A marca vem **antes** do status de propósito: o cadastro termina em ``concluida``, então um
    segundo ``POST /api/discoveries/{id}/backlog`` precisa ouvir 'já foi cadastrada'
    (``_ALREADY_REGISTERED``) — e não a mensagem genérica de status errado, que não avisaria
    nada sobre o cadastro já feito.
    """
    record = ctx.record
    if database.count_registered_discovery_tasks(record.id) > 0:
        raise DiscoveryError(409, _BREAKDOWN_LOCKED)
    if record.status != DiscoveryStatus.QUEBRA:
        raise DiscoveryError(409, _BREAKDOWN_WRONG_STATUS.format(status=record.status.value))


def _task_payloads(ctx: DiscoveryContext) -> list[dict[str, Any]]:
    """Os payloads das tarefas gravadas, na ordem do banco (``discovery_tasks.ordem``).

    Cada linha de ``discovery_tasks`` guarda o payload calculado pelo servidor; uma linha sem
    payload (ou com payload que não é objeto) é ignorada em vez de derrubar a leitura.
    """
    out: list[dict[str, Any]] = []
    for row in ctx.tasks:
        if not isinstance(row, dict):
            continue
        payload = row.get("payload")
        if isinstance(payload, dict):
            out.append(dict(payload))
        elif row.get("titulo"):
            out.append(dict(row))
    return out


def _with_description(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """As tarefas normalizadas com a descrição que o SERVIDOR escreve gravada no payload."""
    return [{**task, breakdown_rubric.DESCRIPTION_KEY: breakdown_rubric.task_markdown(task)}
            for task in tasks]


def _task_ordem(task: dict[str, Any], index: int) -> int:
    """A ``ordem`` gravada da tarefa (a do servidor), com a posição como último recurso."""
    value = task.get("ordem")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return index + 1


async def generate_breakdown(ctx: DiscoveryContext) -> list[dict]:
    """Gera a quebra em tarefas: UMA chamada ao agente de Quebra e todo o cálculo no servidor.

    As precondições vêm ANTES de qualquer escrita: status ``quebra`` (senão 409), nenhuma
    tarefa já cadastrada no backlog (senão 409) e o teto de tokens ainda não atingido (senão 409
    com ``_BUDGET_REACHED``, sem gastar nada — é por isso que ``breakdown_agent.run_round`` não
    recebe ``before_call``).

    O prompt leva o PRD **aprovado**, o ADR corrente (o aprovado da fase 2) e o escopo/fora de
    escopo derivado das respostas gravadas dos itens 5a/5b/5c/5d. A chamada vai **sem workspace
    e sem ferramenta nenhuma**: o clone da fase 2 já foi apagado.

    Nada do que o modelo afirma decide estado: a lista passa por
    ``breakdown_rubric.normalize_tasks`` (renumeração de 1 a N, dependência só para tarefa
    anterior e existente, critérios contados, tamanho validado) e a descrição de cada tarefa é
    escrita por ``breakdown_rubric.task_markdown`` antes de ir para o banco.

    Uma falha do provedor não perde os tokens gastos nem mexe no status: o registro é gravado, o
    evento é emitido e sobe ``DiscoveryError(502, ...)`` com a mensagem em português do próprio
    provedor (que nunca leva a chave da conexão). A descoberta continua em ``quebra``.
    """
    record = ctx.record
    _check_breakdown(ctx)
    if _budget_reached(record):
        logger.info("descoberta %s: %s", record.id, _BUDGET_REACHED)
        raise DiscoveryError(409, _BUDGET_REACHED)

    adr_doc = _current_doc(ctx, DiscoveryPhase.ADR.value)
    prompt = breakdown_agent.build_prompt(
        record,
        _approved_prd_markdown(ctx),
        (adr_doc.markdown if adr_doc is not None else "") or "",
        _adr_scope(ctx),
    )

    def count(amount: int) -> None:
        record.tokens = (record.tokens or 0) + max(0, int(amount or 0))

    try:
        data, _tokens = await breakdown_agent.run_round(record, prompt, on_tokens=count)
    except (FormatNotDeliveredError, ProviderError) as exc:
        # Os tokens gastos na tentativa que falhou não se perdem e o status não muda.
        _persist(ctx)
        ctx.emit()
        raise DiscoveryError(502, str(exc) or _BREAKDOWN_AGENT_FAILED) from exc

    tasks = breakdown_rubric.normalize_tasks(data.get("tarefas"))
    ctx.tasks = database.replace_discovery_tasks(record.id, _with_description(tasks))
    _persist(ctx)
    ctx.emit()
    return ctx.tasks


def save_breakdown(ctx: DiscoveryContext, body: DiscoveryBreakdownRequest) -> list[dict]:
    """Salva a lista revisada na tela: texto, marcação, reordenação e a chave 'juntar'.

    Mesmas precondições da geração (status ``quebra`` e nada cadastrado ainda), conferidas antes
    de escrever. A lista chega **na ordem da tela** e passa por
    ``breakdown_rubric.apply_edits``: a POSIÇÃO vira a ``ordem``, as tarefas são renumeradas de
    1 a N, as dependências são **revalidadas** (a que passou a apontar para a frente vira
    ``None``) e a marcação enviada é preservada. A descrição é reescrita pelo servidor.

    ``juntar`` fica gravado em ``discoveries.join_tasks`` e é ele que, no cadastro, faz as
    tarefas marcadas virarem UMA run só. Nenhuma chamada ao modelo acontece aqui.
    """
    record = ctx.record
    _check_breakdown(ctx)
    tasks = breakdown_rubric.apply_edits(_task_payloads(ctx), body.tarefas)
    ctx.tasks = database.replace_discovery_tasks(record.id, _with_description(tasks))
    record.join_tasks = bool(body.juntar)
    _persist(ctx)
    ctx.emit()
    return ctx.tasks


async def register_backlog(ctx: DiscoveryContext) -> list[dict]:
    """Cadastra as tarefas marcadas no backlog e conclui a descoberta (``quebra`` → ``concluida``).

    As precondições são conferidas ANTES de qualquer escrita, nesta ordem: nenhuma tarefa já
    cadastrada (409 'já foi cadastrada', **sem criar run nenhuma** — é a resposta do segundo
    pedido, mesmo com a descoberta já em ``concluida``), status ``quebra``, lista não vazia
    (``_BREAKDOWN_EMPTY``) e pelo menos uma tarefa marcada (``_NO_MARKED``).

    Cada tarefa marcada vira uma run pelo MESMO caminho de ``POST /api/runs``
    (``repos.bind_task`` sobre um ``TaskInputRequest`` + ``connections.snapshot``), herdando da
    descoberta ``repo_id``, ``repo_url``, ``base_branch``, ``connection_id``, ``model``,
    ``effort`` e o teto de tokens. O título é o numerado pelo servidor
    (``breakdown_rubric.run_title``: 'N de M — título') e a descrição é a que o servidor
    escreveu. Com ``join_tasks`` ligado nasce UMA run só, com as marcadas concatenadas por
    ``breakdown_rubric.join_payload``, e todas as linhas marcadas apontam para ela.

    ``PRD.md`` e ``ADR.md`` são gravados nos anexos de cada run dentro de ``offload``
    (``attachments.save``, respeitando os limites de ``ESTEIRA_ATTACHMENTS_*``); depois tudo é
    gravado numa transação só (``database.save_discovery_task_runs``: as runs e o vínculo
    ``discovery_tasks.run_id``) e só então cada run é publicada com ``engine.publish_run``, no
    event loop — nunca dentro do ``offload``.

    **As runs nascem PARADAS no backlog:** nada de ``lifecycle.start``/``start_checked``, nada
    de tocar o semáforo e nenhuma issue aberta no GitHub. Quem inicia é a pessoa, no quadro.
    """
    record = ctx.record
    _check_breakdown(ctx)
    payloads = _task_payloads(ctx)
    if not payloads:
        raise DiscoveryError(409, _BREAKDOWN_EMPTY)
    chosen = breakdown_rubric.marked(payloads)
    if not chosen:
        raise DiscoveryError(409, _NO_MARKED)
    if not (record.repo_url or "").strip():
        raise DiscoveryError(409, _BREAKDOWN_NO_REPO, field="repo_id")

    if record.join_tasks:
        # 'Juntar numa tarefa só': UMA run, e todas as linhas marcadas apontam para ela.
        groups: list[tuple[list[int], dict[str, Any]]] = [
            ([_task_ordem(task, index) for index, task in enumerate(chosen)],
             breakdown_rubric.join_payload(payloads, record.title)),
        ]
    else:
        groups = [([_task_ordem(task, index)], task) for index, task in enumerate(chosen)]

    prd_bytes = (_approved_prd_markdown(ctx) or "").encode("utf-8")
    adr_doc = _current_doc(ctx, DiscoveryPhase.ADR.value)
    adr_bytes = ((adr_doc.markdown if adr_doc is not None else "") or "").encode("utf-8")
    files = [(_PRD_ATTACHMENT, prd_bytes), (_ADR_ATTACHMENT, adr_bytes)]

    total = len(groups)
    built: list[tuple[list[int], Any]] = []
    for index, (ordens, task) in enumerate(groups):
        description = (str(task.get(breakdown_rubric.DESCRIPTION_KEY) or "").strip()
                       or breakdown_rubric.task_markdown(task))
        req = TaskInputRequest(
            title=breakdown_rubric.run_title(index + 1, total, task.get("titulo")),
            description=description,
            attachments=[name for name, _ in files],
            repo_url=record.repo_url,
            repo_id=record.repo_id,
            base_branch=record.base_branch or "main",
            model=record.model or "default",
            effort=record.effort or "medium",
            connection_id=record.connection_id,
            settings=TaskSettings(token_budget=record.token_budget),
        )
        bound = repos.bind_task(req)
        # O nome e o tipo da conexão vêm do servidor, como no POST /api/runs.
        task_input = TaskInput(**bound.model_dump(),
                               **connections.snapshot(bound.connection_id))
        names = await offload(attachments.save, task_input.task_id, [], files)
        task_input = task_input.model_copy(update={"attachments": list(names)})
        built.append((ordens, engine.RunContext(task_input)))

    # Uma transação só: as runs e o vínculo de cada tarefa com a run dela.
    database.save_discovery_task_runs(
        record.id,
        [(ordem, run_ctx.run, run_ctx.task_input)
         for ordens, run_ctx in built for ordem in ordens],
    )
    # Só depois do commit as runs vão para a memória e para o quadro — paradas.
    for _ordens, run_ctx in built:
        engine.publish_run(run_ctx)
    _transition(ctx, DiscoveryStatus.CONCLUIDA)
    ctx.tasks = database.list_discovery_tasks(record.id)
    return ctx.tasks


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

    A descoberta pode ter o **clone só leitura** da fase 2 em ``data/workspaces/<id>`` e sempre
    tem os anexos em ``data/runs/<id>``, mas nunca teve imagem Docker nem container: por isso
    quem limpa é ``storage.remove_discovery`` (que apaga os dois diretórios sem chamar
    ``docker_ops``) e não ``storage.remove_run``.
    """
    if database.get_discovery(discovery_id) is None:
        return False
    DISCOVERIES.pop(discovery_id, None)
    database.delete_discovery(discovery_id)
    global_bus.publish({"type": "discovery_deleted", "discovery_id": discovery_id})
    await offload(storage.remove_discovery, discovery_id)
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
        join_tasks=bool(row.get("join_tasks")),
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
