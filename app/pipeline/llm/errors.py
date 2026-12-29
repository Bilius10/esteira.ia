"""Erros tipados dos provedores de LLM e o vocabulário comum das dicas de ação.

Cada provedor traduz as falhas que conhece para uma destas classes, e o retry
(``app/pipeline/retry.py``) decide pelo tipo do erro, não pelo texto. Todas herdam de
``RuntimeError``: quem já trata ``RuntimeError`` continua funcionando.

O atributo de classe ``retryable`` diz se vale a pena tentar de novo. As mensagens nunca
incluem variáveis de ambiente nem chaves.

Uma chamada pode falhar depois de já ter gastado tokens. ``ProviderError.add_usage`` soma
esses tokens no próprio erro (``input_tokens`` e ``output_tokens``) e devolve o erro, para
quem lança poder escrever ``raise erro.add_usage(entrada, saida)``. Assim ``call_agent``
conta também o que foi gasto numa chamada que falhou no meio, sem mudar o ``__init__`` de
nenhuma classe.

A entrada (``input_tokens``) é sempre a total. Os tokens lidos do cache
(``cache_read_tokens``) e os gravados no cache (``cache_write_tokens``) são partes dela,
informadas por ``add_usage(..., cache_read=, cache_write=)`` ou por ``add_usage_of`` (que
recebe um ``Usage``). Provedor que só informa o total põe tudo em entrada normal.
``usage_detail`` devolve as quatro partes (normal, gravação no cache, leitura do cache e
saída), sempre coerentes: o cache nunca passa da entrada total.

Toda mensagem que chega ao usuário diz o que fazer. As dicas comuns (``HINT_*``) são as
mesmas em todos os provedores: ``with_hint`` junta um texto e uma dica,
``ProviderError.add_hint`` põe a dica no fim de um erro (no mesmo estilo de ``add_usage``) e
``default_hint`` escolhe a dica pela classe do erro. Os erros que já trazem a própria ação
(contexto cheio, recusa, formato não entregue, agente preso e resposta incompleta) não ganham
dica genérica. Nenhuma dica cita o valor de uma chave nem uma variável de ambiente.
"""
from __future__ import annotations

from typing import Any, Optional

# ── Dicas de ação comuns (o que o usuário deve fazer), iguais em todos os provedores ──
HINT_API_KEY = "Edite a conexão, cole a chave de novo e teste a conexão."
HINT_NO_CREDIT = ("Adicione saldo ou aumente o limite de gasto na conta do provedor, ou crie a "
                  "tarefa com outra conexão.")
HINT_RATE_LIMIT = ("A esteira tenta de novo sozinha; se o limite continuar, espere ele voltar ou "
                   "crie a tarefa com outra conexão.")
HINT_TRANSIENT = ("A esteira tenta de novo sozinha; se continuar, confira a rede e o status do "
                  "provedor e clique em Tentar de novo.")
HINT_REQUEST = ("Confira o modelo escolhido na tarefa (ele precisa existir na conta da conexão) "
                "ou crie a tarefa com outro modelo.")

# Fim de frase: depois dele, a dica vem só com um espaço (sem ponto duplo).
_SENTENCE_END = (".", "!", "?")


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def with_hint(text: Any, hint: Any) -> str:
    """``text`` seguido da dica ``hint``, separados por ``. `` (ou só por um espaço quando o
    texto já termina a frase), sem ponto duplo.

    Sem dica, devolve o texto; sem texto, devolve a dica. Não repete a dica quando o texto já
    termina com ela. Os espaços nas pontas são ignorados.
    """
    base = "" if text is None else str(text).rstrip()
    extra = "" if hint is None else str(hint).strip()
    if not extra:
        return base
    if not base:
        return extra
    if base.endswith(extra):
        return base
    separator = " " if base.endswith(_SENTENCE_END) else ". "
    return f"{base}{separator}{extra}"


class ProviderError(RuntimeError):
    """Base dos erros de provedor. Por padrão não é repetido.

    ``input_tokens`` e ``output_tokens`` são os tokens já gastos quando a falha aconteceu
    (zero até alguém chamar ``add_usage``). ``cache_read_tokens`` e ``cache_write_tokens``
    são as partes da entrada lidas e gravadas no cache.
    """

    retryable: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def add_usage(self, input_tokens: int, output_tokens: int, *, cache_read: int = 0,
                  cache_write: int = 0) -> "ProviderError":
        """Soma os tokens gastos neste erro (valores negativos contam como zero) e devolve o
        próprio erro.

        ``input_tokens`` é a entrada total; ``cache_read`` e ``cache_write`` são as partes
        dela lidas e gravadas no cache.
        """
        self.input_tokens = self.input_tokens + _count(input_tokens)
        self.output_tokens = self.output_tokens + _count(output_tokens)
        self.cache_read_tokens = self.cache_read_tokens + _count(cache_read)
        self.cache_write_tokens = self.cache_write_tokens + _count(cache_write)
        return self

    def add_usage_of(self, usage: Any) -> "ProviderError":
        """Soma um ``Usage`` (entrada normal, saída e as partes do cache) e devolve o erro.

        Aceita qualquer objeto com os mesmos atributos; o que faltar conta como zero.
        """
        total = getattr(usage, "input_total", None)
        if total is None:
            total = getattr(usage, "input_tokens", 0)
        return self.add_usage(
            total, getattr(usage, "output_tokens", 0),
            cache_read=getattr(usage, "cache_read_tokens", 0),
            cache_write=getattr(usage, "cache_write_tokens", 0),
        )

    @property
    def usage_detail(self) -> tuple[int, int, int, int]:
        """(entrada normal, gravação no cache, leitura do cache, saída) já gastos.

        O cache nunca passa da entrada total: a leitura é limitada a ela e a gravação ao que
        sobra. A entrada normal é o restante.
        """
        total = _count(self.input_tokens)
        read = min(_count(self.cache_read_tokens), total)
        write = min(_count(self.cache_write_tokens), total - read)
        return total - read - write, write, read, _count(self.output_tokens)

    def add_hint(self, hint: str) -> "ProviderError":
        """Põe a dica ``hint`` no fim da mensagem (``with_hint``) e devolve o próprio erro.

        Só troca o texto (``args``): ``retryable``, ``retry_after`` e os tokens ficam como
        estão. Sem dica (vazia ou só espaços), nada muda.
        """
        if hint is None or not str(hint).strip():
            return self
        text = self.args[0] if self.args else ""
        self.args = (with_hint(text, hint),)
        return self


class RateLimitError(ProviderError):
    """Limite temporário de uso (rate limit, quota, limite da conta): vale esperar e repetir.

    ``retry_after`` é a espera sugerida pelo provedor, em segundos; ``None`` quando ele não
    informa (aí vale a espera padrão do retry).
    """

    retryable = True

    def __init__(self, message: str, *, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class NoCreditError(ProviderError):
    """Conta sem saldo: repetir não adianta."""

    retryable = False


class AuthError(ProviderError):
    """Falha de autenticação ou login ausente: repetir não adianta."""

    retryable = False


class TransientError(ProviderError):
    """Falha passageira de rede ou do servidor (ex.: sobrecarga): vale repetir."""

    retryable = True


class PermanentError(ProviderError):
    """Erro definitivo: a mesma chamada falharia de novo."""

    retryable = False


class ContextFullError(PermanentError):
    """O contexto do modelo encheu: a conversa não cabe mais na janela do modelo."""

    retryable = False


class SessionUnavailableError(PermanentError):
    """A sessão que se tentou retomar não existe mais no provedor.

    Quem pediu a retomada trata este erro refazendo a chamada em sessão nova, com o prompt
    completo; por isso ele nunca chega ao usuário como falha da etapa.
    """

    retryable = False


class FormatNotDeliveredError(PermanentError):
    """O modelo não entregou a resposta no formato esperado depois das correções."""

    retryable = False


class AgentStuckError(PermanentError):
    """O agente repetiu as mesmas leituras e não entregou a resposta final."""

    retryable = False


class RefusalError(PermanentError):
    """O modelo recusou a resposta ou o provedor a bloqueou."""

    retryable = False


class IncompleteResponseError(PermanentError):
    """Resposta cortada além do máximo de continuações, ou vazia duas vezes."""

    retryable = False


# Erros que já trazem a própria ação na mensagem: não ganham dica genérica.
_SELF_EXPLAINED = (ContextFullError, FormatNotDeliveredError, AgentStuckError, RefusalError,
                   IncompleteResponseError)


def default_hint(error: BaseException) -> str:
    """Dica de ação pela classe do erro.

    ``AuthError`` -> ``HINT_API_KEY``; ``NoCreditError`` -> ``HINT_NO_CREDIT``;
    ``RateLimitError`` -> ``HINT_RATE_LIMIT``; ``TransientError`` -> ``HINT_TRANSIENT``;
    ``PermanentError`` comum -> ``HINT_REQUEST``. ``ContextFullError``, ``RefusalError``,
    ``FormatNotDeliveredError``, ``AgentStuckError`` e ``IncompleteResponseError`` (que já
    trazem a própria ação) e qualquer erro que não seja de provedor devolvem ``''``.
    """
    if isinstance(error, _SELF_EXPLAINED):
        return ""
    if isinstance(error, AuthError):
        return HINT_API_KEY
    if isinstance(error, NoCreditError):
        return HINT_NO_CREDIT
    if isinstance(error, RateLimitError):
        return HINT_RATE_LIMIT
    if isinstance(error, TransientError):
        return HINT_TRANSIENT
    if isinstance(error, PermanentError):
        return HINT_REQUEST
    return ""
