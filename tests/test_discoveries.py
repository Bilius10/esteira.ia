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
import uuid

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
from app import database
from app.main import app
from app.pipeline.engine import RUNS
from app.processes import discoveries
from tests.conftest import default_connection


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
    """Corpo de ``DiscoveryRequest`` (a descoberta nasce de uma ideia vaga)."""
    return {"title": "Checkout novo", "description": "ideia vaga", **over}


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
def test_prd_aprovado_abre_a_rodada_2_e_o_adr_leva_a_quebra(client):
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

    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    assert [(r["n"], r["phase"]) for r in detail["rounds"]] == [(1, "prd"), (2, "adr")]
    assert [d["version"] for d in detail["docs"]] == [1]

    # Uma rodada antiga, já respondida, não aceita resposta nova.
    assert _answer(client, discovery_id, 1, "tarde demais").status_code == 409

    assert _answer(client, discovery_id, 2, "resposta do adr").status_code == 200
    assert database.get_discovery(discovery_id)["status"] == "adr_revisao"

    final = client.put(f"/api/discoveries/{discovery_id}/docs/adr",
                       json={"content": "# ADR", "approve": True}).json()
    assert final["doc"]["kind"] == "adr" and final["doc"]["approved_at"]
    assert final["discovery"]["status"] == "quebra"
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
    assert database.list_discovery_docs(discovery_id) == []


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
