"""Configuração compartilhada dos testes.

O git é de verdade: cada teste clona, comita e faz push em um repositório remoto local.
Só o que sai da máquina é dublado (Claude, GitHub e Docker), com respostas fixas no
formato que cada um devolve. Banco e pastas (inclusive a pasta de chaves) são temporários.
"""
import json
import os
import re
import subprocess
import uuid
from types import SimpleNamespace

import pytest

import app.config as app_config
import app.database as database_mod
import app.pipeline.agents.base as agent_base
import app.pipeline.engine as engine_mod
import app.pipeline.llm.registry as llm_registry
import app.processes.docker_ops as docker_ops_mod
import app.processes.git_ops as git_ops_mod
import app.processes.github as github_mod
import app.processes.prd_rubric as prd_rubric_mod
from app.models import IssueInfo, TaskInput, TaskSettings
from app.pipeline import steps  # noqa: F401  (registra os handlers)
from app.pipeline.agents.stream import Activity
from app.pipeline.llm.base import AgentResult, ConnectionTestResult, Provider

PR_URL = "https://github.com/acme/api/pull/42"
TEST_OUTPUT = (
    "tests/test_auth.py ..                                    [100%]\n"
    "TOTAL                      20      3    85%\n"
    "===== 2 passed in 0.12s =====\n"
)
DEFAULT_CONNECTION_NAME = "Claude (CLI)"


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def default_connection():
    """Conexão claude_cli 'Claude (CLI)' do banco do teste, criada na primeira chamada."""
    for row in database_mod.list_connections():
        if row["kind"] == "claude_cli" and row["name"] == DEFAULT_CONNECTION_NAME:
            return row
    return database_mod.create_connection({
        "id": str(uuid.uuid4()), "kind": "claude_cli", "name": DEFAULT_CONNECTION_NAME,
        "base_url": "",
    })


def connection_fields(connection=None):
    """Campos de conexão de um ``TaskInput`` (a conexão padrão, quando nenhuma é passada)."""
    connection = connection or default_connection()
    return {"connection_id": connection["id"], "connection_name": connection["name"],
            "connection_kind": connection["kind"]}


def make_ctx(title="Adicionar auth JWT", checkpoint=False, issue=None, base_branch="main",
             connection=True, **settings):
    """Run pronta para executar, com o checkpoint desligado por padrão.

    ``issue`` (``IssueInfo`` ou dict) simula uma tarefa trazida de uma issue do GitHub.
    A run usa a conexão claude_cli padrão (dublada); ``connection=False`` cria uma tarefa
    sem conexão.
    """
    if isinstance(issue, dict):
        issue = IssueInfo(**issue)
    return engine_mod.create_run(TaskInput(
        title=title, description="Token RS256, expira em 24h. Criar testes.",
        repo_url="https://github.com/acme/api",
        base_branch=base_branch,
        issue=issue,
        settings=TaskSettings(checkpoint_enabled=checkpoint, **settings),
        **(connection_fields() if connection else {}),
    ))


# ── Respostas dos agentes ────────────────────────────────────────────
def analyst_answer(prompt):
    return {
        "scope": "Implementação de autenticação JWT",
        "impacted_files": ["app/auth.py"],
        "dependencies": ["pyjwt"],
        "constraints": ["Token expira em 24h", "Usar RS256"],
        "complexity": "média",
    }


def planner_answer(prompt):
    steps = [
        {"order": 1, "action": "Implementar autenticação", "file": "app/auth.py", "why": None},
        {"order": 2, "action": "Criar testes", "file": "tests/test_auth.py"},
    ]
    if "Plano rejeitado" in prompt:
        steps.append({"order": 3, "action": "Atender feedback do usuário", "file": "app/auth.py"})
    return {"steps": steps, "pr_description": "## Autenticação JWT"}


def coder_answer(prompt):
    # Conteúdo diferente a cada chamada, como em uma correção de verdade.
    coder_answer.calls += 1
    return {
        "files": [
            {"path": "app/auth.py", "content": f"# versão {coder_answer.calls}\ndef verify_token(token): pass\n"},
            {"path": "tests/test_auth.py", "content": "def test_verify_token():\n    assert True\n",
             "is_test": True},
        ],
        "pr_description": "## Autenticação JWT\n\nImplementação completa.",
        "toolchain": {"name": "python", "test": ["pytest", "-q"], "build": None,
                      "format": ["black"], "lint": ["ruff", "check", "--fix"]},
    }


def reviewer_answer(prompt):
    return {"complete": True, "gaps": []}


# ── Agente de Produto (5º agente, da descoberta assistida) ──
# A rubrica é fixa em código: o dublê usa os ids e as seções de verdade, para o vínculo
# pergunta↔item e o cálculo do servidor rodarem como em produção.
PRD_ITEM_IDS = list(prd_rubric_mod.ITEM_IDS)
PRD_SECTIONS = [pillar["section"] for pillar in prd_rubric_mod.PILLAR_DEFS]
PRD_CHOICES = ["todo dia", "toda semana", "todo mês"]
PRD_QUESTIONS_PER_ROUND = 8

# Linha do Q&A estruturado que ``product_agent.build_prompt`` monta a partir do banco.
_QA_RE = re.compile(r"- item (\S+) \(tipo [^)]*\) — pergunta: .*\n\s+resposta: (.*)")


def answered_items(prompt):
    """Itens da rubrica que já têm resposta no Q&A estruturado do prompt (item -> resposta).

    É como o dublê "enxerga" o histórico: o vínculo pergunta↔item vem do prompt montado pelo
    servidor a partir das perguntas gravadas, nunca de memória própria.
    """
    found = {}
    for item, answer in _QA_RE.findall(prompt):
        answer = answer.strip()
        if answer and answer != "(sem resposta)":
            found[item] = answer
    return found


def product_question(item, texto=""):
    """Pergunta do agente de Produto para um item, com o tipo (e as opções) da rubrica."""
    tipo = prd_rubric_mod.ITEMS_BY_ID[item]["tipo"]
    return {"item": item, "texto": texto or f"Sobre o item {item}: o que você diria?",
            "tipo": tipo, "opcoes": list(PRD_CHOICES) if tipo == "escolha" else [],
            "sugestao": ""}


def product_answer(prompt):
    """Resposta do 5º agente no formato da rodada: ``prd``, ``scorecard`` e ``perguntas``.

    Primeira chamada (o Q&A estruturado ainda não traz resposta nenhuma): os 24 itens em
    ``aberto`` e uma pergunta para cada um dos 8 primeiros. Nas chamadas seguintes o dublê
    fecha os itens que já têm resposta, assume o resto como premissa justificada e não
    pergunta mais nada — é o que encerra a entrevista na rodada seguinte.
    """
    answered = answered_items(prompt)
    prd = {section: f"Conteúdo da seção {section}." for section in PRD_SECTIONS}
    if not answered:
        return {
            "prd": prd,
            "scorecard": [{"item": item, "estado": "aberto", "porque": "ainda não perguntado"}
                          for item in PRD_ITEM_IDS],
            "perguntas": [product_question(item)
                          for item in PRD_ITEM_IDS[:PRD_QUESTIONS_PER_ROUND]],
        }
    scorecard = [
        {"item": item, "estado": "respondido", "porque": ""} if item in answered
        else {"item": item, "estado": "premissa",
              "porque": "sem resposta da pessoa: o agente assumiu uma premissa"}
        for item in PRD_ITEM_IDS
    ]
    return {"prd": prd, "scorecard": scorecard, "perguntas": []}


# ── Agente de Arquitetura (6º agente, da fase 2 da descoberta) ──
# As sete seções do MADR, com 'Consequências' já separada em boas e ruins. O dublê manda o
# documento inteiro a cada rodada, como a base cognitiva do agente manda.
ADR_SECTIONS = {
    "contexto": "O checkout de hoje mistura pedido e pagamento no mesmo módulo.",
    "criterios": "Simplicidade, custo de operação e tempo até a primeira entrega.",
    "opcoes": "Duas alternativas foram avaliadas contra os critérios acima.",
    "decisao": "Extrair um serviço próprio de pagamento.",
    "consequencias_boas": "Uma falha de pagamento deixa de derrubar o pedido inteiro.",
    "consequencias_ruins": "Mais um serviço para operar, observar e versionar.",
    "confirmacao": "Teste de integração do fluxo de pagamento rodando no CI.",
    "mais_informacoes": "A decisão será revisitada quando o volume dobrar.",
}

# Duas opções COM prós e contras: é o mínimo que ``adr_rubric.is_ready`` exige.
ADR_OPTIONS = [
    {"titulo": "Serviço separado de pagamento",
     "pros": ["isola a falha do pagamento"], "contras": ["mais um deploy para manter"]},
    {"titulo": "Módulo dentro do monólito",
     "pros": ["entrega mais rápida"], "contras": ["o acoplamento continua"]},
]

# Uma pergunta TÉCNICA, com ``item`` na chave da seção do ADR a que ela serve.
ADR_QUESTION = {"item": "decisao", "texto": "Qual banco o serviço de pagamento vai usar?",
                "tipo": "texto", "opcoes": [], "sugestao": "o mesmo Postgres de hoje"}

# Linha do Q&A estruturado que ``architect_agent.build_prompt`` monta a partir do banco. O
# rótulo aqui é 'seção' (não 'item'): quem responde o ADR responde por seção do documento.
_ADR_QA_RE = re.compile(r"- seção .+ \(tipo [^)]*\) — pergunta: .*\n\s+resposta: (.*)")


def adr_answers(prompt):
    """As respostas já gravadas que aparecem no Q&A estruturado do prompt do Arquiteto.

    É como o dublê "enxerga" o histórico da fase 2, do mesmo jeito que ``answered_items`` faz
    na fase 1: o vínculo vem do prompt montado pelo servidor, nunca de memória própria.
    """
    found = [answer.strip() for answer in _ADR_QA_RE.findall(prompt)]
    return [answer for answer in found if answer and answer != "(sem resposta)"]


def architect_payload(**over):
    """Resposta do 6º agente no formato da rodada do ADR, com variações por palavra-chave.

    O padrão é um ADR COMPLETO: as sete seções preenchidas (com ``consequencias_boas`` e
    ``consequencias_ruins`` separadas) e duas opções, cada uma com ``pros`` e ``contras``, sem
    pergunta, sem conflito e sem trecho. Os testes trocam só o que precisam (``adr``,
    ``opcoes``, ``perguntas``, ``conflitos`` ou ``trechos``) para montar o cenário: ADR com
    seção vazia, opção única, conflito com o PRD ou trecho válido/inválido no clone.
    """
    payload = {"adr": dict(ADR_SECTIONS), "opcoes": [dict(o) for o in ADR_OPTIONS],
               "perguntas": [], "conflitos": [], "trechos": []}
    payload.update(over)
    return payload


def architect_answer(prompt):
    """Resposta padrão do agente de Arquitetura: uma pergunta na 1ª rodada, nenhuma depois.

    Primeira chamada (o Q&A estruturado do prompt ainda não traz resposta nenhuma): o ADR ainda
    não fecha — falta a 'Confirmação', que depende do que a pessoa responder — e o agente faz
    UMA pergunta técnica. É isso que mantém a rodada do ADR aberta logo depois da aprovação do
    PRD, em vez de a fase se encerrar sozinha. Respondida a pergunta, o ADR volta completo e
    sem pergunta nenhuma, e o servidor encerra a fase em ``adr_revisao``.
    """
    if adr_answers(prompt):
        return architect_payload()
    incompleto = {key: value for key, value in ADR_SECTIONS.items() if key != "confirmacao"}
    return architect_payload(adr=incompleto, perguntas=[dict(ADR_QUESTION)])


# ── Agente de Quebra (7º agente, da fase 3 da descoberta) ──
# Uma lista fixa de tarefas NA ORDEM DE EXECUÇÃO, cada uma dependendo da ANTERIOR e com
# ``criterios`` de tamanhos diferentes. Nenhuma delas traz ``ordem``, ``criterios_total`` ou
# 'pronto': quem numera, valida a dependência, conta os critérios e escreve a descrição final é
# o servidor (``app/processes/breakdown_rubric.py``), nunca o modelo.
BREAKDOWN_TASKS = [
    {"titulo": "Extrair o módulo de pagamento",
     "contexto": "o ADR decidiu separar pagamento do pedido",
     "o_que_fazer": "criar app/payments.py com a interface de cobrança",
     "criterios": ["o módulo existe e importa sem erro"],
     "depende_de": None, "tamanho": "media"},
    {"titulo": "Expor a rota de cobrança",
     "contexto": "o PRD pede a cobrança disponível pela API",
     "o_que_fazer": "acrescentar POST /api/payments em app/main.py",
     "criterios": ["a rota responde 201 no caminho feliz",
                   "corpo inválido responde 422 em português"],
     "depende_de": 1, "tamanho": "pequena"},
    {"titulo": "Tela de pagamento no checkout",
     "contexto": "o PRD pede a cobrança visível para quem compra",
     "o_que_fazer": "montar web/js/screen-payment.js com el()",
     "criterios": ["a tela abre pela rota nova",
                   "o erro do provedor aparece em português",
                   "os botões têm alvo de 44 px"],
     "depende_de": 2, "tamanho": "grande"},
]


def breakdown_payload(**over):
    """Resposta do 7º agente: ``{'tarefas': [...]}``, com variação por palavra-chave.

    O padrão são as três tarefas de ``BREAKDOWN_TASKS`` (cópias, para o teste poder mexer à
    vontade). Os testes trocam só o que precisam — quase sempre ``tarefas`` — para montar o
    cenário: dependência inválida (para a própria tarefa, para a frente ou inexistente), tarefa
    sem título ou lista vazia.
    """
    payload = {"tarefas": [{**task, "criterios": list(task["criterios"])}
                           for task in BREAKDOWN_TASKS]}
    payload.update(over)
    return payload


def breakdown_answer(prompt):
    """Resposta padrão do agente de Quebra: a lista inteira numa ÚNICA chamada.

    A fase 3 não tem rodada nem pergunta: é uma geração só, e é por isso que o dublê devolve
    sempre o mesmo payload, sem olhar o histórico do prompt.
    """
    return breakdown_payload()


# Agentes da descoberta que podem rodar sem workspace: o de Produto nunca tem clone (ele não
# lê o repositório), o Arquiteto só fica sem clone quando a descoberta não tem repositório
# vinculado e o de Quebra NUNCA tem clone — a fase 3 roda sem repositório nenhum (o clone da
# fase 2 já foi apagado na aprovação do ADR) e sem ferramenta nenhuma, com o PRD e o ADR
# colados no prompt. A garantia forte da fase 2 (clone de verdade + ferramentas de leitura) é
# conferida pelo teste dedicado em ``tests/test_discovery_adr.py``, e a da fase 3 (sem
# ferramenta e sem workspace) em ``tests/test_discovery_breakdown.py``, via
# ``ViaRunAgent.requests``.
_NO_WORKSPACE_AGENTS = ("product", "architect", "breakdown")


class Agents:
    """Dublê do provedor de LLM (CLI do Claude). ``answers[agente]`` recebe o prompt e
    devolve dict ou texto.

    ``activity[agente]`` (lista de ``Activity`` ou função que recebe o workspace e devolve a
    lista) simula o stream: cada item vai para ``on_activity`` antes da resposta, quando a
    etapa passa o callback. ``activity_calls`` lista os agentes que receberam o callback.
    """

    def __init__(self):
        self.answers = {"analyst": analyst_answer, "planner": planner_answer,
                        "coder": coder_answer, "reviewer": reviewer_answer,
                        "product": product_answer, "architect": architect_answer,
                        "breakdown": breakdown_answer}
        self.calls = []          # (agente, prompt)
        self.activity = {}       # agente -> [Activity] ou callable(workspace) -> [Activity]
        self.activity_calls = []  # agentes que receberam on_activity

    def names(self):
        return [name for name, _ in self.calls]

    def prompts(self, agent):
        return [prompt for name, prompt in self.calls if name == agent]

    def sequence(self, agent, *answers):
        """Uma resposta por chamada; a última se repete. Exceções são lançadas."""
        queue = list(answers)

        def answer(prompt):
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return item(prompt) if callable(item) else item
        self.answers[agent] = answer

    def _activity_for(self, agent, workspace):
        events = self.activity.get(agent) or []
        if callable(events):
            events = events(workspace)
        events = list(events)
        for event in events:
            assert isinstance(event, Activity), event
        return events

    async def run(self, model, system, user, effort="medium", workspace=None, on_activity=None):
        name = next(n for n in self.answers if f"você é o **{n}**" in system.lower())
        # O agente de Produto da descoberta roda SEM workspace (e sem ferramenta nenhuma): ele
        # só faz perguntas. O Arquiteto roda COM o clone só leitura, menos quando a descoberta
        # não tem repositório vinculado. Os quatro agentes da esteira continuam exigindo o
        # clone de verdade.
        assert name in _NO_WORKSPACE_AGENTS or (
            workspace is not None and workspace.is_dir()), workspace
        self.calls.append((name, user))
        if on_activity is not None:
            self.activity_calls.append(name)
            for event in self._activity_for(name, workspace):
                on_activity(event)
        answer = self.answers[name](user)
        text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        return AgentResult(text=text, input_tokens=100, output_tokens=200)


class ViaRunAgent(Provider):
    """Provedor dublado no registro que delega para ``agent_base.run_agent_async``.

    O atributo é lido na hora da chamada: assim os testes que fazem monkeypatch em
    ``base.run_agent_async`` (com a assinatura posicional de sempre) continuam
    interceptando os agentes, e sem monkeypatch quem responde é ``Agents.run``.

    ``test_result`` (atributo de classe) simula o teste rápido da conexão: ``None`` = conexão
    válida. Os testes trocam com ``monkeypatch.setattr(ViaRunAgent, "test_result", ...)``.

    ``requests`` (atributo de classe, esvaziado por ``external_world``) guarda cada
    ``AgentRequest`` recebido, na ordem: é como os testes conferem o que foi pedido ao
    provedor — por exemplo ``no_tools=True`` e ``workspace is None`` na chamada do agente de
    Produto.
    """

    kind = "claude_cli"
    test_result = None
    requests: list = []

    async def run(self, request, on_activity=None):
        ViaRunAgent.requests.append(request)
        return await agent_base.run_agent_async(
            request.model, request.system_prompt, request.user_message,
            effort=request.effort, workspace=request.workspace,
            **({"on_activity": on_activity} if on_activity is not None else {}),
        )

    async def test_connection(self, config):
        return self.test_result or ConnectionTestResult(ok=True)


def pr_info(decision="", state="OPEN", reviews=(), comments=(), inline=()):
    """Situação do PR no formato de ``github.review_decision``."""
    def entry(raw):
        return {"state": "", "body": "", "trusted": True, **raw}
    return {"decision": decision, "state": state, "reviews": [entry(r) for r in reviews],
            "comments": [entry(c) for c in comments], "inline": [entry(i) for i in inline]}


class GitHub:
    """Dublê do gh: CI verde e PR aprovado, a menos que o teste diga outra coisa.

    Também dubla a branch padrão (``default_branch``; None simula falha na consulta), o
    estado da issue (``issue_states``, um por chamada, o último se repete), o fechamento da
    issue (``close_result``) e o merge do PR. ``bodies``, ``state_calls``, ``closed`` e
    ``merges`` registram as chamadas para os testes conferirem.
    """

    def __init__(self):
        self.checks = [{"name": "build", "bucket": "pass"}, {"name": "test", "bucket": "pass"}]
        self.views = [pr_info("APPROVED")]
        self.created = []
        self.bodies = []
        self.default_branch = "main"
        self.default_branch_calls = 0
        self.issue_states = ["OPEN"]
        self.state_calls = []
        self.close_result = (True, "")
        self.closed = []
        self.merges = []

    def view(self, repo, number):
        view = self.views.pop(0) if len(self.views) > 1 else self.views[0]
        return view() if callable(view) else view

    def create(self, repo, title, body, base, head):
        self.created.append(head)
        self.bodies.append(body)
        return True, PR_URL

    def branch(self, repo):
        self.default_branch_calls += 1
        return self.default_branch

    def state(self, repo, number):
        self.state_calls.append(number)
        return self.issue_states.pop(0) if len(self.issue_states) > 1 else self.issue_states[0]

    def close(self, repo, number, comment=""):
        self.closed.append((number, comment))
        return self.close_result

    def merge(self, repo, number):
        self.merges.append(number)
        return True, "merged"


# ── Fixtures ─────────────────────────────────────────────────────────
@pytest.fixture
def agents():
    return Agents()


@pytest.fixture
def github():
    return GitHub()


@pytest.fixture
def origin(tmp_path):
    """Repositório remoto (bare) com um projeto Python pequeno na branch main."""
    bare, seed = tmp_path / "origin.git", tmp_path / "seed"
    (seed / "app").mkdir(parents=True)
    (seed / "app" / "__init__.py").touch()
    (seed / "requirements.txt").write_text("fastapi\npyjwt\n")
    (seed / "Dockerfile").write_text("FROM python:3.12\n")
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "init")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True)
    return bare


@pytest.fixture(autouse=True)
def external_world(monkeypatch, tmp_path, agents, github, origin):
    coder_answer.calls = 0
    ViaRunAgent.requests.clear()
    monkeypatch.setattr(agent_base, "run_agent_async", agents.run)
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli", ViaRunAgent())
    monkeypatch.setattr(git_ops_mod, "normalize_repo_url", lambda url: f"file://{origin}")
    monkeypatch.setattr(github_mod, "create_pr", github.create)
    monkeypatch.setattr(github_mod, "checks_status", lambda repo, number: github.checks)
    monkeypatch.setattr(github_mod, "review_decision", github.view)
    monkeypatch.setattr(github_mod, "default_branch", github.branch)
    monkeypatch.setattr(github_mod, "issue_state", github.state)
    monkeypatch.setattr(github_mod, "close_issue", github.close)
    monkeypatch.setattr(github_mod, "merge_pr", github.merge)

    monkeypatch.setattr(docker_ops_mod, "docker_available", lambda: True)
    monkeypatch.setattr(docker_ops_mod, "image_exists", lambda tag: True)
    monkeypatch.setattr(docker_ops_mod, "build", lambda repo, tag, target=None: (True, "built"))
    monkeypatch.setattr(docker_ops_mod, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (0, TEST_OUTPUT))
    monkeypatch.setattr(docker_ops_mod, "reclaim", lambda tag, mount: None)
    monkeypatch.setattr(docker_ops_mod, "remove_images", lambda task_id: None)

    monkeypatch.setattr(app_config, "WORKSPACES_DIR", tmp_path / "workspaces")
    monkeypatch.setattr(app_config, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(app_config.settings, "db_path", str(tmp_path / "test.db"))
    # As chaves das conexões nunca vão para o ~/.config real.
    monkeypatch.setattr(app_config.settings, "keys_dir", str(tmp_path / "chaves"))
    monkeypatch.setattr(app_config.settings, "ci_poll_interval", 0.01)
    monkeypatch.setattr(app_config.settings, "retry_git_wait_s", 0.01)
    monkeypatch.setattr(app_config.settings, "max_concurrent_runs", 3)
    engine_mod.RUNS.clear()
    engine_mod.init_semaphore()
    database_mod.init_db()
    yield SimpleNamespace(agents=agents, github=github, origin=origin)


@pytest.fixture(autouse=True, scope="session")
def _git_identity():
    """Os testes não dependem (nem mexem) na configuração de git de quem os roda."""
    os.environ.update({
        "GIT_AUTHOR_NAME": "Teste", "GIT_AUTHOR_EMAIL": "teste@example.com",
        "GIT_COMMITTER_NAME": "Teste", "GIT_COMMITTER_EMAIL": "teste@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
    })
