/**
 * Tela da revisão dos documentos da fase 2 (rota ``#/descobertas/:id/documentos``): o PRD e o
 * ADR lado a lado, com edição na própria tela, download no navegador e 'Aprovar e quebrar'.
 *
 * NADA é recalculado no cliente. Cada dado tem uma origem no servidor:
 *
 * * o **texto** dos dois painéis é o ``markdown`` da versão corrente (maior ``version``) de
 *   ``detail.docs`` — quem monta o documento é ``prd_rubric.prd_markdown`` /
 *   ``adr_rubric.adr_markdown``, e esta tela só quebra o markdown nas seções ``## `` dele,
 *   preservando a ordem do documento;
 * * a **cobertura** vem de ``detail.prd_coverage`` e o 'ADR completo' de ``detail.adr_ready``
 *   com o ``faltando`` do card validado em ``round.scorecard`` (mesma regra do
 *   ``_last_adr_card`` do servidor);
 * * as **premissas**, o 'não se aplica' e os **porquês** saem do ``itens`` do scorecard já
 *   validado da última rodada de PRD, nunca de um texto livre do modelo;
 * * a **rastreabilidade** pergunta↔item (com o número da rodada) sai das rodadas gravadas,
 *   pareando ``questions[i].item`` com ``answers[i]``;
 * * o **nome do ADR** (``docs/adr/NNNN-<slug>.md``) é calculado pelo servidor e chega pronto
 *   em ``detail.adr_filename``: aqui ele é só exibido.
 *
 * Salvar um painel chama ``PUT /docs/{kind}`` com ``manual: true``: o servidor grava uma
 * VERSÃO NOVA, preserva a anterior e marca o texto como editado à mão — a partir daí as
 * rodadas seguintes do agente não o sobrescrevem.
 */
import * as api from './api.js';
import { confirmAction } from './confirm-modal.js';
import { navigate } from './router.js';
import { connectDiscoverySSE, disconnectDiscoverySSE } from './sse.js';
import { el, formatTokens, showToast } from './utils.js';

// Os 6 pilares e os 24 itens da rubrica não são expostos pela API: ficam aqui como constantes,
// com os mesmos valores de app/processes/prd_rubric.py (PILLAR_DEFS e ITEM_DEFS). Eles servem
// só para ROTULAR a rastreabilidade: nenhum estado é decidido a partir desta lista.
const PILLARS = [
  { id: '1', title: 'Problema' },
  { id: '2', title: 'Público-alvo' },
  { id: '3', title: 'Dados de apoio' },
  { id: '4', title: 'Hipótese' },
  { id: '5', title: 'Solução' },
  { id: '6', title: 'Métricas' },
];

const ITEMS = [
  { id: '1a', pillar: '1', title: 'qual é a dor' },
  { id: '1b', pillar: '1', title: 'como se resolve hoje' },
  { id: '1c', pillar: '1', title: 'o custo disso hoje' },
  { id: '1d', pillar: '1', title: 'o que acontece se nada mudar' },
  { id: '2a', pillar: '2', title: 'quem usa' },
  { id: '2b', pillar: '2', title: 'com que frequência' },
  { id: '2c', pillar: '2', title: 'quem aprova mas não usa' },
  { id: '2d', pillar: '2', title: 'quem está fora' },
  { id: '3a', pillar: '3', title: 'que evidência existe' },
  { id: '3b', pillar: '3', title: 'de onde veio' },
  { id: '3c', pillar: '3', title: 'tamanho — quantos, quantas vezes' },
  { id: '3d', pillar: '3', title: 'o que não se sabe' },
  { id: '4a', pillar: '4', title: 'se X então Y' },
  { id: '4b', pillar: '4', title: 'por que acreditamos' },
  { id: '4c', pillar: '4', title: 'o que provaria o contrário' },
  { id: '4d', pillar: '4', title: 'risco se estiver errada' },
  { id: '5a', pillar: '5', title: 'o que o usuário passa a fazer' },
  { id: '5b', pillar: '5', title: 'por onde ele entra' },
  { id: '5c', pillar: '5', title: 'o que fica fora' },
  { id: '5d', pillar: '5', title: 'como testar pequeno' },
  { id: '6a', pillar: '6', title: 'métrica principal' },
  { id: '6b', pillar: '6', title: 'valor de hoje' },
  { id: '6c', pillar: '6', title: 'meta' },
  { id: '6d', pillar: '6', title: 'em quanto tempo' },
];

// Os dois estados que o agente assumiu no lugar da pessoa (ScoreState de app/models.py).
const ASSUMED_STATES = ['premissa', 'nao_se_aplica'];
const STATE_LABELS = { premissa: 'premissa', nao_se_aplica: 'não se aplica' };

// O PRD não tem nome calculado: ele é sempre o anexo 'PRD.md' da tarefa criada.
const PRD_NAME = 'PRD.md';
// Reserva usada só enquanto o detalhe ainda não chegou (o nome de verdade vem do servidor).
const ADR_FALLBACK = 'docs/adr/0001-adr.md';

// O único status em que esta é a tela certa; em qualquer outro ela redireciona.
const DOCS_STATUS = 'adr_revisao';

const RECONNECT_MS = 3000;

let _root = null;
let _id = null;
let _detail = null;
let _nodes = null;
let _busy = false;                           // gravação/aprovação em voo
let _leaving = false;
let _editing = { prd: false, adr: false };   // painel em modo edição
let _drafts = { prd: '', adr: '' };          // o texto do textarea de cada painel

/* ── leitura do detalhe ── */

/** A versão corrente do documento (maior ``version``), ou ``null``. */
function _doc(d, kind) {
  const docs = ((d || {}).docs || []).filter((doc) => doc.kind === kind);
  if (!docs.length) return null;
  return docs.reduce((best, doc) => (doc.version > best.version ? doc : best), docs[0]);
}

/** O markdown do documento, ou ''. */
function _markdown(doc) {
  return String((doc || {}).markdown || '');
}

/** Quebra o markdown em ``[{title, body}]`` pelas linhas ``## ``, na ordem do documento. */
function _blocks(markdown) {
  const found = [];
  let current = null;
  for (const line of String(markdown || '').split('\n')) {
    if (line.startsWith('## ')) {
      if (current) found.push(current);
      current = { title: line.slice(3).trim(), body: [] };
      continue;
    }
    // O que vem antes do primeiro '## ' (cabeçalho MADR, título) não é uma seção.
    if (current) current.body.push(line);
  }
  if (current) found.push(current);
  return found.map((block) => ({ title: block.title, body: block.body.join('\n').trim() }));
}

/** O cabeçalho MADR do ADR (bloco ``---`` inicial) como ``{status, date}``, ou ``null``. */
function _frontMatter(markdown) {
  const lines = String(markdown || '').split('\n');
  if (String(lines[0] || '').trim() !== '---') return null;
  const front = { status: '', date: '' };
  for (const line of lines.slice(1)) {
    if (line.trim() === '---') break;
    const sep = line.indexOf(':');
    if (sep < 0) continue;
    const key = line.slice(0, sep).trim();
    const value = line.slice(sep + 1).trim();
    if (key === 'status') front.status = value;
    else if (key === 'date') front.date = value;
  }
  return front.status || front.date ? front : null;
}

/** Os ``itens`` do scorecard da última rodada de PRD que tenha um (já validados no servidor). */
function _entries(d) {
  const rounds = ((d || {}).rounds || []).filter((r) => {
    if (r.phase !== 'prd') return false;
    const card = r.scorecard;
    return Boolean(card) && typeof card === 'object' && Array.isArray(card.itens)
      && card.itens.length > 0;
  });
  if (!rounds.length) return [];
  const last = rounds.reduce((best, r) => (r.n > best.n ? r : best), rounds[0]);
  return last.scorecard.itens.filter((entry) => Boolean(entry) && typeof entry === 'object');
}

/** As premissas assumidas pelo agente, na ordem da rubrica: ``{item, titulo, estado, porque}``. */
function _assumptions(d) {
  const byItem = new Map(_entries(d).map((entry) => [String(entry.item || ''), entry]));
  const out = [];
  for (const item of ITEMS) {
    const entry = byItem.get(item.id);
    if (!entry) continue;
    const estado = String(entry.estado || '');
    if (!ASSUMED_STATES.includes(estado)) continue;
    out.push({
      item: item.id, titulo: item.title, estado, porque: String(entry.porque || '').trim(),
    });
  }
  return out;
}

/** A pergunta de origem de cada item: ``item -> {n, texto, resposta}``.
 *
 * O vínculo é o mesmo do servidor: ``questions[i].item`` pareado com ``answers[i]`` nas
 * rodadas de fase ``prd``. Percorrendo em ordem crescente de ``n``, a rodada mais recente
 * vence — é a última vez em que aquele item foi perguntado.
 */
function _origins(d) {
  const rounds = ((d || {}).rounds || [])
    .filter((r) => r.phase === 'prd')
    .slice()
    .sort((a, b) => a.n - b.n);
  const out = {};
  for (const round of rounds) {
    const answers = round.answers || [];
    (round.questions || []).forEach((question, i) => {
      const item = String((question || {}).item || '').trim();
      if (!item) return;
      out[item] = {
        n: round.n,
        texto: String((question || {}).texto || '').trim(),
        resposta: String(answers[i] || '').trim(),
      };
    });
  }
  return out;
}

/** O card do ADR validado pelo servidor, ou ``{}`` (mesma regra do ``_last_adr_card``). */
function _adrCard(d) {
  const rounds = ((d || {}).rounds || []).filter((r) => {
    if (r.phase !== 'adr') return false;
    const card = r.scorecard;
    return Boolean(card) && typeof card === 'object' && 'secoes' in card;
  });
  if (!rounds.length) return {};
  const last = rounds.reduce((best, r) => (r.n > best.n ? r : best), rounds[0]);
  return last.scorecard || {};
}

/** 'PRD 92% · ADR completo' / '· Faltam N seções', tudo lido do que o servidor calculou. */
function _statusLine(d) {
  const percent = Math.round(((d || {}).prd_coverage || 0) * 100);
  const missing = ((_adrCard(d) || {}).faltando || []).length;
  const adr = (d || {}).adr_ready
    ? 'ADR completo'
    : (missing === 1 ? 'Falta 1 seção' : `Faltam ${missing} seções`);
  return `PRD ${percent}% · ${adr}`;
}

/** O texto que está NA TELA: o do textarea quando o painel está em edição. */
function _screenMarkdown(kind) {
  if (_editing[kind]) return String(_drafts[kind] || '');
  return _markdown(_doc(_detail, kind));
}

/* ── montagem da tela ── */

function _panel(kind) {
  const name = el('h2', { text: kind === 'prd' ? PRD_NAME : ADR_FALLBACK });
  const tag = kind === 'adr' ? el('span', { class: 'small', text: 'MADR' }) : null;
  const mark = el('span', { class: 'small', hidden: true });
  const editBtn = el('button', { type: 'button', class: 'btn', text: 'Editar' });
  const body = el('div', { class: 'disc-doc-body' });
  const root = el('section', { class: 'disc-doc' },
    el('header', {}, name, tag, mark, editBtn), body);
  editBtn.addEventListener('click', () => _startEdit(kind));
  _nodes[kind] = { root, name, mark, editBtn, body, textarea: null };
  return root;
}

function _build(root) {
  _nodes = {};
  const page = el('main', { class: 'page mid' });
  const heading = el('h1', { text: 'PRD e ADR' });
  const tokens = el('span', { class: 'small' });
  page.appendChild(el('div', { class: 'row between' }, heading, tokens));

  const status = el('p', { class: 'small' });
  page.appendChild(status);

  // ── migalhas das fases: as telas das fases 1 e 2 redirecionam de volta para cá enquanto o
  // status é ``adr_revisao``, então um link para elas só daria a volta; 'Quebra' é link porque
  // a fase 3 tem tela própria (a rota só abre depois da aprovação, que muda o status).
  page.appendChild(el('nav', { class: 'disc-steps', 'aria-label': 'Fases da descoberta' },
    el('span', { text: 'Contexto ✓' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { text: 'PRD ✓' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { class: 'on', 'aria-current': 'page', text: 'ADR' }),
    el('span', { class: 'sep', text: '›' }),
    el('a', { class: 'next', href: `#/descobertas/${_id}/quebra`, text: 'Quebra' }),
    el('span', { class: 'sep', text: '›' }),
    el('span', { class: 'next', text: 'Backlog' })));

  page.appendChild(el('div', { class: 'disc-docs' }, _panel('prd'), _panel('adr')));

  const download = el('button', { type: 'button', class: 'btn', text: 'Baixar .md' });
  const approve = el('button', { type: 'button', class: 'btn main', text: 'Aprovar e quebrar' });
  page.appendChild(el('div', { class: 'disc-doc-foot' },
    el('p', { class: 'small', text: 'Os dois vão como anexo em cada tarefa criada.' }),
    download, approve));
  root.appendChild(page);

  download.addEventListener('click', () => _downloadBoth());
  approve.addEventListener('click', () => _approve());

  _nodes.heading = heading;
  _nodes.tokens = tokens;
  _nodes.status = status;
  _nodes.download = download;
  _nodes.approve = approve;
}

/* ── corpo do painel do PRD ── */

/** A rastreabilidade de um item: rótulo, rodada, pergunta de origem e a marca do scorecard. */
function _traceLine(item, origin, entry) {
  const line = el('p', { class: 'disc-doc-item' });
  line.appendChild(el('b', { text: `${item.id} — ${item.title}` }));
  if (origin) {
    line.appendChild(el('span', { text: ` · rodada ${origin.n}` }));
    if (origin.texto) line.appendChild(el('span', { text: ` · ${origin.texto}` }));
  }
  const estado = String((entry || {}).estado || '');
  if (ASSUMED_STATES.includes(estado)) {
    const label = STATE_LABELS[estado];
    const porque = String((entry || {}).porque || '').trim();
    line.appendChild(el('span', {
      class: 'mark', text: porque ? ` · ${label}: ${porque}` : ` · ${label}`,
    }));
  }
  return line;
}

/** A caixa amarela das premissas; fica escondida quando o agente não assumiu nenhuma. */
function _assumeBox() {
  const list = _assumptions(_detail);
  const box = el('div', { class: 'disc-assume' });
  if (!list.length) {
    box.hidden = true;
    return box;
  }
  box.appendChild(el('p', {
    text: list.length === 1
      ? '1 premissa assumida pelo agente'
      : `${list.length} premissas assumidas pelo agente`,
  }));
  const items = el('ul', {});
  for (const entry of list) {
    const label = `${entry.item} — ${entry.titulo} (${STATE_LABELS[entry.estado]})`;
    items.appendChild(el('li', { text: entry.porque ? `${label}: ${entry.porque}` : label }));
  }
  box.appendChild(items);
  return box;
}

function _prdNodes() {
  const d = _detail || {};
  const markdown = _markdown(_doc(d, 'prd'));
  const origins = _origins(d);
  const byItem = new Map(_entries(d).map((entry) => [String(entry.item || ''), entry]));
  const nodes = [];
  for (const block of _blocks(markdown)) {
    const box = el('div', {},
      el('p', { class: 'key', text: block.title }),
      el('p', { text: block.body }));
    // Seção de pilar: embaixo dela entram os 4 itens da rubrica daquele pilar.
    const pillar = PILLARS.find((p) => p.title === block.title);
    if (pillar) {
      for (const item of ITEMS.filter((i) => i.pillar === pillar.id)) {
        box.appendChild(_traceLine(item, origins[item.id], byItem.get(item.id)));
      }
    }
    nodes.push(box);
  }
  if (!nodes.length) {
    nodes.push(el('p', { class: 'small', text: 'O PRD ainda não foi escrito.' }));
  }
  nodes.push(_assumeBox());
  return nodes;
}

/* ── corpo do painel do ADR ── */

function _adrNodes() {
  const markdown = _markdown(_doc(_detail, 'adr'));
  const nodes = [];
  const front = _frontMatter(markdown);
  if (front) {
    nodes.push(el('div', {},
      el('p', { class: 'key', text: 'status' }),
      el('p', { text: [front.status, front.date].filter(Boolean).join(' · ') })));
  }
  for (const block of _blocks(markdown)) {
    nodes.push(el('div', {},
      el('p', { class: 'key', text: block.title }),
      el('p', { text: block.body })));
  }
  if (!nodes.length) {
    nodes.push(el('p', { class: 'small', text: 'O ADR ainda não foi escrito.' }));
  }
  return nodes;
}

/* ── pintura ── */

function _paintHead() {
  if (!_nodes) return;
  const d = _detail || {};
  _nodes.heading.textContent = d.title || 'PRD e ADR';
  _nodes.tokens.textContent = `${formatTokens(d.tokens)} tokens`;
  _nodes.status.textContent = _statusLine(d);
}

function _paintFoot() {
  if (!_nodes) return;
  _nodes.download.disabled = _busy;
  _nodes.approve.disabled = _busy || !_screenMarkdown('adr').trim();
}

function _paintPanel(kind) {
  const panel = _nodes ? _nodes[kind] : null;
  if (!panel) return;
  const d = _detail || {};
  const doc = _doc(d, kind);
  panel.name.textContent = kind === 'prd' ? PRD_NAME : (d.adr_filename || ADR_FALLBACK);

  // A marca da edição manual é o ``manual_at`` que o servidor gravou na versão corrente.
  const manual = Boolean(doc && doc.manual_at);
  panel.mark.hidden = !manual;
  panel.mark.textContent = manual ? `editado à mão · v${doc.version}` : '';

  panel.editBtn.hidden = _editing[kind];
  panel.editBtn.disabled = _busy || !_markdown(doc);

  // Painel em edição nunca é repintado: o texto da pessoa está dentro do textarea.
  if (_editing[kind]) return;
  panel.body.replaceChildren(...(kind === 'prd' ? _prdNodes() : _adrNodes()));
}

function _paint() {
  if (!_nodes) return;
  _paintHead();
  _paintPanel('prd');
  _paintPanel('adr');
  _paintFoot();
}

function _paintError(message) {
  _root.textContent = '';
  _nodes = null;
  const page = el('main', { class: 'page mid' });
  const box = el('div', { class: 'empty' });
  box.appendChild(el('h1', { text: 'Não foi possível abrir a descoberta' }));
  box.appendChild(el('p', { text: message }));
  const retry = el('button', { type: 'button', class: 'btn main big', text: 'Tentar de novo' });
  retry.addEventListener('click', () => {
    _root.textContent = '';
    _build(_root);
    _paint();
    _load();
  });
  box.appendChild(retry);
  box.appendChild(el('a', { class: 'btn', href: '#/descobertas', text: 'Voltar às descobertas' }));
  page.appendChild(box);
  _root.appendChild(page);
}

/* ── modo edição ── */

function _editNodes(kind) {
  const panel = _nodes[kind];
  const area = el('textarea', {
    'aria-label': kind === 'prd' ? 'Markdown do PRD' : 'Markdown do ADR',
    spellcheck: 'false',
  });
  area.value = _drafts[kind] || '';
  area.addEventListener('input', () => {
    _drafts[kind] = area.value;
    _paintFoot();
  });
  const save = el('button', { type: 'button', class: 'btn main', text: 'Salvar' });
  const cancel = el('button', { type: 'button', class: 'btn', text: 'Cancelar' });
  save.addEventListener('click', () => _save(kind));
  cancel.addEventListener('click', () => _cancelEdit(kind));
  panel.textarea = area;
  return [area, el('div', { class: 'disc-acts' }, save, cancel)];
}

/** Troca o corpo do painel pelo markdown inteiro num textarea. */
function _startEdit(kind) {
  if (_busy || _editing[kind]) return;
  const markdown = _markdown(_doc(_detail, kind));
  if (!markdown) {
    showToast('O documento ainda não foi escrito pelo agente.');
    return;
  }
  _editing[kind] = true;
  _drafts[kind] = markdown;
  const panel = _nodes[kind];
  panel.editBtn.hidden = true;
  panel.body.replaceChildren(..._editNodes(kind));
  panel.textarea.focus();
  _paintFoot();
}

/** Descarta o texto digitado e volta ao modo leitura. */
function _cancelEdit(kind) {
  _editing[kind] = false;
  _drafts[kind] = '';
  if (_nodes && _nodes[kind]) _nodes[kind].textarea = null;
  _paintPanel(kind);
  _paintFoot();
}

/* ── ações ── */

function _setBusy(value) {
  _busy = value;
  _paintPanel('prd');
  _paintPanel('adr');
  _paintFoot();
}

/** Redirecionamento programático: o ``_leaving`` evita que o ``canLeave`` o segure. */
function _goTo(hash) {
  _leaving = true;
  navigate(hash);
}

/** Leva a pessoa para a tela da fase certa; devolve ``true`` quando redirecionou. */
function _syncRoute(d) {
  const status = String((d || {}).status || '');
  if (status === DOCS_STATUS) return false;
  if (status === 'adr_entrevista') {
    // Rodada do Arquiteto reaberta: a entrevista da fase 2 é a tela certa.
    _goTo(`#/descobertas/${_id}/adr`);
  } else if (status === 'rascunho' || status.startsWith('prd_')) {
    // Pilar reaberto (ou PRD ainda em aberto): a fase 1 é a tela certa.
    _goTo(`#/descobertas/${_id}`);
  } else if (status === 'quebra') {
    // ADR aprovado: a quebra em tarefas é a tela da fase 3.
    _goTo(`#/descobertas/${_id}/quebra`);
  } else {
    // 'concluida', 'abandonada': não há mais documento para revisar aqui.
    _goTo('#/descobertas');
  }
  return true;
}

/** Grava a edição à mão: ``manual: true`` cria a versão seguinte e preserva a anterior. */
async function _save(kind) {
  if (_busy) return;
  const content = String(_drafts[kind] || '');
  if (!content.trim()) {
    showToast('O documento não pode ficar vazio.');
    return;
  }
  _setBusy(true);
  try {
    const data = await api.writeDiscoveryDoc(_id, kind, { content, manual: true });
    if (!_root) return;
    const version = ((data || {}).doc || {}).version || 0;
    showToast(`${kind === 'prd' ? 'PRD' : 'ADR'} salvo como versão ${version}.`);
    _editing[kind] = false;
    _drafts[kind] = '';
    if (_nodes && _nodes[kind]) _nodes[kind].textarea = null;
    await _load();
  } catch (err) {
    showToast(err.message);
  } finally {
    if (_root) _setBusy(false);
  }
}

/** Gera os dois arquivos no próprio navegador, com o texto que está na tela. */
function _file(name, text) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/markdown;charset=utf-8' }));
  const link = el('a', { href: url, download: name });
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

function _downloadBoth() {
  const d = _detail || {};
  const adrName = String(d.adr_filename || ADR_FALLBACK).split('/').pop() || 'adr.md';
  _file(PRD_NAME, _screenMarkdown('prd'));
  _file(adrName, _screenMarkdown('adr'));
}

/** Aprova o ADR (o servidor carimba o PRD junto) e leva a descoberta para a quebra. */
async function _approve() {
  if (_busy) return;
  if (_editing.prd || _editing.adr) {
    showToast('Salve ou cancele a edição antes de aprovar.');
    return;
  }
  const markdown = _screenMarkdown('adr');
  if (!markdown.trim()) {
    showToast('O ADR ainda não foi escrito: responda a rodada do Arquiteto.');
    return;
  }
  const ok = await confirmAction({
    title: 'Aprovar o PRD e o ADR?',
    text: 'Os dois documentos ficam aprovados e a descoberta segue para a quebra em tarefas.',
    confirmLabel: 'Aprovar e quebrar',
    tone: 'go',
  });
  if (!ok || !_root) return;
  _setBusy(true);
  try {
    await api.writeDiscoveryDoc(_id, 'adr', { content: markdown, approve: true });
    showToast('PRD e ADR aprovados. A descoberta seguiu para a quebra em tarefas.');
    // A fase 3 tem tela própria: a quebra em tarefas é o destino.
    _goTo(`#/descobertas/${_id}/quebra`);
  } catch (err) {
    // Inclui o 409 do corte do ADR (seção vazia ou menos de duas opções completas).
    showToast(err.message);
  } finally {
    if (_root) _setBusy(false);
  }
}

/* ── carga e eventos ── */

/** ``true`` quando algum painel tem texto editado e ainda não salvo. */
function _dirty() {
  for (const kind of ['prd', 'adr']) {
    if (!_editing[kind]) continue;
    const draft = String(_drafts[kind] || '');
    if (draft.trim() && draft !== _markdown(_doc(_detail, kind))) return true;
  }
  return false;
}

/** Mescla o resumo que veio do barramento da descoberta. */
function _onEvent(discovery) {
  if (!_root || !discovery) return;
  const previous = _detail || {};
  const moved = previous.current_round !== discovery.current_round
    || previous.status !== discovery.status;
  _detail = { ...previous, ...discovery };
  _busy = false;
  // Fase trocada pelo servidor: esta deixa de ser a tela certa.
  if (_syncRoute(_detail)) return;
  _paintHead();
  const editing = _editing.prd || _editing.adr;
  if (moved && !editing) {
    // Rodada (ou fase) nova: o detalhe traz os documentos de novo.
    _load();
    return;
  }
  // Com um painel aberto em edição o detalhe NÃO é relido: o texto da pessoa manda.
  _paintPanel('prd');
  _paintPanel('adr');
  _paintFoot();
}

async function _load() {
  const id = _id;
  let detail;
  try {
    detail = await api.fetchDiscovery(id);
  } catch (err) {
    if (!_root || _id !== id) return;
    _paintError(err.message);
    return;
  }
  if (!_root || _id !== id) return;
  _detail = detail;
  // A descoberta pode ter saído de ``adr_revisao`` antes desta leitura.
  if (_syncRoute(detail)) return;
  _leaving = false;
  document.title = `${detail.title || 'Descoberta'} · Esteira Agêntica`;
  _paint();

  // Descoberta encerrada e lida do banco não tem eventos para acompanhar.
  if (detail.last_event_id === undefined) return;
  // ``connectDiscoverySSE`` fecha o fluxo anterior antes de abrir o novo.
  connectDiscoverySSE(id, detail.last_event_id, {
    discovery: ({ discovery }) => _onEvent(discovery),
  }, () => {
    // Queda da conexão: busca o detalhe de novo, que reabre o fluxo. O ``_id`` guardado
    // segura a corrida com o unmount.
    setTimeout(() => {
      if (_root && _id === id) _load();
    }, RECONNECT_MS);
  });
}

export const discoveryDocsScreen = {
  mount(root, params) {
    _root = root;
    _id = params.id;
    _detail = null;
    _nodes = null;
    _busy = false;
    _leaving = false;
    _editing = { prd: false, adr: false };
    _drafts = { prd: '', adr: '' };
    document.title = 'PRD e ADR · Esteira Agêntica';
    _build(root);
    _paint();
    _load();
  },
  async canLeave() {
    if (_leaving || !_dirty()) return true;
    return confirmAction({
      title: 'Sair com a edição não salva?',
      text: 'O texto digitado é descartado; o documento continua na versão que o servidor gravou.',
      confirmLabel: 'Sair mesmo assim',
      tone: 'risk',
    });
  },
  unmount() {
    disconnectDiscoverySSE();
    _root = null;
    _id = null;
    _detail = null;
    _nodes = null;
    _busy = false;
    _editing = { prd: false, adr: false };
    _drafts = { prd: '', adr: '' };
  },
};
