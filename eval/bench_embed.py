"""Benchmark: local bge-small (fastembed, CPU) vs OpenRouter paid embeddings, on real page chunks.

Measures what matters for the staged queue: model load time, latency of a stage-A call
(1 query + 20 snippets), latency of a stage-B call (one page = ~12 chunks), bulk throughput,
$ cost, and agreement of the top-6 selection with the paid model (quality proxy).
"""
import json, sys, time, glob
import numpy as np
sys.path.insert(0, ".")
from ara.embedder import LocalEmbedder, OpenRouterEmbedder, chunk_text, cosine

texts = []
for f in glob.glob("runs/dev/*.json") + glob.glob("runs/eval/*/*.json"):
    d = json.load(open(f))
    for n in d.get("notes", []):
        texts.append(n["fact"])
    for t in (d.get("page_text") or {}).values():
        texts += chunk_text(t)
src = json.load(open("runs/dev/t1.json"))
if len(texts) < 300:   # no stored page text yet: pull the smoke run's source pages once
    from ara.providers import ParallelExtractor
    pages = ParallelExtractor().extract([s["url"] for s in src["sources"].values()])
    for p in pages.values():
        texts += chunk_text(p.text)
queries = [s["text"] for s in src["goal"]["sub_questions"]]
chunks = [t for t in texts if len(t) > 200][:400]
snips = [t[:300] for t in texts][:200]
print(f"{len(chunks)} chunks, {len(snips)} snippets, {len(queries)} queries")

def bench(make):
    t = time.time(); e = make(); load = time.time() - t
    e.embed(["warm up"])
    lat_a = []
    for q in queries:
        t = time.time(); e.embed([q], kind="query"); e.embed(snips[:20]); lat_a.append(time.time() - t)
    lat_b = []
    for i in range(0, 120, 12):
        t = time.time(); e.embed(chunks[i:i + 12]); lat_b.append(time.time() - t)
    t = time.time(); M = e.embed(chunks); bulk = time.time() - t
    Q = e.embed(queries, kind="query")
    tops = [set(np.argsort(-cosine(q, M))[:6].tolist()) for q in Q]
    return e, {"model": e.name, "load_s": round(load, 2),
               "stageA_p50_ms": round(1000 * float(np.median(lat_a))), "stageB_p50_ms": round(1000 * float(np.median(lat_b))),
               "bulk_chunks_per_s": round(len(chunks) / bulk, 1), "cost_usd": round(getattr(e, "cost_usd", 0), 6)}, tops

rows, tops = [], {}
for make in (LocalEmbedder, lambda: OpenRouterEmbedder("openai/text-embedding-3-small"),
             lambda: OpenRouterEmbedder("qwen/qwen3-embedding-8b")):
    e, r, t = bench(make); rows.append(r); tops[r["model"]] = t
# Quality: Jev-judged relevance of every (query, chunk) pair as labels -> precision@6 per embedder
from concurrent.futures import ThreadPoolExecutor
from ara.filtering import _judge_passages
from ara.clients import LLM
from ara.config import Config
from ara.metrics import Metrics
cfg, jm = Config(), Metrics()
labels = {}
def lab(qi):
    return qi, _judge_passages(LLM(), src["objective"], queries[qi], [(None, c) for c in chunks], cfg, jm)
with ThreadPoolExecutor(4) as ex:
    for qi, sc in ex.map(lab, range(len(queries))):
        labels[qi] = np.array(sc)
print("label judge cost $", jm.summary()["cost_usd"])
ref = tops["openrouter:openai/text-embedding-3-small"]
for r in rows:
    r["top6_overlap_vs_te3small"] = round(float(np.mean([len(a & b) / 6 for a, b in zip(tops[r["model"]], ref)])), 2)
    t = tops[r["model"]]
    r["precision@6_jev"] = round(float(np.mean([np.mean(labels[qi][list(t[qi])] >= 1.0) for qi in range(len(queries))])), 3)
    r["mean_jev_rel@6"] = round(float(np.mean([labels[qi][list(t[qi])].mean() for qi in range(len(queries))])), 3)
    print(json.dumps(r))
oracle = np.mean([np.mean(np.sort(labels[qi])[::-1][:6] >= 1.0) for qi in range(len(queries))])
rand = np.mean([np.mean(labels[qi] >= 1.0) for qi in range(len(queries))])
print("oracle precision@6", round(float(oracle), 3), "random", round(float(rand), 3))
rows.append({"model": "oracle (Jev top-6)", "precision@6_jev": round(float(oracle), 3)})
rows.append({"model": "random 6", "precision@6_jev": round(float(rand), 3)})
json.dump(rows, open("results/embed_bench.json", "w"), indent=1)
