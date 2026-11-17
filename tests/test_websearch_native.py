"""The built-in search: each engine parsed from its own answer, and the merge of them.

No network: every engine's answer is a fixture handed to ``_get``, so these
tests say what the parsers do with a page of a known shape.
"""

import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import websearch  # noqa: E402


def fake_get(pages):
    """A _get that answers by the first key found in the URL, and records the URLs."""
    asked = []

    def _get(url, timeout=None, accept="text/html", user_agent=None):
        asked.append(url)
        for marker, answer in pages.items():
            if marker in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise websearch.EngineFailed(f"no fixture for {url}")

    return _get, asked


DDG_PAGE = """
<table><tr><td>1.</td><td>
<a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Fasyncio.html&amp;rut=abc" class='result-link'>asyncio — Asynchronous I/O</a>
</td></tr><tr><td class='result-snippet'>asyncio is a library to write <b>concurrent</b> code.</td></tr>
<tr><td>2.</td><td>
<a rel="nofollow" href="https://realpython.com/async-io-python/" class='result-link'>Async IO in Python</a>
</td></tr><tr><td class='result-snippet'>A complete walkthrough.</td></tr>
</table>
"""

BING_PAGE = """
<ol id="b_results">
<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?!&&p=1&amp;u=a1{encoded}&amp;ntb=1">Example
 Domain</a></h2><p class="b_lineclamp2">Illustrative examples.</p></li>
<li class="b_algo"><h2><a href="https://plain.example/page">Plain link</a></h2><p>Plain snippet.</p></li>
</ol>
"""

SE_JSON = json.dumps({
    "items": [
        {"title": "How does asyncio work?", "link": "https://stackoverflow.com/questions/1",
         "score": 42, "is_answered": True, "tags": ["python", "asyncio"], "creation_date": 1700000000},
        {"title": "No link here"},  # dropped: a result without a link is not a result
    ],
    "quota_remaining": 200,
})

ARXIV_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.00001v1</id>
    <title>Electron g factor
      measured</title>
    <summary>A measurement.</summary>
    <published>2024-01-02T00:00:00Z</published>
  </entry>
</feed>
"""

WIKI_JSON = json.dumps({"query": {"search": [
    {"title": "G-factor (physics)", "snippet": 'The <span class="searchmatch">g-factor</span> is', "timestamp": "2025-01-01T00:00:00Z"},
]}})


def test_duckduckgo_links_are_unwrapped_and_its_snippets_follow_in_order(monkeypatch):
    _get, _ = fake_get({"lite.duckduckgo.com": DDG_PAGE})
    monkeypatch.setattr(websearch, "_get", _get)

    results = websearch._search_duckduckgo({"q": "asyncio"})

    assert [r.url for r in results] == [
        "https://docs.python.org/3/library/asyncio.html",
        "https://realpython.com/async-io-python/",
    ]
    assert results[0].title == "asyncio — Asynchronous I/O"
    assert results[0].snippet == "asyncio is a library to write concurrent code."
    assert results[1].snippet == "A complete walkthrough."


def test_duckduckgo_asking_for_a_captcha_is_a_failure_not_an_empty_answer(monkeypatch):
    def _get(url, timeout=None, accept="text/html", user_agent=None):
        raise websearch.EngineFailed("the engine asked for a CAPTCHA (HTTP 202)")

    monkeypatch.setattr(websearch, "_get", _get)

    with pytest.raises(websearch.EngineFailed, match="CAPTCHA"):
        websearch._search_duckduckgo({"q": "x"})


def test_bing_redirect_links_are_decoded_to_the_real_address(monkeypatch):
    target = "https://example.com/a-page"
    encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    page = BING_PAGE.replace("{encoded}", encoded)
    _get, _ = fake_get({"bing.com/search": page})
    monkeypatch.setattr(websearch, "_get", _get)

    results = websearch._search_bing({"q": "example"})

    assert [r.url for r in results] == [target, "https://plain.example/page"]
    assert results[0].title == "Example Domain"  # the title's newline is folded
    assert results[0].snippet == "Illustrative examples."


def test_a_bing_redirect_that_cannot_be_decoded_is_left_out(monkeypatch):
    page = BING_PAGE.replace("{encoded}", "!!!not-base64!!!")
    _get, _ = fake_get({"bing.com/search": page})
    monkeypatch.setattr(websearch, "_get", _get)

    assert [r.url for r in websearch._search_bing({"q": "x"})] == ["https://plain.example/page"]


def test_stackexchange_results_carry_score_tags_and_a_date(monkeypatch):
    _get, _ = fake_get({"api.stackexchange.com": SE_JSON})
    monkeypatch.setattr(websearch, "_get", _get)

    results = websearch._search_stackexchange({"q": "asyncio"})

    assert len(results) == 1
    assert results[0].url == "https://stackoverflow.com/questions/1"
    assert "score 42" in results[0].snippet and "tags: python, asyncio" in results[0].snippet
    assert results[0].published == "2023-11-14"


def test_arxiv_entries_become_results_with_a_https_link(monkeypatch):
    _get, _ = fake_get({"export.arxiv.org": ARXIV_ATOM})
    monkeypatch.setattr(websearch, "_get", _get)

    results = websearch._search_arxiv({"q": "electron g factor"})

    assert results[0].url == "https://arxiv.org/abs/2401.00001v1"
    assert results[0].title == "Electron g factor measured"
    assert results[0].published == "2024-01-02"


def test_wikipedia_is_asked_in_the_language_of_the_search(monkeypatch):
    _get, asked = fake_get({"wikipedia.org": WIKI_JSON})
    monkeypatch.setattr(websearch, "_get", _get)

    results = websearch._search_wikipedia({"q": "g factor", "language": "de"})

    assert asked[0].startswith("https://de.wikipedia.org/")
    assert results[0].url == "https://de.wikipedia.org/wiki/G-factor_%28physics%29"
    assert results[0].title == "G-factor (physics)"
    assert "<span" not in results[0].snippet


def test_a_language_that_is_not_a_code_falls_back_to_english(monkeypatch):
    _get, asked = fake_get({"wikipedia.org": WIKI_JSON})
    monkeypatch.setattr(websearch, "_get", _get)

    websearch._search_wikipedia({"q": "x", "language": "../etc/passwd"})

    assert asked[0].startswith("https://en.wikipedia.org/")


def test_one_link_found_by_two_engines_is_one_result_naming_both(monkeypatch):
    def _get(url, timeout=None, accept="text/html", user_agent=None):
        if "bing.com" in url:
            return ('<li class="b_algo"><h2><a href="https://shared.example/page">Shared</a></h2>'
                    '<p>From Bing.</p></li>')
        if "wikipedia.org" in url:
            return json.dumps({"query": {"search": []}})
        raise websearch.EngineFailed("not asked")

    monkeypatch.setattr(websearch, "_get", _get)

    data = websearch.search("q", category="general", engines=("bing", "duckduckgo"))

    assert [item["url"] for item in data["results"]] == ["https://shared.example/page"]
    assert data["results"][0]["engines"] == ["bing"]
    assert ["duckduckgo", "not asked"] in data["unresponsive_engines"]


def test_a_link_two_engines_agree_on_ranks_before_one_only_one_found(monkeypatch):
    def _get(url, timeout=None, accept="text/html", user_agent=None):
        if "bing.com" in url:
            return ('<li class="b_algo"><h2><a href="https://only-bing.example/">Only Bing</a></h2><p>a</p></li>'
                    '<li class="b_algo"><h2><a href="https://both.example/">Both</a></h2><p>b</p></li>')
        if "duckduckgo.com" in url:
            return ('<a class="result-link" href="https://both.example/">Both</a>'
                    '<td class="result-snippet">b</td>')
        raise websearch.EngineFailed("not asked")

    monkeypatch.setattr(websearch, "_get", _get)

    data = websearch.search("q", category="general", engines=("bing", "duckduckgo"))
    urls = [item["url"] for item in data["results"]]

    assert urls == ["https://both.example/", "https://only-bing.example/"]
    assert data["results"][0]["engines"] == ["bing", "duckduckgo"]


def test_an_engine_that_raises_unexpectedly_is_reported_not_propagated(monkeypatch):
    def broken(params):
        raise ZeroDivisionError("a page of a shape nobody expected")

    monkeypatch.setitem(websearch.ENGINES, "broken", websearch.Engine("broken", broken))

    data = websearch.search("q", engines=("broken",))

    assert data["results"] == []
    assert data["unresponsive_engines"] == [["broken", "ZeroDivisionError: a page of a shape nobody expected"]]


def test_the_category_decides_which_engines_are_asked():
    assert websearch.engines_for("it")[0] == "stackexchange"
    assert websearch.engines_for("science")[0] == "arxiv"
    assert "duckduckgo" in websearch.engines_for("general")
    assert websearch.engines_for("nonsense") == websearch.engines_for("general")


def test_the_answer_has_the_shape_searxng_returns(monkeypatch):
    def _get(url, timeout=None, accept="text/html", user_agent=None):
        raise websearch.EngineFailed("down")

    monkeypatch.setattr(websearch, "_get", _get)

    data = websearch.search("q")

    assert set(data) == {"results", "unresponsive_engines", "infoboxes", "suggestions"}
    assert data["results"] == [] and data["unresponsive_engines"]


def test_third_party_text_is_one_line_without_markup():
    assert websearch._text("<b>bold</b>\n\ttext  here", 200) == "bold text here"
    assert websearch._text("x" * 50, 10).endswith("…")
    assert len(websearch._text("x" * 50, 10)) == 10


def test_the_in_process_search_needs_nothing_installed():
    assert websearch.problem() is None
