"""Provedor ``gemini_api``: a API do Google Gemini (``generateContent``), sem SDK, sobre o
transporte comum.

* ``GeminiClient`` (``ModelClient``): traduz instruções, histórico, ferramentas e esforço para
  ``systemInstruction``/``contents``/``tools``/``generationConfig`` de
  ``POST /v1beta/models/{modelo}:streamGenerateContent?alt=sse`` e os pedaços SSE para
  ``TextDelta``/``ToolCall``/``StreamEnd``. As ``parts`` do modelo ficam no ``raw`` como
  vieram (separadas, na ordem e com cada ``thoughtSignature`` na mesma parte) e voltam à API
  como ``{"role": "model", "parts": [...]}``. Os resultados de uma rodada de ferramentas vão
  numa única mensagem ``user``, um ``functionResponse`` por chamada (mesmo id e mesma ordem),
  com a ``inlineData`` de imagem/PDF depois. O esforço vira ``thinkingConfig.thinkingLevel``
  (``max`` vira ``xhigh``; nunca ``thinkingBudget``). Um 400 que recusa o nível, ou o
  arquivo, leva a uma única nova tentativa ajustada na mesma chamada. Com
  ``allow_tools=False`` a lista ``tools`` fica igual e, só quando há ferramentas, vai
  ``toolConfig.functionCallingConfig.mode = NONE``;
* ``GeminiApiProvider`` (``Provider``): roda o loop do harness (``LoopProvider``) com a chave
  da conexão da tarefa (``request.connection``), com a janela de contexto
  (``inputTokenLimit``) e o ``maxOutputTokens`` (``outputTokenLimit``) do modelo quando a
  lista de modelos os informa. Testa a conexão com uma página de ``GET /v1beta/models`` e
  lista os modelos seguindo o ``nextPageToken``, só os que aceitam ``generateContent`` (sem
  gastar tokens). ``list_models`` esconde pelo nome os modelos de voz, imagem e embedding
  (``HIDDEN_MODEL_PARTS``/``HIDDEN_MODEL_SEQUENCES`` como partes separadas por hífen); um
  modelo escondido digitado à mão continua recebendo os limites. Guarda entre as execuções
  os níveis de raciocínio recusados por modelo. Uma chave com caractere inválido vira
  ``AuthError`` no começo de ``run``, ``test_connection`` e ``list_models``, sem nenhum
  pedido;
* avisos (nível de raciocínio não aceito, limites do modelo não lidos, arquivo não aceito)
  vão ao log do servidor e, por ``request.on_warning``, ao log da etapa, uma vez por execução;
* ``classify_http_error``/``classify_stream_error``: traduzem as falhas da API (corpo
  ``{"error": {code, message, status, details}}``) para os tipos de ``errors.py``: chave
  recusada (``AuthError``), saldo esgotado (``NoCreditError``), limite de uso
  (``RateLimitError``), contexto excedido (``ContextFullError``) e falha passageira
  (``TransientError``) sempre separados, tolerando corpo que não é JSON e campos ausentes.
  O 429 usa o cabeçalho ``retry-after`` ou, sem ele, o ``RetryInfo.retryDelay`` do corpo
  (``"34s"``, ``"34.2s"``). Cota zero (``quotaValue`` ``"0"`` no ``QuotaFailure`` ou
  ``limit: 0`` na mensagem) é erro definitivo (``PermanentError``); teto de gasto
  ("spending cap"/"spend cap") e ``code`` 402 no meio do stream são ``NoCreditError``. Cada
  mensagem termina com a dica de ação da classe (``add_hint(default_hint(erro))``), menos as
  que já trazem a própria ação: o contexto cheio (texto montado a partir de
  ``loop._BIGGER_MODEL``) e a cota zero (``_ZERO_QUOTA_MESSAGE``: outro modelo ou cobrança);
* ``finishReason``: só ``STOP`` é fim normal e ``MAX_TOKENS`` leva à continuação. Bloqueios
  (``_BLOCK_REASONS``) e o ``promptFeedback.blockReason`` viram ``RefusalError``;
  ``MALFORMED_RESPONSE``, ``MALFORMED_FUNCTION_CALL`` e ``UNEXPECTED_TOOL_CALL`` viram
  ``TransientError``, que o retry do loop repete; ``MISSING_THOUGHT_SIGNATURE`` e
  ``TOO_MANY_TOOL_CALLS`` viram ``PermanentError``; ``OTHER`` e qualquer motivo desconhecido
  viram ``TransientError`` com o motivo (repetidos pelo loop). Essas mensagens já dizem a
  ação (reformular a tarefa, outro modelo ou a nova tentativa automática).

A chave nunca vai na URL, no log nem em mensagem de erro: ela só vai no cabeçalho
``x-goog-api-key`` e o transporte limpa os corpos.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import json
import logging
import math
import re
from typing import Any, AsyncIterator, Callable, Optional, Sequence
from urllib.parse import quote

from app.pipeline.llm import loop as loop_mod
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
    RefusalError,
    TransientError,
    default_hint,
)
from app.pipeline.llm.loop import LoopProvider
from app.pipeline.llm.transport import HttpStatusError, HttpTransport

# ── Constantes do módulo (os testes trocam com monkeypatch) ──
# Endereço da API. Lido a cada chamada, nunca copiado na importação.
API_BASE_URL = "https://generativelanguage.googleapis.com"
# Caminho da lista de modelos; o caminho do stream é montado a partir dele.
MODELS_PATH = "/v1beta/models"
# Tamanho máximo da resposta quando a lista de modelos não informa o ``outputTokenLimit``.
# Inclui os tokens de raciocínio.
DEFAULT_MAX_OUTPUT_TOKENS = 65_536
# Modelos por página na lista.
MODELS_PAGE_SIZE = 1000
# Páginas no máximo ao seguir o ``nextPageToken`` (proteção contra laço na paginação).
MAX_MODEL_PAGES = 100
# Esforço da tarefa -> ``thinkingLevel``. O Gemini não tem ``max``: vai o maior, ``xhigh``.
EFFORT_TO_THINKING = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
                      "max": "xhigh"}
# Partes do nome (separadas por hífen, em minúsculas) que escondem o modelo da lista: voz,
# imagem, vídeo e embedding informam ``generateContent`` mas não geram texto.
HIDDEN_MODEL_PARTS = frozenset({"tts", "image", "audio", "embedding", "imagen", "veo"})
# Sequências de partes consecutivas do nome que também escondem o modelo (ex.: ``nano-banana``).
HIDDEN_MODEL_SEQUENCES = (("nano", "banana"),)

logger = logging.getLogger("esteira")

_MODEL_PREFIX = "models/"
_STREAM_SUFFIX = ":streamGenerateContent?alt=sse"
_KEY_INVALID_REASON = "API_KEY_INVALID"
# ``finishReason`` de bloqueio do provedor: repetir não adianta.
_BLOCK_REASONS = frozenset({"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII",
                            "LANGUAGE", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT",
                            "IMAGE_RECITATION", "IMAGE_OTHER", "NO_IMAGE"})
# ``finishReason`` de chamada de ferramenta inválida: vale repetir a chamada.
_RETRY_REASONS = frozenset({"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"})
# ``finishReason`` de resposta malformada: vale repetir a chamada.
_MALFORMED_REASONS = frozenset({"MALFORMED_RESPONSE"})
# ``finishReason`` que repetir a mesma chamada não resolve.
_PERMANENT_REASONS = frozenset({"MISSING_THOUGHT_SIGNATURE", "TOO_MANY_TOOL_CALLS"})
# ``status`` do corpo de erro que indica chave recusada.
_AUTH_STATUSES = frozenset({"PERMISSION_DENIED", "UNAUTHENTICATED"})
# Marcadores (minúsculos) da recusa do ``thinkingLevel``, na mensagem ou nos ``details``.
_THINKING_MARKERS = ("thinkinglevel", "thinking_level", "thinkingconfig", "thinking")
# Marcadores (minúsculos) de contexto excedido na mensagem.
_CONTEXT_MARKERS = ("input token count", "exceeds the maximum number of tokens",
                    "context window", "context length", "too many tokens")
# Marcadores (minúsculos) das recusas de arquivo que levam a uma nova tentativa ajustada.
_FILE_MARKERS = ("inlinedata", "inline_data", "mime", "pdf", "image", "file")
# ``@type`` do detalhe com a espera sugerida (``retryDelay``) no corpo do 429.
_RETRY_INFO_TYPE = "type.googleapis.com/google.rpc.RetryInfo"
# Final do ``@type`` do detalhe com as violações de cota (``violations[].quotaValue``).
_QUOTA_FAILURE_SUFFIX = "google.rpc.QuotaFailure"
# ``retryDelay`` em segundos ("34s", "34.2s"), usado com ``fullmatch`` depois do ``strip``.
_RETRY_DELAY_RE = re.compile(r"(\d+(?:\.\d+)?)s")
# ``limit: 0`` na mensagem (cota zero); não casa ``limit: 05``, ``limit: 0.5`` nem ``limit: 10``.
_ZERO_LIMIT_RE = re.compile(r"\blimit:\s*0(?!\d|\.\d)", re.IGNORECASE)
# Marcadores (minúsculos) do teto de gasto da conta na mensagem.
_SPENDING_CAP_MARKERS = ("spending cap", "spend cap")
_ZERO_QUOTA_MESSAGE = ("este modelo não tem cota no plano da conta do Gemini; use outro modelo "
                       "ou ative a cobrança no Google AI Studio")
# Prefixo do id local da chamada que veio sem ``functionCall.id``; nunca vai à API.
_LOCAL_ID_PREFIX = "esteira-gemini-call-"
# Texto do contexto cheio, montado a partir do loop (``loop._context_full_message`` sem a
# janela conhecida), para os dois não se desencontrarem.
_CONTEXT_FULL_MESSAGE = "o contexto do modelo encheu. " + loop_mod._BIGGER_MODEL
_MESSAGE_MAX = 300
_UNSUPPORTED_FILE_NOTE = "[arquivo não enviado: o modelo não aceita este tipo de arquivo]"
_FILE_LABELS = {"image": "de imagem", "pdf": "PDF"}
_NO_KEY = "a conexão da tarefa não tem chave de API: cadastre a chave na conexão"
_NO_KEY_CONNECTION = "a conexão não tem chave de API: cadastre a chave na conexão"
_NO_KEY_TEST = "Informe a chave de API da conexão."
_STREAM_CUT = ("o stream do provedor terminou antes do fim da resposta; a esteira tenta de novo "
               "sozinha")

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


def _positive(value: Any) -> Optional[int]:
    """Inteiro > 0 de um limite do modelo, ou ``None`` se ausente ou inválido."""
    number = _int(value)
    return number if number is not None and number > 0 else None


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


def _notify(callback: Optional[WarningCallback], message: str) -> None:
    """Repassa o aviso ao callback da etapa; um erro no callback nunca derruba o agente."""
    if callback is None:
        return
    try:
        callback(message)
    except Exception as exc:
        logger.warning("falha no aviso da etapa: %s", type(exc).__name__)


def _headers(api_key: str) -> dict[str, str]:
    """Cabeçalhos fixos da API: a chave vai só aqui, nunca na URL."""
    return {"x-goog-api-key": api_key, "content-type": "application/json"}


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


def _model_id(model: Any) -> str:
    """Nome do modelo sem espaços nas pontas e sem o prefixo ``models/`` da lista."""
    text = str(model or "").strip()
    if text.startswith(_MODEL_PREFIX):
        text = text[len(_MODEL_PREFIX):]
    return text


def _stream_path(model: Any) -> str:
    """Caminho do stream: ``/v1beta/models/{modelo}:streamGenerateContent?alt=sse``.

    Aceita o nome com ou sem ``models/``, sem duplicar o prefixo. A query fica no caminho: o
    ``httpx`` a mantém junto com o ``base_url``. A chave nunca entra aqui.
    """
    name = quote(_model_id(model), safe="-._~")
    return f"{MODELS_PATH}/{name}{_STREAM_SUFFIX}"


def _thinking_level(effort: Any) -> Optional[str]:
    """``thinkingLevel`` do esforço pedido, ou ``None`` se o nível é vazio ou desconhecido."""
    level = effort.strip().lower() if isinstance(effort, str) else ""
    if not level:
        return None
    return EFFORT_TO_THINKING.get(level)


def _thinking_message(model: str, level: str) -> str:
    return (f"nível de raciocínio {level} não aceito pelo modelo {model}; "
            "enviando sem thinkingConfig")


def _file_kind(media_type: str) -> Optional[str]:
    """``image`` ou ``pdf`` para os binários que podem ir como ``inlineData``; senão ``None``."""
    if media_type.startswith("image/"):
        return "image"
    if media_type == "application/pdf":
        return "pdf"
    return None


# ──────────────────────────── classificação de erros ────────────────────────────
def _error_parts(payload: Any) -> tuple[Optional[int], str, str, set[str]]:
    """(code, status, message, reasons) do corpo ``{"error": {code, message, status, details}}``.

    Os ``reasons`` vêm de ``details[].reason`` (só textos). Campos ausentes ou de outro tipo
    viram vazio (``None`` no ``code``). Um ``error`` que é só texto vira a mensagem.
    """
    error = _dict(payload).get("error")
    if isinstance(error, str) and error:
        return None, "", error, set()
    error = _dict(error)
    reasons: set[str] = set()
    details = error.get("details")
    for detail in details if isinstance(details, list) else []:
        reason = _dict(detail).get("reason")
        if isinstance(reason, str) and reason:
            reasons.add(reason)
    return (_int(error.get("code")), _text(error.get("status")), _text(error.get("message")),
            reasons)


def _error_details(payload: Any) -> list[dict]:
    """Os itens (objetos) de ``error.details``; payload, error ou details ausentes viram ``[]``."""
    details = _dict(_dict(payload).get("error")).get("details")
    if not isinstance(details, list):
        return []
    return [detail for detail in details if isinstance(detail, dict)]


def _retry_delay(details: Sequence[dict]) -> Optional[float]:
    """``retryDelay`` do primeiro ``google.rpc.RetryInfo`` em segundos, ou ``None``.

    Só vale o texto no formato ``"34s"``/``"34.2s"`` (espaços nas pontas são ignorados), com
    valor finito e >= 0. Qualquer outro caso (número, unidade diferente, negativo) dá ``None``.
    """
    for detail in details:
        if detail.get("@type") != _RETRY_INFO_TYPE:
            continue
        raw = detail.get("retryDelay")
        if not isinstance(raw, str):
            return None
        match = _RETRY_DELAY_RE.fullmatch(raw.strip())
        if match is None:
            return None
        value = float(match.group(1))
        if not math.isfinite(value) or value < 0:
            return None
        return value
    return None


def _is_zero_quota_value(value: Any) -> bool:
    """``quotaValue`` igual a zero: o texto ``"0"`` (sem espaços nas pontas) ou o inteiro 0."""
    if isinstance(value, str):
        return value.strip() == "0"
    return _int(value) == 0


def _zero_quota(details: Sequence[dict], message: str) -> bool:
    """O modelo não tem cota no plano da conta?

    Verdadeiro quando um ``google.rpc.QuotaFailure`` tem alguma violação com ``quotaValue``
    zero, ou quando a mensagem traz ``limit: 0`` (sem casar ``limit: 05`` nem ``limit: 0.5``).
    """
    for detail in details:
        kind = detail.get("@type")
        if not isinstance(kind, str) or not kind.endswith(_QUOTA_FAILURE_SUFFIX):
            continue
        violations = detail.get("violations")
        for violation in violations if isinstance(violations, list) else []:
            if _is_zero_quota_value(_dict(violation).get("quotaValue")):
                return True
    return bool(_ZERO_LIMIT_RE.search(message or ""))


def _spending_cap(message: str) -> bool:
    """A mensagem fala do teto de gasto da conta ("spending cap"/"spend cap")?"""
    low = (message or "").lower()
    return any(marker in low for marker in _SPENDING_CAP_MARKERS)


def _hinted(error: ProviderError) -> ProviderError:
    """``error`` com a dica de ação da classe no fim da mensagem (``default_hint``).

    Só troca o texto: ``retryable``, ``retry_after`` e os tokens ficam como estão.
    """
    return error.add_hint(default_hint(error))


def _resource_exhausted(text: str, message: str, details: Sequence[dict],
                        retry_after: Optional[float]) -> ProviderError:
    """Erro de um 429/``RESOURCE_EXHAUSTED``, já com a ação no texto.

    Cota zero vira ``PermanentError`` com a mensagem clara (``_ZERO_QUOTA_MESSAGE``, que já
    diz a ação: outro modelo ou cobrança) e sem dica genérica; teto de gasto vira
    ``NoCreditError`` com ``HINT_NO_CREDIT``; o resto (inclusive a cota diária maior que zero)
    vira ``RateLimitError`` com a espera informada e ``HINT_RATE_LIMIT``.
    """
    if _zero_quota(details, message):
        return PermanentError(f"{_ZERO_QUOTA_MESSAGE} ({text})")
    if _spending_cap(message):
        return _hinted(NoCreditError(text))
    return _hinted(RateLimitError(text, retry_after=retry_after))


def _http_payload(err: HttpStatusError) -> Any:
    """Corpo da resposta de erro decodificado, ou ``None`` quando não é JSON."""
    body = err.body or ""
    try:
        return json.loads(body) if body else None
    except (ValueError, RecursionError):
        return None


def _http_parts(err: HttpStatusError) -> tuple[Optional[int], str, str, set[str]]:
    """(code, status, message, reasons) de uma resposta HTTP de erro, tolerante ao corpo.

    Um corpo que não é JSON (ou sem nenhum campo de erro) vira a mensagem. O corpo já chega
    limpo pelo transporte.
    """
    code, status, message, reasons = _error_parts(_http_payload(err))
    if code is None and not status and not message and not reasons:
        message = err.body or ""
    return code, status, message, reasons


def _details_text(err: HttpStatusError) -> str:
    """``error.details`` do corpo em JSON minúsculo (vazio quando não há)."""
    details = _dict(_dict(_http_payload(err)).get("error")).get("details")
    if not details:
        return ""
    return json.dumps(details, ensure_ascii=False).lower()


def _is_context_full(message: str) -> bool:
    low = (message or "").lower()
    return any(marker in low for marker in _CONTEXT_MARKERS)


def _describe(prefix: str, status: str, message: str) -> str:
    text = prefix
    if status:
        text += f" ({status})"
    if message:
        text += f": {_short(message)}"
    return text


def classify_http_error(err: HttpStatusError) -> ProviderError:
    """Traduz uma resposta HTTP de erro da API do Gemini para o tipo de ``errors.py``.

    Regras do anexo de referência da API, nesta ordem:

    * 400 com ``details[].reason`` = ``API_KEY_INVALID``, 401 ou 403 (``PERMISSION_DENIED``
      etc.): ``AuthError``;
    * 402 (``RESOURCE_EXHAUSTED``, saldo esgotado): ``NoCreditError``, mesmo com cota zero;
    * 429 (``RESOURCE_EXHAUSTED``): cota zero (``quotaValue`` ``"0"`` no ``QuotaFailure`` ou
      ``limit: 0`` na mensagem) vira ``PermanentError`` com a mensagem clara; teto de gasto
      ("spending cap"/"spend cap") vira ``NoCreditError``; o resto vira ``RateLimitError``
      com a espera do cabeçalho ``retry-after`` ou, sem ele, do ``RetryInfo.retryDelay`` do
      corpo (ou ``None``);
    * 5xx: ``TransientError``;
    * 400 de contexto excedido ("input token count … exceeds the maximum number of tokens"):
      ``ContextFullError`` com a mensagem do loop;
    * os demais (outros 400, 404 de modelo inexistente etc.): ``PermanentError``.

    O corpo pode não ser JSON (vira a mensagem, cortada por ``_short``) e já chega limpo pelo
    transporte, então a chave não aparece. A mensagem termina com a dica de ação da classe,
    menos no contexto cheio e na cota zero, que já trazem a própria ação.
    """
    status = err.status
    _code, api_status, message, reasons = _http_parts(err)
    text = _describe(f"a API do Gemini respondeu HTTP {status}", api_status, message)
    if status in (401, 403) or (status == 400 and _KEY_INVALID_REASON in reasons):
        return _hinted(AuthError(text))
    if status == 402:
        return _hinted(NoCreditError(text))
    if status == 429:
        details = _error_details(_http_payload(err))
        wait = _retry_after(err.headers)
        if wait is None:
            wait = _retry_delay(details)
        return _resource_exhausted(text, message, details, wait)
    if 500 <= status <= 599:
        return _hinted(TransientError(text))
    if status == 400 and _is_context_full(message):
        return ContextFullError(_CONTEXT_FULL_MESSAGE)
    return _hinted(PermanentError(text))


def classify_stream_error(payload: Any) -> ProviderError:
    """Traduz um evento SSE com ``error`` (falha no meio da resposta).

    Ordem: contexto excedido: ``ContextFullError``; ``code`` 402: ``NoCreditError``;
    ``code`` 429 ou ``RESOURCE_EXHAUSTED``: cota zero vira ``PermanentError``, teto de gasto
    vira ``NoCreditError`` e o resto vira ``RateLimitError`` com a espera do
    ``RetryInfo.retryDelay`` (ou ``None``); ``API_KEY_INVALID``, 401/403,
    ``PERMISSION_DENIED`` ou ``UNAUTHENTICATED``: ``AuthError``; ``INVALID_ARGUMENT`` ou
    ``code`` 400: ``PermanentError``; o resto (``INTERNAL``, ``UNAVAILABLE``, ausente):
    ``TransientError``. O payload já chega limpo da chave. As mensagens terminam com a dica
    de ação da classe, menos o contexto cheio e a cota zero.
    """
    code, status, message, reasons = _error_parts(payload)
    text = _describe("a API do Gemini falhou no meio da resposta", status, message)
    if _is_context_full(message):
        return ContextFullError(_CONTEXT_FULL_MESSAGE)
    if code == 402:
        return _hinted(NoCreditError(text))
    if code == 429 or status == "RESOURCE_EXHAUSTED":
        details = _error_details(payload)
        return _resource_exhausted(text, message, details, _retry_delay(details))
    if _KEY_INVALID_REASON in reasons or code in (401, 403) or status in _AUTH_STATUSES:
        return _hinted(AuthError(text))
    if status == "INVALID_ARGUMENT" or code == 400:
        return _hinted(PermanentError(text))
    return _hinted(TransientError(text))


# ── recusas que levam a uma nova tentativa ajustada ──
def _rejects_thinking(err: HttpStatusError) -> bool:
    """400 que recusa o ``thinkingLevel`` (o anexo manda repetir uma vez sem ``thinkingConfig``).

    Só vale com algum marcador de raciocínio na mensagem ou nos ``details``. Nunca vale para a
    chave inválida (``API_KEY_INVALID``) nem para o contexto excedido: confundi-los gravaria
    na memória do provedor uma decisão errada.
    """
    if err.status != 400:
        return False
    _code, _status, message, reasons = _http_parts(err)
    if _KEY_INVALID_REASON in reasons or _is_context_full(message):
        return False
    text = f"{message} {_details_text(err)}".lower()
    return any(marker in text for marker in _THINKING_MARKERS)


def _rejects_file(err: HttpStatusError) -> bool:
    """400 que cita ``inlineData``, MIME, imagem, PDF ou arquivo na mensagem.

    Não vale para a chave inválida, o contexto excedido nem a recusa do ``thinkingLevel``.
    """
    if err.status != 400 or _rejects_thinking(err):
        return False
    _code, _status, message, reasons = _http_parts(err)
    if _KEY_INVALID_REASON in reasons or _is_context_full(message):
        return False
    low = (message or "").lower()
    return any(marker in low for marker in _FILE_MARKERS)


def _sent_file_kinds(contents: Any) -> set[str]:
    """Tipos de arquivo (``image``/``pdf``) enviados como ``inlineData`` no ``contents``."""
    kinds: set[str] = set()
    for content in contents if isinstance(contents, list) else []:
        parts = _dict(content).get("parts")
        for part in parts if isinstance(parts, list) else []:
            inline = _dict(_dict(part).get("inlineData"))
            kind = _file_kind(_text(inline.get("mimeType")))
            if kind is not None:
                kinds.add(kind)
    return kinds


# ──────────────────────────── stream ────────────────────────────
def _parse_usage(meta: Any) -> Usage:
    """Usage do ``usageMetadata``, sem contagem dupla do cache (campos ausentes valem 0).

    A saída soma ``candidatesTokenCount`` e ``thoughtsTokenCount`` (o raciocínio é cobrado
    como saída). O cache faz parte do ``promptTokenCount`` e nunca passa dele.
    """
    values = _dict(meta)
    prompt = _count(values.get("promptTokenCount"))
    cached = min(_count(values.get("cachedContentTokenCount")), prompt)
    output = _count(values.get("candidatesTokenCount")) + _count(values.get("thoughtsTokenCount"))
    return Usage(input_tokens=prompt - cached, output_tokens=output, cache_read_tokens=cached)


def _arguments(value: Any) -> Any:
    """Argumentos de um ``functionCall``: objeto vira cópia, ausente vira ``{}`` e outro valor
    vai como veio (o loop devolve o erro ao modelo)."""
    if isinstance(value, dict):
        return copy.deepcopy(value)
    if value is None:
        return {}
    return value


class _StreamState:
    """Estado de uma resposta em stream: as parts intactas, o fim, o bloqueio e o usage."""

    def __init__(self) -> None:
        self.parts: list[dict] = []
        self.finish_reason: Optional[str] = None
        self.block_reason: Optional[str] = None
        self.usage = Usage()
        self.seen_any = False

    def handle(self, payload: dict) -> list[ModelEvent]:
        """Aplica um pedaço do stream e devolve os ``TextDelta`` que ele produz agora.

        Cada parte (objeto) de ``candidates[0].content.parts`` é guardada como veio, uma por
        elemento e na ordem: nada é juntado, e a ``thoughtSignature`` fica na mesma parte
        (inclusive numa parte de texto vazia). O texto das partes ``thought: true`` (resumo
        de raciocínio) fica fora da resposta. Vale o último ``usageMetadata``.
        """
        self.seen_any = True
        events: list[ModelEvent] = []
        candidates = payload.get("candidates")
        candidate = _dict(candidates[0]) if isinstance(candidates, list) and candidates else {}
        parts = _dict(candidate.get("content")).get("parts")
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            self.parts.append(copy.deepcopy(part))
            text = part.get("text")
            if isinstance(text, str) and text and part.get("thought") is not True:
                events.append(TextDelta(text))
        reason = candidate.get("finishReason")
        if isinstance(reason, str) and reason:
            self.finish_reason = reason
        block = _dict(payload.get("promptFeedback")).get("blockReason")
        if isinstance(block, str) and block:
            self.block_reason = block
        meta = payload.get("usageMetadata")
        if isinstance(meta, dict):
            self.usage = _parse_usage(meta)
        return events

    def _tool_calls(self) -> list[ToolCall]:
        """Os ``ToolCall`` na ordem das parts com ``functionCall``.

        Sem ``functionCall.id``, o id é local (``_LOCAL_ID_PREFIX`` + a posição entre as
        chamadas da resposta) e a parte guardada não muda. Não está confirmado se todo modelo
        manda o ``id``; o id local nunca vai à API (o ``functionResponse`` sai sem ``id``).
        """
        calls: list[ToolCall] = []
        for part in self.parts:
            call = part.get("functionCall")
            if not isinstance(call, dict):
                continue
            call_id = call.get("id")
            if not isinstance(call_id, str) or not call_id:
                call_id = f"{_LOCAL_ID_PREFIX}{len(calls)}"
            calls.append(ToolCall(call_id, _text(call.get("name")), _arguments(call.get("args"))))
        return calls

    def finish(self) -> list[ModelEvent]:
        """Os ``ToolCall`` e o ``StreamEnd`` com o usage e as parts; ou a falha da resposta.

        Ordem: pedido bloqueado sem nenhuma parte (``RefusalError``); stream sem
        ``finishReason`` (``TransientError``); bloqueio do provedor, ``_BLOCK_REASONS``
        (``RefusalError``); resposta malformada, ``MALFORMED_RESPONSE`` (``TransientError``,
        repetida pelo loop); chamada de ferramenta inválida (``TransientError``, repetida pelo
        loop); motivos definitivos, ``MISSING_THOUGHT_SIGNATURE``/``TOO_MANY_TOOL_CALLS``
        (``PermanentError``). Só ``STOP`` é fim normal: vira ``TOOL_USE`` com chamadas, senão
        ``END``. ``MAX_TOKENS`` vira ``MAX_TOKENS`` (as chamadas completas saem mesmo assim e
        o loop as executa antes de continuar). ``OTHER``, ``FINISH_REASON_UNSPECIFIED`` e
        qualquer motivo desconhecido vão ao log e viram ``TransientError`` com o motivo.
        """
        if self.block_reason and not self.parts:
            raise RefusalError(f"o Gemini bloqueou o pedido (motivo: {self.block_reason}). "
                               "Reformule a tarefa ou use outro modelo.")
        reason = self.finish_reason
        if reason is None:
            raise TransientError(_STREAM_CUT)
        if reason in _BLOCK_REASONS:
            raise RefusalError(f"a resposta do Gemini foi bloqueada pelo provedor (motivo: "
                               f"{reason}). Reformule a tarefa ou use outro modelo.")
        if reason in _MALFORMED_REASONS:
            raise TransientError(f"o Gemini devolveu uma resposta malformada ({reason}); "
                                 "a chamada será repetida")
        if reason in _RETRY_REASONS:
            raise TransientError(f"o Gemini gerou uma chamada de ferramenta inválida ({reason}); "
                                 "a chamada será repetida")
        if reason in _PERMANENT_REASONS:
            raise PermanentError(f"a resposta do Gemini terminou com {reason}; repetir a chamada "
                                 "não resolve. Tente outro modelo ou reformule a tarefa.")
        calls = self._tool_calls()
        if reason == "STOP":
            stop = StopReason.TOOL_USE if calls else StopReason.END
        elif reason == "MAX_TOKENS":
            stop = StopReason.MAX_TOKENS
        else:
            logger.warning("motivo de fim inesperado da API do Gemini: %s; a chamada será "
                           "repetida", reason)
            raise TransientError(f"a resposta do Gemini terminou com um motivo inesperado "
                                 f"({reason}); a chamada será repetida")
        return [*calls, StreamEnd(stop, self.usage, list(self.parts))]


# ──────────────────────────── cliente ────────────────────────────
def _function_response(output: ToolOutput, text: str) -> dict:
    """``functionResponse`` de um resultado: mesmo id e nome; falha em ``{"error": ...}``.

    O id local (chamada que veio sem ``id``) não vai à API.
    """
    response: dict[str, Any] = {}
    call_id = output.call_id
    if isinstance(call_id, str) and call_id and not call_id.startswith(_LOCAL_ID_PREFIX):
        response["id"] = call_id
    response["name"] = output.name
    is_error = bool(getattr(output.result, "is_error", False))
    response["response"] = {"error": text} if is_error else {"result": text}
    return {"functionResponse": response}


def _function_declaration(spec: Any) -> dict:
    """``functionDeclaration`` de uma ferramenta: nome, descrição e o schema reduzido.

    Vão só ``type``, ``properties`` (com ``type`` e ``description`` de cada uma) e
    ``required``, como no anexo de referência, que proíbe inventar campos: nada de
    ``additionalProperties``, ``minimum`` e afins.
    """
    params = _dict(spec.parameters)
    properties: dict[str, dict] = {}
    for name, prop in _dict(params.get("properties")).items():
        prop = _dict(prop)
        properties[name] = {key: prop[key] for key in ("type", "description") if key in prop}
    parameters: dict[str, Any] = {"type": params.get("type", "object"), "properties": properties}
    if "required" in params:
        parameters["required"] = params["required"]
    return {"name": spec.name, "description": spec.description, "parameters": parameters}


class _ProviderMemory:
    """Decisões guardadas entre as execuções do mesmo provedor.

    ``no_thinking``: pares (modelo normalizado, nível) que recusaram o ``thinkingLevel``.
    """

    def __init__(self) -> None:
        self.no_thinking: set[tuple[str, str]] = set()


class GeminiClient(ModelClient):
    """``ModelClient`` da API do Gemini (``streamGenerateContent``).

    ``memory`` são as decisões do provedor (níveis de raciocínio recusados), que valem para os
    agentes seguintes. ``on_warning`` (opcional) recebe os avisos, cada um uma vez por
    cliente; o cliente é novo a cada execução, então o aviso sai uma vez por execução.
    ``max_output_tokens`` é o ``maxOutputTokens`` enviado (o limite do modelo, quando
    conhecido).
    """

    def __init__(self, transport: HttpTransport, memory: _ProviderMemory,
                 on_warning: Optional[WarningCallback] = None,
                 max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS) -> None:
        self.transport = transport
        self.memory = memory
        self.on_warning = on_warning
        self.max_output_tokens = max_output_tokens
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

    # ---- raciocínio ----
    def _thinking_for(self, model: str, effort: str) -> Optional[str]:
        """``thinkingLevel`` a enviar, ou ``None`` (sem ``thinkingConfig``).

        Um nível desconhecido não vai. Um nível que o modelo já recusou também não, com aviso
        uma vez por execução.
        """
        level = _thinking_level(effort)
        if level is None:
            return None
        model_id = _model_id(model)
        if (model_id, level) in self.memory.no_thinking:
            self._warn(("thinking", model_id, level), _thinking_message(model, level))
            return None
        return level

    # ---- histórico ----
    def _tool_results(self, message: ToolResultsMessage) -> dict:
        """Todos os resultados de uma rodada numa única mensagem ``user``.

        Primeiro um ``functionResponse`` por resultado, na ordem; depois, na mesma lista, a
        ``inlineData`` de cada imagem ou PDF (o PDF por ``inlineData`` não foi confirmado no
        anexo). Outro binário, ou um tipo que o modelo recusou nesta execução, vai só como
        texto com uma nota fixa, com aviso uma vez por tipo.
        """
        responses: list[dict] = []
        files: list[dict] = []
        for output in message.outputs:
            result = output.result
            text = result.text if isinstance(result.text, str) else ""
            data = getattr(result, "data", None)
            if data:
                media_type = getattr(result, "media_type", "") or ""
                kind = _file_kind(media_type)
                if kind is None or kind in self._refused_files:
                    if kind is None:
                        label = media_type or "sem tipo"
                        self._warn(("file", label), f"arquivo {label} não enviado ao modelo: o "
                                                    f"modelo não aceita este tipo de arquivo")
                    else:
                        self._warn(("file", kind), f"arquivo {_FILE_LABELS[kind]} não aceito "
                                                   f"pelo modelo; enviado como nota de texto")
                    text = (text + "\n\n" if text else "") + _UNSUPPORTED_FILE_NOTE
                else:
                    encoded = base64.b64encode(bytes(data)).decode("ascii")
                    files.append({"inlineData": {"mimeType": media_type, "data": encoded}})
            responses.append(_function_response(output, text))
        return {"role": "user", "parts": responses + files}

    def build_contents(self, history: Sequence[Message]) -> list:
        """Tradução do histórico para o ``contents`` (cada chamada reenvia tudo).

        * ``UserMessage``: ``{"role": "user", "parts": [{"text": ...}]}``;
        * ``AssistantMessage``: as parts do ``raw`` (a mesma lista, sem copiar nem alterar)
          com ``role: model``; sem ``raw``, o texto; uma resposta vazia é omitida;
        * ``ToolResultsMessage``: uma mensagem ``user`` com todos os resultados.

        O histórico do loop nunca é alterado.
        """
        contents: list = []
        for message in history:
            if isinstance(message, UserMessage):
                contents.append({"role": "user", "parts": [{"text": message.text}]})
            elif isinstance(message, AssistantMessage):
                if isinstance(message.raw, list) and message.raw:
                    contents.append({"role": "model", "parts": message.raw})
                elif message.text:
                    contents.append({"role": "model", "parts": [{"text": message.text}]})
            elif isinstance(message, ToolResultsMessage):
                contents.append(self._tool_results(message))
        return contents

    def build_body(self, *, instructions: str, history: Sequence[Message],
                   tools: Sequence[Any], model: str, effort: str,
                   allow_tools: bool) -> dict:
        """Corpo de ``streamGenerateContent``.

        ``systemInstruction`` só com instruções; ``tools`` só com ferramentas, igual para os
        dois valores de ``allow_tools``; com ``allow_tools=False`` e ferramentas, vai também
        ``toolConfig.functionCallingConfig.mode = NONE`` (sem ferramentas, nunca vai
        ``toolConfig``); ``generationConfig`` com ``maxOutputTokens`` e, com nível conhecido e
        aceito, ``thinkingConfig.thinkingLevel`` (nunca ``thinkingBudget``).
        """
        body: dict[str, Any] = {}
        if instructions:
            body["systemInstruction"] = {"parts": [{"text": instructions}]}
        body["contents"] = self.build_contents(history)
        declarations = [_function_declaration(spec) for spec in tools]
        if declarations:
            # A lista fica estável entre as chamadas; o bloqueio vai por
            # functionCallingConfig.mode = NONE, formato que a API aceita (pedido do PR).
            body["tools"] = [{"functionDeclarations": declarations}]
            if not allow_tools:
                body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
        generation: dict[str, Any] = {"maxOutputTokens": self.max_output_tokens}
        level = self._thinking_for(model, effort)
        if level:
            generation["thinkingConfig"] = {"thinkingLevel": level}
        body["generationConfig"] = generation
        return body

    # ---- novas tentativas ajustadas ----
    def _adjust(self, exc: HttpStatusError, body: dict, model: str, effort: str,
                adjusted: set[str]) -> bool:
        """Ajusta o pedido para uma recusa conhecida; ``True`` quando vale repetir.

        Cada tipo de ajuste (raciocínio, arquivo) acontece uma vez só por chamada. A recusa do
        ``thinkingLevel`` fica guardada no provedor e vale para as próximas execuções.
        """
        if exc.status != 400:
            return False
        thinking = _dict(_dict(body.get("generationConfig")).get("thinkingConfig"))
        if "thinking" not in adjusted and thinking and _rejects_thinking(exc):
            adjusted.add("thinking")
            level = _text(thinking.get("thinkingLevel")) or (_thinking_level(effort) or "")
            model_id = _model_id(model)
            self.memory.no_thinking.add((model_id, level))
            self._warn(("thinking", model_id, level), _thinking_message(model, level))
            return True
        if "file" not in adjusted:
            kinds = _sent_file_kinds(body.get("contents"))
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

        Emite ``TextDelta`` conforme o texto chega e, no fim, os ``ToolCall`` e o
        ``StreamEnd`` com o usage e as parts. O stream é lido até o fim, sem parar no
        ``finishReason``: a assinatura pode vir depois, numa parte de texto vazia. Um 400 de
        recusa conhecida (``thinkingLevel``, arquivo) leva a uma nova tentativa ajustada, uma
        vez por tipo, antes de qualquer evento. Todo ``ProviderError`` sai com ``add_usage``
        do que já foi gasto. O cancelamento passa sem captura e o transporte fecha a conexão.
        Não há tempo limite nem espera aqui.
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
                            self.transport.stream_sse(_stream_path(model), body)) as events:
                        async for sse in events:
                            payload = _json_object(sse.data)
                            if payload is None:
                                continue
                            if isinstance(payload.get("error"), dict):
                                clean = _json_object(self.transport.redact(sse.data)) or {}
                                raise classify_stream_error(clean)
                            for event in state.handle(payload):
                                emitted = True
                                yield event
                except HttpStatusError as exc:
                    # O status chega antes do primeiro evento: só repete sem nada emitido.
                    if emitted or not self._adjust(exc, body, model, effort, adjusted):
                        raise
                    continue
                break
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
async def fetch_models(transport: HttpTransport) -> list[dict]:
    """Todas as entradas ``models[]`` (objetos) de ``GET /v1beta/models``, na ordem da API.

    Segue o ``nextPageToken`` até ele faltar, repetir um token já visto ou passar de
    ``MAX_MODEL_PAGES``. Os erros HTTP sobem como ``HttpStatusError``.
    """
    entries: list[dict] = []
    seen: set[str] = set()
    token: Optional[str] = None
    for _page in range(MAX_MODEL_PAGES):
        params: dict[str, Any] = {"pageSize": MODELS_PAGE_SIZE}
        if token:
            params["pageToken"] = token
        page = _dict(await transport.get_json(MODELS_PATH, params=params))
        models = page.get("models")
        entries.extend(entry for entry in (models if isinstance(models, list) else [])
                       if isinstance(entry, dict))
        next_token = page.get("nextPageToken")
        if not isinstance(next_token, str) or not next_token or next_token in seen:
            break
        seen.add(next_token)
        token = next_token
    return entries


def filter_models(entries: Any) -> list[ModelInfo]:
    """Modelos que aceitam ``generateContent``, na ordem da API, com os limites.

    O nome sai sem o prefixo ``models/`` (``_stream_path`` aceita os dois formatos); nomes
    vazios ou repetidos são ignorados. ``context_window`` vem do ``inputTokenLimit`` e
    ``max_output_tokens`` do ``outputTokenLimit`` (inteiros > 0, senão ``None``). Não esconde
    nada pelo nome: quem esconde os modelos que não geram texto é ``list_models``.
    """
    models: list[ModelInfo] = []
    seen: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        entry = _dict(entry)
        methods = entry.get("supportedGenerationMethods")
        if not isinstance(methods, list) or "generateContent" not in methods:
            continue
        name = _model_id(_text(entry.get("name")))
        if not name or name in seen:
            continue
        seen.add(name)
        models.append(ModelInfo(name=name, context_window=_positive(entry.get("inputTokenLimit")),
                                max_output_tokens=_positive(entry.get("outputTokenLimit"))))
    return models


def _is_hidden_model(name: Any) -> bool:
    """O modelo não gera texto (voz, imagem, vídeo, embedding) e sai da lista?

    O nome (sem ``models/``, em minúsculas) é partido por hífen. É escondido quando algum
    pedaço está em ``HIDDEN_MODEL_PARTS`` ou quando alguma sequência de
    ``HIDDEN_MODEL_SEQUENCES`` aparece como pedaços consecutivos. Escondidos:
    ``gemini-2.5-flash-preview-tts``, ``gemini-2.5-flash-image``, ``gemini-embedding-001``,
    ``imagen-4.0-generate-001``, ``veo-3.0-generate-001``, ``nano-banana-pro-preview``. Não
    escondidos (as letras só aparecem dentro de outra palavra ou fora de ordem):
    ``gemini-imagery``, ``gemini-veox``, ``banana-nano``.
    """
    pieces = _model_id(name).lower().split("-")
    if any(piece in HIDDEN_MODEL_PARTS for piece in pieces):
        return True
    for sequence in HIDDEN_MODEL_SEQUENCES:
        wanted = list(sequence)
        size = len(wanted)
        if not size:
            continue
        for index in range(len(pieces) - size + 1):
            if pieces[index:index + size] == wanted:
                return True
    return False


class GeminiApiProvider(Provider):
    """Provedor da API do Gemini (``generateContent``), sobre o loop do harness.

    Contrato de ``run``: a chave vem de ``request.connection``; sem ela, ou com caractere
    inválido, ``AuthError`` sem nenhum pedido. A janela de contexto e o ``maxOutputTokens``
    vêm da lista de modelos quando ela os informa; senão, janela desconhecida e
    ``DEFAULT_MAX_OUTPUT_TOKENS``. Os níveis de raciocínio recusados ficam guardados no
    provedor e valem para os agentes seguintes. A correção de formato e as novas tentativas
    acontecem dentro do loop.
    """

    kind = "gemini_api"
    handles_format_correction = True
    handles_retries = True

    def __init__(self) -> None:
        self._memory = _ProviderMemory()

    async def test_connection(self, config: ConnectionConfig) -> ConnectionTestResult:
        """Uma página de ``GET /v1beta/models``: confere a chave sem gastar tokens."""
        api_key = config.api_key
        if not api_key:
            return ConnectionTestResult(False, _NO_KEY_TEST)
        _check_key(api_key)
        try:
            await _transport(api_key).get_json(MODELS_PATH, params={"pageSize": MODELS_PAGE_SIZE})
        except HttpStatusError as exc:
            raise classify_http_error(exc) from None
        return ConnectionTestResult(True)

    async def list_models(self, config: ConnectionConfig) -> list[ModelInfo]:
        """Modelos com ``generateContent``, de todas as páginas, com os limites.

        Esconde pelo nome os modelos que não geram texto (``_is_hidden_model``: voz, imagem,
        vídeo e embedding), mantendo a ordem e a deduplicação de ``filter_models``. O campo de
        modelo continua livre: um modelo escondido digitado à mão continua recebendo os
        limites em ``run``.
        """
        api_key = config.api_key
        if not api_key:
            raise AuthError(_NO_KEY_CONNECTION)
        _check_key(api_key)
        try:
            entries = await fetch_models(_transport(api_key))
        except HttpStatusError as exc:
            raise classify_http_error(exc) from None
        return [info for info in filter_models(entries) if not _is_hidden_model(info.name)]

    async def _model_info(self, api_key: str, model: str,
                          on_warning: Optional[WarningCallback] = None) -> Optional[ModelInfo]:
        """Limites do modelo, ou ``None`` (com aviso) quando a lista falha ou não o tem.

        O aviso vai ao log do servidor e a ``on_warning`` e leva só o tipo do erro, nunca a
        mensagem. Como roda uma vez por ``run``, sai uma vez por execução.
        """
        try:
            entries = await asyncio.wait_for(fetch_models(_transport(api_key)),
                                             transport_mod.SHORT_TIMEOUT_S)
        except (ProviderError, HttpStatusError, asyncio.TimeoutError, TimeoutError) as exc:
            message = (f"não foi possível ler os limites do modelo {model} "
                       f"({type(exc).__name__}); usando os padrões")
            logger.warning("%s", message)
            _notify(on_warning, message)
            return None
        wanted = _model_id(model)
        for info in filter_models(entries):
            if info.name == wanted:
                return info
        message = f"modelo {model} não encontrado na lista da conexão; usando os padrões"
        logger.warning("%s", message)
        _notify(on_warning, message)
        return None

    async def run(self, request: AgentRequest,
                  on_activity: Optional[ActivityCallback] = None) -> AgentResult:
        connection = request.connection
        api_key = connection.api_key if connection is not None else None
        if not api_key:
            raise AuthError(_NO_KEY)
        _check_key(api_key)
        info = await self._model_info(api_key, request.model, request.on_warning)
        max_output = (info.max_output_tokens if info and info.max_output_tokens
                      else DEFAULT_MAX_OUTPUT_TOKENS)
        client = GeminiClient(_transport(api_key), self._memory, on_warning=request.on_warning,
                              max_output_tokens=max_output)
        loop_provider = LoopProvider(client, self.kind,
                                     context_window=info.context_window if info else None)
        return await loop_provider.run(request, on_activity)
