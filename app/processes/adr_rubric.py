"""Regras determinísticas do ADR e a montagem do MADR da descoberta assistida.

Este módulo é o espelho de ``app/processes/prd_rubric.py`` para a fase 2 (o Arquiteto). Ele é
**puro**: sem I/O, sem banco, sem LLM e sem importar ``discoveries``. Só ``app.models`` e
``app.processes.prd_rubric`` (que também é puro) entram, este último para apontar a seção do
PRD a que um conflito pertence, via ``PILLAR_DEFS``/``PILLARS_BY_ID``.

Ele existe para que **NADA do que o modelo afirma** decida o avanço da descoberta:

* o **documento** não é o markdown que o modelo mandou: o servidor é que monta o MADR em
  ``adr_markdown``, na ordem fixa de ``SECTION_DEFS``, com o cabeçalho ``status``/``date``;
* as **seções obrigatórias vazias** são descobertas aqui (``missing_sections``), e não
  acreditando em quem diz que o ADR está completo;
* as **opções** são contadas aqui (``options_without_pros_and_cons``, ``is_ready``): menos de
  ``MIN_OPTIONS`` opções com prós **e** contras não fecha o ADR, por mais que a resposta
  garanta que sim;
* qualquer **porcentagem, progresso ou "pronto"** que venha na resposta é ignorado — assim
  como na fase do PRD, quem calcula é o servidor;
* a **decisão de um conflito** com o PRD é da pessoa, nunca do modelo: ``normalize_conflicts``
  faz todo conflito nascer com ``decisao`` vazia e ``decidido_em`` nulo, e só o fluxo da rota
  de conflito preenche esses campos.

A seção 'Consequências' é a única composta: ela vive no card como duas chaves,
``consequencias_boas`` e ``consequencias_ruins``, e **só conta como preenchida com as duas
não vazias** — um ADR que só lista o que melhora não é um ADR honesto.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from app.models import DiscoveryPhase, QuestionType
from app.processes import prd_rubric

# Valor de ``DiscoveryRound.phase`` da fase do ADR: é por ele que o histórico do prompt e o
# card da rodada separam as rodadas do Arquiteto das da fase de Produto.
ADR_PHASE = DiscoveryPhase.ADR.value

# ──────────────────────────── tipos de pergunta ────────────────────────────
TIPO_TEXTO = QuestionType.TEXTO.value
TIPO_ESCOLHA = QuestionType.ESCOLHA.value
QUESTION_TYPES: tuple[str, ...] = tuple(t.value for t in QuestionType)

# ──────────────────────────── as sete seções do MADR ────────────────────────────
# Ordem fixa do documento: é nela que ``adr_markdown`` escreve e que o 409 lista o que falta.
SECTION_DEFS: list[dict[str, str]] = [
    {"key": "contexto", "title": "Contexto e problema"},
    {"key": "criterios", "title": "Critérios de decisão"},
    {"key": "opcoes", "title": "Opções consideradas"},
    {"key": "decisao", "title": "Decisão"},
    {"key": "consequencias", "title": "Consequências"},
    {"key": "confirmacao", "title": "Confirmação"},
    {"key": "mais_informacoes", "title": "Mais informações"},
]

SECTION_KEYS: list[str] = [d["key"] for d in SECTION_DEFS]
SECTIONS_BY_KEY: dict[str, dict[str, str]] = {d["key"]: d for d in SECTION_DEFS}
TOTAL_SECTIONS: int = len(SECTION_DEFS)

# A seção composta e as duas chaves que a formam.
CONSEQUENCES_KEY = "consequencias"
GOOD_KEY = "consequencias_boas"
BAD_KEY = "consequencias_ruins"
CONSEQUENCE_KEYS: tuple[str, ...] = (GOOD_KEY, BAD_KEY)
# Atalhos das duas seções com tratamento próprio na montagem do markdown.
OPTIONS_KEY = "opcoes"
INFO_KEY = "mais_informacoes"

# ──────────────────────────── o corte da aprovação ────────────────────────────
# Estado do ADR no cabeçalho MADR: 'proposta' enquanto a pessoa revisa, 'aceita' ao aprovar.
STATUS_PROPOSTA = "proposta"
STATUS_ACEITA = "aceita"
# Um ADR precisa de alternativa de verdade: duas opções, cada uma com prós E contras.
MIN_OPTIONS = 2
# Teto de perguntas que uma rodada pode fazer (o resto é descartado por validate_questions).
MAX_QUESTIONS_PER_ROUND = 8

# As duas saídas possíveis de um conflito com o PRD (quem escolhe é a pessoa, na rota).
DECISION_REOPEN = "reabrir"
DECISION_ACCEPT = "aceitar"
# Como cada escolha aparece escrita dentro do próprio ADR, em 'Mais informações'.
DECISION_LABELS: dict[str, str] = {
    DECISION_REOPEN: "reabrir a seção",
    DECISION_ACCEPT: "aceitar e seguir",
}

_EMPTY_SECTION = "(a preencher)"
_CONFLICT_PREFIX = "- Conflito com o PRD — "

# ──────────────────────────── o nome do arquivo do ADR ────────────────────────────
# Pasta padrão do MADR dentro do repositório: o documento vive em ``docs/adr/NNNN-<slug>.md``.
ADR_DIR = "docs/adr"
# Teto do slug no nome do arquivo e o que usar quando o título não deixa nada legível.
_SLUG_MAX = 60
_SLUG_FALLBACK = "adr"


# ──────────────────────────── utilidades internas ────────────────────────────
def _text(value: Any) -> str:
    """Texto limpo de um valor que pode vir como enum, None ou número."""
    if value is None:
        return ""
    return str(getattr(value, "value", value)).strip()


def _as_mapping(value: Any) -> dict[str, Any]:
    """Registro como dict, aceitando dict ou modelo pydantic (``AdrOption``, ``Excerpt``...)."""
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


def slug(text: Any) -> str:
    """O título vira o trecho legível do nome do ADR no formato MADR ``NNNN-<slug>.md``.

    Minúsculas, acentos removidos (``unicodedata.normalize('NFKD', ...)`` e descarte dos
    combinantes), tudo que não é ``[a-z0-9]`` vira ``-``, hifens repetidos e das pontas
    colapsados e o resultado cortado em 60 caracteres sem deixar hífen no fim. Título que não
    deixa nada legível vira ``'adr'``.

    Exemplo: ``slug("Exportação do relatório!")`` → ``'exportacao-do-relatorio'``.
    """
    normalized = unicodedata.normalize("NFKD", _text(text)).lower()
    plain = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    cleaned = "".join(ch if (ch.isascii() and ch.isalnum()) else "-" for ch in plain)
    parts = [part for part in cleaned.split("-") if part]
    return "-".join(parts)[:_SLUG_MAX].strip("-") or _SLUG_FALLBACK


def adr_filename(number: Any, title: Any) -> str:
    """O caminho do ADR no formato MADR: ``docs/adr/NNNN-<slug>.md``.

    ``number`` é o número determinístico do ADR (o que ``database.adr_number`` calcula), escrito
    com quatro dígitos e nunca abaixo de 1 — assim a descoberta que ainda não gravou ADR também
    recebe um nome válido. Nada aqui toca o disco: a função só devolve o texto do caminho.

    Exemplo: ``adr_filename(7, "Exportar relatório")`` → ``'docs/adr/0007-exportar-relatorio.md'``.
    """
    try:
        value = int(number or 0)
    except (TypeError, ValueError):
        value = 0
    return f"{ADR_DIR}/{max(1, value):04d}-{slug(title)}.md"


def _build_aliases() -> dict[str, str]:
    """Mapa 'o que o modelo pode ter escrito' → chave canônica da seção.

    Casa pela ``key`` e pelo ``title`` em minúsculas, mais as duas chaves da seção composta
    de consequências (com e sem acento, para a resposta não ser descartada por um til).
    """
    aliases = {d["title"].lower(): d["key"] for d in SECTION_DEFS}
    aliases.update({d["key"]: d["key"] for d in SECTION_DEFS})
    aliases.update({
        GOOD_KEY: GOOD_KEY,
        "consequências boas": GOOD_KEY,
        "consequencias boas": GOOD_KEY,
        BAD_KEY: BAD_KEY,
        "consequências ruins": BAD_KEY,
        "consequencias ruins": BAD_KEY,
    })
    return aliases


SECTION_ALIASES: dict[str, str] = _build_aliases()

# Ordem canônica das chaves no card: a das seções, com as duas de consequências no lugar.
_CARD_ORDER: list[str] = [
    key
    for d in SECTION_DEFS
    for key in ([d["key"], *CONSEQUENCE_KEYS] if d["key"] == CONSEQUENCES_KEY else [d["key"]])
]


# ──────────────────────────── normalização da resposta ────────────────────────────
def normalize_sections(raw: Any) -> dict[str, str]:
    """As seções do ADR validadas: só as chaves conhecidas, já em texto limpo.

    Aceita dict ou modelo pydantic (``ArchitectRoundOutput.adr``). A chave casa pelo ``key``
    da seção ou pelo ``title`` em minúsculas; **o resto é descartado** — seção inventada pelo
    modelo não entra no documento. Seção vazia também é descartada, para ``missing_sections``
    tratar "ausente" e "em branco" do mesmo jeito.

    A função é idempotente: aplicá-la sobre um resultado seu devolve o mesmo dicionário, o
    que permite chamá-la de novo sobre o card remontado do banco sem efeito nenhum.
    """
    out: dict[str, str] = {}
    for key, value in _as_mapping(raw).items():
        target = SECTION_ALIASES.get(_text(key).lower())
        if target is None:
            continue
        text = _text(value)
        if text:
            out.setdefault(target, text)
    return {key: out[key] for key in _CARD_ORDER if key in out}


def normalize_options(raw: Any) -> list[dict[str, Any]]:
    """As opções consideradas, validadas: ``{titulo, pros, contras}``.

    Só passa opção com ``titulo`` não vazio; ``pros`` e ``contras`` viram listas de texto
    limpo (vazios descartados) e **títulos repetidos ficam só na primeira ocorrência** — duas
    vezes a mesma alternativa não vira alternativa de verdade.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in _as_sequence(raw):
        option = _as_mapping(value)
        titulo = _text(option.get("titulo"))
        if not titulo or titulo.lower() in seen:
            continue
        seen.add(titulo.lower())
        out.append({
            "titulo": titulo,
            "pros": _text_list(option.get("pros")),
            "contras": _text_list(option.get("contras")),
        })
    return out


def normalize_conflicts(raw: Any) -> list[dict[str, Any]]:
    """Os conflitos com o PRD, validados e **sem decisão nenhuma tomada**.

    Só passa conflito com ``pilar`` que exista de fato em ``prd_rubric.PILLARS_BY_ID`` e com
    ``descricao`` não vazia. A ``secao`` é sempre preenchida pelo servidor, a partir do pilar
    (o modelo não escolhe o rótulo), e ``pergunta`` guarda a dúvida de PRODUTO que o Arquiteto
    não pode perguntar.

    Todo conflito nasce com ``decisao`` vazia e ``decidido_em`` nulo: é assim que
    ``open_conflicts`` o enxerga como em aberto. Quem preenche esses dois campos é a rota de
    decisão do conflito, com a escolha da pessoa — nunca o modelo.
    """
    out: list[dict[str, Any]] = []
    for value in _as_sequence(raw):
        conflict = _as_mapping(value)
        pilar = _text(conflict.get("pilar"))
        definition = prd_rubric.PILLARS_BY_ID.get(pilar)
        descricao = _text(conflict.get("descricao"))
        if definition is None or not descricao:
            continue
        out.append({
            "pilar": pilar,
            "secao": definition["section"],
            "descricao": descricao,
            "pergunta": _text(conflict.get("pergunta")),
            "decisao": "",
            "decidido_em": None,
        })
    return out


def validate_questions(raw: Any) -> list[dict[str, Any]]:
    """Filtra as perguntas da resposta do modelo e devolve só as utilizáveis.

    Mesma política de ``prd_rubric.validate_questions``: ``texto`` é obrigatório, tipo ausente
    ou inválido cai para ``texto``, ``escolha`` sem ``opcoes`` é descartada e a lista é cortada
    em ``MAX_QUESTIONS_PER_ROUND``.

    A diferença é o ``item``: aqui ele é a **chave da seção do ADR** a que a pergunta serve, e
    recebe ``''`` quando não casar com nenhuma seção de ``SECTION_DEFS``. Ao contrário da
    rubrica do PRD, a seção repetida é permitida — sete seções podem receber oito perguntas.
    """
    out: list[dict[str, Any]] = []
    for value in _as_sequence(raw):
        question = _as_mapping(value)
        texto = _text(question.get("texto"))
        if not texto:
            continue
        tipo = _text(question.get("tipo")).lower()
        if tipo not in QUESTION_TYPES:
            tipo = TIPO_TEXTO
        opcoes = _text_list(question.get("opcoes"))
        if tipo == TIPO_ESCOLHA and not opcoes:
            continue
        item = SECTION_ALIASES.get(_text(question.get("item")).lower(), "")
        if item not in SECTIONS_BY_KEY:
            item = ""
        out.append({
            "item": item,
            "texto": texto,
            "tipo": tipo,
            "opcoes": opcoes,
            "sugestao": _text(question.get("sugestao")),
        })
        if len(out) >= MAX_QUESTIONS_PER_ROUND:
            break
    return out


# ──────────────────────────── cálculo (só no servidor) ────────────────────────────
def _section_filled(sections: Mapping[str, str], key: str) -> bool:
    """A seção ``key`` está preenchida? 'Consequências' exige AS DUAS partes não vazias."""
    if key == CONSEQUENCES_KEY:
        return all(_text(sections.get(sub)) for sub in CONSEQUENCE_KEYS)
    return bool(_text(sections.get(key)))


def missing_sections(sections: Any) -> list[str]:
    """Os TÍTULOS das seções obrigatórias ainda vazias, na ordem do MADR.

    É a lista que vai para o card do ADR e para a mensagem do 409 de aprovar o documento
    incompleto. 'Consequências' só sai da lista com ``consequencias_boas`` **e**
    ``consequencias_ruins`` preenchidas.
    """
    data = normalize_sections(sections)
    return [d["title"] for d in SECTION_DEFS if not _section_filled(data, d["key"])]


def options_without_pros_and_cons(options: Any) -> list[str]:
    """Os títulos das opções que não têm prós **e** contras (uma das listas está vazia)."""
    return [
        option["titulo"]
        for option in normalize_options(options)
        if not option["pros"] or not option["contras"]
    ]


def complete_options(options: Any) -> list[dict[str, Any]]:
    """As opções que contam para o corte: as que têm prós **e** contras."""
    return [o for o in normalize_options(options) if o["pros"] and o["contras"]]


def is_ready(sections: Any, options: Any) -> bool:
    """O ADR pode ser aprovado?

    Só com nenhuma seção obrigatória vazia **e** pelo menos ``MIN_OPTIONS`` opções que tenham
    prós e contras. É a única fonte do ``pronto`` do card: o que o modelo afirmar é ignorado.
    """
    if missing_sections(sections):
        return False
    return len(complete_options(options)) >= MIN_OPTIONS


def open_conflicts(conflicts: Any) -> list[dict[str, Any]]:
    """Os conflitos com o PRD ainda sem decisão da pessoa (``decisao`` vazia)."""
    out: list[dict[str, Any]] = []
    for value in _as_sequence(conflicts):
        conflict = _as_mapping(value)
        if not _text(conflict.get("decisao")):
            out.append(conflict)
    return out


def decided_conflicts(conflicts: Any) -> list[dict[str, Any]]:
    """Os conflitos que a pessoa já decidiu (reabrir ou aceitar)."""
    out: list[dict[str, Any]] = []
    for value in _as_sequence(conflicts):
        conflict = _as_mapping(value)
        if _text(conflict.get("decisao")):
            out.append(conflict)
    return out


# ──────────────────────────── markdown do ADR (MADR) ────────────────────────────
def _header_lines(status: str, date: str, extra: Sequence[str] = ()) -> list[str]:
    """As linhas do cabeçalho MADR, com ``status``/``date`` reescritos e o resto preservado."""
    lines = ["---", f"status: {_text(status) or STATUS_PROPOSTA}"]
    lines.append(f"date: {_text(date)}".rstrip())
    lines.extend(line for line in extra if _text(line))
    lines.append("---")
    return lines


def _options_block(options: Sequence[Mapping[str, Any]]) -> str:
    """'Opções consideradas' como lista, cada opção com sub-listas de prós e contras."""
    lines: list[str] = []
    for option in options:
        lines.append(f"- **{_text(option.get('titulo'))}**")
        for label, field in (("Prós", "pros"), ("Contras", "contras")):
            values = _text_list(option.get(field))
            lines.append(f"  - {label}:")
            lines.extend(f"    - {value}" for value in (values or [_EMPTY_SECTION]))
    return "\n".join(lines)


def _consequences_block(sections: Mapping[str, str]) -> str:
    """'Consequências' com os blocos '**Boas**' e '**Ruins**' separados."""
    boas = _text(sections.get(GOOD_KEY))
    ruins = _text(sections.get(BAD_KEY))
    plain = _text(sections.get(CONSEQUENCES_KEY))
    if not boas and not ruins:
        return plain or _EMPTY_SECTION
    parts = [f"**Boas**\n\n{boas or _EMPTY_SECTION}", f"**Ruins**\n\n{ruins or _EMPTY_SECTION}"]
    if plain:
        parts.insert(0, plain)
    return "\n\n".join(parts)


def conflict_lines(conflicts: Any) -> list[str]:
    """Uma linha por conflito JÁ DECIDIDO, para ficar registrada em 'Mais informações'.

    Formato fixo: ``- Conflito com o PRD — <secao>: <descricao> → o usuário escolheu <...>``.
    Conflito em aberto não entra: enquanto a pessoa não escolhe, não há o que registrar.
    """
    lines: list[str] = []
    for conflict in decided_conflicts(conflicts):
        decisao = _text(conflict.get("decisao"))
        label = DECISION_LABELS.get(decisao, decisao)
        lines.append(
            f"{_CONFLICT_PREFIX}{_text(conflict.get('secao'))}: "
            f"{_text(conflict.get('descricao'))} → o usuário escolheu {label}")
    return lines


def adr_markdown(sections: Any, options: Any, conflicts: Any = (),
                 status: str = STATUS_PROPOSTA, date: str = "") -> str:
    """Monta o ADR inteiro em formato MADR. **O servidor escreve o documento, não o modelo.**

    O resultado é sempre: o cabeçalho ``---\\nstatus: <status>\\ndate: <aaaa-mm-dd>\\n---``,
    seguido de um ``## <title>`` por seção na ordem fixa de ``SECTION_DEFS``. Seção que não
    veio (ou veio vazia) aparece como ``(a preencher)`` — nada é escondido.

    Dois tratamentos especiais: 'Opções consideradas' lista cada opção de ``options`` com
    sub-listas de prós e contras, e 'Consequências' quebra em '**Boas**' e '**Ruins**'. No fim
    de 'Mais informações' entra uma linha por conflito já decidido, para a escolha da pessoa
    viver dentro do próprio documento e sobreviver ao reinício do servidor.
    """
    data = normalize_sections(sections)
    opts = normalize_options(options)
    extra = conflict_lines(conflicts)
    blocks = ["\n".join(_header_lines(status, date))]
    for definition in SECTION_DEFS:
        key = definition["key"]
        if key == CONSEQUENCES_KEY:
            body = _consequences_block(data)
        elif key == OPTIONS_KEY:
            parts = [part for part in (_text(data.get(key)), _options_block(opts)) if part]
            body = "\n\n".join(parts) or _EMPTY_SECTION
        else:
            body = _text(data.get(key)) or _EMPTY_SECTION
        if key == INFO_KEY and extra:
            written = "" if body == _EMPTY_SECTION else body
            body = (written + "\n\n" + "\n".join(extra)).strip()
        blocks.append(f"## {definition['title']}\n\n{body}")
    return "\n\n".join(blocks) + "\n"


def _split_front_matter(markdown: str) -> tuple[list[str], str]:
    """Separa o cabeçalho MADR do corpo. Sem cabeçalho, devolve ``([], markdown)``."""
    lines = markdown.splitlines()
    if not lines or lines[0].strip() != "---":
        return [], markdown
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return lines[1:index], "\n".join(lines[index + 1:])
    # Cabeçalho aberto e nunca fechado: trata tudo como corpo, para não comer o texto.
    return [], markdown


def _append_to_section(body: str, title: str, extra: Sequence[str]) -> str:
    """Acrescenta linhas ao FIM da seção ``title``, criando-a quando ela não existir."""
    heading = f"## {title}"
    lines = body.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == heading), -1)
    if start < 0:
        text = body.rstrip()
        prefix = text + "\n\n" if text else ""
        return prefix + heading + "\n\n" + "\n".join(extra) + "\n"
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("## "):
            end = index
            break
    block = lines[start:end]
    while block and not block[-1].strip():
        block.pop()
    block.append("")
    block.extend(extra)
    return "\n".join(lines[:start] + block + [""] + lines[end:]).rstrip() + "\n"


def finalize_markdown(markdown: str, status: str, date: str, conflicts: Any = ()) -> str:
    """Fecha um ADR que pode ter sido editado à mão, **sem apagar o texto da pessoa**.

    O corpo é preservado como está: a função só reescreve (ou insere, quando não existe) o
    cabeçalho MADR com ``status`` e ``date``, mantendo as outras chaves que estiverem lá, e
    garante que as decisões de conflito com o PRD estejam registradas em 'Mais informações'
    — a linha que já estiver escrita não é duplicada, e a seção é criada no fim do documento
    caso a pessoa a tenha removido.

    É o que grava o ADR aprovado: o markdown que a pessoa revisou, com ``status: aceita`` e a
    data do dia no topo.
    """
    existing, body = _split_front_matter(str(markdown or ""))
    extra = [line for line in conflict_lines(conflicts) if line not in body]
    if extra:
        body = _append_to_section(body, SECTIONS_BY_KEY[INFO_KEY]["title"], extra)
    kept = [line for line in existing
            if _text(line).split(":")[0].strip().lower() not in ("status", "date")]
    header = "\n".join(_header_lines(status, date, kept))
    return header + "\n\n" + body.strip() + "\n"
