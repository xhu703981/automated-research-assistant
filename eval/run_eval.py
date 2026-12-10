"""Run every config on every eval item, concurrently (bounded), saving one JSON + JSONL trace per run.

  python eval/run_eval.py --configs cosine+judge,judge_only --parts factual,open --workers 3

Search: Tavily (primary provider). Extraction: Parallel Extract (+ keyless HTTP fallback) by
default in the eval, to keep the Tavily monthly credit budget for interactive use; override with
EXTRACTOR=tavily_extract.
"""
import argparse, json, os, sys, time, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# default extractor: ChainedExtractor (Tavily Extract -> hedged Parallel -> HTTP chain)
from ara.clients import Clients
from ara.config import Config, FILTERS
from ara.runtime import run_goal

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "eval" / "data"


def load(parts):
    items = []
    if "factual" in parts:
        items += [dict(json.loads(l), kind="factual") for l in open(DATA / "frames15.jsonl")]
    if "open" in parts:
        items += [dict(id=d["id"], question=d["topic"], rubric=d["rubric"], kind="open")
                  for d in map(json.loads, open(DATA / "open_topics.jsonl"))]
    return items


def run_one(config, item, outdir, clients):
    out = outdir / config.replace("+", "_") / f"{item['id']}.json"
    if out.exists():
        return "cached"
    out.parent.mkdir(parents=True, exist_ok=True)
    try:  # claim the item so two runner processes never duplicate work
        os.close(os.open(out.with_suffix(".lock"), os.O_CREAT | os.O_EXCL))
    except FileExistsError:
        return "claimed by another runner"
    trace = out.with_suffix(".jsonl")
    trace.unlink(missing_ok=True)
    t = time.time()
    try:
        if config not in FILTERS:
            raise ValueError(f"unknown config {config!r}")
        res = run_goal(item["question"], Config(filter=config), clients, item["kind"], trace)
    except Exception as e:
        res = {"error": f"{type(e).__name__}: {e}", "traceback": traceback.format_exc()}
    res["item"] = item
    json.dump(res, open(out, "w"), indent=1, default=str)
    out.with_suffix(".lock").unlink(missing_ok=True)
    return f"{config} {item['id']} {res.get('status', 'ERROR')} {time.time() - t:.0f}s"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--configs", default="cosine+judge,judge_only")
    ap.add_argument("--parts", default="factual,open")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--out", default=str(ROOT / "runs" / "eval"))
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    items = load(a.parts.split(","))[: a.limit or None]
    clients = Clients.default(need_embedder=True)
    cfgs = a.configs.split(",")
    # interleaved: item 1 in every config, item 2 in every config, ... so configs share machine load
    jobs = [(c, it) for it in items for c in cfgs]
    with ThreadPoolExecutor(a.workers) as ex:
        for msg in ex.map(lambda j: run_one(j[0], j[1], Path(a.out), clients), jobs):
            print(msg, flush=True)


if __name__ == "__main__":
    main()
