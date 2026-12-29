/**
 * Roteador por hash: cada tela inteira tem uma URL (``#/``, ``#/notificacoes``,
 * ``#/tarefas/<id>``...), o Voltar do navegador volta uma tela e recarregar mantém a tela.
 *
 * Uma tela é ``{mount(root, params, query), update?(params, query), unmount(), canLeave?()}``.
 * ``canLeave`` devolve (ou promete) ``false`` para segurar a saída, por exemplo com alterações
 * não salvas no formulário.
 */
import { closeAllOverlays } from './overlay.js';

const _routes = [];
const _listeners = new Set();

let _root = null;
let _current = null;   // { route, params, query, hash }
let _ignoreNext = false;
let _leaving = false;

function _compile(pattern) {
  const names = [];
  const source = pattern
    .split('/')
    .map((part) => {
      if (!part.startsWith(':')) return part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      names.push(part.slice(1));
      return '([^/?]+)';
    })
    .join('/');
  return { re: new RegExp(`^${source}$`), names };
}

/** Registra a tela de um padrão de rota (ex.: ``'#/tarefas/:id'``). */
export function registerRoute(pattern, screen) {
  const { re, names } = _compile(pattern);
  _routes.push({ pattern, re, names, screen });
}

function _parse(hash) {
  const clean = hash && hash.startsWith('#') ? hash : '#/';
  const [path, search = ''] = clean.split('?');
  const query = {};
  for (const [key, value] of new URLSearchParams(search)) query[key] = value;
  for (const route of _routes) {
    const m = route.re.exec(path);
    if (!m) continue;
    const params = {};
    route.names.forEach((name, i) => {
      params[name] = decodeURIComponent(m[i + 1]);
    });
    return { route, params, query, hash: clean };
  }
  return null;
}

/** A rota atual: ``{pattern, params, query, hash}`` ou ``null`` antes da primeira tela. */
export function currentRoute() {
  if (!_current) return null;
  return {
    pattern: _current.route.pattern,
    params: _current.params,
    query: _current.query,
    hash: _current.hash,
  };
}

/** Avisa quando a tela muda. Devolve a função que cancela a inscrição. */
export function onRouteChange(fn) {
  _listeners.add(fn);
  return () => _listeners.delete(fn);
}

/** Vai para outro hash. Com ``replace``, sem criar entrada no histórico. */
export function navigate(hash, { replace = false } = {}) {
  const target = hash.startsWith('#') ? hash : `#${hash}`;
  if (target === location.hash || (!location.hash && target === '#/')) {
    _apply(_parse(target));
    return;
  }
  if (replace) {
    history.replaceState(history.state, '', target);
    _apply(_parse(target));
  } else {
    location.hash = target;
  }
}

/**
 * Troca os parâmetros da tela atual sem criar entrada no histórico (abas, janela a abrir).
 * Valor ``null`` remove o parâmetro.
 */
export function setQuery(changes) {
  if (!_current) return;
  const query = { ..._current.query };
  for (const [key, value] of Object.entries(changes)) {
    if (value === null || value === undefined || value === '') delete query[key];
    else query[key] = String(value);
  }
  const search = new URLSearchParams(query).toString();
  const [path] = _current.hash.split('?');
  const hash = search ? `${path}?${search}` : path;
  _ignoreNext = true;
  history.replaceState(history.state, '', hash);
  _current = { ..._current, query, hash };
  _ignoreNext = false;
}

function _announce() {
  for (const fn of Array.from(_listeners)) {
    try {
      fn(currentRoute());
    } catch (err) {
      console.error(err);
    }
  }
}

function _focusHeading() {
  const h1 = _root.querySelector('h1');
  if (!h1) return;
  if (!h1.hasAttribute('tabindex')) h1.setAttribute('tabindex', '-1');
  h1.focus({ preventScroll: true });
}

function _apply(found) {
  const next = found || _parse('#/');
  if (!next) return;
  if (!found) {
    history.replaceState(history.state, '', '#/');
  }
  const same = _current && _current.route === next.route
    && JSON.stringify(_current.params) === JSON.stringify(next.params)
    && typeof next.route.screen.update === 'function';
  closeAllOverlays();
  if (same) {
    _current = next;
    next.route.screen.update(next.params, next.query);
    _announce();
    return;
  }
  if (_current) {
    try {
      _current.route.screen.unmount();
    } catch (err) {
      console.error(err);
    }
  }
  _root.textContent = '';
  _current = next;
  next.route.screen.mount(_root, next.params, next.query);
  window.scrollTo(0, 0);
  _focusHeading();
  _announce();
}

async function _onHashChange() {
  if (_ignoreNext) {
    _ignoreNext = false;
    return;
  }
  if (_leaving) return;
  const previous = _current;
  if (previous && typeof previous.route.screen.canLeave === 'function') {
    const target = location.hash;
    let ok = false;
    try {
      ok = await previous.route.screen.canLeave();
    } catch (err) {
      console.error(err);
    }
    if (!ok) {
      _leaving = true;
      _ignoreNext = true;
      history.replaceState(history.state, '', previous.hash);
      _leaving = false;
      return;
    }
    if (location.hash !== target) return;
  }
  _apply(_parse(location.hash));
}

/** Monta a tela do hash atual em ``root`` e passa a ouvir as trocas. */
export function startRouter(root) {
  _root = root;
  window.addEventListener('hashchange', _onHashChange);
  if (!location.hash) history.replaceState(history.state, '', '#/');
  _apply(_parse(location.hash || '#/'));
}

/** Remonta a tela atual do zero (usado depois de uma ação que troca o conteúdo). */
export function remount() {
  if (!_current) return;
  const keep = _current;
  _current = null;
  _apply(keep);
}
