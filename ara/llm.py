"""Two model clients, both through OpenRouter (key from OPENROUTER_API_KEY, never printed):

* `chat()`  - generator model (DeepSeek V3.2) for planning, rewriting, extraction, synthesis.
* `jev()`   - Jev (TypeSafe decision model, OpenRouter /api/alpha/decisions) for EVERY judgment:
              relevance, the end-of-round "has the question been answered?" verifier, and grading.
              Jev returns calibrated structured answers (`noul` = P(true), `score` = expected
              ordinal over criteria, `choice`), never free text, so it cannot be argued with.

Same shape as defi-vuln-rag/llm.py (`gen_model` + `jev`), plus metrics: every call records
prompt/completion tokens, the OpenRouter-billed `usage.cost`, and latency.
"""
from __future__ import annotations
import json, os, re, time
import requests
from .config import GEN_MODEL, JEV_MODEL, OPENROUTER_CHAT, OPENROUTER_DECISIONS

_S = requests.Session()


def _headers():
    return {"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"], "Content-Type": "application/json"}


def _post(url, body, tries=5, timeout=180):
    err = None
    for i in range(tries):
        try:
            r = _S.post(url, headers=_headers(), json=body, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code}: {r.text[:300]}"
            if r.status_code in (400, 401, 402, 403, 404):
                break
        except requests.RequestException as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(2 ** i)
    raise RuntimeError(f"OpenRouter call failed: {err}")


def chat(prompt, metrics=None, model=GEN_MODEL, temperature=0.0, max_tokens=2000, system=None):
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    t = time.time()
    r = _post(OPENROUTER_CHAT, {"model": model, "messages": msgs, "temperature": temperature,
                                "max_tokens": max_tokens, "usage": {"include": True}})
    lat = time.time() - t
    u = r.get("usage") or {}
    if metrics:
        metrics.add_llm(model, u.get("prompt_tokens"), u.get("completion_tokens"), u.get("cost"), lat)
    return r["choices"][0]["message"]["content"] or ""


def parse_json(text, default=None):
    """Pull the first JSON object/array out of a model reply (tolerates ```json fences)."""
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    cand = m.group(1) if m else text
    for pat in (r"\{[\s\S]*\}", r"\[[\s\S]*\]"):
        mm = re.search(pat, cand)
        if mm:
            try:
                return json.loads(mm.group(0))
            except json.JSONDecodeError:
                continue
    return default


def chat_json(prompt, metrics=None, default=None, **kw):
    out = parse_json(chat(prompt, metrics, **kw), None)
    if out is None:  # one retry with a stricter nudge
        out = parse_json(chat(prompt + "\n\nReturn ONLY valid JSON.", metrics, **kw), default)
    return out


def jev(state, questions, metrics=None, model=JEV_MODEL):
    """One Jev decisions call. `questions` = {name: {"type": "noul"|"score"|"choice", ...}}."""
    t = time.time()
    r = _post(OPENROUTER_DECISIONS, {"model": model, "state": state, "questions": questions}, timeout=120)
    lat = time.time() - t
    u = r.get("usage") or {}
    if metrics:
        metrics.add_llm("jev:" + r.get("model", model), u.get("input_tokens"), u.get("output_tokens"),
                        u.get("cost"), lat)
    return r["answers"]


def noul(answers, key, default=0.0):
    a = answers.get(key) or {}
    return float(a.get("noul", default) or default)


def score(answers, key, default=0.0):
    a = answers.get(key) or {}
    return float(a.get("score", default) or default)
