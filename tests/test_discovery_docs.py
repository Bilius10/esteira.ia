"""Revisão dos documentos da descoberta: a edição à mão do PRD e do ADR em ``adr_revisao``.

Cada teste aqui prova uma regra do **servidor** por trás da tela ``#/descobertas/:id/documentos``,
nunca uma afirmação do modelo nem um cálculo do cliente: a versão nova que a edição manual cria,
a versão anterior que fica guardada intacta, o texto da pessoa que sobrevive a mais uma rodada
de agente, a aprovação que carimba os DOIS documentos e o nome ``docs/adr/NNNN-<slug>.md`` que
chega pronto no detalhe.

Os dublês e os helpers são os mesmos de ``tests/test_discovery_adr.py`` (o 6º agente vem de
``tests/conftest.py``), e o registro em memória das descobertas é esvaziado pela fixture
``autouse`` daqui.
"""
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import database
from app.main import app
from app.processes import adr_rubric, discoveries, prd_rubric
from tests.conftest import (
    ADR_QUESTION,
    ADR_SECTIONS,
    architect_payload,
    default_connection,
)

# Um conflito com o PRD: dúvida de PRODUTO que o Arquiteto NÃO pode perguntar.
CONFLITO = {
    "pilar": "5",
    "descricao": "o PRD não diz se o checkout novo aceita pagamento parcelado",
    "pergunta": "o parcelamento entra agora ou fica para depois?",
}

# O texto que a PESSOA escreve em cada painel da tela de revisão.
_CORPO_DO_PRD = "Problema escrito à mão no painel do PRD, com as palavras da pessoa."
_PRD_A_MAO = (
    f"## Problema\n\n{_CORPO_DO_PRD}\n\n"
    "## Escopo\n\n- 5a — o que o usuário passa a fazer: exportar em um clique\n"
)
_CORPO_DO_ADR = "Contexto escrito à mão no painel do ADR, com as palavras da pessoa."
_ADR_A_MAO = (
    "---\nstatus: proposta\ndate: 2020-01-01\n---\n\n"
    f"## Contexto e problema\n\n{_CORPO_DO_ADR}\n\n"
    "## Decisão\n\nSeguir com o serviço separado, do jeito que a pessoa escreveu.\n\n"
    "## Mais informações\n\nPRD v2 e os trechos que a pessoa citou.\n"
)


@pytest.fixture
def client():
    return TestClient(app)              # sem "with": o startup do servidor não roda


@pytest.fixture(autouse=True)
def clean_discoveries():
    """O registro em memória das descobertas começa e termina vazio em cada teste."""
    discoveries.DISCOVERIES.clear()
    yield
    discoveries.DISCOVERIES.clear()


# ──────────────────────────── helpers ────────────────────────────
def _body(**over):
    """Corpo de ``DiscoveryRequest``, já com o repositório que vira o clone só leitura."""
    return {"title": "Checkout novo", "description": "ideia vaga",
            "repo_url": "https://github.com/acme/api", **over}


def _create(client, **over):
    response = client.post("/api/discoveries", json=_body(**over))
    assert response.status_code == 201, response.text
    return response.json()


def _started(client, **over):
    """Descoberta criada com conexão e iniciada: em ``prd_entrevista``, com a rodada 1 aberta."""
    over.setdefault("connection_id", default_connection()["id"])
    created = _create(client, **over)
    response = client.post(f"/api/discoveries/{created['id']}/start")
    assert response.status_code == 200, response.text
    return response.json()["discovery"]


def _answer(client, discovery_id, n, *answers, notes=""):
    return client.post(f"/api/discoveries/{discovery_id}/rounds/{n}/answers",
                       json={"answers": list(answers) or ["porque sim"], "notes": notes})


def _round(client, discovery_id, n):
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    return next(r for r in detail["rounds"] if r["n"] == n)


def _valor(question):
    """Uma resposta que o tipo da pergunta aceita (o servidor só fecha o que converte)."""
    tipo = question["tipo"]
    if tipo == "numero":
        return "42"
    if tipo == "data":
        return "2026-12-31"
    if tipo == "escolha":
        return (question["opcoes"] or ["A"])[0]
    return f"resposta do item {question['item']}"


def _ate_o_prd(client, **over):
    """Leva a descoberta até ``prd_revisao`` NO CORTE, pronta para a aprovação do PRD."""
    discovery_id = _started(client, **over)["id"]
    questions = _round(client, discovery_id, 1)["questions"]
    body = _answer(client, discovery_id, 1, *[_valor(q) for q in questions]).json()
    assert body["discovery"]["status"] == "prd_revisao"
    assert body["discovery"]["prd_ready"] is True
    return discovery_id


def _aprova_prd(client, discovery_id, **over):
    """Aprova o PRD — é isto que chama o Arquiteto e abre a rodada 1 do ADR."""
    return client.put(f"/api/discoveries/{discovery_id}/docs/prd",
                      json={"content": "# PRD final", "approve": True, **over})


def _ate_o_adr(client, **over):
    """Leva a descoberta até ``adr_entrevista``, com a rodada 2 (a 1ª do ADR) aberta."""
    discovery_id = _ate_o_prd(client, **over)
    response = _aprova_prd(client, discovery_id)
    assert response.status_code == 200, response.text
    assert response.json()["discovery"]["status"] == "adr_entrevista"
    return discovery_id


def _ate_a_revisao(client, **over):
    """Leva a descoberta até ``adr_revisao``: é a fase da tela de revisão dos documentos."""
    discovery_id = _ate_o_adr(client, **over)
    body = _answer(client, discovery_id, 2, "postgres, o mesmo de hoje").json()
    assert body["discovery"]["status"] == "adr_revisao"
    assert body["discovery"]["adr_ready"] is True
    return discovery_id


def _write(client, discovery_id, kind, **body):
    return client.put(f"/api/discoveries/{discovery_id}/docs/{kind}", json=body)


def _docs(discovery_id):
    """Os documentos gravados como ``(kind, version)``, na ordem do banco."""
    return [(d["kind"], d["version"]) for d in database.list_discovery_docs(discovery_id)]


def _adr_markdown(discovery_id):
    return database.get_discovery_doc(discovery_id, "adr")["markdown"]


# ──────────── 1. a edição manual do PRD grava uma versão nova ────────────
def test_edicao_manual_do_prd_cria_a_versao_2_e_guarda_a_1(client, agents):
    """``{content, manual: true}`` em ``adr_revisao``: nasce a v2 marcada, a v1 fica intacta."""
    discovery_id = _ate_a_revisao(client)
    antes = database.get_discovery_doc(discovery_id, "prd")
    assert antes["version"] == 1 and antes["manual_at"] is None and antes["approved_at"]
    chamadas = agents.names().count("architect")

    response = _write(client, discovery_id, "prd", content=_PRD_A_MAO, manual=True)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    doc = body["doc"]
    assert (doc["kind"], doc["version"]) == ("prd", 2)
    assert doc["manual_at"] and doc["approved_at"] is None
    assert doc["markdown"] == _PRD_A_MAO

    # A versão corrente é a da pessoa; a anterior continua guardada com o texto do agente.
    corrente = database.get_discovery_doc(discovery_id, "prd")
    assert corrente["version"] == 2 and corrente["markdown"] == _PRD_A_MAO
    guardada = database.get_discovery_doc(discovery_id, "prd", 1)
    assert guardada["markdown"] == antes["markdown"] and guardada["manual_at"] is None
    assert _docs(discovery_id) == [("adr", 1), ("prd", 1), ("prd", 2)]

    # Editar à mão NÃO aprova, não muda o status e não chama o Arquiteto de novo.
    assert body["discovery"]["status"] == "adr_revisao"
    assert database.get_discovery(discovery_id)["status"] == "adr_revisao"
    assert agents.names().count("architect") == chamadas

    # É do detalhe que a tela lê a marca 'editado à mão · v2'.
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    painel = max((d for d in detail["docs"] if d["kind"] == "prd"), key=lambda d: d["version"])
    assert painel["version"] == 2 and painel["manual_at"]


# ──────────── 2. escrever o PRD fora da edição manual ────────────
def test_prd_em_adr_revisao_sem_manual_e_409_e_em_adr_entrevista_tambem(client, agents):
    discovery_id = _ate_a_revisao(client)
    recusa = _write(client, discovery_id, "prd", content=_PRD_A_MAO)
    assert recusa.status_code == 409
    assert recusa.json()["detail"] == (
        "o PRD desta descoberta já foi aprovado: marque a edição manual para gravar uma "
        "versão nova do documento")
    # Nada foi gravado: o PRD continua só com a versão aprovada do agente.
    assert _docs(discovery_id) == [("adr", 1), ("prd", 1)]
    assert database.get_discovery_doc(discovery_id, "prd")["markdown"] != _PRD_A_MAO
    assert database.get_discovery(discovery_id)["status"] == "adr_revisao"

    # Na entrevista do ADR o PRD continua fechado para escrita, COM ou SEM a marca manual.
    outra = _ate_o_adr(client)
    for corpo in ({"content": _PRD_A_MAO}, {"content": _PRD_A_MAO, "manual": True}):
        recusa = _write(client, outra, "prd", **corpo)
        assert recusa.status_code == 409, corpo
        assert "adr_entrevista" in recusa.json()["detail"]
    assert _docs(outra) == [("adr", 1), ("prd", 1)]


# ──────────── 3. a edição manual do ADR ────────────
def test_edicao_manual_do_adr_cria_versao_nova_preservando_a_anterior(client, agents):
    discovery_id = _ate_a_revisao(client)
    antes = database.get_discovery_doc(discovery_id, "adr")
    assert antes["version"] == 1 and antes["manual_at"] is None

    response = _write(client, discovery_id, "adr", content=_ADR_A_MAO, manual=True)
    assert response.status_code == 200, response.text
    doc = response.json()["doc"]
    assert (doc["kind"], doc["version"]) == ("adr", 2)
    assert doc["manual_at"] and doc["approved_at"] is None
    assert doc["markdown"] == _ADR_A_MAO
    assert response.json()["discovery"]["status"] == "adr_revisao"
    guardada = database.get_discovery_doc(discovery_id, "adr", 1)
    assert guardada["markdown"] == antes["markdown"] and guardada["manual_at"] is None

    # Uma segunda edição à mão sobe para a v3 e guarda a v2 como estava.
    outra = _write(client, discovery_id, "adr", content=_ADR_A_MAO + "\nMais uma linha.\n",
                   manual=True)
    assert outra.status_code == 200, outra.text
    assert outra.json()["doc"]["version"] == 3
    assert database.get_discovery_doc(discovery_id, "adr", 2)["markdown"] == _ADR_A_MAO
    assert _docs(discovery_id) == [("adr", 1), ("adr", 2), ("adr", 3), ("prd", 1)]


# ──────────── 4. o texto da pessoa sobrevive às rodadas do agente ────────────
def test_o_prd_editado_a_mao_sobrevive_a_uma_rodada_do_agente(client, agents):
    """Editado à mão, aprovado, conflito reaberto e mais uma rodada: o texto continua de pé."""
    discovery_id = _ate_o_prd(client)
    manual = _write(client, discovery_id, "prd", content=_PRD_A_MAO, manual=True)
    assert manual.status_code == 200, manual.text
    assert manual.json()["doc"]["version"] == 2 and manual.json()["doc"]["manual_at"]

    # Aprovar depois NÃO apaga a marca: o UPDATE não toca em ``manual_at``.
    aprovado = _aprova_prd(client, discovery_id, content=_PRD_A_MAO)
    assert aprovado.status_code == 200, aprovado.text
    assert aprovado.json()["discovery"]["status"] == "adr_entrevista"
    prd = database.get_discovery_doc(discovery_id, "prd")
    assert prd["version"] == 2 and prd["manual_at"] and prd["approved_at"]

    # Um conflito com o PRD reabre o pilar e traz uma rodada NOVA do agente de Produto.
    agents.answers["architect"] = lambda prompt: architect_payload(
        conflitos=[dict(CONFLITO)], perguntas=[dict(ADR_QUESTION)])
    assert _answer(client, discovery_id, 2, "resposta técnica").status_code == 200
    reaberto = client.post(f"/api/discoveries/{discovery_id}/conflicts",
                           json={"pilar": CONFLITO["pilar"], "decisao": "reabrir"})
    assert reaberto.status_code == 200, reaberto.text
    assert reaberto.json()["discovery"]["status"] == "prd_entrevista"
    aberta = reaberto.json()["round"]
    chamadas = len(agents.prompts("product"))

    respondida = _answer(client, discovery_id, aberta["n"],
                         *[_valor(q) for q in aberta["questions"]])
    assert respondida.status_code == 200, respondida.text
    # A rodada do agente aconteceu de verdade...
    assert len(agents.prompts("product")) == chamadas + 1
    # ...e mesmo assim o PRD corrente continua sendo o texto da pessoa, na mesma versão.
    corrente = database.get_discovery_doc(discovery_id, "prd")
    assert corrente["version"] == 2 and corrente["markdown"] == _PRD_A_MAO
    assert _CORPO_DO_PRD in corrente["markdown"]
    assert _docs(discovery_id) == [("adr", 1), ("prd", 1), ("prd", 2)]


def test_o_adr_editado_a_mao_sobrevive_a_decisao_do_conflito(client, agents):
    """Decidir um conflito só acrescenta a linha em 'Mais informações': o corpo é preservado."""
    discovery_id = _ate_o_adr(client)
    agents.answers["architect"] = lambda prompt: architect_payload(
        conflitos=[dict(CONFLITO)], perguntas=[dict(ADR_QUESTION)])
    assert _answer(client, discovery_id, 2, "resposta técnica").status_code == 200
    assert database.get_discovery(discovery_id)["status"] == "adr_entrevista"
    # A versão do agente, que fica guardada, é o MADR montado a partir do card.
    assert ADR_SECTIONS["decisao"] in _adr_markdown(discovery_id)

    manual = _write(client, discovery_id, "adr", content=_ADR_A_MAO, manual=True)
    assert manual.status_code == 200, manual.text
    assert manual.json()["doc"]["version"] == 2 and manual.json()["doc"]["manual_at"]

    decidido = client.post(f"/api/discoveries/{discovery_id}/conflicts",
                          json={"pilar": CONFLITO["pilar"], "decisao": "aceitar"})
    assert decidido.status_code == 200, decidido.text

    doc = database.get_discovery_doc(discovery_id, "adr")
    # Decidir não infla a versão nem apaga a marca da edição manual.
    assert doc["version"] == 2 and doc["manual_at"]
    # O corpo da pessoa fica inteiro...
    assert _CORPO_DO_ADR in doc["markdown"]
    assert "PRD v2 e os trechos que a pessoa citou." in doc["markdown"]
    assert "Seguir com o serviço separado, do jeito que a pessoa escreveu." in doc["markdown"]
    # ...e o documento NÃO é remontado a partir do card do agente.
    assert ADR_SECTIONS["decisao"] not in doc["markdown"]
    assert ADR_SECTIONS["contexto"] not in doc["markdown"]
    # Só a linha da decisão entra, com o cabeçalho MADR reescrito pelo servidor.
    assert "o usuário escolheu aceitar e seguir" in doc["markdown"]
    assert CONFLITO["descricao"] in doc["markdown"]
    assert doc["markdown"].startswith(f"---\nstatus: proposta\ndate: {date.today().isoformat()}")
    # A versão anterior continua guardada com o MADR do agente.
    assert ADR_SECTIONS["decisao"] in database.get_discovery_doc(discovery_id, "adr", 1)["markdown"]


# ──────────── 5. 'Aprovar e quebrar' ────────────
def test_aprovar_e_quebrar_carimba_os_dois_documentos_sem_inflar_o_prd(client, agents):
    discovery_id = _ate_a_revisao(client)
    manual = _write(client, discovery_id, "prd", content=_PRD_A_MAO, manual=True)
    assert manual.status_code == 200, manual.text
    assert manual.json()["doc"]["version"] == 2
    assert manual.json()["doc"]["approved_at"] is None

    final = _write(client, discovery_id, "adr", content=_adr_markdown(discovery_id), approve=True)
    assert final.status_code == 200, final.text
    assert final.json()["doc"]["kind"] == "adr" and final.json()["doc"]["approved_at"]
    assert final.json()["discovery"]["status"] == "quebra"

    # O PRD é carimbado na PRÓPRIA versão corrente: a versão não sobe e o texto é o da pessoa.
    prd = database.get_discovery_doc(discovery_id, "prd")
    assert prd["version"] == 2 and prd["approved_at"] and prd["manual_at"]
    assert prd["markdown"] == _PRD_A_MAO
    assert _docs(discovery_id) == [("adr", 1), ("prd", 1), ("prd", 2)]
    # E o ADR fica como aceito, com o cabeçalho MADR do servidor.
    adr = database.get_discovery_doc(discovery_id, "adr")
    assert adr["version"] == 1 and adr["approved_at"]
    assert adr["markdown"].startswith("---\nstatus: aceita\n")
    # A quebra não espera por ninguém.
    assert final.json()["discovery"]["attention"] is None


# ──────────── 6. o nome do arquivo do ADR no detalhe ────────────
def test_o_detalhe_expoe_o_nome_do_arquivo_do_adr(client, agents):
    discovery_id = _ate_a_revisao(client)
    detail = client.get(f"/api/discoveries/{discovery_id}").json()
    assert re.match(r"^docs/adr/\d{4}-[a-z0-9-]+\.md$", detail["adr_filename"]), detail
    assert detail["adr_filename"] == "docs/adr/0001-checkout-novo.md"

    # Sem ADR gravado o nome ainda é válido (a reserva ``0001``): a tela nunca fica sem título.
    rascunho = _create(client)["id"]
    reserva = client.get(f"/api/discoveries/{rascunho}").json()["adr_filename"]
    assert re.match(r"^docs/adr/\d{4}-[a-z0-9-]+\.md$", reserva)
    assert database.adr_number(rascunho) == 0


# ──────────── 7. as regras puras do nome e do markdown do PRD ────────────
def test_slug_e_adr_filename_sao_deterministicos():
    assert adr_rubric.slug("Checkout novo") == "checkout-novo"
    assert adr_rubric.slug("Exportação do relatório!") == "exportacao-do-relatorio"
    assert adr_rubric.slug("Título com Acentuação, pontuação & espaços") == (
        "titulo-com-acentuacao-pontuacao-espacos")
    assert adr_rubric.slug("   Checkout    novo   ") == "checkout-novo"
    # Título que não deixa nada legível cai na reserva.
    for vazio in ("", "   ", "!!!", "--", None):
        assert adr_rubric.slug(vazio) == "adr", vazio
    # Corte em 60 caracteres, sem deixar hífen no fim.
    assert len(adr_rubric.slug("a" * 80)) == 60
    cortado = adr_rubric.slug("x" * 59 + " y")
    assert cortado == "x" * 59 and not cortado.endswith("-")

    assert adr_rubric.ADR_DIR == "docs/adr"
    assert adr_rubric.adr_filename(7, "Exportação do relatório!") == (
        "docs/adr/0007-exportacao-do-relatorio.md")
    assert adr_rubric.adr_filename(42, "Título") == "docs/adr/0042-titulo.md"
    assert adr_rubric.adr_filename(1234, "A") == "docs/adr/1234-a.md"
    # Número ausente, zerado ou fora de formato nunca gera nome inválido.
    assert adr_rubric.adr_filename(0, "Checkout novo") == "docs/adr/0001-checkout-novo.md"
    assert adr_rubric.adr_filename(None, "") == "docs/adr/0001-adr.md"
    assert adr_rubric.adr_filename("12", "A") == "docs/adr/0012-a.md"
    assert adr_rubric.adr_filename("isto não é número", "A") == "docs/adr/0001-a.md"


def test_prd_markdown_traz_escopo_fora_de_escopo_e_premissas():
    sections = {pillar["section"]: f"Texto de {pillar['section']}."
                for pillar in prd_rubric.PILLAR_DEFS}
    answers = {"5a": "exportar o relatório em um clique", "5b": "pela tela da tarefa",
               "5c": "e-mail e agendamento ficam fora"}
    entries = prd_rubric.normalize(
        [{"item": "3d", "estado": "premissa", "porque": "ninguém soube dizer"},
         {"item": "6b", "estado": "nao_se_aplica", "porque": "não existe medida hoje"}],
        answers)
    markdown = prd_rubric.prd_markdown(sections, answers_by_item=answers, entries=entries)

    # Escopo e fora de escopo saem das RESPOSTAS gravadas, com o título da rubrica.
    assert "- 5a — o que o usuário passa a fazer: exportar o relatório em um clique" in markdown
    assert "- 5b — por onde ele entra: pela tela da tarefa" in markdown
    assert "- 5c — o que fica fora: e-mail e agendamento ficam fora" in markdown
    # As premissas saem do scorecard JÁ VALIDADO, cada uma com o seu porquê.
    assert "- 3d — o que não se sabe (premissa): ninguém soube dizer" in markdown
    assert "- 6b — valor de hoje (nao_se_aplica): não existe medida hoje" in markdown

    # A ordem dos títulos no documento: os 6 pilares, escopo, fora de escopo e premissas.
    titulos = [f"## {p['section']}" for p in prd_rubric.PILLAR_DEFS] + [
        prd_rubric.SCOPE_TITLE, prd_rubric.OUT_OF_SCOPE_TITLE, prd_rubric.ASSUMPTIONS_TITLE]
    posicoes = [markdown.index(titulo) for titulo in titulos]
    assert posicoes == sorted(posicoes)

    # 'Perguntas em aberto' entra entre 'Fora de escopo' e 'Premissas assumidas'.
    com_lacuna = prd_rubric.prd_markdown(
        sections,
        open_items=[{"item": "1a", "titulo": "qual é a dor", "ultima_pergunta": "qual é a dor?"}],
        answers_by_item=answers, entries=entries)
    assert (com_lacuna.index(prd_rubric.OUT_OF_SCOPE_TITLE)
            < com_lacuna.index(prd_rubric.OPEN_ITEMS_TITLE)
            < com_lacuna.index(prd_rubric.ASSUMPTIONS_TITLE))


def test_prd_markdown_sem_resposta_e_sem_premissa_mantem_so_o_escopo():
    markdown = prd_rubric.prd_markdown({})
    # As duas seções de escopo existem SEMPRE, mesmo sem resposta nenhuma.
    assert prd_rubric.SCOPE_TITLE in markdown and prd_rubric.OUT_OF_SCOPE_TITLE in markdown
    assert "(a preencher)" in markdown
    # Sem premissa não há seção de premissas (nem seção vazia no documento).
    assert prd_rubric.ASSUMPTIONS_TITLE not in markdown
    assert prd_rubric.OPEN_ITEMS_TITLE not in markdown
    assert prd_rubric.assumptions([]) == []
    assert prd_rubric.assumptions_markdown([]) == ""


# ──────────── 8. a migração aditiva e o versionamento manual ────────────
def test_a_coluna_manual_at_e_aditiva_e_a_edicao_manual_sobe_a_versao(client):
    columns = [r["name"] for r in database._fetchall("PRAGMA table_info(discovery_docs)")]
    assert "manual_at" in columns and columns.count("manual_at") == 1
    # Nada do que já existia saiu: a migração é estritamente aditiva.
    for name in ("discovery_id", "kind", "version", "markdown", "approved_at", "created_at",
                 "updated_at"):
        assert name in columns, name

    discovery_id = _create(client)["id"]
    primeira = database.write_discovery_doc(discovery_id, "prd", "# v1 do agente")
    assert (primeira["version"], primeira["manual_at"]) == (1, None)

    segunda = database.write_discovery_doc(discovery_id, "prd", "# v2 à mão", manual=True)
    assert segunda["version"] == 2 and segunda["manual_at"]
    terceira = database.write_discovery_doc(discovery_id, "prd", "# v3 à mão", manual=True)
    assert terceira["version"] == 3 and terceira["manual_at"]

    # Cada versão guarda o markdown que tinha quando foi gravada.
    assert database.get_discovery_doc(discovery_id, "prd", 1)["markdown"] == "# v1 do agente"
    assert database.get_discovery_doc(discovery_id, "prd", 2)["markdown"] == "# v2 à mão"
    assert database.get_discovery_doc(discovery_id, "prd")["version"] == 3
    assert _docs(discovery_id) == [("prd", 1), ("prd", 2), ("prd", 3)]

    # A aprovação de carona carimba a corrente sem criar versão nova, e é idempotente.
    aprovada = database.approve_discovery_doc(discovery_id, "prd")
    assert aprovada["version"] == 3 and aprovada["approved_at"] and aprovada["manual_at"]
    de_novo = database.approve_discovery_doc(discovery_id, "prd")
    assert de_novo["approved_at"] == aprovada["approved_at"]
    assert _docs(discovery_id) == [("prd", 1), ("prd", 2), ("prd", 3)]
    # Documento que não existe não é inventado.
    assert database.approve_discovery_doc(discovery_id, "adr") is None
