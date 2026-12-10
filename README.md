# Automated Research Assistant — a goal-driven agent with an external verifier

An agent that takes a research topic, plans 3-5 sub-questions, searches the web, reads and filters
pages, writes a cited report, and **only stops when an independent verifier says the question has been
answered**. The design copies the *goal-driven* pattern from [Grok Build](https://github.com/xai-org/grok-build)
(`crates/codegen/xai-grok-shell/src/session/goal_*.rs`) and from my earlier `defi-vuln-rag` project
(`loop_agent.py`, `loop_roles.py`, `confirm.py`): the goal is its own runtime object, the generator can
never declare itself done, and a separate judge model decides.

* Generator (plan / rewrite / extract / synthesize): `deepseek/deepseek-v3.2` via OpenRouter
* Judge ("JEV", every judgement): `typesafe/jev` via OpenRouter `/api/alpha/decisions` (same client style as `defi-vuln-rag/llm.py::jev`)
* Search: **Tavily** (primary `SearchProvider`), keyless DuckDuckGo, Parallel, and an offline Mock provider
* Embeddings for the cosine prefilter: **local `BAAI/bge-small-en-v1.5`** (fastembed, CPU)
* Python 3.13, `.venv`, no framework: ~1.6k lines in `ara/`

## Contents
1. [Architecture](#architecture)  2. [The loop](#the-loop)  3. [Why goal + external verifier](#why-a-goal-object-and-an-external-verifier)
4. [Staged filtering queue: cosine+judge vs judge_only](#staged-filtering-queue)  5. [Embedding model choice](#embedding-model-choice-exactly-one)
6. [Hard rules: stop conditions, Pydantic, citation check](#hard-rules)  7. [Robust fetching](#robust-fetching)
8. [Evaluation design](#evaluation-design)  9. [Results](#results)  10. [Cosine vs judge discussion + recommendation](#cosine-prefilter-vs-judge-everything)
11. [Cost / latency](#cost-and-latency-breakdown)  12. [Limitations and next steps](#limitations-and-next-steps)  13. [Run it](#run-it)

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

Real runs, 63 runs total (21 items × 3 configs), no cherry-picking; all numbers below are copied from `results/summary.md` (generated by `eval/report.py` from `runs/eval/*/*.json` and `grades.jsonl`).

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

Per goal run, averaged over all 21 items (`results/summary.md`):

| | cosine+judge | judge_only | change |
|---|---|---|---|
| pages fetched (extractor calls) | 33.6 | 89.1 | **-62 %** |
| passages judged by Jev | 99 | 992 | **-90 %** |
| Jev calls | 10.3 | 64.0 | **-84 %** |
| chunks embedded locally | 348 | 0 | +348 |
| Jev $ per run | 0.0019 | 0.0160 | -88 % |
| generator $ per run | 0.0080 | 0.0104 | -23 % |
| fetch busy-s per run | 161 | 192 | -16 % |
| embed busy-s per run | 57 | 0 | +57 |
| budget-limited stops (max_fetches=100) | 0 / 21 | 5 / 21 | |
| FRAMES accuracy | 9/15 | 7/15 | |
| open rubric coverage / ctx recall | 0.87 / 0.93 | 0.90 / 0.97 | |
| avg latency, factual / open | 203 s / 82 s | 121 s / 158 s | mixed |

What the numbers say:
* The prefilter's real saving is **fetches and tokens, not judge dollars.** Jev is cheap and fast (a 16-passage batch returns in ~0.1-0.2 s; total `judge_relevance` busy time is 0.9 s vs 2.4 s per run), so judging everything costs only ~$0.016 per run. What judge_only pays for is fetching 89 pages (2.7x), judging ~1000 passages, and carrying many more notes into every later stage (397k vs 76k tokens per factual question), which also eats the `max_fetches` budget: 5 of 21 judge_only runs ended `budget_limited` and none of cosine+judge.
* **Quality is a wash within noise**, with a plausible mechanism for each direction: judge_only has more recall on broad open topics (coverage 0.90 vs 0.87, ctx recall 0.97 vs 0.93) because the top-6-by-snippet cut can miss a good page; cosine+judge scored higher on FRAMES (9 vs 7 correct; 4 of the 6 questions only one solved were solved by cosine+judge), partly because 4 of judge_only's factual runs hit the fetch budget before finishing. I did not run judge_only with a larger budget, so the budget effect is a confound, not a finding.
* **Latency is not a clear win for cosine.** Open topics: 82 s vs 158 s (fewer pages to fetch). FRAMES: 203 s vs 121 s, because cosine+judge ran more rounds (2.13 vs 1.67) and its CPU embedding (~57 busy-s) is slower per chunk than the API would be. These two configs were also not run under identical machine load (cosine+judge shared the box with the baseline runs; judge_only ran later with 3 workers), so treat the latency comparison as indicative.

**Recommendation:** default to **`cosine+judge`**: it matches or beats judge_only on correctness here, uses 62 % fewer fetches and ~5x fewer tokens, and stays inside the fetch budget. Use **`judge_only`** when the candidate set is small (≤ ~10 results), when fetching is cheap or cached, or for open topics where recall matters more than cost (it was +0.03 rubric coverage, within noise). Keep Jev as the final relevance arbiter in both: the cosine step is a coarse recall-preserving cut (top-6 of 20, top-3 passages per page), never the decision.

## Cost and latency breakdown

Stage busy-seconds per run (summed across concurrent threads; the wall clock is the last column):

| config | plan | search | embed snip. | fetch | embed chunks | judge | extract | synthesize | verify | rewrite | total wall |
|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline † | - | 2.3 | - | 13.6 | - | - | - | 29.7 | - | - | 45.6 |
| loop + cosine+judge | 3.6 | 8.1 | 8.0 | 161.0 | 49.2 | 0.9 | 36.6 | 46.5 | 0.2 | 3.0 | 168.2 |
| loop + judge_only | 3.1 | 12.9 | - | 192.0 | - | 2.4 | 22.4 | 22.5 | 0.2 | 1.5 | 131.6 |

Page fetching dominates, then generator calls (synthesis of a long note list is the slowest model call, up to 50 s on a 140-note report); the judge and the verifier are negligible in time and cost. Parallelism: sub-questions in a round, page extraction batches, Jev batches, per-page extractor calls, grading and eval items all run in thread pools / `asyncio` with bounded concurrency (`Config.concurrency=8`).

**Spend (OpenRouter, from per-call `usage.cost`):** 63 eval runs $0.789; grading (done twice after fixing a truncation bug in the context-precision metric) $0.289; embedding benchmark + Jev relevance labels $0.026; dev/smoke runs and probes $0.040; the example report $0.024 → **≈ $1.17 total, nowhere near $5**. Non-OpenRouter calls are not in that figure: ~250 Tavily searches (1 credit each on the free plan) and ~2,700 Parallel Extract URLs (≈ $2.7 at the published $1 / 1,000 URLs if billed). A pair of duplicate `judge_only` runs from a runner I killed mid-way are not included either (their traces were discarded; small).

## Tests

Offline, no network, no keys (`MockSearchProvider`, `MockExtractor`, `MockLLM`, hash embedder): `tests/test_offline.py`

| case | test |
|---|---|
| irrelevant page filtered (and logged with a reason), both filter configs | `test_irrelevant_page_filtered` |
| duplicate / tracking-param URL skipped, extractor never asked twice | `test_duplicate_url_skipped` |
| budget reached → clean `BudgetLimited` stop, report still produced | `test_budget_reached_clean_stop` |
| round cap → clean `BackOffPaused` stop | `test_round_cap_clean_stop` |
| illegal citation / invented URL blocked, report passes `check_report` | `test_illegal_citation_blocked`, `test_validator_unit` |

## Limitations and next steps

* Small eval (15 + 6): CIs are wide; one run per item (no seeds/variance estimate). Generator temperature is 0 but web results change.
* The grader is Jev, the same family as the verifier/relevance judge, so there is shared-judge bias; gold-answer comparison reduces it for FRAMES, the open-topic metrics have no external anchor. A human spot-check of ~20 claims would be the next step.
* Faithfulness is only as good as the page text we hold: for the 4 % of pages that fell back to a search snippet, support is checked against the snippet.
* The one-shot baseline is deliberately minimal (and its 0/15 reflects "answer only from evidence"); a stronger baseline (a 2-query search, or a model answering from memory) would be a fairer, harder comparison.
* The verifier is conservative on broad open questions (the example run was stopped by the stall rule after 2 rounds with P(answered) 0.52 → 0.38) and sources include low-quality pages (YouTube, Reddit, vendor blogs); a source-quality prior or domain allow-list would help.
* judge_only was budget-limited at 100 fetches in 5/21 runs; a budget sweep would separate "quality of the filter" from "budget".
* Jev thresholds (0.7 answered, 0.5 coverage, 1.0 relevance) were set once from smoke runs and not tuned.
* Next: query-level cache across questions, reranker instead of cosine for stage A, pass the verifier's *evidence* (not only gaps) to the rewriter, ask the verifier per claim.

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install requests httpx trafilatura readability-lxml beautifulsoup4 lxml_html_clean pypdf pydantic fastembed numpy ddgs pytest
python -m pytest -q                     # 7 offline tests, no network
export OPENROUTER_API_KEY=...           # generator + Jev; TAVILY_API_KEY for Tavily (else PARALLEL_API_KEY, else DuckDuckGo)
python run.py "your research topic" --kind open --filter cosine+judge --out report.md
python eval/build_dataset.py            # FRAMES sample + open topics -> eval/data
python eval/run_eval.py                 # all 3 configs x 21 items -> runs/eval (resumable)
python eval/grade.py && python eval/report.py runs/eval   # RAGAS-style grading -> results/summary.md
python eval/bench_embed.py              # embedding benchmark -> results/embed_bench.json
```
`examples/sample_report.md` is a complete end-to-end report (topic: solid-state batteries for EVs) with its trace (`sample_trace.jsonl`) and run JSON (`sample_report.json`: status `no_progress_paused` after 2 rounds, 114 s, $0.024, citations pass `check_report`).
Eval outputs (`runs/eval/<config>/<id>.json|jsonl`, `grades.jsonl`) are committed so the tables can be regenerated without re-running.
