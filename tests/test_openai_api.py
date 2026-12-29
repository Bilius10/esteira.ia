"""Provedor openai_api (Responses API da OpenAI) contra um servidor HTTP local.

O servidor (``FakeOpenAI``, stdlib, 127.0.0.1) responde ``GET /v1/models`` e
``POST /v1/responses`` a partir de filas roteiradas (status, cabeçalhos e corpo SSE em
pedaços, JSON ou texto) e grava cada pedido. As ferramentas são as de verdade, num workspace
temporário: nada sai da máquina.
"""
import asyncio
import base64
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

import app.config as app_config
from app.pipeline.llm import loop as loop_mod
from app.pipeline.llm import openai_api, registry, tools
from app.pipeline.llm import transport as transport_mod
from app.pipeline.llm.base import (
    AgentRequest,
    AssistantMessage,
    ConnectionConfig,
    ConnectionTestResult,
    ModelInfo,
    StopReason,
    StreamEnd,
    TextDelta,
    ToolCall,
    ToolOutput,
    ToolResultsMessage,
    Usage,
    UserMessage,
)
from app.pipeline.llm.errors import (
    HINT_API_KEY,
    HINT_NO_CREDIT,
    HINT_RATE_LIMIT,
    HINT_REQUEST,
    HINT_TRANSIENT,
    AuthError,
    ContextFullError,
    NoCreditError,
    PermanentError,
    RateLimitError,
    RefusalError,
    TransientError,
)
from app.pipeline.llm.tools import ToolResult
from app.pipeline.llm.transport import HttpStatusError
from app.processes import connections

KEY = "sk-teste-SEGREDO-ABCD1234"
SECRET = "SEGREDO"
MODEL = "gpt-teste-1"
SYSTEM = "instruções do agente"
MAIN_PY = "import os\n\nTOKEN = 'abc'\n"
OTHER_PY = "VALOR = 42\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 10
NEWLINE_KEY = "sk-abc\nSEGREDO-1"
FORBIDDEN = ("tool_choice", "temperature", "top_p", "previous_response_id")
INCLUDE = ["reasoning.encrypted_content"]
REASONING = {"type": "reasoning", "id": "rs_1", "summary": [],
             "encrypted_content": "gAAAAB-cifrado+/==",
             "campo_novo": {"lista": [1, "dois", None], "ç": "ã"}}
EFFORT_REFUSED = ("Unsupported parameter: 'reasoning.effort' is not supported with this "
                  "model.")
MAX_OUTPUT_REFUSED = ("Unsupported parameter: 'max_output_tokens' is not supported with this "
                      "model.")
INCLUDE_REFUSED = "Encrypted content is not supported with this model."
ORPHAN_REASONING = ("Item 'rs_123' of type 'reasoning' was provided without its required "
                    "following item.")
TOO_LARGE = ("Request too large for gpt-4o in organization org-x on tokens per min (TPM): "
             "Limit 30000, Requested 45000.")
RATE_LIMIT_TPM = ("Rate limit reached for gpt-4o in organization org-x on tokens per min (TPM): "
                  "Limit 30000, Used 29000, Requested 2000.")
SPEND_CODES = ("organization_spend_limit_exceeded", "api_key_spend_limit_exceeded",
               "organization_usage_limit_exceeded", "billing_not_active")
POLICY_CODES = ("invalid_prompt", "bio_policy", "misalignment_policy_violation",
                "image_content_policy_violation")


# ── respostas roteiradas ──
def json_response(status, body, headers=None):
    return {"status": status, "headers": dict(headers or {}), "json": body}


def text_response(status, text, headers=None):
    return {"status": status, "headers": dict(headers or {}), "text": text}


def error_body(error_type, message, code=None, param=None):
    return {"error": {"message": message, "type": error_type, "param": param, "code": code}}


def api_error(status, error_type, message, code=None, param=None, headers=None):
    return json_response(status, error_body(error_type, message, code, param), headers)


def b64(data):
    return base64.b64encode(data).decode("ascii")


def sse(data):
    return f"event: {data['type']}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode(
        "utf-8")


def usage(input_tokens=10, output_tokens=5, cached=0):
    return {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": cached},
            "output_tokens": output_tokens, "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": input_tokens + output_tokens}


def sse_created():
    return [sse({"type": "response.created", "sequence_number": 0,
                 "response": {"id": "resp_1", "object": "response", "status": "in_progress",
                              "output": [], "usage": None}})]


def sse_text_delta(*parts, index=0):
    return [sse({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": index,
                 "content_index": 0, "delta": part}) for part in parts]


def sse_item_done(index, item):
    payload = {"type": "response.output_item.done", "item": item}
    if index is not None:
        payload["output_index"] = index
    return [sse(payload)]


def sse_final(kind, status, output, usage_value, **extra):
    response = {"id": "resp_1", "object": "response", "status": status,
                "output": list(output or []), **extra}
    if usage_value is not None:
        response["usage"] = usage_value
    return [sse({"type": kind, "response": response})]


def sse_completed(output=(), usage_value=None):
    return sse_final("response.completed", "completed", output,
                     usage_value if usage_value is not None else usage())


def sse_incomplete(reason, output=(), usage_value=None):
    return sse_final("response.incomplete", "incomplete", output,
                     usage_value if usage_value is not None else usage(),
                     incomplete_details={"reason": reason})


def sse_failed(error, usage_value=None):
    return sse_final("response.failed", "failed", (),
                     usage_value if usage_value is not None else usage(), error=error)


def sse_error(message, code=None, error_type=None, nested=False, param=None):
    if nested:
        return [sse({"type": "error", "error": {"type": error_type, "code": code,
                                                "message": message, "param": param}})]
    return [sse({"type": "error", "code": code, "message": message, "param": param})]


def message_item(text, item_id="msg_1"):
    return {"type": "message", "id": item_id, "status": "completed", "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def call_item(call_id, name, arguments):
    return {"type": "function_call", "id": f"fc_{call_id}", "call_id": call_id, "name": name,
            "arguments": arguments, "status": "completed"}


def read_call(call_id, path):
    return call_item(call_id, "Read", json.dumps({"file_path": path}))


def user_item(text):
    return {"role": "user", "content": [{"type": "input_text", "text": text}]}


def stream_response(*parts, piece=11):
    """Resposta SSE em pedaços pequenos (linhas e UTF-8 partidos entre os pedaços)."""
    data = b"".join(chunk for part in parts for chunk in part)
    return {"status": 200, "headers": {"Content-Type": "text/event-stream"},
            "chunks": [data[i:i + piece] for i in range(0, len(data), piece)]}


def answer_response(text, input_tokens=10, output_tokens=5):
    item = message_item(text)
    return stream_response(sse_created(), sse_text_delta(text), sse_item_done(0, item),
                           sse_completed([item], usage(input_tokens, output_tokens)))


def tool_response(*items):
    """Uma rodada em que o modelo devolve ``items`` (com function_call) completos."""
    done = [chunk for index, item in enumerate(items) for chunk in sse_item_done(index, item)]
    return stream_response(sse_created(), done, sse_completed(list(items)))


def read_response(call_id="call_1", path="app/main.py"):
    return tool_response(read_call(call_id, path))


# ── servidor local ──
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.fake.respond(self)

    def do_POST(self):
        self.server.fake.respond(self)

    def log_message(self, format, *args):
        pass


def _write(handler, response):
    try:
        handler.send_response(response["status"])
        for name, value in response.get("headers", {}).items():
            handler.send_header(name, value)
        handler.send_header("Connection", "close")
        if "json" in response or "text" in response:
            if "json" in response:
                data = json.dumps(response["json"]).encode("utf-8")
                handler.send_header("Content-Type", "application/json")
            else:
                data = response["text"].encode("utf-8")
                handler.send_header("Content-Type", "text/html")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        for chunk in response["chunks"]:
            handler.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass


class FakeOpenAI:
    """Imita a API: filas de respostas por rota e o registro de cada pedido.

    ``models``: respostas de ``GET /v1/models`` (a última se repete). ``responses``: respostas
    de ``POST /v1/responses``, na ordem.
    """

    def __init__(self):
        self.models = [json_response(200, {"object": "list", "data": [
            {"id": MODEL, "object": "model", "created": 1, "owned_by": "openai"}],
            "has_more": False, "last_id": MODEL})]
        self.responses = []
        self.requests = []
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.fake = self
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def posts(self):
        return [r for r in self.requests
                if r["method"] == "POST" and r["path"] == "/v1/responses"]

    def gets(self):
        return [r for r in self.requests if r["method"] == "GET" and r["path"] == "/v1/models"]

    def respond(self, handler):
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        parsed = urlsplit(handler.path)
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        record = {"method": handler.command, "path": parsed.path,
                  "query": parse_qs(parsed.query),
                  "headers": {name.lower(): value for name, value in handler.headers.items()},
                  "raw": raw, "json": body}
        with self._lock:
            self.requests.append(record)
            response = self._next(record)
        _write(handler, response)

    def _next(self, record):
        if record["method"] == "GET" and record["path"] == "/v1/models":
            return self.models.pop(0) if len(self.models) > 1 else self.models[0]
        if record["method"] == "POST" and record["path"] == "/v1/responses":
            if self.responses:
                return self.responses.pop(0)
            return api_error(400, "invalid_request_error", "chamada fora do roteiro")
        return api_error(404, "invalid_request_error", "rota desconhecida")

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(autouse=True)
def _sem_proxy(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture
def api(monkeypatch):
    fake = FakeOpenAI()
    monkeypatch.setattr(openai_api, "API_BASE_URL", fake.url)
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    yield fake
    fake.close()


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text(MAIN_PY, encoding="utf-8")
    return root


# ── execução ──
def make_request(workspace, **overrides):
    fields = {"model": MODEL, "system_prompt": SYSTEM, "user_message": "pergunta",
              "effort": "medium", "workspace": workspace,
              "connection": ConnectionConfig("openai_api", api_key=KEY)}
    fields.update(overrides)
    return AgentRequest(**fields)


def run(request, on_activity=None, provider=None):
    provider = provider or openai_api.OpenAIApiProvider()
    return asyncio.run(provider.run(request, on_activity))


def assert_no_key(error, caplog, request=None, warnings=()):
    assert KEY not in str(error) and SECRET not in str(error)
    assert SECRET not in caplog.text
    if request is not None:
        assert KEY not in repr(request) and SECRET not in repr(request)
    for warning in warnings:
        assert SECRET not in warning


def run_error(request, kind, caplog, warnings=()):
    with pytest.raises(kind) as raised:
        run(request)
    assert_no_key(raised.value, caplog, request, warnings)
    return raised.value


def reads_of(activities):
    return [act.value for act in activities if act.kind == "read"]


def new_client(memory=None, on_warning=None):
    return openai_api.OpenAIClient(openai_api._transport(KEY),
                                   memory or openai_api._ProviderMemory(),
                                   on_warning=on_warning)


def collect_client(client, history=None, effort="medium", allow_tools=True):
    async def go():
        stream = client.stream(instructions=SYSTEM, history=history or [UserMessage("oi")],
                               tools=tools.TOOL_SPECS, model=MODEL, effort=effort,
                               allow_tools=allow_tools)
        return [event async for event in stream]
    return asyncio.run(go())


def build_body(client, effort="medium", history=None, allow_tools=True):
    return client.build_body(instructions=SYSTEM, history=history or [UserMessage("oi")],
                             tools=tools.TOOL_SPECS, model=MODEL, effort=effort,
                             allow_tools=allow_tools)


# ── (1) resposta simples ──
def test_resposta_simples(api, ws):
    item = message_item("Olá, mundo")
    api.responses.append(stream_response(
        sse_created(), sse_text_delta("Olá, ", "mundo"), sse_item_done(0, item),
        sse_completed([item], usage(5, 7))))
    result = run(make_request(ws))
    assert result.text == "Olá, mundo"
    assert (result.input_tokens, result.output_tokens) == (5, 7)
    (post,) = api.posts()
    body = post["json"]
    assert list(body) == ["model", "instructions", "input", "tools", "stream", "store",
                          "max_output_tokens", "reasoning", "include"]
    assert body["model"] == MODEL and body["instructions"] == SYSTEM
    assert body["input"] == [user_item("pergunta")]
    assert body["tools"] == [{"type": "function", "name": spec.name,
                              "description": spec.description,
                              "parameters": spec.parameters, "strict": False}
                             for spec in tools.TOOL_SPECS]
    assert body["stream"] is True and body["store"] is False
    assert body["include"] == INCLUDE
    assert body["reasoning"] == {"effort": "medium"}
    assert body["max_output_tokens"] == openai_api.DEFAULT_MAX_OUTPUT_TOKENS
    for forbidden in FORBIDDEN:
        assert forbidden not in body
    assert post["headers"]["authorization"] == f"Bearer {KEY}"
    assert post["headers"]["content-type"].startswith("application/json")
    assert api.gets() == []


@pytest.mark.parametrize("effort, sent", [
    ("medium", "medium"), ("max", "max"), ("low", "low"), (" HIGH ", "high"),
    ("xhigh", "xhigh"), ("default", None), ("", None), ("turbo", None), ("minimal", None),
])
def test_esforco_so_vai_com_nivel_conhecido(effort, sent):
    body = build_body(new_client(), effort=effort)
    if sent is None:
        assert "reasoning" not in body and "include" not in body
    else:
        assert body["reasoning"] == {"effort": sent} and body["include"] == INCLUDE


def test_allow_tools_false_envia_tool_choice_none():
    client = new_client()
    blocked = build_body(client, allow_tools=False)
    allowed = build_body(client, allow_tools=True)
    assert blocked == {**allowed, "tool_choice": "none"}
    assert blocked["tools"] == allowed["tools"]
    assert "tool_choice" not in allowed
    keys = list(blocked)
    assert keys.index("tool_choice") == keys.index("tools") + 1
    empty = client.build_body(instructions="", history=[UserMessage("oi")], tools=[],
                              model=MODEL, effort="medium", allow_tools=False)
    assert "tools" not in empty and "instructions" not in empty and "tool_choice" not in empty


def test_stream_com_allow_tools_false_envia_tool_choice_none(api):
    api.responses += [answer_response("ok"), answer_response("ok")]
    blocked_events = collect_client(new_client(), allow_tools=False)
    collect_client(new_client(), allow_tools=True)
    blocked, allowed = (post["json"] for post in api.posts())
    assert blocked_events[-1].reason == StopReason.END
    assert blocked["tool_choice"] == "none"
    assert blocked["tools"] == allowed["tools"]
    assert "tool_choice" not in allowed


# ── (2) chamadas paralelas ──
def test_chamadas_paralelas_viram_tool_calls_na_ordem(api, ws):
    (ws / "app" / "other.py").write_text(OTHER_PY, encoding="utf-8")
    first_items = [REASONING, read_call("call_1", "app/main.py"),
                   read_call("call_2", "app/other.py")]
    api.responses += [tool_response(*first_items), answer_response("pronto")]
    activities = []
    result = run(make_request(ws), on_activity=activities.append)
    assert result.text == "pronto"
    assert reads_of(activities) == ["app/main.py", "app/other.py"]
    first, second = api.posts()
    items = second["json"]["input"]
    assert len(items) == 6
    assert items[0] == user_item("pergunta")
    assert items[1:4] == first_items
    assert [item["type"] for item in items[4:]] == ["function_call_output"] * 2
    assert [item["call_id"] for item in items[4:]] == ["call_1", "call_2"]
    assert "TOKEN = 'abc'" in items[4]["output"] and "VALOR = 42" in items[5]["output"]
    assert second["json"]["tools"] == first["json"]["tools"]


def test_tool_calls_usam_o_call_id_e_decodificam_os_argumentos(api):
    items = [read_call("call_a", "x.py"), call_item("call_b", "Grep", ""),
             call_item("call_c", "Glob", '{"pattern": '), call_item("call_d", "Glob", "[1, 2]")]
    api.responses.append(tool_response(*items))
    events = collect_client(new_client())
    calls = [event for event in events if isinstance(event, ToolCall)]
    assert calls == [ToolCall("call_a", "Read", {"file_path": "x.py"}),
                     ToolCall("call_b", "Grep", {}),
                     ToolCall("call_c", "Glob", '{"pattern": '),
                     ToolCall("call_d", "Glob", [1, 2])]
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.TOOL_USE
    assert end.raw == items


# ── (3) argumentos inválidos ──
def test_argumentos_json_invalido_voltam_como_erro_ao_modelo(api, ws):
    api.responses += [tool_response(call_item("call_1", "Read", '{"file_path": ')),
                      answer_response("ok")]
    assert run(make_request(ws)).text == "ok"
    output = api.posts()[1]["json"]["input"][2]
    assert output["type"] == "function_call_output" and output["call_id"] == "call_1"
    assert "argumentos inválidos" in output["output"]


# ── (4) raciocínio devolvido igual ──
def test_raciocinio_volta_byte_a_byte(api, ws):
    api.responses += [tool_response(REASONING, read_call("call_9", "app/main.py")),
                      answer_response("fim")]
    assert run(make_request(ws)).text == "fim"
    second = api.posts()[1]["json"]
    assert second["input"][1] == REASONING
    assert json.dumps(second["input"][1], sort_keys=True, ensure_ascii=False) == json.dumps(
        REASONING, sort_keys=True, ensure_ascii=False)
    assert second["input"][2] == read_call("call_9", "app/main.py")
    assert second["include"] == INCLUDE


def test_sem_output_item_done_usa_o_output_da_resposta(api, ws):
    output = [REASONING, read_call("call_1", "app/main.py")]
    api.responses += [stream_response(sse_created(), sse_completed(output)),
                      answer_response("fim")]
    assert run(make_request(ws)).text == "fim"
    items = api.posts()[1]["json"]["input"]
    assert items[1:3] == output
    assert items[3]["type"] == "function_call_output" and items[3]["call_id"] == "call_1"


def test_cortada_so_com_raciocinio_nao_reenvia_o_reasoning(api, ws):
    api.responses += [
        stream_response(sse_created(), sse_item_done(0, REASONING),
                        sse_incomplete("max_output_tokens", [REASONING])),
        answer_response("fim"),
    ]
    result = run(make_request(ws))
    assert result.text == "fim"
    posts = api.posts()
    assert len(posts) == 2
    assert posts[1]["json"]["input"] == [user_item("pergunta"),
                                         user_item(loop_mod.CONTINUE_PROMPT)]


def test_cortada_com_raciocinio_e_leitura_cortada(api, ws):
    api.responses += [
        stream_response(sse_created(), sse_item_done(0, REASONING),
                        sse_item_done(1, call_item("call_2", "Read", '{"file_path": "app/ma')),
                        sse_incomplete("max_output_tokens", [REASONING])),
        answer_response("fim"),
    ]
    activities = []
    result = run(make_request(ws), on_activity=activities.append)
    assert result.text == "fim"
    assert reads_of(activities) == []
    posts = api.posts()
    assert len(posts) == 2
    assert posts[1]["json"]["input"] == [user_item("pergunta"),
                                         user_item(loop_mod.CONTINUE_PROMPT)]


def test_reasoning_sem_encrypted_content_nao_e_reenviado(api, ws):
    plain = {"type": "reasoning", "id": "rs_2", "summary": []}
    api.responses += [tool_response(plain, read_call("call_1", "app/main.py")),
                      answer_response("ok")]
    assert run(make_request(ws)).text == "ok"
    items = api.posts()[1]["json"]["input"]
    assert items[1] == read_call("call_1", "app/main.py")
    assert items[2]["type"] == "function_call_output" and items[2]["call_id"] == "call_1"
    assert all(item.get("type") != "reasoning" for item in items)


def test_raw_mantem_reasoning_seguido_e_retira_o_orfao(api):
    orphan = {**REASONING, "id": "rs_fim"}
    output = [REASONING, message_item("oi"), orphan]
    done = [chunk for index, item in enumerate(output) for chunk in sse_item_done(index, item)]
    api.responses.append(stream_response(sse_created(), done, sse_completed(output)))
    events = collect_client(new_client())
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.END
    assert end.raw == [REASONING, message_item("oi")]
    assert json.dumps(end.raw[0], sort_keys=True, ensure_ascii=False) == json.dumps(
        REASONING, sort_keys=True, ensure_ascii=False)


# ── (5) incompleta por max_output_tokens ──
def test_incompleta_pede_continuacao_e_nao_reenvia_function_call(api, ws):
    partial = message_item("parte um, ")
    api.responses += [
        stream_response(sse_created(), sse_text_delta("parte um, "), sse_item_done(0, partial),
                        sse_item_done(1, call_item("call_2", "Read", '{"file_path": "app/ma')),
                        sse_incomplete("max_output_tokens", [partial])),
        answer_response("parte dois"),
    ]
    activities = []
    result = run(make_request(ws), on_activity=activities.append)
    assert result.text == "parte um, parte dois"
    assert reads_of(activities) == []
    posts = api.posts()
    assert len(posts) == 2
    assert posts[1]["json"]["input"] == [user_item("pergunta"), partial,
                                         user_item(loop_mod.CONTINUE_PROMPT)]


# ── (6) e (7) motivos de incompleta, recusa e bloqueio ──
def test_content_filter_vira_recusa(api, ws, caplog):
    api.responses.append(stream_response(sse_created(), sse_text_delta("não"),
                                         sse_incomplete("content_filter")))
    run_error(make_request(ws), RefusalError, caplog)
    assert len(api.posts()) == 1


def test_motivo_incompleto_desconhecido_vira_fim_com_log(api, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    item = message_item("oi")
    api.responses.append(stream_response(sse_created(), sse_text_delta("oi"),
                                         sse_item_done(0, item),
                                         sse_incomplete("motivo_novo", [item])))
    events = collect_client(new_client())
    assert events[-1].reason == StopReason.END and events[-1].raw == [item]
    assert "motivo_novo" in caplog.text


def test_parte_refusal_vira_recusa(api, ws, caplog):
    refusal = {"type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
               "content": [{"type": "refusal", "refusal": "Não posso ajudar."}]}

    def refused():
        return stream_response(sse_created(), sse_item_done(0, refusal),
                               sse_completed([refusal]))
    api.responses.append(refused())
    run_error(make_request(ws), RefusalError, caplog)
    assert len(api.posts()) == 1
    api.responses.append(refused())
    events = collect_client(new_client())
    assert isinstance(events[-1], StreamEnd) and events[-1].reason == StopReason.REFUSAL


@pytest.mark.parametrize("code", POLICY_CODES)
def test_bloqueio_de_politica_nao_repete(api, ws, caplog, code):
    api.responses.append(stream_response(sse_created(),
                                         sse_failed({"code": code, "message": "bloqueado"})))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, RefusalError, caplog)
    assert err.retryable is False
    assert str(err).endswith(openai_api._POLICY_HINT)
    assert retries == [] and len(api.posts()) == 1


# ── (8) e (9) recusa do esforço ──
def test_esforco_recusado_repete_uma_vez_sem_reasoning_e_lembra(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.responses += [api_error(400, "invalid_request_error", EFFORT_REFUSED,
                                code="unsupported_parameter", param="reasoning.effort"),
                      read_response(), answer_response("ok")]
    provider = openai_api.OpenAIApiProvider()
    avisos, retries = [], []
    request = make_request(ws, effort="high", on_warning=avisos.append,
                           on_retry=lambda a, m, w: retries.append((a, m, w)))
    assert run(request, provider=provider).text == "ok"
    message = f"esforço high não aceito pelo modelo {MODEL}; enviando sem esforço"
    assert avisos == [message]
    assert caplog.text.count(message) == 1
    assert retries == []
    first, *others = api.posts()
    assert first["json"]["reasoning"] == {"effort": "high"}
    assert first["json"]["include"] == INCLUDE
    assert len(others) == 2
    for post in others:
        assert "reasoning" not in post["json"] and "include" not in post["json"]

    api.responses.append(answer_response("de novo"))
    outros = []
    request = make_request(ws, effort="high", on_warning=outros.append)
    assert run(request, provider=provider).text == "de novo"
    posts = api.posts()
    assert len(posts) == 4
    assert "reasoning" not in posts[-1]["json"] and "include" not in posts[-1]["json"]
    assert outros == [message]
    assert SECRET not in caplog.text


def test_esforco_recusado_com_nivel_aceito_citado_repete_com_ele(api, ws):
    refusal = ("Unsupported value: 'reasoning.effort' does not support 'xhigh' with this model. "
               "Supported values are: 'low', 'medium', and 'high'.")
    api.responses += [api_error(400, "invalid_request_error", refusal, code="unsupported_value",
                                param="reasoning.effort"),
                      answer_response("ok")]
    avisos = []
    assert run(make_request(ws, effort="xhigh", on_warning=avisos.append)).text == "ok"
    first, second = api.posts()
    assert first["json"]["reasoning"] == {"effort": "xhigh"}
    assert second["json"]["reasoning"] == {"effort": "high"}
    assert second["json"]["include"] == INCLUDE
    assert avisos == [f"esforço xhigh não aceito pelo modelo {MODEL}; usando high"]


def test_esforco_sem_nivel_abaixo_usa_o_mais_proximo_acima(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    refusal = ("Unsupported value: 'medium' is not supported with the 'gpt-5-pro' model. "
               "Supported values are: 'high'.")
    api.responses += [api_error(400, "invalid_request_error", refusal, code="unsupported_value",
                                param="reasoning.effort"),
                      answer_response("ok")]
    avisos = []
    request = make_request(ws, model="gpt-5-pro", effort="medium", on_warning=avisos.append)
    assert run(request).text == "ok"
    first, second = api.posts()
    assert first["json"]["reasoning"] == {"effort": "medium"}
    assert second["json"]["reasoning"] == {"effort": "high"}
    assert second["json"]["include"] == INCLUDE
    message = "esforço medium não aceito pelo modelo gpt-5-pro; usando high"
    assert avisos == [message]
    assert caplog.text.count(message) == 1


@pytest.mark.parametrize("message, wanted, expected", [
    ("Supported values are: 'low', 'medium'.", "high", "medium"),
    ("Supported values are: 'low', 'medium', and 'high'.", "xhigh", "high"),
    ("only 'xhigh' is supported", "high", "xhigh"),
    ("only 'xhigh' is supported", "max", "xhigh"),
    ("is not supported with this model", "medium", None),
    ("'low'", "low", None),
    ("'low'", "turbo", None),
    ("", "high", None),
    ("Supported values are: 'high'.", "medium", "high"),
    ("Supported values are: 'medium', 'high'.", "low", "medium"),
    ("does not support 'medium'. Supported values are: 'low' and 'high'.", "medium", "low"),
    ("'max_output_tokens' is not supported", "high", None),
])
def test_nivel_aceito_na_mensagem(message, wanted, expected):
    assert openai_api._accepted_effort(message, wanted) == expected


def test_nova_tentativa_e_unica_por_tipo(api, ws, caplog):
    refusal = api_error(400, "invalid_request_error", MAX_OUTPUT_REFUSED,
                        code="unsupported_parameter", param="max_output_tokens")
    api.responses += [refusal, refusal]
    err = run_error(make_request(ws), PermanentError, caplog)
    assert not isinstance(err, ContextFullError)
    assert len(api.posts()) == 2


def test_callback_de_aviso_com_erro_nao_derruba_o_agente(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")

    def broken(message):
        raise RuntimeError("o callback falhou")
    api.responses += [api_error(400, "invalid_request_error", EFFORT_REFUSED,
                                param="reasoning.effort"),
                      answer_response("ok")]
    assert run(make_request(ws, on_warning=broken)).text == "ok"
    assert "falha no aviso da etapa: RuntimeError" in caplog.text


# ── recusa do include (raciocínio cifrado) ──
def test_include_recusado_repete_sem_reasoning_e_lembra(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.responses += [api_error(400, "invalid_request_error", INCLUDE_REFUSED,
                                code="unsupported_parameter", param="include"),
                      read_response(), answer_response("ok")]
    provider = openai_api.OpenAIApiProvider()
    avisos, retries = [], []
    request = make_request(ws, on_warning=avisos.append,
                           on_retry=lambda a, m, w: retries.append((a, m, w)))
    assert run(request, provider=provider).text == "ok"
    message = f"o modelo {MODEL} não aceita o raciocínio cifrado (include); enviando sem esforço"
    assert avisos == [message]
    assert caplog.text.count(message) == 1
    assert retries == []
    assert provider._memory.efforts == {(MODEL, "medium"): None}
    first, *others = api.posts()
    assert first["json"]["reasoning"] == {"effort": "medium"}
    assert first["json"]["include"] == INCLUDE
    assert len(others) == 2
    for post in others:
        assert "reasoning" not in post["json"] and "include" not in post["json"]

    api.responses.append(answer_response("de novo"))
    outros = []
    assert run(make_request(ws, on_warning=outros.append), provider=provider).text == "de novo"
    posts = api.posts()
    assert len(posts) == 4
    assert "reasoning" not in posts[-1]["json"] and "include" not in posts[-1]["json"]
    assert outros == [f"esforço medium não aceito pelo modelo {MODEL}; enviando sem esforço"]
    assert SECRET not in caplog.text


def test_include_recusado_sem_param_pela_mensagem(api, ws):
    api.responses += [api_error(400, "invalid_request_error", INCLUDE_REFUSED),
                      answer_response("ok")]
    avisos = []
    assert run(make_request(ws, on_warning=avisos.append)).text == "ok"
    first, second = api.posts()
    assert first["json"]["include"] == INCLUDE
    assert "reasoning" not in second["json"] and "include" not in second["json"]
    assert avisos == [
        f"o modelo {MODEL} não aceita o raciocínio cifrado (include); enviando sem esforço"]


def test_include_recusado_duas_vezes_e_definitivo(api, ws, caplog):
    refusal = api_error(400, "invalid_request_error", INCLUDE_REFUSED,
                        code="unsupported_parameter", param="include")
    api.responses += [refusal, refusal]
    err = run_error(make_request(ws), PermanentError, caplog)
    assert not isinstance(err, ContextFullError)
    assert len(api.posts()) == 2


# ── detecção estreita da recusa do esforço ──
def test_reasoning_orfao_recusado_nao_e_recusa_do_esforco(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.responses.append(api_error(400, "invalid_request_error", ORPHAN_REASONING,
                                   param="input"))
    provider = openai_api.OpenAIApiProvider()
    avisos = []
    request = make_request(ws, on_warning=avisos.append)
    with pytest.raises(PermanentError) as raised:
        run(request, provider=provider)
    assert_no_key(raised.value, caplog, request, avisos)
    assert not isinstance(raised.value, ContextFullError)
    assert avisos == []
    assert provider._memory.efforts == {}
    assert len(api.posts()) == 1
    assert "esforço" not in caplog.text


@pytest.mark.parametrize("status, body, expected", [
    (400, error_body("invalid_request_error", "Unsupported parameter",
                     code="unsupported_parameter", param="reasoning"), True),
    (400, error_body("invalid_request_error", EFFORT_REFUSED,
                     code="unsupported_parameter", param="reasoning.effort"), True),
    (400, error_body("invalid_request_error", INCLUDE_REFUSED,
                     code="unsupported_parameter", param="include"), True),
    (400, error_body("invalid_request_error", EFFORT_REFUSED), True),
    (400, error_body("invalid_request_error", "reasoning_effort is not supported with this "
                     "model."), True),
    (400, error_body("invalid_request_error", INCLUDE_REFUSED), True),
    (400, error_body("invalid_request_error", ORPHAN_REASONING, param="input"), False),
    (400, error_body("invalid_request_error", ORPHAN_REASONING), False),
    (400, error_body("invalid_request_error", MAX_OUTPUT_REFUSED,
                     code="unsupported_parameter", param="max_output_tokens"), False),
    (404, error_body("invalid_request_error", EFFORT_REFUSED, param="reasoning.effort"), False),
    (400, error_body("invalid_request_error", "Your input exceeds the context window.",
                     code="context_length_exceeded", param="reasoning"), False),
])
def test_rejects_reasoning_so_com_param_ou_mensagem_certos(status, body, expected):
    assert openai_api._rejects_reasoning(_status_error(status, body)) is expected


def test_reasoning_orfao_nao_e_recusa_de_arquivo():
    for param in ("input", None):
        err = _status_error(400, error_body("invalid_request_error", ORPHAN_REASONING,
                                            param=param))
        assert openai_api._rejects_file(err) is False


from app.pipeline.llm import errors as errors_mod  # noqa: E402  (dicas de ação por classe)


# ── (10) a (13) erros HTTP ──
@pytest.mark.parametrize("status", [401, 403])
def test_chave_recusada_e_auth_error(api, ws, caplog, status):
    caplog.set_level(logging.DEBUG)
    api.responses.append(api_error(status, "invalid_request_error",
                                   f"Incorrect API key provided: {KEY}.",
                                   code="invalid_api_key"))
    avisos = []
    err = run_error(make_request(ws, on_warning=avisos.append), AuthError, caplog, avisos)
    assert str(status) in str(err) and "invalid_request_error" in str(err)
    assert str(err).endswith(errors_mod.HINT_API_KEY)
    assert err.retryable is False
    assert len(api.posts()) == 1


def test_429_passageiro_com_retry_after_repete(api, ws):
    api.responses += [api_error(429, "requests", "Rate limit reached", code="rate_limit_exceeded",
                                headers={"retry-after": "0.01"}),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0.01)]
    assert len(api.posts()) == 2


@pytest.mark.parametrize("error_type, code", [
    ("insufficient_quota", "insufficient_quota"),
    ("insufficient_quota", None),
    ("requests", "project_spend_limit_exceeded"),
    ("billing", "credit_balance_exhausted"),
])
def test_429_de_saldo_ou_gasto_nao_repete(api, ws, caplog, error_type, code):
    api.responses.append(api_error(429, error_type, "You exceeded your current quota", code=code))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, NoCreditError, caplog)
    assert err.retryable is False
    assert str(err).endswith(errors_mod.HINT_NO_CREDIT)
    assert retries == [] and len(api.posts()) == 1


@pytest.mark.parametrize("error_type, code",
                         [("requests", code) for code in SPEND_CODES]
                         + [(code, None) for code in SPEND_CODES])
def test_429_de_gasto_ou_cobranca_novos_nao_repete(api, ws, caplog, error_type, code):
    api.responses.append(api_error(429, error_type, "limite de gasto", code=code))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, NoCreditError, caplog)
    assert err.retryable is False
    assert retries == [] and len(api.posts()) == 1


@pytest.mark.parametrize("response", [
    *[sse_error("limite", code=code) for code in SPEND_CODES],
    sse_failed({"code": "billing_not_active", "message": "x"}),
])
def test_erro_de_gasto_no_meio_do_stream_nao_repete(api, ws, caplog, response):
    api.responses.append(stream_response(sse_created(), response))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    run_error(request, NoCreditError, caplog)
    assert retries == [] and len(api.posts()) == 1


def test_429_request_too_large_e_definitivo(api, ws, caplog):
    api.responses.append(api_error(429, "tokens", TOO_LARGE, code="rate_limit_exceeded",
                                   headers={"retry-after": "0.01"}))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, PermanentError, caplog)
    assert not isinstance(err, RateLimitError) and err.retryable is False
    assert "limite de tokens por minuto" in str(err) and "outro modelo" in str(err)
    assert errors_mod.HINT_REQUEST not in str(err)
    assert retries == [] and len(api.posts()) == 1

    api.responses.append(stream_response(sse_created(),
                                         sse_error(TOO_LARGE, code="rate_limit_exceeded")))
    retries.clear()
    err = run_error(request, PermanentError, caplog)
    assert not isinstance(err, RateLimitError) and err.retryable is False
    assert "limite de tokens por minuto" in str(err) and "outro modelo" in str(err)
    assert errors_mod.HINT_REQUEST not in str(err)
    assert retries == [] and len(api.posts()) == 2


def test_rate_limit_comum_com_tpm_continua_temporario(api, ws):
    api.responses += [api_error(429, "tokens", RATE_LIMIT_TPM, code="rate_limit_exceeded",
                                headers={"retry-after": "0.01"}),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0.01)]
    assert len(api.posts()) == 2


def test_5xx_e_corpo_nao_json_sao_repetidos(api, ws):
    api.responses += [api_error(500, "server_error", "interno"),
                      text_response(503, "<html>fora do ar</html>"),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0), (2, 3, 0)]
    assert len(api.posts()) == 3


def test_outro_4xx_e_definitivo(api, ws, caplog):
    api.responses.append(api_error(404, "invalid_request_error",
                                   "The model 'x' does not exist", code="model_not_found"))
    err = run_error(make_request(ws), PermanentError, caplog)
    assert "404" in str(err) and len(api.posts()) == 1


def _status_error(status, body, headers=None):
    text = body if isinstance(body, str) else json.dumps(body)
    return HttpStatusError(status, headers or {}, text)


@pytest.mark.parametrize("status, body, kind", [
    (401, error_body("invalid_request_error", "bad key", "invalid_api_key"), AuthError),
    (403, error_body("permission_error", "sem permissão"), AuthError),
    (429, error_body("requests", "devagar", "rate_limit_exceeded"), RateLimitError),
    (429, error_body("requests", "devagar", "slow_down"), RateLimitError),
    (429, error_body("insufficient_quota", "sem saldo"), NoCreditError),
    (429, error_body("requests", "teto", "project_spend_limit_exceeded"), NoCreditError),
    (429, error_body("requests", "saldo", "credit_balance_exhausted"), NoCreditError),
    (429, error_body("requests", "teto", "organization_spend_limit_exceeded"), NoCreditError),
    (429, error_body("requests", "teto", "api_key_spend_limit_exceeded"), NoCreditError),
    (429, error_body("requests", "uso", "organization_usage_limit_exceeded"), NoCreditError),
    (429, error_body("requests", "cobrança", "billing_not_active"), NoCreditError),
    (429, error_body("billing_not_active", "cobrança"), NoCreditError),
    (429, error_body("organization_spend_limit_exceeded", "teto"), NoCreditError),
    (429, error_body("tokens", TOO_LARGE, "rate_limit_exceeded"), PermanentError),
    (429, error_body("tokens", RATE_LIMIT_TPM, "rate_limit_exceeded"), RateLimitError),
    (500, error_body("server_error", "interno"), TransientError),
    (502, error_body("server_error", "gateway"), TransientError),
    (503, error_body("server_error", "indisponível"), TransientError),
    (504, error_body("server_error", "demorou"), TransientError),
    (599, error_body("server_error", "outro"), TransientError),
    (400, error_body("invalid_request_error", "Invalid value", None, "model"), PermanentError),
    (400, error_body("invalid_request_error", "Your input exceeds the context window.",
                     "context_length_exceeded", "input"), ContextFullError),
    (404, error_body("invalid_request_error", "não existe", "model_not_found"), PermanentError),
    (409, error_body("conflict", "conflito"), PermanentError),
    (422, error_body("invalid_request_error", "inválido"), PermanentError),
    (418, error_body("teapot", "bule"), PermanentError),
    (400, {"detail": "sem error"}, PermanentError),
    (400, "", PermanentError),
    (500, "não é json", TransientError),
    (429, "texto", RateLimitError),
    (429, {"error": "texto solto"}, RateLimitError),
    (400, {"error": {"message": None, "type": 5, "code": ["x"]}}, PermanentError),
    (400, {"type": "error", "code": "campo_novo", "message": "formato plano"}, PermanentError),
])
def test_classifica_os_erros_http(status, body, kind):
    err = openai_api.classify_http_error(_status_error(status, body))
    assert type(err) is kind
    if kind is not ContextFullError:
        assert str(status) in str(err)


@pytest.mark.parametrize("header, expected", [
    ({"retry-after": "3"}, 3.0), ({"retry-after": "0.5"}, 0.5), ({"retry-after": "abc"}, None),
    ({"retry-after": "-1"}, None), ({"retry-after": "inf"}, None), ({}, None),
])
def test_retry_after_do_429(header, expected):
    err = openai_api.classify_http_error(
        _status_error(429, error_body("requests", "devagar", "rate_limit_exceeded"), header))
    assert isinstance(err, RateLimitError) and err.retry_after == expected


def test_corpo_que_nao_e_json_e_mensagem_longa():
    err = openai_api.classify_http_error(HttpStatusError(503, {}, "<html>fora do ar</html>"))
    assert isinstance(err, TransientError) and "fora do ar" in str(err)
    long_message = openai_api.classify_http_error(
        _status_error(400, error_body("invalid_request_error", "x" * 5000)))
    assert len(str(long_message)) < 400 + len(errors_mod.HINT_REQUEST) + 2
    assert str(long_message).endswith(errors_mod.HINT_REQUEST)


# ── dica de ação por classe de erro ──
@pytest.mark.parametrize("status, body, headers, hint", [
    (401, error_body("invalid_request_error", f"Incorrect API key provided: {KEY}.",
                     "invalid_api_key"), {}, errors_mod.HINT_API_KEY),
    (429, error_body("insufficient_quota", "You exceeded your current quota",
                     "insufficient_quota"), {}, errors_mod.HINT_NO_CREDIT),
    (429, error_body("requests", "Rate limit reached", "rate_limit_exceeded"),
     {"retry-after": "7"}, errors_mod.HINT_RATE_LIMIT),
    (500, error_body("server_error", "interno"), {}, errors_mod.HINT_TRANSIENT),
    (404, error_body("invalid_request_error", "The model 'x' does not exist",
                     "model_not_found"), {}, errors_mod.HINT_REQUEST),
], ids=["chave", "saldo", "limite", "servidor", "pedido"])
def test_erro_http_termina_com_a_dica_da_classe(status, body, headers, hint):
    text = transport_mod.redact(json.dumps(body), [KEY])
    err = openai_api.classify_http_error(HttpStatusError(status, headers, text))
    message = str(err)
    assert str(status) in message
    assert message.endswith(hint) and message.count(hint) == 1
    assert KEY not in message and SECRET not in message
    if isinstance(err, RateLimitError):
        assert err.retry_after == 7.0


@pytest.mark.parametrize("payload, kind, hint", [
    ({"type": "error", "code": "invalid_api_key", "message": "chave recusada"}, AuthError,
     errors_mod.HINT_API_KEY),
    ({"type": "error", "code": "insufficient_quota", "message": "sem saldo"}, NoCreditError,
     errors_mod.HINT_NO_CREDIT),
    ({"type": "error", "code": "rate_limit_exceeded", "message": "devagar"}, RateLimitError,
     errors_mod.HINT_RATE_LIMIT),
    ({"type": "error", "code": "server_error", "message": "falhou"}, TransientError,
     errors_mod.HINT_TRANSIENT),
    ({"type": "error", "error": {"type": "invalid_request_error", "message": "campo"}},
     PermanentError, errors_mod.HINT_REQUEST),
], ids=["chave", "saldo", "limite", "servidor", "pedido"])
def test_erro_no_stream_termina_com_a_dica_da_classe(payload, kind, hint):
    err = openai_api.classify_stream_error(payload)
    assert type(err) is kind
    assert str(err).endswith(hint) and str(err).count(hint) == 1


def test_recusa_contexto_e_pedido_grande_nao_ganham_dica_generica():
    assert openai_api._POLICY_HINT == (
        "Revise a descrição da tarefa ou crie a tarefa com outro modelo.")
    for code in POLICY_CODES:
        err = openai_api.classify_stream_error({"error": {"code": code, "message": "bloqueado"}})
        assert type(err) is RefusalError and str(err).endswith(openai_api._POLICY_HINT)
    assert loop_mod._BIGGER_MODEL == "Crie a tarefa com um modelo de contexto maior."
    assert openai_api._CONTEXT_FULL_MESSAGE.endswith(loop_mod._BIGGER_MODEL)
    contexts = [
        openai_api.classify_stream_error({"type": "error", "code": "context_length_exceeded"}),
        openai_api.classify_http_error(_status_error(400, error_body(
            "invalid_request_error", "Your input exceeds the context window.",
            "context_length_exceeded", "input"))),
    ]
    for err in contexts:
        assert type(err) is ContextFullError
        assert str(err) == openai_api._CONTEXT_FULL_MESSAGE
    too_large = [
        openai_api.classify_http_error(
            _status_error(429, error_body("tokens", TOO_LARGE, "rate_limit_exceeded"))),
        openai_api.classify_stream_error(
            {"type": "error", "code": "rate_limit_exceeded", "message": TOO_LARGE}),
    ]
    for err in too_large:
        assert type(err) is PermanentError and "outro modelo" in str(err)
        assert errors_mod.HINT_REQUEST not in str(err)
        assert errors_mod.HINT_RATE_LIMIT not in str(err)


# ── (14) erros no stream ──
@pytest.mark.parametrize("payload, kind", [
    ({"type": "error", "code": "server_error", "message": "x"}, TransientError),
    ({"type": "error", "error": {"type": "server_error", "message": "x"}}, TransientError),
    ({"type": "error", "code": "rate_limit_exceeded", "message": "x"}, RateLimitError),
    ({"type": "error", "error": {"type": "requests", "code": "slow_down"}}, RateLimitError),
    ({"type": "error", "code": "insufficient_quota"}, NoCreditError),
    ({"type": "error", "error": {"type": "insufficient_quota"}}, NoCreditError),
    ({"type": "error", "code": "project_spend_limit_exceeded"}, NoCreditError),
    *[({"type": "error", "code": code, "message": "x"}, NoCreditError) for code in SPEND_CODES],
    *[({"error": {"code": code, "message": "bloqueado"}}, RefusalError)
      for code in POLICY_CODES],
    ({"type": "error", "code": "rate_limit_exceeded", "message": TOO_LARGE}, PermanentError),
    ({"type": "error", "code": "rate_limit_exceeded", "message": RATE_LIMIT_TPM},
     RateLimitError),
    ({"type": "error", "code": "invalid_api_key"}, AuthError),
    ({"type": "error", "error": {"type": "authentication_error"}}, AuthError),
    ({"type": "error", "error": {"type": "permission_error"}}, AuthError),
    ({"type": "error", "error": {"type": "invalid_request_error", "message": "campo"}},
     PermanentError),
    ({"type": "error", "code": "context_length_exceeded"}, ContextFullError),
    ({"type": "error", "message": "Your input exceeds the context window of this model."},
     ContextFullError),
    ({"type": "error", "code": "tipo_novo"}, TransientError),
    ({"type": "error"}, TransientError),
    ({"error": None}, TransientError),
    ({"error": {"code": "server_error", "message": "falhou"}}, TransientError),
    (None, TransientError),
    ("texto", TransientError),
])
def test_classifica_o_erro_no_meio_do_stream(payload, kind):
    err = openai_api.classify_stream_error(payload)
    assert type(err) is kind
    if kind is RateLimitError:
        assert err.retry_after is None


def test_erro_no_meio_do_stream_repete(api, ws):
    api.responses += [
        stream_response(sse_created(), sse_text_delta("parcial"),
                        sse_error("falhou", error_type="server_error", nested=True)),
        answer_response("ok"),
    ]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    assert len(api.posts()) == 2


def test_response_failed_repete_e_conta_os_tokens(api, ws):
    api.responses += [
        stream_response(sse_created(), sse_text_delta("parcial"),
                        sse_failed({"code": "server_error", "message": "falhou"},
                                   usage(30, 2))),
        answer_response("ok", input_tokens=10, output_tokens=5),
    ]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    assert (result.input_tokens, result.output_tokens) == (40, 7)


def test_erro_plano_no_stream_sem_saldo_nao_repete(api, ws, caplog):
    api.responses.append(stream_response(sse_created(),
                                         sse_error("sem saldo", code="insufficient_quota")))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    run_error(request, NoCreditError, caplog)
    assert retries == [] and len(api.posts()) == 1


def test_erros_do_stream_nao_vazam_a_chave(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    api.responses.append(stream_response(
        sse_created(), sse_error(f"chave {KEY} recusada", code="invalid_api_key")))
    run_error(make_request(ws), AuthError, caplog)
    api.responses.append(stream_response(
        sse_created(), sse_failed({"code": "invalid_api_key", "message": f"chave {KEY}"})))
    run_error(make_request(ws), AuthError, caplog)


# ── (15) campos e eventos desconhecidos ──
def test_campos_e_eventos_desconhecidos_nao_quebram(api):
    item = {**message_item("oi"), "campo_novo": {"x": 1}}
    api.responses.append(stream_response(
        sse_created(),
        [sse({"type": "response.in_progress", "response": {}}),
         sse({"type": "response.algo_novo", "valor": 1}),
         b"data: [DONE]\n\n",
         b": comentario\n\n",
         b"event: response.sem_tipo\ndata: {\"x\": 1}\n\n",
         sse({"type": "response.output_text.delta"}),
         sse({"type": "response.output_text.delta", "delta": 5}),
         sse({"type": "response.output_item.done", "item": "não é objeto"}),
         sse({"type": "response.function_call_arguments.delta", "delta": "{"}),
         sse({"type": "response.output_text.done", "text": "oi"})],
        sse_item_done(None, item),
        sse_final("response.completed", "completed", [item], None)))
    events = collect_client(new_client())
    assert [event for event in events if isinstance(event, TextDelta)] == [TextDelta("oi")]
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.END
    assert end.usage == Usage() and end.raw == [item]


# ── (16) usage ──
@pytest.mark.parametrize("usage_value, expected", [
    (usage(100, 7, cached=80), Usage(input_tokens=20, output_tokens=7, cache_read_tokens=80)),
    (usage(10, 3), Usage(input_tokens=10, output_tokens=3)),
    ({"input_tokens": "10", "output_tokens": -3, "input_tokens_details": None}, Usage()),
    ({}, Usage()),
])
def test_usage_sem_contagem_dupla(api, usage_value, expected):
    item = message_item("ok")
    api.responses.append(stream_response(
        sse_created(), sse_text_delta("ok"),
        sse_final("response.completed", "completed", [item], usage_value)))
    events = collect_client(new_client())
    assert events[-1].usage == expected


def test_usage_com_cache_soma_a_entrada_uma_vez(api, ws):
    item = message_item("ok")
    api.responses.append(stream_response(sse_created(), sse_text_delta("ok"),
                                         sse_completed([item], usage(100, 7, cached=80))))
    result = run(make_request(ws))
    assert (result.input_tokens, result.output_tokens) == (100, 7)


# ── (17) contexto excedido ──
def test_contexto_excedido_vira_context_full(api, ws, caplog):
    assert openai_api._CONTEXT_FULL_MESSAGE == (
        f"o contexto do modelo encheu. {loop_mod._BIGGER_MODEL}")
    api.responses.append(api_error(
        400, "invalid_request_error",
        "Your input exceeds the context window of this model. Please adjust your input.",
        code="context_length_exceeded", param="input"))
    err = run_error(make_request(ws), ContextFullError, caplog)
    assert str(err) == openai_api._CONTEXT_FULL_MESSAGE
    assert len(api.posts()) == 1
    api.responses.append(stream_response(
        sse_created(), sse_error("Your input exceeds the context window",
                                 code="context_length_exceeded")))
    err = run_error(make_request(ws), ContextFullError, caplog)
    assert str(err) == openai_api._CONTEXT_FULL_MESSAGE
    assert len(api.posts()) == 2


# ── (18) imagem e PDF ──
def test_imagem_do_read_vai_como_input_image(api, ws):
    (ws / "app" / "img.png").write_bytes(PNG)
    api.responses += [read_response("call_i", "app/img.png"), answer_response("vi a imagem")]
    assert run(make_request(ws)).text == "vi a imagem"
    output = api.posts()[1]["json"]["input"][2]
    assert output["type"] == "function_call_output" and output["call_id"] == "call_i"
    text, image = output["output"]
    assert text["type"] == "input_text" and "image/png" in text["text"]
    assert image == {"type": "input_image", "image_url": "data:image/png;base64," + b64(PNG),
                     "detail": "auto"}


def _media_history(*results):
    calls = tuple(ToolCall(f"t{i}", "Read", {"file_path": f"f{i}"}) for i in range(len(results)))
    raw = [read_call(call.id, call.arguments["file_path"]) for call in calls]
    outputs = tuple(ToolOutput(call.id, "Read", result) for call, result in zip(calls, results))
    return [UserMessage("pergunta"), AssistantMessage("", calls, raw=raw),
            ToolResultsMessage(outputs)]


def test_pdf_vai_como_input_file_e_outro_binario_como_nota(caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    pdf = ToolResult("doc.pdf (application/pdf, 8 bytes)", data=b"%PDF-1.4",
                     media_type="application/pdf")
    png = ToolResult("", data=b"\x89PNG", media_type="image/png")
    zipped = ToolResult("a.zip", data=b"PK", media_type="application/zip")
    plain = ToolResult("texto puro")
    items = new_client().build_input(_media_history(pdf, png, zipped, plain))
    outputs = [item["output"] for item in items if item.get("type") == "function_call_output"]
    assert outputs[0] == [{"type": "input_text", "text": pdf.text},
                          {"type": "input_file", "filename": "arquivo.pdf",
                           "file_data": "data:application/pdf;base64," + b64(b"%PDF-1.4")}]
    assert outputs[1] == [{"type": "input_image",
                           "image_url": "data:image/png;base64," + b64(b"\x89PNG"),
                           "detail": "auto"}]
    assert outputs[2] == "a.zip\n\n" + openai_api._UNSUPPORTED_FILE_NOTE
    assert outputs[3] == "texto puro"
    assert "application/zip" in caplog.text


def test_traducao_do_historico_nao_altera_o_raw():
    raw = [REASONING, read_call("t1", "a")]
    history = [
        UserMessage("pergunta"),
        AssistantMessage("", (ToolCall("t1", "Read", {"file_path": "a"}),), raw=raw),
        ToolResultsMessage((ToolOutput("t1", "Read", ToolResult("conteúdo")),)),
        UserMessage("aviso do loop"),
        AssistantMessage("", raw=[]),
        AssistantMessage("só texto"),
    ]
    items = new_client().build_input(history)
    assert items == [
        user_item("pergunta"), REASONING, read_call("t1", "a"),
        {"type": "function_call_output", "call_id": "t1", "output": "conteúdo"},
        user_item("aviso do loop"), {"role": "assistant", "content": "só texto"},
    ]
    assert items[1] is raw[0] and items[2] is raw[1]


# ── (19) arquivo recusado ──
def test_arquivo_recusado_repete_com_nota_de_texto(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    (ws / "app" / "img.png").write_bytes(PNG)
    api.responses += [
        read_response("call_1", "app/img.png"),
        api_error(400, "invalid_request_error",
                  "Invalid input: input_image is not supported by this model.",
                  code="unsupported_value", param="input[2].output"),
        read_response("call_2", "app/main.py"),
        answer_response("ok"),
    ]
    avisos = []
    assert run(make_request(ws, on_warning=avisos.append)).text == "ok"
    posts = api.posts()
    assert len(posts) == 4
    sent = posts[1]["json"]["input"][2]["output"]
    assert isinstance(sent, list) and sent[1]["type"] == "input_image"
    for post in posts[2:]:
        output = post["json"]["input"][2]["output"]
        assert isinstance(output, str) and output.endswith(openai_api._UNSUPPORTED_FILE_NOTE)
        assert "image/png" in output
    file_warnings = [aviso for aviso in avisos if "arquivo" in aviso]
    assert file_warnings == [
        f"arquivo de imagem não aceito pelo modelo {MODEL}; enviado como nota de texto"]
    assert SECRET not in caplog.text


# ── (20) recusa de max_output_tokens ──
def test_max_output_tokens_recusado_repete_sem_o_campo_e_lembra(api, ws):
    api.responses += [api_error(400, "invalid_request_error", MAX_OUTPUT_REFUSED,
                                code="unsupported_parameter", param="max_output_tokens"),
                      answer_response("ok")]
    provider = openai_api.OpenAIApiProvider()
    avisos = []
    assert run(make_request(ws, on_warning=avisos.append), provider=provider).text == "ok"
    first, second = api.posts()
    assert first["json"]["max_output_tokens"] == openai_api.DEFAULT_MAX_OUTPUT_TOKENS
    assert "max_output_tokens" not in second["json"]
    assert second["json"]["reasoning"] == {"effort": "medium"}
    assert len(avisos) == 1 and "max_output_tokens" in avisos[0]
    api.responses.append(answer_response("ok"))
    assert run(make_request(ws), provider=provider).text == "ok"
    assert len(api.posts()) == 3
    assert "max_output_tokens" not in api.posts()[-1]["json"]


# ── (21) teste da conexão e chave inválida ──
def test_test_connection_sem_gastar_tokens(api):
    provider = openai_api.OpenAIApiProvider()
    empty = asyncio.run(provider.test_connection(ConnectionConfig("openai_api")))
    assert empty == ConnectionTestResult(False, "Informe a chave de API da conexão.")
    assert api.requests == []
    ok = asyncio.run(provider.test_connection(ConnectionConfig("openai_api", api_key=KEY)))
    assert ok == ConnectionTestResult(True, "")
    (get,) = api.gets()
    assert get["headers"]["authorization"] == f"Bearer {KEY}" and get["query"] == {}
    assert api.posts() == []


def test_test_connection_com_chave_recusada(api, caplog):
    caplog.set_level(logging.DEBUG)
    api.models = [api_error(401, "invalid_request_error", f"Incorrect API key provided: {KEY}",
                            code="invalid_api_key")]
    with pytest.raises(AuthError) as err:
        asyncio.run(openai_api.OpenAIApiProvider().test_connection(
            ConnectionConfig("openai_api", api_key=KEY)))
    assert connections.reason_for(err.value) == connections._REASON_AUTH
    assert connections.reason_for(err.value, "openai_api") == connections._REASON_AUTH_API
    assert_no_key(err.value, caplog)
    assert len(api.gets()) == 1 and api.posts() == []


def test_chave_com_caractere_invalido_e_auth_error_sem_pedido(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    config = ConnectionConfig("openai_api", api_key=NEWLINE_KEY)
    with pytest.raises(AuthError) as err:
        run(make_request(ws, connection=config))
    assert str(err.value) == transport_mod.INVALID_KEY_MESSAGE
    assert err.value.retryable is False
    provider = openai_api.OpenAIApiProvider()
    for operation in (provider.test_connection, provider.list_models):
        with pytest.raises(AuthError) as op_err:
            asyncio.run(operation(config))
        assert str(op_err.value) == transport_mod.INVALID_KEY_MESSAGE
    assert api.requests == []
    assert SECRET not in caplog.text


@pytest.mark.parametrize("connection", [None, ConnectionConfig("openai_api"),
                                        ConnectionConfig("openai_api", api_key="")])
def test_run_sem_conexao_ou_sem_chave(api, ws, caplog, connection):
    err = run_error(make_request(ws, connection=connection), AuthError, caplog)
    assert "cadastre a chave" in str(err)
    assert api.requests == []


# ── (22) lista de modelos ──
def test_list_models_esconde_os_que_nao_servem_para_texto(api):
    ids = ["gpt-5", "text-embedding-3-large", "tts-1", "gpt-4o-mini-tts", "whisper-1",
           "dall-e-3", "gpt-image-1", "gpt-4o-realtime-preview", "gpt-4o-audio-preview",
           "omni-moderation-latest", "sora-2", "gpt-4o-transcribe", "o4-mini", "GPT-Image-Novo",
           "davinci-002", "babbage-002", "gpt-3.5-turbo-instruct", "gpt-3.5-turbo-instruct-0914",
           "Davinci-002", "gpt-4.1"]
    entries = [{"id": model_id, "object": "model", "created": 1, "owned_by": "openai"}
               for model_id in ids]
    entries += [{"object": "model"}, {"id": ""}, {"id": 5}, "não é objeto"]
    api.models = [json_response(200, {"object": "list", "data": entries, "has_more": True,
                                      "last_id": "gpt-4.1"})]
    models = asyncio.run(openai_api.OpenAIApiProvider().list_models(
        ConnectionConfig("openai_api", api_key=KEY)))
    assert models == [ModelInfo("gpt-5"), ModelInfo("o4-mini"), ModelInfo("gpt-4.1")]
    assert all(m.context_window is None and m.max_output_tokens is None for m in models)
    (get,) = api.gets()
    assert get["headers"]["authorization"] == f"Bearer {KEY}"
    assert api.posts() == []


def test_filter_models_tolera_entradas_estranhas():
    assert openai_api.filter_models(None) == []
    assert openai_api.filter_models("x") == []
    assert openai_api.filter_models([{"id": "a"}, {"id": "b-embedding"}, None]) == ["a"]
    assert openai_api.filter_models([{"id": "davinci-002"}, {"id": "x-instruct"},
                                     {"id": "davinci-003-chat"}]) == ["davinci-003-chat"]


def test_list_models_sem_chave_ou_recusada(api, caplog):
    with pytest.raises(AuthError):
        asyncio.run(openai_api.OpenAIApiProvider().list_models(ConnectionConfig("openai_api")))
    assert api.requests == []
    api.models = [api_error(401, "invalid_request_error", f"Incorrect API key {KEY}",
                            code="invalid_api_key")]
    with pytest.raises(AuthError) as err:
        asyncio.run(openai_api.OpenAIApiProvider().list_models(
            ConnectionConfig("openai_api", api_key=KEY)))
    assert_no_key(err.value, caplog)


# ── (23) registro ──
def test_registro_devolve_o_provedor_da_openai():
    provider = registry.get_provider("openai_api")
    assert isinstance(provider, openai_api.OpenAIApiProvider)
    assert provider.kind == "openai_api"
    assert provider.handles_format_correction is True and provider.handles_retries is True
    assert registry.is_available("openai_api")


# ── (24) stream cortado ──
def test_stream_que_termina_sem_evento_final_e_falha_passageira(api):
    api.responses.append(stream_response(sse_created(), sse_text_delta("meio")))
    with pytest.raises(TransientError) as err:
        collect_client(new_client())
    assert "terminou antes do fim" in str(err.value)
    assert "a esteira tenta de novo sozinha" in str(err.value)
