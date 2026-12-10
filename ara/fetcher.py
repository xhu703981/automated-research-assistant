"""Robust page fetcher: async, concurrent, retried, with a fallback extractor chain.

For each URL (all concurrently, bounded by a semaphore):
  1. httpx GET, browser-like headers, redirects followed, timeout, retries with exponential
     backoff on 429/5xx/network errors. Binary content types (images, video, zip...) are skipped.
  2. Extract text by content type:
       PDF  -> pypdf
       HTML -> trafilatura -> readability-lxml -> BeautifulSoup get_text (first one with enough text)
  3. If the direct fetch failed (403/blocked/timeout/JS shell) or extracted < MIN_CHARS:
       -> r.jina.ai reader service (renders JS, bypasses many bot walls)
       -> Parallel Extract API (full_content) as the last resort
       -> the search API's own excerpt for that URL (always available; flagged as `excerpt`)
Every result records `method` (which extractor produced the text) and, if a stage failed, the
reason, so the eval can report fetch success rate and failure reasons.
"""
from __future__ import annotations
import asyncio, io, os, re
from dataclasses import dataclass, field
import logging
import httpx
logging.getLogger("readability.readability").setLevel(logging.CRITICAL)

MIN_CHARS = 400
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
           "application/pdf;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9"}
BINARY = ("image/", "video/", "audio/", "application/zip", "application/octet-stream",
          "application/x-", "font/")
RETRY_STATUS = {429, 500, 502, 503, 504}


@dataclass
class Page:
    url: str
    text: str = ""
    title: str = ""
    method: str = ""            # direct_html:trafilatura | direct_pdf | jina | parallel_extract | excerpt | failed
    fail_reasons: list = field(default_factory=list)
    fetch_s: float = 0.0

    @property
    def ok(self):
        return len(self.text) >= MIN_CHARS


def _html_to_text(html: str) -> tuple[str, str]:
    import trafilatura
    t = trafilatura.extract(html, include_comments=False, include_tables=True, favor_recall=True) or ""
    if len(t) >= MIN_CHARS:
        return t, "trafilatura"
    try:
        from readability import Document
        from bs4 import BeautifulSoup
        doc = Document(html)
        r = BeautifulSoup(doc.summary(), "lxml").get_text("\n", strip=True)
        if len(r) >= MIN_CHARS:
            return r, "readability"
        b = BeautifulSoup(html, "lxml")
        for s in b(["script", "style", "nav", "footer", "header", "noscript"]):
            s.decompose()
        bt = re.sub(r"\n{3,}", "\n\n", b.get_text("\n", strip=True))
        if len(bt) >= MIN_CHARS:
            return bt, "bs4"
    except Exception:
        pass
    return t, "trafilatura"


def _pdf_to_text(data: bytes) -> str:
    from pypdf import PdfReader
    rd = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in rd.pages[:30])


async def _get(client, url, tries=2):
    last = None
    for i in range(tries):
        try:
            r = await client.get(url)
            if r.status_code in RETRY_STATUS and i < tries - 1:
                last = f"http_{r.status_code}"
                await asyncio.sleep(1.5 * 2 ** i)
                continue
            return r, None
        except (httpx.TimeoutException,) as e:
            last = "timeout"
        except httpx.HTTPError as e:
            last = f"net_{type(e).__name__}"
        await asyncio.sleep(1.0 * 2 ** i)
    return None, last


async def _direct(client, page: Page):
    r, err = await _get(client, page.url)
    if r is None:
        page.fail_reasons.append(err)
        return
    if r.status_code >= 400:
        page.fail_reasons.append(f"http_{r.status_code}")
        return
    ctype = r.headers.get("content-type", "").lower()
    if any(ctype.startswith(b) for b in BINARY) and "pdf" not in ctype:
        page.fail_reasons.append(f"binary:{ctype.split(';')[0]}")
        return
    try:
        if "pdf" in ctype or page.url.lower().endswith(".pdf"):
            page.text, page.method = _pdf_to_text(r.content), "direct_pdf"
        else:
            txt, how = await asyncio.to_thread(_html_to_text, r.text)
            page.text, page.method = txt, f"direct_html:{how}"
    except Exception as e:
        page.fail_reasons.append(f"extract_{type(e).__name__}")
    if not page.ok:
        page.fail_reasons.append("too_short" if page.text else "empty_extract")


async def _jina(client, page: Page):
    r, err = await _get(client, "https://r.jina.ai/" + page.url, tries=1)
    if r is None or r.status_code >= 400:
        page.fail_reasons.append("jina_" + (err or f"http_{r.status_code}"))
        return
    txt = r.text
    m = re.search(r"Markdown Content:\s*", txt)
    txt = txt[m.end():] if m else txt
    if len(txt) >= MIN_CHARS:
        page.text, page.method = txt, "jina"
    else:
        page.fail_reasons.append("jina_too_short")


async def _parallel_extract(client, pages, timeout=20):
    key = os.environ.get("PARALLEL_API_KEY")
    if not key or not pages:
        return
    try:
        r = await client.post("https://api.parallel.ai/v1beta/extract", timeout=timeout,
                              headers={"x-api-key": key, "parallel-beta": "search-extract-2025-10-10"},
                              json={"urls": [p.url for p in pages], "excerpts": False, "full_content": True})
        by_url = {x["url"]: x for x in r.json().get("results", [])}
    except Exception as e:
        for p in pages:
            p.fail_reasons.append(f"parallel_extract_{type(e).__name__}")
        return
    for p in pages:
        txt = (by_url.get(p.url) or {}).get("full_content") or ""
        if len(txt) >= MIN_CHARS:
            p.text, p.method = txt, "parallel_extract"
        else:
            p.fail_reasons.append("parallel_extract_empty")


async def _fetch_all(urls, excerpts, concurrency, timeout, use_parallel=True):
    import time
    pages = {u: Page(url=u) for u in urls}
    sem = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency * 2)
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=timeout,
                                 limits=limits, http2=False) as client:
        async def one(p):
            async with sem:
                t = time.time()
                async def chain():
                    await _direct(client, p)
                    if not p.ok:
                        await _jina(client, p)
                try:   # ONE hard per-page deadline across direct fetch + reader fallback
                    await asyncio.wait_for(chain(), timeout * 1.5)
                except asyncio.TimeoutError:
                    p.fail_reasons.append("deadline")
                p.fetch_s = time.time() - t
        await asyncio.gather(*(one(p) for p in pages.values()))
        if use_parallel:
            await _parallel_extract(client, [p for p in pages.values() if not p.ok])
    for p in pages.values():
        if not p.ok:
            ex = excerpts.get(p.url, "")
            if ex:
                p.text, p.method = ex, "excerpt"
            else:
                p.method = "failed"
    return pages


def fetch_many(urls, excerpts=None, concurrency=16, timeout=10.0, use_parallel=True) -> dict:
    """Sync entry point (each worker thread gets its own event loop)."""
    urls = list(dict.fromkeys(urls))
    if not urls:
        return {}
    return asyncio.run(_fetch_all(urls, excerpts or {}, concurrency, timeout, use_parallel))
