/**
 * Fluxos de eventos do servidor. O quadro tem um só ``EventSource``: além dos ``handlers``
 * de quem o abriu, cada evento é repassado aos inscritos por ``onBoardEvent``, para que o
 * quadro, o sino e a tela de Notificações usem a mesma conexão.
 */
let _boardES = null;
let _runES = null;
let _discoveryES = null;

const _boardSubs = new Map();
const _lostSubs = new Set();

function _call(fn, event) {
  try {
    fn(event);
  } catch (err) {
    console.error(err);
  }
}

/**
 * Abre um fluxo de eventos. ``onLost`` avisa que a conexão caiu e é preciso ressincronizar;
 * ``onAny``, quando existe, recebe todos os eventos, inclusive os sem ``handler``.
 */
function connect(url, handlers, onLost, onAny = null) {
  const es = new EventSource(url);
  es.onmessage = (e) => {
    const event = JSON.parse(e.data);
    if (handlers && handlers[event.type]) _call(handlers[event.type], event);
    if (onAny) onAny(event);
  };
  es.onerror = () => {
    es.close();
    onLost();
  };
  return es;
}

/**
 * ``handlers`` tem uma função por tipo de evento. Cada evento também vai para os inscritos
 * de ``onBoardEvent``, mesmo os tipos sem ``handler``.
 */
export function connectBoardSSE(lastId, handlers, onLost) {
  if (_boardES) _boardES.close();
  _boardES = connect(
    `/api/board/events?last_id=${lastId}`,
    handlers,
    () => {
      for (const fn of Array.from(_lostSubs)) _call(fn, null);
      if (onLost) onLost();
    },
    (event) => {
      for (const fn of Array.from(_boardSubs.get(event.type) || [])) _call(fn, event);
    },
  );
}

/** Inscreve ``fn`` num tipo de evento do quadro. Devolve a função que cancela a inscrição. */
export function onBoardEvent(type, fn) {
  if (!_boardSubs.has(type)) _boardSubs.set(type, new Set());
  _boardSubs.get(type).add(fn);
  return () => {
    const subs = _boardSubs.get(type);
    if (subs) subs.delete(fn);
  };
}

/** Inscreve ``fn`` na queda da conexão do quadro. Devolve a função que cancela. */
export function onBoardLost(fn) {
  _lostSubs.add(fn);
  return () => _lostSubs.delete(fn);
}

export function connectRunSSE(taskId, lastId, handlers, onLost) {
  disconnectRunSSE();
  _runES = connect(`/api/runs/${taskId}/events?last_id=${lastId}`, handlers, onLost);
}

export function disconnectRunSSE() {
  if (_runES) _runES.close();
  _runES = null;
}

/**
 * Fluxo de uma descoberta. O barramento da descoberta publica um único tipo de evento,
 * ``discovery``, com o resumo dela a cada mudança.
 */
export function connectDiscoverySSE(discoveryId, lastId, handlers, onLost) {
  disconnectDiscoverySSE();
  _discoveryES = connect(`/api/discoveries/${discoveryId}/events?last_id=${lastId}`, handlers, onLost);
}

export function disconnectDiscoverySSE() {
  if (_discoveryES) _discoveryES.close();
  _discoveryES = null;
}
