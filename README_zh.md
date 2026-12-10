# 自动研究助手（Automated Research Assistant）——面试要点

> 完整说明见 `README.md`。所有数字都来自真实运行（`results/summary.md`、`results/latency.md`），样本小（FRAMES 15 题 + 6 个开放话题），结论请按“趋势”理解。

## 1. 做了什么
输入一个研究主题 → 拆成 3-5 个可搜索子问题 → 并发搜索 → 读网页、判断相关性、抽取要点 → 汇总成带引用的结构化报告。
**关键设计：Grok Build 的 goal-driven 模式**：`GoalTracker`（`ara/goal.py`）是一个独立的、纯状态机的 runtime 对象，生成器**不能**自己宣布完成；每一轮结束由**外部 verifier**（Jev 判官模型 + 确定性的证据闸门）问“这个问题回答了吗？”，只有 `record_verdict(ACHIEVED)` 才能把目标置为 Complete。

## 2. 循环（agentic）
Plan → 每轮：Search →（分阶段过滤）→ Evaluate & Extract（Pydantic）→ Synthesize → **Verify** → 没完成就根据 verifier 指出的 gap **改写子问题**（带上已有笔记里的实体、避开已查过的 query）→ 下一轮。
硬停止（全部有测试）：最多 **3 轮**（BackOffPaused）；同样的 gap 连续出现 2 次（NoProgressPaused，对应 Grok Build 的 stall 检测）；页面抓取预算 `max_fetches=100`（BudgetLimited）。每个子问题需 ≥2 个不同页面的有效笔记才算证据够。

## 3. 为什么要“goal + 外部 verifier”
生成模型倾向于用不完整的证据写出很流畅的答案；让它自己说“做完了”不可靠。和 defi-vuln-rag 里的 `confirm.py`（模型无法争辩的 Foundry 测试）同一思路：这里的“测试”是**另一个模型（Jev）**，只看问题、子问题、草稿和笔记，加上一个代码级的证据闸门；verifier 出错时**失败即关闭**（不会误判完成）。

## 4. 余弦粗筛 vs 全量 judge（有数据）+ embedding 的工程队列
页面是现抓的，没有预建索引，所以 embedding 只能在搜索之后：
- A：搜索返回 ~20 条（标题+snippet）→ 本地 embed 子问题和 snippet → 余弦取 top-6
- B：只抓这 6 个页面 → 切 ~1000 字块 → embed → 每页取 top-3 段
- C：Jev 批量（16 段/次、并发）判相关性 → 相关页交给生成模型做 Pydantic 抽取
- `judge_only`：抓全部 ~20 个页面，不做 embedding，Jev 判所有段落
- 页面文本/向量按**规范化 URL** 缓存，改写后的子问题复用，不重复抓取。

测得（每个 goal 平均，21 个题）：
| | cosine+judge | judge_only |
|---|---|---|
| 抓取页面数 | 33.6 | 89.1（多 2.7×） |
| Jev 判断段落数 / 调用数 | 99 / 10.3 | 992 / 64 |
| Jev 费用 | $0.0019 | $0.0160 |
| 触发 max_fetches 预算 | 0/21 | 5/21 |
| FRAMES 正确率 | 9/15 | 7/15 |
| 开放题 rubric 覆盖 | 0.87 | 0.90 |
| 延迟（FRAMES / 开放） | 203s / 82s | 121s / 158s |

以上是第一次运行（优化前）。延迟优化后两组交替重跑（同一机器负载，才是公平对比）：
| | cosine+judge | judge_only |
|---|---|---|
| 抓取页面数 | 32.0 | 78.4 |
| Jev 判断段落数 / 调用数 | 95 / 11.6 | 906 / 66.9 |
| 触发 max_fetches 预算 | 0/21 | 2/21 |
| FRAMES 正确率 | 8/15 | 8/15 |
| 开放题 rubric 覆盖 | 0.87 | 0.93 |
| 平均延迟（FRAMES / 开放） | 99s / 71s | 96s / 73s |
| 每题费用（FRAMES / 开放） | $0.0086 / $0.0097 | $0.0228 / $0.0288 |

结论（更新后）：**默认用 cosine+judge**。同样负载下正确率和延迟基本相同，但它少抓 ~2.5× 页面、生成 token 少 ~5×、Jev 费用低 ~8×，从未触发抓取预算。省的主要是**抓取和 token，而不是 judge 的钱**（Jev 很便宜很快）。候选很少、页面已缓存，或宽泛开放题更看重召回（judge_only 覆盖率高几个点、成本约 3×）时用 judge_only。之前“延迟谁快”的差异（203s vs 121s）主要来自两组运行的时间/负载不同，而不是配置本身。
Embedding 只选一个：**本地 bge-small-en-v1.5**（CPU）。基准：A 阶段单次 49ms vs OpenRouter text-embedding-3-small 648ms；批量吞吐本地 16.9 块/s、API 91.7 块/s（本地慢约 5×）；Jev 标注的 precision@6：0.786 vs 0.667；本地免费。取舍：批量分块 embed 本地更慢，样本很小（7 个查询）。

## 5. 评估怎么设计（没有单一 gold standard）
(a) **FRAMES 子集 15 题**（多跳、有标准答案）测正确性；排除 FRAMES 相关站点防泄漏。(b) **6 个开放话题**，无标准答案，用 **RAGAS 风格指标（用 Jev 实现）**：claim 级引用忠实度（每句话对照它引用的页面）、answer relevancy、context precision/recall、rubric 覆盖。对比一次性基线（一次搜索，无规划/判官/循环；基线代码后来已删除，结果保留并标注为之前的运行）。

## 6. 结果（真实运行）
FRAMES 正确率：**基线† 0/15，loop+cosine+judge 9/15（0.60），loop+judge_only 7/15（0.47）**。第 1 轮后的正确率只有 0.40 / 0.27，重写轮带来 +0.20：多轮的 12 个 cosine 运行里重写后变好 4 个、变差 1 个；judge_only 10 个里好 3、差 0。（基线被要求“只能根据证据回答”，所以 0 分主要说明一次搜索拿不到多跳证据。）
开放题：rubric 覆盖 基线 0.53 → 0.87 / 0.90；忠实度 0.94-0.97；开放题 verifier 全部第 1 轮通过，所以重写路径主要被 FRAMES 验证。
成本/时延（优化前）：cosine+judge 每题 FRAMES 约 $0.0096、76k tokens、203s；judge_only $0.0238、397k tokens、121s；基线 $0.0014、32s。
优化后见第 7 节：FRAMES 正确率 cosine 8/15、judge_only 8/15（总计 30 次中对 16 次，和优化前一样）。

† 基线数字来自之前的运行；基线代码（`ara/baseline.py`）已删除、不再重跑，原始输出保留在 `runs/eval/baseline/`。

## 7. 延迟优化（profile → 改 → 交替重跑）
**瓶颈（从 trace 量出来的）**：优化前 FRAMES cosine+judge 平均 203s（p50 161s）。每轮“研究阶段”（搜索→过滤→抓取→判断→抽取）p50 43s、**p90 177s**，长尾来自网页抽取：Parallel Extract 读超时（20s×2 次重试）后再走 HTTP 兜底链，且同一批 10 个 URL 串行、整批完成后才开始判断。第二是汇总：DeepSeek 约 50 tok/s，每轮写报告 12-29s。Jev 判断/verifier 每次 ≤0.2s，从不在关键路径上。

**改了什么**（`95e3652`）：
1. `ChainedExtractor`：5 个 URL 一批、批间并发；Tavily Extract → 6s 内没结果才对冲发起 Parallel（谁先返回用谁）→ 本地 HTTP 链（6s 超时）→ snippet。API 超时 15s、只试一次。
2. 流水线：每批抽完立刻切块/embed、把 Jev 判断交给后台线程池，判断和抓取重叠。
3. 磁盘页面缓存（按规范化 URL），后续轮次/改写/其他问题直接复用，不占 `max_fetches`（重跑中命中 264 次）。
4. 汇总模型换成 `google/gemini-2.5-flash-lite`（$0.10/$0.40 每百万 token）；规划/改写/Pydantic 抽取仍用 DeepSeek。3 轮上限、停止规则、Pydantic、引用校验都没动。
5. 评测器交替运行两组配置（3 个 worker），保证同负载。

**前后对比（FRAMES 15 题，秒）**：
| 配置 | 总 p50 | 总 p90 | 平均 | 研究阶段/轮 p50 | 研究阶段/轮 p90 | 汇总+验证/轮 p50 |
|---|---|---|---|---|---|---|
| cosine+judge 前 | 161 | 347 | 203 | 43 | 177 | 12 |
| cosine+judge 后 | **69** | **234** | **99** | **27** | **38** | **3** |
| judge_only 前 | 109 | 179 | 121 | 59 | 95 | 11 |
| judge_only 后 | **76** | 222 | **96** | **31** | **37** | **5** |

全部 21 题平均：cosine 168→91s，judge_only 132→89s。抽取长尾基本消失；剩下的 p90 主要来自跑满 3 轮的题和个别开放题慢的抓取，而不是某一个阶段。注意：优化前两组不是同时跑的，前后对比里有一部分可能来自负载差异。

**质量影响**：FRAMES 正确率 cosine 9→8/15、judge_only 7→8/15，合计不变（16/30）。第 1 轮正确率下降（0.40→0.20），但重写救回更多（cosine 变好 6 次、变差 1 次）；忠实度上升（FRAMES 0.81→0.87、0.74→0.88；开放 0.95→0.98、0.96→0.99）。cosine 丢的题：frames_654 是改写跑偏（把清真寺定位到 Ohrid 而不是 Sarajevo），frames_250/604 是新汇总模型的日期/算术错误，frames_142 选错法规。n=15，差异都不显著；下一步可以只在事实题上保留 DeepSeek 做汇总再比较。

**花费**：第一阶段 OpenRouter ≈ $1.17（63 次评测 $0.789、评分 $0.289、embedding 基准 $0.026、开发 $0.040、示例 $0.024）；延迟优化 ≈ $0.84（42 次重跑 $0.701、评分 $0.117、探测 ≈$0.02）。**合计 ≈ $2.0**。Tavily/Parallel 不在其中（Tavily 免费额度；Parallel 第一次 ~2700 个 URL，重跑只做对冲所以少得多）。

## 8. 工程质量点
- 搜索与正文提取解耦：`SearchProvider`（Tavily 主用 / DuckDuckGo 免 key / Parallel / Mock）+ `ContentExtractor`；所有请求带超时、重试退避、单页截断、URL 规范化去重。
- 抓取兜底链：托管抽取 → httpx+trafilatura → readability → bs4 → PDF(pypdf) → r.jina.ai → 搜索 snippet；第一次实测 96% 页面拿到正文、4% 用 snippet 兜底（优化后 93-94% / 6-7%），失败原因全部计数。
- Pydantic `{is_relevant, reason, key_facts}`，被丢弃页面和原因写入 JSONL。
- 引用防幻觉：合成阶段只看到带编号笔记；事后正则校验，非法 `[n]`、不在抓取集中的 URL 被删除，参考文献由代码生成（评测中模型没有产生过非法引用，校验是安全网，单测覆盖）。
- 离线 pytest（Mock Search/LLM）7 个用例：无关页面被过滤、重复 URL 被跳过、预算到达干净停机、轮数上限停机、非法引用被拦截。运行：`python -m pytest -q`。

## 9. 局限（面试可主动说）
样本小、单次运行无方差；评分用 Jev，与 verifier 同一家族，有共享判官偏差（需要人工抽检）；基线很弱；verifier 对宽泛开放题偏保守（示例报告在 2 轮后被 stall 规则停止）；阈值未调优；judge_only 受预算混杂（优化后 2/21 触发预算）；更快的汇总模型偶尔算错日期，值得更大样本的 A/B。

## 10. 还有提升空间吗
有，但都属于“下一步”，不影响交付：事实题汇总换回 DeepSeek 或加一次数字/日期自检；改写时把 verifier 的证据（不只是 gap）给改写器，防止跑偏；用 reranker 代替 stage A 余弦；加来源质量先验；多次运行估计方差，并人工抽检 ~20 条 claim 消除共享判官偏差。
