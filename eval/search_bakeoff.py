"""Search-provider recall bake-off, no LLM.

For the 15 FRAMES items, replay the sub-queries the planner produced in the previous Tavily
after-run (runs/eval_after/cosine_judge, `planned` + `rewritten` trace events) against Parallel
search and keyless DuckDuckGo. Tavily is out of credits: its recall is computed from the pages its
earlier runs retrieved, as recorded in the traces (URLs of discarded/kept pages) and run JSONs
(page text), with no new Tavily calls.

Answer recall = fraction of items where a gold-answer alias appears in
  (a) returned titles + snippets, (b) the page text of retrieved URLs found in the disk page cache.

  python eval/search_bakeoff.py            # -> results/search_bakeoff.{json,md}
"""
import hashlib, json, re, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ara.providers import ParallelProvider, DuckDuckGoProvider, normalize_url

ALIASES = {  # manually written normalised aliases of the gold answer
    "frames_654": ["21 meters", "21 metres", "21 m ", "21m "],
    "frames_114": ["mona lisa"],
    "frames_25": ["12 years"],
    "frames_759": ["richard coxon"],
    "frames_281": ["angel archer"],
    "frames_250": ["1858"],
    "frames_228": ["elizabeth monroe"],
    "frames_142": ["sherman antitrust act", "sherman act"],
    "frames_754": ["228 times"],
    "frames_104": ["103 years", "103rd"],
    "frames_692": ["2,452", "2452"],
    "frames_758": ["henry o. fairbanks and thomas p. koch", "fairbanks", "thomas p. koch"],
    "frames_558": ["king's college", "kings college"],
    "frames_89": ["november 24, 1921", "24 november 1921", "nov. 24, 1921", "nov 24, 1921", "1921-11-24"],
    "frames_604": ["2011"],
}
# aliases marked loose (short numbers / common names) are reported separately
LOOSE = {"frames_604", "frames_758"}


def norm(s):
    s = s.lower().replace("\u2019", "'").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", s)


def hit(text, iid):
    t = norm(text)
    al = ALIASES[iid]
    if iid == "frames_758":   # both mayors must appear
        return "fairbanks" in t and "koch" in t
    return any(norm(a) in t for a in al)


def cache_text(url):
    p = ROOT / "cache" / "pages" / (hashlib.sha1(normalize_url(url).encode()).hexdigest() + ".json")
    if p.exists():
        try:
            return json.loads(p.read_text()).get("text", "")
        except Exception:
            return None
    return None


def planner_queries():
    out = {}
    for p in sorted((ROOT / "runs/eval_after/cosine_judge").glob("frames_*.jsonl")):
        qs = []
        for l in open(p):
            e = json.loads(l)
            if e["event"] in ("planned", "rewritten"):
                qs += e["sub_questions"]
        out[p.stem] = list(dict.fromkeys(qs))
    return out


def search_all(provider, queries, workers, backoff=(2, 5, 10)):
    def one(q):
        t = time.time()
        for i, wait in enumerate((0,) + backoff):
            if wait:
                time.sleep(wait)
            try:
                rs = provider.search(q, 20)
                return {"query": q, "ok": True, "latency_s": round(time.time() - t, 2), "attempts": i + 1,
                        "results": [{"url": r.url, "title": r.title, "snippet": r.snippet} for r in rs]}
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:200]
        return {"query": q, "ok": False, "latency_s": round(time.time() - t, 2), "error": err, "results": []}
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(one, queries))


def tavily_recorded():
    """Recorded pages from the earlier Tavily runs (before + after latency), cosine+judge:
    URLs in trace `discarded` / `page_kept` events and notes; page text from the run JSONs."""
    per = {}
    for run in ("runs/eval", "runs/eval_after"):
        for p in sorted((ROOT / run / "cosine_judge").glob("frames_*.jsonl")):
            d = per.setdefault(p.stem, {"urls": set(), "texts": []})
            for l in open(p):
                e = json.loads(l)
                if e.get("url"):
                    d["urls"].add(normalize_url(e["url"]))
        for p in sorted((ROOT / run / "cosine_judge").glob("frames_*.json")):
            x = json.loads(p.read_text())
            d = per[p.stem]
            for n in x.get("notes", []):
                d["urls"].add(normalize_url(n["url"]))
            for u, t in (x.get("page_text") or {}).items():
                d["urls"].add(normalize_url(u))
                d["texts"].append(t)
    return per


def main():
    pq = planner_queries()
    items = [json.loads(l) for l in open(ROOT / "eval/data/frames15.jsonl")]
    flat = [(iid, q) for iid, qs in pq.items() for q in qs]
    res = {"queries": {k: v for k, v in pq.items()}, "providers": {}}
    provs = {"parallel": (ParallelProvider(), 3), "duckduckgo": (DuckDuckGoProvider(), 1)}
    for name, (prov, w) in provs.items():
        t = time.time()
        outs = search_all(prov, [q for _, q in flat], w)
        res["providers"][name] = {"wall_s": round(time.time() - t, 1),
                                  "per_query": [dict(o, item=iid) for (iid, _), o in zip(flat, outs)]}
        print(name, "done", round(time.time() - t), "s", flush=True)
    res["tavily_recorded"] = {k: {"urls": sorted(v["urls"]), "texts": v["texts"]} for k, v in tavily_recorded().items()}
    json.dump(res, open(ROOT / "results/search_bakeoff_raw.json", "w"), indent=1)
    score(res, items)


def score(res, items):
    rows = {}
    for name in ("parallel", "duckduckgo"):
        pq = res["providers"][name]["per_query"]
        per_item = {}
        for iid in ALIASES:
            qs = [o for o in pq if o["item"] == iid]
            snip = " ".join(f"{r['title']} {r['snippet']}" for o in qs for r in o["results"])
            urls = {normalize_url(r["url"]) for o in qs for r in o["results"]}
            cached = [cache_text(u) for u in urls]
            pages = " ".join(c for c in cached if c)
            per_item[iid] = {"snippet_hit": hit(snip, iid), "page_hit": hit(pages, iid),
                             "urls": len(urls), "cached_pages": sum(1 for c in cached if c)}
        lat = [o["latency_s"] for o in pq if o["ok"]]
        rows[name] = {
            "queries": len(pq), "errors": sum(not o["ok"] for o in pq),
            "retried_ok": sum(o["ok"] and o.get("attempts", 1) > 1 for o in pq),
            "avg_results_per_query": round(sum(len(o["results"]) for o in pq) / max(1, len(pq)), 1),
            "avg_latency_s": round(sum(lat) / max(1, len(lat)), 2),
            "per_item": per_item,
        }
    tv = res["tavily_recorded"]
    per_item = {}
    for iid in ALIASES:
        d = tv.get(iid, {"urls": [], "texts": []})
        cached = [cache_text(u) for u in d["urls"]]
        pages = " ".join(c for c in cached if c)   # cache only, comparable across providers
        per_item[iid] = {"snippet_hit": None, "page_hit": hit(pages, iid), "urls": len(d["urls"]),
                         "cached_pages": sum(1 for c in cached if c)}
    rows["tavily_recorded"] = {"per_item": per_item}
    for name, r in rows.items():
        pi = r["per_item"]
        r["snippet_recall"] = (round(sum(v["snippet_hit"] for v in pi.values()) / len(pi), 2)
                               if name != "tavily_recorded" else None)
        r["page_recall"] = round(sum(v["page_hit"] for v in pi.values()) / len(pi), 2)
        strict = [k for k in pi if k not in LOOSE]
        r["page_recall_strict"] = round(sum(pi[k]["page_hit"] for k in strict) / len(strict), 2)
        r["snippet_recall_strict"] = (round(sum(pi[k]["snippet_hit"] for k in strict) / len(strict), 2)
                                      if name != "tavily_recorded" else None)
        r["cache_coverage"] = round(sum(v["cached_pages"] for v in pi.values()) / max(1, sum(v["urls"] for v in pi.values())), 2)
    json.dump(rows, open(ROOT / "results/search_bakeoff.json", "w"), indent=1)
    for n, r in rows.items():
        print(n, {k: v for k, v in r.items() if k != "per_item"})
        print("   ", {k: (v["snippet_hit"], v["page_hit"]) for k, v in r["per_item"].items()})


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--score-only":
        score(json.load(open(ROOT / "results/search_bakeoff_raw.json")),
              [json.loads(l) for l in open(ROOT / "eval/data/frames15.jsonl")])
    else:
        main()
