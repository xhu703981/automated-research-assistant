"""Engineering metrics: per-stage wall time, per-model tokens and $ cost, counters, JSONL trace.

Thread-safe because sub-questions in a round run concurrently. Stage times are *busy* seconds
summed across threads; `total_wall_s` is the end-to-end clock.
"""
from __future__ import annotations
import json, threading, time
from collections import defaultdict
from contextlib import contextmanager


class Metrics:
    def __init__(self, trace_path=None):
        self._lock = threading.Lock()
        self.t0 = time.time()
        self.stage_s = defaultdict(float)
        self.stage_calls = defaultdict(int)
        self.models = defaultdict(lambda: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                                           "cost_usd": 0.0, "latency_s": 0.0})
        self.counters = defaultdict(int)
        self.trace_path = trace_path
        self._trace = open(trace_path, "a") if trace_path else None

    @contextmanager
    def stage(self, name):
        t = time.time()
        try:
            yield
        finally:
            with self._lock:
                self.stage_s[name] += time.time() - t
                self.stage_calls[name] += 1

    def add_llm(self, model, prompt_tokens, completion_tokens, cost, latency):
        with self._lock:
            m = self.models[model]
            m["calls"] += 1
            m["prompt_tokens"] += int(prompt_tokens or 0)
            m["completion_tokens"] += int(completion_tokens or 0)
            m["cost_usd"] += float(cost or 0)
            m["latency_s"] += latency

    def inc(self, key, n=1):
        with self._lock:
            self.counters[key] += n

    def event(self, kind, **data):
        if not self._trace:
            return
        with self._lock:
            self._trace.write(json.dumps({"t": round(time.time() - self.t0, 3), "event": kind, **data},
                                         ensure_ascii=False, default=str) + "\n")
            self._trace.flush()

    def summary(self):
        with self._lock:
            models = {k: dict(v) for k, v in self.models.items()}
            return {
                "total_wall_s": round(time.time() - self.t0, 2),
                "stage_busy_s": {k: round(v, 2) for k, v in self.stage_s.items()},
                "stage_calls": dict(self.stage_calls),
                "models": models,
                "tokens_total": sum(m["prompt_tokens"] + m["completion_tokens"] for m in models.values()),
                "cost_usd": round(sum(m["cost_usd"] for m in models.values()), 6),
                "counters": dict(self.counters),
            }

    def close(self):
        if self._trace:
            self._trace.close()
            self._trace = None
