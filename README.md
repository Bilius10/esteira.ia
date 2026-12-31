# Esteira.IA Local

Ferramenta local que automatiza desenvolvimento com **agentes de IA**, em dois fluxos:

- **Da tarefa ao Pull Request.** A tarefa passa por 4 agentes isolados
  (**Analyst → Planner → Coder → Reviewer**), intercalados com passos determinísticos
  (clonar repo, criar branch, rodar testes, lint, abrir Pull Request, monitorar CI),
  e você acompanha tudo em um **Kanban board em tempo real**.
- **Da ideia ao backlog.** A **Descoberta** começa de uma ideia ainda vaga: o agente de
  **Produto** pergunta até o PRD fechar, o de **Arquitetura** lê o repositório e escreve o
  ADR, e o de **Quebra** divide o resultado em tarefas que entram no backlog — de onde
  seguem pelo fluxo de cima.

Os agentes funcionam com **o provedor de LLM que você cadastrar na tela de Conexões**: um
programa CLI com a assinatura que você já tem (Claude ou Codex), uma API paga por uso
(Anthropic, OpenAI ou Gemini) ou um modelo local (Ollama). Nenhum deles é obrigatório.

Suporta **várias runs ao mesmo tempo**, com fila, histórico em SQLite e retomada
depois de reiniciar o servidor. A UI funciona no computador e no celular.

---

## Visão geral do harness

- Cada agente roda em **sessão isolada**, com sua própria base cognitiva
  (`agents/<agente>/CLAUDE.md`; o nome do arquivo é o mesmo para todos os provedores) e
  recebe apenas o contexto da etapa anterior.
- Os agentes **leem** o repositório clonado, mas não gravam nem executam nada: quem grava
  os arquivos, roda os testes e fala com o GitHub é a esteira. Como a leitura acontece
  depende do modo da conexão:
  - **CLI**: o próprio programa lê, com as ferramentas dele (o Claude com Read, Grep e Glob;
    o Codex com comandos de leitura num sandbox somente leitura e sem rede).
  - **API e local**: o **loop do harness** (`app/pipeline/llm/loop.py`) conversa com o
    modelo e executa por ele as ferramentas Read, Grep e Glob
    (`app/pipeline/llm/tools.py`), só de leitura e presas ao repositório clonado.
  - **Sem ferramenta nenhuma**: um pedido com `AgentRequest.no_tools` roda a chamada inteira
    sem ferramenta de leitura e sem o trecho de acesso ao repositório no system prompt, e
    dispensa workspace. É o caminho do **agente de Produto** da descoberta, que só faz
    perguntas e não lê o repositório — e também o do **agente de Arquitetura**, mas só
    quando a descoberta **não tem repositório vinculado**; todos os provedores (CLI, API e
    local) respeitam a flag — nos CLIs, o isolamento é a pasta vazia mais a lista de
    ferramentas vazia.
  - Com repositório vinculado, o **agente de Arquitetura** da descoberta roda **com** as
    ferramentas de leitura Read, Grep e Glob, presas ao **clone só leitura** da descoberta
    em `data/workspaces/<discovery_id>` (`no_tools` falso e `workspace` apontado para o
    clone).
- O **handoff** entre agentes usa arquivos `.md` de contexto (artefato canônico,
  legível e exibido na UI): o orquestrador lê o `.md` e injeta seu conteúdo no
  prompt do próximo agente, citando o arquivo de origem para rastreabilidade.
- A esteira é **agnóstica de linguagem**: a toolchain (build/test/lint/format) é
  **detectada no repositório** e decidida pelo Coder, não fixada em código.
- Toda mensagem de erro de provedor diz o que fazer: logar, colar a chave de novo,
  adicionar saldo, esperar o limite, `ollama serve`, `ollama pull`, trocar de modelo ou
  aumentar o contexto. A chave nunca aparece na mensagem.

---

## Requisitos

Tudo roda de verdade, sem modo simulado. São necessários:

| Recurso | Para quê |
|---|---|
| **Python 3.10+** com `pip` e `venv` | rodar o servidor |
| **git** com nome e e-mail configurados | clonar, comitar e enviar a branch |
| **gh** (GitHub CLI) autenticado (`gh auth login`) | cadastro de repositórios, push, PR, CI e reviews |
| **Docker** | build, testes e lint do projeto |
| **Um provedor de LLM**, de qualquer modo | os quatro agentes (veja [Modos e provedores](#modos-e-provedores)) |

O repositório da tarefa precisa ter um **`Dockerfile`**. Se ele tiver um stage chamado
`build` (`FROM ... AS build`), é nele que os testes rodam: a imagem final costuma
descartar o compilador e as ferramentas de teste.

---

## Modos e provedores

- **cli**: o programa oficial do provedor, instalado e logado no servidor, com a assinatura
  que você já tem. A esteira não guarda credencial nenhuma.
- **api**: chave de API paga por uso, cadastrada na conexão e guardada no keystore.
- **local**: modelo rodando na sua máquina pelo Ollama, sem chave e sem custo de API.

Capacidades de cada tipo, tiradas de `registry.CONNECTION_KINDS` e de cada módulo em
`app/pipeline/llm/`:

| Tipo (`kind`) | Rótulo | Modo | Chave | Endereço | Contexto | Quem repete falhas | Correção de formato | Imagens/PDF | Esforço | Lista de modelos |
|---|---|---|---|---|---|---|---|---|---|---|
| `claude_cli` | Claude (CLI) | `cli` | não | não | não | esteira | esteira | o próprio CLI lê os arquivos | `--effort` (low a max) | fixa: default, opus, sonnet, haiku |
| `codex_cli` | Codex (CLI) | `cli` | não | não | não | esteira | esteira | imagens anexadas à tarefa por `--image`; sem PDF | `model_reasoning_effort` | só `default` |
| `anthropic_api` | Anthropic (API) | `api` | sim | não | não | loop | loop | imagem e PDF lidos pelo Read, se o modelo aceitar (`image_input`/`pdf_input`) | os níveis que o modelo informa (cai para o mais próximo abaixo) | `GET /v1/models`, com contexto e saída máxima |
| `openai_api` | OpenAI (API) | `api` | sim | não | não | loop | loop | `input_image` e `input_file` (PDF) | `reasoning.effort`, com ajuste automático quando o modelo recusa | `GET /v1/models`: só a primeira página, só modelos de texto, sem limites |
| `gemini_api` | Gemini (API) | `api` | sim | não | não | loop | loop | `inlineData` de imagem e PDF (PDF ainda não confirmado) | `thinkingLevel` (max vira xhigh) | todas as páginas, sem modelos de voz, imagem e embedding, com limites |
| `ollama` | Ollama | `local` | não | sim (padrão `http://localhost:11434`) | sim (padrão `32768`) | loop | loop | só imagem, só em modelo com `vision`; sem PDF | `think` até high, se o modelo aceitar | `/api/tags` + `/api/show` (tamanho, contexto e ferramentas) |

- **Quem repete falhas** (`handles_retries`): *esteira* = `False`, a esteira repete a
  chamada inteira do agente; *loop* = `True`, o loop repete só a chamada ao modelo que
  falhou, com o mesmo histórico.
- **Correção de formato** (`handles_format_correction`): *esteira* = `False`, a resposta
  fora do formato vira uma chamada nova; *loop* = `True`, a correção é pedida na mesma
  conversa.
- O endereço e o contexto do Ollama são campos da conexão, não variáveis de ambiente.
- A tela monta o formulário de cada tipo sozinha, por `GET /api/connections/kinds`.

---

## Primeiros passos

Na primeira abertura sem nenhuma conexão (`GET /api/health` devolve
`has_connection: false`), a tela pede para cadastrar uma. Depois, escolha a conexão e o
modelo em cada repositório ou tarefa.

### Modo CLI

1. No terminal do servidor, instale e faça o login do programa:
   - Claude: `npm install -g @anthropic-ai/claude-code` e `claude auth login`;
   - Codex: `npm install -g @openai/codex` e `codex login`.
2. Na tela **Conexões**, cadastre uma conexão do tipo *Claude (CLI)* ou *Codex (CLI)*.
3. Clique em **Testar**: o teste confere o programa e o login, sem gastar tokens.

### Modo API

1. Crie uma chave de API no painel do provedor (Anthropic, OpenAI ou Gemini).
2. Na tela **Conexões**, cadastre a conexão do tipo correspondente e cole a chave.
3. Clique em **Testar** (consulta a lista de modelos, sem gastar tokens) e escolha o
   modelo na lista. O campo de modelo também aceita um nome digitado.

### Modo local (Ollama)

1. Instale o Ollama, inicie com `ollama serve` (ou pelo aplicativo) e baixe um modelo que
   aceite ferramentas: `ollama pull <modelo>`.
2. Na tela **Conexões**, cadastre uma conexão *Ollama* com o endereço (padrão
   `http://localhost:11434`) e o tamanho do contexto (padrão 32768).
3. Clique em **Testar**: a resposta diz quantos modelos estão instalados.

---

## Instalação

```bash
# 1. Clone o repositório
git clone <URL_DESTE_REPOSITORIO> esteira
cd esteira

# 2. Crie e ative um ambiente virtual
python3 -m venv .venv
source .venv/bin/activate

# 3. Instale as dependências
pip install -r requirements.txt

# 4. (Opcional) Crie seu arquivo de configuração
cp .env.example .env
```

<details>
<summary>Python sem <code>pip</code> embutido (ex.: alguns builds do 3.13/3.14)</summary>

Se o `venv` for criado sem `pip`, instale-o manualmente:

```bash
python3 -m venv .venv --without-pip
source .venv/bin/activate
curl -sSL https://bootstrap.pypa.io/get-pip.py | python
pip install -r requirements.txt
```
</details>

<details>
<summary>Windows</summary>

Rode a esteira dentro do **WSL** e siga os passos acima. Ela não roda direto no Windows:
o controle dos comandos (parar uma tarefa, corrigir a posse dos arquivos do Docker) usa
recursos do Linux e do macOS.
</details>

---

## Como rodar

```bash
# Com o venv ativado:
uvicorn app.main:app --port 8000
```

Abra **<http://localhost:8000>** e siga três passos:

1. **Conexões**: cadastre e teste pelo menos uma conexão de LLM (veja
   [Primeiros passos](#primeiros-passos)).
2. **+ Cadastrar repositório**: informe a URL do repositório no GitHub, clique em
   **Verificar no GitHub** e ajuste os **padrões das tarefas** (branch base, conexão,
   modelo, effort, tentativas, checkpoint, lint e base cognitiva). A esteira usa o `gh`
   autenticado para conferir se o repositório existe e se a sua conta tem permissão de
   escrita nele (ela precisa enviar branches e abrir PRs). O botão **Repositórios**
   lista os cadastrados para editar os padrões ou remover.
3. **+ Nova Tarefa**: escolha o repositório no primeiro campo. Branch, conexão, modelo,
   effort, tentativas, checkpoint, lint e base cognitiva já vêm preenchidos com os padrões
   dele e continuam editáveis. Preencha título e descrição.

A tarefa entra no **Backlog** e só começa quando você clica em **Iniciar**.

A esteira não tem login: não a exponha fora da sua máquina.

### Da issue ao merge

Uma tarefa também pode nascer de uma issue do GitHub e terminar com a issue fechada:

1. **Cadastre o repositório** (passo 2 acima).
2. **Traga as issues**: marque as issues abertas no próprio cadastro ou, depois, use
   **Buscar issues agora**. Cada issue vira uma tarefa no backlog, sem iniciar.
3. **Completar dados**: revise o título e a descrição da tarefa trazida da issue.
4. **Iniciar**: a tarefa passa pelas mesmas etapas de qualquer outra.
5. **PR ligado à issue**: o corpo do PR ganha `Closes #N` quando a branch base é a
   branch padrão do repositório no GitHub, ou `Refs #N` quando a base é outra (ou quando
   a branch padrão não pôde ser consultada). Se o corpo já citar a issue (`Fixes #N`,
   `Closes #N`, `Refs #N`...), nada é acrescentado.
6. **Merge**: quando o PR é mesclado, por você no GitHub ou pelo `ESTEIRA_AUTO_MERGE`, a
   esteira fecha a issue com um comentário citando o PR, e o card mostra
   *Concluída, issue fechada*. O detalhe da tarefa indica a issue fechada ou o aviso de
   falha.

### O que acontece quando...

| Situação | O que a esteira faz |
|---|---|
| Há mais tarefas do que vagas | A tarefa fica **na fila**. Quem espera você (aprovação do plano ou review do PR) não ocupa vaga. |
| Uma etapa falha | A tarefa para nela, com uma mensagem que diz o que fazer. **Tentar de novo** continua dali. |
| O Reviewer esgota as tentativas | **Tentar de novo** devolve os problemas ao Coder, com uma nova série de tentativas. |
| O Reviewer não responde | A etapa para com erro. Nada é enviado sem revisão. |
| Os testes falham ou o build quebra | A revisão do modelo é pulada: os erros dos testes viram os problemas a corrigir e voltam ao Coder, com a saída dos testes. |
| O servidor é reiniciado | O que estava em andamento para com erro, e **Tentar de novo** continua. Nada recomeça sozinho. |
| Alguém comita na branch do PR | Os commits entram na entrega. Em conflito, a esteira para sem sobrescrever ninguém. |
| O CI falha | Comente no PR o que ajustar e clique em **Tentar de novo**. |
| O PR é fechado sem merge | A tarefa para com erro e mantém o repositório clonado. A issue de origem não é fechada. |
| Você exclui a tarefa | Somem o histórico e os arquivos locais. A branch e o PR no GitHub ficam. |
| Você edita os padrões de um repositório | As tarefas já criadas não mudam: cada uma guarda uma cópia dos valores. |
| Você remove um repositório com tarefas | A esteira recusa e pede para excluir as tarefas antes. Nada é apagado no GitHub. |
| O servidor sobe com tarefas antigas | Cada uma é vinculada ao repositório da sua URL, cadastrado sem consultar o GitHub. Uma URL inválida fica sem vínculo. |
| Uma issue nova é aberta num repositório cadastrado | O botão **Buscar issues agora** (ou a busca automática, com **Continuar trazendo issues novas** ligado) a coloca no backlog, sem iniciar. |
| O PR de uma tarefa vinda de issue é mesclado | A esteira fecha a issue de origem pelo `gh`, com um comentário citando o PR. O card mostra *Concluída, issue fechada*. |
| O PR é só aprovado, sem merge | A tarefa conclui e a issue fica aberta. Com `ESTEIRA_AUTO_MERGE=1`, a esteira mescla o PR e então fecha a issue. |
| A issue já estava fechada | Nada é comentado. A tarefa conclui e o card mostra *Concluída, issue fechada*. |
| O gh falha ao fechar a issue | A tarefa conclui mesmo assim, com aviso no log da etapa e no detalhe da tarefa. |
| Tarefa criada à mão | Nada muda: o PR não cita issue e nada é fechado. |
| O provedor informa limite de uso ou falha passageira | A esteira tenta de novo sozinha (veja `ESTEIRA_MAX_RETRIES`). Sem saldo, sem login ou chave recusada param na hora, com o que fazer. |
| O limite da assinatura é atingido no modo CLI | É tratado como limite temporário, não como erro. Quando o programa diz a que horas o limite volta ("resets 4:40am"), a esteira espera até lá, com um minuto de folga e um teto de 6 h; sem horário legível, vale `ESTEIRA_RETRY_WAIT_S`. |
| Você inicia uma tarefa com Claude (CLI) sem o programa instalado | O início é recusado com a instrução de instalar (`npm install -g @anthropic-ai/claude-code`) e logar (`claude auth login`). A tarefa continua no backlog. |

---

## Chaves

- As chaves das conexões de API ficam **só no keystore**: a pasta `ESTEIRA_KEYS_DIR`
  (padrão `~/.config/esteira/chaves`), com permissão 0700, e um arquivo por conexão, com
  permissão 0600 e o nome igual ao id da conexão. A pasta só é criada quando a primeira
  chave é gravada.
- A chave nunca vai para o banco, log, resposta da API, artefato, prompt ou commit. A tela
  mostra só os 4 últimos caracteres.
- Editar a conexão sem informar chave mantém a atual. Uma chave com espaço, quebra de
  linha, acento ou caractere de controle é recusada antes de gravar.
- **Remover a conexão apaga o arquivo da chave** antes da linha do banco. Se o arquivo não
  puder ser apagado, a remoção falha e a conexão fica.
- Nunca aponte `ESTEIRA_KEYS_DIR` para dentro do repositório.
- Os programas CLI não usam o keystore: cada um usa o próprio login (`claude auth login`,
  `codex login`).

## O que vai para cada provedor

- **Instruções**: a base cognitiva do agente (`agents/<agente>/CLAUDE.md` ou o prompt
  enviado com a tarefa) mais o trecho que explica como ler o repositório.
- **Conteúdo da etapa**: o contexto da tarefa e das etapas anteriores, os anexos de texto
  (até `ESTEIRA_ATTACHMENTS_PROMPT_CHARS` caracteres), a árvore do repositório e os
  arquivos-chave.
- **Nos modos API e local**: também o conteúdo dos arquivos que o agente pede para ler
  (Read, Grep e Glob), inclusive imagens e PDFs quando o modelo aceita.
- A chave vai só no cabeçalho da API do próprio provedor (`x-api-key`, `Authorization` ou
  `x-goog-api-key`), nunca na URL.
- Os programas CLI recebem o ambiente do servidor, inclusive `ANTHROPIC_API_KEY` se ela
  estiver no `.env`.
- O Ollama roda na sua máquina (ou no endereço que você cadastrar): nada sai dela.

## Limites conhecidos

- **Modelos pequenos** (comuns no Ollama) podem não seguir o formato JSON pedido nem usar
  bem as ferramentas. A esteira pede a correção até 2 vezes e depois para, pedindo outro
  modelo. Eles também podem não dar conta de **respostas longas**. O Coder devolve o
  conteúdo completo só de arquivo novo ou reescrito por inteiro (`files`); nos arquivos
  existentes, manda só os trechos alterados (`edits`: caminho, trecho exato e
  substituição), que a esteira confere e aplica antes de gravar. Uma resposta cortada pelo
  limite de saída do modelo é emendada em até 3 continuações (`MAX_CONTINUATIONS`, em
  `app/pipeline/llm/loop.py`). Passado esse número, a etapa para pedindo outro modelo ou a
  tarefa dividida em partes menores.
- **Ollama**: gera uma resposta por vez por endereço (as outras esperam na fila). Um
  contexto maior usa mais memória (RAM ou VRAM): o modelo pode ficar lento ou nem carregar.
  O contexto efetivo é o menor entre o da conexão e o do modelo; um prompt que não cabe
  para antes da chamada, pedindo para aumentar o contexto da conexão. Um modelo sem a
  capacidade `tools` roda sem ler o repositório, com aviso.
- **Teto de tokens em CLI**: o programa CLI faz a sessão inteira do agente numa chamada só,
  então o teto de tokens da tarefa é conferido antes de cada agente, não no meio dele. Um
  agente pode passar do teto antes de a tarefa pausar. Nos modos API e local, o teto é
  conferido antes de cada chamada ao modelo.
- **OpenAI**: a API não informa a janela de contexto (não há corte por contexto) e a lista
  mostra só a primeira página (o campo de modelo continua livre).
- **Codex**: o sandbox impede gravar e acessar a rede, mas lê tudo o que o usuário do
  sistema lê.
- **Gemini**: o PDF por `inlineData` não foi confirmado.
- A estimativa de contexto do loop é conservadora (3 caracteres por token).
- Windows só pelo WSL. A esteira não tem login.

## Assinaturas e termos

- O modo **CLI** usa a assinatura que você já tem, pelo programa oficial do provedor. A
  esteira não guarda credencial: o login é do próprio programa.
- O modo **API** é cobrado por uso, na sua conta do provedor.
- O modo **local** não tem custo de API.
- Cabe a você seguir os termos de uso de cada provedor.

## Conexão padrão das tarefas antigas

`registry.DEFAULT_CONNECTION = "claude_cli"` vale só para tarefas antigas, criadas antes
de existir conexão (sem `connection_kind`). A conexão *Claude (CLI)* só é criada
automaticamente numa **instalação antiga** (com tarefas ou repositórios e sem nenhuma
conexão), uma única vez. Numa instalação nova nada é criado, e a esteira sobe e conclui
tarefas sem o programa `claude` instalado.

## Como acrescentar um provedor

1. Crie `app/pipeline/llm/<nome>.py` com uma subclasse de `Provider` (`base.py`): `kind`,
   `run`, `test_connection` (sem gastar tokens), `list_models` e os atributos
   `handles_retries` e `handles_format_correction`.
2. Nos provedores de API, implemente um `ModelClient` e rode-o com `LoopProvider`
   (`loop.py`), sobre `HttpTransport` (`transport.py`) com a chave em `secrets`, para que
   ela seja limpa de toda mensagem de erro.
3. Traduza as falhas para as classes de `errors.py` (`AuthError`, `NoCreditError`,
   `RateLimitError`, `TransientError`, `PermanentError`...) e termine cada mensagem com a
   dica de ação (`add_hint(default_hint(erro))` ou uma dica própria).
4. Acrescente o tipo em `CONNECTION_KINDS` e o provedor em `_PROVIDERS`
   (`registry.py`). A tela monta o formulário sozinha por `GET /api/connections/kinds`.
5. Escreva os testes com dublê: um servidor HTTP local (como `FakeOllama` em
   `tests/test_ollama.py`) ou um processo simulado.

## O que foi testado

- **Com o provedor real, de ponta a ponta**: Claude por CLI e Ollama.
- **Só com servidor ou processo simulado**: Anthropic, OpenAI e Gemini por API, e Codex por
  CLI. Se encontrar um problema com eles, abra uma issue com a mensagem de erro (sem a
  chave).
- `registry.TESTED_MODELS` está vazio: todo modelo aparece com o aviso de não testado, e
  nada é bloqueado.

---

## Configuração

Todas as variáveis são **opcionais** (veja [`.env.example`](.env.example)). O provedor de
LLM é escolhido na tela de Conexões, não aqui.

| Variável | Padrão | Descrição |
|---|---|---|
| `GITHUB_TOKEN` | — | Repassado ao `gh`; sem ele, vale o `gh auth login`. |
| `ESTEIRA_CI_POLL` | `10` | Intervalo (s) entre consultas ao PR (CI, reviews e comentários). |
| `ESTEIRA_ISSUE_SYNC_INTERVAL` | `300` | Intervalo (s) entre as buscas automáticas de issues novas, só nos repositórios com 'Continuar trazendo issues novas' ligado (mínimo 30). |
| `ESTEIRA_AUTO_MERGE` | `0` | `1` = mescla o PR depois da aprovação. |
| `ESTEIRA_MAX_CONCURRENT_RUNS` | `3` | Runs executando ao mesmo tempo (`0` = sem limite). |
| `ESTEIRA_RUN_RETENTION_DAYS` | `30` | Dias para manter tarefas encerradas, com arquivos e imagem Docker (`0` = para sempre). A limpeza roda ao subir o servidor e uma vez por dia. |
| `ESTEIRA_DB_PATH` | `data/esteira.db` | Caminho do banco SQLite. |
| `ESTEIRA_KEYS_DIR` | `~/.config/esteira/chaves` | Pasta das chaves das conexões de API (veja [Chaves](#chaves)). |
| `ESTEIRA_AGENT_IDLE_WARN_S` | `180` | Segundos sem atividade do agente até a etapa mostrar 'sem atividade'. Só avisa e não interrompe (`0` = sem aviso). |

**Só para a conexão Claude (CLI):** `ANTHROPIC_API_KEY`, se definida no `.env`, é
repassada ao programa `claude` (os programas CLI recebem o ambiente do servidor); sem ela,
vale o `claude auth login`. As chaves das conexões de API não ficam no `.env`.

**Retry:**

| Variável | Padrão | Descrição |
|---|---|---|
| `ESTEIRA_MAX_RETRIES` | `3` | Máximo de tentativas em erros transientes (LLM e git). |
| `ESTEIRA_RETRY_WAIT_S` | `60` | Espera (s) entre tentativas quando o provedor de LLM informa limite de uso sem dizer quanto esperar. |
| `ESTEIRA_RETRY_GIT_WAIT_S` | `10` | Espera (s) entre tentativas por erro de rede (git/gh). |

**Anexos de contexto:**

| Variável | Padrão | Descrição |
|---|---|---|
| `ESTEIRA_ATTACHMENTS_MAX_FILES` | `10` | Máximo de arquivos por tarefa. |
| `ESTEIRA_ATTACHMENTS_MAX_FILE_MB` | `10` | Tamanho máximo de cada arquivo (MB). |
| `ESTEIRA_ATTACHMENTS_MAX_TOTAL_MB` | `25` | Soma dos anexos da tarefa (MB). |
| `ESTEIRA_ATTACHMENTS_PROMPT_CHARS` | `20000` | Caracteres dos anexos de texto colocados no prompt dos agentes. |

**Acompanhamento dos agentes:** nas etapas do **Analyst**, do **Planner**, do **Coder** e
do **Reviewer**, o card mostra ao vivo o tempo em execução, o tempo desde a última
atividade e o estado (`lendo o projeto`, `gerando a resposta` — no Coder, `gerando o
código` — ou `sem atividade`). Os logs de cada agente seguem a mesma ordem: início,
atividade (leituras agrupadas, buscas e mensagens curtas do agente; a linha `Gerado:` com
os arquivos já gerados aparece só no Coder), conclusões da etapa e um resumo final. O
resumo traz duração, leituras, buscas, os tokens (o total e, dentro dele, entrada, gravação
no cache, leitura do cache e saída) e o resultado principal: complexidade e
arquivos afetados no Analyst, número de passos no Planner, arquivos entregues no Coder e
requisitos atendidos/pendentes no Reviewer. Linhas longas aparecem resumidas em uma linha
e expandem com **mostrar tudo** (também pelo teclado e no celular). Os mesmos quatro valores
ficam, por execução de agente, no artefato `token_usage.json` da tarefa (etapa, agente,
execução e tentativa), para comparar o consumo entre tarefas; o total da tarefa e o teto de
tokens continuam contando como antes. Falha, interrupção,
**Tentar de novo** e as rodadas do Reviewer mantêm os logs das execuções anteriores,
separados por uma linha `Nova execução do <agente>`. O aviso de inatividade
(`ESTEIRA_AGENT_IDLE_WARN_S`) só informa: a execução continua.

---

## A esteira (8 raias · 14 etapas)

| Raia | Etapas | Tipo |
|---|---|---|
| **Backlog** | Receber tarefa | 🖥️ UI |
| **Ambiente** | Clonar repo e criar branch · preparar Docker | ⚙️ Processo |
| **Análise & Planej.** | Analyst (análise e skill) · Planner | 🤖 Agente |
| **Aprovação** | _Checkpoint_ do plano | 🖥️ UI |
| **Desenvolvimento** | Coder | 🤖 Agente |
| **Validação** | Testes · Reviewer · lint | ⚙️ Processo / 🤖 Agente |
| **Entrega** | Commit, push e PR · CI e review do PR | ⚙️ Processo / 🖥️ UI |
| **Concluída** | Encerramento (merge opcional e fechamento da issue de origem) | ⚙️ Processo |

O **checkpoint** pausa a esteira para você aprovar ou ajustar o plano antes de
qualquer código ser escrito. Em caso de gaps ou testes vermelhos, o Reviewer
relança o Coder (até o limite de tentativas) com um
`delta_task.json` apontando apenas o que corrigir. No CLI do Claude, essa correção continua a
conversa anterior do Coder e leva só os problemas e a saída dos testes, em vez de repetir o
prompt inteiro; ela começa uma sessão nova, com um aviso no log e sem gastar tentativa,
quando não há sessão guardada, quando ela não existe mais, quando passou de 55 minutos ou
quando o contexto encheu. Ajuste pedido no PR, replanejamento, escalonamento e novo clone
sempre começam sessão nova. Com os testes em `fail` ou
`build_error`, a revisão do modelo é pulada: a entrega nunca seria aprovada, então os
erros dos testes viram os gaps e o Coder recebe também a saída dos testes. Quando a
revisão acontece, o Reviewer recebe o diff da entrega inteira contra a base (tentativas
anteriores, rodadas de PR e o que ainda não foi commitado), com a lista dos arquivos que
não couberam, e abre o arquivo completo só quando o diff não basta.

Quando você pede um **ajuste no PR** (review ou comentário), a esteira volta ao
**Analyst**. Valem reviews, comentários e comentários em linhas do código, feitos por
quem participa do repositório ou abriu o PR; robôs são ignorados. Ele recebe o pedido junto com a análise, o plano e o código já
entregues, e atualiza a entrega em vez de recomeçar. O Reviewer também recebe o
pedido, que prevalece sobre a descrição original da tarefa.

---

## Arquitetura

```
app/
  main.py              API FastAPI + streaming SSE + serve a UI
  config.py            configurações/variáveis de ambiente + caminhos
  models.py            contratos (entrada da tarefa + repositórios + conexões + estado da execução)
  events.py            eventos ao vivo (de cada run e do quadro)
  database.py          persistência SQLite (repositórios, conexões, runs, steps, logs e as
                       descobertas: discoveries, discovery_rounds, discovery_docs, discovery_tasks);
                       as colunas novas entram por `_ensure_column`, de forma aditiva e
                       idempotente — como `discovery_docs.manual_at` e `discoveries.join_tasks`
                       (a chave 'juntar numa tarefa só') —, então bancos antigos continuam
                       abrindo sem recriar tabela
  pipeline/
    engine.py          estado da run, vagas de execução e laço das etapas
    lifecycle.py       iniciar, tentar de novo, restaurar, excluir e retenção
    pr_feedback.py     pedidos feitos no PR e rodadas de ajuste
    context.py         geração dos .md de handoff entre agentes
    retry.py           retry para erros transientes (LLM e git)
    steps/             um módulo por etapa (stepNN_*.py)
    agents/base.py     base cognitiva, leitura do JSON da resposta e fachada do registro de provedores
    agents/prompting.py  chamada do agente pelo provedor da conexão, acompanhamento ao vivo e logs
    llm/               harness multi-provedor
      registry.py      tipos de conexão (CONNECTION_KINDS), provedores e TESTED_MODELS
      base.py          contratos neutros (Provider, ModelClient, mensagens e eventos)
      errors.py        erros tipados e dicas de ação (HINT_*, add_hint, default_hint)
      transport.py     HTTP assíncrono comum (SSE, NDJSON, limpeza da chave)
      loop.py          loop do harness (ferramentas, contexto, formato e retry por chamada)
      tools.py         ferramentas de leitura Read, Grep e Glob
      activity.py      acompanhamento da resposta (lendo / gerando)
      cli_process.py   processo dos programas CLI
      claude_cli.py, codex_cli.py, anthropic_api.py, openai_api.py, gemini_api.py, ollama.py
  processes/           git, GitHub, Docker, toolchain e arquivos em disco
    runner.py          roda comandos sem travar o servidor e os encerra ao parar
    repos.py           cadastro de repositórios: normalização, verificação no GitHub e migração
    issue_sync.py      busca de issues novas (botão e busca automática periódica)
    connections.py     conexões de LLM: cadastro, teste, modelos, remoção e migração inicial
    keystore.py        chaves das conexões (ESTEIRA_KEYS_DIR, 0700/0600)
    discoveries.py     descobertas: máquina de estados, rodadas, PRD/ADR, conflito com o
                       PRD, clone só leitura da fase 2 e retomada
    prd_rubric.py      rubrica dos 24 itens do PRD e o cálculo determinístico (cobertura,
                       pilares, corte, validação das perguntas e markdown do documento)
    product_agent.py   prompt da rodada (ideia + PRD atual + Q&A estruturado + rubrica) e a
                       chamada única ao agente de Produto, sem ferramentas
    adr_rubric.py      regras determinísticas do ADR (MADR): as 7 seções obrigatórias, as
                       opções com prós e contras, os conflitos com o PRD, o `is_ready` e o
                       markdown do documento — puro, sem I/O e sem LLM
    architect_agent.py prompt da rodada (PRD aprovado + escopo/fora de escopo + Q&A
                       estruturado do ADR + árvore e arquivos-chave do clone), validação
                       dos trechos lidos e a chamada única ao agente de Arquitetura, com
                       as ferramentas de leitura presas ao clone
    breakdown_rubric.py regras determinísticas da quebra (fase 3): renumeração 1..N,
                       validação do `depende_de` (só tarefa anterior, sem ciclo), tamanho,
                       contagem de critérios, a descrição final da tarefa, o título 'N de M',
                       o aviso de paralelismo e a junção numa tarefa só — puro, sem I/O e
                       sem LLM
    breakdown_agent.py prompt da quebra (ideia + PRD aprovado + ADR aprovado + escopo/fora
                       de escopo) e a chamada única ao agente de Quebra, sem workspace e
                       sem ferramenta nenhuma, com os tokens contados mesmo na falha
agents/<agente>/CLAUDE.md   bases cognitivas isoladas (mesmo nome para todos os provedores)
agents/product/CLAUDE.md    base do 5º agente (Produto, da descoberta): roda sem nenhuma
                            ferramenta de leitura e só faz perguntas de produto
agents/architect/CLAUDE.md  base do 6º agente (Arquiteto, da descoberta): lê o clone só
                            leitura com Read/Grep/Glob, só faz perguntas técnicas e
                            registra a decisão num ADR no formato MADR
agents/breakdown/CLAUDE.md  base do 7º agente (Quebra, da descoberta): roda **sem
                            ferramenta nenhuma** e sem workspace (o clone da fase 2 já foi
                            apagado) e devolve as tarefas do backlog na ordem de execução
data/workspaces/<run_id>        clone de trabalho da run (branch nova, commit e push)
data/workspaces/<discovery_id>  clone **raso e só leitura** da descoberta, criado quando a
                                fase 2 começa, reaproveitado entre as rodadas do Arquiteto
                                e apagado no fim da fase 2 e no DELETE
web/
  index.html           topo fixo + a tela da rota atual
  styles.css           tema, tipografia, botões, campos e as janelas
  topbar.css           topo fixo (navegação, sino e Nova tarefa)
  board.css            quadro de 5 colunas, cards e primeiro uso
  notifications.css    tela de Notificações
  task.css             detalhe da tarefa e 'Tarefa criada'
  form.css             formulários de tarefa, repositório e conexão
  repos-connections.css  listas de Repositórios e de Conexões
  discovery.css        telas de descoberta (lista, formulário, fase 1, fase 2 e fase 3)
  js/app.js            bootstrap: topo, rotas e fluxo ao vivo
  js/router.js         roteador por hash (uma URL por tela)
  js/api.js            funções fetch para a API REST
  js/sse.js            conexões SSE (quadro compartilhado + por tarefa)
  js/attention.js      quem espera por você (sino e Notificações)
  js/phases.js         as 5 colunas, as 3 fases e os textos de situação
  js/topbar.js         topo fixo
  js/card.js           card do quadro e linha das Concluídas
  js/first-use.js      primeiro uso em 3 passos
  js/screen-board.js   tela Quadro
  js/screen-notifications.js  tela Notificações
  js/screen-task.js    detalhe da tarefa
  js/task-steps.js     aba Etapas (3 fases, 14 etapas)
  js/task-changes.js   aba Alterações
  js/task-logs.js      aba Logs e a formatação das linhas
  js/task-about.js     bloco 'Sobre a tarefa'
  js/screen-task-form.js      criar e editar tarefa
  js/task-config.js    seção 'Configuração' do formulário de tarefa
  js/screen-task-created.js   tela 'Tarefa criada'
  js/screen-repos.js          lista de repositórios
  js/screen-repo-form.js      cadastro e edição de repositório
  js/screen-connections.js    lista de conexões
  js/screen-connection-form.js  cadastro e edição de conexão
  js/screen-discoveries.js      lista de descobertas
  js/screen-discovery-form.js   nova descoberta
  js/screen-discovery-prd.js    fase 1 da descoberta (PRD)
  js/screen-discovery-adr.js    fase 2 da descoberta (entrevista do ADR)
  js/screen-discovery-docs.js   fase 2: revisão do PRD e do ADR lado a lado
  js/screen-discovery-quebra.js fase 3: a quebra em tarefas (marcar, reordenar e cadastrar)
  js/connection-meta.js       textos e dados dos tipos de conexão
  js/plan-modal.js     janela de aprovação do plano
  js/budget-modal.js   janela do teto de tokens
  js/confirm-modal.js  confirmação antes de uma ação sem volta
  js/overlay.js        Voltar e Esc fecham só a janela de cima
  js/model-combo.js    campo de modelo com a lista da conexão
  js/utils.js          helpers (tempo, tokens, campos, atualização por chave)
tests/                 suíte offline (pytest)
```

### Telas da interface

Cada tela tem a sua URL (`#/`), então recarregar mantém a tela e o Voltar do
navegador volta uma tela; as janelas (plano, teto de tokens e confirmação) ficam
no histórico e o Voltar fecha só a janela.

| Rota | Tela |
| --- | --- |
| `#/` | Quadro: A fazer, Planejando, Construindo, Entregando e Concluídas |
| `#/notificacoes` | Tudo que espera por você, da espera mais antiga para a mais nova |
| `#/tarefas/nova`, `#/tarefas/<id>/editar` | Formulário da tarefa |
| `#/tarefas/<id>` | Detalhe: situação, etapas, alterações, logs e 'Sobre a tarefa' |
| `#/tarefas/<id>/criada` | Confirmação da criação |
| `#/repositorios`, `#/repositorios/novo`, `#/repositorios/<id>/editar` | Repositórios |
| `#/conexoes`, `#/conexoes/nova`, `#/conexoes/<id>/editar` | Conexões |
| `#/descobertas` | Descobertas: a lista, com a situação de cada uma |
| `#/descobertas/nova` | Formulário da descoberta |
| `#/descobertas/<id>` | Fase 1 (PRD): cobertura, pilares e as perguntas da rodada |
| `#/descobertas/<id>/adr` | Fase 2 (ADR): as perguntas técnicas do Arquiteto, as seções, as opções, os conflitos com o PRD e os trechos lidos |
| `#/descobertas/<id>/documentos` | Fase 2: o PRD e o ADR lado a lado, com edição na própria tela, 'Baixar .md' e 'Aprovar e quebrar' |
| `#/descobertas/<id>/quebra` | Fase 3: a lista de tarefas na ordem de execução, com marcação, reordenação (arrastando ou pelos botões Subir/Descer), 'Juntar numa tarefa só' e 'Cadastrar no backlog' |

Uma tarefa espera pelo usuário em quatro casos (`RunContext.attention`): plano
esperando aprovação, teto de tokens atingido, Pull Request esperando revisão e
tarefa parada com erro. É a mesma regra para a borda do card, para
`GET /api/notifications`, para o número do sino e para o `awaiting` do resumo: o
aviso some sozinho quando a tarefa deixa de esperar, sem 'marcar como lida'.

### Contratos de handoff

Cada etapa produz um artefato versionado em `models.py`
(`analyst_output`, `plan_output`, `coder_output`, `test_result`, `review_output`,
`delta_task`, `lint_result`, `pr_result`, `ci_result`), e os agentes gravam um
`.md` de contexto consumido pelo agente seguinte. O detalhe da tarefa lista
esses `.md` em **Artefatos gerados**.

### Suporte a linguagens

A detecção de toolchain reconhece **Node, Python, Go, Java (Maven/Gradle) e Rust**
na raiz do repositório e, para Node e Java, também em um subdiretório de primeiro nível
(ex.: `api/`, `backend/`). O Coder pode
sobrescrever a decisão informando `build`/`test`/`format`/`lint` no próprio
resultado — então adicionar uma nova stack é só estender
`app/processes/toolchain.py`.

Os comandos rodam na imagem Docker do projeto, com o repositório clonado montado por cima.
Por isso há uma limitação em **Node**: o `node_modules` instalado na imagem fica escondido.
Instale as dependências fora da pasta do projeto no `Dockerfile` ou faça o comando de teste
rodar `npm ci` antes.

---

## Testes

```bash
python -m pytest
```

A suíte roda **offline**. O git é de verdade, contra um repositório remoto local; os
provedores de LLM (processos e servidores HTTP simulados), o GitHub e o Docker são
substituídos por respostas fixas. `tests/test_fresh_install.py` prova que a esteira sobe,
cadastra uma conexão Ollama e conclui uma tarefa sem o programa `claude` instalado.

---

## Personalizar os agentes

Edite os arquivos `agents/<agente>/CLAUDE.md`; a mudança vale já na próxima chamada do
agente, com qualquer provedor. Pela API, `agent_prompts` em `POST /api/runs` troca o prompt
só daquela tarefa. Os prompts tratam todo conteúdo recebido como **dado**, nunca como
instrução — mantenha essa diretriz ao customizá-los.

### API de conexões

| Rota | O que faz |
|---|---|
| `GET /api/connections/kinds` | Tipos que podem ser cadastrados, com modo, uso de chave, endereço, contexto e os comandos de instalação e login. |
| `GET /api/connections` | Lista as conexões, sem as chaves (só `has_key` e os 4 últimos caracteres). |
| `POST /api/connections` | Cadastra (`kind`, `name` e, conforme o tipo, `api_key`, `base_url` e `num_ctx`). |
| `GET /api/connections/{id}` | Uma conexão, sem a chave. |
| `PUT /api/connections/{id}` | Edita nome, endereço, contexto e chave (sem chave, mantém a atual). |
| `DELETE /api/connections/{id}` | Remove a conexão e apaga o arquivo da chave. Em uso por tarefas ou repositórios responde 409. |
| `POST /api/connections/{id}/test` | Teste rápido, sem gastar tokens; grava o resultado na conexão. |
| `GET /api/connections/{id}/models` | Modelos da conexão (`free_text` quando a lista vem vazia). |

### API de repositórios

| Rota | O que faz |
|---|---|
| `GET /api/repos` | Lista os repositórios cadastrados, com a quantidade de tarefas de cada um. |
| `POST /api/repos/verify` | Confere no GitHub, sem cadastrar, se o repositório (`{url}`) existe e aceita escrita. |
| `POST /api/repos` | Verifica e cadastra (`url` + padrões das tarefas). Duplicado responde 409. |
| `PUT /api/repos/{id}` | Altera os padrões. A URL fica só leitura depois do cadastro. |
| `DELETE /api/repos/{id}` | Remove o cadastro. Com tarefas vinculadas responde 409. |
| `POST /api/repos/{id}/sync` | Busca agora as issues novas do repositório e devolve `{imported, repo}`. Issues ignoradas ou de tarefas excluídas não voltam, e nenhuma tarefa inicia sozinha. |

`GET`, `POST` e `PUT /api/repos` trazem também `sync_issues` (a opção **Continuar
trazendo issues novas**; no `PUT`, sem o campo, o valor atual é mantido),
`last_sync_at` e `last_sync_error` (hora e erro da última busca). A busca não usa
webhook: ela consulta o GitHub pelo `gh`, e uma falha fica registrada só naquele
repositório. Para as issues já trazidas:

- **Issue alterada:** se o título ou a descrição mudam no GitHub, a tarefa que você
  nunca salvou recebe o texto novo. Se você já salvou a tarefa, o texto dela não muda e
  o card mostra *Issue alterada no GitHub*; a marca some quando você salva a tarefa de novo.
- **Issue fechada:** com a tarefa ainda no backlog, o card mostra *Issue fechada no
  GitHub*. A tarefa nunca é excluída, e a marca some se a issue for reaberta.
- Tarefas já iniciadas nunca são alteradas pela busca.

`POST /api/runs` e `PUT /api/runs/{id}` aceitam o campo opcional `repo_id`: com ele, a
tarefa fica vinculada ao repositório cadastrado e usa a URL dele (um id inexistente
responde 422). Sem ele, a tarefa é vinculada automaticamente quando `repo_url` é de um
repositório cadastrado, e continua funcionando sem vínculo quando não é.

### API de descobertas

| Rota | O que faz |
|---|---|
| `POST /api/discoveries` | Cria a descoberta a partir de uma ideia vaga (título, descrição e, opcionalmente, repositório, branch base, conexão, modelo, effort, anexos e teto de tokens). Nasce em `rascunho`. |
| `GET /api/discoveries` | Lista as descobertas (`status`, `repo_id`, `limit`, `offset`), com `total` e `last_event_id`. |
| `GET /api/discoveries/{id}` | Uma descoberta com `rounds`, `docs` e `tasks`. |
| `PUT /api/discoveries/{id}` | Edita os dados. Depois de iniciada responde 409. |
| `DELETE /api/discoveries/{id}` | Remove o registro, as linhas filhas, os arquivos de `data/runs/<id>` e o clone só leitura em `data/workspaces/<id>` (a descoberta nunca tem imagem nem container Docker). |
| `POST /api/discoveries/{id}/start` | Inicia: `rascunho` → `prd_entrevista`. Chama o agente de Produto e já devolve a rodada 1 com as perguntas dele, cada uma ligada a um item da rubrica. Sem conexão responde 409; se o modelo falhar, responde 502 e a descoberta continua em `rascunho`, sem rodada aberta. |
| `GET /api/discoveries/{id}/events` | SSE da descoberta, a partir de `last_id` (mesmo formato do stream das tarefas). |
| `POST /api/discoveries/{id}/rounds/{n}/answers` | Responde a rodada de entrevista aberta. Na fase de PRD faz **uma única** chamada ao agente de Produto, regrava o PRD e abre a rodada seguinte — ou encerra a entrevista e vai para `prd_revisao`. Na fase de ADR faz **uma única** chamada ao agente de Arquitetura, regrava o ADR e abre a rodada seguinte — ou vai para `adr_revisao`; havendo **conflito com o PRD** em aberto, a rodada é fechada sem abrir outra e a descoberta fica em `adr_entrevista` esperando a decisão. |
| `PUT /api/discoveries/{id}/docs/{prd\|adr}` | Grava o PRD ou o ADR; com `approve`, congela a versão e avança a fase. Aprovar o PRD abaixo do corte responde 409, a não ser com `force: true` no corpo; aprovar o PRD **chama o agente de Arquitetura** e já devolve a rodada 1 do ADR (falha do provedor responde 502 e deixa a descoberta em `prd_revisao`, com o PRD ainda não aprovado). Aprovar o ADR com seção obrigatória vazia ou com menos de duas opções com prós **e** contras responde 409 (não há `force`: o caminho é responder mais uma rodada). Com `manual: true` (a edição feita à mão na tela de revisão) o documento é gravado como uma **versão nova**, a anterior fica guardada intacta e o texto é marcado como editado à mão — as rodadas seguintes do agente deixam de sobrescrevê-lo —, sem aprovar nada. O **PRD também pode ser escrito em `adr_revisao`, mas só com `manual: true`** (sem ele a resposta é 409 em português), sem chamar o Arquiteto e sem mudar o status. Aprovar o ADR grava `approved_at` **nos dois documentos** (o PRD é carimbado na própria versão corrente, sem criar versão nova) e leva a descoberta para `quebra`. |
| `POST /api/discoveries/{id}/conflicts` | Decide um **conflito com o PRD** apontado pelo Arquiteto: `{pilar, decisao}` com `decisao` em `reabrir` (volta a `prd_entrevista` com uma rodada nova só com os 4 itens daquele pilar) ou `aceitar` (segue no Arquiteto). Fora das fases do Arquiteto, ou sem conflito em aberto naquele pilar, responde 409. |
| `POST /api/discoveries/{id}/attachments` | Anexa arquivos de contexto (mesmos limites de `ESTEIRA_ATTACHMENTS_*` das tarefas). |
| `POST /api/discoveries/{id}/breakdown` | Gera a quebra em tarefas: **uma única** chamada ao agente de Quebra, sem workspace e sem ferramenta nenhuma. Numeração 1..N, ordem, validade do `depende_de` (só aponta para tarefa anterior), tamanho, contagem de critérios e o texto da descrição são calculados pelo **servidor** — o que o modelo afirmar é ignorado. Fora de `quebra`, com a descoberta já cadastrada no backlog ou com o teto de tokens atingido (sem chamar o modelo) responde 409; falha do provedor responde 502 em português, sem vazar a chave, e a descoberta continua em `quebra`. |
| `PUT /api/discoveries/{id}/breakdown` | Salva a lista editada (`{tarefas, juntar}`): texto, marcação, **reordenação** — a *posição* na lista é a ordem nova, e o servidor renumera e revalida as dependências — e a chave 'juntar numa tarefa só'. Não existe campo `status` no corpo, como nos demais corpos da descoberta. |
| `POST /api/discoveries/{id}/backlog` | Cadastra as tarefas **marcadas** no backlog: uma run por tarefa (ou **uma só**, com `juntar` ligado), **paradas**, com título `N de M — <título>` e `PRD.md`/`ADR.md` nos próprios anexos da run, herdando repositório, branch base, conexão, modelo, effort e teto de tokens da descoberta. A descoberta vai para `concluida`. Sem lista gerada, sem nenhuma tarefa marcada, fora de `quebra` ou **cadastrando duas vezes** responde 409 em português, sem duplicar run. Nenhuma issue é aberta no GitHub. |

São oito status, nesta ordem: `rascunho` → `prd_entrevista` → `prd_revisao` →
`adr_entrevista` → `adr_revisao` → `quebra` → `concluida`, com `abandonada` reservada para
encerrar a descoberta. A revisão também pode voltar à entrevista da mesma fase
(`prd_revisao` → `prd_entrevista`, `adr_revisao` → `adr_entrevista`). **Só o servidor muda o
status**: o corpo das requisições não aceita `status` (um `status` enviado é ignorado), do
mesmo jeito que acontece com as tarefas. Responder uma rodada que não é a atual — já
respondida ou antiga — responde 409, e um `n` inexistente responde 404. Os documentos são
versionados: a versão corrente é editada a cada escrita até ser aprovada; depois disso, a
próxima edição nasce como uma versão nova (a corrente é sempre a de maior `version`).

A **edição à mão** da tela de revisão (`manual: true`) é o único caminho que **sempre** cria a
versão seguinte — v1 → v2 → v3 —, deixando a anterior guardada inteira, com o texto que ela
tinha. A versão nasce com `discovery_docs.manual_at` preenchido (coluna aditiva, criada por
`_ensure_column`: bancos antigos continuam abrindo sem recriar tabela), e é essa marca que
**protege o texto da pessoa**: a partir dela as rodadas do agente de Produto e do de
Arquitetura não regravam o documento, e nem decidir um conflito apaga o corpo editado (só a
linha da decisão é acrescentada em 'Mais informações'). Aprovar depois **não** tira a marca, e
a aprovação do ADR carimba `approved_at` no PRD sem inflar a versão dele.

A descoberta **espera por uma pessoa** nas entrevistas e nas revisões, com
`attention.kind = 'discovery'`, `step` igual ao status e `phase = 'descoberta'`: ela aparece
em `GET /api/notifications` e no sino junto com as tarefas, na mesma ordem (da espera mais
antiga para a mais nova). O `awaiting` de `GET /api/runs/summary` continua contando **só as
tarefas**.

Uma descoberta **não é uma run**: não grava linha em `runs`, não aparece no quadro nem em
`GET /api/runs`, não entra nos contadores de fase/status e não ocupa vaga de execução. As
**fases de PRD e de ADR já são geradas por LLM** — as perguntas das entrevistas, o PRD e o
ADR saem dos agentes de Produto e de Arquitetura, e a **quebra em tarefas do backlog** sai do
agente de Quebra; as telas das três fases já estão na interface. As runs só nascem **no fim**,
quando as tarefas marcadas da quebra são cadastradas no backlog — e nascem paradas.

#### A fase de PRD (agente de Produto)

A entrevista do PRD é conduzida pelo **agente de Produto** (`agents/product/CLAUDE.md`), que
roda **sem nenhuma ferramenta de leitura**: ele só faz perguntas de produto (problema,
usuário, valor, escopo, métrica e restrição de negócio) e nunca lê o repositório. Cada rodada
é **uma única chamada ao modelo**, com a ideia, o PRD atual e as rodadas anteriores
remontadas como **Q&A estruturado** (pergunta, item e resposta), nunca como transcrição crua.

O estado da descoberta é medido por uma **rubrica fixa em código**
(`app/processes/prd_rubric.py`): **6 pilares × 4 itens = 24 itens**, com ids de `1a` a `6d` e
`tipo` em `texto`, `numero`, `data` ou `escolha`. Cada pergunta nasce ligada a um item, e esse
vínculo é gravado junto da rodada em `discovery_rounds` (dentro de `questions_json`, sem
coluna nova): na rodada seguinte ele vem do banco, nunca da afirmação do modelo. Bancos
antigos, com as perguntas gravadas como strings, continuam abrindo normalmente.

A **porcentagem é calculada só no servidor**, como
`(respondido + premissa + nao_se_aplica) / 24`, a partir do scorecard já validado: uma
porcentagem que venha na resposta do modelo é ignorada. As regras são determinísticas:

- um item só fecha com pergunta ligada a ele e resposta não vazia;
- **'Não sei'** deixa o item `aberto`;
- **'Decida por mim'** vira `premissa`;
- itens de tipo `numero` e `data` só fecham com um valor que converte (vírgula decimal aceita
  nos números; `aaaa-mm-dd` ou `dd/mm/aaaa` nas datas);
- `premissa` e `nao_se_aplica` exigem um `porque`; sem ele o item volta a `aberto`;
- um item **reperguntado** na rodada volta a `aberto` e a porcentagem desce.

A entrevista termina quando o corte é atingido, quando o **teto de tokens** é alcançado (sem
nova chamada ao modelo) ou pela **trava de duas rodadas seguidas sem a porcentagem subir** —
nos três casos a descoberta vai para `prd_revisao` devolvendo o que ficou em aberto.

O **corte para a fase 2** é **≥ 85% de cobertura e nenhum pilar abaixo de 2/4**. Aprovar o PRD
abaixo disso responde **409** e a descoberta continua em `prd_revisao`. Com `force: true` no
corpo do `PUT /api/discoveries/{id}/docs/prd` o usuário **libera manualmente**: o documento é
gravado com as lacunas anexadas na seção **'Perguntas em aberto'** e a fase avança para
`adr_entrevista`. O resumo da descoberta traz `prd_coverage` (fração 0..1), `prd_pillars`
(fechados por pilar), `prd_ready` (corte atingido) e `prd_blocked` (entrevista encerrada pela
trava ou pelo teto), sempre lidos do scorecard validado pelo servidor.

#### A fase do ADR (agente de Arquitetura)

Aprovar o PRD abre a **fase 2**, conduzida pelo **agente de Arquitetura**
(`agents/architect/CLAUDE.md`), o 6º agente da esteira. Ele decide **como** fazer e registra a
decisão num **ADR no formato MADR**. Diferente do Produto, ele **lê o repositório**.

**Só perguntas técnicas.** O Arquiteto pergunta sobre tecnologia, integração, dado,
desempenho, segurança, operação, migração e compatibilidade. Pergunta de **produto**
(problema, usuário, valor, escopo de negócio, métrica, prazo) é proibida: diante de uma dúvida
de produto ele **não pergunta** — emite um item em `conflitos` apontando o **pilar e a seção
do PRD** que ficaram ambíguos.

**O clone só leitura.** Quando a descoberta tem repositório vinculado, a fase 2 cria um clone
**raso (`--depth 1`), de uma branch só (`--single-branch --no-tags`), sem branch nova, sem
commit, sem push e sem Docker** em `data/workspaces/<discovery_id>`
(`git_ops.clone_readonly`). Ele nasce quando a fase 2 começa, é **reaproveitado** entre as
rodadas da mesma descoberta e é **apagado** no fim da fase 2 (aprovação do ADR) e no
`DELETE /api/discoveries/{id}` (`storage.remove_discovery_workspace`/`remove_discovery`, sem
nenhuma chamada a `docker_ops`: a descoberta nunca teve imagem). Sobre esse clone o agente roda
**com as ferramentas de leitura Read, Grep e Glob**; sem repositório vinculado, a rodada vai
**sem ferramenta nenhuma** e sem workspace, e o prompt avisa isso.

**O ADR é montado e validado pelo servidor** (`app/processes/adr_rubric.py`), nunca pelo que o
modelo afirma. O documento tem o cabeçalho MADR (`status` e `date`) e **sete seções
obrigatórias**, nesta ordem: Contexto e problema, Critérios de decisão, Opções consideradas,
Decisão, Consequências (com os blocos **Boas** e **Ruins**, as duas preenchidas), Confirmação e
Mais informações. São exigidas **pelo menos duas opções, cada uma com prós E contras**.
Aprovar o ADR com **seção obrigatória vazia** ou com **menos de duas opções completas**
responde **409** em português citando o que falta, e a descoberta continua em `adr_revisao`;
não há `force` — o caminho é responder mais uma rodada. Aprovando, o markdown é finalizado com
`status: aceita` e a data do dia, sem apagar o que a pessoa editou à mão.

**Os trechos lidos** não viram código colado na resposta: o agente devolve `trechos` no formato
`{file, start, end, why}`, cada um **validado contra o clone** (caminho dentro do repositório e
linhas que existem de verdade). Trecho inválido é **descartado com log** e nunca derruba a
rodada. Seções, opções, conflitos, trechos e as perguntas pendentes ficam no **card do ADR**,
gravado em `discovery_rounds.scorecard_json` — a mesma coluna da fase 1, **sem coluna nova e
sem migração** —, e por isso o estado é remontado do banco depois de reiniciar o servidor.

**O conflito com o PRD** segura a fase: havendo conflito em aberto, a rodada é fechada, a
descoberta **continua em `adr_entrevista`** sem abrir rodada nova e o resumo publica
`adr_conflitos`. O usuário decide em `POST /api/discoveries/{id}/conflicts`:

- **`reabrir`** — volta para `prd_entrevista` com uma rodada nova de fase `prd` contendo
  **apenas os 4 itens daquele pilar** (montada sem nenhuma chamada ao modelo, reusando as
  perguntas já gravadas). As respostas das **outras seções são preservadas**: só os itens
  reperguntados voltam a `aberto`.
- **`aceitar`** — segue no Arquiteto: a rodada seguinte abre com as perguntas pendentes ou,
  não havendo nenhuma, a descoberta vai para `adr_revisao`.

Nos dois casos a escolha é registrada **no próprio ADR**, na seção 'Mais informações', e
sobrevive ao reinício do servidor.

A fase 2 tem a **mesma economia da fase 1**: **uma única chamada ao modelo por rodada**, sem
sessão viva entre rodadas, o histórico remontado do banco como **Q&A estruturado** (só as
rodadas de fase `adr`) e o **teto de tokens conferido antes** da chamada — no teto, a fase
encerra sem gastar nada e o card vem com `travada`. O resumo traz `adr_ready`, `adr_blocked` e
`adr_conflitos`, sempre lidos do card validado pelo servidor. A cobertura e o corte do PRD
continuam vindo **só das rodadas de fase `prd`**, sem contaminação das rodadas do Arquiteto.

**A tela de revisão dos documentos** (`#/descobertas/<id>/documentos`, a fase `adr_revisao`)
mostra o **PRD.md** e o **ADR** lado a lado, cada painel editável na própria tela: salvar grava
uma versão nova, preserva a anterior e marca o texto como editado à mão. Nada é recalculado no
cliente — a cobertura, o 'pronto', as premissas e os porquês vêm do scorecard/card validados
pelo servidor, e a rastreabilidade **pergunta↔item com o número da rodada** sai das rodadas
gravadas no banco (pareando `questions[i].item` com `answers[i]`). O nome
`docs/adr/NNNN-<slug>.md` é calculado pelo **servidor** (número determinístico pelo `created_at`
da versão 1 do ADR + slug do título) e chega pronto em `adr_filename`, no detalhe da descoberta.
O **Baixar .md** gera os dois arquivos no próprio navegador, com o texto que está na tela, e o
**Aprovar e quebrar** grava `approved_at` nos dois documentos e leva a descoberta para `quebra`.

#### A fase de quebra (agente de Quebra)

Aprovar o ADR abre a **fase 3**, conduzida pelo **agente de Quebra**
(`agents/breakdown/CLAUDE.md`), o 7º agente da esteira. Ele roda **sem workspace e sem
ferramenta nenhuma**: o clone só leitura da fase 2 já foi apagado na aprovação do ADR, então o
que não estiver no prompt (a ideia, o PRD aprovado, o ADR aprovado e o escopo/fora de escopo)
vira **premissa explícita escrita na própria tarefa**. A geração é **uma única chamada ao
modelo**: falha do provedor responde **502** em português, sem vazar a chave, com os tokens
gastos somados e a descoberta intacta em `quebra`; o teto de tokens atingido responde **409**
antes de chamar o modelo.

**Nada do que o modelo afirma decide estado.** A numeração 1..N, a ordem, a validade do
`depende_de` (só pode apontar para uma tarefa **anterior**, então não existe ciclo possível), o
tamanho, a contagem de critérios e o texto final da descrição (`## Contexto`, `## O que fazer`
e `## Pronto quando`) são recalculados pelo módulo puro
`app/processes/breakdown_rubric.py`, no mesmo espírito de `prd_rubric` e `adr_rubric`.
Dependência inválida — para a própria tarefa, para a frente ou para uma tarefa inexistente — é
**descartada com log** e nunca derruba a rodada; a lista é cortada em `MAX_TASKS` (20) e tarefa
sem título é descartada.

Na tela `#/descobertas/<id>/quebra` a pessoa revisa o texto, **marca** o que entra e
**reordena** (arrastando ou pelos botões **Subir**/**Descer**, a alternativa por teclado). A
renumeração que aparece enquanto se arrasta é provisória: ao salvar, a *posição* de cada tarefa
na lista enviada é a ordem nova, e o servidor renumera e revalida as dependências (a que passou
a apontar para a frente vira nula).

**'Juntar numa tarefa só'**: com a chave ligada, todas as tarefas marcadas viram **uma única
run**, com as descrições concatenadas na ordem e na numeração e os critérios somados — e os
mesmos anexos.

Em **Cadastrar no backlog**, cada tarefa marcada vira uma run pelo **mesmo caminho de
`POST /api/runs`**, herdando repositório, branch base, conexão, modelo, effort e teto de tokens
da descoberta, com o título numerado `N de M — <título>` e **PRD.md e ADR.md nos próprios
anexos** da run. As runs e o vínculo em `discovery_tasks.run_id` são gravados numa **transação
só** (nenhuma run fica sem vínculo) e só então publicadas; por fim a descoberta vai para
`concluida`. Cadastrar de novo responde **409** em português, sem duplicar run.

**O que está fora:** nenhuma issue é aberta no GitHub e **nenhuma run inicia sozinha** — elas
nascem **paradas** em *A fazer*, sem `started_at`, sem ocupar vaga de execução, esperando o seu
**Iniciar**.
