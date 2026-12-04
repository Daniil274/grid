"""The public page of a shared project: a shell, and what it must never do.

A project link (``/p/{token}``) opens a page anyone may read and - when the
owner allowed it - upload into. The page itself is only a shell: it names the
project, its description, and the one token this visit is about, and loads two
files of this origin - ``static/styles/project-share.css`` and
``static/js/project-share.js``. Everything else (the file tree, the chats, the
join form, the resumable uploader) is drawn by that script from the public API
in :mod:`web_chat.project_share_api`.

The server-rendered part is escaped text and nothing else. There is no inline
script anywhere, so the page's CSP can say ``script-src 'self'`` and forbid
everything by default; ``form-action 'none'`` is safe because the join form is
submitted by the script, never by the browser's own form posting. The link is
``noindex``: a project shared with a few guests is not a page for a search
engine.

Nothing here turns a token back into a session: the page and its API answer
only what :class:`~web_chat.project_shares.ProjectShareStore` and the space of
the share's owner expose through the public routes.
"""

from __future__ import annotations

import html
from typing import Any

#: What the page may load: its own script and styles, images and media of this
#: origin (and blobs the script makes of the bytes it fetched). No inline
#: script, no foreign origin, no frames, no form posts.
CSP = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

#: The stylesheets of the portal: the shared design tokens, the base rules, and
#: the portal's own page.
STYLESHEETS = ("tokens.css", "base.css", "media-player.css", "project-share.css")

#: Headers every answer of the portal carries: the CSP, and a robot's "stay out".
TABLE_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Robots-Tag": "noindex, nofollow",
    # A revoked link must stop answering at once, at any cache on the way.
    "Cache-Control": "private, no-cache",
}


def _head(title: str, description: str = "") -> str:
    styles = "\n".join(
        f'  <link rel="stylesheet" href="/static/styles/{name}">' for name in STYLESHEETS
    )
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '  <meta name="color-scheme" content="dark light">\n'
        '  <meta name="robots" content="noindex, nofollow">\n'
        f"  <title>{html.escape(title)} · Grid</title>\n"
        f'  <meta name="description" content="{html.escape(description)[:300]}">\n'
        '  <link rel="icon" href="/static/favicon.svg" type="image/svg+xml">\n'
        '  <link rel="icon" href="/static/favicon.ico" sizes="any">\n'
        f"{styles}\n"
        "</head>\n"
    )


def _clip(text: str, limit: int = 300) -> str:
    plain = " ".join((text or "").split())
    return plain[:limit] + ("…" if len(plain) > limit else "")


def project_page(share: Any) -> str:
    """The shell of one published project.

    *share* is a :class:`~web_chat.project_shares.ProjectShare`; only its
    escaped title and description are drawn here. The token travels in a
    ``data-`` attribute, which the script reads - never in an inline script,
    which this page's CSP would refuse anyway.
    """
    title = str(getattr(share, "title", "") or "Project")
    description = _clip(str(getattr(share, "description", "") or ""))
    token = html.escape(str(getattr(share, "token", "")), quote=True)
    return (
        _head(title, description)
        + '<body class="portalBody">\n'
        + f'<div class="portal" id="portal" data-token="{token}">\n'
        + '  <header class="portalTop">\n'
        + '    <a class="portalBrand" href="/" aria-label="Grid">GRID</a>\n'
        + '    <div class="portalHeading">\n'
        + f'      <h1 class="portalTitle" id="project-title">{html.escape(title)}</h1>\n'
        + f'      <p class="portalDescription" id="project-description">{html.escape(description)}</p>\n'
        + "    </div>\n"
        + '    <span class="portalBadge" id="portal-mode" hidden></span>\n'
        + '    <span class="portalGuest" id="portal-guest" hidden></span>\n'
        + "  </header>\n"
        + '  <nav class="portalTabs" id="portal-tabs" role="tablist" aria-label="Project">\n'
        + '    <button class="portalTab" type="button" role="tab" data-tab="files" id="tab-files"'
        + ' aria-controls="panel-files" aria-selected="true">Files</button>\n'
        + '    <button class="portalTab" type="button" role="tab" data-tab="chats" id="tab-chats"'
        + ' aria-controls="panel-chats" aria-selected="false">Chats</button>\n'
        + '    <button class="portalTab" type="button" role="tab" data-tab="upload" id="tab-upload"'
        + ' aria-controls="panel-upload" aria-selected="false" hidden>Upload</button>\n'
        + "  </nav>\n"
        + '  <main class="portalMain">\n'
        + '    <p class="portalError" id="portal-error" role="alert" hidden></p>\n'
        + '    <section class="portalPanel" id="panel-files" role="tabpanel" aria-labelledby="tab-files">\n'
        + '      <div class="portalToolbar">\n'
        + '        <nav class="portalBreadcrumb" id="file-breadcrumb" aria-label="Path"></nav>\n'
        + '        <button class="portalButton portalButton--small" type="button" id="file-mkdir"'
        + ' hidden>New folder</button>\n'
        + "      </div>\n"
        + '      <p class="portalEmpty" id="files-empty" hidden>This project has no files yet.</p>\n'
        + '      <ul class="portalFiles" id="file-list"></ul>\n'
        + "    </section>\n"
        + '    <section class="portalPanel" id="panel-chats" role="tabpanel" aria-labelledby="tab-chats" hidden>\n'
        + '      <p class="portalEmpty" id="chats-empty" hidden>This project has no chats yet.</p>\n'
        + '      <ul class="portalChats" id="chat-list"></ul>\n'
        + '      <article class="portalThread" id="chat-thread" hidden>\n'
        + '        <header class="portalThreadTop">\n'
        + '          <button class="portalButton portalButton--ghost" type="button" id="chat-back">'
        + "← All chats</button>\n"
        + '          <h2 class="portalThreadTitle" id="chat-title"></h2>\n'
        + "        </header>\n"
        + '        <ol class="portalMessages" id="chat-messages"></ol>\n'
        + '        <form class="portalComposer" id="chat-form" hidden>\n'
        + '          <label class="portalLabel" for="chat-input">Your message</label>\n'
        + '          <textarea class="portalTextarea" id="chat-input" rows="3" maxlength="20000"></textarea>\n'
        + '          <button class="portalButton" type="submit" id="chat-send">Send</button>\n'
        + "        </form>\n"
        + "      </article>\n"
        + '      <form class="portalComposer" id="topic-form" hidden>\n'
        + '        <label class="portalLabel" for="topic-title">New topic</label>\n'
        + '        <input class="portalInput" id="topic-title" type="text" maxlength="200"'
        + ' placeholder="Topic title">\n'
        + '        <textarea class="portalTextarea" id="topic-message" rows="3" maxlength="20000"'
        + ' placeholder="First message"></textarea>\n'
        + '        <button class="portalButton" type="submit">Create topic</button>\n'
        + "      </form>\n"
        + "    </section>\n"
        + '    <section class="portalPanel" id="panel-upload" role="tabpanel" aria-labelledby="tab-upload" hidden>\n'
        + '      <form class="portalJoin" id="upload-gate" hidden>\n'
        + '        <h2 class="portalJoinTitle">Introduce yourself to upload files</h2>\n'
        + '        <label class="portalLabel" for="upload-name">Your name</label>\n'
        + '        <input class="portalInput" id="upload-name" type="text" maxlength="60" autocomplete="nickname">\n'
        + '        <label class="portalLabel" for="upload-code" id="upload-code-label">Invite code</label>\n'
        + '        <input class="portalInput" id="upload-code" type="password" maxlength="200"'
        + ' autocomplete="off" hidden>\n'
        + '        <button class="portalButton" type="submit">Join</button>\n'
        + "      </form>\n"
        + '      <div class="portalDrop" id="upload-drop" hidden>\n'
        + '        <p class="portalDropText">Drop files here or choose them from this computer.</p>\n'
        + '        <input class="portalFileInput" id="upload-input" type="file" multiple>\n'
        + '        <ul class="portalUploads" id="upload-list"></ul>\n'
        + "      </div>\n"
        + "    </section>\n"
        + '    <form class="portalJoin" id="join-form" hidden>\n'
        + '      <h2 class="portalJoinTitle">Join this project</h2>\n'
        + '      <p class="portalHint">Enter a name to read the chats and take part in them.</p>\n'
        + '      <label class="portalLabel" for="join-name">Your name</label>\n'
        + '      <input class="portalInput" id="join-name" type="text" maxlength="60" autocomplete="nickname">\n'
        + '      <label class="portalLabel" for="join-code" id="join-code-label">Invite code</label>\n'
        + '      <input class="portalInput" id="join-code" type="password" maxlength="200"'
        + ' autocomplete="off" hidden>\n'
        + '      <button class="portalButton" type="submit">Join</button>\n'
        + "    </form>\n"
        + "  </main>\n"
        + '  <p class="portalStatus" id="portal-status" role="status">Loading the project…</p>\n'
        + "</div>\n"
        + '<noscript><p class="portalNoScript">The project portal shows files and chats '
        + "through JavaScript. Enable it to open the project.</p></noscript>\n"
        + '<script type="module" src="/static/js/project-share.js"></script>\n'
        + "</body>\n</html>\n"
    )


def missing_page() -> str:
    """The page behind a link that never existed, expired, or was revoked."""
    return (
        _head("Link unavailable")
        + '<body class="portalBody">\n'
        + '<main class="portalMissing">\n'
        + '  <div class="portalMissingSheet">\n'
        + '    <span class="portalBrand">GRID</span>\n'
        + "    <h1>This link is unavailable</h1>\n"
        + "    <p>The project was never published, or the owner stopped sharing it. "
        + "Ask them for a new link.</p>\n"
        + '    <p><a href="/">Go to Grid</a></p>\n'
        + "  </div>\n"
        + "</main>\n</body>\n</html>\n"
    )
