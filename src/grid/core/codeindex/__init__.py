"""A code index that lives in this process: no npm, no Docker, no daemon.

``codegraph`` is an excellent index and a heavy dependency: an npm binary (or a
container) that has to exist on every device and be spawned per call. This
package answers the same questions - where a symbol is, who calls it, what
breaks - from a SQLite file built by Python itself.

What it is not: a replacement for a full multi-language resolver. Python is read
by its own parser, so symbols, nesting, signatures and calls are exact; other
languages are read by a scanner that finds definitions well and calls not at
all, and every answer from such a file is marked ``approximate``. The index says
what it does not know instead of guessing.

Usage::

    from core.codeindex import build, query, store

    report = build.build(".")                      # incremental
    with store.open_for(".") as connection:
        print(query.search(connection, "build"))

or as a program: ``python -m core.codeindex build|status|search``.
"""

from .indexer import Report, build, languages_present, supported_languages
from .store import INDEX_DIR, INDEX_NAME, index_path, is_indexed, open_for

__all__ = [
    "INDEX_DIR",
    "INDEX_NAME",
    "Report",
    "build",
    "index_path",
    "is_indexed",
    "languages_present",
    "open_for",
    "supported_languages",
]
