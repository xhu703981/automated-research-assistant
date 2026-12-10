"""Grade saved runs with Jev (the same judge family as the verifier, but on information the
agent never had: the gold answer and the human rubric).

Factual (FRAMES): correctness of the final answer vs gold (and of the round-1 draft, to see
whether the verifier-triggered rewrites helped).

RAGAS-style metrics (both parts), implemented as Jev decisions instead of the ragas library:
  faithfulness      claim-level citation faithfulness: every cited sentence in the report is
                    checked against the text of the page(s) it cites; supported/claims.
                    (Stricter than RAGAS, which checks against the pooled context.)
  answer_relevancy  Jev score 0..2 (normalised to 0..1): does the report directly address the question?
  context_precision fraction of the evidence handed to the synthesizer (notes) that is relevant
                    to the question.
  context_recall    open: fraction of rubric aspects present in the evidence;
                    factual: P(evidence contains what is needed to derive the gold answer).
  rubric_coverage   open only: fraction of rubric aspects the REPORT covers substantively.

  python eval/grade.py [--runs runs/eval] [--workers 6]
"""
import argparse, json, re, sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ara.llm import jev
from ara.metrics import Metrics
from ara.citations import CITE, _expand

M = Metrics()


def nl(a, k):
    return float((a.get(k) or {}).get("noul", 0) or 0)


def correct(question, gold, pred):
    a = jev({"question": question, "gold_answer": gold, "predicted_answer": pred},
            {"correct": {"type": "noul", "instructions":
                         "Does `predicted_answer` give the same final answer to `question` as `gold_answer`? "
                         "Ignore formatting, wording and extra correct detail. A different, missing, hedged or "
                         "multiple-choice answer (several candidates) is false."}}, M)
    return nl(a, "correct")


def claims_of(report):
    body = report.split("\n## Sources\n")[0]
    out = []
    for line in body.splitlines():
        if line.startswith("#"):
            continue
        for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z*])", line.strip(" *-")):
            nums = [n for g in CITE.findall(sent) for n in _expand(g)]
            if nums and len(sent) > 25:
                out.append((CITE.sub("", sent).strip(), sorted(set(nums))))
    return out[:30]


def faithfulness(run):
    claims = claims_of(run["report"])
    if not claims:
        return None, 0
    srcs = {int(k): v["url"] for k, v in run["sources"].items()}
    text = run.get("page_text", {})
    by_src = defaultdict(list)
    for i, (c, nums) in enumerate(claims):
        for n in nums:
            by_src[n].append(i)
    supported = [False] * len(claims)

    def judge(n):
        page = text.get(srcs.get(n, ""), "")
        if not page:
            return n, {}
        qs = {f"c{i}": {"type": "noul", "instructions":
                        f"Is `claims.c{i}` supported by `source_text` (stated or directly implied by it)?"}
              for i in by_src[n]}
        return n, jev({"source_text": page[:12000], "claims": {f"c{i}": claims[i][0] for i in by_src[n]}}, qs, M)
    with ThreadPoolExecutor(6) as ex:
        for n, a in ex.map(judge, list(by_src)):
            for i in by_src[n]:
                if nl(a, f"c{i}") >= 0.5:
                    supported[i] = True
    return sum(supported) / len(claims), len(claims)


def context_scores(run, item):
    notes = [n["fact"][:1500] for n in run["notes"]][:250]   # all evidence (baseline: 5 page heads)
    q = item["question"]
    out = {}
    a = jev({"question": q, "report": run["report"][:8000]},
            {"rel": {"type": "score", "instructions": "How directly and completely does `report` address `question`?",
                     "criteria": ["Does not address the question", "Partially addresses it",
                                  "Directly and completely addresses it"]}}, M)
    out["answer_relevancy"] = float((a.get("rel") or {}).get("score", 0) or 0) / 2
    if notes:
        hits = 0
        for s0 in range(0, len(notes), 50):   # <= 50 questions per Jev call
            part = notes[s0:s0 + 50]
            qs = {f"n{i}": {"type": "noul", "instructions": f"Is `notes.n{i}` relevant and useful for answering `question`?"}
                  for i in range(len(part))}
            a = jev({"question": q, "notes": {f"n{i}": t for i, t in enumerate(part)}}, qs, M)
            hits += sum(nl(a, f"n{i}") >= 0.5 for i in range(len(part)))
        out["context_precision"] = hits / len(notes)
    else:
        out["context_precision"] = 0.0
    if item["kind"] == "open":
        rub = item["rubric"]
        qs = {}
        for i, asp in enumerate(rub):
            qs[f"ctx{i}"] = {"type": "noul", "instructions": f"Does `evidence` contain specific information about: {asp}?"}
            qs[f"rep{i}"] = {"type": "noul", "instructions": f"Does `report` substantively cover (with specifics, not just a mention): {asp}?"}
        a = jev({"question": q, "evidence": notes or ["(none)"], "report": run["report"][:8000]}, qs, M)
        out["context_recall"] = sum(nl(a, f"ctx{i}") >= 0.5 for i in range(len(rub))) / len(rub)
        out["rubric_coverage"] = sum(nl(a, f"rep{i}") >= 0.5 for i in range(len(rub))) / len(rub)
    else:
        a = jev({"question": q, "gold_answer": item["gold"], "evidence": notes or ["(none)"]},
                {"r": {"type": "noul", "instructions": "Does `evidence` contain the facts needed to derive `gold_answer` for `question`?"}}, M)
        out["context_recall"] = nl(a, "r")
    return out


def grade(path):
    run = json.load(open(path))
    item = run["item"]
    g = {"id": item["id"], "kind": item["kind"], "config": path.parent.name}
    if "error" in run:
        g["error"] = run["error"]
        return g
    g.update(context_scores(run, item))
    g["faithfulness"], g["n_claims"] = faithfulness(run)
    if item["kind"] == "factual":
        g["p_correct"] = correct(item["question"], item["gold"], run["answer"])
        g["correct"] = g["p_correct"] >= 0.5
        d0 = run["drafts"][0]["answer"]
        g["correct_round1"] = (correct(item["question"], item["gold"], d0) >= 0.5) if d0 != run["answer"] else g["correct"]
    return g


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", default="runs/eval")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    paths = sorted(Path(a.runs).glob("*/*.json"))
    with ThreadPoolExecutor(a.workers) as ex:
        grades = list(ex.map(grade, paths))
    out = Path(a.runs) / "grades.jsonl"
    with open(out, "w") as f:
        for g in grades:
            f.write(json.dumps(g) + "\n")
    print(f"graded {len(grades)} runs -> {out}; grading cost ${M.summary()['cost_usd']:.4f}")
    json.dump(M.summary(), open(Path(a.runs) / "grading_cost.json", "w"), indent=1)


if __name__ == "__main__":
    main()
