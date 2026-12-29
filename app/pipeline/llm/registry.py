"""Registro dos provedores de LLM por tipo de conexão.

``CONNECTION_KINDS`` lista os tipos de conexão previstos, com o rótulo, o modo (``cli``,
``api`` ou ``local``), se usam chave (``uses_key``), se usam endereço (``uses_base_url``) e
se usam tamanho de contexto (``uses_context``). Os tipos CLI trazem também os comandos de
instalação e de login mostrados na tela e, quando há, uma observação sobre o programa
(``cli_note``, ex.: o Codex lê o repositório executando comandos num ambiente isolado); os
que usam contexto trazem o endereço padrão (``default_base_url``) e o contexto padrão
(``default_num_ctx``). Só os que têm provedor em ``_PROVIDERS`` podem ser cadastrados
(``available_kinds`` e ``is_available``); os disponíveis são ``claude_cli`` (o padrão),
``codex_cli``, ``anthropic_api``, ``openai_api``, ``gemini_api`` e ``ollama``.
``available_kinds`` devolve esses metadados para a interface montar os modos e o formulário
sozinha: um provedor novo aparece sem mudar a tela. Um tipo desconhecido em ``get_provider``
gera um erro definitivo (não repetido pelo retry) com a lista dos tipos disponíveis.

``TESTED_MODELS`` é a lista única dos modelos que a esteira já testou de ponta a ponta. Ela só
alimenta o selo "testado" da tela: os demais modelos ganham um aviso, nada é bloqueado.
"""
from __future__ import annotations

from app.pipeline.llm.anthropic_api import AnthropicApiProvider
from app.pipeline.llm.base import Provider
from app.pipeline.llm.claude_cli import ClaudeCliProvider
from app.pipeline.llm.codex_cli import CodexCliProvider
from app.pipeline.llm.errors import PermanentError
from app.pipeline.llm.gemini_api import GeminiApiProvider
from app.pipeline.llm.ollama import DEFAULT_BASE_URL, DEFAULT_NUM_CTX, OllamaProvider
from app.pipeline.llm.openai_api import OpenAIApiProvider

DEFAULT_CONNECTION = "claude_cli"

# Tipos de conexão previstos. Os que ainda não têm provedor ficam só previstos.
# mode: 'cli' (programa oficial com a assinatura), 'api' (chave paga por uso) ou 'local'.
# O login do CLI usa 'claude auth login' (o CLI atual não tem 'claude login'), o mesmo comando
# citado nas mensagens de claude_cli.py. O do Codex é 'codex login', o mesmo de codex_cli.py.
# cli_note é a observação do programa CLI mostrada na tela, entre os passos e o teste.
CONNECTION_KINDS: dict[str, dict] = {
    "claude_cli": {"label": "Claude (CLI)", "uses_base_url": False, "mode": "cli",
                   "uses_key": False,
                   "install_command": "npm install -g @anthropic-ai/claude-code",
                   "login_command": "claude auth login"},
    "codex_cli": {"label": "Codex (CLI)", "uses_base_url": False, "mode": "cli",
                  "uses_key": False, "install_command": "npm install -g @openai/codex",
                  "login_command": "codex login",
                  "cli_note": "O Codex lê o repositório executando comandos em um ambiente "
                              "isolado, somente leitura."},
    "anthropic_api": {"label": "Anthropic (API)", "uses_base_url": False, "mode": "api",
                      "uses_key": True},
    "openai_api": {"label": "OpenAI (API)", "uses_base_url": False, "mode": "api",
                   "uses_key": True},
    "gemini_api": {"label": "Gemini (API)", "uses_base_url": False, "mode": "api",
                   "uses_key": True},
    "ollama": {"label": "Ollama", "uses_base_url": True, "mode": "local", "uses_key": False,
               "uses_context": True, "default_base_url": DEFAULT_BASE_URL,
               "default_num_ctx": DEFAULT_NUM_CTX},
}

# Modelos que a esteira já testou de ponta a ponta. Lista única, começa vazia; os demais só
# ganham um aviso, nada é bloqueado.
TESTED_MODELS: frozenset[str] = frozenset()

# Tipo de conexão -> provedor. Fica no nível do módulo para os testes trocarem a instância.
_PROVIDERS: dict[str, Provider] = {
    "claude_cli": ClaudeCliProvider(),
    "codex_cli": CodexCliProvider(),
    "anthropic_api": AnthropicApiProvider(),
    "openai_api": OpenAIApiProvider(),
    "gemini_api": GeminiApiProvider(),
    "ollama": OllamaProvider(),
}


def get_provider(kind: str = DEFAULT_CONNECTION) -> Provider:
    """Provedor do tipo de conexão ``kind``; ``PermanentError`` se o tipo não existe."""
    provider = _PROVIDERS.get((kind or "").strip())
    if provider is None:
        available = ", ".join(sorted(_PROVIDERS))
        raise PermanentError(f"tipo de conexão desconhecido: {kind!r}. Disponíveis: {available}")
    return provider


def is_available(kind: str) -> bool:
    """O tipo é previsto e tem provedor nesta versão?"""
    key = (kind or "").strip()
    return key in CONNECTION_KINDS and key in _PROVIDERS


def available_kinds() -> list[dict]:
    """Tipos que podem ser cadastrados, na ordem prevista.

    Cada item traz ``{kind, label, mode, uses_base_url, uses_key, install_command,
    login_command, cli_note, uses_context, default_base_url, default_num_ctx}``; os comandos,
    a observação do CLI (``cli_note``) e o endereço padrão vêm como texto vazio e o contexto
    padrão como ``None`` quando não se aplicam. Os tipos sem provedor não aparecem.
    """
    return [
        {
            "kind": kind,
            "label": meta["label"],
            "mode": meta.get("mode", ""),
            "uses_base_url": bool(meta.get("uses_base_url")),
            "uses_key": bool(meta.get("uses_key")),
            "install_command": meta.get("install_command", ""),
            "login_command": meta.get("login_command", ""),
            "cli_note": meta.get("cli_note", ""),
            "uses_context": bool(meta.get("uses_context")),
            "default_base_url": meta.get("default_base_url", ""),
            "default_num_ctx": meta.get("default_num_ctx"),
        }
        for kind, meta in CONNECTION_KINDS.items()
        if kind in _PROVIDERS
    ]
