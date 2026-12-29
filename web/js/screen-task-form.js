/**
 * Tela do formulário de tarefa (rotas ``#/tarefas/nova`` e ``#/tarefas/:id/editar``).
 *
 * O que a pessoa precisa decidir fica visível (repositório, título, descrição e anexos); o
 * resto vai na seção 'Configuração', recolhida. Cada campo mostra o próprio erro, o total fica
 * ao lado do botão e sair com alterações não salvas pede confirmação.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { createTaskConfig } from './task-config.js';
import { navigate } from './router.js';
import {
  clearAllFieldErrors, clearFieldError, el, field, repoShortName, setFieldError, showToast,
} from './utils.js';

let _root = null;
let _taskId = null;       // null em 'Nova tarefa'
let _completing = false;
let _issue = null;
let _repos = [];
let _limits = null;
let _pending = [];        // File[] escolhidos e ainda não enviados
let _saved = [];          // nomes já gravados na tarefa
let _config = null;
let _nodes = null;
let _initial = null;      // estado inicial, para saber se algo mudou
let _saving = false;
let _leaving = false;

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
    repo: _nodes.repo.value,
    title: _nodes.titleInput.value.trim(),
    description: _nodes.desc.value.trim(),
    config: _config.read(),
    files: _pending.map((file) => `${file.name}:${file.size}`),
    saved: _saved,
  });
}

function _dirty() {
  return _initial !== null && _state() !== _initial;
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

async function _removeSaved(name) {
  const taskId = _taskId;
  try {
    const result = await api.deleteAttachment(taskId, name);
    if (_taskId !== taskId) return;
    _saved = [...(result.attachments || [])];
    _paintFiles();
  } catch (err) {
    showToast(err.message);
  }
}

function _paintFiles() {
  const list = _nodes.fileList;
  list.replaceChildren();
  for (const name of _saved) list.appendChild(_fileItem(name, 'enviado', () => _removeSaved(name)));
  for (const file of _pending) {
    list.appendChild(_fileItem(file.name, _formatSize(file.size), () => {
      _pending = _pending.filter((f) => f !== file);
      _paintFiles();
    }));
  }
}

/** Confere os limites do servidor antes de enviar. */
function _validateFiles() {
  clearFieldError(_root, 'fFiles');
  if (!_limits) return true;
  const count = _saved.length + _pending.length;
  const tooBig = _pending.find((file) => file.size > _limits.max_file_bytes);
  const total = _pending.reduce((sum, file) => sum + file.size, 0);
  let message = '';
  if (count > _limits.max_files) message = `Máximo de ${_limits.max_files} anexo(s) por tarefa`;
  else if (tooBig) message = `${tooBig.name} passa do limite de ${_formatSize(_limits.max_file_bytes)} por arquivo`;
  else if (total > _limits.max_total_bytes) message = `Os anexos passam do limite total de ${_formatSize(_limits.max_total_bytes)}`;
  if (!message) return true;
  setFieldError(_root, 'fFiles', message);
  return false;
}

/* ── repositórios ── */

async function _loadRepos(chosen) {
  try {
    const { repos } = await api.fetchRepos();
    _repos = repos || [];
  } catch (err) {
    showToast(`Erro ao carregar repositórios: ${err.message}`);
    return;
  }
  const select = _nodes.repo;
  const current = select.value;
  select.replaceChildren(
    el('option', { value: '', text: _repos.length ? 'Selecione um repositório' : 'Nenhum repositório cadastrado' }),
    ..._repos.map((repo) => el('option', { value: String(repo.id), text: repo.full_name })),
  );
  const wanted = chosen !== undefined && chosen !== null && _repoById(chosen) ? String(chosen) : current;
  select.value = _repoById(wanted) ? String(wanted) : '';
  select.disabled = _repos.length === 0 || Boolean(_issue);
  if (select.value && chosen !== undefined) await _config.setRepoDefaults(_repoById(select.value));
}

/* ── validação e envio ── */

function _validate() {
  clearAllFieldErrors(_root);
  const bad = [];
  if (!_nodes.repo.value.trim()) {
    setFieldError(_root, 'fRepo', 'Escolha um repositório');
    bad.push('fRepo');
  }
  if (!_nodes.titleInput.value.trim()) {
    setFieldError(_root, 'fTitle', 'O título é obrigatório');
    bad.push('fTitle');
  }
  if (!_nodes.desc.value.trim()) {
    setFieldError(_root, 'fDesc', 'A descrição é obrigatória');
    bad.push('fDesc');
  }
  bad.push(..._config.validate());
  if (!_validateFiles()) bad.push('fFiles');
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
  const config = _config.read();
  return {
    title: _nodes.titleInput.value.trim(),
    description: _nodes.desc.value.trim(),
    repo_id: Number(repoValue),
    repo_url: (_repoById(repoValue) || {}).url || '',
    ...config,
  };
}

async function _submit() {
  if (_saving) return;
  _saving = true;
  _nodes.submit.disabled = true;
  const label = _nodes.submit.textContent;
  _nodes.submit.textContent = _taskId ? 'Salvando...' : 'Criando...';
  try {
    await _config.ready();
    if (!_validate()) return;
    if (_taskId) {
      await api.updateRun(_taskId, _collect());
      if (_pending.length) {
        const result = await api.uploadAttachments(_taskId, _pending);
        _pending = [];
        _saved = [...(result.attachments || [])];
      }
      _initial = _state();
      showToast(_completing ? 'Dados salvos. A tarefa já pode ser iniciada.' : 'Tarefa atualizada');
      _leaving = true;
      navigate(`#/tarefas/${_taskId}`);
      return;
    }
    const { task_id: taskId } = await api.createRun(_collect());
    if (_pending.length) {
      try {
        await api.uploadAttachments(taskId, _pending);
      } catch (err) {
        _pending = [];
        _initial = _state();
        showToast(`Tarefa criada, mas os anexos não foram enviados: ${err.message}.`
          + ' Edite a tarefa para anexar de novo.');
        _leaving = true;
        navigate(`#/tarefas/${taskId}/criada`, { replace: true });
        return;
      }
    }
    _initial = _state();
    _leaving = true;
    navigate(`#/tarefas/${taskId}/criada`, { replace: true });
  } catch (err) {
    if (!_config.showServerError(err.field, err.message)) {
      if (err.field === 'title') setFieldError(_root, 'fTitle', err.message);
      else if (err.field === 'description') setFieldError(_root, 'fDesc', err.message);
      else if (err.field === 'repo_id') setFieldError(_root, 'fRepo', err.message);
      else showToast(`Erro: ${err.message}`);
    }
    for (const item of err.errors || []) {
      if (!_config.showServerError(item.field, item.message)) {
        const map = { title: 'fTitle', description: 'fDesc', repo_id: 'fRepo' };
        if (map[item.field]) setFieldError(_root, map[item.field], item.message);
      }
    }
  } finally {
    _saving = false;
    // No caminho de sucesso o ``navigate()`` já desmontou a tela e zerou ``_nodes``;
    // só faz sentido devolver o botão quando a tela continua montada.
    if (_nodes) {
      _nodes.submit.disabled = false;
      _nodes.submit.textContent = label;
    }
  }
}

/* ── tela ── */

function _build(root, { editing }) {
  const page = el('main', { class: 'page form' });
  const head = el('div', { class: 'stack tight' });
  head.appendChild(el('a', { class: 'back', href: '#/', text: 'Voltar ao quadro' }));
  const title = el('h1', { text: editing ? 'Editar tarefa' : 'Nova tarefa' });
  head.appendChild(title);
  const issueHint = el('p', { class: 'note', hidden: true, role: 'note' });
  head.appendChild(issueHint);
  page.appendChild(head);

  const form = el('form', { novalidate: true });
  const repo = el('select', { id: 'fRepo' }, el('option', { value: '', text: 'Selecione um repositório' }));
  const repoNew = el('a', { class: 'link', href: '#/repositorios/novo', text: 'Cadastrar repositório' });
  form.appendChild(field('fRepo', 'Repositório', repo, { link: repoNew }));

  const titleInput = el('input', { type: 'text', id: 'fTitle', placeholder: 'O que precisa mudar' });
  form.appendChild(field('fTitle', 'Título', titleInput));

  const desc = el('textarea', {
    id: 'fDesc',
    rows: '6',
    placeholder: 'Descreva o que fazer e quando a tarefa estará pronta.',
  });
  form.appendChild(field('fDesc', 'Descrição', desc, {
    hint: 'Diga o que deve mudar e como saber que ficou pronto.',
  }));

  const files = el('input', { type: 'file', id: 'fFiles', multiple: true });
  const fileList = el('ul', { class: 'att-list' });
  const filesField = field('fFiles', 'Anexos', files, { optional: true });
  filesField.appendChild(fileList);
  form.appendChild(filesField);

  const configBox = el('div');
  form.appendChild(configBox);

  const errorTotal = el('span', { class: 'errtxt', role: 'alert', hidden: true });
  const cancel = el('a', { class: 'btn', href: '#/', text: 'Cancelar' });
  const submit = el('button', {
    type: 'submit',
    class: 'btn main big',
    text: editing ? 'Salvar' : 'Criar tarefa',
  });
  form.appendChild(el('div', { class: 'row between form-actions' }, errorTotal,
    el('div', { class: 'row' }, cancel, submit)));
  page.appendChild(form);
  root.appendChild(page);

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    _submit();
  });
  repo.addEventListener('change', async () => {
    clearFieldError(root, 'fRepo');
    await _config.setRepoDefaults(_repoById(repo.value));
  });
  titleInput.addEventListener('input', () => clearFieldError(root, 'fTitle'));
  desc.addEventListener('input', () => clearFieldError(root, 'fDesc'));
  files.addEventListener('change', () => {
    _addFiles(files.files);
    files.value = '';
    _paintFiles();
    clearFieldError(root, 'fFiles');
  });

  _nodes = { heading: title, issueHint, repo, repoNew, titleInput, desc, fileList, submit, errorTotal };
  _config = createTaskConfig(configBox);
}

function _onBeforeUnload(e) {
  if (!_dirty()) return;
  e.preventDefault();
  e.returnValue = '';
}

async function _loadTask(taskId) {
  let detail;
  try {
    detail = await api.fetchRunDetail(taskId);
  } catch (err) {
    showToast(`Não foi possível abrir a tarefa: ${err.message}`);
    navigate('#/');
    return;
  }
  if (_taskId !== taskId) return;
  const input = (detail.outputs && detail.outputs['task_input.json']) || detail.task_input;
  if (!input) {
    showToast('Não foi possível carregar os dados desta tarefa');
    navigate(`#/tarefas/${taskId}`);
    return;
  }
  if (detail.status !== 'idle') {
    showToast('Só dá para editar uma tarefa que ainda não começou');
    navigate(`#/tarefas/${taskId}`);
    return;
  }
  _issue = input.issue || null;
  _completing = Boolean(input.issue && input.needs_completion);
  _nodes.heading.textContent = _completing ? 'Completar os dados da tarefa' : 'Editar tarefa';
  document.title = `${_nodes.heading.textContent} · Esteira Agêntica`;
  _nodes.submit.textContent = _completing ? 'Salvar' : 'Salvar';
  if (_issue) {
    _nodes.issueHint.textContent = `Título e descrição vieram da issue #${Number(_issue.number)}.`
      + ' O que você mudar aqui não altera o GitHub.';
    _nodes.issueHint.hidden = false;
    _nodes.repoNew.hidden = true;
  }
  _nodes.titleInput.value = input.title || '';
  _nodes.desc.value = input.description || '';
  _saved = [...(input.attachments || [])];
  _paintFiles();
  _config.write(input);

  await _loadRepos();
  if (_taskId !== taskId) return;
  let repo = _repoById(input.repo_id);
  if (!repo && input.repo_url) {
    // Tarefas antigas não têm repo_id; vale a URL.
    const short = repoShortName(input.repo_url).replace(/\/+$/, '').toLowerCase();
    repo = _repos.find((item) => String(item.full_name).toLowerCase() === short) || null;
  }
  _nodes.repo.value = repo ? String(repo.id) : '';
  if (_issue) _nodes.repo.disabled = true;
  await _config.reloadConnections();
  if (_taskId !== taskId) return;
  _config.applyTaskConnection(input.connection_id);
  _initial = _state();
  (_completing ? _nodes.desc : _nodes.titleInput).focus();
}

export const taskFormScreen = {
  async mount(root, params, query) {
    _root = root;
    _taskId = params.id || null;
    _completing = false;
    _issue = null;
    _pending = [];
    _saved = [];
    _initial = null;
    _leaving = false;
    _build(root, { editing: Boolean(_taskId) });
    document.title = `${_taskId ? 'Editar tarefa' : 'Nova tarefa'} · Esteira Agêntica`;
    window.addEventListener('beforeunload', _onBeforeUnload);
    api.fetchHealth()
      .then((health) => { _limits = (health && health.attachments) || null; })
      .catch(() => {});
    if (_taskId) {
      await _loadTask(_taskId);
      return;
    }
    await _config.reloadConnections();
    await _loadRepos(query.repo !== undefined ? query.repo : null);
    _initial = _state();
    _nodes.titleInput.focus();
  },
  async canLeave() {
    if (_leaving || !_dirty()) return true;
    return confirmAction({
      title: 'Sair sem salvar?',
      text: 'As alterações desta tarefa serão perdidas.',
      confirmLabel: 'Sair sem salvar',
      tone: 'risk',
    });
  },
  unmount() {
    window.removeEventListener('beforeunload', _onBeforeUnload);
    _root = null;
    _nodes = null;
    _config = null;
    _taskId = null;
  },
};
