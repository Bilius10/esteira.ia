"""Task-06 (Coder): contrato, gravação segura, edições, trechos, retomada da sessão, diff e
acompanhamento ao vivo."""
import asyncio
import subprocess
import time

import pytest

import app.config as app_config
import app.pipeline.agents.base as base
from app import database
from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline import lifecycle
from app.pipeline.agents.prompting import (
    PLAN_EXCERPTS_STALE, GENERATING_ANSWER, ActivityReporter, planner_result,
)
from app.pipeline.engine import CODER_SESSION_KEY
from app.pipeline.agents.stream import Activity
from app.pipeline.engine import PipelineEngine
from app.pipeline.llm import registry
from app.pipeline.steps import step06_coder as s06
from app.processes import git_ops
from tests.conftest import coder_answer, git, make_ctx

TOOLCHAIN = {"name": "python", "test": ["pytest", "-q"], "build": None, "format": None, "lint": None}


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def with_files(*files):
    return {**coder_answer(""), "files": list(files)}


def edit(path, find, replace):
    return {"path": path, "find": find, "replace": replace}


def edits_answer(*edits, files=()):
    """Resposta do Coder só com edições (e, opcionalmente, arquivos completos)."""
    return {"files": list(files), "edits": list(edits), "pr_description": "## Ajuste",
            "toolchain": TOOLCHAIN}


def write(repo, name, content):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)


def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


async def until(condition, message="condição não atingida", timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


def is_coder(system):
    return "você é o **coder**" in system.lower()


def summary_of(logs):
    return [line for line in logs if line.msg.startswith("Resumo:")]


def saved_logs(ctx, step_id="s7"):
    return [log for log in database.get_run_full(ctx.run.task_id)["logs"] if log["step_id"] == step_id]


def messages(ctx, step_id="s7"):
    return [line.msg for line in ctx.run.step(step_id).logs]


def test_coder_output_contract():
    ctx = run(make_ctx())
    out = ctx.run.outputs["coder_output.json"]
    assert ctx.run.step("s7").status == StepStatus.DONE
    assert (out["attempt"], out["test_result"]) == (1, "pass")
    assert out["files_changed"] == ["app/auth.py"] and out["tests_written"] == ["tests/test_auth.py"]


def test_diff_e_o_real():
    diff = run(make_ctx()).run.outputs["_diff"]
    assert "diff --git a/app/auth.py b/app/auth.py" in diff
    assert "+def verify_token(token): pass" in diff


@pytest.mark.parametrize("path", ["../fora.py", "/tmp/fora.py", ".git/hooks/pre-commit"])
def test_caminho_fora_do_repositorio_nao_grava_nada(agents, tmp_path, path):
    agents.sequence("coder", with_files({"path": "app/ok.py", "content": "x"}, {"path": path, "content": "x"}))
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s7"
    assert not (ctx.workspace / "app" / "ok.py").exists()
    assert not (ctx.workspace / ".git" / "hooks" / "pre-commit").exists()


def test_caminho_absoluto_do_workspace_vira_relativo(agents):
    ctx = make_ctx()
    agents.answers["coder"] = lambda prompt: with_files(
        {"path": f"{ctx.workspace}/app/x.py", "content": "x = 1\n"})
    run(ctx)
    assert ctx.run.outputs["coder_output.json"]["files_changed"] == ["app/x.py"]


def test_arquivo_que_encolhe_muito_gera_aviso(agents, github):
    from tests.conftest import pr_info
    github.views = [pr_info(state="CLOSED")]
    long = "".join(f"linha {i}\n" for i in range(100))
    agents.sequence("coder", with_files({"path": "app/g.py", "content": long}),
                    with_files({"path": "app/g.py", "content": "curto\n"}))
    agents.sequence("reviewer", {"complete": False, "gaps": ["x"]}, {"complete": True})
    ctx = run(make_ctx())
    assert any(l.level == LogLevel.WARN and "encolheu de 101 para 2" in l.msg for l in ctx.run.step("s7").logs)


def test_segunda_tentativa_recebe_erros_e_codigo_entregue(agents, monkeypatch):
    import app.processes.docker_ops as docker
    outputs = [(1, "E   AssertionError: esperado 200\n1 failed in 0.1s"), (0, "2 passed in 0.1s")]
    monkeypatch.setattr(docker, "run_in_container",
                        lambda tag, cmd, mount, timeout=0: (outputs.pop(0) if len(outputs) > 1 else outputs[0])
                        if cmd[0] == "pytest" else (0, ""))
    ctx = run(make_ctx())
    first, second = agents.prompts("coder")
    assert "AJUSTE OBRIGATÓRIO" not in first
    # Com os testes falhando, a revisão é pulada: os erros dos testes viram os gaps.
    assert "- E   AssertionError: esperado 200" in second and "1 failed in 0.1s" in second
    assert "### tests/test_auth.py" in second                      # entregue e fora do plano original
    assert agents.names().count("reviewer") == 1
    assert ctx.run.status.value == "done"
    assert "versão 1" not in git(ctx_origin(ctx), "show", f"{ctx.branch_name}:app/auth.py")


def test_ajuste_sem_arquivos_testa_de_novo_o_codigo_entregue(agents, monkeypatch):
    """O gap era do comando de teste: o Coder só corrige o comando e a entrega segue."""
    import app.processes.docker_ops as docker
    seen = []

    def container(tag, cmd, mount, timeout=0):
        if cmd[0] != "pytest":
            return 0, ""
        seen.append(cmd)
        return (4, "pytest: error: unrecognized arguments: --cov") if "--cov" in cmd else (0, "2 passed in 0.1s")

    monkeypatch.setattr(docker, "run_in_container", container)
    first = coder_answer("")
    agents.sequence("coder", {**first, "pr_description": "o PR inteiro", "toolchain": {"test": ["pytest", "-q", "--cov"]}},
                    {"files": [], "pr_description": "nada a mudar", "toolchain": {"test": ["pytest", "-q"]}})
    ctx = run(make_ctx())
    # O escopo (o teste entregue) entra nos dois comandos: o ajuste sem arquivos mantém a
    # lista da entrega anterior.
    assert seen == [["pytest", "-q", "--cov", "tests/test_auth.py"],
                    ["pytest", "-q", "tests/test_auth.py"]]
    assert ctx.run.status == RunStatus.DONE
    assert ctx.run.outputs["coder_output.json"]["pr_description"] == "o PR inteiro"
    assert "verify_token" in git(ctx_origin(ctx), "show", f"{ctx.branch_name}:app/auth.py")


def test_ajuste_sem_arquivos_nao_aprova_sozinho(agents):
    """Responder sem arquivos não pula a revisão: se o gap continua, a tarefa não é entregue."""
    agents.sequence("coder", coder_answer(""), with_files())
    agents.sequence("reviewer", {"complete": False, "gaps": ["falta X"]}, {"complete": False, "gaps": ["falta X"]})
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s9"


def test_primeira_entrega_sem_arquivos_continua_sendo_erro(agents):
    agents.sequence("coder", with_files())
    assert run(make_ctx()).failed_step().id == "s7"


def ctx_origin(ctx):
    from app import config
    return config.WORKSPACES_DIR.parent / "origin.git"


# ── edições (edits) ──
def test_edicao_e_aplicada_no_arquivo(tmp_path):
    write(tmp_path, "app/m.py", "a = 1\nb = 2\n")
    (file,) = s06._parse_delivery(tmp_path, {"edits": [edit("app/m.py", "b = 2", "b = 3")]})
    assert (file.path, file.content, file.edited, file.is_test) == ("app/m.py", "a = 1\nb = 3\n", True, False)
    assert (tmp_path / "app/m.py").read_text() == "a = 1\nb = 2\n"     # nada gravado ainda


def test_varias_edicoes_no_mesmo_arquivo_em_ordem(tmp_path):
    write(tmp_path, "app/m.py", "x = 1\n")
    write(tmp_path, "tests/test_m.py", "def test_x():\n    assert True\n")
    files = s06._parse_delivery(tmp_path, {"edits": [
        edit("app/m.py", "x = 1", "x = 2"),
        edit("tests/test_m.py", "assert True", "assert x == 3"),
        edit("app/m.py", "x = 2", "x = 3\ny = 4"),                  # vê o resultado da anterior
    ]})
    assert [(f.path, f.content, f.is_test) for f in files] == [
        ("app/m.py", "x = 3\ny = 4\n", False),
        ("tests/test_m.py", "def test_x():\n    assert x == 3\n", True),
    ]


@pytest.mark.parametrize("find, reason", [
    ("nao existe", "trecho ausente"),
    ("v = 1", "trecho repetido"),
    ("", "trecho vazio"),
])
def test_trecho_invalido_vira_erro_com_caminho_e_trecho(tmp_path, find, reason):
    write(tmp_path, "app/m.py", "v = 1\nv = 1\n")
    with pytest.raises(ValueError) as err:
        s06._parse_delivery(tmp_path, {"edits": [edit("app/m.py", find, "z")]})
    assert str(err.value) == f"edição em app/m.py: {reason}: {find!r}"


def test_erro_de_edicao_cita_so_o_comeco_do_trecho(tmp_path):
    write(tmp_path, "app/m.py", "a = 1\n")
    find = "x" * 200
    with pytest.raises(ValueError) as err:
        s06._parse_delivery(tmp_path, {"edits": [edit("app/m.py", find, "z")]})
    assert str(err.value) == f"edição em app/m.py: trecho ausente: {'x' * 80!r}"


@pytest.mark.parametrize("name", ["app/nada.py", "app/binario.bin"])
def test_edicao_em_arquivo_inexistente_ou_binario_e_recusada(tmp_path, name):
    write(tmp_path, "app/binario.bin", b"\0\1\2")
    with pytest.raises(ValueError, match="arquivo inexistente ou binário") as err:
        s06._parse_delivery(tmp_path, {"edits": [edit(name, "a", "b")]})
    assert name in str(err.value)


def test_mesmo_arquivo_em_files_e_em_edits_e_recusado(tmp_path):
    write(tmp_path, "app/m.py", "a = 1\n")
    with pytest.raises(ValueError, match="app/m.py aparece em files e em edits"):
        s06._parse_delivery(tmp_path, {"files": [{"path": "app/m.py", "content": "b = 1\n"}],
                                       "edits": [edit("./app/m.py", "a = 1", "a = 2")]})


@pytest.mark.parametrize("data", [
    {"edits": "app/m.py"},
    {"edits": [{"path": "app/m.py", "find": 1, "replace": "x"}]},
    {"edits": [{"path": "app/m.py", "find": "a"}]},
    {"edits": ["app/m.py"]},
    {"files": {"path": "app/m.py", "content": "x"}},
    {"edits": [edit("../fora.py", "a", "b")]},
])
def test_formato_invalido_de_files_ou_edits_e_recusado(tmp_path, data):
    write(tmp_path, "app/m.py", "a = 1\n")
    with pytest.raises(ValueError):
        s06._parse_delivery(tmp_path, data)


def test_arquivo_crlf_continua_crlf_depois_da_edicao(tmp_path):
    repo = git_repo(tmp_path)
    write(repo, "m.txt", b"a\r\nb\r\nc\r\n")
    files = s06._parse_delivery(repo, {"edits": [edit("m.txt", "b\nc", "B\nC")]})
    assert files[0].newline == "\r\n"
    s06._write(repo, files)
    assert (repo / "m.txt").read_bytes() == b"a\r\nB\r\nC\r\n"


def test_arquivo_lf_continua_lf_mesmo_com_trecho_crlf(tmp_path):
    repo = git_repo(tmp_path)
    write(repo, "m.txt", b"a\nb\n")
    files = s06._parse_delivery(repo, {"edits": [edit("m.txt", "a\r\nb", "A\r\nB")]})
    s06._write(repo, files)
    assert files[0].newline == "\n"
    assert (repo / "m.txt").read_bytes() == b"A\nB\n"


def test_edicao_na_pasta_de_servico_e_descartada(tmp_path):
    write(tmp_path, ".esteira/attachments/n.txt", "nota\n")
    service = edit(".esteira/attachments/n.txt", "nota", "outra")
    files = s06._parse_delivery(tmp_path, {"files": [{"path": "app/x.py", "content": "x = 1\n"}],
                                           "edits": [service]})
    assert [f.path for f in files] == ["app/x.py"]
    with pytest.raises(ValueError, match="não trouxe arquivos"):
        s06._parse_delivery(tmp_path, {"edits": [service]})


def test_aviso_de_arquivo_que_encolhe_vale_para_edicao(tmp_path):
    body = "".join(f"linha {i}\n" for i in range(100))
    write(tmp_path, "app/g.py", body)
    (file,) = s06._parse_delivery(tmp_path, {"edits": [edit("app/g.py", body[len("linha 0\n"):], "")]})
    assert file.content == "linha 0\n"
    assert s06._shrunk(tmp_path, file) == (101, 2)


def test_correcao_com_edits_grava_so_o_trecho(agents):
    agents.sequence("coder", coder_answer, edits_answer(
        edit("app/auth.py", "def verify_token(token): pass", "def verify_token(token):\n    return token")))
    agents.sequence("reviewer", {"complete": False, "gaps": ["verify_token não devolve nada"]}, {"complete": True})
    ctx = run(make_ctx())
    msgs = messages(ctx)

    assert ctx.run.status == RunStatus.DONE
    assert 'Editando <span class="file">app/auth.py</span>...' in msgs
    assert "1 arquivo(s) entregue(s)" in msgs
    out = ctx.run.outputs["coder_output.json"]
    assert (out["files_changed"], out["tests_written"]) == (["app/auth.py"], [])
    assert any(m.startswith("Resumo:") and "1 arquivo(s) entregue(s)" in m for m in msgs)
    assert git(ctx_origin(ctx), "show", f"{ctx.branch_name}:app/auth.py") == (
        "# versão 1\ndef verify_token(token):\n    return token")


def test_resposta_com_edicao_invalida_vira_correcao_e_nao_grava_nada(agents):
    bad = edits_answer(edit("app/__init__.py", "nao existe", "x = 1"),
                       files=[{"path": "app/ok.py", "content": "ok = 1\n"}])
    agents.sequence("coder", bad)
    ctx = run(make_ctx())

    assert ctx.failed_step().id == "s7"
    assert not (ctx.workspace / "app" / "ok.py").exists()
    assert (ctx.workspace / "app" / "__init__.py").read_text() == ""
    assert any(m.startswith("Resposta fora do formato")
               and "edição em app/__init__.py: trecho ausente: 'nao existe'" in m for m in messages(ctx))
    assert "Correção de formato" in agents.prompts("coder")[1]


def test_correcao_sem_files_e_sem_edits_e_nada_a_mudar(agents):
    agents.sequence("coder", coder_answer, edits_answer())
    agents.sequence("reviewer", {"complete": False, "gaps": ["confira o comando"]}, {"complete": True})
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert ("O Coder concluiu que o código já está certo — os testes e a revisão rodam de novo "
            "sobre ele") in messages(ctx)


# ── acompanhamento ao vivo ──
def test_coder_registra_atividade_escapada(agents):
    agents.activity["coder"] = lambda workspace: [
        Activity("read", f"{workspace}/app/__init__.py"),
        Activity("search", "<script>x</script>", tool="Grep"),
        Activity("text", "Vou conferir o módulo de auth"),
        Activity("generating"),
        Activity("file", "app/auth.py"),
    ]
    ctx = run(make_ctx())
    step = ctx.run.step("s7")
    text = "\n".join(line.msg for line in step.logs)

    assert ctx.run.status == RunStatus.DONE
    assert 'Lendo <span class="file">app/__init__.py</span>' in text
    assert str(ctx.workspace) not in text
    assert "&lt;script&gt;" in text and "<script>" not in text
    assert "Agente: Vou conferir o módulo de auth" in text
    assert "Leitura concluída — gerando o código (1 leituras, 1 buscas)" in text
    assert 'Gerado: <span class="file">app/auth.py</span>' in text
    (summary,) = summary_of(step.logs)
    assert summary.level == LogLevel.OK
    for part in ("1 leituras (0 repetidas)", "1 buscas", "300 tokens", "2 arquivo(s) entregue(s)"):
        assert part in summary.msg
    assert "agent_live" not in step.extra
    # Os quatro agentes recebem o callback do acompanhamento ao vivo.
    assert agents.activity_calls == ["analyst", "planner", "coder", "reviewer"]


def test_leituras_repetidas_sao_agrupadas(agents):
    agents.activity["coder"] = [Activity("read", f"app/m{i % 40}.py") for i in range(300)]
    ctx = run(make_ctx())
    logs = ctx.run.step("s7").logs
    assert len(logs) < 80
    # Só as linhas de leitura agrupada ('Lendo contexto: planner_context.md' é do próprio Coder).
    grouped = [line for line in logs if line.msg.startswith('Lendo <span class="file">')]
    assert len(grouped) == 8                                       # 40 arquivos, 5 por linha
    (summary,) = summary_of(logs)
    assert "300 leituras (260 repetidas)" in summary.msg


def test_registros_alem_do_teto_vao_para_o_resumo():
    ctx = make_ctx()

    async def main():
        reporter = ActivityReporter(ctx, "s7", idle_warn_s=0, max_lines=3)
        reporter.start()
        for i in range(10):
            reporter.on_activity(Activity("search", f"termo{i}", tool="Grep"))
        reporter.finish("erro")
        reporter.finish("ok", 1)                                   # idempotente
    asyncio.run(main())

    logs = ctx.run.step("s7").logs
    assert sum(line.msg.startswith("Buscando") for line in logs) == 3
    assert sum("Muitas atividades" in line.msg for line in logs) == 1
    (summary,) = summary_of(logs)
    assert summary.level == LogLevel.ERR
    for part in ("10 buscas", "— tokens", "nenhum arquivo entregue", "7 registros agrupados"):
        assert part in summary.msg


def test_estado_ao_vivo_com_throttling(monkeypatch):
    ctx = make_ctx()
    pushes = []
    emit_step = ctx.emit_step

    def spy(step):
        if step.id == "s7" and "agent_live" in step.extra:
            pushes.append(dict(step.extra["agent_live"]))
        emit_step(step)
    monkeypatch.setattr(ctx, "emit_step", spy)
    now = [1000.0]

    async def main():
        reporter = ActivityReporter(ctx, "s7", idle_warn_s=0, clock=lambda: now[0])
        reporter.start()
        for _ in range(100):
            reporter.on_activity(Activity("event"))
        assert len(pushes) <= 2
        before = len(pushes)
        reporter.on_activity(Activity("generating"))
        assert len(pushes) == before + 1 and pushes[-1]["phase"] == "generating"
        assert ctx.run.step("s7").extra["agent_live"]["phase"] == "generating"
        now[0] += 5
        reporter.on_activity(Activity("event"))
        assert len(pushes) == before + 2 and pushes[-1]["last_activity_at"] == 1005.0
        reporter.finish("ok", 1)
    asyncio.run(main())
    assert "agent_live" not in ctx.run.step("s7").extra


def test_estado_ao_vivo_tem_rotulo_por_agente():
    ctx = make_ctx()
    labels = {}

    async def main():
        coder = ActivityReporter(ctx, "s7", idle_warn_s=0)
        coder.start()
        labels["s7"] = ctx.run.step("s7").extra["agent_live"]["generating_label"]
        coder.finish("ok", 1)

        answer = ActivityReporter(ctx, "s2", idle_warn_s=0, generating=GENERATING_ANSWER, show_files=False)
        answer.start()
        labels["s2"] = ctx.run.step("s2").extra["agent_live"]["generating_label"]
        answer.on_activity(Activity("generating"))
        answer.on_activity(Activity("file", "app/x.py"))
        answer.finish("ok", result=planner_result(3))

        failed = ActivityReporter(ctx, "s4", idle_warn_s=0, generating=GENERATING_ANSWER, show_files=False)
        failed.start()
        failed.finish("erro")
    asyncio.run(main())

    assert labels == {"s7": "gerando o código", "s2": "gerando a resposta"}
    msgs = [line.msg for line in ctx.run.step("s2").logs]
    assert "Leitura concluída — gerando a resposta (0 leituras, 0 buscas)" in msgs
    assert not any(m.startswith("Gerado:") for m in msgs)
    (summary,) = summary_of(ctx.run.step("s2").logs)
    assert summary.level == LogLevel.OK and "3 passo(s)" in summary.msg
    assert "arquivo(s) entregue(s)" not in summary.msg and "nenhum arquivo entregue" not in summary.msg
    (failed_summary,) = summary_of(ctx.run.step("s4").logs)
    assert failed_summary.level == LogLevel.ERR and "sem resultado" in failed_summary.msg
    assert "nenhum arquivo entregue" not in failed_summary.msg


def test_atividade_depois_do_aviso_retoma():
    ctx = make_ctx()
    now = [0.0]

    async def main():
        reporter = ActivityReporter(ctx, "s7", idle_warn_s=10, clock=lambda: now[0])
        reporter.start()
        now[0] = 11
        reporter._check_idle()
        reporter._check_idle()
        assert reporter.idle and ctx.run.step("s7").extra["agent_live"]["idle"] is True
        reporter.on_activity(Activity("event"))
        assert not reporter.idle and ctx.run.step("s7").extra["agent_live"]["idle"] is False
        reporter.finish("ok", 1)
    asyncio.run(main())
    msgs = [line.msg for line in ctx.run.step("s7").logs]
    assert sum("Sem atividade do agente há 11s" in m for m in msgs) == 1
    assert "Atividade retomada" in msgs


def test_aviso_de_inatividade_so_informa(monkeypatch):
    monkeypatch.setattr(app_config.settings, "agent_idle_warn_s", 0.05)
    original = base.run_agent_async
    state = {}

    async def coder_parado(*args, **kwargs):
        if is_coder(args[1]):
            await state["release"].wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(base, "run_agent_async", coder_parado)

    async def main():
        state["release"] = asyncio.Event()
        ctx = make_ctx()
        step = ctx.run.step("s7")
        lifecycle.start(ctx)
        await until(lambda: any("Sem atividade" in line.msg for line in step.logs), "sem aviso")
        assert step.status == StepStatus.RUNNING
        assert step.extra["agent_live"]["idle"] is True
        await asyncio.sleep(0.7)                                   # outra volta do vigia
        warns = [line for line in step.logs if "Sem atividade" in line.msg]
        assert len(warns) == 1 and warns[0].level == LogLevel.WARN
        assert "a execução continua" in warns[0].msg
        assert step.status == StepStatus.RUNNING and not ctx.task.done()
        state["release"].set()
        await ctx.task
        assert ctx.run.status == RunStatus.DONE
        assert "agent_live" not in step.extra
    asyncio.run(main())


def test_interromper_preserva_logs_e_resumo(monkeypatch):
    original = base.run_agent_async
    state = {}

    async def coder_lento(*args, **kwargs):
        if is_coder(args[1]):
            on_activity = kwargs["on_activity"]
            on_activity(Activity("read", "app/__init__.py"))
            on_activity(Activity("search", "verify_token", tool="Grep"))
            await state["never"].wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(base, "run_agent_async", coder_lento)

    async def main():
        state["never"] = asyncio.Event()
        ctx = make_ctx()
        step = ctx.run.step("s7")
        lifecycle.start(ctx)
        await until(lambda: any(line.msg.startswith("Buscando") for line in step.logs))
        assert ctx.request_stop()
        await ctx.task
        return ctx
    ctx = asyncio.run(main())

    step = ctx.run.step("s7")
    assert ctx.failed_step().id == "s7"
    for msgs in ([line.msg for line in step.logs], [log["msg"] for log in saved_logs(ctx)]):
        assert 'Lendo <span class="file">app/__init__.py</span>' in msgs
        assert any(m.startswith("Buscando (Grep)") for m in msgs)
        assert any(m.startswith("Resumo:") and "nenhum arquivo entregue" in m for m in msgs)
    (summary,) = summary_of(step.logs)
    assert summary.level == LogLevel.WARN
    assert any(log["msg"].startswith("Resumo:") and log["level"] == "WARN" for log in saved_logs(ctx))
    assert "agent_live" not in step.extra


def test_relancamento_pelo_reviewer_mantem_logs(agents):
    agents.sequence("reviewer", {"complete": False, "gaps": ["falta validar expiração"]}, {"complete": True})
    ctx = run(make_ctx())
    msgs = [line.msg for line in ctx.run.step("s7").logs]

    assert ctx.run.status == RunStatus.DONE
    assert sum(m.startswith("Agente iniciado") for m in msgs) == 2
    assert sum(m.startswith("Resumo:") for m in msgs) == 2
    assert "──── Nova execução do Coder (#2, tentativa 2) ────" in msgs
    assert msgs.index("──── Nova execução do Coder (#2, tentativa 2) ────") > msgs.index(
        next(m for m in msgs if m.startswith("Resumo:")))
    assert [log["msg"] for log in saved_logs(ctx)] == msgs
    assert ctx.run.step("s7").extra.get("executions") == 2


def test_resumo_e_a_ultima_linha_de_cada_execucao_do_coder(agents):
    agents.sequence("reviewer", {"complete": False, "gaps": ["falta validar expiração"]}, {"complete": True})
    ctx = run(make_ctx())
    msgs = [line.msg for line in ctx.run.step("s7").logs]
    separator = msgs.index("──── Nova execução do Coder (#2, tentativa 2) ────")
    # As conclusões (arquivos entregues, contexto salvo) vêm antes do resumo.
    assert msgs[separator - 1].startswith("Resumo:")
    assert msgs[-1].startswith("Resumo:")
    first_summary = msgs.index(msgs[separator - 1])
    assert msgs.index("2 arquivo(s) entregue(s)") < first_summary
    assert msgs.index('Contexto salvo: <span class="file">coder_context.md</span>') < first_summary


# ── retomada da sessão do Coder ──
def _coder_ctx(tmp_path, *, source="review", attempt=2, saved=None, supports=True,
               monkeypatch=None):
    """Run com um delta de correção e, quando pedido, uma sessão guardada."""
    ctx = make_ctx()
    ctx.workspace = tmp_path
    ctx.set_output("delta_task.json",
                   {"attempt": attempt, "gaps": ["faltou o teste"], "source": source})
    if saved is not None:
        ctx.set_output(CODER_SESSION_KEY, saved)
    if monkeypatch is not None:
        class _P:
            kind = "claude_cli"
            supports_resume = supports

            async def run(self, request, on_activity=None):
                raise AssertionError("não deveria chamar")
        monkeypatch.setitem(registry._PROVIDERS, "claude_cli", _P())
    return ctx


def test_correcao_com_sessao_da_tentativa_anterior_retoma(monkeypatch, tmp_path):
    ctx = _coder_ctx(tmp_path, saved={"id": "s1", "saved_at": time.time(), "attempt": 1},
                     monkeypatch=monkeypatch)
    pedido = s06._resume_request(ctx)
    assert pedido is not None and pedido.session_id == "s1"
    # O texto leva só os gaps e a saída dos testes, nunca o plano ou a árvore.
    assert "faltou o teste" in pedido.prompt
    assert "planner_context" not in pedido.prompt and "Estrutura real" not in pedido.prompt


def test_sem_sessao_guardada_segue_em_sessao_nova(monkeypatch, tmp_path):
    ctx = _coder_ctx(tmp_path, monkeypatch=monkeypatch)
    assert s06._resume_request(ctx) is None
    assert any("Sem sessão anterior do Coder" in msg for msg in messages(ctx))


def test_sessao_de_outra_tentativa_segue_em_sessao_nova(monkeypatch, tmp_path):
    ctx = _coder_ctx(tmp_path, attempt=3,
                     saved={"id": "s1", "saved_at": time.time(), "attempt": 1},
                     monkeypatch=monkeypatch)
    assert s06._resume_request(ctx) is None
    assert any("Sem sessão anterior do Coder" in msg for msg in messages(ctx))


def test_sessao_velha_segue_em_sessao_nova(monkeypatch, tmp_path):
    antiga = time.time() - s06.SESSION_MAX_AGE_S - 1
    ctx = _coder_ctx(tmp_path, saved={"id": "s1", "saved_at": antiga, "attempt": 1},
                     monkeypatch=monkeypatch)
    assert s06._resume_request(ctx) is None
    assert any("passou de 55 minutos" in msg for msg in messages(ctx))


@pytest.mark.parametrize("source", ["pr_review", "escalation"])
def test_ajuste_de_pr_e_escalonamento_nao_retomam(monkeypatch, tmp_path, source):
    ctx = _coder_ctx(tmp_path, source=source,
                     saved={"id": "s1", "saved_at": time.time(), "attempt": 1},
                     monkeypatch=monkeypatch)
    assert s06._resume_request(ctx) is None


def test_provedor_sem_retomada_nao_retoma(monkeypatch, tmp_path):
    ctx = _coder_ctx(tmp_path, supports=False,
                     saved={"id": "s1", "saved_at": time.time(), "attempt": 1},
                     monkeypatch=monkeypatch)
    assert s06._resume_request(ctx) is None


def test_primeira_tentativa_nao_retoma(monkeypatch, tmp_path):
    ctx = make_ctx()
    ctx.workspace = tmp_path
    assert s06._resume_request(ctx) is None


def test_a_sessao_e_guardada_com_id_hora_e_tentativa(tmp_path):
    ctx = _coder_ctx(tmp_path)
    s06._save_session(ctx, "s9")
    guardada = ctx.run.outputs[CODER_SESSION_KEY]
    assert guardada["id"] == "s9" and guardada["attempt"] == 2
    assert time.time() - guardada["saved_at"] < 5


def test_volta_para_a_sessao_nova_nao_muda_a_tentativa(monkeypatch, tmp_path):
    ctx = _coder_ctx(tmp_path, monkeypatch=monkeypatch)
    s06._resume_request(ctx)
    assert ctx.attempt == 2


# ── trechos indicados pelo Planner no prompt do Coder ──
def _plan_with_excerpt(path, start, end, why="o laço principal"):
    return {"steps": [{"order": 1, "action": "ajustar", "file": path}],
            "excerpts": [{"file": path, "start": start, "end": end, "why": why}]}


def test_arquivo_grande_com_trecho_entra_so_pelo_trecho(tmp_path):
    grande = "\n".join(f"linha {i}" for i in range(1, 801)) + "\n"
    write(tmp_path, "app/grande.py", grande)
    assert len(grande) > s06.WHOLE_FILE_MAX_CHARS
    ctx = make_ctx()
    ctx.workspace = tmp_path
    section, warnings = s06._files_section(ctx, _plan_with_excerpt("app/grande.py", 3, 5))
    assert warnings == []
    assert "Trechos indicados pelo Planner" in section
    assert "linha 3\nlinha 4\nlinha 5" in section
    assert "linha 800" not in section                       # o arquivo inteiro ficou de fora


def test_arquivo_pequeno_continua_inteiro(tmp_path):
    write(tmp_path, "app/p.py", "a = 1\nb = 2\nc = 3\n")
    ctx = make_ctx()
    ctx.workspace = tmp_path
    section, _ = s06._files_section(ctx, _plan_with_excerpt("app/p.py", 2, 2))
    assert "Conteúdo atual dos arquivos a modificar" in section
    assert "Trechos indicados pelo Planner" not in section
    assert "c = 3" in section


def test_depois_de_gravar_vale_o_conteudo_atual_inteiro(tmp_path):
    grande = "\n".join(f"linha {i}" for i in range(1, 801)) + "\n"
    write(tmp_path, "app/grande.py", grande)
    ctx = make_ctx()
    ctx.workspace = tmp_path
    ctx.set_output(PLAN_EXCERPTS_STALE, True)
    section, _ = s06._files_section(ctx, _plan_with_excerpt("app/grande.py", 3, 5))
    assert "Trechos indicados pelo Planner" not in section
    assert "Conteúdo atual dos arquivos a modificar" in section


def test_trecho_invalido_no_plano_vira_aviso(tmp_path):
    write(tmp_path, "app/p.py", "a = 1\n")
    ctx = make_ctx()
    ctx.workspace = tmp_path
    plan = {"steps": [], "excerpts": [{"file": "app/p.py", "start": 10, "end": 20}]}
    section, warnings = s06._files_section(ctx, plan)
    assert section == "" and any("Trecho descartado" in w for w in warnings)


def test_read_lines_recusa_caminho_de_fora_e_linhas_invalidas(tmp_path):
    write(tmp_path, "app/p.py", "a\nb\nc\n")
    assert git_ops.read_lines(tmp_path, "app/p.py", 2, 3) == ["b", "c"]
    assert git_ops.read_lines(tmp_path, "../fora.py", 1, 1) is None
    assert git_ops.read_lines(tmp_path, "app/p.py", 0, 2) is None
    assert git_ops.read_lines(tmp_path, "app/p.py", 3, 2) is None
    assert git_ops.read_lines(tmp_path, "app/p.py", 1, 9) is None
