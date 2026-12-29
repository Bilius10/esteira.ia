"""Provedor gemini_api (generateContent do Google Gemini) contra um servidor HTTP local.

O servidor (``FakeGemini``, stdlib, 127.0.0.1) responde ``GET /v1beta/models`` e
``POST /v1beta/models/{modelo}:streamGenerateContent`` a partir de filas roteiradas (status,
cabeçalhos e corpo SSE em pedaços, JSON ou texto) e grava cada pedido. As ferramentas são as
de verdade, num workspace temporário: nada sai da máquina.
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
from app.pipeline.llm import gemini_api, registry, tools
from app.pipeline.llm import loop as loop_mod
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

KEY = "AIza-SEGREDO-teste-123"
SECRET = "SEGREDO"
MODEL = "gemini-teste"
SYSTEM = "instruções do agente"
MAIN_PY = "import os\n\nTOKEN = 'abc'\n"
OTHER_PY = "VALOR = 42\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 10
NEWLINE_KEY = "AIza-abc\nSEGREDO-1"
INPUT_LIMIT = 1_000_000
OUTPUT_LIMIT = 8192
STREAM_PATH = f"/v1beta/models/{MODEL}:streamGenerateContent"
THINKING_REFUSED = ("Invalid value at 'generation_config.thinking_config.thinking_level' "
                    "(TYPE_ENUM): thinking level 'high' is not supported for this model.")
CONTEXT_EXCEEDED = ("The input token count (2000000) exceeds the maximum number of tokens "
                    "allowed (1048576).")
BLOCK_REASONS = ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII")
NEW_BLOCK_REASONS = ("LANGUAGE", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION",
                     "IMAGE_OTHER", "NO_IMAGE")
RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"
QUOTA_FAILURE = "type.googleapis.com/google.rpc.QuotaFailure"
ZERO_QUOTA_TEXT = ("Quota exceeded for metric: "
                   "generativelanguage.googleapis.com/generate_content_free_tier_requests, "
                   "limit: 0, model: gemini-teste")
TOOL_CONFIG_NONE = {"functionCallingConfig": {"mode": "NONE"}}


# ── respostas roteiradas ──
def json_response(status, body, headers=None):
    return {"status": status, "headers": dict(headers or {}), "json": body}


def text_response(status, text, headers=None):
    return {"status": status, "headers": dict(headers or {}), "text": text}


def error_body(code, status, message, reasons=(), details=None):
    if details is None:
        details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason,
                    "domain": "googleapis.com"} for reason in reasons]
    return {"error": {"code": code, "message": message, "status": status, "details": details}}


def api_error(status, code_status, message, reasons=(), headers=None, details=None):
    return json_response(status, error_body(status, code_status, message, reasons, details),
                         headers)


def retry_info(delay):
    return {"@type": RETRY_INFO, "retryDelay": delay}


def quota_failure(*values):
    return {"@type": QUOTA_FAILURE, "violations": [
        {"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
         "quotaValue": value} for value in values]}


def b64(data):
    return base64.b64encode(data).decode("ascii")


def sse_chunk(payload):
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"


def stream_response(*payloads, piece=11):
    """Resposta SSE em pedaços pequenos (linhas e UTF-8 partidos entre os pedaços)."""
    data = b"".join(sse_chunk(payload) for payload in payloads)
    return {"status": 200, "headers": {"Content-Type": "text/event-stream"},
            "chunks": [data[i:i + piece] for i in range(0, len(data), piece)]}


def text_part(text, signature=None, thought=False):
    part = {"text": text}
    if thought:
        part["thought"] = True
    if signature:
        part["thoughtSignature"] = signature
    return part


def call_part(call_id, name, args, signature=None):
    call = {"name": name, "args": args}
    if call_id is not None:
        call["id"] = call_id
    part = {"functionCall": call}
    if signature:
        part["thoughtSignature"] = signature
    return part


def usage_meta(prompt=10, output=5, cached=0, thoughts=0):
    meta = {"promptTokenCount": prompt, "candidatesTokenCount": output,
            "totalTokenCount": prompt + output + thoughts}
    if cached:
        meta["cachedContentTokenCount"] = cached
    if thoughts:
        meta["thoughtsTokenCount"] = thoughts
    return meta


def chunk(parts=None, finish=None, usage=None, prompt_feedback=None):
    payload = {}
    if parts is not None or finish is not None:
        candidate = {"index": 0}
        if parts is not None:
            candidate["content"] = {"role": "model", "parts": list(parts)}
        if finish:
            candidate["finishReason"] = finish
        payload["candidates"] = [candidate]
    if usage is not None:
        payload["usageMetadata"] = usage
    if prompt_feedback is not None:
        payload["promptFeedback"] = prompt_feedback
    payload["modelVersion"] = MODEL
    return payload


def answer_response(text, prompt=10, output=5):
    return stream_response(chunk([text_part(text)], "STOP", usage_meta(prompt, output)))


def read_response(call_id="c1", path="app/main.py", signature="SIG-1"):
    return stream_response(chunk([call_part(call_id, "Read", {"file_path": path}, signature)],
                                 "STOP", usage_meta()))


def user_content(text):
    return {"role": "user", "parts": [{"text": text}]}


def model_entry(name, methods=("generateContent", "countTokens"), input_limit=INPUT_LIMIT,
                output_limit=OUTPUT_LIMIT):
    return {"name": name, "displayName": name, "inputTokenLimit": input_limit,
            "outputTokenLimit": output_limit, "supportedGenerationMethods": list(methods),
            "thinking": True}


def models_page(*entries, token=None):
    page = {"models": list(entries)}
    if token is not None:
        page["nextPageToken"] = token
    return page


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
        for piece in response["chunks"]:
            handler.wfile.write(b"%x\r\n" % len(piece) + piece + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass


class FakeGemini:
    """Imita a API: filas de respostas por rota e o registro de cada pedido.

    ``models``: respostas de ``GET /v1beta/models`` (a última se repete); ``pages``: respostas
    por ``pageToken`` (têm prioridade sobre a fila). ``responses``: respostas de
    ``POST .../{modelo}:streamGenerateContent``, na ordem.
    """

    def __init__(self):
        self.models = [json_response(200, models_page(model_entry(f"models/{MODEL}")))]
        self.pages = {}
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
                if r["method"] == "POST" and r["path"].endswith(":streamGenerateContent")]

    def gets(self):
        return [r for r in self.requests
                if r["method"] == "GET" and r["path"] == "/v1beta/models"]

    def respond(self, handler):
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        parsed = urlsplit(handler.path)
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        record = {"method": handler.command, "url": handler.path, "path": parsed.path,
                  "query": parse_qs(parsed.query),
                  "headers": {name.lower(): value for name, value in handler.headers.items()},
                  "raw": raw, "json": body}
        with self._lock:
            self.requests.append(record)
            response = self._next(record)
        _write(handler, response)

    def _next(self, record):
        if record["method"] == "GET" and record["path"] == "/v1beta/models":
            token = (record["query"].get("pageToken") or [""])[0]
            if token and token in self.pages:
                return self.pages[token]
            return self.models.pop(0) if len(self.models) > 1 else self.models[0]
        if (record["method"] == "POST" and record["path"].startswith("/v1beta/models/")
                and record["path"].endswith(":streamGenerateContent")):
            if self.responses:
                return self.responses.pop(0)
            return api_error(400, "INVALID_ARGUMENT", "chamada fora do roteiro")
        return api_error(404, "NOT_FOUND", "rota desconhecida")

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


@pytest.fixture(autouse=True)
def _provedor_novo(monkeypatch):
    """Cada teste usa um provedor novo no registro: a memória de um não vaza para outro."""
    monkeypatch.setitem(registry._PROVIDERS, "gemini_api", gemini_api.GeminiApiProvider())


@pytest.fixture
def api(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(gemini_api, "API_BASE_URL", fake.url)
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
def make_request(workspace, warnings=None, **overrides):
    """Pedido da conexão gemini_api; ``warnings`` (lista) coleta os avisos da etapa."""
    fields = {"model": MODEL, "system_prompt": SYSTEM, "user_message": "pergunta",
              "effort": "high", "workspace": workspace,
              "connection": ConnectionConfig(kind="gemini_api", api_key=KEY),
              "on_warning": warnings.append if warnings is not None else None}
    fields.update(overrides)
    return AgentRequest(**fields)


def run(request, on_activity=None, provider=None):
    provider = provider or registry.get_provider("gemini_api")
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


def new_client(memory=None, on_warning=None, max_output_tokens=None):
    return gemini_api.GeminiClient(
        gemini_api._transport(KEY), memory or gemini_api._ProviderMemory(),
        on_warning=on_warning,
        max_output_tokens=max_output_tokens or gemini_api.DEFAULT_MAX_OUTPUT_TOKENS)


def collect_client(client, history=None, effort="high", allow_tools=True):
    async def go():
        stream = client.stream(instructions=SYSTEM, history=history or [UserMessage("oi")],
                               tools=tools.TOOL_SPECS, model=MODEL, effort=effort,
                               allow_tools=allow_tools)
        return [event async for event in stream]
    return asyncio.run(go())


def build_body(client, effort="high", history=None, allow_tools=True):
    return client.build_body(instructions=SYSTEM, history=history or [UserMessage("oi")],
                             tools=tools.TOOL_SPECS, model=MODEL, effort=effort,
                             allow_tools=allow_tools)


def _status_error(status, body, headers=None):
    text = body if isinstance(body, str) else json.dumps(body)
    return HttpStatusError(status, headers or {}, text)


# ──────────────────────────── unitários (sem servidor) ────────────────────────────
@pytest.mark.parametrize("model", ["gemini-2.5-pro", "models/gemini-2.5-pro",
                                   "  models/gemini-2.5-pro  ", " gemini-2.5-pro "])
def test_caminho_do_stream_sem_duplicar_o_prefixo(model):
    assert gemini_api._model_id(model) == "gemini-2.5-pro"
    path = gemini_api._stream_path(model)
    assert path == "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse"
    assert path.endswith(":streamGenerateContent?alt=sse")
    assert "models/models/" not in path and "key=" not in path


def test_cabecalhos_levam_a_chave_so_no_x_goog_api_key():
    headers = gemini_api._headers(KEY)
    assert headers == {"x-goog-api-key": KEY, "content-type": "application/json"}
    assert "Authorization" not in headers and "authorization" not in headers


@pytest.mark.parametrize("effort, level", [
    ("low", "low"), ("medium", "medium"), ("high", "high"), ("xhigh", "xhigh"),
    ("max", "xhigh"), (" HIGH ", "high"), ("", None), ("turbo", None), ("minimal", None),
    (None, None),
])
def test_thinking_level_do_esforco(effort, level):
    assert gemini_api._thinking_level(effort) == level


@pytest.mark.parametrize("meta, expected", [
    ({"promptTokenCount": 100, "cachedContentTokenCount": 80, "candidatesTokenCount": 7,
      "thoughtsTokenCount": 3},
     Usage(input_tokens=20, output_tokens=10, cache_read_tokens=80)),
    ({"promptTokenCount": 10, "candidatesTokenCount": 3}, Usage(input_tokens=10, output_tokens=3)),
    ({"promptTokenCount": 10, "cachedContentTokenCount": 50},
     Usage(input_tokens=0, output_tokens=0, cache_read_tokens=10)),
    ({"thoughtsTokenCount": 4}, Usage(output_tokens=4)),
    ({"promptTokenCount": "10", "candidatesTokenCount": -3}, Usage()),
    ({}, Usage()),
    (None, Usage()),
])
def test_usage_sem_contagem_dupla_do_cache(meta, expected):
    assert gemini_api._parse_usage(meta) == expected


@pytest.mark.parametrize("status, body, kind", [
    (400, error_body(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key.",
                     ("API_KEY_INVALID",)), AuthError),
    (401, error_body(401, "UNAUTHENTICATED", "sem credencial"), AuthError),
    (403, error_body(403, "PERMISSION_DENIED", "Permission denied"), AuthError),
    (402, error_body(402, "RESOURCE_EXHAUSTED", "Your prepayment credits are depleted."),
     NoCreditError),
    (429, error_body(429, "RESOURCE_EXHAUSTED", "Quota exceeded for metric"), RateLimitError),
    (500, error_body(500, "INTERNAL", "interno"), TransientError),
    (503, error_body(503, "UNAVAILABLE", "The model is overloaded."), TransientError),
    (504, error_body(504, "DEADLINE_EXCEEDED", "demorou"), TransientError),
    (400, error_body(400, "INVALID_ARGUMENT", CONTEXT_EXCEEDED), ContextFullError),
    (400, error_body(400, "INVALID_ARGUMENT", "Request contains an invalid argument."),
     PermanentError),
    (404, error_body(404, "NOT_FOUND", "models/xyz is not found for API version v1beta"),
     PermanentError),
    (400, "", PermanentError),
    (503, "<html>fora do ar</html>", TransientError),
    (429, "texto", RateLimitError),
    (400, {"error": "texto solto"}, PermanentError),
    (400, {"error": {"code": "x", "message": None, "status": 5, "details": "não é lista"}},
     PermanentError),
    (403, {"detail": "sem error"}, AuthError),
])
def test_classifica_os_erros_http(status, body, kind):
    err = gemini_api.classify_http_error(_status_error(status, body))
    assert type(err) is kind
    if kind is ContextFullError:
        assert str(err) == gemini_api._CONTEXT_FULL_MESSAGE
    else:
        assert f"a API do Gemini respondeu HTTP {status}" in str(err)


def test_400_sem_api_key_invalid_nao_e_erro_de_chave():
    err = gemini_api.classify_http_error(_status_error(
        400, error_body(400, "INVALID_ARGUMENT", "campo inválido", ("OUTRO_MOTIVO",))))
    assert type(err) is PermanentError


@pytest.mark.parametrize("header, expected", [
    ({"retry-after": "3"}, 3.0), ({"retry-after": "0.5"}, 0.5), ({"retry-after": "abc"}, None),
    ({"retry-after": "-1"}, None), ({"retry-after": "inf"}, None), ({}, None),
])
def test_retry_after_do_429(header, expected):
    err = gemini_api.classify_http_error(
        _status_error(429, error_body(429, "RESOURCE_EXHAUSTED", "devagar"), header))
    assert isinstance(err, RateLimitError) and err.retry_after == expected


# ── retryDelay do RetryInfo no corpo do 429 ──
@pytest.mark.parametrize("details, expected", [
    ([retry_info("34s")], 34.0),
    ([retry_info("34.2s")], 34.2),
    ([retry_info("0s")], 0.0),
    ([retry_info(" 5s ")], 5.0),
    (["texto solto", retry_info("7s")], 7.0),
    ([retry_info("34")], None),
    ([retry_info("s")], None),
    ([retry_info("-1s")], None),
    ([retry_info("34ms")], None),
    ([retry_info("1e3s")], None),
    ([retry_info("abc")], None),
    ([retry_info(34)], None),
    ([retry_info(None)], None),
    ([{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "retryDelay": "34s"}], None),
    ([], None),
    ("não é lista", None),
])
def test_retry_delay_do_corpo_no_429(details, expected):
    err = gemini_api.classify_http_error(_status_error(
        429, error_body(429, "RESOURCE_EXHAUSTED", "devagar", details=details)))
    assert type(err) is RateLimitError
    assert err.retry_after == expected


@pytest.mark.parametrize("headers, expected", [
    ({"retry-after": "3"}, 3.0), ({"retry-after": "abc"}, 34.0), ({}, 34.0),
])
def test_cabecalho_retry_after_tem_prioridade_sobre_o_retry_delay(headers, expected):
    err = gemini_api.classify_http_error(_status_error(
        429, error_body(429, "RESOURCE_EXHAUSTED", "devagar", details=[retry_info("34s")]),
        headers))
    assert type(err) is RateLimitError and err.retry_after == expected


@pytest.mark.parametrize("delay, expected", [
    ("34.2s", 34.2), ("0s", 0.0), ("34", None), (34, None), ("-1s", None), ("abc", None),
])
def test_retry_delay_no_erro_do_meio_do_stream(delay, expected):
    err = gemini_api.classify_stream_error(
        {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "x",
                   "details": [retry_info(delay)]}})
    assert type(err) is RateLimitError and err.retry_after == expected


# ── cota zero, teto de gasto e 402 ──
@pytest.mark.parametrize("details, message, expected", [
    ([quota_failure("0")], "", True),
    ([quota_failure("250", "0")], "", True),
    ([quota_failure(0)], "", True),
    ([quota_failure(" 0 ")], "", True),
    ([quota_failure("250")], "", False),
    ([quota_failure(False)], "", False),
    ([quota_failure("05")], "", False),
    ([{"@type": QUOTA_FAILURE}], "", False),
    ([{"@type": QUOTA_FAILURE, "violations": "0"}], "", False),
    ([{"@type": QUOTA_FAILURE, "violations": ["0", {"quotaValue": "250"}]}], "", False),
    ([{"@type": RETRY_INFO, "violations": [{"quotaValue": "0"}]}], "", False),
    ([{"@type": 5, "violations": [{"quotaValue": "0"}]}], "", False),
    ([], "Quota exceeded for metric: x, limit: 0, model: x", True),
    ([], "limit: 0, model: x", True),
    ([], "Quota exceeded, limit: 0.", True),
    ([], "limit:0", True),
    ([], "LIMIT: 0", True),
    ([], "limit: 05", False),
    ([], "limit: 0.5", False),
    ([], "limit: 10", False),
    ([], "limit: 250", False),
    ([], "", False),
])
def test_zero_quota(details, message, expected):
    assert gemini_api._zero_quota(details, message) is expected


@pytest.mark.parametrize("message, details", [
    ("Quota exceeded", [quota_failure("0")]),
    (ZERO_QUOTA_TEXT, []),
    ("Quota exceeded", [quota_failure("0"), retry_info("34s")]),
])
def test_429_de_cota_zero_vira_erro_definitivo(message, details):
    err = gemini_api.classify_http_error(_status_error(
        429, error_body(429, "RESOURCE_EXHAUSTED", message, details=details)))
    assert type(err) is PermanentError and err.retryable is False
    assert "não tem cota" in str(err) and "Google AI Studio" in str(err)
    assert "a API do Gemini respondeu HTTP 429" in str(err)


@pytest.mark.parametrize("message", ["Your project has exceeded its monthly spending cap.",
                                     "Spend cap reached"])
def test_429_de_teto_de_gasto_vira_sem_credito(message):
    err = gemini_api.classify_http_error(_status_error(
        429, error_body(429, "RESOURCE_EXHAUSTED", message)))
    assert type(err) is NoCreditError and err.retryable is False
    assert str(err).endswith(HINT_NO_CREDIT)


def test_429_de_cota_diaria_continua_limite_temporario():
    err = gemini_api.classify_http_error(_status_error(
        429, error_body(429, "RESOURCE_EXHAUSTED",
                        "Quota exceeded for metric: x, limit: 250, model: gemini-teste",
                        details=[quota_failure("250"), retry_info("20s")])))
    assert type(err) is RateLimitError and err.retry_after == 20.0


def test_402_com_cota_zero_continua_sem_credito():
    err = gemini_api.classify_http_error(_status_error(
        402, error_body(402, "RESOURCE_EXHAUSTED", "limit: 0", details=[quota_failure("0")])))
    assert type(err) is NoCreditError


@pytest.mark.parametrize("payload, kind", [
    ({"error": {"code": 402, "status": "RESOURCE_EXHAUSTED", "message": "x"}}, NoCreditError),
    ({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "x",
                "details": [quota_failure("0")]}}, PermanentError),
    ({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                "message": "Quota exceeded, limit: 0, model: x"}}, PermanentError),
    ({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                "message": "monthly spending cap exceeded"}}, NoCreditError),
    ({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "limit: 250",
                "details": [quota_failure("250")]}}, RateLimitError),
])
def test_cota_e_credito_no_meio_do_stream(payload, kind):
    err = gemini_api.classify_stream_error(payload)
    assert type(err) is kind
    assert "a API do Gemini falhou no meio da resposta" in str(err)
    if kind is PermanentError:
        assert "não tem cota" in str(err) and "Google AI Studio" in str(err)


def test_corpo_que_nao_e_json_e_mensagem_longa():
    err = gemini_api.classify_http_error(HttpStatusError(503, {}, "<html>fora do ar</html>"))
    assert isinstance(err, TransientError) and "fora do ar" in str(err)
    long_message = gemini_api.classify_http_error(
        _status_error(400, error_body(400, "INVALID_ARGUMENT", "x" * 5000)))
    assert len(str(long_message)) < 400 + len(HINT_REQUEST) + 2
    assert "(INVALID_ARGUMENT)" in str(long_message)
    assert str(long_message).endswith(HINT_REQUEST)


# ── dica de ação por classe de erro ──
@pytest.mark.parametrize("status, body, hint", [
    (400, error_body(400, "INVALID_ARGUMENT", f"API key not valid. {KEY}", ("API_KEY_INVALID",)),
     HINT_API_KEY),
    (402, error_body(402, "RESOURCE_EXHAUSTED", "Your prepayment credits are depleted."),
     HINT_NO_CREDIT),
    (429, error_body(429, "RESOURCE_EXHAUSTED", "Quota exceeded", details=[retry_info("34s")]),
     HINT_RATE_LIMIT),
    (503, error_body(503, "UNAVAILABLE", "The model is overloaded."), HINT_TRANSIENT),
    (404, error_body(404, "NOT_FOUND", "models/xyz is not found for API version v1beta"),
     HINT_REQUEST),
], ids=["chave", "saldo", "limite", "servidor", "pedido"])
def test_erro_http_termina_com_a_dica_da_classe(status, body, hint):
    text = transport_mod.redact(json.dumps(body), [KEY])
    err = gemini_api.classify_http_error(HttpStatusError(status, {}, text))
    message = str(err)
    assert f"a API do Gemini respondeu HTTP {status}" in message
    assert message.endswith(hint) and message.count(hint) == 1
    assert KEY not in message and SECRET not in message
    if isinstance(err, RateLimitError):
        assert err.retry_after == 34.0


@pytest.mark.parametrize("payload, kind, hint", [
    ({"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "x"}}, AuthError,
     HINT_API_KEY),
    ({"error": {"code": 402, "status": "RESOURCE_EXHAUSTED", "message": "x"}}, NoCreditError,
     HINT_NO_CREDIT),
    ({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "x",
                "details": [retry_info("5s")]}}, RateLimitError, HINT_RATE_LIMIT),
    ({"error": {"code": 503, "status": "UNAVAILABLE", "message": "x"}}, TransientError,
     HINT_TRANSIENT),
    ({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "campo"}}, PermanentError,
     HINT_REQUEST),
], ids=["chave", "saldo", "limite", "servidor", "pedido"])
def test_erro_no_stream_termina_com_a_dica_da_classe(payload, kind, hint):
    err = gemini_api.classify_stream_error(payload)
    assert type(err) is kind
    assert "a API do Gemini falhou no meio da resposta" in str(err)
    assert str(err).endswith(hint) and str(err).count(hint) == 1
    if kind is RateLimitError:
        assert err.retry_after == 5.0


def test_cota_zero_e_contexto_nao_ganham_a_dica_generica():
    zero_quota = [
        gemini_api.classify_http_error(_status_error(
            429, error_body(429, "RESOURCE_EXHAUSTED", ZERO_QUOTA_TEXT,
                            details=[quota_failure("0")]))),
        gemini_api.classify_stream_error(
            {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "x",
                       "details": [quota_failure("0")]}}),
    ]
    for err in zero_quota:
        assert type(err) is PermanentError
        assert gemini_api._ZERO_QUOTA_MESSAGE in str(err)
        assert HINT_REQUEST not in str(err) and HINT_RATE_LIMIT not in str(err)
    assert gemini_api._CONTEXT_FULL_MESSAGE.endswith(loop_mod._BIGGER_MODEL)
    context = gemini_api.classify_stream_error(
        {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": CONTEXT_EXCEEDED}})
    assert str(context) == gemini_api._CONTEXT_FULL_MESSAGE


@pytest.mark.parametrize("payload, kind", [
    ({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "x"}}, RateLimitError),
    ({"error": {"status": "RESOURCE_EXHAUSTED"}}, RateLimitError),
    ({"error": {"code": 500, "status": "INTERNAL", "message": "x"}}, TransientError),
    ({"error": {"code": 503, "status": "UNAVAILABLE"}}, TransientError),
    ({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "campo"}}, PermanentError),
    ({"error": {"status": "INVALID_ARGUMENT"}}, PermanentError),
    ({"error": {"code": 403, "status": "PERMISSION_DENIED"}}, AuthError),
    ({"error": {"status": "UNAUTHENTICATED"}}, AuthError),
    ({"error": {"code": 400, "status": "INVALID_ARGUMENT",
                "details": [{"reason": "API_KEY_INVALID"}]}}, AuthError),
    ({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": CONTEXT_EXCEEDED}},
     ContextFullError),
    ({"error": {}}, TransientError),
    ({}, TransientError),
    (None, TransientError),
    ("texto", TransientError),
])
def test_classifica_o_erro_no_meio_do_stream(payload, kind):
    err = gemini_api.classify_stream_error(payload)
    assert type(err) is kind
    if kind is RateLimitError:
        assert err.retry_after is None
    if kind not in (ContextFullError,):
        assert "a API do Gemini falhou no meio da resposta" in str(err)


@pytest.mark.parametrize("status, body, expected", [
    (400, error_body(400, "INVALID_ARGUMENT", THINKING_REFUSED), True),
    (400, error_body(400, "INVALID_ARGUMENT", "Thinking level is not supported."), True),
    (400, error_body(400, "INVALID_ARGUMENT", "Invalid argument.", details=[
        {"fieldViolations": [{"field": "generation_config.thinking_config"}]}]), True),
    (400, error_body(400, "INVALID_ARGUMENT", "API key not valid (thinkingLevel)",
                     ("API_KEY_INVALID",)), False),
    (400, error_body(400, "INVALID_ARGUMENT", "thinking: " + CONTEXT_EXCEEDED), False),
    (404, error_body(404, "NOT_FOUND", THINKING_REFUSED), False),
    (400, error_body(400, "INVALID_ARGUMENT", "Request contains an invalid argument."), False),
])
def test_rejects_thinking_so_para_o_400_do_nivel(status, body, expected):
    assert gemini_api._rejects_thinking(_status_error(status, body)) is expected


@pytest.mark.parametrize("body, expected", [
    (error_body(400, "INVALID_ARGUMENT", "Unsupported MIME type: image/png"), True),
    (error_body(400, "INVALID_ARGUMENT", "The document has no pages (PDF)."), True),
    (error_body(400, "INVALID_ARGUMENT", THINKING_REFUSED), False),
    (error_body(400, "INVALID_ARGUMENT", "image key", ("API_KEY_INVALID",)), False),
    (error_body(400, "INVALID_ARGUMENT", "Request contains an invalid argument."), False),
])
def test_rejects_file(body, expected):
    assert gemini_api._rejects_file(_status_error(400, body)) is expected


def test_filter_models_so_generate_content_sem_prefixo_e_com_limites():
    entries = [
        model_entry("models/gemini-a"),
        model_entry("models/embedding-1", methods=("embedContent",)),
        model_entry("models/gemini-a"),
        {"name": "models/sem-metodos"},
        {"name": "", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/", "supportedGenerationMethods": ["generateContent"]},
        {"name": 5, "supportedGenerationMethods": ["generateContent"]},
        "não é objeto",
        {"name": "models/gemini-b", "supportedGenerationMethods": "generateContent"},
        {"name": "gemini-c", "supportedGenerationMethods": ["generateContent"],
         "inputTokenLimit": 0, "outputTokenLimit": "10"},
        model_entry("models/gemini-d", input_limit=True, output_limit=-1),
    ]
    assert gemini_api.filter_models(entries) == [
        ModelInfo("gemini-a", INPUT_LIMIT, OUTPUT_LIMIT),
        ModelInfo("gemini-c", None, None),
        ModelInfo("gemini-d", None, None),
    ]
    assert gemini_api.filter_models(None) == []
    assert gemini_api.filter_models("x") == []


@pytest.mark.parametrize("name, hidden", [
    ("gemini-2.5-flash-preview-tts", True),
    ("models/gemini-2.5-flash-image", True),
    ("gemini-2.5-flash-native-audio-preview-09-2025", True),
    ("gemini-embedding-001", True),
    ("imagen-4.0-generate-001", True),
    ("veo-3.0-generate-001", True),
    ("nano-banana-pro-preview", True),
    ("Gemini-2.0-Flash-Exp-Image-Generation", True),
    ("gemini-2.5-pro", False),
    ("gemini-imagery", False),
    ("gemini-veox", False),
    ("banana-nano", False),
    ("gemini-audiobook", False),
    ("nano-x-banana", False),
    ("", False),
])
def test_is_hidden_model_por_parte_separada_por_hifen(name, hidden):
    assert gemini_api._is_hidden_model(name) is hidden


def test_partes_escondidas_podem_ser_trocadas(monkeypatch):
    monkeypatch.setattr(gemini_api, "HIDDEN_MODEL_PARTS", frozenset({"lite"}))
    monkeypatch.setattr(gemini_api, "HIDDEN_MODEL_SEQUENCES", (("flash", "x"),))
    assert gemini_api._is_hidden_model("gemini-2.5-flash-lite") is True
    assert gemini_api._is_hidden_model("gemini-flash-x-1") is True
    assert gemini_api._is_hidden_model("gemini-2.5-flash-image") is False
    assert gemini_api._is_hidden_model("nano-banana-pro-preview") is False


def test_declaracao_de_ferramenta_sem_campos_inventados():
    read = next(spec for spec in tools.TOOL_SPECS if spec.name == "Read")
    props = read.parameters["properties"]
    assert gemini_api._function_declaration(read) == {
        "name": "Read", "description": read.description,
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string", "description": props["file_path"]["description"]},
            "offset": {"type": "integer", "description": props["offset"]["description"]},
            "limit": {"type": "integer", "description": props["limit"]["description"]}},
            "required": ["file_path"]}}
    spec = tools.ToolSpec("X", "d", {"type": "object", "additionalProperties": False,
                                     "properties": {"a": {"type": "string", "enum": ["x"]}}})
    assert gemini_api._function_declaration(spec)["parameters"] == {
        "type": "object", "properties": {"a": {"type": "string"}}}
    for declaration in (gemini_api._function_declaration(s) for s in tools.TOOL_SPECS):
        assert "additionalProperties" not in json.dumps(declaration)


def test_resultados_de_ferramentas_viram_uma_unica_mensagem_user():
    raw = [call_part("c1", "Read", {"file_path": "a"}, "SIG"),
           call_part("c2", "Grep", {"pattern": "x"}),
           call_part(None, "Read", {"file_path": "img.png"})]
    calls = (ToolCall("c1", "Read", {"file_path": "a"}), ToolCall("c2", "Grep", {"pattern": "x"}),
             ToolCall("esteira-gemini-call-2", "Read", {"file_path": "img.png"}))
    outputs = (
        ToolOutput("c1", "Read", ToolResult("conteúdo 1")),
        ToolOutput("c2", "Grep", ToolResult("padrão inválido", is_error=True)),
        ToolOutput("esteira-gemini-call-2", "Read",
                   ToolResult("img.png (image/png, 4 bytes)", data=b"\x89PNG",
                              media_type="image/png")),
    )
    history = [UserMessage("pergunta"), AssistantMessage("", calls, raw=raw),
               ToolResultsMessage(outputs)]
    contents = new_client().build_contents(history)
    assert len(contents) == 3
    assert contents[0] == user_content("pergunta")
    assert contents[1] == {"role": "model", "parts": raw} and contents[1]["parts"] is raw
    assert contents[2] == {"role": "user", "parts": [
        {"functionResponse": {"id": "c1", "name": "Read", "response": {"result": "conteúdo 1"}}},
        {"functionResponse": {"id": "c2", "name": "Grep",
                              "response": {"error": "padrão inválido"}}},
        {"functionResponse": {"name": "Read",
                              "response": {"result": "img.png (image/png, 4 bytes)"}}},
        {"inlineData": {"mimeType": "image/png", "data": b64(b"\x89PNG")}},
    ]}


def test_pdf_vai_como_inline_data_e_outro_binario_como_nota(caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    pdf = ToolResult("doc.pdf (application/pdf, 8 bytes)", data=b"%PDF-1.4",
                     media_type="application/pdf")
    zipped = ToolResult("a.zip", data=b"PK", media_type="application/zip")
    message = ToolResultsMessage((ToolOutput("c1", "Read", pdf), ToolOutput("c2", "Read", zipped)))
    avisos = []
    client = new_client(on_warning=avisos.append)
    (content,) = client.build_contents([message])
    note = gemini_api._UNSUPPORTED_FILE_NOTE
    assert content["parts"] == [
        {"functionResponse": {"id": "c1", "name": "Read", "response": {"result": pdf.text}}},
        {"functionResponse": {"id": "c2", "name": "Read",
                              "response": {"result": "a.zip\n\n" + note}}},
        {"inlineData": {"mimeType": "application/pdf", "data": b64(b"%PDF-1.4")}},
    ]
    assert avisos == ["arquivo application/zip não enviado ao modelo: o modelo não aceita este "
                      "tipo de arquivo"]
    client._refused_files.add("pdf")
    (again,) = client.build_contents([message])
    assert [part for part in again["parts"] if "inlineData" in part] == []
    assert again["parts"][0]["functionResponse"]["response"]["result"] == pdf.text + "\n\n" + note
    assert "arquivo PDF não aceito pelo modelo; enviado como nota de texto" in avisos


def test_traducao_do_historico_nao_altera_o_raw():
    raw = [text_part("a"), text_part("", signature="SIG")]
    history = [UserMessage("pergunta"), AssistantMessage("a", raw=raw),
               UserMessage("aviso do loop"), AssistantMessage("", raw=[]),
               AssistantMessage("só texto")]
    contents = new_client().build_contents(history)
    assert contents == [user_content("pergunta"), {"role": "model", "parts": raw},
                        user_content("aviso do loop"),
                        {"role": "model", "parts": [{"text": "só texto"}]}]
    assert contents[1]["parts"] is raw
    assert raw == [text_part("a"), text_part("", signature="SIG")]


@pytest.mark.parametrize("effort, level", [
    ("low", "low"), ("medium", "medium"), ("high", "high"), (" HIGH ", "high"),
    ("xhigh", "xhigh"), ("max", "xhigh"), ("minimal", None), ("turbo", None), ("", None),
])
def test_thinking_config_so_vai_com_nivel_conhecido(effort, level):
    body = build_body(new_client(), effort=effort)
    if level is None:
        assert body["generationConfig"] == {
            "maxOutputTokens": gemini_api.DEFAULT_MAX_OUTPUT_TOKENS}
    else:
        assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": level}
    assert "thinkingBudget" not in json.dumps(body)


def test_allow_tools_false_envia_tool_config_none():
    client = new_client()
    blocked = build_body(client, allow_tools=False)
    allowed = build_body(client, allow_tools=True)
    assert blocked["tools"] == allowed["tools"]
    assert blocked["toolConfig"] == TOOL_CONFIG_NONE
    assert "toolConfig" not in allowed
    assert {k: v for k, v in blocked.items() if k != "toolConfig"} == allowed
    empty = client.build_body(instructions="", history=[UserMessage("oi")], tools=[],
                              model=MODEL, effort="high", allow_tools=False)
    assert "tools" not in empty and "systemInstruction" not in empty
    assert "toolConfig" not in empty
    assert list(empty) == ["contents", "generationConfig"]


# ──────────────────────────── ponta a ponta (servidor local) ────────────────────────────
# ── (1) resposta simples ──
def test_resposta_simples_em_varios_pedacos(api, ws):
    api.responses.append(stream_response(
        chunk([text_part("Olá, ")], usage=usage_meta(5, 1)),
        chunk([text_part("mundo")], usage=usage_meta(5, 3)),
        chunk([], "STOP", usage_meta(5, 7))))
    result = run(make_request(ws))
    assert result.text == "Olá, mundo"
    assert (result.input_tokens, result.output_tokens) == (5, 7)
    (post,) = api.posts()
    assert post["path"] == STREAM_PATH
    assert post["query"] == {"alt": ["sse"]}
    assert post["headers"]["x-goog-api-key"] == KEY
    assert "authorization" not in post["headers"]
    assert post["headers"]["content-type"].startswith("application/json")
    for request in api.requests:
        assert KEY not in request["url"] and "key=" not in request["url"]
        assert KEY.encode() not in request["raw"]
    body = post["json"]
    assert list(body) == ["systemInstruction", "contents", "tools", "generationConfig"]
    assert body["systemInstruction"] == {"parts": [{"text": SYSTEM}]}
    assert body["contents"] == [user_content("pergunta")]
    (tool_group,) = body["tools"]
    assert list(tool_group) == ["functionDeclarations"]
    assert [d["name"] for d in tool_group["functionDeclarations"]] == [
        spec.name for spec in tools.TOOL_SPECS]
    assert tool_group["functionDeclarations"] == [
        gemini_api._function_declaration(spec) for spec in tools.TOOL_SPECS]
    assert body["generationConfig"] == {"maxOutputTokens": OUTPUT_LIMIT,
                                        "thinkingConfig": {"thinkingLevel": "high"}}
    assert "thinkingBudget" not in json.dumps(body)
    (get,) = api.gets()
    assert get["query"] == {"pageSize": ["1000"]}
    assert get["headers"]["x-goog-api-key"] == KEY


def test_modelo_com_prefixo_models_nao_duplica_o_caminho(api, ws):
    api.responses.append(answer_response("ok"))
    assert run(make_request(ws, model=f"models/{MODEL}")).text == "ok"
    (post,) = api.posts()
    assert post["path"] == STREAM_PATH
    assert post["json"]["generationConfig"]["maxOutputTokens"] == OUTPUT_LIMIT


def test_stream_com_allow_tools_false_envia_tool_config_none(api):
    api.responses += [answer_response("ok"), answer_response("ok")]
    blocked_events = collect_client(new_client(), allow_tools=False)
    collect_client(new_client(), allow_tools=True)
    blocked, allowed = (post["json"] for post in api.posts())
    assert blocked_events[-1].reason == StopReason.END
    assert blocked["toolConfig"] == TOOL_CONFIG_NONE
    assert "toolConfig" not in allowed
    assert blocked["tools"] == allowed["tools"]


# ── (2) raciocínio fora do texto ──
def test_parte_de_raciocinio_fica_fora_do_texto(api, ws):
    api.responses.append(stream_response(
        chunk([text_part("pensando no problema", thought=True)]),
        chunk([text_part("resposta final")], "STOP", usage_meta(10, 4, thoughts=6))))
    result = run(make_request(ws))
    assert result.text == "resposta final"
    assert (result.input_tokens, result.output_tokens) == (10, 10)


def test_raciocinio_fica_no_raw_mas_nao_vira_texto(api):
    thought = text_part("pensando", signature="SIG-T", thought=True)
    api.responses.append(stream_response(chunk([thought]),
                                         chunk([text_part("oi")], "STOP", usage_meta())))
    events = collect_client(new_client())
    assert [event for event in events if isinstance(event, TextDelta)] == [TextDelta("oi")]
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.END
    assert end.raw == [thought, text_part("oi")]


# ── (3) chamadas paralelas ──
def test_chamadas_paralelas_voltam_numa_unica_mensagem(api, ws):
    (ws / "app" / "other.py").write_text(OTHER_PY, encoding="utf-8")
    first_parts = [call_part("c1", "Read", {"file_path": "app/main.py"}, "SIG-1"),
                   call_part("c2", "Read", {"file_path": "app/other.py"})]
    api.responses += [stream_response(chunk([first_parts[0]]),
                                      chunk([first_parts[1]], "STOP", usage_meta())),
                      answer_response("pronto")]
    activities = []
    result = run(make_request(ws), on_activity=activities.append)
    assert result.text == "pronto"
    assert reads_of(activities) == ["app/main.py", "app/other.py"]
    first, second = api.posts()
    contents = second["json"]["contents"]
    assert len(contents) == 3
    assert contents[0] == user_content("pergunta")
    assert contents[1] == {"role": "model", "parts": first_parts}
    assert contents[2]["role"] == "user"
    responses = [part["functionResponse"] for part in contents[2]["parts"]]
    assert len(responses) == 2 == len(contents[2]["parts"])
    assert [r["id"] for r in responses] == ["c1", "c2"]
    assert [r["name"] for r in responses] == ["Read", "Read"]
    assert "TOKEN = 'abc'" in responses[0]["response"]["result"]
    assert "VALOR = 42" in responses[1]["response"]["result"]
    assert second["json"]["tools"] == first["json"]["tools"]


def test_tool_calls_usam_o_id_ou_um_id_local(api):
    parts = [call_part("c1", "Read", {"file_path": "x.py"}, "SIG"),
             call_part(None, "Grep", None),
             call_part("", "Glob", "não é objeto")]
    api.responses.append(stream_response(chunk(parts, "STOP", usage_meta())))
    events = collect_client(new_client())
    calls = [event for event in events if isinstance(event, ToolCall)]
    assert calls == [ToolCall("c1", "Read", {"file_path": "x.py"}),
                     ToolCall("esteira-gemini-call-1", "Grep", {}),
                     ToolCall("esteira-gemini-call-2", "Glob", "não é objeto")]
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.TOOL_USE
    assert end.raw == parts
    assert "id" not in end.raw[1]["functionCall"]


def test_argumentos_invalidos_voltam_como_erro_ao_modelo(api, ws):
    api.responses += [stream_response(chunk([call_part("c1", "Read", "texto")], "STOP",
                                            usage_meta())),
                      answer_response("ok")]
    assert run(make_request(ws)).text == "ok"
    response = api.posts()[1]["json"]["contents"][2]["parts"][0]["functionResponse"]
    assert response["id"] == "c1"
    assert "argumentos inválidos" in response["response"]["error"]


# ── (4) assinatura em parte de texto vazia ──
def test_assinatura_em_parte_de_texto_vazia_e_preservada(api, ws):
    first_parts = [text_part("Vou ler o arquivo."),
                   call_part("c1", "Read", {"file_path": "app/main.py"}, "SIG-CALL"),
                   text_part("", signature="SIG-VAZIA")]
    api.responses += [stream_response(chunk([first_parts[0]]),
                                      chunk([first_parts[1]], "STOP"),
                                      chunk([first_parts[2]], usage=usage_meta())),
                      answer_response("pronto")]
    assert run(make_request(ws)).text == "pronto"
    contents = api.posts()[1]["json"]["contents"]
    assert contents[1] == {"role": "model", "parts": first_parts}
    assert contents[1]["parts"][2] == {"text": "", "thoughtSignature": "SIG-VAZIA"}
    assert contents[2]["parts"][0]["functionResponse"]["id"] == "c1"


# ── (5) resposta cortada ──
def test_max_tokens_pede_continuacao_com_as_parts_cortadas(api, ws):
    api.responses += [stream_response(chunk([text_part("parte um, ")], "MAX_TOKENS",
                                            usage_meta())),
                      answer_response("parte dois")]
    result = run(make_request(ws))
    assert result.text == "parte um, parte dois"
    posts = api.posts()
    assert len(posts) == 2
    assert posts[1]["json"]["contents"] == [
        user_content("pergunta"), {"role": "model", "parts": [{"text": "parte um, "}]},
        user_content(loop_mod.CONTINUE_PROMPT)]


# ── (6) e (7) bloqueios ──
def test_pedido_bloqueado_sem_candidatos_vira_recusa(api, ws, caplog):
    api.responses.append(stream_response(
        chunk(usage=usage_meta(5, 0), prompt_feedback={"blockReason": "PROHIBITED_CONTENT"})))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, RefusalError, caplog)
    assert "PROHIBITED_CONTENT" in str(err) and "bloqueou o pedido" in str(err)
    assert err.retryable is False
    assert retries == [] and len(api.posts()) == 1


@pytest.mark.parametrize("reason", BLOCK_REASONS + NEW_BLOCK_REASONS)
def test_resposta_bloqueada_vira_recusa(api, ws, caplog, reason):
    api.responses.append(stream_response(chunk([text_part("começo")], reason, usage_meta())))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, RefusalError, caplog)
    assert reason in str(err) and "bloqueada pelo provedor" in str(err)
    assert retries == [] and len(api.posts()) == 1


# ── (8) chamada de ferramenta inválida ──
def _malformed():
    return stream_response(chunk([], "MALFORMED_FUNCTION_CALL", usage_meta()))


def test_chamada_malformada_e_repetida(api, ws):
    api.responses += [_malformed(), answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    assert len(api.posts()) == 2


def test_chamada_sempre_malformada_desiste_no_maximo(api, ws, caplog):
    api.responses += [_malformed()] * 3
    err = run_error(make_request(ws), TransientError, caplog)
    assert "MALFORMED_FUNCTION_CALL" in str(err)
    assert len(api.posts()) == 3


def test_unexpected_tool_call_tambem_e_repetido(api, ws):
    api.responses += [stream_response(chunk([], "UNEXPECTED_TOOL_CALL", usage_meta())),
                      answer_response("ok")]
    assert run(make_request(ws)).text == "ok"
    assert len(api.posts()) == 2


# ── motivos de término novos ──
def _malformed_response():
    return stream_response(chunk([text_part("meio")], "MALFORMED_RESPONSE", usage_meta()))


def test_resposta_malformada_e_repetida(api, ws):
    api.responses += [_malformed_response(), answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    assert len(api.posts()) == 2


def test_resposta_malformada_tem_mensagem_propria(api):
    api.responses.append(_malformed_response())
    with pytest.raises(TransientError) as err:
        collect_client(new_client())
    message = str(err.value)
    assert "malformada" in message and "MALFORMED_RESPONSE" in message
    assert "chamada de ferramenta inválida" not in message


@pytest.mark.parametrize("reason", ["MISSING_THOUGHT_SIGNATURE", "TOO_MANY_TOOL_CALLS"])
def test_motivo_definitivo_vira_erro_permanente(api, ws, caplog, reason):
    api.responses.append(stream_response(chunk([text_part("começo")], reason, usage_meta())))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, PermanentError, caplog)
    assert type(err) is PermanentError and err.retryable is False
    assert reason in str(err)
    assert retries == [] and len(api.posts()) == 1


@pytest.mark.parametrize("reason, kind", [
    ("MALFORMED_RESPONSE", TransientError), ("TOO_MANY_TOOL_CALLS", PermanentError),
    ("OTHER", TransientError),
])
def test_erro_de_finish_reason_leva_o_usage(api, reason, kind):
    api.responses.append(stream_response(
        chunk([text_part("x")], reason, usage_meta(12, 7, cached=2, thoughts=3))))
    with pytest.raises(kind) as err:
        collect_client(new_client())
    assert type(err.value) is kind
    assert (err.value.input_tokens, err.value.output_tokens) == (12, 10)


# ── (9) stream cortado ──
def test_stream_sem_finish_reason_e_repetido(api, ws):
    api.responses += [stream_response(chunk([text_part("meio")])), answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    assert len(api.posts()) == 2


def test_stream_sem_finish_reason_e_falha_passageira(api):
    api.responses.append(stream_response(chunk([text_part("meio")])))
    with pytest.raises(TransientError) as err:
        collect_client(new_client())
    assert "terminou antes do fim" in str(err.value)
    assert "a esteira tenta de novo sozinha" in str(err.value)


@pytest.mark.parametrize("reason", ["MOTIVO_NOVO", "OTHER", "FINISH_REASON_UNSPECIFIED"])
def test_motivo_de_fim_desconhecido_vira_falha_passageira(api, caplog, reason):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.responses.append(stream_response(chunk([text_part("oi")], reason, usage_meta())))
    with pytest.raises(TransientError) as err:
        collect_client(new_client())
    assert reason in str(err.value) and "motivo inesperado" in str(err.value)
    assert reason in caplog.text


def test_motivo_desconhecido_e_repetido_pelo_loop(api, ws):
    api.responses += [stream_response(chunk([text_part("meio")], "OTHER", usage_meta())),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    assert len(api.posts()) == 2


def test_pedacos_estranhos_nao_quebram(api):
    data = b"".join([
        b": comentario\n\n",
        b"data: [DONE]\n\n",
        b"data: 5\n\n",
        sse_chunk({"candidates": "x"}),
        sse_chunk({"candidates": [{"content": {"parts": ["texto solto", {"text": 5}]}}]}),
        sse_chunk(chunk([text_part("oi")], "STOP")),
    ])
    api.responses.append({"status": 200, "headers": {"Content-Type": "text/event-stream"},
                          "chunks": [data[i:i + 7] for i in range(0, len(data), 7)]})
    events = collect_client(new_client())
    assert [event for event in events if isinstance(event, TextDelta)] == [TextDelta("oi")]
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.END
    assert end.usage == Usage() and end.raw == [{"text": 5}, text_part("oi")]


def test_usage_com_cache_e_raciocinio_soma_uma_vez(api, ws):
    api.responses.append(stream_response(
        chunk([text_part("ok")], "STOP", usage_meta(100, 7, cached=80, thoughts=3))))
    result = run(make_request(ws))
    assert (result.input_tokens, result.output_tokens) == (100, 10)


# ── (10) erros HTTP e no stream ──
@pytest.mark.parametrize("response, kind", [
    (api_error(400, "INVALID_ARGUMENT", f"API key not valid. Please pass a valid API key. {KEY}",
               ("API_KEY_INVALID",)), AuthError),
    (api_error(403, "PERMISSION_DENIED", f"Permission denied for {KEY}"), AuthError),
    (api_error(402, "RESOURCE_EXHAUSTED", "Your prepayment credits are depleted."),
     NoCreditError),
], ids=["400-chave", "403", "402"])
def test_erros_http_definitivos_nao_repetem(api, ws, caplog, response, kind):
    caplog.set_level(logging.DEBUG)
    api.responses.append(response)
    retries, avisos = [], []
    request = make_request(ws, warnings=avisos,
                           on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, kind, caplog, avisos)
    assert err.retryable is False
    assert "a API do Gemini respondeu HTTP" in str(err)
    assert retries == [] and len(api.posts()) == 1


def test_5xx_e_repetido_e_desiste_no_maximo(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    api.responses += [api_error(500, "INTERNAL", f"erro interno {KEY}"),
                      text_response(503, "<html>fora do ar</html>"),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0), (2, 3, 0)]
    assert len(api.posts()) == 3
    api.responses += [api_error(500, "INTERNAL", f"erro interno {KEY}")] * 3
    err = run_error(make_request(ws), TransientError, caplog)
    assert "500" in str(err)
    assert len(api.posts()) == 6


def test_429_com_retry_after_repete(api, ws):
    api.responses += [api_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded",
                                headers={"retry-after": "0.01"}),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0.01)]
    assert len(api.posts()) == 2


def test_429_com_retry_delay_no_corpo_repete(api, ws):
    api.responses += [api_error(429, "RESOURCE_EXHAUSTED", "Quota exceeded",
                                details=[retry_info("0.01s")]),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0.01)]
    assert len(api.posts()) == 2


def test_429_no_meio_do_stream_usa_retry_delay(api, ws):
    api.responses += [stream_response(chunk([text_part("parcial")]),
                                      {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                                 "message": "Quota exceeded",
                                                 "details": [retry_info("0.01s")]}}),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0.01)]
    assert len(api.posts()) == 2


def test_429_de_cota_zero_e_definitivo(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    api.responses.append(api_error(429, "RESOURCE_EXHAUSTED", f"{ZERO_QUOTA_TEXT} {KEY}",
                                   details=[quota_failure("0")]))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, PermanentError, caplog)
    assert type(err) is PermanentError and err.retryable is False
    assert "não tem cota no plano" in str(err) and "Google AI Studio" in str(err)
    assert HINT_REQUEST not in str(err)
    assert retries == [] and len(api.posts()) == 1


def test_429_de_teto_de_gasto_vira_sem_credito_ponta_a_ponta(api, ws, caplog):
    api.responses.append(api_error(429, "RESOURCE_EXHAUSTED",
                                   "Your project has exceeded its monthly spending cap."))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, NoCreditError, caplog)
    assert err.retryable is False
    assert retries == [] and len(api.posts()) == 1


def test_402_no_meio_do_stream_vira_sem_credito(api, ws, caplog):
    api.responses.append(stream_response(
        chunk([text_part("parcial")]),
        {"error": {"code": 402, "status": "RESOURCE_EXHAUSTED",
                   "message": "Your prepayment credits are depleted."}}))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, NoCreditError, caplog)
    assert "a API do Gemini falhou no meio da resposta" in str(err)
    assert str(err).endswith(HINT_NO_CREDIT)
    assert retries == [] and len(api.posts()) == 1


def test_cota_diaria_continua_repetindo(api, ws):
    api.responses += [api_error(429, "RESOURCE_EXHAUSTED",
                                "Quota exceeded for metric: x, limit: 250, model: gemini-teste",
                                details=[quota_failure("250"), retry_info("0.01s")]),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0.01)]
    assert len(api.posts()) == 2


def test_contexto_excedido_vira_context_full(api, ws, caplog):
    assert gemini_api._CONTEXT_FULL_MESSAGE == (
        f"o contexto do modelo encheu. {loop_mod._BIGGER_MODEL}")
    api.responses.append(api_error(400, "INVALID_ARGUMENT", CONTEXT_EXCEEDED))
    err = run_error(make_request(ws), ContextFullError, caplog)
    assert str(err) == gemini_api._CONTEXT_FULL_MESSAGE
    assert len(api.posts()) == 1


def test_erro_no_meio_do_stream_nao_vaza_a_chave(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    api.responses.append(stream_response(
        chunk([text_part("parcial")]),
        {"error": {"code": 403, "status": "PERMISSION_DENIED",
                   "message": f"chave {KEY} sem permissão"}}))
    err = run_error(make_request(ws), AuthError, caplog)
    assert "****" in str(err)
    assert str(err).endswith(HINT_API_KEY)
    assert len(api.posts()) == 1


def test_erro_passageiro_no_meio_do_stream_repete(api, ws):
    api.responses += [stream_response(chunk([text_part("parcial")]),
                                      {"error": {"code": 503, "status": "UNAVAILABLE",
                                                 "message": "sobrecarga"}}),
                      answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    assert len(api.posts()) == 2


# ── (11) recusa do thinkingLevel ──
def test_thinking_level_recusado_repete_sem_thinking_config_e_lembra(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.responses += [api_error(400, "INVALID_ARGUMENT", THINKING_REFUSED),
                      read_response(), answer_response("ok")]
    provider = registry.get_provider("gemini_api")
    avisos, retries = [], []
    request = make_request(ws, warnings=avisos,
                           on_retry=lambda a, m, w: retries.append((a, m, w)))
    assert run(request, provider=provider).text == "ok"
    message = (f"nível de raciocínio high não aceito pelo modelo {MODEL}; "
               "enviando sem thinkingConfig")
    assert avisos == [message]
    assert caplog.text.count(message) == 1
    assert retries == []
    assert provider._memory.no_thinking == {(MODEL, "high")}
    first, *others = api.posts()
    assert first["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "high"}
    assert len(others) == 2
    for post in others:
        assert post["json"]["generationConfig"] == {"maxOutputTokens": OUTPUT_LIMIT}

    api.responses.append(answer_response("de novo"))
    outros = []
    assert run(make_request(ws, warnings=outros), provider=provider).text == "de novo"
    posts = api.posts()
    assert len(posts) == 4
    assert "thinkingConfig" not in posts[-1]["json"]["generationConfig"]
    assert outros == [message]
    assert SECRET not in caplog.text


def test_thinking_level_recusado_duas_vezes_e_definitivo(api, ws, caplog):
    refusal = api_error(400, "INVALID_ARGUMENT", THINKING_REFUSED)
    api.responses += [refusal, refusal]
    err = run_error(make_request(ws), PermanentError, caplog)
    assert not isinstance(err, ContextFullError)
    assert len(api.posts()) == 2


def test_chave_invalida_nao_e_lida_como_recusa_do_nivel(api, ws, caplog):
    api.responses.append(api_error(400, "INVALID_ARGUMENT", "API key not valid (thinking)",
                                   ("API_KEY_INVALID",)))
    provider = registry.get_provider("gemini_api")
    with pytest.raises(AuthError):
        run(make_request(ws), provider=provider)
    assert provider._memory.no_thinking == set()
    assert len(api.posts()) == 1


# ── (12) esforço ──
def test_esforco_max_envia_xhigh_e_desconhecido_nao_envia(api, ws):
    api.responses += [answer_response("a"), answer_response("b")]
    assert run(make_request(ws, effort="max")).text == "a"
    assert run(make_request(ws, effort="turbo")).text == "b"
    first, second = api.posts()
    assert first["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "xhigh"}
    assert second["json"]["generationConfig"] == {"maxOutputTokens": OUTPUT_LIMIT}


# ── arquivo recusado ──
def test_arquivo_recusado_repete_com_nota_de_texto(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    (ws / "app" / "img.png").write_bytes(PNG)
    api.responses += [read_response("c1", "app/img.png"),
                      api_error(400, "INVALID_ARGUMENT",
                                "Unsupported MIME type for inlineData: image/png"),
                      answer_response("ok")]
    avisos = []
    assert run(make_request(ws, warnings=avisos)).text == "ok"
    posts = api.posts()
    assert len(posts) == 3
    sent = posts[1]["json"]["contents"][2]["parts"]
    assert sent[0]["functionResponse"]["id"] == "c1"
    assert sent[1] == {"inlineData": {"mimeType": "image/png", "data": b64(PNG)}}
    retried = posts[2]["json"]["contents"][2]["parts"]
    assert len(retried) == 1
    result = retried[0]["functionResponse"]["response"]["result"]
    assert "image/png" in result and result.endswith(gemini_api._UNSUPPORTED_FILE_NOTE)
    assert avisos == [f"arquivo de imagem não aceito pelo modelo {MODEL}; enviado como nota de "
                      "texto"]
    assert SECRET not in caplog.text


# ── (13) lista de modelos ──
def test_list_models_segue_as_paginas_e_filtra(api):
    api.models = [json_response(200, models_page(
        model_entry("models/gemini-a"), model_entry("models/embedding-1", methods=("embedContent",)),
        token="p2"))]
    api.pages = {"p2": json_response(200, models_page(
        model_entry("models/gemini-b", input_limit=100, output_limit=10)))}
    models = asyncio.run(registry.get_provider("gemini_api").list_models(
        ConnectionConfig("gemini_api", api_key=KEY)))
    assert models == [ModelInfo("gemini-a", INPUT_LIMIT, OUTPUT_LIMIT),
                      ModelInfo("gemini-b", 100, 10)]
    first, second = api.gets()
    assert first["query"] == {"pageSize": ["1000"]}
    assert second["query"] == {"pageSize": ["1000"], "pageToken": ["p2"]}
    assert all(get["headers"]["x-goog-api-key"] == KEY for get in (first, second))
    assert api.posts() == []


def test_list_models_esconde_modelos_que_nao_geram_texto(api):
    api.models = [json_response(200, models_page(
        model_entry("models/gemini-a"),
        model_entry("models/gemini-2.5-flash-preview-tts"),
        model_entry("models/gemini-2.5-flash-image"),
        model_entry("models/nano-banana-pro-preview"),
        model_entry("models/imagen-4.0-generate-001"),
        model_entry("models/gemini-imagery", input_limit=500, output_limit=50),
        model_entry("models/gemini-b", input_limit=100, output_limit=10)))]
    models = asyncio.run(registry.get_provider("gemini_api").list_models(
        ConnectionConfig("gemini_api", api_key=KEY)))
    assert models == [ModelInfo("gemini-a", INPUT_LIMIT, OUTPUT_LIMIT),
                      ModelInfo("gemini-imagery", 500, 50),
                      ModelInfo("gemini-b", 100, 10)]
    assert api.posts() == []


def test_list_models_para_com_token_repetido(api):
    api.models = [json_response(200, models_page(model_entry("models/gemini-a"), token="mesmo"))]
    models = asyncio.run(registry.get_provider("gemini_api").list_models(
        ConnectionConfig("gemini_api", api_key=KEY)))
    assert models == [ModelInfo("gemini-a", INPUT_LIMIT, OUTPUT_LIMIT)]
    assert len(api.gets()) == 2


def test_list_models_respeita_o_maximo_de_paginas(api, monkeypatch):
    monkeypatch.setattr(gemini_api, "MAX_MODEL_PAGES", 2)
    api.models = [json_response(200, models_page(model_entry(f"models/m{i}"), token=f"t{i}"))
                  for i in range(1, 4)]
    models = asyncio.run(registry.get_provider("gemini_api").list_models(
        ConnectionConfig("gemini_api", api_key=KEY)))
    assert [m.name for m in models] == ["m1", "m2"]
    assert len(api.gets()) == 2


def test_list_models_sem_chave_ou_recusada(api, caplog):
    provider = registry.get_provider("gemini_api")
    with pytest.raises(AuthError):
        asyncio.run(provider.list_models(ConnectionConfig("gemini_api")))
    assert api.requests == []
    api.models = [api_error(403, "PERMISSION_DENIED", f"chave {KEY} recusada")]
    with pytest.raises(AuthError) as err:
        asyncio.run(provider.list_models(ConnectionConfig("gemini_api", api_key=KEY)))
    assert_no_key(err.value, caplog)


# ── (14) teste da conexão e chave inválida ──
def test_test_connection_faz_uma_unica_consulta(api):
    provider = registry.get_provider("gemini_api")
    empty = asyncio.run(provider.test_connection(ConnectionConfig("gemini_api")))
    assert empty == ConnectionTestResult(False, "Informe a chave de API da conexão.")
    assert api.requests == []
    api.models = [json_response(200, models_page(model_entry("models/gemini-a"), token="p2"))]
    ok = asyncio.run(provider.test_connection(ConnectionConfig("gemini_api", api_key=KEY)))
    assert ok == ConnectionTestResult(True, "")
    (get,) = api.gets()
    assert get["query"] == {"pageSize": ["1000"]}
    assert get["headers"]["x-goog-api-key"] == KEY and KEY not in get["url"]
    assert api.posts() == []


def test_test_connection_com_chave_recusada(api, caplog):
    caplog.set_level(logging.DEBUG)
    api.models = [api_error(400, "INVALID_ARGUMENT", f"API key not valid: {KEY}",
                            ("API_KEY_INVALID",))]
    with pytest.raises(AuthError) as err:
        asyncio.run(registry.get_provider("gemini_api").test_connection(
            ConnectionConfig("gemini_api", api_key=KEY)))
    assert connections.reason_for(err.value) == connections._REASON_AUTH
    assert connections.reason_for(err.value, "gemini_api") == connections._REASON_AUTH_API
    assert_no_key(err.value, caplog)
    assert len(api.gets()) == 1 and api.posts() == []


def test_chave_com_caractere_invalido_e_auth_error_sem_pedido(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    config = ConnectionConfig("gemini_api", api_key=NEWLINE_KEY)
    with pytest.raises(AuthError) as err:
        run(make_request(ws, connection=config))
    assert str(err.value) == transport_mod.INVALID_KEY_MESSAGE
    assert err.value.retryable is False
    provider = registry.get_provider("gemini_api")
    for operation in (provider.test_connection, provider.list_models):
        with pytest.raises(AuthError) as op_err:
            asyncio.run(operation(config))
        assert str(op_err.value) == transport_mod.INVALID_KEY_MESSAGE
    assert api.requests == []
    assert SECRET not in caplog.text


@pytest.mark.parametrize("connection", [None, ConnectionConfig("gemini_api"),
                                        ConnectionConfig("gemini_api", api_key="")])
def test_run_sem_conexao_ou_sem_chave(api, ws, caplog, connection):
    err = run_error(make_request(ws, connection=connection), AuthError, caplog)
    assert "cadastre a chave" in str(err)
    assert api.requests == []


# ── (15) limites do modelo ──
def _spy_loop(monkeypatch):
    seen = []
    original = gemini_api.LoopProvider

    class SpyLoop(original):
        def __init__(self, client, kind, *, context_window=None):
            seen.append(context_window)
            super().__init__(client, kind, context_window=context_window)
    monkeypatch.setattr(gemini_api, "LoopProvider", SpyLoop)
    return seen


def test_limites_do_modelo_vem_da_lista(api, ws, monkeypatch):
    seen = _spy_loop(monkeypatch)
    api.models = [json_response(200, models_page(
        model_entry("models/outro"),
        model_entry(f"models/{MODEL}", input_limit=200_000, output_limit=4096)))]
    api.responses.append(answer_response("ok"))
    avisos = []
    assert run(make_request(ws, warnings=avisos)).text == "ok"
    assert seen == [200_000]
    assert api.posts()[0]["json"]["generationConfig"]["maxOutputTokens"] == 4096
    assert avisos == []


def test_modelo_escondido_digitado_a_mao_mantem_os_limites(api, ws, monkeypatch):
    seen = _spy_loop(monkeypatch)
    api.models = [json_response(200, models_page(
        model_entry("models/outro"),
        model_entry("models/gemini-2.5-flash-image", input_limit=32768, output_limit=4096)))]
    api.responses.append(answer_response("ok"))
    avisos = []
    request = make_request(ws, warnings=avisos, model="gemini-2.5-flash-image")
    assert run(request).text == "ok"
    assert seen == [32768]
    (post,) = api.posts()
    assert post["path"] == "/v1beta/models/gemini-2.5-flash-image:streamGenerateContent"
    assert post["json"]["generationConfig"]["maxOutputTokens"] == 4096
    assert avisos == []


def test_falha_na_lista_de_modelos_avisa_e_usa_os_padroes(api, ws, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    seen = _spy_loop(monkeypatch)
    api.models = [api_error(500, "INTERNAL", f"falhou {KEY}")]
    api.responses.append(answer_response("ok"))
    avisos = []
    assert run(make_request(ws, warnings=avisos)).text == "ok"
    message = (f"não foi possível ler os limites do modelo {MODEL} (HttpStatusError); "
               "usando os padrões")
    assert avisos == [message] and message in caplog.text
    assert seen == [None]
    generation = api.posts()[0]["json"]["generationConfig"]
    assert generation["maxOutputTokens"] == gemini_api.DEFAULT_MAX_OUTPUT_TOKENS == 65_536
    assert SECRET not in caplog.text


def test_modelo_fora_da_lista_avisa_e_usa_os_padroes(api, ws, monkeypatch):
    seen = _spy_loop(monkeypatch)
    api.models = [json_response(200, models_page(model_entry("models/outro")))]
    api.responses.append(answer_response("ok"))
    avisos = []
    assert run(make_request(ws, warnings=avisos)).text == "ok"
    assert avisos == [f"modelo {MODEL} não encontrado na lista da conexão; usando os padrões"]
    assert seen == [None]
    generation = api.posts()[0]["json"]["generationConfig"]
    assert generation["maxOutputTokens"] == gemini_api.DEFAULT_MAX_OUTPUT_TOKENS


# ── registro ──
def test_registro_devolve_o_provedor_do_gemini():
    provider = registry.get_provider("gemini_api")
    assert isinstance(provider, gemini_api.GeminiApiProvider)
    assert provider.kind == "gemini_api"
    assert provider.handles_format_correction is True and provider.handles_retries is True
    assert registry.is_available("gemini_api")
