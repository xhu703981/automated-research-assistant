"""One-shot baseline: ONE search with the raw topic, read the top-5 pages, write the report.
No planning, no judge, no loop, no verifier. Same synthesizer and citation validator."""
from __future__ import annotations
from .filtering import Note
from .metrics import Metrics
from .synthesizer import synthesize


def run_baseline(objective, cfg, clients, kind="open", top_n=5, trace_path=None):
    m = Metrics(trace_path)
    with m.stage("search"):
        res = [r for r in clients.provider.search(objective, 10)
               if not any(s in r.url for s in cfg.exclude_url_substrings)][:top_n]
    m.inc("searches")
    need = [r for r in res if not r.content]
    pages = {}
    if need:
        with m.stage("fetch"):
            pages = clients.extractor.extract([r.url for r in need], {r.url: r.snippet for r in need})
        m.inc("pages_fetch_attempted", len(need))
    notes, texts = [], {}
    for r in res:
        txt = r.content or (pages.get(r.url).text if pages.get(r.url) else r.snippet)
        texts[r.url] = txt[: cfg.page_max_chars]
        # the "notes" are raw page heads: the baseline has no extractor
        notes.append(Note(txt[:3000], r.url, r.title, "q", "q"))
    with m.stage("synthesize"):
        report, answer, sources, _ = synthesize(clients.llm, objective, notes, m)
    s = m.summary()
    m.close()
    used = {u for u, _ in sources.values()}
    return {"objective": objective, "kind": kind, "config": "baseline", "status": "one_shot", "rounds": 1,
            "answer": answer, "report": report,
            "sources": {n: {"url": u, "title": t} for n, (u, t) in sources.items()},
            "notes": [n.__dict__ for n in notes], "drafts": [{"round": 1, "answer": answer}],
            "metrics": s, "page_text": {u: t for u, t in texts.items() if u in used}}
