"""Aggregate runs + grades into results/summary.md and results/summary.json."""
import json, sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median

RUNS = Path(sys.argv[1] if len(sys.argv) > 1 else "runs/eval")
OUT = Path("results")
OUT.mkdir(exist_ok=True)
NAMES = {"baseline": "baseline (one-shot) †", "cosine_judge": "loop + cosine+judge", "judge_only": "loop + judge_only"}
# The baseline code was removed; runs/eval/baseline/ is the archived output of the
# earlier run and is only displayed here (never re-run).
ORDER = ["baseline", "cosine_judge", "judge_only"]

grades = {(g["config"], g["id"]): g for g in map(json.loads, open(RUNS / "grades.jsonl"))}
runs = defaultdict(dict)
for p in sorted(RUNS.glob("*/*.json")):
    runs[p.parent.name][p.stem] = json.load(open(p))


def avg(xs):
    xs = [x for x in xs if x is not None]
    return mean(xs) if xs else float("nan")


def f(x, d=2):
    return "-" if x != x else f"{x:.{d}f}"


summary, md = {}, []
for part in ("factual", "open"):
    rows = []
    for c in ORDER:
        rs = {k: r for k, r in runs[c].items() if r.get("item", {}).get("kind") == part and "error" not in r}
        if not rs:
            continue
        gs = [grades[(c, k)] for k in rs if (c, k) in grades]
        m = [r["metrics"] for r in rs.values()]
        row = {"config": c, "n": len(rs), "errors": sum(1 for r in runs[c].values()
                                                        if r.get("item", {}).get("kind") == part and "error" in r)}
        if part == "factual":
            row["accuracy"] = avg([g["correct"] for g in gs])
            row["accuracy_round1"] = avg([g["correct_round1"] for g in gs])
        else:
            row["rubric_coverage"] = avg([g.get("rubric_coverage") for g in gs])
        for k in ("faithfulness", "answer_relevancy", "context_precision", "context_recall"):
            row[k] = avg([g.get(k) for g in gs])
        row["avg_rounds"] = avg([r["rounds"] for r in rs.values()])
        row["rewrite_rate"] = avg([r["rounds"] > 1 for r in rs.values()])
        row["status"] = dict(Counter(r["status"] for r in rs.values()))
        row["avg_latency_s"] = avg([x["total_wall_s"] for x in m])
        row["avg_round_wall_s"] = avg([d.get("round_wall_s") for r in rs.values() for d in r["drafts"]])
        row["p50_latency_s"] = median([x["total_wall_s"] for x in m])
        row["avg_tokens"] = avg([x["tokens_total"] for x in m])
        row["avg_cost_usd"] = avg([x["cost_usd"] for x in m])
        if part == "factual" and c != "baseline":
            pairs = [(g["correct_round1"], g["correct"]) for g, r in zip(gs, rs.values()) if r["rounds"] > 1]
            row["rewrite_helped"] = sum(1 for a, b in pairs if not a and b)
            row["rewrite_hurt"] = sum(1 for a, b in pairs if a and not b)
            row["rewrite_runs"] = len(pairs)
        rows.append(row)
    summary[part] = rows

# filtering comparison (loop configs, all items)
filt = []
for c in ("cosine_judge", "judge_only"):
    rs = [r for r in runs[c].values() if "error" not in r]
    if not rs:
        continue
    C = [r["metrics"]["counters"] for r in rs]
    S = [r["metrics"]["stage_busy_s"] for r in rs]
    jev_cost = avg([sum(v["cost_usd"] for k, v in r["metrics"]["models"].items() if k.startswith("jev")) for r in rs])
    gen_cost = avg([sum(v["cost_usd"] for k, v in r["metrics"]["models"].items() if not k.startswith("jev")) for r in rs])
    att = sum(c_.get("pages_fetch_attempted", 0) for c_ in C)
    ok = sum(c_.get("pages_fetched_ok", 0) for c_ in C)
    snip = sum(c_.get("pages_snippet_fallback", 0) for c_ in C)
    methods, reasons = Counter(), Counter()
    for c_ in C:
        for k, v in c_.items():
            if k.startswith("fetch_method:"):
                methods[k.split(":", 1)[1]] += v
            if k.startswith("fetch_fail_reason:"):
                reasons[k.split(":", 1)[1]] += v
    filt.append({"config": c, "n": len(rs),
                 "searches": avg([c_.get("searches", 0) for c_ in C]),
                 "pages_fetched": avg([c_.get("pages_fetch_attempted", 0) for c_ in C]),
                 "fetch_success_rate": ok / att if att else float("nan"),
                 "snippet_fallback_rate": snip / att if att else float("nan"),
                 "passages_judged": avg([c_.get("passages_judged", 0) for c_ in C]),
                 "judge_calls": avg([c_.get("judge_calls", 0) for c_ in C]),
                 "chunks_embedded": avg([c_.get("chunks_embedded", 0) for c_ in C]),
                 "pages_kept": avg([c_.get("pages_kept", 0) for c_ in C]),
                 "page_cache_hits": avg([c_.get("page_cache_hits", 0) for c_ in C]),
                 "dup_urls_skipped": avg([c_.get("duplicate_urls_skipped", 0) for c_ in C]),
                 "illegal_citations_removed": sum(c_.get("illegal_citations_removed", 0) for c_ in C),
                 "fetch_s": avg([s.get("fetch", 0) for s in S]),
                 "embed_s": avg([s.get("embed_snippets", 0) + s.get("embed_chunks", 0) for s in S]),
                 "judge_s": avg([s.get("judge_relevance", 0) for s in S]),
                 "extract_s": avg([s.get("extract", 0) for s in S]),
                 "jev_cost_usd": jev_cost, "gen_cost_usd": gen_cost,
                 "fetch_methods": dict(methods.most_common()), "fetch_fail_reasons": dict(reasons.most_common(10))})
summary["filtering"] = filt

# per-stage latency breakdown
stages = {}
for c in ORDER:
    rs = [r for r in runs[c].values() if "error" not in r]
    if rs:
        keys = sorted({k for r in rs for k in r["metrics"]["stage_busy_s"]})
        stages[c] = {k: avg([r["metrics"]["stage_busy_s"].get(k, 0) for r in rs]) for k in keys}
        stages[c]["total_wall"] = avg([r["metrics"]["total_wall_s"] for r in rs])
summary["stages"] = stages
total_run_cost = sum(r["metrics"]["cost_usd"] for c in runs for r in runs[c].values() if "error" not in r)
summary["total_run_cost_usd"] = total_run_cost
json.dump(summary, open(OUT / "summary.json", "w"), indent=1)

# ---- markdown
md.append("## Factual (FRAMES, n=15): correctness vs gold\n")
md.append("| config | accuracy | acc. after round 1 | avg rounds | rewrite rate | rewrites helped / hurt | faithfulness | ctx precision | ctx recall | avg latency s (p50) | avg s / round | avg tokens | avg $ / q |")
md.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
for r in summary["factual"]:
    hh = f"{r['rewrite_helped']} / {r['rewrite_hurt']} (of {r['rewrite_runs']})" if "rewrite_helped" in r else "-"
    md.append(f"| {NAMES[r['config']]} | {f(r['accuracy'])} | {f(r['accuracy_round1'])} | {f(r['avg_rounds'])} | {f(r['rewrite_rate'])} | {hh} | "
              f"{f(r['faithfulness'])} | {f(r['context_precision'])} | {f(r['context_recall'])} | {f(r['avg_latency_s'],0)} ({f(r['p50_latency_s'],0)}) | {f(r['avg_round_wall_s'],0)} | {f(r['avg_tokens'],0)} | {f(r['avg_cost_usd'],4)} |")
md.append("\n## Open-ended topics (n=6): RAGAS-style metrics, Jev-judged\n")
md.append("| config | rubric coverage | faithfulness (claim vs cited page) | answer relevancy | ctx precision | ctx recall | avg rounds | avg latency s | avg tokens | avg $ / topic |")
md.append("|---|---|---|---|---|---|---|---|---|---|")
for r in summary["open"]:
    md.append(f"| {NAMES[r['config']]} | {f(r['rubric_coverage'])} | {f(r['faithfulness'])} | {f(r['answer_relevancy'])} | {f(r['context_precision'])} | "
              f"{f(r['context_recall'])} | {f(r['avg_rounds'])} | {f(r['avg_latency_s'],0)} | {f(r['avg_tokens'],0)} | {f(r['avg_cost_usd'],4)} |")
md.append("\n## Filtering: cosine+judge vs judge_only (per goal run, all 21 items)\n")
md.append("| metric | " + " | ".join(NAMES[x["config"]] for x in filt) + " |")
md.append("|---|" + "---|" * len(filt))
for k, d in [("searches", 1), ("pages_fetched", 1), ("fetch_success_rate", 2), ("snippet_fallback_rate", 2),
             ("chunks_embedded", 0), ("passages_judged", 0), ("judge_calls", 1), ("pages_kept", 1),
             ("page_cache_hits", 1), ("dup_urls_skipped", 1), ("fetch_s", 1), ("embed_s", 1), ("judge_s", 1),
             ("extract_s", 1), ("jev_cost_usd", 5), ("gen_cost_usd", 4)]:
    md.append(f"| {k} | " + " | ".join(f(x[k], d) for x in filt) + " |")
md.append("\n## Stage busy time per run (seconds, summed across concurrent sub-questions)\n")
allk = sorted({k for s in stages.values() for k in s if k != "total_wall"})
md.append("| config | " + " | ".join(allk) + " | total wall |")
md.append("|---|" + "---|" * (len(allk) + 1))
for c, s in stages.items():
    md.append(f"| {NAMES[c]} | " + " | ".join(f(s.get(k, 0), 1) for k in allk) + f" | {f(s['total_wall'],1)} |")
md.append("\nFetch methods: " + "; ".join(f"{x['config']}: {x['fetch_methods']}" for x in filt))
md.append("\nFetch failure reasons (a page can log several before a fallback succeeds): " +
          "; ".join(f"{x['config']}: {x['fetch_fail_reasons']}" for x in filt))
md.append("\nStatus distribution: " + "; ".join(f"{NAMES[r['config']]} [{p}]: {r['status']}" for p in ("factual", "open") for r in summary[p]))
md.append("\n† baseline (one-shot): archived results of the earlier run; its code has been removed and it is not re-run.")
md.append(f"\nTotal model spend of these runs: ${total_run_cost:.4f}")
open(OUT / "summary.md", "w").write("\n".join(md) + "\n")
print("\n".join(md))
