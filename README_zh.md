# 自动研究助手（Automated Research Assistant）——面试要点

> 完整说明见 `README.md`。所有数字都来自真实运行（`results/summary.md`），样本小（FRAMES 15 题 + 6 个开放话题），结论请按“趋势”理解。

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

结论：**默认用 cosine+judge**。省的主要是**抓取和 token，而不是 judge 的钱**（Jev 很便宜很快）；质量在噪声范围内持平（judge_only 在开放题上召回略高；FRAMES 上 judge_only 有 4 题因预算被截断，是混杂因素）。候选很少、抓取便宜或更看重召回时可用 judge_only。延迟结论不明确（两组运行时机器负载也不同）。
Embedding 只选一个：**本地 bge-small-en-v1.5**（CPU）。基准：A 阶段单次 49ms vs OpenRouter text-embedding-3-small 648ms；批量吞吐本地 16.9 块/s、API 91.7 块/s（本地慢约 5×）；Jev 标注的 precision@6：0.786 vs 0.667；本地免费。取舍：批量分块 embed 本地更慢，样本很小（7 个查询）。

## 5. 评估怎么设计（没有单一 gold standard）
(a) **FRAMES 子集 15 题**（多跳、有标准答案）测正确性；排除 FRAMES 相关站点防泄漏。(b) **6 个开放话题**，无标准答案，用 **RAGAS 风格指标（用 Jev 实现）**：claim 级引用忠实度（每句话对照它引用的页面）、answer relevancy、context precision/recall、rubric 覆盖。对比一次性基线（一次搜索，无规划/判官/循环）。

## 6. 结果（真实运行）
FRAMES 正确率：**基线† 0/15，loop+cosine+judge 9/15（0.60），loop+judge_only 7/15（0.47）**。第 1 轮后的正确率只有 0.40 / 0.27，重写轮带来 +0.20：多轮的 12 个 cosine 运行里重写后变好 4 个、变差 1 个；judge_only 10 个里好 3、差 0。（基线被要求“只能根据证据回答”，所以 0 分主要说明一次搜索拿不到多跳证据。）
开放题：rubric 覆盖 基线 0.53 → 0.87 / 0.90；忠实度 0.94-0.97；开放题 verifier 全部第 1 轮通过，所以重写路径主要被 FRAMES 验证。
成本/时延：cosine+judge 每题 FRAMES 约 $0.0096、76k tokens、203s；judge_only $0.0238、397k tokens、121s；基线 $0.0014、32s。耗时大头是抓网页，其次是生成模型汇总；judge/verifier 可以忽略。
**总花费：OpenRouter 约 $1.17**（另有 ~250 次 Tavily 搜索、~2700 个 Parallel Extract URL，约 $2.7 按公开价；评测时用 Tavily 搜索 + Parallel Extract 抽取）。

† 基线数字来自之前的运行；基线代码（`ara/baseline.py`）已删除、不再重跑，原始输出保留在 `runs/eval/baseline/`。

## 7. 工程质量点
- 搜索与正文提取解耦：`SearchProvider`（Tavily 主用 / DuckDuckGo 免 key / Parallel / Mock）+ `ContentExtractor`；所有请求带超时、重试退避、单页截断、URL 规范化去重。
- 抓取兜底链：托管抽取 → httpx+trafilatura → readability → bs4 → PDF(pypdf) → r.jina.ai → 搜索 snippet；实测 96% 页面拿到正文，4% 用 snippet 兜底，失败原因全部计数。
- Pydantic `{is_relevant, reason, key_facts}`，被丢弃页面和原因写入 JSONL。
- 引用防幻觉：合成阶段只看到带编号笔记；事后正则校验，非法 `[n]`、不在抓取集中的 URL 被删除，参考文献由代码生成（评测中模型没有产生过非法引用，校验是安全网，单测覆盖）。
- 离线 pytest（Mock Search/LLM）7 个用例：无关页面被过滤、重复 URL 被跳过、预算到达干净停机、轮数上限停机、非法引用被拦截。运行：`python -m pytest -q`。

## 8. 局限（面试可主动说）
样本小、单次运行无方差；评分用 Jev，与 verifier 同一家族，有共享判官偏差（需要人工抽检）；基线很弱；verifier 对宽泛开放题偏保守（示例报告在 2 轮后被 stall 规则停止）；阈值未调优；judge_only 受预算混杂。
