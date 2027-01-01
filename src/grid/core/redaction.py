"""A provider's error text with anything shaped like a credential removed.

A failure's reason is shown to people - in the chat's step, in the trace, in the
terminal error - and it quotes the provider, which sometimes echoes the key it
refused. The reason is the status and the words, never the secret: this module
strips the shapes a key or a token takes, so the same text can be published.
"""

from __future__ import annotations

import re
from typing import Any

#: A key or token a provider's error may echo back. A known prefix is matched
#: only at a token boundary, so a word that merely ends in ``sk-``
#: (``task-sk-…``) is left alone; a bearer token is replaced with its token, not
#: just with the word before it; and the keys of the vendors whose prefix is
#: their own (``gsk_``, ``AIza``) are named too.
_SECRET_IN_TEXT = re.compile(
    "|".join((
        r"(?<![A-Za-z0-9_\-])(?i:sk|gsk)[-_][A-Za-z0-9_\-]{8,}",
        r"(?<![A-Za-z0-9_\-])AIza[A-Za-z0-9_\-]{16,}",
        r"(?i:\bbearer\s+)[A-Za-z0-9._\-+/=]{8,}",
        r"(?i:\b(?:api[_\-]?key|authorization|access[_\-]?token)\b\s*[:=]\s*)"
        r"[\"']?[^\s\"',}]{8,}",
        r"(?i:\btoken\b\s*[:=]\s*)[\"']?[^\s\"',}]{8,}",
    ))
)


def redacted(text: Any) -> str:
    """*text* with anything shaped like a credential replaced by ``[redacted]``."""
    return _SECRET_IN_TEXT.sub("[redacted]", str(text))
