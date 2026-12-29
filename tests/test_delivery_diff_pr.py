"""O Reviewer vê a entrega inteira depois de uma rodada de ajuste no PR: os commits de
quem mexeu na branch, a nova entrega da esteira e o que ainda não foi commitado."""
import subprocess

import pytest

from app.pipeline.steps import step08_reviewer as s08
from app.processes import git_ops
from tests.conftest import git, make_ctx

BRANCH = "feat/tarefa-abc123"
PATHS = ("app/a.py", "b.py", "app/c.py")


def commit(repo, name, content):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(content)
    assert git_ops.stage(repo, [name]) == []
    assert git_ops.commit_staged(repo, f"altera {name}")[0]


@pytest.fixture
def repo(tmp_path, origin):
    """Workspace com uma entrega já enviada na branch da tarefa."""
    path = tmp_path / "ws"
    assert git_ops.clone("github.com/acme/api", path, branch="main")[0]
    assert git_ops.checkout_new_branch(path, BRANCH)[0]
    commit(path, "app/a.py", "a = 1\n")
    assert git_ops.push(path, BRANCH)[0]
    return path


def person_commits(tmp_path, origin, name, content):
    """Outra pessoa comita direto na branch do PR."""
    path = tmp_path / "pessoa"
    subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True)
    git(path, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    (path / name).write_text(content)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", f"pessoa: {name}")
    git(path, "push", "-q", "origin", BRANCH)


def pr_round(tmp_path, origin, repo):
    """Rodada de PR: a esteira sincroniza a branch, entrega de novo e deixa uma alteração
    ainda não commitada."""
    pushed = git_ops.head_sha(repo)
    person_commits(tmp_path, origin, "b.py", "b = 1\n")
    assert git_ops.sync_with_remote(repo, BRANCH, "main", pushed)[0]
    commit(repo, "app/c.py", "c = 1\n")
    (repo / "app/a.py").write_text("a = 2\n")


def test_diff_da_entrega_depois_de_um_ajuste_de_pr(tmp_path, origin, repo):
    pr_round(tmp_path, origin, repo)

    diff, omitted = git_ops.delivery_diff(repo, "main")

    assert omitted == []
    for path in PATHS:
        assert f"diff --git a/{path} b/{path}" in diff
    assert "+a = 2" in diff and "+b = 1" in diff and "+c = 1" in diff


def test_reviewer_recebe_a_entrega_inteira_depois_de_um_ajuste_de_pr(tmp_path, origin, repo):
    pr_round(tmp_path, origin, repo)
    ctx = make_ctx()
    ctx.workspace = repo

    section = s08._diff_section(ctx)

    assert "## Diff da entrega (contra a base)" in section
    for path in PATHS:
        assert f"diff --git a/{path} b/{path}" in section
    assert "+a = 2" in section and "+b = 1" in section and "+c = 1" in section
    assert "Não incluídos pelo limite" not in section
