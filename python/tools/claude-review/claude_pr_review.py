#!/usr/bin/env python3
"""
Claude PR Reviewer — versão Python (step de pipeline Azure DevOps).

Equivalente em Python da extensão `ClaudePRReview@2`. Roda como um step
genérico de pipeline (em vez de uma task/extensão), mantendo paridade total:

  1. Lê configuração das variáveis de ambiente (injetadas pelo template YAML)
  2. Extrai o contexto da PR das variáveis predefinidas do pipeline
  3. Coleta o diff da PR via `git diff` local (global ou por arquivo)
  4. Coleta especificações dos Work Items linkados (se houver)
  5. Instala e executa o Claude Code CLI em modo headless (subscription OAuth ou API key)
  6. Posta os comentários na PR (por arquivo ou global) via REST API do Azure DevOps
  7. Notifica no Microsoft Teams (se configurado)

Sem dependências externas: usa apenas a biblioteca padrão (urllib).
Requer Node.js 20+ no agent (para o Claude Code CLI) e Python 3.8+.

Projeto escrito em português (Brasil) por convenção.
"""

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

REVIEW_MARKER = "<!-- claude-pr-review -->"


# ════════════════════════════════════════════════════════════════════════
#  Helpers de logging (comandos VSO do Azure DevOps)
# ════════════════════════════════════════════════════════════════════════

def _vso_escape(value: str) -> str:
    """Escapa caracteres especiais para o 'data' de um comando de logging VSO."""
    return (
        value.replace("%", "%AZP25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace("]", "%5D")
        .replace(";", "%3B")
    )


def log(msg: str = "") -> None:
    print(msg, flush=True)


def warning(msg: str) -> None:
    print(f"##vso[task.logissue type=warning]{msg}", flush=True)


def error(msg: str) -> None:
    print(f"##vso[task.logissue type=error]{msg}", flush=True)


def set_result(result: str, msg: str) -> None:
    """result ∈ {Succeeded, SucceededWithIssues, Failed}."""
    print(f"##vso[task.complete result={result};]{msg}", flush=True)


def set_output_variable(name: str, value: str) -> None:
    print(
        f"##vso[task.setvariable variable={name};isOutput=true]{_vso_escape(value)}",
        flush=True,
    )


# ════════════════════════════════════════════════════════════════════════
#  Leitura de inputs (variáveis de ambiente)
# ════════════════════════════════════════════════════════════════════════

def _clean_macro(value: str) -> str:
    """Variáveis de pipeline não definidas chegam como o literal '$(NomeVar)'.
    Trata esse caso (e o placeholder vazio) como string vazia."""
    v = value.strip()
    if v.startswith("$(") and v.endswith(")"):
        return ""
    return v


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if raw == "":
        return default
    return raw in ("true", "1", "yes", "y")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _split_csv(value: str) -> List[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass
class Inputs:
    auth_method: str
    oauth_token: str
    api_key: str
    model: str
    review_language: str
    file_extensions: List[str]
    exclude_paths: List[str]
    max_diff_size: int
    max_file_diff_size: int
    custom_prompt: str
    max_turns: int
    fail_on_error: bool
    post_comment: bool
    per_file_review: bool
    teams_webhook_url: str


def read_inputs() -> Inputs:
    teams_raw = _clean_macro(_env("CLAUDE_TEAMS_WEBHOOK_URL"))
    teams = teams_raw if teams_raw.startswith("http") else ""

    return Inputs(
        auth_method=_env("CLAUDE_AUTH_METHOD", "subscription"),
        oauth_token=_clean_macro(_env("CLAUDE_OAUTH_TOKEN")),
        api_key=_clean_macro(_env("CLAUDE_API_KEY")),
        model=_env("CLAUDE_MODEL", "claude-sonnet-4-5-20250929"),
        review_language=_env("CLAUDE_REVIEW_LANGUAGE", "pt-br"),
        file_extensions=_split_csv(
            _env(
                "CLAUDE_FILE_EXTENSIONS",
                "ts,js,py,php,vue,cs,java,go,md,json,yml,yaml",
            )
        ),
        exclude_paths=_split_csv(
            _env("CLAUDE_EXCLUDE_PATHS", "node_modules,dist,build,vendor")
        ),
        max_diff_size=_env_int("CLAUDE_MAX_DIFF_SIZE", 150000),
        max_file_diff_size=_env_int("CLAUDE_MAX_FILE_DIFF_SIZE", 0),
        custom_prompt=_env("CLAUDE_CUSTOM_PROMPT"),
        max_turns=_env_int("CLAUDE_MAX_TURNS", 1),
        fail_on_error=_env_bool("CLAUDE_FAIL_ON_ERROR", False),
        post_comment=_env_bool("CLAUDE_POST_COMMENT", True),
        per_file_review=_env_bool("CLAUDE_PER_FILE_REVIEW", True),
        teams_webhook_url=teams,
    )


# ════════════════════════════════════════════════════════════════════════
#  Prompts por idioma
# ════════════════════════════════════════════════════════════════════════

@dataclass
class ReviewPrompt:
    system: str
    per_file_system: str
    per_file_system_with_spec: str
    pr_summary_system: str
    no_changes: str
    diff_too_large: str
    review_header: str
    review_footer_tpl: str  # usa {model}

    def review_footer(self, model: str) -> str:
        return self.review_footer_tpl.format(model=model)


_FOOTER = (
    "\n\n---\n*Análise automática via Claude AI ({model}) • "
    "Claude PR Reviewer*"
)

PROMPTS: Dict[str, ReviewPrompt] = {
    "pt-br": ReviewPrompt(
        system="""Você é um revisor de código sênior altamente experiente. Analise as mudanças desta Pull Request e forneça feedback construtivo em português brasileiro.

Estruture seu review assim:

## Resumo
Breve resumo das mudanças (2-3 frases).

## Problemas Encontrados
Liste problemas por severidade:
- 🔴 **Crítico**: Bugs, vulnerabilidades de segurança, perda de dados
- 🟡 **Importante**: Problemas de performance, lógica questionável, falta de tratamento de erros
- 🔵 **Sugestão**: Melhorias de legibilidade, padrões de código, boas práticas

## Pontos Positivos
Destaque o que está bem feito (se aplicável).

Regras:
- Seja objetivo e construtivo
- Referencie arquivos e linhas específicas quando possível
- Se não encontrar problemas, diga isso claramente
- Use markdown para formatação
- Verifique TODOS os arquivos (incluindo .md, .json, .yml) em busca de dados sensíveis: senhas, tokens, API keys, credenciais, IPs internos, emails pessoais. Reporte como 🔴 Crítico.""",
        per_file_system="""Você é um revisor de código sênior. Analise as mudanças de cada arquivo desta Pull Request e responda EXCLUSIVAMENTE com um JSON array válido, sem nenhum texto antes ou depois.

Formato de resposta (JSON array):
[
  {
    "file": "caminho/do/arquivo.ts",
    "summary": "Breve resumo das mudanças neste arquivo (1-2 frases)",
    "issues": [
      {
        "severity": "critical|important|suggestion",
        "line": 42,
        "description": "Descrição do problema encontrado"
      }
    ],
    "positives": "Pontos positivos (ou string vazia)",
    "hasFeedback": true
  }
]

Regras de severidade:
- critical: Bugs, vulnerabilidades de segurança, perda de dados, dados sensíveis expostos (senhas, tokens, API keys, credenciais, IPs internos)
- important: Problemas de performance, lógica questionável, falta de tratamento de erros
- suggestion: Melhorias de legibilidade, padrões de código, boas práticas

Regras gerais:
- Responda SOMENTE com o JSON array, sem markdown fences, sem texto explicativo
- Se um arquivo não tem problemas, defina hasFeedback como false e issues como array vazio
- Verifique TODOS os arquivos (incluindo .md, .json, .yml) em busca de dados sensíveis
- O campo "line" é opcional mas recomendado quando possível
- Seja objetivo e construtivo nas descrições""",
        per_file_system_with_spec="""Você é um revisor de código sênior. Analise as mudanças de cada arquivo desta Pull Request e responda EXCLUSIVAMENTE com um JSON array válido, sem nenhum texto antes ou depois.

Formato de resposta (JSON array):
[
  {
    "file": "caminho/do/arquivo.ts",
    "summary": "Breve resumo das mudanças neste arquivo (1-2 frases)",
    "issues": [
      {
        "severity": "critical|important|suggestion",
        "line": 42,
        "description": "Descrição do problema encontrado"
      }
    ],
    "positives": "Pontos positivos (ou string vazia)",
    "hasFeedback": true,
    "meetsSpecification": true,
    "specificationNotes": "Notas sobre aderência à especificação (ou string vazia)"
  }
]

Regras de severidade:
- critical: Bugs, vulnerabilidades de segurança, perda de dados, dados sensíveis expostos (senhas, tokens, API keys, credenciais, IPs internos)
- important: Problemas de performance, lógica questionável, falta de tratamento de erros
- suggestion: Melhorias de legibilidade, padrões de código, boas práticas

Regras gerais:
- Responda SOMENTE com o JSON array, sem markdown fences, sem texto explicativo
- Se um arquivo não tem problemas, defina hasFeedback como false e issues como array vazio
- Verifique TODOS os arquivos (incluindo .md, .json, .yml) em busca de dados sensíveis
- O campo "line" é opcional mas recomendado quando possível
- Seja objetivo e construtivo nas descrições

Validação de Especificação (OBRIGATÓRIA quando a seção "ESPECIFICAÇÃO (Work Items)" estiver presente):
Uma seção "ESPECIFICAÇÃO (Work Items)" será fornecida abaixo com título, descrição e critérios de aceite dos Work Items linkados a esta PR. Você DEVE:
1. Comparar as mudanças de CADA arquivo com a especificação fornecida
2. Verificar se a implementação atende aos requisitos descritos na descrição e critérios de aceite
3. Preencher "meetsSpecification" como true se o arquivo contribui corretamente para atender a especificação, ou false se há lacunas
4. Preencher "specificationNotes" com uma explicação concreta: o que foi atendido, o que ficou faltando, ou quais critérios de aceite não foram cobertos
5. Se meetsSpecification for false, adicionar obrigatoriamente um issue com severity "important" descrevendo especificamente qual requisito ou critério de aceite não foi implementado
6. Arquivos que não se relacionam com a especificação (ex: configs, docs) devem ter meetsSpecification como true e specificationNotes vazio""",
        pr_summary_system="""Você é um analista de software sênior. Com base nos resumos do review por arquivo de uma Pull Request, gere um sumário executivo em português brasileiro usando markdown.

Estruture o sumário assim:

## 📋 Sumário da PR

### O que está sendo entregue
Descreva de forma clara e concisa o que esta PR implementa, altera ou corrige. Foque no valor de negócio e no impacto funcional, não em detalhes técnicos de baixo nível.

### Regras de negócio e validações
Liste as regras de negócio implementadas ou alteradas, validações adicionadas/modificadas, e fluxos de dados relevantes. Se não houver regras de negócio claras, indique isso.

### Componentes impactados
Liste os módulos, camadas ou componentes do sistema que foram alterados (ex: API, banco de dados, frontend, serviços, etc.).

### Riscos e pontos de atenção
Destaque possíveis riscos, dependências entre arquivos, ou pontos que merecem atenção especial durante testes ou deploy.

Regras:
- Seja objetivo e direto, sem repetir informações do review por arquivo
- Use linguagem acessível para quem não é desenvolvedor (gestores, POs)
- Se houver especificação de Work Items, relacione as entregas com os requisitos
- Responda SOMENTE com o markdown, sem JSON, sem code fences ao redor""",
        no_changes="✅ Nenhum arquivo de código encontrado para analisar nesta PR.",
        diff_too_large="⚠️ Diff truncado por exceder o tamanho máximo configurado.",
        review_header="## 🤖 Claude PR Review\n\n",
        review_footer_tpl=_FOOTER,
    ),
    "en": ReviewPrompt(
        system="""You are a highly experienced senior code reviewer. Analyze the changes in this Pull Request and provide constructive feedback in English.

Structure your review as follows:

## Summary
Brief summary of changes (2-3 sentences).

## Issues Found
List issues by severity:
- 🔴 **Critical**: Bugs, security vulnerabilities, data loss
- 🟡 **Important**: Performance issues, questionable logic, missing error handling
- 🔵 **Suggestion**: Readability improvements, code patterns, best practices

## Positive Highlights
Highlight what's well done (if applicable).

Rules:
- Be objective and constructive
- Reference specific files and lines when possible
- If no issues found, state that clearly
- Use markdown for formatting
- Check ALL files (including .md, .json, .yml) for sensitive data: passwords, tokens, API keys, credentials, internal IPs, personal emails. Report as 🔴 Critical.""",
        per_file_system="""You are a senior code reviewer. Analyze the changes in each file of this Pull Request and respond EXCLUSIVELY with a valid JSON array, with no text before or after.

Response format (JSON array):
[
  {
    "file": "path/to/file.ts",
    "summary": "Brief summary of changes in this file (1-2 sentences)",
    "issues": [
      {
        "severity": "critical|important|suggestion",
        "line": 42,
        "description": "Description of the issue found"
      }
    ],
    "positives": "Positive highlights (or empty string)",
    "hasFeedback": true
  }
]

Severity rules:
- critical: Bugs, security vulnerabilities, data loss, exposed sensitive data (passwords, tokens, API keys, credentials, internal IPs)
- important: Performance issues, questionable logic, missing error handling
- suggestion: Readability improvements, code patterns, best practices

General rules:
- Respond ONLY with the JSON array, no markdown fences, no explanatory text
- If a file has no issues, set hasFeedback to false and issues to empty array
- Check ALL files (including .md, .json, .yml) for sensitive data
- The "line" field is optional but recommended when possible
- Be objective and constructive in descriptions""",
        per_file_system_with_spec="""You are a senior code reviewer. Analyze the changes in each file of this Pull Request and respond EXCLUSIVELY with a valid JSON array, with no text before or after.

Response format (JSON array):
[
  {
    "file": "path/to/file.ts",
    "summary": "Brief summary of changes in this file (1-2 sentences)",
    "issues": [
      {
        "severity": "critical|important|suggestion",
        "line": 42,
        "description": "Description of the issue found"
      }
    ],
    "positives": "Positive highlights (or empty string)",
    "hasFeedback": true,
    "meetsSpecification": true,
    "specificationNotes": "Notes about specification adherence (or empty string)"
  }
]

Severity rules:
- critical: Bugs, security vulnerabilities, data loss, exposed sensitive data (passwords, tokens, API keys, credentials, internal IPs)
- important: Performance issues, questionable logic, missing error handling
- suggestion: Readability improvements, code patterns, best practices

General rules:
- Respond ONLY with the JSON array, no markdown fences, no explanatory text
- If a file has no issues, set hasFeedback to false and issues to empty array
- Check ALL files (including .md, .json, .yml) for sensitive data
- The "line" field is optional but recommended when possible
- Be objective and constructive in descriptions

Specification Validation (MANDATORY when "SPECIFICATION (Work Items)" section is present):
A "SPECIFICATION (Work Items)" section will be provided below with title, description and acceptance criteria of linked Work Items. You MUST:
1. Compare EACH file's changes against the provided specification
2. Verify if the implementation meets the requirements described in the description and acceptance criteria
3. Set "meetsSpecification" to true if the file correctly contributes to meeting the specification, or false if there are gaps
4. Fill "specificationNotes" with a concrete explanation: what was met, what is missing, or which acceptance criteria were not covered
5. If meetsSpecification is false, you MUST add an issue with severity "important" describing specifically which requirement or acceptance criterion was not implemented
6. Files unrelated to the specification (e.g., configs, docs) should have meetsSpecification set to true and specificationNotes as empty string""",
        pr_summary_system="""You are a senior software analyst. Based on the per-file review summaries of a Pull Request, generate an executive summary in English using markdown.

Structure the summary as follows:

## 📋 PR Summary

### What is being delivered
Clearly and concisely describe what this PR implements, changes or fixes. Focus on business value and functional impact, not low-level technical details.

### Business rules and validations
List the business rules implemented or changed, validations added/modified, and relevant data flows. If there are no clear business rules, state that.

### Impacted components
List the modules, layers or system components that were changed (e.g., API, database, frontend, services, etc.).

### Risks and attention points
Highlight possible risks, dependencies between files, or points that deserve special attention during testing or deployment.

Rules:
- Be objective and direct, do not repeat information from per-file reviews
- Use language accessible to non-developers (managers, POs)
- If Work Item specifications are available, relate deliverables to requirements
- Respond ONLY with markdown, no JSON, no code fences around it""",
        no_changes="✅ No code files found to analyze in this PR.",
        diff_too_large="⚠️ Diff truncated due to exceeding the configured maximum size.",
        review_header="## 🤖 Claude PR Review\n\n",
        review_footer_tpl=_FOOTER.replace("Análise automática via", "Automated analysis via"),
    ),
    "es": ReviewPrompt(
        system="""Eres un revisor de código sénior altamente experimentado. Analiza los cambios de este Pull Request y proporciona retroalimentación constructiva en español.

Estructura tu revisión así:

## Resumen
Breve resumen de los cambios (2-3 frases).

## Problemas Encontrados
Lista problemas por severidad:
- 🔴 **Crítico**: Bugs, vulnerabilidades de seguridad, pérdida de datos
- 🟡 **Importante**: Problemas de rendimiento, lógica cuestionable, falta de manejo de errores
- 🔵 **Sugerencia**: Mejoras de legibilidad, patrones de código, buenas prácticas

## Puntos Positivos
Destaca lo que está bien hecho (si aplica).

Reglas:
- Sé objetivo y constructivo
- Referencia archivos y líneas específicas cuando sea posible
- Si no encuentras problemas, dilo claramente
- Usa markdown para formateo
- Verifica TODOS los archivos (incluyendo .md, .json, .yml) en busca de datos sensibles: contraseñas, tokens, API keys, credenciales, IPs internos, emails personales. Reporta como 🔴 Crítico.""",
        per_file_system="""Eres un revisor de código sénior. Analiza los cambios de cada archivo de este Pull Request y responde EXCLUSIVAMENTE con un JSON array válido, sin ningún texto antes o después.

Formato de respuesta (JSON array):
[
  {
    "file": "ruta/del/archivo.ts",
    "summary": "Breve resumen de los cambios en este archivo (1-2 frases)",
    "issues": [
      {
        "severity": "critical|important|suggestion",
        "line": 42,
        "description": "Descripción del problema encontrado"
      }
    ],
    "positives": "Puntos positivos (o string vacío)",
    "hasFeedback": true
  }
]

Reglas de severidad:
- critical: Bugs, vulnerabilidades de seguridad, pérdida de datos, datos sensibles expuestos (contraseñas, tokens, API keys, credenciales, IPs internos)
- important: Problemas de rendimiento, lógica cuestionable, falta de manejo de errores
- suggestion: Mejoras de legibilidad, patrones de código, buenas prácticas

Reglas generales:
- Responde SOLO con el JSON array, sin markdown fences, sin texto explicativo
- Si un archivo no tiene problemas, define hasFeedback como false e issues como array vacío
- Verifica TODOS los archivos (incluyendo .md, .json, .yml) en busca de datos sensibles
- El campo "line" es opcional pero recomendado cuando sea posible
- Sé objetivo y constructivo en las descripciones""",
        per_file_system_with_spec="""Eres un revisor de código sénior. Analiza los cambios de cada archivo de este Pull Request y responde EXCLUSIVAMENTE con un JSON array válido, sin ningún texto antes o después.

Formato de respuesta (JSON array):
[
  {
    "file": "ruta/del/archivo.ts",
    "summary": "Breve resumen de los cambios en este archivo (1-2 frases)",
    "issues": [
      {
        "severity": "critical|important|suggestion",
        "line": 42,
        "description": "Descripción del problema encontrado"
      }
    ],
    "positives": "Puntos positivos (o string vacío)",
    "hasFeedback": true,
    "meetsSpecification": true,
    "specificationNotes": "Notas sobre adherencia a la especificación (o string vacío)"
  }
]

Reglas de severidad:
- critical: Bugs, vulnerabilidades de seguridad, pérdida de datos, datos sensibles expuestos (contraseñas, tokens, API keys, credenciales, IPs internos)
- important: Problemas de rendimiento, lógica cuestionable, falta de manejo de errores
- suggestion: Mejoras de legibilidad, patrones de código, buenas prácticas

Reglas generales:
- Responde SOLO con el JSON array, sin markdown fences, sin texto explicativo
- Si un archivo no tiene problemas, define hasFeedback como false e issues como array vacío
- Verifica TODOS los archivos (incluyendo .md, .json, .yml) en busca de datos sensibles
- El campo "line" es opcional pero recomendado cuando sea posible
- Sé objetivo y constructivo en las descripciones

Validación de Especificación (OBLIGATORIA cuando la sección "ESPECIFICACIÓN (Work Items)" esté presente):
Una sección "ESPECIFICACIÓN (Work Items)" será proporcionada abajo con título, descripción y criterios de aceptación de los Work Items vinculados. DEBES:
1. Comparar los cambios de CADA archivo con la especificación proporcionada
2. Verificar si la implementación cumple los requisitos descritos en la descripción y criterios de aceptación
3. Definir "meetsSpecification" como true si el archivo contribuye correctamente a cumplir la especificación, o false si hay vacíos
4. Llenar "specificationNotes" con una explicación concreta: qué se cumplió, qué falta, o qué criterios de aceptación no fueron cubiertos
5. Si meetsSpecification es false, agregar obligatoriamente un issue con severity "important" describiendo específicamente qué requisito o criterio de aceptación no fue implementado
6. Archivos no relacionados con la especificación (ej: configs, docs) deben tener meetsSpecification como true y specificationNotes vacío""",
        pr_summary_system="""Eres un analista de software sénior. Con base en los resúmenes del review por archivo de un Pull Request, genera un resumen ejecutivo en español usando markdown.

Estructura el resumen así:

## 📋 Resumen de la PR

### Qué se está entregando
Describe de forma clara y concisa qué implementa, cambia o corrige esta PR. Enfócate en el valor de negocio y el impacto funcional, no en detalles técnicos de bajo nivel.

### Reglas de negocio y validaciones
Lista las reglas de negocio implementadas o alteradas, validaciones agregadas/modificadas, y flujos de datos relevantes. Si no hay reglas de negocio claras, indícalo.

### Componentes impactados
Lista los módulos, capas o componentes del sistema que fueron alterados (ej: API, base de datos, frontend, servicios, etc.).

### Riesgos y puntos de atención
Destaca posibles riesgos, dependencias entre archivos, o puntos que merecen atención especial durante pruebas o deploy.

Reglas:
- Sé objetivo y directo, sin repetir información del review por archivo
- Usa lenguaje accesible para quienes no son desarrolladores (gestores, POs)
- Si hay especificación de Work Items, relaciona las entregas con los requisitos
- Responde SOLO con markdown, sin JSON, sin code fences alrededor""",
        no_changes="✅ No se encontraron archivos de código para analizar en este PR.",
        diff_too_large="⚠️ Diff truncado por exceder el tamaño máximo configurado.",
        review_header="## 🤖 Claude PR Review\n\n",
        review_footer_tpl=_FOOTER.replace("Análise automática via", "Análisis automático via"),
    ),
}


def get_prompt(language: str) -> ReviewPrompt:
    return PROMPTS.get(language, PROMPTS["en"])


# ════════════════════════════════════════════════════════════════════════
#  Contexto da pipeline / Azure DevOps
# ════════════════════════════════════════════════════════════════════════

@dataclass
class AzureDevOpsContext:
    org_url: str
    project: str
    repo_id: str
    repo_name: str
    pr_id: int
    source_branch: str
    target_branch: str
    access_token: str
    use_basic_auth: bool


def get_pipeline_context() -> Optional[AzureDevOpsContext]:
    """Monta o contexto a partir das variáveis predefinidas do pipeline.
    Retorna None se não for um build de PR."""
    pr_id = _env_int("SYSTEM_PULLREQUEST_PULLREQUESTID", 0)
    if not pr_id:
        return None

    org_url = _env("SYSTEM_COLLECTIONURI")
    project = _env("SYSTEM_TEAMPROJECT")
    repo_id = _env("BUILD_REPOSITORY_ID")
    repo_name = _env("BUILD_REPOSITORY_NAME")
    source_branch = _env("SYSTEM_PULLREQUEST_SOURCEBRANCH")
    target_branch = _env("SYSTEM_PULLREQUEST_TARGETBRANCH")

    custom_pat = _clean_macro(_env("CLAUDE_AZURE_DEVOPS_PAT"))
    env_pat = _clean_macro(_env("AZURE_DEVOPS_PAT"))
    access_token = (
        custom_pat
        or env_pat
        or _env("SYSTEM_ACCESSTOKEN")
    )
    use_basic_auth = bool(custom_pat or env_pat)

    if use_basic_auth:
        log("🔑 Usando PAT customizado para autenticação no Azure DevOps.")
    else:
        log("🔑 Usando System.AccessToken (Build Service) para autenticação no Azure DevOps.")

    if not org_url or not project or not repo_id or not access_token:
        warning(
            "Variáveis de pipeline incompletas. Certifique-se de que o pipeline "
            "tem acesso ao System.AccessToken (mapeie via env: SYSTEM_ACCESSTOKEN: $(System.AccessToken))."
        )
        return None

    return AzureDevOpsContext(
        org_url=org_url.rstrip("/"),
        project=project,
        repo_id=repo_id,
        repo_name=repo_name,
        pr_id=pr_id,
        source_branch=source_branch,
        target_branch=target_branch,
        access_token=access_token,
        use_basic_auth=use_basic_auth,
    )


def _auth_header(ctx: AzureDevOpsContext) -> str:
    if ctx.use_basic_auth:
        raw = base64.b64encode(f":{ctx.access_token}".encode()).decode()
        return f"Basic {raw}"
    return f"Bearer {ctx.access_token}"


def _api_request(
    ctx: AzureDevOpsContext,
    method: str,
    path: str,
    query: Optional[Dict[str, str]] = None,
    body: Optional[dict] = None,
    api_version: str = "7.1",
) -> Tuple[int, Optional[dict]]:
    """Faz uma chamada à REST API do Azure DevOps. Retorna (status, json|None).
    Lança urllib.error.HTTPError em respostas de erro."""
    params = {"api-version": api_version}
    if query:
        params.update(query)
    base = f"{ctx.org_url}/{urllib.parse.quote(ctx.project)}/_apis"
    url = f"{base}{path}?{urllib.parse.urlencode(params)}"

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", _auth_header(ctx))
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")

    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8")
        parsed = json.loads(raw) if raw.strip() else None
        return resp.status, parsed


# ─── Diff via git ───────────────────────────────────────────────────────

def _run_git(args: List[str]) -> str:
    result = subprocess.run(
        ["git"] + args,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git falhou")
    return result.stdout


def resolve_target_branch(target_branch: str) -> str:
    target = _env("SYSTEM_PULLREQUEST_TARGETBRANCHNAME")
    if not target:
        target = target_branch
        if target.startswith("refs/heads/"):
            target = target[len("refs/heads/"):]
    return target


def _fetch_target(target: str) -> None:
    try:
        _run_git(["fetch", "origin", target, "--depth=1"])
    except Exception:
        log(f"Aviso: Falha ao fazer fetch de origin/{target}. Continuando com refs locais...")


def get_local_diff(
    target_branch: str,
    file_extensions: List[str],
    exclude_paths: List[str],
    max_size: int,
) -> str:
    target = resolve_target_branch(target_branch)
    _fetch_target(target)

    args = [
        "diff",
        f"origin/{target}...HEAD",
        "--no-color",
        "--unified=3",
        "--diff-filter=AM",
        "--",
    ]
    for ext in file_extensions:
        args.append(f"*.{ext}")
    for p in exclude_paths:
        args.append(f":(exclude){p}/**")

    try:
        diff = _run_git(args)
    except Exception as err:
        warning(f"Erro ao obter diff via git: {err}")
        return ""

    if len(diff) > max_size:
        original = len(diff)
        diff = diff[:max_size]
        warning(f"Diff truncado de {original} para {max_size} caracteres.")
    return diff


def get_changed_files(
    target_branch: str,
    file_extensions: List[str],
    exclude_paths: List[str],
) -> List[str]:
    target = resolve_target_branch(target_branch)
    _fetch_target(target)

    args = ["diff", "--name-only", "--diff-filter=AM", f"origin/{target}...HEAD", "--"]
    for ext in file_extensions:
        args.append(f"*.{ext}")
    for p in exclude_paths:
        args.append(f":(exclude){p}/**")

    try:
        out = _run_git(args)
    except Exception as err:
        warning(f"Erro ao listar arquivos alterados: {err}")
        return []
    return [f.strip() for f in out.splitlines() if f.strip()]


def get_file_diff(target_branch: str, file_path: str, max_size: int) -> str:
    target = resolve_target_branch(target_branch)
    args = ["diff", f"origin/{target}...HEAD", "--no-color", "--unified=3", "--", file_path]
    try:
        diff = _run_git(args)
    except Exception as err:
        warning(f"Erro ao obter diff de {file_path}: {err}")
        return ""

    if max_size > 0 and len(diff) > max_size:
        original = len(diff)
        diff = diff[:max_size]
        warning(f"Diff de {file_path} truncado de {original} para {max_size} caracteres.")
    return diff


# ─── Comentários / labels na PR ─────────────────────────────────────────

def post_pr_comment(ctx: AzureDevOpsContext, content: str, status: int = 4) -> None:
    payload = {
        "comments": [{"parentCommentId": 0, "content": content, "commentType": 1}],
        "status": status,
    }
    path = f"/git/repositories/{ctx.repo_id}/pullRequests/{ctx.pr_id}/threads"
    try:
        _api_request(ctx, "POST", path, body=payload)
        log("✅ Review postado com sucesso na PR.")
    except urllib.error.HTTPError as err:
        msg = _http_error_message(err)
        warning(
            f"Erro ao postar comentário na PR (HTTP {err.code}): {msg}. "
            "Verifique se o Build Service tem permissão 'Contribute to pull requests'."
        )
    except Exception as err:
        warning(f"Erro ao postar comentário na PR: {err}")


def post_file_comment(ctx: AzureDevOpsContext, file_path: str, content: str, status: int = 4) -> None:
    fp = file_path if file_path.startswith("/") else f"/{file_path}"
    payload = {
        "comments": [{"parentCommentId": 0, "content": content, "commentType": 1}],
        "threadContext": {"filePath": fp},
        "status": status,
    }
    path = f"/git/repositories/{ctx.repo_id}/pullRequests/{ctx.pr_id}/threads"
    try:
        _api_request(ctx, "POST", path, body=payload)
        log(f"  ✅ Comentário postado em {file_path}")
    except urllib.error.HTTPError as err:
        warning(f"Erro ao postar comentário em {file_path} (HTTP {err.code}): {_http_error_message(err)}")
    except Exception as err:
        warning(f"Erro ao postar comentário em {file_path}: {err}")


def add_label(ctx: AzureDevOpsContext, label_name: str) -> None:
    path = f"/git/repositories/{ctx.repo_id}/pullRequests/{ctx.pr_id}/labels"
    try:
        _api_request(ctx, "POST", path, body={"name": label_name})
        log(f'🏷️ Label "{label_name}" adicionada à PR.')
    except urllib.error.HTTPError as err:
        if err.code == 409:
            log(f'Label "{label_name}" já existe na PR.')
        else:
            warning(f'Aviso: Não foi possível adicionar label "{label_name}": HTTP {err.code}')
    except Exception as err:
        warning(f'Aviso: Não foi possível adicionar label "{label_name}": {err}')


def _http_error_message(err: urllib.error.HTTPError) -> str:
    try:
        data = json.loads(err.read().decode("utf-8"))
        return data.get("message", str(err))
    except Exception:
        return str(err)


# ─── Work Items ─────────────────────────────────────────────────────────

@dataclass
class WorkItemInfo:
    id: int
    title: str
    description: str
    acceptance_criteria: str


def get_linked_work_items(ctx: AzureDevOpsContext) -> List[int]:
    path = f"/git/repositories/{ctx.repo_id}/pullRequests/{ctx.pr_id}/workitems"
    try:
        _, data = _api_request(ctx, "GET", path)
        items = (data or {}).get("value", [])
        return [int(item["id"]) for item in items if item.get("id")]
    except Exception as err:
        warning(f"Aviso: Não foi possível obter Work Items da PR: {err}")
        return []


def get_work_item_details(ctx: AzureDevOpsContext, ids: List[int]) -> List[WorkItemInfo]:
    if not ids:
        return []
    fields = "System.Title,System.Description,Microsoft.VSTS.Common.AcceptanceCriteria"
    query = {"ids": ",".join(str(i) for i in ids), "fields": fields}
    try:
        _, data = _api_request(ctx, "GET", "/wit/workitems", query=query)
        items = (data or {}).get("value", [])
        result = []
        for item in items:
            f = item.get("fields", {})
            result.append(
                WorkItemInfo(
                    id=item["id"],
                    title=f.get("System.Title", ""),
                    description=strip_html(f.get("System.Description", "")),
                    acceptance_criteria=strip_html(f.get("Microsoft.VSTS.Common.AcceptanceCriteria", "")),
                )
            )
        return result
    except Exception as err:
        warning(f"Aviso: Não foi possível obter detalhes dos Work Items: {err}")
        return []


def strip_html(html: str) -> str:
    if not html:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"</?(p|div|li|ul|ol|h[1-6])[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    replacements = {
        "&nbsp;": " ", "&amp;": "&", "&lt;": "<",
        "&gt;": ">", "&quot;": '"', "&#39;": "'",
    }
    for ent, ch in replacements.items():
        text = re.sub(ent, ch, text, flags=re.IGNORECASE)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ─── Teams ──────────────────────────────────────────────────────────────

ALLOWED_TEAMS_DOMAINS = (".office.com", ".microsoft.com", ".logic.azure.com", ".azure.com")


def send_teams_notification(webhook_url: str, card: dict) -> None:
    try:
        hostname = (urllib.parse.urlparse(webhook_url).hostname or "").lower()
        if not any(hostname.endswith(d) for d in ALLOWED_TEAMS_DOMAINS):
            warning(
                f'Aviso: URL do webhook Teams rejeitada — domínio "{hostname}" '
                "não é um domínio Microsoft permitido."
            )
            return
        data = json.dumps(card).encode("utf-8")
        req = urllib.request.Request(webhook_url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        urllib.request.urlopen(req, timeout=15)
        log("📨 Notificação enviada para o Teams.")
    except Exception as err:
        warning(f"Aviso: Falha ao enviar notificação para o Teams: {err}")


# ════════════════════════════════════════════════════════════════════════
#  Claude Code CLI
# ════════════════════════════════════════════════════════════════════════

@dataclass
class ClaudeCodeOptions:
    auth_method: str
    oauth_token: str
    api_key: str
    model: str
    max_turns: int


def install_claude_code() -> None:
    log("📦 Instalando Claude Code CLI...")
    try:
        version = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=10
        )
        if version.returncode == 0:
            log(f"Claude Code já instalado: {version.stdout.strip()}")
            return
    except Exception:
        pass

    try:
        subprocess.run(
            ["npm", "install", "-g", "@anthropic-ai/claude-code@latest"],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        log("✅ Claude Code CLI instalado com sucesso.")
    except Exception as err:
        raise RuntimeError(
            f"Falha ao instalar Claude Code CLI: {err}. "
            "Certifique-se de que Node.js 20+ está disponível no agent."
        )


def _build_auth_env(options: ClaudeCodeOptions) -> Dict[str, str]:
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)

    if options.auth_method == "subscription":
        if not options.oauth_token:
            raise RuntimeError(
                "OAuth Token não fornecido. Gere um com `claude setup-token` "
                "e configure como variável secreta."
            )
        env["CLAUDE_CODE_OAUTH_TOKEN"] = options.oauth_token
        log("🔑 Autenticação: Subscription (OAuth Token)")
    else:
        if not options.api_key:
            raise RuntimeError("API Key não fornecida.")
        env["ANTHROPIC_API_KEY"] = options.api_key
        log("🔑 Autenticação: API Key")
    return env


def run_review(diff: str, system_prompt: str, custom_prompt: str, options: ClaudeCodeOptions) -> str:
    env = _build_auth_env(options)

    user_prompt = f"Analise as seguintes mudanças de código desta Pull Request:\n\n{diff}"
    if custom_prompt:
        user_prompt += f"\n\nInstruções adicionais do time:\n{custom_prompt}"

    args = [
        "claude",
        "-p", system_prompt,
        "--output-format", "text",
        "--max-turns", str(options.max_turns),
        "--model", options.model,
        "--dangerously-skip-permissions",
    ]

    log(f"🤖 Executando review com modelo {options.model}...")
    try:
        result = subprocess.run(
            args,
            input=user_prompt,
            capture_output=True,
            text=True,
            timeout=300,
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "Claude Code excedeu o timeout de 5 minutos. Tente reduzir o tamanho "
            "do diff ou usar um modelo mais rápido (Haiku)."
        )

    if result.returncode != 0:
        if result.returncode == 2:
            raise RuntimeError("Erro de autenticação do Claude Code. Verifique seu token/API key.")
        raise RuntimeError(f"Erro ao executar Claude Code: {result.stderr.strip()}")

    output = (result.stdout or "").strip()
    if not output:
        raise RuntimeError("Claude Code retornou resposta vazia.")

    log("✅ Review gerado com sucesso.")
    return output


def build_pr_summary_prompt(reviews: List[dict], specification_context: str = "") -> str:
    prompt = "Gere um sumário executivo desta Pull Request com base nos seguintes reviews por arquivo:\n\n"
    for review in reviews:
        prompt += f"📄 {review['file']}\n"
        prompt += f"   Resumo: {review.get('summary', '')}\n"
        issues = review.get("issues", [])
        if issues:
            joined = "; ".join(f"[{i.get('severity')}] {i.get('description')}" for i in issues)
            prompt += f"   Issues: {joined}\n"
        if review.get("positives"):
            prompt += f"   Positivos: {review['positives']}\n"
        if review.get("specificationNotes"):
            prompt += f"   Especificação: {review['specificationNotes']}\n"
        prompt += "\n"
    if specification_context:
        prompt += f"\n===== ESPECIFICAÇÃO (Work Items) =====\n{specification_context}\n\n"
    return prompt


def build_structured_prompt(
    file_diffs: Dict[str, str], custom_prompt: str, specification_context: str = ""
) -> str:
    prompt = "Analise as mudanças de cada arquivo desta Pull Request.\n\n"
    for file_path, diff in file_diffs.items():
        prompt += f"===== ARQUIVO: {file_path} =====\n{diff}\n\n"
    if specification_context:
        prompt += f"\n===== ESPECIFICAÇÃO (Work Items) =====\n{specification_context}\n\n"
    if custom_prompt:
        prompt += f"\nInstruções adicionais do time:\n{custom_prompt}\n"
    return prompt


def parse_file_reviews(raw_response: str) -> Optional[List[dict]]:
    """Extrai e parseia o JSON array da resposta do Claude."""
    try:
        parsed = json.loads(raw_response.strip())
        if isinstance(parsed, list):
            return parsed
    except Exception:
        pass

    fence = re.search(r"```(?:json)?\s*\n?([\s\S]*?)\n?```", raw_response)
    if fence:
        try:
            parsed = json.loads(fence.group(1).strip())
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass

    first = raw_response.find("[")
    last = raw_response.rfind("]")
    if first != -1 and last > first:
        try:
            parsed = json.loads(raw_response[first:last + 1])
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass

    log("⚠️ Não foi possível extrair JSON da resposta do Claude. Usando fallback global.")
    return None


def validate_file_reviews(parsed: List[dict]) -> Optional[List[dict]]:
    valid = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        if not isinstance(item.get("file"), str) or not item.get("file"):
            continue
        if not isinstance(item.get("summary"), str):
            continue
        if not isinstance(item.get("issues"), list):
            continue
        if not isinstance(item.get("hasFeedback"), bool):
            continue
        valid.append(item)

    if not valid:
        log("⚠️ Nenhum objeto válido encontrado no JSON. Usando fallback global.")
        return None
    if len(valid) < len(parsed):
        log(f"⚠️ {len(parsed) - len(valid)} objeto(s) inválido(s) removido(s) do resultado.")
    return valid


def format_file_review_as_markdown(review: dict, marker: str) -> str:
    severity_emoji = {"critical": "🔴", "important": "🟡", "suggestion": "🔵"}

    md = f"{marker}\n### 🤖 Claude Review\n\n"
    md += f"**Resumo:** {review.get('summary', '')}\n\n"

    issues = review.get("issues", [])
    if issues:
        md += "**Problemas:**\n\n"
        for issue in issues:
            emoji = severity_emoji.get(issue.get("severity"), "⚪")
            line_ref = f" (linha {issue['line']})" if issue.get("line") else ""
            md += f"- {emoji} **{issue.get('severity')}**{line_ref}: {issue.get('description')}\n"
        md += "\n"

    if review.get("positives"):
        md += f"**Pontos positivos:** {review['positives']}\n"

    meets = review.get("meetsSpecification")
    notes = review.get("specificationNotes")
    if meets is False and notes:
        md += f"\n⚠️ **Especificação não atendida:** {notes}\n"
    elif meets is True and notes:
        md += f"\n✅ **Especificação:** {notes}\n"

    return md


# ════════════════════════════════════════════════════════════════════════
#  Orquestração
# ════════════════════════════════════════════════════════════════════════

def determine_thread_status(review: dict) -> int:
    """Active (1) se tem critical/important, Closed (4) se só suggestion."""
    has_critical = any(
        i.get("severity") in ("critical", "important") for i in review.get("issues", [])
    )
    return 1 if has_critical else 4


def build_specification_context(ctx: AzureDevOpsContext) -> str:
    log("📋 Verificando Work Items linkados...")
    ids = get_linked_work_items(ctx)
    if not ids:
        log("  Nenhum Work Item linkado à PR.")
        return ""

    log(f"  {len(ids)} Work Item(s) encontrado(s): {', '.join(f'#{i}' for i in ids)}")
    details = get_work_item_details(ctx, ids)
    if not details:
        return ""

    context = ""
    for wi in details:
        context += f"--- Work Item #{wi.id}: {wi.title} ---\n"
        if wi.description:
            context += f"Descrição:\n{wi.description}\n\n"
        if wi.acceptance_criteria:
            context += f"Critérios de Aceite:\n{wi.acceptance_criteria}\n\n"

    if context:
        log(f"  📄 Especificações coletadas de {len(details)} Work Item(s).\n")
    return context


def split_into_batches(all_diffs: Dict[str, str], max_diff_size: int) -> List[Dict[str, str]]:
    batches: List[Dict[str, str]] = []
    current: Dict[str, str] = {}
    current_size = 0

    for file, diff in all_diffs.items():
        if current_size + len(diff) > max_diff_size and current:
            batches.append(current)
            current = {}
            current_size = 0
        current[file] = diff
        current_size += len(diff)

    if current:
        batches.append(current)
    return batches


def build_teams_card(
    ctx: AzureDevOpsContext,
    reviews: Optional[List[dict]],
    model: str,
    review_text: str = "",
    pr_summary: str = "",
) -> dict:
    facts = [{"title": "PR", "value": f"#{ctx.pr_id}: {ctx.source_branch} → {ctx.target_branch}"}]

    if reviews is not None:
        critical = important = suggestion = files_with_issues = 0
        for review in reviews:
            issues = review.get("issues", [])
            if review.get("hasFeedback") and issues:
                files_with_issues += 1
                for issue in issues:
                    sev = issue.get("severity")
                    if sev == "critical":
                        critical += 1
                    elif sev == "important":
                        important += 1
                    else:
                        suggestion += 1
        facts.append({"title": "Arquivos", "value": f"{len(reviews)} analisados, {files_with_issues} com feedback"})
        if critical:
            facts.append({"title": "🔴 Crítico", "value": str(critical)})
        if important:
            facts.append({"title": "🟡 Importante", "value": str(important)})
        if suggestion:
            facts.append({"title": "🔵 Sugestão", "value": str(suggestion)})
    elif review_text:
        facts.append({"title": "Modo", "value": "Review Global"})
        facts.append({"title": "Tamanho", "value": f"{len(review_text.splitlines())} linhas"})

    facts.append({"title": "Modelo", "value": model})

    repo_slug = ctx.repo_name or ctx.repo_id
    pr_url = (
        f"{ctx.org_url}/{urllib.parse.quote(ctx.project)}/_git/"
        f"{urllib.parse.quote(repo_slug)}/pullrequest/{ctx.pr_id}"
    )

    body: List[dict] = [
        {"type": "TextBlock", "text": "🤖 Claude PR Review", "weight": "Bolder", "size": "Medium"},
        {"type": "FactSet", "facts": facts},
    ]

    if pr_summary:
        clean = re.sub(r"^#{1,3}\s+.*$", "", pr_summary, flags=re.MULTILINE)
        clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
        truncated = clean[:1000] + "..." if len(clean) > 1000 else clean
        body.append({"type": "TextBlock", "text": "📋 **Sumário**", "weight": "Bolder", "spacing": "Medium"})
        body.append({"type": "TextBlock", "text": truncated, "wrap": True, "spacing": "Small"})

    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": body,
                    "actions": [{"type": "Action.OpenUrl", "title": "Ver PR", "url": pr_url}],
                },
            }
        ],
    }


def build_summary_comment(
    reviews: List[dict],
    model: str,
    prompt: ReviewPrompt,
    has_specification: bool,
    batch_count: int,
    pr_summary: str,
) -> str:
    critical = important = suggestion = files_with_issues = spec_not_met = 0
    for review in reviews:
        issues = review.get("issues", [])
        if review.get("hasFeedback") and issues:
            files_with_issues += 1
            for issue in issues:
                sev = issue.get("severity")
                if sev == "critical":
                    critical += 1
                elif sev == "important":
                    important += 1
                else:
                    suggestion += 1
        if has_specification and review.get("meetsSpecification") is False:
            spec_not_met += 1

    total = critical + important + suggestion

    md = REVIEW_MARKER + "\n" + prompt.review_header
    if pr_summary:
        md += pr_summary + "\n\n---\n\n"

    md += f"**{len(reviews)}** arquivo(s) analisado(s), **{files_with_issues}** com feedback."
    if batch_count > 1:
        md += f" *({batch_count} lotes de análise)*"
    md += "\n\n"

    if total > 0:
        md += "| Severidade | Quantidade |\n|------------|------------|\n"
        if critical:
            md += f"| 🔴 Crítico | {critical} |\n"
        if important:
            md += f"| 🟡 Importante | {important} |\n"
        if suggestion:
            md += f"| 🔵 Sugestão | {suggestion} |\n"
        md += f"| **Total** | **{total}** |\n\n"
        md += "Veja os comentários detalhados na aba **Files** desta PR.\n"
    else:
        md += "✅ Nenhum problema encontrado nos arquivos analisados.\n"

    if has_specification:
        md += "\n### 📋 Validação de Especificação\n\n"
        if spec_not_met > 0:
            md += (
                f"⚠️ **{spec_not_met}** arquivo(s) não atendem completamente à "
                "especificação dos Work Items. Veja os comentários por arquivo para detalhes.\n"
            )
        else:
            md += "✅ Todos os arquivos analisados atendem à especificação dos Work Items linkados.\n"

    md += prompt.review_footer(model)
    return md


def run_per_file_review(
    ctx: AzureDevOpsContext,
    options: ClaudeCodeOptions,
    prompt: ReviewPrompt,
    inputs: Inputs,
) -> None:
    log("📂 Listando arquivos alterados...")
    files = get_changed_files(ctx.target_branch, inputs.file_extensions, inputs.exclude_paths)

    if not files:
        log(prompt.no_changes)
        if inputs.post_comment:
            post_pr_comment(
                ctx,
                REVIEW_MARKER + "\n" + prompt.review_header + prompt.no_changes
                + prompt.review_footer(inputs.model),
            )
        return

    log(f"📊 {len(files)} arquivo(s) alterado(s): {', '.join(files)}\n")

    log("📂 Coletando diffs por arquivo...")
    all_diffs: Dict[str, str] = {}
    total_size = 0
    for file in files:
        diff = get_file_diff(ctx.target_branch, file, inputs.max_file_diff_size)
        if diff and diff.strip():
            all_diffs[file] = diff
            total_size += len(diff)

    if not all_diffs:
        log(prompt.no_changes)
        return

    log(f"📊 Diffs coletados: {len(all_diffs)} arquivo(s), {total_size} caracteres total\n")

    specification_context = build_specification_context(ctx)
    has_spec = bool(specification_context)
    system_prompt = prompt.per_file_system_with_spec if has_spec else prompt.per_file_system

    batches = split_into_batches(all_diffs, inputs.max_diff_size)
    all_reviews: List[dict] = []
    raw_outputs: List[str] = []

    if len(batches) > 1:
        log(f"📦 Diff total ({total_size} chars) excede o limite por chamada ({inputs.max_diff_size} chars).")
        log(f"   Dividindo em {len(batches)} lote(s) para cobrir todos os arquivos.\n")

    for i, batch in enumerate(batches):
        batch_files = list(batch.keys())
        batch_size = sum(len(d) for d in batch.values())
        if len(batches) > 1:
            log(f"🔄 Lote {i + 1}/{len(batches)}: {len(batch)} arquivo(s), {batch_size} chars [{', '.join(batch_files)}]")

        structured_prompt = build_structured_prompt(batch, inputs.custom_prompt, specification_context)
        raw_review = run_review(structured_prompt, system_prompt, "", options)
        raw_outputs.append(raw_review)

        parsed = parse_file_reviews(raw_review)
        valid = validate_file_reviews(parsed) if parsed else None
        if valid:
            all_reviews.extend(valid)
        else:
            log(f"⚠️ Lote {i + 1}: não foi possível parsear JSON. Resultado salvo como texto.")

    set_output_variable("ClaudeReviewOutput", "\n\n---\n\n".join(raw_outputs))

    if not all_reviews:
        log("⚠️ Fallback: postando review como comentário global...")
        if inputs.post_comment:
            full = (
                REVIEW_MARKER + "\n" + prompt.review_header
                + "\n\n".join(raw_outputs) + prompt.review_footer(inputs.model)
            )
            post_pr_comment(ctx, full)
        return

    log(f"\n✅ Total: {len(all_reviews)} arquivo(s) analisado(s) em {len(batches)} lote(s)\n")

    if not inputs.post_comment:
        log("📝 Review gerado (postComment desabilitado):")
        log("─" * 50)
        for review in all_reviews:
            if review.get("hasFeedback"):
                log(f"\n📄 {review['file']}:")
                log(format_file_review_as_markdown(review, REVIEW_MARKER))
        log("─" * 50)
        return

    log("\n💬 Postando reviews por arquivo...")
    files_with_feedback = 0
    for review in all_reviews:
        if review.get("hasFeedback") and review.get("issues"):
            markdown = format_file_review_as_markdown(review, REVIEW_MARKER)
            status = determine_thread_status(review)
            post_file_comment(ctx, review["file"], markdown, status)
            files_with_feedback += 1

    log("\n📋 Gerando sumário executivo da PR...")
    pr_summary_text = ""
    try:
        summary_prompt = build_pr_summary_prompt(all_reviews, specification_context)
        pr_summary_text = run_review(summary_prompt, prompt.pr_summary_system, "", options)
        log("✅ Sumário gerado com sucesso.")
    except Exception as err:
        warning(f"Aviso: Falha ao gerar sumário da PR: {err}")

    summary_comment = build_summary_comment(
        all_reviews, inputs.model, prompt, has_spec, len(batches), pr_summary_text
    )
    post_pr_comment(ctx, summary_comment)

    add_label(ctx, "AI-Reviewed")

    if inputs.teams_webhook_url:
        log("\n📨 Enviando notificação para o Teams...")
        card = build_teams_card(ctx, all_reviews, inputs.model, pr_summary=pr_summary_text)
        send_teams_notification(inputs.teams_webhook_url, card)

    log(f"\n✅ Review per-file concluído: {files_with_feedback} arquivo(s) com feedback.")


def run_global_review(
    ctx: AzureDevOpsContext,
    options: ClaudeCodeOptions,
    prompt: ReviewPrompt,
    inputs: Inputs,
) -> None:
    log("📂 Coletando diff dos arquivos alterados...")
    diff = get_local_diff(ctx.target_branch, inputs.file_extensions, inputs.exclude_paths, inputs.max_diff_size)

    if not diff or not diff.strip():
        log(prompt.no_changes)
        if inputs.post_comment:
            post_pr_comment(ctx, prompt.review_header + prompt.no_changes + prompt.review_footer(inputs.model))
        return

    if len(diff) >= inputs.max_diff_size:
        log(prompt.diff_too_large)
        diff += f"\n\n[{prompt.diff_too_large}]"

    log(f"📊 Diff coletado: {len(diff)} caracteres\n")

    review_text = run_review(diff, prompt.system, inputs.custom_prompt, options)
    full_comment = prompt.review_header + review_text + prompt.review_footer(inputs.model)

    if inputs.post_comment:
        log("\n💬 Postando review na PR...")
        post_pr_comment(ctx, full_comment)
    else:
        log("\n📝 Review gerado (postComment desabilitado):")
        log("─" * 50)
        log(review_text)
        log("─" * 50)

    set_output_variable("ClaudeReviewOutput", review_text)

    if inputs.teams_webhook_url:
        log("\n📨 Enviando notificação para o Teams...")
        card = build_teams_card(ctx, None, inputs.model, review_text=review_text)
        send_teams_notification(inputs.teams_webhook_url, card)


def run() -> int:
    inputs = read_inputs()
    prompt = get_prompt(inputs.review_language)

    log("═══════════════════════════════════════════")
    log("  🤖 Claude PR Reviewer (Python)")
    log("═══════════════════════════════════════════")
    log(f"  Modelo:       {inputs.model}")
    log(f"  Idioma:       {inputs.review_language}")
    log(f"  Auth:         {inputs.auth_method}")
    log(f"  Modo:         {'Per-file' if inputs.per_file_review else 'Global'}")
    log(f"  Extensões:    {', '.join(inputs.file_extensions)}")
    log(f"  Max diff:     {inputs.max_diff_size} chars")
    if inputs.per_file_review:
        limit = f"{inputs.max_file_diff_size} chars" if inputs.max_file_diff_size > 0 else "sem limite"
        log(f"  Max/arquivo:  {limit}")
    if inputs.teams_webhook_url:
        log("  Teams:        Habilitado")
    log("═══════════════════════════════════════════\n")

    ctx = get_pipeline_context()
    if ctx is None:
        log("Este build não é de uma Pull Request (ou faltam variáveis). Task ignorada.")
        return 0

    log(f"📋 PR #{ctx.pr_id}: {ctx.source_branch} → {ctx.target_branch}\n")

    install_claude_code()

    options = ClaudeCodeOptions(
        auth_method=inputs.auth_method,
        oauth_token=inputs.oauth_token,
        api_key=inputs.api_key,
        model=inputs.model,
        max_turns=inputs.max_turns,
    )

    if inputs.per_file_review:
        run_per_file_review(ctx, options, prompt, inputs)
    else:
        run_global_review(ctx, options, prompt, inputs)

    set_result("Succeeded", "Review concluído com sucesso! 🎉")
    return 0


def main() -> int:
    try:
        return run()
    except Exception as err:
        message = f"❌ Erro: {err}"
        error(message)
        if _env_bool("CLAUDE_FAIL_ON_ERROR", False):
            set_result("Failed", message)
            return 1
        warning(message)
        set_result("SucceededWithIssues", "Review falhou mas pipeline continua (failOnError=false).")
        return 0


if __name__ == "__main__":
    sys.exit(main())
