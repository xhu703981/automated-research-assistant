"""Offline tests: MockSearchProvider + MockExtractor + MockLLM + HashEmbedder. No network.

Run:  .venv/bin/python -m pytest -q
"""
import json, re

import pytest

from ara.citations import check_report, validate_and_repair
from ara.clients import Clients
from ara.config import Config
from ara.embedder import HashEmbedder
from ara.goal import GoalStatus
from ara.providers import MockExtractor, MockSearchProvider, SearchResult, normalize_url
from ara.runtime import run_goal

TOPIC = "What is the capital of Freedonia and who founded it?"

PAGES = {
    "https://wiki.example/freedonia": "Freedonia is a fictional country. The capital of Freedonia is Fredville. " * 20,
    "https://atlas.example/fredville": "Fredville, capital of Freedonia, was founded by Rufus Firefly in 1933. " * 20,
    "https://history.example/firefly": "Rufus Firefly founded Fredville in 1933 and became its first leader. " * 20,
    "https://cats.example/care": "How to groom a long-haired cat. Brush daily and trim claws. " * 20,
}


class MockLLM:
    """Deterministic stand-in for the generator + Jev judge.
    - plan: two sub-questions; rewrite: one new query per gap
    - extractor: relevant iff the passage mentions Freedonia/Fredville/Firefly
    - synthesizer: cites [1] and an illegal [99] plus a fake URL (the validator must strip them)
    - jev: relevance by keyword; verifier answered only if notes mention 'Firefly'
    """
    def __init__(self, answered=True):
        self.answered = answered
        self.calls = {"plan": 0, "rewrite": 0, "extract": 0, "synth": 0, "jev": 0}

    def chat(self, prompt, metrics=None, **kw):
        if "Break this research topic" in prompt:
            self.calls["plan"] += 1
            return json.dumps({"sub_questions": ["capital of Freedonia", "founder of Fredville"]})
        if "query rewriter" in prompt:
            self.calls["rewrite"] += 1
            gaps = re.findall(r"^(\w+(?:\.\w+)?): ", prompt.split("Gaps the verifier reported")[1], re.M)
            return json.dumps({"rewrites": [{"gap": g, "query": f"{g} freedonia retry {self.calls['rewrite']}"}
                                            for g in gaps]})
        if "reading one web page" in prompt:
            self.calls["extract"] += 1
            body = prompt.split("<<<")[1]
            rel = any(w in body for w in ("Freedonia", "Fredville", "Firefly"))
            return json.dumps({"is_relevant": rel, "reason": "mentions topic" if rel else "about cats",
                               "key_facts": [body.strip().split(". ")[0][:120]] if rel else []})
        if "structured research report" in prompt:
            self.calls["synth"] += 1
            return ("# Freedonia\n**Answer:** Fredville, founded by Rufus Firefly [1].\n## Summary\n"
                    "Fredville is the capital [1][2]. See also [99] and https://evil.example/fake.\n"
                    "## References\n[99] https://evil.example/fake\n")
        return "{}"

    def chat_json(self, prompt, metrics=None, default=None, **kw):
        return json.loads(self.chat(prompt, metrics))

    def jev(self, state, questions, metrics=None):
        self.calls["jev"] += 1
        out = {}
        for k, q in questions.items():
            if k.startswith("doc_"):
                txt = json.dumps(state["documents"][k])
                rel = any(w in txt for w in ("Freedonia", "Fredville", "Firefly"))
                out[k] = {"type": "score", "score": 1.9 if rel else 0.05}
            elif k == "answered":
                ok = self.answered and any("Firefly" in n for n in state["evidence_notes"])
                out[k] = {"type": "noul", "noul": 0.95 if ok else 0.1}
            elif k.startswith("cov_"):
                out[k] = {"type": "noul", "noul": 0.9 if state["evidence_notes"] else 0.1}
        return out




def make_clients(corpus, llm=None, pages=PAGES):
    return Clients(llm=llm or MockLLM(), provider=MockSearchProvider(corpus, default=[]),
                   extractor=MockExtractor(pages), embedder=HashEmbedder())


def R(url, title="", snippet=""):
    return SearchResult(url, title, snippet or PAGES.get(url, "")[:200])


CORPUS = {
    "capital": [R("https://wiki.example/freedonia"), R("https://cats.example/care"),
                R("https://atlas.example/fredville")],
    "founder": [R("https://history.example/firefly"), R("https://atlas.example/fredville"),
                R("https://cats.example/care")],
}


@pytest.mark.parametrize("filt", ["cosine+judge", "judge_only"])
def test_irrelevant_page_filtered(filt, tmp_path):
    res = run_goal(TOPIC, Config(filter=filt), make_clients(CORPUS), "factual", tmp_path / "t.jsonl")
    note_urls = {n["url"] for n in res["notes"]}
    assert "https://cats.example/care" not in note_urls
    assert "https://cats.example/care" not in json.dumps(res["sources"])
    trace = [json.loads(l) for l in open(tmp_path / "t.jsonl")]
    discarded = [e for e in trace if e["event"] == "discarded" and "cats" in e["url"]]
    assert discarded and all(e["reason"] for e in discarded)   # logged with a reason
    assert res["status"] == GoalStatus.COMPLETE.value


def test_duplicate_url_skipped(tmp_path):
    dup = {"capital": [R("https://wiki.example/freedonia"),
                       R("http://www.wiki.example/freedonia/?utm_source=x#history"),
                       R("https://atlas.example/fredville")],
           "founder": CORPUS["founder"]}
    clients = make_clients(dup)
    res = run_goal(TOPIC, Config(filter="judge_only"), clients, "factual", tmp_path / "t.jsonl")
    assert normalize_url("http://www.wiki.example/freedonia/?utm_source=x#history") == \
        normalize_url("https://wiki.example/freedonia")
    assert res["metrics"]["counters"]["duplicate_urls_skipped"] >= 1
    # the extractor is never asked for the same page twice, even across sub-questions
    fetched = [normalize_url(u) for u in clients.extractor.calls]
    assert len(fetched) == len(set(fetched))


def test_budget_reached_clean_stop(tmp_path):
    # verifier never satisfied -> the loop would keep going; a 2-page budget must stop it cleanly
    many = {"": [R(f"https://site{i}.example/freedonia", snippet="Freedonia Fredville") for i in range(10)]}
    pages = {f"https://site{i}.example/freedonia": "Freedonia capital Fredville. " * 30 for i in range(10)}
    clients = make_clients(many, llm=MockLLM(answered=False), pages=pages)
    cfg = Config(filter="judge_only", max_fetches=2, max_rounds=3)
    res = run_goal(TOPIC, cfg, clients, "factual", tmp_path / "t.jsonl")
    assert res["status"] == GoalStatus.BUDGET_LIMITED.value
    assert len(clients.extractor.calls) == 2
    assert res["rounds"] <= cfg.max_rounds and res["report"]          # still produced a report


def test_round_cap_clean_stop(tmp_path):
    clients = make_clients(CORPUS, llm=MockLLM(answered=False))
    res = run_goal(TOPIC, Config(max_rounds=3, stall_threshold=99), clients, "factual", tmp_path / "t.jsonl")
    assert res["status"] == GoalStatus.BACK_OFF_PAUSED.value and res["rounds"] == 3


def test_illegal_citation_blocked(tmp_path):
    res = run_goal(TOPIC, Config(), make_clients(CORPUS), "factual", tmp_path / "t.jsonl")
    rep = res["report"]
    assert "[99]" not in rep and "evil.example" not in rep
    assert check_report(rep, [s["url"] for s in res["sources"].values()]) == []
    assert res["metrics"]["counters"]["illegal_citations_removed"] >= 1


def test_validator_unit():
    srcs = {1: ("https://a.example/x", "A"), 2: ("https://b.example/y", "B")}
    body = "Claim one [1]. Claim two [2, 7]. Bad [5-6]. Link https://z.example/q here.\n## Sources\n[7] fake"
    rep, st = validate_and_repair(body, srcs)
    assert st["illegal_citations"] == 3 and st["illegal_urls"] == 1
    assert "[2]" in rep and "[5" not in rep and "z.example" not in rep and "[7]" not in rep
    assert check_report(rep, ["https://a.example/x", "https://b.example/y"]) == []
    assert check_report("x [3]\n\n## Sources\n[3] T - https://not-fetched.example\n", ["https://a.example"]) != []


def test_notes_ordered_by_jev_score(tmp_path):
    """Kept notes are ordered by the Jev relevance score (desc, stable), citation numbers follow."""
    from ara.filtering import Note, order_notes_by_score
    from ara.synthesizer import number_sources

    def N(fact, url, rel, seq):
        return Note(fact, url, url, "sq1", "sq1", relevance=rel, seq=seq)
    notes = [N("a1", "https://a", 1.2, 0), N("a2", "https://a", 1.2, 1), N("b", "https://b", 1.9, 2),
             N("c", "https://c", 1.5, 3), N("d", "https://d", 1.5, 4)]
    ordered = order_notes_by_score(notes)
    assert [n.fact for n in ordered] == ["b", "c", "d", "a1", "a2"]   # ties keep discovery order
    idx, _ = number_sources(ordered)
    assert idx == {"https://b": 1, "https://c": 2, "https://d": 3, "https://a": 4}

    # end to end: the score is stored on notes, logged in the trace, and the synthesizer sees it ordered
    seen = {}

    class L(MockLLM):
        def jev(self, state, questions, metrics=None):
            out = super().jev(state, questions, metrics)
            for k in out:
                if k.startswith("doc_") and "founded by Rufus" in json.dumps(state["documents"][k]):
                    out[k] = {"type": "score", "score": 1.2}      # still above the relevance bar
            return out

        def chat(self, prompt, metrics=None, **kw):
            if "structured research report" in prompt:
                seen["prompt"] = prompt
            return super().chat(prompt, metrics, **kw)

    res = run_goal(TOPIC, Config(filter="cosine+judge", order_by_score=True), make_clients(CORPUS, llm=L()), "factual",
                   tmp_path / "t.jsonl")
    scores = [n["relevance"] for n in res["notes"]]
    assert scores and all(s is not None for s in scores)
    assert scores == sorted(scores, reverse=True)
    atlas = [n for n in res["notes"] if "atlas" in n["url"]]
    assert atlas and all(n["relevance"] == 1.2 for n in atlas)
    srcs = list(res["sources"].values())
    assert "atlas" not in srcs[0]["url"]                      # [1] is the highest-scored page
    trace = [json.loads(l) for l in open(tmp_path / "t.jsonl")]
    assert any(e["event"] == "page_kept" and "jev_relevance" in e for e in trace)
    assert any(e["event"] == "notes_ordered" for e in trace)


def test_score_ordering_can_be_disabled(tmp_path):
    class L(MockLLM):
        def jev(self, state, questions, metrics=None):
            out = super().jev(state, questions, metrics)
            for k in out:
                if k.startswith("doc_") and "founded by Rufus" in json.dumps(state["documents"][k]):
                    out[k] = {"type": "score", "score": 1.2}
            return out
    on = run_goal(TOPIC, Config(filter="cosine+judge", order_by_score=True), make_clients(CORPUS, llm=L()),
                  "factual", tmp_path / "on.jsonl")
    off = run_goal(TOPIC, Config(filter="cosine+judge", order_by_score=False), make_clients(CORPUS, llm=L()),
                   "factual", tmp_path / "off.jsonl")
    assert [n["seq"] for n in on["notes"]] != sorted(n["seq"] for n in on["notes"])      # reordered
    assert [n["seq"] for n in off["notes"]] == sorted(n["seq"] for n in off["notes"])    # discovery order
    assert off["config"]["order_by_score"] is False
    assert Config().order_by_score is False   # default: discovery order


def test_citations_renumbered_contiguously():
    srcs = {1: ("https://a.example/x", "A"), 3: ("https://c.example/z", "C"), 5: ("https://e.example/w", "E"),
            7: ("https://g.example/v", "G")}
    body = "First [5]. Second [3, 5]. Range [3-5] and bad [99]. Third [1]."
    rep, st = validate_and_repair(body, srcs)
    text, _, refs = rep.partition("\n## Sources\n")
    assert "First [1]." in text and "Second [2, 1]." in text and "Third [3]." in text
    assert "[99]" not in rep
    listed = re.findall(r"^\[(\d+)\] .* - (https?://\S+)$", refs, re.M)
    assert listed == [("1", "https://e.example/w"), ("2", "https://c.example/z"), ("3", "https://a.example/x")]
    assert check_report(rep, [u for u, _ in srcs.values()]) == []
    assert st["cited"] == [1, 2, 3]


def test_search_chain_falls_back_on_quota_error(tmp_path):
    from ara.providers import FallbackSearchProvider, ProviderUnavailable

    class Quota:
        name = "parallel"
        calls = 0
        def search(self, q, n=20):
            Quota.calls += 1
            raise ProviderUnavailable("HTTP 432: plan usage limit", 432)

    class Ok:
        name = "duckduckgo"
        def search(self, q, n=20):
            return [R("https://wiki.example/freedonia"), R("https://atlas.example/fredville")]

    chain = FallbackSearchProvider([Quota(), None, Ok()])
    clients = Clients(llm=MockLLM(), provider=chain, extractor=MockExtractor(PAGES), embedder=HashEmbedder())
    res = run_goal(TOPIC, Config(filter="judge_only"), clients, "factual", tmp_path / "t.jsonl")
    assert res["report"] and chain.disabled == {"parallel"}
    assert Quota.calls == 1                       # disabled after the first quota error, not retried
    trace = [json.loads(l) for l in open(tmp_path / "t.jsonl")]
    fb = [e for e in trace if e["event"] == "search_fallback"]
    assert fb and fb[0]["provider"] == "parallel" and fb[0]["next"] == "duckduckgo"


def test_low_quality_relevant_page_dropped(tmp_path):
    """A relevant page whose Jev source-quality score is 0 (video/SEO/spam) is dropped as low_quality."""
    pages = dict(PAGES, **{"https://youtube.example/watch": "Freedonia Fredville founded by Rufus Firefly video. " * 20})
    corpus = {"capital": [R("https://wiki.example/freedonia"), R("https://youtube.example/watch")],
              "founder": [R("https://history.example/firefly"), R("https://en.wikipedia.example/fredville")]}
    pages["https://en.wikipedia.example/fredville"] = PAGES["https://atlas.example/fredville"]

    class L(MockLLM):
        def jev(self, state, questions, metrics=None):
            out = super().jev(state, questions, metrics)
            for k in list(questions):
                if k.startswith("qual_"):
                    url = state["sources"][k.replace("qual_", "doc_")]
                    out[k] = {"type": "score", "score": 0.1 if "youtube" in url else 1.9}
            return out

    res = run_goal(TOPIC, Config(filter="cosine+judge"), make_clients(corpus, llm=L(), pages=pages), "factual",
                   tmp_path / "t.jsonl")
    note_urls = {n["url"] for n in res["notes"]}
    assert "https://youtube.example/watch" not in note_urls
    assert any("wikipedia" in u for u in note_urls)
    trace = [json.loads(l) for l in open(tmp_path / "t.jsonl")]
    lq = [e for e in trace if e["event"] == "discarded" and e.get("reason") == "low_quality"]
    assert lq and all("youtube" in e["url"] and e["jev_relevance"] >= 1.0 for e in lq)
    kept = [e for e in trace if e["event"] == "page_kept"]
    assert kept and all("source_quality" in e for e in kept)


def test_saved_sources_match_report_numbering(tmp_path):
    """Regression: the `sources` returned/saved with a run must be the FINAL (renumbered) numbering, i.e.
    exactly the report's own Sources list. Once they diverged (graders and readers then looked up [n] in the
    wrong page: faithfulness looked 0.72 instead of 0.92)."""
    corpus = {"capital": [R("https://wiki.example/freedonia"), R("https://atlas.example/fredville")],
              "founder": [R("https://history.example/firefly")]}

    class L(MockLLM):
        def chat(self, prompt, metrics=None, **kw):
            if "structured research report" in prompt:      # cites notes out of order and skips [1]
                return "# T\n**Answer:** Fredville [3].\n## Summary\nFounded by Firefly [3][2].\n"
            return super().chat(prompt, metrics, **kw)

    res = run_goal(TOPIC, Config(filter="judge_only"), make_clients(corpus, llm=L()), "factual", tmp_path / "t.jsonl")
    _, _, refs = res["report"].partition("\n## Sources\n")
    listed = {int(n): u for n, u in re.findall(r"^\[(\d+)\] .* - (https?://\S+)$", refs, re.M)}
    assert listed and {int(k): v["url"] for k, v in res["sources"].items()} == listed
    assert sorted(listed) == list(range(1, len(listed) + 1))
