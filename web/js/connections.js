/**
 * Painel de conexões de LLM: lista (com a situação do último teste e o final da chave),
 * cadastro por modo (API, CLI ou local), edição, teste e remoção.
 *
 * * Os modos e os tipos vêm de ``GET /api/connections/kinds``: um provedor novo aparece
 *   sozinho, e um modo só é mostrado se houver tipo registrado para ele. Os campos do tipo
 *   (chave, endereço e tamanho do contexto) e os padrões (``default_base_url`` e
 *   ``default_num_ctx``) também vêm de lá, sem constantes fixas aqui.
 * * A observação do programa CLI (``cli_note``, ex.: o Codex lê o repositório executando
 *   comandos em um ambiente isolado) também vem de /kinds e entra só por ``textContent``,
 *   entre os passos do CLI e a linha de teste.
 * * Modo Ollama (``uses_context``): cadastro sem chave, com endereço e "Tamanho do contexto
 *   (tokens)" preenchidos com os padrões; a nota diz que o código não sai da máquina. A lista
 *   mostra ``endereço · contexto de N`` e o teste ok mostra a mensagem do servidor.
 * * A chave só entra: o campo é ``password`` com ``autocomplete=new-password``, nunca
 *   recebe o valor salvo, é limpo depois de salvar e ao fechar o painel, e a chave nunca é
 *   guardada em variável de módulo nem colocada em atributo.
 * * Depois de salvar, a conexão é testada. Dá para salvar mesmo com o teste falhando.
 * * O botão "Testar conexão" do formulário testa a conexão gravada, sem salvar, na edição.
 *   No cadastro, a API só testa conexões já gravadas: ele salva, testa e continua no
 *   formulário (agora em edição), com o resultado ao lado.
 * * Todo nome, rótulo e mensagem vindo do servidor entra só por ``textContent`` ou
 *   ``.value``; só as notas fixas deste arquivo usam ``innerHTML``.
 */
import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';
import { confirmAction } from './confirm-modal.js';
import { showToast } from './utils.js';

// Modos de conexão e a ordem em que aparecem.
const MODES = {
  api: { title: 'API', hint: 'paga por uso' },
  cli: { title: 'CLI', hint: 'sua assinatura' },
  local: { title: 'Ollama', hint: 'na sua máquina' },
};
const MODE_ORDER = ['api', 'cli', 'local'];

const TITLES = {
  list: 'Modelos e conexões',
  create: 'Nova conexão',
  edit: 'Editar conexão',
};

// Notas fixas por modo: texto deste arquivo, por isso podem ir em innerHTML.
const NOTES = {
  api: '<strong>O código do repositório será enviado a este provedor</strong>, e o uso é cobrado na sua conta dele.',
  cli: 'A esteira só abre o programa oficial, que você instalou e no qual já entrou. <strong>Ela não vê nem guarda o seu login.</strong> Valem os limites do seu plano e os termos do provedor.',
  local: 'Com o Ollama e o modelo na sua máquina, o código <strong>não é enviado a um provedor</strong>. Modelos pequenos podem não conseguir entregar tarefas grandes.',
};
const EDIT_NOTE = 'Dá para salvar mesmo com falha no teste. As tarefas desta conexão só iniciam depois que ela funcionar.';
const SAVED_BUT_FAILED = 'Conexão salva, mas o teste falhou. Corrija e salve de novo, ou feche para manter assim.';
const TESTED_SAVED_CONFIG = 'O teste usou a configuração salva. Salve para testar a nova chave, o novo endereço ou o novo contexto.';
const KEY_HINT_CREATE = 'Fica em um arquivo protegido neste computador, fora do banco e do repositório. Depois de salva, só os 4 últimos caracteres aparecem.';
const KEY_HINT_EDIT = 'A chave salva nunca volta para a tela. Para trocar, cole a nova.';
const TEST_LABEL = 'Testar conexão';
const TEST_TITLE_CREATE = 'Salva a conexão e faz o teste';
const TEST_TITLE_EDIT = 'Testa a conexão salva, sem salvar as mudanças';
const OK_NOW = 'Funcionando · testada agora';
const FAIL_DEFAULT = 'Falha ao testar a conexão.';
const NUMBER = new Intl.NumberFormat('pt-BR');

// Campo do erro devolvido pela API -> input do formulário.
const FIELD_INPUTS = { name: 'cName', api_key: 'cKey', base_url: 'cBaseUrl', kind: 'cKind', num_ctx: 'cNumCtx' };

let _containerEl = null;
let _onChanged = null;
let _open = false;
let _view = 'list';      // 'list' | 'create' | 'edit'
let _conn = null;        // conexão em edição (sem a chave: o servidor nunca a devolve)
let _kinds = null;       // tipos de /kinds, carregados uma vez
let _kindsPromise = null;
let _autoName = '';      // último nome preenchido automaticamente com o rótulo do tipo
let _seq = 0;            // muda a cada tela aberta: respostas de telas antigas são ignoradas
let _fromList = false;   // o formulário foi aberto a partir da lista do painel

function _el(id) {
  return _containerEl.querySelector(`#${id}`);
}

export function initConnections(containerEl, { onChanged } = {}) {
  _containerEl = containerEl;
  _onChanged = onChanged || null;
  containerEl.innerHTML = `
    <div class="modal-overlay conn-modal" id="connModal">
      <div class="new-task-drawer" id="connDrawer" role="dialog" aria-modal="true" aria-labelledby="connFormTitle">
        <div class="ntd-header">
          <div class="ntd-title" id="connFormTitle">Modelos e conexões</div>
          <button type="button" class="ntd-close" id="connClose" title="Fechar (Esc)" aria-label="Fechar">✕</button>
        </div>
        <div class="ntd-body">
          <div id="connListView">
            <ul class="repo-list" id="connList"></ul>
            <p class="repo-empty" id="connListEmpty" hidden>Nenhuma conexão cadastrada ainda.</p>
            <button type="button" class="action-btn primary" id="connListNew">+ Nova conexão</button>
          </div>
          <div id="connFormView" hidden>
            <fieldset class="seg" id="cModes" hidden><legend class="field-label">Como conectar</legend></fieldset>
            <div class="field">
              <label class="field-label" for="cKind" id="cKindLabel">Provedor</label>
              <select id="cKind"></select>
            </div>
            <div class="field">
              <label class="field-label" for="cName">Nome da conexão</label>
              <input type="text" id="cName" autocomplete="off" aria-describedby="cNameHint">
              <p class="field-hint" id="cNameHint">É o nome que aparece nas tarefas.</p>
            </div>
            <div class="field" id="cKeyField" hidden>
              <label class="field-label" for="cKey">Chave de API</label>
              <input type="password" id="cKey" autocomplete="new-password" autocapitalize="off" spellcheck="false" aria-describedby="cKeyHint">
              <p class="field-hint" id="cKeyHint"></p>
            </div>
            <div class="field" id="cBaseUrlField" hidden>
              <label class="field-label" for="cBaseUrl">Endereço</label>
              <input type="url" id="cBaseUrl" autocapitalize="off" spellcheck="false" placeholder="http://localhost:11434">
            </div>
            <div class="field" id="cNumCtxField" hidden>
              <label class="field-label" for="cNumCtx">Tamanho do contexto (tokens)</label>
              <input type="text" inputmode="numeric" id="cNumCtx" autocomplete="off" aria-describedby="cNumCtxHint">
              <p class="field-hint" id="cNumCtxHint">Quanto o modelo consegue ler de uma vez. Mais contexto usa mais memória; se ficar lento, diminua.</p>
            </div>
            <ol class="steps-cli" id="cSteps" hidden></ol>
            <p class="note" id="cCliNote" hidden></p>
            <div class="test-row">
              <button type="button" class="action-btn" id="cTest">${TEST_LABEL}</button>
              <span class="conn-state" id="cState" role="status"></span>
            </div>
            <p class="note" id="cWarn" role="alert" hidden></p>
            <p class="note" id="cNote" hidden></p>
            <p class="note" id="cEditNote" hidden>${EDIT_NOTE}</p>
          </div>
        </div>
        <div class="ntd-footer">
          <button type="button" class="action-btn danger" id="cRemove" hidden>Remover</button>
          <button type="button" class="btn-cancel" id="cCancel">Cancelar</button>
          <button type="button" class="btn-start" id="cSubmit">Salvar conexão</button>
        </div>
      </div>
    </div>
  `;

  _el('connClose').addEventListener('click', close);
  _el('cCancel').addEventListener('click', close);
  const overlay = _el('connModal');
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) close();
  });
  _el('connListNew').addEventListener('click', () => openConnectionCreate());
  _el('cKind').addEventListener('change', _applyKind);
  _el('cSubmit').addEventListener('click', _submit);
  _el('cTest').addEventListener('click', _onTestClick);
  _el('cRemove').addEventListener('click', _remove);
  for (const id of ['cName', 'cKey', 'cBaseUrl', 'cNumCtx']) {
    _el(id).addEventListener('keydown', (e) => {
      if (e.key !== 'Enter') return;
      e.preventDefault();
      _submit();
    });
  }
}

// ── abrir, alternar e fechar ──
function _openOverlay() {
  _el('connModal').classList.add('open');
  _open = true;
  overlayOpened(_hide);
}

/** Só esconde o painel (chamado pelo overlay.js no Esc e no Voltar). A chave digitada some. */
function _hide() {
  _el('connModal').classList.remove('open');
  _open = false;
  _seq += 1;
  _el('cKey').value = '';
  _clearErrors();
}

function close() {
  dismissOverlay(_hide);
}

function _show(view) {
  _view = view;
  const isList = view === 'list';
  _el('connListView').hidden = !isList;
  _el('connFormView').hidden = isList;
  _el('connFormTitle').textContent = TITLES[view];
  _el('cSubmit').hidden = isList;
  _el('cCancel').hidden = isList;
  _el('cRemove').hidden = view !== 'edit';
  _el('cSubmit').textContent = _submitLabel();
  _clearErrors();
  if (!_open) _openOverlay();   // trocar de tela com o painel aberto não empilha outro overlay
}

function _submitLabel() {
  return _view === 'edit' ? 'Salvar alterações' : 'Salvar conexão';
}

function _resetSubmit() {
  const btn = _el('cSubmit');
  btn.disabled = false;
  btn.textContent = _submitLabel();
}

function _resetTestButton() {
  const btn = _el('cTest');
  btn.disabled = false;
  btn.textContent = TEST_LABEL;
  btn.title = _view === 'edit' ? TEST_TITLE_EDIT : TEST_TITLE_CREATE;
}

function _resetButtons() {
  _resetSubmit();
  _resetTestButton();
}

/** Salvar e testar não rodam juntos: os dois botões ficam desabilitados durante a ação. */
function _setBusy(activeBtn, text) {
  _el('cSubmit').disabled = true;
  _el('cTest').disabled = true;
  activeBtn.textContent = text;
}

function _isBusy() {
  return _el('cSubmit').disabled || _el('cTest').disabled;
}

// ── mensagens ──
function _clearErrors() {
  _containerEl.querySelectorAll('.field.error').forEach(f => f.classList.remove('error'));
  _containerEl.querySelectorAll('.error-msg').forEach(m => m.remove());
}

function _showFooterError(text) {
  const footer = _containerEl.querySelector('.ntd-footer');
  let errEl = footer.querySelector('.error-msg');
  if (!errEl) {
    errEl = document.createElement('div');
    errEl.className = 'error-msg';
    errEl.setAttribute('role', 'alert');
    footer.prepend(errEl);
  }
  errEl.textContent = text;
}

function _fieldError(id, text) {
  const el = _el(id);
  const field = el.closest('.field');
  field.classList.add('error');
  field.querySelectorAll('.error-msg').forEach(m => m.remove());
  const errEl = document.createElement('div');
  errEl.className = 'error-msg';
  errEl.textContent = text;
  el.after(errEl);
}

/** Erro da API no campo certo (``e.field``); sem campo visível, no rodapé. */
function _showApiError(e) {
  const id = FIELD_INPUTS[e.field];
  const input = id ? _el(id) : null;
  if (input && !input.closest('.field').hidden) {
    _fieldError(id, e.message);
    input.focus();
  } else {
    _showFooterError(e.message);
  }
}

function _setState(text, cls) {
  const el = _el('cState');
  el.textContent = text;
  el.className = cls ? `conn-state ${cls}` : 'conn-state';
}

function _setWarning(text) {
  const el = _el('cWarn');
  el.textContent = text;
  el.hidden = !text;
}

/** Resultado de um teste feito no formulário, ao lado do botão (com a mensagem do servidor). */
function _showTestResult(result) {
  if (result.ok) _setState(result.message || OK_NOW, 'ok');
  else _setState(result.message || FAIL_DEFAULT, 'err');
}

// ── tipos ──
async function _loadKinds() {
  if (_kinds) return _kinds;
  if (!_kindsPromise) {
    _kindsPromise = api.fetchConnectionKinds()
      .then(({ kinds }) => {
        _kinds = Array.isArray(kinds) ? kinds : [];
        return _kinds;
      })
      .catch((e) => {
        _kindsPromise = null;   // tenta de novo na próxima vez
        throw e;
      });
  }
  return _kindsPromise;
}

function _kindMeta(kind) {
  return (_kinds || []).find(k => k.kind === kind) || null;
}

/** Metadados de uma conexão cujo tipo não está mais em /kinds (só para a edição). */
function _fallbackMeta(conn) {
  return {
    kind: conn.kind,
    label: conn.kind_label || conn.kind,
    mode: '',
    uses_key: Boolean(conn.has_key),
    uses_base_url: Boolean(conn.base_url),
    install_command: '',
    login_command: '',
    cli_note: '',
    uses_context: Boolean(conn.num_ctx),
    default_base_url: '',
    default_num_ctx: null,
  };
}

function _currentMeta() {
  if (_view === 'edit' && _conn) return _kindMeta(_conn.kind) || _fallbackMeta(_conn);
  return _kindMeta(_el('cKind').value);
}

// ── lista ──
function _relativeTime(at) {
  const secs = Math.max(0, Date.now() / 1000 - Number(at));
  if (secs < 60) return 'agora';
  const minutes = Math.floor(secs / 60);
  if (minutes < 60) return `há ${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `há ${hours} h`;
  const days = Math.floor(hours / 24);
  return days === 1 ? 'há 1 dia' : `há ${days} dias`;
}

/** 'Funcionando. 2 modelos instalados.' vira 'Funcionando · 2 modelos instalados'. */
function _compactMessage(text) {
  return String(text).split('. ').join(' · ').replace(/\.\s*$/, '');
}

/** Situação do último teste: ``{cls: 'ok' | 'err' | '', text}``. */
function _stateOf(conn) {
  const test = conn.last_test || {};
  if (test.ok === true) {
    const meta = _kindMeta(conn.kind);
    if (meta && meta.uses_context && test.message) {
      return { cls: 'ok', text: _compactMessage(test.message) };
    }
    return { cls: 'ok', text: test.at ? `Funcionando · testada ${_relativeTime(test.at)}` : 'Funcionando' };
  }
  if (test.ok === false) return { cls: 'err', text: test.message || 'O último teste falhou.' };
  return { cls: '', text: 'Ainda não testada' };
}

function _metaText(conn) {
  const meta = _kindMeta(conn.kind);
  if (meta && meta.uses_context) {
    const base = conn.base_url || meta.default_base_url || '';
    const size = Number(conn.num_ctx);
    if (Number.isFinite(size) && size > 0) return `${base} · contexto de ${NUMBER.format(size)}`;
    return base;
  }
  const parts = [];
  if (meta && MODES[meta.mode]) parts.push(MODES[meta.mode].title);
  parts.push(conn.kind_label || conn.kind);
  if (conn.has_key && conn.key_suffix) parts.push(`chave com final ${conn.key_suffix}`);
  return parts.join(' · ');
}

function _button(text, label) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'action-btn';
  btn.textContent = text;
  btn.setAttribute('aria-label', label);
  return btn;
}

function _connItem(conn) {
  const item = document.createElement('li');
  item.className = 'repo-item';
  const state = _stateOf(conn);
  const dot = document.createElement('span');
  dot.className = state.cls ? `conn-dot ${state.cls}` : 'conn-dot';
  dot.setAttribute('aria-hidden', 'true');
  const info = document.createElement('div');
  info.className = 'repo-item-info';
  const name = document.createElement('div');
  name.className = 'repo-item-name';
  name.textContent = conn.name;
  const meta = document.createElement('div');
  meta.className = 'repo-item-meta';
  meta.textContent = _metaText(conn);
  const stateEl = document.createElement('div');
  stateEl.className = state.cls ? `conn-state ${state.cls}` : 'conn-state';
  stateEl.textContent = state.text;
  info.append(name, meta, stateEl);
  const actions = document.createElement('div');
  actions.className = 'conn-item-actions';
  const testBtn = _button('Testar', `Testar ${conn.name}`);
  testBtn.addEventListener('click', () => _testFromList(conn, testBtn, item));
  const editBtn = _button('Editar', `Editar ${conn.name}`);
  editBtn.addEventListener('click', () => openConnectionEdit(conn));
  actions.append(testBtn, editBtn);
  item.append(dot, info, actions);
  return item;
}

async function _testFromList(conn, button, item) {
  const hadFocus = document.activeElement === button;
  button.disabled = true;
  button.textContent = 'Testando...';
  let result;
  try {
    result = await api.testConnection(conn.id);
  } catch (e) {
    button.disabled = false;
    button.textContent = 'Testar';
    _showFooterError(e.message);
    return;
  }
  const updated = result.connection || conn;
  if (item.isConnected) {
    const fresh = _connItem(updated);
    item.replaceWith(fresh);
    if (hadFocus) fresh.querySelector('.conn-item-actions .action-btn')?.focus();
  }
  _onChanged?.(updated, 'tested');
}

async function _renderList() {
  const seq = _seq;
  try {
    await _loadKinds().catch(() => null);   // sem os tipos, a lista sai sem o rótulo do modo
    const { connections } = await api.fetchConnections();
    if (seq !== _seq || _view !== 'list') return;
    const items = connections || [];
    _el('connList').replaceChildren(...items.map(_connItem));
    _el('connListEmpty').hidden = items.length > 0;
  } catch (e) {
    if (seq !== _seq) return;
    _showFooterError(`Erro ao carregar conexões: ${e.message}`);
  }
}

export function openConnectionList() {
  _seq += 1;
  _conn = null;
  _fromList = false;
  _el('cKey').value = '';
  _show('list');
  _renderList();
  _el('connListNew').focus();
}

// ── formulário ──
function _resetForm() {
  _clearErrors();
  _setWarning('');
  _setState('', '');
  _resetButtons();
  _el('cName').value = '';
  _el('cKey').value = '';
  _el('cBaseUrl').value = '';
  _el('cNumCtx').value = '';
  _autoName = '';
  const select = _el('cKind');
  select.replaceChildren();
  select.disabled = false;
  _el('cModes').hidden = true;
  _el('cKeyField').hidden = true;
  _el('cBaseUrlField').hidden = true;
  _el('cNumCtxField').hidden = true;
  _el('cSteps').hidden = true;
  _el('cCliNote').textContent = '';
  _el('cCliNote').hidden = true;
  _el('cNote').hidden = true;
  _el('cEditNote').hidden = true;
}

/** Um radio por modo presente nos tipos. O grupo some quando há um modo só. */
function _renderModes(modes, selected) {
  const fieldset = _el('cModes');
  const legend = fieldset.querySelector('legend');
  const labels = modes.map((mode) => {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.type = 'radio';
    input.name = 'connMode';
    input.value = mode;
    input.checked = mode === selected;
    input.addEventListener('change', () => {
      if (input.checked) _applyMode(mode);
    });
    const title = document.createElement('b');
    title.textContent = MODES[mode].title;
    const hint = document.createElement('small');
    hint.textContent = MODES[mode].hint;
    label.append(input, title, hint);
    return label;
  });
  fieldset.replaceChildren(legend, ...labels);
  fieldset.style.gridTemplateColumns = `repeat(${Math.max(modes.length, 1)}, minmax(0, 1fr))`;
  fieldset.hidden = modes.length <= 1;
}

/** Preenche o select com os tipos do modo e ajusta os campos ao tipo escolhido. */
function _applyMode(mode) {
  const kinds = (_kinds || []).filter(k => k.mode === mode);
  const select = _el('cKind');
  select.replaceChildren(...kinds.map((kind) => {
    const option = document.createElement('option');
    option.value = kind.kind;
    option.textContent = kind.label;
    return option;
  }));
  select.value = kinds.length ? kinds[0].kind : '';
  select.disabled = false;
  _el('cKindLabel').textContent = mode === 'cli' ? 'Programa' : 'Provedor';
  _clearErrors();
  _applyKind();
}

function _stepItem(text, command) {
  const item = document.createElement('li');
  item.append(document.createTextNode(text));
  if (command) {
    const box = document.createElement('div');
    box.className = 'cmd';
    const code = document.createElement('code');
    code.textContent = command;
    const copy = _button('Copiar', `Copiar o comando ${command}`);
    copy.addEventListener('click', () => _copy(command, code));
    box.append(code, copy);
    item.append(box);
  }
  return item;
}

/**
 * Passos do CLI: instalar e entrar só aparecem quando o comando existe. Depois dos passos vem
 * a observação do programa (``cli_note``), sempre por ``textContent``, porque vem do servidor.
 */
function _renderCliSteps(meta) {
  const list = _el('cSteps');
  const noteEl = _el('cCliNote');
  if (!meta || meta.mode !== 'cli') {
    list.replaceChildren();
    list.hidden = true;
    noteEl.textContent = '';
    noteEl.hidden = true;
    return;
  }
  const items = [];
  let n = 1;
  if (meta.install_command) {
    items.push(_stepItem(`${n}. Instale o programa, se ainda não tiver:`, meta.install_command));
    n += 1;
  }
  if (meta.login_command) {
    items.push(_stepItem(`${n}. Entre com a sua conta:`, meta.login_command));
    n += 1;
  }
  items.push(_stepItem(`${n}. Volte aqui e teste a conexão.`, ''));
  list.replaceChildren(...items);
  list.hidden = false;
  const note = meta && meta.mode === 'cli' ? (meta.cli_note || '') : '';
  noteEl.textContent = note;
  noteEl.hidden = !note;
}

async function _copy(text, codeEl) {
  try {
    if (!navigator.clipboard || !navigator.clipboard.writeText) throw new Error('sem área de transferência');
    await navigator.clipboard.writeText(text);
    showToast('Copiado');
  } catch {
    // Sem acesso à área de transferência: deixa o comando selecionado para copiar à mão.
    const range = document.createRange();
    range.selectNodeContents(codeEl);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }
}

/** Mostra os campos do tipo escolhido (chave, endereço, contexto, passos do CLI e notas). */
function _applyKind() {
  const meta = _currentMeta();
  const editing = _view === 'edit';
  const name = _el('cName');
  if (!editing && meta && (!name.value.trim() || name.value === _autoName)) {
    name.value = meta.label;
    _autoName = meta.label;
  }
  const key = _el('cKey');
  key.value = '';   // nunca recebe a chave salva
  key.placeholder = editing ? 'Deixe vazio para manter a chave atual' : 'Cole a chave aqui';
  _el('cKeyHint').textContent = editing ? KEY_HINT_EDIT : KEY_HINT_CREATE;
  _el('cKeyField').hidden = !(meta && meta.uses_key);
  _el('cBaseUrlField').hidden = !(meta && meta.uses_base_url);
  _el('cNumCtxField').hidden = !(meta && meta.uses_context);
  if (!editing && meta) {
    // Padrões do tipo vindos de /kinds, só nos campos vazios.
    const baseUrl = _el('cBaseUrl');
    if (meta.uses_base_url && meta.default_base_url && !baseUrl.value.trim()) {
      baseUrl.value = meta.default_base_url;
    }
    const numCtx = _el('cNumCtx');
    if (meta.uses_context && meta.default_num_ctx && !numCtx.value.trim()) {
      numCtx.value = String(meta.default_num_ctx);
    }
  }
  _el('cTest').title = editing ? TEST_TITLE_EDIT : TEST_TITLE_CREATE;
  _renderCliSteps(meta);
  const note = meta ? NOTES[meta.mode] || '' : '';
  _el('cNote').innerHTML = note;   // texto fixo deste arquivo
  _el('cNote').hidden = !note;
  _el('cEditNote').hidden = !editing;
}

export async function openConnectionCreate(mode = null) {
  _fromList = _open && _view === 'list';
  _seq += 1;
  const seq = _seq;
  _conn = null;
  _show('create');
  _resetForm();
  let kinds;
  try {
    kinds = await _loadKinds();
  } catch (e) {
    if (seq === _seq) _showFooterError(`Erro ao carregar os tipos de conexão: ${e.message}`);
    return;
  }
  if (seq !== _seq) return;   // outra tela foi aberta no meio
  const modes = MODE_ORDER.filter(m => kinds.some(k => k.mode === m));
  if (!modes.length) {
    _showFooterError('Nenhum tipo de conexão disponível nesta versão.');
    return;
  }
  const selected = modes.includes(mode) ? mode : modes[0];
  _renderModes(modes, selected);
  _applyMode(selected);
  const focusEl = modes.length > 1 ? _el('cModes').querySelector('input:checked') : _el('cKind');
  focusEl?.focus();
}

/** Preenche o formulário de edição. O tipo fica bloqueado e a chave, sempre vazia. */
function _fillEdit(conn) {
  const meta = _currentMeta();
  _el('cModes').hidden = true;
  const select = _el('cKind');
  const option = document.createElement('option');
  option.value = conn.kind;
  option.textContent = conn.kind_label || meta.label;
  select.replaceChildren(option);
  select.value = conn.kind;
  select.disabled = true;
  _el('cKindLabel').textContent = meta.mode === 'cli' ? 'Programa' : 'Provedor';
  _el('cName').value = conn.name || '';
  _autoName = '';
  _el('cBaseUrl').value = conn.base_url || '';
  _el('cNumCtx').value = conn.num_ctx === null || conn.num_ctx === undefined ? '' : String(conn.num_ctx);
  _applyKind();
  const state = _stateOf(conn);
  _setState(state.text, state.cls);
}

export async function openConnectionEdit(conn) {
  _fromList = _open && _view === 'list';
  _seq += 1;
  const seq = _seq;
  _conn = conn;
  _show('edit');
  _resetForm();
  try {
    await _loadKinds();
  } catch {
    // Sem os tipos, a edição usa o que a própria conexão informa.
  }
  if (seq !== _seq) return;
  _fillEdit(conn);
  _el('cName').focus();
}

// ── testar pelo formulário ──
function _onTestClick() {
  if (_view === 'edit' && _conn) _testSaved();
  else if (_view === 'create') _save({ stay: true });   // a API só testa conexões gravadas
}

/** Há chave nova, endereço ou contexto diferentes ainda não salvos? O teste usa só o gravado. */
function _hasUnsavedConfig(conn) {
  const meta = _currentMeta();
  if (!meta) return false;
  if (meta.uses_key && _el('cKey').value.trim()) return true;
  if (meta.uses_base_url && _el('cBaseUrl').value.trim() !== (conn.base_url || '')) return true;
  const saved = conn.num_ctx === null || conn.num_ctx === undefined ? '' : String(conn.num_ctx);
  return Boolean(meta.uses_context && _el('cNumCtx').value.trim() !== saved);
}

/** Edição: testa a conexão gravada, sem salvar, e mostra o resultado ao lado do botão. */
async function _testSaved() {
  const conn = _conn;
  if (!conn || _isBusy()) return;
  _clearErrors();
  _setWarning('');
  const unsaved = _hasUnsavedConfig(conn);
  const seq = _seq;
  _setBusy(_el('cTest'), 'Testando...');
  _setState('Testando a conexão...', '');
  let result;
  try {
    result = await api.testConnection(conn.id);
  } catch (e) {
    result = { ok: false, message: e.message, connection: null };
  }
  if (result.connection) _onChanged?.(result.connection, 'tested');
  if (seq !== _seq) return;   // outra tela foi aberta: ela já reiniciou os botões
  _resetButtons();
  if (result.connection) _conn = result.connection;
  _showTestResult(result);
  if (unsaved) _setWarning(TESTED_SAVED_CONFIG);
}

// ── salvar ──
async function _submit() {
  await _save({ stay: false });
}

/**
 * Salva (POST no cadastro, PUT na edição) e testa a conexão gravada.
 *
 * Com ``stay`` falso (botão Salvar), o teste ok fecha o formulário; com ``stay`` verdadeiro
 * (botão "Testar conexão" no cadastro), o formulário continua aberto, em edição, com o
 * resultado ao lado do botão. O teste com falha sempre deixa o formulário aberto.
 */
async function _save({ stay }) {
  _clearErrors();
  _setWarning('');
  const editing = _view === 'edit' ? _conn : null;
  if (_view !== 'create' && !editing) return;
  if (_isBusy()) return;
  const meta = _currentMeta();
  if (!meta) {
    _showFooterError('Escolha o tipo de conexão.');
    return;
  }
  const nameInput = _el('cName');
  const name = nameInput.value.trim();
  if (!name) {
    _fieldError('cName', 'Informe o nome da conexão.');
    nameInput.focus();
    return;
  }
  const body = { name };
  if (!editing) body.kind = meta.kind;
  if (meta.uses_base_url) body.base_url = _el('cBaseUrl').value.trim();
  if (meta.uses_context) {
    // Só dígitos vira número; outro texto vai como foi digitado, para o servidor responder
    // o erro no campo do contexto.
    const rawCtx = _el('cNumCtx').value.trim();
    body.num_ctx = /^\d+$/.test(rawCtx) ? Number(rawCtx) : rawCtx;
  }
  const keyInput = _el('cKey');
  // Vazio na edição mantém a chave atual. A chave só passa do campo para o corpo.
  if (meta.uses_key && keyInput.value.trim()) body.api_key = keyInput.value.trim();

  const seq = _seq;
  const activeBtn = stay ? _el('cTest') : _el('cSubmit');
  _setBusy(activeBtn, 'Salvando...');
  let saved;
  try {
    saved = editing
      ? await api.updateConnection(editing.id, body)
      : await api.createConnection(body);
  } catch (e) {
    if (seq === _seq) _showApiError(e);
    _resetButtons();
    return;
  } finally {
    delete body.api_key;
  }
  if (seq === _seq) {
    keyInput.value = '';
    _setState('Testando a conexão...', '');
    activeBtn.textContent = 'Testando...';
  }

  let result;
  try {
    result = await api.testConnection(saved.id);
  } catch (e) {
    result = { ok: false, message: e.message, connection: saved };
  }
  const conn = result.connection || saved;
  _onChanged?.(conn, editing ? 'updated' : 'created');
  _resetButtons();
  if (seq !== _seq) return;   // painel fechado ou em outra tela: só avisa quem usa as conexões

  if (result.ok && !stay) {
    showToast('Conexão salva e funcionando');
    if (_fromList) openConnectionList();
    else close();
    return;
  }
  // Fica no formulário, agora editando a conexão gravada.
  _conn = conn;
  if (_view !== 'edit') _show('edit');
  _fillEdit(conn);
  _resetButtons();
  _showTestResult(result);
  if (result.ok) {
    showToast('Conexão salva e funcionando');
    _el('cTest').focus();
  } else {
    _setWarning(SAVED_BUT_FAILED);
    _el('cName').focus();
  }
}

// ── remover ──
async function _remove() {
  const conn = _conn;
  if (!conn) return;
  const confirmed = await confirmAction({
    title: 'Remover conexão',
    text: `Remover ${conn.name}? A chave salva também é apagada.`,
    confirmLabel: 'Remover',
  });
  if (!confirmed) return;
  const btn = _el('cRemove');
  btn.disabled = true;
  try {
    await api.deleteConnection(conn.id);
    openConnectionList();
    _onChanged?.(conn, 'deleted');
  } catch (e) {
    // No 409, a mensagem do servidor já lista as tarefas e os repositórios que usam a conexão.
    _showFooterError(e.message);
  } finally {
    btn.disabled = false;
  }
}
