"""Task-06 · Etapa ⑦ Codar + testes unitários (Agent 3: Coder).

Sessão isolada: recebe o conteúdo do ``planner_context.md`` (injetado no prompt,
com o nome do arquivo de origem) + base cognitiva própria e devolve os arquivos e
testes, que esta etapa grava no workspace. Produz ``coder_context.md``.

Formato da entrega: ``files`` traz o conteúdo completo (arquivo novo ou reescrita) e
``edits`` traz só os trechos de arquivos existentes (``{path, find, replace}``), aplicados em
ordem. Tudo é validado e aplicado em memória antes da primeira gravação: um caminho inválido,
um trecho ausente, repetido ou vazio, um arquivo inexistente ou o mesmo arquivo em ``files`` e
em ``edits`` viram ``ValueError``, que volta ao modelo como correção de formato. Nenhum
arquivo é gravado enquanto a resposta inteira não for válida. O fim de linha do arquivo
editado (CRLF ou LF) é mantido.

Enquanto o agente trabalha, ``ActivityReporter`` mostra ao vivo o que ele lê, busca e gera.
Os logs seguem a ordem comum aos agentes (início, atividade, conclusões e resumo), e cada
execução termina com um resumo (também ao falhar ou ser interrompida).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from app.models import CoderOutput, LogLevel, StepStatus
from app.pipeline import pr_feedback
from app.pipeline.agents.base import cognitive_base_path
from app.pipeline.agents.prompting import (
    PLAN_EXCERPTS_STALE, ActivityReporter, ResumeRequest, attachments_section, call_agent,
    cognitive_base_section, context_line, esc, excerpts_section, file_span, mark_execution,
    provider_supports_resume, tree_section,
)
from app.pipeline.context import coder_to_md
from app.pipeline.engine import CODER_SESSION_KEY, CONTINUE, STOP, RunContext, register
from app.processes import attachments, git_ops, toolchain
from app.processes.runner import offload

AGENT = "coder"

# Caracteres do começo do trecho citados na mensagem de erro de uma edição.
_FIND_IN_ERROR = 80

# Idade máxima da sessão guardada do Coder. O cache do provedor dura cerca de 1 hora: com
# folga, uma sessão mais velha não compensa e a correção começa em sessão nova. Isto só decide
# antes da chamada; nenhum agente é encerrado por tempo.
SESSION_MAX_AGE_S = 55 * 60

# Acima deste tamanho, um arquivo com trecho indicado pelo Planner entra no prompt só pelo
# trecho. Arquivo menor continua indo inteiro.
WHOLE_FILE_MAX_CHARS = 6000

# Lotes do plano. Um plano grande fazia o Coder estourar o teto de saída do modelo e
# entregar metade dos arquivos: acima de BATCH_THRESHOLD passos ele recebe o plano em
# lotes de até BATCH_SIZE, gravando cada lote antes de pedir o próximo. Em correção não
# há lote: o delta já aponta só os gaps.
BATCH_SIZE = 4
BATCH_THRESHOLD = 5


@dataclass
class Edit:
    """Troca do trecho exato ``find`` por ``replace`` num arquivo existente."""

    find: str
    replace: str


@dataclass
class CodeFile:
    path: str            # relativo ao repositório
    content: str
    is_test: bool
    edited: bool = False  # veio de ``edits``: o conteúdo já traz as edições aplicadas
    newline: str = "\n"   # fim de linha do arquivo original ("\r\n" ou "\n")


def _is_test(path: str) -> bool:
    p = path.lower()
    return "test" in p or "spec" in p


def _is_service_path(path: str) -> bool:
    """Caminho dentro da pasta de serviço da esteira (anexos), que nunca vai para a entrega."""
    return path == attachments.SERVICE_DIR or path.startswith(attachments.SERVICE_DIR + "/")


# ──────────────────────────── prompt ────────────────────────────
def _correction_section(ctx: RunContext) -> str:
    """O que corrigir e o que os testes disseram; vazio na primeira tentativa."""
    gaps = ctx.delta.get("gaps")
    if not gaps:
        return ""
    section = (
        "\n\n## AJUSTE OBRIGATÓRIO (feedback do review)\n"
        "Os seguintes problemas foram encontrados na implementação anterior. "
        "Corrija-os SEM remover código existente que não foi mencionado:\n"
        + "\n".join(f"- {g}" for g in gaps)
    )
    test_result = ctx.run.outputs.get("test_result.json") or {}
    if test_result.get("status") in ("fail", "build_error"):
        section += "\n\n## Saída dos testes da tentativa anterior\n```\n" + (
            test_result.get("raw_output") or "\n".join(test_result.get("errors", []))) + "\n```"
    return section


def _relative(ctx: RunContext, raw: Any) -> str:
    """Caminho relativo ao workspace, ou vazio quando ele não serve."""
    if not ctx.workspace or not isinstance(raw, str):
        return ""
    try:
        return git_ops.relative_path(ctx.workspace, raw)
    except Exception:
        return ""


def _file_chars(ctx: RunContext, path: str) -> int:
    """Tamanho em caracteres do arquivo no workspace (0 quando não dá para ler)."""
    if not ctx.workspace:
        return 0
    try:
        return git_ops.safe_path(ctx.workspace, path).stat().st_size
    except Exception:
        return 0


def _plan_excerpts(ctx: RunContext, plan: dict) -> list[dict]:
    """Trechos indicados pelo Planner, enquanto ainda valem para o disco.

    Depois da primeira gravação do Coder as linhas não correspondem mais ao arquivo
    (``PLAN_EXCERPTS_STALE``): aí vale o conteúdo atual inteiro, como antes.
    """
    if ctx.run.outputs.get(PLAN_EXCERPTS_STALE):
        return []
    raw = plan.get("excerpts")
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _files_section(ctx: RunContext, plan: dict) -> tuple[str, list[str]]:
    """Conteúdo dos arquivos a modificar, pelos trechos indicados quando há.

    Um arquivo com trecho indicado e acima de ``WHOLE_FILE_MAX_CHARS`` entra só pelo trecho;
    os menores continuam inteiros (e o trecho deles é pulado). Devolve (trecho do prompt,
    avisos para o log).
    """
    paths = [s["file"] for s in plan.get("steps", []) if s.get("file")]
    if ctx.delta:
        paths += pr_feedback.delivered_files(ctx)
    excerpts = _plan_excerpts(ctx, plan)
    by_excerpt: set[str] = set()
    whole: list[str] = []
    for item in excerpts:
        path = _relative(ctx, item.get("file"))
        if not path:
            continue
        if _file_chars(ctx, path) > WHOLE_FILE_MAX_CHARS:
            by_excerpt.add(path)
        else:
            whole.append(path)
    kept = [path for path in paths if _relative(ctx, path) not in by_excerpt]
    content = git_ops.read_files(ctx.workspace, kept) if ctx.workspace else ""
    excerpt_text, warnings = ("", [])
    if excerpts:
        excerpt_text, warnings = excerpts_section(
            ctx, "Trechos indicados pelo Planner", excerpts, skip_files=whole)
    section = ""
    if content:
        section = (
            "\n\n## Conteúdo atual dos arquivos a modificar\n"
            "IMPORTANTE: Preserve TODO o código existente nestes arquivos. "
            "Apenas ADICIONE ou MODIFIQUE o que o plano pede — NÃO remova "
            "campos, métodos ou imports que já existem.\n\n"
            + content
        )
    if excerpt_text:
        section += excerpt_text + (
            "\nDestes arquivos só os trechos acima vieram no prompt: abra o resto com Read "
            "quando precisar."
        )
    return section, warnings


def _batches(plan: dict) -> list[Optional[list[dict]]]:
    """Passos do plano em lotes. ``[None]`` = plano pequeno, uma chamada só."""
    steps = [s for s in (plan.get("steps") or []) if isinstance(s, dict)]
    if len(steps) <= BATCH_THRESHOLD:
        return [None]
    return [steps[i:i + BATCH_SIZE] for i in range(0, len(steps), BATCH_SIZE)]


def _step_line(step: dict, fallback: int) -> str:
    line = f"{step.get('order') or fallback}. {step.get('action') or ''}".rstrip()
    return line + (f" → {step['file']}" if step.get("file") else "")


def _batch_section(steps: list[dict], index: int, total: int,
                   delivered: list[dict]) -> str:
    """Os passos deste lote e os que já foram entregues nos anteriores."""
    section = (f"\n\n## Lote {index} de {total} — implemente SÓ estes passos\n"
               + "\n".join(_step_line(s, i) for i, s in enumerate(steps, 1))
               + "\n\nEntregue apenas os arquivos destes passos. Os demais passos do plano"
                 " vêm em outro lote: não os implemente agora, não os cite como pendência"
                 " e não devolva arquivo que não seja deles.")
    if delivered:
        section += ("\n\n### Já entregues nos lotes anteriores (estão no disco)\n"
                    + "\n".join(f"- {_step_line(s, i)}"
                                 for i, s in enumerate(delivered, 1)))
    return section


def _save_session(ctx: RunContext, session_id: str) -> None:
    """Guarda a sessão desta execução do Coder, para a próxima tentativa continuá-la."""
    ctx.set_output(CODER_SESSION_KEY,
                   {"id": session_id, "saved_at": time.time(), "attempt": ctx.attempt})


def _resume_prompt(ctx: RunContext) -> str:
    """Texto da correção na mesma conversa: só os gaps e a saída dos testes."""
    return (
        _correction_section(ctx).lstrip("\n")
        + "\n\nOs arquivos no disco já trazem a sua entrega anterior: parta deles. Responda "
          "com o mesmo JSON de sempre (files, edits, toolchain e pr_description), corrigindo "
          "só o que os pontos acima pedem."
    )


def _resume_request(ctx: RunContext) -> Optional[ResumeRequest]:
    """A correção desta tentativa continua a conversa anterior do Coder?

    Só entre tentativas do Coder na mesma rodada: ajuste pedido no PR e escalonamento começam
    sessão nova, e o mesmo vale quando não há sessão guardada da tentativa anterior ou ela já
    passou de ``SESSION_MAX_AGE_S``. Cada volta para a sessão nova sai no log.
    """
    if not ctx.delta or not provider_supports_resume(ctx):
        return None
    if ctx.delta.get("source") in ("pr_review", "escalation"):
        return None
    saved = ctx.run.outputs.get(CODER_SESSION_KEY)
    if (not isinstance(saved, dict) or not saved.get("id")
            or saved.get("attempt") != ctx.attempt - 1):
        ctx.log("s7", LogLevel.WARN, "Sem sessão anterior do Coder — seguindo em sessão nova "
                                     "com o prompt completo")
        return None
    try:
        age = time.time() - float(saved.get("saved_at") or 0)
    except (TypeError, ValueError):
        age = SESSION_MAX_AGE_S + 1
    if age > SESSION_MAX_AGE_S:
        ctx.log("s7", LogLevel.WARN, "A sessão anterior do Coder passou de 55 minutos — "
                                     "seguindo em sessão nova com o prompt completo")
        return None
    return ResumeRequest(str(saved["id"]), _resume_prompt(ctx))


async def _ask_coder(ctx: RunContext, plan: dict, detected: dict,
                     activity: ActivityReporter,
                     resume: Optional[ResumeRequest] = None,
                     batch_section: str = "") -> dict:
    files_section, warnings = await offload(_files_section, ctx, plan)
    for warning in warnings:
        ctx.log("s7", LogLevel.WARN, warning)
    return await call_agent(
        ctx, "s7", AGENT,
        "## Contexto do Planner (origem: planner_context.md)\n\n"
        + ctx.read_context("planner_context.md")
        + _correction_section(ctx)
        + await offload(attachments_section, ctx)
        + tree_section(ctx)
        + files_section
        + batch_section
        + cognitive_base_section(ctx)
        + "\n\n## Toolchain detectada no repositório (palpite — ajuste se necessário)\n```json\n"
        + json.dumps(detected, indent=2, ensure_ascii=False)
        + "\n```"
        + "\n\nImplemente os arquivos e testes conforme sua base cognitiva. No JSON de"
        + " saída, além de `files` (arquivo novo ou reescrita completa), `edits` (trechos de"
        + " arquivos existentes: path, find e replace) e `pr_description`, DECIDA a toolchain"
        + " do projeto no campo `toolchain` com as chaves: name (ex.: python, node, go) e os"
        + " comandos build, test, format, lint — cada um como lista de argumentos (ex.:"
        + " [\"pytest\", \"-q\"]) ou null quando não se aplicar. Os comandos rodam na raiz"
        + " do repositório, dentro da imagem Docker do projeto.",
        activity=activity,
        # A entrega inteira (arquivos e edições) é validada antes de qualquer gravação: o que
        # for recusado volta ao modelo para correção.
        validate=lambda d: _nothing_to_change(ctx, d) or _parse_delivery(ctx.workspace, d),
        resume=resume,
        on_session=lambda sid: _save_session(ctx, sid),
    )


# ──────────────────────────── validação da entrega ────────────────────────────
def _nothing_to_change(ctx: RunContext, data: dict) -> bool:
    """O Coder revisou a própria entrega e concluiu que o código já está certo.

    Só vale em uma correção, com ``files`` vazio e sem ``edits``: o gap pode ser do comando
    de teste, e não do código. Quem decide se está completo continua sendo a nova rodada de
    testes e o Reviewer.
    """
    return bool(ctx.delta and data.get("files") == [] and not data.get("edits")
                and ctx.run.outputs.get("coder_output.json"))


def _list_field(data: dict, key: str) -> list:
    """Lista ``key`` da resposta; ausente vale como vazia, outro tipo é recusado."""
    value = data.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"`{key}` precisa ser uma lista")
    return value


def _collect_files(repo: Path, raw_files: list) -> list[CodeFile]:
    """Arquivos completos de ``files``, validados; a lista pode sair vazia.

    Caminhos na pasta de serviço (``.esteira/``) são descartados: não são gravados nem
    entram em ``files_changed``. É a leitura usada por ``_parse_delivery``, em que a entrega
    pode trazer só ``edits``.
    """
    files = []
    for raw in raw_files:
        item: dict[str, Any] = raw if isinstance(raw, dict) else {}
        path, content = item.get("path"), item.get("content")
        if not isinstance(path, str) or not isinstance(content, str):
            raise ValueError(f"arquivo sem caminho ou conteúdo na resposta: {path!r}")
        path = git_ops.relative_path(repo, path)
        if _is_service_path(path):
            continue
        files.append(CodeFile(path, content, bool(item.get("is_test", _is_test(path)))))
    return files


def _parse_files(repo: Path, raw_files: list) -> list[CodeFile]:
    """Arquivos completos de ``files``, validados, numa resposta que só traz ``files``.

    Mesmas regras de ``_collect_files``. Uma resposta sem nenhum arquivo (inclusive a que só
    traz caminhos da pasta de serviço) é recusada.
    """
    files = _collect_files(repo, raw_files)
    if not files:
        raise ValueError("a resposta não trouxe arquivos")
    return files


def _parse_edits(repo: Path, raw_edits: list) -> dict[str, list[Edit]]:
    """Edições de ``edits`` agrupadas por caminho, na ordem da resposta.

    Cada item precisa trazer ``path``, ``find`` e ``replace`` como texto. Caminhos na pasta
    de serviço (``.esteira/``) são descartados.
    """
    grouped: dict[str, list[Edit]] = {}
    for raw in raw_edits:
        item: dict[str, Any] = raw if isinstance(raw, dict) else {}
        path, find, replace = item.get("path"), item.get("find"), item.get("replace")
        if not all(isinstance(value, str) for value in (path, find, replace)):
            raise ValueError(f"edição sem caminho, trecho ou substituição na resposta: {path!r}")
        path = git_ops.relative_path(repo, path)
        if _is_service_path(path):
            continue
        grouped.setdefault(path, []).append(Edit(find, replace))
    return grouped


def _to_lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _edit_error(path: str, reason: str, find: str) -> ValueError:
    return ValueError(f"edição em {path}: {reason}: {find[:_FIND_IN_ERROR]!r}")


def _apply_edits(repo: Path, path: str, edits: list[Edit]) -> CodeFile:
    """Aplica as edições, em ordem, sobre o conteúdo atual do arquivo, só em memória.

    O arquivo precisa existir e ser texto. O conteúdo, o ``find`` e o ``replace`` são
    comparados com fim de linha LF; no fim, o resultado volta para CRLF se o original era
    CRLF. Um ``find`` vazio, ausente ou que aparece mais de uma vez lança ``ValueError`` com o
    caminho e o começo do trecho: nunca há aproximação.
    """
    target = git_ops.safe_path(repo, path)
    original = git_ops._read_text(target) if target.is_file() else None
    if original is None:
        raise ValueError(f"edição em {path}: arquivo inexistente ou binário")
    newline = "\r\n" if "\r\n" in original else "\n"
    text = _to_lf(original)
    for edit in edits:
        find, replace = _to_lf(edit.find), _to_lf(edit.replace)
        if not find:
            raise _edit_error(path, "trecho vazio", edit.find)
        found = text.count(find)
        if found == 0:
            raise _edit_error(path, "trecho ausente", edit.find)
        if found > 1:
            raise _edit_error(path, "trecho repetido", edit.find)
        text = text.replace(find, replace, 1)
    if newline == "\r\n":
        text = text.replace("\n", "\r\n")
    return CodeFile(path, text, _is_test(path), edited=True, newline=newline)


def _parse_delivery(repo: Path, data: dict) -> list[CodeFile]:
    """Valida a entrega inteira (``files`` e ``edits``) antes de gravar o primeiro arquivo.

    As edições são aplicadas em memória sobre o conteúdo atual. O mesmo caminho em ``files``
    e em ``edits`` é recusado, e uma resposta sem nenhum arquivo também.
    """
    files = _collect_files(repo, _list_field(data, "files"))
    edits = _parse_edits(repo, _list_field(data, "edits"))
    both = sorted({file.path for file in files} & set(edits))
    if both:
        raise ValueError(f"{both[0]} aparece em files e em edits: entregue o arquivo em um só deles")
    files += [_apply_edits(repo, path, items) for path, items in edits.items()]
    if not files:
        raise ValueError("a resposta não trouxe arquivos")
    return files


# ──────────────────────────── gravação ────────────────────────────
def _shrunk(repo: Path, file: CodeFile) -> Optional[tuple[int, int]]:
    """(antes, depois) quando a nova versão perde mais da metade de um arquivo grande."""
    target = repo / file.path
    if not target.is_file():
        return None
    before = target.read_text(encoding="utf-8", errors="replace").count("\n") + 1
    after = file.content.count("\n") + 1
    return (before, after) if before >= 60 and after < before / 2 else None


def _write(repo: Path, files: list[CodeFile]) -> tuple[list[str], str]:
    """Grava e prepara os arquivos. Retorna (recusados pelo git, diff).

    Grava sem converter o fim de linha: o conteúdo editado já traz o do arquivo original.
    """
    for file in files:
        target = repo / file.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file.content, encoding="utf-8", newline="")
    refused = git_ops.stage(repo, [f.path for f in files])
    return refused, git_ops.staged_diff(repo)


def _verb(file: CodeFile) -> str:
    if file.is_test:
        return "Escrevendo testes em"
    return "Editando" if file.edited else "Gravando"


@register("s7")
async def codar(ctx: RunContext) -> Optional[str]:
    ctx.run.step("s7").attempt = ctx.attempt
    ctx.set_status("s7", StepStatus.RUNNING)
    mark_execution(ctx, "s7", "Coder", ctx.attempt)

    resume = _resume_request(ctx) if ctx.delta else None
    if ctx.delta:
        modo = "retomando a sessão anterior" if resume else "sessão nova"
        ctx.log("s7", LogLevel.INFO,
                f"Tentativa {ctx.attempt} — recebendo delta_task.json ({modo})")
        for gap in ctx.delta.get("gaps", []):
            ctx.log("s7", LogLevel.WARN, f"Gap a corrigir: {esc(gap)}")
        # Guarda a tentativa anterior em um commit: o diff mostra só o que esta mudou.
        if ctx.workspace:
            await offload(git_ops.commit_staged, ctx.workspace, "wip: tentativa anterior")

    plan = ctx.run.outputs.get("plan_output.json", {"steps": []})
    detected = toolchain.detect(ctx.workspace) if ctx.workspace else None
    ctx.log("s7", LogLevel.INFO, context_line("planner_context.md"))

    # Em correção o plano inteiro vai numa chamada só: o delta já aponta só os gaps.
    batches: list[Optional[list[dict]]] = [None] if ctx.delta else _batches(plan)
    if len(batches) > 1:
        ctx.log("s7", LogLevel.INFO,
                f"Plano com {len(plan.get('steps') or [])} passos — entrega em "
                f"{len(batches)} lotes de até {BATCH_SIZE}")

    activity = ActivityReporter(ctx, "s7")
    try:
        activity.start()
        files: list[CodeFile] = []
        delivered: list[dict] = []
        refused: list[str] = []
        chosen_tc: Optional[dict] = None
        pr_text = ""
        diff = ""
        unchanged = False

        for index, steps in enumerate(batches, 1):
            if steps is not None and len(batches) > 1:
                ctx.log("s7", LogLevel.INFO, f"──── Lote {index} de {len(batches)} ────")
            batch_plan = plan if steps is None else {**plan, "steps": steps}
            section = ("" if steps is None or len(batches) == 1
                       else _batch_section(steps, index, len(batches), delivered))
            data = await _ask_coder(ctx, batch_plan, detected or {}, activity, resume, section)
            resume = None  # só a primeira chamada retoma a sessão da tentativa anterior

            unchanged = _nothing_to_change(ctx, data)
            batch_files = [] if unchanged else _parse_delivery(ctx.workspace, data)
            for file in batch_files:
                shrunk = _shrunk(ctx.workspace, file)
                ctx.log("s7", LogLevel.INFO, f"{_verb(file)} {file_span(file.path)}...")
                if shrunk:
                    ctx.log("s7", LogLevel.WARN,
                            f"{esc(file.path)} encolheu de {shrunk[0]} para {shrunk[1]} linhas — confira no diff")
            # Grava o lote antes de pedir o próximo: ele parte do disco já atualizado.
            batch_refused, diff = await offload(_write, ctx.workspace, batch_files)
            refused += batch_refused
            # A partir da primeira gravação, as linhas indicadas pelo Planner não valem mais.
            ctx.set_output(PLAN_EXCERPTS_STALE, True)
            files += batch_files
            if steps is not None:
                delivered += steps
            if chosen_tc is None and data.get("toolchain"):
                chosen_tc = data["toolchain"]
            if not pr_text and data.get("pr_description"):
                pr_text = data["pr_description"]
            if len(batches) > 1:
                ctx.log("s7", LogLevel.OK,
                        f"Lote {index} de {len(batches)}: {len(batch_files)} arquivo(s)")

        # Conclusões: vêm antes do resumo, que é sempre a última linha do agente.
        for path in refused:
            ctx.log("s7", LogLevel.WARN, f"{esc(path)} está no .gitignore e não irá para o PR")
        if unchanged:
            ctx.log("s7", LogLevel.WARN, "O Coder concluiu que o código já está certo — "
                                         "os testes e a revisão rodam de novo sobre ele")
        elif not diff.strip():
            ctx.log("s7", LogLevel.WARN, "O Coder devolveu os arquivos sem nenhuma alteração")
        ctx.emit_diff(diff)

        tc = toolchain.choose(detected, chosen_tc) or {}
        if tc:
            ctx.log("s7", LogLevel.INFO,
                    f"Toolchain decidida: {esc(tc.get('name', '—'))} — testes: "
                    f"{file_span(' '.join(tc.get('test') or []) or '—')}")

        # Ajuste que não mexe em arquivo: o PR e o escopo da entrega anterior seguem valendo
        # (sem eles a rodada de testes perderia a lista e voltaria à suíte inteira).
        before = ctx.run.outputs["coder_output.json"] if unchanged else {}
        previous = before.get("pr_description", "")
        out = CoderOutput(
            task_id=ctx.run.task_id,
            files_changed=(before.get("files_changed") if unchanged
                           else [f.path for f in files if not f.is_test]) or [],
            tests_written=(before.get("tests_written") if unchanged
                           else [f.path for f in files if f.is_test]) or [],
            pr_description=previous or pr_text or plan.get("pr_description", ""),
            attempt=ctx.attempt,
            toolchain=tc,
            cognitive_base=cognitive_base_path(AGENT),
            task_ref=ctx.run.task_id,
        )
        coder_data = json.loads(out.model_dump_json())
        ctx.save_output("coder_output.json", coder_data)
        ctx.save_context("coder_context.md", coder_to_md(coder_data))
        ctx.log("s7", LogLevel.OK, f"{len(files)} arquivo(s) entregue(s)")
        ctx.log("s7", LogLevel.OK, 'Contexto salvo: <span class="file">coder_context.md</span>')
        activity.finish("ok", len(files))
    except Exception as exc:
        activity.finish("erro")
        ctx.log("s7", LogLevel.ERR, f"Falha no Coder ({esc(exc)}) — implementação não gerada")
        ctx.set_status("s7", StepStatus.ERROR)
        return STOP
    finally:
        # Interrupção (CancelledError) não passa pelo except: o resumo sai mesmo assim.
        # Nos outros caminhos o resumo já foi registrado e esta chamada não faz nada.
        activity.finish("interrompido")

    ctx.set_status("s7", StepStatus.DONE)
    return CONTINUE
