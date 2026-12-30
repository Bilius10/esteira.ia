"""Task-08 · Etapa ⑨ Analisar completude (Agent 4: Reviewer).

Sessão isolada: recebe a tarefa original (com os pedidos do PR e os anexos), o escopo e as
restrições do Analyst, os passos do plano, o status e as contagens dos testes e o diff da
entrega inteira contra a base (``git_ops.delivery_diff``: tentativas anteriores, rodadas de PR
e o que ainda não foi commitado), com a lista dos arquivos que não couberam. Decide:
* **Completo** → ``review_output.json`` e segue.
* **Com gaps** (e tentativas < máx) → ``delta_task.json`` e relança o Coder (GOTO s7).
* **Última tentativa** → escala para o usuário (a run para; retomar dá nova série ao Coder).

Revisão pulada: com os testes em ``fail`` ou ``build_error`` a entrega nunca seria aprovada,
então o Reviewer não é chamado. Os erros dos testes viram os gaps e seguem pelas mesmas
decisões (``env_error``, ``retry_max`` e escalonamento), em ``_decide``.

Se o Reviewer não responder, a etapa para com erro: uma entrega nunca é aprovada sem revisão.

Enquanto o agente trabalha, ``ActivityReporter`` mostra ao vivo o que ele lê e busca. Os
logs de cada rodada ficam, separados por "Nova execução do Reviewer".
"""
from __future__ import annotations

import json
from typing import Optional

from app.models import DeltaTask, LogLevel, ReviewOutput, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.agents.base import cognitive_base_path
from app.pipeline.agents.prompting import (
    GENERATING_ANSWER, ActivityReporter, _fence, attachments_section, call_agent,
    cognitive_base_section, context_line, esc, mark_execution, reviewer_result,
)
from app.pipeline.engine import CONTINUE, GOTO_PREFIX, STOP, RunContext, register
from app.processes import attachments, git_ops
from app.processes.runner import offload

AGENT = "reviewer"

# Diff da entrega no prompt: linhas de contexto, limite total e limite por arquivo (caracteres).
REVIEW_DIFF_CONTEXT = 5
REVIEW_DIFF_MAX_CHARS = 60000
REVIEW_DIFF_FILE_MAX_CHARS = 20000

# Status dos testes com que a entrega nunca seria aprovada: a revisão é pulada.
_FAILED_STATUSES = ("fail", "build_error")
# Campos de test_result.json que o Reviewer recebe (sem raw_output nem errors).
_TEST_FIELDS = ("status", "build_ok", "tests_run", "tests_passed", "tests_failed",
                "coverage", "tests_selected")


def _requirements(analyst: dict, ti_desc: str) -> list[str]:
    reqs = [c for c in analyst.get("constraints", []) if c and "nenhuma" not in c.lower()]
    if not reqs:
        reqs = [s.strip() for s in ti_desc.split(".") if s.strip()][:4]
    return reqs or ["Implementação conforme a descrição"]


# ──────────────────────────── prompt ────────────────────────────
def _analyst_section(ctx: RunContext) -> str:
    """Só o escopo e as restrições da análise."""
    analyst = ctx.run.outputs.get("analyst_output.json") or {}
    constraints = [str(c) for c in (analyst.get("constraints") or []) if c]
    items = "\n".join(f"- {c}" for c in constraints) or "- —"
    return ("\n\n## Escopo e restrições (origem: analyst_output.json)\n"
            f"**Escopo:** {analyst.get('scope') or '—'}\n**Restrições:**\n{items}")


def _plan_section(ctx: RunContext) -> str:
    """Só os passos do plano: ordem, ação e arquivo."""
    plan = ctx.run.outputs.get("plan_output.json") or {}
    lines: list[str] = []
    for index, step in enumerate(plan.get("steps") or [], 1):
        if not isinstance(step, dict):
            continue
        line = f"{step.get('order') or index}. {step.get('action') or ''}".rstrip()
        if step.get("file"):
            line += f" → {step['file']}"
        lines.append(line)
    if not lines:
        return ""
    return "\n\n## Passos do plano aprovado (origem: plan_output.json)\n" + "\n".join(lines)


def _tests_section(test_result: dict) -> str:
    """Status, contagens e o escopo da rodada (sem a saída bruta)."""
    data = {key: test_result.get(key) for key in _TEST_FIELDS}
    scope = ("Rodaram só os testes das classes alteradas, listados em tests_selected: "
             "julgue a cobertura e as falhas apenas sobre eles."
             if test_result.get("tests_selected") else
             "Rodou a suíte inteira do projeto.")
    return ("\n\n## Resultado dos testes (origem: test_result.json)\n" + scope + "\n```json\n"
            + json.dumps(data, ensure_ascii=False) + "\n```")


def _diff_section(ctx: RunContext) -> str:
    """Diff da entrega inteira contra a base, cercado, e a lista do que não coube."""
    if not ctx.workspace:
        return ""
    diff, omitted = git_ops.delivery_diff(
        ctx.workspace, ctx.task_input.base_branch,
        context_lines=REVIEW_DIFF_CONTEXT,
        max_total_chars=REVIEW_DIFF_MAX_CHARS,
        max_file_chars=REVIEW_DIFF_FILE_MAX_CHARS,
        exclude_prefixes=(attachments.SERVICE_DIR + "/",),
    )
    if not diff and not omitted:
        return ""
    section = ("\n\n## Diff da entrega (contra a base)\n"
               "Todas as alterações da branch desde que ela saiu da base, com as tentativas "
               "anteriores e as rodadas de PR. Abra o arquivo completo com a ferramenta de "
               "leitura quando o diff não bastar.\n")
    if diff:
        fence = _fence(diff)
        section += f"\n{fence}diff\n{diff.rstrip(chr(10))}\n{fence}\n"
    if omitted:
        section += ("\n### Não incluídos pelo limite — abra com Read\n"
                    + "\n".join(f"- {path}" for path in omitted))
    return section


def _prompt(ctx: RunContext) -> str:
    ti = ctx.task_input
    test_result = ctx.run.outputs.get("test_result.json") or {}
    return (
        "## Tarefa original (fonte primária — valide contra isto)\n"
        f"**Título:** {ti.title}\n**Descrição:** {ti.description}\n"
        + pr_feedback.request_section(ctx)
        + attachments_section(ctx)
        + _analyst_section(ctx)
        + _plan_section(ctx)
        + _tests_section(test_result)
        + _diff_section(ctx)
        + cognitive_base_section(ctx)
        + "\nAvalie a completude confrontando com a TAREFA ORIGINAL"
        + (" somada aos ajustes solicitados no PR. O que foi pedido no PR é decisão do "
           "usuário e NÃO é gap, mesmo que contrarie a descrição original"
           if pr_feedback.rounds(ctx) else "")
        + ", não apenas com o analyst_output."
    )


# ──────────────────────────── revisão ────────────────────────────
def _gaps(data: dict, test_result: dict) -> list[str]:
    """Gaps da resposta do Reviewer; lista vazia = completa. Lança se a resposta não é uma
    revisão de verdade (o modelo corrige)."""
    if not isinstance(data.get("complete"), bool):
        raise RuntimeError("a resposta não disse se a entrega está completa")
    tests_pass = test_result.get("status") == "pass"
    if data["complete"] and tests_pass:
        return []
    gaps = data.get("gaps") or []
    gaps = [str(g) for g in (gaps if isinstance(gaps, list) else [gaps])]
    if not gaps and not tests_pass:
        gaps = test_result.get("errors") or ["Os testes não passaram"]
    if not gaps:
        raise RuntimeError("a entrega foi reprovada sem dizer o que falta")
    return gaps


def _test_gaps(test_result: dict) -> list[str]:
    """Gaps de uma entrega com os testes falhando: os erros dos testes."""
    errors = [str(e) for e in (test_result.get("errors") or []) if str(e).strip()]
    return errors or ["Os testes não passaram"]


async def _review(ctx: RunContext, test_result: dict, activity: ActivityReporter) -> list[str]:
    """Gaps da entrega; lista vazia = completa. Lança se não houve uma revisão de verdade."""
    data = await call_agent(ctx, "s9", AGENT, await offload(_prompt, ctx), activity=activity,
                            validate=lambda d: _gaps(d, test_result))
    return _gaps(data, test_result)


def _escalate(ctx: RunContext, gaps: list[str], reason: str) -> str:
    ctx.log("s9", LogLevel.ERR, f"{reason} — escalando para o usuário. "
                                "Tentar de novo devolve estes gaps ao Coder.")
    ctx.set_extra("s9", {"escalation": {"gaps": gaps}})
    ctx.set_status("s9", StepStatus.ERROR)
    return STOP


def _decide(ctx: RunContext, gaps: list[str], attempt: int, retry_max: int,
            test_result: dict, coder: dict) -> str:
    """Decisões da esteira depois da revisão (ou da revisão pulada).

    Sem gaps: ``review_output.json`` e segue. Com gaps: escala no ``env_error`` a partir da
    segunda tentativa ou ao atingir ``retry_max``; senão grava ``delta_task.json`` e volta ao
    Coder (GOTO s7).
    """
    if not gaps:
        review = ReviewOutput(
            task_id=ctx.run.task_id, complete=True, attempt=attempt, gaps=[],
            pr_description=coder.get("pr_description", ""),
            verified_files=coder.get("files_changed", []) + coder.get("tests_written", []),
            cognitive_base=cognitive_base_path(AGENT), task_ref=ctx.run.task_id,
        )
        ctx.save_output("review_output.json", json.loads(review.model_dump_json()))
        ctx.set_status("s9", StepStatus.DONE)
        return CONTINUE

    if attempt > 1 and test_result.get("env_error"):
        return _escalate(ctx, gaps, "O comando de teste não pôde ser executado em 2 tentativas")
    if attempt >= retry_max:
        return _escalate(ctx, gaps, "Máximo de tentativas atingido")

    # Retry: gera delta_task.json e relança o Coder.
    delta = DeltaTask(
        task_id=ctx.run.task_id, attempt=attempt + 1, gaps=gaps,
        files_to_revisit=coder.get("files_changed", []), task_ref=ctx.run.task_id,
    )
    ctx.save_output("delta_task.json", json.loads(delta.model_dump_json()))
    ctx.log("s9", LogLevel.INFO,
            "Relançando Agent 3 com delta_task.json (retoma a sessão quando possível)")
    ctx.set_extra("s9", {
        "retry_badge": attempt,
        "retry_banner": {"attempt": attempt, "max": retry_max, "gaps": gaps},
    })
    ctx.set_status("s9", StepStatus.ERROR)
    ctx.reset_step("s7", keep_logs=True)  # a nova execução do Coder aparece depois da anterior
    ctx.reset_step("s8")
    return GOTO_PREFIX + "s7"


@register("s9")
async def revisar(ctx: RunContext) -> Optional[str]:
    # Avaliação fresca a cada rodada, mantendo os logs das anteriores: de extra só fica
    # "executions" (escalation, retry_badge e retry_banner da rodada passada são descartados).
    ctx.reset_step("s9", keep_logs=True)
    attempt = ctx.attempt
    retry_max = max(1, ctx.task_input.settings.retry_max)
    ctx.set_status("s9", StepStatus.RUNNING)
    mark_execution(ctx, "s9", "Reviewer", attempt)

    coder = ctx.run.outputs.get("coder_output.json") or {}
    test_result = ctx.run.outputs.get("test_result.json") or {}
    status = test_result.get("status")
    if status in _FAILED_STATUSES:
        # A entrega nunca seria aprovada: os erros dos testes seguem direto como gaps.
        ctx.log("s9", LogLevel.INFO,
                f"Revisão pulada: os testes não passaram ({esc(status)}) — os erros dos testes "
                "seguem como gaps para o Coder")
        gaps = _test_gaps(test_result)
        for g in gaps:
            ctx.log("s9", LogLevel.WARN, f"Gap detectado: {esc(g)}")
        return _decide(ctx, gaps, attempt, retry_max, test_result, coder)

    # Início: o que o agente recebe.
    ctx.log("s9", LogLevel.INFO, "Comparando requisitos da tarefa vs. entregue...")
    ctx.log("s9", LogLevel.INFO, context_line(
        "analyst_output.json", "plan_output.json", "test_result.json", "diff da entrega"))

    activity = ActivityReporter(ctx, "s9", generating=GENERATING_ANSWER, show_files=False)
    try:
        activity.start()
        gaps = await _review(ctx, test_result, activity)

        # Conclusões, antes do resumo.
        if not gaps:
            analyst = ctx.run.outputs.get("analyst_output.json", {})
            reqs = _requirements(analyst, ctx.task_input.description)
            for r in reqs:
                ctx.log("s9", LogLevel.INFO, f"✓ {esc(r)}")
            ctx.log("s9", LogLevel.OK, "Completude: 100% — todos os requisitos entregues")
            result = reviewer_result(len(reqs), 0)
        else:
            for g in gaps:
                ctx.log("s9", LogLevel.WARN, f"Gap detectado: {esc(g)}")
            result = reviewer_result(None, len(gaps))
        activity.finish("ok", result=result)
    except Exception as exc:
        activity.finish("erro")
        ctx.log("s9", LogLevel.ERR, f"Falha no Reviewer ({esc(exc)}) — entrega não revisada")
        ctx.set_status("s9", StepStatus.ERROR)
        return STOP
    finally:
        # Interrupção (CancelledError) não passa pelo except: o resumo sai mesmo assim.
        activity.finish("interrompido")

    return _decide(ctx, gaps, attempt, retry_max, test_result, coder)
