"""Provedor ``openai_api``: a Responses API da OpenAI, sem SDK, sobre o transporte comum.

* ``OpenAIClient`` (``ModelClient``): traduz instruções, histórico e ferramentas para
  ``instructions``/``input``/``tools`` de ``POST /v1/responses``, com ``stream: true`` e
  ``store: false`` (nada fica guardado no servidor: cada chamada reenvia tudo), e os eventos
  SSE para ``TextDelta``/``ToolCall``/``StreamEnd``. Os itens completos de cada resposta
  (``response.output_item.done`` ou ``response.output``) são a fonte da verdade e voltam à API
  sem alteração no ``raw`` (raciocínio com ``encrypted_content`` inclusive). Cada resultado de
  ferramenta vira um ``function_call_output`` pelo ``call_id``; imagem e PDF vão como
  ``input_image``/``input_file``. Um 400 que recusa o esforço, o ``max_output_tokens`` ou o
  arquivo leva a uma única nova tentativa ajustada na mesma chamada;
* ``OpenAIApiProvider`` (``Provider``): roda o loop do harness (``LoopProvider``) com a
  chave da conexão da tarefa (``request.connection``) e janela de contexto desconhecida, testa
  a conexão e lista os modelos por ``GET /v1/models`` (sem gastar tokens), escondendo os que
  claramente não servem para texto. Guarda entre as execuções as decisões de esforço (por
  modelo e nível pedido) e os modelos que recusam ``max_output_tokens``. Uma chave com
  caractere inválido vira ``AuthError`` no começo de ``run``, ``test_connection`` e
  ``list_models``, sem nenhum pedido;
* avisos (esforço não aceito, ``max_output_tokens`` recusado, arquivo não aceito) vão ao log do
  servidor e, por ``request.on_warning``, ao log da etapa, uma vez por execução;
* ``classify_http_error``/``classify_stream_error``: traduzem as falhas da API para os tipos
  de ``errors.py``, com limite temporário (``RateLimitError``), falta de saldo ou gasto
  (``NoCreditError``) e contexto excedido (``ContextFullError``) sempre separados, tolerando
  corpo que não é JSON e campos ausentes ou desconhecidos.

A chave nunca vai para log nem para mensagem de erro: ela só vai no cabeçalho
``Authorization`` e o transporte limpa os corpos.
"""
from __future__ import annotations

import base64
import contextlib
import copy
import json
import logging
import math
import re
from typing import Any, AsyncIterator, Callable, Optional, Sequence

from app.pipeline.llm import transport as transport_mod
from app.pipeline.llm.base import (
    ActivityCallback,
    AgentRequest,
    AgentResult,
    AssistantMessage,
    ConnectionConfig,
    ConnectionTestResult,
    Message,
    ModelClient,
    ModelEvent,
    ModelInfo,
    Provider,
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
    AuthError,
    ContextFullError,
    NoCreditError,
    PermanentError,
    ProviderError,
    RateLimitError,
    TransientError,
)
from app.pipeline.llm.loop import LoopProvider
from app.pipeline.llm.transport import HttpStatusError, HttpTransport

# ── Constantes do módulo (os testes trocam com monkeypatch) ──
# Endereço da API. Lido a cada chamada, nunca copiado na importação.
API_BASE_URL = "https://api.openai.com"
# Tamanho máximo da resposta: a API não informa o limite do modelo; alto e seguro.
DEFAULT_MAX_OUTPUT_TOKENS = 32_000
# Níveis de esforço, do menor ao maior.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

logger = logging.getLogger("esteira")

RESPONSES_PATH = "/v1/responses"
MODELS_PATH = "/v1/models"

# Pedaços (minúsculos) do id de modelos que claramente não servem para texto.
_HIDDEN_MODEL_MARKERS = ("embedding", "tts", "whisper", "transcribe", "audio", "realtime",
                         "dall-e", "gpt-image", "image", "moderation", "sora")
# ``type``/``code`` de falta de saldo ou de teto de gasto: repetir não adianta.
_NO_CREDIT_CODES = frozenset({"insufficient_quota", "credit_balance_exhausted",
                              "project_spend_limit_exceeded"})
_RATE_LIMIT_CODES = frozenset({"rate_limit_exceeded", "slow_down"})
_AUTH_CODES = frozenset({"invalid_api_key", "authentication_error", "permission_error"})
# Marcadores (minúsculos) de contexto excedido no ``code`` ou na mensagem.
_CONTEXT_MARKERS = ("context_length_exceeded", "context window", "context length",
                    "maximum context")
# Marcadores (minúsculos) das recusas que levam a uma nova tentativa ajustada.
_REASONING_MARKERS = ("reasoning", "effort")
_FILE_MARKERS = ("input_image", "input_file", "image", "file", "pdf")
_MAX_OUTPUT_FIELD = "max_output_tokens"
# Cópia do texto do loop (``loop._context_full_message`` sem a janela conhecida).
_CONTEXT_FULL_MESSAGE = ("o contexto do modelo encheu. Vale criar a tarefa com um modelo de "
                         "contexto maior.")
_MESSAGE_MAX = 300
_UNSUPPORTED_FILE_NOTE = "[arquivo não enviado: o modelo não aceita este tipo de arquivo]"
_PDF_FILENAME = "arquivo.pdf"
_FILE_LABELS = {"image": "de imagem", "pdf": "PDF"}
_NO_KEY = "a conexão da tarefa não tem chave de API: cadastre a chave na conexão"
_NO_KEY_CONNECTION = "a conexão não tem chave de API: cadastre a chave na conexão"
_NO_KEY_TEST = "Informe a chave de API da conexão."
_STREAM_CUT = "o stream do provedor terminou antes do fim da resposta"

# Evento final do stream -> estado da resposta.
_FINAL_EVENTS = {
    "response.completed": "completed",
    "response.incomplete": "incomplete",
    "response.failed": "failed",
}

WarningCallback = Callable[[str], None]


# ──────────────────────────── utilidades ────────────────────────────
def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _count(value: Any) -> int:
    """Inteiro >= 0 do campo de usage; ausente, inválido ou negativo vale 0."""
    number = _int(value)
    return number if number is not None and number > 0 else 0


def _json_object(data: Any) -> Optional[dict]:
    """``data`` decodificado quando é um objeto JSON; ``None`` nos outros casos."""
    if not isinstance(data, str) or not data:
        return None
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _short(text: str) -> str:
    """Texto numa linha só, cortado em cerca de ``_MESSAGE_MAX`` caracteres."""
    flat = " ".join(str(text or "").split())
    if len(flat) > _MESSAGE_MAX:
        return flat[:_MESSAGE_MAX] + "…"
    return flat


def _retry_after(headers: dict[str, str]) -> Optional[float]:
    """Cabeçalho ``retry-after`` em segundos (float >= 0), ou ``None`` se ausente ou inválido."""
    raw = (headers or {}).get("retry-after")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _describe(prefix: str, error_type: str, message: str) -> str:
    text = prefix
    if error_type:
        text += f" ({error_type})"
    if message:
        text += f": {_short(message)}"
    return text


def _notify(callback: Optional[WarningCallback], message: str) -> None:
    """Repassa o aviso ao callback da etapa; um erro no callback nunca derruba o agente."""
    if callback is None:
        return
    try:
        callback(message)
    except Exception as exc:
        logger.warning("falha no aviso da etapa: %s", type(exc).__name__)


def _headers(api_key: str) -> dict[str, str]:
    """Cabeçalhos fixos da API."""
    return {"Authorization": f"Bearer {api_key}", "content-type": "application/json"}


def _transport(api_key: str) -> HttpTransport:
    """Transporte da API com a chave, que é limpa de toda mensagem de erro."""
    return HttpTransport(API_BASE_URL, _headers(api_key), secrets=[api_key])


def _check_key(api_key: str) -> None:
    """``AuthError`` com a mensagem fixa do transporte quando a chave tem caractere inválido.

    A checagem faz a chave antiga ou editada à mão sair tipada, não repetível e sem nenhum
    pedido HTTP. A mensagem nunca leva a chave.
    """
    if not transport_mod.is_valid_secret(api_key):
        raise AuthError(transport_mod.INVALID_KEY_MESSAGE)


def _normalize_effort(effort: Any) -> str:
    return effort.strip().lower() if isinstance(effort, str) else ""


def _effort_message(model: str, requested: str, accepted: Optional[str]) -> str:
    if accepted:
        return f"esforço {requested} não aceito pelo modelo {model}; usando {accepted}"
    return f"esforço {requested} não aceito pelo modelo {model}; enviando sem esforço"


# ──────────────────────────── classificação de erros ────────────────────────────
def _error_parts(payload: Any) -> tuple[str, str, str, str]:
    """(type, message, param, code) do corpo de erro, como texto (vazio quando falta).

    Aceita o formato aninhado ``{"error": {...}}`` e o plano
    ``{"type": "error", "code", "message", "param"}``; no plano, ``type == "error"`` não conta
    como tipo. Campos de outro tipo viram texto vazio.
    """
    data = _dict(payload)
    error = data.get("error")
    if isinstance(error, dict):
        source = error
        error_type = _text(error.get("type"))
    elif isinstance(error, str) and error:
        return "", error, "", ""
    else:
        source = data
        error_type = _text(data.get("type"))
        if error_type == "error":
            error_type = ""
    return (error_type, _text(source.get("message")), _text(source.get("param")),
            _text(source.get("code")))


def _http_parts(err: HttpStatusError) -> tuple[str, str, str, str]:
    """(type, message, param, code) de uma resposta HTTP de erro, tolerante ao corpo.

    Um corpo que não é JSON (ou sem nenhum campo de erro) vira a mensagem.
    """
    body = err.body or ""
    try:
        payload = json.loads(body) if body else None
    except (ValueError, RecursionError):
        payload = None
    error_type, message, param, code = _error_parts(payload)
    if not error_type and not message and not code:
        message = body
    return error_type, message, param, code


def _is_context_full(code: str, message: str) -> bool:
    text = f"{code or ''} {message or ''}".lower()
    return any(marker in text for marker in _CONTEXT_MARKERS)


def _is_no_credit(error_type: str, code: str) -> bool:
    return error_type in _NO_CREDIT_CODES or code in _NO_CREDIT_CODES


def classify_http_error(err: HttpStatusError) -> ProviderError:
    """Traduz uma resposta HTTP de erro da API para o tipo de ``errors.py``.

    * 401/403: ``AuthError``;
    * 429 de saldo ou gasto (``insufficient_quota``, ``credit_balance_exhausted``,
      ``project_spend_limit_exceeded`` no type ou no code): ``NoCreditError``; os demais 429:
      ``RateLimitError`` com o ``retry-after`` (ou ``None``);
    * 5xx: ``TransientError``;
    * 400 de contexto excedido: ``ContextFullError`` com a mensagem do loop; os demais 400:
      ``PermanentError``;
    * os outros status (4xx inclusive): ``PermanentError``.

    O corpo pode não ser JSON (vira a mensagem, cortada) e já chega limpo pelo transporte.
    """
    status = err.status
    error_type, message, _param, code = _http_parts(err)
    text = _describe(f"a API da OpenAI respondeu HTTP {status}", error_type or code, message)
    if status in (401, 403):
        return AuthError(text)
    if status == 429:
        if _is_no_credit(error_type, code):
            return NoCreditError(text)
        return RateLimitError(text, retry_after=_retry_after(err.headers))
    if 500 <= status <= 599:
        return TransientError(text)
    if status == 400 and _is_context_full(code, message):
        return ContextFullError(_CONTEXT_FULL_MESSAGE)
    return PermanentError(text)


def classify_stream_error(payload: Any) -> ProviderError:
    """Traduz o ``event: error`` (ou o ``response.error`` de ``response.failed``) do stream.

    Contexto excedido: ``ContextFullError``; saldo ou gasto: ``NoCreditError``;
    rate_limit_exceeded/slow_down: ``RateLimitError`` sem espera; invalid_api_key/
    authentication_error/permission_error: ``AuthError``; invalid_request_error:
    ``PermanentError``; tipo desconhecido ou ausente: ``TransientError``.
    """
    error_type, message, _param, code = _error_parts(payload)
    text = _describe("a API da OpenAI falhou no meio da resposta", error_type or code, message)
    markers = {error_type, code} - {""}
    if _is_context_full(code, message):
        return ContextFullError(_CONTEXT_FULL_MESSAGE)
    if _is_no_credit(error_type, code):
        return NoCreditError(text)
    if markers & _RATE_LIMIT_CODES:
        return RateLimitError(text, retry_after=None)
    if markers & _AUTH_CODES:
        return AuthError(text)
    if error_type == "invalid_request_error":
        return PermanentError(text)
    return TransientError(text)


# ── recusas que levam a uma nova tentativa ajustada ──
def _rejects_max_output(err: HttpStatusError) -> bool:
    """400 que cita ``max_output_tokens`` no ``param`` ou na mensagem."""
    if err.status != 400:
        return False
    _type, message, param, _code = _http_parts(err)
    return _MAX_OUTPUT_FIELD in f"{param} {message}".lower()


def _rejects_reasoning(err: HttpStatusError) -> bool:
    """400 que cita ``reasoning`` ou ``effort`` no ``param`` ou na mensagem.

    Não vale para contexto excedido nem quando o ``param`` é o ``max_output_tokens``.
    """
    if err.status != 400:
        return False
    _type, message, param, code = _http_parts(err)
    if _is_context_full(code, message) or _MAX_OUTPUT_FIELD in param.lower():
        return False
    text = f"{param} {message}".lower()
    return any(marker in text for marker in _REASONING_MARKERS)


def _rejects_file(err: HttpStatusError) -> bool:
    """400 que cita imagem, arquivo ou PDF, sem ser contexto excedido nem recusa de esforço."""
    if err.status != 400 or _rejects_reasoning(err):
        return False
    _type, message, param, code = _http_parts(err)
    if _is_context_full(code, message):
        return False
    text = f"{param} {message}".lower()
    return any(marker in text for marker in _FILE_MARKERS)


def _accepted_effort(message: str, wanted: str) -> Optional[str]:
    """Maior nível citado na mensagem abaixo de ``wanted``, ou ``None``.

    O nível só conta com palavra inteira: ``high`` não casa dentro de ``xhigh``.
    """
    if wanted not in EFFORT_LEVELS:
        return None
    low = (message or "").lower()
    below = EFFORT_LEVELS[:EFFORT_LEVELS.index(wanted)]
    for candidate in reversed(below):
        if re.search(rf"\b{re.escape(candidate)}\b", low):
            return candidate
    return None


def _sent_file_kinds(items: Any) -> set[str]:
    """Tipos de arquivo (``image``/``pdf``) enviados nos ``function_call_output`` do input."""
    kinds: set[str] = set()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("type") != "function_call_output":
            continue
        output = item.get("output")
        for part in output if isinstance(output, list) else []:
            part_type = _dict(part).get("type")
            if part_type == "input_image":
                kinds.add("image")
            elif part_type == "input_file":
                kinds.add("pdf")
    return kinds


# ──────────────────────────── stream ────────────────────────────
def _arguments(value: Any) -> Any:
    """Argumentos de um ``function_call``: vazio vira ``{}``, JSON válido é decodificado e
    JSON inválido vai como o texto bruto (o loop devolve o erro ao modelo)."""
    if isinstance(value, dict):
        return copy.deepcopy(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return value


def _message_text(items: Sequence[dict]) -> str:
    """Texto juntado das partes ``output_text`` dos itens ``message``."""
    parts: list[str] = []
    for item in items:
        if item.get("type") != "message":
            continue
        content = item.get("content")
        for part in content if isinstance(content, list) else []:
            part = _dict(part)
            if part.get("type") == "output_text":
                parts.append(_text(part.get("text")))
    return "".join(parts)


def _parse_usage(usage: Any) -> Usage:
    """Usage da resposta, sem contagem dupla do cache (campos ausentes valem 0)."""
    values = _dict(usage)
    total = _count(values.get("input_tokens"))
    output = _count(values.get("output_tokens"))
    cached = _count(_dict(values.get("input_tokens_details")).get("cached_tokens"))
    return Usage(input_tokens=max(0, total - cached), output_tokens=output,
                 cache_read_tokens=cached)


class _StreamState:
    """Estado de uma resposta em stream: itens completos por índice, texto, usage e fim."""

    def __init__(self) -> None:
        self.items: dict[int, dict] = {}
        self.text_seen = False
        self.status: Optional[str] = None
        self.incomplete_reason: Optional[str] = None
        self.final_output: Optional[list] = None
        self.error: Any = None
        self.usage = Usage()
        self.finished = False

    def handle(self, kind: str, payload: dict) -> list[ModelEvent]:
        """Aplica um evento e devolve os eventos neutros que ele produz agora.

        Eventos desconhecidos (response.created, output_text.done,
        function_call_arguments.delta etc.) são ignorados.
        """
        if kind == "response.output_text.delta":
            return self._on_text_delta(payload)
        if kind == "response.output_item.done":
            return self._on_item_done(payload)
        status = _FINAL_EVENTS.get(kind)
        if status is not None:
            return self._on_final(status, payload)
        return []

    def _on_text_delta(self, payload: dict) -> list[ModelEvent]:
        delta = payload.get("delta")
        if isinstance(delta, str) and delta:
            self.text_seen = True
            return [TextDelta(delta)]
        return []

    def _on_item_done(self, payload: dict) -> list[ModelEvent]:
        item = payload.get("item")
        if not isinstance(item, dict):
            return []
        index = _int(payload.get("output_index"))
        if index is None:
            index = max(self.items, default=-1) + 1
        self.items[index] = copy.deepcopy(item)
        return []

    def _on_final(self, status: str, payload: dict) -> list[ModelEvent]:
        response = _dict(payload.get("response"))
        self.status = status
        reason = _dict(response.get("incomplete_details")).get("reason")
        self.incomplete_reason = reason if isinstance(reason, str) else None
        output = response.get("output")
        if isinstance(output, list):
            self.final_output = output
        self.error = response.get("error")
        self.usage = _parse_usage(response.get("usage"))
        self.finished = True
        return []

    def _reason(self, items: Sequence[dict]) -> StopReason:
        if self.status == "completed":
            if any(item.get("type") == "function_call" for item in items):
                return StopReason.TOOL_USE
            return StopReason.END
        if self.status == "incomplete":
            if self.incomplete_reason == "max_output_tokens":
                return StopReason.MAX_TOKENS
            if self.incomplete_reason == "content_filter":
                return StopReason.REFUSAL
            logger.warning("motivo de resposta incompleta desconhecido da API da OpenAI: %s; "
                           "tratado como fim", self.incomplete_reason)
            return StopReason.END
        logger.warning("estado final desconhecido da API da OpenAI: %s; tratado como fim",
                       self.status)
        return StopReason.END

    def finish(self) -> list[ModelEvent]:
        """Os ``ToolCall`` (só com ``TOOL_USE``), o texto de reserva e o ``StreamEnd``.

        O ``raw`` traz os itens de ``output_item.done`` na ordem dos índices, sem alteração
        (ou, sem nenhum, uma cópia de ``response.output``). Fora de ``TOOL_USE``, os
        ``function_call`` saem do ``raw``: estão incompletos e não podem ser reenviados.
        """
        ordered = [self.items[index] for index in sorted(self.items)]
        if not ordered and isinstance(self.final_output, list):
            ordered = [copy.deepcopy(item) for item in self.final_output
                       if isinstance(item, dict)]
        reason = self._reason(ordered)
        events: list[ModelEvent] = []
        if reason == StopReason.TOOL_USE:
            for item in ordered:
                if item.get("type") == "function_call":
                    events.append(ToolCall(_text(item.get("call_id")), _text(item.get("name")),
                                           _arguments(item.get("arguments"))))
            raw = ordered
        else:
            raw = [item for item in ordered if item.get("type") != "function_call"]
        if not self.text_seen:
            text = _message_text(raw)
            if text:
                events.append(TextDelta(text))
        events.append(StreamEnd(reason, self.usage, raw))
        return events


# ──────────────────────────── cliente ────────────────────────────
class _ProviderMemory:
    """Decisões guardadas entre as execuções do mesmo provedor.

    ``efforts``: (modelo, nível pedido) -> nível aceito, ou ``None`` (sem reasoning/include).
    ``no_max_output``: modelos que recusaram ``max_output_tokens``.
    """

    def __init__(self) -> None:
        self.efforts: dict[tuple[str, str], Optional[str]] = {}
        self.no_max_output: set[str] = set()


class OpenAIClient(ModelClient):
    """``ModelClient`` da Responses API da OpenAI.

    ``memory`` são as decisões do provedor (esforço e ``max_output_tokens``), que valem para
    os agentes seguintes. ``on_warning`` (opcional) recebe os avisos, cada um uma vez por
    cliente; o cliente é novo a cada execução, então o aviso sai uma vez por execução.
    """

    def __init__(self, transport: HttpTransport, memory: _ProviderMemory,
                 on_warning: Optional[WarningCallback] = None) -> None:
        self.transport = transport
        self.memory = memory
        self.on_warning = on_warning
        self._warned: set = set()
        self._refused_files: set[str] = set()

    # ---- avisos ----
    def _warn(self, key: Any, message: str) -> None:
        """Aviso no log do servidor e no callback da etapa, uma vez por ``key``."""
        if key in self._warned:
            return
        self._warned.add(key)
        logger.warning("%s", message)
        _notify(self.on_warning, message)

    # ---- esforço ----
    def _effort_for(self, model: str, effort: str) -> Optional[str]:
        """Nível de esforço a enviar, ou ``None`` (sem reasoning nem include).

        Um nível fora de ``EFFORT_LEVELS`` não vai. Com decisão guardada no provedor, vale a
        decisão, com aviso uma vez por execução; sem decisão, vai o nível pedido.
        """
        level = _normalize_effort(effort)
        if level not in EFFORT_LEVELS:
            return None
        key = (str(model), level)
        if key in self.memory.efforts:
            decided = self.memory.efforts[key]
            self._warn(("effort", str(model), level, decided),
                       _effort_message(model, level, decided))
            return decided
        return level

    # ---- histórico ----
    def _file_part(self, output: ToolOutput) -> Any:
        """``output`` de um ``function_call_output``.

        Sem binário, o texto. Imagem vai como ``input_image`` (data URL) e PDF como
        ``input_file``, depois do texto. Um tipo recusado pelo modelo nesta execução, ou outro
        binário, vai só como texto com uma nota fixa, com aviso uma vez por tipo.
        """
        result = output.result
        text = result.text if isinstance(result.text, str) else ""
        data = getattr(result, "data", None)
        if not data:
            return text
        media_type = getattr(result, "media_type", "") or ""
        if media_type.startswith("image/"):
            kind: Optional[str] = "image"
        elif media_type == "application/pdf":
            kind = "pdf"
        else:
            kind = None
        if kind is None or kind in self._refused_files:
            if kind is None:
                label = media_type or "sem tipo"
                self._warn(("file", label), f"arquivo {label} não enviado ao modelo: o modelo "
                                            f"não aceita este tipo de arquivo")
            else:
                self._warn(("file", kind), f"arquivo {_FILE_LABELS[kind]} não aceito pelo "
                                           f"modelo; enviado como nota de texto")
            return (text + "\n\n" if text else "") + _UNSUPPORTED_FILE_NOTE
        encoded = base64.b64encode(bytes(data)).decode("ascii")
        parts: list[dict] = [{"type": "input_text", "text": text}] if text else []
        if kind == "image":
            parts.append({"type": "input_image",
                          "image_url": f"data:{media_type};base64,{encoded}",
                          "detail": "auto"})
        else:
            parts.append({"type": "input_file", "filename": _PDF_FILENAME,
                          "file_data": encoded})
        return parts

    def build_input(self, history: Sequence[Message]) -> list:
        """Tradução do histórico para o ``input`` (com ``store: false``, reenvia tudo).

        * ``UserMessage``: mensagem ``user`` com uma parte ``input_text``;
        * ``AssistantMessage``: os itens do ``raw`` sem alteração nenhuma quando é uma lista
          não vazia; sem ``raw``, uma mensagem ``assistant`` com o texto (reserva rara); uma
          resposta vazia é omitida;
        * ``ToolResultsMessage``: um ``function_call_output`` por resultado, na ordem.

        O histórico do loop nunca é alterado.
        """
        items: list = []
        for message in history:
            if isinstance(message, UserMessage):
                items.append({"role": "user",
                              "content": [{"type": "input_text", "text": message.text}]})
            elif isinstance(message, AssistantMessage):
                if isinstance(message.raw, list) and message.raw:
                    items.extend(message.raw)
                elif message.text:
                    items.append({"role": "assistant", "content": message.text})
            elif isinstance(message, ToolResultsMessage):
                for output in message.outputs:
                    items.append({"type": "function_call_output", "call_id": output.call_id,
                                  "output": self._file_part(output)})
        return items

    def build_body(self, *, instructions: str, history: Sequence[Message],
                   tools: Sequence[Any], model: str, effort: str,
                   allow_tools: bool) -> dict:
        """Corpo de ``POST /v1/responses``, só com os campos do anexo.

        Com nível de esforço vão ``reasoning`` e ``include`` (raciocínio cifrado); sem, nenhum
        dos dois. ``max_output_tokens`` não vai para o modelo que já o recusou.
        """
        body: dict[str, Any] = {"model": model}
        if instructions:
            body["instructions"] = instructions
        body["input"] = self.build_input(history)
        tool_defs = [{"type": "function", "name": spec.name, "description": spec.description,
                      "parameters": spec.parameters, "strict": False} for spec in tools]
        if tool_defs:
            body["tools"] = tool_defs
        # allow_tools=False não envia tool_choice, que não consta no anexo da API: a lista de
        # ferramentas fica igual (mantém o raciocínio válido) e, se o modelo ainda assim pedir
        # uma leitura, o loop trata a leitura indevida.
        body["stream"] = True
        body["store"] = False
        if str(model) not in self.memory.no_max_output:
            body["max_output_tokens"] = DEFAULT_MAX_OUTPUT_TOKENS
        level = self._effort_for(model, effort)
        if level:
            body["reasoning"] = {"effort": level}
            body["include"] = ["reasoning.encrypted_content"]
        return body

    # ---- novas tentativas ajustadas ----
    def _adjust(self, exc: HttpStatusError, body: dict, model: str, effort: str,
                adjusted: set[str]) -> bool:
        """Ajusta o pedido para uma recusa conhecida; ``True`` quando vale repetir.

        Cada tipo de ajuste (esforço, ``max_output_tokens``, arquivo) acontece uma vez só por
        chamada.
        """
        if exc.status != 400:
            return False
        if "reasoning" not in adjusted and "reasoning" in body and _rejects_reasoning(exc):
            adjusted.add("reasoning")
            requested = _normalize_effort(effort)
            sent = _text(_dict(body.get("reasoning")).get("effort"))
            accepted = _accepted_effort(_http_parts(exc)[1], sent)
            self.memory.efforts[(str(model), requested)] = accepted
            self._warn(("effort", str(model), requested, accepted),
                       _effort_message(model, requested, accepted))
            return True
        if ("max_output" not in adjusted and _MAX_OUTPUT_FIELD in body
                and _rejects_max_output(exc)):
            adjusted.add("max_output")
            self.memory.no_max_output.add(str(model))
            self._warn(("max_output", str(model)),
                       f"o modelo {model} não aceita max_output_tokens; enviando sem esse campo")
            return True
        if "file" not in adjusted:
            kinds = _sent_file_kinds(body.get("input"))
            if kinds and _rejects_file(exc):
                adjusted.add("file")
                for kind in sorted(kinds):
                    self._refused_files.add(kind)
                    self._warn(("file", kind), f"arquivo {_FILE_LABELS[kind]} não aceito pelo "
                                               f"modelo {model}; enviado como nota de texto")
                return True
        return False

    def _redacted(self, value: Any) -> Any:
        """``value`` (JSON) sem os segredos do transporte; ``None`` se não serializa."""
        try:
            text = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return None
        try:
            return json.loads(self.transport.redact(text))
        except (ValueError, RecursionError):
            return None

    # ---- stream ----
    async def stream(self, *, instructions: str, history: Sequence[Message],
                     tools: Sequence[Any], model: str, effort: str,
                     allow_tools: bool) -> AsyncIterator[ModelEvent]:
        """Uma chamada à API em stream, traduzida para eventos neutros.

        Emite ``TextDelta`` conforme o texto chega e, no fim, os ``ToolCall`` (só quando a
        resposta pede ferramentas) e o ``StreamEnd`` com o usage e o ``raw``. Um 400 de
        recusa conhecida (esforço, ``max_output_tokens``, arquivo) leva a uma nova tentativa
        ajustada, uma vez por tipo, antes de qualquer evento. Todo ``ProviderError`` sai com
        ``add_usage`` do que já foi gasto. O cancelamento passa sem captura e o transporte
        fecha a conexão. Não há tempo limite nem espera aqui.
        """
        state = _StreamState()
        adjusted: set[str] = set()
        emitted = False
        try:
            while True:
                body = self.build_body(instructions=instructions, history=history,
                                       tools=tools, model=model, effort=effort,
                                       allow_tools=allow_tools)
                state = _StreamState()
                try:
                    async with contextlib.aclosing(
                            self.transport.stream_sse(RESPONSES_PATH, body)) as events:
                        async for sse in events:
                            payload = _json_object(sse.data)
                            if payload is None:
                                continue
                            kind = payload.get("type")
                            if not isinstance(kind, str) or not kind:
                                kind = sse.event
                            if kind == "error":
                                clean = _json_object(self.transport.redact(sse.data)) or {}
                                raise classify_stream_error(clean)
                            for event in state.handle(kind, payload):
                                emitted = True
                                yield event
                            if state.finished:
                                break
                except HttpStatusError as exc:
                    # O status chega antes do primeiro evento: só repete sem nada emitido.
                    if emitted or not self._adjust(exc, body, model, effort, adjusted):
                        raise
                    continue
                break
            if state.status == "failed":
                raise classify_stream_error({"error": self._redacted(state.error)})
            if not state.finished:
                raise TransientError(_STREAM_CUT)
            for event in state.finish():
                yield event
        except HttpStatusError as exc:
            usage = state.usage
            raise classify_http_error(exc).add_usage(usage.input_total,
                                                     usage.output_tokens) from None
        except ProviderError as exc:
            usage = state.usage
            exc.add_usage(usage.input_total, usage.output_tokens)
            raise


# ──────────────────────────── provedor ────────────────────────────
def filter_models(entries: Any) -> list[str]:
    """Ids de ``data[]`` na ordem da API, sem os modelos que claramente não servem para texto."""
    ids: list[str] = []
    for entry in entries if isinstance(entries, list) else []:
        model_id = _dict(entry).get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        low = model_id.lower()
        if any(marker in low for marker in _HIDDEN_MODEL_MARKERS):
            continue
        ids.append(model_id)
    return ids


class OpenAIApiProvider(Provider):
    """Provedor da Responses API da OpenAI, sobre o loop do harness.

    Contrato de ``run``: a chave vem de ``request.connection``; sem ela, ou com caractere
    inválido, ``AuthError`` sem nenhum pedido. A janela de contexto é desconhecida (a API não
    informa). As decisões de esforço e de ``max_output_tokens`` ficam guardadas no provedor e
    valem para os agentes seguintes. A correção de formato e as novas tentativas acontecem
    dentro do loop.
    """

    kind = "openai_api"
    handles_format_correction = True
    handles_retries = True

    def __init__(self) -> None:
        self._memory = _ProviderMemory()

    async def test_connection(self, config: ConnectionConfig) -> ConnectionTestResult:
        """Uma página de ``GET /v1/models``: confere a chave sem gastar tokens."""
        api_key = config.api_key
        if not api_key:
            return ConnectionTestResult(False, _NO_KEY_TEST)
        _check_key(api_key)
        try:
            await _transport(api_key).get_json(MODELS_PATH)
        except HttpStatusError as exc:
            raise classify_http_error(exc) from None
        return ConnectionTestResult(True)

    async def list_models(self, config: ConnectionConfig) -> list[ModelInfo]:
        """Modelos de texto da conta, na ordem da API, sem limites (a API não informa)."""
        api_key = config.api_key
        if not api_key:
            raise AuthError(_NO_KEY_CONNECTION)
        _check_key(api_key)
        try:
            # Só a primeira página: a resposta traz has_more/last_id, mas o anexo não documenta
            # o parâmetro da página seguinte. O campo de modelo continua livre na tela.
            page = _dict(await _transport(api_key).get_json(MODELS_PATH))
        except HttpStatusError as exc:
            raise classify_http_error(exc) from None
        return [ModelInfo(name=model_id, context_window=None, max_output_tokens=None)
                for model_id in filter_models(page.get("data"))]

    async def run(self, request: AgentRequest,
                  on_activity: Optional[ActivityCallback] = None) -> AgentResult:
        connection = request.connection
        api_key = connection.api_key if connection is not None else None
        if not api_key:
            raise AuthError(_NO_KEY)
        _check_key(api_key)
        client = OpenAIClient(_transport(api_key), self._memory, on_warning=request.on_warning)
        loop_provider = LoopProvider(client, self.kind, context_window=None)
        return await loop_provider.run(request, on_activity)
