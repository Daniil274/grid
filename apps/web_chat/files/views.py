"""What the chat API returns: stored messages, systems and agents as JSON.

Pure functions of a space's records - no request, no server state - so every
route and the voice control describe things the same way.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Callable, Optional

from core.compact import COMPACTED_TYPE
from core.interruption import (
    CONTEXT_SEED_TYPE,
    CONTINUATION_TYPE,
    interruption_of,
    is_legacy_project_context_seed,
)
from core.tool_check import backend_report, summarize
from schemas.schemas import ImageContent
from web_chat.systems import SystemRegistry
from web_chat.errors import error_text
from web_chat.media.ui_state import ORIGIN_KEY, UI_KEY
from web_chat.trace import (  # noqa: F401 - the lazy rule is shared with the live stream
    LAZY_FIELD_BYTES,
    LAZY_STEP_FIELDS,
    normalize_steps,
    slim_steps,
)

logger = logging.getLogger("grid.web_chat.views")

UNTITLED = "New chat"

#: Conversation metadata the chat itself reads (see web_chat/js/chat.js) plus
#: the fields the history and revision APIs need. Everything else in the
#: record - queued payloads, checkpoints, whatever a tool left - stays server
#: side: a conversation's ``metadata`` must not grow a second copy of its trace.
CONVERSATION_METADATA_FIELDS = (
    "title",
    "system_key",
    "agent_key",
    "routed_system",
    "routed_agent",
    "workspace",
    "project_id",
    "project",
    "created_by_web",
    "branch_root",
    "branch_slot",
    "branch_parent",
    "active_branch",
    "migration",
    "origin",
    # Where the chat's tools act, and the folder it works in on each target
    # (core.factory.execution). The page paints the chips from these before any
    # other request lands: without them a chat opened on a node showed "Cloud"
    # until the execution endpoint answered, and a chat switched away from and
    # back read as the server's.
    "execution_target",
    "execution_workdir",
    "execution_workdirs",
)


def project_metadata(metadata: Optional[dict]) -> dict[str, Any]:
    """The conversation metadata the client may see, by explicit whitelist."""
    if not metadata:
        return {}
    return {key: metadata[key] for key in CONVERSATION_METADATA_FIELDS if key in metadata}


def conversation_title(view: dict[str, Any]) -> str:
    """The chat's name: the user's title, else its first words, else "New chat"."""
    metadata = view["metadata"]
    if metadata.get("title") and metadata.get("title") != UNTITLED:
        return metadata["title"]
    for msg in view["messages"]:
        if getattr(msg, "role", None) == "user" and not is_legacy_project_context_seed(msg):
            text = msg.get_text_content() if hasattr(msg, "get_text_content") else str(getattr(msg, "content", ""))
            text = " ".join(text.split())
            return text[:42] + ("..." if len(text) > 42 else "")
    return UNTITLED


def serialize_message(msg: Any, *, resumable: bool = False, versions: Optional[dict] = None) -> dict[str, Any]:
    """A stored message as the chat renders it.

    ``interruption`` marks a turn that stopped early; ``resumable`` is set
    only on the one Continue can still resume. ``kind`` "continuation" is
    the user entry of a Continue, shown as a marker, not a bubble.
    ``images`` are the data URLs of the images the message carries.
    ``compaction`` carries the token counts of the marker the thread shows
    where its context was compacted (``kind`` "compaction").
    ``id`` is the message's stable id; ``versions`` lists the branches with
    other versions of an edited user message (ContextManager.message_versions).
    A carried-context seed (``kind`` "context") also exposes ``context`` -
    where it came from - which the card reads instead of a user bubble.
    """
    if hasattr(msg, "get_text_content"):
        content = msg.get_text_content()
    else:
        content = str(getattr(msg, "content", ""))
    images = [
        part.image_url.url
        for part in (msg.get_images() if hasattr(msg, "get_images") else [])
        if isinstance(part, ImageContent)
    ]
    if images and content == "[multimodal content]":
        content = ""  # an image without words
    metadata = getattr(msg, "metadata", None) or {}
    kind = (
        "continuation"
        if metadata.get("type") == CONTINUATION_TYPE
        else "compaction"
        if metadata.get("type") == COMPACTED_TYPE
        else "context"
        if metadata.get("type") == CONTEXT_SEED_TYPE
        else None
    )
    # Older builds stored a flat "trace_events" list; normalize_steps keeps
    # those conversations renderable by the current timeline component.
    trace = metadata.get("trace") or normalize_steps(metadata.get("trace_events"))
    # The turn's whole time as the live "done" frame reported it. A stored
    # conversation shows this number instead of summing step timings again;
    # anything that is not a real non-negative number stays unknown.
    duration = metadata.get("duration_ms")
    if (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
        or duration < 0
    ):
        duration = None
    record = interruption_of(msg)
    # The prompt size of the turn's last model call: the context the answer
    # was written at. A missing or impossible value stays unknown, so the
    # chat shows nothing rather than a made-up number.
    context_tokens = metadata.get("context_tokens")
    if isinstance(context_tokens, bool) or not isinstance(context_tokens, int) or context_tokens <= 0:
        context_tokens = None
    # Итог хода из серверного учёта, сохранённый рядом с trace: клиент берёт
    # его как есть и не суммирует shared-копии токенов по строкам. Ноль здесь
    # настоящий (known-генерации отчитались нулём), отсутствие поля — старый
    # ход без сохранённого итога, тогда клиент дедуплицирует сам по шагам.
    def _stored_count(name: str) -> int | None:
        value = metadata.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    turn_tokens_in = _stored_count("tokens_in")
    turn_tokens_out = _stored_count("tokens_out")
    tokens_missing = _stored_count("tokens_missing") or 0
    generations_known = _stored_count("generations_known") or 0
    # Финальная генерация главного агента — отдельные поля реплики, не итог хода.
    final_tokens_in = _stored_count("final_tokens_in")
    final_tokens_out = _stored_count("final_tokens_out")
    final_usage_state = metadata.get("final_usage_state")
    if final_usage_state not in ("known", "unknown", "none"):
        final_usage_state = None
    # The answering response's boundary, stored with the turn (web_chat.trace):
    # a reload shows the TTFT the live block showed, not a re-derived one.
    ttft = metadata.get("ttft_ms")
    if isinstance(ttft, bool) or not isinstance(ttft, (int, float)) or ttft < 0:
        ttft = None
    # Who answered, for the badge history shows beside the timestamp. Only an
    # assistant bubble has an executor author: a user entry keeps its own
    # "You", a marker its kind. The key is the stable executor identity the
    # colour is hashed from. One derivation with the replayed events
    # (observer.turn_author), from this message alone; both stay empty when
    # the message stored nothing attributable, never an invented "Grid".
    author = author_key = ""
    if getattr(msg, "role", "") == "assistant" and kind is None:
        from web_chat.observer import turn_author

        author, author_key = turn_author(msg, trace=trace)
    # When the turn was accepted (epoch ms, web_chat.session.AgentTurn),
    # stored beside its duration: the start the live timer counted from.
    started_at = metadata.get("started_at_ms")
    if (
        isinstance(started_at, bool)
        or not isinstance(started_at, (int, float))
        or not math.isfinite(started_at)
        or started_at < 0
    ):
        started_at = None
    else:
        started_at = int(started_at)
    return {
        "id": metadata.get("message_id"),
        "versions": versions,
        "role": getattr(msg, "role", "assistant"),
        "content": content,
        "author": author or None,
        "author_key": author_key,
        "timestamp": getattr(msg, "timestamp", None),
        "trace": trace,
        "duration_ms": duration,
        "started_at_ms": started_at,
        "context_tokens": context_tokens,
        "tokens_in": turn_tokens_in,
        "tokens_out": turn_tokens_out,
        "tokens_missing": tokens_missing,
        "generations_known": generations_known,
        "final_tokens_in": final_tokens_in,
        "final_tokens_out": final_tokens_out,
        "final_usage_state": final_usage_state,
        "ttft_ms": ttft,
        "kind": kind,
        "context": (
            {
                "source_title": metadata.get("source_title"),
                "source_id": metadata.get("source_id"),
                "project": metadata.get("project_id") or metadata.get("project"),
            }
            if kind == "context"
            else None
        ),
        "compaction": (
            {"tokens_before": metadata.get("tokens_before"), "tokens_after": metadata.get("tokens_after")}
            if metadata.get("type") == COMPACTED_TYPE
            else None
        ),
        "images": images,
        # Interfaces this answer presented (web_chat.ui_state), with the values
        # they hold: a reload, a reconnect and a second tab all restore the
        # same block. Bounded when it was presented, so it is stored as it is.
        "ui": [
            block
            for block in (metadata.get(UI_KEY) or [])
            if isinstance(block, dict) and isinstance(block.get("document"), dict)
        ],
        # Where a request came from, when a UI button sent it: the values the
        # agent received, shown with the message rather than guessed at.
        "origin": metadata.get(ORIGIN_KEY) if getattr(msg, "role", "") == "user" else None,
        "interruption": (
            {**record.to_dict(), "resumable": resumable} if record is not None else None
        ),
    }


def issue_payload(compute: Callable[[], Any]) -> dict[str, Any]:
    """Tool issues as JSON: each one, plus one line per distinct problem for display.

    A check that itself breaks is reported, never fatal.
    """
    try:
        issues = compute()
    except Exception as exc:
        logger.warning("Tool check failed: %s", exc)
        return {"items": [], "summary": [f"tool check failed: {exc}"]}
    return {"items": [issue.to_dict() for issue in issues], "summary": summarize(issues)}


def backend_payload(compute: Callable[[], Any]) -> list[dict[str, Any]]:
    """Which executor carries out each multi-executor tool here, and why not the better one.

    Not a problem list: a tool on a fallback executor still works. It is what
    turns an implicit choice into a visible one - a person can see that their
    tracker runs on bd, not on the built-in one, before a call shows them.
    A report that itself breaks is reported as empty, never fatal.
    """
    try:
        return [choice.to_dict() for choice in compute()]
    except Exception as exc:
        logger.warning("Backend report failed: %s", exc)
        return []


def agent_options(
    registry: SystemRegistry, system_key: Optional[str] = None, personal: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """Agents of one system, as the picker shows them; *personal* are the user's own."""
    system = system_key or registry.default_key()
    models = registry.config(system).config.models or {}
    options: list[dict[str, Any]] = []
    for agent_key, agent in registry.agents(system).items():
        model = models.get(agent.primary_model)
        options.append(
            {
                "key": agent_key,
                "name": agent.name or agent_key,
                "description": agent.description or "",
                "model_key": agent.primary_model,
                "model_keys": agent.model_keys(),
                "model_name": getattr(model, "name", None) or agent.primary_model,
                "model_description": getattr(model, "description", "") or "",
                "tool_count": len(agent.tools or []),
                "mcp_enabled": bool(getattr(agent, "mcp_enabled", False)),
                "routable": bool(getattr(agent, "routable", True)),
                "personal": agent_key in personal,
                # Tools that will fail and why; shown before the agent is used.
                "issues": issue_payload(lambda key=agent_key: registry.agent_issues(system, key)),
            }
        )
    return options


def system_options(
    registry: SystemRegistry, personal: frozenset[str] = frozenset(), *, reveal_paths: bool = True
) -> list[dict[str, Any]]:
    """Every selectable system with its agents - the whole picker payload.

    ``reveal_paths`` False leaves out where the configs live on the server:
    users who are not admins have no business with its file system.
    """
    options: list[dict[str, Any]] = []
    for system in registry.systems():
        try:
            agents = agent_options(registry, system.key, personal)
            default_agent = registry.config(system.key).get_default_agent()
            error = ""
            issues = issue_payload(
                lambda key=system.key: [issue for issue in registry.issues(key) if issue.agent is None]
            )
            backends = backend_payload(lambda key=system.key: backend_report(registry.config(key)))
        except Exception as exc:  # a broken system stays visible and labelled
            logger.warning("System '%s' could not be loaded: %s", system.key, exc)
            agents, default_agent, error, issues = [], None, error_text(exc), {"items": [], "summary": []}
            backends = []
        options.append(
            {
                "key": system.key,
                "name": system.name,
                "description": system.description,
                # "draft": an admin's untested created system; "mine": the user's own.
                "badge": system.badge,
                "config_path": str(system.config_path) if reveal_paths else "",
                "default_agent": default_agent,
                "agents": agents,
                "error": error,
                "issues": issues,
                # Which executor each tool will use here; empty when nothing to choose.
                "backends": backends,
            }
        )
    return options
