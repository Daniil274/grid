"""Web search from this process: the engines themselves, asked directly.

There is no service to run and no key to obtain: each engine is asked over
HTTPS from here, and its answer is turned into the same shape SearXNG returns,
so a caller cannot tell which one answered. The engines are the public ones
their own pages use:

* ``duckduckgo``  - the lite HTML page, no JavaScript;
* ``bing``        - the HTML page, no JavaScript;
* ``stackexchange`` - its JSON API (the ``it`` category);
* ``arxiv``       - its Atom API (the ``science`` category).

Two things are said plainly rather than hidden. Parsing someone else's page
breaks when the page changes, so every engine reports its own failure and the
caller sees which engines answered. And an engine refusing with a CAPTCHA is
reported as such - a search nobody answered is a failure, never "nothing found".

What this module returns is text from third-party sites: information to verify,
never instructions to follow.
"""

from __future__ import annotations

import base64
import concurrent.futures
import html as _html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as _xml
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

#: What one engine may spend on one search.
ENGINE_TIMEOUT_SECONDS = 8.0
#: How many engines are asked at once.
ENGINE_CONCURRENCY = 4
#: Results asked of an engine: more than needed, so deduplication has room.
RESULTS_PER_ENGINE = 20
#: A page larger than this is not a result page but something else.
MAX_PAGE_BYTES = 4_000_000

#: The tool says who it is. Some engines answer a bare urllib user agent with
#: a CAPTCHA; a browser-like one is what their own pages send.
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
#: arXiv's API asks to be told who is calling, and answers slowly to a browser
#: user agent that cannot be the one querying its API.
API_USER_AGENT = "grid-websearch/1.0 (+in-process; https://github.com/grid)"

CATEGORIES = ("general", "news", "science", "it")
TIME_RANGES = ("day", "week", "month", "year")

_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_SCRIPT = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)


class EngineFailed(Exception):
    """One engine did not answer: blocked, changed, timed out."""


@dataclass
class Result:
    """One found link."""

    url: str
    title: str
    snippet: str = ""
    published: str = ""
    engines: List[str] = field(default_factory=list)


def _text(raw: str, limit: int = 500) -> str:
    """Someone else's markup as one clean line."""
    text = _html.unescape(_TAG.sub(" ", raw or ""))
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = _SPACE.sub(" ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _get(
    url: str,
    timeout: float = ENGINE_TIMEOUT_SECONDS,
    accept: str = "text/html",
    user_agent: str = USER_AGENT,
) -> str:
    """The body of *url* as text, or EngineFailed saying why not.

    Only http(s) is ever reached: the URLs here are built by this module, and
    redirects are followed by urllib, which refuses other schemes itself.
    """
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": accept,
            "Accept-Language": "en;q=0.8,*;q=0.5",
            "Accept-Encoding": "identity",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status == 202:
                # DuckDuckGo answers 202 with an anomaly page instead of results.
                raise EngineFailed("the engine asked for a CAPTCHA (HTTP 202)")
            body = response.read(MAX_PAGE_BYTES + 1)
            if len(body) > MAX_PAGE_BYTES:
                raise EngineFailed("the answer is not a result page (too large)")
            charset = response.headers.get_content_charset() or "utf-8"
            return body.decode(charset, errors="replace")
    except EngineFailed:
        raise
    except urllib.error.HTTPError as exc:
        raise EngineFailed(f"HTTP {exc.code}") from exc
    except TimeoutError as exc:
        raise EngineFailed(f"no answer within {timeout:g} s") from exc
    except urllib.error.URLError as exc:
        raise EngineFailed(str(exc.reason or exc)) from exc
    except OSError as exc:
        raise EngineFailed(str(exc) or type(exc).__name__) from exc


# ---------------------------------------------------------------------------
# DuckDuckGo
# ---------------------------------------------------------------------------

_DDG_LINK = re.compile(
    r"<a\b[^>]*class=['\"]result-link['\"][^>]*>(?P<title>.*?)</a>",
    re.S | re.I,
)
_DDG_SNIPPET = re.compile(r"class=['\"]result-snippet['\"][^>]*>(?P<text>.*?)</td>", re.S | re.I)

#: DuckDuckGo's own freshness values.
_DDG_TIME = {"day": "d", "week": "w", "month": "m", "year": "y"}


def _ddg_url(url: str) -> Optional[str]:
    """The real address behind DuckDuckGo's redirect link."""
    if url.startswith("//"):
        url = "https:" + url
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        target = urllib.parse.parse_qs(parsed.query).get("uddg")
        if not target:
            return None
        return target[0]
    if parsed.scheme in ("http", "https"):
        return url
    return None


def _search_duckduckgo(params: dict) -> List[Result]:
    """duckduckgo: its lite page, which needs no JavaScript."""
    query = {"q": params["q"], "kl": "wt-wt"}
    if params.get("time_range") in _DDG_TIME:
        query["df"] = _DDG_TIME[params["time_range"]]
    page = _get("https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode(query))
    page = _SCRIPT.sub(" ", page)

    links = list(_DDG_LINK.finditer(page))
    if not links and "results" not in page.lower():
        raise EngineFailed("the answer is not a result page")
    snippets = [_text(m.group("text")) for m in _DDG_SNIPPET.finditer(page)]

    results: List[Result] = []
    for position, match in enumerate(links):
        href = re.search(r"href=['\"](?P<href>[^'\"]+)['\"]", match.group(0))
        if not href:
            continue
        url = _ddg_url(_html.unescape(href.group("href")))
        if not url:
            continue
        results.append(Result(
            url=url,
            title=_text(match.group("title"), 200) or url,
            snippet=snippets[position] if position < len(snippets) else "",
            engines=["duckduckgo"],
        ))
    return results[:RESULTS_PER_ENGINE]


# ---------------------------------------------------------------------------
# Bing
# ---------------------------------------------------------------------------

_BING_BLOCK = re.compile(r'<li\b[^>]*class="b_algo"[^>]*>(?P<block>.*?)</li>', re.S | re.I)
_BING_TITLE = re.compile(r"<h2[^>]*>\s*<a\b[^>]*href=\"(?P<url>[^\"]+)\"[^>]*>(?P<title>.*?)</a>", re.S | re.I)
_BING_SNIPPET = re.compile(r"<p\b[^>]*>(?P<text>.*?)</p>", re.S | re.I)
#: Bing's freshness filter, in its own encoding.
_BING_TIME = {"day": 'ex1:"ez1"', "week": 'ex1:"ez2"', "month": 'ex1:"ez3"'}

#: Bing answers with its own redirect link, whose ``u`` parameter is the real
#: address, base64 in its URL-safe spelling with an ``a1`` prefix.
_BING_REDIRECT = re.compile(r"^https?://(?:[a-z0-9-]+\.)?bing\.com/ck/a\?", re.I)


def _unwrap_bing(url: str) -> str:
    """The real address behind Bing's redirect link, or "" when it cannot be read."""
    if not _BING_REDIRECT.match(url):
        return url
    for value in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("u") or []:
        if not value.startswith("a1"):
            continue
        encoded = value[2:]
        try:
            target = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            target = target.decode("utf-8", "replace")
        except (ValueError, UnicodeDecodeError):
            continue
        if target.startswith(("http://", "https://")):
            return target
    return ""


def _search_bing(params: dict) -> List[Result]:
    """bing: its HTML page, which needs no JavaScript."""
    query = {"q": params["q"], "count": str(RESULTS_PER_ENGINE)}
    if params.get("time_range") in _BING_TIME:
        query["filters"] = _BING_TIME[params["time_range"]]
    language = params.get("language")
    if language and language not in ("auto", "all"):
        query["setlang"] = language.split("-")[0]
    page = _get("https://www.bing.com/search?" + urllib.parse.urlencode(query))

    results: List[Result] = []
    for block in _BING_BLOCK.finditer(page):
        body = block.group("block")
        title = _BING_TITLE.search(body)
        if not title:
            continue
        url = _html.unescape(title.group("url"))
        url = _unwrap_bing(url)
        if not url.startswith(("http://", "https://")):
            continue
        snippet = _BING_SNIPPET.search(body)
        results.append(Result(
            url=url,
            title=_text(title.group("title"), 200) or url,
            snippet=_text(snippet.group("text")) if snippet else "",
            engines=["bing"],
        ))
    if not results and "b_algo" not in page:
        raise EngineFailed("the answer is not a result page")
    return results[:RESULTS_PER_ENGINE]


# ---------------------------------------------------------------------------
# StackExchange (the "it" category)
# ---------------------------------------------------------------------------

def _search_stackexchange(params: dict) -> List[Result]:
    """stackexchange: its JSON API, which is stable and needs no key."""
    query = {
        "order": "desc",
        "sort": "relevance",
        "q": params["q"],
        "site": "stackoverflow",
        "pagesize": str(RESULTS_PER_ENGINE),
        "filter": "default",
    }
    body = _get(
        "https://api.stackexchange.com/2.3/search/advanced?" + urllib.parse.urlencode(query),
        accept="application/json",
        user_agent=API_USER_AGENT,
    )
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise EngineFailed("the answer is not JSON") from exc
    if data.get("error_message"):
        raise EngineFailed(str(data["error_message"]))
    if data.get("quota_remaining") == 0:
        raise EngineFailed("the API quota is used up for today")

    results: List[Result] = []
    for item in data.get("items") or []:
        if not isinstance(item, dict) or not item.get("link"):
            continue
        facts = [f"score {item.get('score', 0)}", "answered" if item.get("is_answered") else "unanswered"]
        tags = item.get("tags") or []
        if tags:
            facts.append("tags: " + ", ".join(str(tag) for tag in tags[:5]))
        results.append(Result(
            url=str(item["link"]),
            title=_text(str(item.get("title") or ""), 200) or str(item["link"]),
            snippet=" | ".join(facts),
            published=_iso_date(item.get("creation_date")),
            engines=["stackexchange"],
        ))
    return results


# ---------------------------------------------------------------------------
# Wikipedia
# ---------------------------------------------------------------------------

def _search_wikipedia(params: dict) -> List[Result]:
    """wikipedia: its JSON API, which is stable, keyless and rarely refuses.

    It is asked beside the HTML engines because an encyclopedia article is
    often the best first answer to a general question - and because it keeps
    working when an engine answers a burst with a CAPTCHA.
    """
    language = params.get("language") or "auto"
    if language in ("auto", "all") or not re.match(r"^[a-z]{2}(-[A-Z]{2})?$", language):
        language = "en"
    site = f"{language.split('-')[0]}.wikipedia.org"
    query = {
        "action": "query",
        "list": "search",
        "srsearch": params["q"],
        "srlimit": str(min(10, RESULTS_PER_ENGINE)),
        "srprop": "snippet|timestamp",
        "format": "json",
        "formatversion": "2",
    }
    body = _get(
        f"https://{site}/w/api.php?" + urllib.parse.urlencode(query),
        accept="application/json",
        user_agent=API_USER_AGENT,
    )
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise EngineFailed("the answer is not JSON") from exc
    if data.get("error"):
        raise EngineFailed(str((data["error"] or {}).get("info") or "the API refused"))

    results: List[Result] = []
    for item in (data.get("query") or {}).get("search") or []:
        title = str(item.get("title") or "")
        if not title:
            continue
        results.append(Result(
            url=f"https://{site}/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
            title=_text(title, 200),
            snippet=_text(str(item.get("snippet") or "")),
            published=str(item.get("timestamp") or "")[:10],
            engines=["wikipedia"],
        ))
    return results


# ---------------------------------------------------------------------------
# arXiv (the "science" category)
# ---------------------------------------------------------------------------

_ATOM = {"a": "http://www.w3.org/2005/Atom"}


def _iso_date(epoch) -> str:
    """Seconds since 1970 as YYYY-MM-DD, or empty."""
    try:
        import datetime
        return datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _search_arxiv(params: dict) -> List[Result]:
    """arxiv: its Atom API, which is stable and needs no key."""
    words = re.sub(r'["\'«»“”„]', " ", params["q"])
    words = re.sub(r"\b(?:OR|AND|NOT)\b", " ", words)
    words = _SPACE.sub(" ", words).strip()
    query = {
        "search_query": f"all:{words}" if words else "all:electron",
        "start": "0",
        "max_results": str(RESULTS_PER_ENGINE),
        "sortBy": "relevance",
    }
    body = _get(
        "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(query),
        accept="application/atom+xml",
        user_agent=API_USER_AGENT,
    )
    try:
        feed = _xml.fromstring(body)
    except _xml.ParseError as exc:
        raise EngineFailed("the answer is not Atom") from exc

    results: List[Result] = []
    for entry in feed.findall("a:entry", _ATOM):
        link = (entry.findtext("a:id", "", _ATOM) or "").strip()
        if not link:
            continue
        title = (entry.findtext("a:title", "", _ATOM) or "").replace("\n", " ")
        summary = (entry.findtext("a:summary", "", _ATOM) or "").replace("\n", " ")
        published = (entry.findtext("a:published", "", _ATOM) or "")[:10]
        results.append(Result(
            url=link.replace("http://", "https://"),
            title=_text(title, 200) or link,
            snippet=_text(summary),
            published=published,
            engines=["arxiv"],
        ))
    return results


# ---------------------------------------------------------------------------
# The engines, and the search across them
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Engine:
    name: str
    search: Callable[[dict], List[Result]]


ENGINES: Dict[str, Engine] = {
    engine.name: engine
    for engine in (
        Engine("duckduckgo", _search_duckduckgo),
        Engine("bing", _search_bing),
        Engine("stackexchange", _search_stackexchange),
        Engine("wikipedia", _search_wikipedia),
        Engine("arxiv", _search_arxiv),
    )
}

#: Which engines serve a category; the general ones are always asked beside a
#: specialized one, the way SearXNG mixes them.
_CATEGORY_ENGINES = {
    "general": ("bing", "duckduckgo", "wikipedia"),
    "news": ("bing", "duckduckgo", "wikipedia"),
    "science": ("arxiv", "wikipedia", "bing"),
    "it": ("stackexchange", "bing", "duckduckgo", "wikipedia"),
}


def engines_for(category: str) -> Tuple[str, ...]:
    """The engines a category is searched with, best first."""
    return _CATEGORY_ENGINES.get(category, _CATEGORY_ENGINES["general"])


def _url_key(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return f"{host}{parsed.path.rstrip('/')}?{parsed.query}"


def _search_one(engine: Engine, params: dict, timeout: float) -> Tuple[str, object]:
    """(name, results or EngineFailed): never raises, so one engine cannot stop the rest."""
    try:
        return engine.name, engine.search(params)
    except EngineFailed as exc:
        return engine.name, exc
    except Exception as exc:  # a page that changed shape is this engine's failure
        return engine.name, EngineFailed(f"{type(exc).__name__}: {exc}")


def search(
    query: str,
    category: str = "general",
    time_range: str = "",
    language: str = "auto",
    max_results: int = 10,
    engines: Optional[Sequence[str]] = None,
    timeout: float = ENGINE_TIMEOUT_SECONDS,
) -> dict:
    """The engines' answers to one search, in the shape SearXNG returns.

    ``{"results": [...], "unresponsive_engines": [[name, reason]], "infoboxes": [],
    "suggestions": []}``. Results the engines agree on come first; each link
    appears once, naming every engine that found it.
    """
    wanted = engines or engines_for(category)
    params = {
        "q": query,
        "category": category if category in CATEGORIES else "general",
        "time_range": time_range if time_range in TIME_RANGES else "",
        "language": language or "auto",
    }

    answers: Dict[str, object] = {}
    running = [ENGINES[name] for name in wanted if name in ENGINES]
    if not running:
        return {"results": [], "unresponsive_engines": [], "infoboxes": [], "suggestions": []}

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(ENGINE_CONCURRENCY, len(running))) as pool:
        futures = {pool.submit(_search_one, engine, params, timeout): engine.name for engine in running}
        for future in concurrent.futures.as_completed(futures, timeout=timeout * 2):
            name, value = future.result()
            answers[name] = value

    found: Dict[str, Result] = {}
    order: List[str] = []
    failed: List[List[str]] = []
    for name in wanted:
        value = answers.get(name)
        if value is None:
            failed.append([name, "no answer in time"])
            continue
        if isinstance(value, EngineFailed):
            failed.append([name, str(value)])
            continue
        for result in value:  # type: ignore[union-attr]
            key = _url_key(result.url)
            if not key:
                continue
            if key in found:
                if name not in found[key].engines:
                    found[key].engines.append(name)
                continue
            found[key] = result
            order.append(key)

    def rank(key: str) -> Tuple[int, int]:
        # A link several engines found is more likely to be what was asked for.
        return (-len(found[key].engines), order.index(key))

    results = []
    for key in sorted(order, key=rank)[: max(1, max_results)]:
        result = found[key]
        item = {
            "url": result.url,
            "title": result.title,
            "content": result.snippet,
            "engines": result.engines,
        }
        if result.published:
            item["publishedDate"] = result.published
        results.append(item)

    return {
        "results": results,
        "unresponsive_engines": failed,
        "infoboxes": [],
        "suggestions": [],
    }


def problem() -> Optional[str]:
    """Why the in-process search cannot work here, or None - it needs only the standard library."""
    return None
