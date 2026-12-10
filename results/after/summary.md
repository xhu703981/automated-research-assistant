## Factual (FRAMES, n=15): correctness vs gold

| config | accuracy | acc. after round 1 | avg rounds | rewrite rate | rewrites helped / hurt | faithfulness | ctx precision | ctx recall | avg latency s (p50) | avg s / round | avg tokens | avg $ / q |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| loop + cosine+judge | 0.53 | 0.20 | 2.13 | 0.80 | 6 / 1 (of 12) | 0.87 | 0.61 | 0.66 | 99 (69) | 44 | 71054 | 0.0086 |
| loop + judge_only | 0.53 | 0.20 | 1.87 | 0.67 | 5 / 0 (of 10) | 0.88 | 0.62 | 0.70 | 96 (76) | 49 | 366490 | 0.0228 |

## Open-ended topics (n=6): RAGAS-style metrics, Jev-judged

| config | rubric coverage | faithfulness (claim vs cited page) | answer relevancy | ctx precision | ctx recall | avg rounds | avg latency s | avg tokens | avg $ / topic |
|---|---|---|---|---|---|---|---|---|---|
| loop + cosine+judge | 0.87 | 0.98 | 0.98 | 0.94 | 0.97 | 1.00 | 71 | 67652 | 0.0097 |
| loop + judge_only | 0.93 | 0.99 | 0.96 | 0.97 | 1.00 | 1.00 | 73 | 457378 | 0.0288 |

## Filtering: cosine+judge vs judge_only (per goal run, all 21 items)

| metric | loop + cosine+judge | loop + judge_only |
|---|---|---|
| searches | 5.7 | 5.0 |
| pages_fetched | 32.0 | 78.4 |
| fetch_success_rate | 0.94 | 0.93 |
| snippet_fallback_rate | 0.06 | 0.07 |
| chunks_embedded | 301 | 0 |
| passages_judged | 95 | 906 |
| judge_calls | 11.6 | 66.9 |
| pages_kept | 20.8 | 29.2 |
| page_cache_hits | 0.7 | 3.2 |
| dup_urls_skipped | 3.0 | 1.6 |
| fetch_s | 125.0 | 110.0 |
| embed_s | 61.3 | 0.0 |
| judge_s | 0.8 | 0.9 |
| extract_s | 41.0 | 20.2 |
| jev_cost_usd | 0.00179 | 0.01436 |
| gen_cost_usd | 0.0071 | 0.0101 |

## Stage busy time per run (seconds, summed across concurrent sub-questions)

| config | embed_chunks | embed_snippets | extract | fetch | judge_relevance | plan | rewrite | search | synthesize | verify | total wall |
|---|---|---|---|---|---|---|---|---|---|---|---|
| loop + cosine+judge | 56.1 | 5.2 | 41.0 | 125.0 | 0.8 | 2.6 | 2.2 | 8.5 | 6.3 | 0.2 | 91.1 |
| loop + judge_only | 0.0 | 0.0 | 20.2 | 110.0 | 0.9 | 2.3 | 1.7 | 5.6 | 8.4 | 0.2 | 89.3 |

Fetch methods: cosine_judge: {'tavily_extract': 547, 'parallel_extract': 99, 'excerpt': 40, 'jina': 13, 'direct_html:bs4': 4, 'direct_html:trafilatura': 3}; judge_only: {'tavily_extract': 1500, 'parallel_extract': 222, 'excerpt': 114, 'jina': 28, 'direct_html:trafilatura': 7, 'direct_html:bs4': 4}

Fetch failure reasons (a page can log several before a fallback succeeds): cosine_judge: {'tavily_extract_empty': 60, 'parallel_extract_empty': 23, 'jina_too_short': 20, 'http_403': 14, 'too_short': 12, 'jina_timeout': 11, 'http_400': 7, 'empty_extract': 6, 'deadline': 6, 'http_404': 3}; judge_only: {'tavily_extract_empty': 146, 'jina_too_short': 51, 'parallel_extract_empty': 49, 'http_403': 41, 'deadline': 28, 'jina_timeout': 21, 'http_400': 12, 'net_ConnectError': 11, 'too_short': 10, 'empty_extract': 9}

Status distribution: loop + cosine+judge [factual]: {'complete': 10, 'back_off_paused': 1, 'no_progress_paused': 4}; loop + judge_only [factual]: {'complete': 11, 'no_progress_paused': 2, 'budget_limited': 2}; loop + cosine+judge [open]: {'complete': 6}; loop + judge_only [open]: {'complete': 6}

† baseline (one-shot): archived results of the earlier run; its code has been removed and it is not re-run.

Total model spend of these runs: $0.7012
