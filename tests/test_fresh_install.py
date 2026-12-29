"""Instalação nova sem o programa ``claude``: a esteira sobe, cadastra uma conexão de outro
tipo (Ollama) e conclui uma tarefa por ela, sem nunca iniciar o ``claude``.

Só o que sai da máquina é dublado: o HTTP do Ollama por um servidor local (``FakeOllama``,
127.0.0.1) e o GitHub e o Docker pela ``external_world`` do conftest. O git é de verdade. O
PATH real não é esvaziado (o git da suíte precisa dele): só a busca pelo ``claude`` é
bloqueada, e os caminhos alternativos dele apontam para uma pasta vazia. Assim o teste não
depende do que está instalado na máquina do CI.
"""
import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
from app import database
from app.main import app
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS
from app.pipeline.llm import claude_cli, registry
from tests.conftest import analyst_answer, coder_answer, planner_answer, reviewer_answer
from tests.test_ollama import CHAT, MODEL, FakeOllama, answer_response

# Agente -> resposta de exemplo (a mesma do dublê do conftest).
AGENT_ANSWERS = {"analyst": analyst_answer, "planner": planner_answer, "coder": coder_answer,
                 "reviewer": reviewer_answer}
ALL_KINDS = {"claude_cli", "codex_cli", "anthropic_api", "openai_api", "gemini_api", "ollama"}
# Prazo (s), só deste teste, para a tarefa terminar.
DONE_TIMEOUT_S = 30
FINISHED = ("done", "error")


@pytest.fixture(autouse=True)
def _sem_proxy(monkeypatch):
    """Sem proxy do ambiente: o servidor local é acessado direto."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture(autouse=True)
def _retry_rapido(monkeypatch):
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)


def _program(args):
    """Nome (basename) do programa iniciado com ``args`` (texto ou lista de argumentos)."""
    if isinstance(args, (str, bytes, os.PathLike)):
        words = os.fsdecode(args).split()
        first = words[0] if words else ""
    else:
        items = list(args)
        first = os.fsdecode(items[0]) if items else ""
    return os.path.basename(first)


@pytest.fixture
def sem_claude(monkeypatch, tmp_path):
    """Máquina sem o programa ``claude``. Devolve a lista dos programas iniciados.

    * ``shutil.which`` devolve ``None`` para ``claude`` e repassa o resto (o git continua);
    * ``Path.home`` aponta para uma pasta vazia: os caminhos alternativos de
      ``claude_cli_path`` não existem;
    * o registro volta a ter o ``ClaudeCliProvider`` de verdade (a ``external_world`` o trocou
      por um dublê): um uso acidental passa pelo código real;
    * ``asyncio.create_subprocess_exec`` e ``subprocess.Popen`` são espiados: registram o
      programa de cada processo e o iniciam normalmente.
    """
    real_which = shutil.which

    def which(cmd, *args, **kwargs):
        if os.path.basename(os.fsdecode(cmd)) == "claude":
            return None
        return real_which(cmd, *args, **kwargs)
    monkeypatch.setattr(shutil, "which", which)

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", claude_cli.ClaudeCliProvider())

    started = []
    real_exec = asyncio.create_subprocess_exec

    async def spy_exec(program, *args, **kwargs):
        started.append(_program([program]))
        return await real_exec(program, *args, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy_exec)

    class SpyPopen(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            if not isinstance(args, (str, bytes, os.PathLike)):
                args = list(args)
            started.append(_program(args))
            super().__init__(args, *rest, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", SpyPopen)
    return started


class AgentOllama(FakeOllama):
    """Ollama simulado que responde cada agente pela mensagem de sistema.

    Em ``POST /api/chat``, acha o agente ("você é o **analyst**" etc.) na primeira mensagem e
    responde, em NDJSON, o JSON de exemplo daquele agente para o último pedido do usuário.
    ``agents_served`` guarda a ordem dos agentes atendidos.
    """

    def __init__(self):
        super().__init__()
        self.agents_served = []

    def _next(self, record):
        if record["method"] == "POST" and record["path"] == CHAT:
            messages = (record["json"] or {}).get("messages") or []
            system = str(messages[0].get("content", "")).lower() if messages else ""
            name = next((agent for agent in AGENT_ANSWERS if f"você é o **{agent}**" in system),
                        None)
            if name is not None:
                self.agents_served.append(name)
                prompt = next((str(m.get("content", "")) for m in reversed(messages)
                               if m.get("role") == "user"), "")
                answer = AGENT_ANSWERS[name](prompt)
                return answer_response(json.dumps(answer, ensure_ascii=False))
        return super()._next(record)


@pytest.fixture
def ollama_agentes():
    server = AgentOllama()
    yield server
    server.close()


def _quiet_loops(monkeypatch):
    """Laços periódicos do servidor parados: só a retenção e a busca de issues."""
    from app.processes import issue_sync

    async def idle():
        await asyncio.Event().wait()
    monkeypatch.setattr(lifecycle, "retention_loop", idle)
    monkeypatch.setattr(issue_sync, "sync_loop", idle)


def _wait_finished(client, run_id):
    """Detalhe da tarefa quando ela termina (``done`` ou ``error``) ou quando o prazo acaba."""
    deadline = time.monotonic() + DONE_TIMEOUT_S
    detail = {}
    while time.monotonic() < deadline:
        detail = client.get(f"/api/runs/{run_id}").json()
        if detail.get("status") in FINISHED:
            return detail
        time.sleep(0.05)
    return detail


def _logs(detail):
    """Logs das etapas, para mostrar na falha."""
    lines = [f"status={detail.get('status')!r}"]
    for step in detail.get("steps") or []:
        for line in step.get("logs") or []:
            lines.append(f"[{step.get('id')}] {line.get('msg')}")
    return "\n".join(lines)


def test_instalacao_nova_sem_claude_sobe_cadastra_ollama_e_conclui_a_tarefa(
        monkeypatch, sem_claude, ollama_agentes, external_world):
    _quiet_loops(monkeypatch)
    RUNS.clear()
    assert shutil.which("claude") is None
    assert claude_cli.claude_cli_path() is None

    with TestClient(app) as running:
        health = running.get("/api/health").json()
        assert health["ok"] is True and health["has_connection"] is False
        # A migração da instalação nova não criou a conexão claude_cli.
        assert database.count_connections() == 0
        assert database.get_meta(database.INITIAL_CONNECTION_MARK) == database.MIGRATION_SKIPPED

        kinds = running.get("/api/connections/kinds").json()["kinds"]
        assert {item["kind"] for item in kinds} == ALL_KINDS

        created = running.post("/api/connections", json={
            "kind": "ollama", "name": "Ollama local", "base_url": ollama_agentes.url})
        assert created.status_code == 201, created.text
        connection = created.json()
        assert connection["kind"] == "ollama" and connection["has_key"] is False
        connection_id = connection["id"]

        tested = running.post(f"/api/connections/{connection_id}/test").json()
        assert tested["ok"] is True, tested
        listed = running.get(f"/api/connections/{connection_id}/models").json()
        assert [model["name"] for model in listed["models"]] == [MODEL]

        new_run = running.post("/api/runs", json={
            "title": "Adicionar auth JWT", "description": "Token RS256, expira em 24h.",
            "repo_url": "https://github.com/acme/api", "connection_id": connection_id,
            "model": MODEL, "settings": {"checkpoint_enabled": False}})
        assert new_run.status_code == 200, new_run.text
        run_id = new_run.json()["task_id"]
        assert database.get_run(run_id)["task_input"]["connection_kind"] == "ollama"

        started = running.post(f"/api/runs/{run_id}/start")
        assert started.status_code == 200, started.text
        detail = _wait_finished(running, run_id)
        assert detail.get("status") == "done", _logs(detail)

    bodies = ollama_agentes.chat_bodies()
    assert bodies and all(body["model"] == MODEL for body in bodies)
    assert {"analyst", "planner", "coder", "reviewer"} <= set(ollama_agentes.agents_served)
    assert external_world.agents.calls == []          # o dublê do claude_cli nunca foi usado
    assert "git" in sem_claude                        # o espião viu os processos de verdade
    assert "claude" not in sem_claude
    assert database.count_connections() == 1
    [row] = database.list_connections()
    assert row["kind"] == "ollama" and row["id"] == connection_id
    assert database.get_run(run_id)["task_input"]["connection_kind"] == "ollama"


def test_conexao_claude_cli_sem_o_programa_explica_o_que_fazer(monkeypatch, sem_claude):
    _quiet_loops(monkeypatch)
    RUNS.clear()
    with TestClient(app) as running:
        created = running.post("/api/connections",
                               json={"kind": "claude_cli", "name": "Claude (CLI)"})
        assert created.status_code == 201, created.text
        connection_id = created.json()["id"]
        new_run = running.post("/api/runs", json={
            "title": "Tarefa com Claude", "description": "x",
            "repo_url": "https://github.com/acme/api", "connection_id": connection_id,
            "settings": {"checkpoint_enabled": False}})
        assert new_run.status_code == 200, new_run.text
        run_id = new_run.json()["task_id"]

        started = running.post(f"/api/runs/{run_id}/start")
        assert started.status_code == 409, started.text
        detail = started.json()["detail"]
        assert claude_cli._NOT_INSTALLED in detail
        assert "npm install -g @anthropic-ai/claude-code" in detail
        assert "claude auth login" in detail
        assert running.get(f"/api/runs/{run_id}").json()["status"] == "idle"
    assert "claude" not in sem_claude
