"""The administrator's optional download origin (staging; off by default).

A deployment may put a second, faster path to the same files in front of the
existing nginx - the read-only BBR channel of ``deploy/bbr-ingress`` - and say
so here. The page learns it in exactly one way: a ``<meta>`` the server writes
into the files page when, and only when, an administrator configured an origin.

The value is never taken from a request, a query or a stored setting a sender
could name: it comes from the deployment's environment
(``GRID_DOWNLOAD_ORIGIN``), is checked to be a bare ``https`` origin of the
host:port form, and is refused - leaving the mode off - otherwise. With no
value the page is byte-for-byte the page it was before, and the ordinary
download is the one that runs; that is the state of every deployment that has
not opted in.

The client half is ``web_chat/js/files/download-origin.js``: it reads the tag,
and only the download route is ever moved to that origin. The downloader
(``js/files/transfer.js``) falls back to the standard origin by itself.
"""

from __future__ import annotations

import os
import re
from html import escape
from typing import Mapping, Optional
from urllib.parse import urlsplit

#: The tag the client reads (``DOWNLOAD_ORIGIN_META`` in the files page).
META_NAME = "grid-download-origin"

#: The deployment's setting. Unset - the default - keeps the mode off.
ENV_VAR = "GRID_DOWNLOAD_ORIGIN"

#: A bare authority: a host name or an IPv4/IPv6 literal, and an optional port.
_AUTHORITY = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")


def origin_from(value: Optional[str]) -> str:
    """``https://host[:port]`` for a configured value, or "" when it is not one.

    Only what a bare origin can be is accepted: ``https``, an authority, and
    nothing else. A path, a query, a fragment, credentials or a non-https
    scheme is refused rather than repaired - a value like that is a mistake,
    not an origin.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port  # raises ValueError on a bad port
    except ValueError:
        return ""
    if parts.scheme != "https" or not parts.hostname:
        return ""
    if port is not None and not 0 < port < 65536:
        return ""
    if parts.username or parts.password:
        return ""
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return ""
    if not _AUTHORITY.match(parts.netloc):
        return ""
    return f"https://{parts.netloc}"


def meta_tag(environ: Optional[Mapping[str, str]] = None) -> str:
    """The ``<meta>`` that turns the mode on, or "" while it is off."""
    source = os.environ if environ is None else environ
    origin = origin_from(source.get(ENV_VAR, ""))
    if not origin:
        return ""
    return f'<meta name="{META_NAME}" content="{escape(origin, quote=True)}">'


def with_meta(html: str, meta: str) -> str:
    """*html* with *meta* just before ``</head>``; unchanged when *meta* is empty."""
    if not meta:
        return html
    cut = html.lower().find("</head>")
    if cut == -1:
        return html
    return f"{html[:cut]}{meta}\n{html[cut:]}"
