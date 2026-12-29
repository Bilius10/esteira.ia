/**
 * Tela 'Tarefa criada' (rota ``#/tarefas/:id/criada``): confirma a criação e oferece os três
 * caminhos naturais — iniciar agora, ver a tarefa ou criar outra no mesmo repositório.
 */
import { fetchRunDetail, startRun } from './api.js';
import { navigate } from './router.js';
import { el, showToast } from './utils.js';

let _taskId = null;

export const taskCreatedScreen = {
  async mount(root, params) {
    _taskId = params.id;
    document.title = 'Tarefa criada · Esteira Agêntica';
    const page = el('main', { class: 'page mid' });
    const box = el('div', { class: 'empty' });
    box.appendChild(el('h1', { text: 'Tarefa criada' }));
    const name = el('p', { class: 'sub' });
    box.appendChild(name);
    box.appendChild(el('p', {
      text: 'Ela está na coluna A fazer e só começa quando você iniciar.',
    }));
    const start = el('button', { type: 'button', class: 'btn main big', text: 'Iniciar agora' });
    start.addEventListener('click', async () => {
      start.disabled = true;
      start.textContent = 'Iniciando...';
      try {
        await startRun(_taskId);
        navigate(`#/tarefas/${_taskId}`);
      } catch (err) {
        showToast(err.message);
        start.disabled = false;
        start.textContent = 'Iniciar agora';
      }
    });
    const row = el('div', { class: 'row' },
      start,
      el('a', { class: 'btn big', href: `#/tarefas/${_taskId}`, text: 'Ver a tarefa' }));
    box.appendChild(row);
    const another = el('a', { class: 'btn text', href: '#/tarefas/nova', text: 'Criar outra' });
    box.appendChild(another);
    page.appendChild(box);
    root.appendChild(page);
    start.focus();

    try {
      const detail = await fetchRunDetail(_taskId);
      if (_taskId !== params.id) return;
      name.textContent = detail.title || '';
      if (detail.repo_id) another.setAttribute('href', `#/tarefas/nova?repo=${detail.repo_id}`);
    } catch {
      // Sem o título a tela continua útil.
    }
  },
  unmount() {
    _taskId = null;
  },
};
