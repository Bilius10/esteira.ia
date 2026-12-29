/**
 * Campo "Modelo" com busca: combobox acessível (lista com ``aria-activedescendant``) que
 * mostra os modelos da conexão escolhida e também aceita texto livre. Usado no formulário de
 * tarefa e nos padrões do repositório.
 *
 * * As respostas atrasadas da lista de modelos são descartadas (contador de pedido).
 * * O selo "testado" só informa: nenhum modelo é bloqueado.
 * * Cada opção mostra, na linha ``.combo-meta``, "padrão da conta" (só em ``'default'``), o
 *   contexto, o tamanho em disco (quando a conexão informa ``size_bytes``, ex.: "4,1 GB") e
 *   "sem ferramentas" para o modelo com
 *   ``supports_tools === false``. Escolher um modelo sem ferramentas acrescenta ao aviso do
 *   campo que ele não consegue ler o repositório.
 * * ``'default'`` (o modelo padrão da conta no CLI) só fica no campo quando a conexão o
 *   oferece; nas demais ele é limpo assim que a lista chega, e o campo vazio é preenchido com
 *   ``'default'`` quando a conexão o oferece.
 * * Quando a lista falha depois de uma troca de conexão feita pelo usuário, um ``'default'``
 *   no campo é limpo (sem lista não dá para saber se a conexão o aceita) e o aviso pede o nome
 *   do modelo. Os outros nomes digitados ficam.
 * * O aviso de falha tem o formato "Não foi possível listar os modelos (motivo). Digite o nome
 *   do modelo.", sem o ponto final do motivo vindo do servidor.
 * * ``failed()`` diz se a última carga da conexão atual falhou, e ``reload()`` tenta de novo
 *   com a mesma conexão, mantendo o valor.
 * * Todo texto vindo do servidor entra só por ``textContent``.
 */
import * as api from './api.js';

const PLACEHOLDER = 'Escolha ou digite o modelo';
const FREE_TEXT = 'Não está na lista? Digite o nome do modelo.';
const TESTED_HINT = 'Testado pela esteira.';
const UNTESTED_HINT = 'Este modelo ainda não foi testado pela esteira.';
const NO_TOOLS_HINT = 'Este modelo não usa ferramentas: ele não consegue ler o repositório e roda só com o prompt da etapa.';
const NO_TOOLS_META = 'sem ferramentas';
const DEFAULT_MODEL = 'default';
const DEFAULT_META = 'padrão da conta';
const TOKENS = new Intl.NumberFormat('pt-BR');
const ONE_DECIMAL = new Intl.NumberFormat('pt-BR', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const BYTES_PER_GB = 1e9;
const BYTES_PER_MB = 1e6;

/** Tamanho em disco em pt-BR: GB com uma casa ("4,1 GB") ou MB inteiros; vazio se inválido. */
export function formatSize(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value <= 0) return '';
  if (value >= BYTES_PER_GB) return `${ONE_DECIMAL.format(value / BYTES_PER_GB)} GB`;
  return `${TOKENS.format(Math.max(1, Math.round(value / BYTES_PER_MB)))} MB`;
}

/** Detalhes de um modelo: "padrão da conta", contexto, tamanho e "sem ferramentas", por ' · '. */
function metaText(model) {
  const parts = [];
  if (model.name === DEFAULT_MODEL) parts.push(DEFAULT_META);
  const context = Number(model.context_window);
  if (model.context_window && Number.isFinite(context) && context > 0) {
    parts.push(`contexto de ${TOKENS.format(context)} tokens`);
  }
  const size = formatSize(model.size_bytes);
  if (size) parts.push(size);
  if (model.supports_tools === false) parts.push(NO_TOOLS_META);
  return parts.join(' · ');
}

/**
 * Monta o campo dentro de ``fieldEl`` (um ``.field``). O input recebe o id ``idPrefix``.
 * Devolve ``{ setConnection(id, {keepValue}), setValue(v), getValue(), offers(nome), ready(),
 * failed(), reload(), focus() }``.
 *
 * ``failed()`` é verdadeiro quando há conexão e a última carga da lista dela falhou;
 * ``reload()`` carrega de novo a lista da mesma conexão, mantendo o valor (``keepValue``).
 * Se a lista falha depois de uma troca do usuário (``keepValue`` falso), um ``'default'`` no
 * campo é limpo e o aviso pede o nome do modelo.
 */
export function createModelCombo(fieldEl, { idPrefix = 'model' } = {}) {
  const listId = `${idPrefix}List`;
  const hintId = `${idPrefix}Hint`;

  const label = document.createElement('label');
  label.className = 'field-label';
  label.htmlFor = idPrefix;
  label.textContent = 'Modelo';

  const combo = document.createElement('div');
  combo.className = 'combo';

  const input = document.createElement('input');
  input.type = 'text';
  input.id = idPrefix;
  input.setAttribute('role', 'combobox');
  input.setAttribute('aria-autocomplete', 'list');
  input.setAttribute('aria-expanded', 'false');
  input.setAttribute('aria-controls', listId);
  input.setAttribute('aria-describedby', hintId);
  input.setAttribute('autocomplete', 'off');
  input.setAttribute('autocapitalize', 'off');
  input.setAttribute('spellcheck', 'false');
  input.placeholder = PLACEHOLDER;

  const list = document.createElement('ul');
  list.className = 'combo-list';
  list.id = listId;
  list.setAttribute('role', 'listbox');
  list.setAttribute('aria-label', 'Modelos');
  list.hidden = true;

  combo.append(input, list);

  // Lugar do erro, no mesmo formato de ``field()`` (web/js/utils.js): sem ele,
  // ``setFieldError``/``clearFieldError`` sobre este campo quebram em ``null``.
  const error = document.createElement('span');
  error.className = 'errtxt';
  error.id = `${idPrefix}-erro`;
  error.setAttribute('role', 'alert');
  error.hidden = true;

  // A classe ``h`` é o que ``clearFieldError`` procura para devolver o
  // ``aria-describedby`` do campo à dica depois de tirar o erro.
  const hint = document.createElement('p');
  hint.className = 'field-hint h';
  hint.id = hintId;
  hint.setAttribute('aria-live', 'polite');

  fieldEl.replaceChildren(label, combo, error, hint);

  let models = [];          // modelos da conexão atual: [{name, context_window, tested, ...}]
  let connectionId = null;  // conexão cujos modelos estão (ou estarão) na lista
  let requestSeq = 0;       // descarta respostas de pedidos antigos
  let loading = null;       // promessa da última carga da lista (ready())
  let loadError = '';       // aviso da falha ao listar os modelos
  let failedLoad = false;   // a última carga da conexão atual falhou?
  let query = '';           // texto digitado que filtra a lista ('' = todos)
  let visible = [];         // modelos mostrados, depois do filtro
  let activeIndex = -1;     // opção ativa (navegação por teclado)

  function isOpen() {
    return !list.hidden;
  }

  function optionId(index) {
    return `${listId}-opt-${index}`;
  }

  /** A conexão atual oferece o modelo ``name`` (lista já carregada)? */
  function offers(name) {
    return models.some(m => m.name === name);
  }

  function optionEl(model, index) {
    const item = document.createElement('li');
    item.id = optionId(index);
    item.dataset.index = String(index);
    item.setAttribute('role', 'option');
    item.setAttribute('aria-selected', String(index === activeIndex));
    const text = document.createElement('span');
    text.className = 'combo-txt';
    const name = document.createElement('span');
    name.className = 'combo-name';
    name.textContent = String(model.name);
    text.append(name);
    const details = metaText(model);
    if (details) {
      const meta = document.createElement('span');
      meta.className = 'combo-meta';
      meta.textContent = details;
      text.append(meta);
    }
    item.append(text);
    if (model.tested) {
      const badge = document.createElement('span');
      badge.className = 'tested';
      badge.textContent = 'testado';
      item.append(badge);
    }
    return item;
  }

  function renderList() {
    const q = query.trim().toLowerCase();
    visible = q ? models.filter(m => String(m.name).toLowerCase().includes(q)) : models.slice();
    if (activeIndex >= visible.length) activeIndex = -1;
    const free = document.createElement('li');
    free.className = 'combo-free';
    free.setAttribute('role', 'presentation');
    free.textContent = FREE_TEXT;
    list.replaceChildren(...visible.map(optionEl), free);
    syncActive();
  }

  /** Marca a opção ativa (aria-selected) e a anuncia pelo aria-activedescendant. */
  function syncActive() {
    list.querySelectorAll('[role="option"]').forEach((el) => {
      el.setAttribute('aria-selected', String(Number(el.dataset.index) === activeIndex));
    });
    if (activeIndex >= 0 && isOpen()) {
      input.setAttribute('aria-activedescendant', optionId(activeIndex));
      const active = list.children[activeIndex];
      if (active && active.scrollIntoView) active.scrollIntoView({ block: 'nearest' });
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  function open() {
    if (!models.length) return;
    list.hidden = false;
    input.setAttribute('aria-expanded', 'true');
    renderList();
  }

  function close() {
    list.hidden = true;
    input.setAttribute('aria-expanded', 'false');
    activeIndex = -1;
    input.removeAttribute('aria-activedescendant');
  }

  /** Abre a lista inteira, com o valor atual (se estiver nela) já ativo. */
  function openWithCurrent() {
    query = '';
    activeIndex = -1;
    open();
    const current = visible.findIndex(m => m.name === input.value.trim());
    if (current >= 0) {
      activeIndex = current;
      syncActive();
    }
  }

  function move(delta) {
    const n = visible.length;
    if (!n) return;
    if (activeIndex < 0) activeIndex = delta > 0 ? 0 : n - 1;
    else activeIndex = (activeIndex + delta + n) % n;
    syncActive();
  }

  function choose(index) {
    const model = visible[index];
    if (!model) return;
    const changed = input.value !== model.name;
    input.value = model.name;
    query = '';
    close();
    updateHint();
    if (changed) input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  /** Selo e avisos: recalculados a cada mudança do valor ou da lista. */
  function updateHint() {
    const value = input.value.trim();
    let seal = '';
    let noTools = '';
    if (value) {
      const tested = models.some(m => m.tested && m.name === value);
      seal = tested ? TESTED_HINT : UNTESTED_HINT;
      if (models.some(m => m.name === value && m.supports_tools === false)) noTools = NO_TOOLS_HINT;
    }
    hint.textContent = [loadError, seal, noTools].filter(Boolean).join(' ');
  }

  /**
   * Ajusta o valor à lista recém-carregada. Com ``keepValue`` falso (troca feita pelo
   * usuário), o valor some se não estiver na lista nova. Em qualquer caso, ``'default'`` só
   * fica quando a conexão o oferece, e o campo vazio recebe ``'default'`` quando ela o oferece.
   */
  function fitValueToList(keepValue) {
    const value = input.value.trim();
    if (!keepValue && models.length && !offers(value)) input.value = '';
    if (input.value.trim() === DEFAULT_MODEL && !offers(DEFAULT_MODEL)) input.value = '';
    if (!input.value.trim() && offers(DEFAULT_MODEL)) input.value = DEFAULT_MODEL;
  }

  async function loadModels(id, keepValue) {
    const seq = ++requestSeq;
    const target = id || null;
    connectionId = target;
    loadError = '';
    failedLoad = false;
    models = [];
    close();
    updateHint();
    if (!target) return;
    let result;
    try {
      result = await api.fetchConnectionModels(target);
    } catch (e) {
      if (seq !== requestSeq || connectionId !== target) return;
      failedLoad = true;
      // Sem o ponto final do motivo: a frase já termina com o próprio ponto.
      const reason = String((e && e.message) || '').trim().replace(/[.\s]+$/, '');
      loadError = `Não foi possível listar os modelos (${reason}). Digite o nome do modelo.`;
      // Troca feita pelo usuário: sem lista, 'default' pode não valer nesta conexão.
      if (!keepValue && input.value.trim() === DEFAULT_MODEL) {
        input.value = '';
        query = '';
      }
      updateHint();
      return;
    }
    if (seq !== requestSeq || connectionId !== target) return;   // resposta atrasada
    models = Array.isArray(result && result.models) ? result.models : [];
    fitValueToList(keepValue);
    if (isOpen()) renderList();
    updateHint();
  }

  /**
   * Troca a conexão cujos modelos aparecem na lista. Com ``keepValue`` falso (troca feita
   * pelo usuário), o valor some se não estiver na lista nova; verdadeiro (carga de uma tarefa
   * ou repositório), o valor fica como está, exceto um ``'default'`` que a conexão não oferece.
   */
  function setConnection(id, { keepValue = false } = {}) {
    const promise = loadModels(id, keepValue);
    loading = promise;
    return promise;
  }

  /** Espera a última carga da lista de modelos (nunca falha). */
  function ready() {
    return loading || Promise.resolve();
  }

  /** A última carga da lista da conexão atual falhou? */
  function failed() {
    return Boolean(connectionId) && failedLoad;
  }

  /** Carrega de novo a lista da conexão atual, mantendo o valor do campo. */
  function reload() {
    return setConnection(connectionId, { keepValue: true });
  }

  function setValue(value) {
    input.value = value ?? '';
    query = '';
    close();
    updateHint();
  }

  function getValue() {
    return input.value;
  }

  // ── eventos ──
  input.addEventListener('input', () => {
    query = input.value;   // o texto livre sempre vale; a lista só ajuda
    activeIndex = -1;
    if (models.length) open();
    updateHint();
  });
  input.addEventListener('click', () => {
    if (!isOpen()) openWithCurrent();
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      if (!models.length) return;
      e.preventDefault();
      if (!isOpen()) {
        openWithCurrent();
        if (activeIndex >= 0) return;
      }
      move(e.key === 'ArrowDown' ? 1 : -1);
    } else if (e.key === 'Enter') {
      if (isOpen() && activeIndex >= 0) {
        e.preventDefault();
        choose(activeIndex);
      }
    } else if (e.key === 'Escape') {
      // Só com a lista aberta: assim o overlay.js não fecha o painel inteiro.
      if (isOpen()) {
        e.preventDefault();
        e.stopPropagation();
        close();
      }
    } else if (e.key === 'Tab') {
      close();
    }
  });
  input.addEventListener('blur', close);
  input.addEventListener('change', updateHint);
  // O clique numa opção não tira o foco do input.
  list.addEventListener('pointerdown', (e) => e.preventDefault());
  list.addEventListener('mousedown', (e) => e.preventDefault());
  list.addEventListener('click', (e) => {
    const option = e.target.closest('[role="option"]');
    if (option) choose(Number(option.dataset.index));
  });
  document.addEventListener('pointerdown', (e) => {
    if (isOpen() && !combo.contains(e.target)) close();
  });

  return {
    setConnection,
    setValue,
    getValue,
    offers,
    ready,
    failed,
    reload,
    focus: () => input.focus(),
  };
}
