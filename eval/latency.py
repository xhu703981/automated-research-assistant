"""Before/after latency breakdown from the JSONL traces (wall-clock phases, not busy sums).

Phases of one goal run, from trace event timestamps:
  plan        start -> planned
  research    per round: round start (= previous verdict / planned) -> last subq_done   (search + filter + fetch + judge + extract)
  tail        per round: last subq_done -> verdict   (synthesize + verify)
  rewrite     included in next round's research start (small)
Usage: python eval/latency.py runs/eval runs/eval_after
"""
import json, sys
from pathlib import Path
import numpy as np

STAGES = ["plan", "search", "embed_snippets", "fetch", "embed_chunks", "judge_relevance", "extract",
          "synthesize", "verify", "rewrite"]


def phases(trace):
    ev = [json.loads(l) for l in open(trace)]
    planned = next((e["t"] for e in ev if e["event"] == "planned"), 0.0)
    fin = next((e["t"] for e in ev if e["event"] == "finished"), None)
    sq = [e for e in ev if e["event"] == "subq_done"]
    ve = [e for e in ev if e["event"] == "verdict" and "round" in e]
    prev = planned
    research, tail = [], []
    for v in ve:
        sqt = max([s["t"] for s in sq if s.get("round") == v["round"]] or [v["t"]])
        research.append(max(0.0, sqt - prev))
        tail.append(max(0.0, v["t"] - sqt))
        prev = v["t"]
    return {"plan": planned, "research_rounds": research, "tail_rounds": tail, "total": fin, "trace_end": ev[-1]["t"] if ev else None}


def pct(xs, q):
    return float(np.percentile(xs, q)) if xs else float("nan")


def collect(runs, cfg, part=None):
    out = {"total": [], "plan": [], "research_rounds": [], "tail_rounds": [], "rounds": []}
    stage = {s: [] for s in STAGES}
    for f in sorted(Path(runs).glob(f"{cfg}/*.json")):
        d = json.load(open(f))
        if "error" in d or (part and d["item"]["kind"] != part):
            continue
        t = f.with_suffix(".jsonl")
        if not t.exists():
            continue
        p = phases(t)
        out["total"].append(d["metrics"]["total_wall_s"]); out["plan"].append(p["plan"])
        out["research_rounds"] += p["research_rounds"]; out["tail_rounds"] += p["tail_rounds"]
        out["rounds"].append(len(p["research_rounds"]))
        for s in STAGES:
            stage[s].append(d["metrics"]["stage_busy_s"].get(s, 0.0))
    out["stage_busy"] = stage
    return out


def main():
    before, after = sys.argv[1], sys.argv[2]
    res = {}
    md = []
    for part in ("factual", "open", None):
        label = part or "all"
        md.append(f"\n### Wall-clock phases, {label} ({'FRAMES n=15' if part=='factual' else 'open n=6' if part=='open' else 'all 21 items'}): p50 / p90 seconds\n")
        md.append("| config | run | total p50 | total p90 | total mean | plan p50 | research phase / round p50 | research phase / round p90 | synth+verify tail / round p50 | tail p90 | rounds/run |")
        md.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for cfg in ("cosine_judge", "judge_only"):
            for name, runs in (("before", before), ("after", after)):
                c = collect(runs, cfg, part)
                row = dict(total_p50=pct(c["total"], 50), total_p90=pct(c["total"], 90), total_mean=float(np.mean(c["total"])),
                           plan_p50=pct(c["plan"], 50), research_p50=pct(c["research_rounds"], 50), research_p90=pct(c["research_rounds"], 90),
                           tail_p50=pct(c["tail_rounds"], 50), tail_p90=pct(c["tail_rounds"], 90), rounds=float(np.mean(c["rounds"])))
                res[f"{label}|{cfg}|{name}"] = row
                md.append(f"| {cfg} | {name} | " + " | ".join(f"{row[k]:.0f}" if k != "rounds" else f"{row[k]:.2f}" for k in
                          ("total_p50", "total_p90", "total_mean", "plan_p50", "research_p50", "research_p90", "tail_p50", "tail_p90", "rounds")) + " |")
    md.append("\n### Per-stage busy seconds per run (summed over concurrent sub-questions; can exceed wall), all 21 items: p50 / p90\n")
    md.append("| stage | cosine+judge before | cosine+judge after | judge_only before | judge_only after |")
    md.append("|---|---|---|---|---|")
    cols = {}
    for cfg in ("cosine_judge", "judge_only"):
        for name, runs in (("before", before), ("after", after)):
            cols[(cfg, name)] = collect(runs, cfg)["stage_busy"]
    for s in STAGES:
        cells = []
        for cfg in ("cosine_judge", "judge_only"):
            for name in ("before", "after"):
                xs = cols[(cfg, name)][s]
                cells.append(f"{pct(xs,50):.1f} / {pct(xs,90):.1f}")
        md.append(f"| {s} | " + " | ".join(cells) + " |")
    Path("results/latency.md").write_text("\n".join(md) + "\n")
    json.dump(res, open("results/latency.json", "w"), indent=1)
    print("\n".join(md))


if __name__ == "__main__":
    main()
