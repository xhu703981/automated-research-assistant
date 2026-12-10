"""The goal as its own runtime object - a pure state machine with no I/O.

Mirrors Grok Build's `GoalTracker` (crates/codegen/xai-grok-shell/src/session/goal_tracker.rs):
* `GoalPhase`   Idle -> Planning -> Executing
* `GoalStatus`  Active, Complete, BackOffPaused (run cap hit), NoProgressPaused (stall)
* The generator never marks the goal complete. Only `record_verdict()` with an external
  verifier verdict of ACHIEVED moves the status to Complete.
* Stall early-exit: the verifier's gaps are normalised into a fingerprint (as in
  `goal_classifier::gap_fingerprint`); the same fingerprint `stall_threshold` times in a row
  means rewriting is not making progress, so the goal stops before burning the cap.
"""
from __future__ import annotations
import time
from dataclasses import dataclass, field
from enum import Enum


class GoalPhase(str, Enum):
    IDLE = "idle"
    PLANNING = "planning"
    EXECUTING = "executing"


class GoalStatus(str, Enum):
    ACTIVE = "active"
    COMPLETE = "complete"                  # external verifier said ACHIEVED
    BACK_OFF_PAUSED = "back_off_paused"    # max_rounds exhausted
    NO_PROGRESS_PAUSED = "no_progress_paused"  # same gaps twice in a row
    BUDGET_LIMITED = "budget_limited"      # max_fetches page budget spent


class Verdict(str, Enum):
    ACHIEVED = "achieved"
    NOT_ACHIEVED = "not_achieved"


@dataclass
class SubQuestion:
    id: str            # e.g. "sq2" or "sq2.r1" (rewrite of sq2 in round 1)
    root: str          # lineage id ("sq2"); used for the gap fingerprint
    text: str
    round: int


@dataclass
class VerifierResult:
    verdict: Verdict
    p_answered: float
    coverage: dict              # sub-question id -> P(covered)
    gaps: list                  # list[SubQuestion | str] the verifier says are still open
    fingerprint: str


def gap_fingerprint(gaps) -> str:
    keys = sorted({(g.root if isinstance(g, SubQuestion) else str(g).strip().lower()) for g in gaps})
    return "|".join(keys)


@dataclass
class GoalTracker:
    objective: str
    max_rounds: int
    stall_threshold: int = 2
    phase: GoalPhase = GoalPhase.IDLE
    status: GoalStatus = GoalStatus.ACTIVE
    round: int = 0
    sub_questions: list = field(default_factory=list)   # all ever asked
    open_questions: list = field(default_factory=list)  # to search this round
    last_gap_fingerprint: str | None = None
    stall_count: int = 0
    consecutive_not_achieved: int = 0
    history: list = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    def _log(self, event, **kw):
        self.history.append({"event": event, "round": self.round, **kw})

    # -- transitions -----------------------------------------------------
    def start_planning(self):
        assert self.phase == GoalPhase.IDLE
        self.phase = GoalPhase.PLANNING
        self._log("goal_created", objective=self.objective)

    def set_plan(self, subqs):
        assert self.phase == GoalPhase.PLANNING
        self.sub_questions = list(subqs)
        self.open_questions = list(subqs)
        self.phase = GoalPhase.EXECUTING
        self._log("planned", sub_questions=[s.text for s in subqs])

    def begin_round(self):
        assert self.is_active() and self.phase == GoalPhase.EXECUTING
        self.round += 1
        self._log("round_started", open=[s.id for s in self.open_questions])
        return self.round

    def record_verdict(self, v: VerifierResult):
        """The ONLY way the goal can complete."""
        self._log("verdict", verdict=v.verdict.value, p_answered=round(v.p_answered, 3),
                  gaps=[getattr(g, "id", g) for g in v.gaps])
        if v.verdict == Verdict.ACHIEVED:
            self.status = GoalStatus.COMPLETE
            self.consecutive_not_achieved = 0
            return self.status
        self.consecutive_not_achieved += 1
        if v.fingerprint == self.last_gap_fingerprint:
            self.stall_count += 1
        else:
            self.last_gap_fingerprint, self.stall_count = v.fingerprint, 1
        if self.stall_count >= self.stall_threshold:
            self.status = GoalStatus.NO_PROGRESS_PAUSED
        elif self.round >= self.max_rounds:
            self.status = GoalStatus.BACK_OFF_PAUSED
        return self.status

    def mark_budget_limited(self):
        if self.is_active():
            self.status = GoalStatus.BUDGET_LIMITED
            self._log("budget_limited")

    def add_rewrites(self, subqs):
        """Rewritten sub-questions targeting the verifier's gaps become next round's queue."""
        assert self.is_active()
        self.sub_questions.extend(subqs)
        self.open_questions = list(subqs)
        self._log("rewritten", sub_questions=[s.text for s in subqs])

    def is_active(self):
        return self.status == GoalStatus.ACTIVE

    def snapshot(self):
        return {"objective": self.objective, "status": self.status.value, "phase": self.phase.value,
                "rounds": self.round, "stall_count": self.stall_count,
                "sub_questions": [s.__dict__ for s in self.sub_questions], "history": self.history}
