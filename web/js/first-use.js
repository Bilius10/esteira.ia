/**
 * Primeiro uso, em 3 passos: conectar um modelo, cadastrar um repositório e criar a primeira
 * tarefa. Aparece no lugar do quadro enquanto não há conexão ou nenhuma tarefa. Um passo
 * pronto mostra 'Feito' com um ícone, nunca só a cor.
 */
import { el } from './utils.js';

// Modos na ordem em que aparecem. Só entram os que têm tipo em /kinds, e o texto usa só os
// rótulos desses tipos (nenhum provedor fora de /kinds é citado).
export const FIRST_USE_MODES = [
  { mode: 'cli', title: 'CLI', text: (labels) => `Você já usa ${labels} com a sua assinatura.` },
  { mode: 'api', title: 'API', text: (labels) => `Você tem uma chave de API: ${labels}.` },
  { mode: 'local', title: 'Ollama', text: () => 'Você quer rodar o modelo no seu computador.' },
];

const CHECK = '<svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none"'
  + ' stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
  + '<circle cx="12" cy="12" r="10"></circle><path d="M8 12.5l2.8 2.8L16.5 9.5"></path></svg>';

/** Mostrar o primeiro uso? Sem conexão ou sem nenhuma tarefa. */
export function shouldShowFirstUse({ health, total }) {
  return !health || !health.has_connection || !total;
}

function _done(text) {
  const span = el('span', { class: 'ok', html: CHECK });
  span.appendChild(el('b', { text: ' Feito' }));
  span.appendChild(document.createTextNode(` — ${text}`));
  return span;
}

function _ways(kinds) {
  const list = Array.isArray(kinds) ? kinds : [];
  const ways = el('div', { class: 'ways' });
  for (const { mode, title, text } of FIRST_USE_MODES) {
    const labels = list.filter((k) => k.mode === mode).map((k) => k.label);
    if (!labels.length) continue;
    const link = el('a', { href: `#/conexoes/nova?modo=${mode}` });
    link.appendChild(el('b', { text: title }));
    link.appendChild(document.createTextNode(text(labels.join(', '))));
    ways.appendChild(link);
  }
  return ways;
}

/** Monta o primeiro uso em ``root``. */
export function renderFirstUse(root, { health, repos, total, kinds }) {
  const hasConnection = Boolean(health && health.has_connection);
  const hasRepo = Array.isArray(repos) && repos.length > 0;
  const step = !hasConnection ? 1 : !hasRepo ? 2 : 3;

  const box = el('div', { class: 'empty' });
  box.appendChild(el('span', { class: 'sub', text: `Passo ${step} de 3` }));
  box.appendChild(el('h1', {
    text: !hasConnection ? 'Conecte um modelo para começar'
      : !hasRepo ? 'Cadastre um repositório'
        : 'Crie a primeira tarefa',
  }));
  box.appendChild(el('p', {
    text: !hasConnection
      ? 'Depois você cadastra um repositório e cria a primeira tarefa. Dá para ter várias conexões e escolher uma em cada tarefa.'
      : !hasRepo
        ? 'A esteira trabalha sobre um repositório do GitHub. Dá para cadastrar quantos quiser.'
        : 'Descreva o que precisa mudar no código. A esteira planeja, programa, testa e abre o Pull Request para você revisar.',
  }));

  const steps = el('ol', { class: 'steps-use' });
  steps.appendChild(el('li', { class: hasConnection ? 'ok' : '' },
    el('b', { text: 'Conexão' }),
    hasConnection ? _done('um modelo já está conectado.') : _ways(kinds)));
  steps.appendChild(el('li', { class: hasRepo ? 'ok' : '' },
    el('b', { text: 'Repositório' }),
    hasRepo ? _done(`${repos.length} cadastrado(s).`)
      : el('a', { class: 'btn line', href: '#/repositorios/novo', text: 'Cadastrar repositório' })));
  steps.appendChild(el('li', { class: total ? 'ok' : '' },
    el('b', { text: 'Primeira tarefa' }),
    total ? _done(total === 1 ? '1 tarefa criada.' : `${total} tarefas criadas.`)
      : el('a', { class: 'btn main', href: '#/tarefas/nova', text: 'Nova tarefa' })));
  box.appendChild(steps);
  root.appendChild(box);
}
