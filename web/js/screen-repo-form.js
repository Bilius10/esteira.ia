/**
 * Cadastro e edição de repositório (rotas ``#/repositorios/novo`` e
 * ``#/repositorios/:id/editar``).
 *
 * O cadastro acontece em dois momentos: primeiro a URL é verificada no GitHub; só depois
 * aparecem as issues abertas para trazer e os padrões das tarefas. Na edição a URL fica só
 * para leitura e 'Remover repositório' fica no fim, com confirmação.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { navigate } from './router.js';
import { createTaskConfig } from './task-config.js';
import {
  clearAllFieldErrors, clearFieldError, el, field, setFieldError, showToast,
} from './utils.js';

const VERIFY_LABEL = 'Verificar no GitHub';

let _root = null;
let _repoId = null;
let _repo = null;
let _verified = null;
let _issues = [];
let _config = null;
let _nodes = null;
let _initial = null;
let _leaving = false;

function _state() {
  return JSON.stringify({
    url: _nodes.url.value.trim(),
    sync: _nodes.sync.checked,
    config: _config.read(),
    issues: _checkedIssues(),
  });
}

function _dirty() {
  return _initial !== null && _state() !== _initial;
}

/* ── issues abertas ── */

function _issueItem(issue) {
  const number = Number(issue.number);
  const input = el('input', { type: 'checkbox', value: String(number) });
  input.checked = true;
  input.addEventListener('change', _updateSubmitLabel);
  return el('label', { class: 'ck' }, input,
    el('span', { text: issue.title || `Issue #${number}` }),
    el('span', { class: 'small', text: `#${number}` }));
}

function _renderIssues() {
  const box = _nodes.issuesList;
  box.replaceChildren(..._issues.map(_issueItem));
  _nodes.issuesLegend.textContent = _issues.length === 1
    ? '1 issue aberta para trazer ao quadro'
    : `${_issues.length} issues abertas para trazer ao quadro`;
  _nodes.issues.hidden = _issues.length === 0;
  _updateSubmitLabel();
}

function _checkedIssues() {
  if (!_nodes) return [];
  return Array.from(_nodes.issuesList.querySelectorAll('input[type="checkbox"]:checked'))
    .map((input) => Number(input.value));
}

function _offeredIssues() {
  return _issues.map((issue) => Number(issue.number));
}

function _submitLabel() {
  if (_repoId) return 'Salvar';
  const n = _checkedIssues().length;
  return n > 0 ? `Cadastrar e trazer ${n} ${n === 1 ? 'issue' : 'issues'}` : 'Cadastrar';
}

function _updateSubmitLabel() {
  if (_nodes) _nodes.submit.textContent = _submitLabel();
}

/* ── verificação ── */

function _setResult(text, kind) {
  const node = _nodes.result;
  node.textContent = text;
  node.classList.toggle('ok', kind === 'ok');
  node.classList.toggle('bad', kind === 'err');
  node.hidden = !text;
}

async function _verify() {
  clearAllFieldErrors(_root);
  const url = _nodes.url.value.trim();
  if (!url) {
    _verified = null;
    _setResult('Informe a URL do repositório.', 'err');
    _issues = [];
    _renderIssues();
    _nodes.submit.disabled = true;
    return;
  }
  const button = _nodes.verify;
  button.disabled = true;
  button.textContent = 'Verificando...';
  try {
    const info = await api.verifyRepo(url);
    if (_nodes.url.value.trim() !== url) return;
    _verified = info;
    _setResult(`Repositório ${info.full_name} encontrado, com acesso de escrita.`, 'ok');
    _nodes.defaults.hidden = false;
    _config.setRepoDefaults({
      ...(_repo || {}),
      base_branch: info.default_branch || 'main',
    });
    _issues = Array.isArray(info.issues) ? info.issues : [];
    _renderIssues();
    _nodes.submit.disabled = false;
    _initial = _state();
  } catch (err) {
    if (_nodes.url.value.trim() !== url) return;
    _verified = null;
    _setResult(err.message, 'err');
    _issues = [];
    _renderIssues();
    _nodes.submit.disabled = true;
  } finally {
    button.disabled = false;
    button.textContent = VERIFY_LABEL;
  }
}

/* ── envio ── */

function _collect() {
  const config = _config.read();
  return {
    base_branch: config.base_branch,
    model: config.model,
    effort: config.effort,
    cognitive_base_url: config.cognitive_base_url,
    checkpoint_enabled: config.settings.checkpoint_enabled,
    lint_enabled: config.settings.lint_enabled,
    retry_max: config.settings.retry_max,
    token_budget: config.settings.token_budget,
    sync_issues: _nodes.sync.checked,
    connection_id: config.connection_id,
  };
}

async function _submit() {
  clearAllFieldErrors(_root);
  if (!_repoId && !_verified) {
    _setResult('Verifique o repositório no GitHub antes de cadastrar.', 'err');
    return;
  }
  const button = _nodes.submit;
  if (button.disabled) return;
  button.disabled = true;
  const label = button.textContent;
  button.textContent = _repoId ? 'Salvando...' : 'Cadastrando...';
  try {
    await _config.ready();
    const bad = _config.validate();
    if (bad.length) {
      const first = _root.querySelector(`[data-field="${CSS.escape(bad[0])}"] input, [data-field="${CSS.escape(bad[0])}"] select`);
      if (first) first.focus();
      return;
    }
    const data = _collect();
    if (_repoId) {
      await api.updateRepo(_repoId, data);
      _initial = _state();
      _leaving = true;
      showToast('Repositório atualizado');
      navigate('#/repositorios');
      return;
    }
    const repo = await api.createRepo({
      url: _nodes.url.value.trim(),
      ...data,
      import_issues: _checkedIssues(),
      offered_issues: _offeredIssues(),
    });
    _initial = _state();
    _leaving = true;
    if (repo.imported_issues > 0) {
      const n = repo.imported_issues;
      showToast(n === 1 ? '1 tarefa trazida para A fazer' : `${n} tarefas trazidas para A fazer`);
    } else {
      showToast('Repositório cadastrado');
    }
    navigate('#/repositorios');
  } catch (err) {
    if (!_config.showServerError(err.field, err.message)) {
      if (err.field === 'url') setFieldError(_root, 'rUrl', err.message);
      else _setResult(err.message, 'err');
    }
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

async function _remove() {
  if (!_repo) return;
  const ok = await confirmAction({
    title: 'Remover este repositório?',
    text: `Remover ${_repo.full_name} da esteira? Nada é apagado no GitHub.`,
    confirmLabel: 'Remover repositório',
    tone: 'risk',
  });
  if (!ok) return;
  try {
    await api.deleteRepo(_repo.id);
    _leaving = true;
    showToast('Repositório removido');
    navigate('#/repositorios');
  } catch (err) {
    showToast(err.message);
  }
}

/* ── tela ── */

function _build(root) {
  const editing = Boolean(_repoId);
  const page = el('main', { class: 'page form' });
  const head = el('div', { class: 'stack tight' });
  head.appendChild(el('a', { class: 'back', href: '#/repositorios', text: 'Voltar aos repositórios' }));
  head.appendChild(el('h1', { text: editing ? 'Editar repositório' : 'Cadastrar repositório' }));
  page.appendChild(head);

  const form = el('form', { novalidate: true });
  const url = el('input', {
    type: 'url',
    id: 'rUrl',
    autocapitalize: 'off',
    spellcheck: 'false',
    placeholder: 'https://github.com/dono/repositorio',
    readonly: editing || undefined,
  });
  const verify = el('button', { type: 'button', class: 'btn line', text: VERIFY_LABEL });
  const urlRow = el('div', { class: 'row' }, url, verify);
  if (editing) verify.hidden = true;
  const urlField = field('rUrl', 'URL do repositório', urlRow);
  form.appendChild(urlField);
  const result = el('p', { class: 'res', role: 'status', 'aria-live': 'polite', hidden: true });
  form.appendChild(result);

  const issues = el('fieldset', { class: 'grp', hidden: true });
  const issuesLegend = el('legend');
  const issuesList = el('div', { class: 'ck-list' });
  issues.append(issuesLegend, issuesList);
  form.appendChild(issues);

  const defaults = el('div', { hidden: !editing });
  const sync = el('input', { type: 'checkbox', id: 'rSync' });
  sync.checked = true;
  const syncBox = el('div', { class: 'f' },
    el('label', { class: 'ck', for: 'rSync' }, sync,
      el('span', { text: 'Continuar trazendo issues novas' })),
    el('span', {
      class: 'h',
      text: 'A esteira consulta o GitHub de tempos em tempos e coloca as issues novas em A fazer,'
        + ' sem iniciar nenhuma tarefa.',
    }));
  defaults.appendChild(syncBox);
  const configBox = el('div');
  defaults.appendChild(configBox);
  form.appendChild(defaults);

  const submit = el('button', {
    type: 'submit',
    class: 'btn main big',
    text: editing ? 'Salvar' : 'Cadastrar',
    disabled: editing ? undefined : true,
  });
  form.appendChild(el('div', { class: 'row between form-actions' },
    el('span'),
    el('div', { class: 'row' },
      el('a', { class: 'btn', href: '#/repositorios', text: 'Cancelar' }), submit)));
  page.appendChild(form);

  const zone = el('div', { class: 'zone' });
  if (editing) {
    const remove = el('button', { type: 'button', class: 'btn risk', text: 'Remover repositório' });
    remove.addEventListener('click', _remove);
    zone.appendChild(remove);
  }
  page.appendChild(zone);
  root.appendChild(page);

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    _submit();
  });
  verify.addEventListener('click', _verify);
  url.addEventListener('input', () => {
    if (editing) return;
    _verified = null;
    _setResult('', null);
    _issues = [];
    _renderIssues();
    defaults.hidden = true;
    submit.disabled = true;
    clearFieldError(root, 'rUrl');
  });
  url.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || editing) return;
    e.preventDefault();
    _verify();
  });
  _nodes = { url, verify, result, issues, issuesLegend, issuesList, defaults, sync, submit };
  _config = createTaskConfig(configBox, {
    optionalConnection: true,
    open: true,
    title: 'Padrões das tarefas deste repositório',
  });
}

export const repoFormScreen = {
  async mount(root, params) {
    _root = root;
    _repoId = params.id || null;
    _repo = null;
    _verified = null;
    _issues = [];
    _initial = null;
    _leaving = false;
    document.title = `${_repoId ? 'Editar repositório' : 'Cadastrar repositório'} · Esteira Agêntica`;
    _build(root);
    await _config.reloadConnections();
    if (!_repoId) {
      _initial = _state();
      _nodes.url.focus();
      return;
    }
    try {
      const { repos } = await api.fetchRepos();
      _repo = (repos || []).find((repo) => String(repo.id) === String(_repoId)) || null;
    } catch (err) {
      showToast(err.message);
    }
    if (!_repo) {
      showToast('Repositório não encontrado');
      navigate('#/repositorios');
      return;
    }
    _nodes.url.value = _repo.url || '';
    _nodes.sync.checked = Boolean(_repo.sync_issues);
    await _config.setRepoDefaults(_repo);
    _initial = _state();
  },
  async canLeave() {
    if (_leaving || !_dirty()) return true;
    return confirmAction({
      title: 'Sair sem salvar?',
      text: 'As alterações deste repositório serão perdidas.',
      confirmLabel: 'Sair sem salvar',
      tone: 'risk',
    });
  },
  unmount() {
    _root = null;
    _nodes = null;
    _config = null;
    _repoId = null;
    _repo = null;
  },
};
