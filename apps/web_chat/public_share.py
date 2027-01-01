"""The public page of a shared chat: the chat's own interface, read-only.

The page is a shell. It loads the same stylesheets and the same message and
activity components as the chat (``web_chat/js/share.js``), and renders the
snapshot's messages with them - reasoning steps, tool calls and their results,
presented interfaces and all. What it does not have is the router, the
composer, the rail and every callback behind edit, delete, fork, continue and
send, so nothing on the page can act on the conversation.

Text reaches the page only through the client's Markdown renderer, which
escapes its input; the server-rendered part of the shell is the title and the
few labels around it. There is no session, no space and no route that turns a
share back into a conversation.
"""

from __future__ import annotations

import html
from typing import Any

#: The public page loads its own scripts and styles, the fonts the chat uses,
#: and nothing else. Inline styles are allowed because the chat's components
#: size bars and panels with style attributes; no inline script is.
CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

#: The chat's own stylesheets, in the chat's own order.
STYLESHEETS = (
    "tokens.css",
    "base.css",
    "layout.css",
    "chat.css",
    "reasoning.css",
    "settings.css",
    "voice.css",
    "review.css",
    "projects.css",
    "rail.css",
    "memory.css",
    "reference.css",
    "targets.css",
    "share.css",
)


def _stamp(value: str) -> str:
    from web_chat.files.export import readable_time

    return readable_time(value)


def _head(title: str, description: str = "") -> str:
    styles = "\n".join(
        f'  <link rel="stylesheet" href="/static/styles/{name}">' for name in STYLESHEETS
    )
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta name="color-scheme" content="dark light">\n'
        '<meta name="robots" content="noindex, nofollow">\n'
        f"<title>{html.escape(title)} · Grid</title>\n"
        f'<meta name="description" content="{html.escape(description)[:300]}">\n'
        f'<meta property="og:title" content="{html.escape(title)}">\n'
        f'<meta property="og:description" content="{html.escape(description)[:300]}">\n'
        '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">\n'
        '<link rel="icon" href="/static/favicon.ico" sizes="any">\n'
        '<link rel="preconnect" href="https://fonts.googleapis.com">\n'
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
        '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">\n'
        f"{styles}\n"
        "</head>\n<body>\n"
    )


def _clip(text: str, limit: int = 200) -> str:
    plain = " ".join((text or "").split())
    return plain[:limit] + ("…" if len(plain) > limit else "")


def _preview(record: dict[str, Any]) -> str:
    for message in record.get("messages") or ():
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = _clip(str(message.get("content") or ""))
        if text:
            return text
    return "A shared chat from Grid."


def share_page(record: dict[str, Any]) -> str:
    """The shell of one published chat; the messages are rendered by share.js."""
    title = str(record.get("title") or "Shared chat")
    preview = _preview(record)
    meta = " · ".join(
        part
        for part in (
            _stamp(str(record.get("created_at") or "")) if record.get("created_at") else "",
            str(record.get("agent") or ""),
            f"{len(record.get('messages') or ())} messages",
        )
        if part
    )
    return (
        _head(title, preview)
        + '<div class="app sharePage">\n'
        + '<main class="main">\n'
        + '<header class="topbar shareTop">\n'
        + '<a class="shareBrand" href="/" aria-label="Grid home">GRID</a>\n'
        + '<div class="shareTop__title">\n'
        + f'<h1 class="shareTop__name" id="share-title">{html.escape(title)}</h1>\n'
        + f'<p class="shareTop__meta" id="share-meta">{html.escape(meta)}</p>\n'
        + "</div>\n"
        + '<span class="shareTop__badge" title="This copy cannot be continued or changed">Read-only copy</span>\n'
        + '<button class="iconBtn iconBtn--sm shareTop__theme" id="theme-toggle" type="button" aria-label="Theme"></button>\n'
        + "</header>\n"
        + '<section class="chatScroll" id="chat-scroll" aria-label="Shared conversation">\n'
        + '<div class="welcome" id="share-welcome" hidden><h1>This chat is empty</h1>'
        + "<p>Its owner shared it before any message was written.</p></div>\n"
        + '<p class="shareLoading" id="share-loading" role="status">Loading the shared chat…</p>\n'
        + '<div class="shareError" id="share-error" role="alert" hidden>'
        + "<h1>This link is not available</h1>"
        + "<p>The chat was not shared, or its owner stopped sharing it. Ask them for a new link.</p>"
        + '<p><a href="/">Go to Grid</a></p></div>\n'
        + "</section>\n"
        + '<button class="jumpPill" id="jump-latest" type="button" data-icon="arrowDown" data-icon-size="14">Latest</button>\n'
        + "</main>\n</div>\n"
        + '<noscript><p class="shareNoScript">This shared chat needs JavaScript to show its '
        + "messages and the agent's tool calls.</p></noscript>\n"
        + '<script defer src="/static/js/lib/highlight.lib.js"></script>\n'
        + '<script defer src="/static/js/lib/highlight.extra.js"></script>\n'
        + '<script type="module" src="/static/js/share.js"></script>\n'
        + "</body>\n</html>\n"
    )


def missing_page() -> str:
    """The page of a link that never existed or whose share was stopped."""
    return (
        _head("Link not available")
        + '<main class="shareMissing">\n'
        + '<div class="shareMissing__sheet">\n'
        + '<span class="shareBrand">GRID</span>\n'
        + "<h1>This link is not available</h1>\n"
        + "<p>The chat was not shared, or its owner stopped sharing it. "
        + "Ask them for a new link.</p>\n"
        + '<p><a href="/">Go to Grid</a></p>\n'
        + "</div>\n</main>\n</body>\n</html>\n"
    )
