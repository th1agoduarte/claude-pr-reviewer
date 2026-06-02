# Claude PR Review — versão Python (stage template)

Equivalente em **Python** da extensão `ClaudePRReview@2`, para rodar como um
**stage template reutilizável** dentro do repositório `GVC-Pipeline-Templates`,
ao lado dos demais (`pr/`, `ci/`, `cd/`, `tools/`) — **sem precisar instalar uma
extensão** no Azure DevOps.

Mantém **paridade total** com a extensão:

- Review **global** ou **per-file** (comentários na aba *Files*), com divisão em lotes
- Leitura de **Work Items** linkados e validação de especificação
- **Sumário executivo** da PR + comentário-resumo com tabela de severidades
- **Label** `AI-Reviewed` e notificação no **Microsoft Teams** (Adaptive Card)
- Prompts em **pt-br / en / es**
- Autenticação por **subscription (OAuth token / `claude setup-token`)** ou API key

> Continua usando o **Claude Code CLI** por baixo (subscription, sem custo de
> token de API). Por isso o template instala o Node.js 20 antes de rodar.

## Conteúdo

| Arquivo (aqui) | Onde colocar no `GVC-Pipeline-Templates` |
|---|---|
| `tools/claude-review/claude_pr_review.py` | `templates/tools/claude-review/claude_pr_review.py` |
| `tools/azure-pipeline-claude-review-template.yml` | `templates/tools/azure-pipeline-claude-review-template.yml` (substitui o atual) |

> **Drop-in:** o `azure-pipeline-claude-review-template.yml` é um **stage
> template** com os **mesmos parâmetros e a mesma estrutura** do atual (baseado
> na extensão `ClaudePRReview@2`). Os pipelines consumidores **não precisam
> mudar** — basta atualizar este arquivo + adicionar o `.py` no repo de templates.

## Como funciona

O stage faz `checkout: self` (repo do consumidor, necessário para o diff),
instala Node 20 e Python 3, e então **baixa o `claude_pr_review.py`** do próprio
repo de templates (via API de *Items*, usando `System.AccessToken`) e o executa.
Baixar em vez de fazer um segundo `checkout` evita bagunçar o `git diff` do
consumidor. O script:

1. Lê a configuração das variáveis `CLAUDE_*` (injetadas pelo template)
2. Extrai o contexto da PR das variáveis predefinidas (`System.PullRequest.*`)
3. Roda `git diff origin/<target>...HEAD` (por isso o checkout usa `fetchDepth: 0`)
4. Instala/roda o Claude Code CLI e posta os comentários via REST API

## Uso no pipeline consumidor (inalterado)

A chamada continua **idêntica** à de hoje:

```yaml
resources:
  repositories:
    - repository: pipeline_templates
      type: git
      name: GVC-Pipeline-Templates
      ref: refs/heads/main

stages:
  - template: templates/tools/azure-pipeline-claude-review-template.yml@pipeline_templates
    parameters:
      dependsOn: PR_Validation
      reviewLanguage: 'pt-br'
      fileExtensions: 'cs,csproj,json,yml,yaml,sln'
      excludePaths: 'bin,obj,Migrations,*.test.*,*.spec.*'
      customPrompt: |
        Regras adicionais do nosso time:
        - Todos os endpoints devem ter tratamento de erro
```

### Variáveis esperadas (já usadas hoje, via variable groups)

| Variável | Origem | Uso |
|---|---|---|
| `CLAUDE_OAUTH_TOKEN` | `claude-secrets` (secreta) | Token do `claude setup-token` |
| `TEAMS_WEBHOOK_URL` | var group | Notificação no Teams (opcional) |
| `AZURE_DEVOPS_PAT` | var group | PAT alternativo (opcional) |
| `REVIEW_LANGUAGE` | var group | Override do idioma (opcional) |
| `System.AccessToken` | automático | Postar comentários + baixar o script |

### Pré-requisitos

- **`fetchDepth: 0`** (já está no template) — o diff usa `origin/<target>...HEAD`.
- **`System.AccessToken`** com permissão *"Contribute to pull requests"* no
  Build Service, **e** leitura no repo `GVC-Pipeline-Templates` (para baixar o
  script). Alternativamente, informe um PAT via `AZURE_DEVOPS_PAT`.
- Gere o OAuth token uma vez com `claude setup-token` e guarde como **variável
  secreta** `CLAUDE_OAUTH_TOKEN`.

## Parâmetros do template

Espelham os da versão anterior + alguns novos opcionais:

| Parâmetro | Default | Descrição |
|---|---|---|
| `fileExtensions` | `ts,js,...,yaml` | Extensões analisadas (CSV) |
| `excludePaths` | `node_modules,...` | Caminhos excluídos (CSV) |
| `customPrompt` | (regras do time) | Instruções adicionais |
| `model` | `claude-sonnet-4-5-20250929` | Modelo Claude |
| `reviewLanguage` | `en` | `pt-br` / `en` / `es` |
| `perFileReview` | `true` | Comentários por arquivo na aba *Files* |
| `postComment` | `true` | Postar comentário na PR |
| `failOnError` | `false` | Falhar pipeline em erro do CLI |
| `dependsOn` | `''` | Stage do qual depende (ex: `PR_Validation`) |
| `maxDiffSize` | `150000` | Limite total do diff (chars) |
| `maxFileDiffSize` | vazio | Limite por arquivo (per-file) |
| `maxTurns` | `1` | Turnos do Claude Code |
| `authMethod` | `subscription` | `subscription` (OAuth) ou `apikey` |
| `templatesRepository` | `GVC-Pipeline-Templates` | Repo de onde baixar o `.py` |
| `scriptPath` | `/templates/tools/claude-review/claude_pr_review.py` | Caminho do `.py` no repo |
| `scriptRef` | `main` | Branch/ref do repo de templates |

## Rodar localmente / testar

O script é autocontido (só stdlib). Smoke test sem o CLI:

```bash
python3 -m py_compile tools/claude-review/claude_pr_review.py
```

Fora de uma PR (sem `System.PullRequest.PullRequestId`) ele apenas loga
"Task ignorada" e sai com código 0.
