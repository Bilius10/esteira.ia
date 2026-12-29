/**
 * Janelas sobrepostas (plano, teto de tokens e confirmações) no histórico do navegador.
 *
 * As telas inteiras ficam no hash (ver ``router.js``); aqui só as janelas. Abrir empilha uma
 * entrada com a mesma URL, por isso Voltar fecha só a janela de cima e nunca troca de tela.
 * Recarregar mantém a tela do hash e nenhuma janela aberta. Esc fecha só a de cima. Enquanto
 * uma janela está aberta, o Tab fica preso dentro dela e o foco volta a quem a abriu.
 */
const _open = [];

const FOCUSABLE = [
  'a[href]', 'button:not([disabled])', 'input:not([disabled])', 'select:not([disabled])',
  'textarea:not([disabled])', 'details > summary', '[tabindex]:not([tabindex="-1"])',
].join(', ');

// Ao carregar a página nenhuma janela está aberta: zera o registro mantendo o hash.
history.replaceState({ overlays: 0 }, '', location.href);

function _focusables(root) {
  return Array.from(root.querySelectorAll(FOCUSABLE)).filter(
    (node) => node.offsetParent !== null || node === document.activeElement,
  );
}

function _onKeydown(e) {
  const top = _open[_open.length - 1];
  if (!top) return;
  if (e.key === 'Escape') {
    e.stopPropagation();
    e.preventDefault();
    dismissOverlay(top.hide);
    return;
  }
  if (e.key !== 'Tab' || !top.root) return;
  const items = _focusables(top.root);
  if (!items.length) return;
  const first = items[0];
  const last = items[items.length - 1];
  if (!top.root.contains(document.activeElement)) {
    e.preventDefault();
    first.focus();
  } else if (e.shiftKey && document.activeElement === first) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && document.activeElement === last) {
    e.preventDefault();
    first.focus();
  }
}

/**
 * Registra uma janela recém-aberta. ``hide`` só esconde a janela; ``root`` é o elemento que
 * prende o Tab e ``initialFocus`` quem recebe o foco (senão, o primeiro focável de ``root``).
 */
export function overlayOpened(hide, { root = null, initialFocus = null } = {}) {
  const previous = document.activeElement;
  _open.push({ hide, root, previous });
  history.pushState({ overlays: _open.length }, '', location.href);
  if (root) {
    const target = initialFocus || _focusables(root)[0] || root;
    if (target && target.focus) target.focus();
  }
}

function _close(entries) {
  const last = entries[entries.length - 1];
  entries.slice().reverse().forEach((entry) => entry.hide());
  const back = last && last.previous;
  if (back && document.contains(back) && back.focus) back.focus({ preventScroll: true });
}

/** Fecha a janela e as que estiverem por cima; sem efeito se já estiver fechada. */
export function dismissOverlay(hide) {
  const index = _open.findIndex((entry) => entry.hide === hide);
  if (index < 0) return;
  const closing = _open.splice(index);
  _close(closing);
  history.go(-closing.length);
}

/** Fecha todas as janelas sem mexer no histórico (o roteador chama ao trocar de tela). */
export function closeAllOverlays() {
  if (!_open.length) return;
  const closing = _open.splice(0);
  _close(closing);
}

/** Alguma janela está aberta? */
export function isOverlayOpen() {
  return _open.length > 0;
}

window.addEventListener('popstate', (e) => {
  const keep = (e.state && e.state.overlays) || 0;
  if (_open.length > keep) _close(_open.splice(keep));
});

document.addEventListener('keydown', _onKeydown);
