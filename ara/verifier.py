"""External verifier, asked at the end of EVERY round: "has the question been answered?"

It is a different model (Jev) from the generator and it only sees the goal, the sub-questions,
the draft report and the evidence notes - never the generator's reasoning. Two parts:

1. Deterministic evidence gate (code): every sub-question lineage needs >= min_notes_per_subq
   valid notes from distinct relevant pages.
2. Jev semantic check: P(answered) for the whole question, P(covered) per sub-question lineage.

ACHIEVED  <=>  P(answered) >= answered_threshold  AND  evidence gate passes.
Otherwise the gaps (lineages failing the gate or Jev coverage, or `final` if every lineage is
covered but the question still isn't answered) go to the rewriter. The goal tracker turns the
gap set into a fingerprint for the stall check.
"""
from __future__ import annotations
from collections import defaultdict

from .goal import Verdict, VerifierResult, gap_fingerprint

ANSWERED = {
    "factual": ("Has `question` been answered? True only if `draft_report` states a specific, direct final "
                "answer to `question` and that answer follows from `evidence_notes`. A hedged answer, "
                "'unknown', an answer that resolves only some of the hops, or one not supported by the "
                "notes is false."),
    "open": ("Has `question` been answered? True only if `draft_report` addresses the main aspects of "
             "`question` with specific, evidence-backed content from `evidence_notes` (not generic text) "
             "and does not leave a central part of the question unaddressed."),
}


def lineages(goal):
    """root -> latest sub-question text in that lineage."""
    latest = {}
    for s in goal.sub_questions:
        latest[s.root] = s.text
    return latest


def verify(llm, goal, kind, report, notes, cfg, metrics=None) -> VerifierResult:
    lin = lineages(goal)
    srcs = defaultdict(set)
    for n in notes:
        srcs[n.root].add(n.url)
    gate_fail = {r for r in lin if len(srcs[r]) < cfg.min_notes_per_subq}

    state = {"question": goal.objective,
             "sub_questions": lin,
             "draft_report": report[:8000],
             "evidence_notes": [n.fact for n in notes][:150]}
    qs = {"answered": {"type": "noul", "instructions": ANSWERED[kind]}}
    for r in lin:
        qs[f"cov_{r}"] = {"type": "noul", "instructions":
                          f"Do `evidence_notes` contain the specific information needed to answer "
                          f"`sub_questions.{r}`?"}
    try:
        ans = llm.jev(state, qs, metrics)
    except Exception as e:  # fail-closed: a broken verifier never completes a goal
        metrics and metrics.event("verifier_error", error=str(e)[:200])
        ans = {}
    p_ans = float((ans.get("answered") or {}).get("noul", 0) or 0)
    cov = {r: float((ans.get(f"cov_{r}") or {}).get("noul", 0) or 0) for r in lin}

    gaps = []
    for r, text in lin.items():
        why = []
        if r in gate_fail:
            why.append(f"only {len(srcs[r])} supporting page(s), need {cfg.min_notes_per_subq}")
        if cov[r] < cfg.covered_threshold:
            why.append(f"verifier coverage {cov[r]:.2f}")
        if why:
            gaps.append((r, f"{text}  [{'; '.join(why)}]"))
    achieved = p_ans >= cfg.answered_threshold and not gate_fail
    if not achieved and not gaps:
        gaps.append(("final", f"All sub-questions have evidence but the question is not answered yet "
                              f"(P(answered)={p_ans:.2f}). What fact would settle the final answer?"))
    v = VerifierResult(Verdict.ACHIEVED if achieved else Verdict.NOT_ACHIEVED, p_ans, cov,
                       [g for g, _ in gaps], gap_fingerprint([g for g, _ in gaps]))
    v.gap_details = gaps
    v.gate_failed = sorted(gate_fail)
    return v
