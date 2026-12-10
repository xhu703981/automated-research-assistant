"""Dependency bundle passed through the agent, so tests can swap every network client for a mock."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any

from . import llm as _llm


class LLM:
    """Generator (chat) + judge (Jev) behind one object. MockLLM in tests implements the same 3 methods."""
    def chat(self, prompt, metrics=None, **kw):
        return _llm.chat(prompt, metrics, **kw)

    def chat_json(self, prompt, metrics=None, default=None, **kw):
        return _llm.chat_json(prompt, metrics, default, **kw)

    def jev(self, state, questions, metrics=None):
        return _llm.jev(state, questions, metrics)


@dataclass
class Clients:
    llm: Any
    provider: Any
    extractor: Any
    embedder: Any = None    # only needed for filter="cosine+judge"

    @classmethod
    def default(cls, need_embedder=True):
        from .providers import auto_provider, auto_extractor
        from .embedder import LocalEmbedder
        return cls(LLM(), auto_provider(), auto_extractor(), LocalEmbedder() if need_embedder else None)
