"""409 da remoção de conexão em uso: o texto de hoje e a lista ``repos`` [{id, name}]."""
import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app

KEY = "sk-teste-SEGREDO-ABCD1234"
SECRET = "SEGREDO"
NEW_RUN = {"title": "Tarefa que usa", "description": "x", "repo_url": "github.com/a/b"}
REPO = {"slug": "acme/api", "full_name": "Acme/Api", "url": "https://github.com/Acme/Api"}


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


def _create(client, **fields):
    body = {"kind": "claude_cli", "name": "Claude local", **fields}
    response = client.post("/api/connections", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_409_traz_os_repositorios_que_usam_a_conexao(client):
    cid = _create(client, api_key=KEY)["id"]
    run_id = client.post("/api/runs", json={**NEW_RUN, "connection_id": cid}).json()["task_id"]

    busy = client.delete(f"/api/connections/{cid}")
    assert busy.status_code == 409
    assert busy.json()["repos"] == []                # só uma tarefa usa a conexão
    assert "está em uso" in busy.json()["detail"]
    assert "field" not in busy.json()

    database.update_run_status(run_id, "done")
    repo = database.create_repo({**REPO, "connection_id": cid})
    busy = client.delete(f"/api/connections/{cid}")
    assert busy.status_code == 409
    body = busy.json()
    assert body["repos"] == [{"id": repo["id"], "name": "Acme/Api"}]
    assert "está em uso" in body["detail"] and "Acme/Api" in body["detail"]
    assert "field" not in body
    assert KEY not in busy.text and SECRET not in busy.text


def test_409_sem_chave_tambem_traz_a_lista(client):
    cid = _create(client)["id"]
    client.post("/api/runs", json={**NEW_RUN, "connection_id": cid})
    busy = client.delete(f"/api/connections/{cid}")
    assert busy.status_code == 409
    assert isinstance(busy.json()["repos"], list)


def test_outros_erros_da_remocao_nao_trazem_repos(client):
    missing = client.delete("/api/connections/nao-existe")
    assert missing.status_code == 404
    assert "repos" not in missing.json()
