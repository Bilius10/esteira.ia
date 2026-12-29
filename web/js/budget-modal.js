/**
 * Modal "Teto de tokens atingido": a tarefa está pausada e o usuário escolhe continuar com um
 * novo teto (maior que o gasto), continuar sem limite ou parar. Usa o overlay.js (Esc e o
 * Voltar do celular fecham), os radios nativos (teclado) e devolve o foco ao fechar. Todo
 * texto vindo da tarefa (título da etapa) entra só por ``textContent``.
 */
import { overlayOpened, dismissOverlay } from './overlay.js';
import { formatTokens, formatTokenInput, parseTokenCount } from './utils.js';

let _overlay = null;
let _onDecision = null;
let _taskId = null;
let _used = 0;
let _returnFocus = null;

const $ = (sel) => _overlay.querySelector(sel);

/** ``onDecision(decision, tokenBudget, taskId)``: 'continue' (com o novo teto), 'unlimited' ou 'stop'. */
export function initBudgetModal(onDecision) {
  _onDecision = onDecision;
  _overlay = document.createElement('div');
  _overlay.className = 'plan-overlay budget-overlay';
  _overlay.innerHTML = `
    <div class="plan-box budget-box" role="dialog" aria-modal="true" aria-labelledby="budgetTitle" aria-describedby="budgetText">
      <div class="plan-header">
        <div>
          <h2 class="plan-title" id="budgetTitle">Teto de tokens atingido</h2>
          <div class="plan-sub" id="budgetStep"></div>
        </div>
        <button type="button" class="detail-close" id="budgetClose" title="Fechar (Esc)" aria-label="Fechar">\u2715</button>
      </div>
      <div class="plan-body">
        <p id="budgetText">A tarefa usou <strong id="budgetUsed"></strong> dos <strong id="budgetLimit"></strong> tokens definidos. Ela está pausada e nada mais será enviado ao modelo até você decidir. O trabalho até aqui está guardado.</p>
        <label class="choice choice-first">
          <input type="radio" name="budgetChoice" value="continue" id="budgetContinue">
          <span>Continuar com novo teto</span>
          <input type="text" id="budgetNew" inputmode="numeric" autocomplete="off" aria-label="Novo teto de tokens" aria-describedby="budgetError">
        </label>
        <label class="choice">
          <input type="radio" name="budgetChoice" value="unlimited" id="budgetUnlimited">
          <span>Continuar sem limite</span>
        </label>
        <div class="error-msg budget-error" id="budgetError" role="alert" hidden></div>
      </div>
      <div class="plan-footer">
        <p class="small" id="budgetStopHint">A etapa atual fica com erro e Tentar de novo continua dali.</p>
        <div class="plan-buttons budget-buttons">
          <button type="button" class="action-btn danger" id="budgetStop" aria-describedby="budgetStopHint">Parar tarefa</button>
          <button type="button" class="action-btn gold" id="budgetGo">Continuar</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(_overlay);

  // O ✕ e o clique fora só fecham: a decisão continua no botão "Decidir".
  _overlay.addEventListener('click', (e) => { if (e.target === _overlay) closeBudgetModal(); });
  $('#budgetClose').addEventListener('click', closeBudgetModal);
  const input = $('#budgetNew');
  input.addEventListener('focus', _chooseContinue);
  input.addEventListener('input', () => {
    _chooseContinue();
    _clearError();
  });
  input.addEventListener('blur', () => {
    const value = parseTokenCount(input.value);
    if (value !== null) input.value = formatTokenInput(value);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    _confirm();
  });
  $('#budgetUnlimited').addEventListener('change', _clearError);
  $('#budgetGo').addEventListener('click', _confirm);
  $('#budgetStop').addEventListener('click', () => _decide('stop', null));
}

/** Abre o modal da tarefa pausada: ``used`` e ``limit`` em tokens, ``step`` = título da etapa. */
export function openBudgetModal(taskId, { used = 0, limit = 0, step = '' } = {}) {
  if (!_overlay) return;
  const wasOpen = isBudgetModalOpen();
  _taskId = taskId;
  _used = Math.max(0, Number(used) || 0);
  const ceiling = Math.max(0, Number(limit) || 0);
  if (!wasOpen) _returnFocus = document.activeElement;
  $('#budgetStep').textContent = step ? `Etapa: ${step}` : '';
  $('#budgetUsed').textContent = formatTokens(_used);
  $('#budgetLimit').textContent = formatTokens(ceiling);
  const base = ceiling > 0 ? ceiling : _used;
  const suggestion = base * 2 > _used ? base * 2 : _used + base;
  $('#budgetNew').value = formatTokenInput(suggestion);
  _clearError();
  $('#budgetContinue').checked = true;
  if (wasOpen) return;
  _overlay.classList.add('open');
  overlayOpened(hideBudgetModal, {
    root: _overlay.querySelector('.budget-box'),
    initialFocus: $('#budgetContinue'),
  });
}

export function closeBudgetModal() {
  if (_overlay) dismissOverlay(hideBudgetModal);
}

export function isBudgetModalOpen() {
  return Boolean(_overlay && _overlay.classList.contains('open'));
}

function hideBudgetModal() {
  _overlay.classList.remove('open');
  const target = _returnFocus;
  _returnFocus = null;
  if (target && target.isConnected && typeof target.focus === 'function') {
    target.focus({ preventScroll: true });
  }
}

function _chooseContinue() {
  $('#budgetContinue').checked = true;
}

function _clearError() {
  const error = $('#budgetError');
  error.textContent = '';
  error.hidden = true;
  const input = $('#budgetNew');
  input.classList.remove('invalid');
  input.removeAttribute('aria-invalid');
}

function _showError(text) {
  const error = $('#budgetError');
  error.textContent = text;
  error.hidden = false;
  const input = $('#budgetNew');
  input.classList.add('invalid');
  input.setAttribute('aria-invalid', 'true');
  input.focus();
}

function _confirm() {
  if ($('#budgetUnlimited').checked) {
    _decide('unlimited', null);
    return;
  }
  const value = parseTokenCount($('#budgetNew').value);
  if (value === null || value <= _used) {
    _showError(`Informe um número maior que o gasto atual (${formatTokenInput(_used) || '0'} tokens).`);
    return;
  }
  _decide('continue', value);
}

function _decide(decision, tokenBudget) {
  const taskId = _taskId;
  closeBudgetModal();
  _onDecision?.(decision, tokenBudget, taskId);
}
