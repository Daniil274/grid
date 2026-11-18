"""Published chats: a snapshot a link opens, and nothing else.

A shared chat is a copy, made when its owner publishes it. The copy holds the
title and the messages - never the live ``ContextManager`` - so a link cannot
be continued, cannot reach an agent, the workspace or the tools, and shows
exactly what was shared even after the chat goes on. Re-sharing updates the
copy deliberately (``refresh``); stopping the share removes the file, and the
link answers 404 from then on.

Each share is one JSON file named by its token in the server's shares
directory. ``token`` is 32 random bytes in URL-safe base64: long enough that a
link cannot be guessed, and the only thing a public request presents.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

#: A token as it may appear in a path: URL-safe base64, never a path segment.
TOKEN = re.compile(r"^[A-Za-z0-9_-]{24,64}$")

#: A share file this store owns; anything else in the directory is left alone.
SHARE_FILE = re.compile(r"^[A-Za-z0-9_-]{24,64}\.json$")


class ShareError(Exception):
    """A share could not be made or read; the message is for the user."""


@dataclass(frozen=True)
class Share:
    token: str
    user_id: str
    context_id: str
    created_at: str
    updated_at: str
    document: dict[str, Any]

    @property
    def path(self) -> str:
        return f"/s/{self.token}"

    def public(self) -> dict[str, Any]:
        """The owner's view of their share: where it is and when it was made."""
        return {
            "shared": True,
            "token": self.token,
            "path": self.path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "title": self.document.get("title") or "Chat",
            "message_count": len(self.document.get("messages") or ()),
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read(path: Path) -> Optional[Share]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token = str(data.get("token") or path.stem)
    if not TOKEN.match(token):
        return None
    document = data.get("document")
    if not isinstance(document, dict):
        return None
    return Share(
        token=token,
        user_id=str(data.get("user_id") or ""),
        context_id=str(data.get("context_id") or ""),
        created_at=str(data.get("created_at") or ""),
        updated_at=str(data.get("updated_at") or ""),
        document=document,
    )


class ShareStore:
    """The server's published chats, one file per link."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    # -- reading ---------------------------------------------------------
    def _files(self) -> Iterator[Path]:
        try:
            entries = list(self.directory.iterdir())
        except OSError:
            return iter(())
        return (entry for entry in entries if SHARE_FILE.match(entry.name))

    def shares(self) -> list[Share]:
        found = [share for share in map(_read, self._files()) if share is not None]
        found.sort(key=lambda share: share.updated_at, reverse=True)
        return found

    def get(self, token: str) -> Optional[Share]:
        """The share a public link names, or None for an unknown or revoked one."""
        if not isinstance(token, str) or not TOKEN.match(token):
            return None
        return _read(self.directory / f"{token}.json")

    def find(self, user_id: str, context_id: str) -> Optional[Share]:
        for share in self.shares():
            if share.user_id == user_id and share.context_id == context_id:
                return share
        return None

    def state(self, user_id: str, context_id: str) -> dict[str, Any]:
        share = self.find(user_id, context_id)
        return share.public() if share is not None else {"shared": False}

    # -- writing ---------------------------------------------------------
    def publish(
        self, user_id: str, context_id: str, document: dict[str, Any], *, refresh: bool = False
    ) -> Share:
        """Publish *document*, or return the existing link for this chat.

        ``refresh`` rewrites a link the chat already has with the current
        messages; without it a second Publish is the same link, unchanged.
        """
        with self._lock:
            existing = self.find(user_id, context_id)
            if existing is not None and not refresh:
                return existing
            token = existing.token if existing is not None else secrets.token_urlsafe(24)
            now = _now()
            share = Share(
                token=token,
                user_id=user_id,
                context_id=context_id,
                created_at=existing.created_at if existing is not None else now,
                updated_at=now,
                document=document,
            )
            self._write(share)
            return share

    def _write(self, share: Share) -> None:
        payload = {
            "version": 1,
            "token": share.token,
            "user_id": share.user_id,
            "context_id": share.context_id,
            "created_at": share.created_at,
            "updated_at": share.updated_at,
            "document": share.document,
        }
        target = self.directory / f"{share.token}.json"
        temporary = target.with_name(f".{share.token}.{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, target)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise ShareError("The shared link could not be saved.") from exc

    def revoke(self, user_id: str, context_id: str) -> bool:
        """Stop sharing this chat. True when a link existed."""
        with self._lock:
            share = self.find(user_id, context_id)
            if share is None:
                return False
            try:
                (self.directory / f"{share.token}.json").unlink(missing_ok=True)
            except OSError as exc:
                raise ShareError("The shared link could not be removed.") from exc
            return True

    def remove_contexts(self, user_id: str, context_ids: Any) -> int:
        """Forget every link of the chats in *context_ids*; deleted chats go too."""
        wanted = set(context_ids)
        removed = 0
        with self._lock:
            for share in self.shares():
                if share.user_id != user_id or share.context_id not in wanted:
                    continue
                try:
                    (self.directory / f"{share.token}.json").unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
        return removed
