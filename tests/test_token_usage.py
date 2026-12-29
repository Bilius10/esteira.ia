"""Tokens do cache separados da entrada normal (erros, resultado, loop e CLIs), o artefato
``token_usage.json`` e a resposta do CLI recomeçada pela chave ``edits``."""
import asyncio

import pytest

from app.pipeline.agents import prompting
from app.pipeline.llm import claude_cli, codex_cli
from app.pipeline.llm import registry as llm_registry
from app.pipeline.llm.base import AgentResult, Provider, StopReason, Usage
from app.pipeline.llm.errors import (
    NoCreditError, PermanentError, RateLimitError, TransientError,
)
from tests.conftest import make_ctx
from tests.test_llm_loop import FakeClient, answer, make_loop, tool_round

USAGE = {"input_tokens": 2, "cache_read_input_tokens": 10,
         "cache_creation_input_tokens": 3, "output_tokens": 4}


# ── erros ──
def test_add_usage_soma_as_partes_do_cache():
    err = RateLimitError("limite").add_usage(10, 2, cache_read=4, cache_write=1)
    assert err.add_usage(5, 1, cache_read=2) is err
    assert (err.input_tokens, err.output_tokens) == (15, 3)
    assert (err.cache_read_tokens, err.cache_write_tokens) == (6, 1)
    assert err.usage_detail == (8, 1, 6, 3)


def test_add_usage_sem_cache_fica_tudo_na_entrada_normal():
    assert PermanentError("x").add_usage(7, 3).usage_detail == (7, 0, 0, 3)


def test_add_usage_ignora_valores_negativos_e_invalidos():
    err = PermanentError("x").add_usage(-1, "a", cache_read=-5, cache_write=None)
    assert err.usage_detail == (0, 0, 0, 0)


def test_add_usage_of_recebe_um_usage():
    err = PermanentError("x").add_usage_of(Usage(2, 4, 10, 3))
    assert (err.input_tokens, err.output_tokens) == (15, 4)
    assert err.usage_detail == (2, 3, 10, 4)


def test_add_usage_of_aceita_objeto_so_com_parte_dos_campos():
    class OnlyTotal:
        input_tokens = 9
        output_tokens = 1

    assert PermanentError("x").add_usage_of(OnlyTotal()).usage_detail == (9, 0, 0, 1)


def test_usage_detail_limita_o_cache_a_entrada_total():
    err = PermanentError("x")
    err.input_tokens, err.cache_read_tokens, err.cache_write_tokens = 5, 8, 3
    assert err.usage_detail == (0, 0, 5, 0)


# ── resultado ──
def test_resultado_separa_a_entrada_normal_do_cache():
    result = AgentResult("x", 190, 10, cache_read_tokens=120, cache_write_tokens=50)
    assert result.usage == Usage(20, 10, 120, 50)
    assert result.total_tokens == 200


def test_resultado_criado_por_posicao_continua_igual():
    assert AgentResult("x", 2, 3) == AgentResult("x", 2, 3, 0, 0)
    assert AgentResult("x", 2, 3).usage == Usage(2, 3)


def test_resultado_com_cache_maior_que_a_entrada_fica_coerente():
    result = AgentResult("x", 10, 1, cache_read_tokens=8, cache_write_tokens=6)
    assert result.usage == Usage(0, 1, 8, 2)


# ── CLI do Claude ──
def test_resultado_do_cli_separa_o_cache():
    result = claude_cli._result_from_stream(
        {"type": "result", "subtype": "success", "result": "ok", "usage": USAGE}, "", "", 0)
    assert (result.input_tokens, result.output_tokens) == (15, 4)
    assert (result.cache_read_tokens, result.cache_write_tokens) == (10, 3)
    assert result.usage == Usage(2, 4, 10, 3)


def test_resultado_do_cli_sem_usage_fica_zerado():
    result = claude_cli._result_from_stream(
        {"type": "result", "subtype": "success", "result": "ok"}, "", "", 0)
    assert result.usage == Usage()


@pytest.mark.parametrize("event, returncode", [
    ({"type": "result", "is_error": True, "result": "Credit balance is too low",
      "usage": USAGE}, 0),
    ({"type": "result", "result": "Credit balance is too low", "usage": USAGE}, 1),
])
def test_erro_do_cli_leva_o_cache_separado(event, returncode):
    with pytest.raises(NoCreditError) as err:
        claude_cli._result_from_stream(event, "", "", returncode)
    assert (err.value.input_tokens, err.value.output_tokens) == (15, 4)
    assert err.value.usage_detail == (2, 3, 10, 4)


# ── resposta recomeçada ──
def text_event(message_id, text):
    return {"type": "assistant", "message": {
        "id": message_id, "content": [{"type": "text", "text": text}]}}


def read_event(message_id):
    return {"type": "assistant", "message": {"id": message_id, "content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "app/a.py"}}]}}


@pytest.mark.parametrize("restart", [
    '{"edits": [], "files": []}',
    '```json\n{"edits": [{"path": "app/a.py", "find": "a", "replace": "b"}]}\n```',
    '{"files": []}',
])
def test_resposta_recomecada_descarta_o_comeco_cortado(restart):
    parser = claude_cli.StreamParser()
    parser.feed(text_event("m1", '{"files": [], "edits": [{"path": "app/a.py", "fi'))
    parser.feed(read_event("m2"))
    parser.feed(text_event("m3", restart))
    # Recomeço numa mensagem só: vale o texto do evento final, sem o começo cortado.
    assert parser.answer is None


def test_continuacao_depois_da_leitura_emenda_o_comeco_cortado():
    parser = claude_cli.StreamParser()
    parser.feed(text_event("m1", '{"edits": [{"path": "app/a.py", '))
    parser.feed(read_event("m2"))
    parser.feed(text_event("m3", '"find": "a", "replace": "b"}]}'))
    assert parser.answer == '{"edits": [{"path": "app/a.py", "find": "a", "replace": "b"}]}'


# ── sessão da conversa ──
def test_resultado_do_cli_guarda_a_sessao():
    result = claude_cli._result_from_stream(
        {"type": "result", "subtype": "success", "result": "x", "session_id": "abc-123",
         "usage": USAGE}, "", "", 0)
    assert result.session_id == "abc-123"


def test_resultado_do_cli_sem_sessao_fica_sem_id():
    result = claude_cli._result_from_stream(
        {"type": "result", "subtype": "success", "result": "x", "usage": USAGE}, "", "", 0)
    assert result.session_id is None


# ── loop: o detalhe atravessa sem contar duas vezes ──
def test_loop_informa_o_usage_detalhado_de_cada_chamada(tmp_path):
    client = FakeClient(
        tool_round(input_tokens=5, output_tokens=1, cache=20, cache_write=7),
        answer('{"ok": 1}', input_tokens=3, output_tokens=2, cache=30, cache_write=1),
    )
    seen = []
    harness = make_loop(client, tmp_path, on_usage=seen.append)
    result = asyncio.run(harness.run())
    assert [(u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens)
            for u in seen] == [(5, 1, 20, 7), (3, 2, 30, 1)]
    # O resultado final soma as partes e a entrada total continua a mesma de sempre.
    assert (result.cache_read_tokens, result.cache_write_tokens) == (50, 8)
    assert result.input_tokens == 5 + 20 + 7 + 3 + 30 + 1
    assert result.usage.input_tokens == 8


def test_loop_informa_o_detalhe_da_tentativa_que_falhou_sem_contar_duas_vezes(tmp_path):
    erro = TransientError("caiu").add_usage(10, 2, cache_read=6, cache_write=1)
    client = FakeClient(erro, answer('{"ok": 1}', input_tokens=1, output_tokens=1))
    seen = []
    harness = make_loop(client, tmp_path, max_attempts=2, retry_wait_s=0, on_usage=seen.append)
    result = asyncio.run(harness.run())
    assert (seen[0].input_tokens, seen[0].cache_read_tokens, seen[0].cache_write_tokens) == (3, 6, 1)
    assert erro.usage_detail == (0, 0, 0, 0)          # o erro foi zerado: não conta de novo
    assert result.input_tokens == 11 and result.cache_read_tokens == 6


def test_erro_final_do_loop_leva_as_quatro_partes(tmp_path):
    client = FakeClient(TransientError("a").add_usage(4, 1, cache_read=2),
                        TransientError("b").add_usage(6, 1, cache_write=3))
    harness = make_loop(client, tmp_path, max_attempts=2, retry_wait_s=0)
    with pytest.raises(TransientError) as err:
        asyncio.run(harness.run())
    assert err.value.usage_detail == (5, 3, 2, 2)


# ── Codex: cached_input_tokens separado sem recontagem ──
def test_codex_separa_o_cache_da_entrada():
    parser = codex_cli.CodexEventParser()
    parser.feed({"type": "turn.completed",
                 "usage": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 20}})
    assert (parser.input_tokens, parser.cache_read_tokens) == (100, 60)


def test_codex_limita_o_cache_a_entrada_do_evento():
    parser = codex_cli.CodexEventParser()
    parser.feed({"type": "turn.completed",
                 "usage": {"input_tokens": 10, "cached_input_tokens": 999, "output_tokens": 1}})
    assert parser.cache_read_tokens == 10


# ── Resumo do agente com as quatro partes ──
def _reporter(ctx):
    return prompting.ActivityReporter(ctx, "s7", clock=lambda: 0.0)


def test_resumo_do_agente_mostra_as_quatro_partes():
    reporter = _reporter(make_ctx())
    reporter.tokens, reporter.input_tokens = 100, 40
    reporter.cache_write_tokens, reporter.cache_read_tokens, reporter.output_tokens = 10, 30, 20
    assert ("100 tokens (entrada 40 · gravação no cache 10 · leitura do cache 30 · saída 20)"
            in reporter._summary(None))


def test_resumo_sem_tokens_mostra_o_traco():
    assert "— tokens" in _reporter(make_ctx())._summary(None)


# ── token_usage.json: um registro por execução de agente ──
class _Detailed(Provider):
    """Provedor dublado que informa o detalhe por chamada e depois responde."""

    kind = "claude_cli"

    def __init__(self, *script):
        self.script = list(script)
        self.requests = []

    async def run(self, request, on_activity=None):
        self.requests.append(request)
        item = self.script.pop(0) if self.script else AgentResult('{"ok": 1}', 0, 0)
        if isinstance(item, Exception):
            raise item
        if request.on_usage is not None:
            request.on_usage(item.usage)
        return item


def _usage_artifact(ctx):
    return (ctx.run.outputs.get("token_usage.json") or {}).get("executions", [])


def test_token_usage_grava_um_registro_por_execucao(monkeypatch):
    provider = _Detailed(AgentResult("sem json", 100, 20, cache_read_tokens=30,
                                     cache_write_tokens=10),
                         AgentResult('{"ok": 1}', 7, 3))
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli", provider)
    ctx = make_ctx()
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"ok": 1}
    (registro,) = _usage_artifact(ctx)
    # Uma chamada de call_agent (com a correção de formato dentro) = um registro só.
    assert registro["step"] == "s7" and registro["agent"] == "coder"
    assert registro["execution"] == 1 and registro["attempt"] == 1
    assert registro["input_tokens"] == 67 and registro["cache_read_tokens"] == 30
    assert registro["cache_write_tokens"] == 10 and registro["output_tokens"] == 23
    # A soma das partes é o total contado na tarefa, que não mudou de regra.
    assert registro["total_tokens"] == ctx.run.tokens == 130


def test_token_usage_registra_tambem_quando_a_chamada_falha(monkeypatch):
    erro = NoCreditError("sem saldo").add_usage(50, 10, cache_read=20)
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli", _Detailed(erro))
    ctx = make_ctx()
    with pytest.raises(NoCreditError):
        asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p"))
    (registro,) = _usage_artifact(ctx)
    assert registro["input_tokens"] == 30 and registro["cache_read_tokens"] == 20
    assert registro["output_tokens"] == 10 and ctx.run.tokens == 60


def test_token_usage_de_tarefa_antiga_comeca_uma_lista_nova(monkeypatch):
    monkeypatch.setitem(llm_registry._PROVIDERS, "claude_cli",
                        _Detailed(AgentResult('{"ok": 1}', 5, 5)))
    ctx = make_ctx()
    ctx.set_output("token_usage.json", "lixo de versão antiga")
    asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p"))
    assert len(_usage_artifact(ctx)) == 1


# ── o resto do gasto, quando o resultado é menor que o já contado ──
def test_usage_rest_nunca_fica_negativo():
    contado = Usage(input_tokens=10, output_tokens=5, cache_read_tokens=4, cache_write_tokens=2)
    assert prompting._usage_rest(Usage(5, 1), contado) == Usage(0, 0, 0, 0)


def test_usage_rest_tira_o_excesso_na_ordem_combinada():
    resultado = Usage(input_tokens=10, output_tokens=10, cache_read_tokens=10, cache_write_tokens=10)
    contado = Usage(input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=30)
    # Total do resto: 40 - 30 = 10. As partes somam 30, então 20 saem da entrada e da saída.
    assert prompting._usage_rest(resultado, contado) == Usage(0, 0, 10, 0)
