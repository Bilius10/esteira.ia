"""Quem espera pelo usuário: a regra ``RunContext.attention`` e ``GET /api/notifications``.

Uma tarefa espera pelo usuário quando o plano aguarda aprovação, quando está pausada no teto
de tokens, quando o PR aguarda revisão ou quando parou com erro. A mesma regra alimenta o
card (``attention``), as notificações e o ``awaiting`` de ``/api/runs/summary``.
"""
import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from app import database
from app.events import global_bus
from app.main import app
from app.models import RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS, WAIT_SINCE, pending_attention
from app.processes import discoveries
from tests.conftest import default_connection, make_ctx, pr_info
from tests.test_lifecycle import abandon, restart, until, wait_checkpoint

NOTIFICATION_KEYS = {"task_id", "title", "repo_id", "repo_url", "status", "phase", "pr_url",
                     "failed_step", "model", "connection_name", "attention"}


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


def _async_client():
    """Cliente HTTP no mesmo laço de eventos da run."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://teste")


def _capture_cards(monkeypatch):
    """Guarda o card de cada evento run_updated publicado no quadro."""
    cards = []
    original = global_bus.publish

    def publish(event):
        if event.get("type") == "run_updated":
            cards.append(event["run"])
        return original(event)
    monkeypatch.setattr(global_bus, "publish", publish)
    return cards


def _failed(ended_at, repo_id=None, step_id="s8"):
    """Tarefa parada com erro na etapa ``step_id``, terminada em ``ended_at``."""
    ctx = make_ctx()
    ctx.run.repo_id = repo_id
    step = ctx.run.step(step_id)
    step.status = StepStatus.ERROR
    step.started_at = ended_at - 10
    step.ended_at = ended_at
    ctx.run.status = RunStatus.ERROR
    ctx.run.started_at = ended_at - 60
    ctx.run.ended_at = ended_at + 1
    return ctx


# ── plano, teto e revisão ──
def test_plano_esperando_aprovacao_vira_notificacao_ate_a_decisao(monkeypatch):
    cards = _capture_cards(monkeypatch)

    async def main():
        ctx = make_ctx(checkpoint=True)
        run_id = ctx.run.task_id
        lifecycle.start(ctx)
        await wait_checkpoint(ctx)
        attention = ctx.attention()
        assert attention == {"kind": "plan", "since": ctx.run.step("s5").extra[WAIT_SINCE],
                             "step": "s5"}
        assert isinstance(attention["since"], float)
        assert ctx.summary()["attention"] == attention and ctx.card()["attention"] == attention

        async with _async_client() as api:
            body = (await api.get("/api/notifications")).json()
            assert isinstance(body["last_event_id"], int)
            [item] = [i for i in body["notifications"] if i["task_id"] == run_id]
            assert set(item) == NOTIFICATION_KEYS
            assert item["attention"] == attention and item["title"] == ctx.run.title
            detail = (await api.get(f"/api/runs/{run_id}")).json()
            assert detail["attention"] == attention

        last_card = [card for card in cards if card["task_id"] == run_id][-1]
        assert last_card["attention"]["kind"] == "plan"

        assert ctx.resolve_checkpoint({"decision": "approve"})
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE
    assert ctx.attention() is None
    assert WAIT_SINCE not in ctx.run.step("s5").extra


def test_teto_de_tokens_vira_notificacao_e_parar_vira_erro():
    async def main():
        ctx = make_ctx(token_budget=500)
        lifecycle.start(ctx)
        await until(lambda: ctx.budget_waiting, "não pausou no teto de tokens")
        step = ctx.run.step("s7")
        attention = ctx.attention()
        assert attention["kind"] == "budget" and attention["step"] == "s7"
        assert isinstance(attention["since"], float)
        assert attention["since"] == step.extra[WAIT_SINCE]
        # A marca do teto continua exatamente {used, limit, step}.
        assert step.extra["budget"] == {"used": ctx.run.tokens, "limit": 500, "step": step.title}
        assert ctx.resolve_budget({"decision": "stop"})
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    failed = ctx.run.step("s7")
    assert ctx.run.status == RunStatus.ERROR
    # Decisão registrada: a tarefa parada pelo usuário espera Tentar de novo ou Excluir.
    assert ctx.attention() == {"kind": "error", "since": failed.ended_at, "step": "s7"}
    assert WAIT_SINCE not in failed.extra and "budget" not in failed.extra


def test_pr_esperando_revisao_vira_notificacao(github):
    async def main():
        github.views = [pr_info()]
        ctx = make_ctx()
        lifecycle.start(ctx)
        await until(lambda: ctx.summary()["awaiting_review"], "não chegou à revisão")
        step = ctx.run.step("s12")
        assert ctx.attention() == {"kind": "review", "since": step.extra[WAIT_SINCE],
                                   "step": "s12"}
        github.views = [pr_info("APPROVED")]
        await ctx.task
        return ctx
    ctx = asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE
    assert ctx.attention() is None
    assert WAIT_SINCE not in ctx.run.step("s12").extra


# ── erro e o que fica de fora ──
def test_erro_vira_notificacao_desde_o_fim_da_etapa():
    ctx = _failed(1234.5)
    assert ctx.attention() == {"kind": "error", "since": 1234.5, "step": "s8"}
    ctx.run.step("s8").ended_at = None              # sem o fim da etapa: o fim da run
    ctx.run.ended_at = 999.0
    assert ctx.attention() == {"kind": "error", "since": 999.0, "step": "s8"}


def test_fila_backlog_concluida_e_espera_sem_marca_ficam_de_fora():
    queued = _failed(50.0)
    queued.queued = True
    assert queued.attention() is None

    incomplete = make_ctx()
    incomplete.task_input = incomplete.task_input.model_copy(update={"needs_completion": True})
    assert incomplete.run.status == RunStatus.IDLE
    assert incomplete.attention() is None and incomplete.summary()["attention"] is None

    done = _failed(60.0)
    done.run.status = RunStatus.DONE
    assert done.attention() is None

    waiting = make_ctx()
    waiting.run.status = RunStatus.WAITING
    waiting.run.step("s7").status = StepStatus.WAITING
    assert waiting.attention() is None


# ── ordem e alcance ──
def test_notificacoes_de_todos_os_repositorios_da_espera_mais_antiga(client):
    late = _failed(300.0, repo_id=1)
    early = _failed(100.0, repo_id=2)
    middle = _failed(200.0)
    backlog = make_ctx()

    body = client.get("/api/notifications").json()
    items = body["notifications"]
    assert [item["task_id"] for item in items] == [
        early.run.task_id, middle.run.task_id, late.run.task_id]
    assert [item["attention"]["since"] for item in items] == [100.0, 200.0, 300.0]
    assert [item["repo_id"] for item in items] == [2, None, 1]
    assert set(items[0]) == NOTIFICATION_KEYS
    assert items[0]["attention"] == {"kind": "error", "since": 100.0, "step": "s8"}
    assert items[0]["status"] == "error" and items[0]["failed_step"] == "Rodar testes"
    assert backlog.run.task_id not in {item["task_id"] for item in items}

    assert [ctx.run.task_id for ctx, _ in pending_attention()] == [
        item["task_id"] for item in items]
    assert client.get("/api/runs/summary").json()["awaiting"] == len(items) == 3

    rows = {row["id"]: row for row in client.get("/api/runs").json()["runs"]}
    assert rows[early.run.task_id]["attention"]["kind"] == "error"
    assert rows[backlog.run.task_id]["attention"] is None


# ── reinício do servidor ──
def test_reinicio_transforma_as_esperas_em_erro():
    async def main():
        plan = make_ctx(checkpoint=True)
        budget = make_ctx(token_budget=500)
        lifecycle.start(plan)
        lifecycle.start(budget)
        await until(lambda: "checkpoint" in plan.run.step("s5").extra, "não chegou ao plano")
        await until(lambda: budget.budget_waiting, "não pausou no teto de tokens")
        old_tasks = [plan.task, budget.task]
        restart()
        for task in old_tasks:
            await abandon(task)
        return [(plan.run.task_id, "s5"), (budget.run.task_id, "s7")]
    for run_id, step_id in asyncio.run(main()):
        restored = RUNS[run_id]
        failed = restored.failed_step()
        assert restored.run.status == RunStatus.ERROR and failed.id == step_id
        assert restored.attention() == {"kind": "error", "since": failed.ended_at,
                                        "step": step_id}
        assert WAIT_SINCE not in restored.run.step(step_id).extra


# ── linhas só do banco ──
def test_tarefa_so_do_banco_vem_com_attention_nulo(client):
    run_id = make_ctx().run.task_id
    database.update_run_status(run_id, "done")
    RUNS.pop(run_id)

    [row] = [r for r in client.get("/api/runs").json()["runs"] if r["id"] == run_id]
    assert "attention" in row and row["attention"] is None
    detail = client.get(f"/api/runs/{run_id}").json()
    assert "last_event_id" not in detail
    assert "attention" in detail and detail["attention"] is None
    assert client.get("/api/notifications").json()["notifications"] == []


# ── descobertas ──
@pytest.fixture
def clean_discoveries():
    """O registro em memória das descobertas começa e termina vazio (é próprio do módulo)."""
    discoveries.DISCOVERIES.clear()
    yield
    discoveries.DISCOVERIES.clear()


@pytest.mark.usefixtures("clean_discoveries")
def test_descoberta_em_espera_aparece_nas_notificacoes(client):
    """O sino soma tarefas e descobertas, com a mesma forma de item e a mesma ordem."""
    failed = _failed(100.0)                     # espera bem mais antiga que a da descoberta

    created = client.post("/api/discoveries", json={
        "title": "Checkout novo", "description": "ideia vaga",
        "connection_id": default_connection()["id"],
    })
    assert created.status_code == 201, created.text
    discovery_id = created.json()["id"]
    discovery = client.post(f"/api/discoveries/{discovery_id}/start").json()["discovery"]
    assert discovery["status"] == "prd_entrevista" and discovery["wait_since"]

    items = client.get("/api/notifications").json()["notifications"]
    # Da espera mais antiga para a mais nova: a tarefa parada com erro vem antes.
    assert [item["task_id"] for item in items] == [failed.run.task_id, discovery_id]
    assert [item["attention"]["since"] for item in items] == [100.0, discovery["wait_since"]]

    item = items[1]
    # O id da descoberta é UUID: ``task_id`` nunca colide com o de uma tarefa.
    assert item["task_id"] == discovery_id
    assert set(item) == NOTIFICATION_KEYS == set(items[0])
    assert item["attention"] == {"kind": "discovery", "since": discovery["wait_since"],
                                 "step": "prd_entrevista"}
    assert item["phase"] == "descoberta"
    assert item["pr_url"] == "" and item["failed_step"] == ""
    assert item["title"] == "Checkout novo" and item["status"] == "prd_entrevista"
    assert item["connection_name"] == default_connection()["name"]
    assert item["repo_id"] is None and item["repo_url"] == ""

    # Uma descoberta não é uma run: não entra no quadro nem muda o ``awaiting`` do resumo.
    assert discovery_id not in {row["id"] for row in client.get("/api/runs").json()["runs"]}
    assert [ctx.run.task_id for ctx, _ in pending_attention()] == [failed.run.task_id]
    assert client.get("/api/runs/summary").json()["awaiting"] == 1
