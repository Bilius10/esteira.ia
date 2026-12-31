"""Regras determinísticas da quebra em tarefas e a montagem da descrição de cada tarefa.

Este módulo é o espelho de ``app/processes/adr_rubric.py`` para a fase 3 (o agente de Quebra).
Ele é **puro**: sem I/O, sem banco, sem LLM e sem importar ``discoveries``. Só ``app.models``
(o enum ``TaskSize``) e ``logging`` entram.

Ele existe para que **NADA do que o modelo afirma** decida estado:

* a **numeração** não é a que o modelo mandou: ``normalize_tasks`` renumera ``ordem`` de 1 a N
  pela POSIÇÃO na lista, e é essa numeração que vale no banco e no título da run;
* a **dependência** é validada aqui: só vale inteiro de verdade (``bool`` não conta) apontando
  para uma ordem que **existe** e é **anterior**. Qualquer outra coisa — a própria tarefa, um
  número à frente, um número inexistente — vira ``None`` com log. Assim **não há ciclo
  possível**, por construção, e dependência inventada jamais derruba a rodada;
* a **contagem de critérios** (``criterios_total``) é ``len`` da lista validada, não o número
  que a resposta afirmar;
* o **texto final da tarefa** é escrito pelo servidor em ``task_markdown``, nas três seções
  fixas ('Contexto', 'O que fazer' e 'Pronto quando'), com ``(a preencher)`` na seção vazia —
  exatamente como ``adr_rubric.adr_markdown`` faz com o MADR;
* o **título numerado** da run ('N de M — título') sai de ``run_title``, nunca do modelo;
* o **aviso de paralelismo** (``parallel_warning``) é derivado das dependências JÁ validadas:
  ele é consequência do que está gravado, não uma opinião da resposta.

Qualquer campo extra que a resposta trouxer (``ordem``, ``numero``, ``paralelismo``,
``progresso``, ``pronto``) é descartado: ele nem chega aqui, porque o contrato
``BreakdownOutput`` não o tem.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from app.models import TaskSize

logger = logging.getLogger(__name__)

# ──────────────────────────── tamanho da tarefa ────────────────────────────
# Os valores aceitos em ``tamanho``; qualquer outra coisa cai em ``DEFAULT_SIZE``.
SIZES: tuple[str, ...] = tuple(size.value for size in TaskSize)
DEFAULT_SIZE: str = TaskSize.MEDIA.value

# ──────────────────────────── os tetos da lista ────────────────────────────
# Teto da lista de tarefas de uma geração: o que passar disso é cortado por normalize_tasks.
MAX_TASKS = 20
# Critérios do 'Pronto quando' que uma tarefa precisa ter para a seção não sair vazia.
MIN_CRITERIA = 1

# ──────────────────────────── as três seções da descrição ────────────────────────────
# Títulos fixos da descrição que o SERVIDOR escreve para a esteira, nesta ordem.
CONTEXT_TITLE = "Contexto"
WORK_TITLE = "O que fazer"
CRITERIA_TITLE = "Pronto quando"
SECTION_TITLES: tuple[str, ...] = (CONTEXT_TITLE, WORK_TITLE, CRITERIA_TITLE)

# Chave do payload onde a descrição pronta (escrita pelo servidor) é gravada.
DESCRIPTION_KEY = "descricao"

# Primeira linha do aviso de paralelismo, derivado das dependências já validadas.
PARALLEL_TITLE = "Não rodam em paralelo"
# Título da tarefa única da chave 'juntar numa tarefa só' quando o chamador não passa nenhum.
JOIN_TITLE = "Tudo numa tarefa só"

_EMPTY_SECTION = "(a preencher)"


# ──────────────────────────── utilidades internas ────────────────────────────
def _text(value: Any) -> str:
    """Texto limpo de um valor que pode vir como enum, ``None`` ou número."""
    if value is None:
        return ""
    return str(getattr(value, "value", value)).strip()


def _as_mapping(value: Any) -> dict[str, Any]:
    """Registro como dict, aceitando dict ou modelo pydantic (``BreakdownTask``...)."""
    if isinstance(value, Mapping):
        return dict(value)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dict(dump())
        except Exception:
            return {}
    return {}


def _as_sequence(value: Any) -> tuple[Any, ...]:
    """Lista de registros como tupla; qualquer outra coisa vira tupla vazia (nunca lança)."""
    if isinstance(value, (list, tuple)):
        return tuple(value)
    return ()


def _text_list(value: Any) -> list[str]:
    """Lista de textos limpos, descartando vazios. Uma string pura vira lista de um item."""
    if isinstance(value, str):
        value = [value]
    return [_text(item) for item in _as_sequence(value) if _text(item)]


def _int(value: Any) -> Any:
    """Inteiro de verdade, ou ``None``. ``bool`` NÃO conta como inteiro (``True`` não é 1)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _count(value: Any, fallback: int) -> int:
    """Número de contagem (ordem, total): inteiro de verdade e positivo, ou o ``fallback``."""
    number = _int(value)
    if number is None or number < 1:
        return fallback
    return number


def _is_marked(task: Any) -> bool:
    """A tarefa está marcada para entrar no backlog? Sem o campo, ela conta como marcada."""
    value = _as_mapping(task).get("marcada")
    return True if value is None else bool(value)


def _numbers(values: list[int]) -> str:
    """Os números em texto corrido: ``'2'``, ``'2 e 3'``, ``'2, 3 e 4'``."""
    items = [str(value) for value in values]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " e " + items[-1]


# ──────────────────────────── normalização da resposta ────────────────────────────
def _dependency(value: Any, ordem: int) -> Any:
    """Valida ``depende_de`` contra a ordem já renumerada. **Nunca lança.**

    Só passa inteiro de verdade que aponte para uma ordem **existente** (``>= 1``) e
    **anterior** (``< ordem``). A própria tarefa, um número à frente e um número inexistente
    viram ``None`` com ``logger.info`` — é o que torna o ciclo impossível.
    """
    number = _int(value)
    if number is None:
        if value is not None:
            logger.info("quebra: dependência '%s' da tarefa %d não é um número inteiro — "
                        "descartada", value, ordem)
        return None
    if number < 1 or number >= ordem:
        logger.info("quebra: a tarefa %d não pode depender da %d (só vale tarefa anterior da "
                    "lista) — dependência descartada", ordem, number)
        return None
    return number


def normalize_tasks(raw: Any) -> list[dict[str, Any]]:
    """As tarefas da quebra validadas, renumeradas e sem ciclo possível. **Nunca lança.**

    Aceita lista de dicts, de ``BreakdownTask`` ou de ``DiscoveryTaskEdit`` (qualquer mistura).
    O que acontece com cada tarefa:

    * tarefa **sem ``titulo``** é descartada com log — sem título não há o que cadastrar;
    * os textos são limpos e ``criterios`` vira lista de texto não vazio;
    * a lista é cortada em ``MAX_TASKS``;
    * ``ordem`` é **renumerada de 1 a N pela POSIÇÃO**, ignorando qualquer número que tenha
      vindo na entrada: é por isso que reordenar na tela renumera tudo;
    * ``depende_de`` é validado contra a numeração nova por ``_dependency`` (só tarefa
      anterior e existente sobrevive);
    * ``tamanho`` fora de ``SIZES`` cai em ``DEFAULT_SIZE``;
    * ``marcada`` é preservada; ausente, a tarefa nasce marcada.

    Devolve dicts com ``{ordem, titulo, contexto, o_que_fazer, criterios, criterios_total,
    depende_de, tamanho, marcada}``. A função é idempotente: aplicá-la sobre um resultado seu
    devolve a mesma lista, o que permite renormalizar o que veio do banco sem efeito nenhum.
    """
    cleaned: list[dict[str, Any]] = []
    for value in _as_sequence(raw):
        task = _as_mapping(value)
        titulo = _text(task.get("titulo"))
        if not titulo:
            logger.info("quebra: tarefa sem título descartada")
            continue
        cleaned.append(task)
        if len(cleaned) >= MAX_TASKS:
            break

    out: list[dict[str, Any]] = []
    for index, task in enumerate(cleaned):
        ordem = index + 1
        criterios = _text_list(task.get("criterios"))
        tamanho = _text(task.get("tamanho")).lower()
        if tamanho not in SIZES:
            tamanho = DEFAULT_SIZE
        out.append({
            "ordem": ordem,
            "titulo": _text(task.get("titulo")),
            "contexto": _text(task.get("contexto")),
            "o_que_fazer": _text(task.get("o_que_fazer")),
            "criterios": criterios,
            "criterios_total": len(criterios),
            "depende_de": _dependency(task.get("depende_de"), ordem),
            "tamanho": tamanho,
            "marcada": _is_marked(task),
        })
    return out


def apply_edits(tasks: Any, edits: Any) -> list[dict[str, Any]]:
    """Aplica a edição da tela da quebra e devolve a lista já normalizada.

    ``edits`` é a lista de ``DiscoveryTaskEdit`` **na ordem em que a tela a enviou**: a POSIÇÃO
    de cada item é a ordem nova, e é por isso que não existe campo ``ordem`` no corpo. Como
    tudo passa por ``normalize_tasks``, reordenar **renumera** as tarefas e **revalida** as
    dependências — a dependência que, depois do arrasto, passou a apontar para a frente vira
    ``None``. A marcação enviada é preservada.

    Corpo sem nenhuma tarefa não apaga a lista: ``tasks`` (o que já estava gravado) é
    renormalizado e devolvido como está.
    """
    if not _as_sequence(edits):
        return normalize_tasks(tasks)
    return normalize_tasks(edits)


# ──────────────────────────── a descrição (só no servidor) ────────────────────────────
def task_markdown(task: Any) -> str:
    """A descrição pronta para a esteira. **O servidor escreve o texto, não o modelo.**

    Sempre as três seções fixas, nesta ordem: ``## Contexto``, ``## O que fazer`` e
    ``## Pronto quando`` — esta última com **um item de lista por critério**. Seção vazia
    aparece como ``(a preencher)``, como em ``adr_rubric``: nada é escondido, e a tarefa sem
    critério nenhum (menos de ``MIN_CRITERIA``) diz isso em vez de fingir que está pronta.
    """
    data = _as_mapping(task)
    criterios = _text_list(data.get("criterios"))
    if len(criterios) >= MIN_CRITERIA:
        criteria_block = "\n".join(f"- {item}" for item in criterios)
    else:
        criteria_block = _EMPTY_SECTION
    bodies = (
        _text(data.get("contexto")) or _EMPTY_SECTION,
        _text(data.get("o_que_fazer")) or _EMPTY_SECTION,
        criteria_block,
    )
    blocks = [f"## {title}\n\n{body}" for title, body in zip(SECTION_TITLES, bodies)]
    return "\n\n".join(blocks) + "\n"


def run_title(n: Any, total: Any, titulo: Any) -> str:
    """O título numerado da run: ``'<n> de <total> — <titulo>'``.

    A numeração é a do servidor (a ``ordem`` renumerada e o total de tarefas marcadas): o
    modelo nunca escreve número nenhum no título.
    """
    return f"{_count(n, 1)} de {_count(total, 1)} — {_text(titulo)}".strip()


# ──────────────────────────── marcação e paralelismo ────────────────────────────
def marked(tasks: Any) -> list[dict[str, Any]]:
    """Só as tarefas marcadas para entrar no backlog, na ordem em que vieram.

    Tarefa sem o campo ``marcada`` conta como marcada: é assim que a lista recém-gerada pelo
    agente (que não tem esse campo) já nasce inteira selecionada na tela.
    """
    return [_as_mapping(task) for task in _as_sequence(tasks) if _is_marked(task)]


def count_marked(tasks: Any) -> int:
    """Quantas tarefas estão marcadas — o 'N marcadas' do rodapé e o total do título da run."""
    return len(marked(tasks))


def parallel_warning(tasks: Any) -> str:
    """O aviso de paralelismo, derivado das dependências **já validadas**.

    Devolve ``''`` quando nenhuma tarefa depende de outra (aí elas rodam em paralelo à
    vontade). Caso contrário, cita os números das tarefas que dependem de alguma anterior. Não
    há cálculo nenhum de corte aqui — e muito menos no cliente: o texto é consequência do
    ``depende_de`` que ``normalize_tasks`` deixou passar.
    """
    dependents: list[int] = []
    for index, value in enumerate(_as_sequence(tasks)):
        task = _as_mapping(value)
        if _int(task.get("depende_de")) is None:
            continue
        dependents.append(_count(task.get("ordem"), index + 1))
    if not dependents:
        return ""
    if len(dependents) == 1:
        return (f"{PARALLEL_TITLE}: a tarefa {_numbers(dependents)} depende de outra tarefa da "
                "lista e só começa depois dela.")
    return (f"{PARALLEL_TITLE}: as tarefas {_numbers(dependents)} dependem de outra tarefa da "
            "lista e só começam depois dela.")


# ──────────────────────────── juntar numa tarefa só ────────────────────────────
def join_payload(tasks: Any, titulo: Any = "") -> dict[str, Any]:
    """A tarefa única da chave 'juntar numa tarefa só'.

    O título é o que o chamador passar (sem nada, vale ``JOIN_TITLE``) e a descrição é a
    **concatenação das descrições das tarefas marcadas**, mantendo a ordem e a numeração que o
    servidor calculou — cada bloco entra sob um cabeçalho ``# <ordem> — <titulo>``. No fim vem
    o ``## Pronto quando`` com **os critérios somados** de todas elas, sem repetir critério
    igual.

    O resultado tem o mesmo formato de uma tarefa normalizada (mais a chave ``descricao`` com
    o texto pronto), para o chamador tratá-la igual às outras na hora de criar a run.
    """
    chosen = marked(tasks)
    criterios: list[str] = []
    blocks: list[str] = []
    for index, task in enumerate(chosen):
        ordem = _count(task.get("ordem"), index + 1)
        body = _text(task.get(DESCRIPTION_KEY)) or task_markdown(task)
        blocks.append(f"# {ordem} — {_text(task.get('titulo'))}\n\n{body.strip()}")
        for item in _text_list(task.get("criterios")):
            if item not in criterios:
                criterios.append(item)
    descricao = "\n\n".join(blocks).strip()
    if criterios:
        criteria_block = "\n".join(f"- {item}" for item in criterios)
        descricao = (descricao + f"\n\n## {CRITERIA_TITLE}\n\n{criteria_block}").strip()
    return {
        "ordem": 1,
        "titulo": _text(titulo) or JOIN_TITLE,
        "contexto": "",
        "o_que_fazer": "",
        "criterios": criterios,
        "criterios_total": len(criterios),
        "depende_de": None,
        "tamanho": TaskSize.GRANDE.value if len(chosen) > 1 else DEFAULT_SIZE,
        "marcada": True,
        DESCRIPTION_KEY: (descricao + "\n") if descricao else task_markdown({}),
    }
