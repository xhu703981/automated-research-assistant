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
import hashlib, json, os, re, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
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


_QUOTA_STATUS = (401, 402, 403, 429, 432)


class ProviderUnavailable(RuntimeError):
    """Quota exhausted / auth rejected (HTTP 401, 402, 403, 429, 432): the provider is skipped
    for the rest of the process and the next provider in the chain is used."""
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def _retry_post(url, tries=3, timeout=TIMEOUT, **kw):
    err = None
    for i in range(tries):
        try:
            r = requests.post(url, timeout=timeout, **kw)
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code in _QUOTA_STATUS:
                raise ProviderUnavailable(err, r.status_code)
            if r.status_code == 400:
                break
        except requests.RequestException as e:
            err = f"{type(e).__name__}"
        time.sleep(1.5 * 2 ** i)
    raise RuntimeError(err)


class FallbackSearchProvider:
    """Search chain, default order Parallel -> Tavily -> DuckDuckGo (only providers with a key).

    A provider that answers with a quota/auth error (ProviderUnavailable) is disabled for the rest
    of the process; any error or an empty result list falls through to the next provider for this
    query. Every fallback is logged as a `search_fallback` trace event (and counted in metrics).
    """
    def __init__(self, providers, metrics=None):
        self.providers = [p for p in providers if p is not None]
        self.disabled = set()
        self.metrics = metrics
        self.name = "chain(" + ">".join(p.name for p in self.providers) + ")"

    def search(self, query, max_results=20):
        last_err = None
        for i, p in enumerate(self.providers):
            if p.name in self.disabled:
                continue
            try:
                rs = p.search(query, max_results)
                if rs:
                    return rs
                why = "empty results"
            except ProviderUnavailable as e:
                self.disabled.add(p.name)
                why = f"unavailable ({e.status}): {str(e)[:120]}"
            except Exception as e:
                why = f"{type(e).__name__}: {str(e)[:120]}"
            last_err = why
            nxt = next((q.name for q in self.providers[i + 1:] if q.name not in self.disabled), None)
            if self.metrics:
                self.metrics.event("search_fallback", provider=p.name, reason=why, next=nxt)
                self.metrics.inc(f"search_fallback:{p.name}")
        if last_err and all(p.name in self.disabled for p in self.providers):
            return []
        return []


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
    """Keyless fallback used inside the chain: async httpx + trafilatura/readability/bs4/pypdf,
    then r.jina.ai reader. `use_parallel` adds Parallel Extract as one more step."""
    name = "http"

    def __init__(self, max_chars=12000, concurrency=16, timeout=6.0, use_parallel=False):
        self.max_chars, self.concurrency, self.timeout, self.use_parallel = max_chars, concurrency, timeout, use_parallel

    def extract(self, urls, fallback_text=None):
        return _truncate(fetch_many(urls, fallback_text, self.concurrency, self.timeout, self.use_parallel),
                         self.max_chars)


class _BatchAPIExtractor:
    """A managed extraction API. Batches (default 5 URLs) run concurrently."""
    batch = 5
    name = "api"
    unavailable = False

    def __init__(self, max_chars=12000, concurrency=6, timeout=15):
        self.max_chars, self.concurrency, self.timeout = max_chars, concurrency, timeout

    def _call(self, urls) -> dict:  # url -> text
        raise NotImplementedError

    def extract_batch(self, urls) -> dict:
        try:
            got = self._call(urls)
            err = None
        except ProviderUnavailable as e:
            got, err = {}, f"{self.name}_unavailable_{e.status}"
            self.unavailable = True          # quota/auth: skipped for the rest of the process
        except Exception as e:
            got, err = {}, f"{self.name}_error_" + re.sub(r"[^a-z0-9]+", "_", str(e)[:24].lower()).strip("_")
        out = {}
        for u in urls:
            txt = got.get(u) or ""
            out[u] = Page(url=u, text=txt, method=self.name if len(txt) >= MIN_CHARS else "",
                          fail_reasons=[] if len(txt) >= MIN_CHARS else [err or f"{self.name}_empty"])
        return out


class ParallelExtractor(_BatchAPIExtractor):
    name = "parallel_extract"

    def _call(self, urls):
        d = _retry_post("https://api.parallel.ai/v1beta/extract", timeout=self.timeout, tries=1,
                        json={"urls": urls, "excerpts": False, "full_content": True},
                        headers={"x-api-key": os.environ["PARALLEL_API_KEY"], **ParallelProvider.HDR})
        return {x["url"]: x.get("full_content") or "" for x in d.get("results", [])}


class TavilyExtractor(_BatchAPIExtractor):
    name = "tavily_extract"

    def _call(self, urls):
        d = _retry_post("https://api.tavily.com/extract", timeout=self.timeout, tries=1,
                        json={"urls": urls, "extract_depth": "basic"},
                        headers={"Authorization": f"Bearer {os.environ['TAVILY_API_KEY']}"})
        return {x["url"]: x.get("raw_content") or "" for x in d.get("results", [])}


class ChainedExtractor:
    """Latency-bounded extraction chain, pipelined per batch.

    Every batch of URLs goes through the steps in order, and only the URLs still missing after a
    step go to the next one:
        Parallel Extract  ->  Tavily Extract (hedged: only if Parallel has not answered within
        `hedge_s`)  ->  local HTTP chain (httpx + trafilatura/readability/bs4/pypdf, r.jina.ai)
        ->  the search snippet (flagged method="excerpt").
    Batches are independent, so a slow batch never blocks the others, and `extract_iter` yields
    each batch as soon as it is done so the caller can start judging pages while others are
    still being fetched.

    Disk cache (`cache/pages/<sha1(normalized url)>.json`) stores the extracted text per URL, so
    later rounds, rewritten queries and later eval runs reuse it without a network call.
    """
    name = "chained"

    def __init__(self, max_chars=12000, batch=5, concurrency=8, hedge_s=6.0, cache_dir="cache/pages"):
        import threading
        self.max_chars, self.batch, self.concurrency, self.hedge_s = max_chars, batch, concurrency, hedge_s
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.tavily = TavilyExtractor(max_chars) if os.environ.get("TAVILY_API_KEY") else None
        self.parallel = ParallelExtractor(max_chars) if os.environ.get("PARALLEL_API_KEY") else None
        self.http = HttpExtractor(max_chars)
        self._lock = threading.Lock()

    # ---- disk cache
    def is_cached(self, url):
        return self._cpath(url).exists()

    def _cpath(self, url):
        return self.cache_dir / (hashlib.sha1(normalize_url(url).encode()).hexdigest() + ".json")

    def _cache_get(self, url):
        p = self._cpath(url)
        if p.exists():
            try:
                d = json.loads(p.read_text())
                return Page(url=url, text=d["text"], title=d.get("title", ""), method=d["method"] + "+cache")
            except Exception:
                return None
        return None

    def _cache_put(self, p: Page):
        if p.ok and p.method != "excerpt":
            tmp = self._cpath(p.url).with_suffix(".tmp")
            tmp.write_text(json.dumps({"url": p.url, "text": p.text, "title": p.title, "method": p.method}))
            tmp.replace(self._cpath(p.url))

    def _apply(self, pages, api, urls, label):
        try:
            got = api.extract_batch(urls)
        except Exception as e:
            got = {}
        for u in urls:
            p = got.get(u)
            if p and p.ok:
                p.fail_reasons = pages[u].fail_reasons + p.fail_reasons
                pages[u] = p
            else:
                pages[u].fail_reasons += (p.fail_reasons if p else [f"{label}_error"])

    # ---- chain for one batch
    def _chain(self, urls, fallback_text):
        pages = {u: Page(url=u) for u in urls}
        apis = [a for a in (self.parallel, self.tavily) if a is not None and not a.unavailable]
        primary, secondary = (apis[0] if apis else None), (apis[1] if len(apis) > 1 else None)
        if primary and secondary:
            # hedged request: start the primary; if it has not answered within hedge_s, ALSO start
            # the secondary and use whichever finishes first with usable text (per URL)
            ex = ThreadPoolExecutor(2)
            fp = ex.submit(primary.extract_batch, urls)
            try:
                got = fp.result(timeout=self.hedge_s)
            except Exception:
                got = None
            if got is not None and all(got[u].ok for u in urls):
                for u in urls:
                    pages[u] = got[u]
            else:
                fs = ex.submit(secondary.extract_batch, urls)
                results = {}
                order = [(fp, primary.name)] + [(fs, secondary.name)]
                try:
                    for f in as_completed([fp, fs], timeout=primary.timeout):
                        name = dict((id(x), n) for x, n in order)[id(f)]
                        try:
                            results[name] = f.result()
                        except Exception:
                            results[name] = {}
                        if all((results.get(primary.name, {}).get(u) and results[primary.name][u].ok) or
                               (results.get(secondary.name, {}).get(u) and results[secondary.name][u].ok)
                               for u in urls):
                            break
                except Exception:
                    pass
                for u in urls:
                    a = results.get(primary.name, {}).get(u)
                    b = results.get(secondary.name, {}).get(u)
                    pick = a if (a and a.ok) else (b if (b and b.ok) else (a or b))
                    if pick:
                        if not pick.ok:
                            pick.fail_reasons = (a.fail_reasons if a else []) + (b.fail_reasons if b else [])
                        pages[u] = pick
            ex.shutdown(wait=False)
        elif primary:
            self._apply(pages, primary, urls, primary.name)
        missing = [u for u in urls if not pages[u].ok]
        if missing:
            for u, p in self.http.extract(missing, fallback_text).items():
                p.fail_reasons = pages[u].fail_reasons + p.fail_reasons
                pages[u] = p
        for u in urls:
            p = pages[u]
            if not p.ok:
                ex_txt = (fallback_text or {}).get(u, "")
                if ex_txt:
                    p.text, p.method = ex_txt, "excerpt"
                else:
                    p.method = "failed"
            else:
                self._cache_put(p)
        return _truncate(pages, self.max_chars)

    def extract_iter(self, urls, fallback_text=None):
        """Yield (batch_urls, {url: Page}) as each batch completes."""
        urls = list(dict.fromkeys(urls))
        ready, todo = {}, []
        for u in urls:
            c = self._cache_get(u)
            if c:
                ready[u] = c
            else:
                todo.append(u)
        if ready:
            yield list(ready), _truncate(ready, self.max_chars)
        batches = [todo[i:i + self.batch] for i in range(0, len(todo), self.batch)]
        if not batches:
            return
        ex = ThreadPoolExecutor(min(self.concurrency, len(batches)))
        futs = [ex.submit(self._chain, b, fallback_text) for b in batches]
        try:
            for f in as_completed(futs):
                pages = f.result()
                yield list(pages), pages
        finally:
            ex.shutdown(wait=False)

    def extract(self, urls, fallback_text=None):
        out = {}
        for _, pages in self.extract_iter(urls, fallback_text):
            out.update(pages)
        return out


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
    """Default: chain Parallel -> Tavily -> DuckDuckGo (Parallel first: Tavily's plan ran out of
    credits, and a quota error falls through automatically). SEARCH_PROVIDER=<name> pins one."""
    name = name or os.environ.get("SEARCH_PROVIDER")
    single = {"tavily": TavilyProvider, "parallel": ParallelProvider, "duckduckgo": DuckDuckGoProvider}
    if name in single:
        return single[name]()
    chain = [ParallelProvider() if os.environ.get("PARALLEL_API_KEY") else None,
             TavilyProvider() if os.environ.get("TAVILY_API_KEY") else None,
             DuckDuckGoProvider()]
    chain = [p for p in chain if p is not None]
    return chain[0] if len(chain) == 1 else FallbackSearchProvider(chain)


def auto_extractor(name=None, max_chars=12000) -> ContentExtractor:
    name = name or os.environ.get("EXTRACTOR")
    if name == "tavily_extract":
        return TavilyExtractor(max_chars)
    if name == "parallel_extract":
        return ParallelExtractor(max_chars)
    if name == "http":
        return HttpExtractor(max_chars)
    return ChainedExtractor(max_chars)   # default: Parallel -> hedged Tavily -> HTTP chain -> snippet
