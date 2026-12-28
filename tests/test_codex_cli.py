"""Provedor codex_cli com um CLI falso: argumentos de isolamento, leitura do JSONL, erros,
arquivo temporário das instruções, cancelamento, imagens e teste da conexão. Nada aqui chama
o CLI real nem a rede."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from app.pipeline.llm import codex_cli
from app.pipeline.llm.base import (
    Activity,
    AgentRequest,
    AgentResult,
    ConnectionConfig,
    ConnectionTestResult,
    ModelInfo,
)
from app.pipeline.llm.errors import (
    HINT_RATE_LIMIT,
    AuthError,
    PermanentError,
    RateLimitError,
    with_hint,
)

# CLI falso: grava argv, cwd, stdin (só no exec) e uma cópia das instruções (com o caminho e a
# permissão do arquivo), e segue o plan.json (saídas, stderr, pid, espera e código de saída).
FAKE_CODEX = """
import json, os, sys, time

here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
with open(os.path.join(here, "argv.json"), "w") as f:
    json.dump(args, f)
with open(os.path.join(here, "cwd.txt"), "w") as f:
    f.write(os.getcwd())
for arg in args:
    if arg.startswith("model_instructions_file="):
        path = json.loads(arg.split("=", 1)[1])
        with open(path, encoding="utf-8") as src:
            content = src.read()
        with open(os.path.join(here, "instructions.txt"), "w", encoding="utf-8") as f:
            f.write(content)
        with open(os.path.join(here, "instructions.json"), "w") as f:
            json.dump({"path": path, "mode": os.stat(path).st_mode & 0o777}, f)
if args[:1] == ["exec"]:
    prompt = sys.stdin.buffer.read().decode("utf-8")
    with open(os.path.join(here, "stdin.txt"), "w", encoding="utf-8") as f:
        f.write(prompt)
with open(os.path.join(here, "plan.json")) as f:
    plan = json.load(f)
for step in plan:
    if "out" in step:
        sys.stdout.write(step["out"])
        sys.stdout.flush()
    elif "err" in step:
        sys.stderr.write(step["err"])
        sys.stderr.flush()
    elif "pid_file" in step:
        with open(step["pid_file"], "w") as f:
            f.write(str(os.getpid()))
    elif "sleep" in step:
        time.sleep(step["sleep"])
    elif "exit" in step:
        sys.exit(step["exit"])
"""

ANSWER = json.dumps({"files": [{"path": "app/a.py", "content": "x = 1"}],
                     "pr_description": "ok"})


@pytest.fixture(autouse=True)
def temp_dir(monkeypatch, tmp_path):
    """Diretório temporário do sistema isolado: dá para conferir que nada sobrou nele."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def leftovers(folder):
    return sorted(p.name for p in folder.glob("esteira-codex-*"))


def write_plan(tmp_path, steps):
    (tmp_path / "plan.json").write_text(json.dumps(steps), encoding="utf-8")


def fake_codex(monkeypatch, tmp_path, steps):
    """CLI falso no lugar do binário: executa ``steps`` e devolve o workspace."""
    cli = tmp_path / "codex"
    cli.write_text(f"#!{sys.executable}\n{FAKE_CODEX}", encoding="utf-8")
    cli.chmod(0o755)
    write_plan(tmp_path, steps)
    monkeypatch.setattr(codex_cli, "codex_cli_path", lambda: str(cli))
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return repo


def out(event):
    return {"out": json.dumps(event) + "\n"}


def item(kind, item_type, item_id, **fields):
    return out({"type": kind, "item": {"id": item_id, "type": item_type, **fields}})


def command(item_id, cmd):
    return [item("item.started", "command_execution", item_id, command=cmd, status="in_progress"),
            item("item.completed", "command_execution", item_id, command=cmd, exit_code=0,
                 status="completed")]


def message(item_id, text):
    return item("item.completed", "agent_message", item_id, text=text)


def usage(**counts):
    return out({"type": "turn.completed", "usage": counts})


def make_request(repo, **fields):
    data = {"model": "default", "system_prompt": "BASE COGNITIVA",
            "user_message": "prompt do coder", "effort": "medium", "workspace": repo}
    data.update(fields)
    return AgentRequest(**data)


def run(request, seen=None):
    callback = seen.append if seen is not None else None
    return asyncio.run(codex_cli.run_agent_async(request, callback))


def kinds(activities, kind):
    return [a for a in activities if a.kind == kind]


def argv(tmp_path):
    return json.loads((tmp_path / "argv.json").read_text(encoding="utf-8"))


# ── argumentos ──
def test_argumentos_de_isolamento_na_ordem_exata():
    instructions = Path("/tmp/esteira-codex-abc.md")
    images = [Path("/repo/.esteira/attachments/tela.png"), Path("/repo/.esteira/attachments/b.jpg")]
    args = codex_cli._build_args("/opt/bin/codex", "gpt-5-codex", "high", instructions, images)
    assert args == [
        "/opt/bin/codex", "exec", "--image", str(images[0]), "--image", str(images[1]),
        "--json", "--sandbox", "read-only", "--ignore-user-config",
        "--ignore-rules", "--ephemeral", "--skip-git-repo-check", "-c", "project_doc_max_bytes=0",
        "-c", "model_instructions_file=" + json.dumps(str(instructions)),
        "--model", "gpt-5-codex", "-c", "model_reasoning_effort=high", "-"]
    assert args[args.index("--sandbox") + 1] == "read-only"
    assert args[-1] == "-"
    # --image aceita vários valores: depois de cada imagem tem de vir outra opção, nunca o "-".
    assert all(args[i + 2].startswith("--") for i, arg in enumerate(args) if arg == "--image")
    assert "--trust" not in args
    assert args[16].startswith('model_instructions_file="')       # string TOML entre aspas


@pytest.mark.parametrize("model, effort", [("default", "turbo"), ("", ""), ("default", "HIGH")])
def test_modelo_padrao_e_esforco_invalido_ficam_de_fora(model, effort):
    args = codex_cli._build_args("codex", model, effort, Path("/tmp/i.md"), [])
    assert "--model" not in args
    assert not any(arg.startswith("model_reasoning_effort") for arg in args)
    assert "--image" not in args and "--trust" not in args
    assert args[:2] == ["codex", "exec"] and args[-1] == "-"


# ── sucesso de ponta a ponta ──
def test_sucesso_de_ponta_a_ponta(monkeypatch, tmp_path, temp_dir):
    repo = fake_codex(monkeypatch, tmp_path, [
        out({"type": "thread.started", "thread_id": "t-1"}),
        out({"type": "turn.started"}),
        *command("c1", 'bash -lc "cat app/main.py"'),
        *command("c2", "rg -n foo app"),
        message("m1", "Vou ler o projeto"),
        message("m2", ANSWER),
        # O cache faz parte da entrada e o raciocínio, da saída: não somam de novo.
        usage(input_tokens=10, cached_input_tokens=5, output_tokens=20, reasoning_output_tokens=7),
    ])
    seen = []
    result = run(make_request(repo), seen)

    assert result.text == ANSWER
    assert (result.input_tokens, result.output_tokens) == (10, 20)
    assert [a.value for a in kinds(seen, "read")] == ["app/main.py"]
    assert [(a.value, a.tool, a.path) for a in kinds(seen, "search")] == [("foo", "rg", "app")]
    assert [a.value for a in kinds(seen, "text")] == ["Vou ler o projeto"]
    assert len(kinds(seen, "generating")) == 1
    assert [a.value for a in kinds(seen, "file")] == ["app/a.py"]
    assert kinds(seen, "command") == []
    assert len(kinds(seen, "event")) == 9

    assert (tmp_path / "stdin.txt").read_text(encoding="utf-8") == "prompt do coder"
    assert Path((tmp_path / "cwd.txt").read_text(encoding="utf-8")).resolve() == repo.resolve()
    instructions = (tmp_path / "instructions.txt").read_text(encoding="utf-8")
    assert instructions == "BASE COGNITIVA" + codex_cli._REPOSITORY_ACCESS
    meta = json.loads((tmp_path / "instructions.json").read_text(encoding="utf-8"))
    path = Path(meta["path"])
    assert meta["mode"] == 0o600
    assert path.parent.resolve() == temp_dir.resolve()
    assert not path.resolve().is_relative_to(repo.resolve())
    assert not path.exists() and leftovers(temp_dir) == []
    args = argv(tmp_path)
    assert args[args.index("--sandbox") + 1] == "read-only" and "--trust" not in args
    assert args[-1] == "-" and "prompt do coder" not in json.dumps(args)


def test_comando_sai_uma_vez_por_item():
    parser = codex_cli.CodexEventParser()
    completed_only = parser.feed({"type": "item.completed", "item": {
        "id": "c9", "type": "command_execution", "command": "npm test"}})
    assert completed_only == [Activity("event"), Activity("command", "npm test")]
    started = parser.feed({"type": "item.started", "item": {
        "id": "c8", "type": "command_execution", "command": "ls"}})
    assert started == [Activity("event"), Activity("search", ".", tool="ls")]
    again = parser.feed({"type": "item.completed", "item": {
        "id": "c8", "type": "command_execution", "command": "ls"}})
    assert again == [Activity("event")]


# ── tolerância ──
def test_eventos_desconhecidos_e_campos_tolerantes(monkeypatch, tmp_path):
    events = [
        {"type": "thread.started"},
        {"type": "tipo.novo", "dado": [1, 2]},
        {"type": "item.completed", "item": {"id": "z1", "type": "coisa_nova", "x": 1}},
        {"type": "item.started", "item": "nao e dict"},
        {"type": "item.completed", "item": {"id": "c1", "type": "command_execution",
                                             "command": ["bash", "-lc", "grep -rn x ."]}},
        {"type": "item.completed", "item": {"id": "c2", "type": "command_execution"}},
        {"type": "item.completed", "item": {"id": "c3", "type": "command_execution",
                                             "command": 42}},
        {"type": "item.completed", "item": {"id": "m0", "type": "agent_message",
                                             "text": {"a": 1}}},
        {"type": "item.completed", "item": {"id": "m1", "item_type": "agent_message",
                                             "text": ANSWER}},
        {"type": "turn.completed", "usage": "nao e dict"},
        {"type": "turn.completed", "usage": {"input_tokens": "abc", "output_tokens": 3}},
        {"type": 7},
    ]
    steps = [out(event) for event in events]
    steps.insert(2, {"out": "isto nao e json\n"})
    steps.insert(3, {"out": "[1, 2]\n"})
    repo = fake_codex(monkeypatch, tmp_path, steps)
    seen = []
    result = run(make_request(repo), seen)

    assert result.text == ANSWER
    assert (result.input_tokens, result.output_tokens) == (0, 3)
    assert len(kinds(seen, "event")) == len(events)          # as linhas inválidas não contam
    assert [(a.value, a.tool, a.path) for a in kinds(seen, "search")] == [("x", "grep", ".")]
    assert [a.value for a in kinds(seen, "command")] == ["", ""]
    assert kinds(seen, "text") == [] and kinds(seen, "read") == []


@pytest.mark.parametrize("event", [
    {"type": "tipo.novo"},
    {"type": "thread.started", "thread_id": "t"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "reasoning", "text": "pensando"}},
    {"type": "item.completed", "item": {"type": "file_change"}},
    {"type": "item.completed", "item": {"type": "mcp_tool_call"}},
    {"type": "item.completed", "item": {"type": "web_search", "query": "x"}},
    {"type": "item.completed", "item": {"type": "desconhecido"}},
    {"type": "item.completed", "item": None},
    {"type": "item.started", "item": {"type": "agent_message", "text": "parcial"}},
    {"type": "error", "message": 5},
    {"type": None},
])
def test_parser_desconhecidos_geram_so_evento(event):
    parser = codex_cli.CodexEventParser()
    assert parser.feed(event) == [Activity("event")]
    assert parser.last_message is None and parser.failure == ""


def test_parser_ignora_o_que_nao_e_dict():
    parser = codex_cli.CodexEventParser()
    assert parser.feed(["x"]) == [] and parser.feed(None) == [] and parser.feed("x") == []


def test_parser_soma_tokens_entre_turnos_e_le_as_falhas():
    parser = codex_cli.CodexEventParser()
    parser.feed({"type": "turn.completed", "usage": {
        "input_tokens": 5, "cached_input_tokens": 2, "output_tokens": 6,
        "reasoning_output_tokens": 4}})
    parser.feed({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 20}})
    assert (parser.input_tokens, parser.output_tokens) == (15, 26)
    parser.feed({"type": "error", "message": "reconectando"})
    assert parser.failure == "reconectando" and parser.turn_failed is False
    parser.feed({"type": "turn.failed", "error": "falhou como texto"})
    assert parser.failure == "falhou como texto" and parser.turn_failed is True


# ── leitura dos comandos ──
@pytest.mark.parametrize("cmd, expected", [
    ("cat app/main.py", Activity("read", "app/main.py")),
    ("cat -n app/x.py", Activity("read", "app/x.py")),
    ("sed -n '1,80p' app/main.py", Activity("read", "app/main.py")),
    ("sed -n 1,5p a.py | nl", Activity("read", "a.py")),
    ("rg -n 'def main' app", Activity("search", "def main", tool="rg", path="app")),
    ("rg foo", Activity("search", "foo", tool="rg", path="")),
    ("rg -g '*.py' foo src", Activity("search", "foo", tool="rg", path="src")),
    ("grep -rn TODO .", Activity("search", "TODO", tool="grep", path=".")),
    ("grep -rn -e foo src", Activity("search", "foo", tool="grep", path="src")),
    ("ls", Activity("search", ".", tool="ls")),
    ("ls -la app", Activity("search", "app", tool="ls")),
    ("find . -name '*.py'", Activity("search", "*.py", tool="find", path=".")),
    ("find app -type f", Activity("search", "app", tool="find", path="app")),
    ('bash -lc "cat app/main.py"', Activity("read", "app/main.py")),
    ("/bin/bash -c 'rg -n foo app && echo fim'", Activity("search", "foo", tool="rg", path="app")),
    (["bash", "-lc", "grep -rn x ."], Activity("search", "x", tool="grep", path=".")),
    (["/bin/zsh", "-c", "ls src"], Activity("search", "src", tool="ls")),
    (["npm", "run", "build"], Activity("command", "npm run build")),
    (["bash", "-lc"], Activity("command", "bash -lc")),
    ("npm test", Activity("command", "npm test")),
    ("cat", Activity("command", "cat")),
    ("sed -i s/a/b/ x.py", Activity("command", "sed -i s/a/b/ x.py")),
    ("echo 'aberto", Activity("command", "echo 'aberto")),
    ('bash -lc "echo \'oi"', Activity("command", "echo 'oi")),
    (42, Activity("command", "")),
    (None, Activity("command", "")),
])
def test_describe_command(cmd, expected):
    assert codex_cli.describe_command(cmd) == expected


# ── erros ──
@pytest.mark.parametrize("stderr, kind", [
    ("You've hit your usage limit. Try again later.\n", RateLimitError),
    ("Not logged in. Run codex login\n", AuthError),
])
def test_falha_com_stderr_e_classificada(monkeypatch, tmp_path, stderr, kind):
    repo = fake_codex(monkeypatch, tmp_path, [{"err": stderr}, {"exit": 1}])
    with pytest.raises(kind) as err:
        run(make_request(repo))
    if kind is RateLimitError:
        assert err.value.retryable is True
        assert str(err.value).startswith("Codex: limite do plano atingido.")
        assert "usage limit" in str(err.value)
        assert HINT_RATE_LIMIT in str(err.value)
        assert str(err.value).endswith(HINT_RATE_LIMIT)
    else:
        assert err.value.retryable is False
        assert str(err.value) == codex_cli._NO_LOGIN


def test_falha_desconhecida_traz_o_comeco_do_detalhe(monkeypatch, tmp_path, temp_dir):
    detail = "falha estranha do processo " + "z" * 1000
    repo = fake_codex(monkeypatch, tmp_path, [{"err": detail}, {"exit": 3}])
    with pytest.raises(PermanentError) as err:
        run(make_request(repo))
    message = str(err.value)
    assert type(err.value) is PermanentError and err.value.retryable is False
    assert message.startswith("CLI do Codex falhou: falha estranha do processo")
    assert len(message) <= len("CLI do Codex falhou: ") + 300 + len(codex_cli._HINT_FAILED) + 2
    assert message.endswith(codex_cli._HINT_FAILED)
    assert leftovers(temp_dir) == []


def test_turno_com_falha_cita_o_modelo_e_leva_os_tokens(monkeypatch, tmp_path):
    repo = fake_codex(monkeypatch, tmp_path, [
        out({"type": "turn.started"}),
        usage(input_tokens=4, cached_input_tokens=1, output_tokens=6),
        out({"type": "turn.failed",
             "error": {"message": "model_not_found: The model 'xyz' does not exist"}}),
        {"exit": 1},
    ])
    with pytest.raises(PermanentError) as err:
        run(make_request(repo, model="xyz"))
    assert "não reconhece o modelo 'xyz'" in str(err.value)
    assert (err.value.input_tokens, err.value.output_tokens) == (4, 6)
    args = argv(tmp_path)
    assert args[args.index("--model") + 1] == "xyz"


def test_turn_failed_com_codigo_zero_tambem_e_falha(monkeypatch, tmp_path):
    repo = fake_codex(monkeypatch, tmp_path, [
        message("m1", ANSWER),
        out({"type": "turn.failed", "error": {"message": "quota exceeded"}}),
    ])
    with pytest.raises(RateLimitError):
        run(make_request(repo))


def test_erro_recuperado_com_resposta_conta_como_sucesso(monkeypatch, tmp_path):
    repo = fake_codex(monkeypatch, tmp_path, [
        out({"type": "error", "message": "stream disconnected, retrying"}),
        message("m1", ANSWER),
        usage(input_tokens=2, output_tokens=3),
    ])
    result = run(make_request(repo))
    assert result == AgentResult(ANSWER, 2, 3)


def test_codigo_zero_sem_resposta(monkeypatch, tmp_path):
    repo = fake_codex(monkeypatch, tmp_path, [
        out({"type": "thread.started"}),
        usage(input_tokens=1, output_tokens=2),
    ])
    with pytest.raises(PermanentError, match="terminou sem resposta") as err:
        run(make_request(repo))
    assert (err.value.input_tokens, err.value.output_tokens) == (1, 2)
    assert str(err.value) == codex_cli._NO_RESPONSE
    assert "Tentar de novo" in str(err.value)


@pytest.mark.parametrize("detail, kind", [
    ("rate limit reached", RateLimitError),
    ("429 Too Many Requests", RateLimitError),
    ("quota exceeded", RateLimitError),
    ("401 Unauthorized", AuthError),
    ("refresh token expired", AuthError),
    ("Invalid API key", AuthError),
    ("unknown model gpt-9", PermanentError),
    ("The model 'gpt-9' is not supported", PermanentError),
    ("algo deu errado", PermanentError),
])
def test_classifica_os_erros_do_codex(detail, kind):
    err = codex_cli.classify_codex_error(detail, "gpt-9")
    assert type(err) is kind
    if kind is PermanentError and "model" in detail:
        assert "não reconhece o modelo 'gpt-9'" in str(err)
    if detail == "algo deu errado":
        assert str(err) == "CLI do Codex falhou: algo deu errado. " + codex_cli._HINT_FAILED
        assert str(err) == with_hint("CLI do Codex falhou: algo deu errado",
                                     codex_cli._HINT_FAILED)
    if kind is RateLimitError:
        assert str(err).endswith(HINT_RATE_LIMIT)


def test_limite_sem_detalhe_nao_tem_ponto_duplo():
    err = codex_cli.classify_codex_error("", "default", context="usage limit")
    assert isinstance(err, RateLimitError)
    assert str(err) == "Codex: limite do plano atingido. " + HINT_RATE_LIMIT
    assert ".." not in str(err)


def test_mensagens_do_codex_dizem_o_comando():
    assert "codex login" in codex_cli._NO_LOGIN
    assert "codex login" in codex_cli._NO_ANSWER
    assert "codex login status" in codex_cli._NO_ANSWER
    assert "terminal do servidor" in codex_cli._NO_LOGIN
    assert "terminal do servidor" in codex_cli._NO_ANSWER
    assert "codex login status" in codex_cli._HINT_FAILED
    assert "npm install -g @openai/codex" in codex_cli._NOT_INSTALLED


# ── CLI ausente e workspace ──
def test_cli_ausente(monkeypatch, tmp_path, temp_dir):
    monkeypatch.setattr(codex_cli, "codex_cli_path", lambda: None)
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(PermanentError) as err:
        run(make_request(repo))
    assert "npm install -g @openai/codex" in str(err.value) and "codex login" in str(err.value)
    assert leftovers(temp_dir) == []


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_binario_que_nao_inicia(monkeypatch, tmp_path, temp_dir, error):
    monkeypatch.setattr(codex_cli, "codex_cli_path", lambda: str(tmp_path / "codex"))

    async def failing(*args, **kwargs):
        raise error("sem binário")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", failing)
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(PermanentError) as err:
        run(make_request(repo))
    assert str(err.value) == codex_cli._NOT_INSTALLED
    assert "npm install -g @openai/codex" in str(err.value)
    assert leftovers(temp_dir) == []


def test_workspace_ausente_ou_apagado(monkeypatch, tmp_path, temp_dir):
    fake_codex(monkeypatch, tmp_path, [])
    for workspace in (None, tmp_path / "apagado"):
        with pytest.raises(PermanentError, match="não existe mais"):
            run(make_request(workspace))
    assert not (tmp_path / "argv.json").exists()
    assert leftovers(temp_dir) == []


# ── cancelamento ──
def test_cancelar_encerra_o_cli_e_apaga_as_instrucoes(monkeypatch, tmp_path, temp_dir):
    pid_file = tmp_path / "pid"
    repo = fake_codex(monkeypatch, tmp_path, [
        out({"type": "thread.started"}),
        {"pid_file": str(pid_file)},
        {"sleep": 60},
    ])

    async def main():
        task = asyncio.create_task(codex_cli.run_agent_async(make_request(repo)))
        for _ in range(1000):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            await asyncio.sleep(0.01)
        pid = int(pid_file.read_text())
        meta = json.loads((tmp_path / "instructions.json").read_text(encoding="utf-8"))
        path = Path(meta["path"])
        assert path.exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(250):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return path
            await asyncio.sleep(0.02)
        raise AssertionError("o CLI continuou rodando depois do cancelamento")

    path = asyncio.run(main())
    assert not path.exists() and leftovers(temp_dir) == []


# ── imagens ──
def test_so_as_imagens_que_existem_vao_com_image(monkeypatch, tmp_path):
    repo = fake_codex(monkeypatch, tmp_path, [message("m1", ANSWER),
                                              usage(input_tokens=1, output_tokens=1)])
    folder = repo / ".esteira" / "attachments"
    folder.mkdir(parents=True)
    existing = folder / "tela.png"
    existing.write_bytes(b"\x89PNG")
    missing = folder / "falta.jpg"
    assert run(make_request(repo, images=(existing, missing))).text == ANSWER
    args = argv(tmp_path)
    images = [args[i + 1] for i, arg in enumerate(args) if arg == "--image"]
    assert images == [str(existing)]
    assert args[args.index("--image") + 2] == "--json" and args[-1] == "-"


def test_imagem_com_virgula_vai_por_copia_apagada_no_fim(monkeypatch, tmp_path, temp_dir):
    repo = fake_codex(monkeypatch, tmp_path, [message("m1", ANSWER),
                                              usage(input_tokens=1, output_tokens=1)])
    image = repo / "tela, v2.png"
    image.write_bytes(b"\x89PNG")
    assert run(make_request(repo, images=(image,))).text == ANSWER
    args = argv(tmp_path)
    sent = args[args.index("--image") + 1]
    assert "," not in sent and sent.endswith(".png")
    assert not Path(sent).exists() and leftovers(temp_dir) == [] and image.exists()


# ── teste da conexão ──
def check():
    return asyncio.run(codex_cli.CodexCliProvider().test_connection(ConnectionConfig("codex_cli")))


def test_conexao_ok_roda_so_login_status(monkeypatch, tmp_path):
    fake_codex(monkeypatch, tmp_path, [])
    assert check() == ConnectionTestResult(True, "")
    assert argv(tmp_path) == ["login", "status"]
    assert not (tmp_path / "stdin.txt").exists()


def test_conexao_sem_login_nao_expoe_a_saida(monkeypatch, tmp_path):
    fake_codex(monkeypatch, tmp_path, [{"exit": 1}])
    assert check() == ConnectionTestResult(False, codex_cli._NO_LOGIN)

    write_plan(tmp_path, [{"out": "Logged in using ChatGPT SEGREDO\n"},
                          {"err": "SEGREDO no stderr\n"}, {"exit": 1}])
    result = check()
    assert result == ConnectionTestResult(False, codex_cli._NO_LOGIN)
    assert "SEGREDO" not in result.message and "SEGREDO" not in repr(result)
    assert "exec" not in argv(tmp_path)


def test_conexao_que_nao_responde_a_tempo(monkeypatch, tmp_path):
    fake_codex(monkeypatch, tmp_path, [{"sleep": 30}])
    monkeypatch.setattr(codex_cli, "_TEST_TIMEOUT_S", 0.3)
    assert check() == ConnectionTestResult(False, codex_cli._NO_ANSWER)


def test_conexao_sem_binario(monkeypatch):
    monkeypatch.setattr(codex_cli, "codex_cli_path", lambda: None)
    assert check() == ConnectionTestResult(False, codex_cli._NOT_INSTALLED)


# ── provedor ──
def test_provedor_modelos_e_flags():
    provider = codex_cli.CodexCliProvider()
    assert provider.kind == "codex_cli"
    assert provider.handles_format_correction is False and provider.handles_retries is False
    models = asyncio.run(provider.list_models(ConnectionConfig("codex_cli")))
    assert models == [ModelInfo("default")]


def test_provedor_repassa_o_pedido(monkeypatch, tmp_path):
    seen = {}

    async def fake_run(request, on_activity=None):
        seen.update(request=request, on_activity=on_activity)
        return AgentResult("pronto", 1, 2)
    monkeypatch.setattr(codex_cli, "run_agent_async", fake_run)

    def cb(act):
        pass
    request = make_request(tmp_path)
    result = asyncio.run(codex_cli.CodexCliProvider().run(request, cb))
    assert seen == {"request": request, "on_activity": cb}
    assert result.text == "pronto" and result.total_tokens == 3
