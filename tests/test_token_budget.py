"""Teto de tokens por tarefa: pausa antes da chamada ao modelo e decisão do usuário.

O CLI dublado (conftest) gasta 300 tokens por chamada. Com o checkpoint desligado e teto de
500, o Analyst e o Planner gastam 600 e a tarefa pausa antes do Coder (etapa Implementação).

Aqui também ficam os testes do teto nas outras camadas: o loop do harness (``on_usage`` e
``before_call``), o ``LoopProvider`` dentro de ``call_agent``, os padrões do repositório
(cadastro, edição, busca de issues e migração do banco) e a parada que atravessa as etapas.
"""
import asyncio
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
import app.pipeline.llm.registry as llm_registry
import app.processes.github as github_mod
from app import database
from app.main import app
from app.models import RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.agents import prompting
from app.pipeline.engine import RUNS, TokenBudgetStopped, get_run
from app.pipeline.llm import loop as loop_mod
from app.pipeline.llm.base import (
    AgentResult, FormatRejected, Provider, StopReason, TextDelta, Usage,
)
from app.pipeline.llm.errors import TransientError
from app.pipeline.retry import retry_agent_call
from app.processes import issue_sync, repos
from tests.conftest import make_ctx
from tests.test_lifecycle import abandon, limit, restart, until
from tests.test_llm_loop import FakeClient, answer, end, make_loop, read, tool_round
from tests.test_repos import DEFAULTS, FakeGh, _issue_line

BUDGET_STEP = "Implementação"
STOPPED_MSG = "Tarefa parada pelo usuário no teto de tokens"


async def paused(ctx):
    await until(lambda: ctx.budget_waiting, "não pausou no teto de tokens")


def _logs(ctx, step_id):
    return [line.msg for line in ctx.run.step(step_id).logs]


# ── pipeline completa ──
def test_abaixo_do_teto_a_tarefa_termina_sem_pausa(agents):
    async def main():
        ctx = make_ctx(token_budget=100000)
        lifecycle.start(ctx)
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE
    assert ctx.run.tokens == 300 * len(agents.calls)
    assert not any("Teto de tokens" in msg for msg in _logs(ctx, "s7"))


def test_teto_pausa_antes_do_coder_e_continua_com_novo_teto(agents):
    async def main():
        ctx = make_ctx(token_budget=500)
        lifecycle.start(ctx)
        await paused(ctx)
        step = ctx.run.step("s7")
        assert agents.names() == ["analyst", "planner"]
        assert ctx.run.status == RunStatus.WAITING and step.status == StepStatus.WAITING
        assert step.extra["budget"] == {"used": 600, "limit": 500, "step": BUDGET_STEP}
        summary = ctx.summary()
        assert (summary["budget_paused"], summary["token_budget"]) == (True, 500)
        assert any("Teto de tokens atingido (600 de 500)" in msg for msg in _logs(ctx, "s7"))
        assert database.get_run(ctx.run.task_id)["status"] == "waiting"
        await asyncio.sleep(0.05)                     # sem decisão, nada é enviado
        assert agents.names() == ["analyst", "planner"]
        assert ctx.resolve_budget({"decision": "continue", "token_budget": 100000})
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE
    assert "coder" in agents.names()
    assert ctx.token_budget == 100000 and ctx.summary()["budget_paused"] is False
    assert database.get_run(ctx.run.task_id)["task_input"]["settings"]["token_budget"] == 100000
    artifact = app_config.RUNS_DIR / ctx.run.task_id / "task_input.json"
    assert json.loads(artifact.read_text(encoding="utf-8"))["settings"]["token_budget"] == 100000
    assert "budget" not in ctx.run.step("s7").extra
    assert any("Novo teto de tokens: 100000" in msg for msg in _logs(ctx, "s7"))


def test_continuar_sem_limite_remove_o_teto(agents):
    async def main():
        ctx = make_ctx(token_budget=500)
        lifecycle.start(ctx)
        await paused(ctx)
        ctx.resolve_budget({"decision": "unlimited"})
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE and ctx.token_budget is None
    assert database.get_run(ctx.run.task_id)["task_input"]["settings"]["token_budget"] is None
    assert any("sem limite" in msg for msg in _logs(ctx, "s7"))


def test_parar_no_teto_deixa_a_etapa_pronta_para_tentar_de_novo(agents):
    async def main():
        ctx = make_ctx(token_budget=500)
        lifecycle.start(ctx)
        await paused(ctx)
        ctx.resolve_budget({"decision": "stop"})
        await ctx.task
        assert ctx.run.status == RunStatus.ERROR and ctx.failed_step().id == "s7"
        step = ctx.run.step("s7")
        assert step.status == StepStatus.ERROR and "budget" not in step.extra
        assert STOPPED_MSG in _logs(ctx, "s7")
        assert "coder" not in agents.names()
        # Tentar de novo pausa outra vez antes de chamar o agente: o gasto continua no teto.
        assert lifecycle.retry(ctx) == "s7"
        await paused(ctx)
        assert agents.names() == ["analyst", "planner"]
        ctx.resolve_budget({"decision": "unlimited"})
        await ctx.task
        return ctx
    assert asyncio.run(main()).run.status == RunStatus.DONE


def test_parar_a_tarefa_durante_a_pausa():
    async def main():
        ctx = make_ctx(token_budget=500)
        lifecycle.start(ctx)
        await paused(ctx)
        assert ctx.request_stop()
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.ERROR and not ctx.budget_waiting
    assert "budget" not in ctx.run.step("s7").extra


def test_varias_tarefas_a_pausada_libera_a_vaga_e_continua_depois(monkeypatch):
    limit(monkeypatch, 1)

    async def main():
        paused_ctx, other = make_ctx(token_budget=500), make_ctx()
        lifecycle.start(paused_ctx)
        await paused(paused_ctx)
        lifecycle.start(other)
        await asyncio.wait_for(other.task, 30)
        assert other.run.status == RunStatus.DONE
        # B terminou com a vaga única enquanto A continuava esperando a decisão.
        assert paused_ctx.run.status == RunStatus.WAITING and paused_ctx.budget_waiting
        paused_ctx.resolve_budget({"decision": "unlimited"})
        await asyncio.wait_for(paused_ctx.task, 30)
        assert paused_ctx.run.status == RunStatus.DONE
    asyncio.run(main())


# ── a parada atravessa os handlers das etapas e o retry ──
@pytest.mark.parametrize("budget, spent, step_id", [
    (1, 1, "s2"),          # Analyst: o gasto já começa no teto
    (300, 0, "s4"),        # Planner: depois dos 300 do Analyst
    (500, 0, "s7"),        # Coder: depois dos 600 do Analyst e do Planner
    (900, 0, "s9"),        # Reviewer: depois dos 900 com o Coder
])
def test_parar_no_teto_nao_e_engolido_pela_etapa_nem_prende_a_vaga(monkeypatch, budget, spent,
                                                                    step_id):
    limit(monkeypatch, 1)

    async def main():
        ctx = make_ctx(token_budget=budget)
        ctx.run.tokens = spent
        lifecycle.start(ctx)
        await paused(ctx)
        assert ctx.run.step(step_id).status == StepStatus.WAITING
        ctx.resolve_budget({"decision": "stop"})
        await asyncio.wait_for(ctx.task, 30)
        assert ctx.run.status == RunStatus.ERROR and ctx.failed_step().id == step_id
        assert STOPPED_MSG in _logs(ctx, step_id)
        # A vaga única foi devolvida: outra tarefa roda até o fim.
        other = make_ctx()
        lifecycle.start(other)
        await asyncio.wait_for(other.task, 30)
        assert other.run.status == RunStatus.DONE
    asyncio.run(main())


def test_retry_agent_call_nao_engole_a_parada_no_teto():
    calls = []

    async def stopped():
        calls.append(1)
        raise TokenBudgetStopped()

    with pytest.raises(TokenBudgetStopped):
        asyncio.run(retry_agent_call(stopped, max_attempts=3, wait_s=0,
                                     on_retry=lambda *args: None))
    assert calls == [1]


# ── reinício do servidor ──
def test_reinicio_durante_a_pausa_e_tentar_de_novo_pausa_de_novo(agents):
    async def main():
        ctx = make_ctx(token_budget=500)
        run_id = ctx.run.task_id
        lifecycle.start(ctx)
        await paused(ctx)
        restart()
        await abandon(ctx.task)
        new = RUNS[run_id]
        assert new.run.status == RunStatus.ERROR and new.failed_step().id == "s7"
        assert "budget" not in new.run.step("s7").extra
        assert all(new.run.step(s).status == StepStatus.DONE for s in ("s2", "s4"))
        assert (new.token_budget, new.run.tokens) == (500, 600)
        assert new.summary()["budget_paused"] is False
        row = database.get_run_full(run_id)
        assert row["task_input"]["settings"]["token_budget"] == 500
        assert any("reiniciado" in log["msg"] for log in row["logs"] if log["step_id"] == "s7")
        lifecycle.retry(new)
        await paused(new)
        assert agents.names() == ["analyst", "planner"]        # o Coder não foi chamado
        new.resolve_budget({"decision": "unlimited"})
        await new.task
        assert new.run.status == RunStatus.DONE
    asyncio.run(main())


def test_task_input_antigo_sem_teto_vira_sem_limite():
    run_id = make_ctx().run.task_id
    conn = database._get_conn()
    with database._lock, conn:
        conn.execute("UPDATE runs SET task_input_json = json_remove(task_input_json, "
                     "'$.settings.token_budget') WHERE id = ?", (run_id,))
    assert "token_budget" not in database.get_run(run_id)["task_input"]["settings"]
    restart()
    assert RUNS[run_id].token_budget is None and not RUNS[run_id].budget_reached


# ── estado do teto ──
def test_set_token_budget_grava_memoria_banco_e_arquivo():
    ctx = make_ctx(token_budget=500)
    ctx.set_token_budget(800)
    assert ctx.token_budget == 800 and ctx.summary()["token_budget"] == 800
    assert database.get_run(ctx.run.task_id)["task_input"]["settings"]["token_budget"] == 800
    artifact = app_config.RUNS_DIR / ctx.run.task_id / "task_input.json"
    assert json.loads(artifact.read_text(encoding="utf-8"))["settings"]["token_budget"] == 800
    ctx.set_token_budget(None)
    assert database.get_run(ctx.run.task_id)["task_input"]["settings"]["token_budget"] is None


def test_set_token_budget_nao_mexe_no_estado_da_run():
    ctx = make_ctx(token_budget=500)
    run = ctx.run
    run.status, run.phase, run.tokens, run.started_at = RunStatus.WAITING, "agente", 600, 123.0
    run.outputs["diff.json"] = {"files": ["a.py"]}
    database.save_run(run, ctx.task_input, phase="agente")
    before = database.get_run(run.task_id)

    ctx.set_token_budget(900)

    after = database.get_run(run.task_id)
    for key in ("status", "phase", "tokens", "started_at", "ended_at", "title", "repo_id"):
        assert after[key] == before[key], key
    assert after["outputs"]["diff.json"] == {"files": ["a.py"]}
    assert after["task_input"]["settings"]["token_budget"] == 900
    assert (after["status"], after["tokens"]) == ("waiting", 600)


def test_budget_reached_so_com_teto():
    ctx = make_ctx()
    ctx.run.tokens = 10 ** 9
    assert not ctx.budget_reached
    limited = make_ctx(token_budget=100)
    limited.run.tokens = 99
    assert not limited.budget_reached
    limited.run.tokens = 100
    assert limited.budget_reached
    assert not limited.resolve_budget({"decision": "stop"})     # sem pausa aberta


def test_reporter_pausado_nao_avisa_inatividade():
    ctx = make_ctx()
    now = [0.0]
    reporter = prompting.ActivityReporter(ctx, "s7", idle_warn_s=10, clock=lambda: now[0])
    reporter.start()
    reporter.pause()
    now[0] = 100
    reporter._check_idle()
    assert not reporter.idle
    reporter.resume()                                 # o silêncio conta a partir daqui
    reporter._check_idle()
    assert not reporter.idle
    now[0] = 200
    reporter._check_idle()
    assert reporter.idle


# ── call_agent com provedor que informa cada chamada ──
class TwoCalls(Provider):
    """Provedor de duas chamadas ao modelo: aguarda before_call e informa on_usage em cada."""

    kind = "claude_cli"
    handles_format_correction = True
    handles_retries = True

    def __init__(self):
        self.calls = 0

    async def run(self, request, on_activity=None):
        for _ in range(2):
            await request.before_call()
            self.calls += 1
            request.on_usage(Usage(input_tokens=40, output_tokens=20))
        return AgentResult('{"ok": 1}', input_tokens=80, output_tokens=40)


def test_call_agent_pausa_entre_chamadas_e_nao_conta_duas_vezes(monkeypatch):
    provider = TwoCalls()
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli", provider)

    async def main():
        ctx = make_ctx(connection=False, token_budget=50)
        call = asyncio.create_task(prompting.call_agent(ctx, "s7", "coder", "faça"))
        await paused(ctx)
        assert provider.calls == 1 and ctx.run.tokens == 60
        assert ctx.run.step("s7").extra["budget"] == {"used": 60, "limit": 50, "step": BUDGET_STEP}
        ctx.resolve_budget({"decision": "unlimited"})
        assert await call == {"ok": 1}
        return ctx
    ctx = asyncio.run(main())
    assert provider.calls == 2 and ctx.run.tokens == 120


def test_call_agent_parado_no_teto_nao_chama_o_modelo(monkeypatch):
    provider = TwoCalls()
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli", provider)

    async def main():
        ctx = make_ctx(connection=False, token_budget=10)
        ctx.run.tokens = 10
        call = asyncio.create_task(prompting.call_agent(ctx, "s7", "coder", "faça"))
        await paused(ctx)
        ctx.resolve_budget({"decision": "stop"})
        with pytest.raises(BaseException) as err:
            await call
        assert type(err.value).__name__ == "TokenBudgetStopped"
    asyncio.run(main())
    assert provider.calls == 0


def test_call_agent_com_loop_provider_pausa_antes_da_segunda_chamada(monkeypatch):
    client = FakeClient(
        [TextDelta('{"a": '), end(StopReason.MAX_TOKENS, input_tokens=40, output_tokens=20)],
        answer("1}", input_tokens=5, output_tokens=5),
    )
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli",
                        loop_mod.LoopProvider(client, "claude_cli"))

    async def main():
        ctx = make_ctx(connection=False, token_budget=50)
        call = asyncio.create_task(prompting.call_agent(ctx, "s7", "coder", "faça"))
        await paused(ctx)
        assert len(client.calls) == 1 and ctx.run.tokens == 60
        assert ctx.run.step("s7").extra["budget"]["used"] == 60
        assert ctx.resolve_budget({"decision": "continue", "token_budget": 1000})
        assert await call == {"a": 1}
        return ctx
    ctx = asyncio.run(main())
    assert len(client.calls) == 2 and ctx.run.tokens == 70 and ctx.token_budget == 1000


# ── loop do harness: on_usage e before_call ──
@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text("TOKEN = 'abc'\n", encoding="utf-8")
    return root


def _no_retry(monkeypatch):
    monkeypatch.setattr(app_config.settings, "max_retries", 1)
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)


def test_loop_informa_o_uso_de_cada_chamada(ws, monkeypatch):
    _no_retry(monkeypatch)
    client = FakeClient(tool_round(read("c1"), input_tokens=110, output_tokens=5),
                        [TextDelta("ru"), end(StopReason.MAX_TOKENS, input_tokens=1,
                                              output_tokens=2)],
                        answer("im", input_tokens=23, output_tokens=7))
    seen = []
    harness = make_loop(client, ws,
                        on_usage=lambda u: seen.append((u.input_total, u.output_tokens)))
    result = asyncio.run(harness.run())
    assert seen == [(110, 5), (1, 2), (23, 7)]
    assert (result.text, result.input_tokens, result.output_tokens) == ("ruim", 134, 14)


def test_loop_informa_o_uso_das_tentativas_que_falharam(ws):
    client = FakeClient(TransientError("caiu").add_usage(3, 4),
                        answer("ok", input_tokens=1, output_tokens=1))
    seen = []
    harness = make_loop(client, ws, max_attempts=2, retry_wait_s=0,
                        on_usage=lambda u: seen.append((u.input_total, u.output_tokens)))
    result = asyncio.run(harness.run())
    assert seen == [(3, 4), (1, 1)]
    assert (result.input_tokens, result.output_tokens) == (4, 5)


def test_loop_esgotado_informa_cada_falha_e_soma_no_erro(ws):
    client = FakeClient(TransientError("a").add_usage(1, 1), TransientError("b").add_usage(2, 2))
    seen = []
    harness = make_loop(client, ws, max_attempts=2, retry_wait_s=0,
                        on_usage=lambda u: seen.append((u.input_total, u.output_tokens)))
    with pytest.raises(TransientError) as err:
        asyncio.run(harness.run())
    assert seen == [(1, 1), (2, 2)]
    assert (err.value.input_tokens, err.value.output_tokens) == (3, 3)


def test_before_call_antes_de_cada_chamada_ao_modelo(ws, monkeypatch):
    _no_retry(monkeypatch)

    def only_bom(text):
        if text != "bom":
            raise FormatRejected("esperado bom")

    client = FakeClient(tool_round(read("c1")), answer(""),
                        [TextDelta("ru"), end(StopReason.MAX_TOKENS)], answer("im"),
                        answer("bom"))
    seen = []

    async def before():
        seen.append(len(client.calls))

    harness = make_loop(client, ws, before_call=before, format_check=only_bom)
    result = asyncio.run(harness.run())
    assert result.text == "bom"
    # ferramentas, resposta vazia, continuação, correção de formato e a resposta final
    assert seen == [0, 1, 2, 3, 4]


@pytest.mark.parametrize("error", [RuntimeError("pare"), TokenBudgetStopped()])
def test_excecao_do_before_call_sobe_sem_nova_chamada(ws, monkeypatch, error):
    _no_retry(monkeypatch)
    client = FakeClient(tool_round(read("c1")), answer("nunca"))

    async def before():
        if client.calls:
            raise error

    harness = make_loop(client, ws, before_call=before)
    with pytest.raises(type(error)):
        asyncio.run(harness.run())
    assert len(client.calls) == 1


def test_erro_no_on_usage_nao_derruba_o_loop(ws, monkeypatch):
    _no_retry(monkeypatch)

    def broken(i, o):
        raise ValueError("quebrou")

    harness = make_loop(FakeClient(answer("fim", input_tokens=2)), ws, on_usage=broken)
    assert asyncio.run(harness.run()).text == "fim"


def test_espera_do_before_call_segura_a_chamada_e_preserva_o_historico(ws, monkeypatch):
    _no_retry(monkeypatch)
    client = FakeClient(tool_round(read("c1")), answer("fim"))

    async def main():
        gate = asyncio.Event()
        seen = []

        async def before():
            seen.append(len(client.calls))
            if len(client.calls) == 1:
                await gate.wait()

        harness = make_loop(client, ws, before_call=before)
        task = asyncio.create_task(harness.run())
        await until(lambda: seen == [0, 1], "a segunda chamada não chegou à porta")
        await asyncio.sleep(0.02)
        assert len(client.calls) == 1                  # parada na porta, sem chamar
        history = harness.history.messages
        gate.set()
        result = await task
        assert client.calls[1].history == history
        return result
    assert asyncio.run(main()).text == "fim"


# ── padrões do repositório ──
ISSUE = {"number": 7, "title": "Bug", "body": "corpo",
         "url": "https://github.com/Acme/Api/issues/7", "labels": [], "author": "fulano",
         "author_association": "OWNER", "trusted": True}
REPO_ROW = {"url": "https://github.com/Acme/Api", "base_branch": "main", "model": "default",
            "effort": "medium", "checkpoint_enabled": True, "lint_enabled": True,
            "retry_max": 3, "cognitive_base_url": "", "connection_id": None}


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(github_mod, "repo_api", fake)
    monkeypatch.setattr(github_mod, "list_open_issues", fake.issues)
    return fake


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


def _register(client, **fields):
    response = client.post("/api/repos", json={"url": "https://github.com/acme/api",
                                               **DEFAULTS, **fields})
    assert response.status_code == 201, response.text
    return response.json()


def _gh_repo(full_name):
    """Resposta do dublê do GitHub para um repositório próprio (sem colidir com Acme/Api)."""
    return (0, json.dumps({"full_name": full_name, "default_branch": "main",
                           "permissions": {"push": True}}))


def test_issue_task_input_herda_o_teto_e_aceita_repositorio_sem_a_chave():
    task = repos.issue_task_input(ISSUE, {**REPO_ROW, "token_budget": 123}, 1, connection={})
    assert task.settings.token_budget == 123
    assert repos.issue_task_input(ISSUE, REPO_ROW, 1, connection={}).settings.token_budget is None
    unlimited = {**REPO_ROW, "token_budget": None}
    assert repos.issue_task_input(ISSUE, unlimited, 1, connection={}).settings.token_budget is None


def test_cadastro_grava_o_teto_e_as_issues_importadas_herdam(client, gh):
    gh.issue_responses["acme/api"] = (0, _issue_line(3, "Tela de perfil", body="corpo"))
    repo = _register(client, token_budget=200000, import_issues=[3], offered_issues=[3])
    assert repo["token_budget"] == 200000
    assert database.get_repo(repo["id"])["token_budget"] == 200000
    [record] = database.list_repo_issues(repo["id"])
    assert get_run(record["run_id"]).token_budget == 200000
    assert database.get_run(record["run_id"])["task_input"]["settings"]["token_budget"] == 200000

    # O dublê devolve Acme/Api para qualquer URL: cada repositório extra tem o seu full_name.
    gh.responses["acme/web"] = _gh_repo("Acme/Web")
    gh.responses["acme/x"] = _gh_repo("Acme/X")
    other = client.post("/api/repos", json={"url": "https://github.com/acme/web", **DEFAULTS})
    assert other.status_code == 201, other.text
    assert other.json()["token_budget"] is None
    assert database.get_repo(other.json()["id"])["token_budget"] is None
    bad = client.post("/api/repos", json={"url": "https://github.com/acme/x", **DEFAULTS,
                                          "token_budget": 0})
    assert bad.status_code == 422


def test_busca_de_issues_cria_tarefa_com_o_teto_do_repositorio(client, gh):
    repo = _register(client, token_budget=300000, sync_issues=True)
    gh.issue_responses["acme/api"] = (0, _issue_line(9, "Nova issue", body="corpo"))
    asyncio.run(issue_sync.sync_repo(repo["id"]))
    [record] = database.list_repo_issues(repo["id"])
    assert record["issue_number"] == 9
    assert database.get_run(record["run_id"])["task_input"]["settings"]["token_budget"] == 300000


def test_editar_padroes_mantem_troca_e_limpa_o_teto(client, gh):
    repo = _register(client, token_budget=200000)
    url = f"/api/repos/{repo['id']}"
    kept = client.put(url, json={"base_branch": "main"})            # campo ausente mantém
    assert kept.status_code == 200 and kept.json()["token_budget"] == 200000
    changed = client.put(url, json={"base_branch": "main", "token_budget": 500})
    assert changed.status_code == 200 and changed.json()["token_budget"] == 500
    for invalid in (0, -5, "abc"):
        response = client.put(url, json={"base_branch": "main", "token_budget": invalid})
        assert response.status_code == 422, invalid
    assert database.get_repo(repo["id"])["token_budget"] == 500
    cleared = client.put(url, json={"base_branch": "main", "token_budget": None})   # null limpa
    assert cleared.status_code == 200 and cleared.json()["token_budget"] is None
    assert database.get_repo(repo["id"])["token_budget"] is None


# ── banco ──
OLD_REPOS = """
CREATE TABLE repos (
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
INSERT INTO repos (slug, full_name, url, created_at)
    VALUES ('acme/antigo', 'Acme/Antigo', 'https://github.com/Acme/Antigo', 1);
"""


def test_banco_antigo_ganha_a_coluna_do_teto_sem_perder_dados(tmp_path):
    path = tmp_path / "antigo.db"
    old = sqlite3.connect(path)
    old.executescript(OLD_REPOS)
    old.commit()
    old.close()
    try:
        database.init_db(str(path))
        database.init_db(str(path))                    # rodar de novo não repete nada
        [repo] = database.list_repos()
        assert repo["full_name"] == "Acme/Antigo" and repo["token_budget"] is None
        columns = [row[1] for row in database._get_conn().execute("PRAGMA table_info(repos)")]
        assert columns.count("token_budget") == 1
    finally:
        database.init_db()


def test_repositorio_grava_e_atualiza_o_teto_no_banco():
    repo = database.create_repo({"slug": "acme/teto", "full_name": "Acme/Teto",
                                 "url": "https://github.com/Acme/Teto", "token_budget": 250000})
    assert repo["token_budget"] == 250000
    assert database.update_repo_defaults(repo["id"], {"model": "opus"})["token_budget"] == 250000
    assert database.update_repo_defaults(repo["id"], {"token_budget": None})["token_budget"] is None
    plain = database.create_repo({"slug": "acme/sem", "full_name": "Acme/Sem",
                                  "url": "https://github.com/Acme/Sem"})
    assert plain["token_budget"] is None
