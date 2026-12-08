# Catálogo de oportunidades

Abreviaturas de esta tabla:
- **f**: factor mensual (ejecuciones/mes ÷ ejecuciones de la muestra).
- **pin / pout**: precio de entrada / salida en USD por millón de tokens (MTok).

Prioridad: Alta desde USD 10/mes de ahorro (`--umbral-alta`), Media desde USD 1/mes (`--umbral-media`) y Baja por debajo. "Info" no tiene ahorro directo.

El total del reporte usa el **ahorro incremental**. Por cada nodo se aplican las mejoras en cadena, de mayor a menor ahorro: cada una ahorra sobre lo que quedó después de la anterior.

| Categoría | Se detecta cuando | Ahorro estimado | Cambio en n8n |
|---|---|---|---|
| **Prompt caching** | Anthropic, sin caché activo, prefijo estable (80% del prompt más chico) ≥ mínimo cacheable del modelo y 2 o más llamadas | Lecturas × prefijo × (pin − precio de lectura de caché) − escrituras × prefijo × (precio de escritura − pin), × f. Escrituras: una por ejecución, o una sola si las ejecuciones se separan menos de 5 min | `lmChatAnthropic` → `options.promptCaching = "5m"` (`"1h"` si las llamadas se separan entre 5 y 60 min). OpenAI y Gemini cachean solos: con OpenAI, `options.promptCacheKey` estable ayuda |
| **Prompt caching sin verificar** | Anthropic, nodo con `promptCaching` configurado, pero ninguna llamada de la muestra reporta tokens leídos de caché (n8n no siempre expone `cache_read_input_tokens`, y por el gateway de créditos el descuento puede no aplicarse) | El mismo cálculo que Prompt caching: es el ahorro si el caché realmente se aplica. Mientras no se confirme, el costo de hoy se cuenta a precio completo | No hay que cambiar nada en el nodo: verificar en la consola de Anthropic (con credencial propia) o comparando el consumo de créditos de n8n. Si no se aplica, usar una credencial propia de Anthropic |
| **Contexto creciente** | En una ejecución con 3 o más llamadas, la última tiene más del doble de entrada que la primera (bucle de agente o RAG) | 40% de los tokens re-enviados × pin × f | En herramientas: Set/Edit Fields para devolver solo lo necesario. En vector stores: `topK`/`limit` = 3-4. En el agente: `options.maxIterations`. Unir herramientas que siempre se llaman juntas |
| **Prompt base largo** | La llamada más chica supera 3.000 tokens (`--umbral-prompt-base`) | 30% del prompt base × llamadas × pin × f | Condensar el System Message (`options.systemMessage` del agente, `messages` de chainLlm) y las descripciones de herramientas; desconectar herramientas poco usadas |
| **Migrar a modelo sucesor** | `precios.json` define `sucesor` con precio menor, o con caché más barata | (costo actual − costo con precios del sucesor) × f | Parámetro `model` del nodo (`{__rl:true, mode:"list", value:"<id>"}`). Para Gemini: `modelName = "models/<id>"` |
| **Modelo sobredimensionado** | Salida promedio < 300 tokens (`--umbral-salida-simple`) y ≤ 2 llamadas por ejecución, o el padre es un clasificador o extractor | Diferencia de precio con la `alternativa`, × f | Igual que el anterior, o un nodo **Model Selector** que use el modelo barato en casos simples. Exige prueba de calidad con 20 casos |
| **Salida sin tope ajustado** | `max_tokens` sin definir o más de 4 veces el p95 real | 0 (protección contra respuestas desbocadas) | Anthropic `options.maxTokensToSample`, OpenAI `options.maxTokens`, Gemini `options.maxOutputTokens` = max(1024, 2 × p95) |
| **Salida extensa** | Más del 60% del costo es salida y la salida promedio supera 800 tokens | 25% del costo de salida × f | Límite de extensión o formato fijo en el prompt. Con razonamiento: `options.effort = "low"` (Anthropic) u `options.reasoningEffort = "low"` (OpenAI) |
| **Gasto en ejecuciones fallidas** | Llamadas dentro de ejecuciones con estado `error` o `crashed` | Costo de esas llamadas × f | Corregir el error; validar con IF/Filter antes del nodo de IA; `retryOnFail` con un máximo de 2 intentos |
| **Batch API** | Workflow programado, Anthropic u OpenAI, costo ≥ USD 1/mes | 50% del costo mensual del nodo | Rediseño: HTTP Request a la Batch API + Wait + consulta de resultados (esfuerzo alto) |
| **Facturación vía créditos n8n** | `anthropic_api_url` o `baseURL` apuntan a `n8n.io` | Info | Credencial propia del proveedor si el volumen es alto |
| **Memoria con ventana grande** | `contextWindowLength` > 10 (`--umbral-memoria`) | Por medir | `contextWindowLength = 6` |
| **RAG: demasiados fragmentos** | Vector store con `topK`/`limit` > 5 | Por medir | `topK`/`limit = 4`; chunks de 500 a 800 caracteres |
| **Reingesta de documentos** | Flujo con Default Data Loader que corre más de 4 veces al mes | Por medir | Filtrar por hash o fecha de modificación antes de vectorizar |
| **Herramienta con salida pesada** | Una herramienta devuelve en promedio 1.500 tokens o más (`--umbral-herramienta`) | Por medir | Set/Edit Fields tras la herramienta, o limitar los campos devueltos |
| **Precio faltante** | El modelo no está en la tabla de precios | — | Completar `precios.json` o la pestaña Precios |

## Cuidados al aplicar

- **Cambios en el workflow:** cambia un parámetro a la vez, valida y guarda. Si el workflow está activo en producción, prueba primero en una copia.
- **Prompt caching:** no cambia las respuestas. Solo rinde si el prefijo (sistema + herramientas) es idéntico byte a byte entre llamadas. Una fecha u hora dentro del System Message (por ejemplo `{{ $now }}`) rompe el caché, así que conviene moverla al mensaje del usuario o al final del prompt.
- **Cambio de modelo:** compara 10 a 20 casos reales antes y después; la calidad es responsabilidad del usuario.
- **max_tokens:** con razonamiento activo (thinking/effort), el razonamiento cuenta dentro del tope. Un tope bajo puede cortar respuestas.
- **Medir el resultado:** vuelve a correr la skill 1 o 2 semanas después y compara la proyección mensual.
