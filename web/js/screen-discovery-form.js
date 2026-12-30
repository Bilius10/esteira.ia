/**
 * Tela do formulário de descoberta (rota ``#/descobertas/nova``).
 *
 * Mesmo molde do formulário de tarefa: todo campo sai de ``field()`` e tem o próprio
 * ``span.errtxt``, o total fica ao lado do botão e sair com dados não salvos pede confirmação.
 * O envio é um caminho só — criar, anexar e iniciar —, e o id já criado fica guardado em
 * ``_createdId`` para que tentar de novo NÃO crie uma segunda descoberta.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { createModelCombo } from './model-combo.js';
import { navigate } from './router.js';
import {
  clearAllFieldErrors, clearFieldError, el, field, formatTokenInput, parseTokenCount,
  setFieldError, showToast,
} from './utils.js';

// Campo do servidor → campo da tela, para o erro cair no lugar certo.
const SERVER_FIELDS = {
  title: 'dTitle',
  description: 'dDesc',
  repo_id: 'dRepo',
  connection_id: 'dConn',
  model: 'dModel',
  token_budget: 'dBudget',
};
const BUDGET_INVALID = 'Informe um número inteiro de tokens maior que zero.';

let _root = null;
let _nodes = null;
let _repos = [];
let _limits = null;
let _pending = [];        // File[] escolhidos e ainda não enviados
let _initial = null;      // estado inicial, para saber se algo mudou
let _saving = false;
let _leaving = false;
let _createdId = null;    // descoberta já criada: a nova tentativa usa PUT

function _repoById(id) {
  if (id === null || id === undefined || id === '') return null;
  return _repos.find((repo) => String(repo.id) === String(id)) || null;
}

function _formatSize(bytes) {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

function _state() {
  return JSON.stringify({
    title: _nodes.title.value.trim(),
    description: _nodes.desc.value.trim(),
    repo: _nodes.repo.value,
    branch: _nodes.branch.value.trim(),
    conn: _nodes.conn.value,
    model: _nodes.combo.getValue().trim(),
    budget: _nodes.budget.value.trim(),
    files: _pending.map((file) => `${file.name}:${file.size}`),
  });
}

function _dirty() {
  return _nodes !== null && _initial !== null && _state() !== _initial;
}

/* ── anexos ── */

function _addFiles(fileList) {
  for (const file of fileList) {
    const repeated = _pending.some((f) => f.name === file.name && f.size === file.size);
    if (!repeated) _pending = [..._pending, file];
  }
}

function _fileItem(name, detail, onRemove) {
  const remove = el('button', {
    type: 'button',
    class: 'btn text',
    'aria-label': `Remover ${name}`,
    text: 'Remover',
  });
  remove.addEventListener('click', onRemove);
  return el('li', { class: 'att' },
    el('span', { class: 'att-name', title: name, text: name }),
    el('span', { class: 'small', text: detail }),
    remove);
}

function _paintFiles() {
  const list = _nodes.fileList;
  list.replaceChildren();
  for (const file of _pending) {
    list.appendChild(_fileItem(file.name, _formatSize(file.size), () => {
      _pending = _pending.filter((f) => f !== file);
      _paintFiles();
    }));
  }
}

/** Confere os limites do servidor antes de enviar. */
function _validateFiles() {
  clearFieldError(_root, 'dFiles');
  if (!_limits) return true;
  const tooBig = _pending.find((file) => file.size > _limits.max_file_bytes);
  const total = _pending.reduce((sum, file) => sum + file.size, 0);
  let message = '';
  if (_pending.length > _limits.max_files) message = `Máximo de ${_limits.max_files} anexo(s) por descoberta`;
  else if (tooBig) message = `${tooBig.name} passa do limite de ${_formatSize(_limits.max_file_bytes)} por arquivo`;
  else if (total > _limits.max_total_bytes) message = `Os anexos passam do limite total de ${_formatSize(_limits.max_total_bytes)}`;
  if (!message) return true;
  setFieldError(_root, 'dFiles', message);
  return false;
}

/* ── listas do servidor ── */

async function _loadRepos() {
  try {
    const { repos } = await api.fetchRepos();
    _repos = repos || [];
  } catch (err) {
    showToast(`Erro ao carregar repositórios: ${err.message}`);
    return;
  }
  if (!_nodes) return;
  const current = _nodes.repo.value;
  _nodes.repo.replaceChildren(
    el('option', { value: '', text: 'Sem repositório' }),
    ..._repos.map((repo) => el('option', { value: String(repo.id), text: repo.full_name })),
  );
  _nodes.repo.value = _repoById(current) ? String(current) : '';
}

async function _loadConnections() {
  let connections;
  try {
    ({ connections } = await api.fetchConnections());
  } catch (err) {
    showToast(`Erro ao carregar conexões: ${err.message}`);
    return;
  }
  if (!_nodes) return;
  const list = connections || [];
  _nodes.conn.replaceChildren(
    el('option', { value: '', text: list.length ? 'Escolha uma conexão' : 'Nenhuma conexão cadastrada' }),
    ...list.map((conn) => el('option', {
      value: String(conn.id),
      text: conn.name + (conn.last_test && conn.last_test.ok === false ? ' (com problema)' : ''),
    })),
  );
  _nodes.conn.disabled = list.length === 0;
}

/* ── validação e envio ── */

function _validate() {
  clearAllFieldErrors(_root);
  const bad = [];
  if (!_nodes.title.value.trim()) {
    setFieldError(_root, 'dTitle', 'O título é obrigatório');
    bad.push('dTitle');
  }
  if (!_nodes.desc.value.trim()) {
    setFieldError(_root, 'dDesc', 'Diga o que você quer entregar');
    bad.push('dDesc');
  }
  if (!_nodes.conn.value.trim()) {
    setFieldError(_root, 'dConn', _nodes.conn.options.length > 1
      ? 'Escolha uma conexão'
      : 'Cadastre uma conexão para começar a descoberta');
    bad.push('dConn');
  } else if (!_nodes.combo.getValue().trim()) {
    setFieldError(_root, 'dModel', 'Escolha ou digite o modelo');
    bad.push('dModel');
  }
  if (_nodes.budget.value.trim() && parseTokenCount(_nodes.budget.value) === null) {
    setFieldError(_root, 'dBudget', BUDGET_INVALID);
    bad.push('dBudget');
  }
  if (!_validateFiles()) bad.push('dFiles');

  const total = _nodes.errorTotal;
  if (bad.length) {
    total.textContent = bad.length === 1
      ? 'Falta 1 campo para corrigir.'
      : `Faltam ${bad.length} campos para corrigir.`;
    total.hidden = false;
    const first = _root.querySelector(`[data-field="${CSS.escape(bad[0])}"]`);
    const control = first && first.querySelector('input, select, textarea');
    if (control && !control.disabled) control.focus();
    else if (first) first.scrollIntoView({ block: 'center' });
  } else {
    total.textContent = '';
    total.hidden = true;
  }
  return bad.length === 0;
}

function _collect() {
  const repoValue = _nodes.repo.value;
  const repo = _repoById(repoValue);
  return {
    title: _nodes.title.value.trim(),
    description: _nodes.desc.value.trim(),
    repo_id: repoValue ? Number(repoValue) : null,
    repo_url: (repo || {}).url || '',
    base_branch: _nodes.branch.value.trim(),
    connection_id: _nodes.conn.value,
    model: _nodes.combo.getValue().trim(),
    effort: 'medium',
    token_budget: parseTokenCount(_nodes.budget.value),
  };
}

function _showServerError(err) {
  const target = SERVER_FIELDS[err.field];
  if (target) setFieldError(_root, target, err.message);
  else showToast(`Erro: ${err.message}`);
  for (const item of err.errors || []) {
    const id = SERVER_FIELDS[item.field];
    if (id) setFieldError(_root, id, item.message);
  }
}

async function _submit() {
  if (_saving) return;
  _saving = true;
  _nodes.submit.disabled = true;
  const label = _nodes.submit.textContent;
  _nodes.submit.textContent = 'Começando...';
  try {
    // A lista de modelos pode estar chegando: é ela que diz se o campo vazio vale.
    await _nodes.combo.ready();
    if (!_validate()) return;
    if (_createdId === null) {
      const discovery = await api.createDiscovery(_collect());
      _createdId = discovery.id;
    } else {
      await api.updateDiscovery(_createdId, _collect());
    }
    if (_pending.length) {
      try {
        await api.uploadDiscoveryAttachments(_createdId, _pending);
        _pending = [];
        if (_nodes) _paintFiles();
      } catch (err) {
        // Falha nos anexos não impede a entrevista de começar.
        showToast(`A descoberta foi criada, mas os anexos não foram enviados: ${err.message}`);
      }
    }
    await api.startDiscovery(_createdId);
    if (_nodes) _initial = _state();
    _leaving = true;
    navigate(`#/descobertas/${_createdId}`, { replace: true });
  } catch (err) {
    if (_root) _showServerError(err);
  } finally {
    _saving = false;
    // No caminho de sucesso o ``navigate()`` já desmontou a tela e zerou ``_nodes``.
    if (_nodes) {
      _nodes.submit.disabled = false;
      _nodes.submit.textContent = label;
    }
  }
}

/* ── tela ── */

function _build(root) {
  const page = el('main', { class: 'page form' });
  const head = el('div', { class: 'stack tight' });
  head.appendChild(el('a', { class: 'back', href: '#/descobertas', text: 'Voltar às descobertas' }));
  head.appendChild(el('h1', { text: 'Nova descoberta' }));
  head.appendChild(el('p', {
    class: 'note',
    role: 'note',
    text: 'O Produto fecha o PRD primeiro; o Arquiteto entra depois.',
  }));
  page.appendChild(head);

  const form = el('form', { novalidate: true });

  const title = el('input', { type: 'text', id: 'dTitle', placeholder: 'O que você quer descobrir' });
  form.appendChild(field('dTitle', 'Título', title));

  const desc = el('textarea', {
    id: 'dDesc',
    rows: '6',
    placeholder: 'Conte a ideia do jeito que ela está hoje; o Produto pergunta o resto.',
  });
  form.appendChild(field('dDesc', 'O que você quer entregar', desc, {
    hint: 'Pode ser vago: as rodadas de perguntas refinam o resto.',
  }));

  const repo = el('select', { id: 'dRepo' }, el('option', { value: '', text: 'Sem repositório' }));
  const repoNew = el('a', { class: 'link', href: '#/repositorios/novo', text: 'Cadastrar repositório' });
  form.appendChild(field('dRepo', 'Repositório', repo, { optional: true, link: repoNew }));

  const branch = el('input', { type: 'text', id: 'dBranch', autocapitalize: 'off' });
  form.appendChild(field('dBranch', 'Branch base', branch, {
    optional: true,
    hint: 'Vazio herda a branch do repositório.',
  }));

  const conn = el('select', { id: 'dConn' }, el('option', { value: '', text: 'Escolha uma conexão' }));
  const connNew = el('a', { class: 'link', href: '#/conexoes/nova', text: 'Cadastrar conexão' });
  form.appendChild(field('dConn', 'Conexão', conn, { link: connNew }));

  // O campo Modelo é montado pelo combo (rótulo, errtxt e dica inclusos).
  const modelField = el('div', { class: 'f', 'data-field': 'dModel' });
  form.appendChild(modelField);
  const combo = createModelCombo(modelField, { idPrefix: 'dModel' });
  combo.setValue('');

  const budget = el('input', {
    type: 'text', id: 'dBudget', inputmode: 'numeric', autocomplete: 'off', placeholder: '60.000',
  });
  form.appendChild(field('dBudget', 'Teto de tokens', budget, {
    optional: true,
    hint: 'Ao atingir o teto, a entrevista para.',
  }));

  const files = el('input', { type: 'file', id: 'dFiles', multiple: true });
  const fileList = el('ul', { class: 'att-list' });
  const filesField = field('dFiles', 'Anexos', files, { optional: true });
  filesField.appendChild(fileList);
  form.appendChild(filesField);

  const errorTotal = el('span', { class: 'errtxt', role: 'alert', hidden: true });
  const cancel = el('a', { class: 'btn', href: '#/descobertas', text: 'Cancelar' });
  const submit = el('button', { type: 'submit', class: 'btn main big', text: 'Começar' });
  form.appendChild(el('div', { class: 'row between form-actions' }, errorTotal,
    el('div', { class: 'row' }, cancel, submit)));
  page.appendChild(form);
  root.appendChild(page);

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    _submit();
  });
  title.addEventListener('input', () => clearFieldError(root, 'dTitle'));
  desc.addEventListener('input', () => clearFieldError(root, 'dDesc'));
  repo.addEventListener('change', () => {
    clearFieldError(root, 'dRepo');
    // A branch do repositório entra como sugestão: o campo continua editável.
    const chosen = _repoById(repo.value);
    if (chosen) branch.value = chosen.base_branch || 'main';
  });
  conn.addEventListener('change', () => {
    clearFieldError(root, 'dConn');
    clearFieldError(root, 'dModel');
    combo.setConnection(conn.value || null, { keepValue: false });
  });
  budget.addEventListener('input', () => clearFieldError(root, 'dBudget'));
  budget.addEventListener('blur', () => {
    const value = parseTokenCount(budget.value);
    if (value !== null) budget.value = formatTokenInput(value);
  });
  files.addEventListener('change', () => {
    _addFiles(files.files);
    files.value = '';
    _paintFiles();
    clearFieldError(root, 'dFiles');
  });
  const modelInput = modelField.querySelector('#dModel');
  if (modelInput) modelInput.addEventListener('input', () => clearFieldError(root, 'dModel'));

  _nodes = { title, desc, repo, branch, conn, combo, budget, files, fileList, submit, errorTotal };
}

function _onBeforeUnload(e) {
  if (!_dirty()) return;
  e.preventDefault();
  e.returnValue = '';
}

export const discoveryFormScreen = {
  async mount(root) {
    _root = root;
    _repos = [];
    _pending = [];
    _initial = null;
    _saving = false;
    _leaving = false;
    _createdId = null;
    _build(root);
    document.title = 'Nova descoberta · Esteira Agêntica';
    window.addEventListener('beforeunload', _onBeforeUnload);
    api.fetchHealth()
      .then((health) => { _limits = (health && health.attachments) || null; })
      .catch(() => {});
    await _loadRepos();
    await _loadConnections();
    if (!_nodes) return;
    _initial = _state();
    _nodes.title.focus();
  },
  async canLeave() {
    if (_leaving || !_dirty()) return true;
    return confirmAction({
      title: 'Sair sem salvar?',
      text: 'Os dados desta descoberta serão perdidos.',
      confirmLabel: 'Sair sem salvar',
      tone: 'risk',
    });
  },
  unmount() {
    window.removeEventListener('beforeunload', _onBeforeUnload);
    _root = null;
    _nodes = null;
    _pending = [];
    _initial = null;
  },
};
