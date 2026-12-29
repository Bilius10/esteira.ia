/**
 * Seção 'Configuração' do formulário de tarefa: fica recolhida, com uma frase-resumo, e reúne
 * branch base, conexão, modelo, esforço, tentativas, teto de tokens, aprovação do plano,
 * padronização do código e base cognitiva. Nenhum termo interno aparece em texto visível.
 */
import * as api from './api.js';
import { createModelCombo } from './model-combo.js';
import {
  clearFieldError, el, field, formatTokenInput, formatTokens, parseTokenCount, setFieldError,
} from './utils.js';

export const CONN_GONE_TASK = 'A conexão desta tarefa não existe mais. Escolha outra.';
export const CONN_NONE_TASK = 'Escolha uma conexão para esta tarefa.';
export const CONN_GONE_REPO = 'A conexão padrão deste repositório não existe mais. Escolha outra.';
export const MODEL_REQUIRED = 'Escolha ou digite o modelo';
export const BUDGET_INVALID = 'Informe um número inteiro de tokens maior que zero.';
const DEFAULT_MODEL = 'default';

const EFFORTS = [
  ['low', 'Baixo'], ['medium', 'Médio'], ['high', 'Alto'], ['xhigh', 'Muito alto'], ['max', 'Máximo'],
];
const EFFORT_LABEL = new Map(EFFORTS);

function _option(value, text) {
  return el('option', { value, text });
}

/**
 * Cria a seção. ``onChange`` avisa cada mudança. Com ``optionalConnection`` (padrões de um
 * repositório), a conexão pode ficar vazia e o modelo vazio vale como 'default'. Com
 * ``open``, a seção já começa aberta.
 */
export function createTaskConfig(container, {
  onChange = null, optionalConnection = false, open = false, title = 'Configuração',
} = {}) {
  let connections = [];
  let connectionsLoaded = false;
  let comboConnId = null;
  let cliKinds = new Set();
  let combo = null;

  const details = el('details', { class: 'cfg', open: open || undefined });
  const summary = el('summary', { 'data-focus-key': 'cfg' });
  summary.appendChild(el('b', { text: title }));
  const resumo = el('span', { class: 'sum' });
  summary.appendChild(resumo);
  details.appendChild(summary);
  const body = el('div', { class: 'cfg-body' });
  details.appendChild(body);
  container.appendChild(details);

  const branch = el('input', { type: 'text', id: 'cBranch', autocapitalize: 'off', value: 'main' });
  const connSelect = el('select', { id: 'cConn' },
    _option('', optionalConnection ? 'Sem conexão padrão' : 'Escolha uma conexão'));
  const connNew = el('a', { class: 'link', href: '#/conexoes/nova', text: 'Cadastrar conexão' });
  const effort = el('select', { id: 'cEffort' }, ...EFFORTS.map(([v, t]) => _option(v, t)));
  effort.value = 'medium';
  const retries = el('input', { type: 'number', id: 'cRetries', min: '1', max: '10', value: '3' });
  const budgetMode = el('select', { id: 'cBudgetMode' },
    _option('none', 'Sem limite'), _option('set', 'Definir teto'));
  const budget = el('input', {
    type: 'text', id: 'cBudget', inputmode: 'numeric', autocomplete: 'off', placeholder: '500.000',
  });
  const checkpoint = el('input', { type: 'checkbox', id: 'cCheckpoint' });
  checkpoint.checked = true;
  const lint = el('input', { type: 'checkbox', id: 'cLint' });
  lint.checked = true;
  const cogBase = el('input', { type: 'url', id: 'cCogBase', placeholder: 'https://...' });

  const groupCode = el('div', { class: 'grp' });
  groupCode.appendChild(el('h3', { text: 'Código' }));
  groupCode.appendChild(field('cBranch', 'Branch base', branch));

  const groupModel = el('div', { class: 'grp' });
  groupModel.appendChild(el('h3', { text: 'Modelo' }));
  groupModel.appendChild(field('cConn', 'Conexão', connSelect, { link: connNew }));
  const modelField = el('div', { class: 'f', 'data-field': 'cModel' });
  groupModel.appendChild(modelField);
  groupModel.appendChild(field('cEffort', 'Esforço do modelo', effort, {
    hint: 'Quanto mais alto, mais o modelo pensa antes de responder.',
  }));

  const groupLimits = el('div', { class: 'grp' });
  groupLimits.appendChild(el('h3', { text: 'Limites' }));
  groupLimits.appendChild(field('cRetries', 'Tentativas (máximo)', retries));
  groupLimits.appendChild(field('cBudgetMode', 'Teto de tokens', budgetMode, {
    hint: 'Ao atingir o teto, a tarefa pausa e pergunta se deve continuar.',
  }));
  const budgetField = field('cBudget', 'Tokens', budget);
  budgetField.hidden = true;
  groupLimits.appendChild(budgetField);
  const cliNote = el('p', {
    class: 'note',
    hidden: true,
    text: 'Nesta conexão (CLI), o gasto só é conferido entre uma execução e outra do agente:'
      + ' uma execução em andamento vai até o fim e pode passar bastante do teto.',
  });
  groupLimits.appendChild(cliNote);

  const groupExtra = el('div', { class: 'grp' });
  groupExtra.appendChild(el('h3', { text: 'Antes e depois do código' }));
  groupExtra.appendChild(el('label', { class: 'ck' }, checkpoint,
    el('span', { text: 'Pedir minha aprovação do plano' })));
  groupExtra.appendChild(el('label', { class: 'ck' }, lint,
    el('span', { text: 'Padronizar o código no fim' })));
  groupExtra.appendChild(field('cCogBase', 'Base cognitiva', cogBase, {
    optional: true,
    hint: 'Endereço de uma página com o contexto do projeto.',
  }));

  body.append(groupModel, groupLimits, groupCode, groupExtra);
  combo = createModelCombo(modelField, { idPrefix: 'cModel' });
  combo.setValue('');

  function _connById(id) {
    if (id === null || id === undefined || id === '') return null;
    return connections.find((conn) => String(conn.id) === String(id)) || null;
  }

  function _setComboConnection(id, keepValue) {
    comboConnId = id || null;
    combo.setConnection(comboConnId, { keepValue });
    _syncBudget();
  }

  function _syncBudget() {
    const set = budgetMode.value === 'set';
    budgetField.hidden = !set;
    const conn = _connById(connSelect.value);
    cliNote.hidden = !(set && conn && cliKinds.has(conn.kind));
    if (!set) clearFieldError(container, 'cBudget');
  }

  /** Modelo a enviar: vazio só vale como 'default' quando a conexão o oferece (CLI). */
  function _resolvedModel() {
    const value = combo.getValue().trim();
    if (value) return value;
    if (optionalConnection && !connSelect.value) return DEFAULT_MODEL;
    return combo.offers(DEFAULT_MODEL) ? DEFAULT_MODEL : '';
  }

  function _summary() {
    const conn = _connById(connSelect.value);
    const model = _resolvedModel();
    const limit = budgetMode.value === 'set' ? parseTokenCount(budget.value) : null;
    const parts = [`Branch ${branch.value.trim() || 'main'}`];
    if (conn) parts.push(conn.name);
    if (model) parts.push(model);
    parts.push(EFFORT_LABEL.get(effort.value) || effort.value);
    parts.push(checkpoint.checked ? 'aprovação do plano ligada' : 'sem aprovação do plano');
    parts.push(limit ? `teto de ${formatTokens(limit)} tokens` : 'sem teto de tokens');
    return parts.join(' · ');
  }

  function _changed() {
    resumo.textContent = _summary();
    if (onChange) onChange();
  }

  connSelect.addEventListener('change', () => {
    clearFieldError(container, 'cConn');
    clearFieldError(container, 'cModel');
    _setComboConnection(connSelect.value || null, false);
    _changed();
  });
  budgetMode.addEventListener('change', () => {
    _syncBudget();
    if (budgetMode.value === 'set') budget.focus();
    _changed();
  });
  budget.addEventListener('input', () => clearFieldError(container, 'cBudget'));
  budget.addEventListener('blur', () => {
    const value = parseTokenCount(budget.value);
    if (value !== null) budget.value = formatTokenInput(value);
    _changed();
  });
  for (const node of [branch, effort, retries, checkpoint, lint, cogBase]) {
    node.addEventListener('change', _changed);
  }
  const modelInput = modelField.querySelector('#cModel');
  if (modelInput) {
    modelInput.addEventListener('input', () => clearFieldError(container, 'cModel'));
    modelInput.addEventListener('change', _changed);
  }

  /** Busca as conexões e recria as opções. Devolve se deu certo. */
  async function reloadConnections(selectId = null, changedId = null) {
    let list;
    try {
      ({ connections: list } = await api.fetchConnections());
    } catch {
      return false;
    }
    connections = list || [];
    connectionsLoaded = true;
    const current = connSelect.value;
    const placeholder = optionalConnection ? 'Sem conexão padrão'
      : (connections.length ? 'Escolha uma conexão' : 'Nenhuma conexão cadastrada');
    connSelect.replaceChildren(
      _option('', placeholder),
      ...connections.map((conn) => _option(
        String(conn.id),
        conn.name + (conn.last_test && conn.last_test.ok === false ? ' (com problema)' : ''),
      )),
    );
    connSelect.value = _connById(current) ? current : '';
    connSelect.disabled = connections.length === 0 && !optionalConnection;
    if (selectId && _connById(selectId)) {
      connSelect.value = String(selectId);
      clearFieldError(container, 'cConn');
      _setComboConnection(String(selectId), false);
    } else if (changedId && _connById(changedId) && connSelect.value === String(changedId)) {
      clearFieldError(container, 'cModel');
      _setComboConnection(String(changedId), true);
    } else if (connSelect.value !== comboConnId) {
      _setComboConnection(connSelect.value || null, true);
    }
    _syncBudget();
    _changed();
    return true;
  }

  api.fetchConnectionKinds()
    .then(({ kinds }) => {
      cliKinds = new Set((Array.isArray(kinds) ? kinds : [])
        .filter((kind) => kind.mode === 'cli').map((kind) => kind.kind));
      _syncBudget();
    })
    .catch(() => { cliKinds = new Set(); });

  _changed();

  return {
    /** Abre a seção (usado quando um campo dela tem erro). */
    open() {
      details.open = true;
    },
    /** Os valores dos campos, do jeito que vão para o servidor. */
    read() {
      return {
        base_branch: branch.value.trim() || 'main',
        connection_id: connSelect.value,
        model: _resolvedModel(),
        effort: effort.value,
        cognitive_base_url: cogBase.value.trim(),
        settings: {
          checkpoint_enabled: checkpoint.checked,
          lint_enabled: lint.checked,
          retry_max: parseInt(retries.value, 10) || 3,
          token_budget: budgetMode.value === 'set' ? parseTokenCount(budget.value) : null,
        },
      };
    },
    /** Preenche os campos a partir de um ``task_input``. */
    write(input) {
      const settings = input.settings || {};
      const limit = Number(settings.token_budget) > 0 ? Number(settings.token_budget) : null;
      branch.value = input.base_branch || 'main';
      combo.setValue(input.model ?? DEFAULT_MODEL);
      if (![...effort.options].some((o) => o.value === (input.effort || 'medium'))) {
        effort.appendChild(_option(input.effort, input.effort));
      }
      effort.value = input.effort || 'medium';
      retries.value = String(settings.retry_max ?? 3);
      budgetMode.value = limit ? 'set' : 'none';
      budget.value = limit ? formatTokenInput(limit) : '';
      checkpoint.checked = settings.checkpoint_enabled ?? true;
      lint.checked = settings.lint_enabled ?? true;
      cogBase.value = input.cognitive_base_url || '';
      _syncBudget();
      _changed();
    },
    /** Padrões do repositório escolhido (continuam editáveis). */
    async setRepoDefaults(repo) {
      if (!repo) return;
      branch.value = repo.base_branch || 'main';
      combo.setValue(repo.model || DEFAULT_MODEL);
      clearFieldError(container, 'cModel');
      const value = repo.effort || 'medium';
      if (![...effort.options].some((o) => o.value === value)) effort.appendChild(_option(value, value));
      effort.value = value;
      retries.value = String(repo.retry_max ?? 3);
      budgetMode.value = Number(repo.token_budget) > 0 ? 'set' : 'none';
      budget.value = Number(repo.token_budget) > 0 ? formatTokenInput(repo.token_budget) : '';
      checkpoint.checked = repo.checkpoint_enabled ?? true;
      lint.checked = repo.lint_enabled ?? true;
      cogBase.value = repo.cognitive_base_url || '';
      _syncBudget();
      if (!connectionsLoaded && !(await reloadConnections())) return;
      clearFieldError(container, 'cConn');
      if (repo.connection_id && _connById(repo.connection_id)) {
        connSelect.value = String(repo.connection_id);
      } else {
        connSelect.value = '';
        if (repo.connection_id) setFieldError(container, 'cConn', CONN_GONE_REPO);
      }
      _setComboConnection(connSelect.value || null, true);
      _changed();
    },
    /** Conexão de uma tarefa em edição: vazia e marcada se não existir mais. */
    applyTaskConnection(connectionId) {
      clearFieldError(container, 'cConn');
      if (connectionId && _connById(connectionId)) {
        connSelect.value = String(connectionId);
      } else {
        connSelect.value = '';
        if (connectionId || !optionalConnection) {
          details.open = true;
          setFieldError(container, 'cConn', connectionId ? CONN_GONE_TASK : CONN_NONE_TASK);
        }
      }
      _setComboConnection(connSelect.value || null, true);
      _changed();
    },
    /** Confere os campos; devolve a lista de campos com erro (vazia quando está tudo certo). */
    validate() {
      const bad = [];
      if (!connSelect.value.trim() && !optionalConnection) {
        setFieldError(container, 'cConn',
          connections.length ? 'Escolha uma conexão' : 'Cadastre uma conexão para criar a tarefa');
        bad.push('cConn');
      } else if (!_resolvedModel()) {
        setFieldError(container, 'cModel', MODEL_REQUIRED);
        bad.push('cModel');
      }
      if (!branch.value.trim()) {
        setFieldError(container, 'cBranch', 'Informe a branch base.');
        bad.push('cBranch');
      }
      const tries = Number(retries.value);
      if (!Number.isInteger(tries) || tries < 1 || tries > 10) {
        setFieldError(container, 'cRetries', 'Use um número de 1 a 10.');
        bad.push('cRetries');
      }
      if (budgetMode.value === 'set' && parseTokenCount(budget.value) === null) {
        setFieldError(container, 'cBudget', BUDGET_INVALID);
        bad.push('cBudget');
      }
      if (bad.length) details.open = true;
      return bad;
    },
    /** Mostra o erro que veio do servidor no campo certo. Devolve se achou o campo. */
    showServerError(fieldName, message) {
      const map = { connection_id: 'cConn', model: 'cModel', token_budget: 'cBudget' };
      const id = map[fieldName];
      if (!id) return false;
      details.open = true;
      setFieldError(container, id, message);
      return true;
    },
    /** A lista de modelos pode estar chegando: é ela que diz se 'default' vale. */
    ready() {
      return combo.getValue().trim() ? Promise.resolve() : combo.ready();
    },
    reloadConnections,
    summary: _summary,
  };
}
