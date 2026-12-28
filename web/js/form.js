import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';
import { openRepoCreate } from './repo-form.js';
import { openConnectionCreate } from './connections.js';
import { createModelCombo } from './model-combo.js';
import { formatTokenInput, parseTokenCount, repoShortName } from './utils.js';

const FIELD_IDS = ['fTitle', 'fDesc', 'fRepo', 'fBranch', 'fConn', 'fModel', 'fEffort', 'fRetries', 'fBudgetMode', 'fBudget', 'fCheckpoint', 'fLint', 'fCogBase'];
const EXTENSIBLE_SELECTS = new Set(['fEffort']);

const CONN_GONE_TASK = 'A conexão desta tarefa não existe mais. Escolha outra.';
const CONN_NONE_TASK = 'Escolha uma conexão para esta tarefa.';
const CONN_GONE_REPO = 'A conexão padrão deste repositório não existe mais. Escolha outra.';
const MODEL_REQUIRED = 'Escolha ou digite o modelo';
const BUDGET_INVALID = 'Informe um número inteiro de tokens maior que zero.';
// Modelo padrão da conta no CLI: só vale quando a conexão o oferece na lista de modelos.
const DEFAULT_MODEL = 'default';

let _containerEl = null;
let _editTaskId = null;
let _onSaved = null;
let _draft = null;
let _pendingFiles = [];      // File[] escolhidos e ainda não enviados
let _savedAttachments = [];  // nomes já gravados na run em edição
let _draftFiles = null;      // _pendingFiles da Nova Tarefa enquanto o formulário edita uma run
let _limits = null;          // limites de anexos do servidor (/api/health)
let _repos = [];             // repositórios cadastrados (GET /api/repos)
let _editIssue = null;       // issue de origem da tarefa em edição (o repositório fica bloqueado)
let _completing = false;     // modo "Completar tarefa": importada de uma issue e ainda incompleta
let _connections = [];       // conexões cadastradas (GET /api/connections), sem as chaves
let _connectionsLoaded = false;
let _modelCombo = null;      // campo Modelo (model-combo.js)
let _comboConnId = null;     // conexão cujos modelos estão no campo Modelo
let _cliKinds = new Set();   // tipos de conexão em modo CLI (GET /api/connections/kinds)

export function initForm(containerEl) {
  _containerEl = containerEl;
  containerEl.innerHTML = `
    <div class="modal-overlay" id="newTaskModal">
      <div class="new-task-drawer">
        <div class="ntd-header">
          <div class="ntd-title" id="formTitle">Nova Tarefa</div>
          <button class="ntd-close" id="formClose" title="Fechar (Esc)">✕</button>
        </div>
        <div class="ntd-body">
          <p class="field-hint form-issue-hint" id="fIssueHint" role="note" hidden></p>
          <div class="field field-repo">
            <div class="field-label-row">
              <label class="field-label" for="fRepo">Repositório</label>
              <button type="button" class="link-btn" id="fRepoNew">+ Cadastrar repositório</button>
            </div>
            <select id="fRepo"><option value="">Selecione um repositório</option></select>
            <p class="field-hint" id="fRepoHint" hidden>Os campos abaixo já vêm com os padrões do repositório.</p>
            <div class="repo-empty" id="fRepoEmpty" hidden>Nenhum repositório cadastrado. Cadastre o primeiro para criar tarefas.</div>
          </div>
          <div class="field">
            <label class="field-label" for="fTitle">Título</label>
            <input type="text" id="fTitle" placeholder="Nome da tarefa">
          </div>
          <div class="field">
            <label class="field-label" for="fDesc">Descrição</label>
            <textarea id="fDesc" placeholder="Descreva o que deve ser feito..."></textarea>
          </div>
          <div class="field">
            <label class="field-label" for="fBranch">Branch Base</label>
            <input type="text" autocapitalize="off" id="fBranch" value="main">
          </div>
          <div class="field" id="fConnField">
            <div class="field-label-row">
              <label class="field-label" for="fConn">Conexão</label>
              <button type="button" class="link-btn" id="fConnNew">+ Nova conexão</button>
            </div>
            <select id="fConn"><option value="">Escolha uma conexão</option></select>
            <div class="repo-empty" id="fConnEmpty" hidden>Nenhuma conexão cadastrada. <button type="button" class="link-btn" id="fConnEmptyBtn">Cadastrar conexão</button></div>
          </div>
          <div class="field" id="fModelField"></div>
          <div class="field-row">
            <div class="field">
              <label class="field-label" for="fEffort">Effort</label>
              <select id="fEffort">
                <option value="low">Low</option>
                <option value="medium" selected>Medium</option>
                <option value="high">High</option>
                <option value="xhigh">XHigh</option>
                <option value="max">Max</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label" for="fRetries">Tentativas (máx.)</label>
              <input type="number" id="fRetries" value="3" min="1" max="10">
            </div>
          </div>
          <div class="field-row">
            <div class="field">
              <label class="field-label" for="fBudgetMode">Teto de tokens</label>
              <select id="fBudgetMode" aria-describedby="fBudgetHint">
                <option value="none" selected>Sem limite</option>
                <option value="set">Definir teto</option>
              </select>
            </div>
            <div class="field budget-field" id="fBudgetField" hidden>
              <label class="field-label" for="fBudget">Tokens</label>
              <input type="text" id="fBudget" inputmode="numeric" autocomplete="off" placeholder="500.000" aria-describedby="fBudgetHint">
            </div>
          </div>
          <p class="field-hint budget-hint" id="fBudgetHint">Ao atingir o teto, a tarefa pausa e pergunta se deve continuar.</p>
          <p class="note budget-cli-note" id="fBudgetCliNote" hidden>Nesta conexão (CLI), o gasto só é conferido entre uma execução e outra do agente: uma execução em andamento vai até o fim e pode passar bastante do teto.</p>
          <div class="field-row">
            <div class="field">
              <label class="field-label" for="fCheckpoint">Checkpoint</label>
              <select id="fCheckpoint">
                <option value="true" selected>Habilitado</option>
                <option value="false">Desabilitado</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label" for="fLint">Lint</label>
              <select id="fLint">
                <option value="true" selected>Habilitado</option>
                <option value="false">Desabilitado</option>
              </select>
            </div>
          </div>
          <div class="field">
            <label class="field-label" for="fFiles">Anexos (opcional)</label>
            <input type="file" id="fFiles" multiple class="file-input">
            <ul class="attach-list" id="fFileList"></ul>
          </div>
          <div class="field">
            <label class="field-label" for="fCogBase">Base Cognitiva (URL opcional)</label>
            <input type="url" id="fCogBase" placeholder="https://...">
          </div>
        </div>
        <div class="ntd-footer">
          <button class="btn-cancel" id="formCancel">Cancelar</button>
          <button class="btn-start" id="formSubmit">Criar Tarefa</button>
        </div>
      </div>
    </div>
  `;

  // O input do campo Modelo mantém o id fModel. Começa vazio: 'default' só entra quando a
  // conexão escolhida o oferece.
  _modelCombo = createModelCombo(containerEl.querySelector('#fModelField'), { idPrefix: 'fModel' });
  _modelCombo.setValue('');
  const modelInput = containerEl.querySelector('#fModel');
  modelInput.addEventListener('input', () => _clearFieldError('fModel'));
  modelInput.addEventListener('change', () => _clearFieldError('fModel'));

  containerEl.querySelector('#formClose').addEventListener('click', closeForm);
  containerEl.querySelector('#formCancel').addEventListener('click', closeForm);
  containerEl.querySelector('#formSubmit').addEventListener('click', submitForm);
  containerEl.querySelector('#fRepoNew').addEventListener('click', () => openRepoCreate());
  containerEl.querySelector('#fConnNew').addEventListener('click', () => openConnectionCreate());
  containerEl.querySelector('#fConnEmptyBtn').addEventListener('click', () => openConnectionCreate());
  // Só em ação do usuário: abrir uma tarefa para edição não sobrescreve os valores dela.
  containerEl.querySelector('#fRepo').addEventListener('change', _applyRepoDefaults);
  containerEl.querySelector('#fConn').addEventListener('change', _onConnectionChange);

  // Teto de tokens: o campo Tokens só aparece em "Definir teto" e aceita separador de milhar.
  const budgetMode = containerEl.querySelector('#fBudgetMode');
  const budgetInput = containerEl.querySelector('#fBudget');
  budgetMode.addEventListener('change', () => {
    _syncBudget();
    if (budgetMode.value === 'set') budgetInput.focus();
  });
  budgetInput.addEventListener('input', () => _clearFieldError('fBudget'));
  budgetInput.addEventListener('blur', _reformatBudget);

  const overlay = containerEl.querySelector('#newTaskModal');
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) closeForm();
  });

  const fileInput = containerEl.querySelector('#fFiles');
  fileInput.addEventListener('change', () => {
    _addPendingFiles(fileInput.files);
    fileInput.value = '';
    _renderFiles();
  });

  // Limites para validar antes do envio; sem eles, o servidor continua validando.
  api.fetchHealth()
    .then((health) => { _limits = health?.attachments || null; })
    .catch(() => {});

  // Tipos em modo CLI: neles a nota do teto explica que a conferência é entre execuções.
  api.fetchConnectionKinds()
    .then(({ kinds }) => {
      _cliKinds = new Set((Array.isArray(kinds) ? kinds : []).filter(k => k.mode === 'cli').map(k => k.kind));
      _syncBudget();
    })
    .catch(() => { _cliKinds = new Set(); });
}

/**
 * Abre o formulário de Nova Tarefa.
 *
 * Com ``repoId`` (aba de repositório escolhida no quadro), o repositório já vem
 * selecionado. Se o rascunho estava sem repositório ou com outro, vale o da aba e só
 * os padrões do repositório são trocados (branch, conexão, modelo, effort, tentativas,
 * teto de tokens, checkpoint, lint e base cognitiva); título, descrição e anexos do
 * rascunho ficam. Se o rascunho já está com esse repositório, nada muda, para não perder
 * ajustes manuais nos padrões. O modo edição nunca é afetado. Sem nenhuma conexão (e já com
 * repositório), o foco vai para o botão de cadastrar conexão.
 */
export function openForm(repoId = null) {
  _containerEl.querySelector('#newTaskModal').classList.add('open');
  _containerEl.querySelector('#fRepo').focus();
  overlayOpened(hideForm);
  const connectionsLoad = _loadConnections();
  _loadRepos().then(async (loaded) => {
    const connectionsLoaded = await connectionsLoad;
    if (connectionsLoaded) _syncComboConnection();
    if (loaded && _isOpen()) {
      if (!_repos.length) {
        _containerEl.querySelector('#fRepoNew').focus();
      } else if (connectionsLoaded && !_connections.length && _editTaskId === null) {
        _containerEl.querySelector('#fConnEmptyBtn').focus();
      }
    }
    if (!loaded || repoId === null || repoId === undefined) return;
    if (_editTaskId !== null || !_isOpen() || !_repoById(repoId)) return;
    const select = _containerEl.querySelector('#fRepo');
    if (select.value !== String(repoId)) {
      select.value = String(repoId);
      _applyRepoDefaults();
    }
  });
}

/**
 * Abre o formulário em modo edição, preenchido com o ``task_input`` de uma run não iniciada.
 *
 * Numa tarefa trazida de uma issue, mostra o aviso de que o GitHub não muda e bloqueia o
 * repositório. Enquanto ela estiver incompleta, o formulário vira "Completar tarefa". Se a
 * conexão da tarefa não existe mais (ou ela não tem conexão), o campo fica vazio e marcado.
 * Um modelo ``'default'`` some quando a conexão da tarefa não o oferece.
 */
export async function openEditForm(taskId, taskInput, onSaved) {
  if (_editTaskId === null) {
    _draft = _readValues();
    _draftFiles = _pendingFiles;
  }
  _editTaskId = taskId;
  _onSaved = onSaved;
  _editIssue = taskInput.issue || null;
  _completing = Boolean(taskInput.issue && taskInput.needs_completion);
  _clearErrors();
  const settings = taskInput.settings || {};
  const budget = Number(settings.token_budget) > 0 ? Number(settings.token_budget) : null;
  _writeValues({
    fTitle: taskInput.title ?? '',
    fDesc: taskInput.description ?? '',
    fRepo: String(taskInput.repo_id ?? ''),
    fBranch: taskInput.base_branch || 'main',
    fConn: taskInput.connection_id || '',
    fModel: taskInput.model ?? DEFAULT_MODEL,
    fEffort: taskInput.effort ?? 'medium',
    fRetries: String(settings.retry_max ?? 3),
    fBudgetMode: budget ? 'set' : 'none',
    fBudget: budget ? formatTokenInput(budget) : '',
    fCheckpoint: String(settings.checkpoint_enabled ?? true),
    fLint: String(settings.lint_enabled ?? true),
    fCogBase: taskInput.cognitive_base_url || '',
  });
  _setRepoHint(false);
  _applyIssueLock();
  _pendingFiles = [];
  _savedAttachments = [...(taskInput.attachments || [])];
  _renderFiles();
  _setMode(true);
  _containerEl.querySelector('#newTaskModal').classList.add('open');
  _containerEl.querySelector(_completing ? '#fDesc' : '#fTitle').focus();
  overlayOpened(hideForm);

  const [, connectionsLoaded] = await Promise.all([_loadRepos(), _loadConnections()]);
  if (_editTaskId !== taskId) return;   // o formulário foi fechado ou trocou de tarefa
  let repo = _repoById(taskInput.repo_id);
  if (!repo && taskInput.repo_url) {
    // Runs migradas: o task_input.json antigo não tem repo_id; vale a URL da tarefa.
    const short = repoShortName(taskInput.repo_url).replace(/\/+$/, '').toLowerCase();
    repo = _repos.find(r => String(r.full_name).toLowerCase() === short) || null;
  }
  const select = _containerEl.querySelector('#fRepo');
  select.value = repo ? String(repo.id) : '';
  if (_editIssue !== null) select.disabled = true;   // o reload das opções não desbloqueia
  _setRepoHint(Boolean(repo));
  if (connectionsLoaded) _applyTaskConnection(taskInput.connection_id);
}

export function closeForm() {
  dismissOverlay(hideForm);
}

/** Recarrega o select de repositórios; com ``selectId``, escolhe esse e aplica os padrões. */
export async function reloadRepos(selectId = null) {
  await _loadRepos();
  if (selectId === null || selectId === undefined) return;
  _containerEl.querySelector('#fRepo').value = String(selectId);
  _applyRepoDefaults();
}

/**
 * Recarrega o select de conexões. Com ``selectId`` (conexão recém-cadastrada), escolhe essa
 * conexão e troca a lista de modelos, como numa escolha do usuário. Com ``changedId``
 * (conexão editada ou testada), recarrega a lista de modelos só se ela é a conexão escolhida,
 * mantendo o modelo digitado; as outras conexões não recarregam a lista.
 */
export async function reloadConnections(selectId = null, changedId = null) {
  if (!_containerEl) return;
  const loaded = await _loadConnections();
  if (!loaded) return;
  if (selectId) {
    if (!_connById(selectId)) return;
    _connSelect().value = String(selectId);
    _clearFieldError('fConn');
    _setComboConnection(String(selectId), false);
    return;
  }
  if (changedId && _connById(changedId) && _connSelect().value === String(changedId)) {
    _clearFieldError('fModel');
    _setComboConnection(String(changedId), true);
  }
}

function _isOpen() {
  return _containerEl.querySelector('#newTaskModal').classList.contains('open');
}

/** Só esconde: fechar sem querer não perde o que foi digitado. Na edição, volta ao rascunho de Nova Tarefa. */
function hideForm() {
  _containerEl.querySelector('#newTaskModal').classList.remove('open');
  if (_editTaskId !== null) _leaveEditMode();
}

function _leaveEditMode() {
  _clearErrors();
  _containerEl.querySelectorAll('option[data-extra]').forEach(o => o.remove());
  if (_draft) _writeValues(_draft);
  _draft = null;
  _setComboConnection(_connSelect().value || null, true);
  _pendingFiles = _draftFiles || [];
  _draftFiles = null;
  _savedAttachments = [];
  _renderFiles();
  _editTaskId = null;
  _onSaved = null;
  _editIssue = null;
  _completing = false;
  _applyIssueLock();
  _setMode(false);
  _setRepoHint(Boolean(_repoById(_containerEl.querySelector('#fRepo').value)));
}

/**
 * Aviso da issue e bloqueio do repositório. O texto da issue entra só por ``textContent``.
 * Sem issue, esconde o aviso, mostra "+ Cadastrar repositório" e libera o select.
 */
function _applyIssueLock() {
  const hint = _containerEl.querySelector('#fIssueHint');
  const select = _containerEl.querySelector('#fRepo');
  const newRepoBtn = _containerEl.querySelector('#fRepoNew');
  if (_editIssue) {
    hint.textContent = `Título e descrição vieram da issue #${Number(_editIssue.number)}. O que você mudar aqui não altera o GitHub.`;
    hint.hidden = false;
    select.disabled = true;
    newRepoBtn.hidden = true;
    return;
  }
  hint.textContent = '';
  hint.hidden = true;
  newRepoBtn.hidden = false;
  select.disabled = _repos.length === 0;
}

function _setMode(edit) {
  let title = edit ? 'Editar Tarefa' : 'Nova Tarefa';
  if (_completing) title = 'Completar tarefa';
  _containerEl.querySelector('#formTitle').textContent = title;
  _containerEl.querySelector('#formSubmit').textContent = _submitLabel();
}

function _submitLabel() {
  if (_completing) return 'Salvar no backlog';
  return _editTaskId !== null ? 'Salvar alterações' : 'Criar Tarefa';
}

/** Valores crus (sem trim) dos campos, para guardar e restaurar o rascunho. */
function _readValues() {
  const values = {};
  for (const id of FIELD_IDS) {
    values[id] = id === 'fModel' ? _modelCombo.getValue() : _containerEl.querySelector(`#${id}`).value;
  }
  return values;
}

/** Preenche os campos só por ``.value``: dados do usuário nunca viram HTML. */
function _writeValues(values) {
  for (const id of FIELD_IDS) {
    const value = values[id] ?? '';
    if (id === 'fModel') {
      _modelCombo.setValue(value);
      continue;
    }
    const el = _containerEl.querySelector(`#${id}`);
    if (id === 'fConn') {
      _ensureConn(el, value);
      continue;
    }
    if (EXTENSIBLE_SELECTS.has(id)) _ensureOption(el, value);
    el.value = value;
  }
  _syncBudget();
}

function _ensureOption(select, value) {
  if (!value || [...select.options].some(o => o.value === value)) return;
  const option = document.createElement('option');
  option.value = value;
  option.textContent = value;
  option.dataset.extra = '1';
  select.appendChild(option);
}

/** Escolhe a conexão no select só se ela ainda existir; senão o select fica vazio. */
function _ensureConn(select, value) {
  select.value = _connById(value) ? String(value) : '';
}

// ── repositório ──
function _repoById(id) {
  if (id === null || id === undefined || id === '') return null;
  return _repos.find(r => String(r.id) === String(id)) || null;
}

function _setRepoHint(visible) {
  _containerEl.querySelector('#fRepoHint').hidden = !visible;
}

/** Busca os repositórios e recria as opções do select. Devolve se deu certo. */
async function _loadRepos() {
  let repos;
  try {
    ({ repos } = await api.fetchRepos());
  } catch (e) {
    _showFooterError(`Erro ao carregar repositórios: ${e.message}`);
    return false;
  }
  _repos = repos || [];
  const select = _containerEl.querySelector('#fRepo');
  const current = select.value;
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = 'Selecione um repositório';
  const options = _repos.map((repo) => {
    const option = document.createElement('option');
    option.value = String(repo.id);
    option.textContent = repo.full_name;
    return option;
  });
  select.replaceChildren(placeholder, ...options);
  select.value = _repoById(current) ? current : '';
  const empty = _repos.length === 0;
  select.disabled = empty || _editIssue !== null;
  _containerEl.querySelector('#fRepoEmpty').hidden = !empty;
  if (!select.value) _setRepoHint(false);
  return true;
}

/**
 * Preenche os campos com os padrões do repositório escolhido (continuam editáveis). O modelo
 * padrão ``'default'`` some quando a conexão padrão não o oferece (ver model-combo.js).
 */
async function _applyRepoDefaults() {
  const repo = _repoById(_containerEl.querySelector('#fRepo').value);
  if (!repo) {
    _setRepoHint(false);
    return;
  }
  const model = repo.model || DEFAULT_MODEL;
  const effort = repo.effort || 'medium';
  _containerEl.querySelector('#fBranch').value = repo.base_branch || 'main';
  _modelCombo.setValue(model);
  _clearFieldError('fModel');
  _ensureOption(_containerEl.querySelector('#fEffort'), effort);
  _containerEl.querySelector('#fEffort').value = effort;
  _containerEl.querySelector('#fRetries').value = String(repo.retry_max ?? 3);
  _writeBudget(repo.token_budget);
  _containerEl.querySelector('#fCheckpoint').value = String(repo.checkpoint_enabled ?? true);
  _containerEl.querySelector('#fLint').value = String(repo.lint_enabled ?? true);
  _containerEl.querySelector('#fCogBase').value = repo.cognitive_base_url || '';
  _setRepoHint(true);
  // A conexão padrão só é conferida com a lista de conexões carregada.
  if (!_connectionsLoaded && !(await _loadConnections())) return;
  if (_containerEl.querySelector('#fRepo').value !== String(repo.id)) return;   // trocou no meio
  _applyRepoConnection(repo.connection_id);
}

// ── teto de tokens ──
function _budgetMode() {
  return _containerEl.querySelector('#fBudgetMode').value === 'set' ? 'set' : 'none';
}

/** Teto a enviar: o número digitado em "Definir teto" ou ``null`` (sem limite). */
function _budgetValue() {
  return _budgetMode() === 'set' ? parseTokenCount(_containerEl.querySelector('#fBudget').value) : null;
}

/** Preenche o teto (``null`` ou ausente = Sem limite). */
function _writeBudget(limit) {
  const has = Number(limit) > 0;
  _containerEl.querySelector('#fBudgetMode').value = has ? 'set' : 'none';
  _containerEl.querySelector('#fBudget').value = has ? formatTokenInput(limit) : '';
  _syncBudget();
}

/**
 * Mostra o campo Tokens só em "Definir teto" e a nota do CLI quando a conexão escolhida é de
 * um tipo em modo CLI (lá o gasto só é conferido entre uma execução e outra).
 */
function _syncBudget() {
  if (!_containerEl) return;
  const mode = _containerEl.querySelector('#fBudgetMode');
  if (mode.value !== 'set' && mode.value !== 'none') mode.value = 'none';
  const set = mode.value === 'set';
  _containerEl.querySelector('#fBudgetField').hidden = !set;
  const conn = _connById(_connSelect().value);
  _containerEl.querySelector('#fBudgetCliNote').hidden = !(set && conn && _cliKinds.has(conn.kind));
  if (!set) _clearFieldError('fBudget');
}

/** Reescreve o número digitado com separador de milhar (só quando ele é válido). */
function _reformatBudget() {
  const input = _containerEl.querySelector('#fBudget');
  const value = parseTokenCount(input.value);
  if (value !== null) input.value = formatTokenInput(value);
}

// ── conexão ──
function _connSelect() {
  return _containerEl.querySelector('#fConn');
}

function _connById(id) {
  if (id === null || id === undefined || id === '') return null;
  return _connections.find(c => String(c.id) === String(id)) || null;
}

/** Troca a conexão cujos modelos aparecem no campo Modelo (e a nota do teto no CLI). */
function _setComboConnection(id, keepValue) {
  _comboConnId = id || null;
  _modelCombo.setConnection(_comboConnId, { keepValue });
  _syncBudget();
}

/**
 * Garante que o campo Modelo mostra os modelos da conexão escolhida, sem mexer no valor, ou
 * tenta de novo se a última carga da lista falhou.
 */
function _syncComboConnection() {
  const id = _connSelect().value || null;
  if (id !== _comboConnId || (id && _modelCombo.failed())) _setComboConnection(id, true);
}

/** Troca de conexão feita pelo usuário: o modelo some se não estiver na lista nova. */
function _onConnectionChange() {
  _clearFieldError('fConn');
  _clearFieldError('fModel');
  _setComboConnection(_connSelect().value || null, false);
  _syncBudget();
}

/**
 * Busca as conexões e recria as opções do select. O nome entra só por ``textContent``.
 * Mantém a escolha atual se ela ainda existir. Devolve se deu certo.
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
  const select = _connSelect();
  const current = select.value;
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = 'Escolha uma conexão';
  const options = _connections.map((conn) => {
    const option = document.createElement('option');
    option.value = String(conn.id);
    option.textContent = conn.name + (conn.last_test && conn.last_test.ok === false ? ' (com problema)' : '');
    return option;
  });
  select.replaceChildren(placeholder, ...options);
  select.value = _connById(current) ? current : '';
  if (current && !select.value) _setComboConnection(null, true);   // a conexão escolhida sumiu
  const empty = _connections.length === 0;
  select.disabled = empty;
  _containerEl.querySelector('#fConnEmpty').hidden = !empty;
  _syncBudget();
  return true;
}

/** Conexão de uma tarefa em edição: vazia e marcada se não existir mais. */
function _applyTaskConnection(connectionId) {
  const select = _connSelect();
  _clearFieldError('fConn');
  if (connectionId && _connById(connectionId)) {
    select.value = String(connectionId);
  } else {
    select.value = '';
    _fieldError('fConn', connectionId ? CONN_GONE_TASK : CONN_NONE_TASK);
  }
  _setComboConnection(select.value || null, true);
}

/** Conexão padrão do repositório: vazia e marcada se não existir mais. */
function _applyRepoConnection(connectionId) {
  const select = _connSelect();
  _clearFieldError('fConn');
  if (connectionId && _connById(connectionId)) {
    select.value = String(connectionId);
  } else {
    select.value = '';
    if (connectionId) _fieldError('fConn', CONN_GONE_REPO);
  }
  _setComboConnection(select.value || null, true);
}

/**
 * Modelo a enviar: o digitado ou escolhido; vazio só vale como ``'default'`` quando a conexão
 * escolhida oferece esse modelo (CLI). Devolve '' quando falta o modelo.
 */
function _resolvedModel() {
  const value = _modelCombo.getValue().trim();
  if (value) return value;
  return _modelCombo.offers(DEFAULT_MODEL) ? DEFAULT_MODEL : '';
}

// ── anexos ──
function _addPendingFiles(fileList) {
  for (const file of fileList) {
    const repeated = _pendingFiles.some(f => f.name === file.name && f.size === file.size);
    if (!repeated) _pendingFiles = [..._pendingFiles, file];
  }
}

function _formatSize(bytes) {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

/** Item da lista de anexos. Nomes vêm do usuário: só ``textContent``, nunca HTML. */
function _fileItem(name, detail, onRemove) {
  const item = document.createElement('li');
  item.className = 'attach-item';
  const nameEl = document.createElement('span');
  nameEl.className = 'attach-name';
  nameEl.textContent = name;
  nameEl.title = name;
  const sizeEl = document.createElement('span');
  sizeEl.className = 'attach-size';
  sizeEl.textContent = detail;
  const removeBtn = document.createElement('button');
  removeBtn.type = 'button';
  removeBtn.className = 'attach-remove';
  removeBtn.textContent = '✕';
  removeBtn.title = 'Remover anexo';
  removeBtn.setAttribute('aria-label', `Remover ${name}`);
  removeBtn.addEventListener('click', onRemove);
  item.append(nameEl, sizeEl, removeBtn);
  return item;
}

function _renderFiles() {
  const list = _containerEl.querySelector('#fFileList');
  list.replaceChildren();
  for (const name of _savedAttachments) {
    list.appendChild(_fileItem(name, 'enviado', () => _removeSaved(name)));
  }
  for (const file of _pendingFiles) {
    list.appendChild(_fileItem(file.name, _formatSize(file.size), () => {
      _pendingFiles = _pendingFiles.filter(f => f !== file);
      _renderFiles();
    }));
  }
}

async function _removeSaved(name) {
  const taskId = _editTaskId;
  if (taskId === null) return;
  try {
    const result = await api.deleteAttachment(taskId, name);
    if (_editTaskId !== taskId) return;
    _savedAttachments = [...(result.attachments || [])];
    _renderFiles();
  } catch (e) {
    _showFooterError(`Erro: ${e.message}`);
  }
}

/** Confere os limites do servidor antes de enviar; marca o campo quando algum estoura. */
function _validateFiles() {
  if (!_limits) return true;
  let msg = '';
  const count = _savedAttachments.length + _pendingFiles.length;
  const tooBig = _pendingFiles.find(f => f.size > _limits.max_file_bytes);
  const total = _pendingFiles.reduce((sum, f) => sum + f.size, 0);
  if (count > _limits.max_files) {
    msg = `Máximo de ${_limits.max_files} anexo(s) por tarefa`;
  } else if (tooBig) {
    msg = `${tooBig.name} passa do limite de ${_formatSize(_limits.max_file_bytes)} por arquivo`;
  } else if (total > _limits.max_total_bytes) {
    msg = `Os anexos passam do limite total de ${_formatSize(_limits.max_total_bytes)}`;
  }
  if (!msg) return true;
  const field = _containerEl.querySelector('#fFiles').closest('.field');
  field.classList.add('error');
  const errEl = document.createElement('div');
  errEl.className = 'error-msg';
  errEl.textContent = msg;
  _containerEl.querySelector('#fFileList').after(errEl);
  return false;
}

function resetForm() {
  _clearErrors();
  _containerEl.querySelector('#fTitle').value = '';
  _containerEl.querySelector('#fDesc').value = '';
  _containerEl.querySelector('#fRepo').value = '';
  _setRepoHint(false);
  _containerEl.querySelector('#fBranch').value = 'main';
  _connSelect().value = '';
  _setComboConnection(null, true);
  _modelCombo.setValue('');
  _containerEl.querySelector('#fEffort').value = 'medium';
  _containerEl.querySelector('#fRetries').value = '3';
  _writeBudget(null);
  _containerEl.querySelector('#fCheckpoint').value = 'true';
  _containerEl.querySelector('#fLint').value = 'true';
  _containerEl.querySelector('#fCogBase').value = '';
  _pendingFiles = [];
  _savedAttachments = [];
  _renderFiles();
}

function _clearErrors() {
  _containerEl.querySelectorAll('.field.error').forEach(f => f.classList.remove('error'));
  _containerEl.querySelectorAll('.error-msg').forEach(m => m.remove());
}

function _clearFieldError(id) {
  const field = _containerEl.querySelector(`#${id}`).closest('.field');
  field.classList.remove('error');
  field.querySelectorAll('.error-msg').forEach(m => m.remove());
}

/** Mensagem junto do campo. No Modelo, ela vai logo abaixo da combobox. */
function _fieldError(id, text) {
  const el = _containerEl.querySelector(`#${id}`);
  const field = el.closest('.field');
  field.classList.add('error');
  field.querySelectorAll('.error-msg').forEach(m => m.remove());
  const errEl = document.createElement('div');
  errEl.className = 'error-msg';
  errEl.textContent = text;
  (el.closest('.combo') || el).after(errEl);
}

function _showFooterError(text) {
  const footer = _containerEl.querySelector('.ntd-footer');
  let errEl = footer.querySelector('.error-msg');
  if (!errEl) {
    errEl = document.createElement('div');
    errEl.className = 'error-msg';
    footer.prepend(errEl);
  }
  errEl.textContent = text;
}

function validateForm() {
  _clearErrors();
  let valid = true;
  const fields = [
    { id: 'fRepo', msg: 'Escolha um repositório' },
    { id: 'fTitle', msg: 'Título é obrigatório' },
    { id: 'fDesc', msg: 'Descrição é obrigatória' },
    { id: 'fConn', msg: _connections.length ? 'Escolha uma conexão' : 'Cadastre uma conexão para criar a tarefa' },
  ];
  for (const f of fields) {
    const el = _containerEl.querySelector(`#${f.id}`);
    if (!el.value.trim()) {
      el.closest('.field').classList.add('error');
      el.insertAdjacentHTML('afterend', `<div class="error-msg">${f.msg}</div>`);
      valid = false;
    }
  }
  // Modelo: obrigatório com a conexão escolhida. Vazio só vale quando ela oferece 'default'
  // (CLI); numa conexão por API, 'default' seria recusado pelo provedor na execução.
  if (_connSelect().value && !_resolvedModel()) {
    _fieldError('fModel', MODEL_REQUIRED);
    valid = false;
  }
  // Teto de tokens: em "Definir teto", um inteiro positivo (aceita separador de milhar).
  if (_budgetMode() === 'set' && _budgetValue() === null) {
    _fieldError('fBudget', BUDGET_INVALID);
    valid = false;
  }
  // Primeiro campo com erro; sem conexões o select fica desabilitado e o foco vai ao cadastro.
  const first = _containerEl.querySelector('.field.error');
  const target = first?.querySelector('input, textarea, select');
  if (target && !target.disabled) target.focus();
  else first?.querySelector('.repo-empty button')?.focus();
  return valid;
}

function collectFormData() {
  // ``.value`` vale mesmo com o select desabilitado (tarefa trazida de uma issue).
  const repoValue = _containerEl.querySelector('#fRepo').value;
  return {
    title: _containerEl.querySelector('#fTitle').value.trim(),
    description: _containerEl.querySelector('#fDesc').value.trim(),
    repo_id: Number(repoValue),
    repo_url: _repoById(repoValue)?.url || '',
    base_branch: _containerEl.querySelector('#fBranch').value.trim() || 'main',
    model: _resolvedModel(),
    effort: _containerEl.querySelector('#fEffort').value,
    cognitive_base_url: _containerEl.querySelector('#fCogBase').value.trim(),
    connection_id: _connSelect().value,
    settings: {
      checkpoint_enabled: _containerEl.querySelector('#fCheckpoint').value === 'true',
      lint_enabled: _containerEl.querySelector('#fLint').value === 'true',
      retry_max: parseInt(_containerEl.querySelector('#fRetries').value, 10) || 3,
      token_budget: _budgetValue(),
    },
  };
}

async function submitForm() {
  const btn = _containerEl.querySelector('#formSubmit');
  if (btn.disabled) return;
  if (!_modelCombo.getValue().trim()) {
    // A lista de modelos ainda pode estar chegando: é ela que diz se 'default' vale.
    btn.disabled = true;
    try {
      await _modelCombo.ready();
    } finally {
      btn.disabled = false;
    }
  }
  const fieldsOk = validateForm();
  const filesOk = _validateFiles();
  if (!fieldsOk || !filesOk) return;
  const editId = _editTaskId;
  const onSaved = _onSaved;
  btn.disabled = true;
  btn.textContent = editId !== null ? 'Salvando...' : 'Criando...';
  try {
    if (editId !== null) {
      await api.updateRun(editId, collectFormData());
      const files = _pendingFiles;
      if (files.length) {
        const result = await api.uploadAttachments(editId, files);
        if (_editTaskId === editId) {
          _pendingFiles = [];
          _savedAttachments = [...(result.attachments || [])];
          _renderFiles();
        }
      }
      if (_editTaskId === editId) closeForm();   // o hide restaura o rascunho de Nova Tarefa
      onSaved?.();
    } else {
      const { task_id } = await api.createRun(collectFormData());
      const files = _pendingFiles;
      if (files.length) {
        try {
          await api.uploadAttachments(task_id, files);
        } catch (e) {
          // A tarefa já existe: limpar o formulário evita que um novo clique a duplique.
          resetForm();
          _showFooterError(`Tarefa criada, mas os anexos não foram enviados: ${e.message}. Edite a tarefa para anexar de novo.`);
          return;
        }
      }
      resetForm();
      closeForm();
    }
  } catch (e) {
    // Erro de um campo (ex.: conexão removida no meio) aparece junto dele.
    if (e.field === 'connection_id') _fieldError('fConn', e.message);
    else if (e.field === 'model') _fieldError('fModel', e.message);
    else if (e.field === 'token_budget' && _budgetMode() === 'set') _fieldError('fBudget', e.message);
    else _showFooterError(`Erro: ${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = _submitLabel();
  }
}
