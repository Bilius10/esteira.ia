/**
 * Textos e dados dos tipos de conexão, compartilhados pela lista e pelo formulário.
 *
 * Os modos e os tipos vêm de ``GET /api/connections/kinds``: um provedor novo aparece sozinho,
 * e um modo só é mostrado se houver tipo registrado para ele. Nada aqui guarda chave: a lista
 * só mostra o final dela, vindo do servidor.
 */

/** Modos de conexão e a ordem em que aparecem. */
export const MODES = {
  api: { title: 'API', hint: 'paga por uso' },
  cli: { title: 'CLI', hint: 'sua assinatura' },
  local: { title: 'Ollama', hint: 'na sua máquina' },
};
export const MODE_ORDER = ['api', 'cli', 'local'];

// Notas fixas por modo: texto deste arquivo, por isso podem ir em innerHTML.
export const NOTES = {
  api: '<strong>O código do repositório será enviado a este provedor</strong>, e o uso é cobrado na sua conta dele.',
  cli: 'A esteira só abre o programa oficial, que você instalou e no qual já entrou. <strong>Ela não vê nem guarda o seu login.</strong> Valem os limites do seu plano e os termos do provedor.',
  local: 'Com o Ollama e o modelo na sua máquina, o código <strong>não é enviado a um provedor</strong>. Modelos pequenos podem não conseguir entregar tarefas grandes.',
};

export const EDIT_NOTE = 'Dá para salvar mesmo com falha no teste. As tarefas desta conexão só iniciam depois que ela funcionar.';
export const SAVED_BUT_FAILED = 'Conexão salva, mas o teste falhou. Corrija e salve de novo, ou saia para manter assim.';
export const TESTED_SAVED_CONFIG = 'O teste usou a configuração salva. Salve para testar a nova chave, o novo endereço ou o novo contexto.';
export const KEY_HINT_CREATE = 'Fica em um arquivo protegido neste computador, fora do banco e do repositório. Depois de salva, só os 4 últimos caracteres aparecem.';
export const KEY_HINT_EDIT = 'A chave salva nunca volta para a tela. Para trocar, cole a nova.';
export const OK_NOW = 'Funcionando · testada agora';
export const FAIL_DEFAULT = 'Falha ao testar a conexão.';

const NUMBER = new Intl.NumberFormat('pt-BR');

/** Campo do erro devolvido pela API -> campo do formulário. */
export const FIELD_INPUTS = {
  name: 'cName', api_key: 'cKey', base_url: 'cBaseUrl', kind: 'cKind', num_ctx: 'cNumCtx',
};

/** Dados de uma conexão cujo tipo não está mais em /kinds (só para a edição). */
export function fallbackMeta(conn) {
  return {
    kind: conn.kind,
    label: conn.kind_label || conn.kind,
    mode: '',
    uses_key: Boolean(conn.has_key),
    uses_base_url: Boolean(conn.base_url),
    install_command: '',
    login_command: '',
    cli_note: '',
    uses_context: Boolean(conn.num_ctx),
    default_base_url: '',
    default_num_ctx: null,
  };
}

/** Tempo relativo curto do último teste. */
export function relativeTime(at) {
  const secs = Math.max(0, Date.now() / 1000 - Number(at));
  if (secs < 60) return 'agora';
  const minutes = Math.floor(secs / 60);
  if (minutes < 60) return `há ${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `há ${hours} h`;
  const days = Math.floor(hours / 24);
  return days === 1 ? 'há 1 dia' : `há ${days} dias`;
}

/** 'Funcionando. 2 modelos instalados.' vira 'Funcionando · 2 modelos instalados'. */
export function compactMessage(text) {
  return String(text).split('. ').join(' · ').replace(/\.\s*$/, '');
}

/** Situação do último teste: ``{cls: 'ok' | 'err' | '', text}``. */
export function stateOf(conn, meta = null) {
  const test = conn.last_test || {};
  if (test.ok === true) {
    if (meta && meta.uses_context && test.message) {
      return { cls: 'ok', text: compactMessage(test.message) };
    }
    return { cls: 'ok', text: test.at ? `Funcionando · testada ${relativeTime(test.at)}` : 'Funcionando' };
  }
  if (test.ok === false) return { cls: 'err', text: test.message || 'O último teste falhou.' };
  return { cls: '', text: 'Ainda não testada' };
}

/** Linha com o tipo da conexão (ou o endereço e o contexto, no Ollama). */
export function metaText(conn, meta = null) {
  if (meta && meta.uses_context) {
    const base = conn.base_url || meta.default_base_url || '';
    const size = Number(conn.num_ctx);
    if (Number.isFinite(size) && size > 0) return `${base} · contexto de ${NUMBER.format(size)}`;
    return base;
  }
  const parts = [];
  if (meta && MODES[meta.mode]) parts.push(MODES[meta.mode].title);
  parts.push(conn.kind_label || conn.kind);
  if (conn.has_key && conn.key_suffix) parts.push(`chave termina em \u2022\u2022\u2022\u2022${conn.key_suffix}`);
  return parts.join(' · ');
}
