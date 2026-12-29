"""Task-08 (Reviewer): completude, retry, escalada, revisão pulada, prompt e falha do agente."""
import asyncio

import pytest

import app.pipeline.agents.base as base
import app.processes.docker_ops as docker_ops
from app import database
from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.agents.stream import Activity
from app.pipeline.engine import PipelineEngine
from tests.conftest import TEST_OUTPUT, coder_answer, make_ctx

GAP = {"complete": False, "gaps": ["falta validar o iat"]}
OK = {"complete": True, "gaps": []}
OLD_EXTRAS = {"escalation", "retry_banner", "retry_badge"}
SKIPPED = "Revisão pulada: os testes não passaram ({}) — os erros dos testes seguem como gaps para o Coder"


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def retry(ctx):
    async def main():
        step = lifecycle.retry(ctx)
        await ctx.task
        return step
    return asyncio.run(main())


async def until(condition, message="condição não atingida", timeout=10.0):
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


def saved_logs(ctx, step_id="s9"):
    return [log for log in database.get_run_full(ctx.run.task_id)["logs"] if log["step_id"] == step_id]


def first(msgs, prefix):
    return next(i for i, m in enumerate(msgs) if m.startswith(prefix))


def messages(ctx, step_id="s9"):
    return [line.msg for line in ctx.run.step(step_id).logs]


def pytest_returns(monkeypatch, code, output):
    monkeypatch.setattr(docker_ops, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (code, output) if cmd[0] == "pytest" else (0, ""))


def test_reviewer_complete_happy_path(agents):
    ctx = run(make_ctx())
    rev = ctx.run.outputs["review_output.json"]
    assert ctx.run.step("s9").status == StepStatus.DONE
    assert rev["complete"] is True and rev["verified_files"]
    assert agents.names().count("reviewer") == 1                  # testes passando: sempre revisa


def test_reviewer_retry_then_complete(agents):
    agents.sequence("reviewer", GAP, OK)
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert ctx.run.outputs["coder_output.json"]["attempt"] == 2
    assert GAP["gaps"][0] in agents.prompts("coder")[1]


def test_retry_depois_da_escalada_volta_ao_coder_com_os_gaps(agents):
    agents.sequence("reviewer", GAP)
    ctx = run(make_ctx(retry_max=2))
    assert ctx.run.status == RunStatus.ERROR and agents.names().count("coder") == 2
    assert ctx.run.step("s9").extra["escalation"]["gaps"] == GAP["gaps"]

    agents.sequence("reviewer", GAP, OK)                      # nova série de tentativas
    retry(ctx)
    assert ctx.run.status == RunStatus.DONE
    assert agents.names().count("coder") == 4
    assert GAP["gaps"][0] in agents.prompts("coder")[2]
    # A escalada antiga não fica na etapa, mas os logs da série anterior continuam.
    step = ctx.run.step("s9")
    assert "escalation" not in step.extra
    msgs = [line.msg for line in step.logs]
    assert any("Máximo de tentativas atingido" in m for m in msgs)
    assert sum(m.startswith("Agente iniciado") for m in msgs) == 4
    assert step.extra.get("executions") == 4


@pytest.mark.parametrize("answer", [RuntimeError("CLI caiu"), "tudo certo!", {"gaps": []},
                                    {"complete": False, "gaps": []}])
def test_sem_revisao_nao_ha_aprovacao(agents, github, answer):
    agents.sequence("reviewer", answer)
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s9"
    assert not OLD_EXTRAS & set(ctx.run.step("s9").extra)
    assert github.created == []

    agents.sequence("reviewer", OK)
    assert retry(ctx) == "s9"                                 # refaz só a revisão
    assert ctx.run.status == RunStatus.DONE and agents.names().count("coder") == 1
    msgs = [line.msg for line in ctx.run.step("s9").logs]
    assert any(m.startswith("Falha no Reviewer") for m in msgs)
    assert "──── Nova execução do Reviewer (#2, tentativa 1) ────" in msgs


def test_testes_vermelhos_viram_gap_mesmo_se_o_reviewer_aprovar(agents, monkeypatch):
    pytest_returns(monkeypatch, 1, "E   AssertionError: 401 != 200\n1 failed in 0.1s")
    ctx = run(make_ctx(retry_max=1))
    assert "401 != 200" in ctx.run.step("s9").extra["escalation"]["gaps"][0]


def test_erro_de_compilacao_usa_todas_as_tentativas(agents, monkeypatch):
    pytest_returns(monkeypatch, 2, "SyntaxError: invalid syntax")
    run(make_ctx(retry_max=3))
    assert agents.names().count("coder") == 3


def test_comando_de_teste_inexistente_escala_na_segunda(agents, monkeypatch):
    pytest_returns(monkeypatch, 127, "exec: pytest: executable file not found in $PATH")
    ctx = run(make_ctx(retry_max=5))
    assert agents.names().count("coder") == 2
    assert ctx.run.step("s9").extra["escalation"]
    assert "reviewer" not in agents.names()


# ── revisão pulada com os testes falhando ──
def test_testes_falhando_pulam_o_reviewer_e_viram_gaps(agents, monkeypatch):
    pytest_returns(monkeypatch, 1, "E   AssertionError: 401 != 200\n1 failed in 0.1s")
    ctx = run(make_ctx(retry_max=2))
    msgs = messages(ctx)

    assert "reviewer" not in agents.names() and agents.names().count("coder") == 2
    assert msgs.count(SKIPPED.format("fail")) == 2
    assert "Gap detectado: E   AssertionError: 401 != 200" in msgs
    assert not any(m.startswith(("Agente iniciado", "Resumo:", "Comparando requisitos")) for m in msgs)
    assert "401 != 200" in agents.prompts("coder")[1]                # o delta levou o erro ao Coder
    assert ctx.run.step("s9").extra["escalation"]["gaps"] == ["E   AssertionError: 401 != 200"]
    assert any("Máximo de tentativas atingido" in m for m in msgs)


def test_build_quebrado_sem_detalhes_vira_gap_generico(agents, monkeypatch):
    agents.answers["coder"] = lambda prompt: {
        **coder_answer(prompt),
        "toolchain": {"name": "python", "build": ["make"], "test": ["pytest", "-q"]}}
    monkeypatch.setattr(docker_ops, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (1, "") if cmd[0] == "make" else (0, TEST_OUTPUT))
    ctx = run(make_ctx(retry_max=1))

    assert ctx.run.outputs["test_result.json"]["status"] == "build_error"
    assert "reviewer" not in agents.names()
    assert SKIPPED.format("build_error") in messages(ctx)
    assert ctx.run.step("s9").extra["escalation"]["gaps"] == ["Os testes não passaram"]


def test_revisao_pulada_leva_ao_coder_e_depois_revisa(agents, monkeypatch):
    outputs = [(1, "E   AssertionError: esperado 200\n1 failed in 0.1s"), (0, TEST_OUTPUT)]
    monkeypatch.setattr(docker_ops, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (outputs.pop(0) if len(outputs) > 1 else outputs[0])
                        if cmd[0] == "pytest" else (0, ""))
    ctx = run(make_ctx())

    assert ctx.run.status == RunStatus.DONE
    assert agents.names().count("coder") == 2 and agents.names().count("reviewer") == 1
    assert ctx.delta["gaps"] == ["E   AssertionError: esperado 200"]
    msgs = messages(ctx)
    assert msgs.index(SKIPPED.format("fail")) < first(msgs, "Agente iniciado")


# ── prompt do Reviewer ──
def test_prompt_traz_so_o_necessario(agents):
    run(make_ctx())
    (prompt,) = agents.prompts("reviewer")

    assert "**Título:** Adicionar auth JWT" in prompt
    assert "**Descrição:** Token RS256, expira em 24h. Criar testes." in prompt
    assert "**Escopo:** Implementação de autenticação JWT" in prompt
    assert "- Token expira em 24h" in prompt and "- Usar RS256" in prompt
    assert "1. Implementar autenticação → app/auth.py" in prompt
    assert "2. Criar testes → tests/test_auth.py" in prompt
    assert '"status": "pass"' in prompt and '"tests_run": 2' in prompt and '"coverage": 85.0' in prompt
    assert "raw_output" not in prompt and "passed in 0.12s" not in prompt
    assert "Estrutura real do repositório" not in prompt
    assert "impacted_files" not in prompt and "analyst_output.json:\n```json" not in prompt
    assert "diff --git a/app/auth.py b/app/auth.py" in prompt
    assert "+def verify_token(token): pass" in prompt


def test_prompt_traz_o_diff_da_entrega_inteira_depois_de_duas_tentativas(agents):
    agents.sequence("reviewer", GAP, OK)
    ctx = run(make_ctx())
    second = agents.prompts("reviewer")[1]

    assert ctx.run.status == RunStatus.DONE
    assert "diff --git a/app/auth.py b/app/auth.py" in second and "+# versão 2" in second
    # O arquivo de teste veio da primeira tentativa (commit wip) e continua no diff.
    assert "diff --git a/tests/test_auth.py b/tests/test_auth.py" in second
    assert "versão 1" not in second                                    # o diff é contra a base


def test_contexto_do_reviewer_cita_o_diff(agents):
    ctx = run(make_ctx())
    line = next(m for m in messages(ctx) if m.startswith("Lendo contexto:"))
    assert "diff da entrega" in line and "coder_output.json" not in line


# ── acompanhamento ao vivo ──
def test_reviewer_registra_atividade_e_resumo(agents):
    agents.activity["reviewer"] = lambda ws: [
        Activity("read", f"{ws}/app/auth.py"),
        Activity("search", "verify_token", tool="Grep"),
        Activity("generating"),
    ]
    ctx = run(make_ctx())
    step = ctx.run.step("s9")
    msgs = [line.msg for line in step.logs]

    assert ctx.run.status == RunStatus.DONE
    assert "Leitura concluída — gerando a resposta (1 leituras, 1 buscas)" in msgs
    assert sum(m.startswith("Resumo:") for m in msgs) == 1
    assert msgs[-1].startswith("Resumo:") and step.logs[-1].level == LogLevel.OK
    assert "2 requisito(s) atendido(s) · 0 pendente(s)" in msgs[-1]
    summary = len(msgs) - 1
    assert msgs.index("✓ Token expira em 24h") < summary
    assert msgs.index("✓ Usar RS256") < summary
    assert first(msgs, "Comparando requisitos") < first(msgs, "Agente iniciado") < msgs.index("✓ Usar RS256")
    assert "agent_live" not in step.extra


def test_gaps_sao_escapados_e_entram_no_resumo(agents):
    agents.sequence("reviewer", {"complete": False, "gaps": ["<script>x</script>"]}, OK)
    ctx = run(make_ctx())
    msgs = [line.msg for line in ctx.run.step("s9").logs]
    text = "\n".join(msgs)

    assert "Gap detectado: &lt;script&gt;x&lt;/script&gt;" in msgs
    assert "<script>" not in text
    assert any(m.startswith("Resumo:") and "1 requisito(s) pendente(s)" in m for m in msgs)


def test_rodadas_do_reviewer_mantem_logs(agents):
    agents.sequence("reviewer", GAP, OK)
    ctx = run(make_ctx())
    step = ctx.run.step("s9")
    msgs = [line.msg for line in step.logs]
    separator = "──── Nova execução do Reviewer (#2, tentativa 2) ────"

    assert ctx.run.status == RunStatus.DONE
    assert sum(m.startswith("Agente iniciado") for m in msgs) == 2
    assert sum(m.startswith("Resumo:") for m in msgs) == 2
    assert "Gap detectado: falta validar o iat" in msgs
    assert separator in msgs and msgs.index(separator) > first(msgs, "Resumo:")
    assert [log["msg"] for log in saved_logs(ctx)] == msgs
    assert not OLD_EXTRAS & set(step.extra)
    assert step.extra.get("executions") == 2


def test_interromper_reviewer_preserva_logs(monkeypatch):
    original = base.run_agent_async
    state = {}

    async def reviewer_lento(*args, **kwargs):
        if "você é o **reviewer**" in args[1].lower():
            on_activity = kwargs["on_activity"]
            on_activity(Activity("read", "app/auth.py"))
            on_activity(Activity("search", "verify_token", tool="Grep"))
            await state["never"].wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(base, "run_agent_async", reviewer_lento)

    async def main():
        state["never"] = asyncio.Event()
        ctx = make_ctx()
        step = ctx.run.step("s9")
        lifecycle.start(ctx)
        await until(lambda: any(line.msg.startswith("Buscando") for line in step.logs))
        assert ctx.request_stop()
        await ctx.task
        return ctx
    ctx = asyncio.run(main())

    step = ctx.run.step("s9")
    assert ctx.failed_step().id == "s9"
    for msgs in ([line.msg for line in step.logs], [log["msg"] for log in saved_logs(ctx)]):
        assert any(m.startswith("Buscando (Grep)") for m in msgs)
        assert any(m.startswith("Resumo:") for m in msgs)
    (summary,) = [line for line in step.logs if line.msg.startswith("Resumo:")]
    assert summary.level == LogLevel.WARN
    assert any(log["msg"].startswith("Resumo:") and log["level"] == "WARN" for log in saved_logs(ctx))
    assert "agent_live" not in step.extra
