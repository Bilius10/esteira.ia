/**
 * Aba Etapas do detalhe: as 14 etapas em 3 fases recolhidas. A fase da etapa atual abre
 * sozinha na primeira vez; depois, abrir e fechar é escolha do usuário e sobrevive às
 * atualizações, junto com os logs expandidos, o foco e a rolagem.
 */
import { DETAIL_PHASES, phaseStatus, phaseStatusText, STEP_LABELS, stepLabel } from './phases.js';
import { isAtBottom, logLineHtml, toggleLog } from './task-logs.js';
import { el, escapeHtml, formatElapsed } from './utils.js';

/* Estado do agente na linha ao vivo (step.extra.agent_live). */
const LIVE_STATE = { reading: 'lendo o projeto', generating: 'gerando a resposta' };
const IDLE_STATE = 'sem atividade';

const ICONS = {
  done: 'M8 12.5l2.8 2.8L16.5 9.5',
  running: 'M12 7v5l3 2',
  waiting: 'M12 7v5l3 2',
  error: 'M12 7v6M12 16.5v.01',
  pending: 'M8 12h8',
};

const STEP_STATUS_TEXT = {
  done: 'Pronta',
  skipped: 'Pulada',
  running: 'Em andamento',
  waiting: 'Com você',
  error: 'Parou aqui',
  pending: 'Depois',
};

function _icon(status) {
  return `<span class="roda ${status}" aria-hidden="true"><svg width="22" height="22" viewBox="0 0 24 24"`
    + ` fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">`
    + `<circle cx="12" cy="12" r="10"></circle><path d="${ICONS[status] || ICONS.pending}"></path></svg></span>`;
}

/** Enquanto espera o review no GitHub, a etapa está com o usuário, não com a esteira. */
function _status(step) {
  if (step.extra && step.extra.awaiting_review) return 'waiting';
  return step.status || 'pending';
}

function _stepTime(step) {
  if (!step.started_at) return STEP_STATUS_TEXT[_status(step)] || '';
  const active = step.status === 'running' || step.status === 'waiting';
  if (active) return formatElapsed(step.started_at);
  const secs = Math.max(0, Math.round((step.ended_at || step.started_at) - step.started_at));
  return formatElapsed(step.started_at, step.ended_at || step.started_at) || `${secs}s`;
}

function _liveState(live) {
  const quiet = Date.now() / 1000 - (live.last_activity_at || 0);
  if (live.idle || (live.idle_warn_s > 0 && quiet >= live.idle_warn_s)) return IDLE_STATE;
  if (live.phase === 'generating') return live.generating_label || LIVE_STATE.generating;
  return LIVE_STATE[live.phase] || 'em execução';
}

function _liveTimes(live) {
  return `em execução ${formatElapsed(live.started_at)} · última atividade há ${formatElapsed(live.last_activity_at)}`;
}

function _liveHtml(step) {
  const live = step.extra && step.extra.agent_live;
  if (_status(step) !== 'running' || !live) return '';
  const state = _liveState(live);
  return `<div class="step-live${state === IDLE_STATE ? ' idle' : ''}" role="status">`
    + `<span class="step-live-times" aria-live="off">${escapeHtml(_liveTimes(live))}</span> · `
    + `<span class="step-live-state" aria-live="polite">${escapeHtml(state)}</span></div>`;
}

function _badges(step) {
  const extra = step.extra || {};
  const out = [];
  if (extra.pr_round) out.push(`Ajuste do PR #${extra.pr_round}`);
  if (extra.retry_badge) out.push(`Nova tentativa #${extra.retry_badge}`);
  if (extra.fail_badge) out.push('Falhou');
  if (_status(step) === 'running' && step.attempt > 1) out.push(`tentativa ${step.attempt}`);
  return out.map((text) => `<span class="selo">${escapeHtml(text)}</span>`).join('');
}

function _retryBanner(banner) {
  if (!banner) return '';
  const gaps = (banner.gaps || []).map((gap) => `<li>${escapeHtml(gap)}</li>`).join('');
  return `<div class="retry-banner"><strong>Tentativa ${escapeHtml(String(banner.attempt))}`
    + ` de ${escapeHtml(String(banner.max))}</strong><ul>${gaps}</ul></div>`;
}

function _escalation(extra) {
  const info = extra.escalation;
  if (!info) return '';
  const gaps = (info.gaps || []).map((gap) => `<li>${escapeHtml(gap)}</li>`).join('');
  return `<div class="retry-banner"><strong>O revisor pediu mais uma passada</strong><ul>${gaps}</ul></div>`;
}

function _stepSignature(step) {
  const extra = step.extra || {};
  const live = extra.agent_live ? 'live' : '';
  return [
    _status(step), step.attempt || 1, (step.logs || []).length, extra.pr_round || '',
    extra.retry_badge || '', extra.fail_badge ? 1 : 0, extra.checkpoint ? 1 : 0,
    extra.retry_banner ? JSON.stringify(extra.retry_banner) : '',
    extra.escalation ? JSON.stringify(extra.escalation) : '', live,
    step.started_at || '', step.ended_at || '',
  ].join('|');
}

/** Aba Etapas. ``onOpenPlan`` abre a janela do plano. */
export function createSteps(container, { onOpenPlan } = {}) {
  const openPhases = new Set();
  const openSteps = new Set();
  let firstPaint = true;
  let run = null;

  container.addEventListener('click', (e) => {
    const toggle = e.target.closest('[data-log-toggle]');
    if (toggle) {
      toggleLog(toggle, document);
      return;
    }
    if (e.target.closest('[data-open-plan]') && onOpenPlan) onOpenPlan();
  });
  container.addEventListener('toggle', (e) => {
    const node = e.target;
    if (node.classList.contains('fase')) {
      if (node.open) openPhases.add(node.dataset.phase);
      else openPhases.delete(node.dataset.phase);
    } else if (node.classList.contains('step-logs')) {
      if (node.open) openSteps.add(node.dataset.step);
      else openSteps.delete(node.dataset.step);
    }
  }, true);

  function stepsOf(ids) {
    const list = (run && run.steps) || [];
    return ids.map((id) => list.find((step) => step.id === id)).filter(Boolean);
  }

  function renderStep(step) {
    const status = _status(step);
    const extra = step.extra || {};
    const logs = step.logs || [];
    const li = el('li', { class: `step ${status}` });
    const head = el('div', { class: 'l' });
    head.insertAdjacentHTML('beforeend', _icon(status));
    const name = el('span', { class: 'step-name' },
      el('span', { text: STEP_LABELS[step.id] || stepLabel(step.id) }));
    const situation = el('span', { class: 'small', text: STEP_STATUS_TEXT[status] || '' });
    name.appendChild(situation);
    head.appendChild(name);
    head.insertAdjacentHTML('beforeend', _badges(step));
    if (extra.checkpoint) {
      head.insertAdjacentHTML('beforeend',
        '<button type="button" class="btn text" data-open-plan data-focus-key="plan">Abrir o plano</button>');
    }
    head.appendChild(el('span', {
      class: 'step-time',
      'data-step-time': step.id,
      'data-elapsed-start': status === 'running' || status === 'waiting' ? step.started_at || null : null,
      text: _stepTime(step),
    }));
    li.appendChild(head);
    li.insertAdjacentHTML('beforeend', _liveHtml(step));
    li.insertAdjacentHTML('beforeend', _retryBanner(extra.retry_banner));
    li.insertAdjacentHTML('beforeend', _escalation(extra));
    if (logs.length) {
      const details = el('details', {
        class: 'step-logs',
        'data-step': step.id,
        open: openSteps.has(step.id) || undefined,
      });
      details.appendChild(el('summary', { 'data-focus-key': `logs:${step.id}` },
        document.createTextNode(`${logs.length} linha${logs.length === 1 ? '' : 's'} de log`)));
      const box = el('div', { class: 'log' });
      box.innerHTML = logs.map((line, i) => logLineHtml(line, { key: `${step.id}:${i}` })).join('');
      details.appendChild(box);
      li.appendChild(details);
    }
    return li;
  }

  function paint() {
    const active = document.activeElement;
    const focusKey = active && container.contains(active) ? active.getAttribute('data-focus-key') : null;
    const current = ((run && run.steps) || []).find(
      (step) => step.status === 'running' || step.status === 'waiting' || step.status === 'error');

    for (const phase of DETAIL_PHASES) {
      const steps = stepsOf(phase.steps);
      if (!steps.length) continue;
      const status = phaseStatus(steps);
      const done = steps.filter((step) => step.status === 'done' || step.status === 'skipped').length;
      let details = container.querySelector(`.fase[data-phase="${phase.id}"]`);
      if (!details) {
        details = el('details', { class: 'fase', 'data-phase': phase.id });
        details.appendChild(el('summary', { 'data-focus-key': `fase:${phase.id}` }));
        details.appendChild(el('ul', { class: 'steps' }));
        container.appendChild(details);
        if (firstPaint && current && phase.steps.includes(current.id)) {
          details.open = true;
          openPhases.add(phase.id);
        }
      }
      details.className = `fase ${status}`;
      if (openPhases.has(phase.id)) details.open = true;
      const summary = details.querySelector('summary');
      const signature = `${status}|${done}|${steps.length}`;
      if (summary.dataset.sig !== signature) {
        summary.dataset.sig = signature;
        summary.innerHTML = _icon(status === 'pending' ? 'pending' : status);
        const text = el('span', {},
          el('b', { text: phase.title }),
          el('span', { class: 'note', text: phaseStatusText(status, { done, total: steps.length }) }));
        summary.appendChild(text);
        summary.appendChild(el('span', { class: 't', text: `${done} de ${steps.length}` }));
        summary.insertAdjacentHTML('beforeend',
          '<span class="chev" aria-hidden="true"><svg width="18" height="18" viewBox="0 0 24 24" fill="none"'
          + ' stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
          + '<path d="M6 9l6 6 6-6"></path></svg></span>');
      }

      const list = details.querySelector('.steps');
      for (const step of steps) {
        let li = list.querySelector(`[data-key="${step.id}"]`);
        const signatureStep = _stepSignature(step);
        if (li && li.dataset.sig === signatureStep) continue;
        const follow = li ? isAtBottom(li.querySelector('.log') || li) : true;
        const fresh = renderStep(step);
        fresh.dataset.key = step.id;
        fresh.dataset.sig = signatureStep;
        if (li) li.replaceWith(fresh);
        else list.appendChild(fresh);
        const box = fresh.querySelector('.log');
        if (box && follow) box.scrollTop = box.scrollHeight;
      }
    }
    firstPaint = false;
    if (focusKey) {
      const again = container.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
      if (again) again.focus({ preventScroll: true });
    }
  }

  function tick() {
    for (const step of (run && run.steps) || []) {
      if (step.status !== 'running' && step.status !== 'waiting') continue;
      const time = container.querySelector(`[data-step-time="${CSS.escape(step.id)}"]`);
      if (time) time.textContent = _stepTime(step);
      const live = step.extra && step.extra.agent_live;
      const box = container.querySelector(`[data-key="${CSS.escape(step.id)}"] .step-live`);
      if (!live || !box) continue;
      box.querySelector('.step-live-times').textContent = _liveTimes(live);
      const state = _liveState(live);
      const stateEl = box.querySelector('.step-live-state');
      if (stateEl.textContent !== state) {
        stateEl.textContent = state;
        box.classList.toggle('idle', state === IDLE_STATE);
      }
    }
  }

  return {
    update(next) {
      run = next;
      paint();
    },
    tick,
  };
}
