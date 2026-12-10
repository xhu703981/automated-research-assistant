# Automated research assistant: a goal-driven research agent

Internal engineering report on the final version.

## Summary

The system is goal-driven. The research goal is a separate runtime object with its own status, and an external verifier, not the agent that does the searching, decides when the goal is complete. The agent keeps working until the verifier says the question is answered or a budget stops it.

The system takes a research topic and writes a cited report. It plans 3 to 5 sub-questions, searches the web, reads and filters pages, and extracts facts. An external verifier checks at the end of every round whether the question has been answered. If it has not, the system rewrites the open sub-questions and searches again. The loop runs for at most 3 rounds.

We evaluated it on 15 factual FRAMES questions and 6 open topics. It answered 10 of 15 FRAMES questions correctly. Citation faithfulness was 0.93 on FRAMES and 0.97 on the open topics. A FRAMES question took 54 seconds on average and cost about $0.01.

## How the system works

```mermaid
flowchart TD
    T[Research topic] --> P[Planner: 3 to 5 sub-questions]
    P --> S[Search: Parallel, then Tavily, then DuckDuckGo]
    S --> F[Cosine prefilter: keep top 6 results per sub-question]
    F --> E[Fetch page text: Parallel Extract first]
    E --> J[Jev judge: relevance and source quality, one call]
    J --> X[Generator extracts key facts as structured notes]
    X --> Y[Synthesizer writes cited draft from numbered notes]
    Y --> C[Citation validator checks every citation]
    C --> V{External verifier: is the question answered?}
    V -->|yes| D[Final report with Sources list]
    V -->|no, gaps| W[Rewriter writes new queries for the gaps]
    W --> S
    V -.->|3 rounds, same gaps twice, fetch budget| D
```

### Planning

The generator turns the topic into 3 to 5 self-contained sub-questions. Multi-hop questions get one sub-question per hop.

### Search

Search uses a fallback chain: Parallel, then Tavily, then DuckDuckGo. A provider that returns a quota or authentication error (HTTP 401, 402, 403, 429, 432) is switched off for the rest of the process. An error or empty result sends that query to the next provider. Each search returns about 20 results with title and snippet.

### Fetch and extract

Page text comes from Parallel Extract first. If Parallel has not answered within 6 seconds, Tavily Extract is started alongside it. After that the system tries a local HTTP chain (httpx, trafilatura, readability, BeautifulSoup, pypdf) and the r.jina.ai reader. The search snippet is the last resort and is flagged. Page text and embeddings are cached by normalized URL, so a later round does not fetch the same page again. In the final evaluation 213 of 245 fetched pages yielded real page text and 32 fell back to the snippet.

### Filter

The filter is staged, so expensive steps see fewer pages:

1. Cosine prefilter. The local embedding model embeds the sub-question and the 20 snippets. We keep the top 6 results.
2. Page passages. We fetch only those 6 pages, split them into chunks of about 1,000 characters, embed the chunks and keep the top 3 passages per page.
3. Jev judge. Jev scores the kept passages for relevance from 0 to 2. A page is kept if its best passage scores at least 1.0.

The cosine prefilter exists because the pages are found live and there is no index. It limits fetching and judging to the 6 most similar of about 20 results per search.

### Relevance and source quality

The Jev relevance call also asks for a source quality score from 0 to 2 for each passage. Level 2 is a primary or authoritative source such as Wikipedia, official sites, papers or reputable news. Level 1 is an ordinary article or blog with substance. Level 0 is a video page, SEO page, spam or a forum post with no substance. A page with quality of 0.5 or lower is dropped even if it is relevant. The second question adds no extra call.

### Extract facts

For each kept page the generator returns a Pydantic object with three fields: `is_relevant`, `reason` and `key_facts`. If the output is malformed, we retry once and then drop the page. Each page is logged in the trace with the reason it was kept or dropped.

### Synthesize and validate citations

The notes go to the synthesizer in discovery order. Sorting them by Jev relevance score is available as an option but is off. The synthesizer sees only numbered note lines of the form `[n] fact`, never URLs. After it writes the draft, a regex validator does three things:

1. It removes citation numbers that do not match a fetched page.
2. It removes URLs in the body that are not fetched pages.
3. It rebuilds the `## Sources` list from the citations that remain.

Citations are then renumbered [1..N] by first appearance, and the Sources list contains only cited sources.

### Verify, rewrite, stop

At the end of every round an external verifier asks Jev "has the question been answered?". It also asks for coverage of each sub-question. A deterministic evidence gate requires at least 2 notes from distinct pages for every sub-question. The verdict is "achieved" only if P(answered) is at least 0.7 and the gate passes. The generator cannot mark its own work as done.

If the verdict is not "achieved", the verifier names the sub-questions that failed and why. The rewriter turns those gaps into new queries, using the notes collected so far and avoiding queries already tried. Sub-questions that are already covered are not searched again.

The loop always stops. There are three hard stops:

* 3 rounds, status `BackOffPaused`.
* The same gaps twice in a row, status `NoProgressPaused`.
* 100 page extractions per topic, status `BudgetLimited`.

A report is always produced, together with its status.

## Models and components

| role | model or service | used for |
|---|---|---|
| generator | `deepseek/deepseek-v3.2` via OpenRouter | planning, rewriting, fact extraction |
| synthesizer | `google/gemini-2.5-flash-lite` via OpenRouter | writing the report |
| judge | Jev (`~typesafe/jev-latest`) via OpenRouter | relevance, source quality, verifier, grading |
| embedding | local `BAAI/bge-small-en-v1.5` (fastembed, CPU) | cosine prefilter |
| search | Parallel, then Tavily, then DuckDuckGo | finding pages |
| page text | Parallel Extract, then Tavily Extract, then HTTP chain | reading pages |

The system is written in Python 3.13 with no agent framework.

## Data

We used two sets, both in `eval/data`.

* FRAMES, 15 questions (`frames15.jsonl`). They are sampled with seed 42 from Google's FRAMES benchmark, which has 824 questions. Each question needs several web pages to answer and has a short gold answer. FRAMES gives us an objective correctness check. We exclude FRAMES dataset hosts from search results to avoid leakage.
* Open topics, 6 topics (`open_topics.jsonl`). We wrote them for this project. They cover hallucination in RAG, sodium ion versus lithium ion batteries, GLP-1 drugs, the SVB collapse, microplastics and the EU AI Act. Each has a rubric of 5 aspects that a good report should cover. Open topics have no gold answer, so we score them with RAGAS style metrics judged by Jev.

## How we tested

### Evaluation procedure

We ran the final configuration once on all 21 items with Parallel as the search provider and the page cache on. The run outputs are in `runs/eval_final/cosine_judge/`. Then `eval/grade.py` graded the saved reports with Jev and wrote `runs/eval_final/grades.jsonl`. The grader sees the gold answer and the rubric, which the agent never sees. Jev is also the verifier and relevance judge, so there is some shared judge bias.

### Metrics

| metric | definition |
|---|---|
| accuracy | Share of FRAMES questions whose final answer matches the gold answer, judged by Jev. |
| faithfulness | The report is split into cited sentences. For each sentence, Jev checks whether the text of the cited page supports it. The score is supported sentences divided by cited sentences. |
| answer relevancy | Jev score from 0 to 2 for whether the report addresses the question, scaled to 0 to 1. |
| context precision | Share of the notes given to the synthesizer that Jev judges relevant to the question. |
| context recall | Open topics: share of rubric aspects present in the notes. FRAMES: probability that the notes contain what is needed to derive the gold answer. |
| rubric coverage | Open topics only. Share of the 5 rubric aspects that the report covers with specifics. |

### Offline tests

`tests/test_offline.py` has 13 test cases. They use `MockSearchProvider`, `MockExtractor` and `MockLLM`, so they need no network and no keys. They cover filtering, URL deduplication, the three hard stops, citation validation, renumbering, the search fallback chain, the low quality drop and the saved source numbering.

## Results

All numbers come from `runs/eval_final/`. Latency is end to end wall time per question.

| metric | FRAMES, n = 15 | open topics, n = 6 |
|---|---|---|
| accuracy vs gold | 10/15 | n/a |
| faithfulness | 0.93 | 0.97 |
| rubric coverage | n/a | 0.73 |
| answer relevancy | 0.94 | 0.98 |
| context precision | 0.59 | 0.94 |
| context recall | 0.79 | 0.93 |
| latency mean / p50 / p95, seconds | 54 / 49 / 95 | 41 / 42 / 51 |
| tokens per question | 96,200 | 89,100 |
| cost per question | $0.0098 | $0.0109 |

The system finished 18 of 21 runs as `complete`. The other 3 stopped as `NoProgressPaused`, and a report was still produced. All 6 open topics finished in 1 round. On FRAMES, 5 questions took 1 round, 7 took 2 and 3 took 3, for an average of 1.9 rounds. Accuracy after round 1 was 3/15, and the later rounds brought it to 10/15.

Token use per question by model:

| model | FRAMES tokens | FRAMES cost | open topics tokens | open topics cost |
|---|---|---|---|---|
| generator, DeepSeek v3.2 | 22,800 | $0.0064 | 26,800 | $0.0079 |
| Jev | 70,300 | $0.0028 | 57,300 | $0.0023 |
| synthesizer, Gemini 2.5 Flash Lite | 3,200 | $0.0006 | 5,000 | $0.0008 |

Jev handles most of the tokens because it reads passages for relevance and quality. It is a small share of the cost.

`examples/sample_report.md` is a full report on solid state batteries for electric vehicles. It finished as `complete` after 1 round, in 37 seconds, at $0.011, with 18 sources.

## How to run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install requests httpx trafilatura readability-lxml beautifulsoup4 lxml_html_clean pypdf pydantic fastembed numpy ddgs pytest
python -m pytest -q

export OPENROUTER_API_KEY=...
export PARALLEL_API_KEY=...
python run.py "your research topic" --kind open --filter cosine+judge --out report.md

python eval/run_eval.py --configs "cosine+judge" --out runs/eval_final --workers 3
python eval/grade.py --runs runs/eval_final
```

The eval is resumable. Results and traces are saved per item as `.json` and `.jsonl`.

## Limitations and next steps

* The sample is small, 15 FRAMES questions and 6 open topics. We ran each item once, so we have no variance estimate. Differences of one or two questions are noise.
* Jev grades the reports and also acts as the verifier and relevance judge. A human check of about 20 claims would show whether Jev is too lenient or too strict.
* Faithfulness depends on the page text we hold. 32 of 245 fetched pages in the evaluation fell back to the search snippet.
* Context precision on FRAMES is 0.59. Many notes given to the synthesizer are not relevant to the question. A stricter relevance threshold is worth testing.
* Rubric coverage on the open topics is 0.73. The reports miss some rubric aspects, so coverage is the weakest score.
* 3 of 15 FRAMES runs stopped on the no progress rule. The rewriter could receive the evidence found so far, not only the gaps.
The stop caps are set low on purpose to keep cost and latency down. `Config.max_rounds` is 3, and `Config.max_fetches` is 100 page extractions per topic. Two other caps limit how much each search keeps. `Config.cosine_top_k` is 6, so only the 6 most similar results per search are fetched. `Config.passages_per_page` is 3. For harder multi-hop questions you can raise them. There is no environment variable for these caps and no command line flag. Change the default in `ara/config.py`, or pass the values when you build the config, for example `Config(max_rounds=5, max_fetches=200)`. Raising the caps lets the loop search longer, and it raises cost and latency.

* Next steps are a larger FRAMES sample, repeated runs to measure variance, and a human spot check of citations.
