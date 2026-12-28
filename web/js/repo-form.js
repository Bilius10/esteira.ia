/**
 * Painel lateral de repositórios: lista, cadastro (com verificação no GitHub e escolha
 * das issues abertas que viram tarefas), edição dos padrões das tarefas (inclusive a
 * opção "Continuar trazendo issues novas", a conexão, o modelo e o teto de tokens padrão) e
 * remoção. Todo texto vindo do usuário ou do GitHub entra só por ``textContent`` ou
 * ``.value``, nunca como HTML.
 *
 * Com conexão padrão, o modelo padrão é obrigatório; vazio só vale (como ``'default'``)
 * quando a conexão oferece esse modelo. Sem conexão padrão, o vazio continua ``'default'``.
 */
import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';
import { confirmAction } from './confirm-modal.js';
import { openConnectionCreate } from './connections.js';
import { createModelCombo } from './model-combo.js';
import { formatTokenInput, parseTokenCount, showToast } from './utils.js';

const TITLES = {
  list: 'Repositórios cadastrados',
  create: 'Cadastrar repositório',
  edit: 'Editar repositório',
};
const VERIFY_LABEL = 'Verificar no GitHub';
const CONN_GONE = 'A conexão padrão deste repositório não existe mais. Escolha outra.';
const MODEL_REQUIRED = 'Escolha ou digite o modelo';
const BUDGET_INVALID = 'Informe um número inteiro de tokens maior que zero.';
// Modelo padrão da conta no CLI: com conexão padrão, só vale quando ela o oferece.
const DEFAULT_MODEL = 'default';

let _containerEl = null;
let _onChanged = null;
let _mode = 'list';     // 'list' | 'create' | 'edit'
let _repo = null;       // repositório em edição
let _verified = null;   // resposta da última verificação ok para a URL atual
let _open = false;
let _autoBranch = '';   // última branch preenchida automaticamente pela verificação
let _issues = [];       // issues abertas devolvidas pela última verificação ok
let _connections = [];  // conexões cadastradas (GET /api/connections), sem as chaves
let _connectionsLoaded = false;
let _modelCombo = null; // campo Modelo (model-combo.js)
let _openSeq = 0;       // muda a cada tela aberta: cargas de telas antigas são ignoradas
let _cliKinds = new Set();  // tipos de conexão em modo CLI (GET /api/connections/kinds)

function _el(id) {
  return _containerEl.querySelector(`#${id}`);
}

export function initRepoForm(containerEl, { onChanged } = {}) {
  _containerEl = containerEl;
  _onChanged = onChanged || null;
  containerEl.innerHTML = `
    <div class="modal-overlay repo-modal" id="repoModal">
      <div class="new-task-drawer" id="repoDrawer" role="dialog" aria-modal="true" aria-labelledby="repoFormTitle">
        <div class="ntd-header">
          <div class="ntd-title" id="repoFormTitle">Repositórios cadastrados</div>
          <button type="button" class="ntd-close" id="repoClose" title="Fechar (Esc)" aria-label="Fechar">✕</button>
        </div>
        <div class="ntd-body">
          <div id="repoListView">
            <ul class="repo-list" id="repoList"></ul>
            <p class="repo-empty" id="repoListEmpty" hidden>Nenhum repositório cadastrado ainda.</p>
            <button type="button" class="action-btn primary" id="repoListNew">+ Cadastrar repositório</button>
          </div>
          <div id="repoFormView" hidden>
            <div class="field">
              <label class="field-label" for="rUrl">URL do repositório</label>
              <div class="repo-verify-row">
                <input type="url" id="rUrl" autocapitalize="off" spellcheck="false" placeholder="https://github.com/dono/repositorio">
                <button type="button" class="action-btn" id="rVerify">Verificar no GitHub</button>
              </div>
            </div>
            <p class="repo-verify-result" id="rResult" role="status" aria-live="polite" hidden></p>
            <fieldset class="repo-issues" id="rIssues" hidden><legend id="rIssuesLegend"></legend><div id="rIssuesList"></div></fieldset>
            <h3 class="repo-section-title">Padrões das tarefas deste repositório</h3>
            <div class="field">
              <label class="repo-sync-toggle" for="rSync"><input type="checkbox" id="rSync" aria-describedby="rSyncHint"><span>Continuar trazendo issues novas</span></label>
              <p class="field-hint" id="rSyncHint">A esteira consulta o GitHub de tempos em tempos e coloca as issues novas no backlog, sem iniciar nenhuma tarefa.</p>
            </div>
            <div class="field">
              <label class="field-label" for="rBranch">Branch base</label>
              <input type="text" id="rBranch" autocapitalize="off" spellcheck="false">
            </div>
            <div class="field">
              <div class="field-label-row">
                <label class="field-label" for="rConn">Conexão</label>
                <button type="button" class="link-btn" id="rConnNew">+ Nova conexão</button>
              </div>
              <select id="rConn"><option value="">Sem conexão padrão</option></select>
            </div>
            <div class="field" id="rModelField"></div>
            <div class="field-row">
              <div class="field">
                <label class="field-label" for="rEffort">Effort</label>
                <select id="rEffort">
                  <option value="low">Low</option>
                  <option value="medium" selected>Medium</option>
                  <option value="high">High</option>
                  <option value="xhigh">XHigh</option>
                  <option value="max">Max</option>
                </select>
              </div>
              <div class="field">
                <label class="field-label" for="rRetries">Tentativas (máx.)</label>
                <input type="number" id="rRetries" min="1" max="10" value="3">
              </div>
            </div>
            <div class="field-row">
              <div class="field">
                <label class="field-label" for="rBudgetMode">Teto de tokens</label>
                <select id="rBudgetMode" aria-describedby="rBudgetHint">
                  <option value="none" selected>Sem limite</option>
                  <option value="set">Definir teto</option>
                </select>
              </div>
              <div class="field budget-field" id="rBudgetField" hidden>
                <label class="field-label" for="rBudget">Tokens</label>
                <input type="text" id="rBudget" inputmode="numeric" autocomplete="off" placeholder="500.000" aria-describedby="rBudgetHint">
              </div>
            </div>
            <p class="field-hint budget-hint" id="rBudgetHint">Ao atingir o teto, a tarefa pausa e pergunta se deve continuar.</p>
            <p class="note budget-cli-note" id="rBudgetCliNote" hidden>Nesta conexão (CLI), o gasto só é conferido entre uma execução e outra do agente: uma execução em andamento vai até o fim e pode passar bastante do teto.</p>
            <div class="field-row">
              <div class="field">
                <label class="field-label" for="rCheckpoint">Checkpoint</label>
                <select id="rCheckpoint">
                  <option value="true" selected>Habilitado</option>
                  <option value="false">Desabilitado</option>
                </select>
              </div>
              <div class="field">
                <label class="field-label" for="rLint">Lint</label>
                <select id="rLint">
                  <option value="true" selected>Habilitado</option>
                  <option value="false">Desabilitado</option>
                </select>
              </div>
            </div>
            <div class="field">
              <label class="field-label" for="rCogBase">Base cognitiva (URL opcional)</label>
              <input type="url" id="rCogBase" placeholder="https://...">
            </div>
          </div>
        </div>
        <div class="ntd-footer">
          <button type="button" class="action-btn danger" id="rRemove" hidden>Remover</button>
          <button type="button" class="btn-cancel" id="rCancel">Cancelar</button>
          <button type="button" class="btn-start" id="rSubmit">Cadastrar</button>
        </div>
      </div>
    </div>
  `;

  // Começa vazio: 'default' só entra quando a conexão escolhida o oferece.
  _modelCombo = createModelCombo(_el('rModelField'), { idPrefix: 'rModel' });
  _modelCombo.setValue('');
  _el('rModel').addEventListener('input', () => _clearFieldError('rModel'));
  _el('rModel').addEventListener('change', () => _clearFieldError('rModel'));

  _el('repoClose').addEventListener('click', close);
  _el('rCancel').addEventListener('click', close);
  const overlay = _el('repoModal');
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) close();
  });
  _el('repoListNew').addEventListener('click', () => openRepoCreate());
  _el('rVerify').addEventListener('click', _verify);
  _el('rSubmit').addEventListener('click', _submit);
  _el('rRemove').addEventListener('click', _remove);
  _el('rConnNew').addEventListener('click', () => openConnectionCreate());
  _el('rConn').addEventListener('change', () => {
    _clearFieldError('rConn');
    _clearFieldError('rModel');
    _setComboConnection(_el('rConn').value || null, false);
    _syncBudget();
  });

  // Teto de tokens: o campo Tokens só aparece em "Definir teto" e aceita separador de milhar.
  _el('rBudgetMode').addEventListener('change', () => {
    _syncBudget();
    if (_el('rBudgetMode').value === 'set') _el('rBudget').focus();
  });
  _el('rBudget').addEventListener('input', () => _clearFieldError('rBudget'));
  _el('rBudget').addEventListener('blur', () => {
    const value = parseTokenCount(_el('rBudget').value);
    if (value !== null) _el('rBudget').value = formatTokenInput(value);
  });

  const urlInput = _el('rUrl');
  urlInput.addEventListener('input', () => {
    if (_mode !== 'create') return;
    _verified = null;
    _setResult('', null);
    _clearIssues();
    _el('rSubmit').disabled = true;
  });
  urlInput.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    _verify();
  });

  // Tipos em modo CLI: neles a nota do teto explica que a conferência é entre execuções.
  api.fetchConnectionKinds()
    .then(({ kinds }) => {
      _cliKinds = new Set((Array.isArray(kinds) ? kinds : []).filter(k => k.mode === 'cli').map(k => k.kind));
      _syncBudget();
    })
    .catch(() => { _cliKinds = new Set(); });
}

// ── abrir, alternar e fechar ──
function _openOverlay() {
  _el('repoModal').classList.add('open');
  _open = true;
  overlayOpened(_hide);
}

/** Só esconde o painel (chamado pelo overlay.js no Esc e no Voltar). */
function _hide() {
  _el('repoModal').classList.remove('open');
  _open = false;
  _clearErrors();
}

function close() {
  dismissOverlay(_hide);
}

function _show(mode) {
  _mode = mode;
  const isList = mode === 'list';
  _el('repoListView').hidden = !isList;
  _el('repoFormView').hidden = isList;
  _el('repoFormTitle').textContent = TITLES[mode];
  _el('rSubmit').textContent = _submitLabel();
  _el('rSubmit').hidden = isList;
  _el('rCancel').hidden = isList;
  _el('rRemove').hidden = mode !== 'edit';
  _el('rVerify').hidden = mode !== 'create';
  _el('rUrl').readOnly = mode === 'edit';
  _clearErrors();
  if (!_open) _openOverlay();   // trocar de view com o painel aberto não empilha outro overlay
}

function _submitLabel() {
  if (_mode === 'edit') return 'Salvar alterações';
  const n = _checkedIssues().length;
  return n > 0 ? 'Cadastrar e trazer ' + n + (n === 1 ? ' issue' : ' issues') : 'Cadastrar';
}

function _updateSubmitLabel() {
  _el('rSubmit').textContent = _submitLabel();
}

// ── mensagens ──
function _setResult(text, kind) {
  const el = _el('rResult');
  el.textContent = text;
  el.classList.toggle('ok', kind === 'ok');
  el.classList.toggle('err', kind === 'err');
  el.hidden = !text;
}

function _clearErrors() {
  _containerEl.querySelectorAll('.field.error').forEach(f => f.classList.remove('error'));
  _containerEl.querySelectorAll('.error-msg').forEach(m => m.remove());
}

function _clearFieldError(id) {
  const field = _el(id).closest('.field');
  field.classList.remove('error');
  field.querySelectorAll('.error-msg').forEach(m => m.remove());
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

/** Mensagem junto do campo. No Modelo, ela vai logo abaixo da combobox. */
function _fieldError(id, text) {
  const el = _el(id);
  const field = el.closest('.field');
  field.classList.add('error');
  field.querySelectorAll('.error-msg').forEach(m => m.remove());
  const errEl = document.createElement('div');
  errEl.className = 'error-msg';
  errEl.textContent = text;
  (el.closest('.combo') || el).after(errEl);
}

// ── issues abertas ──
/** Item da lista: checkbox marcado, título e número. Texto do GitHub só por ``textContent``. */
function _issueItem(issue) {
  const number = Number(issue.number);
  const label = document.createElement('label');
  label.className = 'repo-issue-item';
  const input = document.createElement('input');
  input.type = 'checkbox';
  input.checked = true;
  input.value = String(number);
  input.addEventListener('change', _updateSubmitLabel);
  const title = document.createElement('span');
  title.className = 'repo-issue-title';
  title.textContent = issue.title || `Issue #${number}`;
  const numberEl = document.createElement('span');
  numberEl.className = 'repo-issue-number';
  numberEl.textContent = `#${number}`;
  label.append(input, title, numberEl);
  return label;
}

function _renderIssues(issues) {
  const n = issues.length;
  _el('rIssuesList').replaceChildren(...issues.map(_issueItem));
  _el('rIssuesLegend').textContent = n === 1
    ? '1 issue aberta para trazer ao backlog'
    : `${n} issues abertas para trazer ao backlog`;
  _el('rIssues').hidden = n === 0;
  _updateSubmitLabel();
}

function _clearIssues() {
  _issues = [];
  _renderIssues([]);
}

/** Números das issues marcadas para virar tarefa. */
function _checkedIssues() {
  return [..._el('rIssuesList').querySelectorAll('input[type="checkbox"]:checked')]
    .map(input => Number(input.value));
}

/**
 * Números das issues mostradas na lista. O servidor só registra como ignoradas as
 * mostradas e desmarcadas: uma issue aberta depois da verificação não fica escondida.
 */
function _offeredIssues() {
  return _issues.map(issue => Number(issue.number));
}

// ── conexão ──
function _connById(id) {
  if (id === null || id === undefined || id === '') return null;
  return _connections.find(c => String(c.id) === String(id)) || null;
}

function _setComboConnection(id, keepValue) {
  _modelCombo.setConnection(id || null, { keepValue });
  _syncBudget();
}

/**
 * Busca as conexões e recria as opções do select (nome só por ``textContent``). Mantém a
 * escolha atual se ela ainda existir; se ela sumiu, limpa a lista de modelos e o aviso (o
 * modelo digitado fica). Devolve se deu certo.
 */
async function _loadConnections() {
  let connections;
  try {
    ({ connections } = await api.fetchConnections());
  } catch (e) {
    _showFooterError(`Erro ao carregar conexões: ${e.message}`);
    return false;
  }
  _connections = connections || [];
  _connectionsLoaded = true;
  const select = _el('rConn');
  const current = select.value;
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = 'Sem conexão padrão';
  const options = _connections.map((conn) => {
    const option = document.createElement('option');
    option.value = String(conn.id);
    option.textContent = conn.name + (conn.last_test && conn.last_test.ok === false ? ' (com problema)' : '');
    return option;
  });
  select.replaceChildren(placeholder, ...options);
  select.value = _connById(current) ? current : '';
  if (current && !select.value) _setComboConnection(null, true);   // a conexão escolhida sumiu: limpa a lista e o aviso
  _syncBudget();
  return true;
}

/**
 * Recarrega o select de conexões. Com o painel aberto no cadastro ou na edição:
 * ``selectId`` (conexão recém-cadastrada) escolhe essa conexão e troca a lista de modelos;
 * ``changedId`` (conexão editada ou testada) recarrega a lista de modelos só se ela é a
 * conexão escolhida, mantendo o modelo digitado.
 */
export async function reloadConnections(selectId = null, changedId = null) {
  if (!_containerEl) return;
  const loaded = await _loadConnections();
  if (!loaded || !_open || (_mode !== 'create' && _mode !== 'edit')) return;
  if (selectId) {
    if (!_connById(selectId)) return;
    _el('rConn').value = String(selectId);
    _clearFieldError('rConn');
    _clearFieldError('rModel');
    _setComboConnection(String(selectId), false);
    return;
  }
  if (changedId && _connById(changedId) && _el('rConn').value === String(changedId)) {
    _clearFieldError('rModel');
    _setComboConnection(String(changedId), true);
  }
}

/**
 * Conexão padrão nos campos. Um id que não existe mais deixa o select vazio e marcado (só
 * depois de a lista de conexões ter sido carregada, para não acusar à toa).
 */
function _writeConnection(connectionId) {
  const select = _el('rConn');
  _clearFieldError('rConn');
  const id = connectionId || '';
  if (id && _connById(id)) {
    select.value = String(id);
  } else {
    select.value = '';
    if (id && _connectionsLoaded) _fieldError('rConn', CONN_GONE);
  }
  _setComboConnection(select.value || null, true);
}

/**
 * Modelo padrão a gravar. Vazio vira ``'default'`` sem conexão padrão ou quando a conexão
 * oferece ``'default'`` (CLI); com outra conexão, devolve ``null`` (falta o modelo).
 */
function _resolvedModel(connectionId) {
  const value = _modelCombo.getValue().trim();
  if (value) return value;
  if (!connectionId || _modelCombo.offers(DEFAULT_MODEL)) return DEFAULT_MODEL;
  return null;
}

// ── teto de tokens ──
/**
 * Mostra o campo Tokens só em "Definir teto" e a nota do CLI quando a conexão padrão é de um
 * tipo em modo CLI (lá o gasto só é conferido entre uma execução e outra).
 */
function _syncBudget() {
  if (!_containerEl) return;
  const mode = _el('rBudgetMode');
  if (mode.value !== 'set' && mode.value !== 'none') mode.value = 'none';
  const set = mode.value === 'set';
  _el('rBudgetField').hidden = !set;
  const conn = _connById(_el('rConn').value);
  _el('rBudgetCliNote').hidden = !(set && conn && _cliKinds.has(conn.kind));
  if (!set) _clearFieldError('rBudget');
}

/** Preenche o teto padrão (``null`` ou ausente = Sem limite). */
function _writeBudget(limit) {
  const has = Number(limit) > 0;
  _el('rBudgetMode').value = has ? 'set' : 'none';
  _el('rBudget').value = has ? formatTokenInput(limit) : '';
  _syncBudget();
}

// ── campos ──
function _removeExtraOptions() {
  _containerEl.querySelectorAll('option[data-extra]').forEach(o => o.remove());
}

function _setSelect(id, value) {
  const select = _el(id);
  if (value && ![...select.options].some(o => o.value === value)) {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = value;
    option.dataset.extra = '1';
    select.appendChild(option);
  }
  select.value = value;
}

function _writeDefaults(values) {
  _removeExtraOptions();
  _el('rSync').checked = Boolean(values.sync_issues);
  _el('rBranch').value = values.base_branch ?? '';
  // Um 'default' que a conexão padrão não oferece some quando a lista chega (model-combo.js).
  _modelCombo.setValue(values.model || '');
  _writeConnection(values.connection_id);
  _setSelect('rEffort', values.effort || 'medium');
  _el('rRetries').value = String(values.retry_max ?? 3);
  _writeBudget(values.token_budget);
  _el('rCheckpoint').value = String(values.checkpoint_enabled ?? true);
  _el('rLint').value = String(values.lint_enabled ?? true);
  _el('rCogBase').value = values.cognitive_base_url || '';
}

/** Lê e valida os padrões; marca os campos inválidos e devolve ``null`` se houver erro. */
function _readDefaults() {
  const branch = _el('rBranch').value.trim();
  const retries = Number(_el('rRetries').value);
  // Sem a lista de conexões (falha ao carregar), o campo fica de fora e o servidor mantém o
  // padrão atual.
  const connectionId = _connectionsLoaded ? _el('rConn').value : null;
  const model = _resolvedModel(connectionId);
  const budgetSet = _el('rBudgetMode').value === 'set';
  const budget = budgetSet ? parseTokenCount(_el('rBudget').value) : null;
  let valid = true;
  if (!branch) {
    _fieldError('rBranch', 'Informe a branch base.');
    valid = false;
  }
  if (model === null) {
    _fieldError('rModel', MODEL_REQUIRED);
    valid = false;
  }
  if (!Number.isInteger(retries) || retries < 1 || retries > 10) {
    _fieldError('rRetries', 'Use um número de 1 a 10.');
    valid = false;
  }
  if (budgetSet && budget === null) {
    _fieldError('rBudget', BUDGET_INVALID);
    valid = false;
  }
  if (!valid) {
    _containerEl.querySelector('#repoFormView .field.error')?.querySelector('input, select')?.focus();
    return null;
  }
  const defaults = {
    base_branch: branch,
    model,
    effort: _el('rEffort').value,
    checkpoint_enabled: _el('rCheckpoint').value === 'true',
    lint_enabled: _el('rLint').value === 'true',
    retry_max: retries,
    cognitive_base_url: _el('rCogBase').value.trim(),
    sync_issues: _el('rSync').checked,
    // Sempre enviado: null = sem limite (na edição, limpa o teto atual).
    token_budget: budget,
  };
  // '' remove o padrão na edição e significa "sem padrão" no cadastro.
  if (connectionId !== null) defaults.connection_id = connectionId;
  return defaults;
}

// ── lista ──
function _repoItem(repo) {
  const item = document.createElement('li');
  item.className = 'repo-item';
  const info = document.createElement('div');
  info.className = 'repo-item-info';
  const name = document.createElement('div');
  name.className = 'repo-item-name';
  name.textContent = repo.full_name;
  const meta = document.createElement('div');
  meta.className = 'repo-item-meta';
  meta.textContent = `branch ${repo.base_branch} · ${repo.task_count ?? 0} tarefa(s)`;
  info.append(name, meta);
  const editBtn = document.createElement('button');
  editBtn.type = 'button';
  editBtn.className = 'action-btn';
  editBtn.textContent = 'Editar';
  editBtn.setAttribute('aria-label', `Editar ${repo.full_name}`);
  editBtn.addEventListener('click', () => openRepoEdit(repo));
  item.append(info, editBtn);
  return item;
}

async function _renderList() {
  try {
    const { repos } = await api.fetchRepos();
    const items = repos || [];
    _el('repoList').replaceChildren(...items.map(_repoItem));
    _el('repoListEmpty').hidden = items.length > 0;
  } catch (e) {
    _showFooterError(`Erro ao carregar repositórios: ${e.message}`);
  }
}

export function openRepoList() {
  _openSeq += 1;
  _repo = null;
  _show('list');
  _renderList();
  _el('repoListNew').focus();
}

// ── cadastro ──
export async function openRepoCreate() {
  _openSeq += 1;
  const seq = _openSeq;
  _repo = null;
  _verified = null;
  _autoBranch = '';
  _el('rUrl').value = '';
  // O modelo começa vazio: 'default' só é preenchido quando a conexão escolhida o oferece.
  const defaults = {
    base_branch: '', model: '', effort: 'medium', retry_max: 3,
    checkpoint_enabled: true, lint_enabled: true, cognitive_base_url: '',
    sync_issues: true, connection_id: '', token_budget: null,
  };
  _writeDefaults(defaults);
  _setResult('', null);
  _clearIssues();
  _el('rSubmit').disabled = true;
  _show('create');
  _el('rUrl').focus();
  // A lista de conexões é recarregada antes de escrever a conexão padrão.
  const loaded = await _loadConnections();
  if (loaded && seq === _openSeq) _writeConnection(defaults.connection_id);
}

async function _verify() {
  if (_mode !== 'create') return;
  _clearErrors();
  const url = _el('rUrl').value.trim();
  if (!url) {
    _verified = null;
    _setResult('Informe a URL do repositório.', 'err');
    _clearIssues();
    _el('rSubmit').disabled = true;
    return;
  }
  const btn = _el('rVerify');
  btn.disabled = true;
  btn.textContent = 'Verificando...';
  try {
    const info = await api.verifyRepo(url);
    if (_mode !== 'create' || _el('rUrl').value.trim() !== url) return;  // a URL mudou no meio
    _verified = info;
    _setResult(`Repositório ${info.full_name} encontrado, com acesso de escrita.`, 'ok');
    const branch = _el('rBranch');
    if (!branch.value.trim() || branch.value === _autoBranch) {
      branch.value = info.default_branch || '';
      _autoBranch = branch.value;
    }
    _issues = Array.isArray(info.issues) ? info.issues : [];
    _renderIssues(_issues);
    _el('rSubmit').disabled = false;
  } catch (e) {
    if (_mode !== 'create' || _el('rUrl').value.trim() !== url) return;
    _verified = null;
    _setResult(e.message, 'err');
    _clearIssues();
    _el('rSubmit').disabled = true;
  } finally {
    btn.disabled = false;
    btn.textContent = VERIFY_LABEL;
  }
}

async function _submit() {
  _clearErrors();
  if (_mode === 'create' && !_verified) {
    _setResult('Verifique o repositório no GitHub antes de cadastrar.', 'err');
    return;
  }
  const btn = _el('rSubmit');
  if (btn.disabled) return;
  const mode = _mode;
  const seq = _openSeq;
  if (!_modelCombo.getValue().trim()) {
    // A lista de modelos ainda pode estar chegando: é ela que diz se 'default' vale.
    btn.disabled = true;
    await _modelCombo.ready();
    btn.disabled = false;
    if (seq !== _openSeq || _mode !== mode || !_open) return;   // outra tela no meio
  }
  const defaults = _readDefaults();
  if (!defaults) return;
  const editing = _repo;
  btn.disabled = true;
  btn.textContent = mode === 'edit' ? 'Salvando...' : 'Cadastrando...';
  try {
    if (mode === 'create') {
      const repo = await api.createRepo({
        url: _el('rUrl').value.trim(),
        ...defaults,
        import_issues: _checkedIssues(),
        offered_issues: _offeredIssues(),
      });
      close();
      _onChanged?.(repo, 'created');
      if (repo.imported_issues > 0) {
        showToast(`${repo.imported_issues} tarefa(s) trazida(s) para o backlog`);
      }
    } else if (editing) {
      const repo = await api.updateRepo(editing.id, defaults);
      close();
      _onChanged?.(repo, 'updated');
    }
  } catch (e) {
    if (e.field === 'connection_id') _fieldError('rConn', e.message);
    else if (e.field === 'model') _fieldError('rModel', e.message);
    else if (e.field === 'token_budget' && _el('rBudgetMode').value === 'set') _fieldError('rBudget', e.message);
    else _showFooterError(e.message);
  } finally {
    btn.disabled = _mode === 'create' && !_verified;
    btn.textContent = _submitLabel();
  }
}

// ── edição e remoção ──
export async function openRepoEdit(repo) {
  _openSeq += 1;
  const seq = _openSeq;
  _repo = repo;
  _verified = null;
  _el('rUrl').value = repo.url || '';
  _writeDefaults(repo);
  _setResult('', null);
  _clearIssues();   // na edição a lista de issues nunca aparece
  _el('rSubmit').disabled = false;
  _show('edit');
  _el('rBranch').focus();
  // A lista de conexões é recarregada antes de conferir a conexão padrão.
  const loaded = await _loadConnections();
  if (loaded && seq === _openSeq) _writeConnection(repo.connection_id);
}

async function _remove() {
  const repo = _repo;
  if (!repo) return;
  const confirmed = await confirmAction({
    title: 'Remover repositório',
    text: `Remover ${repo.full_name} da esteira? Nada é apagado no GitHub.`,
    confirmLabel: 'Remover',
  });
  if (!confirmed) return;
  const btn = _el('rRemove');
  btn.disabled = true;
  try {
    await api.deleteRepo(repo.id);
    openRepoList();
    _onChanged?.(repo, 'deleted');
  } catch (e) {
    _showFooterError(e.message);
  } finally {
    btn.disabled = false;
  }
}
