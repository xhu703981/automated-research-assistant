
### Wall-clock phases, factual (FRAMES n=15): p50 / p90 seconds

| config | run | total p50 | total p90 | total mean | plan p50 | research phase / round p50 | research phase / round p90 | synth+verify tail / round p50 | tail p90 | rounds/run |
|---|---|---|---|---|---|---|---|---|---|---|
| cosine_judge | before | 161 | 347 | 203 | 3 | 43 | 177 | 12 | 29 | 2.13 |
| cosine_judge | after | 69 | 234 | 99 | 2 | 27 | 38 | 3 | 5 | 2.13 |
| judge_only | before | 109 | 179 | 121 | 2 | 59 | 95 | 11 | 13 | 1.33 |
| judge_only | after | 76 | 222 | 96 | 2 | 31 | 37 | 5 | 7 | 1.87 |

### Wall-clock phases, open (open n=6): p50 / p90 seconds

| config | run | total p50 | total p90 | total mean | plan p50 | research phase / round p50 | research phase / round p90 | synth+verify tail / round p50 | tail p90 | rounds/run |
|---|---|---|---|---|---|---|---|---|---|---|
| cosine_judge | before | 77 | 115 | 82 | 3 | 50 | 87 | 21 | 30 | 1.00 |
| cosine_judge | after | 39 | 146 | 71 | 3 | 32 | 139 | 4 | 5 | 1.00 |
| judge_only | before | 153 | 185 | 158 | 3 | 113 | 155 | 29 | 37 | 1.00 |
| judge_only | after | 39 | 151 | 73 | 3 | 29 | 142 | 7 | 9 | 1.00 |

### Wall-clock phases, all (all 21 items): p50 / p90 seconds

| config | run | total p50 | total p90 | total mean | plan p50 | research phase / round p50 | research phase / round p90 | synth+verify tail / round p50 | tail p90 | rounds/run |
|---|---|---|---|---|---|---|---|---|---|---|
| cosine_judge | before | 103 | 340 | 168 | 3 | 46 | 174 | 13 | 29 | 1.81 |
| cosine_judge | after | 55 | 246 | 91 | 3 | 28 | 39 | 4 | 6 | 1.81 |
| judge_only | before | 134 | 195 | 132 | 3 | 70 | 121 | 12 | 29 | 1.24 |
| judge_only | after | 64 | 256 | 89 | 2 | 31 | 37 | 5 | 8 | 1.62 |

### Per-stage busy seconds per run (summed over concurrent sub-questions; can exceed wall), all 21 items: p50 / p90

| stage | cosine+judge before | cosine+judge after | judge_only before | judge_only after |
|---|---|---|---|---|
| plan | 2.9 / 6.6 | 2.6 / 3.4 | 2.6 / 3.3 | 2.3 / 2.9 |
| search | 7.2 / 12.7 | 8.2 / 11.9 | 4.9 / 8.4 | 6.0 / 8.8 |
| embed_snippets | 6.4 / 15.6 | 4.9 / 6.7 | 0.0 / 0.0 | 0.0 / 0.0 |
| fetch | 75.5 / 391.3 | 72.2 / 126.5 | 181.9 / 276.6 | 92.6 / 268.6 |
| embed_chunks | 27.8 / 108.3 | 25.2 / 41.1 | 0.0 / 0.0 | 0.0 / 0.0 |
| judge_relevance | 0.8 / 1.7 | 0.7 / 1.2 | 1.7 / 3.0 | 0.8 / 1.3 |
| extract | 23.3 / 45.9 | 19.0 / 38.5 | 15.5 / 44.6 | 20.2 / 28.5 |
| synthesize | 26.2 / 51.2 | 4.5 / 9.9 | 22.0 / 29.1 | 7.4 / 15.0 |
| verify | 0.2 / 0.4 | 0.2 / 0.3 | 0.2 / 0.2 | 0.1 / 0.3 |
| rewrite | 2.1 / 7.8 | 1.8 / 5.0 | 0.0 / 3.3 | 0.0 / 4.5 |
