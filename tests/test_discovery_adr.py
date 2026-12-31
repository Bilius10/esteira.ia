"""Fase 2 da descoberta assistida: o agente de Arquitetura, o clone só leitura e o ADR.

Cada teste aqui prova uma regra do **servidor**, nunca uma afirmação do modelo. O dublê do 6º
agente (``tests/conftest.py``) devolve seções, opções, perguntas, conflitos e trechos; quem
monta o MADR, conta as opções, descobre as seções vazias, valida os trechos contra o clone e
decide o avanço é ``app/processes/adr_rubric.py`` + ``app/processes/discoveries.py``.

O git é de verdade: o ``origin`` local da fixture é clonado por ``git_ops.clone_readonly``, e é
sobre esse clone que os testes conferem que **nenhuma branch nasce**, que o ``HEAD`` não anda,
que ele é reaproveitado entre as rodadas e que some ao fim da fase 2 e no DELETE.

O registro em memória das descobertas é do próprio módulo de descobertas: a fixture ``autouse``
daqui é quem esvazia ``DISCOVERIES`` antes e depois de cada teste.
"""
import re
import uuid
from datetime import date

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
import app.processes.git_ops as git_ops_mod
from app import database
from app.main import app
from app.pipeline.llm.errors import PermanentError
from app.processes import adr_rubric, discoveries, prd_rubric
from tests.conftest import (
    ADR_OPTIONS,
    ADR_QUESTION,
    ADR_SECTIONS,
    ViaRunAgent,
    architect_payload,
    default_connection,
    git,
)

# Um conflito com o PRD: dúvida de PRODUTO que o Arquiteto NÃO pode perguntar.
CONFLITO = {
    "pilar": "5",
    "descricao": "o PRD não diz se o checkout novo aceita pagamento parcelado",
    "pergunta": "o parcelamento entra agora ou fica para depois?",
}
# Os 4 itens do pilar em conflito: são exatamente eles que uma reabertura repergunta.
ITENS_DO_PILAR = [d["id"] for d in prd_rubric.ITEMS_BY_PILLAR[CONFLITO["pilar"]]]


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


def _adr_markdown(discovery_id):
    return database.get_discovery_doc(discovery_id, "adr")["markdown"]


# ──────────────── 1. a base cognitiva do 6º agente ────────────────
def test_base_do_agente_de_arquitetura_cita_as_ferramentas_e_o_clone_so_leitura():
    """O Arquiteto LÊ o repositório: a base dele cita Read/Grep/Glob e o clone só leitura."""
    text = (app_config.AGENTS_DIR / "architect" / "CLAUDE.md").read_text(encoding="utf-8")
    assert text.startswith("# Base Cognitiva — Agent 6: Architect")
    # É por este trecho que o provedor (e o dublê dos testes) acham o agente.
    assert "você é o **architect**" in text.lower()
    for tool in ("Read", "Grep", "Glob"):
        assert re.search(rf"\b{tool}\b", text), tool
    lower = text.lower()
    assert "só leitura" in lower
    # Dúvida de produto vira conflito, nunca pergunta.
    assert "conflitos" in lower and "dúvida de produto" in lower
    # As sete seções do MADR e o JSON de saída.
    for title in (d["title"] for d in adr_rubric.SECTION_DEFS):
        assert title in text, title
    for key in ("\"adr\"", "\"opcoes\"", "\"perguntas\"", "\"conflitos\"", "\"trechos\""):
        assert key in text, key


# ──────────────── 2 e 3. a rodada 1 do ADR e o prompt ────────────────
def test_aprovar_o_prd_abre_a_rodada_1_do_adr_com_uma_chamada(client, agents):
    discovery_id = _ate_o_prd(client)
    assert agents.names().count("architect") == 0

    approved = _aprova_prd(client, discovery_id).json()
    # UMA única chamada ao 6º agente na aprovação.
    assert agents.names().count("architect") == 1
    assert approved["discovery"]["status"] == "adr_entrevista"
    assert approved["discovery"]["current_round"] == 2
    assert approved["discovery"]["adr_ready"] is False

    # As perguntas do Arquiteto ficam GRAVADAS no banco, em questions_json.
    stored = database.get_discovery_round(discovery_id, 2)
    assert stored["phase"] == "adr"
    assert [q["texto"] for q in stored["questions"]] == [ADR_QUESTION["texto"]]
    assert stored["questions"][0]["item"] == ADR_QUESTION["item"]
    assert stored["answered_at"] is None

    # O ADR já nasce gravado como versão 1, ainda NÃO aprovada, no MADR do servidor.
    doc = database.get_discovery_doc(discovery_id, "adr")
    assert doc["version"] == 1 and doc["approved_at"] is None
    assert doc["markdown"].startswith("---\nstatus: proposta\ndate: ")


def test_o_prompt_da_rodada_traz_o_prd_o_escopo_e_o_repositorio(client, agents):
    discovery_id = _ate_o_adr(client)
    primeiro = agents.prompts("architect")[-1]
    assert "## A decisão a tomar" in primeiro and "Checkout novo" in primeiro
    assert "## PRD aprovado" in primeiro
    assert "## Escopo e fora de escopo" in primeiro
    assert "## Estrutura real do repositório" in primeiro
    assert "## Conteúdo dos arquivos-chave" in primeiro
    # A árvore é a do clone de verdade, não um texto inventado.
    assert "requirements.txt" in primeiro
    assert "## Perguntas e respostas das rodadas anteriores" in primeiro
    assert "(esta é a primeira rodada do ADR" in primeiro
    # As perguntas da fase de PRD NÃO entram no histórico do Arquiteto.
    assert "Sobre o item 1a" not in primeiro

    assert _answer(client, discovery_id, 2, "postgres, o mesmo de hoje").status_code == 200
    segundo = agents.prompts("architect")[-1]
    assert f"— pergunta: {ADR_QUESTION['texto']}" in segundo
    assert "resposta: postgres, o mesmo de hoje" in segundo
    assert "Sobre o item 1a" not in segundo


# ──────────────── 4, 5, 6 e 7. o clone só leitura ────────────────
def test_o_arquiteto_roda_com_ferramentas_e_com_o_clone(client, agents):
    discovery_id = _ate_o_adr(client)
    request = ViaRunAgent.requests[-1]
    assert request.no_tools is False
    assert request.workspace == app_config.WORKSPACES_DIR / discovery_id
    assert request.workspace.is_dir()
    assert "você é o **architect**" in request.system_prompt.lower()


def test_o_clone_e_so_leitura_e_reaproveitado_entre_as_rodadas(client, agents, monkeypatch):
    clones = []
    real = git_ops_mod.clone_readonly

    def counting(repo_url, dest, branch=None):
        clones.append(str(dest))
        return real(repo_url, dest, branch=branch)

    monkeypatch.setattr(git_ops_mod, "clone_readonly", counting)
    discovery_id = _ate_o_adr(client)
    clone = app_config.WORKSPACES_DIR / discovery_id

    assert clones == [str(clone)]
    head = git(clone, "rev-parse", "HEAD")
    # Nenhuma branch nova: só a base. E nenhuma alteração no diretório de trabalho.
    assert git(clone, "branch").splitlines() == ["* main"]
    assert git(clone, "status", "--porcelain") == ""

    assert _answer(client, discovery_id, 2, "resposta técnica").status_code == 200
    # A rodada seguinte REAPROVEITA o clone: nenhuma chamada nova a clone_readonly.
    assert clones == [str(clone)]
    assert git(clone, "rev-parse", "HEAD") == head
    assert git(clone, "branch").splitlines() == ["* main"]
    assert git(clone, "status", "--porcelain") == ""


def test_descoberta_sem_repositorio_roda_a_fase_2_sem_ferramenta(client, agents):
    discovery_id = _ate_o_prd(client, repo_url="")
    response = _aprova_prd(client, discovery_id)
    assert response.status_code == 200, response.text

    request = ViaRunAgent.requests[-1]
    assert request.no_tools is True
    assert request.workspace is None
    assert "você é o **architect**" in request.system_prompt.lower()
    assert not (app_config.WORKSPACES_DIR / discovery_id).exists()
    # A fase 2 acontece assim mesmo: a rodada do ADR foi aberta.
    assert database.get_discovery_round(discovery_id, 2)["phase"] == "adr"


def test_o_clone_some_no_fim_da_fase_2_e_no_delete(client, agents):
    discovery_id = _ate_o_adr(client)
    clone = app_config.WORKSPACES_DIR / discovery_id
    assert clone.is_dir()

    assert _answer(client, discovery_id, 2, "resposta técnica").status_code == 200
    final = client.put(f"/api/discoveries/{discovery_id}/docs/adr",
                       json={"content": _adr_markdown(discovery_id), "approve": True})
    assert final.status_code == 200, final.text
    assert final.json()["discovery"]["status"] == "quebra"
    assert not clone.exists()

    # E o DELETE leva o clone junto, mesmo com a fase 2 ainda em andamento.
    outra = _ate_o_adr(client)
    outro_clone = app_config.WORKSPACES_DIR / outra
    assert outro_clone.is_dir()
    assert client.delete(f"/api/discoveries/{outra}").status_code == 200
    assert not outro_clone.exists()
    assert not (app_config.RUNS_DIR / outra).exists()


# ──────────────── 8 e 9. o corte do ADR e o MADR ────────────────
def test_aprovar_o_adr_com_secao_obrigatoria_vazia_responde_409(client, agents):
    discovery_id = _ate_o_prd(client)
    incompleto = {k: v for k, v in ADR_SECTIONS.items() if k != "confirmacao"}
    agents.answers["architect"] = lambda prompt: architect_payload(adr=incompleto, perguntas=[])

    approved = _aprova_prd(client, discovery_id).json()
    # Sem pergunta e sem conflito a fase vai direto para a revisão do documento.
    assert approved["discovery"]["status"] == "adr_revisao"
    assert approved["discovery"]["adr_ready"] is False

    recusa = client.put(f"/api/discoveries/{discovery_id}/docs/adr",
                        json={"content": _adr_markdown(discovery_id), "approve": True})
    assert recusa.status_code == 409
    detail = recusa.json()["detail"]
    assert "Confirmação" in detail
    assert "Responda mais uma rodada" in detail
    # Nada foi aprovado e a descoberta continua onde estava.
    assert database.get_discovery(discovery_id)["status"] == "adr_revisao"
    assert database.get_discovery_doc(discovery_id, "adr")["approved_at"] is None


def test_aprovar_o_adr_sem_duas_opcoes_completas_responde_409(client, agents):
    # (a) uma opção só.
    uma_so = _ate_o_prd(client)
    agents.answers["architect"] = lambda prompt: architect_payload(
        opcoes=[dict(ADR_OPTIONS[0])], perguntas=[])
    assert _aprova_prd(client, uma_so).json()["discovery"]["status"] == "adr_revisao"

    recusa = client.put(f"/api/discoveries/{uma_so}/docs/adr",
                        json={"content": _adr_markdown(uma_so), "approve": True})
    assert recusa.status_code == 409
    assert "duas opções com prós e contras" in recusa.json()["detail"]
    assert database.get_discovery(uma_so)["status"] == "adr_revisao"
    assert database.get_discovery_doc(uma_so, "adr")["approved_at"] is None

    # (b) duas opções, mas uma delas sem contras: opção sem contras não conta.
    sem_contras = _ate_o_prd(client)
    opcoes = [dict(ADR_OPTIONS[0]), {**ADR_OPTIONS[1], "contras": []}]
    agents.answers["architect"] = lambda prompt: architect_payload(opcoes=opcoes, perguntas=[])
    assert _aprova_prd(client, sem_contras).json()["discovery"]["status"] == "adr_revisao"

    recusa = client.put(f"/api/discoveries/{sem_contras}/docs/adr",
                        json={"content": _adr_markdown(sem_contras), "approve": True})
    assert recusa.status_code == 409
    detail = recusa.json()["detail"]
    assert "duas opções com prós e contras" in detail
    assert ADR_OPTIONS[1]["titulo"] in detail
    assert database.get_discovery(sem_contras)["status"] == "adr_revisao"
    assert database.get_discovery_doc(sem_contras, "adr")["approved_at"] is None


def test_o_adr_aprovado_e_um_madr_montado_pelo_servidor(client, agents):
    discovery_id = _ate_o_adr(client)
    assert _answer(client, discovery_id, 2, "postgres mesmo").status_code == 200
    assert database.get_discovery(discovery_id)["status"] == "adr_revisao"

    final = client.put(f"/api/discoveries/{discovery_id}/docs/adr",
                       json={"content": _adr_markdown(discovery_id), "approve": True})
    assert final.status_code == 200, final.text
    assert final.json()["doc"]["approved_at"]

    markdown = _adr_markdown(discovery_id)
    # Cabeçalho MADR com o estado e a data do dia.
    assert markdown.startswith("---\nstatus: aceita\n")
    assert f"date: {date.today().isoformat()}" in markdown
    # As sete seções obrigatórias, na ordem do MADR.
    posicoes = [markdown.index(f"## {d['title']}") for d in adr_rubric.SECTION_DEFS]
    assert posicoes == sorted(posicoes)
    # As duas opções, cada uma com prós e contras.
    for option in ADR_OPTIONS:
        assert f"- **{option['titulo']}**" in markdown
        assert option["pros"][0] in markdown and option["contras"][0] in markdown
    assert "**Boas**" in markdown and "**Ruins**" in markdown


# ──────────────── 10, 11 e 12. o conflito com o PRD ────────────────
def test_conflito_segura_a_rodada_e_reabrir_volta_so_aquela_secao_do_prd(client, agents):
    discovery_id = _ate_o_adr(client)
    agents.answers["architect"] = lambda prompt: architect_payload(
        conflitos=[dict(CONFLITO)], perguntas=[dict(ADR_QUESTION)])

    body = _answer(client, discovery_id, 2, "resposta técnica").json()
    # A rodada fecha com o card, nenhuma rodada nova abre e a fase NÃO avança.
    assert body["discovery"]["status"] == "adr_entrevista"
    assert body["discovery"]["current_round"] is None
    assert [r["n"] for r in database.list_discovery_rounds(discovery_id)] == [1, 2]
    [conflito] = body["discovery"]["adr_conflitos"]
    assert conflito["pilar"] == CONFLITO["pilar"] and conflito["secao"] == "Solução"
    assert conflito["descricao"] == CONFLITO["descricao"] and conflito["decisao"] == ""
    # As perguntas desta rodada ficam guardadas esperando a decisão da pessoa.
    card = database.get_discovery_round(discovery_id, 2)["scorecard"]
    assert [q["texto"] for q in card["perguntas_pendentes"]] == [ADR_QUESTION["texto"]]

    ctx = discoveries.DISCOVERIES[discovery_id]
    antes = dict(discoveries._answers_by_item(ctx.rounds))
    assert antes                                   # as respostas da fase 1 estão gravadas

    response = client.post(f"/api/discoveries/{discovery_id}/conflicts",
                           json={"pilar": CONFLITO["pilar"], "decisao": "reabrir"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ok"] is True
    assert data["discovery"]["status"] == "prd_entrevista"
    assert data["discovery"]["adr_conflitos"] == []
    assert data["round"]["phase"] == "prd"
    # Exatamente os 4 itens do pilar em conflito, e só eles.
    assert [q["item"] for q in data["round"]["questions"]] == ITENS_DO_PILAR

    # Nada das outras seções foi apagado: as respostas gravadas continuam no banco.
    ctx = discoveries.DISCOVERIES[discovery_id]
    assert dict(discoveries._answers_by_item(ctx.rounds)) == antes
    # E a escolha fica registrada no próprio ADR.
    markdown = _adr_markdown(discovery_id)
    assert "o usuário escolheu reabrir a seção" in markdown
    assert CONFLITO["descricao"] in markdown


def test_aceitar_o_conflito_segue_no_arquiteto_sem_chamar_o_modelo(client, agents):
    discovery_id = _ate_o_adr(client)
    agents.answers["architect"] = lambda prompt: architect_payload(
        conflitos=[dict(CONFLITO)], perguntas=[dict(ADR_QUESTION)])
    assert _answer(client, discovery_id, 2, "resposta técnica").status_code == 200
    chamadas = len(agents.prompts("architect"))

    response = client.post(f"/api/discoveries/{discovery_id}/conflicts",
                           json={"pilar": CONFLITO["pilar"], "decisao": "aceitar"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["discovery"]["status"] == "adr_entrevista"
    assert data["discovery"]["adr_conflitos"] == []
    assert data["round"]["phase"] == "adr"
    assert [q["texto"] for q in data["round"]["questions"]] == [ADR_QUESTION["texto"]]
    # Decidir um conflito não gasta token nenhum.
    assert len(agents.prompts("architect")) == chamadas
    assert "o usuário escolheu aceitar e seguir" in _adr_markdown(discovery_id)


def test_conflito_inexistente_e_fase_errada_respondem_409(client, agents):
    discovery_id = _ate_o_adr(client)
    response = client.post(f"/api/discoveries/{discovery_id}/conflicts",
                           json={"pilar": "5", "decisao": "aceitar"})
    assert response.status_code == 409
    assert "conflito em aberto" in response.json()["detail"]

    outra = _started(client)["id"]          # ainda na fase do Produto
    response = client.post(f"/api/discoveries/{outra}/conflicts",
                           json={"pilar": "1", "decisao": "reabrir"})
    assert response.status_code == 409
    assert "Arquiteto" in response.json()["detail"]
    assert database.get_discovery(outra)["status"] == "prd_entrevista"

    # Id inexistente continua 404 e decisão fora do vocabulário é recusada na validação.
    missing = str(uuid.uuid4())
    assert client.post(f"/api/discoveries/{missing}/conflicts",
                       json={"pilar": "5", "decisao": "aceitar"}).status_code == 404
    assert client.post(f"/api/discoveries/{discovery_id}/conflicts",
                       json={"pilar": "5", "decisao": "apagar"}).status_code == 422


# ──────────────── 13, 14 e 15. teto de tokens e falhas ────────────────
def test_o_teto_de_tokens_encerra_a_fase_2_sem_chamar_o_modelo(client, agents):
    discovery_id = _ate_o_adr(client)
    ctx = discoveries.DISCOVERIES[discovery_id]
    ctx.record.token_budget = 1             # o que já foi gasto passou do teto
    chamadas = len(agents.prompts("architect"))

    body = _answer(client, discovery_id, 2, "resposta").json()
    assert len(agents.prompts("architect")) == chamadas      # nenhuma chamada nova
    assert body["discovery"]["status"] == "adr_revisao"
    assert body["discovery"]["adr_blocked"] is True
    assert body["round"]["scorecard"]["travada"] is True
    assert body["round"]["scorecard"]["secoes"]


def test_falha_do_provedor_na_aprovacao_do_prd_responde_502(client, agents):
    discovery_id = _ate_o_prd(client)
    antes = database.get_discovery(discovery_id)["tokens"]
    agents.sequence("architect",
                    PermanentError("o provedor recusou a chamada do Arquiteto")
                    .add_usage(100, 200))

    response = _aprova_prd(client, discovery_id)
    assert response.status_code == 502
    assert response.json()["detail"] == "o provedor recusou a chamada do Arquiteto"

    row = database.get_discovery(discovery_id)
    # A descoberta não fica pela metade: o PRD segue NÃO aprovado, em prd_revisao.
    assert row["status"] == "prd_revisao"
    assert database.get_discovery_doc(discovery_id, "prd")["approved_at"] is None
    assert [r["phase"] for r in database.list_discovery_rounds(discovery_id)] == ["prd"]
    assert database.get_discovery_doc(discovery_id, "adr") is None
    # Os tokens da tentativa que falhou não se perdem.
    assert row["tokens"] > antes


def test_resposta_fora_do_formato_vira_502_sem_fechar_a_rodada_do_adr(client, agents):
    discovery_id = _ate_o_adr(client)
    antes = len(agents.prompts("architect"))
    agents.answers["architect"] = lambda prompt: "isto não é json nenhum"

    response = _answer(client, discovery_id, 2, "resposta")
    assert response.status_code == 502
    assert "formato" in response.json()["detail"].lower()
    # A chamada original mais as duas correções de formato.
    assert len(agents.prompts("architect")) - antes == 3
    assert "Correção de formato" in agents.prompts("architect")[-1]

    stored = database.get_discovery_round(discovery_id, 2)
    assert stored["answered_at"] is None and stored["answers"] == []
    ctx = discoveries.DISCOVERIES[discovery_id]
    assert ctx.current_round().n == 2
    assert ctx.record.status.value == "adr_entrevista"


# ──────────────── 16 e 17. trechos lidos e retomada ────────────────
def test_os_trechos_sao_validados_contra_o_clone_e_o_invalido_e_descartado(client, agents):
    discovery_id = _ate_o_prd(client)
    agents.answers["architect"] = lambda prompt: architect_payload(perguntas=[], trechos=[
        {"file": "requirements.txt", "start": 1, "end": 2, "why": "as dependências de hoje"},
        {"file": "../../segredo.txt", "start": 1, "end": 1, "why": "fora do repositório"},
        {"file": "requirements.txt", "start": 90, "end": 99, "why": "linhas que não existem"},
        {"file": "nao/existe.py", "start": 1, "end": 2, "why": "arquivo inventado"},
    ])

    response = _aprova_prd(client, discovery_id)
    # Um trecho inventado NUNCA derruba a rodada: ele só é descartado.
    assert response.status_code == 200, response.text
    card = database.get_discovery_round(discovery_id, 2)["scorecard"]
    assert card["trechos"] == [{"file": "requirements.txt", "start": 1, "end": 2,
                                "why": "as dependências de hoje"}]


def test_restore_remonta_o_card_do_adr_com_conflitos_trechos_e_secoes(client, agents):
    discovery_id = _ate_o_adr(client)
    antes = client.get(f"/api/discoveries/{discovery_id}").json()
    agents.answers["architect"] = lambda prompt: architect_payload(
        conflitos=[dict(CONFLITO)], perguntas=[dict(ADR_QUESTION)],
        trechos=[{"file": "requirements.txt", "start": 1, "end": 2, "why": "as dependências"}])
    assert _answer(client, discovery_id, 2, "resposta técnica").status_code == 200
    assert client.post(f"/api/discoveries/{discovery_id}/conflicts",
                       json={"pilar": CONFLITO["pilar"],
                             "decisao": "aceitar"}).status_code == 200

    discoveries.DISCOVERIES.clear()
    discoveries.restore_discoveries()

    ctx = discoveries.DISCOVERIES[discovery_id]
    card = discoveries._last_adr_card(ctx)
    # O conflito volta do banco COM a decisão que a pessoa já tomou.
    assert [c["decisao"] for c in card["conflitos"]] == ["aceitar"]
    assert card["conflitos"][0]["decidido_em"]
    assert adr_rubric.open_conflicts(card["conflitos"]) == []
    assert card["trechos"] == [{"file": "requirements.txt", "start": 1, "end": 2,
                                "why": "as dependências"}]
    assert set(card["secoes"]) >= {"contexto", "decisao", "confirmacao"}

    # A cobertura do PRD continua vindo só das rodadas de fase ``prd``.
    depois = ctx.summary()
    assert depois["prd_coverage"] == antes["prd_coverage"]
    assert depois["prd_pillars"] == antes["prd_pillars"]
    assert depois["prd_ready"] is True
    assert depois["status"] == "adr_entrevista"


# ──────────── 18. o contrato do detalhe que a tela da fase 2 consome ────────────
def test_o_detalhe_expoe_o_card_do_adr_que_a_tela_da_fase_2_consome(client, agents):
    """``GET /api/discoveries/{id}`` entrega pronto tudo o que a tela do ADR pinta.

    A tela da fase 2 não recalcula nada: o corte do botão 'Gerar o ADR', o contador de seções
    que faltam, o estado de cada seção, os conflitos em aberto e os trechos lidos saem deste
    payload. Como não existe runner de JS no projeto, o que dá para blindar automaticamente é
    o formato do que ela consome.
    """
    discovery_id = _ate_o_adr(client)
    response = client.get(f"/api/discoveries/{discovery_id}")
    assert response.status_code == 200, response.text
    detail = response.json()

    # (a) o resumo traz a fase 2 inteira: o corte, a trava do teto e os conflitos em aberto.
    assert detail["adr_ready"] is False          # falta a 'Confirmação' nesta rodada
    assert detail["adr_blocked"] is False
    assert detail["adr_conflitos"] == []

    # (b) a rodada do ADR carrega o card validado, achado como ``_last_adr_card`` faz: a de
    # fase ``adr`` de maior ``n`` cujo ``scorecard`` é um dict com ``secoes``.
    com_card = [r for r in detail["rounds"]
                if r["phase"] == "adr" and isinstance(r["scorecard"], dict)
                and "secoes" in r["scorecard"]]
    assert com_card, detail["rounds"]
    card = max(com_card, key=lambda r: r["n"])["scorecard"]
    assert card == _round(client, discovery_id, 2)["scorecard"]
    assert set(card) >= {"secoes", "opcoes", "conflitos", "trechos", "perguntas_pendentes",
                         "faltando", "opcoes_incompletas", "pronto", "travada"}
    # Os tipos que a tela assume em cada chave.
    assert isinstance(card["secoes"], dict)
    for key in ("opcoes", "conflitos", "trechos", "perguntas_pendentes", "faltando",
                "opcoes_incompletas"):
        assert isinstance(card[key], list), key
    assert card["pronto"] is False and card["travada"] is False
    # O contador da barra lateral ('Faltam N seções.') sai daqui, já com o TÍTULO da seção.
    assert card["faltando"] == ["Confirmação"]
    # A fração de 'Opções' sai de ``opcoes``: as duas vêm com prós e contras.
    assert card["opcoes_incompletas"] == []
    assert [o["titulo"] for o in card["opcoes"]] == [o["titulo"] for o in ADR_OPTIONS]
    assert all(o["pros"] and o["contras"] for o in card["opcoes"])

    # A pergunta aberta chega na rodada, com o ``item`` na chave da seção do MADR — é o rótulo
    # do cartão, e a ordem de ``questions`` é a ordem em que as respostas voltam, por índice.
    aberta = _round(client, discovery_id, 2)
    assert aberta["answered_at"] is None
    assert [q["item"] for q in aberta["questions"]] == [ADR_QUESTION["item"]]

    # (c) o markdown da versão corrente do ADR: é o que 'Ver o ADR' mostra e o que
    # 'Gerar o ADR' devolve ao servidor em ``content``.
    docs = [d for d in detail["docs"] if d["kind"] == "adr"]
    assert docs, detail["docs"]
    corrente = max(docs, key=lambda d: d["version"])
    assert corrente["markdown"].strip()
    assert corrente["approved_at"] is None

    # Respondida a rodada, o MESMO payload libera o botão: ``adr_ready`` e ``faltando`` viram o
    # corte alcançado, sem a tela contar nada por conta própria.
    assert _answer(client, discovery_id, 2, "postgres mesmo").status_code == 200
    pronto = client.get(f"/api/discoveries/{discovery_id}").json()
    assert pronto["status"] == "adr_revisao"
    assert pronto["adr_ready"] is True
    assert pronto["adr_blocked"] is False
    assert pronto["adr_conflitos"] == []
    final = max((r for r in pronto["rounds"] if r["phase"] == "adr"),
                key=lambda r: r["n"])["scorecard"]
    assert final["faltando"] == [] and final["pronto"] is True
    assert max((d for d in pronto["docs"] if d["kind"] == "adr"),
               key=lambda d: d["version"])["markdown"].strip()


# ──────────── 19. o nome do arquivo do ADR que a tela de revisão mostra ────────────
def test_o_detalhe_traz_o_nome_determinista_do_arquivo_do_adr(client, agents):
    """``docs/adr/NNNN-<slug>.md`` é calculado pelo SERVIDOR e não muda ao reler o detalhe.

    O número sai de ``database.adr_number`` (a posição da descoberta na fila dos ADRs, pelo
    ``created_at`` da versão 1 do documento, que nunca muda) e o slug sai do TÍTULO da
    descoberta: duas descobertas que chegaram ao ADR recebem números diferentes, e reler o
    detalhe devolve exatamente o mesmo nome. O cliente só exibe o que vem pronto daqui.
    """
    primeira = _ate_o_adr(client)
    assert _answer(client, primeira, 2, "postgres mesmo").status_code == 200
    detail = client.get(f"/api/discoveries/{primeira}").json()
    assert detail["status"] == "adr_revisao"
    assert re.fullmatch(r"docs/adr/\d{4}-[a-z0-9-]+\.md", detail["adr_filename"]), detail
    assert detail["adr_filename"] == "docs/adr/0001-checkout-novo.md"

    # A segunda descoberta a gravar um ADR recebe o número SEGUINTE, com o slug do título dela.
    segunda = _ate_o_adr(client, title="Exportação do relatório")
    outro = client.get(f"/api/discoveries/{segunda}").json()["adr_filename"]
    assert outro == "docs/adr/0002-exportacao-do-relatorio.md"
    assert database.adr_number(primeira) == 1 and database.adr_number(segunda) == 2

    # Estável: reler o detalhe das duas devolve o mesmo nome, sem renumerar nada.
    assert client.get(f"/api/discoveries/{primeira}").json()["adr_filename"] == (
        detail["adr_filename"])
    assert client.get(f"/api/discoveries/{segunda}").json()["adr_filename"] == outro
    assert adr_rubric.adr_filename(database.adr_number(segunda), "Exportação do relatório") == outro
