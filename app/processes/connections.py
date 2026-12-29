"""Conexões de LLM: regras de cadastro, edição, remoção, teste, lista de modelos, cópia para
as tarefas e migração inicial.

* Só os tipos com provedor nesta versão podem ser cadastrados (``registry.available_kinds``).
* A chave só entra: vai para o keystore (``app/processes/keystore.py``) e nunca volta nas
  respostas, que trazem só ``has_key`` e os 4 últimos caracteres (``public``). Editar sem
  chave (ou com chave em branco) mantém a atual. Os tipos sem chave (ex.: ``ollama``) são
  cadastrados sem chave nenhuma.
* A chave com espaço, caractere de controle ou caractere fora do ASCII imprimível é recusada
  com 422 em todos os tipos, no cadastro e na edição, antes de gravar qualquer coisa. A
  mensagem nunca repete a chave.
* Endereço: nos tipos com endereço padrão (``default_base_url``, ex.: ``ollama``), o vazio
  vira o padrão; o endereço é gravado sem as barras finais.
* Tamanho do contexto (``num_ctx``): só nos tipos que usam contexto (``uses_context``). No
  cadastro, ausente ou vazio vira o padrão do tipo (``default_num_ctx``); o valor tem de ser
  um inteiro entre ``_NUM_CTX_MIN`` e ``_NUM_CTX_MAX`` (número ou texto só com dígitos). Nos
  demais tipos, mandar o campo é 422.
* O resultado do último teste é limpo quando uma chave nova é gravada, o endereço muda ou o
  tamanho do contexto muda (a conexão nova ainda não foi testada); mudar só o nome mantém o
  resultado.
* O teste rápido (``test``) chama ``Provider.test_connection`` com tempo limite e traduz as
  falhas para português (``reason_for``), sempre com o que fazer: o login certo do programa
  CLI (``claude auth login`` / ``codex login``), colar a chave de novo, adicionar saldo,
  esperar o limite ou conferir a rede. O resultado fica gravado na conexão. Por defesa, a
  chave é trocada por ``****`` na mensagem antes do corte em ``_MESSAGE_MAX``.
* A lista de modelos (``models``) marca com ``tested`` os modelos de
  ``registry.TESTED_MODELS``; os demais só ganham um aviso na tela, nada é bloqueado. O
  tamanho (``size_bytes``) e a marca de ferramentas (``supports_tools``) só aparecem quando
  o provedor os informa. Uma falha responde 502 com o mesmo texto de ``reason_for``.
* A remoção é recusada (409) enquanto uma tarefa não concluída ou um repositório usa a
  conexão; a mensagem cita as tarefas pelo título e os repositórios pelo nome. O erro traz
  também ``extra['repos']`` ([{id, name}] dos repositórios que a usam). Ao remover, o
  arquivo de chave dela é apagado antes da linha do banco: se ele não puder ser apagado, a
  remoção responde erro (500) e a conexão é mantida.
* ``snapshot`` devolve a cópia do nome e do tipo gravada na tarefa.
* Os erros de validação (``ConnectionsError`` com 422) dizem o campo que falhou (``field``:
  ``kind``, ``name``, ``base_url``, ``api_key``, ``num_ctx`` ou ``connection_id``), para a
  interface mostrar a mensagem junto dele.

Nunca registra em log o corpo das requisições nem a chave.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from typing import Any, Optional

from pydantic import SecretStr

from app import database
from app.models import ConnectionCreateRequest, ConnectionUpdateRequest
from app.pipeline.llm import registry
from app.pipeline.llm.base import ConnectionConfig
from app.pipeline.llm.errors import (
    AuthError,
    NoCreditError,
    ProviderError,
    RateLimitError,
    TransientError,
)
from app.pipeline.llm.ollama import OllamaNotRunningError
from app.pipeline.llm.transport import is_valid_secret
from app.processes import keystore

logger = logging.getLogger("esteira")

INITIAL_NAME = "Claude (CLI)"
_INITIAL_KIND = "claude_cli"

# Tempo máximo (s) do teste rápido e da lista de modelos.
_TEST_TIMEOUT_S = 20
_MESSAGE_MAX = 300
_MASK = "****"

# Limites do tamanho do contexto (tokens).
_NUM_CTX_MIN = 2048
_NUM_CTX_MAX = 1_048_576
_NUM_CTX_INVALID = ("Informe o tamanho do contexto como um número inteiro entre 2.048 e "
                    "1.048.576.")
_DIGITS = re.compile(r"[0-9]+")

_NOT_FOUND = "Conexão não encontrada."
_NOT_FOUND_CHOOSE = "Conexão não encontrada: escolha uma conexão da lista."
_KEY_NOT_SAVED = "Não foi possível gravar a chave da conexão."
_KEY_NOT_DELETED = "Não foi possível apagar a chave da conexão; a conexão foi mantida."
_KEY_NOT_READ = "não foi possível ler a chave da conexão"
_KEY_INVALID = ("A chave tem caracteres inválidos (espaço, quebra de linha, acento ou caractere "
                "de controle). Cole a chave de novo, sem espaços.")
_EMPTY_SNAPSHOT = {"connection_name": "", "connection_kind": ""}

# ── Motivos das falhas do teste e da lista de modelos (sempre com o que fazer) ──
# Falha de autenticação sem tipo conhecido: cobre a chave e o login do programa CLI.
_REASON_AUTH = ("Chave inválida ou sem login. Confira a chave da conexão (ou faça o login do "
                "programa CLI) e teste de novo.")
# Falha de autenticação numa conexão de API: a chave foi recusada.
_REASON_AUTH_API = ("Chave recusada pelo provedor. Edite a conexão, cole a chave de novo e "
                    "teste.")
# Falha de autenticação numa conexão de CLI: ``{login_command}`` vem de CONNECTION_KINDS.
_REASON_AUTH_CLI = ("Programa sem login. Rode {login_command} no terminal do servidor e teste "
                    "de novo.")
_REASON_NO_CREDIT = ("Conta sem saldo ou com o limite de gasto atingido. Adicione saldo na "
                     "conta do provedor ou use outra conexão.")
_REASON_RATE_LIMIT = ("Limite de uso do provedor atingido. Espere alguns minutos e teste de "
                      "novo.")
_REASON_TRANSIENT = ("Servidor fora do ar ou sem resposta. Confira a rede (e, no Ollama, o "
                     "endereço) e teste de novo em instantes.")
# Qualquer outra falha, e o resultado de teste sem mensagem.
_TEST_FAILED = "Falha ao testar a conexão. Confira os dados da conexão e teste de novo."


class ConnectionsError(Exception):
    """Falha de uma operação com conexão, com o status HTTP correspondente.

    ``field`` diz qual campo causou a falha (``kind``, ``name``, ``base_url``, ``api_key``,
    ``num_ctx`` ou ``connection_id``), para a interface mostrar a mensagem junto dele. Fica
    ``None`` quando a falha não é de um campo (404, 409, 500 e 502).

    ``extra`` traz dados a mais para o corpo da resposta (padrão ``{}``). Na remoção recusada
    (409), ``{'repos': [{id, name}]}``: os repositórios que usam a conexão. Nunca leva nada
    da chave.
    """

    def __init__(self, status_code: int, message: str, field: Optional[str] = None,
                 extra: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.field = field
        self.extra: dict[str, Any] = dict(extra or {})


# ──────────────────────────── leitura ────────────────────────────
def _valid_uuid(value: Any) -> bool:
    """``value`` é um uuid na forma canônica (o mesmo formato aceito pelo keystore)?"""
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return str(parsed) == value.lower()


def _kind_label(kind: str) -> str:
    meta = registry.CONNECTION_KINDS.get(kind)
    return meta["label"] if meta else kind


def public(row: dict) -> dict:
    """Conexão como devolvida pela API: sem a chave, só ``has_key`` e ``key_suffix``."""
    connection_id = row["id"]
    try:
        has_key = keystore.has_key(connection_id)
        key_suffix = keystore.suffix(connection_id) if has_key else ""
    except keystore.KeyStoreError:
        has_key, key_suffix = False, ""
    return {
        "id": connection_id,
        "kind": row["kind"],
        "kind_label": _kind_label(row["kind"]),
        "name": row["name"],
        "base_url": row.get("base_url") or "",
        "num_ctx": row.get("num_ctx"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "last_test": {
            "at": row.get("last_test_at"),
            "ok": row.get("last_test_ok"),
            "message": row.get("last_test_message") or "",
        },
        "has_key": has_key,
        "key_suffix": key_suffix,
    }


def _get_row(connection_id: str) -> dict:
    """Linha da conexão; 404 para id fora do formato uuid ou inexistente."""
    if not _valid_uuid(connection_id):
        raise ConnectionsError(404, _NOT_FOUND)
    row = database.get_connection(connection_id)
    if row is None:
        raise ConnectionsError(404, _NOT_FOUND)
    return row


def list_all() -> list[dict]:
    """Todas as conexões, em ordem alfabética, sem as chaves."""
    return [public(row) for row in database.list_connections()]


def get(connection_id: str) -> dict:
    """Uma conexão, sem a chave; 404 se não existir."""
    return public(_get_row(connection_id))


def available_kinds() -> list[dict]:
    """Tipos que podem ser cadastrados nesta versão, com modo, uso de chave e comandos."""
    return registry.available_kinds()


# ──────────────────────────── validações ────────────────────────────
def _kind_meta(kind: str) -> dict:
    meta = registry.CONNECTION_KINDS.get(kind)
    if meta is None:
        raise ConnectionsError(422, "Tipo de conexão desconhecido.", field="kind")
    if not registry.is_available(kind):
        raise ConnectionsError(
            422, f"O tipo {meta['label']} ainda não está disponível nesta versão.", field="kind")
    return meta


def _clean_name(name: Optional[str]) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise ConnectionsError(422, "Informe o nome da conexão.", field="name")
    return cleaned


def _clean_base_url(meta: dict, base_url: Optional[str]) -> str:
    """Endereço validado: vazio usa o padrão do tipo (quando há) e sai sem barras finais."""
    url = (base_url or "").strip()
    if not meta.get("uses_base_url"):
        if url:
            raise ConnectionsError(422, f"O tipo {meta['label']} não usa endereço.",
                                   field="base_url")
        return ""
    if not url and meta.get("default_base_url"):
        url = meta["default_base_url"]
    if not url.lower().startswith(("http://", "https://")):
        raise ConnectionsError(422, "Informe um endereço que comece com http:// ou https://.",
                               field="base_url")
    return url.rstrip("/")


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _parse_int(value: Any) -> Optional[int]:
    """Inteiro de um ``int`` (``bool`` não vale) ou de um texto só com dígitos; senão ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if _DIGITS.fullmatch(text):
            return int(text)
    return None


def _clean_num_ctx(meta: dict, value: Any, *, creating: bool) -> Optional[int]:
    """Tamanho do contexto validado (422 no campo ``num_ctx``).

    * tipos sem contexto: ausente ou vazio devolve ``None``; outro valor é recusado;
    * tipos com contexto: ausente ou vazio no cadastro vira ``default_num_ctx``; o valor tem
      de ser inteiro (ou texto só com dígitos) entre ``_NUM_CTX_MIN`` e ``_NUM_CTX_MAX``.
    """
    if not meta.get("uses_context"):
        if _is_blank(value):
            return None
        raise ConnectionsError(422, f"O tipo {meta['label']} não usa tamanho de contexto.",
                               field="num_ctx")
    if _is_blank(value):
        if creating:
            return meta.get("default_num_ctx")
        raise ConnectionsError(422, _NUM_CTX_INVALID, field="num_ctx")
    number = _parse_int(value)
    if number is None or not _NUM_CTX_MIN <= number <= _NUM_CTX_MAX:
        raise ConnectionsError(422, _NUM_CTX_INVALID, field="num_ctx")
    return number


def _secret(value: Optional[SecretStr]) -> str:
    return value.get_secret_value().strip() if value is not None else ""


def _check_key(key: str) -> None:
    """422 se a chave (já sem os espaços das pontas) tem caractere inválido.

    A string vazia passa: ela continua significando "sem chave" ou "manter a atual". A
    mensagem nunca leva a chave nem um pedaço dela.
    """
    if key and not is_valid_secret(key):
        raise ConnectionsError(422, _KEY_INVALID, field="api_key")


def _save_key(connection_id: str, key: str) -> None:
    try:
        keystore.save(connection_id, key)
    except keystore.KeyStoreError:
        raise ConnectionsError(500, _KEY_NOT_SAVED) from None


# ──────────────────────────── cadastro e edição ────────────────────────────
def create(req: ConnectionCreateRequest) -> dict:
    """Cadastra a conexão e, se veio chave, grava no keystore. Devolve ``public``.

    A chave com caractere inválido é recusada (422) antes de criar a conexão: nada é gravado.
    """
    kind = (req.kind or "").strip()
    meta = _kind_meta(kind)
    name = _clean_name(req.name)
    base_url = _clean_base_url(meta, req.base_url)
    num_ctx = _clean_num_ctx(meta, req.num_ctx, creating=True)
    key = _secret(req.api_key)
    _check_key(key)
    connection_id = str(uuid.uuid4())
    database.create_connection({"id": connection_id, "kind": kind, "name": name,
                                "base_url": base_url, "num_ctx": num_ctx})
    if key:
        try:
            keystore.save(connection_id, key)
        except keystore.KeyStoreError:
            database.delete_connection(connection_id)
            raise ConnectionsError(500, _KEY_NOT_SAVED) from None
    return public(_get_row(connection_id))


def update(connection_id: str, req: ConnectionUpdateRequest) -> dict:
    """Edita nome, endereço, contexto e chave. Campo ausente mantém o valor; o tipo não muda.

    Uma chave nova (não vazia), um endereço diferente do atual ou um contexto diferente do
    atual ainda não foram testados: nesses casos o resultado do último teste (``last_test_*``)
    é limpo. Mudar só o nome, ou mandar os mesmos valores sem chave nova, mantém o resultado.
    A chave com caractere inválido é recusada (422) antes de gravar: a chave, o nome e o
    resultado do teste atuais ficam.
    """
    row = _get_row(connection_id)
    meta = registry.CONNECTION_KINDS.get(row["kind"]) or {
        "label": row["kind"], "uses_base_url": bool(row.get("base_url"))}
    data: dict[str, Any] = {}
    if req.name is not None:
        data["name"] = _clean_name(req.name)
    if req.base_url is not None:
        data["base_url"] = _clean_base_url(meta, req.base_url)
    if req.num_ctx is not None:
        num_ctx = _clean_num_ctx(meta, req.num_ctx, creating=False)
        if num_ctx is not None:
            data["num_ctx"] = num_ctx
    key = _secret(req.api_key)
    _check_key(key)
    reset = (bool(key)
             or ("base_url" in data and data["base_url"] != (row.get("base_url") or ""))
             or ("num_ctx" in data and data["num_ctx"] != row.get("num_ctx")))
    if key:
        _save_key(connection_id, key)
    updated = database.update_connection(connection_id, data, reset_test=reset)
    if updated is None:
        raise ConnectionsError(404, _NOT_FOUND)
    return public(updated)


def remove(connection_id: str) -> None:
    """Remove a conexão; recusa (409) enquanto tarefas não concluídas ou repositórios a usam.

    A mensagem do 409 cita as tarefas só pelo título (sem o id interno) e os repositórios pelo
    nome completo. O erro leva também ``extra['repos']`` ([{id, name}], vazia quando só
    tarefas usam a conexão), para a interface mostrar links para eles. O arquivo de chave é
    apagado antes da linha do banco. Se ele não puder ser apagado, responde 500 e a conexão é
    mantida, sem deixar uma chave órfã em disco. Nada da chave é registrado em log.
    """
    row = _get_row(connection_id)
    usage = database.connection_usage(connection_id)
    if usage["runs"] or usage["repos"]:
        parts = []
        if usage["runs"]:
            parts.append("tarefas: " + ", ".join(
                f"'{run['title']}'" for run in usage["runs"]))
        if usage["repos"]:
            parts.append("repositórios: " + ", ".join(repo["full_name"] for repo in usage["repos"]))
        raise ConnectionsError(
            409,
            f"A conexão {row['name']} está em uso e não pode ser removida "
            f"({'; '.join(parts)}). Troque a conexão delas antes de remover.",
            extra={"repos": [{"id": repo["id"], "name": repo["full_name"]}
                             for repo in usage["repos"]]},
        )
    try:
        keystore.delete(connection_id)
    except keystore.KeyStoreError:
        raise ConnectionsError(500, _KEY_NOT_DELETED) from None
    database.delete_connection(connection_id)


# ──────────────────────────── teste e modelos ────────────────────────────
def _config(row: dict) -> ConnectionConfig:
    """Configuração entregue ao provedor, com a chave lida do keystore e o contexto."""
    return ConnectionConfig(kind=row["kind"], base_url=row.get("base_url") or "",
                            api_key=keystore.load(row["id"]), num_ctx=row.get("num_ctx"))


def connection_config(connection_id: Optional[str]) -> Optional[ConnectionConfig]:
    """Configuração da conexão de uma tarefa, com a chave lida do keystore.

    Usada pela execução das tarefas para levar a conexão até ``Provider.run``. Sem id, com id
    fora do formato uuid ou com conexão inexistente, devolve ``None``. Sem chave cadastrada,
    ``api_key`` fica ``None``. Uma falha ao ler a chave vira ``AuthError``. A chave nunca vai
    para log nem para mensagem.
    """
    if not connection_id or not _valid_uuid(connection_id):
        return None
    row = database.get_connection(connection_id)
    if row is None:
        return None
    try:
        return _config(row)
    except keystore.KeyStoreError:
        raise AuthError(_KEY_NOT_READ) from None


def _auth_reason(kind: Any) -> str:
    """Motivo da falha de autenticação pelo modo do tipo da conexão.

    * modo ``cli`` com ``login_command``: o comando de login do próprio programa
      (``claude auth login`` / ``codex login``);
    * modo ``api``: a chave foi recusada, colar a chave de novo;
    * sem tipo, tipo desconhecido ou outro modo: o texto genérico (chave ou login).
    """
    meta = registry.CONNECTION_KINDS.get(kind) if isinstance(kind, str) and kind else None
    meta = meta or {}
    mode = meta.get("mode")
    login_command = meta.get("login_command") or ""
    if mode == "cli" and login_command:
        return _REASON_AUTH_CLI.format(login_command=login_command)
    if mode == "api":
        return _REASON_AUTH_API
    return _REASON_AUTH


def reason_for(exc: BaseException, kind: str = "") -> str:
    """Motivo em português de uma falha do provedor, sempre com o que o usuário deve fazer.

    ``kind`` é o tipo da conexão (chave de ``registry.CONNECTION_KINDS``) e só muda o texto do
    ``AuthError`` (``_auth_reason``). Ordem: ``AuthError``; ``NoCreditError``; o Ollama
    desligado (a própria mensagem, com o endereço e o pedido para iniciá-lo);
    ``RateLimitError``; ``TransientError`` e tempo esgotado; o resto (``_TEST_FAILED``). Nada
    da mensagem original do provedor entra no texto.
    """
    if isinstance(exc, AuthError):
        return _auth_reason(kind)
    if isinstance(exc, NoCreditError):
        return _REASON_NO_CREDIT
    if isinstance(exc, OllamaNotRunningError):
        return str(exc)
    if isinstance(exc, RateLimitError):
        return _REASON_RATE_LIMIT
    if isinstance(exc, (TransientError, TimeoutError, asyncio.TimeoutError)):
        return _REASON_TRANSIENT
    return _TEST_FAILED


def _mask(text: str, key: Optional[str]) -> str:
    """Por defesa, troca a chave por ``****`` se ela aparecer na mensagem e corta o texto.

    A troca é feita no texto inteiro antes do corte em ``_MESSAGE_MAX``: se a chave estivesse
    em cima do corte, sobraria um pedaço dela que já não seria igual à chave.
    """
    text = text or ""
    if key:
        text = text.replace(key, _MASK)
    return text[:_MESSAGE_MAX]


def _log_unexpected(action: str, connection_id: str, exc: BaseException) -> None:
    """Registra só o tipo de uma falha inesperada (nunca a mensagem, que poderia ter a chave)."""
    if not isinstance(exc, (ProviderError, TimeoutError, asyncio.TimeoutError)):
        logger.warning("falha inesperada ao %s da conexão %s: %s",
                       action, connection_id, type(exc).__name__)


async def test(connection_id: str) -> dict:
    """Teste rápido da conexão. Grava o resultado e devolve ``{ok, message, connection}``.

    Uma falha vira o motivo de ``reason_for`` com o tipo da conexão; um resultado sem sucesso
    e sem mensagem vira ``_TEST_FAILED``.
    """
    row = _get_row(connection_id)
    key: Optional[str] = None
    try:
        config = _config(row)
        key = config.api_key
        provider = registry.get_provider(row["kind"])
        result = await asyncio.wait_for(provider.test_connection(config), timeout=_TEST_TIMEOUT_S)
        ok = bool(result.ok)
        message = (result.message or "") if ok else (result.message or _TEST_FAILED)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        ok, message = False, reason_for(exc, row["kind"])
        _log_unexpected("testar", connection_id, exc)
    message = _mask(message, key)
    database.set_connection_test(connection_id, time.time(), ok, message)
    return {"ok": ok, "message": message, "connection": public(_get_row(connection_id))}


def _model_item(item: Any, tested: frozenset) -> dict:
    """Um modelo da lista. ``size_bytes`` e ``supports_tools`` só entram quando informados."""
    entry = {"name": item.name, "context_window": item.context_window,
             "max_output_tokens": item.max_output_tokens, "tested": item.name in tested}
    size = getattr(item, "size_bytes", None)
    if size is not None:
        entry["size_bytes"] = size
    supports_tools = getattr(item, "supports_tools", None)
    if supports_tools is not None:
        entry["supports_tools"] = supports_tools
    return entry


async def models(connection_id: str) -> dict:
    """Modelos da conexão: ``{models: [...], free_text}``; ``free_text`` quando a lista é vazia.

    Cada modelo traz ``name``, ``context_window``, ``max_output_tokens`` e ``tested``
    (verdadeiro quando o nome está em ``registry.TESTED_MODELS``) e, só quando o provedor
    informa, ``size_bytes`` (tamanho em disco) e ``supports_tools``. Uma falha responde 502
    com o motivo de ``reason_for`` para o tipo da conexão.
    """
    row = _get_row(connection_id)
    key: Optional[str] = None
    try:
        config = _config(row)
        key = config.api_key
        provider = registry.get_provider(row["kind"])
        items = await asyncio.wait_for(provider.list_models(config), timeout=_TEST_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log_unexpected("listar os modelos", connection_id, exc)
        raise ConnectionsError(502, _mask(reason_for(exc, row["kind"]), key)) from None
    tested = registry.TESTED_MODELS
    listed = [_model_item(item, tested) for item in items or []]
    return {"models": listed, "free_text": not listed}


# ──────────────────────────── vínculo das tarefas ────────────────────────────
def snapshot(connection_id: Optional[str], strict: bool = True) -> dict:
    """Cópia do nome e do tipo da conexão para a tarefa.

    Sem id, devolve campos vazios. Com um id que não existe, ``strict`` responde 422 (campo
    ``connection_id``) e o modo não estrito devolve campos vazios.
    """
    if not connection_id:
        return dict(_EMPTY_SNAPSHOT)
    row = database.get_connection(connection_id) if _valid_uuid(connection_id) else None
    if row is None:
        if strict:
            raise ConnectionsError(422, _NOT_FOUND_CHOOSE, field="connection_id")
        return dict(_EMPTY_SNAPSHOT)
    return {"connection_name": row["name"], "connection_kind": row["kind"]}


def validate_id(connection_id: str) -> None:
    """422 (campo ``connection_id``) se a conexão não existir."""
    if not _valid_uuid(connection_id) or database.get_connection(connection_id) is None:
        raise ConnectionsError(422, _NOT_FOUND_CHOOSE, field="connection_id")


# ──────────────────────────── migração ────────────────────────────
def migrate_initial() -> Optional[dict]:
    """Cria uma única vez a conexão 'Claude (CLI)' numa instalação antiga e vincula tudo a ela."""
    created = database.migrate_initial_connection(str(uuid.uuid4()), INITIAL_NAME, _INITIAL_KIND)
    if created is not None:
        logger.info("conexão inicial '%s' criada e vinculada às tarefas e repositórios existentes",
                    created["name"])
    return created
