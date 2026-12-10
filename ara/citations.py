"""Citation anti-hallucination post-check.

The synthesizer only ever sees numbered notes `[n] fact` where n indexes a page we actually
fetched and judged relevant. After generation this validator:
  1. finds every citation marker ([3], [2, 5], [1-3]) in the body and drops numbers that are not
     in the allowed set (a marker left with no valid number is removed);
  2. removes any bare URL in the body that is not one of the fetched pages;
  3. drops any model-written references section and rebuilds "## Sources" from the cited numbers
     only, so every listed URL is a fetched page.
It returns the repaired report plus counts, so a run that needed repair is visible in metrics.
"""
from __future__ import annotations
import re

CITE = re.compile(r"\[(\d+(?:\s*[-,–]\s*\d+)*)\]")
URL = re.compile(r"https?://[^\s\)\]>]+")
REF_HEADER = re.compile(r"^#{1,6}\s*(sources|references|citations|bibliography)\b.*$", re.I | re.M)


def _expand(group):
    nums = []
    for part in re.split(r"\s*,\s*", group):
        m = re.match(r"(\d+)\s*[-–]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            nums += list(range(a, b + 1)) if 0 < b - a < 50 else [a, b]
        elif part.strip().isdigit():
            nums.append(int(part))
    return nums


def validate_and_repair(body: str, sources: dict[int, tuple[str, str]]):
    """sources: {n: (url, title)} for fetched pages. Returns (report_md, stats)."""
    allowed = set(sources)
    allowed_urls = {u.rstrip("/") for u, _ in sources.values()}
    stats = {"illegal_citations": 0, "illegal_urls": 0, "cited": set()}

    m = REF_HEADER.search(body)
    if m:  # the reference list is ours to build
        body = body[: m.start()].rstrip()

    def fix(mm):
        nums = _expand(mm.group(1))
        ok = [n for n in nums if n in allowed]
        stats["illegal_citations"] += len(nums) - len(ok)
        stats["cited"].update(ok)
        return "[" + ", ".join(str(n) for n in dict.fromkeys(ok)) + "]" if ok else ""
    body = CITE.sub(fix, body)

    def fix_url(mm):
        if mm.group(0).rstrip("/.,;") in allowed_urls:
            return mm.group(0)
        stats["illegal_urls"] += 1
        return ""
    body = URL.sub(fix_url, body)
    body = re.sub(r"[ \t]+([.,;:])", r"\1", body)

    cited = sorted(stats["cited"])
    refs = "\n".join(f"[{n}] {sources[n][1] or sources[n][0]} - {sources[n][0]}" for n in cited)
    report = body.rstrip() + "\n\n## Sources\n" + (refs or "(no citations)") + "\n"
    stats["cited"] = cited
    return report, stats


def check_report(report: str, fetched_urls) -> list[str]:
    """Strict check used by tests/eval: every [n] resolves to a listed source and every listed
    URL is a fetched page. Returns a list of violations (empty = clean)."""
    fetched = {u.rstrip("/") for u in fetched_urls}
    body, _, refs = report.partition("\n## Sources\n")
    listed = {int(n): u.rstrip("/") for n, u in re.findall(r"^\[(\d+)\] .* - (https?://\S+)$", refs, re.M)}
    bad = []
    for g in CITE.findall(body):
        bad += [f"citation [{n}] not in sources" for n in _expand(g) if n not in listed]
    bad += [f"listed URL not fetched: {u}" for u in listed.values() if u not in fetched]
    return bad
