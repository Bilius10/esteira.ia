"""Provedor ollama (API nativa do Ollama) contra um servidor HTTP local.

O servidor (``FakeOllama``, stdlib, 127.0.0.1) responde ``GET /api/tags``, ``POST /api/show``
e ``POST /api/chat`` (NDJSON em pedaços) a partir de respostas roteiradas e grava cada pedido.
As ferramentas são as de verdade, num workspace temporário: nada sai da máquina.
"""
import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import app.config as app_config
from app.pipeline.llm import ollama, registry, tools
from app.pipeline.llm import transport as transport_mod
from app.pipeline.llm.base import AgentRequest, ConnectionConfig, ConnectionTestResult, ModelInfo
from app.pipeline.llm.errors import ContextFullError, PermanentError, RateLimitError, TransientError
from app.pipeline.llm.transport import HttpStatusError

MODEL = 'llama-teste:latest'
SYSTEM = 'instruções do agente'
MAIN_PY = 'VALOR = 4242\n'
CHAT = '/api/chat'
TAGS = '/api/tags'
SHOW = '/api/show'


# ── respostas roteiradas ──
def json_response(status, body, headers=None):
    return {'status': status, 'headers': dict(headers or {}), 'json': body}


def ndjson_response(*payloads, piece=13):
    """Resposta NDJSON em pedaços pequenos (linhas e UTF-8 partidos entre os pedaços)."""
    data = b''.join(json.dumps(payload, ensure_ascii=False).encode('utf-8') + b'\n'
                    for payload in payloads)
    return {'status': 200, 'headers': {},
            'chunks': [data[i:i + piece] for i in range(0, len(data), piece)]}


def message_line(content='', tool_calls=None):
    message = {'role': 'assistant', 'content': content}
    if tool_calls:
        message['tool_calls'] = list(tool_calls)
    return {'model': MODEL, 'message': message, 'done': False}


def done_line(reason='stop', prompt=10, output=5):
    return {'model': MODEL, 'message': {'role': 'assistant', 'content': ''}, 'done': True,
            'done_reason': reason, 'prompt_eval_count': prompt, 'eval_count': output}


def answer_response(text, prompt=10, output=5):
    half = len(text) // 2
    return ndjson_response(message_line(text[:half]), message_line(text[half:]),
                           done_line('stop', prompt, output))


def tool_call(name, arguments):
    return {'function': {'name': name, 'arguments': arguments}}


def read_response(path='app/main.py'):
    return ndjson_response(message_line(tool_calls=[tool_call('Read', {'file_path': path})]),
                           done_line())


def show_body(capabilities=('completion', 'tools'), context=131072):
    return {'capabilities': list(capabilities),
            'model_info': {'general.architecture': 'llama', 'llama.context_length': context},
            'details': {'family': 'llama'}}


def tag(name, size):
    return {'name': name, 'model': name, 'size': size, 'details': {'family': 'llama'}}


def tags_body(*entries):
    return {'models': list(entries)}


def _show_model(record):
    body = record['json'] or {}
    return body.get('model') or body.get('name')


# ── servidor local ──
class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def do_GET(self):
        self.server.fake.respond(self)

    def do_POST(self):
        self.server.fake.respond(self)

    def log_message(self, format, *args):
        pass


def _write(handler, response):
    try:
        handler.send_response(response['status'])
        for name, value in response.get('headers', {}).items():
            handler.send_header(name, value)
        handler.send_header('Connection', 'close')
        if 'chunks' not in response:
            data = json.dumps(response['json']).encode('utf-8')
            handler.send_header('Content-Type', 'application/json')
            handler.send_header('Content-Length', str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        handler.send_header('Content-Type', 'application/x-ndjson')
        handler.send_header('Transfer-Encoding', 'chunked')
        handler.end_headers()
        for piece in response['chunks']:
            handler.wfile.write(b'%x\r\n' % len(piece) + piece + b'\r\n')
            handler.wfile.flush()
        handler.wfile.write(b'0\r\n\r\n')
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass


class FakeOllama:
    """Imita o Ollama: respostas roteiradas por rota e o registro de cada pedido.

    ``tags``: respostas de ``GET /api/tags`` (a última se repete); ``shows``: resposta de
    ``POST /api/show`` por modelo (``default_show`` para os demais); ``chats``: respostas de
    ``POST /api/chat``, na ordem. ``chat_holds`` (uma por chamada) e ``chat_hold_s`` seguram o
    chat antes de responder; ``wait_for`` é um evento que cada chat espera (até 5 s).
    """

    def __init__(self):
        self.tags = [json_response(200, tags_body(tag(MODEL, 4_100_000_000)))]
        self.shows = {}
        self.default_show = json_response(200, show_body())
        self.show_hold_s = 0.0
        self.chats = []
        self.chat_holds = []
        self.chat_hold_s = 0.0
        self.wait_for = None
        self.gate_timeouts = 0
        self.chat_seen = threading.Event()
        self.active_chats = 0
        self.max_active_chats = 0
        self.requests = []
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.fake = self
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self):
        return f'http://127.0.0.1:{self._httpd.server_address[1]}'

    def posts(self, path=CHAT):
        return [r for r in self.requests if r['method'] == 'POST' and r['path'] == path]

    def chat_bodies(self):
        return [r['json'] for r in self.posts(CHAT)]

    def respond(self, handler):
        length = int(handler.headers.get('Content-Length') or 0)
        raw = handler.rfile.read(length) if length else b''
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        record = {'method': handler.command, 'path': handler.path.split('?')[0], 'json': body,
                  'headers': {name.lower(): value for name, value in handler.headers.items()}}
        with self._lock:
            self.requests.append(record)
            response = self._next(record)
            hold = None
            if record['path'] == CHAT and self.chat_holds:
                hold = self.chat_holds.pop(0)
        if record['path'] == CHAT:
            self._hold_chat(self.chat_hold_s if hold is None else hold)
        elif record['path'] == SHOW and self.show_hold_s:
            time.sleep(self.show_hold_s)
        _write(handler, response)

    def _hold_chat(self, hold):
        """Conta os chats simultâneos; o contador cai antes de a resposta sair."""
        with self._lock:
            self.active_chats += 1
            self.max_active_chats = max(self.max_active_chats, self.active_chats)
        self.chat_seen.set()
        try:
            if self.wait_for is not None and not self.wait_for.wait(5):
                with self._lock:
                    self.gate_timeouts += 1
            if hold:
                time.sleep(hold)
        finally:
            with self._lock:
                self.active_chats -= 1

    def _next(self, record):
        method, path = record['method'], record['path']
        if method == 'GET' and path == TAGS:
            return self.tags.pop(0) if len(self.tags) > 1 else self.tags[0]
        if method == 'POST' and path == SHOW:
            return self.shows.get(_show_model(record), self.default_show)
        if method == 'POST' and path == CHAT:
            if self.chats:
                return self.chats.pop(0)
            return json_response(400, {'error': 'chamada fora do roteiro'})
        return json_response(404, {'error': 'rota desconhecida'})

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


def _closed_url():
    """Endereço de uma porta local sem ninguém ouvindo."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    return f'http://127.0.0.1:{port}'


@pytest.fixture(autouse=True)
def _sem_proxy(monkeypatch):
    for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    monkeypatch.setenv('no_proxy', '127.0.0.1,localhost')


@pytest.fixture(autouse=True)
def _provedor_novo(monkeypatch):
    """Cada teste usa um provedor novo no registro: as filas de um não vazam para outro."""
    monkeypatch.setitem(registry._PROVIDERS, 'ollama', ollama.OllamaProvider())


@pytest.fixture(autouse=True)
def _retry_rapido(monkeypatch):
    monkeypatch.setattr(app_config.settings, 'retry_wait_s', 0)
    monkeypatch.setattr(app_config.settings, 'max_retries', 3)


@pytest.fixture
def fake():
    server = FakeOllama()
    yield server
    server.close()


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / 'ws'
    (root / 'app').mkdir(parents=True)
    (root / 'app' / 'main.py').write_text(MAIN_PY, encoding='utf-8')
    return root


def make_request(workspace, url, warnings=None, num_ctx=8192, **overrides):
    """Pedido da conexão ollama; ``warnings`` (lista) coleta os avisos da etapa."""
    fields = {'model': MODEL, 'system_prompt': SYSTEM, 'user_message': 'pergunta',
              'effort': 'medium', 'workspace': workspace,
              'connection': ConnectionConfig(kind='ollama', base_url=url, num_ctx=num_ctx),
              'on_warning': warnings.append if warnings is not None else None}
    fields.update(overrides)
    return AgentRequest(**fields)


def provider():
    return registry.get_provider('ollama')


def run(request):
    return asyncio.run(provider().run(request))


# ──────────────────────────── unitários (sem servidor) ────────────────────────────
def test_padroes_e_campos_novos():
    assert ollama.DEFAULT_BASE_URL == 'http://localhost:11434'
    assert ollama.DEFAULT_NUM_CTX == 32768
    assert ConnectionConfig('ollama').num_ctx is None
    assert ConnectionConfig('ollama', num_ctx=8192).num_ctx == 8192
    info = ModelInfo('x')
    assert info.size_bytes is None and info.supports_tools is None


def test_provedor_no_registro():
    current = provider()
    assert isinstance(current, ollama.OllamaProvider)
    assert current.kind == 'ollama'
    assert current.handles_retries is True and current.handles_format_correction is True


@pytest.mark.parametrize('url, expected', [
    ('http://h:1/', 'http://h:1'),
    ('  http://h:1  ', 'http://h:1'),
    ('http://localhost:11434', 'http://localhost:11434'),
    ('', 'http://localhost:11434'),
])
def test_normaliza_o_endereco(url, expected):
    assert ollama.normalize_base_url(url) == expected


def test_mensagem_de_ollama_fora_do_ar():
    url = 'http://h:1'
    message = ollama.not_running_message(url)
    assert message == 'O Ollama não está rodando em http://h:1. Inicie o Ollama e tente de novo.'
    err = ollama.OllamaNotRunningError(url)
    assert isinstance(err, TransientError) and err.retryable is True
    assert str(err) == message


@pytest.mark.parametrize('status, headers, kind', [
    (404, {}, PermanentError),
    (400, {}, PermanentError),
    (429, {'retry-after': '2'}, RateLimitError),
    (500, {}, TransientError),
    (503, {}, TransientError),
])
def test_classifica_os_erros_http(status, headers, kind):
    url = 'http://h:1'
    err = ollama.classify_http_error(HttpStatusError(status, headers, '{"error": "x"}'),
                                     model=MODEL, url=url)
    assert isinstance(err, kind)
    assert url in str(err)
    if kind is PermanentError:
        assert err.retryable is False
    if kind is TransientError:
        assert not isinstance(err, RateLimitError) and err.retryable is True
    if status == 404:
        assert MODEL in str(err) and 'não foi encontrado' in str(err)


def test_classifica_o_erro_no_meio_do_stream():
    permanent = ollama.classify_stream_error('model not found')
    assert isinstance(permanent, PermanentError)
    transient = ollama.classify_stream_error('erro interno do runner')
    assert isinstance(transient, TransientError)
    for err in (permanent, transient):
        assert 'no meio da resposta' in str(err)


# ──────────────────────────── transporte ────────────────────────────
def test_transporte_post_json_e_falha_de_conexao(fake):
    fake.shows[MODEL] = json_response(200, show_body(context=4096))
    data = asyncio.run(ollama._transport(fake.url).post_json(SHOW, {'model': MODEL}))
    assert data['model_info']['llama.context_length'] == 4096
    (record,) = fake.posts(SHOW)
    assert _show_model(record) == MODEL
    assert 'authorization' not in record['headers']

    assert issubclass(transport_mod.ConnectFailedError, TransientError)
    with pytest.raises(transport_mod.ConnectFailedError):
        asyncio.run(ollama._transport(_closed_url()).get_json(TAGS))


# ──────────────────────────── teste da conexão e modelos ────────────────────────────
def test_teste_da_conexao_conta_os_modelos(fake):
    fake.tags = [json_response(200, tags_body(tag('a:latest', 1), tag('b:latest', 2))),
                 json_response(200, tags_body(tag('a:latest', 1)))]
    config = ConnectionConfig('ollama', base_url=fake.url + '/')
    assert asyncio.run(provider().test_connection(config)) == ConnectionTestResult(
        True, 'Funcionando. 2 modelos instalados.')
    assert asyncio.run(provider().test_connection(config)) == ConnectionTestResult(
        True, 'Funcionando. 1 modelo instalado.')
    assert [r['path'] for r in fake.requests] == [TAGS, TAGS]
    assert fake.posts(CHAT) == []


def test_lista_os_modelos_com_tamanho_e_ferramentas(fake):
    fake.tags = [json_response(200, tags_body(tag(MODEL, 4_100_000_000),
                                              tag('semtools:latest', 900_000_000)))]
    fake.shows['semtools:latest'] = json_response(
        200, show_body(capabilities=('completion',), context=4096))
    models = asyncio.run(provider().list_models(ConnectionConfig('ollama', base_url=fake.url)))
    assert [m.name for m in models] == [MODEL, 'semtools:latest']
    assert [m.size_bytes for m in models] == [4_100_000_000, 900_000_000]
    assert [m.supports_tools for m in models] == [True, False]
    assert sorted(_show_model(r) for r in fake.posts(SHOW)) == sorted([MODEL, 'semtools:latest'])
    assert fake.posts(CHAT) == []


def test_lista_os_modelos_mesmo_com_detalhe_que_falha(fake):
    fake.tags = [json_response(200, tags_body(tag(MODEL, 10), tag('quebrado:latest', 20)))]
    fake.shows['quebrado:latest'] = json_response(500, {'error': 'falhou'})
    models = asyncio.run(provider().list_models(ConnectionConfig('ollama', base_url=fake.url)))
    assert [m.name for m in models] == [MODEL, 'quebrado:latest']
    assert models[0].supports_tools is True and models[1].supports_tools is None
    assert models[1].size_bytes == 20


def test_detalhes_dos_modelos_tem_tempo_maximo(fake, monkeypatch):
    monkeypatch.setattr(ollama, 'MODELS_DETAILS_BUDGET_S', 0.3)
    fake.show_hold_s = 2.0
    started = time.monotonic()
    models = asyncio.run(provider().list_models(ConnectionConfig('ollama', base_url=fake.url)))
    assert time.monotonic() - started < 1.5
    assert [m.name for m in models] == [MODEL]
    assert models[0].size_bytes == 4_100_000_000 and models[0].supports_tools is None


def test_ollama_fora_do_ar(ws, monkeypatch):
    monkeypatch.setattr(app_config.settings, 'max_retries', 1)
    url = _closed_url()
    expected = ollama.not_running_message(url)
    config = ConnectionConfig('ollama', base_url=url)
    try:
        result = asyncio.run(provider().test_connection(config))
    except ollama.OllamaNotRunningError as err:
        message = str(err)
    else:
        assert result.ok is False
        message = result.message
    assert message == expected

    with pytest.raises(ollama.OllamaNotRunningError) as raised:
        asyncio.run(provider().list_models(config))
    assert str(raised.value) == expected

    with pytest.raises(TransientError) as raised:
        run(make_request(ws, url))
    assert isinstance(raised.value, ollama.OllamaNotRunningError)
    assert url in str(raised.value)


# ──────────────────────────── execução ────────────────────────────
def test_resposta_simples_e_corpo_do_chat(fake, ws):
    fake.chats = [answer_response('pronto')]
    result = run(make_request(ws, fake.url, []))
    assert result.text == 'pronto' and result.total_tokens == 15
    (show,) = fake.posts(SHOW)
    assert _show_model(show) == MODEL
    (body,) = fake.chat_bodies()
    assert body['model'] == MODEL and body['stream'] is True
    assert body['options']['num_ctx'] == 8192 and body['options']['num_predict'] == -1
    assert body['keep_alive'] == ollama.KEEP_ALIVE
    first = body['messages'][0]
    assert first['role'] == 'system' and first['content'] == SYSTEM
    assert any(m['role'] == 'user' and 'pergunta' in m['content'] for m in body['messages'])
    names = {item['function']['name'] for item in body['tools']}
    assert names == {spec.name for spec in tools.TOOL_SPECS}
    for record in fake.requests:
        assert 'authorization' not in record['headers']


def test_ferramentas_ida_e_volta(fake, ws):
    fake.chats = [read_response(), answer_response('feito')]
    result = run(make_request(ws, fake.url))
    assert result.text == 'feito'
    first, second = fake.chat_bodies()
    assistant = [m for m in second['messages'] if m['role'] == 'assistant']
    assert assistant
    assert assistant[-1]['tool_calls'][0]['function'] == {
        'name': 'Read', 'arguments': {'file_path': 'app/main.py'}}
    (tool_message,) = [m for m in second['messages'] if m['role'] == 'tool']
    assert tool_message['tool_name'] == 'Read'
    assert 'VALOR = 4242' in tool_message['content']
    assert 'tool_call_id' not in tool_message
    assert second['tools'] == first['tools']


def test_erro_passageiro_no_meio_do_stream_repete(fake, ws):
    fake.chats = [ndjson_response(message_line('par'), {'error': 'erro interno do runner'}),
                  answer_response('pronto')]
    assert run(make_request(ws, fake.url)).text == 'pronto'
    assert len(fake.posts(CHAT)) == 2


def test_erro_definitivo_no_meio_do_stream_nao_repete(fake, ws):
    fake.chats = [ndjson_response({'error': 'model not found'}), answer_response('pronto')]
    with pytest.raises(PermanentError):
        run(make_request(ws, fake.url))
    assert len(fake.posts(CHAT)) == 1


def test_stream_sem_fim_repete(fake, ws):
    fake.chats = [ndjson_response(message_line('metade')), answer_response('pronto')]
    assert run(make_request(ws, fake.url)).text == 'pronto'
    assert len(fake.posts(CHAT)) == 2


@pytest.mark.parametrize('failure', [
    json_response(500, {'error': 'falhou'}),
    json_response(503, {'error': 'ocupado'}),
    json_response(429, {'error': 'ocupado'}, {'Retry-After': '0'}),
])
def test_erro_http_passageiro_no_chat_repete(fake, ws, failure):
    fake.chats = [failure, answer_response('pronto')]
    assert run(make_request(ws, fake.url)).text == 'pronto'
    assert len(fake.posts(CHAT)) == 2


def test_modelo_nao_encontrado_no_chat_e_definitivo(fake, ws):
    fake.chats = [json_response(404, {'error': 'model not found'}), answer_response('pronto')]
    with pytest.raises(PermanentError) as raised:
        run(make_request(ws, fake.url))
    assert MODEL in str(raised.value)
    assert not isinstance(raised.value, ContextFullError)
    assert len(fake.posts(CHAT)) == 1


def test_modelo_sem_ferramentas_roda_so_com_o_prompt(fake, ws):
    fake.shows[MODEL] = json_response(200, show_body(capabilities=('completion',)))
    fake.chats = [answer_response('só texto')]
    warnings = []
    assert run(make_request(ws, fake.url, warnings)).text == 'só texto'
    (body,) = fake.chat_bodies()
    assert 'tools' not in body
    assert any('não usa ferramentas' in warning for warning in warnings)


def test_modelo_nao_instalado_para_antes_do_chat(fake, ws):
    fake.shows[MODEL] = json_response(404, {'error': 'model not found'})
    with pytest.raises(PermanentError) as raised:
        run(make_request(ws, fake.url))
    assert 'não está instalado' in str(raised.value) and MODEL in str(raised.value)
    assert fake.posts(CHAT) == []


def test_detalhes_que_falham_viram_aviso(fake, ws):
    fake.shows[MODEL] = json_response(500, {'error': 'falhou'})
    fake.chats = [answer_response('pronto')]
    warnings = []
    assert run(make_request(ws, fake.url, warnings)).text == 'pronto'
    assert any('não foi possível ler os detalhes do modelo' in w for w in warnings)
    (body,) = fake.chat_bodies()
    assert body['tools']


def test_prompt_maior_que_o_contexto_para_antes_do_chat(fake, ws):
    request = make_request(ws, fake.url, num_ctx=2048, user_message='palavra ' * 20000)
    with pytest.raises(ContextFullError) as raised:
        run(request)
    assert 'contexto' in str(raised.value)
    assert fake.posts(CHAT) == []


# ──────────────────────────── fila por endereço ────────────────────────────
def test_mesmo_endereco_gera_uma_resposta_por_vez(fake, ws):
    fake.chats = [answer_response('pronto'), answer_response('pronto')]
    fake.chat_hold_s = 0.4
    first, second = [], []

    async def both():
        current = provider()
        return await asyncio.gather(current.run(make_request(ws, fake.url, first)),
                                    current.run(make_request(ws, fake.url, second)))
    results = asyncio.run(both())
    assert [result.text for result in results] == ['pronto', 'pronto']
    assert fake.max_active_chats == 1 and len(fake.posts(CHAT)) == 2
    assert any('aguarda a vez' in warning for warning in first + second)


def test_enderecos_diferentes_geram_em_paralelo(ws):
    one, two = FakeOllama(), FakeOllama()
    try:
        one.chats = [answer_response('um')]
        two.chats = [answer_response('dois')]
        one.wait_for, two.wait_for = two.chat_seen, one.chat_seen

        async def both():
            current = provider()
            return await asyncio.gather(current.run(make_request(ws, one.url)),
                                        current.run(make_request(ws, two.url)))
        results = asyncio.run(both())
    finally:
        one.close()
        two.close()
    assert [result.text for result in results] == ['um', 'dois']
    assert one.gate_timeouts == 0 and two.gate_timeouts == 0


def test_cancelar_libera_a_vez_do_proximo(fake, ws):
    fake.chats = [answer_response('nunca'), answer_response('pronto')]
    fake.chat_holds = [3.0, 0.0]

    async def go():
        current = provider()
        first = asyncio.create_task(current.run(make_request(ws, fake.url)))
        while not fake.chat_seen.is_set():
            await asyncio.sleep(0.01)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        return await asyncio.wait_for(current.run(make_request(ws, fake.url)), 2)
    assert asyncio.run(go()).text == 'pronto'
    assert len(fake.posts(CHAT)) == 2
