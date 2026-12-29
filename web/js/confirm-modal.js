import { overlayOpened, dismissOverlay } from './overlay.js';

let _overlay = null;
let _answer = null;

export function initConfirmModal() {
  _overlay = document.createElement('div');
  _overlay.className = 'plan-overlay confirm-overlay';
  _overlay.innerHTML = `
    <div class="plan-box confirm-box" role="alertdialog" aria-modal="true" aria-labelledby="confirmTitle" aria-describedby="confirmText">
      <div class="plan-title" id="confirmTitle"></div>
      <p class="confirm-text" id="confirmText"></p>
      <div class="plan-buttons">
        <button type="button" class="action-btn" id="confirmNo">Cancelar</button>
        <button type="button" class="action-btn danger" id="confirmYes"></button>
      </div>
    </div>`;
  document.body.appendChild(_overlay);
  _overlay.addEventListener('click', (e) => { if (e.target === _overlay) dismissOverlay(hide); });
  _overlay.querySelector('#confirmNo').addEventListener('click', () => dismissOverlay(hide));
  _overlay.querySelector('#confirmYes').addEventListener('click', () => {
    settle(true);
    dismissOverlay(hide);
  });
}

/**
 * Pergunta antes de uma ação sem volta. Resolve ``true`` só se o usuário confirmar.
 * ``tone`` 'risk' (padrão) deixa o botão de confirmar vermelho; 'go', amarelo.
 */
export function confirmAction({ title, text, confirmLabel, tone = 'risk' }) {
  _overlay.querySelector('#confirmTitle').textContent = title;
  _overlay.querySelector('#confirmText').textContent = text;
  const yes = _overlay.querySelector('#confirmYes');
  yes.textContent = confirmLabel;
  yes.className = `action-btn ${tone === 'go' ? 'gold' : 'danger'}`;
  _overlay.classList.add('open');
  const no = _overlay.querySelector('#confirmNo');
  overlayOpened(hide, { root: _overlay.querySelector('.confirm-box'), initialFocus: no });
  return new Promise(resolve => { _answer = resolve; });
}

function settle(answer) {
  if (_answer) _answer(answer);
  _answer = null;
}

function hide() {
  _overlay.classList.remove('open');
  settle(false);
}
