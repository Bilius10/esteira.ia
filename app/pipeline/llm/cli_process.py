"""Execução de processo comum dos provedores de CLI (``claude_cli`` e ``codex_cli``).

Os dois provedores rodam o programa oficial como subprocesso do mesmo jeito:

* o prompt vai pela entrada padrão (``write_stdin``), fechada logo depois da escrita;
* o stdout é lido em tempo real, em blocos de ``READ_CHUNK`` bytes, e separado por ``\\n``
  (``read_stdout``): linhas de qualquer tamanho funcionam e o resto sem ``\\n`` é entregue no
  fim. Só o começo (``STDOUT_HEAD_BYTES``) fica guardado, para as mensagens de erro;
* o stderr é lido ao mesmo tempo e só o começo (``STDERR_HEAD_BYTES``) fica guardado
  (``read_stderr``); o resto é descartado sem deixar o processo travar;
* no cancelamento, ou em qualquer erro durante a execução, o processo é encerrado por
  ``stop_process``: terminate, espera de até ``STOP_TIMEOUT_S`` segundos e kill.

``run_process`` junta essas peças e devolve o código de saída e o começo do stdout e do
stderr (``ProcessOutput``). ``parse_line`` traduz uma linha do stdout em dict sem nunca
lançar, ``cli_env`` monta o ambiente com a pasta do binário no PATH e ``to_int`` converte
números de forma tolerante.

Este módulo não conhece nenhum provedor: o formato dos eventos e a classificação das falhas
ficam em cada provedor.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

READ_CHUNK = 64 * 1024            # leitura em blocos: linhas maiores que isso funcionam
STDOUT_HEAD_BYTES = 4 * 1024      # começo do stdout guardado para mensagens de erro
STDERR_HEAD_BYTES = 8 * 1024      # começo do stderr guardado; o resto é descartado
STOP_TIMEOUT_S = 5                # espera depois do terminate() antes do kill()


def parse_line(raw: bytes | str) -> Optional[dict]:
    """Uma linha do stdout como dict; ``None`` para linha vazia, inválida ou que não é objeto."""
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    line = raw.strip()
    if not line:
        return None
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def to_int(value: Any) -> int:
    """Inteiro de ``value``; 0 quando ele é vazio ou não converte."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def cli_env(binary: str) -> dict[str, str]:
    """Ambiente do processo: o do servidor, com a pasta do binário no fim do PATH (o PATH de
    alguns shells não inclui ~/node/bin ou ~/.local/bin)."""
    return {**os.environ, "PATH": os.environ.get("PATH", "") + os.pathsep + str(Path(binary).parent)}


def keep_head(head: bytearray, chunk: bytes, limit: int) -> None:
    """Acrescenta a ``head`` só a parte de ``chunk`` que ainda cabe em ``limit`` bytes."""
    room = limit - len(head)
    if room > 0:
        head.extend(chunk[:room])


async def write_stdin(proc: asyncio.subprocess.Process, data: bytes) -> None:
    """Escreve ``data`` na entrada padrão e a fecha; o processo encerrado antes é ignorado."""
    stdin = proc.stdin
    if stdin is None:
        return
    try:
        stdin.write(data)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            stdin.close()


async def read_stdout(stream: asyncio.StreamReader, head: bytearray,
                      on_line: Callable[[bytes], None]) -> None:
    """Lê em blocos e separa por ``\\n``: linhas sem limite de tamanho, resto tratado no EOF."""
    pending = bytearray()
    while True:
        chunk = await stream.read(READ_CHUNK)
        if not chunk:
            break
        keep_head(head, chunk, STDOUT_HEAD_BYTES)
        search = len(pending)            # o que já estava pendente não tem \n
        pending.extend(chunk)
        start = 0
        while (newline := pending.find(b"\n", search)) >= 0:
            on_line(bytes(pending[start:newline]))
            start = search = newline + 1
        if start:
            del pending[:start]
    if pending:
        on_line(bytes(pending))


async def read_stderr(stream: asyncio.StreamReader, head: bytearray) -> None:
    """Guarda só o começo do stderr e descarta o resto, sem deixar o processo travar."""
    while True:
        chunk = await stream.read(READ_CHUNK)
        if not chunk:
            break
        keep_head(head, chunk, STDERR_HEAD_BYTES)


async def stop_process(proc: asyncio.subprocess.Process) -> None:
    """terminate(), espera até ``STOP_TIMEOUT_S`` s e, se preciso (ou se cancelarem a espera),
    kill(). Processo já encerrado não faz nada."""
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=STOP_TIMEOUT_S)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


@dataclass(frozen=True)
class ProcessOutput:
    """Fim do processo: código de saída e o começo do stdout e do stderr, já decodificados."""

    returncode: int
    stdout_head: str
    stderr_head: str


async def run_process(args: Sequence[str], *, env: Optional[dict[str, str]], cwd: str,
                      stdin_data: bytes, on_line: Callable[[bytes], None]) -> ProcessOutput:
    """Roda ``args`` em ``cwd``, manda ``stdin_data`` pela entrada padrão e entrega cada linha
    do stdout a ``on_line`` assim que ela chega.

    stdout e stderr são lidos ao mesmo tempo, em blocos. Em qualquer interrupção
    (``CancelledError`` inclusive), as leituras são canceladas e o processo é encerrado com
    ``stop_process`` antes de a exceção subir. Erros ao iniciar o processo (ex.:
    ``FileNotFoundError``) sobem sem tratamento: quem chama decide a mensagem.

    ``asyncio.create_subprocess_exec`` é lido na hora da chamada, para os testes poderem
    trocá-lo.
    """
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        cwd=cwd,
    )
    stdout_head = bytearray()
    stderr_head = bytearray()
    tasks = [
        asyncio.create_task(write_stdin(proc, stdin_data)),
        asyncio.create_task(read_stdout(proc.stdout, stdout_head, on_line)),
        asyncio.create_task(read_stderr(proc.stderr, stderr_head)),
    ]
    try:
        await asyncio.gather(*tasks)
        await proc.wait()
    except BaseException:
        for task in tasks:
            task.cancel()
        await stop_process(proc)
        with contextlib.suppress(BaseException):
            await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return ProcessOutput(
        returncode=proc.returncode,
        stdout_head=stdout_head.decode(errors="replace"),
        stderr_head=stderr_head.decode(errors="replace"),
    )
