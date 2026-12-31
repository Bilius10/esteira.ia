const BASE = '/api';

/** Campo de um erro 422 do pydantic: o último item texto de ``loc``, sem contar 'body'. */
function _locField(loc) {
  if (!Array.isArray(loc)) return null;
  const names = loc.filter(part => typeof part === 'string' && part !== 'body');
  return names.length ? names[names.length - 1] : null;
}

/** Mensagem em português para o tipo do erro de validação do pydantic. */
function _validationMessage(type) {
  return type === 'missing' || type === 'string_too_short' ? 'Campo obrigatório.' : 'Valor inválido.';
}

/**
 * Erro montado a partir do corpo da resposta. ``error.field`` diz o campo que falhou (ou
 * ``null``); ``error.detail`` traz a mensagem do servidor e ``error.errors`` a lista
 * ``{field, message}`` de um 422 do pydantic. ``error.status`` é o status HTTP.
 */
function _buildError(status, body) {
  const detail = body ? body.detail : undefined;
  let error;
  if (typeof detail === 'string') {
    error = new Error(detail);
    error.detail = detail;
    error.field = typeof body.field === 'string' && body.field ? body.field : null;
  } else if (Array.isArray(detail) && detail.length) {
    const errors = detail.map(item => ({
      field: _locField(item && item.loc),
      message: _validationMessage(item && item.type),
    }));
    error = new Error(errors[0].message);
    error.field = errors[0].field;
    error.errors = errors;
  } else {
    error = new Error(`Erro ${status} no servidor`);
    error.field = null;
  }
  error.status = status;
  if (body && Array.isArray(body.repos)) error.repos = body.repos;
  return error;
}

async function _fetch(path, opts = {}) {
  const res = await fetch(BASE + path, opts);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw _buildError(res.status, body);
  }
  return res.json();
}

export async function fetchHealth() {
  return _fetch('/health');
}

export async function fetchRuns(filters = {}) {
  const p = new URLSearchParams();
  if (filters.status) p.set('status', filters.status);
  if (filters.phase) p.set('phase', filters.phase);
  if (filters.repoId !== undefined && filters.repoId !== null) p.set('repo_id', String(filters.repoId));
  if (filters.limit) p.set('limit', String(filters.limit));
  if (filters.offset) p.set('offset', String(filters.offset));
  const qs = p.toString();
  return _fetch('/runs' + (qs ? '?' + qs : ''));
}

export async function fetchRunDetail(taskId) {
  return _fetch(`/runs/${taskId}`);
}

export async function fetchSummary() {
  return _fetch('/runs/summary');
}

/** Tarefas que esperam pelo usuário: ``{ notifications, last_event_id }``. */
export async function fetchNotifications() {
  return _fetch('/notifications');
}

export async function fetchContextFiles(taskId) {
  return _fetch(`/runs/${taskId}/context`);
}

export async function createRun(data) {
  return _fetch('/runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function updateRun(taskId, data) {
  return _fetch(`/runs/${taskId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

/** Envia anexos em multipart. O navegador define o Content-Type com o boundary. */
export async function uploadAttachments(taskId, files) {
  const fd = new FormData();
  for (const file of files) fd.append('files', file, file.name);
  return _fetch(`/runs/${taskId}/attachments`, { method: 'POST', body: fd });
}

export async function deleteAttachment(taskId, name) {
  return _fetch(`/runs/${taskId}/attachments/${encodeURIComponent(name)}`, { method: 'DELETE' });
}

export async function startRun(taskId) {
  return _fetch(`/runs/${taskId}/start`, { method: 'POST' });
}

export async function stopRun(taskId) {
  return _fetch(`/runs/${taskId}/stop`, { method: 'POST' });
}

export async function resolveCheckpoint(taskId, decision, feedback = '') {
  return _fetch(`/runs/${taskId}/checkpoint`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision, feedback }),
  });
}

/**
 * Decisão na pausa do teto de tokens: 'continue' (com ``tokenBudget``, o novo teto maior que
 * o gasto), 'unlimited' ou 'stop'.
 */
export async function resolveBudget(taskId, decision, tokenBudget = null) {
  return _fetch(`/runs/${taskId}/budget`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision, token_budget: tokenBudget }),
  });
}

export async function retryRun(taskId) {
  return _fetch(`/runs/${taskId}/retry`, { method: 'POST' });
}

export async function deleteRun(taskId) {
  return _fetch(`/runs/${taskId}`, { method: 'DELETE' });
}

// ── repositórios cadastrados ──

/** Lista os repositórios cadastrados: ``{ repos }``. */
export async function fetchRepos() {
  return _fetch('/repos');
}

/** Confere no GitHub, sem cadastrar, se o repositório existe e aceita escrita. */
export async function verifyRepo(url) {
  return _fetch('/repos/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url }),
  });
}

export async function createRepo(data) {
  return _fetch('/repos', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function updateRepo(repoId, data) {
  return _fetch(`/repos/${repoId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function deleteRepo(repoId) {
  return _fetch(`/repos/${repoId}`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
  });
}

/** Busca agora as issues novas do repositório: ``{ imported, repo }``. */
export async function syncRepo(repoId) {
  return _fetch(`/repos/${repoId}/sync`, { method: 'POST' });
}

// ── conexões de LLM ──

/** Tipos que podem ser cadastrados, com modo, uso de chave e comandos: ``{ kinds }``. */
export async function fetchConnectionKinds() {
  return _fetch('/connections/kinds');
}

/** Conexões cadastradas, sem as chaves: ``{ connections }``. */
export async function fetchConnections() {
  return _fetch('/connections');
}

/** Cadastra a conexão. A chave só vai no corpo; a resposta traz só o final dela. */
export async function createConnection(data) {
  return _fetch('/connections', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

/** Edita nome, endereço e chave. Sem ``api_key`` no corpo, a chave atual fica. */
export async function updateConnection(connectionId, data) {
  return _fetch(`/connections/${encodeURIComponent(connectionId)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function deleteConnection(connectionId) {
  return _fetch(`/connections/${encodeURIComponent(connectionId)}`, { method: 'DELETE' });
}

/** Teste rápido da conexão: ``{ ok, message, connection }``. */
export async function testConnection(connectionId) {
  return _fetch(`/connections/${encodeURIComponent(connectionId)}/test`, { method: 'POST' });
}

/** Modelos da conexão: ``{ models: [{name, context_window, tested, ...}], free_text }``. */
export async function fetchConnectionModels(connectionId) {
  return _fetch(`/connections/${encodeURIComponent(connectionId)}/models`);
}

// ── descobertas ──

/** Descobertas cadastradas: ``{ discoveries, total, last_event_id }``. */
export async function fetchDiscoveries(filters = {}) {
  const p = new URLSearchParams();
  if (filters.status) p.set('status', filters.status);
  if (filters.repoId !== undefined && filters.repoId !== null) p.set('repo_id', String(filters.repoId));
  if (filters.limit) p.set('limit', String(filters.limit));
  if (filters.offset) p.set('offset', String(filters.offset));
  const qs = p.toString();
  return _fetch('/discoveries' + (qs ? '?' + qs : ''));
}

/** Detalhe da descoberta, com ``rounds``, ``docs``, ``tasks`` e ``last_event_id``. */
export async function fetchDiscovery(discoveryId) {
  return _fetch(`/discoveries/${discoveryId}`);
}

/** Cria a descoberta em rascunho; nada é iniciado aqui. Devolve o resumo dela. */
export async function createDiscovery(data) {
  return _fetch('/discoveries', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

/** Edita a descoberta enquanto ela está em rascunho (409 depois disso). Devolve o resumo. */
export async function updateDiscovery(discoveryId, data) {
  return _fetch(`/discoveries/${discoveryId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

/** Exclui a descoberta, as rodadas, os documentos e os anexos: ``{ ok }``. */
export async function deleteDiscovery(discoveryId) {
  return _fetch(`/discoveries/${discoveryId}`, { method: 'DELETE' });
}

/** Inicia a entrevista (rascunho → ``prd_entrevista``): ``{ ok, discovery }``. */
export async function startDiscovery(discoveryId) {
  return _fetch(`/discoveries/${discoveryId}/start`, { method: 'POST' });
}

/** Grava as respostas da rodada ``n``, por índice: ``{ ok, round, discovery }``. */
export async function answerDiscoveryRound(discoveryId, n, answers, notes = '') {
  return _fetch(`/discoveries/${discoveryId}/rounds/${n}/answers`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ answers, notes }),
  });
}

/**
 * Escreve (ou aprova) o PRD ou o ADR: ``{ ok, doc, discovery }``.
 *
 * ``manual: true`` é a edição feita à mão na tela de revisão: o servidor grava uma VERSÃO NOVA
 * do documento, preserva a anterior e marca o texto para as rodadas seguintes do agente não o
 * sobrescreverem — e não aprova nada.
 */
export async function writeDiscoveryDoc(discoveryId, kind, { content, approve = false, force = false, manual = false }) {
  return _fetch(`/discoveries/${discoveryId}/docs/${kind}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content, approve, force, manual }),
  });
}

/** Registra a decisão da pessoa sobre um conflito do ADR com o PRD ('reabrir' | 'aceitar'): ``{ ok, round, discovery }``. */
export async function decideDiscoveryConflict(discoveryId, pilar, decisao) {
  return _fetch(`/discoveries/${discoveryId}/conflicts`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pilar, decisao }),
  });
}

/** Anexa arquivos à descoberta em multipart (campo ``files``): ``{ ok, attachments }``. */
export async function uploadDiscoveryAttachments(discoveryId, files) {
  const fd = new FormData();
  for (const file of files) fd.append('files', file, file.name);
  return _fetch(`/discoveries/${discoveryId}/attachments`, { method: 'POST', body: fd });
}

/**
 * Gera a quebra em tarefas (uma única chamada ao modelo): ``{ ok, discovery, tasks }``.
 *
 * Numeração, ordem, dependência e contagem de critérios vêm todas do servidor.
 */
export async function generateDiscoveryBreakdown(discoveryId) {
  return _fetch(`/discoveries/${discoveryId}/breakdown`, { method: 'POST' });
}

/**
 * Salva a quebra: ``tarefas`` na ordem da tela (a posição é a ordem nova) e a chave ``juntar``
 * ('juntar numa tarefa só'). Devolve ``{ ok, discovery, tasks }``.
 */
export async function saveDiscoveryBreakdown(discoveryId, { tarefas, juntar }) {
  return _fetch(`/discoveries/${discoveryId}/breakdown`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tarefas, juntar }),
  });
}

/** Cadastra as tarefas marcadas no backlog (as runs nascem paradas): ``{ ok, discovery, tasks }``. */
export async function registerDiscoveryBacklog(discoveryId) {
  return _fetch(`/discoveries/${discoveryId}/backlog`, { method: 'POST' });
}
