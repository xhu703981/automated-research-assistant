"""The goal-driven research loop (Grok Build pattern).

    goal = GoalTracker(objective)                 # separate runtime object, pure state machine
    PLAN      planner -> 3-5 sub-questions
    repeat (each round):
      SEARCH + EVALUATE & EXTRACT   for every open sub-question, concurrently (filtering.py)
      SYNTHESIZE                    draft report from ALL notes so far (synthesizer.py)
      VERIFY                        external Jev verifier: "has the question been answered?"
      goal.record_verdict(v)        only an ACHIEVED verdict completes the goal
      if still active: REWRITE      verifier gaps -> new sub-questions -> next round
    hard stops: max_rounds (BackOffPaused), same gaps twice (NoProgressPaused),
                max_fetches page budget (BudgetLimited)
    FINISH    final report + cited URL list (validated against fetched pages)
"""
from __future__ import annotations
import json, os, time
from concurrent.futures import ThreadPoolExecutor

from .config import Config, SYNTH_MODEL
from .filtering import RunCache, order_notes_by_score, research_subquestion
from .goal import GoalTracker, GoalStatus
from .metrics import Metrics
from .planner import plan, rewrite
from .synthesizer import synthesize
from .verifier import verify


def run_goal(objective, cfg: Config, clients, kind="open", trace_path=None) -> dict:
    m = Metrics(trace_path)
    if hasattr(clients.provider, "metrics"):   # search-chain fallbacks go to the trace
        clients.provider.metrics = m
    goal = GoalTracker(objective, cfg.max_rounds, cfg.stall_threshold)
    cache = RunCache(cfg.max_fetches)
    notes, drafts, tried = [], [], []
    m.event("goal_created", objective=objective, config=cfg.to_dict())

    goal.start_planning()
    with m.stage("plan"):
        subqs = plan(clients.llm, objective, cfg, m)
    goal.set_plan(subqs)
    m.event("planned", sub_questions=[s.text for s in subqs])

    report, answer, sources = "", "", {}
    while goal.is_active():
        rnd = goal.begin_round()
        open_q = goal.open_questions
        tried += [s.text for s in open_q]
        t_round = time.time()
        with ThreadPoolExecutor(min(cfg.concurrency, len(open_q))) as ex:
            results = list(ex.map(lambda s: research_subquestion(s, objective, cfg, clients, cache, m), open_q))
        for s, r in zip(open_q, results):
            for n in r.notes:
                n.seq = len(notes)
                notes.append(n)
            m.event("subq_done", round=rnd, subq=s.id, text=s.text, **r.stats)
        ordered = order_notes_by_score(notes) if cfg.order_by_score else list(notes)
        urls = []
        for n in ordered:
            if n.url not in urls:
                urls.append(n.url)
        m.event("notes_ordered", round=rnd, order=[
            {"rank": i + 1, "url": u,
             "jev_relevance": max((n.relevance or 0.0) for n in ordered if n.url == u),
             "notes": sum(1 for n in ordered if n.url == u)} for i, u in enumerate(urls)])

        with m.stage("synthesize"):
            report, answer, sources, cstats = synthesize(clients.llm, objective, ordered, m, model=SYNTH_MODEL)
        with m.stage("verify"):
            v = verify(clients.llm, goal, kind, report, notes, cfg, m)
        status = goal.record_verdict(v)
        drafts.append({"round": rnd, "answer": answer, "p_answered": round(v.p_answered, 3),
                       "coverage": {k: round(x, 3) for k, x in v.coverage.items()},
                       "gaps": v.gap_details, "gate_failed": v.gate_failed, "verdict": v.verdict.value,
                       "notes": len(notes), "fetches_used": cache.fetches,
                       "round_wall_s": round(time.time() - t_round, 2)})
        m.event("verdict", **drafts[-1], status=status.value)

        if goal.is_active() and cache.budget_exhausted:
            goal.mark_budget_limited()
        if goal.is_active():
            with m.stage("rewrite"):
                new = rewrite(clients.llm, objective, v.gap_details, notes, tried, rnd, cfg, m)
            if not new:   # rewriter produced nothing usable: re-ask the gaps verbatim-ish
                new = [type(subqs[0])(id=f"{g}.r{rnd}", root=g, text=d.split("  [")[0], round=rnd)
                       for g, d in v.gap_details][: cfg.max_subq]
            goal.add_rewrites(new)
            m.inc("rewrites")
            m.event("rewritten", round=rnd, sub_questions=[s.text for s in new])

    summary = m.summary()
    m.event("finished", status=goal.status.value, metrics=summary)
    m.close()
    used = {u for u, _ in sources.values()}
    return {
        "objective": objective, "kind": kind, "config": cfg.to_dict(),
        "provider": getattr(clients.provider, "name", "?"), "extractor": getattr(clients.extractor, "name", "?"),
        "embedder": getattr(clients.embedder, "name", None),
        "status": goal.status.value, "rounds": goal.round, "answer": answer, "report": report,
        "sources": {n: {"url": u, "title": t} for n, (u, t) in sources.items()},
        "notes": [n.__dict__ for n in ordered],   # in the order the synthesizer saw them
        "drafts": drafts, "goal": goal.snapshot(), "metrics": summary,
        # page text for the grader (claim faithfulness / context metrics); not shown to the user
        "page_text": {u: t for (u, _, t) in cache.pages.values() if u in used},
    }
