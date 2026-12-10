## Factual (FRAMES, n=15): correctness vs gold

| config | accuracy | acc. after round 1 | avg rounds | rewrite rate | rewrites helped / hurt | faithfulness | ctx precision | ctx recall | avg latency s (p50) | avg s / round | avg tokens | avg $ / q |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline (one-shot) † | 0.00 | 0.00 | 1.00 | 0.00 | - | 0.76 | 0.24 | 0.23 | 32 (30) | - | 4958 | 0.0014 |
| loop + cosine+judge | 0.60 | 0.40 | 2.13 | 0.80 | 4 / 1 (of 12) | 0.81 | 0.54 | 0.82 | 203 (161) | 91 | 75746 | 0.0096 |
| loop + judge_only | 0.47 | 0.27 | 1.67 | 0.67 | 3 / 0 (of 10) | 0.74 | 0.56 | 0.68 | 121 (109) | 70 | 397225 | 0.0238 |

## Open-ended topics (n=6): RAGAS-style metrics, Jev-judged

| config | rubric coverage | faithfulness (claim vs cited page) | answer relevancy | ctx precision | ctx recall | avg rounds | avg latency s | avg tokens | avg $ / topic |
|---|---|---|---|---|---|---|---|---|---|
| baseline (one-shot) † | 0.53 | 0.94 | 0.93 | 0.80 | 0.70 | 1.00 | 79 | 4396 | 0.0015 |
| loop + cosine+judge | 0.87 | 0.95 | 0.98 | 0.94 | 0.93 | 1.00 | 82 | 66296 | 0.0105 |
| loop + judge_only | 0.90 | 0.96 | 0.98 | 0.98 | 0.97 | 1.00 | 158 | 514542 | 0.0328 |

## Filtering: cosine+judge vs judge_only (per goal run, all 21 items)

| metric | loop + cosine+judge | loop + judge_only |
|---|---|---|
| searches | 5.7 | 5.1 |
| pages_fetched | 33.6 | 89.1 |
| fetch_success_rate | 0.96 | 0.96 |
| snippet_fallback_rate | 0.04 | 0.04 |
| chunks_embedded | 348 | 0 |
| passages_judged | 99 | 992 |
| judge_calls | 10.3 | 64.0 |
| pages_kept | 19.9 | 27.0 |
| page_cache_hits | 0.7 | 0.4 |
| dup_urls_skipped | 3.6 | 3.7 |
| fetch_s | 161.0 | 192.0 |
| embed_s | 57.2 | 0.0 |
| judge_s | 0.9 | 2.4 |
| extract_s | 36.6 | 22.4 |
| jev_cost_usd | 0.00187 | 0.01599 |
| gen_cost_usd | 0.0080 | 0.0104 |

## Stage busy time per run (seconds, summed across concurrent sub-questions)

| config | embed_chunks | embed_snippets | extract | fetch | judge_relevance | plan | rewrite | search | synthesize | verify | total wall |
|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline (one-shot) † | 0.0 | 0.0 | 0.0 | 13.6 | 0.0 | 0.0 | 0.0 | 2.3 | 29.7 | 0.0 | 45.6 |
| loop + cosine+judge | 49.2 | 8.0 | 36.6 | 161.0 | 0.9 | 3.6 | 3.0 | 8.1 | 46.5 | 0.2 | 168.2 |
| loop + judge_only | 0.0 | 0.0 | 22.4 | 192.0 | 2.4 | 3.1 | 1.5 | 12.9 | 22.5 | 0.2 | 131.6 |

Fetch methods: cosine_judge: {'parallel_extract': 633, 'direct_html:trafilatura': 31, 'excerpt': 28, 'jina': 11, 'direct_pdf': 2, 'direct_html:bs4': 1}; judge_only: {'parallel_extract': 1442, 'direct_html:trafilatura': 228, 'jina': 106, 'excerpt': 77, 'direct_pdf': 11, 'direct_html:bs4': 5, 'direct_html:readability': 2}

Fetch failure reasons (a page can log several before a fallback succeeds): cosine_judge: {'parallel_extract_empty': 77, 'parallel_extract_error_readtimeout': 30, 'jina_too_short': 16, 'http_403': 15, 'jina_timeout': 8, 'http_404': 5, 'net_ConnectError': 5, 'jina_http_422': 5, 'too_short': 4, 'empty_extract': 3}; judge_only: {'parallel_extract_error_readtimeout': 389, 'parallel_extract_empty': 194, 'http_403': 91, 'jina_too_short': 79, 'jina_timeout': 35, 'http_400': 27, 'empty_extract': 25, 'too_short': 23, 'net_ConnectError': 18, 'jina_http_422': 18}

Status distribution: baseline (one-shot) † [factual]: {'one_shot': 15}; loop + cosine+judge [factual]: {'complete': 8, 'no_progress_paused': 5, 'back_off_paused': 2}; loop + judge_only [factual]: {'complete': 7, 'budget_limited': 4, 'no_progress_paused': 4}; baseline (one-shot) † [open]: {'one_shot': 6}; loop + cosine+judge [open]: {'complete': 6}; loop + judge_only [open]: {'complete': 5, 'budget_limited': 1}

† baseline (one-shot): archived results of the earlier run; its code has been removed and it is not re-run.

Total model spend of these runs: $0.7893
