"""CLI: python run.py "research topic" [--filter cosine+judge|judge_only] [--kind open|factual] [--out report.md]"""
import argparse, json, os, sys
from ara.config import Config
from ara.clients import Clients
from ara.runtime import run_goal

ap = argparse.ArgumentParser()
ap.add_argument("topic")
ap.add_argument("--filter", default="cosine+judge")
ap.add_argument("--kind", default="open", choices=["open", "factual"])
ap.add_argument("--out", default=None)
ap.add_argument("--trace", default="runs/trace.jsonl")
a = ap.parse_args()
cfg = Config(filter=a.filter)
os.makedirs(os.path.dirname(a.trace) or ".", exist_ok=True)
res = run_goal(a.topic, cfg, Clients.default(need_embedder=cfg.filter == "cosine+judge"), a.kind, a.trace)
print(res["report"])
print("\n---\nstatus:", res["status"], "| rounds:", res["rounds"], "| metrics:",
      json.dumps({k: res["metrics"][k] for k in ("total_wall_s", "cost_usd", "tokens_total")}), file=sys.stderr)
if a.out:
    open(a.out, "w").write(res["report"])
    json.dump({k: v for k, v in res.items() if k != "page_text"}, open(a.out.rsplit(".", 1)[0] + ".json", "w"),
              indent=1, default=str)
