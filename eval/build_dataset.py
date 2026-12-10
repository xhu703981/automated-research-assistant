"""Build the two-part eval set.

(a) factual: 15 questions sampled (seed 42) from Google FRAMES (test split, 824 multi-hop questions
    that need several web pages each; every question has a short gold answer).
    https://huggingface.co/datasets/google/frames-benchmark
(b) open: 6 open-ended research topics written for this project, each with a fixed rubric of
    aspects a good report should cover (used as the reference for coverage / context recall).
"""
import csv, json, random, sys, urllib.request
from pathlib import Path

OUT = Path(__file__).parent / "data"
URL = "https://huggingface.co/datasets/google/frames-benchmark/resolve/main/test.tsv"
N, SEED = 15, 42

OPEN_TOPICS = [
    {"id": "open_1", "topic": "What are the main approaches to reducing hallucinations in retrieval-augmented generation (RAG) systems, and what evidence exists for their effectiveness?",
     "rubric": ["retrieval quality improvements (better retrievers, reranking, hybrid search)",
                "grounding/citation or attribution checks on generated output",
                "self-verification or critique loops (e.g. self-RAG, chain-of-verification)",
                "evaluation metrics/benchmarks used to measure hallucination or faithfulness",
                "reported quantitative results or limitations of these methods"]},
    {"id": "open_2", "topic": "What is the current state of sodium-ion batteries compared with lithium-ion for grid storage and EVs?",
     "rubric": ["energy density comparison with lithium-ion (LFP/NMC)",
                "cost and raw-material advantages (no lithium/cobalt)",
                "commercial deployments or manufacturers (e.g. CATL, BYD, HiNa)",
                "cycle life / cold-weather performance / safety",
                "remaining challenges or outlook"]},
    {"id": "open_3", "topic": "How do GLP-1 receptor agonists like semaglutide and tirzepatide work, and what are their main benefits and risks?",
     "rubric": ["mechanism of action (GLP-1 / GIP receptor agonism, appetite, insulin)",
                "weight-loss efficacy figures from trials (e.g. STEP, SURMOUNT)",
                "cardiovascular or other outcome benefits (e.g. SELECT trial)",
                "common side effects (gastrointestinal) and serious risks",
                "discontinuation / weight regain, cost or access issues"]},
    {"id": "open_4", "topic": "What caused the 2023 collapse of Silicon Valley Bank and what regulatory responses followed?",
     "rubric": ["interest-rate risk on long-dated bond holdings / unrealized losses",
                "concentrated, largely uninsured deposit base and the bank run",
                "the FDIC takeover and guarantee of all deposits / systemic risk exception",
                "Fed's Bank Term Funding Program or other emergency facilities",
                "regulatory reviews or proposed rule changes (supervision failures, 2018 tailoring rollback)"]},
    {"id": "open_5", "topic": "What is the scientific consensus on microplastics in the human body and their health effects?",
     "rubric": ["where microplastics have been detected in humans (blood, placenta, arteries, brain, etc.)",
                "exposure routes (food, water, air)",
                "evidence on health effects (e.g. cardiovascular study in NEJM 2024, inflammation)",
                "limitations of current evidence / measurement contamination issues",
                "regulatory or research responses"]},
    {"id": "open_6", "topic": "How does the EU AI Act classify AI systems by risk, and what obligations apply to general-purpose AI models?",
     "rubric": ["the risk tiers (unacceptable/prohibited, high-risk, limited, minimal)",
                "examples of prohibited practices",
                "obligations for high-risk systems (conformity assessment, risk management, data governance)",
                "general-purpose AI model obligations incl. systemic-risk models (compute threshold)",
                "timeline of application and penalties"]},
]


def main():
    OUT.mkdir(exist_ok=True)
    csv.field_size_limit(10 ** 9)
    raw = urllib.request.urlopen(URL, timeout=60).read().decode()
    rows = list(csv.DictReader(raw.splitlines(), delimiter="\t"))
    rng = random.Random(SEED)
    pick = rng.sample(range(len(rows)), N)
    with open(OUT / "frames15.jsonl", "w") as f:
        for i in pick:
            r = rows[i]
            f.write(json.dumps({"id": f"frames_{i}", "question": r["Prompt"].strip(), "gold": r["Answer"].strip(),
                                "reasoning_types": r["reasoning_types"]}) + "\n")
    with open(OUT / "open_topics.jsonl", "w") as f:
        for t in OPEN_TOPICS:
            f.write(json.dumps(t) + "\n")
    print(f"wrote {N} FRAMES + {len(OPEN_TOPICS)} open topics to {OUT}")


if __name__ == "__main__":
    main()
