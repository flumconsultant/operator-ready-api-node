# Modo MCP: datos solo con el MCP de n8n

Este modo se usa cuando no hay API key de n8n. Cada ejecución que se lee pasa por el contexto de Claude, así que conviene una muestra corta: 10 a 20 ejecuciones por workflow.

## 1. Descubrir los workflows con IA

1. Llama a `search_workflows` con `limit: 200`.
2. Por cada workflow, llama a `get_workflow_details`. Se queda en la lista si tiene algún nodo cuyo `type` contenga `n8n-nodes-langchain`, o si es un nodo app de IA (`openAi`, `anthropic`, `googleGemini`, `mistralAi`, `perplexity`).
3. Anota de cada nodo relevante:
   - **Modelos** (`lmChat*`, `embeddings*`, nodos app): `model` (el `value` si viene como `{__rl, value}`, o `modelName`), `maxTokens` (`options.maxTokensToSample`, `options.maxTokens` u `options.maxOutputTokens`) y `promptCaching` (`options.promptCaching`).
   - **Agentes o cadenas** (`agent`, `chainLlm`...): largo del System Message en caracteres (`systemPromptChars`) y número de herramientas conectadas (`tools`). Si el System Message usa `$now`, `$today` u otra fecha/hora que cambia en cada ejecución, marca `"promptDinamico": true`: rompe el prompt caching entre mensajes.
   - **Memoria** (`memoryBufferWindow`...): `contextWindowLength`.
   - **Vector store**: `topK` o `limit`.
   - **Disparador:** `schedule`, `chat`, `webhook` o el que corresponda.

## 2. Volumen mensual

Llama a `search_workflow_executions` con `workflowId` y `startedAfter` = hoy − 30 días, `limit: 200`, y sigue `nextCursor` hasta contar todas. Anota el total en `volumen` (ejecuciones en 30 días). Si el workflow tiene menos de 30 días, indícalo con `diasVolumen` o con el conteo real entre la primera ejecución y hoy.

## 3. Tokens de cada llamada

1. Llama a `search_workflow_executions` con `workflowId` y `limit` = N para obtener las últimas N ejecuciones.
2. Para cada ejecución, llama a `get_workflow_execution` con `includeData: true`, `truncateData: 1` y `nodeNames` = los nodos de modelo, más las herramientas (`tool*`, `toolWorkflow`, vector stores) si quieres medir sus salidas.
3. En `data.resultData.runData[<nodo>]`, cada elemento de la lista es una llamada:
   - **Tokens:** `data.ai_languageModel[0][0].json.tokenUsage` con `promptTokens` (entrada) y `completionTokens` (salida). Si en su lugar aparece `tokenUsageEstimate`, son tokens estimados.
   - **Respaldo y modelo:** `metadata.tracing` tiene `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.request.model` y `gen_ai.provider.name`.
   - **Opciones de la llamada:** `inputOverride.ai_languageModel[0][0].json.options` trae `model` y `max_tokens`. Si `anthropic_api_url` contiene `n8n.io`, la llamada va por el gateway de créditos de n8n (`gateway: true`).
   - **Herramientas:** en los runs con `data.ai_tool`, estima los tokens devueltos como caracteres del JSON ÷ 4.
4. No sumes los `llm.tokens.*` del nodo agente: solo repiten la última llamada.
5. Si la ejecución falló antes del nodo de IA, inclúyela en `executions` sin `calls`.

## 4. Formato `records.json`

```json
{
  "instancia": "https://mi-n8n.com",
  "diasVolumen": 30,
  "workflows": [
    {"id": "qZBu...", "name": "Agente de citas", "active": true, "trigger": "chat",
     "nodes": [
       {"name": "Claude", "type": "@n8n/n8n-nodes-langchain.lmChatAnthropic", "model": "claude-sonnet-5", "maxTokens": 2048, "promptCaching": ""},
       {"name": "Agente", "type": "@n8n/n8n-nodes-langchain.agent", "systemPromptChars": 3900, "tools": 7, "promptDinamico": true},
       {"name": "Memoria", "type": "@n8n/n8n-nodes-langchain.memoryBufferWindow", "contextWindowLength": 10}
     ]}
  ],
  "executions": [
    {"id": "4", "workflowId": "qZBu...", "status": "success", "startedAt": "2026-12-08T00:33:12Z"}
  ],
  "calls": [
    {"executionId": "4", "workflowId": "qZBu...", "node": "Claude", "nodeType": "lmChatAnthropic",
     "model": "claude-sonnet-5", "input": 4424, "output": 166, "cacheRead": 0, "maxTokens": 2048,
     "gateway": true, "parent": "Agente", "systemPromptChars": 3900, "estimated": false}
  ],
  "toolRuns": [
    {"executionId": "4", "workflowId": "qZBu...", "node": "Agendar Cita", "outputTokensEst": 260}
  ],
  "volumen": {"qZBu...": 420}
}
```

- Escribe una entrada en `calls` por cada run del nodo de modelo, en el orden en que ocurrieron. El orden sirve para detectar el contexto que crece dentro de un bucle de agente.
- Para embeddings usa `"kind": "embedding"` y estima `input` como caracteres del texto vectorizado ÷ 4, con `"estimated": true`.
- No copies textos de prompts ni datos de clientes al archivo: solo métricas.

Después ejecuta:

```bash
python3 scripts/n8n_finops.py analyze --records records.json --out <salidas>/finops.xlsx --n <N> --instancia "<LINK>"
```
