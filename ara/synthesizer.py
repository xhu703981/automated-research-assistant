"""Synthesize: compile numbered notes into a structured report. Sees ONLY the notes."""
from __future__ import annotations
import re
from collections import OrderedDict

from .citations import validate_and_repair

PROMPT = """Write a structured research report using ONLY the numbered evidence notes below.

Topic / question: {topic}

Evidence notes (the number is the source page; several notes can share a source):
{notes}

Format (markdown):
# <short title>
**Answer:** <one or two sentences that directly answer the question; for a factual question give the specific final answer>
## Summary
<one paragraph>
## Key findings
<3-8 bullets, grouped by theme>
## Gaps and caveats
<what the evidence does not settle>

For a multi-part or multi-hop question, first resolve each part explicitly in the Summary (read
the question carefully: whose mother, which ordinal, which year), then compose the final answer.

Rules: every factual sentence or bullet ends with citations like [2] or [1, 4] using ONLY the
numbers above. Never invent a source number or URL. Do not add a references section. If the
notes do not determine the answer, say so in **Answer:** instead of guessing."""


def number_sources(notes):
    """Stable source numbering by first appearance: {url: n}, plus {n: (url, title)}."""
    idx = OrderedDict()
    titles = {}
    for n in notes:
        if n.url not in idx:
            idx[n.url] = len(idx) + 1
            titles[n.url] = n.title
    return idx, {i: (u, titles[u]) for u, i in idx.items()}


def synthesize(llm, topic, notes, metrics=None, model=None):
    idx, sources = number_sources(notes)
    lines = [f"[{idx[n.url]}] {n.fact}" for n in notes]
    kw = {"model": model} if model else {}
    body = llm.chat(PROMPT.format(topic=topic, notes="\n".join(lines) or "(no evidence found)"),
                    metrics, max_tokens=1800, **kw)
    report, stats = validate_and_repair(body, sources)
    if metrics:
        metrics.inc("illegal_citations_removed", stats["illegal_citations"])
        metrics.inc("illegal_urls_removed", stats["illegal_urls"])
    # final report numbering: [1..N] over cited sources only (see citations.validate_and_repair)
    final_sources = {int(new): sources[int(old)] for old, new in stats.get("renumber_map", {}).items()}
    return report, extract_answer(report), final_sources, stats


def extract_answer(report):
    m = re.search(r"\*\*Answer:\*\*\s*(.+)", report)
    return re.sub(r"\s*\[[\d,\s]+\]", "", m.group(1)).strip() if m else report[:300]
