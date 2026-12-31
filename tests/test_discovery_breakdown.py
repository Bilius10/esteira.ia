"""Fase 3 da descoberta assistida: a quebra em tarefas e o cadastro no backlog.

Cada teste aqui prova uma regra do **servidor**, nunca uma afirmação do modelo. O dublê do 7º
agente (``tests/conftest.py``) devolve uma lista de tarefas com dependência, critérios e
tamanho; quem renumera a lista de 1 a N, valida a dependência (só tarefa ANTERIOR, sem ciclo
possível), conta os critérios e escreve a descrição final é
``app/processes/breakdown_rubric.py`` + ``app/processes/discoveries.py``.

As garantias críticas da entrega, uma por teste: UMA única chamada ao modelo por geração, a
chamada **sem ferramenta e sem workspace** (o clone da fase 2 já foi apagado na aprovação do
ADR), dependência inválida descartada sem derrubar a rodada, 502 em português com os tokens
somados, o teto de tokens conferido ANTES da chamada, a reordenação renumerada pelo servidor,
as runs nascendo **paradas** no backlog com PRD.md e ADR.md nos próprios anexos, a idempotência
do cadastro (409 sem duplicar run) e **nenhuma chamada ao GitHub** no fluxo inteiro.

O registro em memória das descobertas é do próprio módulo de descobertas: a fixture ``autouse``
daqui é quem esvazia ``DISCOVERIES`` antes e depois de cada teste.
"""
import pytest
from fastapi.testclient import TestClient

import app.config as app_config
from app import database
from app.main import app
from app.models import TaskInput
from app.pipeline import engine
from app.pipeline.llm.errors import PermanentError
from app.processes import breakdown_rubric, discoveries
from tests.conftest import (
    ADR_SECTIONS,
    BREAKDOWN_TASKS,
    ViaRunAgent,
    breakdown_payload,
    default_connection,
)

# O texto que a tela de revisão manda em ``content`` ao aprovar o PRD: é ele que vira o
# 'PRD aprovado' do prompt da fase 3 e o anexo ``PRD.md`` de cada run.
PRD_FINAL = "# PRD final"


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


@pytest.fixture(autouse=True)
def clean_discoveries():
    """O registro em memória das descobertas começa e termina vazio em cada teste."""
    discoveries.DISCOVERIES.clear()
    yield
    discoveries.DISCOVERIES.clear()


@pytest.fixture
def repo():
    """Repositório CADASTRADO acme/api: é dele que a run herda ``repo_id`` e a branch base.

    A descoberta nasce com ``repo_url`` de acme/api, então o vínculo acontece pela URL (como em
    ``POST /api/runs``) e ``repo_id`` deixa de ser nulo — sem isso não dá para conferir a
    herança do repositório nas runs criadas no backlog.
    """
    return database.create_repo({"slug": "acme/api", "full_name": "Acme/Api",
                                 "url": "https://github.com/acme/api",
                                 "base_branch": "main"})


# ──────────────────────────── helpers ────────────────────────────
def _body(**over):
    """Corpo de ``DiscoveryRequest``, já com o repositório que vira o clone só leitura."""
    return {"title": "Checkout novo", "description": "ideia vaga",
            "repo_url": "https://github.com/acme/api", **over}


def _create(client, **over):
    response = client.post("/api/discoveries", json=_body(**over))
    assert response.status_code == 201, response.text
    return response.json()


def _started(client, **over):
    """Descoberta criada com conexão e iniciada: em ``prd_entrevista``, com a rodada 1 aberta."""
    over.setdefault("connection_id", default_connection()["id"])
    created = _create(client, **over)
    response = client.post(f"/api/discoveries/{created['id']}/start")
    assert response.status_code == 200, response.text
    return response.json()["discovery"]


def _answer(client, discovery_id, n, *answers, notes=""):
    return client.post(f"/api/discoveries/{discovery_id}/rounds/{n}/answers",
                       json={"answers": list(answers) or ["porque sim"], "notes": notes})


def _round(client, discovery_id, n):
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    return next(r for r in detail["rounds"] if r["n"] == n)


def _valor(question):
    """Uma resposta que o tipo da pergunta aceita (o servidor só fecha o que converte)."""
    tipo = question["tipo"]
    if tipo == "numero":
        return "42"
    if tipo == "data":
        return "2026-12-31"
    if tipo == "escolha":
        return (question["opcoes"] or ["A"])[0]
    return f"resposta do item {question['item']}"


def _ate_o_prd(client, **over):
    """Leva a descoberta até ``prd_revisao`` NO CORTE, pronta para a aprovação do PRD."""
    discovery_id = _started(client, **over)["id"]
    questions = _round(client, discovery_id, 1)["questions"]
    body = _answer(client, discovery_id, 1, *[_valor(q) for q in questions]).json()
    assert body["discovery"]["status"] == "prd_revisao"
    return discovery_id


def _ate_o_adr(client, **over):
    """Leva a descoberta até ``adr_entrevista``, com a rodada 2 (a 1ª do ADR) aberta."""
    discovery_id = _ate_o_prd(client, **over)
    response = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                          json={"content": PRD_FINAL, "approve": True})
    assert response.status_code == 200, response.text
    assert response.json()["discovery"]["status"] == "adr_entrevista"
    return discovery_id


def _adr_markdown(discovery_id):
    return database.get_discovery_doc(discovery_id, "adr")["markdown"]


def _aprova_adr(client, discovery_id):
    """'Aprovar e quebrar': carimba os dois documentos e leva a descoberta para ``quebra``."""
    return client.put(f"/api/discoveries/{discovery_id}/docs/adr",
                      json={"content": _adr_markdown(discovery_id), "approve": True})


def _ate_a_quebra(client, **over):
    """Leva a descoberta até ``quebra``: PRD e ADR aprovados, sem nenhuma tarefa gerada ainda."""
    discovery_id = _ate_o_adr(client, **over)
    assert _answer(client, discovery_id, 2, "postgres mesmo").status_code == 200
    response = _aprova_adr(client, discovery_id)
    assert response.status_code == 200, response.text
    assert response.json()["discovery"]["status"] == "quebra"
    return discovery_id


def _payloads(client, discovery_id):
    """Os payloads calculados pelo servidor, na ordem de ``discovery_tasks.ordem``."""
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    return [t["payload"] for t in detail["tasks"]]


def _edit(payload, **over):
    """Corpo de UMA tarefa editada na tela (``DiscoveryTaskEdit``), sem ``ordem`` nem ``run_id``."""
    return {
        "titulo": payload["titulo"],
        "contexto": payload["contexto"],
        "o_que_fazer": payload["o_que_fazer"],
        "criterios": list(payload["criterios"]),
        "depende_de": payload["depende_de"],
        "tamanho": payload["tamanho"],
        "marcada": payload["marcada"],
        **over,
    }


# ──────────── 1. a geração: uma chamada só e a lista em ordem 1..N ────────────
def test_a_geracao_faz_uma_chamada_so_e_grava_as_tarefas_em_ordem(client, agents):
    discovery_id = _ate_a_quebra(client)
    assert agents.names().count("breakdown") == 0

    response = client.post(f"/api/discoveries/{discovery_id}/breakdown")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    # UMA única chamada ao 7º agente por geração.
    assert len(agents.prompts("breakdown")) == 1
    # A geração não muda o estado da descoberta: ela continua em 'quebra'.
    assert body["discovery"]["status"] == "quebra"

    tasks = body["tasks"]
    assert [t["ordem"] for t in tasks] == [1, 2, 3]
    assert [t["payload"]["titulo"] for t in tasks] == [t["titulo"] for t in BREAKDOWN_TASKS]
    # Nada foi cadastrado no backlog ainda.
    assert all(t["run_id"] is None for t in tasks)

    # O detalhe devolve a mesma lista, na mesma ordem, em 'tasks'.
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    assert [t["ordem"] for t in detail["tasks"]] == [1, 2, 3]
    assert [t["payload"]["titulo"] for t in detail["tasks"]] == (
        [t["titulo"] for t in BREAKDOWN_TASKS])


# ──────────── 2. o prompt e a chamada sem ferramenta nenhuma ────────────
def test_o_prompt_leva_o_prd_e_o_adr_e_a_chamada_vai_sem_ferramenta(client, agents):
    discovery_id = _ate_a_quebra(client)
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200

    prompt = agents.prompts("breakdown")[-1]
    assert "## A ideia" in prompt and "Checkout novo" in prompt
    # O PRD **aprovado** e o ADR **aprovado**, colados inteiros.
    assert "## PRD aprovado" in prompt and PRD_FINAL in prompt
    assert "## ADR aprovado" in prompt and ADR_SECTIONS["decisao"] in prompt
    assert "## Escopo e fora de escopo" in prompt
    assert "## O que entregar nesta chamada" in prompt and "`tarefas`" in prompt

    request = ViaRunAgent.requests[-1]
    assert request.no_tools is True
    assert request.workspace is None
    assert "você é o **breakdown**" in request.system_prompt.lower()
    # O clone da fase 2 já tinha sido apagado na aprovação do ADR: não há repositório para ler.
    assert not (app_config.WORKSPACES_DIR / discovery_id).exists()


# ──────────── 3. dependência inválida é descartada, nunca derruba a rodada ────────────
def test_dependencia_invalida_e_descartada_sem_derrubar_a_rodada(client, agents):
    discovery_id = _ate_a_quebra(client)
    agents.answers["breakdown"] = lambda prompt: breakdown_payload(tarefas=[
        {**BREAKDOWN_TASKS[0], "depende_de": 1},    # aponta para a PRÓPRIA tarefa
        {**BREAKDOWN_TASKS[1], "depende_de": 9},    # tarefa que não existe (e está à frente)
        {**BREAKDOWN_TASKS[2], "depende_de": 2},    # tarefa ANTERIOR de verdade: sobrevive
    ])

    response = client.post(f"/api/discoveries/{discovery_id}/breakdown")
    assert response.status_code == 200, response.text
    payloads = _payloads(client, discovery_id)
    assert [p["ordem"] for p in payloads] == [1, 2, 3]
    # Sem ciclo possível: só a dependência para trás passa.
    assert [p["depende_de"] for p in payloads] == [None, None, 2]
    assert database.get_discovery(discovery_id)["status"] == "quebra"


# ──────────── 4. a descrição e a contagem de critérios são do SERVIDOR ────────────
def test_a_descricao_e_a_contagem_de_criterios_sao_do_servidor(client, agents):
    discovery_id = _ate_a_quebra(client)
    agents.answers["breakdown"] = lambda prompt: breakdown_payload(tarefas=[{
        "titulo": "Gerar o PDF do relatório",
        "contexto": "o ADR escolheu gerar o PDF no próprio servidor",
        "o_que_fazer": "criar app/report_pdf.py e expor o download",
        "criterios": ["o PDF abre no navegador", "   ", "o download responde 200"],
        "depende_de": None,
        # Tudo o que vem abaixo é campo EXTRA afirmado pelo modelo: o contrato
        # ``BreakdownOutput`` o descarta antes mesmo de a rubrica ser chamada.
        "ordem": 7, "criterios_total": 99, "pronto": True, "paralelismo": "total",
    }])
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200

    [task] = _payloads(client, discovery_id)
    assert task["ordem"] == 1                       # o '7' afirmado pelo modelo não vale nada
    assert task["criterios"] == ["o PDF abre no navegador", "o download responde 200"]
    assert task["criterios_total"] == 2             # nunca os 99 afirmados
    assert task["tamanho"] == breakdown_rubric.DEFAULT_SIZE
    assert "pronto" not in task and "paralelismo" not in task

    # A descrição que vai para a esteira é escrita pelo servidor, nas três seções fixas.
    descricao = task[breakdown_rubric.DESCRIPTION_KEY]
    assert f"## {breakdown_rubric.CONTEXT_TITLE}" in descricao
    assert f"## {breakdown_rubric.WORK_TITLE}" in descricao
    assert f"## {breakdown_rubric.CRITERIA_TITLE}" in descricao
    assert "- o PDF abre no navegador" in descricao
    assert "- o download responde 200" in descricao


# ──────────── 5 e 6. falha do provedor e teto de tokens ────────────
def test_falha_do_provedor_responde_502_em_portugues_sem_perder_os_tokens(client, agents):
    discovery_id = _ate_a_quebra(client)
    antes = database.get_discovery(discovery_id)["tokens"]
    agents.sequence("breakdown",
                    PermanentError("o provedor recusou a chamada da Quebra").add_usage(100, 200))

    response = client.post(f"/api/discoveries/{discovery_id}/breakdown")
    assert response.status_code == 502
    detail = response.json()["detail"]
    assert detail == "o provedor recusou a chamada da Quebra"
    # A mensagem nunca leva a chave da conexão.
    assert "sk-" not in detail and "api_key" not in detail

    row = database.get_discovery(discovery_id)
    # A descoberta fica intacta em 'quebra': é só pedir de novo.
    assert row["status"] == "quebra"
    assert database.list_discovery_tasks(discovery_id) == []
    # Os tokens gastos na tentativa que falhou não se perdem.
    assert row["tokens"] > antes


def test_o_teto_de_tokens_responde_409_sem_chamar_o_modelo(client, agents):
    discovery_id = _ate_a_quebra(client)
    ctx = discoveries.DISCOVERIES[discovery_id]
    ctx.record.token_budget = 1             # o que já foi gasto passou do teto

    response = client.post(f"/api/discoveries/{discovery_id}/breakdown")
    assert response.status_code == 409
    assert "teto de tokens" in response.json()["detail"]
    # Nenhuma chamada ao modelo e nenhuma tarefa gravada.
    assert agents.prompts("breakdown") == []
    assert database.list_discovery_tasks(discovery_id) == []
    assert database.get_discovery(discovery_id)["status"] == "quebra"


# ──────────── 7. status errado nas três rotas ────────────
def test_status_errado_responde_409_nas_tres_rotas(client, agents):
    discovery_id = _ate_o_adr(client)
    assert _answer(client, discovery_id, 2, "postgres mesmo").status_code == 200
    assert database.get_discovery(discovery_id)["status"] == "adr_revisao"

    respostas = (
        client.post(f"/api/discoveries/{discovery_id}/breakdown"),
        client.put(f"/api/discoveries/{discovery_id}/breakdown",
                   json={"tarefas": [], "juntar": False}),
        client.post(f"/api/discoveries/{discovery_id}/backlog"),
    )
    for response in respostas:
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "adr_revisao" in detail
        assert "PRD e o ADR aprovados" in detail
    assert agents.prompts("breakdown") == []
    assert database.list_runs() == []


# ──────────── 8. o PUT: texto, marcação, reordenação e a chave 'juntar' ────────────
def test_o_put_salva_texto_marcacao_e_reordenacao_renumerada_pelo_servidor(client, agents):
    discovery_id = _ate_a_quebra(client)
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    payloads = _payloads(client, discovery_id)
    assert [p["depende_de"] for p in payloads] == [None, 1, 2]

    # A lista volta na ORDEM INVERTIDA, com texto novo na primeira e a última desmarcada.
    body = {
        "tarefas": [
            _edit(payloads[2], titulo="Tela de pagamento revisada"),
            _edit(payloads[1]),
            _edit(payloads[0], marcada=False),
        ],
        "juntar": True,
    }
    response = client.put(f"/api/discoveries/{discovery_id}/breakdown", json=body)
    assert response.status_code == 200, response.text
    tasks = response.json()["tasks"]
    assert [t["ordem"] for t in tasks] == [1, 2, 3]

    saved = [t["payload"] for t in tasks]
    assert saved[0]["titulo"] == "Tela de pagamento revisada"
    # A POSIÇÃO virou a ordem: a dependência que passou a apontar para a FRENTE virou nula.
    assert saved[0]["depende_de"] is None
    # E a que continua apontando para uma tarefa anterior sobrevive.
    assert saved[1]["depende_de"] == 1
    assert [p["marcada"] for p in saved] == [True, True, False]
    assert [p["ordem"] for p in saved] == [1, 2, 3]
    assert response.json()["discovery"]["juntar"] is True

    # A chave 'juntar numa tarefa só' sobrevive ao GET.
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    assert detail["juntar"] is True
    assert [t["payload"]["titulo"] for t in detail["tasks"]] == [p["titulo"] for p in saved]
    # Salvar não gasta token nenhum: nenhuma chamada nova ao modelo.
    assert len(agents.prompts("breakdown")) == 1


# ──────────── 9. o cadastro: uma run PARADA por tarefa marcada ────────────
def test_o_cadastro_cria_uma_run_parada_por_tarefa_marcada(client, agents, github, repo):
    discovery_id = _ate_a_quebra(client, repo_id=repo["id"], token_budget=50000)
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    payloads = _payloads(client, discovery_id)
    discovery = client.get(f"/api/discoveries/{discovery_id}").json()

    response = client.post(f"/api/discoveries/{discovery_id}/backlog")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ok"] is True
    assert data["discovery"]["status"] == "concluida"
    assert database.get_discovery(discovery_id)["status"] == "concluida"

    tasks = data["tasks"]
    assert [t["ordem"] for t in tasks] == [1, 2, 3]
    run_ids = [t["run_id"] for t in tasks]
    # Uma run por tarefa marcada, e o vínculo gravado em discovery_tasks.run_id.
    assert all(run_ids) and len(set(run_ids)) == 3

    runs = database.list_runs()
    assert len(runs) == 3
    by_id = {row["id"]: row for row in runs}
    for position, run_id in enumerate(run_ids):
        row = by_id[run_id]
        assert row["title"] == breakdown_rubric.run_title(
            position + 1, 3, payloads[position]["titulo"])
        assert row["title"].startswith(f"{position + 1} de 3 — ")
        # A run nasce PARADA no backlog: nada em execução e sem início.
        assert row["phase"] == "backlog"
        assert row["status"] == "idle"
        assert row["started_at"] is None
        assert row["ended_at"] is None
        # Herda o repositório, a branch base, a conexão e o modelo da descoberta.
        assert row["repo_id"] == repo["id"]
        assert row["repo_url"] == discovery["repo_url"]
        assert row["base_branch"] == discovery["base_branch"]
        assert row["connection_id"] == discovery["connection_id"]
        assert row["model"] == discovery["model"]

        run_ctx = engine.RUNS[run_id]
        assert run_ctx.run.started_at is None
        task_input = run_ctx.task_input
        assert task_input.effort == discovery["effort"]
        assert task_input.settings.token_budget == 50000
        # A descrição é a escrita pelo SERVIDOR, com as três seções fixas.
        assert f"## {breakdown_rubric.CONTEXT_TITLE}" in task_input.description
        assert f"## {breakdown_rubric.WORK_TITLE}" in task_input.description
        assert f"## {breakdown_rubric.CRITERIA_TITLE}" in task_input.description
        # PRD.md e ADR.md nos anexos da PRÓPRIA run.
        assert task_input.attachments == ["PRD.md", "ADR.md"]
        folder = app_config.RUNS_DIR / run_id / "attachments"
        assert (folder / "PRD.md").read_text(encoding="utf-8") == PRD_FINAL
        assert ADR_SECTIONS["decisao"] in (folder / "ADR.md").read_text(encoding="utf-8")

    # Nenhuma issue é aberta no GitHub no cadastro.
    assert github.created == []


# ──────────── 10. idempotência: cadastrar de novo não duplica run ────────────
def test_cadastrar_de_novo_responde_409_sem_duplicar_run(client, agents, repo):
    discovery_id = _ate_a_quebra(client, repo_id=repo["id"])
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    assert client.post(f"/api/discoveries/{discovery_id}/backlog").status_code == 200
    antes = [row["id"] for row in database.list_runs()]
    assert len(antes) == 3

    de_novo = client.post(f"/api/discoveries/{discovery_id}/backlog")
    assert de_novo.status_code == 409
    # A segunda vez AVISA que a descoberta já foi cadastrada: a marca do cadastro
    # (discovery_tasks.run_id) é conferida antes do status, que já virou 'concluida'.
    detail = de_novo.json()["detail"]
    assert "já foi cadastrada" in detail and "backlog" in detail
    assert "quebra em tarefas" not in detail
    # Nenhuma run nova: a contagem e os ids continuam os mesmos.
    assert [row["id"] for row in database.list_runs()] == antes


def test_tarefa_ja_cadastrada_trava_a_fase_3_em_portugues(client, agents, repo):
    """A marca do cadastro é ``discovery_tasks.run_id``: com ela, as três rotas respondem 409."""
    discovery_id = _ate_a_quebra(client, repo_id=repo["id"])
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    # Uma linha já ligada a uma run, com a descoberta ainda em 'quebra'.
    run_ctx = engine.RunContext(TaskInput(
        title="1 de 1 — já cadastrada", description="descrição",
        repo_url="https://github.com/acme/api"))
    database.save_discovery_task_runs(discovery_id, [(1, run_ctx.run, run_ctx.task_input)])
    assert database.count_registered_discovery_tasks(discovery_id) == 1
    antes = len(database.list_runs())
    chamadas = len(agents.prompts("breakdown"))

    respostas = (
        client.post(f"/api/discoveries/{discovery_id}/breakdown"),
        client.put(f"/api/discoveries/{discovery_id}/breakdown", json={"tarefas": []}),
        client.post(f"/api/discoveries/{discovery_id}/backlog"),
    )
    for response in respostas:
        assert response.status_code == 409, response.text
        assert "já foi cadastrada" in response.json()["detail"]
    assert len(database.list_runs()) == antes
    assert len(agents.prompts("breakdown")) == chamadas
    assert database.get_discovery(discovery_id)["status"] == "quebra"


# ──────────── 11, 12 e 13. marcação, 'juntar' e nada marcado ────────────
def test_tarefa_desmarcada_nao_vira_run(client, agents, repo):
    discovery_id = _ate_a_quebra(client, repo_id=repo["id"])
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    payloads = _payloads(client, discovery_id)
    body = {"tarefas": [_edit(payloads[0]),
                        _edit(payloads[1], marcada=False),
                        _edit(payloads[2])]}
    assert client.put(f"/api/discoveries/{discovery_id}/breakdown",
                      json=body).status_code == 200

    assert client.post(f"/api/discoveries/{discovery_id}/backlog").status_code == 200
    runs = database.list_runs()
    assert len(runs) == 2
    # O total do título é o das MARCADAS, não o da lista inteira.
    assert sorted(row["title"] for row in runs) == [
        f"1 de 2 — {payloads[0]['titulo']}",
        f"2 de 2 — {payloads[2]['titulo']}",
    ]
    tasks = database.list_discovery_tasks(discovery_id)
    assert tasks[1]["run_id"] is None
    assert tasks[0]["run_id"] and tasks[2]["run_id"]


def test_com_a_chave_juntar_nasce_uma_run_so_com_as_marcadas(client, agents, repo):
    discovery_id = _ate_a_quebra(client, repo_id=repo["id"])
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    payloads = _payloads(client, discovery_id)
    body = {"tarefas": [_edit(p) for p in payloads], "juntar": True}
    assert client.put(f"/api/discoveries/{discovery_id}/breakdown",
                      json=body).status_code == 200

    assert client.post(f"/api/discoveries/{discovery_id}/backlog").status_code == 200
    runs = database.list_runs()
    assert len(runs) == 1
    run_id = runs[0]["id"]
    assert runs[0]["title"] == "1 de 1 — Checkout novo"
    assert runs[0]["phase"] == "backlog" and runs[0]["started_at"] is None
    # Todas as linhas marcadas apontam para a MESMA run.
    assert {t["run_id"] for t in database.list_discovery_tasks(discovery_id)} == {run_id}

    description = engine.RUNS[run_id].task_input.description
    for position, task in enumerate(payloads):
        assert task["titulo"] in description
        # A numeração do servidor é mantida em cada bloco concatenado.
        assert f"# {position + 1} — {task['titulo']}" in description
    assert database.get_discovery(discovery_id)["status"] == "concluida"


def test_sem_quebra_gerada_e_sem_tarefa_marcada_o_cadastro_responde_409(client, agents):
    discovery_id = _ate_a_quebra(client)
    # (a) a quebra ainda nem foi gerada.
    vazio = client.post(f"/api/discoveries/{discovery_id}/backlog")
    assert vazio.status_code == 409
    assert "ainda não foi gerada" in vazio.json()["detail"]
    assert database.list_runs() == []

    # (b) a lista existe, mas nenhuma tarefa está marcada.
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    payloads = _payloads(client, discovery_id)
    body = {"tarefas": [_edit(p, marcada=False) for p in payloads]}
    assert client.put(f"/api/discoveries/{discovery_id}/breakdown",
                      json=body).status_code == 200

    response = client.post(f"/api/discoveries/{discovery_id}/backlog")
    assert response.status_code == 409
    assert "marque pelo menos uma tarefa" in response.json()["detail"]
    assert database.list_runs() == []
    assert database.get_discovery(discovery_id)["status"] == "quebra"


# ──────────── 14. nenhuma chamada ao GitHub no fluxo da fase 3 ────────────
def test_nenhuma_chamada_ao_github_acontece_na_fase_3(client, agents, github, repo):
    discovery_id = _ate_a_quebra(client, repo_id=repo["id"])
    assert client.post(f"/api/discoveries/{discovery_id}/breakdown").status_code == 200
    payloads = _payloads(client, discovery_id)
    assert client.put(f"/api/discoveries/{discovery_id}/breakdown",
                      json={"tarefas": [_edit(p) for p in payloads]}).status_code == 200
    assert client.post(f"/api/discoveries/{discovery_id}/backlog").status_code == 200

    # Nenhuma issue aberta, nenhum PR criado, nenhuma issue consultada ou fechada.
    assert github.created == []
    assert github.bodies == []
    assert github.closed == []
    assert github.merges == []
    assert github.state_calls == []
    assert github.default_branch_calls == 0
