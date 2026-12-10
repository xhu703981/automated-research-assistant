# Search-provider recall bake-off (no LLM)

Same 89 planner sub-queries (planned + rewritten) from the previous Tavily after-run (`runs/eval_after/cosine_judge`), 15 FRAMES items, sent to Parallel search and keyless DuckDuckGo (ddgs). Tavily: recorded pages from the earlier Tavily runs (trace URLs + disk page cache), no new Tavily calls.

Answer recall = fraction of the 15 items where a gold-answer alias (see `ALIASES` in `eval/search_bakeoff.py`) appears in the text. Strict = without frames_604 ("2011") and frames_758 (surname match).

| provider | queries | error rate | queries with 0 results | avg results/query | latency/query mean (p50 / p90) s | snippet recall | page-text recall (disk cache) | page recall strict |
|---|---|---|---|---|---|---|---|---|
| Parallel | 89 | 0/89 | 0 | 20.0 | 1.29 (1.35 / 1.66) | 11/15 = 0.73 | 11/15 = 0.73 | 9/13 = 0.69 |
| DuckDuckGo (keyless) | 89 | 0/89 hard errors; 22 succeeded only after retry | 28/89 | 4.2 | 3.32 (2.10 / 6.31) | 3/15 = 0.20 | 8/15 = 0.53 | 6/13 = 0.46 |
| Tavily (recorded, earlier runs pooled) | - | - | - | - | - | not recorded | 12/15 = 0.80 | 10/13 = 0.77 |

Caveats:
* Disk-cache coverage of retrieved URLs is 34 % (Parallel), 35 % (DDG), 44 % (Tavily), so page-text recall is a lower bound; no new Extract calls were made.
* Tavily snippets were not stored in the traces, only URLs, so Tavily has no snippet-recall number. Its recorded URL set pools two earlier runs (the first run and the latency after-run): ~161 URLs/item vs ~94 for Parallel and ~22 for DDG.
* Three items are computed answers whose gold string need not appear anywhere: frames_104 (103 = 1984 − 1881), frames_692 (2,452 ft) and frames_754 (228 times). frames_104 and frames_754: the operands/answer do appear for Parallel and Tavily. frames_692: 2,452 appears for no provider. So the ceiling for string recall is about 12-14/15.
