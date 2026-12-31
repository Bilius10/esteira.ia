"""Modelos de dados da esteira.

Inclui o contrato de entrada (``task_input.json``, produzido pela task-01), os
modelos dos repositórios cadastrados, os corpos das conexões de LLM e os modelos de
estado de execução/etapa usados pela UI de acompanhamento.

Os contratos da descoberta assistida também ficam aqui: ``DiscoveryRequest`` (o corpo,
sem ``status``), ``Discovery`` (o registro do servidor), ``DiscoveryRound`` e
``DiscoveryAnswersRequest`` (as rodadas de entrevista) e ``DiscoveryDoc`` /
``DiscoveryDocRequest`` (o PRD e o ADR versionados). A rodada de Produto tem ainda
``DiscoveryQuestion`` (a pergunta ligada a um item da rubrica), ``DiscoveryScoreEntry`` e
``ProductRoundOutput`` (o contrato de saída do agente de Produto). A rodada de Arquitetura
acrescenta ``AdrOption`` e ``AdrConflict`` (as opções do ADR e o conflito com o PRD),
``ArchitectRoundOutput`` (o contrato de saída do agente de Arquitetura) e
``DiscoveryConflictRequest`` (a decisão da pessoa sobre um conflito). A fase de quebra fecha
a lista com ``TaskSize``, ``BreakdownTask`` e ``BreakdownOutput`` (o contrato de saída do
agente de Quebra) e com ``DiscoveryTaskEdit`` / ``DiscoveryBreakdownRequest`` (o corpo da tela
da quebra, sem ``status``, sem ``ordem`` e sem ``run_id``).

Os contratos de handoff entre as etapas (analyst_output, plan_output, ...) também
ficam aqui.
"""
from __future__ import annotations

import uuid
from enum import Enum
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, Field, SecretStr, model_validator


# ──────────────────────────── enums ────────────────────────────
class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"   # aguardando decisão do usuário (checkpoint ou teto de tokens)
    DONE = "done"
    ERROR = "error"
    SKIPPED = "skipped"


class RunStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING = "waiting"   # pausado em um checkpoint ou no teto de tokens, aguardando o usuário
    DONE = "done"
    ERROR = "error"


class LogLevel(str, Enum):
    INFO = "INFO"
    OK = "OK"
    WARN = "WARN"
    ERR = "ERR"


class DiscoveryStatus(str, Enum):
    """Estado de uma descoberta. Só o servidor muda este campo: o corpo não aceita ``status``."""

    RASCUNHO = "rascunho"
    PRD_ENTREVISTA = "prd_entrevista"
    PRD_REVISAO = "prd_revisao"
    ADR_ENTREVISTA = "adr_entrevista"
    ADR_REVISAO = "adr_revisao"
    QUEBRA = "quebra"
    CONCLUIDA = "concluida"
    ABANDONADA = "abandonada"


class DiscoveryPhase(str, Enum):
    """Fase da descoberta: o documento que está sendo construído (PRD ou ADR)."""

    PRD = "prd"
    ADR = "adr"


class QuestionType(str, Enum):
    """Tipo do valor esperado por uma pergunta da entrevista (e por um item da rubrica)."""

    TEXTO = "texto"
    NUMERO = "numero"
    DATA = "data"
    ESCOLHA = "escolha"


class ScoreState(str, Enum):
    """Estado de um item da rubrica do PRD. Quem decide o estado final é só o servidor."""

    RESPONDIDO = "respondido"
    PREMISSA = "premissa"
    NAO_SE_APLICA = "nao_se_aplica"
    ABERTO = "aberto"


# ──────────────────────── entrada (task-01) ────────────────────────
class TaskSettings(BaseModel):
    checkpoint_enabled: bool = True
    lint_enabled: bool = True
    retry_max: int = Field(default=3, ge=0, le=10)
    # Teto de tokens da tarefa (entrada + saída de todas as chamadas). None = sem limite. Ao
    # chegar nele, a tarefa pausa antes da próxima chamada ao modelo e espera o usuário.
    token_budget: Optional[int] = Field(default=None, gt=0)


class IssueInfo(BaseModel):
    """Issue do GitHub de onde a tarefa veio (importada no cadastro ou pela busca de issues)."""

    number: int = Field(..., ge=1)
    url: str = ""
    labels: list[str] = Field(default_factory=list)
    author: str = ""
    author_association: str = ""
    trusted: bool = False   # autor é dono, membro ou colaborador do repositório
    # A issue mudou (título ou corpo) no GitHub depois que o usuário salvou a tarefa.
    changed: bool = False
    # A issue foi fechada no GitHub com a tarefa ainda no backlog.
    closed: bool = False


class TaskInputRequest(BaseModel):
    """Corpo recebido da UI ao clicar em 'Iniciar execução'."""

    title: str = Field(..., min_length=1)
    # Obrigatória. Vazia só vale para a tarefa importada de uma issue que ainda não foi
    # completada (ver ``TaskInput._description_optional``).
    description: str = Field(...)
    attachments: list[str] = Field(default_factory=list)
    repo_url: str = Field(..., min_length=1)
    # Repositório cadastrado ao qual a tarefa pertence. Opcional: registros antigos e o
    # fluxo só por ``repo_url`` continuam valendo.
    repo_id: Optional[int] = None
    base_branch: str = "main"
    model: str = "default"
    effort: str = "medium"
    cognitive_base_url: str = ""
    agent_prompts: dict[str, str] = Field(default_factory=dict)  # skill custom por agente
    settings: TaskSettings = Field(default_factory=TaskSettings)
    # Conexão de LLM da tarefa. Opcional: tarefas antigas continuam abrindo, mas só iniciam
    # depois de escolher uma conexão.
    connection_id: Optional[str] = None

    @model_validator(mode="after")
    def check_description(self) -> "TaskInputRequest":
        if not self.description and not self._description_optional():
            raise ValueError("a descrição é obrigatória")
        return self

    def _description_optional(self) -> bool:
        """Corpos da API (POST/PUT) sempre exigem a descrição."""
        return False


class TaskInput(TaskInputRequest):
    """``task_input.json`` — contrato de saída da task-01.

    ``issue``, ``needs_completion``, ``user_edited``, ``connection_name`` e ``connection_kind``
    existem só aqui, e não em ``TaskInputRequest``: um POST/PUT não consegue forjar a issue de
    origem, a marca de tarefa incompleta, a marca de tarefa já salva pelo usuário nem a cópia
    do nome e do tipo da conexão, que o servidor preenche a partir de ``connection_id``.
    """

    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    issue: Optional[IssueInfo] = None
    # Tarefa importada de uma issue cuja descrição ainda não foi revisada: não pode iniciar.
    needs_completion: bool = False
    # Marca que o usuário já salvou a tarefa pelo PUT: a partir daí a busca de issues nunca
    # sobrescreve o texto dela (só avisa que a issue mudou no GitHub).
    user_edited: bool = False
    # Cópia do nome e do tipo da conexão: o histórico continua legível depois que a conexão
    # é editada ou removida, e o tipo escolhe o provedor dos agentes.
    connection_name: str = ""
    connection_kind: str = ""

    def _description_optional(self) -> bool:
        return self.issue is not None and self.needs_completion


# ─── repositórios cadastrados ───
class RepoDefaults(BaseModel):
    """Padrões aplicados às tarefas novas de um repositório (cada tarefa guarda uma cópia)."""

    base_branch: str = ""   # vazio = usar a branch padrão do GitHub no cadastro
    model: str = "default"
    effort: str = "medium"
    checkpoint_enabled: bool = True
    lint_enabled: bool = True
    retry_max: int = Field(3, ge=1, le=10)
    cognitive_base_url: str = ""
    # Conexão padrão das tarefas novas. No cadastro, None ou '' = sem conexão padrão. Na
    # edição, None (campo ausente) mantém a atual e '' remove o padrão.
    connection_id: Optional[str] = None
    # Teto de tokens padrão das tarefas novas (None = sem limite). Na edição, o campo
    # ausente mantém o atual e null quer dizer sem limite.
    token_budget: Optional[int] = Field(default=None, gt=0)


class RepoVerifyRequest(BaseModel):
    """Corpo de ``POST /api/repos/verify``."""

    url: str = Field(..., min_length=1)


class RepoCreateRequest(RepoDefaults):
    """Corpo de ``POST /api/repos``."""

    url: str = Field(..., min_length=1)
    # Números das issues abertas que viram tarefas no backlog.
    import_issues: list[int] = Field(default_factory=list)
    # Números das issues mostradas ao usuário na verificação. Só as mostradas e não
    # marcadas ficam registradas como ignoradas; uma issue aberta depois da verificação
    # (que o usuário não viu) não é registrada e continua aparecendo nas próximas buscas.
    offered_issues: list[int] = Field(default_factory=list)
    # Opção "Continuar trazendo issues novas": liga a busca automática de issues.
    sync_issues: bool = False


class RepoUpdateRequest(RepoDefaults):
    """Corpo de ``PUT /api/repos/{id}``.

    Sem ``url``: ela fica só leitura depois do cadastro, para não desvincular tarefas.
    """

    # Opção "Continuar trazendo issues novas". None (campo ausente) mantém o valor atual:
    # um cliente antigo que não manda o campo não desliga a opção.
    sync_issues: Optional[bool] = None


# ─── conexões de LLM ───
class ConnectionCreateRequest(BaseModel):
    """Corpo de ``POST /api/connections``.

    A chave (``api_key``) só entra: ela vai para o keystore, fora do banco, e nunca é
    devolvida (as respostas trazem só ``has_key`` e os 4 últimos caracteres).
    """

    kind: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    base_url: str = ""
    api_key: Optional[SecretStr] = None
    # Tamanho do contexto (tokens). A validação (inteiro positivo dentro dos limites, só nos
    # tipos que usam contexto) fica em app/processes/connections.py, para o erro voltar em
    # português com field 'num_ctx'. Aceitar texto evita o 422 genérico do pydantic.
    num_ctx: Optional[Union[int, str]] = None


class ConnectionUpdateRequest(BaseModel):
    """Corpo de ``PUT /api/connections/{id}``. Campo ausente (None) mantém o valor atual.

    O tipo não muda. A chave só entra e nunca é devolvida: ausente ou em branco mantém a
    atual.
    """

    name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[SecretStr] = None
    # Tamanho do contexto (tokens); None mantém o atual. A validação (inteiro positivo dentro
    # dos limites, só nos tipos que usam contexto) fica em app/processes/connections.py, para
    # o erro voltar em português com field 'num_ctx'.
    num_ctx: Optional[Union[int, str]] = None


# ─── descobertas ───
class DiscoveryRequest(BaseModel):
    """Corpo de ``POST /api/discoveries`` e de ``PUT /api/discoveries/{id}``.

    NÃO existe campo ``status`` aqui: quem muda o estado da descoberta é só o servidor, e um
    ``status`` extra no corpo é simplesmente ignorado pelo pydantic. É o mesmo espírito de
    ``TaskInputRequest`` vs ``TaskInput``: o cliente não consegue forjar o estado do registro.
    """

    title: str = Field(..., min_length=1)
    # A descoberta nasce de uma ideia vaga: a descrição é opcional e vai sendo refinada pelas
    # rodadas de entrevista.
    description: str = ""
    repo_id: Optional[int] = None
    repo_url: str = ""
    # Branch de onde a fase do Arquiteto lê o repositório. Vazia = herda a branch base do
    # repositório vinculado (e cai em 'main' quando não há repositório).
    base_branch: str = ""
    connection_id: Optional[str] = None
    model: str = "default"
    effort: str = "medium"
    attachments: list[str] = Field(default_factory=list)
    token_budget: Optional[int] = Field(default=None, gt=0)


class Discovery(DiscoveryRequest):
    """Registro da descoberta no servidor.

    ``status``, ``connection_name``, ``connection_kind``, ``wait_since``, ``tokens`` e
    ``join_tasks`` existem só aqui, e não em ``DiscoveryRequest``: quem os preenche é o servidor
    (a máquina de estados, a cópia do nome e do tipo da conexão, a espera por uma pessoa, o
    consumo e a chave da tela da quebra).
    """

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    status: DiscoveryStatus = DiscoveryStatus.RASCUNHO
    connection_name: str = ""
    connection_kind: str = ""
    tokens: int = 0
    # A chave 'juntar numa tarefa só', marcada pela pessoa na tela da quebra e gravada pelo
    # servidor: com ela ligada, as tarefas marcadas viram UMA run só no backlog.
    join_tasks: bool = False
    wait_since: Optional[float] = None
    created_at: Optional[float] = None
    updated_at: Optional[float] = None
    started_at: Optional[float] = None
    ended_at: Optional[float] = None


class DiscoveryQuestion(BaseModel):
    """Uma pergunta da rodada, ligada a um item da rubrica do PRD.

    ``item`` é o vínculo pergunta↔item que fica gravado em ``discovery_rounds.questions_json``:
    é por ele que a rodada seguinte sabe a que item cada resposta pertence, sem depender do
    que o modelo afirma.

    Uma string pura também é aceita (``mode='before'``): bancos antigos, com perguntas
    gravadas como texto, continuam abrindo sem erro de validação — a pergunta vira
    ``{'texto': <string>}`` e fica com ``item`` vazio.
    """

    item: str = ""
    texto: str
    tipo: QuestionType = QuestionType.TEXTO
    opcoes: list[str] = Field(default_factory=list)
    sugestao: str = ""

    @model_validator(mode="before")
    @classmethod
    def accept_plain_text(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"texto": data}
        return data


class DiscoveryScoreEntry(BaseModel):
    """Um item da rubrica do PRD avaliado: ``item``, ``estado`` e o motivo.

    ``porque`` é obrigatório quando o estado não é ``respondido``: premissa, item que não se
    aplica e item em aberto precisam dizer por quê (o servidor rebaixa para ``aberto`` o que
    chegar sem motivo, em ``app/processes/prd_rubric.py``).
    """

    item: str
    estado: ScoreState
    porque: str = ""

    @model_validator(mode="after")
    def check_porque(self) -> "DiscoveryScoreEntry":
        if self.estado != ScoreState.RESPONDIDO and not self.porque.strip():
            raise ValueError(
                f"o item '{self.item}' precisa de 'porque' quando o estado é "
                f"'{self.estado.value}'")
        return self


class ProductRoundOutput(BaseModel):
    """Resposta do agente de Produto em uma rodada da descoberta.

    Qualquer porcentagem, progresso ou cobertura que venha na resposta é IGNORADA (entra como
    campo extra e o pydantic descarta): quem calcula isso é o servidor, a partir do scorecard
    validado e das respostas gravadas no banco.
    """

    prd: dict[str, str] = Field(default_factory=dict)
    scorecard: list[DiscoveryScoreEntry] = Field(default_factory=list)
    perguntas: list[DiscoveryQuestion] = Field(default_factory=list)


class DiscoveryRound(BaseModel):
    """Rodada de entrevista: as perguntas da fase e as respostas da pessoa.

    ``n`` é sequencial dentro da descoberta e continua contando ao trocar de fase.
    """

    n: int = Field(..., ge=1)
    phase: DiscoveryPhase
    questions: list[DiscoveryQuestion] = Field(default_factory=list)
    answers: list[str] = Field(default_factory=list)
    # Avaliação da rodada, preenchida pelo SERVIDOR — nunca pelo modelo. O conteúdo depende da
    # fase da rodada:
    #  * fase ``prd``: o scorecard da rubrica, com
    #    ``{itens, porcentagem, pilares, fechados, pronto, travada, abertos}``
    #    (ver ``app/processes/prd_rubric.py``);
    #  * fase ``adr``: o **card do ADR**, com
    #    ``{secoes, opcoes, conflitos, trechos, perguntas_pendentes, faltando, pronto, travada}``
    #    (ver ``app/processes/adr_rubric.py``).
    # Nos dois casos quem calcula ``pronto``, ``faltando`` e ``travada`` é o servidor.
    # ``None`` enquanto ninguém a preencheu: ``None`` não é o mesmo que "avaliada e vazia".
    scorecard: Optional[dict[str, Any]] = None
    notes: str = ""
    asked_at: Optional[float] = None
    answered_at: Optional[float] = None


class DiscoveryAnswersRequest(BaseModel):
    """Corpo de ``POST /api/discoveries/{id}/rounds/{n}/answers``."""

    answers: list[str] = Field(..., min_length=1)
    notes: str = ""

    @model_validator(mode="after")
    def check_answers(self) -> "DiscoveryAnswersRequest":
        if not any(answer.strip() for answer in self.answers):
            raise ValueError("informe pelo menos uma resposta")
        return self


class DiscoveryDocRequest(BaseModel):
    """Corpo de ``PUT /api/discoveries/{id}/docs/{kind}``."""

    content: str = Field(..., min_length=1)
    # Aprovar congela a versão atual: a próxima edição nasce como uma versão nova.
    approve: bool = False
    # Só vale ao aprovar o PRD: é a liberação manual do usuário abaixo do corte de cobertura,
    # que grava as lacunas como perguntas em aberto dentro do próprio documento.
    force: bool = False
    # Edição feita à mão na tela de revisão: grava uma VERSÃO NOVA do documento, preserva a
    # anterior e marca o texto para as rodadas seguintes do agente não o sobrescreverem.
    # NÃO aprova nada (não se combina com ``approve``).
    manual: bool = False


class DiscoveryDoc(BaseModel):
    """PRD ou ADR da descoberta, versionado (a versão corrente é a de maior ``version``)."""

    kind: DiscoveryPhase
    version: int = Field(..., ge=1)
    # O documento em si (markdown): é o que as fases de Produto e de Arquitetura consomem.
    markdown: str = ""
    approved_at: Optional[float] = None
    # Hora da edição manual na tela de revisão; ``None`` = texto escrito pelo agente.
    manual_at: Optional[float] = None
    created_at: Optional[float] = None
    updated_at: Optional[float] = None


# ──────────────────── contratos de handoff (agentes) ────────────────────
class Excerpt(BaseModel):
    """Trecho de arquivo indicado por um agente ao seguinte (linhas a partir de 1, inclusas).

    A esteira lê essas linhas no disco do workspace e cola o código no prompt do agente
    seguinte; o modelo não copia código na resposta. O campo é opcional: artefatos antigos,
    sem ele, continuam valendo.
    """

    file: str
    start: int
    end: int
    why: str = ""


# ──────────────────── contratos da fase do ADR (Arquiteto) ────────────────────
class AdrOption(BaseModel):
    """Uma alternativa avaliada na seção 'Opções consideradas' do ADR.

    O ADR só fecha com pelo menos duas opções e **cada uma com prós E contras**: opção sem
    contras não é alternativa, é propaganda. Quem conta as opções completas é o servidor, em
    ``app/processes/adr_rubric.py`` (``options_without_pros_and_cons`` e ``is_ready``) — a
    resposta do modelo não decide se o documento está pronto.

    As duas listas nascem vazias de propósito: uma opção pela metade continua entrando no
    card da rodada, para o 409 da aprovação poder dizer exatamente qual delas está incompleta.
    """

    titulo: str
    pros: list[str] = Field(default_factory=list)
    contras: list[str] = Field(default_factory=list)


class AdrConflict(BaseModel):
    """Uma dúvida de PRODUTO levantada pelo Arquiteto contra o PRD já aprovado.

    O agente de Arquitetura só pode fazer perguntas técnicas. Quando ele esbarra em algo de
    produto — uma seção vaga, contraditória ou incompatível com o que leu no repositório — ele
    **não pergunta**: emite um conflito apontando o pilar do PRD. ``pergunta`` guarda
    justamente a dúvida que ele não podia perguntar, para a pessoa ler na hora de decidir.

    ``pilar`` é o id do pilar da rubrica (``1`` a ``6``) e ``secao`` é o rótulo da seção
    correspondente, **sempre preenchido pelo servidor** a partir de ``prd_rubric.PILLARS_BY_ID``
    (o modelo não escolhe o rótulo). Note que a decisão da pessoa (``reabrir`` ou ``aceitar``)
    não existe aqui: ela é gravada no card da rodada pelo servidor, nunca proposta na resposta.
    """

    pilar: str
    secao: str = ""
    descricao: str
    pergunta: str = ""


class ArchitectRoundOutput(BaseModel):
    """Resposta do agente de Arquitetura em uma rodada da descoberta.

    ``adr`` é um markdown por seção do MADR (com ``consequencias_boas`` e
    ``consequencias_ruins`` separadas), ``opcoes`` são as alternativas estruturadas,
    ``perguntas`` são técnicas e carregam em ``item`` a chave da seção do ADR a que servem,
    ``conflitos`` são as dúvidas de produto e ``trechos`` são as linhas lidas no clone — o
    modelo indica ``file``/``start``/``end``/``why`` em vez de copiar código na resposta.

    Qualquer porcentagem, progresso, cobertura ou "pronto" que venha na resposta é IGNORADA
    (entra como campo extra e o pydantic descarta): isso simplesmente não existe no contrato.
    Quem monta o documento, conta as opções, descobre as seções vazias e decide se o ADR pode
    ser aprovado é o servidor, em ``app/processes/adr_rubric.py``.
    """

    adr: dict[str, str] = Field(default_factory=dict)
    opcoes: list[AdrOption] = Field(default_factory=list)
    perguntas: list[DiscoveryQuestion] = Field(default_factory=list)
    conflitos: list[AdrConflict] = Field(default_factory=list)
    trechos: list[Excerpt] = Field(default_factory=list)


class DiscoveryConflictRequest(BaseModel):
    """Corpo de ``POST /api/discoveries/{id}/conflicts``: a decisão sobre um conflito do PRD.

    ``pilar`` é o pilar do PRD em conflito e ``decisao`` é a escolha da pessoa entre as duas
    saídas possíveis:

    * ``reabrir`` — volta para ``prd_entrevista`` com perguntas **apenas dos 4 itens daquele
      pilar**, preservando as respostas já gravadas das outras seções;
    * ``aceitar`` — segue na fase do Arquiteto com o PRD como está.

    Não existe campo ``status`` aqui, como em nenhum corpo de requisição da descoberta: quem
    muda o estado é o servidor, pela máquina de transições.
    """

    pilar: str = Field(..., min_length=1)
    decisao: Literal["reabrir", "aceitar"]


# ──────────────────── contratos da fase de quebra (agente de Quebra) ────────────────────
class TaskSize(str, Enum):
    """Tamanho estimado de uma tarefa da quebra. Valor fora da lista cai no padrão do servidor."""

    PEQUENA = "pequena"
    MEDIA = "media"
    GRANDE = "grande"


class BreakdownTask(BaseModel):
    """Uma tarefa do backlog proposta pelo agente de Quebra.

    Nada aqui é a palavra final: **ordem, numeração, validade da dependência e contagem de
    critérios são recalculadas pelo servidor** em ``app/processes/breakdown_rubric.py``. A
    ``ordem`` vem da POSIÇÃO na lista (renumerada de 1 a N), e ``depende_de`` só sobrevive
    quando aponta para uma tarefa **anterior** e existente — assim não há ciclo possível.

    Qualquer campo extra que o modelo invente (``ordem``, ``numero``, ``paralelismo``,
    ``progresso``, ``pronto``) é simplesmente descartado pelo pydantic: ele não existe no
    contrato, e o texto final da tarefa é escrito pelo servidor, não pelo modelo.
    """

    titulo: str
    contexto: str = ""
    o_que_fazer: str = ""
    criterios: list[str] = Field(default_factory=list)
    # O NÚMERO de uma tarefa ANTERIOR da mesma lista, ou None. Quem valida é o servidor.
    depende_de: Optional[int] = None
    tamanho: TaskSize = TaskSize.MEDIA


class BreakdownOutput(BaseModel):
    """Resposta do agente de Quebra: a lista de tarefas na ordem de execução.

    No mesmo espírito de ``ArchitectRoundOutput``: qualquer numeração, porcentagem, ordem
    afirmada ou 'pronto' que venha na resposta é IGNORADO (entra como campo extra e o pydantic
    descarta). Quem numera, valida a dependência, conta os critérios e escreve a descrição
    final é o servidor, em ``app/processes/breakdown_rubric.py``.
    """

    tarefas: list[BreakdownTask] = Field(default_factory=list)


class DiscoveryTaskEdit(BaseModel):
    """Corpo de UMA tarefa editada na tela da quebra.

    Os mesmos campos de ``BreakdownTask`` mais ``marcada`` (a caixa de marcar do cartão, que
    decide se a tarefa vira run no backlog).

    **A POSIÇÃO na lista é a ordem nova**: não existe campo ``ordem`` no corpo, e também não
    existe ``run_id``. Reordenar na tela é mandar a lista noutra ordem — o servidor renumera
    tudo de 1 a N e revalida as dependências a cada salvamento.
    """

    titulo: str
    contexto: str = ""
    o_que_fazer: str = ""
    criterios: list[str] = Field(default_factory=list)
    depende_de: Optional[int] = None
    tamanho: TaskSize = TaskSize.MEDIA
    marcada: bool = True


class DiscoveryBreakdownRequest(BaseModel):
    """Corpo de ``PUT /api/discoveries/{id}/breakdown``: a lista revisada pela pessoa.

    ``tarefas`` vem **na ordem da tela** (a posição é a ordem nova) e ``juntar`` é a chave
    'juntar numa tarefa só': com ela ligada, as tarefas marcadas viram UMA run só no backlog.

    Não existe campo ``status`` aqui, como em nenhum corpo de requisição da descoberta: quem
    muda o estado é o servidor, pela máquina de transições.
    """

    tarefas: list[DiscoveryTaskEdit] = Field(default_factory=list)
    juntar: bool = False


class AnalystOutput(BaseModel):
    """``analyst_output.json`` — saída da task-02 (Agent 1 → Agent 2)."""

    task_id: str
    scope: str
    impacted_files: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    complexity: str = "média"
    cognitive_base: str = "agents/analyst/CLAUDE.md"
    task_ref: str = ""
    excerpts: list[Excerpt] = Field(default_factory=list)


class PlanStep(BaseModel):
    order: int
    action: str
    file: str = ""
    why: str = ""


class PlanOutput(BaseModel):
    """``plan_output.json`` — saída da task-03 (Agent 2 → checkpoint/Coder)."""

    task_id: str
    branch_name: str
    steps: list[PlanStep] = Field(default_factory=list)
    pr_description: str = ""
    approved_by: str = ""
    cognitive_base: str = "agents/planner/CLAUDE.md"
    task_ref: str = ""
    excerpts: list[Excerpt] = Field(default_factory=list)


class CoderOutput(BaseModel):
    """``coder_output.json`` — saída da task-06 (Agent 3 → testes/Reviewer)."""

    task_id: str
    files_changed: list[str] = Field(default_factory=list)
    tests_written: list[str] = Field(default_factory=list)
    pr_description: str = ""
    attempt: int = 1
    test_result: str = "pending"
    # Toolchain DECIDIDA pelo Coder: {name, build, test, format, lint} (argv).
    # Consumida por s8 (testes) e s10 (lint) via toolchain.resolve().
    toolchain: dict = Field(default_factory=dict)
    cognitive_base: str = "agents/coder/CLAUDE.md"
    task_ref: str = ""


class TestResult(BaseModel):
    """``test_result.json`` — saída da task-07 (→ Reviewer)."""

    task_id: str
    status: str = "pass"           # pass | fail | build_error
    build_ok: bool = True
    tests_run: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    coverage: Optional[float] = None   # None = o runner não mediu
    env_error: bool = False        # o comando de teste não pôde ser executado
    tests_selected: list[str] = Field(default_factory=list)  # [] = a suíte inteira
    errors: list[str] = Field(default_factory=list)
    raw_output: str = ""
    toolchain: str = ""


class ReviewOutput(BaseModel):
    """``review_output.json`` — saída da task-08 quando completo."""

    task_id: str
    complete: bool = True
    attempt: int = 1
    gaps: list[str] = Field(default_factory=list)
    pr_description: str = ""
    verified_files: list[str] = Field(default_factory=list)
    cognitive_base: str = "agents/reviewer/CLAUDE.md"
    task_ref: str = ""


class DeltaTask(BaseModel):
    """``delta_task.json`` — saída da task-08 no retry (Agent 4 → Agent 3)."""

    task_id: str
    attempt: int
    gaps: list[str] = Field(default_factory=list)
    files_to_revisit: list[str] = Field(default_factory=list)
    original_plan_ref: str = "plan_output.json"
    task_ref: str = ""


class LintResult(BaseModel):
    """``lint_result.json`` — saída da task-09 (best-effort)."""

    task_id: str
    toolchain: Optional[str] = None
    skipped: bool = False
    files_formatted: list[str] = Field(default_factory=list)
    unavailable: list[str] = Field(default_factory=list)  # ferramentas ausentes na imagem
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class PrResult(BaseModel):
    """``pr_result.json`` — saída da task-10 (→ CI monitor)."""

    task_id: str
    pr_url: str
    pr_number: int
    branch_name: str
    commit_sha: str


class CiJob(BaseModel):
    name: str
    status: str = "wait"       # wait | in_progress | success | failure | skipped
    duration_s: int = 0
    log_url: str = ""


class CiResult(BaseModel):
    """``ci_result.json`` — estado final (task-11)."""

    task_id: str
    pr_number: int
    status: str = "pending"    # success | failure | pending
    jobs: list[CiJob] = Field(default_factory=list)
    run_url: str = ""


# ──────────────────────── estado de execução ────────────────────────
class LogLine(BaseModel):
    ts: str
    level: LogLevel
    msg: str


class StepState(BaseModel):
    id: str                      # um dos ids de STEP_DEFS (engine.py)
    phase: str = ""              # inicio | ambiente | agente | pull_request | validacao | concluida
    title: str
    desc: str
    type: str                    # agent | process | ui
    status: StepStatus = StepStatus.PENDING
    logs: list[LogLine] = Field(default_factory=list)
    started_at: Optional[float] = None
    ended_at: Optional[float] = None
    attempt: int = 1             # usado nos retries do Coder/Reviewer
    extra: dict[str, Any] = Field(default_factory=dict)  # checkpoint card, gaps, teto, etc.


class RunState(BaseModel):
    task_id: str
    title: str
    status: RunStatus = RunStatus.IDLE
    steps: list[StepState] = Field(default_factory=list)
    tokens: int = 0
    started_at: Optional[float] = None   # None = ainda no backlog
    ended_at: Optional[float] = None
    model: str = "default"
    repo_url: str = ""
    repo_id: Optional[int] = None        # repositório cadastrado vinculado
    base_branch: str = "main"
    phase: str = "backlog"
    outputs: dict[str, Any] = Field(default_factory=dict)  # artefatos JSON de handoff

    def step(self, step_id: str) -> Optional[StepState]:
        for s in self.steps:
            if s.id == step_id:
                return s
        return None
