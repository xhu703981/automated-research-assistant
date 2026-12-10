"""Search -> Evaluate & Extract for ONE sub-question, as a staged queue.

There is no prebuilt index: pages are found and read live, so the expensive steps are page
extraction (network) and judging (model calls). The two filter configs differ in how much
work reaches those steps:

  cosine+judge (default)
    A  search returns ~20 (title, snippet)      -> embed sub-question + snippets (local bge-small)
                                                  -> keep top-k pages by cosine
    B  extract ONLY the kept pages               -> chunk into ~1k-char passages -> embed
                                                  -> keep top passages per page by cosine
    C  Jev batch-judges the surviving passages   -> pages over the relevance bar
  judge_only
    A' search returns ~20                        -> extract ALL pages
    B' chunk every page (<= page_max_chars)      -> no embedding
    C' Jev batch-judges EVERY passage

  then (both)  generator reads each relevant page's best passages -> PageAssessment
               {is_relevant, reason, key_facts} (Pydantic) -> notes

Page text and chunk embeddings are cached per URL for the whole goal run, so a rewritten
sub-question re-reads cached pages without re-fetching (and without spending fetch budget).
Every discarded page is logged with the stage and reason.
"""
from __future__ import annotations
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np

from .embedder import chunk_text, cosine
from .extractor import assess_page
from .providers import normalize_url, dedup_results

REL_Q = {"type": "score",
         "instructions": "How relevant is `{doc}` to the information need in `sub_question` "
                         "(context: `topic`)? Judge whether it contains information that answers or "
                         "directly addresses the sub-question, not just shared words.",
         "criteria": ["Not relevant: different topic, does not help answer the sub-question.",
                      "Partially relevant: related background, but no direct answer.",
                      "Highly relevant: directly contains information answering the sub-question."]}

QUAL_Q = {"type": "score",
          "instructions": "How trustworthy and substantive is the SOURCE of `{doc}` (source URL: `{url}`)? "
                          "Judge the source/site, not whether it answers the sub-question.",
          "criteria": ["Low quality: video page (e.g. YouTube), SEO/content-farm page, market-report sales page, "
                       "spam, or a forum/social post with no substance.",
                       "Ordinary: an ordinary article or blog with substantive content.",
                       "Authoritative: primary, authoritative or reference source, e.g. Wikipedia, official or "
                       "government sites, academic papers, reputable news organisations."]}


@dataclass
class Note:
    fact: str
    url: str
    title: str
    subq_id: str
    root: str
    relevance: float | None = None   # Jev relevance score (0..2) of the page this note came from
    seq: int = 0                     # discovery order (round, sub-question, page); stable tiebreak
    source_quality: float | None = None   # Jev source-quality score (0..2) of the page, same call as relevance


@dataclass
class RunCache:
    """Per-goal shared state: page text + embeddings by normalised URL, fetch budget, assessed set."""
    max_fetches: int
    pages: dict = field(default_factory=dict)        # norm_url -> (url, title, text)
    chunk_emb: dict = field(default_factory=dict)    # norm_url -> (chunks, matrix)
    assessed: set = field(default_factory=set)       # (root, norm_url) already judged for this lineage
    fetches: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def reserve(self, n):
        """Grant up to n fetches from the remaining budget."""
        with self.lock:
            k = max(0, min(n, self.max_fetches - self.fetches))
            self.fetches += k
            return k

    @property
    def budget_exhausted(self):
        return self.fetches >= self.max_fetches


@dataclass
class SubQResult:
    notes: list = field(default_factory=list)
    discarded: list = field(default_factory=list)   # {url, stage, reason}
    stats: dict = field(default_factory=dict)


def _judge_passages(llm, topic, subq, items, cfg, metrics):
    """items: list[(page_key, passage, url)] -> list[(relevance, source_quality)] Jev scores (0..2),
    batched. Relevance and source quality are asked in the SAME Jev call (two questions per passage)."""
    batches = [items[i:i + cfg.judge_batch] for i in range(0, len(items), cfg.judge_batch)]

    def run(batch):
        state = {"topic": topic, "sub_question": subq,
                 "documents": {f"doc_{i}": p for i, (_, p, _) in enumerate(batch)}}
        state["sources"] = {f"doc_{i}": u for i, (_, _, u) in enumerate(batch)}
        qs = {}
        for i in range(len(batch)):
            qs[f"doc_{i}"] = dict(REL_Q, instructions=REL_Q["instructions"].format(doc=f"documents.doc_{i}"))
            qs[f"qual_{i}"] = dict(QUAL_Q, instructions=QUAL_Q["instructions"].format(
                doc=f"documents.doc_{i}", url=f"sources.doc_{i}"))
        try:
            ans = llm.jev(state, qs, metrics)
            return [(float((ans.get(f"doc_{i}") or {}).get("score", 0) or 0),
                     float((ans.get(f"qual_{i}") or {}).get("score", 2) if (ans.get(f"qual_{i}") or {}).get("score") is not None else 2))
                    for i in range(len(batch))]
        except Exception as e:
            metrics and metrics.event("judge_error", error=str(e)[:200])
            return [(0.0, 2.0)] * len(batch)   # fail-open on quality: never drop because the judge failed
    with ThreadPoolExecutor(min(cfg.concurrency, max(1, len(batches)))) as ex:
        out = [s for r in ex.map(run, batches) for s in r]
    metrics and metrics.inc("judge_calls", len(batches))
    metrics and metrics.inc("passages_judged", len(items))
    return out


def research_subquestion(sq, topic, cfg, clients, cache: RunCache, metrics) -> SubQResult:
    res = SubQResult()
    llm, emb = clients.llm, clients.embedder
    use_cos = cfg.filter == "cosine+judge"

    # ---- Search
    with metrics.stage("search"):
        raw = clients.provider.search(sq.text, cfg.search_results)
    metrics.inc("searches")
    results = [r for r in raw if not any(s in r.url for s in cfg.exclude_url_substrings)]
    before = len(results)
    results = dedup_results(results)
    metrics.inc("duplicate_urls_skipped", before - len(results))
    fresh = []
    for r in results:
        k = (sq.root, normalize_url(r.url))
        if k in cache.assessed:
            res.discarded.append({"url": r.url, "stage": "dedup", "reason": "already assessed for this sub-question lineage"})
            metrics.inc("duplicate_urls_skipped")
        else:
            fresh.append(r)
    results = fresh
    res.stats["search_results"] = len(raw)

    # ---- Stage A: snippet cosine prefilter
    if use_cos and len(results) > cfg.cosine_top_k:
        with metrics.stage("embed_snippets"):
            q = emb.embed([sq.text], kind="query")[0]
            M = emb.embed([f"{r.title}. {r.snippet[:500]}" for r in results])
            sims = cosine(q, M)
        metrics.inc("snippets_embedded", len(results))
        order = np.argsort(-sims)
        keep = set(order[: cfg.cosine_top_k].tolist())
        for i, r in enumerate(results):
            if i not in keep:
                res.discarded.append({"url": r.url, "stage": "A_cosine",
                                      "reason": f"snippet cosine {sims[i]:.3f} below top-{cfg.cosine_top_k}"})
        results = [results[i] for i in order[: cfg.cosine_top_k]]

    # ---- Stage B (+ pipelined Stage C): extract pages in small batches; as soon as a batch
    # arrives, chunk it, (cosine+judge: embed + keep top passages) and submit its Jev relevance
    # judgement to a background pool, while the other batches are still being fetched.
    need = []
    for r in results:
        k = normalize_url(r.url)
        if k in cache.pages:
            metrics.inc("page_cache_hits")
        elif r.content:
            cache.pages[k] = (r.url, r.title, r.content[: cfg.page_max_chars])
        else:
            need.append(r)
    cached_fn = getattr(clients.extractor, "is_cached", None)
    billable = [r for r in need if not (cached_fn and cached_fn(r.url))]
    granted = cache.reserve(len(billable))
    over = set(id(r) for r in billable[granted:])
    for r in need:
        if id(r) in over:
            res.discarded.append({"url": r.url, "stage": "budget", "reason": "max_fetches budget reached"})
            metrics.inc("skipped_budget")
    need = [r for r in need if id(r) not in over]

    by_url = {r.url: r for r in results}
    items = []                 # (norm_url, passage, url)
    judge_futs = []
    judge_pool = ThreadPoolExecutor(cfg.concurrency)
    qvec = None

    def passages_for(keys):
        nonlocal qvec
        out = []
        for k in keys:
            if k not in cache.pages:
                continue
            _, _, text = cache.pages[k]
            if use_cos:
                if k not in cache.chunk_emb:
                    chunks = chunk_text(text, cfg.chunk_chars)
                    with metrics.stage("embed_chunks"):
                        cache.chunk_emb[k] = (chunks, emb.embed(chunks))
                    metrics.inc("chunks_embedded", len(chunks))
                else:
                    metrics.inc("embedding_cache_hits")
                chunks, M = cache.chunk_emb[k]
                if qvec is None:
                    with metrics.stage("embed_chunks"):
                        qvec = emb.embed([sq.text], kind="query")[0]
                top = np.argsort(-cosine(qvec, M))[: cfg.passages_per_page]
                out += [(k, chunks[i], cache.pages[k][0]) for i in sorted(top.tolist())]
            else:
                out += [(k, c, cache.pages[k][0]) for c in chunk_text(text, cfg.chunk_chars)]
        return out

    def submit_judge(batch_items):
        if batch_items:
            items.extend(batch_items)
            judge_futs.append(judge_pool.submit(_judge_passages, llm, topic, sq.text, batch_items, cfg, metrics))

    # pages already in memory (goal cache or provider content): judge immediately
    ready_keys = [normalize_url(r.url) for r in results if r not in need and normalize_url(r.url) in cache.pages]
    submit_judge(passages_for(ready_keys))

    if need:
        ex = clients.extractor
        snippets = {r.url: r.snippet for r in need}
        if hasattr(ex, "extract_iter"):
            batches = ex.extract_iter([r.url for r in need], snippets)
        else:
            batches = iter([(None, ex.extract([r.url for r in need], snippets))])
        with metrics.stage("fetch"):
            for _, pages in batches:
                got_keys = []
                for u, p in pages.items():
                    method = p.method if p else "failed"
                    base = method.replace("+cache", "")
                    metrics.inc(f"fetch_method:{base}")
                    if method.endswith("+cache"):
                        metrics.inc("disk_cache_hits")
                    else:
                        metrics.inc("pages_fetch_attempted")
                    if p and p.text and base != "failed":
                        if not method.endswith("+cache"):
                            metrics.inc("pages_fetched_ok" if base != "excerpt" else "pages_snippet_fallback")
                        cache.pages[normalize_url(u)] = (u, by_url[u].title if u in by_url else "", p.text[: cfg.page_max_chars])
                        got_keys.append(normalize_url(u))
                    elif not method.endswith("+cache"):
                        metrics.inc("pages_fetch_failed")
                        res.discarded.append({"url": u, "stage": "fetch",
                                              "reason": "fetch failed: " + ",".join((p.fail_reasons if p else [])[:4])})
                    if p and p.fail_reasons and not method.endswith("+cache"):
                        for fr in p.fail_reasons:
                            metrics.inc("fetch_fail_reason:" + fr.split(":")[0])
                submit_judge(passages_for(got_keys))

    # ---- Stage C: Jev batch relevance
    page_best, page_qual, page_quality = {}, {}, {}
    if items:
        with metrics.stage("judge_relevance"):   # only the time still waiting after fetch finished
            scores = [x for f in judge_futs for x in f.result()]
    judge_pool.shutdown(wait=False)
    if items:
        for (k, p, _), (s, q) in zip(items, scores):
            page_best.setdefault(k, []).append((s, p))
            page_qual.setdefault(k, []).append(q)
    relevant = []
    for k, lst in page_best.items():
        lst.sort(key=lambda x: -x[0])
        best = lst[0][0]
        qual = max(page_qual.get(k) or [2.0])    # best passage's source-quality judgement for the page
        page_quality[k] = qual
        cache.assessed.add((sq.root, k))
        if qual <= cfg.quality_drop_max:
            res.discarded.append({"url": cache.pages[k][0], "stage": "C_quality", "reason": "low_quality",
                                  "jev_relevance": round(best, 3), "source_quality": round(qual, 3)})
            metrics.inc("pages_dropped_low_quality")
        elif best >= cfg.relevance_threshold:
            relevant.append((best, k, [p for s, p in lst[:3] if s >= cfg.relevance_threshold * 0.5]))
        else:
            res.discarded.append({"url": cache.pages[k][0], "stage": "C_judge",
                                  "reason": f"Jev max passage relevance {best:.2f} < {cfg.relevance_threshold}"})
    relevant.sort(key=lambda x: -x[0])
    for _, k, _ in relevant[cfg.max_passages_to_extractor:]:
        res.discarded.append({"url": cache.pages[k][0], "stage": "C_judge", "reason": "beyond extractor cap"})
    relevant = relevant[: cfg.max_passages_to_extractor]

    # ---- Extract: Pydantic PageAssessment per relevant page (concurrent)
    def ex(item):
        _, k, passages = item
        url, title, _ = cache.pages[k]
        return url, title, assess_page(llm, topic, sq.text, url, title, passages, metrics)
    if relevant:
        with metrics.stage("extract"):
            with ThreadPoolExecutor(min(cfg.concurrency, len(relevant))) as pool:
                outs = list(pool.map(ex, relevant))
        for (best, k, _), (url, title, a) in zip(relevant, outs):
            if a.is_relevant:
                qual = page_quality.get(k, 2.0)
                res.notes += [Note(f, url, title, sq.id, sq.root, relevance=round(best, 3),
                                   source_quality=round(qual, 3))
                              for f in a.key_facts]
                metrics.inc("pages_kept")
                metrics.event("page_kept", subq=sq.id, url=url, jev_relevance=round(best, 3),
                              source_quality=round(qual, 3), notes=len(a.key_facts))
            else:
                res.discarded.append({"url": url, "stage": "extract", "reason": a.reason})
    res.stats.update({"passages_judged": len(items), "pages_relevant": len(relevant),
                      "notes": len(res.notes)})
    for d in res.discarded:
        metrics.event("discarded", subq=sq.id, **d)
    return res


def order_notes_by_score(notes):
    """Order kept notes for the synthesizer: Jev relevance descending, discovery order as the
    stable tiebreak. Notes of one page stay together, so citation numbers [1], [2], ... (assigned
    by first appearance of the source URL) follow the same score order. No extra model call."""
    return sorted(notes, key=lambda n: (-(n.relevance if n.relevance is not None else 0.0), n.seq))
