"""All knobs in one place. Env vars override defaults so eval scripts can sweep configs."""
from __future__ import annotations
import os
from dataclasses import dataclass, field, asdict

GEN_MODEL = os.environ.get("GEN_MODEL", "deepseek/deepseek-v3.2")   # planner / extractor / synthesizer / rewriter
JEV_MODEL = os.environ.get("JEV_MODEL", "~typesafe/jev-latest")      # judge: relevance, verifier, grading
SYNTH_MODEL = os.environ.get("SYNTH_MODEL", "google/gemini-2.5-flash-lite")  # synthesizer (fast, cheap); planner/extractor/rewriter stay on GEN_MODEL
EMBED_MODEL = os.environ.get("EMBED_MODEL", "BAAI/bge-small-en-v1.5")  # local CPU (fastembed / ONNX)

OPENROUTER_CHAT = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_DECISIONS = "https://openrouter.ai/api/alpha/decisions"
PARALLEL_SEARCH = "https://api.parallel.ai/v1beta/search"

FILTERS = ("cosine+judge", "judge_only")


@dataclass
class Config:
    filter: str = "cosine+judge"      # "cosine+judge" | "judge_only"
    max_rounds: int = 3               # Grok Build's classifier run cap (BackOffPaused when hit)
    max_fetches: int = 100            # hard page-extraction budget per goal (BudgetLimited when hit)
    min_notes_per_subq: int = 2       # evidence gate: valid notes (distinct relevant pages) per sub-question
    stall_threshold: int = 2          # identical gap fingerprint N times in a row -> NoProgressPaused
    min_subq: int = 3
    max_subq: int = 5
    search_results: int = 20          # stage A candidates per sub-question
    cosine_top_k: int = 6             # stage A: pages kept by snippet cosine (cosine+judge only)
    passages_per_page: int = 3        # stage B: passages kept per fetched page by chunk cosine
    chunk_chars: int = 1000
    page_max_chars: int = 12000       # truncate fetched page text before chunking
    judge_batch: int = 16             # passages per Jev decisions call
    relevance_threshold: float = 1.0  # Jev 0..2 expected relevance score to keep a passage
    max_passages_to_extractor: int = 8
    answered_threshold: float = 0.7   # verifier: P(answered) needed for Achieved
    covered_threshold: float = 0.5    # verifier: P(sub-question covered)
    quality_drop_max: float = float(os.environ.get("QUALITY_DROP_MAX", "0.5"))  # Jev source quality (0..2) <= this -> drop ("low_quality")
    order_by_score: bool = os.environ.get("ORDER_BY_SCORE", "0") in ("1", "true", "yes")  # sort kept notes by Jev relevance for the synthesizer; default off (discovery order), see README "Disentangling"
    concurrency: int = 8              # parallel sub-questions / LLM calls / judge batches
    exclude_url_substrings: list = field(default_factory=lambda: [
        "huggingface.co", "frames-benchmark", "google/frames", "kaggle.com"])  # eval leakage guard

    def __post_init__(self):
        assert self.filter in FILTERS, self.filter

    def to_dict(self):
        return asdict(self)
