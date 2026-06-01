# Claude PR Review — versão Python (step de pipeline)

Equivalente em **Python** da extensão `ClaudePRReview@2`, para rodar como um
**step template reutilizável** dentro do repositório `GVC-Pipeline-Templates`,
ao lado dos demais (`azure-pipeline-sonar-template.yml`, `validate-commits`,
etc.) — **sem precisar instalar uma extensão** no Azure DevOps.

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

| Arquivo | Onde colocar no `GVC-Pipeline-Templates` |
|---|---|
| `tools/claude-review/claude_pr_review.py` | `templates/tools/claude-review/claude_pr_review.py` |
| `tools/azure-pipeline-claude-review-template.yml` | `templates/tools/azure-pipeline-claude-review-template.yml` |

## Como funciona

O template YAML **baixa o `claude_pr_review.py`** do próprio repo de templates
(via API de *Items* do Azure DevOps, usando `System.AccessToken`) e o executa.
Isso evita um `checkout` extra que atrapalharia o `git diff` do repo do
consumidor. O script:

1. Lê a configuração das variáveis `CLAUDE_*` (injetadas pelo template)
2. Extrai o contexto da PR das variáveis predefinidas (`System.PullRequest.*`)
3. Roda `git diff origin/<target>...HEAD` (por isso o checkout precisa de histórico)
4. Instala/roda o Claude Code CLI e posta os comentários via REST API

## Uso no pipeline consumidor

```yaml
resources:
  repositories:
    - repository: templates
      type: git
      name: Projeto Tela Única/GVC-Pipeline-Templates
      ref: refs/heads/main

steps:
  - checkout: self
    fetchDepth: 0          # necessário para o diff funcionar

  - template: tools/azure-pipeline-claude-review-template.yml@templates
    parameters:
      oauthToken: $(CLAUDE_CODE_OAUTH_TOKEN)   # variável SECRETA
      # opcionais (mostrando os defaults):
      # model: claude-sonnet-4-5-20250929
      # reviewLanguage: pt-br
      # perFileReview: true
      # postComment: true
      # failOnError: false
      # teamsWebhookUrl: $(TEAMS_WEBHOOK_URL)
```

### Pré-requisitos

- **`fetchDepth: 0`** no checkout (o diff usa `origin/<target>...HEAD`).
- **`System.AccessToken`** com permissão *"Contribute to pull requests"*
  no Build Service — ou informe um PAT via `azureDevOpsPat`.
- Gere o OAuth token uma vez com `claude setup-token` e guarde como **variável
  secreta** (`CLAUDE_CODE_OAUTH_TOKEN`).

## Parâmetros do template

Espelham os inputs da extensão (`task.json`):

| Parâmetro | Default | Descrição |
|---|---|---|
| `authMethod` | `subscription` | `subscription` (OAuth) ou `apikey` |
| `oauthToken` | — | Token do `claude setup-token` (secreto) |
| `apiKey` | — | Anthropic API key (se `authMethod: apikey`) |
| `azureDevOpsPat` | — | PAT alternativo ao `System.AccessToken` |
| `model` | `claude-sonnet-4-5-20250929` | Modelo Claude |
| `reviewLanguage` | `pt-br` | `pt-br` / `en` / `es` |
| `fileExtensions` | `ts,js,...,yaml` | Extensões analisadas (CSV) |
| `excludePaths` | `node_modules,dist,...` | Caminhos excluídos (CSV) |
| `maxDiffSize` | `150000` | Limite total do diff (chars) |
| `maxFileDiffSize` | vazio | Limite por arquivo (per-file) |
| `customPrompt` | — | Instruções adicionais |
| `maxTurns` | `1` | Turnos do Claude Code |
| `failOnError` | `false` | Falhar pipeline em erro do CLI |
| `postComment` | `true` | Postar comentário na PR |
| `perFileReview` | `true` | Comentários por arquivo na aba *Files* |
| `teamsWebhookUrl` | — | Webhook do Teams (Power Automate) |

## Rodar localmente / testar

O script é autocontido (só stdlib). Para um smoke test sem o CLI:

```bash
python3 -m py_compile tools/claude-review/claude_pr_review.py
```

Fora de uma PR (sem `System.PullRequest.PullRequestId`) ele apenas loga
"Task ignorada" e sai com código 0.
