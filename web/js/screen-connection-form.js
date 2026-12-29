/**
 * Cadastro e edição de conexão (rotas ``#/conexoes/nova`` (``?modo=``) e
 * ``#/conexoes/:id/editar``).
 *
 * 'Salvar e testar' é o único botão cheio: ele grava e, em seguida, testa a conexão gravada.
 * Na edição, 'Testar a chave atual' testa a configuração salva sem salvar nada. A chave só
 * entra: o campo nunca recebe o valor salvo, é limpo depois de salvar e ao sair, e a chave
 * nunca fica em variável de módulo nem em atributo.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import {
  EDIT_NOTE, FAIL_DEFAULT, FIELD_INPUTS, KEY_HINT_CREATE, KEY_HINT_EDIT, MODES, MODE_ORDER,
  NOTES, OK_NOW, SAVED_BUT_FAILED, TESTED_SAVED_CONFIG, fallbackMeta, stateOf,
} from './connection-meta.js';
import { navigate } from './router.js';
import {
  clearAllFieldErrors, clearFieldError, el, field, setFieldError, showToast,
} from './utils.js';

let _root = null;
let _connId = null;
let _conn = null;
let _kinds = [];
let _nodes = null;
let _autoName = '';
let _leaving = false;
let _initial = null;

function _kindMeta(kind) {
  return _kinds.find((item) => item.kind === kind) || null;
}

function _currentMeta() {
  if (_connId && _conn) return _kindMeta(_conn.kind) || fallbackMeta(_conn);
  return _kindMeta(_nodes.kind.value);
}

function _state() {
  return JSON.stringify({
    kind: _nodes.kind.value,
    name: _nodes.name.value.trim(),
    key: _nodes.key.value ? 'nova' : '',
    baseUrl: _nodes.baseUrl.value.trim(),
    numCtx: _nodes.numCtx.value.trim(),
  });
}

function _dirty() {
  return _initial !== null && _state() !== _initial;
}

function _setState(text, cls) {
  _nodes.state.textContent = text;
  _nodes.state.className = cls ? `conn-state ${cls}` : 'conn-state';
}

function _setWarning(text) {
  _nodes.warn.textContent = text;
  _nodes.warn.hidden = !text;
}

function _showTestResult(result) {
  if (result.ok) _setState(result.message || OK_NOW, 'ok');
  else _setState(result.message || FAIL_DEFAULT, 'err');
}

function _showApiError(err) {
  const id = FIELD_INPUTS[err.field];
  const wrap = id ? _root.querySelector(`[data-field="${id}"]`) : null;
  if (wrap && !wrap.hidden) {
    setFieldError(_root, id, err.message);
    const control = wrap.querySelector('input, select');
    if (control) control.focus();
    return;
  }
  _setState(err.message, 'err');
}

/* ── passos do CLI ── */

async function _copy(text, codeEl) {
  try {
    if (!navigator.clipboard || !navigator.clipboard.writeText) throw new Error('sem área de transferência');
    await navigator.clipboard.writeText(text);
    showToast('Copiado');
  } catch {
    const range = document.createRange();
    range.selectNodeContents(codeEl);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }
}

function _stepItem(text, command) {
  const item = el('li', {}, document.createTextNode(text));
  if (command) {
    const code = el('code', { text: command });
    const copy = el('button', {
      type: 'button',
      class: 'btn text',
      'aria-label': `Copiar o comando ${command}`,
      text: 'Copiar',
    });
    copy.addEventListener('click', () => _copy(command, code));
    item.appendChild(el('div', { class: 'cmd' }, code, copy));
  }
  return item;
}

function _renderCliSteps(meta) {
  const list = _nodes.steps;
  const note = _nodes.cliNote;
  if (!meta || meta.mode !== 'cli') {
    list.replaceChildren();
    list.hidden = true;
    note.textContent = '';
    note.hidden = true;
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
  note.textContent = meta.cli_note || '';
  note.hidden = !meta.cli_note;
}

/* ── campos por tipo ── */

function _applyKind() {
  const meta = _currentMeta();
  const editing = Boolean(_connId);
  if (!editing && meta && (!_nodes.name.value.trim() || _nodes.name.value === _autoName)) {
    _nodes.name.value = meta.label;
    _autoName = meta.label;
  }
  _nodes.key.value = '';
  _nodes.key.placeholder = editing ? 'Deixe vazio para manter a chave atual' : 'Cole a chave aqui';
  _nodes.keyHint.textContent = editing ? KEY_HINT_EDIT : KEY_HINT_CREATE;
  _nodes.keyField.hidden = !(meta && meta.uses_key);
  _nodes.baseUrlField.hidden = !(meta && meta.uses_base_url);
  _nodes.numCtxField.hidden = !(meta && meta.uses_context);
  _nodes.kindLabel.textContent = meta && meta.mode === 'cli' ? 'Programa' : 'Provedor';
  if (!editing && meta) {
    if (meta.uses_base_url && meta.default_base_url && !_nodes.baseUrl.value.trim()) {
      _nodes.baseUrl.value = meta.default_base_url;
    }
    if (meta.uses_context && meta.default_num_ctx && !_nodes.numCtx.value.trim()) {
      _nodes.numCtx.value = String(meta.default_num_ctx);
    }
  }
  _renderCliSteps(meta);
  const note = meta ? NOTES[meta.mode] || '' : '';
  _nodes.note.innerHTML = note;   // texto fixo deste arquivo
  _nodes.note.hidden = !note;
  _nodes.editNote.hidden = !editing;
  _nodes.testSaved.hidden = !(editing && _conn && _conn.has_key !== false);
}

function _applyMode(mode) {
  const kinds = _kinds.filter((kind) => kind.mode === mode);
  _nodes.kind.replaceChildren(...kinds.map((kind) => el('option', { value: kind.kind, text: kind.label })));
  _nodes.kind.value = kinds.length ? kinds[0].kind : '';
  _nodes.kind.disabled = false;
  clearAllFieldErrors(_root);
  _applyKind();
}

function _renderModes(modes, selected) {
  const fieldset = _nodes.modes;
  const legend = el('legend', { class: 'lab', text: 'Como conectar' });
  const labels = modes.map((mode) => {
    const input = el('input', { type: 'radio', name: 'connMode', value: mode });
    input.checked = mode === selected;
    input.addEventListener('change', () => {
      if (input.checked) _applyMode(mode);
    });
    return el('label', {}, input,
      el('b', { text: MODES[mode].title }),
      el('small', { text: MODES[mode].hint }));
  });
  fieldset.replaceChildren(legend, ...labels);
  fieldset.style.gridTemplateColumns = `repeat(${Math.max(modes.length, 1)}, minmax(0, 1fr))`;
  fieldset.hidden = modes.length <= 1;
}

/* ── salvar e testar ── */

function _busy(active, text) {
  _nodes.submit.disabled = true;
  _nodes.testSaved.disabled = true;
  active.dataset.label = active.textContent;
  active.textContent = text;
}

function _free() {
  _nodes.submit.disabled = false;
  _nodes.testSaved.disabled = false;
  for (const button of [_nodes.submit, _nodes.testSaved]) {
    if (button.dataset.label) {
      button.textContent = button.dataset.label;
      delete button.dataset.label;
    }
  }
}

/** Há chave nova, endereço ou contexto diferentes ainda não salvos? O teste usa só o gravado. */
function _hasUnsavedConfig(conn) {
  const meta = _currentMeta();
  if (!meta) return false;
  if (meta.uses_key && _nodes.key.value.trim()) return true;
  if (meta.uses_base_url && _nodes.baseUrl.value.trim() !== (conn.base_url || '')) return true;
  const saved = conn.num_ctx === null || conn.num_ctx === undefined ? '' : String(conn.num_ctx);
  return Boolean(meta.uses_context && _nodes.numCtx.value.trim() !== saved);
}

/** Edição: testa a conexão gravada, sem salvar. */
async function _testSavedConfig() {
  if (!_conn) return;
  clearAllFieldErrors(_root);
  _setWarning('');
  const unsaved = _hasUnsavedConfig(_conn);
  _busy(_nodes.testSaved, 'Testando...');
  _setState('Testando a conexão...', '');
  let result;
  try {
    result = await api.testConnection(_conn.id);
  } catch (err) {
    result = { ok: false, message: err.message, connection: null };
  }
  if (!_root) return;
  _free();
  if (result.connection) _conn = result.connection;
  _showTestResult(result);
  if (unsaved) _setWarning(TESTED_SAVED_CONFIG);
}

async function _save() {
  clearAllFieldErrors(_root);
  _setWarning('');
  const meta = _currentMeta();
  if (!meta) {
    _setState('Escolha o tipo de conexão.', 'err');
    return;
  }
  const name = _nodes.name.value.trim();
  if (!name) {
    setFieldError(_root, 'cName', 'Informe o nome da conexão.');
    _nodes.name.focus();
    return;
  }
  const body = { name };
  if (!_connId) body.kind = meta.kind;
  if (meta.uses_base_url) body.base_url = _nodes.baseUrl.value.trim();
  if (meta.uses_context) {
    // Só dígitos vira número; outro texto vai como foi digitado, para o servidor responder
    // o erro no campo do contexto.
    const raw = _nodes.numCtx.value.trim();
    body.num_ctx = /^\d+$/.test(raw) ? Number(raw) : raw;
  }
  // Vazio na edição mantém a chave atual. A chave só passa do campo para o corpo.
  if (meta.uses_key && _nodes.key.value.trim()) body.api_key = _nodes.key.value.trim();

  _busy(_nodes.submit, 'Salvando...');
  let saved;
  try {
    saved = _connId
      ? await api.updateConnection(_connId, body)
      : await api.createConnection(body);
  } catch (err) {
    _free();
    _showApiError(err);
    return;
  } finally {
    delete body.api_key;
  }
  _nodes.key.value = '';
  _setState('Testando a conexão...', '');
  _nodes.submit.textContent = 'Testando...';

  let result;
  try {
    result = await api.testConnection(saved.id);
  } catch (err) {
    result = { ok: false, message: err.message, connection: saved };
  }
  const conn = result.connection || saved;
  if (!_root) return;
  _free();
  _conn = conn;
  _connId = conn.id;
  _initial = _state();
  if (result.ok) {
    showToast('Conexão salva e funcionando');
    _leaving = true;
    navigate('#/conexoes');
    return;
  }
  // Fica na tela, agora editando a conexão gravada.
  _applyKind();
  _showTestResult(result);
  _setWarning(SAVED_BUT_FAILED);
  _nodes.name.focus();
}

async function _remove() {
  if (!_conn) return;
  const ok = await confirmAction({
    title: 'Remover esta conexão?',
    text: `Remover ${_conn.name}? A chave salva também é apagada.`,
    confirmLabel: 'Remover conexão',
    tone: 'risk',
  });
  if (!ok) return;
  try {
    await api.deleteConnection(_conn.id);
    _leaving = true;
    showToast('Conexão removida');
    navigate('#/conexoes');
  } catch (err) {
    _setWarning('');
    _setState(err.message, 'err');
    if (Array.isArray(err.repos) && err.repos.length) {
      const list = el('ul');
      for (const repo of err.repos) {
        list.appendChild(el('li', {},
          el('a', { href: `#/repositorios/${repo.id}/editar`, text: repo.name })));
      }
      const box = el('div', { class: 'in-use' },
        el('span', { class: 'small', text: 'Usada por:' }), list);
      const previous = _nodes.zone.querySelector('.in-use');
      if (previous) previous.remove();
      _nodes.zone.appendChild(box);
    }
  }
}

/* ── tela ── */

function _build(root) {
  const editing = Boolean(_connId);
  const page = el('main', { class: 'page form' });
  const head = el('div', { class: 'stack tight' });
  head.appendChild(el('a', { class: 'back', href: '#/conexoes', text: 'Voltar às conexões' }));
  head.appendChild(el('h1', { text: editing ? 'Editar conexão' : 'Nova conexão' }));
  page.appendChild(head);

  const form = el('form', { novalidate: true });
  const modes = el('fieldset', { class: 'seg', hidden: true });
  form.appendChild(modes);

  const kind = el('select', { id: 'cKind' });
  const kindField = field('cKind', 'Provedor', kind);
  const kindLabel = kindField.querySelector('label');
  form.appendChild(kindField);

  const name = el('input', { type: 'text', id: 'cName', autocomplete: 'off' });
  form.appendChild(field('cName', 'Nome da conexão', name, {
    hint: 'É o nome que aparece nas tarefas.',
  }));

  const key = el('input', {
    type: 'password',
    id: 'cKey',
    autocomplete: 'new-password',
    autocapitalize: 'off',
    spellcheck: 'false',
  });
  const keyField = field('cKey', 'Chave de API', key, { hint: KEY_HINT_CREATE });
  keyField.hidden = true;
  const keyHint = keyField.querySelector('.h');
  form.appendChild(keyField);

  const baseUrl = el('input', {
    type: 'url', id: 'cBaseUrl', autocapitalize: 'off', spellcheck: 'false',
    placeholder: 'http://localhost:11434',
  });
  const baseUrlField = field('cBaseUrl', 'Endereço', baseUrl);
  baseUrlField.hidden = true;
  form.appendChild(baseUrlField);

  const numCtx = el('input', { type: 'text', inputmode: 'numeric', id: 'cNumCtx', autocomplete: 'off' });
  const numCtxField = field('cNumCtx', 'Tamanho do contexto (tokens)', numCtx, {
    hint: 'Quanto o modelo consegue ler de uma vez. Mais contexto usa mais memória; se ficar'
      + ' lento, diminua.',
  });
  numCtxField.hidden = true;
  form.appendChild(numCtxField);

  const steps = el('ol', { class: 'steps-cli', hidden: true });
  const cliNote = el('p', { class: 'note', hidden: true });
  const note = el('p', { class: 'note', hidden: true });
  const editNote = el('p', { class: 'note', hidden: true, text: EDIT_NOTE });
  form.append(steps, cliNote, note, editNote);

  const state = el('span', { class: 'conn-state', role: 'status', 'aria-live': 'polite' });
  const warn = el('p', { class: 'note bad', role: 'alert', hidden: true });
  form.append(el('div', { class: 'row' }, state), warn);

  const testSaved = el('button', {
    type: 'button',
    class: 'btn line',
    text: 'Testar a chave atual',
    hidden: !editing,
  });
  testSaved.addEventListener('click', _testSavedConfig);
  const submit = el('button', { type: 'submit', class: 'btn main big', text: 'Salvar e testar' });
  form.appendChild(el('div', { class: 'row between form-actions' },
    el('span'),
    el('div', { class: 'row' },
      el('a', { class: 'btn', href: '#/conexoes', text: 'Cancelar' }), testSaved, submit)));
  page.appendChild(form);

  const zone = el('div', { class: 'zone' });
  if (editing) {
    const remove = el('button', { type: 'button', class: 'btn risk', text: 'Remover conexão' });
    remove.addEventListener('click', _remove);
    zone.appendChild(remove);
  }
  page.appendChild(zone);
  root.appendChild(page);

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    _save();
  });
  kind.addEventListener('change', () => {
    clearAllFieldErrors(_root);
    _applyKind();
  });
  name.addEventListener('input', () => clearFieldError(_root, 'cName'));

  _nodes = {
    modes, kind, kindLabel, name, key, keyField, keyHint, baseUrl, baseUrlField, numCtx,
    numCtxField, steps, cliNote, note, editNote, state, warn, submit, testSaved, zone,
  };
}

export const connectionFormScreen = {
  async mount(root, params, query) {
    _root = root;
    _connId = params.id || null;
    _conn = null;
    _autoName = '';
    _leaving = false;
    _initial = null;
    document.title = `${_connId ? 'Editar conexão' : 'Nova conexão'} · Esteira Agêntica`;
    _build(root);
    try {
      const { kinds } = await api.fetchConnectionKinds();
      _kinds = Array.isArray(kinds) ? kinds : [];
    } catch (err) {
      _setState(`Erro ao carregar os tipos de conexão: ${err.message}`, 'err');
      return;
    }
    if (!_root) return;
    if (_connId) {
      try {
        const { connections } = await api.fetchConnections();
        _conn = (connections || []).find((conn) => String(conn.id) === String(_connId)) || null;
      } catch (err) {
        showToast(err.message);
      }
      if (!_conn) {
        showToast('Conexão não encontrada');
        navigate('#/conexoes');
        return;
      }
      const meta = _currentMeta();
      _nodes.kind.replaceChildren(el('option', {
        value: _conn.kind,
        text: _conn.kind_label || (meta ? meta.label : _conn.kind),
      }));
      _nodes.kind.value = _conn.kind;
      _nodes.kind.disabled = true;
      _nodes.name.value = _conn.name || '';
      _nodes.baseUrl.value = _conn.base_url || '';
      _nodes.numCtx.value = _conn.num_ctx === null || _conn.num_ctx === undefined
        ? '' : String(_conn.num_ctx);
      _applyKind();
      const current = stateOf(_conn, _kindMeta(_conn.kind));
      _setState(current.text, current.cls);
      _initial = _state();
      _nodes.name.focus();
      return;
    }
    const modes = MODE_ORDER.filter((mode) => _kinds.some((kind) => kind.mode === mode));
    if (!modes.length) {
      _setState('Nenhum tipo de conexão disponível nesta versão.', 'err');
      return;
    }
    const selected = modes.includes(query.modo) ? query.modo : modes[0];
    _renderModes(modes, selected);
    _applyMode(selected);
    _initial = _state();
    const focusEl = modes.length > 1
      ? _nodes.modes.querySelector('input:checked')
      : _nodes.kind;
    if (focusEl) focusEl.focus();
  },
  async canLeave() {
    if (_leaving || !_dirty()) return true;
    return confirmAction({
      title: 'Sair sem salvar?',
      text: 'As alterações desta conexão serão perdidas.',
      confirmLabel: 'Sair sem salvar',
      tone: 'risk',
    });
  },
  unmount() {
    if (_nodes) _nodes.key.value = '';
    _root = null;
    _nodes = null;
    _conn = null;
    _connId = null;
  },
};
