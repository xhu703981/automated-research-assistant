"""Plan (topic -> 3-5 searchable sub-questions) and Rewrite (verifier gaps -> new sub-questions)."""
from __future__ import annotations
from .goal import SubQuestion

PLAN = """Break this research topic into {lo}-{hi} self-contained, web-searchable sub-questions.
Together they must be sufficient to answer the topic. For multi-hop questions, make one
sub-question per hop (each must make sense on its own as a search query).

Topic: {topic}

Return ONLY JSON: {{"sub_questions": ["...", "..."]}}"""

REWRITE = """You are the query rewriter of a research agent. An independent verifier says the
research goal is NOT done yet. Write new search sub-questions that close exactly the listed gaps.

Topic: {topic}

Gaps the verifier reported (id: what is still missing):
{gaps}

Evidence collected so far (use it: plug in entities you have already found, e.g. a name or a
year, so the next search is concrete; resolve the next hop):
{notes}

Queries already tried (do NOT repeat or paraphrase them; change angle, entity, or wording):
{tried}

Return ONLY JSON: {{"rewrites": [{{"gap": "<gap id>", "query": "<new sub-question>"}}, ...]}}
One query per gap (at most {maxn} total)."""


def plan(llm, topic, cfg, metrics=None) -> list[SubQuestion]:
    out = llm.chat_json(PLAN.format(topic=topic, lo=cfg.min_subq, hi=cfg.max_subq), metrics, default={})
    qs = [q.strip() for q in (out or {}).get("sub_questions", []) if isinstance(q, str) and q.strip()]
    qs = qs[: cfg.max_subq] or [topic]
    return [SubQuestion(id=f"sq{i+1}", root=f"sq{i+1}", text=q, round=0) for i, q in enumerate(qs)]


def rewrite(llm, topic, gaps, notes, tried, round_no, cfg, metrics=None) -> list[SubQuestion]:
    """gaps: list of (root_id, description)."""
    note_txt = "\n".join(f"- {n.fact}" for n in notes[-40:]) or "(none)"
    out = llm.chat_json(REWRITE.format(
        topic=topic, gaps="\n".join(f"{g}: {d}" for g, d in gaps), notes=note_txt,
        tried="\n".join(f"- {t}" for t in tried), maxn=cfg.max_subq), metrics, default={})
    valid = {g for g, _ in gaps}
    subs = []
    for r in (out or {}).get("rewrites", []):
        g, q = str(r.get("gap", "")).strip(), str(r.get("query", "")).strip()
        if g in valid and q and q not in tried:
            subs.append(SubQuestion(id=f"{g}.r{round_no}", root=g, text=q, round=round_no))
    return subs[: cfg.max_subq]
