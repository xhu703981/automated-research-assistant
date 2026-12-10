# Automated Research Assistant — a goal-driven agent with an external verifier

An agent that takes a research topic, plans 3-5 sub-questions, searches the web, reads and filters
pages, writes a cited report, and **only stops when an independent verifier says the question has been
answered**. The design copies the *goal-driven* pattern from [Grok Build](https://github.com/xai-org/grok-build)
(`crates/codegen/xai-grok-shell/src/session/goal_*.rs`) and from my earlier `defi-vuln-rag` project
(`loop_agent.py`, `loop_roles.py`, `confirm.py`): the goal is its own runtime object, the generator can
never declare itself done, and a separate judge model decides.

 * Generator: `deepseek/deepseek-v3.2` for plan / rewrite / extract, `google/gemini-2.5-flash-lite` for the final synthesis (after the latency work) via OpenRouter
* Judge ("JEV", every judgement): `typesafe/jev` via OpenRouter `/api/alpha/decisions` (same client style as `defi-vuln-rag/llm.py::jev`)
* Search: **Parallel** (default) in a fallback chain **Parallel → Tavily → DuckDuckGo** (quota/auth errors fall through automatically), plus an offline Mock provider
* Embeddings for the cosine prefilter: **local `BAAI/bge-small-en-v1.5`** (fastembed, CPU)
* Python 3.13, `.venv`, no framework: ~1.6k lines in `ara/`

## Contents
1. [Architecture](#architecture)  2. [The loop](#the-loop)  3. [Why goal + external verifier](#why-a-goal-object-and-an-external-verifier)
4. [Staged filtering queue: cosine+judge vs judge_only](#staged-filtering-queue)  5. [Embedding model choice](#embedding-model-choice-exactly-one)
6. [Hard rules: stop conditions, Pydantic, citation check](#hard-rules)  7. [Robust fetching](#robust-fetching)
8. [Evaluation design](#evaluation-design)  9. [Results](#results)  10. [Cosine vs judge discussion + recommendation](#cosine-prefilter-vs-judge-everything)
11. [Cost / latency](#cost-and-latency-breakdown) ([latency optimisation](#latency-optimisation))  12. [Limitations and next steps](#limitations-and-next-steps)  13. [Run it](#run-it)

## Architecture

```mermaid
flowchart TD
    U[research topic] --> G[GoalTracker<br/>goal.py: pure state machine<br/>status / rounds / stall fingerprint]
    G -->|Planning| P[Planner<br/>3-5 sub-questions]
    P --> R
    subgraph R[Round N: concurrent per open sub-question]
      S[SearchProvider<br/>Tavily / DDG / Parallel / Mock] --> F[Staged filter queue<br/>filtering.py]
      F --> X[Extractor: Pydantic PageAssessment<br/>is_relevant, reason, key_facts]
    end
    R --> SY[Synthesizer<br/>sees ONLY numbered notes]
    SY --> CV[Citation validator<br/>regex: [n] and URLs must be fetched pages]
    CV --> V{{External verifier<br/>Jev: 'has the question been answered?'<br/>+ evidence gate >=2 pages / sub-question}}
    V -->|ACHIEVED| DONE[goal COMPLETE -> final report + Sources]
    V -->|NOT_ACHIEVED + gaps| RW[Rewriter<br/>rewrites the gap sub-questions<br/>using notes found so far]
    RW -->|record_verdict| G
    G -.->|max_rounds=3 / same gaps twice / max_fetches=100| STOP[BackOffPaused / NoProgressPaused / BudgetLimited<br/>report is still produced]
    R -.-> M[(Metrics + JSONL trace)]
    V -.-> M
```

| module | role | Grok Build / defi-vuln-rag counterpart |
|---|---|---|
| `ara/goal.py` | `GoalTracker`, `GoalStatus`, `Verdict`, gap fingerprint | `goal_tracker.rs` (`GoalStatus`, `record_classifier_stall`), `gap_fingerprint` |
| `ara/planner.py` | plan + rewrite from verifier gaps | `goal_planner.rs`, query rewrite = strategist/reflector |
| `ara/providers.py` | `SearchProvider` / `ContentExtractor` interfaces, URL normalise + dedup | tool layer |
| `ara/filtering.py` | search → staged filter → extract, per sub-question | `index.retrieve_refs` + Jev scoring |
| `ara/extractor.py` | Pydantic-validated page assessment | structured role output |
| `ara/synthesizer.py`, `ara/citations.py` | numbered-notes-only synthesis + regex post-check | — |
| `ara/verifier.py` | external verifier, run every round | `goal_classifier.rs` / `confirm.py` (independent criterion) |
| `ara/runtime.py` | the loop | `loop_agent.py` / `goal.rs` |
| `ara/metrics.py` | per-stage latency, per-model tokens/$, counters, JSONL | — |
| `ara/fetcher.py` | async fetch chain (fallback path) | — |

## The loop

1. **Plan** — generator turns the topic into 3-5 self-contained, searchable sub-questions (one per hop for multi-hop questions).
2. **Search → Evaluate & Extract** — for every *open* sub-question, concurrently: search, run the staged filter queue (below), and have the generator read each relevant page and return `{is_relevant, reason, key_facts}`.
3. **Synthesize** — draft report from *all* notes so far. The model only ever sees `[n] fact` lines, never URLs it could invent.
4. **Verify (end of every round)** — the external verifier asks "has the question been answered?" (Jev `noul` = calibrated P(true)) plus per-sub-question coverage, and applies a deterministic **evidence gate**: every sub-question lineage needs ≥ 2 notes from distinct relevant pages. `ACHIEVED ⇔ P(answered) ≥ 0.7 ∧ gate passes`.
5. **Rewrite** — if not achieved, the verifier's gaps (`id: sub-question [why it failed]`) go to the rewriter together with the notes already collected and the list of queries already tried; it must write *new* queries (e.g. plug in an entity found in round 1 to resolve the next hop). Those become the next round's open sub-questions; sub-questions that were already covered are not re-searched.
6. **Finish** — report with a `## Sources` list built *by code* from the cited numbers. Hard stops: `max_rounds=3` (`BackOffPaused`), identical gap fingerprint twice in a row (`NoProgressPaused`), `max_fetches=100` pages (`BudgetLimited`). A report is always produced, with its status.

## Why a goal object and an external verifier

* **State, not vibes.** `GoalTracker` is a pure state machine (`Idle → Planning → Executing`, `Active → Complete | BackOffPaused | NoProgressPaused | BudgetLimited`). The loop in `runtime.py` just drives it; `record_verdict()` is the only call that can set `Complete`.
* **Generators are over-confident.** The synthesizer in this project routinely writes a fluent answer from partial evidence. Letting it say "done" is exactly the failure Grok Build's classifier/skeptic panel exists to stop, and what `confirm.py` does in `defi-vuln-rag` (a Foundry test the model cannot argue with). Here the "test" is a different model family (Jev), fed only the question, the sub-questions, the draft and the notes, never the generator's reasoning, plus a deterministic evidence gate that no model can talk its way past. A verifier crash fails *closed* (never completes the goal).
* **Gap-driven rewriting.** The verifier does not just say no; it names the sub-questions that failed and why, which is what makes the rewrite targeted instead of a blind retry. Same gaps twice ⇒ stop (Grok Build's `GOAL_CLASSIFIER_STALL_THRESHOLD=2`).

## Staged filtering queue

There is no pre-built index: pages are discovered and read live, so embedding can only happen *after*
a search returns, and the expensive things are page extraction (network) and judging. The two configs
(`Config.filter`) differ in how much work reaches those stages:

```mermaid
flowchart LR
    Q[sub-question] --> A0[Search API<br/>~20 results: title + snippet]
    A0 --> D[normalise + dedup URLs<br/>skip already-assessed pages]
    D -->|cosine+judge| A[Stage A: embed sub-question + 20 snippets<br/>local bge-small -> keep top-6 by cosine]
    D -->|judge_only| FA[fetch ALL ~20 pages]
    A --> B[Stage B: extract ONLY the 6 kept pages<br/>chunk ~1k chars -> embed chunks<br/>keep top-3 passages per page by cosine]
    B --> C[Stage C: Jev batch-judges passages<br/>16 passages / call, concurrent<br/>relevance 0-2 >= 1.0 keeps the page]
    FA --> C2[Stage C': Jev batch-judges EVERY passage<br/>of every page, no embedding]
    C --> E[generator reads the relevant pages<br/>Pydantic PageAssessment -> key_facts]
    C2 --> E
    A -. discarded: stage A_cosine + score .-> LOG[(discard log<br/>url, stage, reason)]
    C -. discarded: C_judge + score .-> LOG
    E -. discarded: extract + reason .-> LOG
    CACHE[(RunCache per goal<br/>page text + chunk embeddings by normalised URL<br/>fetch budget)] --- B
```

* **Caching.** Page text and chunk embeddings are cached by normalised URL for the whole goal, so a rewritten sub-question that surfaces the same pages does not re-fetch, re-embed, or spend fetch budget (`page_cache_hits`, `embedding_cache_hits` counters). The `(sub-question lineage, URL)` pair is also remembered so a rewrite does not re-assess a page that was already judged for the same lineage.
* **Metrics per stage.** `search`, `embed_snippets`, `fetch`, `embed_chunks`, `judge_relevance`, `extract`, `synthesize`, `verify`, `rewrite`, `plan` busy-seconds per run, plus counters for pages fetched, chunks embedded, passages judged, judge calls, pages kept (see the results below).

## Embedding model choice (exactly one)

Only one embedding model is wired into the final system: **local `BAAI/bge-small-en-v1.5` via fastembed (ONNX, CPU, 384-d)**.
`eval/bench_embed.py` benchmarked it against paid OpenRouter endpoints (OpenRouter does serve `/embeddings`) on real page chunks collected from my runs
(192 chunks, 200 snippets, 7 real sub-questions; relevance labels for quality come from Jev judging every (sub-question, chunk) pair, `results/embed_bench.json`):

| model | stage A call (1 query + 20 snippets), p50 | stage B call (12 chunks), p50 | bulk throughput | $ for the benchmark | precision@6 vs Jev labels |
|---|---|---|---|---|---|
| **local bge-small-en-v1.5** | **49 ms** | 501 ms | 16.9 chunks/s | **$0** | **0.786** |
| OpenRouter `openai/text-embedding-3-small` | 648 ms | **305 ms** | **91.7 chunks/s** | $0.0016 | 0.667 |
| OpenRouter `qwen/qwen3-embedding-8b` | 2293 ms | 984 ms | 24.0 chunks/s | $0.0009 | 0.595 |
| (reference) Jev oracle top-6 / random 6 | | | | | 1.000 / 0.122 |

**Why local:** stage A runs on every sub-question in every round and is a small call, where a network round trip (0.65-2.3 s) dominates and the local model answers in ~50 ms; it costs nothing; it adds no second paid dependency or rate limit; and on this small sample it also ranked relevant chunks at least as well as the paid models. **Honest trade-off:** for bulk chunk embedding (stage B) the API is ~5x faster per chunk (local 16.9/s vs 91.7/s), and the benchmark sample is small (7 queries), so "local ranks better" is a weak claim, "local is not worse" is what the data supports. In the eval runs local embedding took ~57 s of busy time per goal run (spread over concurrent threads) versus ~161 s of fetching. If stage B latency became the bottleneck, swapping in the API is a one-class change (`OpenRouterEmbedder` exists in `ara/embedder.py`), but the final config contains only the local model.

## Hard rules

* **Pydantic structured extraction.** `PageAssessment{is_relevant: bool, reason: str, key_facts: list[str]}`; malformed output is retried once, then the page is dropped (fail-closed). A page marked relevant with no facts is treated as irrelevant. Every discarded page (stage `A_cosine`, `budget`, `fetch`, `dedup`, `C_judge`, `extract`) is written to the JSONL trace as a `discarded` event with its reason.
* **Stop conditions, all explicit.** converge when every sub-question lineage has ≥ 2 valid notes from distinct pages *and* the verifier agrees; otherwise hard stops: `max_fetches` (100 page extractions/goal, then status `BudgetLimited` and the report is written from what we have), `max_rounds=3`, stall (same gaps twice). No unbounded loop exists; each is covered by a test.
* **Citation anti-hallucination.** The synthesizer only receives `[n] fact` lines. `citations.validate_and_repair` then (1) removes any `[n]`, `[a, b]`, `[a-b]` number that is not a fetched page, (2) strips any URL in the body that is not a fetched page, (3) discards any model-written reference list and rebuilds `## Sources` from the cited numbers. `check_report` is the strict checker used by tests and eval. (In the eval runs the model never produced an illegal citation, `illegal_citations_removed = 0` across 63 runs, so the validator is a safety net that the unit tests exercise, not something that fired in practice.)
* **Network hygiene.** every request has a timeout and retries with backoff; page text is truncated (`page_max_chars=12000`); URLs are normalised (`https`, no `www.`, no fragment/tracking params, no trailing slash) and de-duplicated across sub-questions and rounds; the eval excludes the FRAMES dataset hosts from search results.

## Robust fetching

Search and extraction are decoupled (`SearchProvider` vs `ContentExtractor`). With `TAVILY_API_KEY` set the default is Tavily search (snippet-first) + Tavily Extract; Parallel is the alternative; with no key at all DuckDuckGo + the local HTTP extractor are used. Any URL the managed extractor cannot return falls through a chain (`ara/fetcher.py`): async `httpx` (browser-like headers, redirects, 8 s timeout, retries with exponential backoff on 429/5xx, binary content types skipped) → `trafilatura` → `readability-lxml` → BeautifulSoup text, PDFs via `pypdf` → the `r.jina.ai` reader → the search snippet as a flagged last resort (`method=excerpt`). Fetches run concurrently (bounded), with a hard per-page deadline. **For the evaluation I ran Tavily for search and Parallel Extract as the extractor** (a 10-URL probe: Parallel 10/10 pages in 4.2 s, Tavily Extract 8/10 in 3.7 s; it also kept Tavily credits for interactive use). Measured over the 42 loop runs (`results/summary.md`): **96 % of attempted pages yielded real page text and 4 % fell back to the search snippet**; the extractor failure reasons that were logged and recovered by the chain were mostly `parallel_extract_empty`, `parallel_extract_error_readtimeout`, `http_403`, `jina_too_short`, `jina_timeout`, `http_404`.

**Since the latency work** the default extractor is `ChainedExtractor`: Tavily Extract first, Parallel Extract as a hedged second request, then the same HTTP chain, with a disk page cache (see [Latency optimisation](#latency-optimisation)). In the interleaved re-run 94 % (cosine+judge) / 93 % (judge_only) of attempted pages produced real text and 6-7 % fell back to the snippet; pages came 77-80 % from Tavily Extract, 12-14 % from Parallel, the rest from the HTTP chain.

## Evaluation design

There is no single gold standard for "research a topic on the web", so the eval has two parts:

**(a) Factual multi-hop with gold answers: 15 questions sampled (seed 42) from [Google FRAMES](https://huggingface.co/datasets/google/frames-benchmark)** (824 questions, each needs several pages to answer). This is the only part with objective correctness: Jev compares the final answer to the gold answer. It also lets us see whether verifier-triggered rewrites help (accuracy after round 1 vs at the end). FRAMES hosts are excluded from search to avoid dataset leakage.

**(b) Open-ended: 6 topics I wrote** (`eval/build_dataset.py`; hallucination in RAG, sodium-ion vs lithium-ion, GLP-1 drugs, SVB collapse, microplastics, EU AI Act) each with a 5-aspect rubric. There is no gold answer; we use RAGAS-style metrics implemented as Jev decisions rather than the `ragas` package (no extra LLM dependency, same judge as the verifier, and I can make faithfulness claim-level):

| metric | how it is computed here |
|---|---|
| **faithfulness** (claim-level citation faithfulness) | split the report into cited sentences; for each, Jev checks whether the claim is supported by the *text of the page(s) it cites* (stricter than RAGAS, which pools the whole context) → supported / claims |
| **answer relevancy** | Jev 0-2 score for "does the report directly and completely address the question", normalised to 0-1 |
| **context precision** | fraction of the notes handed to the synthesizer that Jev judges relevant to the question |
| **context recall** | open: fraction of rubric aspects present in the notes. factual: P(notes contain what is needed to derive the gold answer) |
| **rubric coverage** (open only) | fraction of the rubric aspects the *report* covers with specifics |
| **correctness** (factual only) | Jev: final answer = gold answer? |

Every item was run in three configs: **one-shot baseline** *(earlier run, baseline code since removed)* (one search with the raw topic, the top-5 pages' first 3000 chars as notes, same synthesizer + citation validator, no plan/judge/loop/verifier), **loop + cosine+judge**, **loop + judge_only**.
Grading uses Jev, i.e. the same judge family as the verifier, but with information the agent never had (gold answer, rubric); that shared-judge bias is a limitation (below).

## Results

Real runs, no cherry-picking. There are two evaluation runs of the same 21 items:

* **Before** latency work (`runs/eval/`, 63 runs = 21 items × 3 configs incl. the archived one-shot baseline †). Tables in this section are from this run.
* **After** latency work (`runs/eval_after/`, 42 runs = 21 items × {cosine+judge, judge_only}, interleaved under the same machine load). See [Latency optimisation](#latency-optimisation) for those numbers.

All numbers are copied from `results/summary.md` (generated by `eval/report.py` from the run JSONs and `grades.jsonl`) and `results/latency.md` (`eval/latency.py`).

### Factual (FRAMES, n = 15)

| config | accuracy | acc. after round 1 | avg rounds | rewrite rate | rewrites helped / hurt | faithfulness | ctx precision | ctx recall | avg latency s (p50) | avg s / round | avg tokens | avg $ / q |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline (one-shot) † | 0.00 | 0.00 | 1.00 | 0.00 | - | 0.76 | 0.24 | 0.23 | 32 (30) | - | 4,958 | 0.0014 |
| loop + cosine+judge | **0.60** (9/15) | 0.40 | 2.13 | 0.80 | 4 / 1 (of 12) | 0.81 | 0.54 | 0.82 | 203 (161) | 91 | 75,746 | 0.0096 |
| loop + judge_only | 0.47 (7/15) | 0.27 | 1.67 | 0.67 | 3 / 0 (of 10) | 0.74 | 0.56 | 0.68 | 121 (109) | 70 | 397,225 | 0.0238 |

* **Loop vs baseline:** 0/15 → 9/15 and 7/15. The baseline's 0 is partly an artefact of the setup: its synthesizer is told to answer only from the retrieved notes and say "the evidence does not determine the answer" otherwise, and a single search with the raw multi-hop question rarely retrieves all hops. It measures "does one search suffice?" (no), not model knowledge.
* **Did rewrites help?** Yes, in the sense that matters: answers *improved from round 1 to the end* in 4 of 12 multi-round cosine+judge runs (and got worse in 1), 3 of 10 judge_only runs (worse in 0). Accuracy after round 1 alone would have been 0.40 / 0.27, so the rewrite rounds account for +0.20 for both loop configs.
* Where it did not converge: cosine+judge ended `complete` 8, `no_progress_paused` 5, `back_off_paused` 2 (of 15); judge_only `complete` 7, `budget_limited` 4, `no_progress_paused` 4.

### Open-ended (n = 6, RAGAS-style, Jev-judged)

| config | rubric coverage | faithfulness (claim vs cited page) | answer relevancy | ctx precision | ctx recall | avg rounds | avg latency s | avg tokens | avg $ / topic |
|---|---|---|---|---|---|---|---|---|---|
| baseline (one-shot) † | 0.53 | 0.94 | 0.93 | 0.80 | 0.70 | 1.00 | 79 | 4,396 | 0.0015 |
| loop + cosine+judge | 0.87 | 0.95 | 0.98 | 0.94 | 0.93 | 1.00 | 82 | 66,296 | 0.0105 |
| loop + judge_only | 0.90 | 0.96 | 0.98 | 0.98 | 0.97 | 1.00 | 158 | 514,542 | 0.0328 |

On open topics the verifier accepted round 1 every time (all 6 runs in both loop configs finished in 1 round; judge_only had one `budget_limited` stop), so the rewrite path is only exercised by the factual part here (and by the extra example run, which took 2 rounds). The loop's coverage gain over one-shot (0.53 → 0.87-0.90) comes from planning sub-questions and reading more pages, not from rewriting. Faithfulness is high everywhere (0.94-0.97); the one-shot baseline is faithful because it says little.

† = the one-shot baseline: numbers from the earlier run. Its code (`ara/baseline.py`) has since been removed and it is not re-run; the saved outputs in `runs/eval/baseline/` are kept as the record.

n is small (15 and 6): a one-question swing is 6.7 points of accuracy. Read the differences between the two loop configs as "no clear quality difference", not as a ranking.

## Cosine prefilter vs judge everything

Per goal run, averaged over all 21 items. Before = first run; after = the interleaved re-run with the latency changes (the only fair latency comparison between the two configs):

| | cosine+judge (before → after) | judge_only (before → after) |
|---|---|---|
| pages fetched (extractor calls) | 33.6 → 32.0 | 89.1 → 78.4 |
| passages judged by Jev | 99 → 95 | 992 → 906 |
| Jev calls | 10.3 → 11.6 | 64.0 → 66.9 |
| chunks embedded locally | 348 → 301 | 0 |
| Jev $ per run | 0.0019 → 0.0018 | 0.0160 → 0.0144 |
| generator $ per run | 0.0080 → 0.0071 | 0.0104 → 0.0101 |
| budget-limited stops (max_fetches=100) | 0 / 21 → 0 / 21 | 5 / 21 → 2 / 21 |
| FRAMES accuracy | 9/15 → 8/15 | 7/15 → 8/15 |
| open rubric coverage / ctx recall | 0.87 / 0.93 → 0.87 / 0.97 | 0.90 / 0.97 → 0.93 / 1.00 |
| avg latency FRAMES / open (s) | 203 / 82 → **99 / 71** | 121 / 158 → **96 / 73** |
| p50 latency all items (s) | 103 → **55** | 134 → **64** |

What the numbers say:
* The prefilter's real saving is **fetches and tokens, not judge dollars.** Jev is cheap and fast (a 16-passage batch returns in ~0.1 s), so judging everything costs only ~$0.015 per run. judge_only pays for fetching ~2.5x as many pages, judging ~10x as many passages, and carrying more notes into later stages (366k vs 71k tokens per factual question after the latency work), and it still hit the fetch budget in 2 of 21 runs (cosine+judge: 0).
* **Quality is a wash within noise.** After the re-run both configs got 8/15 on FRAMES (before: 9 vs 7); judge_only is slightly ahead on open-topic recall (coverage 0.93 vs 0.87). Each configuration has a mechanism: the top-6-by-snippet cut can drop a good page; judge_only can run out of fetch budget.
* **Latency is now the same for both** under identical load (avg 99 s vs 96 s on FRAMES, 71 s vs 73 s on open topics; p50 over all items 55 s vs 64 s). Before, the difference (203 s vs 121 s FRAMES, 82 s vs 158 s open) was dominated by when each config ran, not by the config. After the changes, cosine+judge's cost is ~60 busy-s of local CPU embedding per run; judge_only's is fetching ~2.5x more pages; on this box they end up at similar wall-clock time.

**Recommendation (refreshed):** default to **`cosine+judge`**. With equal accuracy and equal latency, it is the cheaper and more predictable choice: ~2.5x fewer page extractions (which also matters for third-party extract quotas), ~5x fewer generator tokens, ~8x lower judge cost, and it never hit the fetch budget. Use **`judge_only`** when the candidate set is small (≤ ~10 results), when pages are already cached, or for broad open topics where a few points of recall are worth ~3x the cost. Jev stays the final relevance arbiter in both; the cosine step is only a coarse cut (top-6 of 20 pages, top-3 passages per page).

## Latency optimisation

### Where the time went (profiled from the first run's traces)

From the JSONL traces (event timestamps) and per-stage timers of the 15 FRAMES runs of cosine+judge (avg 203 s, p50 161 s, 2.13 rounds per run):

| phase (wall clock) | p50 / round | p90 / round | what is in it |
|---|---|---|---|
| plan | 3 s (once) | | 1 generator call |
| **research phase** (search → filter → fetch → judge → extract, sub-questions in parallel) | **43 s** | **177 s** | dominated by page extraction |
| synthesize + verify tail | 12 s | 29 s | 1 DeepSeek call writing the report (+ a 0.2 s Jev call) |

* **Critical path = page extraction tail latency.** Per-stage busy time per run: fetch 203 s, synthesize 56 s, embed 50 s, extract 41 s, judge 0.9 s, verify 0.3 s. The p90 research phase (177 s) came from slow extract batches: Parallel Extract `ReadTimeout`s (20 s × 2 tries + backoff) followed by the HTTP fallback chain (direct fetch + r.jina.ai, up to 12 s each), all *serial* within a 10-URL batch, and every sub-question waited for its *whole* batch before any judging started. A probe on the same URLs: Tavily Extract 2.9 s / 10 URLs, Parallel 14.4 s, the local HTTP chain 5.2 s.
* **Second: synthesis.** DeepSeek V3.2 generates at ~50 tok/s, so a 500-1,200-token report takes 11-29 s per round; on the same prompts `google/gemini-2.5-flash-lite` took 1.3-5.8 s at the same or lower price.
* Judging (Jev) and verification were never on the critical path (≤ 0.2 s per call).

### What changed (`95e3652`, plus the interleaved runner)

1. **`ChainedExtractor`** (`ara/providers.py`), now the default: small batches (5 URLs), batches run concurrently. Each batch goes Tavily Extract → (hedged) Parallel Extract → local HTTP chain → search snippet. Hedging: Parallel is only started if Tavily has not returned usable text within 6 s, and whichever answers first per URL wins. API timeouts are 15 s with one try (was 20 s × 2), and the HTTP fallback timeout is 6 s.
2. **Pipelining:** `extract_iter` yields each batch as soon as it is done; `research_subquestion` immediately chunks/embeds it and submits its Jev relevance batch to a background pool while the other batches are still downloading, so judging overlaps fetching instead of following it.
3. **Disk page cache** (`cache/pages/`, keyed by normalised URL): pages extracted once are reused by later rounds, rewritten queries and other questions without a network call, and cached pages do not count against `max_fetches` (in the re-run: 264 disk-cache hits).
4. **Fast synthesizer:** `SYNTH_MODEL = google/gemini-2.5-flash-lite` ($0.10 / $0.40 per M tokens) writes the report; planner, rewriter and the Pydantic extractor stay on DeepSeek V3.2. The citation validator, Pydantic schema, evidence gate, 3-round cap and stop rules are unchanged.
5. **Fair measurement:** `eval/run_eval.py` now interleaves configs (item 1 in both configs, item 2 in both, …) with 3 workers, so both configs see the same machine and API load.

### Before → after (same 21 items; `results/latency.md`)

Wall-clock phases, FRAMES (n = 15), seconds:

| config | run | total p50 | total p90 | total mean | research phase / round p50 | research / round p90 | synth+verify / round p50 | synth+verify p90 | rounds / run |
|---|---|---|---|---|---|---|---|---|---|
| cosine+judge | before | 161 | 347 | 203 | 43 | 177 | 12 | 29 | 2.13 |
| cosine+judge | **after** | **69** | **234** | **99** | **27** | **38** | **3** | **5** | 2.13 |
| judge_only | before | 109 | 179 | 121 | 59 | 95 | 11 | 13 | 1.33 |
| judge_only | **after** | **76** | 222 | **96** | **31** | **37** | **5** | **7** | 1.87 |

All 21 items:

| config | run | total p50 | total p90 | total mean | research / round p50 | research / round p90 | synth+verify / round p50 |
|---|---|---|---|---|---|---|---|
| cosine+judge | before | 103 | 340 | 168 | 46 | 174 | 13 |
| cosine+judge | after | **55** | **246** | **91** | **28** | **39** | **4** |
| judge_only | before | 134 | 195 | 132 | 70 | 121 | 12 |
| judge_only | after | **64** | 256 | **89** | **31** | **37** | **5** |

Per-stage busy seconds per run, all 21 items, p50 / p90 (summed over concurrent sub-questions, so they can exceed wall time):

| stage | cosine+judge before | cosine+judge after | judge_only before | judge_only after |
|---|---|---|---|---|
| plan | 2.9 / 6.6 | 2.6 / 3.4 | 2.6 / 3.3 | 2.3 / 2.9 |
| search | 7.2 / 12.7 | 8.2 / 11.9 | 4.9 / 8.4 | 6.0 / 8.8 |
| embed_snippets | 6.4 / 15.6 | 4.9 / 6.7 | - | - |
| fetch | 75.5 / 391.3 | 72.2 / 126.5 | 181.9 / 276.6 | 92.6 / 268.6 |
| embed_chunks | 27.8 / 108.3 | 25.2 / 41.1 | - | - |
| judge_relevance (wait after fetch) | 0.8 / 1.7 | 0.7 / 1.2 | 1.7 / 3.0 | 0.8 / 1.3 |
| extract (Pydantic) | 23.3 / 45.9 | 19.0 / 38.5 | 15.5 / 44.6 | 20.2 / 28.5 |
| synthesize | 26.2 / 51.2 | 4.5 / 9.9 | 22.0 / 29.1 | 7.4 / 15.0 |
| verify | 0.2 / 0.4 | 0.2 / 0.3 | 0.2 / 0.2 | 0.1 / 0.3 |
| rewrite | 2.1 / 7.8 | 1.8 / 5.0 | 0.0 / 3.3 | 0.0 / 4.5 |

* **Mean latency halved for cosine+judge** (FRAMES 203 → 99 s, all items 168 → 91 s) and dropped 20-30 % for judge_only (FRAMES 121 → 96 s, all items 132 → 89 s; its open topics 158 → 73 s). The research-phase p90 per round fell from 177 s to 38 s (cosine+judge) and from 95 s to 37 s (judge_only): the extraction tail is gone. The synth+verify tail per round went from 12 s to 3-5 s (p50).
* **What is left:** the total p90 (222-256 s) now comes from the number of rounds (3-round runs) and a few slow outliers (one 139-146 s research phase on an open topic in both configs), not from any one stage. The biggest remaining busy times are fetch (~72-93 s p50, mostly overlapped), local CPU embedding (~25 s p50 for cosine+judge) and the per-page Pydantic extraction calls on DeepSeek (~19-20 s p50).
* Caveat: "before" ran with configs at different times and machine load; "after" is interleaved. Part of the gain for the before/after comparison may be load. The after-only comparison between the two configs is the fair one.

### Quality impact of the latency changes

| | cosine+judge before → after | judge_only before → after |
|---|---|---|
| FRAMES accuracy | 9/15 → 8/15 | 7/15 → 8/15 |
| accuracy after round 1 | 0.40 → 0.20 | 0.27 → 0.20 |
| rewrites helped / hurt | 4 / 1 → 6 / 1 | 3 / 0 → 5 / 0 |
| faithfulness (FRAMES) | 0.81 → 0.87 | 0.74 → 0.88 |
| open: rubric coverage | 0.87 → 0.87 | 0.90 → 0.93 |
| open: faithfulness | 0.95 → 0.98 | 0.96 → 0.99 |
| status `complete` (of 21) | 14 → 16 | 12 → 17 |

Net accuracy is unchanged within noise (16/30 correct before, 16/30 after, across both configs). The items flipped in both directions: cosine+judge lost 4 (frames_142, 250, 604, 654) and gained 3 (frames_25, 754, 758). Looking at the losses: frames_654 is retrieval drift (round-1 synthesis said "no information", and the rewriter wrongly placed the mosque in Ohrid instead of Sarajevo, so the evidence never contained the heights); frames_250 and frames_604 are synthesis slips (1849 instead of 1858; 2010 instead of 2011 for the Oscar year); frames_142 picked the wrong statute. Round-1 accuracy dropped (0.40 → 0.20) while rewrites recovered more (6 helped vs 4), so the faster synthesizer seems more willing to answer from partial evidence and the verifier/rewrite loop compensates. Faithfulness went up in both configs. With n = 15, none of these differences is significant; a careful next step is to keep DeepSeek as synthesizer for factual questions only and re-check.

## Score-ordered notes

The Jev relevance step (stage C) is a `score` question on a 0-2 scale (not relevant / partially relevant / highly relevant), so it already returns a numeric relevance score per passage. Before, only the keep/drop threshold used it. Now:

* each kept page's best Jev passage score is stored on its notes (`Note.relevance`) and logged in the trace (`page_kept` with `jev_relevance`, plus a `notes_ordered` event per round listing the sources in the order the synthesizer saw them);
* after filtering, the kept notes of all rounds are sorted by that score descending, with discovery order as the stable tiebreak (`order_notes_by_score`), and only the synthesizer gets this ordered list (the verifier and rewriter see the notes as before);
* citation numbers `[1], [2], ...` are assigned by first appearance of the source in that list, so they follow the score order too.

This is **not a separate reranker**: it is free ordering from the judge's own score, with no extra model call. A pairwise Jev comparison was rejected because it costs O(n²) calls and is unnecessary: the synthesizer's context is not truncated, so only the order of the evidence matters, which the pointwise score already gives. The citation validator, Pydantic extraction and stop rules are unchanged. Offline test: `test_notes_ordered_by_jev_score`. **Update:** the follow-up comparison below did not show a benefit, so ordering is now **off by default** (`Config.order_by_score`, env `ORDER_BY_SCORE=1` enables it); see [Disentangling score-ordering from the search provider](#disentangling-score-ordering-from-the-search-provider).

### Measured effect (cosine+judge only, same 21 items; `runs/eval_scored/`)

**Confound, read first:** the Tavily plan ran out of credits (976 / 1000 used, HTTP 432 "exceeds your plan's set usage limit") after 3 items of the first attempt. Those 3 items were discarded (kept locally, gitignored, in `runs/eval_scored_failed_tavily/`). The full re-run used **Parallel search** instead of Tavily (`SEARCH_PROVIDER=parallel`); extraction stayed the chained extractor, served mostly from the disk page cache (117 cache hits) or Parallel Extract, because Tavily Extract was also over quota. The previous after-run used Tavily search. The evidence therefore differs a lot between the two runs: the overlap of note source pages per item (Jaccard) is 0.03 on average, versus 0.16 between the two earlier Tavily runs. So the comparison below mixes the ordering change with a different search engine and cannot isolate the effect of score-ordering.

| cosine+judge | previous after-run (Tavily search) | score-ordered (Parallel search) |
|---|---|---|
| FRAMES accuracy | 8/15 (0.53) | 5/15 (0.33) |
| FRAMES accuracy after round 1 | 3/15 | 2/15 |
| FRAMES faithfulness | 0.87 | 0.87 |
| FRAMES context precision / recall | 0.61 / 0.66 | 0.56 / 0.75 |
| FRAMES avg rounds | 2.13 | 2.27 |
| FRAMES latency mean / p50 / p90 (s) | 99 / 69 / 234 | 75 / 79 / 95 |
| FRAMES $ / question | 0.0086 | 0.0099 |
| open rubric coverage | 0.87 | 0.80 |
| open faithfulness | 0.98 | 0.97 |
| open latency mean (s) | 71 | 80 |
| status `complete` (of 21) | 16 | 13 |

Per item on FRAMES: gained frames_604, frames_654; lost frames_228, frames_25, frames_281, frames_754, frames_758.

**Reading:** accuracy went down by 3 items, but with n = 15 and a changed search backend this is not evidence that ordering hurts. Scores are also compressed: 677 of 1578 kept notes scored ≥ 1.95 (Jev 0-2, and only pages above 1.0 are kept), so many ties are broken by discovery order. Another caveat: the score is Jev's relevance to the *sub-question* that retrieved the page, so pages from different sub-questions are ranked on slightly different yardsticks. A clean measurement would replay the exact search results of the previous run (a recorded-search provider) so only the note order changes; that was not done here.

## Disentangling score-ordering from the search provider

The score-ordering re-run above switched to Parallel search because Tavily ran out of credits. To separate the two effects, cosine+judge was re-run on the same 21 items with **Parallel search and score-ordering OFF** (`ORDER_BY_SCORE=0`, discovery order), using the disk page cache (335 cache hits). Tavily was not used.

| cosine+judge | Tavily + no ordering (previous after-run) | Parallel + ordering (`runs/eval_scored`) | Parallel + no ordering (`runs/eval_parallel_noorder`) |
|---|---|---|---|
| FRAMES accuracy | 8/15 | 5/15 | 8/15 |
| FRAMES accuracy after round 1 | 3/15 | 2/15 | 5/15 |
| FRAMES faithfulness | 0.87 | 0.87 | 0.89 |
| FRAMES latency mean / p50 / p90 (s) | 99 / 69 / 234 | 75 / 79 / 95 | 63 / 58 / 97 |
| FRAMES $ / question | 0.0086 | 0.0099 | 0.0106 |
| open rubric coverage | 0.87 | 0.80 | 0.90 |
| open faithfulness | 0.98 | 0.97 | 0.97 |

Per-item FRAMES correctness (T = Tavily/no-order, Po = Parallel/ordering, Pn = Parallel/no-order):

| item | T | Po | Pn |
|---|---|---|---|
| frames_104 | ✓ | ✓ | ✓ |
| frames_114 | ✓ | ✓ | ✓ |
| frames_89 | ✓ | ✓ | ✓ |
| frames_228 | ✓ | ✗ | ✓ |
| frames_281 | ✓ | ✗ | ✓ |
| frames_558 | ✗ | ✗ | ✓ |
| frames_604 | ✗ | ✓ | ✓ |
| frames_654 | ✗ | ✓ | ✓ |
| frames_25 | ✓ | ✗ | ✗ |
| frames_754 | ✓ | ✗ | ✗ |
| frames_758 | ✓ | ✗ | ✗ |
| frames_142, 250, 692, 759 | ✗ | ✗ | ✗ |

**What can be concluded:**
* The earlier drop from 8/15 to 5/15 is **not explained by switching to Parallel search**: with Parallel and ordering off, accuracy is back at 8/15, and open-topic coverage is 0.90 (Tavily 0.87). Parallel is a viable replacement for Tavily as the search provider.
* With the same search provider, ordering on scored 5/15 and ordering off 8/15. The three flips (frames_228, 281, 558) all went against ordering. That points in the direction of "ordering by the judge score does not help, and may hurt", but it is **not conclusive**: n = 15, one run per cell, and the two Parallel runs retrieved different evidence (per-item overlap of note source pages, Jaccard, is 0.11-0.88, mean ~0.4). Run-to-run variation of the web and of the generator is of the same order as a 3-item difference.
* Round-1 accuracy (3 → 2 → 5) and latency vary similarly between runs; the latency of the Parallel runs is lower partly because of the warm page cache.
* Possible mechanism to check: the Jev relevance score is relative to the sub-question that retrieved the page and is compressed near 2.0, so a global sort can push notes for one hop of a multi-hop question below notes for another hop.

**Default:** score-ordering stays available but is **off by default** (`order_by_score=False`, env `ORDER_BY_SCORE=1` to enable) until a controlled comparison (replayed search results, several repeats) shows a benefit.

### Search-provider recall bake-off (no LLM)

The same 89 planner sub-queries from the Tavily after-run were sent to Parallel and keyless DuckDuckGo; Tavily recall is computed from its recorded pages (no new Tavily calls). Details: `results/search_bakeoff.md`, script `eval/search_bakeoff.py`.

| provider | queries with 0 results | avg results/query | latency/query mean s | snippet recall (gold alias in titles+snippets) | page-text recall (disk cache) |
|---|---|---|---|---|---|
| Parallel | 0/89 | 20.0 | 1.29 | 11/15 | 11/15 |
| DuckDuckGo (keyless) | 28/89 (22 more only after retry) | 4.2 | 3.32 | 3/15 | 8/15 |
| Tavily (recorded) | - | - | - | not recorded | 12/15 |

* Page-text recall is a lower bound: only 34-44 % of retrieved URLs are in the disk cache, and no new Extract calls were made.
* Three items have computed answers (frames_104: 103 = 1984 − 1881; frames_692: 2,452 ft; frames_754: 228 times) whose gold string need not appear in any page; frames_692's 2,452 appears for no provider. So ~12-14/15 is the practical ceiling.

**Search provider recommendation:** use **Parallel** as the primary search provider while Tavily is out of credits. It matches Tavily on end-to-end FRAMES accuracy (8/15 vs 8/15 with ordering off) and is close on recorded page recall (11/15 vs 12/15), with fast, complete result lists (20 results/query, 1.3 s). Keep keyless DuckDuckGo only as an emergency fallback: it returned nothing for 28/89 queries and had the lowest recall. When Tavily credits are available again, an interleaved Tavily-vs-Parallel run would settle whether either is better.

## Final fixes: Parallel-first providers, source-quality filter, contiguous citations

**1. Provider defaults and fallback chain.** `auto_provider()` now returns a `FallbackSearchProvider` chain **Parallel → Tavily → DuckDuckGo** (only providers whose key is set; `SEARCH_PROVIDER=<name>` still pins one). A provider that answers with a quota/auth error (HTTP 401, 402, 403, 429, 432; `ProviderUnavailable`, not retried) is disabled for the rest of the process; an error or empty result falls through to the next provider for that query. Each fallback is logged as a `search_fallback` trace event. `ChainedExtractor` is now **Parallel Extract first**, Tavily Extract as the hedge (started if Parallel has not answered in 6 s), then the local HTTP chain, then the snippet; an extractor that hits a quota/auth error is skipped for the rest of the process. This fixes the quickstart, which previously picked Tavily whenever `TAVILY_API_KEY` was set and failed with HTTP 432.

**2. Source-quality score (same Jev call).** The stage-C Jev relevance call now asks a second `score` question per passage: *source quality 0-2* (2 = primary/authoritative/reference: Wikipedia, official sites, papers, reputable news; 1 = ordinary article/blog with substance; 0 = video pages, SEO/content farms, market-report sales pages, spam, forums with no substance). The source URL is passed in the Jev state. Rule: **quality ≤ `quality_drop_max` (default 0.5) → drop, logged as `low_quality`**, regardless of relevance; otherwise keep/drop by relevance as before. If the Jev call fails, quality defaults to 2 (fail-open). The page quality (max over its judged passages) is stored on notes (`Note.source_quality`) and in `page_kept` / `discarded` trace events. Quality does **not** affect ordering (ordering stays off by default). No extra LLM calls.

**3. Contiguous citations.** After validation, citations in the final report are renumbered [1..N] by first appearance, and the Sources list contains only cited sources. The validator semantics are unchanged (illegal numbers and unfetched URLs are still removed first); the run JSON `sources` must use the same final numbering (guarded by `test_saved_sources_match_report_numbering`; see the faithfulness post-mortem below for what happens when it does not).

### Results: cosine+judge, Parallel search, ordering off, with the quality filter

Three cells: the previous run (`runs/eval_parallel_noorder`), the first quality-filter run **as originally graded** (`runs/eval_quality`, grades kept in `grades_stale_mapping.jsonl`), the same run **re-graded after repairing its saved `sources`** (see the post-mortem), and a **fresh run of the final code** (`runs/eval_final`, same 21 items, Parallel, ordering off, cache on).

| cosine+judge, Parallel, no ordering | previous (no quality filter) | quality filter, as first graded (**invalid mapping**) | same run, mapping repaired | fresh run, final code |
|---|---|---|---|---|
| FRAMES accuracy | 8/15 | 8/15 | 8/15 | 10/15 |
| FRAMES accuracy after round 1 | 5/15 | 4/15 | 4/15 | 3/15 |
| FRAMES faithfulness | 0.89 | ~~0.72~~ | 0.92 | 0.93 |
| FRAMES answer relevancy / ctx precision / ctx recall | 0.89 / 0.63 / 0.79 | 0.91 / 0.62 / 0.72 | 0.91 / 0.62 / 0.72 | 0.94 / 0.59 / 0.79 |
| FRAMES latency mean / p50 (s) | 63 / 58 | 52 / 50 | 52 / 50 | 54 / 49 |
| FRAMES $ / question | 0.0106 | 0.0096 | 0.0096 | 0.0098 |
| open rubric coverage | 0.90 | 0.87 | 0.87 | 0.73 |
| open faithfulness | 0.97 | ~~0.62~~ | 0.98 | 0.97 |

Between "previous" and "fresh run" the only code change is the quality filter. Faithfulness is unchanged (0.89 → 0.93 FRAMES, 0.97 → 0.97 open), latency ≈ 10 s lower, cost ≈ 8 % lower. The accuracy difference (8/15 → 10/15: frames_25 and frames_754 flipped to correct, none to wrong) and the drop in open rubric coverage (0.90 → 0.73, i.e. about one aspect less on average) are the size of run-to-run noise at n = 15 / 6 and I do not claim either as an effect of the filter. I did **not** run the interleaved quality ON/OFF A/B (the root cause was found before it was needed and the budget went to the fresh run).

**Low-quality drops (first quality run):** 28 page instances (sub-question × page) were dropped as `low_quality`; 8 of them were pages kept in the previous run. Domains: facebook.com (3), tributemovies.com (2), and one each of happytours.eu, knowpia.com, khelnow.com, ringkong.com, sportskeeda.com, artificialanalysis.ai, info.mysticstamp.com, dailypassport.com, kw3.com, ace.ewapub.com, ask-oracle.com, birthdaybuddies.net, thedateis.com, soapcentral.com, rocketreach.co, medium.com, claimdepot.com, zoominfo.com, famousfix.com, wikimotors.org, townline.org, presidentsforkids.com, zippia.com. **Wikipedia: 21 kept, 0 dropped.**

### Post-mortem: the "faithfulness regression" was a bug in my evaluation harness, not in the agent

**Symptom.** After adding the quality filter and contiguous renumbering, claim-level faithfulness fell from 0.89 to 0.72 (FRAMES) and from 0.97 to 0.62 (open), spread over most items, with accuracy unchanged. My first write-up blamed synthesizer mis-attribution. That was wrong.

**What I ruled out, in order.**
1. *Grader change:* `eval/grade.py` is byte-identical to the version that produced the previous run's numbers. Re-grading the previous run's saved reports with the current grader reproduces 0.885 / 0.966 exactly.
2. *Synthesizer mis-attribution:* re-running the synthesizer offline on the saved notes of the bad run gave correctly attributed citations (11/11, 1/1, 11/11 claims on three items). A lexical check (does the cited page contain the claim's numbers?) passed for 95 of 96 claims in the previous run but only 72 of 91 in the bad run, and the missing numbers I inspected were in a neighbouring source.
3. *The off-by-one:* in the bad run's `open_2`, "458 Wh/kg" was cited as [4]. The report's own Sources list had [4] = interestingengineering.com, which does contain 458 Wh/kg, but the run JSON `sources` (which the grader reads to look up the cited page) had [4] = arstechnica.com. Over the 21 reports, 204 of the listed sources had a different URL in the JSON than in the report's Sources list (19 of 21 reports affected; the other two happened to have identical numbering).

**Root cause** (inferred from the timeline and from the JSON `sources` being exactly the pre-renumbering note order). I started the quality-filter eval and then edited `ara/synthesizer.py` (return the *renumbered* sources) while the eval process was still running. The eval process had already imported the old module, so its `synthesize()` returned the sources in the *pre-renumbering* numbering while `validate_and_repair` (already updated) renumbered the report body and Sources list. Every saved run therefore had a report numbered by first appearance and a `sources` map numbered by note order. The grader looked claims up in the wrong page whenever the two numberings differed, i.e. almost always, so it marked correctly attributed claims as unsupported. The agent's actual output was fine. I then compounded it by re-validating the saved reports offline against the mismatched `sources`, which rewrote their Sources lists in the same wrong numbering (restored from git history, see below).

**Fix.** (a) The 21 saved JSONs of `runs/eval_quality` were repaired from the original reports' own Sources lists (the report text is the ground truth the user sees) and re-graded: faithfulness 0.915 FRAMES / 0.981 open. The first grades are kept as `runs/eval_quality/grades_stale_mapping.jsonl`. (b) New test `test_saved_sources_match_report_numbering`: runs the pipeline with a synthesizer that cites notes out of order and asserts the returned/saved `sources` equal the report's Sources list. (c) A fresh 21-item run with the final code (`runs/eval_final`) was verified to have 0/21 reports where the JSON `sources` and the report disagree, and graded: table above. Lesson: never edit code under a running evaluation.

**Not added.** Because synthesizer mis-attribution is not the cause (its attribution is already ~99 % lexically correct on the previous run and fully aligned in the re-synthesis check), I did not add a post-synthesis re-attribution pass; it would cost calls or complexity to fix a problem the measurements do not show. If a larger evaluation shows genuine mis-attribution, the cheap deterministic check (does the cited note contain the claim's numbers/entities, else re-map to the note that does) is the next step.

**Spend for this investigation:** re-grading two runs $0.10 + fresh run $0.21 + its grading $0.05 ≈ **$0.36**.

**Example report:** `examples/sample_report.md` regenerated on the same solid-state-batteries topic with the new defaults (search chain Parallel → Tavily → DuckDuckGo, quality filter on, ordering off): status **`complete` after 1 round**, 37 s, $0.011 (previous example: `no_progress_paused` after 2 rounds, 114 s, $0.024). 18 sources, numbered [1..18] contiguously; citations pass `check_report`. One page dropped as low quality (greyb.com). No YouTube sources this time.

## Cost and latency breakdown

Stage busy-seconds per run before the latency work (summed across concurrent threads; the wall clock is the last column). The after-numbers are in [Latency optimisation](#latency-optimisation).

| config | plan | search | embed snip. | fetch | embed chunks | judge | extract | synthesize | verify | rewrite | total wall |
|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline † | - | 2.3 | - | 13.6 | - | - | - | 29.7 | - | - | 45.6 |
| loop + cosine+judge | 3.6 | 8.1 | 8.0 | 161.0 | 49.2 | 0.9 | 36.6 | 46.5 | 0.2 | 3.0 | 168.2 |
| loop + judge_only | 3.1 | 12.9 | - | 192.0 | - | 2.4 | 22.4 | 22.5 | 0.2 | 1.5 | 131.6 |

After the latency work, the per-question cost is $0.0086 (cosine+judge) and $0.0228 (judge_only) on FRAMES, and $0.0097 / $0.0288 on open topics. Parallelism: sub-questions in a round, extraction batches, Jev batches (overlapped with fetching), per-page extractor calls, grading and eval items all run in thread pools / `asyncio` with bounded concurrency (`Config.concurrency=8`).

**Spend (OpenRouter, from per-call `usage.cost`).** First evaluation: 63 eval runs $0.789; grading (done twice after fixing a truncation bug in the context-precision metric) $0.289; embedding benchmark + Jev relevance labels $0.026; dev/smoke runs and probes $0.040; the example report $0.024 → ≈ $1.17. Latency work: 42 re-runs $0.701; grading $0.117; profiling probes and a smoke run ≈ $0.02 → ≈ $0.84. **Total ≈ $2.0.** Non-OpenRouter calls are not in that figure: Tavily (search 1 credit each, Extract 1 credit per 5 URLs on the free 1,000-credit plan; first run ~250 searches, re-run ~240 searches plus ~2,000 extracted pages; the Tavily usage endpoint showed 240 credits used when last checked, it appears to lag), and Parallel Extract (first run ~2,700 URLs, re-run fewer because it is only the hedge; $1 / 1,000 URLs if billed). A pair of duplicate `judge_only` runs from a runner I killed in the first evaluation are not included (small).

## Tests

Offline, no network, no keys (`MockSearchProvider`, `MockExtractor`, `MockLLM`, hash embedder): `tests/test_offline.py`

| case | test |
|---|---|
| irrelevant page filtered (and logged with a reason), both filter configs | `test_irrelevant_page_filtered` |
| duplicate / tracking-param URL skipped, extractor never asked twice | `test_duplicate_url_skipped` |
| budget reached → clean `BudgetLimited` stop, report still produced | `test_budget_reached_clean_stop` |
| round cap → clean `BackOffPaused` stop | `test_round_cap_clean_stop` |
| illegal citation / invented URL blocked, report passes `check_report` | `test_illegal_citation_blocked`, `test_validator_unit` |
| kept notes ordered by Jev relevance score, citation numbers follow | `test_notes_ordered_by_jev_score` |
| saved run `sources` equal the report's (renumbered) Sources list | `test_saved_sources_match_report_numbering` |

## Limitations and next steps

* Small eval (15 + 6): CIs are wide; one run per item (no seeds/variance estimate). Generator temperature is 0 but web results change.
* The grader is Jev, the same family as the verifier/relevance judge, so there is shared-judge bias; gold-answer comparison reduces it for FRAMES, the open-topic metrics have no external anchor. A human spot-check of ~20 claims would be the next step.
* Faithfulness is only as good as the page text we hold: for the 4 % (first run) / 6-7 % (re-run) of pages that fell back to a search snippet, support is checked against the snippet.
* The one-shot baseline is deliberately minimal (and its 0/15 reflects "answer only from evidence"); a stronger baseline (a 2-query search, or a model answering from memory) would be a fairer, harder comparison.
* The verifier is conservative on broad open questions (the example run was stopped by the stall rule after 2 rounds with P(answered) 0.52 → 0.38) and sources include low-quality pages (YouTube, Reddit, vendor blogs); a source-quality prior or domain allow-list would help.
* judge_only was budget-limited at 100 fetches in 5/21 runs (2/21 after the latency work, thanks to the page cache); a budget sweep would separate "quality of the filter" from "budget".
* Jev thresholds (0.7 answered, 0.5 coverage, 1.0 relevance) were set once from smoke runs and not tuned.
* The faster synthesizer (Gemini 2.5 Flash Lite) cut the synthesis step from ~26 s to ~5 s per run but made two arithmetic/date slips on FRAMES that DeepSeek got right; accuracy is unchanged overall at n = 15, but this is worth a larger A/B.
* Next: query-level cache across questions, pass the verifier's *evidence* (not only gaps) to the rewriter, ask the verifier per claim.
* **Ordering by the judge's own score (implemented, see [Score-ordered notes](#score-ordered-notes)):** the Jev relevance step already returns a 0-2 score per passage; it is now stored on each kept note and the kept notes are sorted by it (descending, discovery order as stable tiebreak) before synthesis, so the synthesizer reads the most important evidence first and citation numbers follow that order. No extra model call and no separate reranker model. A pairwise Jev comparison (which of two passages is more relevant, for every pair) was considered and rejected: it is O(n²) calls and unnecessary, because the synthesizer's context is not truncated, so only the *order* of the evidence matters, and the pointwise score already gives an order.

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install requests httpx trafilatura readability-lxml beautifulsoup4 lxml_html_clean pypdf pydantic fastembed numpy ddgs pytest
python -m pytest -q                     # 12 offline tests, no network
export OPENROUTER_API_KEY=...           # generator + Jev
export PARALLEL_API_KEY=...             # default search: chain Parallel -> Tavily -> DuckDuckGo (falls through on quota/auth errors)
python run.py "your research topic" --kind open --filter cosine+judge --out report.md
python eval/build_dataset.py            # FRAMES sample + open topics -> eval/data
python eval/run_eval.py --out runs/eval_after   # both configs x 21 items, interleaved (resumable)
python eval/grade.py --runs runs/eval_after && python eval/report.py runs/eval_after   # RAGAS-style grading
python eval/bench_embed.py              # embedding benchmark -> results/embed_bench.json
python eval/latency.py runs/eval runs/eval_after   # before/after latency percentiles -> results/latency.md
```
`examples/sample_report.md` is a complete end-to-end report (topic: solid-state batteries for EVs) with its trace (`sample_trace.jsonl`) and run JSON (`sample_report.json`: status `no_progress_paused` after 2 rounds, 114 s, $0.024, citations pass `check_report`).
Eval outputs (`runs/eval/` before, `runs/eval_after/` after: `<config>/<id>.json|jsonl`, `grades.jsonl`) are committed so the tables can be regenerated without re-running.
