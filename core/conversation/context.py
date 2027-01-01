"""
Advanced context management for Grid agents with memory and persistence.
"""

import atexit
import os
import re
import threading
import time
from typing import Callable, Iterable, Iterator, List, Dict, Optional, Any, Tuple, Union
from datetime import datetime
from threading import Lock
from contextlib import contextmanager
from contextvars import ContextVar, Token
import copy
import json
from collections import OrderedDict
from pathlib import Path
import uuid
from utils.logger import Logger

from core.interruption import (
    COMPACTED_TYPE,
    INTERRUPTED_TYPE,
    CallLedger,
    Interruption,
    StopReason,
    interruption_of,
    is_legacy_project_context_seed,
    is_resumable,
)
from schemas import ContextMessage, AgentExecution
from utils.exceptions import ContextError
from utils.image_utils import ImageUtils
from core.conversation.conversation_store import ConversationStore, KeyMissing, StoreError
from core.conversation.conversation_catalog import ContextCatalog, catalog_path
from core import revisions as revision_contracts
# Tracing is handled automatically by Agents SDK

logger = Logger.get_logger("context")

#: The parts of a conversation's JSON document, encoded and reused one by one.
_DOCUMENT_PARTS = ("conversation", "executions", "metadata")

#: How many written conversations keep their encoded parts in memory. The parts
#: save re-encoding an unchanged conversation on every tool call, and they are
#: only worth that for the few chats being worked on: a space of hundreds of
#: chats otherwise holds the encoded JSON of all of them, twice over.
MAX_ENCODED_PARTS = 2

#: Pause before a background save that failed is tried again, so a store that
#: keeps refusing (a full disk, say) cannot spin the saver thread.
SAVE_RETRY_PAUSE = 0.5

#: How many conversations stay parsed in memory, when the catalog is there to
#: read the rest back one at a time (core.conversation_catalog). A conversation
#: being worked on stays; one nobody touched for a while goes back to being a
#: row, so a space of hundreds of chats does not hold all of them in RAM.
MAX_HOT_CHATS = 24

#: How long an unused conversation may stay parsed. The least recently used go
#: first once MAX_HOT_CHATS is exceeded; this is the second reason to let a
#: conversation go - a chat opened this morning is not this afternoon's work.
HOT_CHAT_SECONDS = 15 * 60

#: How much of a chat's first user message the catalog keeps for its title.
CATALOG_PREVIEW_CHARS = 4000

#: Statuses of ``pending_agent_run`` while its turn has not ended.
ACTIVE_RUN_STATUSES = ("running", "retrying")
#: A turn that failed; before interruption records existed, nothing else was kept.

# The service footer legacy answers and agent-tool results end with: a trailing
# "Context ID: ctx-<hex>" line. It must never reach the model again; a context
# id a user typed into the dialogue is not a footer and stays.
CONTEXT_ID_FOOTER_RE = re.compile(r"\s*\nContext ID: ctx-[0-9a-fA-F]{8,}[ \t]*$")


#: What a session seeded from a compaction marker reads before the dialogue
#: that follows it: the summary is the user's record of the compacted part.
COMPACTED_SUMMARY_NOTE = (
    "[A summary of this conversation's context from before it was compacted;"
    " it replaces everything said before the messages that follow.]"
)

def strip_service_context_footer(text: str) -> str:
    """*text* without a trailing service ``Context ID: ctx-...`` footer line.

    Legacy answers were told to end with that line, so stored history may
    still carry it. Only a footer at the very end of the text is removed.
    """
    match = CONTEXT_ID_FOOTER_RE.search(text)
    return text[: match.start()].rstrip() if match else text


def _assistant_content_without_footer(role: str, content: Any) -> Any:
    """*content* of an assistant message with a legacy service footer removed."""
    if role != "assistant":
        return content
    if isinstance(content, str):
        return strip_service_context_footer(content)
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append({**part, "text": strip_service_context_footer(part["text"])})
            else:
                parts.append(part)
        return parts
    return content
FAILED_RUN_STATUS = "failed"


def is_tool_result(message: Any) -> bool:
    """A sub-agent report kept for the model's context, not a chat answer."""
    metadata = getattr(message, "metadata", None) or {}
    if metadata.get("kind") == "tool_result":
        return True
    # Stored before results were tagged.
    content = getattr(message, "content", None)
    return (
        getattr(message, "role", None) == "assistant"
        and isinstance(content, str)
        and content.startswith("Tool result of ")
    )


def with_message_id(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """*metadata* with a ``message_id``: a message keeps it for life, copies included.

    Branches (fork_context) copy messages with their ids, so one id names the
    same message in every branch that shares it.
    """
    metadata = dict(metadata or {})
    if not metadata.get("message_id"):
        metadata["message_id"] = uuid.uuid4().hex
    return metadata


def _last_turn_message(conversation: List[ContextMessage]) -> Optional[ContextMessage]:
    """The newest message that is part of the dialogue, not a sub-agent report
    or a compaction marker."""
    for message in reversed(conversation):
        if not is_tool_result(message) and (message.metadata or {}).get("type") != COMPACTED_TYPE:
            return message
    return None


@contextmanager
def safe_lock(lock, timeout=5.0):
    """Context manager for safe lock usage with timeout."""
    acquired = lock.acquire(timeout=timeout)
    if not acquired:
        raise ContextError(f"Lock timeout after {timeout} seconds")
    try:
        yield lock
    finally:
        lock.release()


def _empty_bucket() -> Dict[str, Any]:
    now = datetime.now().isoformat()
    return {"conversation": [], "executions": [], "metadata": {}, "created_at": now, "updated_at": now}


class ContextManager:
    """Thread-safe context manager with persistence and memory optimization.

    Which conversation the methods without a ``context_id`` act on: the one
    the running turn bound (:meth:`bind`), else the manager's active context.
    A web chat runs turns of many conversations at once in one manager; each
    turn binds its own, and the binding is a context variable, so the turn and
    every task it starts - tool calls, sub-agents - write into that
    conversation however the others switch the active one. The active context
    is only the fallback for callers that bind nothing (the CLI).
    """

    def __init__(
        self,
        max_history: int = 15,
        persist_path: Optional[str] = None,
        *,
        read_only: bool = False,
        create_initial_context: bool = True,
        store: Optional["ConversationStore"] = None,
        catalog: Optional["ContextCatalog"] = None,
        max_hot_chats: int = MAX_HOT_CHATS,
        hot_chat_seconds: float = HOT_CHAT_SECONDS,
        busy_probe: Optional[Callable[[str], bool]] = None,
        listener: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ):
        """
        Initialize context manager.
        
        Args:
            max_history: Default model-facing history window, not a storage limit
            persist_path: Optional path for persistence (JSON file)
            read_only: When True, never write persistence and do not create a fresh
                empty session context after loading (inspector mode)
            create_initial_context: When False, keep only loaded buckets and may
                leave no active context if persistence is empty
            store: Keep each conversation in a file of its own (core.conversation_store)
                instead of *persist_path*, which is then only read once, to move
                its conversations into the store
            catalog: The index of every conversation's row (core.conversation_catalog);
                made beside the store when not given
            max_hot_chats: How many conversations stay parsed in memory (see evict)
            hot_chat_seconds: How long an unused conversation may stay parsed
            busy_probe: Asked whether a turn holds a conversation, so evict() never
                lets go of the chat it is working in (web_chat.turns.is_busy)
            listener: Optional ``(event, payload) -> None`` sink called after a
                successful write/delete/metadata change (used by web_chat.search).
                It must be quick and non-throwing; errors are logged and ignored.
        """
        self.max_history = max_history
        self.persist_path = Path(persist_path) if persist_path else None
        self.read_only = bool(read_only)
        # Whether the manager keeps an active context of its own at all times: a
        # host that names every conversation it works in (the web chat) needs
        # none, and an empty one made at every start piled up as empty chats.
        self._auto_context = bool(create_initial_context)

        self._lock = Lock()
        self._contexts: Dict[str, Dict[str, Any]] = {}
        self._encoded: Dict[str, str] = {}  # context id -> JSON, for unchanged contexts
        # Encoded parts of a conversation (its messages, its executions, its
        # metadata), reused while that part is unchanged: a tool call writes the
        # run record only, and must not re-encode the messages of the whole chat.
        self._parts: Dict[str, Dict[str, str]] = {}
        self._versions: Dict[str, int] = {}
        self._parts_lock = Lock()
        # The store writes files in a thread of its own; the encoding goes there
        # too, so neither a tool call nor a message waits for the JSON of a big
        # conversation (see _request_save).
        self._save_gate = Lock()
        self._revision_writes: Dict[str, threading.Event] = {}
        self._save_cond = threading.Condition()
        self._save_requested = False
        # How many saves were asked for, and how many of them are on disk: a
        # strict save records the second one, so a background run woken by a
        # request it already carried finds nothing left to write (see _save_async).
        self._save_seq = 0
        self._save_written_seq = 0
        self._saver: Optional[threading.Thread] = None
        # Taken off again by close(): a daemon thread and an ``atexit`` hook both
        # keep their owner alive, and an unloaded space must be able to go.
        self._atexit_cb: Optional[Callable[[], None]] = None
        self._closed = False
        #: Необязательный атомарный слушатель изменений (без импорта web_chat здесь).
        self._listener = listener
        # One closer at a time: close() saves, joins and unregisters, and a
        # second call must find the work already done.
        self._close_lock = Lock()
        self.store = store
        # The row of every conversation - metadata, counts, first words - so a
        # list, a title or a 404 check never parses a chat (core.conversation_catalog).
        self._catalog: Optional[ContextCatalog] = catalog if store is not None or catalog is not None else None
        # One loader at a time; a cold conversation is parsed outside the manager
        # lock and swapped in here (ensure_loaded, _parse_cold). Re-entrant: the
        # loader records the conversation as used, and that takes the same lock.
        self._load_lock = threading.RLock()
        # The conversations parsed in memory right now, least recently used
        # first: what evict() lets go of when there are too many (or too old).
        self._hot: "OrderedDict[str, float]" = OrderedDict()
        self._max_hot = max(0, int(max_hot_chats))
        self._hot_seconds = float(hot_chat_seconds)
        # A host that knows which conversations a turn is on (web_chat.turns):
        # asked before a conversation is let go, so a running turn keeps its chat.
        self.busy_probe: Optional[Callable[[str], bool]] = busy_probe
        self._dirty: set = set()  # contexts changed since the store last got them
        # Conversations created in this process and not pinned yet: only those
        # may be pinned (core.revisions). A loaded one without a manifest is
        # legacy, and stays that way.
        self._new_contexts: set = set()
        self._current_context_id: Optional[str] = None
        # The conversation of the running turn (bind); one variable per manager.
        self._bound: ContextVar[Optional[str]] = ContextVar(f"grid_context_{id(self):x}", default=None)
        # What the methods without a context id act on while there is no context at all.
        self._detached: Dict[str, Any] = _empty_bucket()

        # Load from persistence if available (but don't auto-activate old contexts)
        if self.store is not None:
            if self._catalog is None:
                # Кодек берём у самого store: protected-store не должен
                # порождать plaintext-каталог по умолчанию (fail-closed).
                self._catalog = ContextCatalog(
                    catalog_path(self.store.directory),
                    codec=getattr(self.store, "envelope_codec", None),
                )
        if self.store is not None and self.store.exists:
            self._load_from_store()
            # Хвосты прошлого переноса single-file в protected-режиме не
            # должны оставаться plaintext-копиями рядом с GRC2-стором.
            self._retire_plaintext_persist_files()
        elif self.persist_path and self.persist_path.exists():
            self._load_from_file(auto_activate=False, normalize_and_save=not self.read_only and self.store is None)
            if self.store is not None and not self.read_only and self._contexts:
                self._move_into_store()

        # Everything loaded came from persistence: none of it was created here,
        # so none of it may be pinned now - a legacy conversation stays legacy.
        self._new_contexts.clear()

        if create_initial_context and not self.read_only:
            # Always start with a fresh context
            # Old contexts are preserved and accessible by Context ID
            new_context = self._create_context()
            self._activate_context(new_context)
            logger.info(f"Started new context session: {new_context}")
        elif self._contexts and self._current_context_id is None:
            # Inspector / read-only: expose the newest bucket without creating a new session
            sorted_contexts = sorted(
                self._contexts.items(),
                key=lambda item: item[1].get("updated_at") or item[1].get("created_at") or "",
                reverse=True,
            )
            self._activate_context(sorted_contexts[0][0])
            logger.info(
                "Loaded contexts in read-only/inspect mode; active=%s count=%s",
                self._current_context_id,
                len(self._contexts),
            )
        else:
            logger.info(
                "Context manager ready without new session (read_only=%s, buckets=%s)",
                self.read_only,
                len(self._contexts),
            )

    def set_listener(self, listener: Optional[Callable[[str, Dict[str, Any]], None]]) -> None:
        """Подключить слушатель изменений (search-индексатор); None — отключить."""
        self._listener = listener

    def _notify(self, event: str, **payload: Any) -> None:
        """Уведомить слушателя; его ошибки не должны ломать сохранение чата."""
        listener = self._listener
        if listener is None:
            return
        try:
            listener(event, payload)
        except Exception:  # noqa: BLE001 - поиск производный, чат важнее
            logger.warning("Conversation listener failed on %s", event, exc_info=True)

    def _generate_context_id(self) -> str:
        """Generate a short identifier for a context session."""
        return f"ctx-{uuid.uuid4().hex[:8]}"

    def _create_context(self, context_id: Optional[str] = None) -> str:
        """Create a context bucket if it does not exist and return its ID."""
        context_key = context_id or self._generate_context_id()
        if context_key not in self._contexts:
            # A conversation created here is a full bucket, never a catalog row:
            # there is no file behind it yet to read it back from.
            self._contexts[context_key] = self._new_bucket()
            self._note_hot(context_key)
            self._new_contexts.add(context_key)
        return context_key

    @staticmethod
    def _new_bucket() -> Dict[str, Any]:
        """An empty conversation as this process creates it (never a catalog row)."""
        now = datetime.now().isoformat()
        return {
            "conversation": [],
            "executions": [],
            "metadata": {},
            "revision_history": [],
            "created_at": now,
            "updated_at": now,
        }

    def _activate_context(self, context_id: str) -> str:
        """Make a context bucket (created if needed) the manager's active one."""
        context_key = self._create_context(context_id)
        self._current_context_id = context_key
        bucket = self._contexts.get(context_key)
        if bucket is not None and not bucket.get("cold"):
            # A cold row is the catalog's: its updated_at is the file's, and
            # naming the chat active must not rewrite it as if it had changed.
            bucket["updated_at"] = datetime.now().isoformat()
        return context_key


    # -- the catalog's rows, and the conversations parsed from them -----------

    def _hot_buckets(self) -> Dict[str, Dict[str, Any]]:
        """The conversations parsed into memory right now.

        A start holds the catalog's rows, not the chats: a conversation is here
        once something asked for its messages or executions (or it was created
        in this process). What a list, a title or a 404 check needs is the row,
        so a listing leaves this empty however many chats the space holds.
        """
        return {
            context_id: bucket
            for context_id, bucket in list(self._contexts.items())
            if not bucket.get("cold")
        }

    def _note_hot(self, context_id: str) -> None:
        """Record *context_id* as the most recently used conversation."""
        with self._load_lock:
            self._hot.pop(context_id, None)
            self._hot[context_id] = time.monotonic()

    def ensure_loaded(self, context_id: Optional[str], *, evict: bool = True) -> Optional[Dict[str, Any]]:
        """The bucket of *context_id*, parsed from the store on first use.

        A start parses no conversation (see _load_from_store): what it holds for
        each chat is a catalog row. This reads the row's conversation - one
        file, in the calling thread and outside the manager's lock, so a list of
        chats never waits for another chat's messages - and swaps it in for the
        row. A conversation whose file went is dropped rather than brought back
        empty: a deleted chat must not be resurrected by opening it.
        """
        if not context_id:
            return None
        bucket = self._contexts.get(context_id)
        if bucket is None:
            return None
        if not bucket.get("cold"):
            self._note_hot(context_id)
            return bucket
        loaded = self._parse_cold(context_id)
        if evict:
            self._maybe_evict()
        return loaded

    def _parse_cold(self, context_id: str) -> Optional[Dict[str, Any]]:
        """Parse one stored conversation into memory, replacing its catalog row."""
        with self._load_lock:
            bucket = self._contexts.get(context_id)
            if bucket is None or not bucket.get("cold"):
                if bucket is not None:
                    self._note_hot(context_id)
                return bucket
            try:
                text = self.store.read_one(context_id)
            except StoreError:
                # A sealed file without its key is a configuration problem, not
                # an empty chat: the caller must see it (see ConversationStore).
                raise
            except Exception:
                logger.exception("Conversation %s could not be read; left as its row", context_id)
                return bucket
            if text is None:
                # The file went after the catalog listed it: the row goes too.
                self._contexts.pop(context_id, None)
                self._hot.pop(context_id, None)
                if self._catalog is not None:
                    self._catalog.delete(context_id)
                return None
            loaded = self._bucket_from(json.loads(text))
            self._contexts[context_id] = loaded
            self._note_hot(context_id)
            return loaded

    def _cold_bucket(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """A conversation as it is before it is opened: its row, no messages."""
        first = record.get("first_user")
        if first is None and record.get("messages"):
            # A catalog row (core.conversation_catalog) keeps the first user
            # message under "messages", the shape a list already reads.
            first = record["messages"][0]
        first_messages: List[ContextMessage] = []
        # A row keeps the marker of the message it previews (type/source_id), so
        # a legacy project seed can be left out here without reading the chat.
        first_marker = (
            {key: first[key] for key in ("type", "source_id") if key in first}
            if isinstance(first, dict) else {}
        )
        if isinstance(first, dict) and first.get("role") and first.get("timestamp"):
            try:
                first_messages = [ContextMessage(**first)]
            except (TypeError, ValueError):
                first_messages = []
        return {
            # Not a conversation: a row of the catalog, read whole by
            # ensure_loaded when something asks for its messages.
            "cold": True,
            "conversation": [],
            "executions": [],
            "metadata": copy.deepcopy(record.get("metadata") or {}),
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
            "message_count": int(record.get("message_count") or 0),
            "visible_count": int(record.get("visible_count") or 0),
            "first_messages": first_messages,
            "first_marker": first_marker,
        }

    def _catalog_record(self, context_id: str, bucket: Dict[str, Any]) -> Dict[str, Any]:
        """A conversation's catalog row: metadata, exact counts, first words.

        Only what a list, a title and a branch tree read is kept - never the
        messages. A row is cheap to hold for every chat of a space, which is the
        point: the chats themselves are files, read one at a time.
        """
        conversation = bucket.get("conversation") or []
        metadata = bucket.get("metadata") if isinstance(bucket.get("metadata"), dict) else {}
        visible = 0
        first_user: Optional[Dict[str, Any]] = None
        for message in conversation:
            if is_tool_result(message) or (getattr(message, "metadata", None) or {}).get("type") == COMPACTED_TYPE:
                continue
            if is_legacy_project_context_seed(message):
                continue  # a project's auto-seed is not something the chat shows
            visible += 1
            if first_user is None and getattr(message, "role", None) == "user":
                marker = getattr(message, "metadata", None) or {}
                first_user = {
                    "role": "user",
                    "content": self._preview_text(
                        message.get_text_content() if hasattr(message, "get_text_content") else getattr(message, "content", "")
                    ),
                    "timestamp": getattr(message, "timestamp", None) or "",
                }
                # What the message is, not only what it says: a later start
                # leaves a legacy project seed out of a cold row by this alone.
                for key in ("type", "source_id"):
                    if isinstance(marker, dict) and marker.get(key):
                        first_user[key] = marker[key]
        return {
            "context_id": context_id,
            "metadata": metadata,
            "message_count": len(conversation),
            "visible_count": visible,
            "first_user": first_user,
            "created_at": bucket.get("created_at"),
            "updated_at": bucket.get("updated_at"),
        }

    def _record_from_document(self, context_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """A catalog row built from a conversation's stored JSON, unparsed.

        Indexing a start reads the file's JSON once and keeps the row: building
        every message object of every chat just to count them is the parse a
        start exists to avoid.
        """
        conversation = data.get("conversation_history") or []
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        visible = 0
        first_user: Optional[Dict[str, Any]] = None
        for entry in conversation:
            if not isinstance(entry, dict):
                continue
            role = entry.get("role")
            content = entry.get("content")
            entry_metadata = entry.get("metadata") or {}
            if role == "assistant" and isinstance(content, str) and content.startswith("Tool result of "):
                continue
            if entry_metadata.get("type") == COMPACTED_TYPE:
                continue
            if is_legacy_project_context_seed(entry_metadata):
                continue  # a project's auto-seed is not something the chat shows
            visible += 1
            if first_user is None and role == "user":
                first_user = {
                    "role": "user",
                    "content": self._preview_text(content),
                    "timestamp": entry.get("timestamp") or "",
                }
                for key in ("type", "source_id"):
                    if isinstance(entry_metadata, dict) and entry_metadata.get(key):
                        first_user[key] = entry_metadata[key]
        return {
            "context_id": context_id,
            "metadata": metadata,
            "message_count": len(conversation),
            "visible_count": visible,
            "first_user": first_user,
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
        }

    @staticmethod
    def _preview_text(content: Any) -> str:
        """The text of a message's content, as much of it as a row keeps."""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(
                str(part.get("text") or "") if isinstance(part, dict) else ""
                for part in content
                if not isinstance(part, dict) or part.get("type") in (None, "text")
            )
        else:
            text = str(content or "")
        text = " ".join(text.split())
        return text[:CATALOG_PREVIEW_CHARS]

    # -- what a list reads: rows, never the chats -----------------------------

    def conversation_rows(self, ids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        """Every conversation as its catalog row; no chat is parsed.

        A row holds what a sidebar, a title and a branch tree need: the chat's
        metadata, its exact counts and its first user message. A conversation
        that is open is described from memory, a cold one from the row a start
        left (or an eviction wrote), so a list request touches no file.
        """
        with safe_lock(self._lock, timeout=5.0):
            wanted = list(self._contexts) if ids is None else [key for key in ids if key in self._contexts]
            rows = [self._row_of(context_id, self._contexts[context_id]) for context_id in wanted]
        rows.sort(key=lambda row: row.get("updated_at") or row.get("created_at") or "", reverse=True)
        return rows

    def conversation_summary(self, context_id: str) -> Optional[Dict[str, Any]]:
        """One conversation's catalog row (see conversation_rows), or None."""
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            return self._row_of(context_id, bucket) if bucket is not None else None

    def _row_of(self, context_id: str, bucket: Dict[str, Any]) -> Dict[str, Any]:
        """One conversation as a row; the caller holds the lock."""
        if bucket.get("cold"):
            messages = list(bucket.get("first_messages") or [])
            if is_legacy_project_context_seed(bucket.get("first_marker") or {}):
                # Indexed before version 2, or by a build that kept the marker:
                # the seed is not a message the chat shows.
                messages = []
            return {
                "id": context_id,
                "metadata": copy.deepcopy(bucket.get("metadata") or {}),
                "messages": messages,
                "message_count": int(bucket.get("message_count") or 0),
                "visible_count": int(bucket.get("visible_count") or 0),
                "created_at": bucket.get("created_at"),
                "updated_at": bucket.get("updated_at"),
                "cold": True,
            }
        record = self._catalog_record(context_id, bucket)
        first_user = next(
            (
                message
                for message in (bucket.get("conversation") or [])
                if getattr(message, "role", None) == "user"
                and not is_legacy_project_context_seed(message)
            ),
            None,
        )
        return {
            "id": context_id,
            "metadata": copy.deepcopy(record["metadata"]),
            "messages": [first_user] if first_user is not None else [],
            "message_count": record["message_count"],
            "visible_count": record["visible_count"],
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
            "cold": False,
        }

    def search_conversations(self, query: str, limit: int = 50) -> List[Dict[str, Any]]:
        """The rows of the conversations whose title or first words hold *query*.

        The search runs over the catalog's index (an FTS5 table, else the same
        text), so finding a chat never parses one. Without a store there is no
        catalog: the loaded conversations are searched the same way in memory.
        """
        if self._catalog is not None:
            ids = self._catalog.search(query, limit)
        else:
            terms = (query or "").strip().casefold()
            if not terms:
                return []
            ids = [
                row["id"]
                for row in self.conversation_rows()
                if terms in " ".join(
                    [str(row.get("metadata", {}).get("title") or "")]
                    + [str(getattr(message, "content", "")) for message in row.get("messages") or []]
                ).casefold()
            ][:limit]
        return self.conversation_rows(ids)

    # -- letting a conversation go --------------------------------------------

    def evict(
        self,
        *,
        limit: Optional[int] = None,
        idle_seconds: Optional[float] = None,
        busy: Optional[Callable[[str], bool]] = None,
        keep: Iterable[str] = (),
    ) -> List[str]:
        """Let go of the parsed buckets of the conversations nobody is working on.

        A conversation goes back to being a catalog row when there are more
        than *limit* of them parsed, or when it was last used longer than
        *idle_seconds* ago. What is never let go: the active conversation, one
        *keep* names, one a running turn holds (*busy*, web_chat.turns), and one
        with a change not yet written - its bucket is the only copy of it. The
        row is written before the bucket is dropped, so opening the chat again
        gives back exactly what it held.

        Returns the ids that were let go.
        """
        if self.store is None or self._catalog is None or self._closed:
            return []
        limit = self._max_hot if limit is None else limit
        idle = self._hot_seconds if idle_seconds is None else idle_seconds
        now = time.monotonic()
        with self._load_lock:
            hot = [
                context_id for context_id in self._hot
                if not self._contexts.get(context_id, {"cold": True}).get("cold")
            ]
            if not hot:
                return []
            order = {context_id: self._hot.get(context_id, 0.0) for context_id in hot}
        protected = set(keep)
        if self._current_context_id is not None:
            protected.add(self._current_context_id)
        probe = busy if busy is not None else self.busy_probe
        candidates = []
        for context_id in hot:
            if context_id in protected:
                continue
            if probe is not None and probe(context_id):
                continue
            if context_id in self._dirty or context_id in self._revision_writes:
                # A change of it is not on disk: the bucket is its only copy.
                continue
            candidates.append(context_id)
        doomed = [context_id for context_id in candidates if now - order[context_id] >= idle]
        excess = len(hot) - max(0, int(limit))
        for context_id in candidates:
            if excess <= 0:
                break
            if context_id in doomed:
                continue
            doomed.append(context_id)
            excess -= 1
        if not doomed:
            return []
        indexed: List[Dict[str, Any]] = []
        evicted: List[str] = []
        with safe_lock(self._lock, timeout=5.0):
            for context_id in doomed:
                bucket = self._contexts.get(context_id)
                if bucket is None or bucket.get("cold"):
                    continue
                if context_id in self._dirty or context_id in self._revision_writes:
                    # It changed after the check: its bucket is the only copy
                    # of that change, so it stays until the save has it.
                    continue
                indexed.append(self._catalog_record(context_id, bucket))
                self._contexts[context_id] = self._cold_bucket(indexed[-1])
                with self._parts_lock:
                    self._parts.pop(context_id, None)
                evicted.append(context_id)
        if not evicted:
            return []
        # The file's identity is measured outside the lock: the store may be
        # finishing a write, and the manager's lock is not the place to wait.
        for record in indexed:
            stat = self.store.stat(record["context_id"])
            if stat is not None:
                record["size"], record["mtime_ns"] = stat
        try:
            self._catalog.put_many(indexed)
        except Exception:
            logger.exception("Could not index %d let-go conversation(s)", len(indexed))
        with self._load_lock:
            for context_id in evicted:
                self._hot.pop(context_id, None)
        logger.debug("Let go of %d parsed conversation(s)", len(evicted))
        return evicted

    def _maybe_evict(self) -> None:
        """Let go of conversations beyond the hot limit (see evict)."""
        if self.store is None or self._catalog is None or self._max_hot <= 0:
            return
        with self._load_lock:
            hot = len([context_id for context_id in self._hot if context_id in self._contexts])
        if hot <= self._max_hot:
            return
        try:
            self.evict(limit=self._max_hot, idle_seconds=float("inf"))
        except ContextError:
            # Another thread is saving; the next call tries again.
            logger.debug("Could not let go of a conversation: the manager lock is busy")

    def stats(self) -> Dict[str, Any]:
        """What this manager holds now: parsed chats, hot ones, catalog rows.

        The web server's admin page reads this beside the process's own memory
        (web_chat.runtime_status, /api/admin/server): a space whose chats are
        all cold is a catalog row each, not a corpus kept in RAM. ``catalog`` is
        the index file to measure - None in a manager without a store.
        """
        with self._load_lock:
            known = len(self._contexts)
            loaded = sum(
                1
                for context_id in self._contexts
                if not (self._contexts.get(context_id) or {}).get("cold")
            )
            hot = sum(1 for context_id in self._hot if context_id in self._contexts)
        catalog_rows = None
        if self._catalog is not None:
            try:
                catalog_rows = self._catalog.count()
            except Exception:  # noqa: BLE001 - telemetry never fails a request
                logger.debug("Could not count the chat catalog rows", exc_info=True)
        return {
            "chats_known": known,
            "chats_loaded": loaded,
            "chats_hot": hot,
            "max_hot": self._max_hot,
            "catalog_rows": catalog_rows,
            "catalog": str(self._catalog.path) if self._catalog is not None else None,
            "store": str(getattr(self.store, "directory", "")) if self.store is not None else None,
        }

    def _index_catalog(self) -> None:
        """Index every parsed conversation with the file it now has on disk.

        Called by close(), after the store was flushed: from then on a start
        compares each row with its file and reads none of them. Only the parsed
        conversations are here - the cold ones are catalog rows already.
        """
        if self._catalog is None or self.store is None:
            return
        records = []
        with safe_lock(self._lock, timeout=5.0):
            parsed = [(context_id, self._contexts[context_id]) for context_id in self._hot
                      if not self._contexts.get(context_id, {"cold": True}).get("cold")]
        for context_id, bucket in parsed:
            record = self._catalog_record(context_id, bucket)
            stat = self.store.stat(context_id)
            if stat is None:
                # Never written: it holds nothing a row should promise.
                continue
            record["size"], record["mtime_ns"] = stat
            records.append(record)
        try:
            self._catalog.put_many(records)
        except Exception:
            logger.exception("Could not index the space's conversations")

    def _forget_catalog_rows(self, context_ids: Iterable[str]) -> None:
        """Drop the rows of conversations that are gone."""
        if self._catalog is None:
            return
        try:
            self._catalog.delete_many(list(context_ids))
        except Exception:
            logger.exception("Could not drop %d chat catalog row(s)", len(list(context_ids)))

    # -- which conversation the methods without a context id act on ----------

    def bind(self, context_id: Optional[str]) -> Token:
        """Act on *context_id* in this task and the tasks it starts, until :meth:`unbind`.

        Returns the token for :meth:`unbind`. A turn binds its conversation for
        its whole run (:meth:`bound` does both).
        """
        return self._bound.set(context_id)

    def unbind(self, token: Token) -> None:
        """Undo the :meth:`bind` that returned *token*."""
        try:
            self._bound.reset(token)
        except ValueError:
            # Reset from another context than bound in: nothing there to restore.
            self._bound.set(None)

    @contextmanager
    def bound(self, context_id: Optional[str]) -> Iterator[Optional[str]]:
        """``with manager.bound(context_id):`` - :meth:`bind` for the block."""
        token = self.bind(context_id)
        try:
            yield context_id
        finally:
            self.unbind(token)

    def bound_context_id(self) -> Optional[str]:
        """The conversation this task bound, or None."""
        return self._bound.get()

    def _target_id(self, context_id: Optional[str] = None) -> Optional[str]:
        """The conversation a call acts on: named, bound, else the active one."""
        if context_id is not None:
            return context_id
        bound = self._bound.get()
        return bound if bound is not None else self._current_context_id

    def _target_bucket(self, context_id: Optional[str] = None, *, load: bool = True) -> Dict[str, Any]:
        """The bucket a call acts on.

        A named or bound conversation that does not exist - deleted while its
        turn ran - is never replaced by another one: the call gets a throwaway
        bucket, so what it writes goes nowhere instead of into another chat.

        A cold conversation (a catalog row a start left) is read whole first -
        ``load=False`` for the calls that only need its metadata, which the row
        already holds. This is the safety net under the explicit ensure_loaded
        calls: a method that reaches a bucket through here gets a real one.
        """
        target = self._target_id(context_id)
        if target is None:
            return self._detached
        bucket = self.ensure_loaded(target) if load else self._contexts.get(target)
        if bucket is not None and (not load or not bucket.get("cold")):
            return bucket
        if context_id is not None or self._bound.get() is not None:
            logger.debug("Context %s is gone; a write to it is dropped", target)
            return _empty_bucket()
        return self._detached

    def _touch(self, context_id: Optional[str] = None) -> None:
        """Mark the conversation a call changed: newer, and saved on the next save."""
        target = self._target_id(context_id)
        bucket = self._contexts.get(target) if target is not None else None
        if bucket is not None:
            bucket["updated_at"] = datetime.now().isoformat()
            self._mark_changed(target)

    def _touch_metadata(self, context_id: Optional[str] = None) -> None:
        """Mark only the metadata of a conversation changed (see _touch)."""
        target = self._target_id(context_id)
        bucket = self._contexts.get(target) if target is not None else None
        if bucket is not None:
            bucket["updated_at"] = datetime.now().isoformat()
            self._mark_metadata_changed(target)

    @property
    def _conversation_history(self) -> List[ContextMessage]:
        return self._target_bucket()["conversation"]

    @property
    def _execution_history(self) -> List[AgentExecution]:
        return self._target_bucket()["executions"]

    @property
    def _metadata(self) -> Dict[str, Any]:
        return self._target_bucket(load=False)["metadata"]

    def activate_context(self, context_id: str) -> str:
        """Public helper to switch to a specific context ID, creating it if needed."""
        with safe_lock(self._lock, timeout=5.0):
            active_id = self._activate_context(context_id)
            self._save_to_file()
            return active_id

    def start_new_context(self, context_id: Optional[str] = None) -> str:
        """Create and switch to a brand new, empty context."""
        with safe_lock(self._lock, timeout=5.0):
            new_id = self._create_context(context_id)
            bucket = self._contexts[new_id]
            if bucket.get("cold"):
                # The id names a stored conversation: a new chat empties it
                # rather than merging into messages it was not read for.
                bucket = self._contexts[new_id] = self._new_bucket()
                self._note_hot(new_id)
            bucket["conversation"] = []
            bucket["executions"] = []
            bucket["metadata"] = {}
            now_iso = datetime.now().isoformat()
            bucket["created_at"] = now_iso
            bucket["updated_at"] = now_iso
            self._activate_context(new_id)
            self._save_to_file()
            return new_id

    def create_context(self, context_id: Optional[str] = None) -> str:
        """Create an empty conversation without activating it; return its id.

        The conversation is created in this process, so a first turn may pin it
        (core.revisions); nothing is persisted until a turn or a pin saves it.
        """
        with safe_lock(self._lock, timeout=5.0):
            return self._create_context(context_id)

    def get_current_context_id(self) -> Optional[str]:
        """The conversation of this task: the one it bound, else the active one."""
        return self._target_id()

    def list_context_ids(self) -> List[str]:
        """Return the list of known context identifiers."""
        return list(self._contexts.keys())

    def has_context(self, context_id: Optional[str]) -> bool:
        """Whether *context_id* is a conversation of this manager."""
        return context_id is not None and context_id in self._contexts

    # -- revision manifests (core.revisions) -----------------------------------

    def is_new_context(self, context_id: Optional[str]) -> bool:
        """Whether *context_id* was created in this process and never pinned.

        A conversation read from persistence is never new: its manifest, or its
        absence (legacy), is part of what was stored.
        """
        return context_id is not None and context_id in self._new_contexts

    def has_history(self, context_id: str) -> bool:
        """Whether a conversation holds any message or execution.

        An empty one is what a chat looks like between opening it and its first
        turn; it carries no history a revision could protect.
        """
        bucket = self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = bucket if bucket is not None else self._contexts.get(context_id)
            if bucket is None:
                return False
            return bool(bucket.get("conversation") or bucket.get("executions"))

    def revision_manifest(self, context_id: str) -> Optional[Dict[str, Any]]:
        """A copy of one conversation's revision manifest, or None.

        None means the conversation carries no manifest: either it was created
        in this process and no turn has pinned it yet, or it was stored before
        revisions existed (legacy; a turn adopts it by re-pinning, see
        :meth:`repin_revision`).
        """
        bucket = self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = bucket if bucket is not None else self._contexts.get(context_id)
            if bucket is None:
                return None
            manifest = bucket.get("revision")
            return copy.deepcopy(manifest) if isinstance(manifest, dict) else None

    def revision_status(self, context_id: str) -> str:
        """``pinned``, ``tampered``, ``new``, ``legacy`` or ``unknown``."""
        bucket = self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = bucket if bucket is not None else self._contexts.get(context_id)
            if bucket is None:
                return "unknown"
            manifest = bucket.get("revision")
            if isinstance(manifest, dict):
                return "pinned" if revision_contracts.manifest_digest_ok(manifest) else "tampered"
            return "new" if context_id in self._new_contexts else "legacy"

    def pin_revision(self, context_id: str, manifest: Dict[str, Any]) -> bool:
        """Pin a conversation created here to *manifest*, and persist it.

        Immutable: a conversation that already has a manifest is never re-pinned
        (returns False); a legacy conversation is not adopted by *this* call -
        :meth:`repin_revision` is the graded path that does that, with a record
        of what it left behind. A manifest whose digest does not match its
        content, or that belongs to another conversation, is refused. The pin is
        saved strictly: a pin this process cannot persist is rolled back rather
        than believed.
        """
        if not isinstance(manifest, dict) or not revision_contracts.manifest_digest_ok(manifest):
            raise ContextError("A revision manifest must match its own digest")
        if manifest.get("context_id") != context_id:
            raise ContextError("A revision manifest must belong to the conversation it pins")
        def propose(bucket):
            if bucket.get("revision") is not None:
                return False
            # Only a conversation demonstrably created here may be pinned. A
            # conversation read from persistence - empty or not - is legacy:
            # its lack of a manifest is part of what was stored, and an empty
            # chat reopened after a restart must not be silently adopted.
            if context_id not in self._new_contexts:
                return False
            bucket["revision"] = copy.deepcopy(manifest)
            return True

        return self._write_revision(context_id, propose)

    def repin_revision(
        self,
        context_id: str,
        manifest: Dict[str, Any],
        *,
        code: str,
        expected_digest: Optional[str] = None,
    ) -> bool:
        """Re-pin a conversation to *manifest*, appending the previous pin to its history.

        This is the graded continuation path (core.revisions): a conversation
        survives a Grid version, Python runtime or resolved system configuration
        change, and a legacy conversation is adopted, without ever losing what
        it was pinned to. The previous manifest - or its absence, for a legacy
        conversation - is appended to ``revision_history``, which is never
        rewritten or pruned; only the current pin changes. ``code`` is the
        machine reason of the change and is stored with the entry.

        ``expected_digest`` is optimistic concurrency: when given, the current
        pin must still be the one the caller judged, else nothing is written
        and False is returned (another turn re-pinned it first). The write is
        strict, and a failed write rolls the pin and the history back.
        """
        if not isinstance(manifest, dict) or not revision_contracts.manifest_digest_ok(manifest):
            raise ContextError("A revision manifest must match its own digest")
        if manifest.get("context_id") != context_id:
            raise ContextError("A revision manifest must belong to the conversation it pins")
        def propose(bucket):
            previous = bucket.get("revision")
            if isinstance(previous, dict):
                if expected_digest is not None and previous.get("digest") != expected_digest:
                    return False
                status = "pinned"
            else:
                # A legacy conversation: there is a previous state, it just has
                # no manifest. Adopting it is recorded, never silent.
                if expected_digest is not None:
                    return False
                status = "legacy"
            entry = {
                "superseded_at": datetime.now().isoformat(),
                "code": code,
                "status": status,
                "manifest": copy.deepcopy(previous) if isinstance(previous, dict) else None,
                "digest": previous.get("digest") if isinstance(previous, dict) else None,
                "grid_version": previous.get("grid_version") if isinstance(previous, dict) else None,
            }
            history = bucket.get("revision_history")
            bucket["revision_history"] = [*(history if isinstance(history, list) else []), entry]
            bucket["revision"] = copy.deepcopy(manifest)
            return True

        return self._write_revision(context_id, propose)

    def _write_revision(self, context_id: str, propose: Callable[[dict], bool]) -> bool:
        """Publish a revision only after its conversation has been checkpointed."""
        self.ensure_loaded(context_id)
        if self.store is None or self.read_only:
            with safe_lock(self._lock):
                bucket = self._contexts.get(context_id)
                if bucket is None or not propose(proposed := dict(bucket)):
                    return False
                self._contexts[context_id] = proposed
                self._mark_changed(context_id)
                try:
                    self._save_to_file(strict=True)
                except Exception:
                    self._contexts[context_id] = bucket
                    self._mark_changed(context_id)
                    raise
                self._new_contexts.discard(context_id)
                return True

        while True:
            with safe_lock(self._lock):
                pending = self._revision_writes.get(context_id)
                if pending is None:
                    bucket = self._contexts.get(context_id)
                    if bucket is None or not propose(proposed := dict(bucket)):
                        return False
                    with self._save_gate:
                        checkpoint = self.store.checkpoint(
                            context_id, self._encoded_context(context_id, proposed), self._store_manifest()
                        )
                    self._revision_writes[context_id] = completed = threading.Event()
                    break
            pending.wait()

        # Normal saves skip this id until the checkpoint completes. Edits to
        # the bucket remain possible and are persisted afterwards. Other ids
        # are not reserved, and neither shared lock is held while waiting.
        success = committed = False
        try:
            checkpoint.result(timeout=60)
            success = True
        except TimeoutError:
            checkpoint.cancel()  # A running write is followed by the repair below.
            raise
        finally:
            with self._lock:
                if success and self._contexts.get(context_id) is bucket:
                    bucket["revision"] = proposed["revision"]
                    if "revision_history" in proposed:
                        bucket["revision_history"] = proposed["revision_history"]
                    self._new_contexts.discard(context_id)
                    committed = True
                del self._revision_writes[context_id]
                completed.set()
                # On failure, restore queued state too: a failed directory
                # sync may already have replaced the file.
                self._mark_metadata_changed(context_id)
                self._request_save()
        return committed

    def revision_history(self, context_id: str) -> List[Dict[str, Any]]:
        """The append-only history of a conversation's previous pins, oldest first."""
        bucket = self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = bucket if bucket is not None else self._contexts.get(context_id)
            if bucket is None:
                return []
            history = bucket.get("revision_history")
            return copy.deepcopy(history) if isinstance(history, list) else []

    def list_context_summaries(self) -> List[Dict[str, Any]]:
        """Return safe, read-only summaries for all known context buckets."""
        try:
            with safe_lock(self._lock, timeout=5.0):
                summaries = []
                for context_id, bucket in self._contexts.items():
                    summaries.append(
                        self._build_context_summary_unlocked(
                            context_id,
                            bucket,
                            is_active=context_id == self._current_context_id,
                        )
                    )
                summaries.sort(
                    key=lambda item: item.get("updated_at") or item.get("created_at") or "",
                    reverse=True,
                )
                return summaries
        except ContextError:
            logger.warning("Lock timeout in list_context_summaries")
            return []

    def get_context_bucket(
        self,
        context_id: str,
        *,
        include_messages: bool = True,
        include_executions: bool = True,
        include_assembly: bool = True,
        include_raw_metadata: bool = False,
        preview_limit: int = 240,
        include_full_messages: bool = False,
        include_full_executions: bool = False,
        include_full_runtime: bool = False,
        max_messages: Optional[int] = None,
        max_executions: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return a copied, redacted view of one context bucket."""
        self.ensure_loaded(context_id)
        try:
            with safe_lock(self._lock, timeout=5.0):
                bucket = self._contexts.get(context_id)
                if bucket is None:
                    return None
                return self._build_context_detail_unlocked(
                    context_id,
                    bucket,
                    is_active=context_id == self._current_context_id,
                    include_messages=include_messages,
                    include_executions=include_executions,
                    include_assembly=include_assembly,
                    include_raw_metadata=include_raw_metadata,
                    preview_limit=preview_limit,
                    include_full_messages=include_full_messages,
                    include_full_executions=include_full_executions,
                    include_full_runtime=include_full_runtime,
                    max_messages=max_messages,
                    max_executions=max_executions,
                )
        except ContextError:
            logger.warning("Lock timeout in get_context_bucket")
            return None

    def get_context_assembly(self, context_id: str) -> Optional[Dict[str, Any]]:
        """Return last stored model-context assembly for a bucket."""
        try:
            with safe_lock(self._lock, timeout=5.0):
                bucket = self._contexts.get(context_id)
                if bucket is None:
                    return None
                metadata = bucket.get("metadata") or {}
                assembly = metadata.get("last_context_assembly")
                if not isinstance(assembly, dict):
                    return {
                        "context_id": context_id,
                        "available": False,
                        "assembly": None,
                    }
                return {
                    "context_id": context_id,
                    "available": True,
                    "assembly": self._sanitize_assembly_unlocked(assembly),
                }
        except ContextError:
            logger.warning("Lock timeout in get_context_assembly")
            return None

    def get_context_messages(
        self,
        context_id: str,
        *,
        limit: Optional[int] = None,
        preview_limit: int = 500,
        include_full: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Return sanitized conversation messages for one context."""
        self.ensure_loaded(context_id)
        try:
            with safe_lock(self._lock, timeout=5.0):
                bucket = self._contexts.get(context_id)
                if bucket is None:
                    return None
                messages = bucket.get("conversation") or []
                if limit is not None and limit >= 0:
                    messages = messages[-limit:]
                return {
                    "context_id": context_id,
                    "count": len(bucket.get("conversation") or []),
                    "messages": [
                        self._sanitize_message_unlocked(
                            msg,
                            preview_limit=preview_limit,
                            include_full=include_full,
                        )
                        for msg in messages
                    ],
                }
        except ContextError:
            logger.warning("Lock timeout in get_context_messages")
            return None

    def get_context_executions(
        self,
        context_id: str,
        *,
        limit: Optional[int] = None,
        preview_limit: int = 500,
        include_full: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Return sanitized execution history for one context."""
        self.ensure_loaded(context_id)
        try:
            with safe_lock(self._lock, timeout=5.0):
                bucket = self._contexts.get(context_id)
                if bucket is None:
                    return None
                executions = bucket.get("executions") or []
                if limit is not None and limit >= 0:
                    executions = executions[-limit:]
                return {
                    "context_id": context_id,
                    "count": len(bucket.get("executions") or []),
                    "executions": [
                        self._sanitize_execution_unlocked(
                            execution,
                            preview_limit=preview_limit,
                            include_full=include_full,
                        )
                        for execution in executions
                    ],
                }
        except ContextError:
            logger.warning("Lock timeout in get_context_executions")
            return None

    def add_message(
        self,
        role: str,
        content: Union[str, List[Any]],
        metadata: Optional[Dict[str, Any]] = None,
        *,
        context_id: Optional[str] = None,
    ) -> None:
        """
        Add message to conversation history.

        Args:
            role: Message role (user, assistant, system)
            content: Message content (string or list of content parts)
            metadata: Optional metadata
            context_id: The conversation; by default this task's (see the class)
        """
        try:
            with safe_lock(self._lock, timeout=5.0):  # 5 sec timeout
                try:
                    # Normalize content to convert file images to base64
                    # This ensures images remain accessible after restart
                    normalized_content = self._normalize_message_content(content)

                    message = ContextMessage(
                        role=role,
                        content=normalized_content,
                        timestamp=datetime.now().isoformat(),
                        metadata=with_message_id(metadata)
                    )

                    conversation = self._target_bucket(context_id)["conversation"]
                    conversation.append(message)

                    self._touch(context_id)

                    # Persist if configured (in the background for a store)
                    self._request_save()

                except Exception as e:
                    raise ContextError(f"Failed to add message: {e}")
        except ContextError as exc:
            logger.error("Lock timeout in add_message", exc_info=exc)
            raise

    def conversation_snapshot(self) -> List[ContextMessage]:
        """A copy of the active conversation, safe to read without the lock."""
        with safe_lock(self._lock, timeout=5.0):
            return list(self._conversation_history)

    def replace_conversation_history(self, messages: List[ContextMessage]) -> None:
        """Replace this task's conversation history with a new message list."""
        context_id: Optional[str] = None
        try:
            with safe_lock(self._lock, timeout=5.0):
                context_id = self._target_id()
                conversation = self._conversation_history
                conversation[:] = messages
                self._touch()
                self._request_save()
        except ContextError as exc:
            logger.error("Lock timeout in replace_conversation_history", exc_info=exc)
            raise
        if context_id:
            self._notify("history_replaced", context_id=context_id)

    def add_execution(self, execution: AgentExecution, *, context_id: Optional[str] = None) -> None:
        """Add agent execution to the history of *context_id*, by default this task's."""
        with self._lock:
            self._target_bucket(context_id)["executions"].append(execution)
            self._touch(context_id)
            self._request_save()
    
    def get_conversation_context(self, last_n: Optional[int] = None) -> str:
        """
        Get formatted conversation context.
        
        Args:
            last_n: Number of last messages to include (default: max_history)
            
        Returns:
            Formatted context string
        """
        try:
            with safe_lock(self._lock):
                if not self._conversation_history:
                    return ""
                
                limit = self.max_history if last_n is None else last_n
                messages = self._conversation_history[-limit:] if limit > 0 else []
                
                # Natural, concise dialogue transcript without emojis
                lines = ["Previous dialogue (compressed):"]
                from utils.multimodal_converter import MultimodalConverter

                for msg in messages:
                    role = {
                        "user": "User",
                        "assistant": "Assistant",
                        "system": "System"
                    }.get(msg.role, msg.role)

                    raw_content = msg.content
                    if isinstance(raw_content, str):
                        content = raw_content.strip()
                    else:
                        # Extract textual summary from multimodal content to keep context readable
                        try:
                            content = MultimodalConverter.extract_text_from_multimodal(raw_content).strip()
                        except Exception:
                            content = "[multimodal content]"

                    # A legacy answer's service footer never reaches the model.
                    if msg.role == "assistant":
                        content = strip_service_context_footer(content)

                    # Hard trim very long single messages to keep prompt lightweight
                    if len(content) > 2000:
                        content = content[:2000] + "…"
                    lines.append(f"{role}: {content}")
                return "\n".join(lines)
        except ContextError:
            # Lock timeout in get_conversation_context
            return "Context temporarily unavailable due to lock timeout."
    
    def get_recent_executions(self, agent_name: Optional[str] = None, limit: int = 5) -> List[AgentExecution]:
        """Get recent agent executions, optionally filtered by agent name."""
        with self._lock:
            executions = self._execution_history
            
            if agent_name:
                executions = [ex for ex in executions if ex.agent_name == agent_name]
            
            return executions[-limit:]
    
    def clear_history(self) -> str:
        """Clear all conversation history by starting a new context session."""
        return self.start_new_context()
    
    def get_context_stats(self) -> Dict[str, Any]:
        """Get context statistics."""
        try:
            with safe_lock(self._lock):
                # Direct access to data within lock to avoid deadlocks
                last_user = None
                last_assistant = None
                
                for msg in reversed(self._conversation_history):
                    if msg.role == "user" and last_user is None:
                        last_user = msg.content
                    elif msg.role == "assistant" and last_assistant is None:
                        last_assistant = msg.content
                    
                    if last_user and last_assistant:
                        break
                
                return {
                    "conversation_messages": len(self._conversation_history),
                    "execution_history": len(self._execution_history),
                    "memory_usage_mb": self._estimate_memory_usage(),
                    "last_user_message": last_user,
                    "last_assistant_message": last_assistant,
                    "current_context_id": self._target_id(),
                    "available_contexts": list(self._contexts.keys()),
                }
        except ContextError:
            # Lock timeout in get_context_stats
            return {
                "conversation_messages": 0,
                "execution_history": 0,
                "memory_usage_mb": 0.0,
                "last_user_message": None,
                "last_assistant_message": None,
                "current_context_id": None,
                "available_contexts": [],
            }

    def get_conversation_history(self) -> List[Dict[str, Any]]:
        """Return raw conversation history as list of dicts for external consumers."""
        try:
            with safe_lock(self._lock, timeout=5.0):  # 5 sec timeout
                return [msg.model_dump() for msg in self._conversation_history]
        except ContextError:
            logger.warning("Lock timeout in get_conversation_history")
            return []
    
    def get_conversation_history_as_sdk_messages(
        self,
        last_n: Optional[int] = None,
        *,
        context_id: Optional[str] = None,
        from_last_compacted: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Get conversation history as list of messages in Agents SDK format.
        
        Converts ContextMessage objects to SDK format with support for multimodal content.
        This is used when session is disabled (e.g., for multimodal messages with images),
        and to seed a session that is empty (an agent joining a conversation).

        ``context_id`` names the conversation to project; without it the call
        projects the one it acts on (bound, else active). The projection is the
        dialogue only: a sub-agent report, a compaction marker and an
        interruption record are not something a participant said, so a session
        seeded from it never reads them back as the model's own words.

        ``from_last_compacted`` seeds from the last compaction marker instead:
        the summary that marker holds, then the conversation's dialogue - what
        the compaction kept beside its summary and what was said since - never
        the tool calls and results the summary replaced. A conversation without
        a marker, or a legacy marker that holds no summary, seeds from the
        recent dialogue window without modifying the stored conversation.
        
        Args:
            last_n: Number of last dialogue messages (default: max_history)
            from_last_compacted: Include the last compaction summary if present
            
        Returns:
            List of messages in SDK format: [{"role": "user", "content": ...}, ...]
        """
        try:
            with safe_lock(self._lock, timeout=5.0):
                conversation = list(self._target_bucket(context_id).get("conversation") or [])
                seed_summary: Optional[str] = None
                if from_last_compacted:
                    # The last marker wins: everything before it is covered by
                    # the summary it holds. The dialogue itself stays in the
                    # seed - compaction keeps it beside the summary
                    # (factory.sessions.compact_session) - and the marker,
                    # which holds that summary, is filtered out with the
                    # other non-dialogue messages below.
                    marker_index = None
                    for index, msg in enumerate(conversation):
                        if isinstance(msg, ContextMessage) and (msg.metadata or {}).get("type") == COMPACTED_TYPE:
                            marker_index = index
                    if marker_index is not None:
                        summary = str(
                            (conversation[marker_index].metadata or {}).get("summary") or ""
                        ).strip()
                        if summary:
                            seed_summary = summary
                            conversation = conversation[:marker_index] + conversation[marker_index + 1:]
                messages = [
                    msg
                    for msg in conversation
                    if isinstance(msg, ContextMessage)
                    and not is_tool_result(msg)
                    and not is_legacy_project_context_seed(msg)
                    and (msg.metadata or {}).get("type") not in (COMPACTED_TYPE, INTERRUPTED_TYPE)
                    and not (isinstance(msg.content, str) and not msg.content.strip())
                ]
                if not messages and not seed_summary:
                    return []
                limit = self.max_history if last_n is None else last_n
                messages = messages[-limit:] if limit > 0 else []
                
                # Convert ContextMessage to SDK format
                from utils.multimodal_converter import MultimodalConverter
                sdk_messages = []
                
                for msg in messages:
                    if msg.role == "assistant" and not isinstance(msg.content, str):
                        # An answer reaches the model as text; the images an
                        # image model generated with it stay in the chat.
                        sdk_messages.append({"role": "assistant", "content": strip_service_context_footer(msg.get_text_content())})
                        continue
                    # Convert to SDK format
                    if isinstance(msg.content, str):
                        # Simple text message
                        sdk_messages.append({
                            "role": msg.role,
                            "content": _assistant_content_without_footer(msg.role, msg.content)
                        })
                    else:
                        # Multimodal message - convert content parts
                        # Check if message has images for logging
                        has_imgs = msg.has_images() if hasattr(msg, "has_images") else False
                        if has_imgs:
                            logger.debug(f"Converting multimodal message with images to SDK format (role: {msg.role})")
                        
                        content = MultimodalConverter.context_message_to_agents_sdk(msg)
                        if isinstance(content, str):
                            sdk_messages.append({
                                "role": msg.role,
                                "content": _assistant_content_without_footer(msg.role, content)
                            })
                        else:
                            # List of content parts
                            # Verify images are present in converted content
                            img_count = sum(1 for part in content if isinstance(part, dict) and part.get("type") == "input_image")
                            if has_imgs and img_count == 0:
                                logger.warning("Image lost during conversion! Original had images but converted content doesn't")
                            elif img_count > 0:
                                logger.debug(f"Converted message has {img_count} image(s) in SDK format")
                            
                            sdk_messages.append({
                                "role": msg.role,
                                "content": _assistant_content_without_footer(msg.role, content)
                            })

                if seed_summary:
                    # The dialogue beside the summary is bounded the way
                    # compaction bounds it, so a huge conversation seeds its
                    # recent part and lets the turn's own compaction handle
                    # the rest; the summary itself is never trimmed away.
                    from core.conversation.context_budget import SEED_DIALOGUE_TOKENS, preserved_dialogue_items

                    sdk_messages = preserved_dialogue_items(
                        sdk_messages, budget=SEED_DIALOGUE_TOKENS
                    )
                    # The summary reaches the model as the user's own record of
                    # the compacted part, the way a compacted session holds it
                    # (core.compact.compact_conversation) - not as the
                    # assistant's words.
                    sdk_messages.insert(0, {
                        "role": "user",
                        "content": f"{COMPACTED_SUMMARY_NOTE}\n\n{seed_summary}",
                    })

                return sdk_messages
        except ContextError:
            logger.warning("Lock timeout in get_conversation_history_as_sdk_messages")
            return []
        except Exception as e:
            logger.error(f"Failed to convert conversation history to SDK format: {e}")
            return []
    
    def get_last_user_message(self) -> Optional[str]:
        """Get the last user message."""
        try:
            with safe_lock(self._lock, timeout=5.0):  # 5 sec timeout
                for msg in reversed(self._conversation_history):
                    if msg.role == "user":
                        return msg.content
            return None
        except ContextError:
            logger.warning("Lock timeout in get_last_user_message")
            return None
    
    def get_last_assistant_message(self) -> Optional[str]:
        """Get the last assistant message."""
        try:
            with safe_lock(self._lock, timeout=5.0):  # 5 sec timeout
                for msg in reversed(self._conversation_history):
                    if msg.role == "assistant":
                        return msg.content
            return None
        except ContextError:
            logger.warning("Lock timeout in get_last_assistant_message")
            return None
    
    def set_metadata(
        self, key: str, value: Any, *, persist: bool = True, context_id: Optional[str] = None
    ) -> None:
        """Set metadata of *context_id*, by default this task's conversation.

        ``persist=False`` keeps frequent bookkeeping (per tool call) in memory
        until the next save instead of rewriting the file each time.
        """
        with safe_lock(self._lock, timeout=5.0):
            self._target_bucket(context_id)["metadata"][key] = value
            # Only the metadata part is re-encoded: the messages stay as they are.
            self._touch_metadata(context_id)
            if persist:
                self._request_save()

    def get_metadata(self, key: str, default: Any = None, *, context_id: Optional[str] = None) -> Any:
        """Metadata of *context_id*, by default this task's conversation.

        Read from the catalog's row when the conversation is not open: a title
        or a routing key is asked for a hundred times a page, and none of those
        asks should parse a chat.
        """
        with safe_lock(self._lock, timeout=5.0):
            return self._target_bucket(context_id, load=False)["metadata"].get(key, default)

    def get_all_metadata(self, *, context_id: Optional[str] = None) -> Dict[str, Any]:
        """All metadata of *context_id*, by default this task's conversation."""
        with safe_lock(self._lock, timeout=5.0):
            return self._target_bucket(context_id, load=False)["metadata"].copy()

    def get_context_metadata(self, context_id: str) -> Dict[str, Any]:
        """A copy of one context's metadata; empty for an unknown context."""
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            return copy.deepcopy(bucket["metadata"]) if bucket else {}

    def update_context_metadata(
        self, context_id: str, updates: Dict[str, Any], *, create: bool = True
    ) -> bool:
        """Merge *updates* into one context's metadata and persist it.

        Returns False for an unknown context when ``create`` is False.
        """
        if context_id in self._contexts:
            # Metadata is written through the conversation's own bucket, so the
            # chat is read first: a row's metadata is a copy, not the record.
            self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            if context_id not in self._contexts and not create:
                return False
            self._create_context(context_id)
            self._contexts[context_id]["metadata"].update(updates)
            self._mark_metadata_changed(context_id)
            self._request_save()
        self._notify("metadata_changed", context_id=context_id)
        return True

    def ensure_context(self, context_id: str) -> None:
        """Create *context_id* if it does not exist, without activating it."""
        with safe_lock(self._lock, timeout=5.0):
            self._create_context(context_id)

    def conversation_view(self, context_id: str) -> Optional[Dict[str, Any]]:
        """Copies of one context's messages and metadata, or None if unknown."""
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            if bucket is None:
                return None
            return {
                "id": context_id,
                "messages": list(bucket["conversation"]),
                "metadata": copy.deepcopy(bucket["metadata"]),
                "updated_at": bucket.get("updated_at"),
            }

    def conversation_views(self) -> List[Dict[str, Any]]:
        """conversation_view of every context."""
        with safe_lock(self._lock, timeout=5.0):
            ids = list(self._contexts)
        return [view for view in map(self.conversation_view, ids) if view is not None]

    def delete_context(self, context_id: str) -> bool:
        """Delete a context; a new one becomes active if it was. False if unknown."""
        with safe_lock(self._lock, timeout=5.0):
            if self._contexts.pop(context_id, None) is None:
                return False
            with self._load_lock:
                self._hot.pop(context_id, None)
            # The row goes now, not with the write: a list built from the
            # catalog must not show a chat the user has just deleted.
            self._forget_catalog_rows([context_id])
            self._mark_changed(context_id)
            if self._current_context_id == context_id:
                # Never leave the manager pointing at a context that is gone.
                if self._auto_context:
                    self._activate_context(self._create_context())
                else:
                    self._current_context_id = None
            self._save_to_file()
        # Синхронно уведомляем поиск после снятия lock (удаление индекса до ответа).
        self._notify("deleted", context_ids=[context_id])
        return True

    def update_last_message_metadata(
        self,
        context_id: str,
        updates: Dict[str, Any],
        when: Callable[[ContextMessage], bool],
    ) -> bool:
        """Merge *updates* into the last message of a context if ``when`` accepts it."""
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            conversation = bucket["conversation"] if bucket else []
            if not conversation or not when(conversation[-1]):
                return False
            last = conversation[-1]
            last.metadata = {**(last.metadata or {}), **updates}
            self._mark_changed(context_id)
            self._request_save()
            return True

    def update_turn_message_metadata(
        self,
        context_id: str,
        turn_id: str,
        updates: Dict[str, Any],
        when: Callable[[ContextMessage], bool],
    ) -> bool:
        """Merge *updates* into the message of turn *turn_id* that ``when`` accepts.

        A turn's answer is normally the conversation's last message, but a
        sub-agent report can be appended after it. The message is found by its
        explicit ``turn_id``, so one turn's trace can never land on another
        turn's answer. Only a build that stored no turn ids falls back to the
        newest untagged message ``when`` accepts, and never past a tagged one.
        """
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            target = self._turn_message(context_id, turn_id, when)
            if target is None:
                return False
            target.metadata = {**(target.metadata or {}), **updates}
            self._mark_changed(context_id)
            self._request_save()
            return True

    def turn_message_id(
        self, context_id: str, turn_id: str, when: Callable[[ContextMessage], bool]
    ) -> Optional[str]:
        """The stable id of the message a turn's record belongs on, or None.

        The very message :meth:`update_turn_message_metadata` would merge into,
        found the same way, so a caller can key something else - a heavy trace
        step kept outside the conversation (web_chat.trace_store) - by the id the
        later write lands on. None for a message written before every message got
        an id (``with_message_id``): there is nothing to key it by then.
        """
        with safe_lock(self._lock, timeout=5.0):
            target = self._turn_message(context_id, turn_id, when)
            if target is None:
                return None
            message_id = (target.metadata or {}).get("message_id")
            return message_id if isinstance(message_id, str) and message_id else None

    def _turn_message(
        self, context_id: str, turn_id: str, when: Callable[[ContextMessage], bool]
    ) -> Optional[ContextMessage]:
        """The message of turn *turn_id* ``when`` accepts; the caller holds the lock."""
        bucket = self._contexts.get(context_id)
        conversation = bucket["conversation"] if bucket else []
        for message in reversed(conversation):
            if (message.metadata or {}).get("turn_id") == turn_id and when(message):
                return message
        # A build that stored no turn ids: the newest untagged message ``when``
        # accepts is the turn's record (a report after it is not, so this never
        # lands on a sub-agent's output). A tagged message ends the search:
        # older untagged ones are other turns.
        for message in reversed(conversation):
            if (message.metadata or {}).get("turn_id"):
                break
            if when(message):
                return message
        return None

    def update_message_metadata_by_id(
        self,
        context_id: str,
        message_id: str,
        updates: Dict[str, Any],
    ) -> bool:
        """Merge *updates* into the message of *context_id* with that stable id.

        The id is the one every message got at creation (``with_message_id``),
        so a later write - a UI block's values, saved after the turn ended -
        lands on the message it belongs to and on no neighbour. False when the
        conversation or the message is not there.
        """
        if not isinstance(message_id, str) or not message_id:
            return False
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            conversation = bucket["conversation"] if bucket else []
            target: Optional[ContextMessage] = None
            for message in reversed(conversation):
                if (message.metadata or {}).get("message_id") == message_id:
                    target = message
                    break
            if target is None:
                return False
            target.metadata = {**(target.metadata or {}), **updates}
            self._mark_changed(context_id)
            self._request_save()
            return True

    def mutate_message_metadata_by_id(
        self,
        context_id: str,
        message_id: str,
        mutate: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
    ) -> Optional[Dict[str, Any]]:
        """Atomically read, mutate and store one message's metadata.

        ``mutate`` runs while the manager's lock is held, so a check-then-write
        over metadata (a UI block's revision, a queue item, a claim) cannot
        interleave with another writer - which is what makes two simultaneous
        saves on different threads safe. It receives the metadata as stored and
        returns the new metadata, or ``None`` to leave the message untouched;
        it must not call back into the manager (the lock is not re-entrant).

        Returns the metadata as stored afterwards, or ``None`` when the
        conversation or the message is unknown.
        """
        if not isinstance(message_id, str) or not message_id:
            return None
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            conversation = bucket["conversation"] if bucket else []
            target: Optional[ContextMessage] = None
            for message in reversed(conversation):
                if (message.metadata or {}).get("message_id") == message_id:
                    target = message
                    break
            if target is None:
                return None
            current = target.metadata or {}
            updated = mutate(current)
            if updated is not None and updated is not current:
                target.metadata = updated
                self._mark_changed(context_id)
                self._request_save()
            return dict(target.metadata or {})

    def append_message_to(
        self,
        context_id: str,
        role: str,
        content: Union[str, List[Any]],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Add a message to *context_id*, active or not. False if it is unknown."""
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            if bucket is None:
                return False
            conversation = bucket["conversation"]
            conversation.append(
                ContextMessage(
                    role=role,
                    content=self._normalize_message_content(content),
                    timestamp=datetime.now().isoformat(),
                    metadata=with_message_id(metadata),
                )
            )
            bucket["updated_at"] = datetime.now().isoformat()
            self._mark_changed(context_id)
            self._request_save()
            return True

    # -- branches --------------------------------------------------------------
    # Editing a user message never rewrites history: it forks the conversation.
    # A branch is a context of its own - its own messages, agent sessions and
    # interruptions - holding a copy of every message before the edited one,
    # ids included. Its metadata names its family and place:
    #   branch_root    the conversation the family grew from (the rail's row)
    #   branch_parent  the context it was forked from
    #   branch_slot    the edited message's slot: the id every version of that
    #                  message shares (the original's id; see message_versions)
    # The root's metadata keeps ``active_branch``, the context the rail opens.

    #: Conversation settings a branch keeps from the context it is forked from.
    BRANCH_INHERITED = (
        "title", "title_locked", "created_by_web", "system_key", "agent_key",
        "routed_system", "routed_agent", "session_epochs", "workspace", "chat_space",
        # Where the chat works (core.factory.execution): a branch of a chat that
        # ran on a node works on that node, in that folder - its copy of the
        # history is the same turn for turn, and its tools belong in the same
        # place. The per-target folders come with it, so a branch remembers the
        # folder of every node the conversation was ever pointed at.
        "execution_target", "execution_workdir", "execution_workdirs",
    )

    def branch_root(self, context_id: str) -> str:
        """The conversation *context_id* belongs to: itself unless it is a branch."""
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            root = (bucket or {}).get("metadata", {}).get("branch_root")
            return root if root in self._contexts else context_id

    def family(self, context_id: str) -> List[str]:
        """Every context of *context_id*'s conversation: the root, then its branches."""
        root = self.branch_root(context_id)
        with safe_lock(self._lock, timeout=5.0):
            branches = [
                key for key, bucket in self._contexts.items()
                if bucket["metadata"].get("branch_root") == root and key != root
            ]
        return [root, *branches]

    def fork_context(self, context_id: str, message_id: str) -> Tuple[str, str]:
        """A new branch of *context_id* with every message before *message_id*.

        *message_id* is the user message being edited; the branch ends just
        before it, so the edited text becomes the branch's next message.
        Returns (branch id, slot). Raises KeyError for an unknown context or
        message, ValueError for a message that is not the user's.
        """
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            if bucket is None:
                raise KeyError(f"Unknown conversation {context_id}")
            conversation = bucket["conversation"]
            index = next(
                (i for i, message in enumerate(conversation)
                 if (message.metadata or {}).get("message_id") == message_id),
                None,
            )
            if index is None:
                raise KeyError(f"No message {message_id} in {context_id}")
            target = conversation[index]
            # A message the user typed as a turn; not a Continue, not one added
            # mid-turn - those have no turn start to cut the agent's session at.
            if target.role != "user" or (target.metadata or {}).get("type", "user_input") != "user_input":
                raise ValueError("Only a message the user sent as a turn can be edited")
            slot = (target.metadata or {}).get("edit_of") or message_id
            root = bucket["metadata"].get("branch_root") or context_id

            branch_id = self._create_context()
            branch = self._contexts[branch_id]
            branch["conversation"] = [message.model_copy(deep=True) for message in conversation[:index]]
            # A branch holds a copy of the parent's history, so it is pinned to
            # what the parent was pinned to - or stays legacy with it. A branch
            # must not become a way around a revision the parent cannot continue.
            parent_manifest = bucket.get("revision")
            self._new_contexts.discard(branch_id)
            if isinstance(parent_manifest, dict):
                # Same revision, renamed to the branch: the compatibility it
                # records is the parent's, so a turn on the branch is judged by it.
                inherited = copy.deepcopy(parent_manifest)
                # Never repair or re-sign a damaged/copied manifest by forking.
                # Keeping it verbatim preserves the refusal on the new branch.
                if (revision_contracts.manifest_digest_ok(parent_manifest)
                        and parent_manifest.get("context_id") == context_id):
                    inherited["context_id"] = branch_id
                    inherited["forked_from"] = context_id
                    inherited.pop("digest", None)
                    inherited["digest"] = revision_contracts.digest_of(inherited)
                branch["revision"] = inherited
            branch["metadata"] = {
                **{
                    key: copy.deepcopy(bucket["metadata"][key])
                    for key in self.BRANCH_INHERITED
                    if key in bucket["metadata"]
                },
                "branch_root": root,
                "branch_parent": context_id,
                "branch_slot": slot,
            }
            if root in self._contexts:
                self._contexts[root]["metadata"]["active_branch"] = branch_id
                self._mark_changed(root)
            self._mark_changed(branch_id)
            self._save_to_file()
            return branch_id, slot

    def copy_context(self, context_id: str, end: int) -> str:
        """A new conversation of its own holding *context_id*'s first *end* messages.

        Unlike a branch it is not part of the original's family: the rail shows
        it as a chat of its own, named after the original. Returns its id.
        """
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            if bucket is None:
                raise KeyError(f"Unknown conversation {context_id}")
            source = bucket["metadata"]
            copy_id = self._create_context()
            target = self._contexts[copy_id]
            target["conversation"] = [message.model_copy(deep=True) for message in bucket["conversation"][:end]]
            target["metadata"] = {
                **{key: copy.deepcopy(source[key]) for key in self.BRANCH_INHERITED if key in source},
                "forked_from": context_id,
            }
            # Новый чат, скопированный из проектного, остаётся в проекте:
            # его уровни памяти (core.factory.memory) не должны терять проектный.
            if source.get("project_id"):
                target["metadata"]["project_id"] = copy.deepcopy(source["project_id"])
            if source.get("title"):
                target["metadata"]["title"] = f"{source['title']} (fork)"
            self._mark_changed(copy_id)
            self._save_to_file()
            return copy_id

    def remove_messages(self, context_id: str, message_ids: Iterable[str]) -> int:
        """Delete the messages of *context_id* with these ids; how many went."""
        self.ensure_loaded(context_id)
        doomed = set(message_ids)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            if bucket is None:
                return 0
            conversation = bucket["conversation"]
            kept = [message for message in conversation if (message.metadata or {}).get("message_id") not in doomed]
            removed = len(conversation) - len(kept)
            if removed:
                # In place: an active context exposes this very list.
                conversation[:] = kept
                self._mark_changed(context_id)
                self._save_to_file()
            return removed

    def shift_session_marks(self, context_id: str, agent: str, epoch: int, after: int, delta: int) -> None:
        """Move *agent*'s marks at item *after* or later by *delta*: its session lost items."""
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            if bucket is None:
                return
            for message in bucket["conversation"]:
                mark = (message.metadata or {}).get("session_mark") or {}
                if mark.get("agent") == agent and int(mark.get("epoch", 0)) == epoch and mark.get("items", 0) >= after:
                    message.metadata["session_mark"] = {**mark, "items": mark["items"] + delta}
            self._mark_changed(context_id)
            self._save_to_file()

    def set_active_branch(self, context_id: str) -> None:
        """Make *context_id* the branch its conversation opens with."""
        root = self.branch_root(context_id)
        self.update_context_metadata(root, {"active_branch": context_id}, create=False)

    def open_branch(self, context_id: str) -> str:
        """The context to show for conversation *context_id*: its active branch."""
        root = self.branch_root(context_id)
        with safe_lock(self._lock, timeout=5.0):
            active = self._contexts.get(root, {}).get("metadata", {}).get("active_branch")
            return active if active in self._contexts else root

    def message_versions(self, context_id: str) -> Dict[str, Dict[str, Any]]:
        """For each user message of *context_id* that was edited: its versions.

        Every version of a message shares its slot (``edit_of``, or the id of the
        original). A version lives in the branches that contain it, and every
        branch that contains a message shares all messages before it, so the
        versions of one slot are real alternatives at the same point. Returns
        {message_id: {"index", "total", "targets"}}, ``targets`` naming for each
        version the most recently updated branch that shows it; messages with a
        single version are left out.
        """
        family = self.family(context_id)
        # Versions live in the branches, not in the chat: each one is read on
        # demand, one file at a time, so the answer is complete for a cold branch.
        for key in family:
            self.ensure_loaded(key)
        with safe_lock(self._lock, timeout=5.0):
            buckets = {key: self._contexts[key] for key in family if key in self._contexts}
            # slot -> version id -> (first seen, latest (updated_at, context))
            slots: Dict[str, Dict[str, Tuple[str, Tuple[str, str]]]] = {}
            for key, bucket in buckets.items():
                updated = bucket.get("updated_at") or ""
                for message in bucket["conversation"]:
                    metadata = message.metadata or {}
                    if message.role != "user" or metadata.get("type") != "user_input":
                        continue
                    version = metadata.get("message_id")
                    if not version:
                        continue
                    slot = metadata.get("edit_of") or version
                    seen = slots.setdefault(slot, {}).get(version)
                    best = max(seen[1], (updated, key)) if seen else (updated, key)
                    first = min(seen[0], message.timestamp) if seen else message.timestamp
                    slots[slot][version] = (first, best)
            result: Dict[str, Dict[str, Any]] = {}
            for message in buckets.get(context_id, {}).get("conversation", []):
                metadata = message.metadata or {}
                version = metadata.get("message_id")
                if message.role != "user" or not version or metadata.get("type") != "user_input":
                    continue
                versions = slots.get(metadata.get("edit_of") or version, {})
                if len(versions) < 2:
                    continue
                ordered = sorted(versions.items(), key=lambda item: item[1][0])
                result[version] = {
                    "index": [v for v, _ in ordered].index(version),
                    "total": len(ordered),
                    "targets": [info[1][1] for _, info in ordered],
                }
            return result

    def delete_family(self, context_id: str) -> List[str]:
        """Delete *context_id*'s conversation with all its branches; their ids."""
        removed = []
        for key in self.family(context_id):
            if self.delete_context(key):
                removed.append(key)
        return removed

    def pending_interruption(self, context_id: str) -> Optional[Interruption]:
        """The unresumed interruption *context_id* ends with, or None."""
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            last = _last_turn_message(bucket["conversation"]) if bucket else None
            return interruption_of(last) if last is not None and is_resumable(last) else None

    def take_interruption(self, context_id: str) -> Optional[Interruption]:
        """Claim the interruption *context_id* ends with, for the turn that resumes it.

        Returns it and marks it resumed in one step under the lock, so two turns
        can never both continue the same interruption. None when there is none.
        """
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            last = _last_turn_message(bucket["conversation"]) if bucket else None
            if last is None or not is_resumable(last):
                return None
            last.metadata = {
                **(last.metadata or {}),
                "resumed": True,
                "resumed_at": datetime.now().isoformat(),
            }
            self._mark_changed(context_id)
            self._save_to_file()
            return interruption_of(last)

    def recover_abandoned_turn(self, context_id: str) -> Optional[Interruption]:
        """Record the interruption of a turn that ended without leaving one.

        Call it only where no turn of *context_id* can be running in this
        process - before starting one, or for a conversation with no live turn.
        A turn counts as abandoned when the conversation ends with its request
        and its run record says either "running" - its process ended mid-run -
        or "failed" - it failed before failures were recorded as interruptions.
        A turn that stored an answer or an interruption is over, whatever the
        record says. Returns the recorded interruption, or None when there was
        nothing to recover.
        """
        self.ensure_loaded(context_id)
        with safe_lock(self._lock, timeout=5.0):
            bucket = self._contexts.get(context_id)
            if bucket is None:
                return None
            pending = bucket["metadata"].get("pending_agent_run")
            status = pending.get("status") if isinstance(pending, dict) else None
            if status not in (*ACTIVE_RUN_STATUSES, FAILED_RUN_STATUS):
                return None
            conversation = bucket["conversation"]
            last = _last_turn_message(conversation)
            pending["status"] = "interrupted"
            self._mark_changed(context_id)
            if last is None or last.role != "user":
                self._save_to_file()
                return None

            ledger = CallLedger()
            for event in pending.get("tool_events") or []:
                if not isinstance(event, dict):
                    continue
                if event.get("event_type") == "tool_called":
                    ledger.called(event.get("call_id"), event.get("tool_name"), event.get("arguments"))
                elif event.get("event_type") == "tool_output":
                    ledger.returned(event.get("call_id"), event.get("tool_name"))
            task = pending.get("task")
            if not isinstance(task, str) or not task.strip():
                task = last.get_text_content() if hasattr(last, "get_text_content") else str(last.content)
            failed = status == FAILED_RUN_STATUS
            interruption = Interruption(
                reason=StopReason.ERROR if failed else StopReason.CRASH,
                task=task,
                agent=str(pending.get("agent") or ""),
                detail=str(pending.get("last_error") or "") if failed else "",
                in_flight=ledger.in_flight,
                completed=ledger.completed,
            )
            conversation.append(
                ContextMessage(
                    role="assistant",
                    content=interruption.summary(),
                    timestamp=datetime.now().isoformat(),
                    metadata=with_message_id(interruption.message_metadata(
                        context_id=context_id, turn_id=pending.get("turn_id")
                    )),
                )
            )
            bucket["updated_at"] = datetime.now().isoformat()
            self._save_to_file()
            return interruption

    def append_metadata_event(
        self,
        key: str,
        event: Dict[str, Any],
        *,
        max_items: int = 100,
    ) -> List[Dict[str, Any]]:
        """Append an event dict to a metadata list and persist it."""
        self.ensure_loaded(self._target_id())
        with safe_lock(self._lock, timeout=5.0):
            metadata = self._metadata
            current = metadata.get(key)
            items: List[Dict[str, Any]]
            if isinstance(current, list):
                items = [item for item in current if isinstance(item, dict)]
            else:
                items = []

            items.append(event)
            if max_items > 0 and len(items) > max_items:
                items = items[-max_items:]

            metadata[key] = items
            self._touch_metadata()
            self._request_save()
            return list(items)

    def _normalize_message_content(self, content: Union[str, List[Any]]) -> Union[str, List[Any]]:
        """
        Normalize message content by converting file images to base64.

        This ensures that images remain accessible even after file system changes
        or when context is restored in a new session.

        Args:
            content: Message content (string or list of content parts)

        Returns:
            Normalized content with file images converted to base64
        """
        if isinstance(content, str):
            return content

        # Import here to avoid circular dependency
        from schemas import FileImageContent, ImageContent, ImageUrl

        normalized_parts = []
        for part in content:
            if isinstance(part, FileImageContent):
                # Convert file to base64
                base64_url = ImageUtils.file_to_base64(part.file_path)
                if base64_url:
                    # Replace FileImageContent with ImageContent containing base64
                    normalized_parts.append(ImageContent(
                        type="image_url",
                        image_url=ImageUrl(url=base64_url, detail=part.detail or "auto")
                    ))
                    logger.debug(f"Converted file image to base64: {part.file_path}")
                else:
                    logger.warning(f"Failed to convert image file to base64: {part.file_path}")
                    # Keep original part even if conversion failed
                    normalized_parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "image_file":
                # Handle dict-based file image content
                file_path = part.get("file_path")
                if file_path:
                    base64_url = ImageUtils.file_to_base64(file_path)
                    if base64_url:
                        normalized_parts.append({
                            "type": "image_url",
                            "image_url": {
                                "url": base64_url,
                                "detail": part.get("detail", "auto")
                            }
                        })
                        logger.debug(f"Converted file image dict to base64: {file_path}")
                    else:
                        logger.warning(f"Failed to convert image file dict to base64: {file_path}")
                        normalized_parts.append(part)
                else:
                    normalized_parts.append(part)
            else:
                # Keep other parts as-is
                normalized_parts.append(part)

        return normalized_parts if normalized_parts else content

    def _normalize_loaded_message(self, msg: ContextMessage) -> ContextMessage:
        """
        Normalize a loaded message by converting file images to base64.

        This is used when loading messages from persistence to ensure
        file images are converted to base64.

        Args:
            msg: ContextMessage to normalize

        Returns:
            Normalized ContextMessage
        """
        normalized_content = self._normalize_message_content(msg.content)
        metadata = msg.metadata or {}
        if normalized_content is not msg.content or not metadata.get("message_id"):
            # Messages stored before ids existed get one now, kept from here on.
            return ContextMessage(
                role=msg.role,
                content=normalized_content,
                timestamp=msg.timestamp,
                metadata=with_message_id(metadata),
            )
        return msg

    @staticmethod
    def _truncate_text(value: Any, limit: int) -> str:
        text = "" if value is None else str(value)
        if limit is not None and limit >= 0 and len(text) > limit:
            return text[:limit] + "…"
        return text

    @classmethod
    def _content_preview(
        cls,
        content: Any,
        *,
        preview_limit: int = 240,
    ) -> Dict[str, Any]:
        """Build a compact, image-safe preview of message content."""
        has_image = False
        image_count = 0
        part_types: List[str] = []
        text_parts: List[str] = []

        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    part_type = str(part.get("type") or "part")
                    part_types.append(part_type)
                    if part_type in {"image_url", "input_image", "image_file"}:
                        has_image = True
                        image_count += 1
                        continue
                    if part_type in {"text", "input_text"}:
                        text_parts.append(str(part.get("text") or part.get("content") or ""))
                    elif "text" in part:
                        text_parts.append(str(part.get("text") or ""))
                else:
                    part_type = getattr(part, "type", None) or type(part).__name__
                    part_types.append(str(part_type))
                    if str(part_type) in {"image_url", "input_image", "image_file"}:
                        has_image = True
                        image_count += 1
                        continue
                    text_value = getattr(part, "text", None)
                    if text_value is not None:
                        text_parts.append(str(text_value))
                    else:
                        text_parts.append(str(part))
        elif content is not None:
            text_parts.append(str(content))

        preview = "\n".join(part for part in text_parts if part).strip()
        if not preview and has_image:
            preview = f"[{image_count} image(s)]"
        elif not preview:
            preview = ""

        return {
            "preview": cls._truncate_text(preview, preview_limit),
            "length": len(preview),
            "has_image": has_image,
            "image_count": image_count,
            "part_types": part_types,
            "is_multimodal": not isinstance(content, str),
        }

    def _sanitize_message_unlocked(
        self,
        msg: Any,
        *,
        preview_limit: int = 240,
        include_full: bool = False,
    ) -> Dict[str, Any]:
        if hasattr(msg, "model_dump"):
            payload = msg.model_dump()
        elif isinstance(msg, dict):
            payload = dict(msg)
        else:
            payload = {
                "role": getattr(msg, "role", "unknown"),
                "content": getattr(msg, "content", ""),
                "timestamp": getattr(msg, "timestamp", None),
                "metadata": getattr(msg, "metadata", None),
            }

        content = payload.get("content")
        preview = self._content_preview(content, preview_limit=preview_limit)
        result = {
            "role": payload.get("role"),
            "timestamp": payload.get("timestamp"),
            "metadata": payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
            "preview": preview["preview"],
            "content_length": preview["length"],
            "has_image": preview["has_image"],
            "image_count": preview["image_count"],
            "is_multimodal": preview["is_multimodal"],
        }
        if include_full and isinstance(content, str) and not preview["has_image"]:
            result["content"] = content
        elif include_full and isinstance(content, list):
            # Only return non-image textual parts to avoid shipping huge base64 blobs.
            safe_parts = []
            for part in content:
                if isinstance(part, dict):
                    part_type = str(part.get("type") or "")
                    if part_type in {"image_url", "input_image", "image_file"}:
                        safe_parts.append(
                            {
                                "type": part_type,
                                "omitted": True,
                                "reason": "image_payload_omitted",
                            }
                        )
                    else:
                        safe_parts.append(part)
                else:
                    part_type = str(getattr(part, "type", type(part).__name__))
                    if part_type in {"image_url", "input_image", "image_file"}:
                        safe_parts.append(
                            {
                                "type": part_type,
                                "omitted": True,
                                "reason": "image_payload_omitted",
                            }
                        )
                    elif hasattr(part, "model_dump"):
                        safe_parts.append(part.model_dump())
                    else:
                        safe_parts.append(str(part))
            result["content_parts"] = safe_parts
        return result

    def _sanitize_execution_unlocked(
        self,
        execution: Any,
        *,
        preview_limit: int = 500,
        include_full: bool = False,
    ) -> Dict[str, Any]:
        if hasattr(execution, "model_dump"):
            payload = execution.model_dump()
        elif isinstance(execution, dict):
            payload = dict(execution)
        else:
            payload = {
                "agent_name": getattr(execution, "agent_name", None),
                "start_time": getattr(execution, "start_time", None),
                "end_time": getattr(execution, "end_time", None),
                "input_message": getattr(execution, "input_message", None),
                "output": getattr(execution, "output", None),
                "error": getattr(execution, "error", None),
                "context_id": getattr(execution, "context_id", None),
            }

        result = {
            "agent_name": payload.get("agent_name"),
            "start_time": payload.get("start_time"),
            "end_time": payload.get("end_time"),
            "duration": payload.get("duration"),
            "context_id": payload.get("context_id"),
            "error": self._truncate_text(payload.get("error"), preview_limit) if payload.get("error") else None,
            "input_preview": self._truncate_text(payload.get("input_message"), preview_limit),
            "output_preview": self._truncate_text(payload.get("output"), preview_limit),
            "input_length": len(str(payload.get("input_message") or "")),
            "output_length": len(str(payload.get("output") or "")),
            "has_error": bool(payload.get("error")),
        }
        # The turn's join key, only for a record that actually carries one: an
        # execution stored before turn ids existed reads exactly as it did.
        turn_id = payload.get("turn_id")
        if isinstance(turn_id, str) and turn_id.strip():
            result["turn_id"] = turn_id.strip()
        if include_full:
            result["input"] = payload.get("input_message")
            result["output"] = payload.get("output")
            result["error_full"] = payload.get("error")
        return result

    def _sanitize_assembly_unlocked(self, assembly: Dict[str, Any]) -> Dict[str, Any]:
        sections_in = assembly.get("sections") if isinstance(assembly.get("sections"), list) else []
        sections: List[Dict[str, Any]] = []
        total_from_sections = 0
        for section in sections_in:
            if not isinstance(section, dict):
                continue
            content = section.get("content")
            length = section.get("length")
            if length is None:
                length = len(str(content or section.get("preview") or ""))
            total_from_sections += int(length or 0)
            preview = section.get("preview")
            if preview is None and content is not None:
                preview = self._truncate_text(content, 240)
            sections.append(
                {
                    "key": section.get("key"),
                    "scope": section.get("scope") or "dynamic",
                    "length": int(length or 0),
                    "preview": self._truncate_text(preview, 240),
                    "content": content if isinstance(content, str) else None,
                }
            )

        instruction_length = assembly.get("instruction_length")
        if instruction_length is None:
            instruction_length = total_from_sections

        return {
            "context_id": assembly.get("context_id"),
            "history_strategy": assembly.get("history_strategy"),
            "instruction_length": instruction_length,
            "section_count": len(sections),
            "sections": sections,
            "metadata": dict(assembly.get("metadata") or {}) if isinstance(assembly.get("metadata"), dict) else {},
        }

    def _sanitize_pending_run_unlocked(
        self,
        pending: Any,
        *,
        include_full: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(pending, dict):
            return None
        events_in = pending.get("tool_events") if isinstance(pending.get("tool_events"), list) else []
        events: List[Dict[str, Any]] = []
        for item in events_in:
            if not isinstance(item, dict):
                continue
            events.append(
                {
                    "event_type": item.get("event_type"),
                    "timestamp": item.get("timestamp"),
                    "tool_name": item.get("tool_name"),
                    "arguments": self._truncate_text(item.get("arguments"), None if include_full else 500)
                    if item.get("arguments") is not None
                    else None,
                    "output": self._truncate_text(item.get("output"), None if include_full else 500)
                    if item.get("output") is not None
                    else None,
                }
            )
        return {
            "agent": pending.get("agent"),
            "context_id": pending.get("context_id"),
            "status": pending.get("status"),
            "retry_count": pending.get("retry_count"),
            "updated_at": pending.get("updated_at"),
            "input_preview": self._truncate_text(pending.get("input_preview"), 300)
            if pending.get("input_preview") is not None
            else None,
            "last_error": self._truncate_text(pending.get("last_error"), 500)
            if pending.get("last_error") is not None
            else None,
            "tool_events": events,
            "tool_event_count": len(events),
        }

    def _build_context_summary_unlocked(
        self,
        context_id: str,
        bucket: Dict[str, Any],
        *,
        is_active: bool,
    ) -> Dict[str, Any]:
        conversation = bucket.get("conversation") or []
        executions = bucket.get("executions") or []
        metadata = bucket.get("metadata") if isinstance(bucket.get("metadata"), dict) else {}

        if bucket.get("cold"):
            # A catalog row: its counts are exact, its last message is not here.
            # Naming one no longer opens the chat (see conversation_rows).
            return {
                "id": context_id,
                "is_active": is_active,
                "created_at": bucket.get("created_at"),
                "updated_at": bucket.get("updated_at"),
                "message_count": int(bucket.get("message_count") or 0),
                "execution_count": 0,
                "agent": metadata.get("last_invocation", {}).get("agent")
                if isinstance(metadata.get("last_invocation"), dict) else None,
                "user_id": metadata.get("user_id"),
                "history_strategy": None,
                "instruction_length": None,
                "section_count": 0,
                "has_assembly": isinstance(metadata.get("last_context_assembly"), dict),
                "pending_status": None,
                "tool_event_count": 0,
                "last_message_role": None,
                "last_message_preview": None,
                "metadata_keys": sorted(str(key) for key in metadata.keys()),
            }

        last_invocation = metadata.get("last_invocation") if isinstance(metadata.get("last_invocation"), dict) else {}
        assembly = metadata.get("last_context_assembly") if isinstance(metadata.get("last_context_assembly"), dict) else None
        pending = self._sanitize_pending_run_unlocked(metadata.get("pending_agent_run"))

        agent = (
            last_invocation.get("agent")
            or (assembly or {}).get("metadata", {}).get("agent_key")
            if isinstance((assembly or {}).get("metadata"), dict)
            else last_invocation.get("agent")
        )
        if agent is None and isinstance(assembly, dict):
            agent = (assembly.get("metadata") or {}).get("agent_key")

        last_message_preview = None
        last_message_role = None
        if conversation:
            last_msg = conversation[-1]
            sanitized = self._sanitize_message_unlocked(last_msg, preview_limit=160)
            last_message_preview = sanitized.get("preview")
            last_message_role = sanitized.get("role")

        return {
            "id": context_id,
            "is_active": is_active,
            "created_at": bucket.get("created_at"),
            "updated_at": bucket.get("updated_at"),
            "message_count": len(conversation),
            "execution_count": len(executions),
            "agent": agent,
            "user_id": metadata.get("user_id"),
            "history_strategy": (assembly or {}).get("history_strategy") if assembly else None,
            "instruction_length": (assembly or {}).get("instruction_length") if assembly else None,
            "section_count": len((assembly or {}).get("sections") or []) if assembly else 0,
            "has_assembly": assembly is not None,
            "pending_status": pending.get("status") if pending else None,
            "tool_event_count": pending.get("tool_event_count") if pending else 0,
            "last_message_role": last_message_role,
            "last_message_preview": last_message_preview,
            "metadata_keys": sorted(str(key) for key in metadata.keys()),
        }

    def _build_context_detail_unlocked(
        self,
        context_id: str,
        bucket: Dict[str, Any],
        *,
        is_active: bool,
        include_messages: bool = True,
        include_executions: bool = True,
        include_assembly: bool = True,
        include_raw_metadata: bool = False,
        preview_limit: int = 240,
        include_full_messages: bool = False,
        include_full_executions: bool = False,
        include_full_runtime: bool = False,
        max_messages: Optional[int] = None,
        max_executions: Optional[int] = None,
    ) -> Dict[str, Any]:
        summary = self._build_context_summary_unlocked(
            context_id,
            bucket,
            is_active=is_active,
        )
        metadata = bucket.get("metadata") if isinstance(bucket.get("metadata"), dict) else {}
        detail: Dict[str, Any] = {
            **summary,
            "metadata_summary": {
                "context_id": metadata.get("context_id") or context_id,
                "user_id": metadata.get("user_id"),
                "last_invocation": metadata.get("last_invocation")
                if isinstance(metadata.get("last_invocation"), dict)
                else None,
                "has_agent_instructions": bool(metadata.get("agent_instructions")),
                "metadata_keys": sorted(str(key) for key in metadata.keys()),
            },
            "pending_agent_run": self._sanitize_pending_run_unlocked(
                metadata.get("pending_agent_run"),
                include_full=include_full_runtime,
            ),
        }

        if include_assembly:
            assembly = metadata.get("last_context_assembly")
            detail["assembly"] = (
                self._sanitize_assembly_unlocked(assembly)
                if isinstance(assembly, dict)
                else None
            )

        if include_messages:
            messages = list(bucket.get("conversation") or [])
            if max_messages is not None and max_messages >= 0:
                messages = messages[-max_messages:]
            detail["messages"] = [
                self._sanitize_message_unlocked(
                    msg,
                    preview_limit=preview_limit,
                    include_full=include_full_messages,
                )
                for msg in messages
            ]

        if include_executions:
            executions = list(bucket.get("executions") or [])
            if max_executions is not None and max_executions >= 0:
                executions = executions[-max_executions:]
            detail["executions"] = [
                self._sanitize_execution_unlocked(
                    execution,
                    preview_limit=preview_limit,
                    include_full=include_full_executions,
                )
                for execution in executions
            ]

        if include_raw_metadata:
            # Keep raw keys, but never ship huge base64 blobs / full image payloads.
            safe_metadata: Dict[str, Any] = {}
            for key, value in metadata.items():
                if key == "last_context_assembly" and isinstance(value, dict):
                    safe_metadata[key] = self._sanitize_assembly_unlocked(value)
                elif key == "pending_agent_run":
                    safe_metadata[key] = self._sanitize_pending_run_unlocked(value)
                elif key == "agent_instructions" and isinstance(value, str):
                    safe_metadata[key] = self._truncate_text(value, 2000)
                else:
                    try:
                        dumped = json.dumps(value, ensure_ascii=False, default=str)
                    except Exception:
                        dumped = str(value)
                    safe_metadata[key] = (
                        json.loads(dumped)
                        if len(dumped) <= 4000 and dumped not in {"", "null"}
                        else self._truncate_text(dumped, 4000)
                    )
            detail["raw_metadata"] = safe_metadata

        return detail

    def _get_role_emoji(self, role: str) -> str:
        """Get emoji for message role."""
        return {
            "user": "👤",
            "assistant": "🤖", 
            "system": "⚙️"
        }.get(role, "❓")
    
    def _estimate_memory_usage(self) -> float:
        """Estimate memory usage in MB."""
        try:
            # Rough estimation based on string lengths
            total_chars = sum(len(msg.content) for msg in self._conversation_history)
            total_chars += sum(len(ex.input_message) + len(ex.output or "") 
                             for ex in self._execution_history)
            
            # Assume ~2 bytes per character + overhead
            return (total_chars * 2 + len(self._conversation_history) * 100) / (1024 * 1024)
        except Exception:
            return 0.0
    
    def _mark_changed(self, context_id: Optional[str]) -> None:
        """Re-encode *context_id* on the next save; unchanged contexts reuse their JSON."""
        self._encoded.pop(context_id, None)
        if context_id is not None:
            with self._parts_lock:
                self._versions[context_id] = self._versions.get(context_id, 0) + 1
                self._parts.pop(context_id, None)
            self._dirty.add(context_id)

    def _mark_metadata_changed(self, context_id: Optional[str]) -> None:
        """Only the metadata of *context_id* changed: its messages stay encoded.

        A turn writes the run record of every tool call, and re-encoding the
        messages of the whole conversation for each of them is what made a chat
        of tens of megabytes slow.
        """
        self._encoded.pop(context_id, None)
        if context_id is not None:
            with self._parts_lock:
                self._versions[context_id] = self._versions.get(context_id, 0) + 1
                parts = self._parts.get(context_id)
                if parts is not None:
                    parts.pop("metadata", None)
            self._dirty.add(context_id)

    # -- saving: what is encoded, and by whom ---------------------------------

    def _fill_parts(self, parts: Dict[str, str], source: Dict[str, Any]) -> Dict[str, str]:
        """Encode the parts *parts* lacks; the ones it has are reused as they are."""
        for name in _DOCUMENT_PARTS:
            if name not in parts:
                default = {} if name == "metadata" else []
                parts[name] = self._encode_part(name, source.get(name) or default)
        return parts

    @staticmethod
    def _encode_part(name: str, values: Any) -> str:
        """The JSON of one part of a conversation."""
        if name == "conversation":
            values = [msg.model_dump() if hasattr(msg, "model_dump") else msg for msg in values]
        elif name == "executions":
            values = [ex.model_dump() if hasattr(ex, "model_dump") else ex for ex in values]
        return json.dumps(values, ensure_ascii=False, default=str)

    def _compose(self, parts: Dict[str, str], source: Dict[str, Any]) -> str:
        """A conversation's JSON document from its encoded parts."""
        document = "".join(
            (
                '{"conversation_history":',
                parts["conversation"],
                ',"execution_history":',
                parts["executions"],
                ',"metadata":',
                parts["metadata"],
                ',"created_at":',
                json.dumps(source.get("created_at"), ensure_ascii=False, default=str),
                ',"updated_at":',
                json.dumps(source.get("updated_at"), ensure_ascii=False, default=str),
            )
        )
        revision = source.get("revision")
        if isinstance(revision, dict):
            # A pinned conversation carries its manifest; a legacy one gains none.
            document += ',"revision":' + json.dumps(revision, ensure_ascii=False, default=str)
        history = source.get("revision_history")
        if isinstance(history, list) and history:
            # Append-only: every superseded pin stays, oldest first.
            document += ',"revision_history":' + json.dumps(history, ensure_ascii=False, default=str)
        return document + "}"

    def _encoded_context(self, context_id: str, bucket: Dict[str, Any]) -> str:
        """The JSON of *context_id*, encoding only the parts that changed."""
        with self._parts_lock:
            parts = dict(self._parts.get(context_id) or {})
        parts = self._fill_parts(parts, bucket)
        with self._parts_lock:
            self._parts.setdefault(context_id, {}).update(parts)
        return self._compose(parts, bucket)

    def _request_save(self) -> None:
        """Save what changed - now for a plain file, in the background for a store.

        Called with the manager lock held, like :meth:`_save_to_file`. The store
        writes in a thread of its own already; the encoding of the conversation
        goes to a thread as well, so the caller - the event loop of a chat turn -
        gets on with its work instead of waiting for tens of megabytes of JSON.
        """
        if self._closed:
            # Closed (see close): its store is closed with it, so a late change
            # has nowhere to go and must not start a writer again.
            logger.debug("Save requested after close(); ignored")
            return
        if self.store is None or self.read_only:
            self._save_to_file()
            return
        with self._save_cond:
            self._save_seq += 1
            self._save_requested = True
            self._start_saver()
            self._save_cond.notify()

    def _start_saver(self) -> None:
        if self._atexit_cb is None:
            # Whatever is still only in memory is written when the process ends.
            # The hook is kept, so close() can take it off again: ``atexit``
            # would otherwise hold this manager (and every conversation in it)
            # until the process ends.
            self._atexit_cb = self._flush_at_exit
            atexit.register(self._atexit_cb)
        if self._closed:
            # A closed manager writes nothing more: no thread is started again.
            return
        if self._saver is None or not self._saver.is_alive():
            self._saver = threading.Thread(target=self._saver_loop, name="context-saver", daemon=True)
            self._saver.start()

    def _saver_loop(self) -> None:
        """Write what was asked for until close() says to end."""
        while not self._closed:
            with self._save_cond:
                # Woken by a request or by close(); a request still queued at
                # close was carried by the strict save close() makes first.
                self._save_cond.wait_for(lambda: self._save_requested or self._closed)
                if not self._save_requested:
                    return
                self._save_requested = False
                seq = self._save_seq
            failed = False
            try:
                self._save_async(seq)
            except Exception:
                # Nothing of that request is known to be on disk: it was put back
                # into the changed set and asked for again (see _save_async), and
                # must not be counted as written below.
                failed = True
                logger.exception("Saving conversations in the background failed")
            if failed:
                # Paused, so a store that keeps refusing does not spin this thread;
                # a request made meanwhile is still there when the pause is over.
                with self._save_cond:
                    self._save_cond.wait(timeout=SAVE_RETRY_PAUSE)
                continue
            with self._save_cond:
                # This run - or a strict save that overtook it - has every change
                # asked for up to *seq*; a later request carries the rest.
                self._save_written_seq = max(self._save_written_seq, seq)

    def _flush_at_exit(self) -> None:
        try:
            self.save()
        except Exception:
            logger.exception("Could not save conversations at exit")

    def _snapshot_jobs(self) -> List[Tuple[str, Optional[Dict[str, Any]], Dict[str, str], int]]:
        """What to write, from the state as it is now; the caller holds the manager lock.

        The messages are encoded outside the lock, so a job carries the parts it
        already has and the version they were taken at: a newer change of that
        conversation bumps the version and leaves its write to a later run.
        """
        if self._current_context_id is not None:
            self._dirty.add(self._current_context_id)
        jobs: List[Tuple[str, Optional[Dict[str, Any]], Dict[str, str], int]] = []
        ready = self._dirty.difference(self._revision_writes)
        for context_id in ready:
            bucket = self._contexts.get(context_id)
            if bucket is not None and bucket.get("cold"):
                bucket = self.ensure_loaded(context_id, evict=False)
            if bucket is None:
                jobs.append((context_id, None, {}, 0))
                continue
            with self._parts_lock:
                version = self._versions.get(context_id, 0)
                parts = dict(self._parts.get(context_id) or {})
            if "metadata" not in parts:
                parts["metadata"] = self._encode_part("metadata", bucket.get("metadata") or {})
            snapshot = {
                "conversation": list(bucket.get("conversation") or []),
                "executions": list(bucket.get("executions") or []),
                "created_at": bucket.get("created_at"),
                "updated_at": bucket.get("updated_at"),
                "revision": bucket.get("revision"),
                "revision_history": list(bucket.get("revision_history") or []),
            }
            jobs.append((context_id, snapshot, parts, version))
        self._dirty.difference_update(ready)
        return jobs

    def _save_async(self, seq: int) -> None:
        """Encode the changed conversations and hand them to the store, in this thread.

        The state is snapshotted under the lock and the messages are encoded
        outside it: the JSON of a big conversation takes tens of milliseconds to
        make, and a thread that only wanted to change one field must not wait.
        The metadata is encoded under the lock - it is small, and it is the one
        part another thread may edit in place.

        The save gate is held from the snapshot to the last write, so a strict
        save (:meth:`save`) waits for this run rather than overtaking it: no
        snapshot taken before that save can then land in the store behind it.
        """
        jobs: Optional[List[Tuple[str, Optional[Dict[str, Any]], Dict[str, str], int]]] = None
        with safe_lock(self._lock, timeout=5.0):
            # Taken under the manager lock - the one every other holder of the
            # gate holds too - so it cannot wait here for a save that needs the lock.
            self._save_gate.acquire()
            keeping = False
            try:
                with self._save_cond:
                    covered = self._save_written_seq >= seq
                if not covered:
                    jobs = self._snapshot_jobs()
                    keeping = True
            finally:
                if not keeping:
                    self._save_gate.release()
            if jobs is None:
                # A strict save carried this request while this thread waited.
                return
        try:
            self._write_jobs(jobs)
        except Exception as error:
            # The snapshot was written by nobody: a store that refuses the put
            # (or an encoding that fails) leaves every conversation of it as
            # changed, and the save is asked for again. Dropping _dirty there
            # lost the change for good: nothing but the next write of that
            # conversation carried it, and the exit flush only writes the dirty.
            failure: Optional[BaseException] = error
        else:
            failure = None
        finally:
            self._save_gate.release()
        if failure is not None:
            # After the gate: _requeue takes the manager lock, and a strict save
            # waiting for this gate while holding that lock would deadlock.
            self._requeue(jobs)
            raise failure

    def _requeue(self, jobs: List[Tuple[str, Optional[Dict[str, Any]], Dict[str, str], int]]) -> None:
        """Put the conversations of a failed background save back into the dirty set.

        The cached parts of a context stay: they are exactly what the failed
        write meant to store, and a newer change drops the ones it touched.
        """
        with safe_lock(self._lock, timeout=5.0):
            for context_id, _snapshot, _parts, _version in jobs:
                self._dirty.add(context_id)
            self._request_save()

    def _write_jobs(self, jobs: List[Tuple[str, Optional[Dict[str, Any]], Dict[str, str], int]]) -> None:
        """Hand the snapshots to the store; the caller holds the save gate."""
        for context_id, snapshot, parts, version in jobs:
            if snapshot is None:
                self.store.remove(context_id)
                self._forget_catalog_rows([context_id])
                self._notify("deleted", context_ids=[context_id])
                continue
            with self._parts_lock:
                if self._versions.get(context_id, 0) != version:
                    # Changed (or saved) meanwhile: a newer save carries it.
                    continue
            parts = self._fill_parts(parts, snapshot)
            self.store.put(context_id, self._compose(parts, snapshot))
            # What was written stays encoded for the hot conversations only
            # (see _settle_parts); the rest of the space is the store's to hold.
            self._settle_parts(context_id, version, parts)
            self._notify("saved", context_id=context_id, version=version)
        self.store.set_manifest(self._store_manifest())

    def _settle_parts(self, context_id: str, version: int, parts: Optional[Dict[str, str]] = None) -> None:
        """Settle the encoded parts of a conversation written at *version*.

        The parts exist so a change of one part does not re-encode the others
        while it waits to be written - a tool call writes the run record, not
        the messages of the whole chat. They are a copy of what the file now
        holds, though, so only the few most recently written conversations keep
        them (:data:`MAX_ENCODED_PARTS`): the one being worked on stays cheap,
        and a space of hundreds of chats does not carry the encoded JSON of all
        of them, which is what filled the server's memory.

        A conversation changed while it was being written is left alone: its
        change dropped its own parts already (_mark_changed), and the next save
        encodes it again.
        """
        with self._parts_lock:
            if self._versions.get(context_id, 0) == version:
                # A snapshot taken before this write is stale now.
                self._versions[context_id] = version + 1
                if parts is not None:
                    self._parts[context_id] = dict(parts)
            # Most recently written, last: the order is the age of a copy.
            kept = self._parts.pop(context_id, None)
            if kept is not None:
                self._parts[context_id] = kept
            while len(self._parts) > MAX_ENCODED_PARTS:
                self._parts.pop(next(iter(self._parts)), None)

    def _store_manifest(self) -> dict:
        return {"version": 1, "active_context_id": self._current_context_id}

    def _save_to_store(self) -> None:
        """Queue the changed conversations; the caller holds the manager lock.

        Wait for an older background snapshot before submitting, then mark
        earlier requests as carried. Durable waits belong outside these locks.
        """
        with self._save_gate:
            with self._save_cond:
                # Everything asked for up to here is written by this save.
                carried = self._save_seq
            if self._current_context_id is not None:
                # Its updated_at may have moved without anything else changing.
                self._dirty.add(self._current_context_id)
            ready = self._dirty.difference(self._revision_writes)
            for context_id in ready:
                bucket = self._contexts.get(context_id)
                if bucket is not None and bucket.get("cold"):
                    # A changed conversation is always parsed: its row is not a
                    # copy the change could be written from. Read it first.
                    bucket = self.ensure_loaded(context_id, evict=False)
                if bucket is None:
                    self.store.remove(context_id)
                    self._forget_catalog_rows([context_id])
                    with self._parts_lock:
                        self._parts.pop(context_id, None)
                    self._notify("deleted", context_ids=[context_id])
                    continue
                with self._parts_lock:
                    version = self._versions.get(context_id, 0)
                self.store.put(context_id, self._encoded_context(context_id, bucket))
                # Written at this version: a snapshot taken before this save is
                # stale, and only the hot conversations keep their parts.
                self._settle_parts(context_id, version)
                self._notify("saved", context_id=context_id, version=version)
            self._dirty.difference_update(ready)
            self.store.set_manifest(self._store_manifest())
            with self._save_cond:
                self._save_written_seq = max(self._save_written_seq, carried)
                self._save_cond.notify_all()

    def _load_from_store(self) -> None:
        """Every conversation of the store as a catalog row; no chat is parsed.

        A start with an up-to-date catalog opens no conversation at all: each
        row remembers the size and modification time of the file it was indexed
        from, and a file that still matches them is not read. The files that are
        new or have changed are read one at a time - indexed into the row that
        is kept, and let go again - so a space of a hundred chats never holds a
        hundred of them, and a chat is parsed when it is opened (ensure_loaded).
        """
        try:
            stored = self.store.ids()
        except Exception:
            logger.exception("Conversation store %s cannot be listed", self.store.directory)
            raise
        rows = self._catalog.rows() if self._catalog is not None else {}
        gone = set(rows).difference(stored)
        if gone and self._catalog is not None:
            self._catalog.delete_many(gone)
            for context_id in gone:
                rows.pop(context_id, None)
        changed: List[Tuple[str, Tuple[int, int]]] = []
        for context_id in sorted(stored):
            stat = self.store.stat(context_id)
            if stat is None:
                # Listed a moment ago and gone now: nothing to index.
                rows.pop(context_id, None)
                continue
            row = rows.get(context_id)
            if row is not None and (row.get("size"), row.get("mtime_ns")) == (stat[0], stat[1]):
                continue
            changed.append((context_id, stat))
        # Read every changed file before a damaged one is moved aside: a missing
        # secrets key stops the start with nothing touched (see read_all), so a
        # start that only lacks its key never leaves chats behind *.unreadable*.
        texts: Dict[str, str] = {}
        locked: List[str] = []
        damaged: List[Tuple[str, Exception]] = []
        for context_id, _stat in changed:
            try:
                text = self.store.read(context_id)
            except KeyMissing:
                locked.append(context_id)
                continue
            except (StoreError, OSError, EOFError, ValueError) as exc:
                damaged.append((context_id, exc))
                continue
            if text is not None:
                texts[context_id] = text
        if locked:
            raise KeyMissing(
                f"{len(locked)} conversation file(s) in {self.store.directory} are sealed with a key "
                f"this server does not have (first: {locked[0]}). Set GRID_SECRETS_KEY to the key they "
                "were written with - a rotated key goes after the new one, comma-separated."
            )
        for context_id, exc in damaged:
            self.store.quarantine(context_id, exc)
            rows.pop(context_id, None)
            if self._catalog is not None:
                self._catalog.delete(context_id)
        read = 0
        for context_id, stat in changed:
            text = texts.get(context_id)
            if text is None:
                # Gone, or moved aside as damaged: either way it is not a chat
                # a list may show.
                rows.pop(context_id, None)
                if self._catalog is not None:
                    self._catalog.delete(context_id)
                continue
            # Indexed from the document itself, not from a parsed bucket: a
            # start must not build every message object of every chat to count them.
            record = self._record_from_document(context_id, json.loads(text))
            record["size"], record["mtime_ns"] = stat
            if self._catalog is not None:
                self._catalog.put(record)
            rows[context_id] = record
            read += 1
        for context_id, record in rows.items():
            self._contexts[context_id] = self._cold_bucket(record)
        logger.info(
            "Loaded %d conversation(s) from %s (%d read, %d from the catalog)",
            len(rows), self.store.directory, read, len(rows) - read,
        )

    def _move_into_store(self) -> None:
        """Write the conversations read from *persist_path* into the store, then
        keep that file aside: from now on the store is the record."""
        self._dirty = set(self._contexts)
        self.save(strict=True)
        if getattr(self.store, "envelope_codec", None) is not None:
            # Protected-режим: plaintext single-file нельзя оставлять копией.
            # Пишем GRC2-стор, проверяем покрытие, затем атомарно убираем
            # plaintext в *.migrating и удаляем только после контрольной
            # проверки; обрыв до удаления подчищается при следующем старте
            # (_retire_plaintext_persist_files).
            self._finish_protected_move()
            return
        kept = self.persist_path.with_name(f"{self.persist_path.name}.migrated-{datetime.now():%Y%m%d-%H%M%S}")
        os.replace(self.persist_path, kept)
        logger.info(
            "Moved %d conversation(s) into %s; the old file is kept as %s",
            len(self._contexts), self.store.directory, kept.name,
        )

    def _fsync_persist_directory(self) -> None:
        """Синхронизировать каталог persist_path после rename/unlink."""
        if os.name != "posix":
            return
        try:
            descriptor = os.open(self.persist_path.parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    def _finish_protected_move(self) -> None:
        """Убрать plaintext single-file после проверенной записи GRC2-стора."""
        expected = set(self._contexts)
        stored = self.store.ids()
        missing = expected - stored
        if missing:
            raise StoreError(
                f"protected store {self.store.directory} is missing {len(missing)} "
                f"conversation(s) after save (first: {sorted(missing)[0]}); "
                "legacy plaintext file is kept"
            )
        staged = self.persist_path.with_name(self.persist_path.name + ".migrating")
        os.replace(self.persist_path, staged)
        self._fsync_persist_directory()
        if not expected.issubset(self.store.ids()):
            # Не удаляем единственную копию до подтверждения: staged останется
            # и будет обработан на следующем старте/миграции.
            raise StoreError(
                "conversation store lost data during protected move; "
                f"legacy plaintext kept as {staged.name}"
            )
        try:
            staged.unlink()
        except OSError:
            logger.warning("Could not remove staged legacy plaintext file %s", staged.name)
            raise
        self._fsync_persist_directory()
        logger.info(
            "Moved %d conversation(s) into %s; legacy plaintext file removed",
            len(self._contexts), self.store.directory,
        )

    def _retire_plaintext_persist_files(self) -> None:
        """Удалить plaintext-хвосты single-file, если GRC2-стор их уже покрывает.

        Речь только о protected-сторе: legacy-режим по-прежнему хранит
        ``conversations.json.migrated-*`` как страховку. Файл, чьи чаты не
        подтверждены в store, не удаляется.
        """
        if getattr(self.store, "envelope_codec", None) is None or not self.persist_path:
            return
        name = self.persist_path.name
        candidates = []
        if self.persist_path.is_file() and not self.persist_path.is_symlink():
            candidates.append(self.persist_path)
        for pattern in (f"{name}.migrated-*", f"{name}.migrating"):
            candidates.extend(
                path for path in sorted(self.persist_path.parent.glob(pattern))
                if path.is_file() and not path.is_symlink()
            )
        if not candidates:
            return
        stored = self.store.ids()
        for path in candidates:
            ids = self._legacy_persist_ids(path)
            if ids is None:
                logger.warning(
                    "Legacy plaintext file %s cannot be parsed; left in place", path.name
                )
                continue
            if not ids.issubset(stored):
                logger.error(
                    "Legacy plaintext file %s holds conversations missing from the "
                    "store (missing: %d); left in place",
                    path.name, len(ids - stored),
                )
                continue
            try:
                path.unlink()
            except OSError:
                logger.warning("Could not remove legacy plaintext file %s", path.name)
                continue
            self._fsync_persist_directory()
            logger.info(
                "Removed legacy plaintext file %s: its %d conversation(s) are GRC2 in the store",
                path.name, len(ids),
            )

    @staticmethod
    def _legacy_persist_ids(path: Path) -> Optional[set]:
        """Id чатов из single-file JSON; None, если файл не разобрать."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        contexts = data.get("contexts")
        if isinstance(contexts, dict):
            return {str(key) for key in contexts}
        context_id = data.get("context_id")
        if isinstance(context_id, str) and context_id:
            return {context_id}
        return None

    def _bucket_from(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """A context bucket from its stored JSON."""
        conversation = [
            self._normalize_loaded_message(ContextMessage(**msg) if isinstance(msg, dict) else msg)
            for msg in data.get("conversation_history", [])
        ]
        executions = [
            self._execution_without_footer(AgentExecution(**ex) if isinstance(ex, dict) else ex)
            for ex in data.get("execution_history", [])
        ]
        manifest = data.get("revision")
        history = data.get("revision_history")
        return {
            "conversation": conversation,
            "executions": executions,
            "metadata": data.get("metadata", {}),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            # Absent on a conversation stored before revisions existed: legacy.
            "revision": copy.deepcopy(manifest) if isinstance(manifest, dict) else None,
            # Every pin this conversation had before the current one, oldest
            # first; empty for a conversation that was pinned only once.
            "revision_history": copy.deepcopy(history) if isinstance(history, list) else [],
        }

    @staticmethod
    def _execution_without_footer(execution: Any) -> Any:
        """A loaded execution without a legacy service footer on its output.

        Legacy agent-tool results ended with the ``Context ID`` footer; the
        execution record feeds sub-agent context, which the model reads.
        """
        output = getattr(execution, "output", None)
        if isinstance(output, str):
            execution.output = strip_service_context_footer(output)
        return execution

    def _encode_context(self, bucket: Dict[str, Any]) -> str:
        """A conversation's whole JSON document (see _encoded_context)."""
        return self._compose(self._fill_parts({}, bucket), bucket)

    def _save_to_file(self, *, strict: bool = False) -> None:
        """Write every context to the persistence file, atomically.

        The active context is re-encoded; the others reuse the JSON cached when
        they last changed, so a save costs one encode, not one per context. The
        file is replaced in one step: a crash leaves the previous version.
        """
        if self.store is not None and not self.read_only:
            self._save_to_store()
            return
        if self.read_only or not self.persist_path:
            if strict:
                raise RuntimeError("Conversation persistence is required for restart")
            return
        self._mark_changed(self._current_context_id)
        try:
            parts = []
            for context_id, bucket in self._contexts.items():
                encoded = self._encoded.get(context_id)
                if encoded is None:
                    encoded = self._encoded[context_id] = self._encode_context(bucket)
                parts.append(json.dumps(context_id) + ":" + encoded)
            document = (
                '{"active_context_id":'
                + json.dumps(self._current_context_id)
                + ',"contexts":{'
                + ",".join(parts)
                + "}}"
            )
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            partial = self.persist_path.with_name(self.persist_path.name + ".tmp")
            with partial.open("w", encoding="utf-8") as saved:
                saved.write(document)
                if strict:
                    # Synced through the handle that wrote it: Windows refuses
                    # to flush a file opened only for reading.
                    saved.flush()
                    os.fsync(saved.fileno())
            os.replace(partial, self.persist_path)
            self._dirty.clear()
            if strict and os.name == "posix":
                fd = os.open(self.persist_path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except Exception as e:
            if strict:
                raise
            logger.error(f"Failed to save context to {self.persist_path}: {e}")

    def save(self, *, strict: bool = False) -> None:
        """Persist the current state now.

        ``strict`` is a barrier, not only a durable write: it waits for a
        background save that started earlier, and once it has returned no
        snapshot taken before it can still be written (see _save_async and
        _save_to_store). A restart reads at least the state submitted by this
        call; concurrent updates may have advanced it further.
        """
        if strict and self.store is not None and not self.read_only:
            while True:
                with safe_lock(self._lock):
                    pending = next(iter(self._revision_writes.values()), None)
                    if pending is None:
                        self._save_to_store()
                        break
                pending.wait()
            if not self.store.flush(durable=True):
                raise RuntimeError(f"Conversations could not be written to {self.store.directory}")
        else:
            with safe_lock(self._lock):
                self._save_to_file(strict=strict)

    def close(self, timeout: float = 10.0) -> None:
        """Finish writing and let go of everything this manager holds.

        A strict save puts what the turns wrote last on disk, then the saver
        thread is told to end, the store's writer is closed, and the ``atexit``
        hook this manager registered is taken off. Without that, ``atexit`` and
        a daemon thread keep a retired space - its conversations, and the JSON
        of every one of them - alive until the process exits (see
        web_chat.spaces, which retires the spaces of idle users).

        The manager writes nothing afterwards; calling close twice is harmless.
        """
        with self._close_lock:
            if self._closed:
                return
            # From here on nothing new is queued; a request already asked for is
            # carried by the save below, which waits for every older snapshot.
            self._closed = True
            persistent = self.store is not None or self.persist_path is not None
            if persistent and not self.read_only:
                try:
                    self.save(strict=True)
                except Exception:
                    logger.exception("Could not save conversations while closing the context manager")
            with self._save_cond:
                self._save_cond.notify_all()
            saver = self._saver
            if saver is not None and saver is not threading.current_thread():
                saver.join(timeout=timeout)
            store = self.store
            if store is not None:
                # Every write is on disk by now: the catalog can record what
                # each conversation's file is, so the next start reads none of
                # them (core.conversation_catalog).
                self._index_catalog()
                try:
                    store.close(timeout=timeout)
                except Exception:
                    logger.exception("Could not close the conversation store")
            catalog = self._catalog
            if catalog is not None:
                catalog.close()
            callback, self._atexit_cb = self._atexit_cb, None
            if callback is not None:
                atexit.unregister(callback)
            self._contexts.clear()
            with self._parts_lock:
                self._parts.clear()
                self._versions.clear()
            self._encoded.clear()
            self._dirty.clear()

    def _load_from_file(self, auto_activate: bool = True, normalize_and_save: bool = True) -> None:
        """
        Load context from persistence file.

        Args:
            auto_activate: If True, automatically activate the last used context.
                          If False, just load contexts without activating any.
        """
        try:
            with open(self.persist_path, 'r', encoding='utf-8') as f:
                data = json.load(f)

            contexts_data = data.get("contexts")
            if contexts_data:
                self._contexts = {}
                for context_id, bucket in contexts_data.items():
                    # Messages are normalized: file images become base64.
                    self._contexts[context_id] = self._bucket_from(bucket)
                    # Read from the file, so they are parsed buckets: the hot
                    # set is what evict() may let go of (there is no catalog
                    # to read them back from in this mode).
                    self._note_hot(context_id)

                # Only activate context if auto_activate is True
                if auto_activate:
                    active_id = data.get("active_context_id")
                    if active_id and active_id in self._contexts:
                        self._activate_context(active_id)
                    elif self._contexts:
                        # Pick the most recently updated context
                        sorted_contexts = sorted(
                            self._contexts.items(),
                            key=lambda item: item[1].get("updated_at", ""),
                            reverse=True,
                        )
                        self._activate_context(sorted_contexts[0][0])
                    else:
                        default_context = self._create_context()
                        self._activate_context(default_context)

                logger.info(f"Loaded {len(self._contexts)} context(s) from persistence")
            else:
                # Backwards compatibility with legacy single-context format
                default_context = self._create_context(data.get("context_id"))
                # Load and normalize messages to convert file images to base64
                conversation = []
                for msg in data.get("conversation_history", []):
                    loaded_msg = ContextMessage(**msg) if isinstance(msg, dict) else msg
                    normalized_msg = self._normalize_loaded_message(loaded_msg)
                    conversation.append(normalized_msg)
                executions = [
                    self._execution_without_footer(AgentExecution(**ex) if isinstance(ex, dict) else ex)
                    for ex in data.get("execution_history", [])
                ]
                bucket = self._contexts[default_context]
                bucket["conversation"] = conversation
                bucket["executions"] = executions
                bucket["metadata"] = data.get("metadata", {})
                bucket["updated_at"] = datetime.now().isoformat()

                # Only activate if auto_activate is True
                if auto_activate:
                    self._activate_context(default_context)

            # Save normalized context back to file if we normalized any images
            # This ensures file images are converted to base64 in persistence
            if self.persist_path and auto_activate and normalize_and_save and not self.read_only:
                self._save_to_file()
                logger.info("Context loaded and normalized, saved back to persistence")

        except Exception as e:
            logger.error(f"Failed to load context from {self.persist_path}: {e}")
            if not self.read_only:
                # Keep the unreadable file: the next save would overwrite it.
                kept = self.persist_path.with_name(
                    f"{self.persist_path.name}.unreadable-{datetime.now():%Y%m%d-%H%M%S}"
                )
                try:
                    os.replace(self.persist_path, kept)
                    logger.error(f"Unreadable context file kept as {kept}")
                except OSError:
                    logger.error("Could not move the unreadable context file aside")
            # Reset to empty state on failure
            self._contexts = {}
            self._current_context_id = None
            fallback_context = self._create_context()
            self._activate_context(fallback_context)
    
  
    
    def _build_tool_context_json(self, task_input: str) -> str:
        """Build tool execution context in JSON format."""
        with self._lock:
            if not self._execution_history:
                return task_input
            
            context_parts = [
                "🔧 Operation context:",
                f"Current task: {task_input}",
                "",
                "Execution history (JSON format):"
            ]
            
            tools_json = []
            for ex in self._execution_history[-5:]:  # Last 5 executions
                tool_obj = {
                    "agent": ex.agent_name,
                    "input": ex.input_message,
                    "output": ex.output,
                    "timestamp": ex.start_time
                }
                tools_json.append(tool_obj)
            
            import json
            context_parts.append(json.dumps(tools_json, ensure_ascii=False, indent=2))
            
            context_parts.extend([
                "",
                "💡 Use this information about previous operations.",
                f"Task: {task_input}"
            ])
            
            return "\n".join(context_parts)

    def _build_conversation_context_human(self, task_input: str, depth: int) -> str:
        """Conversation context as a readable dialogue excerpt."""
        with self._lock:
            if not self._conversation_history:
                return task_input
            recent_messages = self._conversation_history[-depth:] if depth > 0 else self._conversation_history
            lines = ["Conversation context:", f"Current task: {task_input}", ""]
            for msg in recent_messages:
                role = {
                    "user": "User",
                    "assistant": "Assistant",
                    "system": "System"
                }.get(msg.role, msg.role)
                raw_content = msg.content
                if msg.role == "assistant" and isinstance(raw_content, str):
                    # A legacy answer's service footer never reaches the model.
                    raw_content = strip_service_context_footer(raw_content)
                content = raw_content.strip()
                if len(content) > 2000:
                    content = content[:2000] + "…"
                lines.append(f"{role}: {content}")
            lines.append("")
            lines.append("Use this information to understand the task context.")
            return "\n".join(lines)

    def _build_full_context_human(self, task_input: str, include_tools: bool) -> str:
        """Full human-readable context: dialogue and recent tool results."""
        with self._lock:
            lines = ["FULL CONTEXT:", f"Current task: {task_input}", "", "Conversation history:"]
            if self._conversation_history:
                for msg in self._conversation_history:
                    role = {
                        "user": "User",
                        "assistant": "Assistant",
                        "system": "System"
                    }.get(msg.role, msg.role)
                    raw_content = msg.content
                    if msg.role == "assistant" and isinstance(raw_content, str):
                        # A legacy answer's service footer never reaches the model.
                        raw_content = strip_service_context_footer(raw_content)
                    content = raw_content.strip()
                    if len(content) > 2000:
                        content = content[:2000] + "…"
                    lines.append(f"{role}: {content}")
            else:
                lines.append("(empty)")
            if include_tools and self._execution_history:
                lines.extend(["", "Recent operation results:"])
                for ex in self._execution_history[-10:]:
                    raw_output = ex.output or ""
                    if isinstance(raw_output, str):
                        # A legacy agent-tool result's footer never reaches the model.
                        raw_output = strip_service_context_footer(raw_output)
                    summary_output = raw_output.strip()
                    if len(summary_output) > 2000:
                        summary_output = summary_output[:2000] + "…"
                    lines.append(f"Tool/Agent: {ex.agent_name}")
                    lines.append(f"Input: {ex.input_message}")
                    if summary_output:
                        lines.append(f"Output: {summary_output}")
                    if ex.error:
                        lines.append(f"Error: {ex.error}")
                    lines.append("")
            lines.append("ATTENTION: Use the information above to solve the task.")
            return "\n".join(lines)

    def _build_smart_context_human(self, task_input: str, depth: int, include_tools: bool) -> str:
        """Human-readable smart context selection."""
        task_lower = task_input.lower()
        conversation_keywords = [
            "continue", "next", "previous", "before", "already", "was",
            "what did you say", "answer", "reply to", "which", "this", "that",
            "read", "analyzed", "evaluated", "created", "edited"
        ]
        tool_keywords = [
            "edited", "read", "wrote", "weighs", "size", "bytes",
            "analyzed", "evaluated", "checked", "found", "created file"
        ]
        reference_keywords = [
            "which", "this", "that", "the same", "the very", "read", "analyzed",
            "created", "edited", "checked", "found", "that file",
            "this file", "the read file", "the analyzed file", "the created file"
        ]
        needs_conversation = any(k in task_lower for k in conversation_keywords)
        needs_tools = any(k in task_lower for k in tool_keywords)
        needs_reference = any(k in task_lower for k in reference_keywords)
        if needs_reference or (needs_conversation and needs_tools):
            return self._build_full_context_human(task_input, include_tools)
        elif needs_conversation:
            return self._build_conversation_context_human(task_input, depth)
        elif needs_tools and include_tools:
            # Light tool-only summary
            with self._lock:
                lines = ["Operation context:", f"Current task: {task_input}", ""]
                for ex in self._execution_history[-5:]:
                    raw_output = ex.output or ""
                    if isinstance(raw_output, str):
                        # A legacy agent-tool result's footer never reaches the model.
                        raw_output = strip_service_context_footer(raw_output)
                    summary_output = raw_output.strip()
                    if len(summary_output) > 1200:
                        summary_output = summary_output[:1200] + "…"
                    lines.append(f"Tool/Agent: {ex.agent_name}")
                    if summary_output:
                        lines.append(f"Output: {summary_output}")
                    lines.append("")
                lines.append("Use this information about previous operations.")
                return "\n".join(lines)
        else:
            return task_input

    def get_context_for_agent_tool(
        self, 
        strategy: str = "smart", 
        depth: int = 5, 
        include_tools: bool = True, 
        task_input: str = ""
    ) -> str:
        """
        Get context for agent tool based on strategy.
        
        Args:
            strategy: Context strategy (minimal, conversation, smart)
            depth: Context depth for conversation strategy
            include_tools: Whether to include tool history
            task_input: Input task text
            
        Returns:
            Formatted context string
        """
        if strategy == "minimal":
            return task_input
        elif strategy == "conversation":
            return self._build_conversation_context_human(task_input, depth)
        elif strategy == "smart":
            return self._build_smart_context_human(task_input, depth, include_tools)
        else:
            # Default to smart strategy
            return self._build_smart_context_human(task_input, depth, include_tools)

    def add_tool_result_as_message(
        self, tool_name: str, output_text: str, *, context_id: Optional[str] = None
    ) -> None:
        """Record tool result into conversation as assistant message for follow-ups."""
        if not output_text:
            return
        # Tagged so chat views can tell a sub-agent report from an answer.
        self.add_message(
            "assistant",
            f"Tool result of {tool_name}: {output_text}",
            metadata={"kind": "tool_result", "tool": tool_name},
            context_id=context_id,
        )
