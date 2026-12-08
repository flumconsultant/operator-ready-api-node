---
name: finops-n8n-tokens
description: "FinOps de IA para n8n. Pide el link de una instancia de n8n, se conecta por MCP (y por la API REST si hay API key), revisa los workflows que usan modelos de IA y sus ejecuciones, calcula tokens de entrada y salida y su costo en USD y PEN por workflow, nodo y modelo, proyecta el gasto mensual, detecta oportunidades de eficiencia de tokens (prompt caching, contexto que crece en bucles de agente, prompts largos, modelo sobredimensionado o sucesor más barato, salidas sin tope, Batch API, memoria y RAG, gasto en ejecuciones fallidas) y entrega todo en un Excel y en una página resumen (HTML) que muestra cuánto cuesta hoy, cuánto costaría con los cambios propuestos y el caso de valor a 12 meses, con detalle técnico editable. Luego propone los cambios concretos en los nodos y los aplica solo con aprobación. Úsala cuando pidan costos o consumo de tokens en n8n, FinOps de IA, auditar o reducir el gasto de IA de workflows, 'cuánto me cuesta este agente', 'optimizar tokens', o 'revisa mi n8n y dime dónde ahorrar'."
argument-hint: "[link de la instancia n8n] [N ejecuciones]"
metadata:
  version: "1.2.1"
---

# FinOps de tokens para n8n

Analiza el gasto de IA de una instancia de n8n y entrega un Excel con costos, proyección mensual y oportunidades de ahorro, cada una con el cambio exacto a hacer en el nodo. El cálculo lo hace `scripts/n8n_finops.py`, así que los números salen del script y no de estimaciones de Claude.

Archivos de la skill:
- `scripts/n8n_finops.py`: `fetch` descarga los datos por la API REST; `analyze` calcula y genera el Excel y un `*_resumen.json`.
- `references/precios.json`: precios por modelo (USD/MTok) y tipo de cambio USD→PEN.
- `references/modo-mcp.md`: cómo armar los datos solo con el MCP de n8n (formato `records.json`).
- `references/oportunidades.md`: qué detecta cada regla, cómo se estima el ahorro y cómo aplicar cada cambio en n8n.
- `assets/calculadora.html`: plantilla de la página resumen (hoy, con los cambios, caso de valor a 12 meses). `analyze` la llena con las métricas del análisis y la guarda como `*_calculadora.html`.

Requisitos: Python 3.9+ con `openpyxl`. LibreOffice es opcional: si está instalado, el Excel se guarda con los valores ya calculados.

## Paso 1: Preguntar antes de empezar

Usa AskUserQuestion. Si el usuario ya respondió algo en su mensaje, no lo vuelvas a preguntar.

1. **Link de la instancia de n8n.** Sirve cualquier URL del editor, por ejemplo `https://mi-n8n.com/home/workflows`. Es obligatorio.
2. **Cuántas ejecuciones analizar por workflow.** Por defecto 50 con la API REST y 15 solo con MCP. En modo MCP cada ejecución pasa por el contexto de Claude, y eso también cuesta tokens.
3. **Alcance.** Todos los workflows con IA (por defecto), solo los activos o uno en particular.
4. **Tipo de cambio USD→PEN.** Por defecto el de `precios.json`. Queda editable en la pestaña Precios del Excel.

El volumen mensual no se pregunta aquí. Solo se pregunta en el Paso 4 si el script no logra deducirlo.

## Paso 2: Conectarse a la instancia indicada

Primero comprueba que las herramientas MCP de n8n (`mcp__n8n__*` o similares) apunten a la instancia del link. El MCP no expone su URL, así que verifícalo así:
- Si la API REST responde (Paso 3), compara los IDs de `search_workflows` del MCP con los de la API.
- Si la API no responde, muestra al usuario 3 a 5 nombres de workflows que devuelve el MCP y pregúntale si son de esa instancia.

Si no hay MCP de n8n o apunta a otra instancia, explica cómo conectarlo y detente hasta que esté listo, salvo que la API REST funcione:
- En n8n: **Settings → Instance-level MCP** (en algunas versiones se llama "MCP Access"). Activa el acceso, elige los workflows disponibles y copia la URL del servidor (`https://<host>/mcp-server/http`) y el token.
- En Claude (claude.ai / Cowork): **Settings → Connectors → Add custom connector** con esa URL. En Claude Code: `claude mcp add --transport http n8n https://<host>/mcp-server/http --header "Authorization: Bearer <token>"`.

El MCP sirve para descubrir workflows, verificar resultados y aplicar los cambios del Paso 6.

## Paso 3: Obtener los datos

**Opción A, API REST (recomendada).** No consume contexto y aguanta muestras grandes. Necesita una API key de n8n (**Settings → n8n API → Create API key**) en la variable `N8N_API_KEY`. Nunca pidas que la peguen en el chat: si el entorno tiene un gestor de credenciales, úsalo; si no, pide que la exporten en su terminal.

```bash
python3 scripts/n8n_finops.py fetch --url "<LINK>" --n 50 --out <carpeta_trabajo>/raw
```

`fetch` descarga los workflows no archivados que tienen nodos de IA (`--include-archived` incluye también los archivados y `--workflow-ids a,b` filtra). Para cada uno guarda las últimas N ejecuciones con datos y el número de ejecuciones de los últimos 30 días, que es la base del volumen mensual. Si devuelve 401, falta la API key o la API pública está desactivada: pasa a la Opción B.

**Opción B, solo MCP.** Sigue `references/modo-mcp.md`: arma un `records.json` compacto con los tokens de cada llamada. Si el cliente guarda en un archivo el resultado de `get_workflow_execution`, copia esos JSON a una carpeta y pásala con `--raw-dir`, que el script lee ese formato directamente.

## Paso 4: Precios, volumen y análisis

1. Revisa los modelos que usa la instancia. Si alguno es de OpenAI o Google (marcados `verificado: false`) y tienes búsqueda web, confirma su precio. Si cambió, crea una copia de `precios.json` en la carpeta de trabajo, corrígela y pásala con `--precios`. Si un modelo no está en la tabla, añádelo a la copia; si no lo encuentras, déjalo y avisa: el script lo marca como "Precio faltante".
2. Ejecuta el análisis. Guarda el Excel donde el usuario pueda abrirlo, por ejemplo en su carpeta de trabajo o de salidas:

```bash
python3 scripts/n8n_finops.py analyze --raw-dir <carpeta_trabajo>/raw \
  --out <salidas>/finops-n8n-<host>-<AAAA-MM-DD>.xlsx --n 50 [--tipo-cambio 3.75] [--precios <copia>]
# modo MCP: --records <carpeta_trabajo>/records.json --instancia "<LINK>"
```

3. Si la salida dice `AVISO volumen mensual desconocido`, pregunta al usuario cuántas veces al mes se usará la IA de esos workflows (en un chat, conversaciones al mes; el script lo aplica a las ejecuciones de la muestra que llamaron al modelo) y vuelve a correr con `--ejecuciones-mes <WFID>=<n>`, o `--ejecuciones-mes <n>` para todos. Es habitual en workflows nuevos o en pruebas manuales. El volumen sale, en este orden, de:
   - el conteo real si hay 20 ejecuciones o más,
   - la regla del Schedule Trigger,
   - el ritmo de la muestra.

## Paso 5: Presentar el resultado

Lee `*_resumen.json` y responde en el idioma del usuario de forma breve:
- **Cifras clave:** tokens de entrada y salida, costo de la muestra, proyección mensual en USD y PEN, y ahorro potencial en USD/mes y como % del gasto. El total de ahorro usa el **ahorro incremental**: las mejoras sobre un mismo nodo se combinan sin sumarse dos veces.
- **Las 3 a 5 oportunidades principales:** workflow/nodo, hallazgo con números, cambio concreto y ahorro mensual.
- **Advertencias:** muestra pequeña, volumen supuesto, precios sin verificar, facturación por créditos del gateway de n8n. En chats, si las pruebas fueron de un solo mensaje, avisa que la memoria encarece las conversaciones largas y sugiere probar 3 a 8 mensajes en la página resumen. Si el nodo tiene prompt caching activado pero el análisis lo marca "sin verificar", dilo: el costo de hoy está a precio completo y el ahorro del caché depende de confirmarlo. Si alguna herramienta falló en la muestra (por ejemplo, un vector store con credencial inválida), avisa que el costo real será mayor cuando devuelva resultados.
- **La página resumen, renderizada.** `analyze` genera `*_calculadora.html` (salvo con `--sin-calculadora`): una sola página sin dependencias que se lee de arriba abajo en tres bloques. Muéstrala para que el usuario la use en ese momento:
  - Si tienes una herramienta para publicar páginas o artifacts (por ejemplo `publish_files` del conector de artifacts de Claude), publica el archivo tal cual y da el link.
  - En claude.ai o Cowork sin esa herramienta, muéstralo como artifact HTML con el contenido del archivo.
  - Si no, entrégalo como archivo para abrir en el navegador.

  Qué contiene:
  1. **Titular y Supuestos.** "<workflow> cuesta USD X al mes y puede bajar a USD Y", con el ahorro a 12 meses y el recupero. El usuario solo ajusta conversaciones al mes, mensajes por conversación y tipo de cambio. Debajo, Hoy / Con los cambios / Ahorro en 12 meses y dos barras apiladas por componente (prompt fijo, herramientas, salida, caché).
  2. **Hoy: de dónde viene el costo.** Frases cortas con los números que explican el gasto (llamadas por mensaje, tokens por llamada, peso del prompt fijo y de la salida, memoria, créditos de n8n) y una tabla por componente, hoy frente a con cambios.
  3. **Con los cambios propuestos.** Un interruptor por cambio (modelo sucesor, modelo más barato, prompt caching, prompt estable, prompt más corto, tope de salida, memoria), cada uno con lo que hay que tocar en n8n y su ahorro incremental, sin contarlo dos veces. Los riesgosos (modelo más barato) arrancan apagados.
  4. **Caso de valor a 12 meses.** Gasto a 12 meses hoy y con cambios, ahorro en USD y PEN, inversión (horas × costo por hora), ROI, recupero, gráfico de ahorro acumulado frente a la inversión, tabla mes a mes con crecimiento mensual opcional y botón para copiar el caso como texto.
  5. **Detalle técnico (plegado).** Tokens por nodo (llamadas, fijo, bucle, salida, modelo), historial y ventana de memoria, costo por nodo, llamadas de la muestra y precios, todo editable. Con 1 mensaje por conversación y sin cambios, "Hoy" coincide con el Excel.

- **El Excel**, entregado como archivo. Sus pestañas son Resumen, Oportunidades, Por workflow, Por nodo y modelo, Detalle llamadas, Herramientas, Precios y Metodología. Los costos son fórmulas que dependen de Precios, así que cambiar un precio o el tipo de cambio recalcula todo.

No presentes los ahorros como garantizados: son estimaciones por regla (ver `references/oportunidades.md`).

## Paso 6: Proponer y aplicar cambios (solo con aprobación)

1. Pregunta con AskUserQuestion (`multiSelect`) qué oportunidades aplicar. Ofrece primero las de esfuerzo bajo con un cambio de parámetro concreto: prompt caching, tope de salida, modelo sucesor, ventana de memoria, topK. Las de esfuerzo medio o alto se dejan como recomendación.
2. Para cada una aprobada:
   - Sigue las instrucciones del propio servidor MCP de n8n: `get_user_preferences`, `get_workflow_details` y, para editar, su referencia del SDK.
   - Cambia **solo** el parámetro indicado en la columna "Cambio concreto en n8n". `references/oportunidades.md` tiene la ruta exacta de cada parámetro.
   - Valida el workflow y guárdalo.
   - No publiques ni actives workflows sin un "sí" explícito.
   - Si el workflow está en producción, sugiere probar antes en una copia.
3. Si el cambio es de modelo (sucesor o alternativa barata), pide primero una prueba con casos reales.
4. Al terminar, resume qué cambió y en qué nodos. Recomienda volver a correr el análisis en 1 o 2 semanas para medir el ahorro real.
5. Si piden medir los cambios y no hay ejecuciones nuevas desde que se guardaron, ofrece (con AskUserQuestion) correr 3 a 5 pruebas con `execute_workflow` en modo `manual` y mensajes que no disparen acciones irreversibles. Cada ejecución por MCP abre una sesión de chat nueva, así que las pruebas son de un solo mensaje. Guarda el análisis aparte (`*_post-cambios.xlsx`) y compáralo con el anterior.

## Reglas

- No inventes cifras: todo número sale del script o de las ejecuciones.
- Si la muestra no tiene llamadas a modelos (por ejemplo, el nodo de IA no se ejecutó), dilo y sugiere más ejecuciones o un workflow con uso real.
- Tokens de razonamiento: n8n los cuenta dentro de la salida. Si la salida es alta con texto corto, menciona bajar el `effort`.
- No muestres API keys, tokens ni datos personales de clientes que aparezcan en las ejecuciones. En el reporte solo van métricas.
