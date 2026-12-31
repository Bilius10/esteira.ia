"""API e regras das descobertas: CRUD, estados, rodadas, PRD/ADR, anexos e retomada.

**Uma descoberta não é uma run.** Ela tem registro próprio em memória
(``discoveries.DISCOVERIES``, separado de ``engine.RUNS``), não grava linha em ``runs``, não
aparece em ``GET /api/runs``, não entra nos contadores de fase/status das tarefas e não ocupa
vaga de execução. O que ela compartilha com as tarefas é o formato de ``attention`` (para o
sino somar as duas coisas), o barramento de eventos e os anexos de ``data/runs/<id>``.

O registro em memória é próprio deste módulo: ``tests/conftest.py`` não o conhece, por isso a
fixture ``autouse`` daqui é quem esvazia ``DISCOVERIES`` antes e depois de cada teste.
"""
import logging
import re
import uuid

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
from app import database
from app.main import app
from app.pipeline.engine import RUNS
from app.processes import adr_rubric, discoveries, prd_rubric
from tests.conftest import (
    ViaRunAgent, default_connection, product_answer, product_question,
)


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


@pytest.fixture(autouse=True)
def clean_discoveries():
    """O registro em memória das descobertas começa e termina vazio em cada teste."""
    discoveries.DISCOVERIES.clear()
    yield
    discoveries.DISCOVERIES.clear()


def _body(**over):
    """Corpo de ``DiscoveryRequest`` (a descoberta nasce de uma ideia vaga).

    O ``repo_url`` entra no padrão porque ``git_ops.normalize_repo_url`` está dublado para o
    ``origin`` local: é ele que faz o clone só leitura da fase do Arquiteto acontecer de
    verdade nos testes. Sem repositório CADASTRADO não há vínculo — ``repo_id`` continua nulo
    e ``base_branch`` continua caindo no padrão ``main``.
    """
    return {"title": "Checkout novo", "description": "ideia vaga",
            "repo_url": "https://github.com/acme/api", **over}


def _create(client, **over):
    """Cria uma descoberta pela API e devolve o resumo (201)."""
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


# ── CRUD ──
def test_crud_completo_da_descoberta(client):
    created = _create(client)
    discovery_id = created["id"]
    # ``task_id`` repete o ``id``: é o que faz a notificação e a chave do front funcionarem.
    assert created["task_id"] == discovery_id
    assert created["status"] == "rascunho" and created["created_at"]
    # Sem repositório vinculado, a branch que o Arquiteto vai ler cai no padrão.
    assert created["base_branch"] == "main"
    assert database.get_discovery(discovery_id)["base_branch"] == "main"
    assert created["started_at"] is None and created["current_round"] is None
    assert created["attention"] is None
    assert database.get_discovery(discovery_id)["title"] == "Checkout novo"

    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    assert detail["rounds"] == [] and detail["docs"] == [] and detail["tasks"] == []
    assert detail["last_event_id"] == discoveries.DISCOVERIES[discovery_id].bus.last_id

    listing = client.get("/api/discoveries").json()
    assert listing["total"] == 1
    assert [row["id"] for row in listing["discoveries"]] == [discovery_id]
    assert listing["discoveries"][0]["status"] == "rascunho"
    assert isinstance(listing["last_event_id"], int)

    updated = client.put(f"/api/discoveries/{discovery_id}",
                         json=_body(title="Checkout v2", description="mais clara"))
    assert updated.status_code == 200
    assert updated.json()["title"] == "Checkout v2"
    assert database.get_discovery(discovery_id)["description"] == "mais clara"
    assert discoveries.DISCOVERIES[discovery_id].record.title == "Checkout v2"

    folder = app_config.RUNS_DIR / discovery_id
    client.post(f"/api/discoveries/{discovery_id}/attachments",
                files=[("files", ("notas.md", b"# oi", "text/markdown"))])
    assert folder.is_dir()

    response = client.delete(f"/api/discoveries/{discovery_id}")
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert database.get_discovery(discovery_id) is None
    assert discovery_id not in discoveries.DISCOVERIES
    assert not folder.exists()
    assert client.get(f"/api/discoveries/{discovery_id}").status_code == 404
    assert client.get("/api/discoveries").json()["total"] == 0


def test_id_inexistente_responde_404_em_todas_as_rotas(client):
    missing = str(uuid.uuid4())
    assert client.get(f"/api/discoveries/{missing}").status_code == 404
    assert client.put(f"/api/discoveries/{missing}", json=_body()).status_code == 404
    assert client.delete(f"/api/discoveries/{missing}").status_code == 404
    assert client.post(f"/api/discoveries/{missing}/start").status_code == 404
    assert _answer(client, missing, 1).status_code == 404
    assert client.put(f"/api/discoveries/{missing}/docs/prd",
                      json={"content": "x"}).status_code == 404
    response = client.post(f"/api/discoveries/{missing}/attachments",
                           files=[("files", ("a.md", b"x", "text/markdown"))])
    assert response.status_code == 404
    assert response.json()["detail"] == "descoberta não encontrada"


def test_status_enviado_no_corpo_e_ignorado(client):
    created = _create(client, status="concluida")
    assert created["status"] == "rascunho"
    assert database.get_discovery(created["id"])["status"] == "rascunho"


def test_conexao_e_repositorio_invalidos_respondem_422(client):
    response = client.post("/api/discoveries", json=_body(connection_id=str(uuid.uuid4())))
    assert response.status_code == 422 and response.json()["field"] == "connection_id"

    response = client.post("/api/discoveries", json=_body(repo_id=999))
    assert response.status_code == 422 and response.json()["field"] == "repo_id"
    assert database.count_discoveries() == 0

    connection = default_connection()
    created = _create(client, connection_id=connection["id"])
    # O nome e o tipo da conexão vêm do servidor, não do corpo.
    assert created["connection_name"] == connection["name"]
    assert created["connection_kind"] == connection["kind"]
    row = database.get_discovery(created["id"])
    assert row["connection_id"] == connection["id"]
    assert row["connection_name"] == connection["name"]


def test_base_branch_vem_do_repositorio_vinculado(client):
    """A fase do Arquiteto lê o repositório: a descoberta guarda de qual branch ler."""
    repo = database.create_repo({"slug": "acme/api", "full_name": "Acme/Api",
                                 "url": "https://github.com/Acme/Api",
                                 "base_branch": "develop"})
    created = _create(client, repo_id=repo["id"])
    assert created["base_branch"] == "develop"
    assert created["repo_url"] == repo["url"] and created["repo_id"] == repo["id"]
    assert database.get_discovery(created["id"])["base_branch"] == "develop"

    # A branch informada no corpo prevalece sobre a do repositório.
    other = _create(client, repo_id=repo["id"], base_branch="release/1.0")
    assert other["base_branch"] == "release/1.0"
    assert database.get_discovery(other["id"])["base_branch"] == "release/1.0"


# ── início e rodadas ──
def test_start_abre_a_rodada_1_do_prd_e_marca_a_espera(client):
    discovery = _started(client)
    discovery_id = discovery["id"]
    assert discovery["status"] == "prd_entrevista"
    assert discovery["started_at"] and discovery["wait_since"]
    assert discovery["current_round"] == 1
    assert discovery["attention"] == {"kind": "discovery", "since": discovery["wait_since"],
                                      "step": "prd_entrevista"}
    assert discoveries.DISCOVERIES[discovery_id].attention() == discovery["attention"]

    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    [round_] = detail["rounds"]
    assert (round_["n"], round_["phase"]) == (1, "prd")
    assert round_["answers"] == [] and round_["answered_at"] is None
    row = database.get_discovery(discovery_id)
    assert row["status"] == "prd_entrevista"
    assert row["wait_since"] == discovery["wait_since"] and row["ended_at"] is None


def test_start_sem_conexao_responde_409(client):
    created = _create(client)
    response = client.post(f"/api/discoveries/{created['id']}/start")
    assert response.status_code == 409 and response.json()["detail"]
    assert database.get_discovery(created["id"])["status"] == "rascunho"


def test_segundo_start_responde_409_sem_deixar_estrago(client):
    """Duplo clique: o 409 vem antes de qualquer escrita, sem rodada extra nem start novo."""
    discovery = _started(client)
    discovery_id = discovery["id"]
    started_at, wait_since = discovery["started_at"], discovery["wait_since"]

    response = client.post(f"/api/discoveries/{discovery_id}/start")
    assert response.status_code == 409 and response.json()["detail"]

    row = database.get_discovery(discovery_id)
    assert row["status"] == "prd_entrevista"
    assert row["started_at"] == started_at and row["wait_since"] == wait_since
    # Nenhuma rodada nasceu: a rodada 1 continua sendo a atual, no banco e na memória.
    assert [r["n"] for r in database.list_discovery_rounds(discovery_id)] == [1]
    ctx = discoveries.DISCOVERIES[discovery_id]
    assert [r.n for r in ctx.rounds] == [1]
    current = ctx.current_round()
    assert current is not None and current.n == 1

    # E quem estava respondendo a rodada 1 continua conseguindo responder.
    assert _answer(client, discovery_id, 1, "resposta").status_code == 200
    assert database.get_discovery(discovery_id)["status"] == "prd_revisao"


def test_editar_descoberta_ja_iniciada_responde_409(client):
    discovery_id = _started(client)["id"]
    response = client.put(f"/api/discoveries/{discovery_id}", json=_body(title="Outro"))
    assert response.status_code == 409
    assert database.get_discovery(discovery_id)["title"] == "Checkout novo"


def test_responder_a_rodada_atual_leva_para_a_revisao(client):
    discovery_id = _started(client)["id"]
    response = _answer(client, discovery_id, 1, "porque o checkout trava", notes="nota")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["round"]["answers"] == ["porque o checkout trava"]
    assert body["round"]["answered_at"] and body["round"]["notes"] == "nota"
    assert body["discovery"]["status"] == "prd_revisao"
    assert body["discovery"]["current_round"] is None
    # Começa uma espera nova (a revisão do documento).
    assert body["discovery"]["wait_since"]
    assert body["discovery"]["attention"]["step"] == "prd_revisao"

    stored = database.get_discovery_round(discovery_id, 1)
    assert stored["answers"] == ["porque o checkout trava"] and stored["answered_at"]
    assert database.get_discovery(discovery_id)["status"] == "prd_revisao"

    # Responder de novo a mesma rodada é 409; um ``n`` inexistente é 404.
    assert _answer(client, discovery_id, 1, "de novo").status_code == 409
    assert _answer(client, discovery_id, 9, "x").status_code == 404


# ── documentos ──
def test_prd_aprovado_abre_a_rodada_2_e_o_adr_leva_a_quebra(client, agents):
    discovery_id = _started(client)["id"]
    _answer(client, discovery_id, 1, "resposta do prd")

    response = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                          json={"content": "# PRD"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert (body["doc"]["kind"], body["doc"]["version"]) == ("prd", 1)
    assert body["doc"]["approved_at"] is None
    assert body["discovery"]["status"] == "prd_revisao"

    approved = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                          json={"content": "# PRD final", "approve": True}).json()
    assert approved["doc"]["version"] == 1 and approved["doc"]["approved_at"]
    assert approved["discovery"]["status"] == "adr_entrevista"
    assert approved["discovery"]["current_round"] == 2
    # Aprovar o PRD chama o agente de Arquitetura UMA vez: a rodada 2 nasce de fase ``adr``
    # COM perguntas, e o ADR já vem gravado como versão 1 ainda não aprovada.
    assert agents.names().count("architect") == 1
    assert database.get_discovery_round(discovery_id, 2)["questions"]
    assert database.get_discovery_doc(discovery_id, "adr")["approved_at"] is None

    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    assert [(r["n"], r["phase"]) for r in detail["rounds"]] == [(1, "prd"), (2, "adr")]
    assert [(d["kind"], d["version"]) for d in detail["docs"]] == [("adr", 1), ("prd", 1)]

    # Uma rodada antiga, já respondida, não aceita resposta nova.
    assert _answer(client, discovery_id, 1, "tarde demais").status_code == 409

    # Só depois de responder a rodada do ADR o documento pode ser aprovado.
    assert _answer(client, discovery_id, 2, "resposta do adr").status_code == 200
    assert database.get_discovery(discovery_id)["status"] == "adr_revisao"

    final = client.put(
        f"/api/discoveries/{discovery_id}/docs/adr",
        json={"content": database.get_discovery_doc(discovery_id, "adr")["markdown"],
              "approve": True}).json()
    assert final["doc"]["kind"] == "adr" and final["doc"]["approved_at"]
    assert final["discovery"]["status"] == "quebra"
    # 'Aprovar e quebrar' carimba os DOIS documentos: o PRD recebe ``approved_at`` na própria
    # versão corrente, sem nascer versão nova (o caminho manual da tela de revisão é opt-in).
    prd = database.get_discovery_doc(discovery_id, "prd")
    assert prd["version"] == 1 and prd["approved_at"]
    assert [(d["kind"], d["version"]) for d in database.list_discovery_docs(discovery_id)] == [
        ("adr", 1), ("prd", 1)]
    # O que fica gravado é o MADR montado pelo servidor: cabeçalho e as sete seções.
    markdown = database.get_discovery_doc(discovery_id, "adr")["markdown"]
    assert markdown.startswith("---\nstatus: aceita\n") and "\ndate: " in markdown
    for definition in adr_rubric.SECTION_DEFS:
        assert f"## {definition['title']}" in markdown
    # A quebra não espera por ninguém: a descoberta sai do sino.
    assert final["discovery"]["attention"] is None
    assert discoveries.DISCOVERIES[discovery_id].attention() is None
    assert database.get_discovery(discovery_id)["wait_since"] is None


def test_kind_invalido_e_404_e_doc_fora_da_fase_e_409(client):
    discovery_id = _started(client)["id"]
    response = client.put(f"/api/discoveries/{discovery_id}/docs/rfc", json={"content": "x"})
    assert response.status_code == 404
    assert response.json()["detail"] == "documento não encontrado: use prd ou adr"

    response = client.put(f"/api/discoveries/{discovery_id}/docs/adr", json={"content": "x"})
    assert response.status_code == 409 and response.json()["detail"]
    # O único documento gravado é o PRD que o agente de Produto gerou na rodada 1.
    assert [d["kind"] for d in database.list_discovery_docs(discovery_id)] == ["prd"]


# ── anexos ──
def test_anexos_gravam_em_disco_e_respeitam_os_limites(client, monkeypatch):
    discovery_id = _create(client)["id"]
    response = client.post(f"/api/discoveries/{discovery_id}/attachments",
                           files=[("files", ("notas.md", b"# oi", "text/markdown"))])
    assert response.status_code == 200
    assert response.json() == {"ok": True, "attachments": ["notas.md"]}

    folder = app_config.RUNS_DIR / discovery_id / "attachments"
    assert (folder / "notas.md").read_bytes() == b"# oi"
    assert database.get_discovery(discovery_id)["attachments"] == ["notas.md"]
    assert client.get(f"/api/discoveries/{discovery_id}").json()["attachments"] == ["notas.md"]

    # Editar a descoberta sem mandar anexos preserva os que já estão gravados.
    client.put(f"/api/discoveries/{discovery_id}", json=_body(title="Outro título"))
    assert database.get_discovery(discovery_id)["attachments"] == ["notas.md"]

    monkeypatch.setattr(app_config.settings, "attachments_max_files", 1)
    response = client.post(f"/api/discoveries/{discovery_id}/attachments",
                           files=[("files", ("outra.md", b"x", "text/markdown"))])
    assert response.status_code == 400 and response.json()["detail"]
    assert database.get_discovery(discovery_id)["attachments"] == ["notas.md"]
    assert not (folder / "outra.md").exists()


# ── eventos e estado ──
def test_last_event_id_cresce_a_cada_mudanca(client):
    discovery_id = _create(client, connection_id=default_connection()["id"])["id"]
    ctx = discoveries.DISCOVERIES[discovery_id]
    after_create = ctx.bus.last_id
    assert after_create > 0

    assert client.post(f"/api/discoveries/{discovery_id}/start").status_code == 200
    after_start = ctx.bus.last_id
    assert after_start > after_create

    assert _answer(client, discovery_id, 1, "resposta").status_code == 200
    assert ctx.bus.last_id > after_start
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    assert detail["last_event_id"] == ctx.bus.last_id


# ── retomada após reinício ──
def test_restore_discoveries_traz_status_rodada_docs_e_espera(client):
    discovery_id = _started(client)["id"]
    client.put(f"/api/discoveries/{discovery_id}/docs/prd", json={"content": "# PRD"})
    before = discoveries.DISCOVERIES[discovery_id]
    wait_since, started_at = before.record.wait_since, before.record.started_at
    old_bus = before.bus

    discoveries.DISCOVERIES.clear()
    discoveries.restore_discoveries()

    ctx = discoveries.DISCOVERIES[discovery_id]
    assert ctx.record.status.value == "prd_entrevista"
    assert ctx.record.wait_since == wait_since and ctx.record.started_at == started_at
    assert ctx.record.ended_at is None
    current = ctx.current_round()
    assert current is not None and current.n == 1 and current.phase.value == "prd"
    assert [d.version for d in ctx.docs] == [1]
    assert ctx.attention() == {"kind": "discovery", "since": wait_since,
                               "step": "prd_entrevista"}
    # Barramento novo: nada foi iniciado nem publicado pela retomada.
    assert ctx.bus is not old_bus and ctx.bus.last_id == 0


def test_registro_corrompido_so_e_pulado_com_log(client, caplog):
    good = _started(client)["id"]
    broken = _started(client)["id"]
    conn = database._get_conn()
    with conn:
        conn.execute("UPDATE discoveries SET attachments_json = ? WHERE id = ?",
                     ("{isso não é json}", broken))

    discoveries.DISCOVERIES.clear()
    with caplog.at_level(logging.ERROR, logger="app.processes.discoveries"):
        discoveries.restore_discoveries()

    assert good in discoveries.DISCOVERIES
    assert broken not in discoveries.DISCOVERIES
    assert "não foi possível restaurar a descoberta" in caplog.text
    # O status no banco não foi mexido: a descoberta corrompida só ficou fora da memória.
    [row] = database._fetchall("SELECT status FROM discoveries WHERE id = ?", (broken,))
    assert row["status"] == "prd_entrevista"


# ── isolamento: uma descoberta não é uma run ──
def test_descoberta_nao_entra_no_quadro_nem_ocupa_vaga(client):
    before_phase = database.count_by_phase()
    before_status = database.count_by_status()

    discovery_id = _started(client)["id"]

    assert database.get_run(discovery_id) is None
    assert database._fetchall("SELECT * FROM runs") == []
    assert client.get("/api/runs").json()["runs"] == []
    assert database.count_by_phase() == before_phase
    assert database.count_by_status() == before_status
    assert RUNS == {}
    assert client.get("/api/health").json()["active_runs"] == 0
    assert client.get("/api/runs/summary").json()["awaiting"] == 0
    assert client.get(f"/api/runs/{discovery_id}").status_code == 404


# ──────────────── fase 1: agente de Produto, rubrica e cálculo ────────────────
# Nada aqui confia no que o modelo responde: o dublê manda scorecard e perguntas, e cada
# teste confere o que o SERVIDOR calculou a partir das respostas gravadas no banco.
PRD_TIPOS = ("texto", "numero", "data", "escolha")


def _question(item, texto="", **over):
    """Pergunta do agente para um item da rubrica, já com o tipo (e as opções) dele."""
    question = dict(product_question(item, texto))
    question.update(over)
    return question


def _payload(perguntas=(), respondidos=(), premissas=()):
    """Resposta do agente de Produto: o PRD, os 24 registros do scorecard e as perguntas."""
    estados = {item: "respondido" for item in respondidos}
    estados.update({item: "premissa" for item in premissas})
    scorecard = [{"item": item, "estado": estados.get(item, "aberto"),
                  "porque": "" if estados.get(item) == "respondido" else "motivo de teste"}
                 for item in prd_rubric.ITEM_IDS]
    return {
        "prd": {p["section"]: f"Conteúdo de {p['section']}." for p in prd_rubric.PILLAR_DEFS},
        "scorecard": scorecard,
        "perguntas": [dict(q) for q in perguntas],
    }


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


def _round(client, discovery_id, n=None):
    """A rodada ``n`` (ou a atual) como a API a devolve."""
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    n = detail["current_round"] if n is None else n
    return next(r for r in detail["rounds"] if r["n"] == n)


# ── a base cognitiva do 5º agente ──
def test_base_do_agente_de_produto_existe_e_nao_cita_ferramenta_nenhuma():
    """O agente de Produto não lê o repositório: a base dele não pode citar ferramenta."""
    text = (app_config.AGENTS_DIR / "product" / "CLAUDE.md").read_text(encoding="utf-8")
    assert text.startswith("# Base Cognitiva — Agent 5: Product")
    # É por este trecho que o provedor (e o dublê dos testes) acham o agente.
    assert "você é o **product**" in text.lower()
    assert not re.search(r"\b(Read|Grep|Glob)\b", text)
    lower = text.lower()
    for forbidden in ("ler arquivo", "leitura de arquivo", "buscar conteúdo",
                      "buscar arquivos", "ferramentas de leitura"):
        assert forbidden not in lower, forbidden
    assert "nenhuma ferramenta" in lower
    assert "não** lê o repositório" in text or "não lê o repositório" in text


# ── a rubrica ──
def test_rubrica_tem_24_itens_em_6_pilares_de_4():
    assert prd_rubric.TOTAL_ITEMS == len(prd_rubric.ITEM_DEFS) == 24
    assert len(prd_rubric.PILLAR_DEFS) == 6
    assert prd_rubric.ITEM_IDS == [f"{p}{letra}" for p in "123456" for letra in "abcd"]
    assert prd_rubric.ITEM_IDS[0] == "1a" and prd_rubric.ITEM_IDS[-1] == "6d"
    for pillar in prd_rubric.PILLAR_DEFS:
        itens = prd_rubric.ITEMS_BY_PILLAR[pillar["id"]]
        assert len(itens) == prd_rubric.ITEMS_PER_PILLAR == 4
        assert all(item["title"].strip() and item["pillar"] == pillar["id"] for item in itens)
        assert pillar["title"].strip() and pillar["section"].strip()
    assert {item["tipo"] for item in prd_rubric.ITEM_DEFS} <= set(PRD_TIPOS)
    assert prd_rubric.MIN_COVERAGE == 0.85 and prd_rubric.MIN_PER_PILLAR == 2
    assert prd_rubric.MAX_QUESTIONS_PER_ROUND == 8
    # Os pilares e os itens são os da descoberta, na ordem definida para a fase 1.
    assert [p["title"] for p in prd_rubric.PILLAR_DEFS] == [
        "Problema", "Público-alvo", "Dados de apoio", "Hipótese", "Solução", "Métricas"]
    assert [i["title"] for i in prd_rubric.ITEMS_BY_PILLAR["1"]] == [
        "qual é a dor", "como se resolve hoje", "o custo disso hoje",
        "o que acontece se nada mudar"]
    assert [i["title"] for i in prd_rubric.ITEMS_BY_PILLAR["3"]] == [
        "que evidência existe", "de onde veio", "tamanho — quantos, quantas vezes",
        "o que não se sabe"]
    assert [i["title"] for i in prd_rubric.ITEMS_BY_PILLAR["6"]] == [
        "métrica principal", "valor de hoje", "meta", "em quanto tempo"]


def _entries(fechados):
    """Scorecard já validado: os itens de ``fechados`` em ``respondido``, o resto ``aberto``."""
    closed = set(fechados)
    return [{"item": item, "estado": "respondido" if item in closed else "aberto",
             "porque": ""} for item in prd_rubric.ITEM_IDS]


def test_corte_com_21_de_24_depende_do_pilar_mais_fraco():
    """21/24 passa na cobertura (87,5% ≥ 85%): quem decide é o pilar mais fraco."""
    # Pilar 3 em 1/4 e os outros cinco cheios: 21 fechados, mas o corte NÃO é atingido.
    fraco = ["3a"] + [item for item in prd_rubric.ITEM_IDS if not item.startswith("3")]
    entries = _entries(fraco)
    assert len(fraco) == 21
    assert prd_rubric.coverage(entries) == 21 / 24 >= prd_rubric.MIN_COVERAGE
    assert prd_rubric.pillar_scores(entries)["3"] == 1
    assert prd_rubric.is_ready(entries) is False
    assert [p["pilar"] for p in prd_rubric.weak_pillars(entries)] == ["3"]

    # Os MESMOS 21/24, espalhados de outro jeito: o pilar mais fraco fica em 2/4 e libera.
    espalhado = (["1a", "1b"] + [f"{p}{letra}" for p in "2345" for letra in "abcd"]
                 + ["6a", "6b", "6c"])
    entries = _entries(espalhado)
    assert len(espalhado) == 21
    assert prd_rubric.coverage(entries) == 21 / 24
    assert min(prd_rubric.pillar_scores(entries).values()) == prd_rubric.MIN_PER_PILLAR
    assert prd_rubric.is_ready(entries) is True
    assert prd_rubric.weak_pillars(entries) == []


# ── a rodada 1 e a chamada ao modelo ──
def test_start_traz_a_rodada_1_com_perguntas_ligadas_a_itens(client, agents):
    discovery = _started(client)
    discovery_id = discovery["id"]
    # Uma única chamada ao modelo na rodada.
    assert agents.names() == ["product"]

    round_ = _round(client, discovery_id, 1)
    assert round_["questions"]
    for question in round_["questions"]:
        assert question["item"] in prd_rubric.ITEM_IDS
        assert question["texto"] and question["tipo"] in PRD_TIPOS
        if question["tipo"] == "escolha":
            assert question["opcoes"]

    # O vínculo pergunta↔item fica GRAVADO no banco, dentro de questions_json.
    stored = database.get_discovery_round(discovery_id, 1)
    assert [q["item"] for q in stored["questions"]] == [q["item"] for q in round_["questions"]]
    assert [q["texto"] for q in stored["questions"]] == [q["texto"] for q in round_["questions"]]
    # O PRD da rodada já nasce gravado (sem aprovação) e a cobertura vem do servidor.
    assert [d["kind"] for d in database.list_discovery_docs(discovery_id)] == ["prd"]
    assert discovery["prd_coverage"] == 0.0 and discovery["prd_ready"] is False
    assert discovery["prd_blocked"] is False
    assert set(discovery["prd_pillars"]) == {"1", "2", "3", "4", "5", "6"}


def test_uma_chamada_por_rodada_com_qa_estruturado_e_o_prd_atual(client, agents):
    discovery_id = _started(client)["id"]
    first = agents.prompts("product")[-1]
    assert "## A ideia" in first and "Checkout novo" in first
    assert "## PRD atual" in first and "(ainda não existe)" in first
    assert "## Perguntas e respostas das rodadas anteriores" in first
    assert "## Rubrica e estado atual" in first
    assert all(item in first for item in prd_rubric.ITEM_IDS)

    questions = _round(client, discovery_id, 1)["questions"]
    resposta = _valor(questions[0])
    assert _answer(client, discovery_id, 1, resposta).status_code == 200
    # Uma chamada ao modelo por rodada: a do start e a desta resposta.
    assert agents.names() == ["product", "product"]

    second = agents.prompts("product")[-1]
    assert (f"- item {questions[0]['item']} (tipo {questions[0]['tipo']}) — pergunta: "
            f"{questions[0]['texto']}") in second
    assert f"resposta: {resposta}" in second
    # O histórico é Q&A estruturado e o PRD da rodada anterior entra como documento.
    assert "(ainda não existe)" not in second


def test_agente_de_produto_roda_sem_ferramentas_e_sem_workspace(client):
    _started(client)
    request = ViaRunAgent.requests[-1]
    assert request.no_tools is True
    assert request.workspace is None
    assert "você é o **product**" in request.system_prompt.lower()


# ── a porcentagem é só do servidor ──
def test_scorecard_inflado_pelo_modelo_nao_sobe_a_porcentagem(client, agents):
    inflado = _payload(perguntas=[_question("1a")], respondidos=prd_rubric.ITEM_IDS)
    inflado["porcentagem"] = 100          # campos extras: o contrato nem os conhece
    inflado["prd_coverage"] = 1.0
    agents.answers["product"] = lambda prompt: inflado

    discovery = _started(client)
    assert discovery["prd_coverage"] == 0.0 and discovery["prd_ready"] is False
    scorecard = database.get_discovery_round(discovery["id"], 1)["scorecard"]
    assert scorecard["porcentagem"] == 0.0 and scorecard["fechados"] == 0
    assert {e["estado"] for e in scorecard["itens"]} == {"aberto"}
    assert len(scorecard["itens"]) == 24
    assert "porcentagem" not in {k for e in scorecard["itens"] for k in e}


def test_nao_sei_deixa_aberto_e_decida_por_mim_vira_premissa(client, agents):
    agents.sequence("product",
                    _payload(perguntas=[_question("1a"), _question("1b")]),
                    _payload(respondidos=["1a", "1b"]))
    discovery_id = _started(client)["id"]

    body = _answer(client, discovery_id, 1, "Não sei", "Decida por mim").json()
    itens = {e["item"]: e for e in body["round"]["scorecard"]["itens"]}
    assert itens["1a"]["estado"] == "aberto" and itens["1a"]["porque"] == ""
    assert itens["1b"]["estado"] == "premissa" and itens["1b"]["porque"]
    assert body["round"]["scorecard"]["fechados"] == 1
    assert body["round"]["scorecard"]["porcentagem"] == round(1 / 24, 4)


def test_item_de_numero_ou_data_so_fecha_com_valor_que_converte(client, agents):
    perguntas = [_question("6b"), _question("6d"), _question("6c")]   # numero, data, numero
    agents.sequence("product",
                    _payload(perguntas=perguntas),
                    _payload(respondidos=["6b", "6d", "6c"]))
    discovery_id = _started(client)["id"]

    body = _answer(client, discovery_id, 1,
                   "umas trezentas", "semana que vem", "1200,50").json()
    itens = {e["item"]: e["estado"] for e in body["round"]["scorecard"]["itens"]}
    assert itens["6b"] == "aberto" and itens["6d"] == "aberto"
    assert itens["6c"] == "respondido"        # 1200,50 converte (vírgula decimal)
    assert body["round"]["scorecard"]["fechados"] == 1


def test_item_reperguntado_volta_a_aberto_e_a_porcentagem_desce(client, agents):
    agents.sequence(
        "product",
        _payload(perguntas=[_question("1a"), _question("1b"), _question("1c")]),
        _payload(perguntas=[_question("2a")], respondidos=["1a", "1b", "1c"]),
        _payload(perguntas=[_question("1a"), _question("1b")],
                 respondidos=["1a", "1b", "1c", "2a"]),
    )
    discovery_id = _started(client)["id"]

    first = _answer(client, discovery_id, 1, "p1", "p2", "p3").json()
    assert first["discovery"]["status"] == "prd_entrevista"
    assert first["discovery"]["current_round"] == 2
    assert first["round"]["scorecard"]["porcentagem"] == round(3 / 24, 4)

    second = _answer(client, discovery_id, 2, "p4").json()
    itens = {e["item"]: e["estado"] for e in second["round"]["scorecard"]["itens"]}
    assert itens["1a"] == "aberto" and itens["1b"] == "aberto"
    assert itens["1c"] == "respondido" and itens["2a"] == "respondido"
    assert second["round"]["scorecard"]["porcentagem"] == round(2 / 24, 4)
    assert (second["round"]["scorecard"]["porcentagem"]
            < first["round"]["scorecard"]["porcentagem"])


# ── o corte da fase 2 ──
def test_abaixo_do_corte_aprovar_o_prd_e_409_e_force_libera_com_as_lacunas(client, agents):
    agents.sequence("product",
                    _payload(perguntas=[_question("1a")]),
                    _payload(respondidos=["1a"]))
    discovery_id = _started(client)["id"]
    _answer(client, discovery_id, 1, "o checkout trava no cartão")
    assert database.get_discovery(discovery_id)["status"] == "prd_revisao"

    recusa = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                        json={"content": "# PRD", "approve": True})
    assert recusa.status_code == 409
    detail = recusa.json()["detail"]
    assert "corte" in detail and "force" in detail
    # A descoberta não passou para a fase do Arquiteto.
    assert database.get_discovery(discovery_id)["status"] == "prd_revisao"
    assert discoveries.DISCOVERIES[discovery_id].record.status.value == "prd_revisao"

    liberado = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                          json={"content": "# PRD", "approve": True, "force": True})
    assert liberado.status_code == 200
    assert liberado.json()["discovery"]["status"] == "adr_entrevista"
    # A liberação manual também chama o Arquiteto uma vez e cria o clone só leitura.
    assert agents.names().count("architect") == 1
    assert (app_config.WORKSPACES_DIR / discovery_id).is_dir()
    markdown = database.get_discovery_doc(discovery_id, "prd")["markdown"]
    assert "## Perguntas em aberto" in markdown
    assert "- 1b —" in markdown and "- 6d —" in markdown
    assert "- 1a —" not in markdown          # 1a foi respondido: não é lacuna


def test_prd_no_corte_avanca_para_a_fase_do_arquiteto(client, agents):
    discovery_id = _started(client)["id"]
    questions = _round(client, discovery_id, 1)["questions"]
    body = _answer(client, discovery_id, 1, *[_valor(q) for q in questions]).json()

    assert body["discovery"]["status"] == "prd_revisao"
    assert body["discovery"]["prd_ready"] is True
    assert body["discovery"]["prd_coverage"] >= prd_rubric.MIN_COVERAGE
    assert min(body["discovery"]["prd_pillars"].values()) >= prd_rubric.MIN_PER_PILLAR

    approved = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                          json={"content": "# PRD final", "approve": True})
    assert approved.status_code == 200
    assert approved.json()["doc"]["approved_at"]
    assert approved.json()["discovery"]["status"] == "adr_entrevista"
    # UMA chamada ao agente de Arquitetura e o clone só leitura já em disco.
    assert agents.names().count("architect") == 1
    assert (app_config.WORKSPACES_DIR / discovery_id).is_dir()
    assert "## Perguntas em aberto" not in database.get_discovery_doc(
        discovery_id, "prd")["markdown"]


def _fecha_em(client, agents, fechados):
    """Leva a descoberta a ``prd_revisao`` com exatamente ``fechados`` itens fechados.

    A rodada 1 pergunta um item de texto (``1a``); na rodada seguinte o agente fecha esse
    item com a resposta da pessoa, assume os demais de ``fechados`` como premissa
    justificada e não pergunta mais nada — sem pergunta nova, a entrevista é encerrada.
    """
    assert "1a" in fechados
    agents.sequence("product",
                    _payload(perguntas=[_question("1a")]),
                    _payload(respondidos=["1a"],
                             premissas=[item for item in fechados if item != "1a"]))
    discovery_id = _started(client)["id"]
    body = _answer(client, discovery_id, 1, "a dor é o checkout que trava no cartão").json()
    assert body["discovery"]["status"] == "prd_revisao"
    assert body["round"]["scorecard"]["fechados"] == len(fechados)
    return discovery_id, body


def test_21_de_24_com_um_pilar_em_1_de_4_nao_libera_a_fase_do_arquiteto(client, agents):
    """A cobertura passa (21/24) e mesmo assim o pilar em 1/4 segura a aprovação."""
    fechados = ["3a"] + [item for item in prd_rubric.ITEM_IDS if not item.startswith("3")]
    discovery_id, body = _fecha_em(client, agents, fechados)

    assert body["discovery"]["prd_coverage"] == round(21 / 24, 4)
    assert body["discovery"]["prd_coverage"] >= prd_rubric.MIN_COVERAGE
    assert body["discovery"]["prd_pillars"]["3"] == 1
    assert body["discovery"]["prd_ready"] is False

    recusa = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                        json={"content": "# PRD", "approve": True})
    assert recusa.status_code == 409
    detail = recusa.json()["detail"]
    # O 409 mostra que a cobertura está acima do mínimo e nomeia o pilar que trava.
    assert f"{round(21 / 24 * 100)}% de cobertura" in detail
    assert "Dados de apoio (1/4)" in detail and "force" in detail
    assert database.get_discovery(discovery_id)["status"] == "prd_revisao"
    assert discoveries.DISCOVERIES[discovery_id].record.status.value == "prd_revisao"


def test_21_de_24_com_todos_os_pilares_em_2_ou_mais_libera_a_fase_do_arquiteto(client, agents):
    """Os mesmos 21/24, agora sem nenhum pilar abaixo de 2/4: a aprovação passa."""
    fechados = (["1a", "1b"] + [f"{p}{letra}" for p in "2345" for letra in "abcd"]
                + ["6a", "6b", "6c"])
    discovery_id, body = _fecha_em(client, agents, fechados)

    assert body["discovery"]["prd_coverage"] == round(21 / 24, 4)
    assert min(body["discovery"]["prd_pillars"].values()) == prd_rubric.MIN_PER_PILLAR
    assert body["discovery"]["prd_ready"] is True

    aprovado = client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                          json={"content": "# PRD", "approve": True})
    assert aprovado.status_code == 200
    assert aprovado.json()["doc"]["approved_at"]
    assert aprovado.json()["discovery"]["status"] == "adr_entrevista"
    # UMA chamada ao agente de Arquitetura e o clone só leitura já em disco.
    assert agents.names().count("architect") == 1
    assert (app_config.WORKSPACES_DIR / discovery_id).is_dir()
    # Sem `force`: nada de seção de lacunas no documento aprovado.
    assert "## Perguntas em aberto" not in database.get_discovery_doc(
        discovery_id, "prd")["markdown"]


# ── trava, teto de tokens e falha do modelo ──
def test_duas_rodadas_sem_a_porcentagem_subir_encerram_a_entrevista(client, agents):
    # O agente insiste no mesmo item e nunca fecha nada: a porcentagem não sai do lugar.
    agents.answers["product"] = lambda prompt: _payload(perguntas=[_question("1a")])
    discovery_id = _started(client)["id"]

    first = _answer(client, discovery_id, 1, "sei lá").json()
    assert first["discovery"]["status"] == "prd_entrevista"
    assert first["discovery"]["prd_blocked"] is False
    assert first["round"]["scorecard"]["travada"] is False

    second = _answer(client, discovery_id, 2, "sei lá de novo").json()
    assert second["discovery"]["status"] == "prd_revisao"
    assert second["discovery"]["prd_blocked"] is True
    assert second["round"]["scorecard"]["travada"] is True
    abertos = second["round"]["scorecard"]["abertos"]
    assert {a["item"] for a in abertos} == set(prd_rubric.ITEM_IDS)
    assert any(a["ultima_pergunta"] for a in abertos)
    # Uma chamada por rodada: o start e as duas respostas.
    assert agents.names().count("product") == 3


def test_teto_de_tokens_encerra_a_entrevista_sem_chamar_o_modelo(client, agents):
    discovery = _started(client, token_budget=10)
    discovery_id = discovery["id"]
    assert discovery["tokens"] > 0            # o start já gastou mais que o teto
    chamadas = len(agents.prompts("product"))

    body = _answer(client, discovery_id, 1, "resposta").json()
    assert len(agents.prompts("product")) == chamadas      # nenhuma chamada nova
    assert body["discovery"]["status"] == "prd_revisao"
    assert body["discovery"]["prd_blocked"] is True
    assert body["round"]["scorecard"]["travada"] is True
    assert body["round"]["scorecard"]["abertos"]


def test_resposta_fora_do_formato_vira_erro_em_portugues_sem_fechar_a_rodada(client, agents):
    discovery_id = _started(client)["id"]
    antes = len(agents.prompts("product"))
    agents.answers["product"] = lambda prompt: "isto não é json nenhum"

    response = _answer(client, discovery_id, 1, "resposta")
    assert response.status_code == 502
    assert "formato" in response.json()["detail"].lower()
    # A chamada original mais as duas correções de formato.
    assert len(agents.prompts("product")) - antes == 3
    assert "Correção de formato" in agents.prompts("product")[-1]

    # A rodada continua aberta: dá para responder de novo.
    stored = database.get_discovery_round(discovery_id, 1)
    assert stored["answered_at"] is None and stored["answers"] == []
    ctx = discoveries.DISCOVERIES[discovery_id]
    assert ctx.current_round().n == 1
    assert ctx.record.status.value == "prd_entrevista"

    agents.answers["product"] = product_answer
    assert _answer(client, discovery_id, 1, "agora vai").status_code == 200
    assert database.get_discovery_round(discovery_id, 1)["answers"] == ["agora vai"]


def test_rodada_so_aceita_uma_resposta_e_n_inexistente_e_404(client, agents):
    agents.answers["product"] = lambda prompt: _payload(perguntas=[_question("1a")])
    discovery_id = _started(client)["id"]

    assert _answer(client, discovery_id, 1, "primeira").status_code == 200
    # A rodada 2 abriu: a 1 não aceita resposta nova e um ``n`` inexistente continua 404.
    assert _answer(client, discovery_id, 1, "segunda").status_code == 409
    assert _answer(client, discovery_id, 99, "x").status_code == 404
    assert database.get_discovery_round(discovery_id, 1)["answers"] == ["primeira"]


def test_restore_abre_descoberta_com_perguntas_antigas_como_strings(client):
    """Banco antigo (perguntas gravadas como texto) continua abrindo sem erro de validação."""
    discovery_id = _started(client)["id"]
    database.save_discovery_round(discovery_id, 1, "prd", ["Qual o problema?"], 10.0)

    discoveries.DISCOVERIES.clear()
    discoveries.restore_discoveries()

    ctx = discoveries.DISCOVERIES[discovery_id]
    round_ = next(r for r in ctx.rounds if r.n == 1)
    assert [q.texto for q in round_.questions] == ["Qual o problema?"]
    assert round_.questions[0].item == "" and round_.questions[0].tipo.value == "texto"
    assert client.get(f"/api/discoveries/{discovery_id}").status_code == 200
