"""Provedor ``ollama``: modelos locais pela API nativa do Ollama (``/api/...``), sem SDK, sobre
o transporte comum e o loop do harness.

* ``OllamaClient`` (``ModelClient``): traduz instruções, histórico e ferramentas para o corpo
  de ``POST /api/chat`` e as linhas NDJSON da resposta para ``TextDelta``/``ToolCall``/
  ``StreamEnd``. A mensagem ``assistant`` volta à API inteira, como veio (``content``,
  ``thinking`` e ``tool_calls``), pelo ``raw``. Cada resultado de ferramenta vira uma
  mensagem ``{"role": "tool", "tool_name", "content"}``, na ordem das chamadas: a API não tem
  id da chamada, e o id local (``_LOCAL_ID_PREFIX``) nunca vai a ela. Toda chamada leva
  ``options.num_ctx`` (o contexto efetivo), ``num_predict: -1`` e ``keep_alive``. ``think`` só
  vai com um nível que o modelo aceita (``thinking.values`` do ``/api/show``). Imagem só vai
  (em ``images``) para modelo com ``vision``; PDF e outros binários nunca vão: uma nota de
  texto avisa o modelo. ``done_reason`` ``length`` leva à continuação; ``{"error"}``, também
  no meio do stream, vira ``ProviderError``; o stream sem ``done: true`` vira
  ``TransientError``;
* fila: uma geração por vez por endereço (um ``asyncio.Lock`` do provedor por endereço e por
  event loop). A chamada que espera avisa uma vez por execução, e a primeira chamada da
  execução avisa que o modelo pode estar carregando;
* ``OllamaProvider`` (``Provider``): testa a conexão e lista os modelos com ``GET /api/tags``
  (nome e tamanho) e um ``POST /api/show`` por modelo (capabilities e contexto), em paralelo
  (``MAX_PARALLEL_SHOW``) e com orçamento de tempo (``MODELS_DETAILS_BUDGET_S``). Em ``run``,
  lê o ``/api/show`` do modelo, usa como contexto efetivo o menor entre o ``num_ctx`` da
  conexão e o contexto do modelo (que vira ``options.num_ctx`` e a janela do loop), recusa
  antes de chamar o modelo o prompt inicial que não cabe (``ContextFullError``) e roda sem
  ferramentas, com aviso, o modelo sem a capability ``tools``;
* Ollama desligado: a conexão recusada (``ConnectFailedError`` do transporte) vira
  ``OllamaNotRunningError``, com o endereço e o que fazer (``ollama serve`` ou corrigir o
  endereço da conexão);
* ``classify_http_error``/``classify_stream_error``: traduzem as falhas da API (corpo
  ``{"error": "..."}``) para os tipos de ``errors.py``, tolerando corpo que não é JSON. Toda
  mensagem termina com o que fazer: o modelo que não existe cita ``ollama pull <modelo>``, o
  limite temporário e a falha passageira usam as dicas comuns (``HINT_RATE_LIMIT`` e
  ``HINT_TRANSIENT``) e os demais erros definitivos pedem para conferir o modelo
  (``_HINT_MODEL``);
* avisos (carga do modelo, espera na fila, nível de ``think`` não aceito, modelo sem
  ferramentas, detalhes do modelo não lidos e arquivo não enviado) vão ao log do servidor e,
  por ``request.on_warning``, ao log da etapa, uma vez por execução.

Não há chave: o transporte não leva cabeçalho de autenticação nem segredos.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import json
import logging
import math
import weakref
from typing import Any, AsyncIterator, Callable, Optional, Sequence

from app.pipeline.llm import loop as loop_mod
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
    ContextFullError,
    PermanentError,
    ProviderError,
    RateLimitError,
    TransientError,
    default_hint,
    with_hint,
)
from app.pipeline.llm.loop import LoopProvider
from app.pipeline.llm.transport import ConnectFailedError, HttpStatusError, HttpTransport

# ── Constantes do módulo (os testes trocam com monkeypatch) ──
# Endereço padrão do Ollama (sem chave).
DEFAULT_BASE_URL = "http://localhost:11434"
# Tamanho padrão do contexto da conexão, em tokens.
DEFAULT_NUM_CTX = 32768
# Tempo que o Ollama mantém o modelo carregado depois da chamada.
KEEP_ALIVE = "10m"
# Caminhos da API nativa.
CHAT_PATH = "/api/chat"
TAGS_PATH = "/api/tags"
SHOW_PATH = "/api/show"
# Orçamento (s) para ler os detalhes (``/api/show``) de todos os modelos da lista. Cabe no
# tempo do teste e da lista de modelos das conexões (20 s).
MODELS_DETAILS_BUDGET_S = 12.0
# ``/api/show`` simultâneos, no máximo, na lista de modelos.
MAX_PARALLEL_SHOW = 4
# Esforço da tarefa -> nível de ``think``. O Ollama não tem acima de ``high``.
EFFORT_TO_THINK = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high",
                   "max": "high"}

logger = logging.getLogger("esteira")

# Prefixo do id local das chamadas de ferramenta (a API não tem id); nunca vai à API.
_LOCAL_ID_PREFIX = "esteira-ollama-call-"
_MESSAGE_MAX = 300
# Marcadores (minúsculos) de um erro no meio do stream que repetir não resolve.
_PERMANENT_STREAM_MARKERS = ("not found", "does not support", "invalid")
_UNSUPPORTED_FILE_NOTE = "[arquivo não enviado: este modelo não consegue ler este tipo de arquivo]"
_FILE_WARNINGS = {
    "image": ("imagem não enviada ao modelo: ele não tem a capacidade vision no Ollama; "
              "enviada uma nota de texto"),
    "pdf": "PDF não enviado ao modelo: o Ollama não aceita PDF; enviada uma nota de texto",
}
_STREAM_CUT = "o stream do Ollama terminou antes do fim da resposta; a esteira tenta de novo sozinha"
_STREAM_FAILED = "o Ollama falhou no meio da resposta"
# O que fazer num erro definitivo do Ollama que não é "modelo não encontrado".
_HINT_MODEL = ("Confira o modelo escolhido (ele precisa estar instalado e aceitar ferramentas) "
               "ou escolha outro.")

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
    """Inteiro >= 0 de um contador de tokens; ausente, inválido ou negativo vale 0."""
    number = _int(value)
    return number if number is not None and number > 0 else 0


def _positive(value: Any) -> Optional[int]:
    """Inteiro > 0, ou ``None`` se ausente ou inválido."""
    number = _int(value)
    return number if number is not None and number > 0 else None


def _short(text: Any) -> str:
    """Texto numa linha só, cortado em cerca de ``_MESSAGE_MAX`` caracteres."""
    flat = " ".join(str(text or "").split())
    if len(flat) > _MESSAGE_MAX:
        return flat[:_MESSAGE_MAX] + "…"
    return flat


def _detail(message: str) -> str:
    """``: mensagem`` curta para o fim de um texto de erro, ou vazio sem mensagem."""
    short = _short(message)
    return f": {short}" if short else ""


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


def _warn_step(callback: Optional[WarningCallback], message: str) -> None:
    """Aviso no log do servidor e no log da etapa."""
    logger.warning("%s", message)
    _notify(callback, message)


def normalize_base_url(url: Any) -> str:
    """Endereço sem espaços nas pontas e sem barras finais; vazio vira ``DEFAULT_BASE_URL``."""
    text = str(url or "").strip().rstrip("/")
    return text or DEFAULT_BASE_URL


def _transport(base_url: Any) -> HttpTransport:
    """Transporte do Ollama: endereço normalizado, sem cabeçalho de autenticação nem segredos."""
    return HttpTransport(normalize_base_url(base_url))


def not_running_message(url: str) -> str:
    """Mensagem do Ollama desligado (conexão recusada) no endereço ``url``, com o que fazer."""
    return (f"O Ollama não está rodando em {url}. Inicie o Ollama (ollama serve ou o aplicativo) "
            "e teste de novo; se ele roda em outro endereço, corrija o endereço da conexão.")


def _pull_hint(model: str, *, from_list: bool) -> str:
    """O que fazer quando o modelo não está no Ollama: baixar com ``ollama pull`` ou trocar."""
    other = "outro modelo da lista" if from_list else "outro modelo"
    return f"Baixe com ollama pull {model} ou escolha {other}."


class OllamaNotRunningError(TransientError):
    """O Ollama não respondeu no endereço: a conexão foi recusada (servidor desligado).

    Continua repetível (``TransientError``); a mensagem traz o endereço e pede para iniciar o
    Ollama ou corrigir o endereço da conexão.
    """

    def __init__(self, url: str) -> None:
        super().__init__(not_running_message(url))
        self.url = url


def _error_message(value: Any) -> str:
    """Texto do campo ``error`` do Ollama: texto direto, ``message`` de um objeto ou JSON."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    if isinstance(value, dict):
        message = value.get("message")
        if isinstance(message, str) and message:
            return message
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


# ──────────────────────────── classificação de erros ────────────────────────────
def _with_action(error: ProviderError) -> ProviderError:
    """O erro com a dica de ação no fim.

    Erro definitivo comum: ``_HINT_MODEL`` (conferir o modelo); limite temporário e falha
    passageira: a dica comum da classe (``default_hint``).
    """
    if type(error) is PermanentError:
        return error.add_hint(_HINT_MODEL)
    return error.add_hint(default_hint(error))


def _http_error_text(err: HttpStatusError) -> str:
    """``error`` do corpo ``{"error": ...}``; um corpo que não é JSON vira o próprio texto."""
    body = err.body or ""
    try:
        payload = json.loads(body) if body else None
    except (ValueError, RecursionError):
        payload = None
    if isinstance(payload, dict) and payload.get("error") is not None:
        message = _error_message(payload.get("error"))
        if message:
            return message
    return body


def classify_http_error(err: HttpStatusError, model: str = "", url: str = "") -> ProviderError:
    """Traduz uma resposta HTTP de erro do Ollama para o tipo de ``errors.py``.

    * 404 com modelo: ``PermanentError`` (o modelo não foi encontrado no endereço), que pede
      para baixá-lo com ``ollama pull <modelo>`` ou escolher outro da lista;
    * 429: ``RateLimitError`` com a espera do ``retry-after`` (ou ``None``) e
      ``HINT_RATE_LIMIT``;
    * 5xx: ``TransientError`` com ``HINT_TRANSIENT``;
    * os demais (400, "does not support tools" etc.): ``PermanentError`` com ``_HINT_MODEL``.

    A mensagem do corpo é lida com tolerância e cortada (``_short``).
    """
    status = err.status
    detail = _detail(_http_error_text(err))
    if status == 404 and model:
        return PermanentError(with_hint(
            f"o modelo {model} não foi encontrado no Ollama em {url}{detail}",
            _pull_hint(model, from_list=True)))
    text = f"o Ollama em {url} respondeu HTTP {status}{detail}"
    error: ProviderError
    if status == 429:
        error = RateLimitError(text, retry_after=_retry_after(err.headers))
    elif 500 <= status <= 599:
        error = TransientError(text)
    else:
        error = PermanentError(text)
    return _with_action(error)


def classify_stream_error(error: Any) -> ProviderError:
    """Traduz um ``{"error": ...}`` recebido no meio do stream.

    Os marcadores de erro definitivo (``not found``, ``does not support``, ``invalid``) viram
    ``PermanentError`` com ``_HINT_MODEL``; o resto vira ``TransientError`` com
    ``HINT_TRANSIENT`` (repetido pelo loop).
    """
    message = _error_message(error)
    text = _STREAM_FAILED + _detail(message)
    low = message.lower()
    if any(marker in low for marker in _PERMANENT_STREAM_MARKERS):
        return _with_action(PermanentError(text))
    return _with_action(TransientError(text))


# ──────────────────────────── stream ────────────────────────────
def _arguments(value: Any) -> Any:
    """Argumentos de uma chamada: objeto vira cópia, ausente vira ``{}`` e outro valor vai como
    veio (o loop devolve o erro ao modelo)."""
    if isinstance(value, dict):
        return copy.deepcopy(value)
    if value is None:
        return {}
    return value


class _StreamState:
    """Estado de uma resposta em stream: texto, raciocínio, chamadas, fim e contadores."""

    def __init__(self) -> None:
        self.text_parts: list[str] = []
        self.thinking_parts: list[str] = []
        self.tool_calls: list[dict] = []
        self.done = False
        self.done_reason: Optional[str] = None
        self.prompt_eval_count = 0
        self.eval_count = 0

    @property
    def usage(self) -> Usage:
        return Usage(input_tokens=self.prompt_eval_count, output_tokens=self.eval_count)

    def handle(self, payload: dict) -> list[ModelEvent]:
        """Aplica uma linha do stream e devolve os ``TextDelta`` que ela produz agora.

        Junta os pedaços de ``message.content`` (cada um vira ``TextDelta``) e de
        ``message.thinking`` (não emitido) e guarda as entradas de ``message.tool_calls``
        (cópia profunda, na ordem). A linha ``done: true`` traz o motivo e os contadores.
        """
        events: list[ModelEvent] = []
        message = _dict(payload.get("message"))
        content = message.get("content")
        if isinstance(content, str) and content:
            self.text_parts.append(content)
            events.append(TextDelta(content))
        thinking = message.get("thinking")
        if isinstance(thinking, str) and thinking:
            self.thinking_parts.append(thinking)
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else []:
            if isinstance(call, dict):
                self.tool_calls.append(copy.deepcopy(call))
        if payload.get("done") is True:
            self.done = True
            reason = payload.get("done_reason")
            if isinstance(reason, str) and reason:
                self.done_reason = reason
        if "prompt_eval_count" in payload:
            self.prompt_eval_count = _count(payload.get("prompt_eval_count"))
        if "eval_count" in payload:
            self.eval_count = _count(payload.get("eval_count"))
        return events

    def _calls(self) -> list[ToolCall]:
        """Os ``ToolCall`` na ordem, com o id local (``_LOCAL_ID_PREFIX`` + posição)."""
        calls: list[ToolCall] = []
        for index, call in enumerate(self.tool_calls):
            function = _dict(call.get("function"))
            calls.append(ToolCall(f"{_LOCAL_ID_PREFIX}{index}", _text(function.get("name")),
                                  _arguments(function.get("arguments"))))
        return calls

    def finish(self) -> list[ModelEvent]:
        """Os ``ToolCall`` e o ``StreamEnd``; ``TransientError`` sem ``done: true``.

        ``done_reason`` ``length`` vira ``MAX_TOKENS``; qualquer outro valor vira ``TOOL_USE``
        (com chamadas) ou ``END``. O ``raw`` é a mensagem ``assistant`` inteira, com
        ``thinking`` e ``tool_calls`` (a lista recebida) quando vieram.
        """
        if not self.done:
            raise TransientError(_STREAM_CUT)
        calls = self._calls()
        if self.done_reason == "length":
            stop = StopReason.MAX_TOKENS
        else:
            stop = StopReason.TOOL_USE if calls else StopReason.END
        raw: dict[str, Any] = {"role": "assistant", "content": "".join(self.text_parts)}
        if self.thinking_parts:
            raw["thinking"] = "".join(self.thinking_parts)
        if self.tool_calls:
            raw["tool_calls"] = self.tool_calls
        return [*calls, StreamEnd(stop, self.usage, raw)]


# ──────────────────────────── cliente ────────────────────────────
def _file_kind(media_type: str) -> Optional[str]:
    """``image`` ou ``pdf`` para os binários conhecidos; senão ``None``."""
    if media_type.startswith("image/"):
        return "image"
    if media_type == "application/pdf":
        return "pdf"
    return None


def _tool_definition(spec: Any) -> dict:
    """Ferramenta no formato do Ollama: ``{"type": "function", "function": {...}}``."""
    return {"type": "function",
            "function": {"name": spec.name, "description": spec.description,
                         "parameters": spec.parameters}}


class OllamaClient(ModelClient):
    """``ModelClient`` da API nativa do Ollama (``POST /api/chat``, NDJSON).

    ``num_ctx`` é o contexto efetivo enviado em ``options.num_ctx``; ``supports_vision`` diz
    se as imagens vão em ``images``; ``think_levels`` são os níveis de ``think`` aceitos pelo
    modelo; ``lock`` é a fila do endereço (uma geração por vez); ``on_warning`` recebe os
    avisos, cada um uma vez por cliente (o cliente é novo a cada execução).
    """

    def __init__(self, transport: HttpTransport, *, num_ctx: int,
                 supports_vision: bool = False, think_levels: Sequence[str] = (),
                 lock: Optional[asyncio.Lock] = None,
                 on_warning: Optional[WarningCallback] = None) -> None:
        self.transport = transport
        self.num_ctx = num_ctx
        self.supports_vision = bool(supports_vision)
        self.think_levels = tuple(think_levels or ())
        self.lock = lock if lock is not None else asyncio.Lock()
        self.on_warning = on_warning
        self._warned: set = set()

    @property
    def url(self) -> str:
        return self.transport.base_url

    # ---- avisos ----
    def _warn(self, key: Any, message: str) -> None:
        """Aviso no log do servidor e no callback da etapa, uma vez por ``key``."""
        if key in self._warned:
            return
        self._warned.add(key)
        _warn_step(self.on_warning, message)

    # ---- raciocínio ----
    def _think(self, effort: Any, model: str) -> Optional[str]:
        """Nível de ``think`` a enviar, ou ``None``.

        Sem ``think_levels`` (o modelo não informa níveis), nunca vai, sem aviso. Com níveis,
        só vai o nível mapeado de ``EFFORT_TO_THINK`` que esteja entre eles; fora deles, não
        vai e avisa uma vez.
        """
        level = effort.strip().lower() if isinstance(effort, str) else ""
        mapped = EFFORT_TO_THINK.get(level)
        if mapped is None or not self.think_levels:
            return None
        if mapped in self.think_levels:
            return mapped
        self._warn(("think", mapped), f"nível de raciocínio {mapped} não aceito pelo modelo "
                                       f"{model} no Ollama; enviando sem think")
        return None

    # ---- histórico ----
    def _tool_message(self, output: ToolOutput) -> dict:
        """Mensagem ``tool`` de um resultado: ``tool_name`` e o texto, sem id.

        Imagem com ``supports_vision`` vai em ``images`` (base64) na mesma mensagem. Imagem
        sem visão, PDF (sempre) e outro binário ganham a nota fixa no texto, com aviso uma vez
        por tipo.
        """
        result = output.result
        text = getattr(result, "text", "")
        text = text if isinstance(text, str) else ""
        message: dict[str, Any] = {"role": "tool", "tool_name": output.name, "content": text}
        data = getattr(result, "data", None)
        if not data:
            return message
        media_type = getattr(result, "media_type", "") or ""
        if not isinstance(media_type, str):
            media_type = ""
        kind = _file_kind(media_type)
        if kind == "image" and self.supports_vision:
            message["images"] = [base64.b64encode(bytes(data)).decode("ascii")]
            return message
        if kind is None:
            label = media_type or "sem tipo"
            self._warn(("file", label), f"arquivo {label} não enviado ao modelo: o Ollama não "
                                        f"aceita este tipo de arquivo; enviada uma nota de texto")
        else:
            self._warn(("file", kind), _FILE_WARNINGS[kind])
        message["content"] = (text + "\n\n" if text else "") + _UNSUPPORTED_FILE_NOTE
        return message

    def build_messages(self, instructions: str, history: Sequence[Message]) -> list:
        """Tradução do histórico para ``messages`` (cada chamada reenvia tudo).

        * instruções: ``{"role": "system"}`` (só quando há);
        * ``UserMessage``: ``{"role": "user", "content"}``;
        * ``AssistantMessage``: o ``raw`` (dict) como está, sem copiar nem alterar; sem
          ``raw``, o texto; uma resposta vazia é omitida;
        * ``ToolResultsMessage``: uma mensagem ``tool`` por resultado, na ordem.
        """
        messages: list = []
        if instructions:
            messages.append({"role": "system", "content": instructions})
        for message in history:
            if isinstance(message, UserMessage):
                messages.append({"role": "user", "content": message.text})
            elif isinstance(message, AssistantMessage):
                if isinstance(message.raw, dict) and message.raw:
                    messages.append(message.raw)
                elif message.text:
                    messages.append({"role": "assistant", "content": message.text})
            elif isinstance(message, ToolResultsMessage):
                messages.extend(self._tool_message(output) for output in message.outputs)
        return messages

    def build_body(self, *, instructions: str, history: Sequence[Message],
                   tools: Sequence[Any], model: str, effort: str,
                   allow_tools: bool) -> dict:
        """Corpo de ``POST /api/chat``.

        Sempre: ``model``, ``messages``, ``stream: true``, ``options`` com ``num_ctx`` e
        ``num_predict: -1`` e ``keep_alive``. ``tools`` só com ferramentas e ``think`` só com
        nível aceito.
        """
        body: dict[str, Any] = {
            "model": model,
            "messages": self.build_messages(instructions, history),
            "stream": True,
            "options": {"num_ctx": self.num_ctx, "num_predict": -1},
            "keep_alive": KEEP_ALIVE,
        }
        definitions = [_tool_definition(spec) for spec in tools]
        if definitions:
            # allow_tools=False não muda o corpo: a API nativa não tem campo equivalente ao
            # tool_choice. A lista fica estável e, se o modelo ainda pedir uma ferramenta, o
            # loop decide o erro.
            body["tools"] = definitions
        level = self._think(effort, model)
        if level:
            body["think"] = level
        return body

    # ---- stream ----
    async def stream(self, *, instructions: str, history: Sequence[Message],
                     tools: Sequence[Any], model: str, effort: str,
                     allow_tools: bool) -> AsyncIterator[ModelEvent]:
        """Uma chamada à API em stream, traduzida para eventos neutros.

        Espera a vez na fila do endereço (avisando uma vez por execução quando outra geração
        está rodando) e avisa, na primeira chamada da execução, que o modelo pode estar
        carregando. Emite ``TextDelta`` conforme o texto chega e, no fim, os ``ToolCall`` e o
        ``StreamEnd``. Todo ``ProviderError`` sai com ``add_usage`` do que já foi gasto. O
        cancelamento passa sem captura: o ``aclosing`` e o ``async with`` fecham o stream e
        liberam a fila. Não há tempo limite nem espera aqui.
        """
        url = self.url
        state = _StreamState()
        try:
            body = self.build_body(instructions=instructions, history=history, tools=tools,
                                   model=model, effort=effort, allow_tools=allow_tools)
            if self.lock.locked():
                self._warn("queue", f"outra geração está rodando no Ollama em {url}; esta "
                                    "chamada aguarda a vez")
            self._warn("load", f"Carregando o modelo {model} no Ollama; a primeira resposta "
                               "pode demorar.")
            async with self.lock:
                async with contextlib.aclosing(
                        self.transport.stream_ndjson(CHAT_PATH, body)) as values:
                    async for value in values:
                        if not isinstance(value, dict):
                            continue
                        if value.get("error") is not None:
                            raise classify_stream_error(value.get("error"))
                        for event in state.handle(value):
                            yield event
            for event in state.finish():
                yield event
        except HttpStatusError as exc:
            usage = state.usage
            raise classify_http_error(exc, model, url).add_usage(
                usage.input_total, usage.output_tokens) from None
        except ConnectFailedError:
            usage = state.usage
            raise OllamaNotRunningError(url).add_usage(usage.input_total,
                                                       usage.output_tokens) from None
        except ProviderError as exc:
            usage = state.usage
            exc.add_usage(usage.input_total, usage.output_tokens)
            raise


# ──────────────────────────── provedor ────────────────────────────
async def fetch_show(transport: HttpTransport, model: str) -> Any:
    """``POST /api/show`` do modelo (consulta curta). Os erros sobem como vêm do transporte."""
    return await transport.post_json(SHOW_PATH, {"model": model})


def _context_length(model_info: dict) -> Optional[int]:
    """Contexto máximo do modelo em ``model_info``.

    Primeiro ``<general.architecture>.context_length``; sem ele (ou inválido), a primeira
    chave terminada em ``.context_length`` com valor válido. Só vale inteiro > 0.
    """
    architecture = model_info.get("general.architecture")
    if isinstance(architecture, str) and architecture:
        context = _positive(model_info.get(f"{architecture}.context_length"))
        if context is not None:
            return context
    for key, value in model_info.items():
        if isinstance(key, str) and key.endswith(".context_length"):
            context = _positive(value)
            if context is not None:
                return context
    return None


def parse_show(payload: Any) -> tuple[Optional[set], Optional[int], tuple]:
    """(capabilities, context_length, think_levels) do ``/api/show``.

    ``capabilities`` é ``None`` quando o campo não veio como lista (só os textos contam);
    ``context_length`` vem de ``model_info`` (``_context_length``); ``think_levels`` vem de
    ``thinking.values`` (só os textos).
    """
    data = _dict(payload)
    raw_caps = data.get("capabilities")
    capabilities = ({item for item in raw_caps if isinstance(item, str)}
                    if isinstance(raw_caps, list) else None)
    context = _context_length(_dict(data.get("model_info")))
    values = _dict(data.get("thinking")).get("values")
    levels = (tuple(item for item in values if isinstance(item, str))
              if isinstance(values, list) else ())
    return capabilities, context, levels


def _tag_entries(payload: Any) -> list[tuple[str, Optional[int]]]:
    """(nome, tamanho) de cada modelo de ``/api/tags``, na ordem, sem nomes vazios ou
    repetidos. O tamanho só vale inteiro >= 0."""
    models = _dict(payload).get("models")
    entries: list[tuple[str, Optional[int]]] = []
    seen: set[str] = set()
    for entry in models if isinstance(models, list) else []:
        entry = _dict(entry)
        name = _text(entry.get("name")).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        size = _int(entry.get("size"))
        entries.append((name, size if size is not None and size >= 0 else None))
    return entries


class OllamaProvider(Provider):
    """Provedor da API nativa do Ollama, sobre o loop do harness.

    Contrato de ``run``: o endereço e o ``num_ctx`` vêm de ``request.connection`` (com os
    padrões ``DEFAULT_BASE_URL`` e ``DEFAULT_NUM_CTX``). O contexto efetivo é o menor entre o
    da conexão e o do modelo, e vira ``options.num_ctx`` e a janela do loop. Um prompt inicial
    que não cabe vira ``ContextFullError`` antes de qualquer ``POST /api/chat``. A fila (uma
    geração por vez por endereço) é deste provedor, separada por event loop.
    """

    kind = "ollama"
    handles_format_correction = True
    handles_retries = True

    def __init__(self) -> None:
        # Um Lock por endereço em cada event loop: um Lock preso a um loop encerrado (ex.: entre
        # os asyncio.run dos testes) nunca é reaproveitado.
        self._locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        # Loops que não aceitam weakref ficam aqui.
        self._strong_locks: dict = {}

    def _lock_for(self, url: Any) -> asyncio.Lock:
        """Lock do endereço normalizado no event loop em execução."""
        loop = asyncio.get_running_loop()
        try:
            locks = self._locks.setdefault(loop, {})
        except TypeError:
            locks = self._strong_locks.setdefault(loop, {})
        key = normalize_base_url(url)
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock

    async def test_connection(self, config: ConnectionConfig) -> ConnectionTestResult:
        """``GET /api/tags`` (tempo curto): diz se o Ollama responde e quantos modelos tem."""
        url = normalize_base_url(config.base_url)
        try:
            payload = await _transport(url).get_json(TAGS_PATH)
        except ConnectFailedError:
            return ConnectionTestResult(False, not_running_message(url))
        except HttpStatusError as exc:
            raise classify_http_error(exc, "", url) from None
        count = len(_tag_entries(payload))
        noun = "modelo instalado" if count == 1 else "modelos instalados"
        return ConnectionTestResult(True, f"Funcionando. {count} {noun}.")

    async def list_models(self, config: ConnectionConfig) -> list[ModelInfo]:
        """Modelos instalados, na ordem de ``/api/tags``, com o tamanho e os detalhes.

        Os detalhes (contexto e ferramentas) vêm de um ``/api/show`` por modelo, em paralelo
        e dentro de ``MODELS_DETAILS_BUDGET_S``. Um modelo cujo show falhou ou não terminou
        fica na lista sem detalhes.
        """
        url = normalize_base_url(config.base_url)
        transport = _transport(url)
        try:
            payload = await transport.get_json(TAGS_PATH)
        except ConnectFailedError:
            raise OllamaNotRunningError(url) from None
        except HttpStatusError as exc:
            raise classify_http_error(exc, "", url) from None
        entries = _tag_entries(payload)
        details = await self._details(transport, [name for name, _size in entries])
        models: list[ModelInfo] = []
        for name, size in entries:
            capabilities, context, _levels = details.get(name, (None, None, ()))
            supports_tools = ("tools" in capabilities) if capabilities is not None else None
            models.append(ModelInfo(name=name, context_window=context, size_bytes=size,
                                    supports_tools=supports_tools))
        return models

    async def _details(self, transport: HttpTransport, names: list[str]) -> dict:
        """``parse_show`` de cada modelo que respondeu dentro do orçamento de tempo.

        No máximo ``MAX_PARALLEL_SHOW`` ao mesmo tempo. Os pendentes no fim do orçamento são
        cancelados; as falhas ficam de fora (o modelo sai sem detalhes).
        """
        if not names:
            return {}
        semaphore = asyncio.Semaphore(MAX_PARALLEL_SHOW)

        async def one(name: str) -> tuple[str, tuple]:
            async with semaphore:
                return name, parse_show(await fetch_show(transport, name))

        tasks = [asyncio.create_task(one(name)) for name in names]
        try:
            done, pending = await asyncio.wait(tasks, timeout=MODELS_DETAILS_BUDGET_S)
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        results: dict = {}
        for task in done:
            if task.cancelled() or task.exception() is not None:
                continue
            name, parsed = task.result()
            results[name] = parsed
        return results

    async def _model_details(self, transport: HttpTransport, model: str, url: str,
                             on_warning: Optional[WarningCallback]) -> tuple:
        """``parse_show`` do modelo da tarefa.

        Ollama desligado vira ``OllamaNotRunningError``; modelo não instalado (404) vira
        ``PermanentError`` que pede ``ollama pull <modelo>``; outra falha vira aviso e
        ``(None, None, ())`` (sem detalhes).
        """
        try:
            payload = await fetch_show(transport, model)
        except ConnectFailedError:
            raise OllamaNotRunningError(url) from None
        except HttpStatusError as exc:
            if exc.status == 404:
                raise PermanentError(with_hint(
                    f"o modelo {model} não está instalado no Ollama em {url}",
                    _pull_hint(model, from_list=False))) from None
            self._details_warning(model, exc, on_warning)
            return None, None, ()
        except ProviderError as exc:
            self._details_warning(model, exc, on_warning)
            return None, None, ()
        return parse_show(payload)

    @staticmethod
    def _details_warning(model: str, exc: BaseException,
                         on_warning: Optional[WarningCallback]) -> None:
        _warn_step(on_warning, f"não foi possível ler os detalhes do modelo {model} no Ollama "
                               f"({type(exc).__name__}); usando o contexto da conexão")

    @staticmethod
    def _check_prompt(request: AgentRequest, context: int) -> None:
        """``ContextFullError`` quando o prompt inicial, com a reserva da resposta, não cabe.

        Usa a mesma estimativa do loop (lida do módulo na hora da chamada).
        """
        chars = len(request.system_prompt or "") + len(request.user_message or "")
        estimated = (loop_mod._estimated_tokens(chars)
                     + min(loop_mod.RESPONSE_RESERVE_TOKENS, context // 4))
        if estimated > context:
            raise ContextFullError(
                f"o prompt inicial precisa de cerca de {estimated} tokens, mas o contexto "
                f"disponível é de {context} tokens. Aumente o tamanho do contexto da conexão "
                "ou use um modelo com contexto maior.")

    async def run(self, request: AgentRequest,
                  on_activity: Optional[ActivityCallback] = None) -> AgentResult:
        connection = request.connection
        url = normalize_base_url(connection.base_url if connection is not None else "")
        num_ctx = _positive(connection.num_ctx if connection is not None else None)
        num_ctx = num_ctx or DEFAULT_NUM_CTX
        transport = _transport(url)
        capabilities, context_length, think_levels = await self._model_details(
            transport, request.model, url, request.on_warning)
        effective = min(num_ctx, context_length) if context_length else num_ctx
        self._check_prompt(request, effective)
        tools: Optional[tuple] = None
        if capabilities is not None and "tools" not in capabilities:
            tools = ()
            _warn_step(request.on_warning,
                       f"o modelo {request.model} não usa ferramentas: ele não consegue ler o "
                       "repositório e vai responder só com o prompt da etapa")
        client = OllamaClient(
            _transport(url), num_ctx=effective,
            supports_vision=capabilities is not None and "vision" in capabilities,
            think_levels=think_levels, lock=self._lock_for(url),
            on_warning=request.on_warning)
        loop_provider = LoopProvider(client, self.kind, context_window=effective, tools=tools)
        return await loop_provider.run(request, on_activity)
