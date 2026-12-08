#!/usr/bin/env python3
"""FinOps de tokens para n8n: costos de entrada/salida por workflow, nodo y modelo,
detección de oportunidades de eficiencia y reporte en Excel.

Subcomandos
  fetch    Descarga workflows con IA y sus últimas N ejecuciones por la API REST de n8n.
  analyze  Calcula costos y oportunidades y genera el Excel (+ resumen JSON).

Entradas de analyze (se pueden combinar):
  --raw-dir DIR     JSON crudos: ejecuciones (formato API REST o MCP get_workflow_execution)
                    y workflows (API REST o MCP get_workflow_details). Lo genera `fetch`.
  --records FILE    JSON compacto armado a mano desde el MCP (ver references/modo-mcp.md).

Solo usa la librería estándar + openpyxl.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PRICES = os.path.join(HERE, "..", "references", "precios.json")

# ----------------------------------------------------------------------------
# Tipos de nodo
# ----------------------------------------------------------------------------
LLM_PROVIDER_BY_TYPE = {
    "lmChatAnthropic": "anthropic", "anthropic": "anthropic",
    "lmChatOpenAi": "openai", "lmOpenAi": "openai", "openAi": "openai", "lmChatAzureOpenAi": "azure-openai",
    "lmChatGoogleGemini": "google", "googleGemini": "google", "lmChatGoogleVertex": "google",
    "lmChatMistralCloud": "mistral", "lmChatGroq": "groq", "lmChatDeepSeek": "deepseek",
    "lmChatOpenRouter": "openrouter", "lmChatOllama": "ollama", "lmOllama": "ollama",
    "lmChatAwsBedrock": "bedrock", "lmChatXAiGrok": "xai", "lmChatVercelAiGateway": "vercel",
    "embeddingsOpenAi": "openai", "embeddingsGoogleGemini": "google", "embeddingsAzureOpenAi": "azure-openai",
    "embeddingsMistralCloud": "mistral", "embeddingsCohere": "cohere", "embeddingsOllama": "ollama",
    "embeddingsGoogleVertex": "google", "embeddingsAwsBedrock": "bedrock",
}
AI_APP_NODES = {"openAi", "anthropic", "googleGemini", "mistralAi", "perplexity", "deepSeek"}
AGENT_TYPES = {"agent", "agentTool", "chainLlm", "chainRetrievalQa", "chainSummarization", "textClassifier",
               "informationExtractor", "sentimentAnalysis", "openAiAssistant"}
SIMPLE_TASK_TYPES = {"textClassifier", "sentimentAnalysis", "informationExtractor"}
MEMORY_TYPES = {"memoryBufferWindow", "memoryPostgresChat", "memoryRedisChat", "memoryMongoDbChat",
                "memoryXata", "memoryZep", "memoryMotorhead"}
FREE_PROVIDERS = {"ollama"}


def short_type(t: str) -> str:
    return (t or "").split(".")[-1]


def is_ai_node(t: str) -> bool:
    s = short_type(t)
    return ("langchain" in (t or "")) or s in AI_APP_NODES


# ----------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------
def est_tokens(chars: int) -> int:
    return int(math.ceil(chars / 4.0)) if chars else 0


def parse_ts(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return dt.datetime.fromtimestamp(v / 1000.0, tz=dt.timezone.utc)
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def p95(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return 0
    k = max(0, int(math.ceil(0.95 * len(vals))) - 1)
    return vals[k]


def strip_paired(obj):
    """Quita pairedItem/metadata para medir el tamaño real que ve el modelo."""
    if isinstance(obj, dict):
        return {k: strip_paired(v) for k, v in obj.items() if k not in ("pairedItem", "binary")}
    if isinstance(obj, list):
        return [strip_paired(v) for v in obj]
    return obj


def model_from_param(p):
    if isinstance(p, dict):
        return p.get("value") or p.get("cachedResultName")
    return p


def normalize_model(m: str | None) -> str:
    if not m:
        return ""
    s = str(m).strip().lower()
    s = re.sub(r"^(models/|anthropic/|openai/|google/|us\.anthropic\.|global\.anthropic\.|anthropic\.)", "", s)
    s = re.sub(r"@.*$", "", s)
    s = re.sub(r"-(20\d{6}|latest)$", "", s)
    s = s.replace("_", "-")
    return s


def match_price_key(model: str, prices: dict) -> str:
    m = normalize_model(model)
    if not m:
        return ""
    if m in prices:
        return m
    # sin sufijo -preview/-exp/fecha, o el prefijo más largo
    base = re.sub(r"-(preview|exp)(-\d+)*$", "", m)
    base = re.sub(r"-\d{2}-\d{2}$", "", base)
    if base in prices:
        return base
    best = ""
    for k in prices:
        if (m.startswith(k + "-") or base.startswith(k + "-") or m == k) and len(k) > len(best):
            best = k
    return best


def guess_provider(model: str) -> str:
    m = normalize_model(model)
    if m.startswith("claude"):
        return "anthropic"
    if m.startswith(("gpt", "o1", "o3", "o4", "text-embedding", "chatgpt")):
        return "openai"
    if m.startswith(("gemini", "gemma", "text-embedding-004")):
        return "google"
    return ""


# ----------------------------------------------------------------------------
# fetch: API REST de n8n
# ----------------------------------------------------------------------------
class N8nApi:
    def __init__(self, url: str, api_key: str | None):
        parsed = urllib.parse.urlparse(url if "://" in url else "https://" + url)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.base = self.origin + "/api/v1"
        self.api_key = api_key

    def get(self, path, params=None):
        q = ("?" + urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})) if params else ""
        req = urllib.request.Request(self.base + path + q, headers={"accept": "application/json"})
        if self.api_key:
            req.add_header("X-N8N-API-KEY", self.api_key)
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode("utf-8"))

    def paged(self, path, params, max_items=None, max_pages=200):
        cursor, n, pages = None, 0, 0
        while True:
            p = dict(params)
            if cursor:
                p["cursor"] = cursor
            d = self.get(path, p)
            for item in d.get("data", []):
                yield item
                n += 1
                if max_items and n >= max_items:
                    return
            cursor = d.get("nextCursor")
            pages += 1
            if not cursor or pages >= max_pages:
                return


def cmd_fetch(a):
    api = N8nApi(a.url, os.environ.get(a.api_key_env))
    out = a.out
    os.makedirs(out, exist_ok=True)
    try:
        wfs = list(api.paged("/workflows", {"limit": 250}))
    except urllib.error.HTTPError as e:
        sys.exit(f"ERROR {e.code} al leer /workflows de {api.base}. "
                 f"¿Falta la API key en la variable {a.api_key_env} o la API pública está desactivada?")
    only = set(a.workflow_ids.split(",")) if a.workflow_ids else None
    ai_wfs = [w for w in wfs if any(is_ai_node(n.get("type", "")) for n in w.get("nodes", []))]
    if only:
        ai_wfs = [w for w in ai_wfs if w["id"] in only]
    if not a.include_archived:
        ai_wfs = [w for w in ai_wfs if not w.get("isArchived")]
    now = dt.datetime.now(dt.timezone.utc)
    since = now - dt.timedelta(days=a.dias_volumen)
    volumen = {}
    print(f"Instancia {api.origin}: {len(wfs)} workflows, {len(ai_wfs)} con nodos de IA")
    for w in ai_wfs:
        json.dump(w, open(os.path.join(out, f"workflow_{w['id']}.json"), "w"), ensure_ascii=False)
        # volumen: contar ejecuciones de los últimos N días (sin datos, barato)
        count, oldest, reached_since = 0, None, False
        for e in api.paged("/executions", {"workflowId": w["id"], "limit": 250}, max_pages=a.max_paginas_volumen):
            st = parse_ts(e.get("startedAt"))
            if st and st < since:
                reached_since = True
                break
            count += 1
            oldest = st or oldest
        # si se vio todo el historial, el periodo activo empieza en la primera ejecución
        desde = since if reached_since else (oldest or now)
        cubierto = max((now - desde).total_seconds() / 86400.0, 1 / 24)
        volumen[w["id"]] = {"ejecuciones": count, "dias_cubiertos": round(min(cubierto, a.dias_volumen), 3)}
        # muestra: últimas N con datos
        ids = [e["id"] for e in api.paged("/executions", {"workflowId": w["id"], "limit": min(a.n, 250)}, max_items=a.n)]
        for eid in ids:
            path = os.path.join(out, f"exec_{w['id']}_{eid}.json")
            if os.path.exists(path):
                continue
            try:
                ex = api.get(f"/executions/{eid}", {"includeData": "true"})
                json.dump(ex, open(path, "w"), ensure_ascii=False)
            except urllib.error.HTTPError as e:
                print(f"  aviso: ejecución {eid} no disponible ({e.code})")
        print(f"  {w['name'][:60]:60s} muestra={len(ids):3d}  volumen {a.dias_volumen}d={count}")
    json.dump({"instancia": api.origin, "generado": now.isoformat(), "dias_volumen": a.dias_volumen,
               "n_por_workflow": a.n, "volumen": volumen},
              open(os.path.join(out, "_meta.json"), "w"), ensure_ascii=False, indent=2)
    print(f"Listo: datos en {out}")


# ----------------------------------------------------------------------------
# Parseo de ejecuciones
# ----------------------------------------------------------------------------
def unwrap_execution(obj):
    """Devuelve (meta, data, workflowData) para formato REST o MCP."""
    if "execution" in obj and "data" in obj:
        meta = obj["execution"]
        return meta, obj.get("data") or {}, obj.get("workflowData")
    meta = {k: obj.get(k) for k in ("id", "workflowId", "status", "mode", "startedAt", "stoppedAt")}
    return meta, obj.get("data") or {}, obj.get("workflowData")


def unwrap_workflow(obj):
    w = obj.get("workflow", obj) if isinstance(obj, dict) else {}
    return w if isinstance(w, dict) and w.get("id") else None


def first_json_items(run, key):
    out = []
    for branch in (run.get("data") or {}).get(key) or []:
        for item in branch or []:
            if isinstance(item, dict) and isinstance(item.get("json"), dict):
                out.append(item["json"])
    return out


def override_json(run, key):
    try:
        return run["inputOverride"][key][0][0]["json"]
    except (KeyError, IndexError, TypeError):
        return None


def find_usage(obj, depth=0):
    """Busca objetos de uso de tokens en salidas de nodos 'app' o HTTP."""
    if depth > 6:
        return None
    if isinstance(obj, dict):
        keys = set(obj.keys())
        if {"prompt_tokens", "completion_tokens"} <= keys:
            return obj.get("prompt_tokens") or 0, obj.get("completion_tokens") or 0, \
                (obj.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
        if {"input_tokens", "output_tokens"} <= keys:
            return obj.get("input_tokens") or 0, obj.get("output_tokens") or 0, obj.get("cache_read_input_tokens", 0) or 0
        if "promptTokenCount" in keys:
            return obj.get("promptTokenCount") or 0, obj.get("candidatesTokenCount") or 0, obj.get("cachedContentTokenCount", 0) or 0
        for k in ("usage", "usageMetadata", "tokenUsage"):
            if k in obj:
                r = find_usage(obj[k], depth + 1)
                if r:
                    return r
        for v in obj.values():
            if isinstance(v, (dict, list)):
                r = find_usage(v, depth + 1)
                if r:
                    return r
    elif isinstance(obj, list):
        for v in obj[:5]:
            r = find_usage(v, depth + 1)
            if r:
                return r
    return None


def parse_messages(msgs):
    """Del prompt serializado por n8n/LangChain obtiene caracteres de sistema y segmentos."""
    if not msgs:
        return 0, {}
    text = msgs[0] if isinstance(msgs[0], str) else json.dumps(msgs, ensure_ascii=False)
    sys_chars = 0
    if text.startswith("System:"):
        m = re.search(r"\n(Human|AI|Tool):", text)
        sys_chars = (m.start() if m else len(text)) - len("System: ")
    segs = {k: len(re.findall(r"\n" + k + r":", text)) for k in ("Human", "AI", "Tool")}
    return max(sys_chars, 0), segs


def node_params_index(workflow):
    idx = {}
    for n in (workflow or {}).get("nodes", []) or []:
        idx[n.get("name")] = {"type": n.get("type", ""), "params": n.get("parameters") or {}}
    return idx


def extract_from_execution(obj, workflows, prices):
    meta, data, wf_data = unwrap_execution(obj)
    wid = meta.get("workflowId") or (wf_data or {}).get("id")
    if wf_data and wid and wid not in workflows:
        workflows[wid] = wf_data
    nodes = node_params_index(workflows.get(wid) or wf_data)
    rd = ((data or {}).get("resultData") or {}).get("runData") or {}
    calls, tools = [], []
    started = meta.get("startedAt")
    for node_name, runs in rd.items():
        ninfo = nodes.get(node_name, {})
        ntype = ninfo.get("type", "")
        st = short_type(ntype)
        params = ninfo.get("params", {})
        for run_idx, run in enumerate(runs or []):
            dkeys = set((run.get("data") or {}).keys())
            tracing = (run.get("metadata") or {}).get("tracing") or {}
            if "ai_languageModel" in dkeys or (st in AI_APP_NODES and "main" in dkeys):
                rec = None
                if "ai_languageModel" in dkeys:
                    inp = out = cache_r = cache_w = 0
                    estimated = False
                    for j in first_json_items(run, "ai_languageModel"):
                        tu = j.get("tokenUsage")
                        if not tu and j.get("tokenUsageEstimate"):
                            tu, estimated = j["tokenUsageEstimate"], True
                        if tu:
                            inp += tu.get("promptTokens") or 0
                            out += tu.get("completionTokens") or 0
                    if not inp and tracing.get("gen_ai.usage.input_tokens"):
                        inp = tracing.get("gen_ai.usage.input_tokens") or 0
                        out = tracing.get("gen_ai.usage.output_tokens") or 0
                    for k, v in tracing.items():
                        if "cache_read" in k and isinstance(v, (int, float)):
                            cache_r = int(v)
                        elif "cache_creation" in k and isinstance(v, (int, float)):
                            cache_w = int(v)
                    ov = override_json(run, "ai_languageModel") or {}
                    opts = ov.get("options") or {}
                    model = tracing.get("gen_ai.request.model") or opts.get("model") or opts.get("modelName") \
                        or opts.get("model_name") or model_from_param(params.get("model")) or params.get("modelName")
                    sys_chars, segs = parse_messages(ov.get("messages"))
                    max_tok = opts.get("max_tokens") or opts.get("maxTokens") or opts.get("maxOutputTokens") \
                        or (params.get("options") or {}).get("maxTokensToSample") or (params.get("options") or {}).get("maxTokens") \
                        or (params.get("options") or {}).get("maxOutputTokens")
                    url = str(opts.get("anthropic_api_url") or (opts.get("configuration") or {}).get("baseURL") or opts.get("baseUrl") or "")
                    parent = ((run.get("source") or [{}])[0] or {}).get("previousNode", "")
                    rec = dict(input=int(inp), output=int(out), cache_read=cache_r, cache_write=cache_w,
                               estimated=estimated, model=model, est_msg_tokens=ov.get("estimatedTokens"),
                               sys_chars=sys_chars, tool_segments=segs.get("Tool", 0), ai_segments=segs.get("AI", 0),
                               max_tokens=max_tok, gateway=("n8n.io" in url), parent=parent,
                               provider=tracing.get("gen_ai.provider.name"))
                else:  # nodo "app" (OpenAI, Anthropic, Gemini...) con uso en la salida
                    js = first_json_items(run, "main")
                    u = find_usage(js)
                    if u:
                        model = (js[0].get("model") if js else None) or model_from_param(params.get("modelId")) \
                            or model_from_param(params.get("model")) or params.get("modelName")
                        rec = dict(input=int(u[0]), output=int(u[1]), cache_read=int(u[2]), cache_write=0, estimated=False,
                                   model=model, est_msg_tokens=None, sys_chars=0, tool_segments=0, ai_segments=0,
                                   max_tokens=(params.get("options") or {}).get("maxTokens"), gateway=False, parent="",
                                   provider=None)
                if rec:
                    rec["provider"] = rec["provider"] or LLM_PROVIDER_BY_TYPE.get(st) or guess_provider(rec["model"])
                    rec.update(kind="llm", node=node_name, node_type=st, run_index=run_idx,
                               execution_id=str(meta.get("id")), workflow_id=wid, status=meta.get("status"),
                               started_at=started, model_key=match_price_key(rec["model"], prices))
                    calls.append(rec)
            elif "ai_embedding" in dkeys:
                ov = override_json(run, "ai_embedding")
                chars = 0
                if ov:
                    chars = len(json.dumps(strip_paired(ov), ensure_ascii=False))
                else:
                    src = (run.get("source") or [{}])[0] or {}
                    prev = rd.get(src.get("previousNode"), [])
                    pi = src.get("previousNodeRun") or 0
                    if prev and pi < len(prev):
                        o = override_json(prev[pi], "ai_tool") or override_json(prev[pi], "ai_vectorStore")
                        if o:
                            chars = len(json.dumps(strip_paired(o), ensure_ascii=False))
                model = model_from_param(params.get("model")) or params.get("modelName") or \
                    ("text-embedding-3-small" if st == "embeddingsOpenAi" else "")
                calls.append(dict(kind="embedding", node=node_name, node_type=st, run_index=run_idx,
                                  execution_id=str(meta.get("id")), workflow_id=wid, status=meta.get("status"),
                                  started_at=started, input=est_tokens(chars), output=0, cache_read=0, cache_write=0,
                                  estimated=True, model=model, model_key=match_price_key(model, prices),
                                  provider=LLM_PROVIDER_BY_TYPE.get(st) or guess_provider(model), est_msg_tokens=None,
                                  sys_chars=0, tool_segments=0, ai_segments=0, max_tokens=None, gateway=False, parent=""))
            elif "ai_tool" in dkeys:
                out_chars = len(json.dumps(strip_paired(first_json_items(run, "ai_tool")), ensure_ascii=False))
                tools.append(dict(workflow_id=wid, execution_id=str(meta.get("id")), node=node_name, node_type=st,
                                  output_tokens_est=est_tokens(out_chars)))
    exec_rec = dict(id=str(meta.get("id")), workflow_id=wid, status=meta.get("status"), mode=meta.get("mode"),
                    started_at=started, stopped_at=meta.get("stoppedAt"))
    return exec_rec, calls, tools


def load_records(path, prices):
    r = json.load(open(path))
    workflows, executions, calls, tools = {}, [], [], []
    for w in r.get("workflows", []):
        nodes = []
        for n in w.get("nodes", []):
            p = {"options": {}}
            if n.get("model"):
                p["model"] = n["model"]
            if n.get("maxTokens"):
                p["options"]["maxTokensToSample"] = n["maxTokens"]
            if n.get("promptCaching"):
                p["options"]["promptCaching"] = n["promptCaching"]
            if n.get("contextWindowLength"):
                p["contextWindowLength"] = n["contextWindowLength"]
            if n.get("topK"):
                p["topK"] = n["topK"]
            if n.get("systemPromptChars"):
                p["_systemPromptChars"] = n["systemPromptChars"]
            if n.get("tools"):
                p["_toolsConnected"] = n["tools"]
            if n.get("promptDinamico"):
                p["_dynamicPrompt"] = True
            nodes.append({"name": n["name"], "type": n.get("type", ""), "parameters": p})
        trig = w.get("trigger", "")
        if trig:
            nodes.append({"name": "_trigger", "type": {"schedule": "n8n-nodes-base.scheduleTrigger", "chat": "@n8n/n8n-nodes-langchain.chatTrigger",
                                                       "webhook": "n8n-nodes-base.webhook"}.get(trig, trig), "parameters": {}})
        workflows[w["id"]] = {"id": w["id"], "name": w.get("name", w["id"]), "active": w.get("active", False),
                              "nodes": nodes, "connections": {}}
    for e in r.get("executions", []):
        executions.append(dict(id=str(e["id"]), workflow_id=e["workflowId"], status=e.get("status"), mode=e.get("mode"),
                               started_at=e.get("startedAt"), stopped_at=e.get("stoppedAt")))
    counters = defaultdict(int)
    for c in r.get("calls", []):
        key = (str(c["executionId"]), c["node"])
        model = c.get("model", "")
        calls.append(dict(kind=c.get("kind", "llm"), node=c["node"], node_type=short_type(c.get("nodeType", "")),
                          run_index=counters[key], execution_id=str(c["executionId"]), workflow_id=c["workflowId"],
                          status=c.get("status") or next((e["status"] for e in executions if e["id"] == str(c["executionId"])), None),
                          started_at=c.get("startedAt"), input=int(c.get("input", 0)), output=int(c.get("output", 0)),
                          cache_read=int(c.get("cacheRead", 0)), cache_write=int(c.get("cacheWrite", 0)),
                          estimated=bool(c.get("estimated", False)), model=model, model_key=match_price_key(model, prices),
                          provider=c.get("provider") or LLM_PROVIDER_BY_TYPE.get(short_type(c.get("nodeType", ""))) or guess_provider(model),
                          est_msg_tokens=c.get("estimatedTokens"), sys_chars=c.get("systemPromptChars", 0),
                          tool_segments=c.get("toolSegments", 0), ai_segments=0, max_tokens=c.get("maxTokens"),
                          gateway=bool(c.get("gateway", False)), parent=c.get("parent", "")))
        counters[key] += 1
    for t in r.get("toolRuns", []):
        tools.append(dict(workflow_id=t["workflowId"], execution_id=str(t["executionId"]), node=t["node"],
                          node_type=short_type(t.get("nodeType", "")), output_tokens_est=int(t.get("outputTokensEst", 0))))
    vol = {k: ({"ejecuciones": v, "dias_cubiertos": r.get("diasVolumen", 30)} if isinstance(v, (int, float)) else v)
           for k, v in (r.get("volumen") or {}).items()}
    return workflows, executions, calls, tools, vol, r.get("instancia", "")


def load_raw_dir(d, prices):
    workflows, executions, calls, tools = {}, [], [], []
    meta = {}
    for f in sorted(glob.glob(os.path.join(d, "*.json"))):
        name = os.path.basename(f)
        obj = json.load(open(f))
        if name == "_meta.json":
            meta = obj
            continue
        w = unwrap_workflow(obj) if name.startswith("workflow") else None
        if w and "nodes" in w:
            workflows[w["id"]] = w
    for f in sorted(glob.glob(os.path.join(d, "*.json"))):
        name = os.path.basename(f)
        if name == "_meta.json" or name.startswith("workflow"):
            continue
        obj = json.load(open(f))
        e, c, t = extract_from_execution(obj, workflows, prices)
        if not e.get("workflow_id"):
            continue
        executions.append(e)
        calls += c
        tools += t
    return workflows, executions, calls, tools, meta.get("volumen", {}), meta.get("instancia", "")


# ----------------------------------------------------------------------------
# Análisis
# ----------------------------------------------------------------------------
def price_of(prices, key):
    return prices.get(key) or {}


def call_cost(c, prices):
    p = price_of(prices, c["model_key"])
    if not p or c["provider"] in FREE_PROVIDERS:
        return 0.0, 0.0
    cr = min(c["cache_read"], c["input"])
    cin = ((c["input"] - cr) * p.get("entrada", 0) + cr * p.get("cache_lectura", p.get("entrada", 0))
           + c["cache_write"] * (p.get("cache_escritura", p.get("entrada", 0) * 1.25) - p.get("entrada", 0))) / 1e6
    cout = c["output"] * p.get("salida", 0) / 1e6
    return cin, cout


def workflow_trigger(w):
    types = [short_type(n.get("type", "")) for n in (w or {}).get("nodes", [])]
    for t, label in (("scheduleTrigger", "programado"), ("cron", "programado"), ("chatTrigger", "chat"),
                     ("webhook", "webhook"), ("mcpTrigger", "mcp"), ("executeWorkflowTrigger", "subflujo"),
                     ("formTrigger", "formulario")):
        if t in types:
            return label
    for t in types:
        if t.lower().endswith("trigger"):
            return t.replace("Trigger", "")
    return "manual/otro"


def _cron_field(expr, lo, hi):
    vals = set()
    for part in str(expr).split(","):
        step = 1
        if "/" in part:
            part, st = part.split("/", 1)
            step = int(st)
        if part in ("*", "?", ""):
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
            if step > 1:
                b = hi
        vals.update(range(a, b + 1, step))
    return vals


def cron_runs_per_month(expr):
    f = str(expr).split()
    if len(f) == 6:  # con segundos
        f = f[1:]
    if len(f) != 5:
        return None
    try:
        mins, hrs = _cron_field(f[0], 0, 59), _cron_field(f[1], 0, 23)
        doms, mons = _cron_field(f[2], 1, 31), _cron_field(f[3], 1, 12)
        dows = {d % 7 for d in _cron_field(f[4], 0, 7)}
    except ValueError:
        return None
    start = dt.datetime(2026, 1, 1)
    days = 0
    for i in range(365):
        d = start + dt.timedelta(days=i)
        dom_ok = d.day in doms
        dow_ok = ((d.weekday() + 1) % 7) in dows
        restricted_dom, restricted_dow = f[2] not in ("*", "?"), f[4] not in ("*", "?")
        ok = (dom_ok or dow_ok) if (restricted_dom and restricted_dow) else (dom_ok and dow_ok)
        if ok and d.month in mons:
            days += 1
    return days / 12.0 * len(mins) * len(hrs)


def schedule_runs_per_month(w):
    """Ejecuciones/mes según la regla del Schedule Trigger (None si no se puede calcular)."""
    total, found = 0.0, False
    for n in (w or {}).get("nodes", []) or []:
        st = short_type(n.get("type", ""))
        if n.get("disabled") or st not in ("scheduleTrigger", "cron"):
            continue
        params = n.get("parameters") or {}
        for it in ((params.get("rule") or {}).get("interval") or [{}]):
            field = it.get("field", "days")
            if field == "cronExpression":
                v = cron_runs_per_month(it.get("expression", ""))
            elif field == "seconds":
                v = 30 * 86400 / max(int(it.get("secondsInterval", 30) or 30), 1)
            elif field == "minutes":
                v = 30 * 1440 / max(int(it.get("minutesInterval", 5) or 5), 1)
            elif field == "hours":
                v = 30 * 24 / max(int(it.get("hoursInterval", 1) or 1), 1)
            elif field == "days":
                v = 30 / max(int(it.get("daysInterval", 1) or 1), 1)
            elif field == "weeks":
                v = 4.345 * max(len(it.get("triggerAtDay") or [1]), 1) / max(int(it.get("weeksInterval", 1) or 1), 1)
            elif field == "months":
                v = 1 / max(int(it.get("monthsInterval", 1) or 1), 1)
            else:
                v = None
            if v is not None:
                total += v
                found = True
    return total if found else None


def connected_counts(w):
    """Cuenta herramientas conectadas a cada agente y memoria/LLM conectados."""
    tools_by_target = defaultdict(int)
    for src, conns in ((w or {}).get("connections") or {}).items():
        for c in (conns.get("ai_tool") or []):
            for t in c or []:
                tools_by_target[t.get("node")] += 1
    return tools_by_target


def analyze(workflows, executions, calls, tools, volumen, prices, args):
    now = dt.datetime.now(dt.timezone.utc)
    # dedup ejecuciones
    seen, ex_list = set(), []
    for e in executions:
        k = (e["workflow_id"], e["id"])
        if k not in seen:
            seen.add(k)
            ex_list.append(e)
    executions = ex_list
    for c in calls:
        c["cost_in"], c["cost_out"] = call_cost(c, prices)
        c["cost"] = c["cost_in"] + c["cost_out"]

    ex_by_wf = defaultdict(list)
    for e in executions:
        ex_by_wf[e["workflow_id"]].append(e)
    calls_by_wf = defaultdict(list)
    for c in calls:
        calls_by_wf[c["workflow_id"]].append(c)

    overrides = {}
    for item in (args.ejecuciones_mes or []):
        if "=" in item:
            k, v = item.split("=", 1)
            overrides[k] = float(v)
        else:
            overrides["*"] = float(item)

    wf_rows = []
    for wid in sorted(set(list(ex_by_wf.keys()) + list(calls_by_wf.keys()))):
        w = workflows.get(wid, {})
        exs = ex_by_wf.get(wid, [])
        n = len(exs) or len({c["execution_id"] for c in calls_by_wf[wid]})
        errs = sum(1 for e in exs if e.get("status") in ("error", "crashed"))
        cost = sum(c["cost"] for c in calls_by_wf[wid])
        # volumen mensual
        src = ""
        if wid in overrides or "*" in overrides:
            monthly, src = overrides.get(wid, overrides.get("*")), "indicado por el usuario"
        elif wid in volumen and volumen[wid].get("ejecuciones", 0) >= 20 and volumen[wid].get("dias_cubiertos"):
            v = volumen[wid]
            monthly = v["ejecuciones"] / max(v["dias_cubiertos"], 1 / 24) * 30
            src = f"conteo real: {v['ejecuciones']} ejecuciones en {v['dias_cubiertos']:.1f} días"
        elif schedule_runs_per_month(w) is not None:
            monthly = schedule_runs_per_month(w)
            src = "regla del Schedule Trigger" + (f" (historial: {volumen[wid]['ejecuciones']} ejecuciones)" if wid in volumen else "")
        elif wid in volumen and volumen[wid].get("dias_cubiertos") and volumen[wid].get("ejecuciones"):
            v = volumen[wid]
            monthly = v["ejecuciones"] / max(v["dias_cubiertos"], 1 / 24) * 30
            src = f"conteo real (historial corto: {v['ejecuciones']} ejecuciones en {v['dias_cubiertos']:.1f} días)"
        else:
            ts = sorted(t for t in (parse_ts(e.get("started_at")) for e in exs) if t)
            span = (ts[-1] - ts[0]).total_seconds() / 86400 if len(ts) > 1 else 0
            if span >= 1:
                monthly, src = n / span * 30, f"ritmo de la muestra ({span:.1f} días)"
            else:
                monthly, src = n, "DESCONOCIDO: muestra < 1 día, se asume = muestra"
        # Con volumen indicado por el usuario (mensajes o ejecuciones que usan IA), el factor se aplica a las
        # ejecuciones de la muestra que llamaron al modelo; si no, a todas (las fallidas antes de la IA también cuentan).
        n_ai = len({c["execution_id"] for c in calls_by_wf[wid]})
        base = n
        if src == "indicado por el usuario" and 0 < n_ai < n:
            base = n_ai
            src += f" (aplicado a las {n_ai} de {n} ejecuciones de la muestra que llamaron al modelo)"
        factor = monthly / base if base else 0
        wf_rows.append(dict(workflow_id=wid, name=w.get("name", wid), active=w.get("active", False),
                            trigger=workflow_trigger(w), executions=n, errors=errs,
                            llm_calls=sum(1 for c in calls_by_wf[wid] if c["kind"] == "llm"),
                            emb_calls=sum(1 for c in calls_by_wf[wid] if c["kind"] == "embedding"),
                            input=sum(c["input"] for c in calls_by_wf[wid]), output=sum(c["output"] for c in calls_by_wf[wid]),
                            cost=cost, monthly_execs=monthly, volume_source=src, factor=factor, factor_base=base, ai_execs=n_ai,
                            monthly_cost=cost * factor))

    factor_by_wf = {r["workflow_id"]: r["factor"] for r in wf_rows}
    name_by_wf = {r["workflow_id"]: r["name"] for r in wf_rows}

    # agregados por nodo
    node_groups = defaultdict(list)
    for c in calls:
        node_groups[(c["workflow_id"], c["node"])].append(c)
    node_rows = []
    for (wid, node), cs in node_groups.items():
        w = workflows.get(wid, {})
        params = node_params_index(w).get(node, {}).get("params", {})
        opts = params.get("options") or {}
        execs = len({c["execution_id"] for c in cs})
        ins = [c["input"] for c in cs]
        outs = [c["output"] for c in cs]
        # La estimación de n8n (tokenUsageEstimate) no cuenta las herramientas y suele quedar muy por debajo:
        # para el prompt base (mínimo de entrada) se usan solo las llamadas con uso real reportado, si las hay.
        ins_base = [c["input"] for c in cs if not c.get("estimated")] or ins
        node_rows.append(dict(
            workflow_id=wid, workflow=name_by_wf.get(wid, wid), node=node, node_type=cs[0]["node_type"],
            kind=cs[0]["kind"], provider=cs[0]["provider"], model=cs[0]["model_key"] or normalize_model(cs[0]["model"]),
            model_reported=cs[0]["model"], calls=len(cs), execs=execs, calls_per_exec=len(cs) / execs if execs else 0,
            avg_in=statistics.mean(ins) if ins else 0, avg_out=statistics.mean(outs) if outs else 0,
            p95_out=p95(outs), max_in=max(ins) if ins else 0, min_in=min(ins_base) if ins_base else 0,
            tot_in=sum(ins), tot_out=sum(outs), cache_read=sum(c["cache_read"] for c in cs),
            max_tokens=next((c["max_tokens"] for c in cs if c.get("max_tokens")), None) or opts.get("maxTokensToSample") or opts.get("maxTokens") or opts.get("maxOutputTokens"),
            prompt_caching=opts.get("promptCaching") or "", cost_in=sum(c["cost_in"] for c in cs),
            cost_out=sum(c["cost_out"] for c in cs), cost=sum(c["cost"] for c in cs),
            factor=factor_by_wf.get(wid, 1), gateway=any(c.get("gateway") for c in cs),
            sys_chars=max((c.get("sys_chars") or 0) for c in cs), parent=cs[0].get("parent", ""),
            params=params, errors_cost=sum(c["cost"] for c in cs if c.get("status") in ("error", "crashed")),
            calls_list=cs))
    for r in node_rows:
        r["monthly_cost"] = r["cost"] * r["factor"]

    tool_rows = []
    tg = defaultdict(list)
    for t in tools:
        tg[(t["workflow_id"], t["node"])].append(t["output_tokens_est"])
    for (wid, node), vals in tg.items():
        tool_rows.append(dict(workflow_id=wid, workflow=name_by_wf.get(wid, wid), node=node, runs=len(vals),
                              avg=statistics.mean(vals), max=max(vals), total=sum(vals)))

    opps = detect_opportunities(workflows, wf_rows, node_rows, tool_rows, calls, prices, args)
    return dict(workflows=wf_rows, nodes=node_rows, tools=tool_rows, calls=calls, opportunities=opps,
                executions=executions, generated=now, _wf_objs=workflows)


# ----------------------------------------------------------------------------
# Oportunidades
# ----------------------------------------------------------------------------
def detect_opportunities(workflows, wf_rows, node_rows, tool_rows, calls, prices, args):
    opps = []
    wf_by_id = {r["workflow_id"]: r for r in wf_rows}

    def add(**kw):
        kw.setdefault("ahorro_usd_mes", 0.0)
        kw["ahorro_usd_mes"] = round(max(kw["ahorro_usd_mes"], 0.0), 4)
        opps.append(kw)

    for r in node_rows:
        if r["kind"] != "llm":
            continue
        p = price_of(prices, r["model"])
        pin, pout = p.get("entrada", 0), p.get("salida", 0)
        f = r["factor"]
        cs = r["calls_list"]
        wid, node, wf = r["workflow_id"], r["node"], r["workflow"]
        node_type_full = (node_params_index(workflows.get(wid)).get(node) or {}).get("type", "")

        # 0) Precio desconocido
        if not p and r["provider"] not in FREE_PROVIDERS:
            add(categoria="Precio faltante", prioridad="Alta", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo=f"El modelo '{r['model_reported']}' no está en la tabla de precios; su costo figura como 0.",
                recomendacion="Agrega el precio del modelo en la pestaña Precios (o en precios.json) y vuelve a correr el análisis.",
                cambio="—", esfuerzo="Bajo", riesgo="Ninguno", confianza="Alta")
            continue

        # 1) Prompt caching (Anthropic, explícito)
        if r["provider"] == "anthropic" and p:
            prefix = int(r["min_in"] * 0.8)
            configured = str(r["prompt_caching"]) in ("5m", "1h")
            observed = r["cache_read"] > 0
            if not observed and prefix >= p.get("min_cache", 1024) and r["calls"] >= 2:
                # escrituras: una por ejecución (arranque en frío) salvo llamadas dentro de 5 min
                writes = r["execs"]
                reads = max(r["calls"] - writes, 0)
                if r["calls_per_exec"] < 1.5:  # 1 llamada por ejecución: depende del ritmo entre ejecuciones
                    exs = sorted(t for t in (parse_ts(c["started_at"]) for c in cs) if t)
                    gaps = [(b - a).total_seconds() for a, b in zip(exs, exs[1:])]
                    if gaps and statistics.median(gaps) < 300:
                        writes, reads = 1, r["calls"] - 1
                saving = (reads * prefix * (pin - p.get("cache_lectura", pin * 0.1))
                          - writes * prefix * (p.get("cache_escritura", pin * 1.25) - pin)) / 1e6 * f
                if saving > 0 and configured:
                    add(categoria="Prompt caching sin verificar", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                        hallazgo=(f"El nodo ya tiene Prompt Caching = '{r['prompt_caching']}', pero ninguna de las {r['calls']} llamadas "
                                  f"de la muestra reporta tokens leídos de caché. n8n no siempre expone ese dato (y por el gateway de "
                                  f"créditos puede no aplicarse el descuento), así que el costo se calculó a precio completo. "
                                  f"Prefijo estable ≈{prefix:,} tokens."),
                        recomendacion="Confirmar que el caché se aplica: revisar cache_read_input_tokens en la consola de Anthropic "
                                      "(con credencial propia) o comparar el consumo de créditos de n8n antes y después.",
                        cambio=f"Ya configurado en '{node}' → Options → Prompt Caching. Solo falta verificarlo; si no se aplica, usar una credencial propia de Anthropic.",
                        ahorro_usd_mes=saving, esfuerzo="Bajo", riesgo="Ninguno", confianza="Baja")
                elif saving > 0:
                    add(categoria="Prompt caching", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                        hallazgo=(f"Prefijo estable ≈{prefix:,} tokens (sistema + herramientas) repetido en {r['calls']} llamadas "
                                  f"({r['calls_per_exec']:.1f} por ejecución) sin caché. Mínimo cacheable del modelo: {p.get('min_cache')}."),
                        recomendacion="Activar prompt caching de Anthropic: las relecturas del prefijo cuestan ~90-95% menos.",
                        cambio=f"Nodo '{node}' → Options → Prompt Caching = '5m' (parámetro options.promptCaching). Si las ejecuciones se separan más de 5 min y menos de 1 h, evaluar '1h'.",
                        ahorro_usd_mes=saving, esfuerzo="Bajo", riesgo="Bajo", confianza="Media")

        # 2) Contexto que crece dentro de la ejecución (bucle de agente / RAG)
        by_exec = defaultdict(list)
        for c in cs:
            by_exec[c["execution_id"]].append(c)
        growth_execs, excess = 0, 0
        for ex, lst in by_exec.items():
            lst = sorted(lst, key=lambda c: c["run_index"])
            if len(lst) >= 3 and lst[-1]["input"] > 2 * lst[0]["input"]:
                growth_execs += 1
                excess += sum(c["input"] - lst[0]["input"] for c in lst[1:])
        if growth_execs and excess * pin / 1e6 * f > 0:
            heavy = sorted([t for t in tool_rows if t["workflow_id"] == wid], key=lambda t: -t["avg"])[:3]
            tools_txt = ", ".join(f"'{t['node']}' ≈{int(t['avg']):,} tok/llamada" for t in heavy) or "—"
            add(categoria="Contexto creciente (bucle de agente)", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo=(f"En {growth_execs} de {len(by_exec)} ejecuciones el prompt crece de ~{int(r['min_in']):,} a hasta {int(r['max_in']):,} tokens "
                          f"entre iteraciones ({r['calls_per_exec']:.1f} llamadas por ejecución). Tokens acumulados por re-envío: {excess:,}. "
                          f"Herramientas más pesadas: {tools_txt}."),
                recomendacion="Reducir lo que devuelven las herramientas (solo campos necesarios), bajar topK del vector store, "
                              "limitar iteraciones y unir herramientas que siempre se llaman juntas. Con caché activo el re-envío también se abarata.",
                cambio="En las herramientas: añadir un nodo Set/Edit Fields o 'Fields to return' para devolver solo lo necesario; "
                       "en vector stores bajar 'Limit'/topK (p. ej. a 3-4); en el agente fijar Options → Max Iterations.",
                ahorro_usd_mes=excess * 0.4 * pin / 1e6 * f, esfuerzo="Medio", riesgo="Bajo", confianza="Media")

        # 3) Prompt base (sistema + herramientas) muy grande
        if r["min_in"] >= args.umbral_prompt_base:
            n_tools = connected_counts(workflows.get(wid)).get(r["parent"], 0) or \
                ((node_params_index(workflows.get(wid)).get(r["parent"]) or {}).get("params", {}).get("_toolsConnected", 0))
            partes = []
            if r["sys_chars"]:
                partes.append(f"prompt de sistema ≈{est_tokens(r['sys_chars']):,} tokens")
            if n_tools:
                partes.append(f"definiciones de {n_tools} herramientas")
            partes.append("instrucciones y datos fijos del prompt")
            add(categoria="Prompt base largo", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo=(f"La llamada más pequeña ya consume {int(r['min_in']):,} tokens de entrada ({' + '.join(partes)}). "
                          f"Se paga en cada una de las {r['calls']} llamadas de la muestra."),
                recomendacion="Condensar el prompt de sistema (quitar repeticiones y ejemplos largos), acortar descripciones de herramientas "
                              "y desconectar herramientas poco usadas. Meta: -30% del prompt base.",
                cambio=f"Editar el System Message del agente/cadena padre de '{node}' y las descripciones de sus herramientas.",
                ahorro_usd_mes=0.3 * r["min_in"] * r["calls"] * pin / 1e6 * f, esfuerzo="Medio", riesgo="Medio", confianza="Baja")

        # 4) Modelo sucesor más barato (mismo nivel)
        suc = p.get("sucesor")
        if suc and suc in prices:
            ps = prices[suc]
            new_cost = (r["tot_in"] * ps["entrada"] + r["tot_out"] * ps["salida"]) / 1e6
            saving = (r["cost"] - new_cost) * f
            if saving > 0.0001:
                add(categoria="Migrar a modelo sucesor", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                    hallazgo=f"Usa {r['model']} ({pin}/{pout} USD/MTok); {suc} es de la misma gama y cuesta {ps['entrada']}/{ps['salida']}.",
                    recomendacion=f"Cambiar a {suc}. Probar con 10-20 casos reales antes de activar.",
                    cambio=f"Nodo '{node}' → Model = '{suc}'.", ahorro_usd_mes=saving, esfuerzo="Bajo", riesgo="Bajo", confianza="Alta")
            elif ps.get("cache_lectura", 1) < p.get("cache_lectura", 1) and r["calls"] >= 2:
                add(categoria="Migrar a modelo sucesor", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                    hallazgo=f"{suc} cuesta lo mismo que {r['model']} pero su lectura de caché es más barata ({ps['cache_lectura']} vs {p.get('cache_lectura')} USD/MTok).",
                    recomendacion=f"Al activar el caché, usar {suc} para maximizar el ahorro.",
                    cambio=f"Nodo '{node}' → Model = '{suc}'.", ahorro_usd_mes=0, esfuerzo="Bajo", riesgo="Bajo", confianza="Media")

        # 5) Modelo sobredimensionado para la tarea
        alt = p.get("alternativa")
        parent_type = short_type((node_params_index(workflows.get(wid)).get(r["parent"]) or {}).get("type", ""))
        simple = parent_type in SIMPLE_TASK_TYPES or (r["avg_out"] < args.umbral_salida_simple and r["calls_per_exec"] <= 2)
        if alt and alt in prices and simple:
            pa = prices[alt]
            new_cost = (r["tot_in"] * pa["entrada"] + r["tot_out"] * pa["salida"]) / 1e6
            saving = (r["cost"] - new_cost) * f
            if saving > 0.0001:
                add(categoria="Modelo sobredimensionado", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                    hallazgo=(f"Salida promedio de {int(r['avg_out'])} tokens y {r['calls_per_exec']:.1f} llamadas por ejecución "
                              f"({parent_type or 'tarea simple'}): perfil de tarea acotada pagando {r['model']}."),
                    recomendacion=f"Probar {alt} ({pa['entrada']}/{pa['salida']} USD/MTok) con 20 casos reales y comparar calidad antes de cambiar.",
                    cambio=f"Nodo '{node}' → Model = '{alt}' (o usar un Model Selector: barato para casos simples, actual para complejos).",
                    ahorro_usd_mes=saving, esfuerzo="Bajo", riesgo="Medio", confianza="Media")

        # 6) Salida sin tope o tope muy alto
        mt = r["max_tokens"]
        try:
            mt = int(mt) if mt not in (None, "", -1, "-1") else None
        except (TypeError, ValueError):
            mt = None
        suggested = max(1024, int(math.ceil(max(r["p95_out"], 50) * 2 / 256.0) * 256))
        if mt is None or mt > 4 * max(r["p95_out"], 1) and mt > suggested:
            param = {"lmChatAnthropic": "options.maxTokensToSample", "lmChatOpenAi": "options.maxTokens",
                     "lmChatGoogleGemini": "options.maxOutputTokens"}.get(r["node_type"], "max tokens")
            add(categoria="Salida sin tope ajustado", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo=f"max_tokens = {mt if mt else 'sin definir'}; p95 real de salida = {r['p95_out']} tokens.",
                recomendacion="Fijar un tope cercano al uso real: no baja el costo medio, pero corta respuestas desbocadas y bucles costosos.",
                cambio=f"Nodo '{node}' → {param} = {suggested} (≈2× el p95; si usa razonamiento, verificar que no se corten respuestas).",
                ahorro_usd_mes=0, esfuerzo="Bajo", riesgo="Bajo", confianza="Alta")

        # 7) Salida pesada (el output domina el costo)
        if r["cost"] > 0 and r["cost_out"] / r["cost"] > 0.6 and r["avg_out"] > 800:
            add(categoria="Salida extensa", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo=f"El {r['cost_out']/r['cost']:.0%} del costo es salida (promedio {int(r['avg_out']):,} tokens por llamada).",
                recomendacion="Pedir formato más compacto (viñetas, JSON con campos fijos, límite de palabras) y, en modelos con razonamiento, bajar effort.",
                cambio=f"Prompt del nodo padre de '{node}': añadir límite de extensión. Si usa thinking: Options → Effort = 'low'.",
                ahorro_usd_mes=0.25 * r["cost_out"] * f, esfuerzo="Bajo", riesgo="Medio", confianza="Baja")

        # 8) Tokens gastados en ejecuciones fallidas
        if r["errors_cost"] > 0:
            add(categoria="Gasto en ejecuciones fallidas", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo=f"{sum(1 for c in cs if c.get('status') in ('error','crashed'))} llamadas pertenecen a ejecuciones que terminaron en error.",
                recomendacion="Corregir la causa del error y validar datos antes de llamar al modelo (IF/Filter previo, reintentos acotados).",
                cambio="Revisar la ejecución fallida en n8n; añadir validación previa al nodo de IA y 'Retry On Fail' con máximo 2 intentos.",
                ahorro_usd_mes=r["errors_cost"] * f, esfuerzo="Medio", riesgo="Bajo", confianza="Alta")

        # 9) Batch API para flujos programados
        trig = wf_by_id.get(wid, {}).get("trigger")
        if trig == "programado" and r["provider"] in ("anthropic", "openai") and r["monthly_cost"] >= args.umbral_batch:
            add(categoria="Procesamiento por lotes (Batch API)", prioridad="", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo=f"Workflow programado (no interactivo) con {r['calls']} llamadas en la muestra a {r['model']}.",
                recomendacion="La Batch API cobra 50% menos con entrega en minutos u horas. Útil si el resultado no se necesita al instante.",
                cambio="Sustituir el nodo de IA por HTTP Request a la Batch API del proveedor + Wait + consulta de resultados (requiere rediseño).",
                ahorro_usd_mes=0.5 * r["monthly_cost"], esfuerzo="Alto", riesgo="Medio", confianza="Media")

        # 10) Gateway de n8n
        if r["gateway"]:
            add(categoria="Facturación vía créditos n8n", prioridad="Info", workflow=wf, workflow_id=wid, nodo=node,
                hallazgo="Las llamadas pasan por el gateway de IA de n8n (ai-assistant.n8n.io): se descuentan créditos de n8n, no de tu cuenta del proveedor.",
                recomendacion="Compara el costo en créditos con el de una credencial propia del proveedor; para volúmenes altos suele convenir la API directa.",
                cambio=f"Nodo '{node}' → Credential: usar una credencial propia del proveedor.", ahorro_usd_mes=0,
                esfuerzo="Bajo", riesgo="Bajo", confianza="Media")

    # 11) Memoria con ventana grande
    for wid, w in workflows.items():
        if wid not in wf_by_id:
            continue
        for n in w.get("nodes", []):
            st = short_type(n.get("type", ""))
            params = n.get("parameters") or {}
            if st in MEMORY_TYPES:
                win = params.get("contextWindowLength", 5)
                if isinstance(win, (int, float)) and win > args.umbral_memoria:
                    add(categoria="Memoria con ventana grande", prioridad="", workflow=wf_by_id[wid]["name"], workflow_id=wid,
                        nodo=n["name"], hallazgo=f"Context Window Length = {win} interacciones: todo ese historial se re-envía en cada llamada.",
                        recomendacion="Bajar a 5-8 interacciones o resumir el historial antiguo.",
                        cambio=f"Nodo '{n['name']}' → Context Window Length = 6.", ahorro_usd_mes=0,
                        esfuerzo="Bajo", riesgo="Medio", confianza="Baja")
            if st.startswith("vectorStore") or st == "toolVectorStore":
                k = params.get("topK") or params.get("limit")
                if isinstance(k, (int, float)) and k > 5:
                    add(categoria="RAG: demasiados fragmentos", prioridad="", workflow=wf_by_id[wid]["name"], workflow_id=wid,
                        nodo=n["name"], hallazgo=f"El vector store recupera {k} fragmentos por consulta y todos entran al prompt.",
                        recomendacion="Bajar a 3-4 fragmentos y revisar el tamaño de chunk (≈500-800 caracteres).",
                        cambio=f"Nodo '{n['name']}' → Limit = 4.", ahorro_usd_mes=0, esfuerzo="Bajo", riesgo="Medio", confianza="Baja")
            if st == "documentDefaultDataLoader" and wf_by_id[wid]["monthly_execs"] > 4:
                add(categoria="Reingesta de documentos", prioridad="", workflow=wf_by_id[wid]["name"], workflow_id=wid,
                    nodo=n["name"], hallazgo=f"El flujo de ingesta corre ~{wf_by_id[wid]['monthly_execs']:.0f} veces/mes y re-vectoriza documentos.",
                    recomendacion="Vectorizar solo documentos nuevos o modificados (hash o fecha de modificación).",
                    cambio="Añadir un filtro previo por fecha/hash antes del Default Data Loader.", ahorro_usd_mes=0,
                    esfuerzo="Medio", riesgo="Bajo", confianza="Baja")

    # 12) Herramientas con salidas pesadas (sin agente detectado arriba)
    for t in tool_rows:
        if t["avg"] >= args.umbral_herramienta and not any(o["workflow_id"] == t["workflow_id"] and o["categoria"].startswith("Contexto")
                                                         for o in opps):
            add(categoria="Herramienta con salida pesada", prioridad="", workflow=t["workflow"], workflow_id=t["workflow_id"],
                nodo=t["node"], hallazgo=f"Devuelve ≈{int(t['avg']):,} tokens por llamada (máx {int(t['max']):,}); todo entra al prompt del agente.",
                recomendacion="Devolver solo los campos que el agente necesita.",
                cambio=f"Tras '{t['node']}' (o en su configuración) limitar campos devueltos con Set/Edit Fields.",
                ahorro_usd_mes=0, esfuerzo="Bajo", riesgo="Bajo", confianza="Media")

    # ahorro incremental: las mejoras sobre un mismo nodo se aplican en cadena (no se suman)
    node_monthly = {(r["workflow_id"], r["node"]): r["monthly_cost"] for r in node_rows}
    remaining = dict(node_monthly)
    for o in sorted(opps, key=lambda o: -o["ahorro_usd_mes"]):
        k = (o["workflow_id"], o["nodo"])
        if k in node_monthly and node_monthly[k] > 0:
            frac = min(o["ahorro_usd_mes"] / node_monthly[k], 1.0)
            inc = remaining[k] * frac
            remaining[k] -= inc
            o["ahorro_incremental_usd_mes"] = round(inc, 4)
        else:
            o["ahorro_incremental_usd_mes"] = o["ahorro_usd_mes"]

    # prioridad
    for o in opps:
        if o["prioridad"]:
            continue
        s = o["ahorro_usd_mes"]
        o["prioridad"] = "Alta" if s >= args.umbral_alta else ("Media" if s >= args.umbral_media else "Baja")
    order = {"Alta": 0, "Media": 1, "Baja": 2, "Info": 3}
    opps.sort(key=lambda o: (order.get(o["prioridad"], 9), -o["ahorro_usd_mes"]))
    for i, o in enumerate(opps, 1):
        o["id"] = f"OP-{i:02d}"
    return opps


# ----------------------------------------------------------------------------
# Excel
# ----------------------------------------------------------------------------
def build_excel(res, prices_doc, instancia, path, args):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.formatting.rule import DataBarRule
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    prices = prices_doc["modelos"]
    NAVY, TEAL, LIGHT, INPUT = "1F2A44", "0F766E", "F1F5F9", "FFF7D6"
    hfont = Font(bold=True, color="FFFFFF")
    hfill = PatternFill("solid", fgColor=NAVY)
    thin = Side(style="thin", color="D9DEE7")
    border = Border(bottom=thin)
    usd = '"$"#,##0.0000'
    usd2 = '"$"#,##0.00'
    pen = '"S/ "#,##0.00'
    intf = "#,##0"

    wb = Workbook()
    ws_res = wb.active
    ws_res.title = "Resumen"
    ws_op = wb.create_sheet("Oportunidades")
    ws_wf = wb.create_sheet("Por workflow")
    ws_nd = wb.create_sheet("Por nodo y modelo")
    ws_dt = wb.create_sheet("Detalle llamadas")
    ws_tl = wb.create_sheet("Herramientas")
    ws_pr = wb.create_sheet("Precios")
    ws_nt = wb.create_sheet("Metodología")

    def header(ws, row, cols, widths=None):
        for i, c in enumerate(cols, 1):
            cell = ws.cell(row=row, column=i, value=c)
            cell.font, cell.fill = hfont, hfill
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.row_dimensions[row].height = 32
        if widths:
            for i, wdt in enumerate(widths, 1):
                ws.column_dimensions[get_column_letter(i)].width = wdt
        ws.freeze_panes = ws.cell(row=row + 1, column=1)

    # ---- Precios
    ws_pr["A1"] = "Precios por modelo (USD por millón de tokens) — editable"
    ws_pr["A1"].font = Font(bold=True, size=14, color=NAVY)
    ws_pr["A3"] = "Tipo de cambio USD → PEN"
    ws_pr["C3"] = float(args.tipo_cambio or prices_doc.get("tipo_cambio_usd_pen", 3.75))
    ws_pr["C3"].fill = PatternFill("solid", fgColor=INPUT)
    ws_pr["C3"].font = Font(bold=True)
    ws_pr["D3"] = "← edita este valor: todo el libro se recalcula"
    ws_pr["A4"] = "Precios actualizados al"
    ws_pr["C4"] = prices_doc.get("_meta", {}).get("actualizado", "")
    TC = "Precios!$C$3"
    header(ws_pr, 6, ["Modelo", "Proveedor", "Entrada", "Salida", "Lectura caché", "Escritura caché 5m",
                      "Mín. tokens caché", "Alternativa barata", "Sucesor", "Verificado", "Notas"],
           [28, 12, 10, 10, 12, 14, 12, 22, 20, 10, 50])
    used = {c["model_key"] for c in res["calls"] if c["model_key"]}
    missing = sorted({normalize_model(c["model"]) for c in res["calls"] if not c["model_key"] and c["model"]})
    keys = sorted(prices.keys(), key=lambda k: (k not in used, prices[k].get("proveedor", ""), k))
    row = 7
    for k in keys:
        p = prices[k]
        vals = [k, p.get("proveedor"), p.get("entrada"), p.get("salida"), p.get("cache_lectura"),
                p.get("cache_escritura"), p.get("min_cache"), p.get("alternativa", ""), p.get("sucesor", ""),
                "Sí" if p.get("verificado") else "Verificar", ("EN USO · " if k in used else "") + p.get("notas", "")]
        for i, v in enumerate(vals, 1):
            cell = ws_pr.cell(row=row, column=i, value=v)
            if 3 <= i <= 6:
                cell.fill = PatternFill("solid", fgColor=INPUT)
                cell.number_format = "0.000"
        if k in used:
            ws_pr.cell(row=row, column=1).font = Font(bold=True)
        row += 1
    for m in missing:
        vals = [m, guess_provider(m), None, None, None, None, None, "", "", "FALTA", "Sin precio: complétalo"]
        for i, v in enumerate(vals, 1):
            cell = ws_pr.cell(row=row, column=i, value=v)
            cell.fill = PatternFill("solid", fgColor="FDE2E1" if i not in (3, 4, 5, 6) else INPUT)
        row += 1
    PR = f"Precios!$A$7:$F${row + 50}"

    # ---- Detalle llamadas (costos con fórmula)
    cols = ["Workflow", "Workflow ID", "Ejecución", "Estado", "Fecha", "Nodo", "Tipo", "Tipo de nodo", "Proveedor",
            "Modelo (precio)", "Modelo reportado", "Iteración", "Tokens entrada", "Tokens salida", "Tokens caché leídos",
            "Estimado", "max_tokens", "Costo entrada USD", "Costo salida USD", "Costo total USD", "Costo total PEN", "Facturación"]
    header(ws_dt, 1, cols, [34, 20, 11, 9, 17, 26, 9, 18, 11, 20, 22, 9, 12, 12, 12, 9, 10, 13, 13, 13, 13, 16])
    name_by_wf = {r["workflow_id"]: r["name"] for r in res["workflows"]}
    calls_sorted = sorted(res["calls"], key=lambda c: (name_by_wf.get(c["workflow_id"], ""), str(c["started_at"]), c["execution_id"], c["node"], c["run_index"]))
    for i, c in enumerate(calls_sorted, 2):
        model_key = c["model_key"] or normalize_model(c["model"])
        vals = [name_by_wf.get(c["workflow_id"], c["workflow_id"]), c["workflow_id"], c["execution_id"], c["status"],
                str(c["started_at"] or "")[:16].replace("T", " "), c["node"], "LLM" if c["kind"] == "llm" else "Embedding",
                c["node_type"], c["provider"], model_key, c["model"], c["run_index"] + 1, c["input"], c["output"],
                c["cache_read"], "Sí" if c["estimated"] else "No", c["max_tokens"]]
        for j, v in enumerate(vals, 1):
            ws_dt.cell(row=i, column=j, value=v)
        free = c["provider"] in FREE_PROVIDERS
        ws_dt.cell(row=i, column=18, value=0 if free else
                   f"=IFERROR(((M{i}-O{i})*VLOOKUP(J{i},{PR},3,FALSE)+O{i}*IFERROR(VLOOKUP(J{i},{PR},5,FALSE)*1,VLOOKUP(J{i},{PR},3,FALSE)))/1000000,0)")
        ws_dt.cell(row=i, column=19, value=0 if free else f"=IFERROR(N{i}*VLOOKUP(J{i},{PR},4,FALSE)/1000000,0)")
        ws_dt.cell(row=i, column=20, value=f"=R{i}+S{i}")
        ws_dt.cell(row=i, column=21, value=f"=T{i}*{TC}")
        ws_dt.cell(row=i, column=22, value="Créditos n8n" if c.get("gateway") else ("Local (gratis)" if free else "API del proveedor"))
        for j in (13, 14, 15):
            ws_dt.cell(row=i, column=j).number_format = intf
        for j in (18, 19, 20):
            ws_dt.cell(row=i, column=j).number_format = usd
        ws_dt.cell(row=i, column=21).number_format = pen
    last_dt = max(2, len(calls_sorted) + 1)
    ws_dt.auto_filter.ref = f"A1:V{last_dt}"
    D = lambda col: f"'Detalle llamadas'!${col}$2:${col}${last_dt}"

    # ---- Oportunidades
    ocols = ["ID", "Prioridad", "Categoría", "Workflow", "Workflow ID", "Nodo", "Hallazgo (evidencia)", "Recomendación",
             "Cambio concreto en n8n", "Ahorro por sí sola USD/mes", "Ahorro incremental USD/mes (sin doble conteo)",
             "Ahorro incremental PEN/mes", "Esfuerzo", "Riesgo", "Confianza", "¿Aplicar?"]
    header(ws_op, 1, ocols, [7, 9, 22, 30, 19, 24, 60, 50, 55, 13, 15, 13, 9, 9, 10, 11])
    pfill = {"Alta": "FDE2E1", "Media": "FEF3C7", "Baja": "E0F2FE", "Info": "EEF2F7"}
    for i, o in enumerate(res["opportunities"], 2):
        vals = [o["id"], o["prioridad"], o["categoria"], o["workflow"], o["workflow_id"], o["nodo"], o["hallazgo"],
                o["recomendacion"], o["cambio"], o["ahorro_usd_mes"], o["ahorro_incremental_usd_mes"], f"=K{i}*{TC}",
                o["esfuerzo"], o["riesgo"], o["confianza"], "Pendiente"]
        for j, v in enumerate(vals, 1):
            cell = ws_op.cell(row=i, column=j, value=v)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws_op.cell(row=i, column=2).fill = PatternFill("solid", fgColor=pfill.get(o["prioridad"], "FFFFFF"))
        ws_op.cell(row=i, column=10).number_format = usd2
        ws_op.cell(row=i, column=11).number_format = usd2
        ws_op.cell(row=i, column=12).number_format = pen
        ws_op.cell(row=i, column=16).fill = PatternFill("solid", fgColor=INPUT)
    last_op = max(2, len(res["opportunities"]) + 1)
    dv = DataValidation(type="list", formula1='"Pendiente,Sí,No"', allow_blank=True)
    ws_op.add_data_validation(dv)
    dv.add(f"P2:P{last_op}")
    ws_op.auto_filter.ref = f"A1:P{last_op}"

    # ---- Por workflow
    wcols = ["Workflow", "Workflow ID", "Activo", "Disparador", "Ejecuciones analizadas", "Con error", "% error",
             "Llamadas LLM", "Llamadas embeddings", "Tokens entrada", "Tokens salida", "Ratio entrada:salida",
             "Costo muestra USD", "Costo por ejecución USD", "Ejecuciones / mes", "Fuente del volumen",
             "Proyección mensual USD", "Proyección mensual PEN", "Ahorro potencial USD/mes", "% ahorro"]
    header(ws_wf, 1, wcols, [38, 20, 8, 12, 12, 9, 8, 10, 11, 13, 12, 11, 13, 13, 12, 34, 14, 14, 14, 9])
    wfs = sorted(res["workflows"], key=lambda r: -r["monthly_cost"])
    for i, r in enumerate(wfs, 2):
        vals = [r["name"], r["workflow_id"], "Sí" if r["active"] else "No", r["trigger"], r["executions"], r["errors"],
                f"=IFERROR(F{i}/E{i},0)", r["llm_calls"], r["emb_calls"],
                f"=SUMIFS({D('M')},{D('B')},B{i})", f"=SUMIFS({D('N')},{D('B')},B{i})",
                f"=IFERROR(J{i}/K{i},0)", f"=SUMIFS({D('T')},{D('B')},B{i})", f"=IFERROR(M{i}/{r['factor_base'] or 1},0)",
                r["monthly_execs"], r["volume_source"], f"=N{i}*O{i}", f"=Q{i}*{TC}",
                f"=SUMIFS(Oportunidades!$K$2:$K${last_op},Oportunidades!$E$2:$E${last_op},B{i})", f"=IFERROR(S{i}/Q{i},0)"]
        for j, v in enumerate(vals, 1):
            ws_wf.cell(row=i, column=j, value=v)
        ws_wf.cell(row=i, column=7).number_format = "0%"
        ws_wf.cell(row=i, column=20).number_format = "0%"
        ws_wf.cell(row=i, column=12).number_format = "0.0"
        for j in (10, 11):
            ws_wf.cell(row=i, column=j).number_format = intf
        ws_wf.cell(row=i, column=15).number_format = "#,##0.0"
        for j in (13, 14):
            ws_wf.cell(row=i, column=j).number_format = usd
        ws_wf.cell(row=i, column=17).number_format = usd2
        ws_wf.cell(row=i, column=19).number_format = usd2
        ws_wf.cell(row=i, column=18).number_format = pen
    last_wf = max(2, len(wfs) + 1)
    ws_wf.conditional_formatting.add(f"Q2:Q{last_wf}", DataBarRule(start_type="min", end_type="max", color="0F766E"))

    # ---- Por nodo y modelo
    ncols = ["Workflow", "Workflow ID", "Nodo", "Tipo de nodo", "Proveedor", "Modelo", "Llamadas", "Llamadas por ejecución",
             "Entrada promedio", "Salida promedio", "Salida p95", "Entrada máx.", "max_tokens configurado", "Prompt caching",
             "Tokens entrada", "Tokens salida", "Costo entrada USD", "Costo salida USD", "Costo total USD", "% costo en salida",
             "Factor mensual", "Proyección mensual USD", "Proyección mensual PEN"]
    header(ws_nd, 1, ncols, [34, 20, 26, 18, 11, 20, 9, 10, 11, 11, 10, 11, 11, 11, 13, 12, 13, 13, 13, 10, 10, 14, 14])
    nds = sorted(res["nodes"], key=lambda r: -r["monthly_cost"])
    for i, r in enumerate(nds, 2):
        crit = f"{D('B')},B{i},{D('F')},C{i}"
        vals = [r["workflow"], r["workflow_id"], r["node"], r["node_type"], r["provider"], r["model"], r["calls"],
                round(r["calls_per_exec"], 2), round(r["avg_in"]), round(r["avg_out"]), r["p95_out"], r["max_in"],
                r["max_tokens"], r["prompt_caching"] or ("detectado" if r["cache_read"] else "no"),
                f"=SUMIFS({D('M')},{crit})", f"=SUMIFS({D('N')},{crit})", f"=SUMIFS({D('R')},{crit})",
                f"=SUMIFS({D('S')},{crit})", f"=Q{i}+R{i}", f"=IFERROR(R{i}/S{i},0)", r["factor"],
                f"=S{i}*U{i}", f"=V{i}*{TC}"]
        for j, v in enumerate(vals, 1):
            ws_nd.cell(row=i, column=j, value=v)
        for j in (9, 10, 11, 12, 15, 16):
            ws_nd.cell(row=i, column=j).number_format = intf
        for j in (17, 18, 19):
            ws_nd.cell(row=i, column=j).number_format = usd
        ws_nd.cell(row=i, column=20).number_format = "0%"
        ws_nd.cell(row=i, column=21).number_format = "0.000"
        ws_nd.cell(row=i, column=22).number_format = usd2
        ws_nd.cell(row=i, column=23).number_format = pen
    ws_nd.auto_filter.ref = f"A1:W{max(2, len(nds) + 1)}"

    # ---- Herramientas
    header(ws_tl, 1, ["Workflow", "Workflow ID", "Herramienta", "Ejecuciones de la herramienta", "Tokens devueltos (prom.)",
                      "Tokens devueltos (máx.)", "Tokens devueltos (total)"], [36, 20, 30, 14, 14, 14, 14])
    for i, t in enumerate(sorted(res["tools"], key=lambda t: -t["total"]), 2):
        for j, v in enumerate([t["workflow"], t["workflow_id"], t["node"], t["runs"], round(t["avg"]), t["max"], t["total"]], 1):
            ws_tl.cell(row=i, column=j, value=v).number_format = intf if j >= 4 else "General"

    # ---- Resumen
    ws_res.column_dimensions["A"].width = 44
    ws_res.column_dimensions["B"].width = 22
    ws_res.column_dimensions["C"].width = 4
    for col, wdt in zip("DEFGH", (78, 16, 11, 14, 14)):
        ws_res.column_dimensions[col].width = wdt
    ws_res["A1"] = "FinOps de tokens · n8n"
    ws_res["A1"].font = Font(bold=True, size=18, color=NAVY)
    ws_res["A2"] = f"Instancia: {instancia or '—'}"
    ws_res["A3"] = f"Generado: {res['generated'].astimezone().strftime('%Y-%m-%d %H:%M')} · muestra: últimas {args.n} ejecuciones por workflow"
    ws_res["A2"].font = ws_res["A3"].font = Font(color="475569")
    kpis = [
        ("Workflows con IA analizados", f"=COUNTA('Por workflow'!$B$2:$B${last_wf})", intf),
        ("Ejecuciones analizadas", f"=SUM('Por workflow'!$E$2:$E${last_wf})", intf),
        ("Llamadas a modelos (LLM + embeddings)", f"=COUNTA({D('C')})", intf),
        ("Tokens de entrada", f"=SUM({D('M')})", intf),
        ("Tokens de salida", f"=SUM({D('N')})", intf),
        ("Ratio entrada : salida", "=IFERROR(B8/B9,0)", "0.0"),
        ("Costo de la muestra (USD)", f"=SUM({D('T')})", usd),
        ("Costo de la muestra (PEN)", f"=B11*{TC}", pen),
        ("Proyección mensual (USD)", f"=SUM('Por workflow'!$Q$2:$Q${last_wf})", usd2),
        ("Proyección mensual (PEN)", f"=B13*{TC}", pen),
        ("Ahorro potencial identificado (USD/mes)", f"=SUM(Oportunidades!$K$2:$K${last_op})", usd2),
        ("Ahorro potencial identificado (PEN/mes)", f"=B15*{TC}", pen),
        ("Ahorro potencial (% del gasto mensual)", "=IFERROR(B15/B13,0)", "0%"),
        ("Oportunidades detectadas", f"=COUNTA(Oportunidades!$A$2:$A${last_op})", intf),
    ]
    ws_res["A4"] = "Indicador"
    ws_res["B4"] = "Valor"
    for c in ("A4", "B4"):
        ws_res[c].font, ws_res[c].fill = hfont, hfill
    for i, (k, f, fmt) in enumerate(kpis, 5):
        ws_res.cell(row=i, column=1, value=k).border = border
        cell = ws_res.cell(row=i, column=2, value=f)
        cell.number_format, cell.border = fmt, border
        if k.startswith(("Proyección mensual (USD)", "Ahorro potencial identificado (USD")):
            cell.font = Font(bold=True, color=TEAL, size=12)
            ws_res.cell(row=i, column=1).font = Font(bold=True)
    # top oportunidades (valores)
    ws_res["D4"] = "Top oportunidades"
    ws_res["E4"] = "Ahorro USD/mes"
    ws_res["F4"] = "Prioridad"
    for c in ("D4", "E4", "F4"):
        ws_res[c].font, ws_res[c].fill = hfont, hfill
    top = [o for o in res["opportunities"] if o["prioridad"] != "Info"][:8]
    for i, o in enumerate(top, 5):
        ws_res.cell(row=i, column=4, value=f"{o['id']} · {o['categoria']} — {o['workflow'][:32]} / {o['nodo'][:24]}")
        ws_res.cell(row=i, column=5, value=o["ahorro_usd_mes"]).number_format = usd2
        ws_res.cell(row=i, column=6, value=o["prioridad"]).fill = PatternFill("solid", fgColor=pfill.get(o["prioridad"], "FFFFFF"))
    # gráfico costo mensual por workflow
    if wfs:
        ch = BarChart()
        ch.type = "bar"
        ch.title = "Proyección mensual por workflow (USD)"
        ch.y_axis.title = "USD/mes"
        n_top = min(len(wfs), 10)
        data = Reference(ws_wf, min_col=17, min_row=1, max_row=1 + n_top)
        cats = Reference(ws_wf, min_col=1, min_row=2, max_row=1 + n_top)
        ch.add_data(data, titles_from_data=True)
        ch.set_categories(cats)
        ch.legend = None
        ch.height, ch.width = 9, 22
        ch.x_axis.scaling.orientation = "maxMin"
        ws_res.add_chart(ch, "A22")

    # ---- Metodología
    notes = [
        ("Fuente de tokens", "tokenUsage / metadata.tracing (gen_ai.usage.*) de cada sub-nodo de modelo en las ejecuciones de n8n. "
                             "Embeddings: n8n no reporta tokens; se estiman con 1 token ≈ 4 caracteres (columna Estimado = Sí)."),
        ("Costo", "Tokens × precio de la pestaña Precios (USD/MTok). Los tokens de razonamiento (thinking) vienen incluidos en la salida."),
        ("Proyección mensual", "Costo promedio por ejecución de la muestra × ejecuciones por mes (conteo real de los últimos días por la API, "
                               "ritmo de la muestra o valor indicado por el usuario; ver 'Fuente del volumen')."),
        ("Ahorros", "Estimaciones prudentes por regla (caché: lecturas a precio de caché menos escrituras; contexto creciente: 40% del re-envío; "
                    "prompt base: 30%; salida extensa: 25% de la salida; modelo: diferencia de precio; Batch API: 50%). "
                    "El total usa el ahorro incremental: las mejoras sobre un mismo nodo se aplican en cadena, de mayor a menor, para no contar dos veces. "
                    "Validar en producción antes de dar por hecho el ahorro."),
        ("Gateway n8n", "Si 'Facturación' = Créditos n8n, el gasto real se descuenta de créditos de n8n; el USD mostrado es el equivalente a precio de API."),
        ("Limitaciones", "La muestra puede no ser representativa (pocas ejecuciones, pruebas manuales). n8n no reporta tokens de caché en todos los nodos. "
                         "Precios de OpenAI/Google marcados 'Verificar' son referenciales."),
        ("Cómo recalcular", "Edita precios o tipo de cambio en la pestaña Precios: los costos, proyecciones y ahorros en PEN se recalculan solos. "
                            "Los ahorros en USD de Oportunidades son fijos (calculados al generar)."),
    ]
    ws_nt.column_dimensions["A"].width = 22
    ws_nt.column_dimensions["B"].width = 120
    ws_nt["A1"] = "Metodología y supuestos"
    ws_nt["A1"].font = Font(bold=True, size=14, color=NAVY)
    for i, (k, v) in enumerate(notes, 3):
        ws_nt.cell(row=i, column=1, value=k).font = Font(bold=True)
        ws_nt.cell(row=i, column=2, value=v).alignment = Alignment(wrap_text=True, vertical="top")
        ws_nt.row_dimensions[i].height = 48

    for ws in (ws_res, ws_op, ws_wf, ws_nd, ws_dt, ws_tl, ws_pr, ws_nt):
        ws.sheet_view.showGridLines = ws not in (ws_res, ws_nt)
    wb.save(path)


CALC_TEMPLATE = os.path.join(HERE, "..", "assets", "calculadora.html")


def calc_data(res, prices_doc, instancia, args):
    """Datos para la calculadora HTML: solo métricas (sin prompts ni datos de clientes)."""
    prices = prices_doc["modelos"]
    opps_by = defaultdict(list)
    for o in res["opportunities"]:
        opps_by[(o["workflow_id"], o["nodo"])].append(o["categoria"])
    used = set()
    wfs = []
    for w in sorted(res["workflows"], key=lambda r: -r["monthly_cost"]):
        wid = w["workflow_id"]
        wf = next((x for x in [res.get("_wf_objs", {}).get(wid)] if x), None) or {}
        mem = [n for n in (wf.get("nodes") or []) if short_type(n.get("type", "")) in MEMORY_TYPES]
        # ¿El prompt de sistema cambia en cada ejecución (fecha/hora con $now)? Rompe el caché entre mensajes.
        dinamico = False
        for n in wf.get("nodes") or []:
            st = short_type(n.get("type", ""))
            if st in ("agent", "chainLlm", "openAiAssistant") or (n.get("parameters") or {}).get("_dynamicPrompt"):
                txt = json.dumps(n.get("parameters") or {}, ensure_ascii=False)
                if "_dynamicPrompt" in txt or re.search(r"\$now|\$today|new Date\(", txt):
                    dinamico = True
        ventana = None
        if mem:
            ventana = int((mem[0].get("parameters") or {}).get("contextWindowLength") or 5)
        n_ai = w.get("ai_execs") or 0
        nodos = []
        for r in [x for x in res["nodes"] if x["workflow_id"] == wid]:
            cs = r["calls_list"]
            k = len(cs) / n_ai if n_ai else 0
            avg_in = r["tot_in"] / len(cs) if cs else 0
            B = float(r["min_in"])
            L = avg_in - B
            if L < 0:
                B, L = avg_in, 0.0
            cats = opps_by.get((wid, r["node"]), [])
            pr = prices.get(r["model"]) or {}
            rec = {}
            if "Prompt caching" in cats:
                rec["cache"] = "mensaje"
            if "Prompt caching sin verificar" in cats:
                rec["cache"] = "verificar"
            if "Prompt base largo" in cats:
                rec["prompt"] = 30
            if any(c.startswith("Contexto creciente") for c in cats):
                rec["loop"] = 40
            if "Salida extensa" in cats:
                rec["out"] = 25
            if "Migrar a modelo sucesor" in cats and pr.get("sucesor"):
                rec["model"] = pr["sucesor"]
            used.update(m for m in (r["model"], pr.get("sucesor"), pr.get("alternativa")) if m)
            # salida de la última llamada de cada ejecución (respuesta final): base del historial de memoria
            last = {}
            for c in cs:
                last[c["execution_id"]] = c["output"]
            nodos.append(dict(
                name=r["node"], kind=r["kind"], provider=r["provider"], model=r["model"], model_reported=r["model_reported"],
                k=round(k, 4), B=round(B, 1), L=round(L, 1), O=round(r["avg_out"], 1), p95_out=r["p95_out"],
                max_tokens=r["max_tokens"], cache="5m" if r["cache_read"] else "no", cache_cfg=r["prompt_caching"] or "",
                alt=pr.get("alternativa") if pr.get("alternativa") in prices else None,
                gateway=r["gateway"], final_out=round(statistics.mean(last.values()), 1) if last else 0, rec=rec,
                llamadas=[dict(e=c["execution_id"], i=c["run_index"], inp=c["input"], out=c["output"], est=c["estimated"],
                               err=c.get("status") in ("error", "crashed")) for c in cs[:400]]))
        llm = [n for n in nodos if n["kind"] == "llm"]
        final_out = max((n["final_out"] for n in llm), default=0)
        mem_opp = any(o["categoria"] == "Memoria con ventana grande" and o["workflow_id"] == wid for o in res["opportunities"])
        wfs.append(dict(
            id=wid, name=w["name"], trigger=w["trigger"], active=w["active"], muestra=w["executions"], muestra_ia=n_ai,
            errores=w["errors"], mes=w["monthly_execs"], ai_mes=w["factor"] * n_ai, fuente=w["volume_source"],
            ventana=ventana, ventana_rec=6 if mem_opp else ventana, prompt_dinamico=dinamico,
            hist=round(final_out + 60) if ventana else 0, nodos=nodos))
    modelos = {k: {f: v.get(f) for f in ("proveedor", "entrada", "salida", "cache_lectura", "cache_escritura", "min_cache",
                                         "sucesor", "alternativa", "verificado")} for k, v in prices.items()}
    return dict(
        instancia=instancia, generado=res["generated"].strftime("%Y-%m-%d %H:%M UTC"), tipo_cambio=prices_doc.get("tipo_cambio_usd_pen", 3.75),
        muestra_n=args.n, en_uso=sorted(used), precios=modelos, workflows=wfs,
        oportunidades=[{k: o.get(k) for k in ("id", "prioridad", "categoria", "workflow", "workflow_id", "nodo", "hallazgo",
                                               "cambio", "ahorro_incremental_usd_mes", "esfuerzo", "riesgo")}
                       for o in res["opportunities"]])


def build_calculator(data, path):
    tpl = open(CALC_TEMPLATE, encoding="utf-8").read()
    payload = json.dumps(data, ensure_ascii=False, default=str).replace("</", "<\\/").replace("<!--", "<\\u0021--")
    assert "__FINOPS_DATA__" in tpl
    with open(path, "w", encoding="utf-8") as f:
        f.write(tpl.replace("__FINOPS_DATA__", payload))


def recalc_with_libreoffice(path):
    """Guarda valores calculados en el archivo (útil para vistas previas que no calculan fórmulas)."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return False
    tmp = tempfile.mkdtemp()
    try:
        subprocess.run([soffice, "--headless", "--calc", "--convert-to", "xlsx:Calc MS Excel 2007 XML", "--outdir", tmp, path],
                       check=True, capture_output=True, timeout=180)
        out = os.path.join(tmp, os.path.basename(path))
        if os.path.exists(out):
            shutil.move(out, path)
            return True
    except (subprocess.SubprocessError, OSError):
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return False


# ----------------------------------------------------------------------------
def cmd_analyze(a):
    prices_doc = json.load(open(a.precios))
    if a.tipo_cambio:
        prices_doc["tipo_cambio_usd_pen"] = a.tipo_cambio
    prices = prices_doc["modelos"]
    workflows, executions, calls, tools, volumen, instancia = {}, [], [], [], {}, a.instancia or ""
    if a.raw_dir:
        w, e, c, t, v, inst = load_raw_dir(a.raw_dir, prices)
        workflows.update(w); executions += e; calls += c; tools += t; volumen.update(v)
        instancia = instancia or inst
    if a.records:
        w, e, c, t, v, inst = load_records(a.records, prices)
        workflows.update(w); executions += e; calls += c; tools += t; volumen.update(v)
        instancia = instancia or inst
    if not calls:
        sys.exit("No se encontraron llamadas a modelos en los datos. ¿Las ejecuciones guardan datos (Save execution data)?")
    res = analyze(workflows, executions, calls, tools, volumen, prices, a)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
    build_excel(res, prices_doc, instancia, a.out, a)
    recalculated = False if a.sin_recalculo else recalc_with_libreoffice(a.out)

    tc = prices_doc.get("tipo_cambio_usd_pen", 3.75)
    total_month = sum(r["monthly_cost"] for r in res["workflows"])
    total_save = sum(o["ahorro_incremental_usd_mes"] for o in res["opportunities"])
    summary = dict(
        instancia=instancia, archivo_excel=os.path.abspath(a.out), recalculado=recalculated, tipo_cambio=tc,
        ejecuciones=len(res["executions"]), llamadas=len(res["calls"]),
        tokens_entrada=sum(c["input"] for c in res["calls"]), tokens_salida=sum(c["output"] for c in res["calls"]),
        costo_muestra_usd=round(sum(c["cost"] for c in res["calls"]), 6),
        proyeccion_mensual_usd=round(total_month, 4), proyeccion_mensual_pen=round(total_month * tc, 2),
        ahorro_potencial_usd_mes=round(total_save, 4), ahorro_potencial_pen_mes=round(total_save * tc, 2),
        modelos_sin_precio=sorted({normalize_model(c["model"]) for c in res["calls"] if not c["model_key"] and c["model"]}),
        volumen_desconocido=[r["name"] for r in res["workflows"] if r["volume_source"].startswith("DESCONOCIDO")],
        workflows=[{k: (round(v, 4) if isinstance(v, float) else v) for k, v in r.items()} for r in
                   sorted(res["workflows"], key=lambda r: -r["monthly_cost"])],
        oportunidades=[{k: o[k] for k in ("id", "prioridad", "categoria", "workflow", "workflow_id", "nodo", "hallazgo",
                                          "recomendacion", "cambio", "ahorro_usd_mes", "ahorro_incremental_usd_mes",
                                          "esfuerzo", "riesgo", "confianza")}
                       for o in res["opportunities"]],
    )
    calc_path = None
    if not a.sin_calculadora:
        calc_path = os.path.splitext(a.out)[0] + "_calculadora.html"
        build_calculator(calc_data(res, prices_doc, instancia, a), calc_path)
        summary["archivo_calculadora"] = os.path.abspath(calc_path)
    sp = os.path.splitext(a.out)[0] + "_resumen.json"
    json.dump(summary, open(sp, "w"), ensure_ascii=False, indent=2, default=str)
    print(f"Excel: {os.path.abspath(a.out)}{' (valores recalculados)' if recalculated else ''}")
    print(f"Resumen JSON: {os.path.abspath(sp)}")
    if calc_path:
        print(f"Calculadora: {os.path.abspath(calc_path)}")
    print(f"Ejecuciones {summary['ejecuciones']} · llamadas {summary['llamadas']} · entrada {summary['tokens_entrada']:,} tok · salida {summary['tokens_salida']:,} tok")
    print(f"Proyección mensual: USD {total_month:,.2f} (PEN {total_month*tc:,.2f}) · ahorro potencial: USD {total_save:,.2f}/mes "
          f"({(total_save/total_month if total_month else 0):.0%}) · {len(res['opportunities'])} oportunidades")
    if summary["modelos_sin_precio"]:
        print("AVISO modelos sin precio:", ", ".join(summary["modelos_sin_precio"]))
    if summary["volumen_desconocido"]:
        print("AVISO volumen mensual desconocido (usa --ejecuciones-mes):", "; ".join(summary["volumen_desconocido"]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="Descargar datos por la API REST de n8n")
    f.add_argument("--url", required=True, help="URL de la instancia (cualquier URL del editor sirve)")
    f.add_argument("--n", type=int, default=50, help="Últimas N ejecuciones por workflow (default 50)")
    f.add_argument("--out", required=True)
    f.add_argument("--workflow-ids", help="Lista separada por comas (por defecto: todos los que tienen IA)")
    f.add_argument("--api-key-env", default="N8N_API_KEY")
    f.add_argument("--dias-volumen", type=int, default=30)
    f.add_argument("--max-paginas-volumen", type=int, default=20)
    f.add_argument("--include-archived", action="store_true")
    f.set_defaults(func=cmd_fetch)

    z = sub.add_parser("analyze", help="Calcular costos/oportunidades y generar el Excel")
    z.add_argument("--raw-dir")
    z.add_argument("--records")
    z.add_argument("--out", required=True, help="Ruta del .xlsx a generar")
    z.add_argument("--precios", default=DEFAULT_PRICES)
    z.add_argument("--tipo-cambio", type=float)
    z.add_argument("--instancia")
    z.add_argument("--n", type=int, default=50, help="Solo informativo: tamaño de muestra usado")
    z.add_argument("--ejecuciones-mes", nargs="*", help="Volumen mensual: '1200' para todos o 'WFID=1200' por workflow")
    z.add_argument("--umbral-prompt-base", type=int, default=3000)
    z.add_argument("--umbral-salida-simple", type=int, default=300)
    z.add_argument("--umbral-memoria", type=int, default=10)
    z.add_argument("--umbral-herramienta", type=int, default=1500)
    z.add_argument("--umbral-batch", type=float, default=1.0, help="USD/mes mínimo para sugerir Batch API")
    z.add_argument("--umbral-alta", type=float, default=10.0, help="USD/mes para prioridad Alta")
    z.add_argument("--umbral-media", type=float, default=1.0, help="USD/mes para prioridad Media")
    z.add_argument("--sin-recalculo", action="store_true", help="No usar LibreOffice para guardar valores")
    z.add_argument("--sin-calculadora", action="store_true", help="No generar la calculadora HTML interactiva")
    z.set_defaults(func=cmd_analyze)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
