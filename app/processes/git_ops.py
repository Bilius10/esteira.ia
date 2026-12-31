"""Operações git determinísticas e leitura de arquivos do workspace.

As operações git retornam ``(ok, output)`` e nunca lançam: quem chama decide o fluxo.
Nenhum push usa ``--force``: commits feitos por uma pessoa na branch do PR são
incorporados, nunca sobrescritos.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Optional, Sequence

from app.processes.runner import run_cmd


class UnsafePathError(ValueError):
    """Caminho fora do repositório clonado ou dentro de ``.git``."""


def safe_path(repo: Path, raw: str) -> Path:
    """Resolve ``raw`` dentro de ``repo``. Aceita absoluto, desde que esteja no repositório."""
    root = repo.resolve()
    target = (root / str(raw).strip()).resolve()
    if target == root or not target.is_relative_to(root):
        raise UnsafePathError(f"caminho fora do repositório: {raw}")
    if ".git" in (part.lower() for part in target.relative_to(root).parts):
        raise UnsafePathError(f"caminho interno do git: {raw}")
    return target


def relative_path(repo: Path, raw: str) -> str:
    return safe_path(repo, raw).relative_to(repo.resolve()).as_posix()


def _git(repo: Path, *args: str) -> tuple[int, str]:
    return run_cmd(["git", "-C", str(repo), "-c", "core.quotepath=false", *args])


# ──────────────────────────── clone e branch ────────────────────────────
def normalize_repo_url(url: str) -> str:
    """Normaliza 'github.com/owner/repo' para uma URL https clonável."""
    url = url.strip()
    if url.startswith("http://") or url.startswith("https://") or url.startswith("git@"):
        return url
    return "https://" + url.lstrip("/")


def clone(repo_url: str, dest: Path, branch: Optional[str] = None) -> tuple[bool, str]:
    """Clona em ``dest``, descartando o que restou de um clone incompleto."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    cmd = ["git", "clone", "--depth", "50"]
    if branch:
        cmd += ["--branch", branch]
    cmd += [normalize_repo_url(repo_url), str(dest)]
    code, out = run_cmd(cmd)
    return code == 0, out


def clone_readonly(repo_url: str, dest: Path, branch: Optional[str] = None) -> tuple[bool, str]:
    """Clona em ``dest`` o repositório da **descoberta**: raso, de uma branch só, SÓ LEITURA.

    É o clone da fase do Arquiteto, feito só para o agente **ler** o código que já existe com
    as ferramentas de leitura do harness (Read/Grep/Glob). Por isso ele é mínimo:
    ``--depth 1`` (um commit), ``--single-branch`` (uma referência) e ``--no-tags`` (nenhuma
    tag) — com ``--branch <branch>`` quando a descoberta tem uma branch base.

    Este clone **nunca** ganha branch nova (nada de ``checkout_new_branch``), nunca recebe
    commit e nunca sofre push: não há Docker, não há build e não há teste rodando sobre ele.
    Ele é reaproveitado entre as rodadas da mesma descoberta e quem o apaga — ao fim da fase
    e no DELETE da descoberta — é ``storage.remove_discovery_workspace``.

    Como em ``clone``, o que restou de um clone incompleto em ``dest`` é descartado antes de
    começar, e o retorno é ``(ok, saída do git)``: a função nunca lança, quem chama decide.

    ``clone`` e ``checkout_new_branch`` continuam servindo à esteira de código, intocados: a
    descoberta ter a sua própria função é o que garante que uma branch jamais apareça aqui.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    cmd = ["git", "clone", "--depth", "1", "--single-branch", "--no-tags"]
    if branch:
        cmd += ["--branch", branch]
    cmd += [normalize_repo_url(repo_url), str(dest)]
    code, out = run_cmd(cmd)
    return code == 0, out


def checkout_new_branch(repo: Path, branch: str) -> tuple[bool, str]:
    code, out = _git(repo, "checkout", "-b", branch)
    return code == 0, out


def current_branch(repo: Path) -> str:
    code, out = _git(repo, "branch", "--show-current")
    return out.strip() if code == 0 else ""


def head_sha(repo: Path) -> str:
    code, out = _git(repo, "rev-parse", "HEAD")
    return out.strip()[:40] if code == 0 else ""


# ──────────────────────────── commit ────────────────────────────
def stage(repo: Path, files: list[str]) -> list[str]:
    """Prepara só os arquivos da entrega. Retorna os que o git recusou.

    Um por vez: se um arquivo estiver no ``.gitignore``, os outros entram mesmo assim.
    """
    return [f for f in files if _git(repo, "--literal-pathspecs", "add", "--", f)[0] != 0]


def commit_staged(repo: Path, message: str) -> tuple[bool, str]:
    """Comita o que está preparado; sem nada preparado não faz nada e dá certo."""
    if _git(repo, "diff", "--cached", "--quiet")[0] == 0:
        return True, ""
    code, out = _git(repo, "commit", "--no-verify", "-m", message)
    return code == 0, out


def staged_diff(repo: Path) -> str:
    code, out = _git(repo, "diff", "--cached")
    return out if code == 0 else ""


def commits_ahead(repo: Path, base: str) -> int:
    """Commits da branch que ainda não estão na base remota."""
    code, out = _git(repo, "rev-list", "--count", f"origin/{base}..HEAD")
    return int(out.strip()) if code == 0 and out.strip().isdigit() else 0


def _fork_point(repo: Path, base: str) -> str:
    """Commit em que a branch saiu da base remota (merge-base); sem ele, a própria base."""
    code, fork = _git(repo, "merge-base", f"origin/{base}", "HEAD")
    return fork.strip() if code == 0 and fork.strip() else f"origin/{base}"


def changed_files(repo: Path, base: str) -> list[str]:
    """Arquivos que a branch alterou desde que saiu da base remota."""
    code, out = _git(repo, "diff", "--name-only", _fork_point(repo, base))
    return [line for line in out.splitlines() if line.strip()] if code == 0 else []


def _diff_path(block: str) -> str:
    """Caminho do arquivo de um bloco do diff, lido na linha ``diff --git a/<x> b/<y>``."""
    header = block.split("\n", 1)[0].rstrip()
    if header.endswith('"') and ' "b/' in header:
        return header[header.rfind(' "b/') + 4:-1]
    if " b/" in header:
        return header.rsplit(" b/", 1)[1]
    return header[len("diff --git "):]


def _split_diff(text: str) -> list[tuple[str, str]]:
    """Separa a saída do ``git diff`` em (caminho, bloco), um bloco por arquivo.

    O que vem antes do primeiro ``diff --git`` (ex.: avisos do git) é descartado.
    """
    blocks: list[list[str]] = []
    for line in text.splitlines(keepends=True):
        if line.startswith("diff --git ") or not blocks:
            blocks.append([])
        blocks[-1].append(line)
    result: list[tuple[str, str]] = []
    for lines in blocks:
        block = "".join(lines)
        if block.startswith("diff --git "):
            result.append((_diff_path(block), block))
    return result


def delivery_diff(repo: Path, base: str, *, context_lines: int = 5,
                  max_total_chars: int = 60000, max_file_chars: int = 20000,
                  exclude_prefixes: Sequence[str] = ()) -> tuple[str, list[str]]:
    """Diff da entrega inteira contra a base, com limite de tamanho.

    Compara a árvore de trabalho com a merge-base de ``origin/<base>`` e HEAD (o mesmo ponto
    de ``changed_files``). Por isso entram os commits ``wip`` das tentativas anteriores, os
    commits das rodadas de PR e o que está preparado ou ainda não foi commitado.

    A saída é separada por arquivo. Os caminhos que começam com algum de
    ``exclude_prefixes`` ficam de fora. Os blocos entram inteiros, na ordem do git, até os
    limites: um arquivo maior que ``max_file_chars``, ou que passaria de ``max_total_chars``,
    vai inteiro para a lista de omitidos e nunca é cortado no meio.

    Devolve (diff, omitidos). Em erro do git, devolve ``('', [])``.
    """
    code, out = _git(repo, "diff", "--no-color", "--no-ext-diff", f"-U{max(0, int(context_lines))}",
                     _fork_point(repo, base))
    if code != 0:
        return "", []
    kept: list[str] = []
    omitted: list[str] = []
    total = 0
    for path, block in _split_diff(out):
        if any(path.startswith(prefix) for prefix in exclude_prefixes):
            continue
        if len(block) > max_file_chars or total + len(block) > max_total_chars:
            omitted.append(path)
            continue
        kept.append(block)
        total += len(block)
    return "".join(kept), omitted


# ──────────────────────────── remoto ────────────────────────────
def branch_exists_on_remote(repo: Path, branch: str) -> bool:
    code, out = _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    return code == 0 and bool(out.strip())


def _merge_remote(repo: Path, branch: str) -> tuple[bool, str]:
    """Incorpora os commits que alguém fez direto na branch do PR."""
    code, out = _git(repo, "fetch", "origin", branch)
    if code != 0:
        return False, out
    code, out = _git(repo, "merge", "--no-edit", "FETCH_HEAD")
    if code != 0:
        _git(repo, "merge", "--abort")
        return False, ("a branch do PR recebeu commits que conflitam com esta entrega. "
                       f"Resolva o conflito no GitHub e tente de novo.\n{out}")
    return True, out


def push(repo: Path, branch: str) -> tuple[bool, str]:
    """Envia a branch. Se ela avançou no GitHub, incorpora esses commits e reenvia."""
    code, out = _git(repo, "push", "-u", "origin", branch)
    if code == 0 or not any(m in out for m in ("fetch first", "non-fast-forward")):
        return code == 0, out
    ok, merge_out = _merge_remote(repo, branch)
    if not ok:
        return False, merge_out
    code, out = _git(repo, "push", "-u", "origin", branch)
    return code == 0, out


def sync_with_remote(repo: Path, branch: str, base: str, pushed_sha: str) -> tuple[bool, str]:
    """Traz para o workspace o que mudou no PR desde o último push da esteira.

    Se tudo o que está aqui já foi enviado, a branch do GitHub é a verdade, mesmo após
    um rebase feito por lá. Caso contrário os dois lados são mesclados.
    """
    _git(repo, "fetch", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    code, out = _git(repo, "fetch", "origin", branch)
    if code != 0:
        return False, out
    if head_sha(repo) == pushed_sha:
        code, out = _git(repo, "reset", "--hard", "FETCH_HEAD")
        return code == 0, out
    return _merge_remote(repo, branch)


# ──────────────────────────── leitura para os prompts ────────────────────────────
_TREE_EXCLUDE = {
    ".git", "node_modules", "__pycache__", ".mvn", "target", "build",
    "dist", ".gradle", ".idea", ".vscode", ".settings", "venv", ".venv",
    ".pytest_cache", ".mypy_cache", ".tox", "coverage", ".nyc_output",
    ".esteira",  # pasta de serviço com os anexos do usuário: não é código do projeto
}

_KEY_FILES = [
    "README.md", "readme.md", "README.rst",
    "package.json", "pyproject.toml", "setup.py", "setup.cfg",
    "requirements.txt", "Cargo.toml", "go.mod", "pom.xml", "build.gradle",
    "Makefile", "Dockerfile", "docker-compose.yml",
    ".env.example", "tsconfig.json", "vite.config.ts", "webpack.config.js",
]
_ENTRY_POINTS = [
    "main.py", "app.py", "server.py", "index.ts", "index.js",
    "main.go", "main.rs", "Main.java", "Program.cs",
    "urls.py", "routes.py", "router.py",
]


def workspace_tree(repo: Path, max_depth: int = 4, max_entries: int = 300) -> str:
    """Árvore de diretórios do workspace, excluindo ruído (.git, node_modules, etc.)."""
    lines: list[str] = []

    def _walk(path: Path, prefix: str, depth: int) -> None:
        if depth > max_depth or len(lines) >= max_entries:
            return
        try:
            entries = sorted(path.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            return
        for entry in entries:
            if len(lines) >= max_entries:
                lines.append(f"{prefix}... (truncado)")
                return
            if entry.is_dir():
                if entry.name in _TREE_EXCLUDE:
                    continue
                lines.append(f"{prefix}{entry.name}/")
                _walk(entry, prefix + "  ", depth + 1)
            else:
                lines.append(f"{prefix}{entry.name}")

    _walk(repo, "", 0)
    return "\n".join(lines) if lines else "(repositório vazio ou inacessível)"


def _read_text(path: Path) -> Optional[str]:
    """Conteúdo de um arquivo de texto; None se for binário ou ilegível."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return None if b"\0" in data[:8000] else data.decode("utf-8", errors="replace")


def _is_line_number(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def read_lines(repo: Path, raw: str, start: int, end: int) -> Optional[list[str]]:
    """Linhas ``start`` a ``end`` (contadas a partir de 1, as duas inclusas) de um arquivo de
    texto do repositório, sem o fim de linha.

    Usa as mesmas proteções de caminho do resto (``safe_path``). Devolve ``None`` quando o
    caminho é inválido ou fica fora do repositório, quando o arquivo não existe ou é binário,
    e quando o intervalo é inválido: ``start < 1``, ``start > end`` ou ``end`` além do total
    de linhas.
    """
    if not _is_line_number(start) or not _is_line_number(end):
        return None
    try:
        path = safe_path(repo, raw)
    except (UnsafePathError, OSError, TypeError):
        return None
    content = _read_text(path) if path.is_file() else None
    if content is None:
        return None
    lines = content.splitlines()
    if start < 1 or start > end or end > len(lines):
        return None
    return lines[start - 1:end]


def read_key_files(repo: Path, max_total_chars: int = 15000, max_file_chars: int = 3000) -> str:
    """Início dos arquivos que explicam o projeto: README, configs e entry points."""
    candidates = [repo / name for name in _KEY_FILES]
    candidates += [repo / folder / name for name in _ENTRY_POINTS for folder in ("", "src", "app", "lib")]
    total = 0
    blocks: list[str] = []
    for path in dict.fromkeys(candidates):
        if total >= max_total_chars:
            break
        content = _read_text(path) if path.is_file() else None
        if content is None:
            continue
        if len(content) > max_file_chars:
            content = content[:max_file_chars] + "\n... (truncado)"
        block = f"### {path.relative_to(repo)}\n```\n{content}\n```"
        total += len(block)
        blocks.append(block)
    return "\n\n".join(blocks)


def read_files(repo: Path, paths: list[str], max_total_chars: int = 50000,
               max_file_chars: int = 20000) -> str:
    """Conteúdo integral dos arquivos listados.

    Um arquivo grande demais não é cortado: ele é citado no fim, para o agente abri-lo
    com ``Read``. Cortar faria o agente reescrever o arquivo sem o trecho que faltou.
    """
    total = 0
    blocks: list[str] = []
    skipped: list[str] = []
    for raw in dict.fromkeys(paths):
        try:
            path = safe_path(repo, raw)
        except UnsafePathError:
            continue
        content = _read_text(path) if path.is_file() else None
        if content is None:
            continue
        if len(content) > max_file_chars or total + len(content) > max_total_chars:
            skipped.append(raw)
            continue
        total += len(content)
        blocks.append(f"### {raw}\n```\n{content}\n```")
    if skipped:
        blocks.append("### Não incluídos por tamanho — abra com Read antes de alterar ou avaliar\n"
                      + "\n".join(f"- {p}" for p in skipped))
    return "\n\n".join(blocks)
