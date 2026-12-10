"""Embedding backends for the cosine prefilter. The final system uses ONE of them (see README:
"Embedding model choice"); the others exist for the benchmark (eval/bench_embed.py) and tests.

* LocalEmbedder       BAAI/bge-small-en-v1.5 via fastembed (ONNX, CPU, 384-d, $0)
* OpenRouterEmbedder  OpenRouter /api/v1/embeddings (e.g. openai/text-embedding-3-small)
* HashEmbedder        deterministic bag-of-words hashing, offline tests only
"""
from __future__ import annotations
import hashlib, os, re, threading, time
import numpy as np

from .config import EMBED_MODEL


def cosine(q: np.ndarray, M: np.ndarray) -> np.ndarray:
    q = q / (np.linalg.norm(q) + 1e-9)
    M = M / (np.linalg.norm(M, axis=1, keepdims=True) + 1e-9)
    return M @ q


class LocalEmbedder:
    name = "local:" + EMBED_MODEL
    _model = None
    _lock = threading.Lock()

    def __init__(self, model=EMBED_MODEL):
        with LocalEmbedder._lock:
            if LocalEmbedder._model is None:
                from fastembed import TextEmbedding
                LocalEmbedder._model = TextEmbedding(model)
        self.cost_usd = 0.0

    def embed(self, texts, kind="passage"):
        if not texts:
            return np.zeros((0, 384), dtype=np.float32)
        with LocalEmbedder._lock:   # ONNX session already multithreaded; serialize callers
            if kind == "query":
                return np.array(list(LocalEmbedder._model.query_embed(texts)))
            return np.array(list(LocalEmbedder._model.embed(texts, batch_size=64)))


class OpenRouterEmbedder:
    def __init__(self, model="openai/text-embedding-3-small", batch=128):
        import requests
        self.model, self.batch, self._s = model, batch, requests.Session()
        self.name = "openrouter:" + model
        self.cost_usd, self.tokens = 0.0, 0

    def embed(self, texts, kind="passage"):
        out = []
        for i in range(0, len(texts), self.batch):
            for a in range(4):
                r = self._s.post("https://openrouter.ai/api/v1/embeddings", timeout=60,
                                 headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"]},
                                 json={"model": self.model, "input": texts[i:i + self.batch]})
                if r.status_code == 200:
                    break
                time.sleep(2 ** a)
            r.raise_for_status()
            d = r.json()
            u = d.get("usage") or {}
            self.cost_usd += float(u.get("cost") or 0)
            self.tokens += int(u.get("prompt_tokens") or 0)
            out.extend(x["embedding"] for x in sorted(d["data"], key=lambda x: x["index"]))
        return np.array(out, dtype=np.float32)


class HashEmbedder:
    name = "hash"
    cost_usd = 0.0

    def __init__(self, dim=256):
        self.dim = dim

    def embed(self, texts, kind="passage"):
        M = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            for w in re.findall(r"[a-z0-9]+", t.lower()):
                M[i, int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1
        return M


def chunk_text(text: str, size=1000) -> list[str]:
    """Paragraph-aware chunks of ~`size` chars."""
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        while len(p) > size:
            if cur:
                chunks.append(cur); cur = ""
            chunks.append(p[:size]); p = p[size:]
        if len(cur) + len(p) + 1 > size and cur:
            chunks.append(cur); cur = p
        else:
            cur = (cur + "\n" + p) if cur else p
    if cur:
        chunks.append(cur)
    return [c for c in chunks if len(c) > 80] or ([text[:size]] if text else [])
