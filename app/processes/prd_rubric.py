"""Rubrica do PRD e a pontuação determinística da descoberta assistida.

A rubrica é **fixa em código** (no mesmo estilo de ``engine.STEP_DEFS``): 6 pilares × 4
itens = 24 itens, de ``1a`` a ``6d``, cada um com um ``tipo`` em ``texto|numero|data|escolha``.

Este módulo é puro: sem I/O, sem banco, sem LLM e sem importar ``discoveries``. Ele existe
para que **nada** do que decide o avanço da descoberta venha da resposta do modelo:

* a **porcentagem** de cobertura é sempre recalculada aqui, a partir do scorecard já
  validado (``coverage``); um número que o modelo afirme na resposta é simplesmente ignorado;
* o **vínculo pergunta↔item** vem do banco (as perguntas gravadas na rodada anterior, com o
  ``item`` de cada uma) e nunca da afirmação do modelo de que "respondeu" um item: em
  ``normalize`` um item só fica ``respondido`` se existir resposta não vazia pareada a ele.

As regras determinísticas aplicadas em ``normalize`` são:

* estado desconhecido ou ausente vira ``aberto``;
* ``respondido`` só permanece com resposta registrada que o ``tipo`` do item aceite
  (``numero``/``data`` precisam converter, ver ``parse_value``);
* resposta "Não sei" força ``aberto``; "Decida por mim" força ``premissa``;
* ``premissa``/``nao_se_aplica`` exigem ``porque`` não vazio (sem ele caem para ``aberto``);
* item perguntado de novo nesta rodada volta a ``aberto``, apagando o ``porque``.

O **documento** também é montado aqui (``prd_markdown``), e não copiado da resposta do modelo:
depois dos 6 pilares entram sempre 'Escopo' e 'Fora de escopo' — derivados das RESPOSTAS
gravadas dos itens de ``SCOPE_ITEMS``/``OUT_OF_SCOPE_ITEMS`` (``scope_markdown``) —, depois as
'Perguntas em aberto' do PRD liberado manualmente e, por fim, as 'Premissas assumidas' pelo
agente, que saem do scorecard já validado (``assumptions``/``assumptions_markdown``) e nunca de
um texto livre da resposta.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from app.models import DiscoveryPhase, QuestionType, ScoreState

# ──────────────────────────── estados e tipos ────────────────────────────
RESPONDIDO = ScoreState.RESPONDIDO.value
PREMISSA = ScoreState.PREMISSA.value
NAO_SE_APLICA = ScoreState.NAO_SE_APLICA.value
ABERTO = ScoreState.ABERTO.value

# Estados que contam como "fechado" na cobertura: o item não precisa de mais perguntas.
CLOSED_STATES: tuple[str, ...] = (RESPONDIDO, PREMISSA, NAO_SE_APLICA)
VALID_STATES: tuple[str, ...] = CLOSED_STATES + (ABERTO,)

TIPO_TEXTO = QuestionType.TEXTO.value
TIPO_NUMERO = QuestionType.NUMERO.value
TIPO_DATA = QuestionType.DATA.value
TIPO_ESCOLHA = QuestionType.ESCOLHA.value
QUESTION_TYPES: tuple[str, ...] = tuple(t.value for t in QuestionType)

# Valor de ``DiscoveryRound.phase`` da fase de PRD: é por ele que o histórico do prompt e o
# vínculo pergunta↔item separam as rodadas desta fase das da fase do Arquiteto.
PRD_PHASE = DiscoveryPhase.PRD.value

# ──────────────────────────── a rubrica ────────────────────────────
# Os 6 pilares do PRD, na ordem em que as seções aparecem no documento.
PILLAR_DEFS: list[dict[str, str]] = [
    {"id": "1", "title": "Problema", "section": "Problema"},
    {"id": "2", "title": "Público-alvo", "section": "Público-alvo"},
    {"id": "3", "title": "Dados de apoio", "section": "Dados de apoio"},
    {"id": "4", "title": "Hipótese", "section": "Hipótese"},
    {"id": "5", "title": "Solução", "section": "Solução"},
    {"id": "6", "title": "Métricas", "section": "Métricas"},
]

# Os 24 itens da rubrica (4 por pilar). O ``tipo`` é o que ``parse_value`` cobra do valor
# respondido e o padrão da pergunta quando o modelo manda um tipo inválido.
ITEM_DEFS: list[dict[str, str]] = [
    {"id": "1a", "pillar": "1", "title": "qual é a dor", "tipo": TIPO_TEXTO},
    {"id": "1b", "pillar": "1", "title": "como se resolve hoje", "tipo": TIPO_TEXTO},
    {"id": "1c", "pillar": "1", "title": "o custo disso hoje", "tipo": TIPO_TEXTO},
    {"id": "1d", "pillar": "1", "title": "o que acontece se nada mudar", "tipo": TIPO_TEXTO},
    {"id": "2a", "pillar": "2", "title": "quem usa", "tipo": TIPO_TEXTO},
    {"id": "2b", "pillar": "2", "title": "com que frequência", "tipo": TIPO_ESCOLHA},
    {"id": "2c", "pillar": "2", "title": "quem aprova mas não usa", "tipo": TIPO_TEXTO},
    {"id": "2d", "pillar": "2", "title": "quem está fora", "tipo": TIPO_TEXTO},
    {"id": "3a", "pillar": "3", "title": "que evidência existe", "tipo": TIPO_TEXTO},
    {"id": "3b", "pillar": "3", "title": "de onde veio", "tipo": TIPO_TEXTO},
    {"id": "3c", "pillar": "3", "title": "tamanho — quantos, quantas vezes",
     "tipo": TIPO_NUMERO},
    {"id": "3d", "pillar": "3", "title": "o que não se sabe", "tipo": TIPO_TEXTO},
    {"id": "4a", "pillar": "4", "title": "se X então Y", "tipo": TIPO_TEXTO},
    {"id": "4b", "pillar": "4", "title": "por que acreditamos", "tipo": TIPO_TEXTO},
    {"id": "4c", "pillar": "4", "title": "o que provaria o contrário", "tipo": TIPO_TEXTO},
    {"id": "4d", "pillar": "4", "title": "risco se estiver errada", "tipo": TIPO_TEXTO},
    {"id": "5a", "pillar": "5", "title": "o que o usuário passa a fazer", "tipo": TIPO_TEXTO},
    {"id": "5b", "pillar": "5", "title": "por onde ele entra", "tipo": TIPO_TEXTO},
    {"id": "5c", "pillar": "5", "title": "o que fica fora", "tipo": TIPO_TEXTO},
    {"id": "5d", "pillar": "5", "title": "como testar pequeno", "tipo": TIPO_TEXTO},
    {"id": "6a", "pillar": "6", "title": "métrica principal", "tipo": TIPO_TEXTO},
    {"id": "6b", "pillar": "6", "title": "valor de hoje", "tipo": TIPO_NUMERO},
    {"id": "6c", "pillar": "6", "title": "meta", "tipo": TIPO_NUMERO},
    {"id": "6d", "pillar": "6", "title": "em quanto tempo", "tipo": TIPO_DATA},
]

# ──────────────────────────── derivados ────────────────────────────
ITEM_IDS: list[str] = [d["id"] for d in ITEM_DEFS]
ITEMS_BY_ID: dict[str, dict[str, str]] = {d["id"]: d for d in ITEM_DEFS}
ITEMS_BY_PILLAR: dict[str, list[dict[str, str]]] = {
    p["id"]: [d for d in ITEM_DEFS if d["pillar"] == p["id"]] for p in PILLAR_DEFS
}
PILLARS_BY_ID: dict[str, dict[str, str]] = {p["id"]: p for p in PILLAR_DEFS}
TOTAL_ITEMS: int = len(ITEM_DEFS)

# ──────────────────────────── o corte da fase 2 ────────────────────────────
# Cobertura mínima para o PRD poder ser aprovado e levar a descoberta ao Arquiteto.
MIN_COVERAGE = 0.85
# Nenhum pilar pode ficar abaixo disto (de 4 itens) por mais alta que seja a média.
MIN_PER_PILLAR = 2
ITEMS_PER_PILLAR = 4
# Teto de perguntas que uma rodada pode fazer (o resto é descartado por validate_questions).
MAX_QUESTIONS_PER_ROUND = 8

# Respostas que a pessoa pode dar em vez de responder de fato. A comparação é por prefixo da
# resposta já com ``strip()`` e em minúsculas; a versão sem acento também vale.
UNKNOWN_ANSWERS: tuple[str, ...] = ("não sei", "nao sei")
DECIDE_ANSWERS: tuple[str, ...] = ("decida por mim",)

# ``porque`` padrão de um item que a pessoa delegou: premissa exige motivo não vazio.
DECIDED_BY_US = "a pessoa respondeu 'Decida por mim': fica como premissa nossa"

# Título da seção que lista as lacunas no PRD liberado manualmente.
OPEN_ITEMS_TITLE = "## Perguntas em aberto"
# Títulos das seções que o servidor acrescenta ao PRD depois dos 6 pilares.
SCOPE_TITLE = "## Escopo"
OUT_OF_SCOPE_TITLE = "## Fora de escopo"
ASSUMPTIONS_TITLE = "## Premissas assumidas"
# Os itens da rubrica que descrevem o escopo (o que o usuário passa a fazer e por onde entra)
# e o que fica de fora. As seções saem das RESPOSTAS gravadas destes itens, não do modelo.
SCOPE_ITEMS: tuple[str, ...] = ("5a", "5b")
OUT_OF_SCOPE_ITEMS: tuple[str, ...] = ("5c",)
_EMPTY_SECTION = "(a preencher)"
_NO_QUESTION = "(ainda sem pergunta registrada)"
_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y")


# ──────────────────────────── utilidades internas ────────────────────────────
def _text(value: Any) -> str:
    """Texto limpo de um valor que pode vir como enum, None ou número."""
    if value is None:
        return ""
    return str(getattr(value, "value", value)).strip()


def _as_mapping(value: Any) -> dict[str, Any]:
    """Registro do scorecard como dict, aceitando dict ou modelo pydantic."""
    if isinstance(value, Mapping):
        return dict(value)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dict(dump())
        except Exception:
            return {}
    return {}


def _raw_by_item(raw: Any) -> dict[str, dict[str, Any]]:
    """Indexa por ``item`` o scorecard cru (lista de registros ou mapa item → registro)."""
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            entry = _as_mapping(value)
            if not entry and isinstance(value, str):
                entry = {"estado": value}
            item = _text(entry.get("item")) or _text(key)
            if item:
                out.setdefault(item, entry)
        return out
    if isinstance(raw, (list, tuple)):
        for value in raw:
            entry = _as_mapping(value)
            item = _text(entry.get("item"))
            if item:
                out.setdefault(item, entry)
    return out


def _matches(answer: str, prefixes: Sequence[str]) -> bool:
    cleaned = answer.strip().lower()
    return any(cleaned.startswith(prefix) for prefix in prefixes)


def is_unknown_answer(answer: str) -> bool:
    """A pessoa respondeu "Não sei" (com ou sem acento)?"""
    return _matches(_text(answer), UNKNOWN_ANSWERS)


def is_decide_answer(answer: str) -> bool:
    """A pessoa delegou a decisão ("Decida por mim")?"""
    return _matches(_text(answer), DECIDE_ANSWERS)


# ──────────────────────────── validação de valores ────────────────────────────
def parse_value(tipo: str, texto: str) -> bool:
    """A resposta ``texto`` serve para um item de tipo ``tipo``?

    ``numero`` precisa converter para float (vírgula decimal é aceita) e ``data`` precisa
    casar com ``aaaa-mm-dd`` ou ``dd/mm/aaaa``. Os demais tipos só exigem texto não vazio.
    Nada aqui depende do que o modelo afirmou: é só o valor gravado no banco.
    """
    value = _text(texto)
    if not value:
        return False
    kind = _text(tipo)
    if kind == TIPO_NUMERO:
        try:
            float(value.replace(",", "."))
        except ValueError:
            return False
        return True
    if kind == TIPO_DATA:
        for fmt in _DATE_FORMATS:
            try:
                datetime.strptime(value, fmt)
            except ValueError:
                continue
            return True
        return False
    return True


# ──────────────────────────── normalização do scorecard ────────────────────────────
def _entry(definition: Mapping[str, str], raw: Mapping[str, Any], answer: str,
           asked: bool) -> dict[str, str]:
    """Um registro validado, aplicando as regras determinísticas do módulo."""
    estado = _text(raw.get("estado")).lower()
    if estado not in VALID_STATES:
        estado = ABERTO
    porque = _text(raw.get("porque"))
    answer = _text(answer)
    if is_unknown_answer(answer):
        estado, porque = ABERTO, ""
    elif is_decide_answer(answer):
        estado, porque = PREMISSA, porque or DECIDED_BY_US
    elif estado == RESPONDIDO and not parse_value(definition["tipo"], answer):
        # O modelo pode dizer "respondido" à vontade: sem resposta pareada ao item (ou com
        # valor que o tipo não aceita) o item continua aberto.
        estado, porque = ABERTO, ""
    if estado in (PREMISSA, NAO_SE_APLICA) and not porque:
        estado = ABERTO
    if asked:
        # Item perguntado de novo nesta rodada: volta a aberto e perde o motivo antigo.
        estado, porque = ABERTO, ""
    if estado == ABERTO:
        porque = ""
    return {
        "item": definition["id"],
        "pilar": definition["pillar"],
        "titulo": definition["title"],
        "tipo": definition["tipo"],
        "estado": estado,
        "porque": porque,
    }


def normalize(raw_scorecard: Any, answers_by_item: Mapping[str, str] | None = None,
              asked_now: Iterable[str] = ()) -> list[dict[str, str]]:
    """Devolve SEMPRE os 24 registros, na ordem de ``ITEM_DEFS``, já validados.

    ``raw_scorecard`` é o que o modelo mandou (lista de registros ou mapa item → registro);
    ``answers_by_item`` é o vínculo que veio do BANCO (pergunta gravada → resposta da pessoa)
    e ``asked_now`` são os itens perguntados de novo nesta rodada.
    """
    raw = _raw_by_item(raw_scorecard)
    answers = {_text(key): _text(value) for key, value in dict(answers_by_item or {}).items()}
    asked = {_text(item) for item in (asked_now or ())}
    return [
        _entry(definition, raw.get(definition["id"], {}), answers.get(definition["id"], ""),
               definition["id"] in asked)
        for definition in ITEM_DEFS
    ]


# ──────────────────────────── cálculo (só no servidor) ────────────────────────────
def closed_items(entries: Sequence[Mapping[str, Any]]) -> int:
    """Quantos itens estão fechados (respondido + premissa + nao_se_aplica)."""
    return sum(1 for entry in entries if _text(entry.get("estado")) in CLOSED_STATES)


def coverage(entries: Sequence[Mapping[str, Any]]) -> float:
    """Cobertura do PRD: fechados / 24. É a ÚNICA fonte da porcentagem da descoberta."""
    if not TOTAL_ITEMS:
        return 0.0
    return closed_items(entries) / TOTAL_ITEMS


def pillar_scores(entries: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Itens fechados por pilar (todos os 6 pilares aparecem, mesmo zerados)."""
    scores = {pillar["id"]: 0 for pillar in PILLAR_DEFS}
    for entry in entries:
        item = ITEMS_BY_ID.get(_text(entry.get("item")))
        if item is None:
            continue
        if _text(entry.get("estado")) in CLOSED_STATES:
            scores[item["pillar"]] = scores.get(item["pillar"], 0) + 1
    return scores


def is_ready(entries: Sequence[Mapping[str, Any]]) -> bool:
    """O PRD atingiu o corte da fase 2: ≥ 85% e nenhum pilar abaixo de 2 de 4."""
    scores = pillar_scores(entries)
    if not scores:
        return False
    return coverage(entries) >= MIN_COVERAGE and min(scores.values()) >= MIN_PER_PILLAR


def weak_pillars(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Pilares abaixo de ``MIN_PER_PILLAR``, para a mensagem do 409 e para o prompt."""
    scores = pillar_scores(entries)
    return [
        {"pilar": pillar["id"], "titulo": pillar["title"], "fechados": scores.get(pillar["id"], 0)}
        for pillar in PILLAR_DEFS
        if scores.get(pillar["id"], 0) < MIN_PER_PILLAR
    ]


def open_entries(entries: Sequence[Mapping[str, Any]],
                 questions_by_item: Mapping[str, str] | None = None) -> list[dict[str, str]]:
    """Os itens ainda ``aberto``, com a última pergunta feita para cada um."""
    asked = {_text(key): _text(value) for key, value in dict(questions_by_item or {}).items()}
    out: list[dict[str, str]] = []
    for entry in entries:
        if _text(entry.get("estado")) != ABERTO:
            continue
        item_id = _text(entry.get("item"))
        definition = ITEMS_BY_ID.get(item_id)
        if definition is None:
            continue
        out.append({
            "item": item_id,
            "pilar": definition["pillar"],
            "titulo": definition["title"],
            "ultima_pergunta": asked.get(item_id, ""),
        })
    return out


# ──────────────────────────── validação das perguntas ────────────────────────────
def validate_questions(raw: Any, entries: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """Filtra as perguntas da resposta do modelo e devolve só as utilizáveis.

    Só passa pergunta com ``item`` da rubrica e ``texto`` não vazio; tipo ausente ou inválido
    cai para o ``tipo`` do próprio item; ``escolha`` sem ``opcoes`` é descartada; ids repetidos
    ficam só na primeira ocorrência e a lista é cortada em ``MAX_QUESTIONS_PER_ROUND``.

    ``entries`` é o scorecard validado desta rodada: ele entra para manter a assinatura
    estável e permitir inspecionar o estado atual, mas NENHUMA pergunta é descartada por causa
    do estado — reperguntar um item fechado é permitido (ele volta a ``aberto``).
    """
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in raw:
        question = _as_mapping(value)
        if not question and isinstance(value, str):
            continue
        item = _text(question.get("item"))
        if item not in ITEMS_BY_ID or item in seen:
            continue
        texto = _text(question.get("texto"))
        if not texto:
            continue
        tipo = _text(question.get("tipo")).lower()
        if tipo not in QUESTION_TYPES:
            tipo = ITEMS_BY_ID[item]["tipo"]
        opcoes = [_text(o) for o in (question.get("opcoes") or []) if _text(o)]
        if tipo == TIPO_ESCOLHA and not opcoes:
            continue
        seen.add(item)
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


# ──────────────────────────── markdown do PRD ────────────────────────────
def _sections_by_key(sections: Any) -> dict[str, str]:
    if not isinstance(sections, Mapping):
        return {}
    return {_text(key).lower(): _text(value) for key, value in sections.items()}


def _section_text(sections: Mapping[str, str], pillar: Mapping[str, str]) -> str:
    for key in (pillar["section"], pillar["title"], pillar["id"], f"pilar {pillar['id']}"):
        text = sections.get(_text(key).lower(), "")
        if text:
            return text
    return _EMPTY_SECTION


def open_items_markdown(open_items: Iterable[Mapping[str, Any]]) -> str:
    """Seção 'Perguntas em aberto' (uma linha por item), ou '' quando não há lacuna."""
    lines = [
        f"- {_text(item.get('item'))} — {_text(item.get('titulo'))}: "
        f"{_text(item.get('ultima_pergunta')) or _NO_QUESTION}"
        for item in (open_items or [])
    ]
    if not lines:
        return ""
    return OPEN_ITEMS_TITLE + "\n\n" + "\n".join(lines) + "\n"


def scope_markdown(answers_by_item: Mapping[str, str] | None, items: Sequence[str],
                   title: str) -> str:
    """Uma seção de escopo (ou de fora de escopo) montada a partir das RESPOSTAS gravadas.

    Cada item de ``items`` que tenha resposta vira a linha ``- <item> — <título>: <resposta>``,
    com o título vindo de ``ITEMS_BY_ID`` (o texto do modelo não entra aqui). Quando nenhum dos
    itens tem resposta, o corpo da seção cai em ``_EMPTY_SECTION`` — a seção existe sempre, para
    o escopo combinado não sumir do documento.
    """
    answers = {_text(key): _text(value) for key, value in dict(answers_by_item or {}).items()}
    lines: list[str] = []
    for item_id in (items or ()):
        definition = ITEMS_BY_ID.get(_text(item_id))
        if definition is None:
            continue
        answer = answers.get(definition["id"], "")
        if not answer:
            continue
        lines.append(f"- {definition['id']} — {definition['title']}: {answer}")
    body = "\n".join(lines) if lines else _EMPTY_SECTION
    return _text(title) + "\n\n" + body + "\n"


def assumptions(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """As premissas que o agente assumiu, na ordem de ``ITEM_DEFS``.

    São os registros do scorecard JÁ VALIDADO com ``estado`` em ``premissa`` ou
    ``nao_se_aplica`` — os dois estados de ``CLOSED_STATES`` que fecham o item sem resposta da
    pessoa. Cada um devolve ``{item, titulo, estado, porque}``, com o ``porque`` que
    ``normalize`` já exigiu não vazio.
    """
    by_item: dict[str, dict[str, Any]] = {}
    for value in (entries or ()):
        entry = _as_mapping(value)
        item = _text(entry.get("item"))
        if item:
            by_item.setdefault(item, entry)
    out: list[dict[str, str]] = []
    for definition in ITEM_DEFS:
        entry = by_item.get(definition["id"])
        if entry is None:
            continue
        estado = _text(entry.get("estado")).lower()
        if estado not in (PREMISSA, NAO_SE_APLICA):
            continue
        out.append({
            "item": definition["id"],
            "titulo": definition["title"],
            "estado": estado,
            "porque": _text(entry.get("porque")),
        })
    return out


def assumptions_markdown(entries: Sequence[Mapping[str, Any]]) -> str:
    """Seção 'Premissas assumidas' (uma linha por premissa), ou '' quando não há nenhuma."""
    rows = assumptions(entries)
    if not rows:
        return ""
    lines = [f"- {row['item']} — {row['titulo']} ({row['estado']}): {row['porque']}"
             for row in rows]
    return ASSUMPTIONS_TITLE + "\n\n" + "\n".join(lines) + "\n"


def prd_markdown(sections: Any, open_items: Iterable[Mapping[str, Any]] = (),
                 answers_by_item: Mapping[str, str] | None = None,
                 entries: Sequence[Mapping[str, Any]] = ()) -> str:
    """Monta o markdown do PRD: um ``## <section>`` por pilar, na ordem de ``PILLAR_DEFS``.

    Seção que o modelo não mandou vira ``(a preencher)``. Depois dos 6 pilares entram SEMPRE
    'Escopo' e 'Fora de escopo', derivados das respostas de ``answers_by_item`` (o vínculo
    pergunta↔item que veio do banco) para os itens de ``SCOPE_ITEMS``/``OUT_OF_SCOPE_ITEMS``.

    Com ``open_items``, a seção 'Perguntas em aberto' é acrescentada em seguida — é o registro
    das lacunas quando a pessoa libera o PRD manualmente abaixo do corte. Por fim, havendo
    premissa no scorecard validado (``entries``), entra 'Premissas assumidas' com o porquê de
    cada uma. A ordem dos títulos no documento é sempre esta.
    """
    data = _sections_by_key(sections)
    blocks = [f"## {pillar['section']}\n\n{_section_text(data, pillar)}" for pillar in PILLAR_DEFS]
    markdown = "\n\n".join(blocks) + "\n"
    for extra in (scope_markdown(answers_by_item, SCOPE_ITEMS, SCOPE_TITLE),
                  scope_markdown(answers_by_item, OUT_OF_SCOPE_ITEMS, OUT_OF_SCOPE_TITLE),
                  open_items_markdown(open_items),
                  assumptions_markdown(entries)):
        if extra:
            markdown += "\n" + extra
    return markdown
