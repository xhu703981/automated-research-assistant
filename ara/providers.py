"""Search and content extraction, decoupled behind two small interfaces.

    SearchProvider.search(query, max_results) -> [SearchResult(url, title, snippet, content?)]
    ContentExtractor.extract(urls)            -> {url: Page}

Search finds candidates; extraction turns a URL into clean text. A provider that already returns
cleaned page content (Tavily `raw_content`) fills `SearchResult.content`, and the pipeline then
skips the extractor for that URL. Otherwise the extractor runs only on URLs that survive the
filter (see filtering.py), which is the whole point of the cosine prefilter.

Providers   : Tavily (primary, TAVILY_API_KEY) | Parallel (PARALLEL_API_KEY) | DuckDuckGo (keyless) | Mock
Extractors  : Tavily Extract | Parallel Extract | HTTP+trafilatura chain (fetcher.py, keyless) | Mock
`auto_provider()` / `auto_extractor()` pick the best one the environment has keys for.

Every network call has a hard timeout; page text is truncated to `max_chars`; URLs are
normalised and de-duplicated before anything is fetched.
"""
from __future__ import annotations
import os, re, time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests

from .fetcher import Page, fetch_many, MIN_CHARS

TIMEOUT = 30
_TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|ref_src$)")


def normalize_url(url: str) -> str:
    """Canonical form used for dedup: https, lowercase host without www, no fragment,
    no tracking params, no trailing slash. `http://www.X.com/a/?utm_source=y#s` == `https://x.com/a`."""
    p = urlsplit(url.strip())
    host = (p.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    if p.port and p.port not in (80, 443):
        host = f"{host}:{p.port}"
    q = urlencode(sorted((k, v) for k, v in parse_qsl(p.query) if not _TRACKING.match(k)))
    path = re.sub(r"/+$", "", p.path) or ""
    return urlunsplit(("https", host, path, q, ""))


def dedup_results(results, seen=None):
    """Drop results whose normalised URL is already in `seen` (or earlier in the list)."""
    seen = set() if seen is None else seen
    out = []
    for r in results:
        k = normalize_url(r.url)
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


@dataclass
class SearchResult:
    url: str
    title: str
    snippet: str
    content: str | None = None   # cleaned full text when the provider returns it


class SearchProvider(Protocol):
    name: str
    def search(self, query: str, max_results: int = 20) -> list[SearchResult]: ...


class ContentExtractor(Protocol):
    name: str
    def extract(self, urls: list[str], fallback_text: dict | None = None) -> dict[str, Page]: ...


def _retry_post(url, tries=3, timeout=TIMEOUT, **kw):
    err = None
    for i in range(tries):
        try:
            r = requests.post(url, timeout=timeout, **kw)
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code in (400, 401, 403):
                break
        except requests.RequestException as e:
            err = f"{type(e).__name__}"
        time.sleep(1.5 * 2 ** i)
    raise RuntimeError(err)


# ---------------------------------------------------------------- providers
class TavilyProvider:
    name = "tavily"

    def __init__(self, key=None, max_chars=12000, include_raw_content=False):
        # Default False: snippet-first, so the staged queue decides which pages are worth
        # extracting (Tavily Extract). True returns full pages with the search (no fetch stage).
        self.key = key or os.environ["TAVILY_API_KEY"]
        self.max_chars, self.raw = max_chars, include_raw_content

    def search(self, query, max_results=20):
        d = _retry_post("https://api.tavily.com/search", json={
            "query": query, "max_results": min(max_results, 20), "search_depth": "basic",
            "include_raw_content": self.raw}, headers={"Authorization": f"Bearer {self.key}"})
        return [SearchResult(x["url"], x.get("title", ""), x.get("content", ""),
                             (x.get("raw_content") or None) and x["raw_content"][: self.max_chars])
                for x in d.get("results", [])]


class ParallelProvider:
    """Parallel returns objective-focused excerpts (used as snippets), not full pages."""
    name = "parallel"
    HDR = {"parallel-beta": "search-extract-2025-10-10"}

    def __init__(self, key=None):
        self.key = key or os.environ["PARALLEL_API_KEY"]

    def search(self, query, max_results=20):
        d = _retry_post("https://api.parallel.ai/v1beta/search",
                        json={"objective": query, "search_queries": [query], "max_results": max_results,
                              "excerpts": {"max_chars_per_result": 1500}},
                        headers={"x-api-key": self.key, **self.HDR})
        return [SearchResult(x["url"], x.get("title") or "", "\n".join(x.get("excerpts") or []))
                for x in d.get("results", []) if x.get("url")]


class DuckDuckGoProvider:
    """Keyless fallback (ddgs metasearch). Snippets only; pair with HttpExtractor."""
    name = "duckduckgo"

    def search(self, query, max_results=20):
        from ddgs import DDGS
        rs = DDGS(timeout=TIMEOUT).text(query, max_results=max_results)
        return [SearchResult(r["href"], r.get("title", ""), r.get("body", ""))
                for r in rs if str(r.get("href", "")).startswith("http")]


class MockSearchProvider:
    """Offline provider for tests: `corpus` maps a query substring -> list[SearchResult]."""
    name = "mock"

    def __init__(self, corpus: dict, default=None):
        self.corpus, self.default, self.calls = corpus, default or [], []

    def search(self, query, max_results=20):
        self.calls.append(query)
        for k, v in self.corpus.items():
            if k.lower() in query.lower():
                return list(v)[:max_results]
        return list(self.default)[:max_results]


# ---------------------------------------------------------------- extractors
def _truncate(pages, max_chars):
    for p in pages.values():
        p.text = p.text[:max_chars]
    return pages


class HttpExtractor:
    """Keyless: async httpx + trafilatura/readability/bs4/pypdf, then r.jina.ai reader."""
    name = "http"

    def __init__(self, max_chars=12000, concurrency=16, timeout=8.0):
        self.max_chars, self.concurrency, self.timeout = max_chars, concurrency, timeout

    def extract(self, urls, fallback_text=None):
        return _truncate(fetch_many(urls, fallback_text, self.concurrency, self.timeout), self.max_chars)


class _BatchAPIExtractor:
    """Shared logic for managed extract APIs: batches run concurrently; any URL the API can't
    return falls through to the keyless HttpExtractor, then to the search snippet."""
    batch = 10

    def __init__(self, max_chars=12000, concurrency=4):
        self.max_chars, self.concurrency = max_chars, concurrency
        self.fallback = HttpExtractor(max_chars)

    def _call(self, urls) -> dict:  # url -> text
        raise NotImplementedError

    def extract(self, urls, fallback_text=None):
        urls = list(dict.fromkeys(urls))
        batches = [urls[i:i + self.batch] for i in range(0, len(urls), self.batch)]
        pages = {}
        t0 = time.time()

        def run(b):
            try:
                return b, self._call(b), None
            except Exception as e:
                msg = re.sub(r"[^a-z0-9]+", "_", str(e)[:24].lower()).strip("_")
                return b, {}, f"{self.name}_error_{msg}"
        with ThreadPoolExecutor(self.concurrency) as ex:
            for b, got, err in ex.map(run, batches):
                for u in b:
                    txt = got.get(u) or ""
                    pages[u] = Page(url=u, text=txt, method=self.name if len(txt) >= MIN_CHARS else "",
                                    fail_reasons=[] if len(txt) >= MIN_CHARS else [err or f"{self.name}_empty"],
                                    fetch_s=time.time() - t0)
        missing = [u for u, p in pages.items() if not p.ok]
        if missing:
            for u, p in self.fallback.extract(missing, fallback_text).items():
                p.fail_reasons = pages[u].fail_reasons + p.fail_reasons
                pages[u] = p
        return _truncate(pages, self.max_chars)


class ParallelExtractor(_BatchAPIExtractor):
    name = "parallel_extract"

    def _call(self, urls):
        d = _retry_post("https://api.parallel.ai/v1beta/extract", timeout=20, tries=2,
                        json={"urls": urls, "excerpts": False, "full_content": True},
                        headers={"x-api-key": os.environ["PARALLEL_API_KEY"], **ParallelProvider.HDR})
        return {x["url"]: x.get("full_content") or "" for x in d.get("results", [])}


class TavilyExtractor(_BatchAPIExtractor):
    name = "tavily_extract"

    def _call(self, urls):
        d = _retry_post("https://api.tavily.com/extract", timeout=20, tries=2,
                        json={"urls": urls, "extract_depth": "basic"},
                        headers={"Authorization": f"Bearer {os.environ['TAVILY_API_KEY']}"})
        return {x["url"]: x.get("raw_content") or "" for x in d.get("results", [])}


class MockExtractor:
    name = "mock"

    def __init__(self, pages: dict):
        self.pages, self.calls = pages, []

    def extract(self, urls, fallback_text=None):
        self.calls.extend(urls)
        out = {}
        for u in urls:
            t = self.pages.get(u) or (fallback_text or {}).get(u, "")
            out[u] = Page(url=u, text=t, method="mock" if t else "failed")
        return out


def auto_provider(name=None) -> SearchProvider:
    name = name or os.environ.get("SEARCH_PROVIDER")
    if name == "tavily" or (name is None and os.environ.get("TAVILY_API_KEY")):
        return TavilyProvider()
    if name == "parallel" or (name is None and os.environ.get("PARALLEL_API_KEY")):
        return ParallelProvider()
    return DuckDuckGoProvider()


def auto_extractor(name=None, max_chars=12000) -> ContentExtractor:
    name = name or os.environ.get("EXTRACTOR")
    if name == "tavily_extract" or (name is None and os.environ.get("TAVILY_API_KEY")):
        return TavilyExtractor(max_chars)
    if name == "parallel_extract" or (name is None and os.environ.get("PARALLEL_API_KEY")):
        return ParallelExtractor(max_chars)
    return HttpExtractor(max_chars)
