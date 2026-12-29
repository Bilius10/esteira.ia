/**
 * Agrupamento das etapas e os textos de situação, num lugar só: o quadro usa as 5 colunas e o
 * detalhe as 3 fases com as 14 etapas. Nenhum termo interno ('checkpoint', 'lint', 'effort')
 * aparece na interface.
 */
import { formatTokens, repoShortName } from './utils.js';

/** Colunas do quadro, na ordem, com as fases do servidor que caem em cada uma. */
export const COLUMNS = [
  {
    id: 'afazer',
    title: 'A fazer',
    phases: ['backlog'],
    empty: 'As tarefas novas e as issues trazidas do GitHub ficam aqui.',
  },
  {
    id: 'planejando',
    title: 'Planejando',
    phases: ['ambiente', 'analise', 'aprovacao'],
    empty: 'Inicie uma tarefa e o plano dela aparece aqui para você aprovar.',
  },
  {
    id: 'construindo',
    title: 'Construindo',
    phases: ['desenvolvimento', 'validacao'],
    empty: 'Código, testes e revisão acontecem aqui, sem precisar de você.',
  },
  {
    id: 'entregando',
    title: 'Entregando',
    phases: ['entrega'],
    empty: 'O Pull Request aparece aqui quando estiver pronto para revisar.',
  },
  {
    id: 'concluidas',
    title: 'Concluídas',
    phases: ['concluida'],
    empty: 'As tarefas mescladas ficam aqui.',
  },
];

/** As 14 etapas em 3 fases, na ordem em que acontecem. */
export const DETAIL_PHASES = [
  { id: 'planejando', title: 'Planejando', steps: ['s1', 's6', 's6b', 's2', 's3', 's4', 's5'] },
  { id: 'construindo', title: 'Construindo', steps: ['s7', 's8', 's9', 's10'] },
  { id: 'entregando', title: 'Entregando', steps: ['s11', 's12', 's13'] },
];

/** Total de etapas da tarefa (as 14 do detalhe). */
export const TOTAL_STEPS = DETAIL_PHASES.reduce((n, phase) => n + phase.steps.length, 0);

/** Nome de cada etapa em português simples, sem termos internos. */
export const STEP_LABELS = {
  s1: 'Receber a tarefa',
  s6: 'Clonar o repositório e criar a branch',
  s6b: 'Preparar o ambiente Docker',
  s2: 'Ler e analisar a tarefa',
  s3: 'Ler a skill do agente',
  s4: 'Montar o plano',
  s5: 'Aprovar o plano',
  s7: 'Escrever o código',
  s8: 'Rodar os testes',
  s9: 'Conferir se está completo',
  s10: 'Padronizar o código',
  s11: 'Abrir o Pull Request',
  s12: 'Revisar no GitHub',
  s13: 'Concluir a tarefa',
};

/** O que está acontecendo, para a etapa em andamento. */
export const STEP_DOING = {
  s1: 'Recebendo a tarefa',
  s6: 'Clonando o repositório',
  s6b: 'Preparando o ambiente',
  s2: 'Lendo e analisando a tarefa',
  s3: 'Lendo a skill do agente',
  s4: 'Montando o plano',
  s5: 'Aguardando sua aprovação',
  s7: 'Escrevendo o código',
  s8: 'Rodando os testes',
  s9: 'Conferindo se está completo',
  s10: 'Padronizando o código',
  s11: 'Abrindo o Pull Request',
  s12: 'Aguardando sua revisão',
  s13: 'Concluindo a tarefa',
};

/** Em que ponto a tarefa parou, para a frase "Parou ...". */
export const STEP_WHEN = {
  s1: 'ao receber a tarefa',
  s6: 'ao clonar o repositório',
  s6b: 'ao preparar o ambiente',
  s2: 'ao ler e analisar a tarefa',
  s3: 'ao ler a skill do agente',
  s4: 'ao montar o plano',
  s5: 'na aprovação do plano',
  s7: 'ao escrever o código',
  s8: 'ao rodar os testes',
  s9: 'ao conferir se está completo',
  s10: 'ao padronizar o código',
  s11: 'ao abrir o Pull Request',
  s12: 'ao revisar no GitHub',
  s13: 'ao concluir a tarefa',
};

// Títulos que o servidor manda em ``failed_step``, para traduzir de volta ao rótulo novo.
const TITLE_TO_ID = {
  'Receber tarefa': 's1',
  'Clonar repo e criar branch': 's6',
  'Preparar ambiente Docker': 's6b',
  'Leitura e análise da tarefa': 's2',
  'Leitura da skill do agente': 's3',
  'Planejamento': 's4',
  'Checkpoint: aprovação do plano': 's5',
  'Implementação': 's7',
  'Rodar testes': 's8',
  'Revisão de completude': 's9',
  'Lint + format': 's10',
  'Commit, push e Pull Request': 's11',
  'Validação do PR': 's12',
  'Concluída': 's13',
};

const PHASE_TO_COLUMN = new Map();
for (const column of COLUMNS) for (const phase of column.phases) PHASE_TO_COLUMN.set(phase, column.id);

const DONE_STATUS = new Set(['done', 'skipped']);

/** Coluna do quadro em que a tarefa aparece. */
export function columnOf(run) {
  if (!run) return 'afazer';
  if (run.status === 'done') return 'concluidas';
  return PHASE_TO_COLUMN.get(run.phase) || 'afazer';
}

/** Rótulo da etapa, aceitando o id ('s7') ou o título que o servidor usa. */
export function stepLabel(idOrTitle) {
  if (!idOrTitle) return '';
  if (STEP_LABELS[idOrTitle]) return STEP_LABELS[idOrTitle];
  const id = TITLE_TO_ID[idOrTitle];
  return id ? STEP_LABELS[id] : String(idOrTitle);
}

/** Quantas das 14 etapas estão prontas. Tarefa concluída sem a lista de etapas conta todas. */
export function progress(run) {
  if (!run) return 0;
  const steps = Array.isArray(run.steps) ? run.steps : [];
  if (!steps.length) return run.status === 'done' ? TOTAL_STEPS : 0;
  return steps.filter((step) => DONE_STATUS.has(step.status)).length;
}

/** A etapa em andamento (ou esperando), ou ``null``. */
export function currentStep(run) {
  const steps = (run && run.steps) || [];
  return steps.find((step) => step.status === 'running' || step.status === 'waiting') || null;
}

/** Situação de um conjunto de etapas: o estado mais importante vence. */
export function phaseStatus(steps) {
  const list = steps || [];
  if (list.some((step) => step.status === 'error')) return 'error';
  if (list.some((step) => step.status === 'waiting')) return 'waiting';
  if (list.some((step) => step.status === 'running')) return 'running';
  if (list.length && list.every((step) => DONE_STATUS.has(step.status))) return 'done';
  return 'pending';
}

/** Situação em texto, para quem precisa do estado além da cor. */
export function phaseStatusText(status, { done = 0, total = 0 } = {}) {
  if (status === 'done') return `${total} etapas prontas`;
  if (status === 'error') return 'Parou aqui';
  if (status === 'waiting') return 'Esperando por você';
  if (status === 'running') return `${done} de ${total} etapas`;
  return 'Ainda não começou';
}

/** Gasto e teto de tokens em texto (ex.: '503,1k de 500k'); vazio quando não há gasto. */
export function tokensText(run) {
  const used = Number((run && run.tokens) || 0);
  const limit = Number((run && run.token_budget) || 0);
  if (!used && !limit) return '';
  if (limit > 0) return `${formatTokens(used)} de ${formatTokens(limit)}`;
  return `${formatTokens(used)}, sem limite`;
}

/**
 * Por que a tarefa espera pelo usuário: ``{kind, text}`` a partir de ``run.attention``
 * (ver ``RunContext.attention`` no servidor) ou ``null``.
 */
export function attentionText(run) {
  const attention = run && run.attention;
  if (!attention) return null;
  const kind = attention.kind;
  if (kind === 'plan') return { kind, text: 'Aguardando sua aprovação' };
  if (kind === 'review') return { kind, text: 'Aguardando sua revisão' };
  if (kind === 'budget') {
    const amounts = tokensText(run);
    return { kind, text: amounts ? `Teto de tokens atingido · ${amounts}` : 'Teto de tokens atingido' };
  }
  if (kind === 'error') {
    return { kind, text: failedText(run.failed_step) };
  }
  return { kind, text: 'Esperando por você' };
}

/** "Parou ao rodar os testes" a partir do título que o servidor manda. */
export function failedText(failedStep) {
  const id = TITLE_TO_ID[failedStep] || '';
  const when = STEP_WHEN[id];
  if (when) return `Parou ${when}`;
  const step = stepLabel(failedStep);
  return step ? `Parou em: ${step}` : 'A tarefa parou';
}

/** Linha de situação do card, quando nada espera pelo usuário. */
export function statusText(run) {
  if (!run) return '';
  if (run.queued) return 'Na fila, começa quando abrir vaga';
  if (run.status === 'idle') {
    if (run.needs_completion) return 'Falta completar os dados';
    if (run.issue && run.issue.closed) return 'A issue foi fechada no GitHub';
    if (run.issue && run.issue.changed) return 'Issue alterada. Revise antes de iniciar';
    return 'Pronta para iniciar';
  }
  if (run.status === 'done') return run.issue_closed ? 'Concluída, issue fechada' : 'Concluída';
  const current = currentStep(run);
  if (current) return STEP_DOING[current.id] || stepLabel(current.id);
  if (run.status === 'running') return 'Em andamento';
  return '';
}

/** Nome curto do repositório da tarefa. */
export function runRepoName(run) {
  return repoShortName((run && run.repo_url) || '');
}
