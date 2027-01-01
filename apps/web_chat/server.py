"""HTTP and websocket routes of the web chat.

Every API route and the chat socket act for one user, found by the server's
``Identify`` (web_chat.identity), and work in that user's space, lent by the
server's pool for the duration of the request (web_chat.spaces). A route never
reaches a space but through that lease, so what it reads and changes belongs
to the user who asked. Before identifying anyone, a request that changes
something and every socket must come from the chat's own pages
(web_chat.security).

Without accounts the server has one local user, who owns it. With accounts
(web_chat.accounts) a user signs in on ``/login``, and the pages and the API
refuse anyone who has not.

The system configs are the deployment's (web_chat.deployment), shared by all
spaces; saving them marks every space stale, and each is rebuilt on the new
configs once nothing uses it.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import hashlib
import hmac
import os
import logging
import time
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Literal, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request, WebSocket, status
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.requests import HTTPConnection

from web_chat.build_info import read_build_info
from web_chat.delivery import MessageQueue
from web_chat.deployment import Deployment
from web_chat.files import download_origin
from web_chat.identity import DEFAULT_USER, Identify, User, admins_only, single_user
from web_chat.schemas import (
    ActionReviewRequest,
    BranchRequest,
    ConversationCreateRequest,
    ExecutionRequest,
    MigrationRequest,
    WorkspaceRequest,
    ConversationRenameRequest,
    PrepareAgentRequest,
    PushSubscribeRequest,
    PushUnsubscribeRequest,
    SettingsStructuredUpdateRequest,
    SettingsYamlUpdateRequest,
    SettingsModelChainUpdateRequest,
    ModelPreferencesUpdateRequest,
    config_schema,
    UiStateRequest,
)
from web_chat.security import OriginGuard, TrustedHostMiddleware, refusal
from web_chat.space import IsolationUnavailable, UserSpace, WorkspaceChoiceError
from web_chat.spaces import SpacePool
from core.interruption import COMPACTED_TYPE, is_legacy_project_context_seed
from core import migration
from web_chat.trace import is_tool_result
from core.checkpoints import CheckpointError
from web_chat.session import CHECKPOINTS_KEY
from web_chat.observer import public_message_events
from web_chat.media import ui_state
from web_chat.files.views import (
    UNTITLED,
    agent_options,
    conversation_title,
    project_metadata,
    serialize_message,
    slim_steps,
    system_options,
)

logger = logging.getLogger("grid.web_chat.server")
ROOT = Path(__file__).resolve().parent
INDEX_HTML = ROOT / "index.html"
LOGIN_HTML = ROOT / "login.html"
REVIEW_HTML = ROOT / "review.html"
SYSTEMS_HTML = ROOT / "systems.html"
USAGE_HTML = ROOT / "usage.html"
TASKS_HTML = ROOT / "tasks.html"
GRID_HTML = ROOT / "grid.html"
FILES_HTML = ROOT / "files.html"
DEVICES_HTML = ROOT / "devices.html"
LAZY_HTML = ROOT / "lazy.html"
NOTIFY_CHECK_HTML = ROOT / "notify-check.html"
#: The client files that make a phone capable of system notifications: the
#: worker that shows them, and what makes the page installable (an iPhone
#: notifies only for Grid added to the Home Screen).
SW_JS = ROOT / "sw.js"
MANIFEST = ROOT / "manifest.webmanifest"

#: How often idle and stale spaces are looked for and retired.
SWEEP_INTERVAL_SECONDS = 60.0
#: How often the performance loop wakes to measure the event loop's lag.
PERF_PROBE_INTERVAL_SECONDS = 5.0
#: How long each lag probe waits before reading its overrun.
PERF_PROBE_SECONDS = 1.0
#: How often a full performance sample is written (the history's minute).
PERF_SAMPLE_SECONDS = 60.0

#: The message id the chat reserves for a step of the turn still running: its
#: steps have no stored message to be asked about until the turn ends
#: (``_liveStepSource`` in web_chat/js/chat.js).
LIVE_MESSAGE_ID = "live"

#: The only parts of the package a browser may fetch: the client's code and its
#: styles, with the two voice scripts and the favicon assets beside them.
#: Everything else in ``web_chat`` - the server's own modules, its records -
#: is never public.
PUBLIC_STATIC_DIRS = ("js", "styles")
PUBLIC_STATIC_FILES = (
    "voice.js",
    "voice-capture.js",
    "profiles.css",
    "favicon.svg",
    "favicon.ico",
    "apple-touch-icon.png",
)

#: Never served, even from a public directory: server code, secrets and data
#: are not client assets, whatever directory a file ended up in.
PRIVATE_SUFFIXES = frozenset(
    {
        ".py", ".pyc", ".pyo", ".pth", ".pyd", ".so", ".dylib",
        ".db", ".sqlite", ".sqlite3", ".env", ".ini", ".toml", ".yaml", ".yml",
        ".json", ".pem", ".key", ".log", ".sh", ".bat", ".ps1",
    }
)


def is_public_static(path: str) -> bool:
    """Whether *path* (relative to the package) is a client resource.

    An allowlist of paths rather than a blocklist of extensions: ``/static``
    used to serve the whole package, so ``/static/server.py`` answered with
    the server's source. Only the client directories and files above pass;
    server code and data have no public name.
    """
    parts = [part for part in path.replace("\\", "/").split("/") if part not in {"", "."}]
    if not parts or any(part == ".." or part.startswith(".") for part in parts):
        return False
    if Path(parts[-1]).suffix.lower() in PRIVATE_SUFFIXES:
        return False
    if len(parts) == 1:
        return parts[0] in PUBLIC_STATIC_FILES
    return parts[0] in PUBLIC_STATIC_DIRS


# ─── Runtime telemetry (/api/admin/server) ──────────────────────────────────
# A server that serves many spaces grows in ways only the kernel knows: a chat
# held in RAM, a heap that grew and never shrank, a write-ahead log nobody
# checkpointed. The admin page asks what the process holds *now*, and the
# answer is read on demand - a /proc file, the allocator's own counters, the
# size of a few files - never through a library that would measure more than
# was asked (psutil is not used).

#: What one mebibyte is, for the round numbers a page shows.
_MIB = 1024.0 * 1024.0
#: A SQLite database on disk is its file, its write-ahead log and their index.
_SQLITE_SUFFIXES = ("", "-wal", "-shm")
#: ``struct mallinfo2`` of glibc, field by field (``mallinfo`` has the same
#: order with narrower fields).
_MALLINFO_FIELDS = (
    "arena", "ordblks", "smblks", "hblkhd", "usmblks",
    "fsmblks", "uordblks", "fordblks", "keepcost",
)


class _Mallinfo2(ctypes.Structure):
    """``struct mallinfo2``: the size_t counters of the allocator."""

    _fields_ = [(name, ctypes.c_size_t) for name in _MALLINFO_FIELDS]


class _Mallinfo(ctypes.Structure):
    """``struct mallinfo``: the older, int-wide counters of the allocator."""

    _fields_ = [(name, ctypes.c_int) for name in _MALLINFO_FIELDS]


def _read_proc(path: str) -> str:
    """*path* read as text; "" when it is not there (another OS, another kernel)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _parse_proc(text: str) -> dict[str, int]:
    """The numeric fields of a /proc status file: bytes for ``kB`` lines, else counts."""
    fields: dict[str, int] = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        value = value.strip()
        try:
            if value.endswith("kB"):
                fields[key.strip()] = int(value[:-2].strip()) * 1024
            else:
                fields[key.strip()] = int(value)
        except ValueError:
            continue  # Name, State and the like are text: they are not numbers
    return fields


def _sum_or_none(*values: Optional[int]) -> Optional[int]:
    """The sum of what is measured; None when none of it is."""
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def heap_info() -> Optional[dict[str, int]]:
    """glibc's malloc accounting in bytes: arena, hblkhd, uordblks, fordblks...

    ``mallinfo2`` (glibc 2.33+, size_t-wide) is asked for first, ``mallinfo``
    (int-wide, deprecated but still there) on an older glibc. None where there
    is no libc to ask; the rest of :func:`process_memory` is /proc's.
    """
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None)
    except (OSError, TypeError):
        return None
    for name, structure in (("mallinfo2", _Mallinfo2), ("mallinfo", _Mallinfo)):
        function = getattr(libc, name, None)
        if function is None:
            continue
        try:
            function.restype = structure
            function.argtypes = []
            info = function()
        except (OSError, ValueError, AttributeError):
            continue
        return {field: max(0, int(getattr(info, field))) for field in _MALLINFO_FIELDS}
    return None


def process_memory() -> dict[str, Any]:
    """The process's memory as the kernel and the allocator report it, in bytes.

    ``rss`` is what the process really occupies and ``peak`` the most it ever
    did; ``pss`` counts shared pages proportionally, so a page cache shared
    with everything else is not read as this process's own. ``heap`` is
    glibc's accounting: ``arena`` what it took from the kernel, ``uordblks``
    what the program uses of it, ``hblkhd`` what went to mmap.
    """
    status = _parse_proc(_read_proc("/proc/self/status"))
    rollup = _parse_proc(_read_proc("/proc/self/smaps_rollup"))
    return {
        "rss": status.get("VmRSS"),
        "peak": status.get("VmHWM"),
        "size": status.get("VmSize"),
        "swap": status.get("VmSwap"),
        "pss": rollup.get("Pss"),
        "private": _sum_or_none(
            rollup.get("Private_Clean"),
            rollup.get("Private_Dirty"),
            rollup.get("Private_Hugetlb"),
        ),
        "shared": _sum_or_none(rollup.get("Shared_Clean"), rollup.get("Shared_Dirty")),
        "heap": heap_info(),
    }


def _process_age() -> Optional[float]:
    """Seconds since this process started, from /proc; None where there is none."""
    try:
        # The 22nd field of /proc/self/stat is the start time in clock ticks;
        # the command name before it may hold spaces, so the split is on ")".
        fields = _read_proc("/proc/self/stat").rsplit(")", 1)[1].split()
        start_ticks = float(fields[19])
        uptime = float(_read_proc("/proc/uptime").split()[0])
        return round(max(0.0, uptime - start_ticks / os.sysconf("SC_CLK_TCK")), 3)
    except (IndexError, ValueError, OSError, AttributeError):
        return None


def process_counters() -> dict[str, Any]:
    """The process's identity and how long it has been up; no memory measured."""
    try:
        open_fds = len(os.listdir("/proc/self/fd"))
    except OSError:
        open_fds = None
    return {
        "pid": os.getpid(),
        "threads": _parse_proc(_read_proc("/proc/self/status")).get("Threads"),
        "open_fds": open_fds,
        "started_age_seconds": _process_age(),
    }


def database_sizes(paths: dict[str, Optional[str]]) -> dict[str, Optional[int]]:
    """The bytes each named SQLite file costs: its file, ``-wal`` and ``-shm``.

    A file that is not there yet (a space nobody wrote in) is None rather than
    0: the page says which databases exist, not only how big they are.
    """
    sizes: dict[str, Optional[int]] = {}
    for name, path in paths.items():
        total, found = 0, False
        for suffix in _SQLITE_SUFFIXES if path else ():
            try:
                total += os.path.getsize(str(path) + suffix)
                found = True
            except OSError:
                continue
        sizes[str(name)] = total if found else None
    return sizes


def database_wal_bytes(paths: dict[str, Optional[str]]) -> int:
    """The bytes the write-ahead logs of *paths* cost together.

    An uncheckpointed WAL is write latency the server will pay later; the
    performance history keeps it beside the databases' total size.
    """
    total = 0
    for path in paths.values():
        if not path:
            continue
        try:
            total += os.path.getsize(str(path) + "-wal")
        except OSError:
            continue
    return total


def _timeline_db_path() -> Optional[str]:
    """The database the execution timeline is written to (core.tracing.tracer)."""
    try:
        from core.tracing.tracer import _DEFAULT_DB
    except Exception:  # noqa: BLE001 - a page without that number still answers
        return None
    return str(_DEFAULT_DB)


class RevalidatedStaticFiles(StaticFiles):
    """Static files the browser must revalidate before reuse.

    The UI is ES modules importing each other. Left to heuristic caching, a
    browser mixes a fresh ``chat.js`` with a stale module it imports after an
    update. ``no-cache`` still allows cheap 304s via ETag/Last-Modified.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


class PublicStaticFiles(RevalidatedStaticFiles):
    """Serves the client's files and refuses everything else in the package."""

    def lookup_path(self, path: str):
        if not is_public_static(path):
            return "", None
        return super().lookup_path(path)


#: Sent with every response, whatever proxy stands in front: no framing by
#: other sites (clickjacking the sign-in page), no content-type guessing, no
#: full URLs in Referer headers to other sites.
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def stored_answer_model(message: Any) -> Optional[dict[str, Any]]:
    """The model that answered a turn, as a stored message carries it.

    The turn keeps ``answer_model`` - ``{"key", "from"}``, the model that
    answered and, after a switch, the one it left - beside its trace, so a
    page that reads the chat later shows the chip the live ``model`` frames
    showed. Only a record with a key is an answer's model; a ``from`` that is
    no name, or is the key itself, is no switch. Anything else is absent: the
    chat shows nothing rather than a made-up label.
    """
    raw = (getattr(message, "metadata", None) or {}).get("answer_model")
    if not isinstance(raw, dict):
        return None
    key = raw.get("key")
    if not isinstance(key, str) or not key.strip():
        return None
    origin = raw.get("from")
    switched = isinstance(origin, str) and origin.strip() and origin != key
    answer: dict[str, Any] = {"key": key, "from": origin if switched else None}
    # Фактическая атрибуция хода: только непустые строки, как их записал поток.
    for field in ("provider", "label", "effort"):
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            answer[field] = value
    return answer


def stored_model_selection(message: Any) -> Optional[dict[str, Any]]:
    """Снимок выбора хода рядом с ответом (web_chat.model_preference, C6).

    ``{mode, requested_key, resolved_key, chain, skipped, chosen, effort,
    provider, label}``: что выбрал чат, по какой цепочке шёл штатный Auto,
    какие модели были пропущены при построении, кто фактически ответил и
    с каким усилием. Хранится только с ``answer_model``; форма без выбранной
    модели снимком не считается.
    """
    raw = (getattr(message, "metadata", None) or {}).get("model_selection")
    if not isinstance(raw, dict):
        return None
    chosen = raw.get("chosen")
    if not isinstance(chosen, str) or not chosen.strip():
        return None
    mode = raw.get("mode")
    chain = [key for key in (raw.get("chain") or []) if isinstance(key, str) and key]
    skipped = [
        {"key": item["key"], "reason": item.get("reason") or ""}
        for item in (raw.get("skipped") or [])
        if isinstance(item, dict) and isinstance(item.get("key"), str) and item.get("key")
    ]
    selection: dict[str, Any] = {
        "mode": mode if mode in ("auto", "manual") else "auto",
        "requested_key": raw.get("requested_key") if isinstance(raw.get("requested_key"), str) else None,
        "resolved_key": raw.get("resolved_key") if isinstance(raw.get("resolved_key"), str) else None,
        "chain": chain,
        "skipped": skipped,
        "chosen": chosen,
    }
    for field in ("effort", "provider", "label"):
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            selection[field] = value
    return selection


def _revision_view(manager: Any, context_id: str) -> dict[str, Any]:
    """What a conversation is pinned to, for the history API (secret-free)."""
    from core import revisions

    status_of = getattr(manager, "revision_status", None)
    manifest_of = getattr(manager, "revision_manifest", None)
    if not callable(status_of) or not callable(manifest_of):
        return {"status": "unavailable"}
    try:
        summary = revisions.manifest_summary(manifest_of(context_id))
        summary["status"] = status_of(context_id)
        return summary
    except Exception:  # a broken record must not hide the conversation
        return {"status": "malformed"}


def _compaction_markers(manager: Any, context_id: str) -> list[dict[str, Any]]:
    """The compaction markers a conversation's thread holds, oldest first.

    Each is the display-only entry a compaction wrote (``type``
    COMPACTED_TYPE), as the chat renders it from the stored thread: the token
    counts and when the marker was written.
    """
    view = manager.conversation_view(context_id) or {}
    markers: list[dict[str, Any]] = []
    for message in view.get("messages") or []:
        metadata = getattr(message, "metadata", None) or {}
        if metadata.get("type") != COMPACTED_TYPE:
            continue
        markers.append(
            {
                "tokens_before": metadata.get("tokens_before"),
                "tokens_after": metadata.get("tokens_after"),
                "timestamp": getattr(message, "timestamp", None),
            }
        )
    return markers


def _default_agent_key(factory: Any) -> Optional[str]:
    """The agent to compact a chat no agent has routed to yet.

    The factory's own default when the core names one
    (``factory.default_agent_key``); else the system config's default agent,
    else the first agent it defines. None when it defines no agent at all.
    """
    default = getattr(factory, "default_agent_key", None)
    if default:
        return default
    config = getattr(factory, "config", None)
    if config is None:
        return None
    try:
        agents = list(config.list_agents() or {})
        default = config.get_default_agent()
    except Exception:  # a config that cannot be read has no default to offer
        logger.warning("Could not read the system's default agent", exc_info=True)
        return None
    if default in agents:
        return default
    return agents[0] if agents else None


class WebChatServer:
    def __init__(
        self,
        deployment: Deployment,
        spaces: SpacePool,
        *,
        auth: Optional[Any] = None,
        identify: Optional[Identify] = None,
        allowed_origins: tuple[str, ...] = (),
        trusted_hosts: Iterable[str] = (),
        action_review_token: Optional[str] = None,
        warm_user: Optional[str] = DEFAULT_USER,
        reviews: Optional[Any] = None,
        activity: Optional[Any] = None,
        submissions_dir: Optional[Path] = None,
        restart_path: Optional[Path] = None,
        shares_dir: Optional[Path] = None,
        restart_callback: Optional[Callable[[], None]] = None,
        usage: Optional[Any] = None,
        vault: Optional[Any] = None,
        chatgpt: Optional[Any] = None,
        devices_dir: Optional[Path] = None,
        browser_machines: int = 0,
        lazy_path: Optional[Path] = None,
        telegram_path: Optional[Path] = None,
        perf_path: Optional[Path] = None,
        snapshot: Optional[Any] = None,
        local_cli_login: bool = False,
        pilot: Optional[Any] = None,
    ) -> None:
        """``auth`` is a web_chat.accounts.http.SessionAuth for a server with
        accounts; without it ``identify`` decides, by default the single local
        user. ``allowed_origins`` are other sites' origins trusted like the
        server's own (a reverse proxy's public address). ``trusted_hosts`` are
        the ``Host`` values this server answers to, besides loopback names;
        their hosts and those of ``allowed_origins`` are the only names served
        (a proxy whose public name is not the one it forwards). The default is
        no further names: a programmatic ``create_app``/``WebChatServer``
        answers loopback names only until the names it is published under are
        given - the Host check is never skipped. ``warm_user``'s space is
        built and its default agent warmed at startup; None warms nobody.
        ``reviews`` is the web_chat.review.desk.ReviewDesk users file reviews
        of answers with; None offers no reviews. ``activity`` records what the
        systems do (web_chat.system_activity); ``submissions_dir`` keeps the user
        systems offered to everyone (web_chat.system_hub). ``vault`` keeps the
        credentials users store for themselves (web_chat.vault); ``chatgpt``
        runs the ChatGPT subscription login (web_chat.chatgpt). ``devices_dir``
        keeps the devices users pair (core.devices.pairing); ``browser_machines``
        is how many browser machines the server runs at once, 0 for none
        (core.devices.machines). ``lazy_path`` is the store of the lazy agents
        (web_chat.lazy); None runs none. ``local_cli_login``: this is the local,
        ``perf_path`` is the performance history (web_chat.perf_monitor); None
        keeps no history, and the admin page then says monitoring is off.
        ``local_cli_login``: this is the local,
        single-user server, so the Claude Code CLI login of the machine is that
        one user's own and the Usage page may show and read it; a server with
        accounts leaves it False and never offers the machine login."""
        if auth is not None and identify is not None:
            raise ValueError("Pass auth or identify, not both")
        self.deployment = deployment
        self.spaces = spaces
        self.auth = auth
        self.action_review_token = action_review_token
        self._identify = auth.identify if auth is not None else identify or single_user()
        # Every Host served is explicit: loopback names, the configured ones,
        # and the public names of allowed origins - never the one the request
        # itself claims (web_chat.security.TrustedHosts). An empty list is a
        # real answer (loopback only), not "no check": the middleware is always
        # installed, so a forgotten argument cannot leave the port open.
        hosts = tuple(dict.fromkeys((*trusted_hosts, *(urlsplit(origin).netloc for origin in allowed_origins))))
        self._guard = OriginGuard(allowed_origins, trusted_hosts=hosts)
        self._warm_user = warm_user
        self._sweeper: Optional[asyncio.Task] = None
        self._perf_task: Optional[asyncio.Task] = None
        self.reviews = reviews
        # Which code this process runs, read once: a restart that seems to change
        # nothing can then be checked against the commit the server actually loaded.
        self.build_info = read_build_info()
        from web_chat.billing.usage import UsageStore

        self.usage = usage if usage is not None else UsageStore()
        from web_chat.billing.usage_snapshot import UsageSnapshot

        # One picture of subscriptions and keys, shared by the Usage page and lazy agents.
        self.usage_snapshot = snapshot if snapshot is not None else UsageSnapshot(
            lambda: deployment.plans,
            # Every system's models and providers: the catalog names only its router.
            getattr(deployment, "usage_config", None) or (lambda: (deployment.catalog or deployment.config).config),
            vault=vault,
            usage=self.usage,
            spent_micro=self.usage.spent_micro,
            local_cli_login=lambda: local_cli_login,
        )
        # Пилот: знакомство с интерфейсом и быстрые оценки ответов. База лежит
        # рядом с остальными файлами сервера; без пути (в тестах) — в памяти.
        if pilot is not None:
            self.pilot = pilot
        else:
            from web_chat.pilot import PilotStore

            pilot_path = Path(restart_path).parent / "pilot.sqlite" if restart_path is not None else None
            self.pilot = PilotStore(pilot_path)
        self._mutations = 0
        from web_chat.restart import ServerRestart

        def other_work() -> bool:
            agents = self.reviews.agents if self.reviews is not None else None
            return self._mutations > 0 or bool(agents is not None and agents.busy)

        def may_resume(user_id: str) -> bool:
            return self.auth is None or any(
                account.user.id == user_id and not account.disabled for account in self.auth.accounts.accounts()
            )

        self.restart = ServerRestart(
            spaces, restart_path, restart_callback, other_work=other_work, may_resume=may_resume,
        )
        # The server's own history: a small bounded SQLite ring, written once a
        # minute from the runtime status and read by the admin's performance
        # page. Beside the other server databases; a broken file never keeps the
        # server down, it only turns the history off.
        from web_chat.perf_monitor import PerfMonitor

        self.perf_monitor: Optional[PerfMonitor] = None
        if perf_path is not None:
            try:
                self.perf_monitor = PerfMonitor(
                    Path(perf_path), build_info=self.build_info, instance_id=self.restart.instance_id,
                )
            except Exception:  # noqa: BLE001 - monitoring must not stop the server
                logger.exception("Could not open the performance history; monitoring is off")
        # Published chats: a snapshot per link, outside every space. Without a
        # directory the routes say sharing is off rather than publishing nowhere.
        from web_chat.shares import open_share_store
        from web_chat.encryption import EncryptionSettings

        enc_settings = EncryptionSettings.from_env()
        shares_protected = enc_settings.protected or (
            os.environ.get("GRID_SHARES_PROTECTED", "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        _config = getattr(self.deployment, "config", None)
        if _config is not None:
            _logs_dir = Path(_config.get_logs_directory())
        elif shares_dir is not None:
            _logs_dir = Path(shares_dir).parent
        else:
            _logs_dir = None
        secrets_path = (_logs_dir / "secrets.key") if _logs_dir is not None else None
        self.shares = (
            open_share_store(
                shares_dir, protected=shares_protected, secrets_path=secrets_path
            )
            if shares_dir is not None
            else None
        )
        # Whole projects opened by a link: the same shares directory, its own
        # ``projects`` subdirectory, so a chat share and a project share never
        # share a file (or a token's meaning).
        from web_chat.project_shares import open_project_share_store

        self.project_share_store = (
            open_project_share_store(
                shares_dir, protected=shares_protected, secrets_path=secrets_path
            )
            if shares_dir is not None
            else None
        )
        from web_chat.files.export import missing_export_dependencies

        missing_export = missing_export_dependencies()
        if missing_export:
            logger.warning(
                "Chat export is missing dependencies: %s. Run `python -m pip install -e .` "
                "in this server's environment and restart.",
                ", ".join(missing_export),
            )

        from web_chat.system_activity import SystemActivity
        from web_chat.system_hub import SubmissionStore, SystemHub

        self.systems = SystemHub(
            deployment,
            spaces,
            activity if activity is not None else SystemActivity(None),
            SubmissionStore(submissions_dir),
            self._usernames,
        )

        self.voice: Optional[Any] = None

        self.app = FastAPI(title="Grid Web Chat", docs_url=None, redoc_url=None, lifespan=self._lifespan)
        # A long chat is megabytes of JSON; compressed it is a tenth of that.
        self.app.add_middleware(GZipMiddleware, minimum_size=2048, compresslevel=5)
        # Added last, so it runs first: a request to a name this server does
        # not publish is refused before any page, file or route sees it. Always
        # installed - with no configured name, only loopback names are answered.
        self.app.add_middleware(TrustedHostMiddleware, allowed=hosts)

        @self.app.middleware("http")
        async def security_headers(request: Request, call_next):
            mutation = request.url.path.startswith("/api/") and request.method not in {"GET", "HEAD", "OPTIONS"}
            maintenance_action = request.url.path == "/api/admin/server/restart" or (
                self.restart.phase == "preparing" and request.url.path.startswith("/api/action-policy/reviews/")
            )
            if mutation and self.restart.pending and not maintenance_action:
                response = JSONResponse({"detail": "Server restart in progress. Please try again shortly."}, status_code=503)
            else:
                self._mutations += int(mutation)
                started = time.perf_counter()
                status_code = 500
                try:
                    response = await call_next(request)
                    status_code = response.status_code
                finally:
                    self._mutations -= int(mutation)
                    if request.url.path.startswith("/api/"):
                        self._record_request(request, started, status_code)
            for name, value in SECURITY_HEADERS.items():
                response.headers.setdefault(name, value)
            if request.url.path.startswith("/api/") and "etag" not in response.headers:
                # Live state: a cached answer shows a chat as it was. A route
                # with an ETag revalidates instead (no-cache), every time.
                response.headers["Cache-Control"] = "no-store"
            return response

        self._mount_static()
        self.current_user, self.current_space = self._dependencies()
        # Everything under /api acts for an identified user.
        identified = [Depends(self.current_user)]
        api = APIRouter(dependencies=identified)
        self._register_pages()
        self._register_routes(api)
        from web_chat.agents_api import register_personal_agent_routes

        register_personal_agent_routes(api, self.current_space, current_user=self.current_user)
        from web_chat.memory_api import register_memory_routes

        # The memory panel's API: records of the user's own workspace memory.
        register_memory_routes(api, self.current_space)
        from web_chat.files.uploads import register_upload_routes

        register_upload_routes(api, self.current_space, lambda: self.deployment.uploads_policy)
        from web_chat.files.chunked_uploads import register_chunked_upload_routes

        # A file of any size, in resumable chunks: the same guarantees for the
        # owner's own workspace as the plain upload it shares its space with.
        self.chunked_uploads = register_chunked_upload_routes(
            api, self.current_space, lambda: self.deployment.uploads_policy
        )
        from web_chat.files.explorer_api import register_explorer_routes

        # The files page: browse, edit and arrange the workspace.
        register_explorer_routes(api, self.current_space)
        from web_chat.tasks_api import register_task_routes

        # The tracker page's own API: the user's tasks, live from bd.
        register_task_routes(api, self.current_space, current_user=self.current_user)
        from web_chat.projects_api import register_project_routes

        # The projects: the hierarchy over the user's conversations.
        register_project_routes(api, self.current_space, self.project_share_store)
        from web_chat.project_instructions_api import register_project_instructions_routes

        # Инструкции проекта: пользовательский блок владельца и агентский
        # блок только через утверждение предложения (CAS, история ревизий).
        register_project_instructions_routes(api, self.current_space)
        from web_chat.map_api import register_map_routes

        # The visual GRID: one project as a map - its place, tasks, chats and results.
        # The commit it shows is the one this process read at startup, not a new read.
        register_map_routes(api, self.current_space, build=lambda: self.build_info, current_user=self.current_user)
        from web_chat.files.export_api import register_export_routes, register_public_share_routes

        # A chat as a file, and a chat as a link anyone may read.
        register_export_routes(api, self.current_user, self.current_space, self.shares)
        register_public_share_routes(self.app, self.shares)
        from web_chat.search.api import register_search_routes

        # Гибридный поиск по своим чатам (производный индекс в space пользователя).
        register_search_routes(api, self.current_space)
        from web_chat.project_share_api import register_project_share_routes

        # A whole project as a link: its files, its chats and its guests, with
        # the same uploader the workspace uses for a very large file.
        register_project_share_routes(
            self.app,
            api,
            self.current_space,
            self.project_share_store,
            self.spaces,
            lambda: self.deployment.uploads_policy,
        )
        from web_chat.system_hub import register_system_routes

        register_system_routes(api, self.systems, self.current_user, self.current_space, admins_only(self.current_user))
        if vault is not None:
            from web_chat.credentials_api import register_credential_routes

            register_credential_routes(
                api,
                self.current_user,
                plans=deployment.plans,
                vault=vault,
                spent_micro=self.usage.spent_micro,
                chatgpt=chatgpt,
            )
            if chatgpt is not None:
                from web_chat.chatgpt_api import register_chatgpt_routes

                register_chatgpt_routes(
                    self.app, api, self.current_user, login=chatgpt, vault=vault, plans=deployment.plans
                )
        if reviews is not None:
            from web_chat.review.http import register_admin_review_routes, register_review_routes

            register_review_routes(api, reviews, self.current_user, self.current_space)
            register_admin_review_routes(
                api,
                reviews,
                admins_only(self.current_user),
                spaces,
                auth.accounts.user if auth is not None else (lambda user_id: None),
            )
        from core.devices import nodeupdate
        from core.devices.hub import hub as device_hub, offer_updates
        from core.devices.machines import MachinePool, set_pool
        from core.devices.pairing import PairingStore
        from web_chat.devices_api import register_device_routes

        # A device that connects with an older node than this server serves is
        # told to update itself right then. GRID_SERVER names the address the
        # nodes reached us on; without it the offer is not built, and a device
        # keeps working with the build it has.
        offer_updates(lambda hello: nodeupdate.update_message(
            hello, server=os.environ.get("GRID_SERVER", "")))

        # Devices agents use: browser machines on the server, users' own PCs and phones.
        self.machines = MachinePool(device_hub(), limit=browser_machines) if browser_machines > 0 else None
        set_pool(self.machines)
        register_device_routes(
            self.app, api, self.current_user,
            hub=device_hub(),
            machines=self.machines,
            pairing=PairingStore(devices_dir / "devices.db") if devices_dir is not None else None,
        )
        # Lazy agents: results by a deadline on a small share of a subscription.
        self.lazy = None
        self.digest = None
        self.telegram = None
        if lazy_path is not None:
            from core.lazy.store import LazyStore
            from web_chat.lazy.http import register_lazy_routes
            from web_chat.lazy.service import LazyAgents

            self.lazy = LazyAgents(
                LazyStore(lazy_path), spaces, usage=self.usage, snapshot=self.usage_snapshot
            )
            # The spaces hand it to their factories, so a chat's agents can read
            # and change their user's own lazy tasks (tools/lazy_tools.py).
            spaces.lazy = self.lazy
            register_lazy_routes(api, self.current_user, self.current_space, self.lazy)
            from web_chat.digest import DailyDigest, DigestStore, register_digest_routes

            self.digest = DailyDigest(
                DigestStore(lazy_path.with_name("daily-digest.db")), spaces, allowed=may_resume,
            )
            register_digest_routes(api, self.current_user, self.digest)
        # The Telegram channel: off unless a bot token says on - the one in the
        # environment, or the one an admin sealed in the vault from the web
        # interface. The manager starts and stops it without a restart; its
        # routes are always there, and say the channel is off when it is.
        if telegram_path is not None:
            from web_chat.telegram import TelegramManager

            def telegram_voice() -> Any:
                from web_chat.media.voice import VoiceService

                return VoiceService(self.deployment)

            self.telegram = TelegramManager(
                telegram_path, spaces, vault=vault, allowed=may_resume, voice_factory=telegram_voice
            )
        else:
            self.telegram = None
        from web_chat.telegram.http import (
            register_telegram_admin_routes,
            register_telegram_page,
            register_telegram_routes,
        )

        register_telegram_routes(api, self.current_user, self.telegram)
        register_telegram_admin_routes(api, admins_only(self.current_user), self.telegram)
        register_telegram_page(self.app, self.current_user, self.telegram)
        if auth is not None:
            auth.register_routes(self.app, guard=self._guard, current_user=self.current_user)
        # Speech is offered on every server, with or without accounts: a user
        # who turned voice on (and configured STT/TTS) gets transcription,
        # synthesis and spoken chat commands in their own space. The routes
        # identify the caller first, so a server with accounts is not opened up
        # by them; when ``voice.enabled`` is false they answer 403 for an
        # identified user and the page hides the controls.
        self._register_voice(api, identified)
        self.app.include_router(api)

    def _register_voice(self, api: APIRouter, identified: list) -> None:
        """Register the speech routes, behind the caller's identification.

        The routes exist on every server: the service runs on models loaded
        once for the whole server, and the config decides whether it works
        (``voice.enabled``). A disabled service answers 403, not 404, so the
        page can tell "off here" from "not built in".
        """
        from web_chat.media.voice import register_voice_routes
        from web_chat.media.voice_turns import register_turn_routes

        register_turn_routes(api, self.current_space)
        self.voice = register_voice_routes(self.app, self.deployment, dependencies=identified)

    def _dependencies(self):
        """The route dependencies: the identified user, and that user's space."""
        identify, spaces, guard = self._identify, self.spaces, self._guard

        async def current_user(connection: HTTPConnection) -> User:
            guard.check(connection)
            return await identify(connection)

        async def current_space(
            connection: HTTPConnection, user: User = Depends(current_user)
        ) -> AsyncIterator[UserSpace]:
            # Only building a space raises IsolationUnavailable. It is refused,
            # never degraded: the agents do not run on the host instead.
            try:
                async with spaces.use(user.id) as space:
                    # Личные агенты — админская поверхность. Флаг ставится до
                    # любого действия в пространстве: не-админу не строятся
                    # ``my_*`` в реестре и не запускаются прямым запросом.
                    personal = getattr(space, "personal_agents", None)
                    if personal is not None and personal.admin_allowed != bool(user.is_admin):
                        space.change_personal_agents(lambda agents: agents.set_admin(bool(user.is_admin)))
                    yield space
            except IsolationUnavailable as exc:
                logger.error("Space of %s not built: %s", user.id, exc)
                raise refusal(connection, status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from None

        return current_user, current_space

    def _mount_static(self) -> None:
        self.app.mount("/static", PublicStaticFiles(directory=str(ROOT)), name="static")

    @asynccontextmanager
    async def _lifespan(self, _app: FastAPI) -> AsyncIterator[None]:
        """Warm the first space and sweep spaces while the app serves; then close
        the spaces and speech."""
        if self._warm_user is not None:
            async with self.spaces.use(self._warm_user) as space:
                space.schedule_warmup()
        self._sweeper = asyncio.get_running_loop().create_task(self._sweep_forever(), name="space-sweeper")
        if self.perf_monitor is not None:
            self._perf_task = asyncio.get_running_loop().create_task(
                self._perf_forever(), name="perf-monitor"
            )
        if self.machines is not None:
            await self.machines.prune_orphans()
        try:
            await self.restart.recover()
            if self.lazy is not None:
                await self.lazy.start()
            if self.digest is not None:
                await self.digest.start()
            if self.telegram is not None:
                await self.telegram.start()
            yield
        finally:
            if self.telegram is not None:
                await self.telegram.close()
            if self.digest is not None:
                await self.digest.close()
            if self.lazy is not None:
                await self.lazy.close()
            if self.machines is not None:
                await self.machines.shutdown()
            self._sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await self._sweeper
            if self._perf_task is not None:
                self._perf_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self._perf_task
                self._perf_task = None
            await self.restart.close()
            await self.spaces.close()
            if self.voice is not None:
                self.voice.close()
            if self.reviews is not None and self.reviews.agents is not None:
                await self.reviews.agents.close()
            if self.lazy is not None:
                self.lazy.store.close()
            self.usage.close()

    async def _sweep_forever(self) -> None:
        """Periodic upkeep: idle spaces go, and with accounts, dead sessions."""
        while True:
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
            try:
                await self.spaces.sweep()
                if self.auth is not None:
                    self.auth.maintain()
            except Exception:
                logger.exception("Server upkeep failed")

    async def _perf_forever(self) -> None:
        """Watch the loop and write a sample a minute, for the history.

        A one-second sleep whose overrun is the loop's lag: a request that
        holds the loop (a large JSON, a busy SQLite write) shows up here even
        when no single route was slow. The sample itself is measured off the
        loop, so reading a database size never adds to the lag it records.
        """
        monitor = self.perf_monitor
        if monitor is None:
            return
        probes_per_sample = max(1, int(PERF_SAMPLE_SECONDS // PERF_PROBE_INTERVAL_SECONDS))
        tick = 0
        while True:
            started = time.perf_counter()
            await asyncio.sleep(PERF_PROBE_SECONDS)
            lag_ms = max(0.0, (time.perf_counter() - started - PERF_PROBE_SECONDS) * 1000.0)
            try:
                monitor.record_loop_lag(lag_ms)
            except Exception:  # noqa: BLE001 - a history write never stops the server
                logger.debug("Could not record the loop lag", exc_info=True)
            tick += 1
            if tick % probes_per_sample == 0:
                try:
                    await asyncio.to_thread(self._perf_snapshot)
                except Exception:  # noqa: BLE001
                    logger.exception("Could not take a performance sample")
            await asyncio.sleep(max(0.0, PERF_PROBE_INTERVAL_SECONDS - PERF_PROBE_SECONDS))

    def _require_action_review_token(self, supplied: Optional[str]) -> None:
        expected = self.action_review_token
        if not expected:
            raise HTTPException(status_code=503, detail="Action review API is disabled")
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=403, detail="Invalid action review token")

    def _reviewer(self):
        """Who resolves the actions the operator's policy sends to review.

        With accounts: admins. The policy is the operator's, so the user whose
        agent asked must not be the one to wave the action through. Without
        accounts: whoever holds the operator token the launcher printed - never
        given to agents.
        """
        current_user = self.current_user

        async def reviewer(
            user: User = Depends(current_user),
            review_token: Optional[str] = Header(default=None, alias="X-Grid-Action-Review-Token"),
        ) -> User:
            if self.auth is not None:
                if not user.is_admin:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admins only")
            else:
                self._require_action_review_token(review_token)
            return user

        return reviewer

    def _reviewed_spaces(self, own: UserSpace) -> list[UserSpace]:
        """The spaces whose pending reviews a reviewer sees: every loaded one.

        A review lives in its space's policy gate, in memory; a space is only
        unloaded when idle, and a review expires on its own anyway.
        """
        return [own, *(space for space in self.spaces.live() if space is not own)]

    def _usernames(self) -> dict[str, str]:
        if self.auth is None:
            return {}
        return {account.user.id: account.user.username for account in self.auth.accounts.accounts()}

    # -- runtime telemetry ------------------------------------------------------
    def _runtime_status(self) -> dict[str, Any]:
        """What this process holds right now, for ``/api/admin/server``.

        Read on demand: the memory the kernel sees (:func:`process_memory`), the
        process's own counters, every live space's chats and open agent
        sessions (:meth:`UserSpace.runtime_stats`), and the sizes of the SQLite
        files they write. A space whose chats are all cold is a row each, so an
        idle server answers with a handful of numbers instead of a corpus.

        Runs in a thread (the endpoint does the ``to_thread``): measuring a file
        that a turn is writing must not hold the loop, and nothing here waits
        for a chat's lock.
        """
        spaces: list[dict[str, Any]] = []
        databases: dict[str, Optional[str]] = {}
        for space in self.spaces.live():
            stats_of = getattr(space, "runtime_stats", None)
            if not callable(stats_of):
                continue
            try:
                stats = stats_of()
            except Exception:  # noqa: BLE001 - one broken space must not fail the page
                logger.debug("Could not read the runtime stats of a space", exc_info=True)
                continue
            user_id = stats.get("user")
            for name, path in (stats.get("databases") or {}).items():
                databases[f"{name}:{user_id}"] = path
            spaces.append({key: value for key, value in stats.items() if key != "databases"})
        timeline = _timeline_db_path()
        if timeline:
            databases["timeline"] = timeline
        if self.auth is not None:
            accounts = str(getattr(getattr(self.auth, "accounts", None), "path", "") or "")
            if accounts:
                databases["accounts"] = accounts
        memory = process_memory()
        sizes = database_sizes(databases)
        search_stats = {
            "enabled": False,
            "mode": None,
            "rows": 0,
            "chunks": 0,
            "pending_jobs": 0,
            "pending_chats": 0,
            "deferred_limit": 0,
            "degraded_count": 0,
            "model": None,
            "model_ready": False,
            "last_error": None,
            "index_bytes": 0,
            "spaces": 0,
        }
        for space in spaces:
            item = space.get("search") or {}
            if not item.get("enabled"):
                continue
            search_stats["spaces"] += 1
            search_stats["enabled"] = True
            search_stats["mode"] = item.get("mode") or search_stats["mode"]
            for key in (
                "rows", "chunks", "pending_jobs", "pending_chats",
                "deferred_limit", "degraded_count", "index_bytes",
            ):
                search_stats[key] = int(search_stats.get(key) or 0) + int(item.get(key) or 0)
            if item.get("model"):
                search_stats["model"] = item.get("model")
            search_stats["model_ready"] = bool(search_stats["model_ready"] or item.get("model_ready"))
            if item.get("last_error"):
                search_stats["last_error"] = item.get("last_error")
        return {
            "search": search_stats,
            "memory": {
                **memory,
                "rss_mib": None if memory.get("rss") is None else round(memory["rss"] / _MIB, 1),
                "peak_mib": None if memory.get("peak") is None else round(memory["peak"] / _MIB, 1),
            },
            "process": {
                **process_counters(),
                "spaces": len(spaces),
                "chats_open": sum(
                    int((space.get("chats") or {}).get("chats_loaded") or 0) for space in spaces
                ),
                "sessions_open": sum(
                    int((space.get("sessions") or {}).get("open") or 0) for space in spaces
                ),
            },
            "databases": sizes,
            "database_bytes": {
                "total": sum(value for value in sizes.values() if value is not None),
                "wal": database_wal_bytes(databases),
            },
            "spaces": spaces,
            "measured_at": time.time(),
        }

    # -- performance history ----------------------------------------------------
    def _record_request(self, request: Request, started: float, status_code: int) -> None:
        """Note one API request in the performance history; never fails a request."""
        monitor = self.perf_monitor
        if monitor is None:
            return
        try:
            monitor.record_request(
                request.method, request.url.path, (time.perf_counter() - started) * 1000.0, status_code,
            )
        except Exception:  # noqa: BLE001 - measuring a request must not break it
            logger.debug("Could not record a request latency", exc_info=True)

    def _active_turns(self) -> int:
        """How many conversations are claimed right now, over every live space."""
        total = 0
        for space in self.spaces.live():
            count = getattr(getattr(space, "turns", None), "claimed_count", None)
            if isinstance(count, int):
                total += count
        return total

    def _perf_snapshot(self) -> dict[str, Any]:
        """Measure the process off the loop and write one performance sample."""
        runtime = self._runtime_status()
        monitor = self.perf_monitor
        if monitor is not None:
            try:
                monitor.record_sample(runtime, active_turns=self._active_turns())
            except Exception:  # noqa: BLE001 - a history write never affects serving
                logger.exception("Could not record a performance sample")
        return runtime

    def _trim_memory(self) -> dict[str, Any]:
        """Give back what the allocator holds and what the WALs pin, then measure it.

        Every live space lets go of its parsed conversations
        (:meth:`core.context.ContextManager.evict`), the WAL of each database
        the server writes is truncated, and glibc's ``malloc_trim(0)`` returns
        the freed heap to the OS. The difference in RSS before and after is
        what the operator actually got back - best effort by nature.
        """
        from web_chat.spaces import release_memory

        before = (process_memory() or {}).get("rss")
        databases: list[str] = []
        for space in self.spaces.live():
            conversations = getattr(space, "conversations", None)
            evict = getattr(conversations, "evict", None)
            if callable(evict):
                try:
                    evict()
                except Exception:  # noqa: BLE001 - a busy chat stays as it is
                    logger.debug("Could not evict a space's chats", exc_info=True)
            stats_of = getattr(space, "runtime_stats", None)
            if not callable(stats_of):
                continue
            try:
                known = stats_of().get("databases") or {}
            except Exception:  # noqa: BLE001 - one broken space must not stop the trim
                continue
            catalog = known.get("catalog")
            if catalog:
                databases.append(str(catalog))
                # The heavy steps live beside the catalog (web_chat.trace_store).
                databases.append(str(Path(str(catalog)).with_name("trace_steps.sqlite")))
        if self.perf_monitor is not None:
            databases.append(str(self.perf_monitor.path))
        for path in dict.fromkeys(databases):
            self._checkpoint_database(path)
        release_memory()
        after = (process_memory() or {}).get("rss")
        freed = max(0, int(before) - int(after)) if before is not None and after is not None else 0
        return {"rss_before": before, "rss_after": after, "freed_bytes": freed}

    @staticmethod
    def _checkpoint_database(path: str) -> None:
        """Truncate a database's WAL, if it is there; a busy one is left alone."""
        import sqlite3

        if not Path(path).exists():
            return
        for mode in ("TRUNCATE", "PASSIVE"):
            try:
                with sqlite3.connect(path, timeout=5) as connection:
                    connection.execute("PRAGMA busy_timeout=5000")
                    connection.execute(f"PRAGMA wal_checkpoint({mode})")
                return
            except sqlite3.Error:
                logger.debug("Could not checkpoint %s (%s)", path, mode, exc_info=True)


    # -- the one-time early-version notice ---------------------------------------
    def _early_notice_seen(self, user: User) -> bool:
        """Whether this user has already seen the one-time early-version notice.

        A server with accounts keeps the flag on the user's row; the local
        single-user server keeps it in the reviews database, so the notice is
        shown exactly once in both - including to users who existed before it.
        """
        if self.auth is not None:
            return self.auth.accounts.early_notice_seen(user.id)
        if self.reviews is not None:
            return self.reviews.store.meta(f"early_notice_seen:{user.id}") is not None
        return False

    def _mark_early_notice_seen(self, user: User) -> None:
        """Record that *user* saw the notice; a second call changes nothing."""
        if self.auth is not None:
            self.auth.accounts.mark_early_notice_seen(user.id)
        elif self.reviews is not None:
            self.reviews.store.set_meta(f"early_notice_seen:{user.id}", str(time.time()))

    def _settings_payload(self, space: UserSpace, target: Optional[str] = None) -> dict[str, Any]:
        """One config file as the configuration page edits it, and the others it may open."""
        file = self.deployment.config_file(target)
        raw = self.deployment.config_dict(file.key)
        cfg = space.config.config
        from core.model_registry import resolve_document
        registry = self.deployment.model_registry()
        resolved = resolve_document(raw, file.path) if file.kind not in {"models", "providers"} else {}
        return {
            "target": file.key,
            "kind": file.kind,
            "is_admin": True,
            "files": [
                {"key": item.key, "name": item.name, "kind": item.kind, "path": str(item.path)}
                for item in self.deployment.config_files()
            ],
            "config": raw,
            "model_catalog": {**registry.models, **resolved.get("models", {})},
            "registry_models": registry.models,
            "provider_catalog": {**registry.providers, **resolved.get("providers", {})},
            "revision": self.deployment.config_revision(file.key),
            "raw_yaml": self.deployment.config_yaml(file.key),
            # The forms are drawn from the schema, so every setting it knows is editable.
            "schema": config_schema(),
            "meta": {
                "default_agent": cfg.settings.default_agent,
                "config_path": str(file.path),
                "workspace_path": str(space.workspace_path),
                "persist_path": str(space.conversations_path),
                "isolation_enabled": bool(getattr(cfg.isolation, "enabled", False)),
                "container_id": space.container_id,
                "agent_options": agent_options(space.registry),
                "systems": system_options(space.registry),
                "model_keys": sorted(set(registry.models) | set((cfg.models or {}).keys())),
                "tool_keys": sorted((raw.get("tools") or {}).keys()),
                "prompt_keys": sorted((raw.get("prompt_templates") or {}).keys()),
            },
        }

    async def _configs_changed(self, user: User, target: Optional[str] = None) -> dict[str, Any]:
        """After a config edit: retire what is free, answer from a fresh space."""
        self.spaces.invalidate()
        await self.spaces.sweep()
        async with self.spaces.use(user.id) as space:
            space.schedule_warmup()
            return self._settings_payload(space, target)

    def _register_pages(self) -> None:
        """The chat page, the admins' review page, and with accounts the sign-in
        page in front of them."""
        app, auth = self.app, self.auth

        def page(path: Path, meta: str = "") -> HTMLResponse:
            if not path.exists():
                return HTMLResponse(f"<h1>web_chat/{path.name} not found</h1>", status_code=503)
            # *meta* is the deployment's own head tag (the optional speed origin
            # of the files page); every other page passes none.
            return HTMLResponse(
                download_origin.with_meta(path.read_text(encoding="utf-8"), meta),
                headers={"Cache-Control": "no-store"},
            )

        async def page_user(request: Request) -> Optional[User]:
            """Who asks for a page: the session, or the server's identify hook."""
            if auth is not None:
                return auth.user_of(request)
            try:
                return await self._identify(request)
            except Exception:
                return None

        def client_file(path: Path, media_type: str) -> Response:
            """One of the client's own files, as it is on disk, never cached."""
            if not path.exists():
                return Response(status_code=404)
            return Response(
                path.read_text(encoding="utf-8"), media_type=media_type, headers={"Cache-Control": "no-store"},
            )

        @app.get("/", response_class=HTMLResponse)
        async def index(request: Request) -> Any:
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            return page(INDEX_HTML)

        @app.get("/systems", response_class=HTMLResponse)
        async def systems_page(request: Request) -> Any:
            # A shell: what it shows comes through the API, which checks who asks.
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            return page(SYSTEMS_HTML)

        @app.get("/usage", response_class=HTMLResponse)
        async def usage_page(request: Request) -> Any:
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            return page(USAGE_HTML)

        @app.get("/files", response_class=HTMLResponse)
        async def files_page(request: Request) -> Any:
            # A shell: what it shows comes through the API, which checks who asks.
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            # The only place the optional speed origin reaches a browser, and
            # only when the deployment set one (web_chat/download_origin.py).
            return page(FILES_HTML, download_origin.meta_tag())

        @app.get("/devices", response_class=HTMLResponse)
        async def devices_page(request: Request) -> Any:
            # A shell: what it shows comes through the API, which checks who asks.
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            return page(DEVICES_HTML)

        @app.get("/lazy", response_class=HTMLResponse)
        async def lazy_page(request: Request) -> Any:
            # A shell: what it shows comes through the API, which checks who asks.
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            return page(LAZY_HTML)

        @app.get("/tasks", response_class=HTMLResponse)
        async def tasks_page(request: Request) -> Any:
            # A shell: what it shows comes through the API, which checks who asks.
            # Задачи — админская поверхность: обычного пользователя возвращаем в чат.
            user = await page_user(request)
            if user is None and auth is not None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            if user is not None and not user.is_admin:
                return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
            return page(TASKS_HTML)

        @app.get("/map", response_class=HTMLResponse)
        async def grid_page(request: Request) -> Any:
            # A shell: what it shows comes through the API, which checks who asks.
            # Карта проекта — админская поверхность.
            user = await page_user(request)
            if user is None and auth is not None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            if user is not None and not user.is_admin:
                return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
            return page(GRID_HTML)

        @app.get("/sw.js")
        async def service_worker() -> Response:
            """The worker a phone shows notifications through (web_chat/sw.js).

            Served from the root, so its scope is the whole app, and never
            cached: a worker of the previous deploy must not outlive it. It
            carries no data, so it answers without an account.
            """
            return client_file(SW_JS, "text/javascript")

        @app.get("/manifest.webmanifest")
        async def manifest() -> Response:
            """What makes Grid installable; an iPhone needs it to notify at all."""
            return client_file(MANIFEST, "application/manifest+json")

        @app.get("/notify-check", response_class=HTMLResponse)
        async def notify_check(request: Request) -> Any:
            """What this browser can do about notifications, asked of the browser.

            A page of its own: the chat can say why it stayed quiet only in
            passing, and a phone is where the question is really asked.
            """
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            return page(NOTIFY_CHECK_HTML)

        if self.reviews is not None:

            @app.get("/admin/review", response_class=HTMLResponse)
            async def review_page(request: Request) -> Any:
                # The page is a shell; every review it shows comes through
                # the admin-only API, which checks again.
                if auth is not None:
                    user = auth.user_of(request)
                    if user is None:
                        return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
                    if not user.is_admin:
                        return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
                return page(REVIEW_HTML)

        if auth is None:
            return

        @app.get("/login", response_class=HTMLResponse)
        async def login(request: Request) -> Any:
            if auth.user_of(request) is not None:
                return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
            return page(LOGIN_HTML)

    def _register_routes(self, api: APIRouter) -> None:
        current_user, current_space = self.current_user, self.current_space
        admin = admins_only(current_user)

        @api.get("/api/usage")
        async def token_usage(
            start: Optional[date] = None, end: Optional[date] = None,
            bucket: Literal["auto", "hour", "day", "week"] = "auto", model: Optional[str] = None,
            scope: Literal["me", "all"] = "me", user: User = Depends(current_user),
        ) -> JSONResponse:
            if scope == "all" and not user.is_admin:
                raise HTTPException(status_code=403, detail="Only admins may view server-wide usage.")
            today = datetime.now(timezone.utc).date()
            chosen = None
            try:
                if model is not None:
                    import json

                    chosen = json.loads(model)
                    if not isinstance(chosen, list) or len(chosen) != 2 or not all(isinstance(value, str) for value in chosen):
                        raise ValueError("Invalid model filter")
                report = self.usage.report(
                    user_id=None if scope == "all" else user.id, start=start or today - timedelta(days=6),
                    end=end or today, bucket=bucket, model=tuple(chosen) if chosen is not None else None,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse({**report, "scope": scope, "can_view_all": user.is_admin}, headers={"Cache-Control": "no-store"})

        @api.get("/api/usage/snapshot")
        async def usage_snapshot(user: User = Depends(current_user)) -> JSONResponse:
            # Subscriptions, keys and the plan's own limits: opening the page reads the
            # free sources that are older than their TTL, so it never shows stale numbers
            # for a whole visit. Paid reads stay behind the explicit button.
            from web_chat.billing.usage_snapshot import visible_snapshot

            state = await self.usage_snapshot.snapshot_live(user)
            return JSONResponse(visible_snapshot(state, user), headers={"Cache-Control": "no-store"})

        from web_chat.pilot import register_pilot_routes

        # Пилот: состояние знакомства, оценки ответов и админская сводка.
        register_pilot_routes(api, current_user, self.pilot, admin=admin)

        # Профили моделей: GET/PUT /api/model-profiles для текущего пользователя.
        from web_chat.profiles_api import register_model_profile_routes

        register_model_profile_routes(api, current_space, current_user=current_user)

        @api.post("/api/usage/refresh")
        async def refresh_usage(body: dict, user: User = Depends(current_user)) -> JSONResponse:
            from web_chat.billing.usage_snapshot import SnapshotError, visible_snapshot

            try:
                state = await self.usage_snapshot.refresh(
                    user, str(body.get("source") or ""), confirm=bool(body.get("confirm"))
                )
            except SnapshotError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return JSONResponse(visible_snapshot(state, user), headers={"Cache-Control": "no-store"})

        @api.get("/api/server/status")
        async def server_status() -> dict:
            # Every signed-in browser can reconnect without seeing other users' work.
            return {"instance_id": self.restart.instance_id, "phase": self.restart.phase}

        @api.get("/api/admin/server", dependencies=[Depends(admin)])
        async def admin_server_status() -> dict:
            """The server's state: its build and restart, and what it holds now.

            ``runtime`` answers where the memory went - the process's own
            figures, every live space's chats and open sessions, and the files
            they write - measured in a thread, so a page asking does not wait
            behind a turn that is saving one of those files.
            """
            return {
                **self.restart.status(),
                "build": self.build_info,
                "runtime": await asyncio.to_thread(self._runtime_status),
            }

        @api.post("/api/admin/server/restart", dependencies=[Depends(admin)])
        async def restart_server() -> JSONResponse:
            try:
                return JSONResponse({**self.restart.request(), "build": self.build_info}, status_code=202)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except OSError as exc:
                logger.exception("Restart checkpoint is not writable")
                raise HTTPException(status_code=503, detail="Cannot save the restart checkpoint; server was not stopped.") from exc

        @api.get("/api/admin/perf", dependencies=[Depends(admin)])
        async def performance_history(window: str = "24h") -> JSONResponse:
            """The server's performance history: series, kpis, events and a verdict.

            A live window takes a fresh sample first when the history is empty or
            older than half a minute, so the page draws a point right after a
            restart. The runtime status is measured in a thread; the rest is a
            couple of indexed reads.
            """
            monitor = self.perf_monitor
            if monitor is None:
                raise HTTPException(status_code=404, detail="Performance history is disabled")
            runtime = await asyncio.to_thread(self._runtime_status)
            payload = await asyncio.to_thread(
                monitor.query, window, runtime, self._active_turns()
            )
            return JSONResponse(payload, headers={"Cache-Control": "no-store"})

        @api.post("/api/admin/perf/trim", dependencies=[Depends(admin)])
        async def trim_performance() -> JSONResponse:
            """Evict idle chats, truncate the WALs and trim the heap; report what it freed."""
            monitor = self.perf_monitor
            if monitor is None:
                raise HTTPException(status_code=404, detail="Performance history is disabled")
            trimmed = await asyncio.to_thread(self._trim_memory)
            monitor.record_event(
                "trim", "Memory trimmed",
                f"freed {trimmed['freed_bytes'] / _MIB:.1f} MiB "
                f"(RSS {trimmed['rss_before']} → {trimmed['rss_after']} bytes)",
            )
            runtime = await asyncio.to_thread(self._perf_snapshot)
            perf = await asyncio.to_thread(monitor.query, "24h", runtime, self._active_turns())
            return JSONResponse(
                {"ok": True, **trimmed, "runtime": runtime, "perf": perf},
                headers={"Cache-Control": "no-store"},
            )

        @api.get("/api/chat/bootstrap")
        async def bootstrap(
            space: UserSpace = Depends(current_space), user: User = Depends(current_user)
        ) -> JSONResponse:
            from web_chat.pilot import SLIDES

            registry = space.registry
            personal = space.personal_agents
            show_early_notice = not self._early_notice_seen(user)
            return JSONResponse(
                {
                    "user": {
                        "id": user.id,
                        "username": user.username,
                        "role": user.role,
                        # Shown once per user, then recorded by POST /api/auth/early-notice-seen.
                        "show_early_notice": show_early_notice,
                    },
                    "showEarlyNotice": show_early_notice,
                    "accounts": self.auth is not None,
                    # Админские поверхности: Tasks, Map, My agents и сводка пилота.
                    "is_admin": bool(user.is_admin),
                    "personal_agents": bool(user.is_admin) and personal is not None and personal.enabled,
                    # Знакомство: пройдено ли и что показывать в пяти слайдах.
                    "pilot": {
                        "seen": bool(self.pilot.seen(user.id)),
                        "slides": [dict(slide) for slide in SLIDES],
                    },
                    # The systems page: admins run it, users build systems of their own there.
                    "systems_page": user.is_admin
                    or (space.user_systems is not None and space.user_systems.enabled)
                    or getattr(space, "built_systems", None) is not None,
                    # The service reads its own config: the page then shows the
                    # speech controls exactly when the routes honestly work.
                    "voice": self.voice is not None and self.voice.enabled(),
                    "uploads": {
                        "enabled": self.deployment.uploads_policy.enabled,
                        "max_file_mb": self.deployment.uploads_policy.max_file_mb,
                        "max_files": self.deployment.uploads_policy.max_files,
                    },
                    "reviews": self.reviews is not None and self.reviews.enabled,
                    "systems": system_options(
                        registry,
                        frozenset(personal.keys()) if personal else frozenset(),
                        reveal_paths=user.is_admin,
                    ),
                    "default_system": registry.default_key(),
                    "routing_enabled": registry.can_route,
                    "multi_system": registry.has_catalog,
                    "current_context_id": space.context_manager().get_current_context_id(),
                    # Where the workspace lives on the server: for admins only.
                    "workspace_path": str(space.workspace_path) if user.is_admin else "",
                    # Whether a chat may work in a directory of its own (UserSpace.choose_workspace).
                    "choose_workspace": space.can_choose_workspace,
                    "isolation_enabled": bool(space.container_id),
                    # The policy switch: its filters and the default; null when off.
                    "policy": space.policy_filters(),
                }
            )

        @api.post("/api/auth/early-notice-seen")
        async def early_notice_seen(user: User = Depends(current_user)) -> JSONResponse:
            """Record that the user saw the one-time early-version notice.

            Works with accounts (the flag is the user's row) and on the local
            single-user server (the reviews database keeps it), so the notice is
            shown exactly once either way.
            """
            self._mark_early_notice_seen(user)
            return JSONResponse({"ok": True, "show_early_notice": False})

        @api.post("/api/chat/prepare-agent")
        async def prepare_agent(body: PrepareAgentRequest, space: UserSpace = Depends(current_space)) -> JSONResponse:
            try:
                await space.warm_agent(body.agent_key, body.system_key)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse({"ok": True, "agent_key": body.agent_key, "system_key": body.system_key})

        reviewer = self._reviewer()

        @api.get("/api/action-policy/reviews", dependencies=[Depends(reviewer)])
        async def pending_action_reviews(space: UserSpace = Depends(current_space)) -> JSONResponse:
            names = self._usernames()
            reviews = [
                {**review, "user_id": owner.user_id, "username": names.get(owner.user_id, owner.user_id)}
                for owner in self._reviewed_spaces(space)
                for review in owner.pending_action_reviews()
            ]
            return JSONResponse(sorted(reviews, key=lambda review: review["created_at"]))

        @api.post("/api/action-policy/reviews/{approval_id}", dependencies=[Depends(reviewer)])
        async def resolve_action_review(
            approval_id: str, body: ActionReviewRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            approve = body.decision == "approve"
            if not any(owner.resolve_action_review(approval_id, approve=approve) for owner in self._reviewed_spaces(space)):
                raise HTTPException(status_code=404, detail="Review not found or expired")
            return JSONResponse({"ok": True, "approval_id": approval_id, "decision": body.decision})

        @api.get("/api/chat/conversations")
        async def list_conversations(
            q: Optional[str] = None, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """The rail: one row per conversation, read from the chat catalog.

            The catalog holds each chat's metadata, its counts and its first
            words (core.conversation_catalog), so listing a space reads no
            conversation file: a cold chat stays a row, not a parse.
            """
            manager = space.context_manager()
            query = (q or "").strip()
            rows = {
                row["id"]: row
                for row in (manager.search_conversations(query) if query else manager.conversation_rows())
            }
            of_approvals = getattr(space, "awaiting_approval", None)
            awaiting = of_approvals() if of_approvals is not None else {}
            items: list[dict[str, Any]] = []
            for row in rows.values():
                metadata = row["metadata"]
                if metadata.get("branch_root") in rows:
                    continue  # a branch shows under its conversation's row
                if not row["message_count"] and not metadata.get("created_by_web"):
                    continue
                # One row per conversation; it opens the branch last worked on.
                family = [rows[key] for key in manager.family(row["id"]) if key in rows]
                shown = rows.get(manager.open_branch(row["id"]), row)
                # The pinned selection is what the user chose; the routed pair
                # is who actually answered last - the rail shows the latter.
                items.append(
                    {
                        "id": row["id"],
                        "open_id": shown["id"],
                        "branches": len(family),
                        "title": conversation_title(row),
                        "updated_at": max((member["updated_at"] or "") for member in family),
                        "system_key": metadata.get("system_key"),
                        "agent_key": metadata.get("agent_key"),
                        "routed_system": metadata.get("routed_system"),
                        "routed_agent": metadata.get("routed_agent"),
                        "workspace": metadata.get("workspace"),
                        "project": metadata.get("project_id"),
                        # The catalog counts what the chat shows: no tool reports.
                        "message_count": shown["visible_count"],
                        "active": any(space.turns.is_running(member["id"]) for member in family),
                        # Calls of its running turn that wait for the user's Allow/Decline.
                        "awaiting_approval": [
                            review for member in family for review in awaiting.get(member["id"], ())
                        ],
                    }
                )
            items.sort(key=lambda item: item.get("updated_at") or "", reverse=True)
            return JSONResponse(items)

        @api.get("/api/push/public-key")
        async def push_public_key(space: UserSpace = Depends(current_space)) -> JSONResponse:
            """The key this browser subscribes with (web_chat.push).

            Per deployment, made on first ask and kept beside the config: a
            device that subscribed before keeps a working subscription only
            while the key stays the same.
            """
            try:
                return JSONResponse({"public_key": space.push.public_key})
            except OSError as exc:
                raise HTTPException(status_code=503, detail=f"Push is not available here: {exc}") from exc

        @api.post("/api/push/subscribe")
        async def push_subscribe(
            body: PushSubscribeRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Keep this browser's subscription: where a phone is told - even
            with the page asleep, which is the whole point (web_chat.push)."""
            if not space.push.store.add(body.subscription):
                raise HTTPException(status_code=400, detail="A subscription needs an endpoint")
            return JSONResponse({"ok": True, "subscriptions": len(space.push.store)})

        @api.delete("/api/push/subscribe")
        async def push_unsubscribe(
            body: PushUnsubscribeRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Forget a browser that turned notifications off."""
            removed = space.push.store.remove(body.endpoint)
            return JSONResponse({"ok": True, "removed": removed})

        @api.post("/api/chat/conversations")
        async def create_conversation(
            body: ConversationCreateRequest | None = None, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            project_id = body.project_id if body else None
            if project_id is not None and not space.project_exists(project_id):
                raise HTTPException(status_code=404, detail="Project not found")
            context_id = space.context_manager().start_new_context()
            selection = {
                "system_key": body.system_key if body else None,
                "agent_key": body.agent_key if body else None,
            }
            space.update_conversation_metadata(
                context_id, created_by_web=True, title=UNTITLED, project_id=project_id, **selection
            )
            # A new chat works in a space of its own (web_chat.space, chat spaces).
            assign = getattr(space, "assign_chat_space", None)
            if assign is not None:
                assign(context_id)
            workspace = None
            if body is not None and body.workspace:
                try:
                    workspace = str(space.choose_workspace(context_id, body.workspace))
                except WorkspaceChoiceError as exc:
                    space.context_manager().delete_family(context_id)
                    raise HTTPException(status_code=400, detail=str(exc)) from None
            execution = None
            if body is not None and body.execution_target:
                # A new chat starts where the user pointed the last one: the
                # choice is the page's, and it comes with the creation so no
                # turn can ever run on the server first (core.factory.execution).
                # A device that went away leaves the chat on the server.
                space.set_execution_target(context_id, body.execution_target, body.execution_workdir)
                execution = space.execution_target(context_id)
            return JSONResponse({
                "id": context_id,
                **selection,
                "workspace": workspace,
                "project_id": project_id,
                "execution": execution,
            })

        @api.put("/api/chat/conversations/{context_id}/workspace")
        async def choose_workspace(
            context_id: str, body: WorkspaceRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Have a chat work in another directory, before its first message."""
            try:
                workspace = space.choose_workspace(context_id, body.path)
            except KeyError:
                raise HTTPException(status_code=404, detail="Conversation not found") from None
            except WorkspaceChoiceError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return JSONResponse({"id": context_id, "workspace": str(workspace)})

        def known_conversation(space: UserSpace, context_id: str) -> None:
            """404 for a chat that is not there: metadata would be made up for it."""
            if not space.context_manager().has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")

        @api.get("/api/chat/conversations/{context_id}/execution")
        async def read_execution_target(
            context_id: str, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Where a chat's tools act, and the devices it may switch to.

            The choice lives in the conversation's metadata (like the policy
            filter), so it survives a restart and reaches the prompt; the devices
            are the ones connected now (core.factory.execution).
            """
            known_conversation(space, context_id)
            return JSONResponse(space.execution_target(context_id))

        @api.put("/api/chat/conversations/{context_id}/execution")
        async def choose_execution_target(
            context_id: str, body: ExecutionRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Point a chat at the server or one of the user's devices.

            The answer is the state the chat is in afterwards - the target, its
            folder and the devices it may switch to - never an echo of the
            request: a device that is not connected leaves the chat where it was.
            """
            known_conversation(space, context_id)
            if not space.set_execution_target(context_id, body.target, body.workdir):
                raise HTTPException(
                    status_code=409,
                    detail=f"No device like {body.target} is connected to this account",
                )
            return JSONResponse({"ok": True, **space.execution_target(context_id)})

        def _preferences_scope_system(
            space: UserSpace, context_id: str, system_key: Optional[str]
        ) -> str:
            """Активная система области настроек: запрос, иначе последняя из метаданных, иначе default."""
            registry = space.registry_of(context_id)
            known = registry.keys() if callable(getattr(registry, "keys", None)) else []
            if system_key:
                if known and system_key not in known:
                    raise HTTPException(status_code=400, detail=f"Unknown system '{system_key}'")
                return system_key
            metadata = space.conversations.get_context_metadata(context_id)
            stored = metadata.get("system_key")
            if isinstance(stored, str) and stored and (not known or stored in known):
                return stored
            return registry.default_key()

        def _model_preferences_payload(
            space: UserSpace,
            context_id: str,
            system_key: Optional[str] = None,
            agent_key: Optional[str] = None,
        ) -> dict[str, Any]:
            """Карта чата + каталог запрошенной области (GET и PUT — один источник).

            С ``agent_key`` каталог — цепочка этого агента активной системы;
            без него — системный каталог (область orchestrate).
            """
            from web_chat.billing import model_preference as model_pref

            prefs = space.model_preferences(context_id)
            scope_system = _preferences_scope_system(space, context_id, system_key)
            # Цепочка пары как есть (порядок конфига) + ревизия конфига:
            # фронт берёт первую доступную модель цепочки для Auto→Exact
            # и ключует кэш меню ревизией, а не вечным loadedKey.
            chain: list[str] = []
            config_revision = ""
            if agent_key:
                chain_fn = getattr(space, "model_chain", None)
                if callable(chain_fn):
                    try:
                        chain = list(chain_fn(scope_system, agent_key, context_id=context_id))
                    except Exception:
                        chain = []
                revision_fn = getattr(space, "model_chain_revision", None)
                if callable(revision_fn):
                    try:
                        config_revision = str(
                            revision_fn(scope_system, agent_key, context_id=context_id) or ""
                        )
                    except Exception:
                        config_revision = ""
            try:
                if agent_key:
                    catalog = space.model_chain_catalog(
                        scope_system, agent_key, context_id=context_id
                    )
                else:
                    # Область без агента — orchestrate: собственный каталог
                    # инструмента из его models/tiers, не цепочка основного агента.
                    orch_fn = getattr(space, "orchestrate_model_catalog", None)
                    if callable(orch_fn):
                        catalog = orch_fn(scope_system, context_id=context_id)
                    else:
                        catalog = space.model_preference_catalog(
                            scope_system, context_id=context_id
                        )
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(
                    status_code=400, detail=f"Unknown scope '{scope_system}/{agent_key}': {exc}"
                ) from None
            if agent_key and not chain:
                chain = list(catalog.keys())
            # Полный каталог для Exact: тот же источник, что редактор цепочек;
            # у пространств без метода остаётся прежний catalog области.
            exact_catalog = catalog
            exact_fn = getattr(space, "exact_model_catalog", None)
            if callable(exact_fn):
                try:
                    exact_catalog = exact_fn(context_id=context_id)
                except TypeError:
                    exact_catalog = exact_fn()
                except Exception:
                    exact_catalog = catalog
            # Capabilities инструментов — для каждого агента активной системы,
            # декларативно из ToolConfig.user_settings (без имён в UI/сервере).
            capabilities: dict[str, Any] = {"system_key": scope_system, "agents": {}}
            caps_fn = getattr(space, "tool_capabilities", None)
            if callable(caps_fn):
                try:
                    capabilities = caps_fn(
                        scope_system, context_id=context_id, preferences=prefs
                    )
                except Exception:
                    capabilities = {"system_key": scope_system, "agents": {}}
            return {
                "context_id": context_id,
                "preferences": prefs.to_dict(),
                "revision": model_pref.preferences_revision(prefs.to_dict()),
                "chain": chain,
                "config_revision": config_revision,
                "system_key": scope_system,
                "agent_key": agent_key or None,
                "catalog": catalog,
                # Полный доступный каталог для Exact (агент и инструменты,
                # любой tier) той же формы, что catalog; старые поля целы.
                "exact_catalog": exact_catalog,
                "efforts": list(model_pref.EFFORTS),
                "model_efforts": {
                    key: model_pref.efforts_for(catalog, key) for key in catalog
                },
                "capabilities": capabilities,
                "tool_settings": prefs.to_dict().get("tool_settings", {}),
                "orchestrate_chain": [] if agent_key else list(catalog.keys()),
            }

        @api.get("/api/chat/conversations/{context_id}/model-preferences")
        async def read_model_preferences(
            context_id: str,
            system_key: Optional[str] = None,
            agent_key: Optional[str] = None,
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            """Authoritative предпочтения модели этого чата (v2): карта per system/agent + orchestrate.

            Каталог — области запроса: ``system_key``+``agent_key`` дают цепочку
            агента (manual пары), только ``system_key`` — системный каталог
            области orchestrate; без параметров — активная система чата.
            """
            known_conversation(space, context_id)
            return JSONResponse(_model_preferences_payload(space, context_id, system_key, agent_key))

        @api.put("/api/chat/conversations/{context_id}/model-preferences")
        async def save_model_preferences(
            context_id: str,
            body: ModelPreferencesUpdateRequest,
            system_key: Optional[str] = None,
            agent_key: Optional[str] = None,
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            """Полная замена карты предпочтений чата по CAS-ревизии из GET.

            Единственный путь записи: обычный send карту не меняет. Выбор
            модели маршрут не пинит — запись применяется по паре, которую
            разрешит маршрутизация хода. Ошибки: 404 нет чата, 409 ревизия,
            400 форма/неизвестная пара/ключ вне каталога её системы/effort.
            """
            from web_chat.billing import model_preference as model_pref

            known_conversation(space, context_id)
            # Область запроса валидна до записи: ответ PUT не должен падать после сохранения.
            _preferences_scope_system(space, context_id, system_key)
            if agent_key:
                try:
                    space.model_chain_catalog(system_key, agent_key, context_id=context_id)
                except Exception as exc:
                    raise HTTPException(
                        status_code=400, detail=f"Unknown scope agent '{agent_key}': {exc}"
                    ) from None
            try:
                current = space.model_preferences(context_id)
            except model_pref.ModelPreferenceError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            if body.revision != model_pref.preferences_revision(current.to_dict()):
                raise HTTPException(status_code=409, detail="Model preferences changed; reload them first")
            try:
                # tool_settings: опущено старым клиентом — сохраняем текущие
                # generic-значения; прислано (хоть {}) — полная замена.
                raw_prefs: dict[str, Any] = {
                    "targets": body.targets,
                    "orchestrate": body.orchestrate,
                }
                if body.tool_settings is not None:
                    raw_prefs["tool_settings"] = body.tool_settings
                elif current.tool_settings or current.orchestrate_tiers:
                    # Старый клиент без tool_settings: generic-значения и явные
                    # tiers orchestrate сохраняем (плоский orchestrate придёт
                    # полем orchestrate выше и не должен затираться derived).
                    injected: dict[str, Any] = {
                        s: {t: dict(v) for t, v in tools.items()}
                        for s, tools in current.tool_settings.items()
                    }
                    for orch_system, tiers_map in current.orchestrate_tiers.items():
                        injected.setdefault(orch_system, {})[
                            model_pref.LEGACY_ORCHESTRATE_TOOL
                        ] = {
                            "tiers": {
                                name: dict(tier_values)
                                for name, tier_values in tiers_map.items()
                            }
                        }
                    raw_prefs["tool_settings"] = injected
                prefs = model_pref.ModelPreferences.from_dict(raw_prefs)
            except model_pref.ModelPreferenceError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            registry = space.registry_of(context_id)
            catalogs: dict[tuple[str, str], dict[str, Any]] = {}

            def _validate_tool_setting_value(s_key, tool_key, fname, value, fdecl, values, fields, tool_catalog) -> None:
                kind = fdecl.get("kind")
                where = f"Setting '{fname}' of tool '{tool_key}' in '{s_key}'"
                if kind == "model":
                    if not isinstance(value, str) or value not in tool_catalog():
                        raise HTTPException(status_code=400, detail=f"{where}: model outside the tool catalog")
                elif kind == "effort":
                    if not isinstance(value, str) or value not in model_pref.EFFORTS:
                        raise HTTPException(status_code=400, detail=f"{where}: unknown effort {value!r}")
                    model_field = next((n for n, d in fields.items() if d.get("kind") == "model"), None)
                    chosen = values.get(model_field) if model_field else None
                    catalog = tool_catalog()
                    if isinstance(chosen, str) and chosen in catalog:
                        allowed = model_pref.efforts_for(catalog, chosen)
                        if allowed and value not in allowed:
                            raise HTTPException(status_code=400, detail=f"{where}: effort not available for model '{chosen}'")
                elif kind == "enum":
                    allowed_values = [o.get("value") for o in (fdecl.get("options") or [])]
                    if value not in allowed_values:
                        raise HTTPException(status_code=400, detail=f"{where}: value {value!r} is not a declared option")
                elif kind == "bool":
                    if not isinstance(value, bool):
                        raise HTTPException(status_code=400, detail=f"{where}: expected a boolean")
                elif kind == "int":
                    if isinstance(value, bool) or not isinstance(value, int):
                        raise HTTPException(status_code=400, detail=f"{where}: expected an integer")
                    if fdecl.get("minimum") is not None and not value >= fdecl["minimum"]:
                        raise HTTPException(status_code=400, detail=f"{where}: below minimum")
                    if fdecl.get("maximum") is not None and value > fdecl["maximum"]:
                        raise HTTPException(status_code=400, detail=f"{where}: above maximum")
                elif kind == "string":
                    if not isinstance(value, str):
                        raise HTTPException(status_code=400, detail=f"{where}: expected a string")
                else:
                    raise HTTPException(status_code=400, detail=f"{where}: unsupported kind {kind!r}")
            def _decl_scope(fdecl: dict[str, Any], tiers_present: bool) -> str:
                # Эффективный scope декларации из словаря: явный побеждает,
                # иначе model/effort при тирах инструмента — tier (как в схеме).
                if fdecl.get("scope"):
                    return str(fdecl["scope"])
                if fdecl.get("kind") in ("model", "effort") and tiers_present:
                    return "tier"
                return "global"

            _tier_groups_cache: dict[tuple[str, str], dict[str, Any]] = {}

            def _tier_groups_for(s_key: str, tool_key: str, tool_catalog) -> dict[str, Any]:
                pair = (s_key, tool_key)
                if pair not in _tier_groups_cache:
                    getter = getattr(space, "tool_tier_catalog", None)
                    if callable(getter):
                        _tier_groups_cache[pair] = getter(
                            s_key, tool_key, context_id=context_id
                        )
                    else:
                        _tier_groups_cache[pair] = {
                            "base": list(tool_catalog()),
                            "tiers": {},
                        }
                return _tier_groups_cache[pair]

            def _validate_tool_tiers(s_key, tool_key, tiers_map, fields, tool_catalog) -> None:
                """Per-tier значения: имя tier, поле и модель — только свои."""
                if not isinstance(tiers_map, dict):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Setting 'tiers' of tool '{tool_key}' in '{s_key}': must be an object",
                    )
                groups = _tier_groups_for(s_key, tool_key, tool_catalog)
                group_tiers = groups.get("tiers") or {}
                if not group_tiers:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Tool '{tool_key}' in '{s_key}' declares no tiers",
                    )
                for tier_name, tier_values in tiers_map.items():
                    if not isinstance(tier_values, dict):
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Setting 'tiers[{tier_name}]' of tool '{tool_key}' "
                                f"in '{s_key}': must be an object"
                            ),
                        )
                    if tier_name != "" and tier_name not in group_tiers:
                        known = ", ".join(sorted(group_tiers))
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Unknown tier '{tier_name}' for tool '{tool_key}' "
                                f"in '{s_key}'; known tiers: {known}"
                            ),
                        )
                    for fname, value in tier_values.items():
                        fdecl = fields.get(fname)
                        where = f"Setting '{fname}' of tool '{tool_key}' in '{s_key}'"
                        if fdecl is None:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Unknown setting '{fname}' for tool '{tool_key}' in '{s_key}'",
                            )
                        if _decl_scope(fdecl, True) != "tier":
                            raise HTTPException(
                                status_code=400,
                                detail=f"{where}: setting is not tier-scoped",
                            )
                        # Модель Exact внутри tier может отсутствовать в его
                        # списке/цепочке — предел теперь exact-каталог (проверка
                        # ниже в kind=model по tool_catalog, который PUT-слой
                        # для Exact подставляет полным).
                        _validate_tool_setting_value(
                            s_key, tool_key, fname, value, fdecl, tier_values, fields, tool_catalog
                        )

            def _validate_tool_settings(known_systems: list[str]) -> None:
                """Generic tool_settings по декларациям ToolConfig.user_settings."""
                decl_fn = getattr(space, "tool_setting_declarations", None)
                declared_by_system: dict[str, Any] = {}

                def _declared(system_key: str) -> dict[str, Any]:
                    if system_key not in declared_by_system:
                        declared_by_system[system_key] = (
                            decl_fn(system_key, context_id=context_id) if callable(decl_fn) else {}
                        )
                    return declared_by_system[system_key]

                # Неизвестные поля orchestrate в присланных tool_settings:
                # объявленные — по декларации, без неё — только легаси-поля.
                for s_key, tools in (body.tool_settings or {}).items():
                    if known_systems and s_key not in known_systems:
                        raise HTTPException(
                            status_code=400, detail=f"Unknown tool_settings system '{s_key}'"
                        )
                    orch_values = (tools or {}).get(model_pref.LEGACY_ORCHESTRATE_TOOL)
                    if orch_values:
                        declared_fields = _declared(s_key).get(
                            model_pref.LEGACY_ORCHESTRATE_TOOL
                        )
                        allowed = (
                            set(declared_fields) | {"tiers"}
                            if declared_fields
                            else {"model_key", "effort", "tiers"}
                        )
                        unknown = sorted(set(orch_values) - allowed)
                        if unknown:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Unknown orchestrate setting(s) {unknown} for '{s_key}'",
                            )
                if not callable(decl_fn):
                    return
                # Per-tier значения orchestrate не лежат в prefs.tool_settings
                # (легаси-инструмент), поэтому проверяем их отдельным слоем —
                # теми же правилами, что generic-инструменты ниже.
                # Каталог для tier-моделей — exact контекста, если он есть.
                _tiers_exact_getter = getattr(space, "exact_model_catalog", None)
                orch_getter = getattr(space, "orchestrate_model_catalog", None) or space.model_preference_catalog
                if callable(_tiers_exact_getter):
                    def orch_getter(system_key: str = "", context_id: Any = None) -> dict[str, Any]:  # type: ignore[no-redef]
                        try:
                            return _tiers_exact_getter(context_id=context_id)
                        except TypeError:
                            return _tiers_exact_getter()
                for orch_system, tiers_map in getattr(prefs, "orchestrate_tiers", {}).items():
                    orch_fields = _declared(orch_system).get(model_pref.LEGACY_ORCHESTRATE_TOOL)
                    if orch_fields is None:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"Tool '{model_pref.LEGACY_ORCHESTRATE_TOOL}' declares no "
                                f"user settings in '{orch_system}'"
                            ),
                        )

                    def _orch_catalog(system_key: str = orch_system) -> dict[str, Any]:
                        return orch_getter(system_key, context_id=context_id)

                    _validate_tool_tiers(
                        orch_system,
                        model_pref.LEGACY_ORCHESTRATE_TOOL,
                        tiers_map,
                        orch_fields,
                        _orch_catalog,
                    )
                for s_key, tools in prefs.tool_settings.items():
                    declared = _declared(s_key)
                    for tool_key, values in tools.items():
                        fields = declared.get(tool_key)
                        if fields is None:
                            raise HTTPException(
                                status_code=400,
                                detail=f"Tool '{tool_key}' declares no user settings in '{s_key}'",
                            )
                        catalog: dict[str, Any] | None = None

                        def _tool_catalog() -> dict[str, Any]:
                            nonlocal catalog
                            if catalog is None:
                                # Exact-выборы (flat и любой tier) сверяем с полным
                                # exact-каталогом контекста; без метода — прежний
                                # каталог инструмента/системы.
                                exact_getter = getattr(space, "exact_model_catalog", None)
                                if callable(exact_getter):
                                    try:
                                        catalog = exact_getter(context_id=context_id)
                                    except TypeError:
                                        catalog = exact_getter()
                                else:
                                    getter = getattr(space, "tool_model_catalog", None)
                                    catalog = (
                                        getter(s_key, tool_key, context_id=context_id)
                                        if callable(getter)
                                        else space.model_preference_catalog(
                                            s_key, context_id=context_id
                                        )
                                    )
                            return catalog

                        if "tiers" in values:
                            _validate_tool_tiers(
                                s_key, tool_key, values["tiers"], fields, _tool_catalog
                            )
                        for fname, value in values.items():
                            if fname == "tiers":
                                continue  # псевдо-поле проверено выше целиком
                            fdecl = fields.get(fname)
                            if fdecl is None:
                                raise HTTPException(
                                    status_code=400,
                                    detail=f"Unknown setting '{fname}' for tool '{tool_key}' in '{s_key}'",
                                )
                            _validate_tool_setting_value(
                                s_key, tool_key, fname, value, fdecl, values, fields, _tool_catalog
                            )
            try:
                # Exact-каталог контекста (если пространство его даёт) — единый
                # предел для manual агента/оркестратора; без метода — прежние
                # каталоги пары/инструмента (совместимость с fake-пространствами).
                _exact_getter = getattr(space, "exact_model_catalog", None)
                _exact_cache: dict[str, Any] = {}

                def _exact_catalog() -> dict[str, Any]:
                    if "catalog" not in _exact_cache:
                        try:
                            _exact_cache["catalog"] = _exact_getter(context_id=context_id)
                        except TypeError:
                            _exact_cache["catalog"] = _exact_getter()
                    return _exact_cache["catalog"]

                for target_system, agents in prefs.targets.items():
                    for target_agent, entry in agents.items():
                        if not registry.selection_is_valid(target_system, target_agent):
                            raise HTTPException(
                                status_code=400,
                                detail=f"Unknown target '{target_system}/{target_agent}' for this chat",
                            )
                        if entry.manual:
                            # Manual пары — полный exact-каталог контекста: модель
                            # может отсутствовать в цепочке пары, но не в каталоге.
                            if callable(_exact_getter):
                                pair_key = ("__exact__", "")
                                if pair_key not in catalogs:
                                    catalogs[pair_key] = _exact_catalog()
                            else:
                                pair_key = (target_system, target_agent)
                                if pair_key not in catalogs:
                                    catalogs[pair_key] = space.model_chain_catalog(
                                        target_system, target_agent, context_id=context_id
                                    )
                            model_pref.validate_against_catalog(catalogs[pair_key], entry)
                # Orchestrate по системам: каждая запись проверяется каталогом
                # СВОЕЙ системы (G: запись A не обязана существовать в B и не
                # блокирует сохранение в B). Неизменённый легаси-fallback не
                # перепроверяется здесь: runtime резолвит его по routed-системе
                # на каждом ходе и откажет шагу без подмены, если ключа там нет.
                # Orchestrate manual сверяем с exact-каталогом контекста, если он
                # есть (модель может отсутствовать в models/tiers инструмента).
                _orch_exact_getter = getattr(space, "exact_model_catalog", None)
                orch_getter = getattr(space, "orchestrate_model_catalog", None) or space.model_preference_catalog
                if callable(_orch_exact_getter):
                    def orch_getter(system_key: str = "", context_id: Any = None) -> dict[str, Any]:  # type: ignore[no-redef]
                        try:
                            return _orch_exact_getter(context_id=context_id)
                        except TypeError:
                            return _orch_exact_getter()
                known_systems = registry.keys() if callable(getattr(registry, "keys", None)) else []
                for orch_system, orch_entry in prefs.orchestrate_systems.items():
                    if known_systems and orch_system not in known_systems:
                        raise HTTPException(
                            status_code=400, detail=f"Unknown orchestrate system '{orch_system}'"
                        )
                    if orch_entry.manual:
                        model_pref.validate_against_catalog(
                            orch_getter(orch_system, context_id=context_id), orch_entry
                        )
                fallback = prefs.orchestrate_fallback
                if (
                    fallback is not None
                    and fallback.manual
                    and fallback != current.orchestrate_fallback
                ):
                    scope_system = _preferences_scope_system(space, context_id, system_key)
                    model_pref.validate_against_catalog(
                        orch_getter(scope_system, context_id=context_id), fallback
                    )
                # Generic tool_settings: по декларациям user_settings системы.
                _validate_tool_settings(list(known_systems))
            except HTTPException:
                raise
            except model_pref.ModelPreferenceError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            space.set_model_preferences(context_id, prefs)
            # Ответ — в той же области, что и запрос (P2-2: PUT не теряет system_key/agent_key).
            return JSONResponse(_model_preferences_payload(space, context_id, system_key, agent_key))

        @api.patch("/api/chat/conversations/{context_id}")
        async def rename_conversation(
            context_id: str, body: ConversationRenameRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            title = " ".join(body.title.split())
            if not title:
                raise HTTPException(status_code=400, detail="Title must not be empty")
            # A title the user chose outranks the one derived from messages.
            if not space.context_manager().update_context_metadata(
                context_id, {"title": title, "title_locked": True}, create=False
            ):
                raise HTTPException(status_code=404, detail="Conversation not found")
            return JSONResponse({"id": context_id, "title": title})

        @api.delete("/api/chat/conversations/{context_id}")
        async def delete_conversation(
            context_id: str, user: User = Depends(current_user), space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            manager = space.context_manager()
            family = manager.family(context_id)
            if any(space.turns.is_busy(member) for member in family):
                raise HTTPException(status_code=409, detail="Wait for the current operation before deleting this chat")
            # A conversation goes with all its branches - and its space and memory,
            # unless another chat still works in that space.
            of_spaces = getattr(space, "chat_space_ids", None)
            spaces = of_spaces(family) if of_spaces is not None else set()
            deleted = manager.delete_family(context_id)
            if not deleted:
                raise HTTPException(status_code=404, detail="Conversation not found")
            # The steps of the chats that are gone go with them: their messages
            # are deleted, so nothing could ever ask for a payload again.
            forget = getattr(space, "forget_trace_steps", None)
            if forget is not None:
                await asyncio.to_thread(forget, deleted)
            release = getattr(space, "release_chats", None)
            if release is not None:
                await release(deleted, spaces)
            # A deleted chat's public copy goes with it: the link must not
            # outlive the conversation its owner deleted.
            if self.shares is not None:
                self.shares.remove_contexts(user.id, deleted)
            return JSONResponse({"id": context_id, "deleted": True, "contexts": deleted})

        @api.post("/api/chat/conversations/{context_id}/branches")
        async def create_branch(
            context_id: str, body: BranchRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Fork the conversation before a user message, for an edited version of it.

            The client then sends the new text into the branch with ``edit_of``.
            A turn running in the conversation must be stopped first.
            """
            manager = space.context_manager()
            if not manager.has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")
            if space.turns.is_busy(context_id):
                raise HTTPException(status_code=409, detail="Wait for the current operation before editing a message")
            metadata = manager.get_context_metadata(context_id)
            registry = await space.registry_for(context_id)
            system = metadata.get("routed_system") or registry.default_key()
            factory = registry.factory(system)
            try:
                branch_id = await factory.fork_conversation(context_id, body.message_id)
            except KeyError:
                raise HTTPException(status_code=404, detail="Message not found") from None
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            slot = manager.get_context_metadata(branch_id).get("branch_slot")
            # The branch inherited its messages from this chat, so it inherits
            # their heavier steps too: a payload of a step it shows must open
            # there exactly as it does here (web_chat.trace_store).
            carry = getattr(space, "copy_trace_steps", None)
            if carry is not None:
                await asyncio.to_thread(carry, context_id, branch_id)
            return JSONResponse({"id": branch_id, "edit_of": slot, "root": manager.branch_root(branch_id)})

        async def holding_factory(space: UserSpace, context_id: str, action: str, work: Callable[[Any], Any]) -> Any:
            """Run *work* on the factory whose agents worked in the conversation,
            holding the conversation the while, so no turn starts mid-change."""
            manager = space.context_manager()
            if not manager.has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")
            if space.turns.is_running(context_id) or not space.turns.claim(context_id):
                raise HTTPException(status_code=409, detail=f"Wait for the current operation before {action}")
            try:
                registry = await space.registry_for(context_id)
                system = manager.get_context_metadata(context_id).get("routed_system") or registry.default_key()
                return await work(registry.factory(system))
            except KeyError:
                raise HTTPException(status_code=404, detail="Message not found") from None
            finally:
                space.turns.release(context_id)

        @api.post("/api/chat/conversations/{context_id}/forks")
        async def fork_conversation(
            context_id: str, body: BranchRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """A new chat that is this one up to the end of the message's turn,
            the agents' memory included (SessionUpkeep.fork_to_new)."""
            fork_id = await holding_factory(
                space, context_id, "forking", lambda factory: factory.fork_to_new(context_id, body.message_id)
            )
            # A fork is this chat's own history: the heavier steps of the messages
            # it holds come with it, so its timeline opens like the original's.
            carry = getattr(space, "copy_trace_steps", None)
            if carry is not None:
                await asyncio.to_thread(carry, context_id, fork_id)
            return JSONResponse({"id": fork_id, "root": fork_id})

        # -- reference-only bootstrap (core.migration) ----------------------
        # A conversation that cannot be continued here - legacy, or pinned to
        # another version/system - can be *referenced* from a new empty
        # conversation. The preview writes nothing; the POST needs the token
        # from it and an explicit confirmation. No history, execution, queue,
        # session or workspace file is imported, and the original is untouched.

        def migration_target(space: UserSpace, context_id: str) -> tuple[Any, dict[str, str]]:
            """The configuration and explicit selection the new chat is pinned to.

            The current default system of the space, loaded from its registry -
            no factory, no chat runtime, so a preview writes nothing and starts
            no container. The selection is the one a new chat makes when the
            user picks it explicitly, so the target's first turn runs the
            system it was pinned to instead of routing elsewhere. The source's
            ``routed_system`` is deliberately not inherited.
            """
            registry = space.registry_of(context_id)
            system_key = registry.default_key()
            config = registry.config(system_key)
            return config, {
                "system_key": system_key,
                "agent_key": config.get_default_agent(),
            }

        @api.get("/api/chat/conversations/{context_id}/migration")
        async def migration_preview(
            context_id: str, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Dry run: the reference-only bootstrap report and its confirmation token."""
            manager = space.context_manager()
            if not manager.has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")
            config, selection = migration_target(space, context_id)
            report = await asyncio.to_thread(
                migration.plan, manager, context_id, config, selection=selection
            )
            return JSONResponse(report)

        @api.post("/api/chat/conversations/{context_id}/migration")
        async def migration_apply(
            context_id: str, body: MigrationRequest, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Bootstrap the reference-only conversation under a confirmed, bound request."""
            manager = space.context_manager()
            if not manager.has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")
            if not body.confirm:
                raise HTTPException(status_code=400, detail="Explicit confirmation is required")
            config, selection = migration_target(space, context_id)
            if space.turns.is_running(context_id) or not space.turns.claim(context_id):
                raise HTTPException(
                    status_code=409, detail="Wait for the current operation before migrating this conversation"
                )
            try:
                # The migration hashes and writes files: sync work, off the loop,
                # and no factory or runtime is built for it.
                report = await asyncio.to_thread(
                    migration.apply,
                    manager,
                    context_id,
                    config,
                    confirmation=body.plan_token,
                    confirm=True,
                    selection=selection,
                )
            finally:
                space.turns.release(context_id)
            if report.get("status") in ("applied", "completed"):
                target_id = (report.get("target") or {}).get("context_id")
                assign = getattr(space, "assign_chat_space", None)
                if target_id and assign is not None:
                    # The normal new chat's space: metadata only, no directory is
                    # made and no container started at migration time.
                    assign(target_id)
                return JSONResponse(report)
            if report.get("code") in (migration.CONFIRMATION_REQUIRED, migration.CONFIRMATION_STALE):
                return JSONResponse(report, status_code=409)
            if report.get("code") == migration.SYSTEM_UNRESOLVED:
                return JSONResponse(report, status_code=503)
            return JSONResponse(report, status_code=409)

        @api.post("/api/chat/conversations/{context_id}/checkpoints/{turn_id}/restore")
        async def restore_checkpoint(
            context_id: str, turn_id: str, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Bring the chat's workspace back to before turn *turn_id*: every file
            changed since - by that turn or later ones, by any tool - as it was."""
            manager = space.context_manager()
            kept = (manager.get_context_metadata(context_id).get(CHECKPOINTS_KEY) or {}).get(turn_id)
            if kept is None:
                raise HTTPException(status_code=404, detail="This turn has no checkpoint")

            async def restore(_factory: Any) -> list:
                of_chat = getattr(space, "restore_checkpoint", None)
                if of_chat is not None:
                    # This turn and the chat's later ones: in shared spaces only their changes go back.
                    every = list((manager.get_context_metadata(context_id).get(CHECKPOINTS_KEY) or {}).items())
                    since = [entry for key, entry in every[[key for key, _ in every].index(turn_id):]]
                    return await asyncio.to_thread(of_chat, context_id, kept["before"], since)
                workspace = space.conversation_workspace(context_id)
                return await asyncio.to_thread(space.checkpoints.restore, workspace, kept["before"])

            try:
                restored = await holding_factory(space, context_id, "restoring files", restore)
            except CheckpointError as exc:
                raise HTTPException(status_code=500, detail=f"Could not restore: {exc}") from None
            return JSONResponse({"id": context_id, "turn_id": turn_id, "restored": restored})

        @api.delete("/api/chat/conversations/{context_id}/messages/{message_id}")
        async def delete_message(
            context_id: str, message_id: str, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """Delete a message from the chat and the agent's context; a request
            takes its whole turn with it (SessionUpkeep.delete_message)."""
            result = await holding_factory(
                space, context_id, "deleting a message", lambda factory: factory.delete_message(context_id, message_id)
            )
            return JSONResponse({"id": context_id, **result})

        @api.put("/api/chat/conversations/{context_id}/ui/{message_id}/{ui_id}")
        async def save_ui_state(
            context_id: str,
            message_id: str,
            ui_id: str,
            body: UiStateRequest,
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            """Keep the local choices of a presented interface (web_chat.ui_state).

            Sorting and selection happen on the page; this only remembers the
            result, checked against the document it belongs to. A stale
            ``state_revision`` answers 409 with the values that are current, so
            a second tab is never overwritten silently.
            """
            manager = space.context_manager()
            try:
                state = await asyncio.to_thread(
                    ui_state.save_values,
                    manager,
                    context_id,
                    message_id,
                    ui_id,
                    body.model_dump(),
                )
            except ui_state.UiStateError as exc:
                if exc.code == "ui.not_found":
                    status = 404
                elif exc.code == "ui.stale":
                    status = 409
                else:
                    status = 400
                return JSONResponse(exc.as_dict(), status_code=status)
            return JSONResponse(state)

        @api.post("/api/chat/conversations/{context_id}/compact")
        async def compact_conversation(context_id: str, space: UserSpace = Depends(current_space)) -> JSONResponse:
            """Summarize the agents' sessions in this conversation now (core.context_budget).

            A chat no agent has routed to yet is not a refusal: the system's
            default agent stands in, so a manual compact never fails on the
            missing routing. The answer carries the marker the compaction
            wrote into the stored thread - the token counts, the summary and
            when it was written (``compacted``) - so the client draws it at
            once, without waiting to read the conversation back; the next
            read shows the same marker from the thread itself.
            """
            manager = space.context_manager()
            if not manager.has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")
            metadata = manager.get_context_metadata(context_id)
            agent = metadata.get("routed_agent") or None
            if not space.turns.claim(context_id):
                raise HTTPException(status_code=409, detail="Wait for the running turn or compaction before compacting")
            try:
                registry = await space.registry_for(context_id)
                system = metadata.get("routed_system") or registry.default_key()
                factory = registry.factory(system)
                target = agent or _default_agent_key(factory)
                if not target:
                    raise HTTPException(
                        status_code=422, detail="This system defines no agent to compact this chat with"
                    )
                # The markers the thread holds now; the ones past this point
                # are what this compaction wrote.
                markers_before = len(_compaction_markers(manager, context_id))
                outcome = await factory.compact_session(target, context_id, force=True)
                markers = _compaction_markers(manager, context_id)
            finally:
                space.turns.release(context_id)
            if outcome is None:
                raise HTTPException(status_code=422, detail="Nothing was compacted: the context is empty or the summary failed")
            # The marker this compaction wrote; when none is visible in the
            # thread (a context the chat does not render), the outcome speaks
            # for itself.
            written = markers[markers_before:]
            marker = written[-1] if written else {}
            compacted = {
                "tokens_before": marker.get("tokens_before", outcome.get("tokens_before")),
                "tokens_after": marker.get("tokens_after", outcome.get("tokens_after")),
                "summary": outcome.get("summary"),
                "timestamp": marker.get("timestamp")
                or outcome.get("timestamp")
                or datetime.now(timezone.utc).isoformat(),
            }
            return JSONResponse({"id": context_id, **outcome, "compacted": compacted})

        @api.post("/api/chat/conversations/{context_id}/activate")
        async def activate_branch(context_id: str, space: UserSpace = Depends(current_space)) -> JSONResponse:
            """Make this branch the one its conversation opens with."""
            manager = space.context_manager()
            if not manager.has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")
            manager.set_active_branch(context_id)
            return JSONResponse({"id": context_id, "root": manager.branch_root(context_id)})

        @api.get("/api/chat/conversations/{context_id}")
        async def get_conversation(
            context_id: str, request: Request, space: UserSpace = Depends(current_space)
        ) -> Response:
            """The chat as it renders: traces without their large payloads (each
            such step is ``lazy``, its record at .../steps/{id}). The ETag lets
            an unchanged chat answer 304 with no body."""
            manager = space.context_manager()
            # A chat written before the step store existed still holds whole tool
            # payloads in its messages' traces: opening it moves them out once
            # (web_chat.space.UserSpace.lighten_traces), so this answer and the
            # ones after it are built from slim steps.
            lighten = getattr(space, "lighten_traces", None)
            if lighten is not None:
                await lighten(context_id)
            active = space.turns.running(context_id)
            if active is None:
                # A turn the record says is running died with an earlier
                # process: show it as interrupted, with Continue.
                manager.recover_abandoned_turn(context_id)
            view = manager.conversation_view(context_id)
            if view is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            shown = [
                msg
                for msg in view["messages"]
                if not is_tool_result(msg) and not is_legacy_project_context_seed(msg)
            ]
            pending = manager.pending_interruption(context_id) is not None
            # A compaction marker after an interruption does not end the dialogue.
            last_turn = max((i for i, msg in enumerate(shown) if (msg.metadata or {}).get("type") != COMPACTED_TYPE), default=-1)
            versions = manager.message_versions(context_id)
            messages = [
                serialize_message(
                    msg,
                    resumable=pending and index == last_turn,
                    versions=versions.get((msg.metadata or {}).get("message_id")),
                )
                for index, msg in enumerate(shown)
            ]
            checkpoints = view["metadata"].get(CHECKPOINTS_KEY) or {}
            for message, stored in zip(messages, shown):
                message["trace"] = slim_steps(message.get("trace"))
                # Typed public communication, durable with the message: the turn's
                # stored events when it has them, else the same events derived from
                # its trace (an older chat replays unchanged). Internal reports and
                # thinking never pass this gate (web_chat.observer.public_events).
                message["events"] = public_message_events(stored)
                # The model that answered the turn, stored with its answer
                # (web_chat.session._persist_trace): the chip the live "model"
                # frames showed, for a page that reads the chat afterwards.
                message["answer_model"] = stored_answer_model(stored)
                # Снимок выбора того же хода: цепочка, пропущенные, усилие.
                message["model_selection"] = stored_model_selection(stored)
                # The request of a turn that changed files: Restore goes back to before it.
                turn_id = (stored.metadata or {}).get("turn_id")
                kept = checkpoints.get(turn_id) if message["role"] == "user" and turn_id else None
                if kept and kept.get("files"):
                    message["checkpoint"] = {"turn_id": turn_id, "files": kept["files"]}
            active_turn = (
                {
                    "message": active[0].message,
                    "resumes": active[0].resumes,
                    "elapsed_ms": active[0].elapsed_ms,
                    "started_at_ms": getattr(active[0], "started_at_ms", None),
                    "run_id": getattr(active[0], "run_id", None),
                }
                if active is not None
                else None
            )
            body = JSONResponse({
                "id": context_id,
                "root": manager.branch_root(context_id),
                "messages": messages,
                # Messages waiting for their turn (web_chat.delivery).
                "pending": MessageQueue(manager, context_id).public(),
                # A whitelist, not the whole record: checkpoints and anything a
                # tool left in the metadata stay server side.
                "metadata": project_metadata(view["metadata"]),
                "active_turn": active_turn,
                # What this conversation is pinned to, when the manager keeps
                # revisions: read-only, secret-free, and absent for legacy chats.
                "revision": _revision_view(manager, context_id),
            }).body
            etag = '"' + hashlib.sha1(body).hexdigest() + '"'
            headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
            if etag in (request.headers.get("if-none-match") or ""):
                return Response(status_code=304, headers=headers)
            return Response(body, media_type="application/json", headers=headers)

        @api.get("/api/chat/conversations/{context_id}/messages/{message_id}/steps/{step_id}")
        async def conversation_step(
            context_id: str, message_id: str, step_id: str, space: UserSpace = Depends(current_space)
        ) -> JSONResponse:
            """One trace step with everything it holds: what a lazy step left out.

            Three sources, in this order: the turn still running (its recorder is
            the only place its steps exist), the space's step store (where the
            payloads of a finished turn wait, web_chat.trace_store), and the
            message's own trace - a step small enough to keep, and every chat
            written before the store existed.
            """
            manager = space.context_manager()
            # The 404 is answered by the catalog, not by opening the chat: a
            # step lives in the store, and the conversation's messages are only
            # needed for the oldest chats, whose steps stayed inline.
            if not manager.has_context(context_id):
                raise HTTPException(status_code=404, detail="Conversation not found")
            # A live step is opened while its turn runs: the recorder holds it and
            # no message does yet. "live" is the id the chat reserves for that case.
            turns = getattr(space, "turns", None)
            active = turns.get(context_id) if turns is not None else None
            step = active[0].step_record(step_id) if active is not None else None
            if step is not None:
                return JSONResponse(step)
            if message_id == LIVE_MESSAGE_ID:
                raise HTTPException(status_code=404, detail="Step not found")
            store = getattr(space, "trace_store", None)
            if store is not None:
                step = await asyncio.to_thread(store.get_step, context_id, message_id, step_id)
                if step is not None:
                    return JSONResponse(step)
            view = manager.conversation_view(context_id)
            if view is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            for msg in view["messages"]:
                metadata = msg.metadata or {}
                if metadata.get("message_id") != message_id:
                    continue
                for step in serialize_message(msg)["trace"] or []:
                    if isinstance(step, dict) and step.get("id") == step_id:
                        return JSONResponse(step)
            raise HTTPException(status_code=404, detail="Step not found")

        # The server's config files are the operator's: an admin edits them
        # where they live. An account edits its own version of a preset, which
        # its space runs in place of the preset (web_chat.user_settings).
        @api.get("/api/settings")
        async def get_settings(
            target: Optional[str] = None,
            user: User = Depends(current_user),
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            from web_chat import user_settings

            try:
                if not user.is_admin:
                    return JSONResponse(user_settings.payload(self.deployment, space, target))
                return JSONResponse(self._settings_payload(space, target))
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except user_settings.UserSettingsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        # An admin's save takes no lease on the user's space: the edit retires
        # every space, and one held by the request itself could not be rebuilt.
        @api.put("/api/settings/structured")
        async def save_structured_settings(
            body: SettingsStructuredUpdateRequest,
            user: User = Depends(current_user),
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            from web_chat import user_settings

            if not user.is_admin:
                # An account's edit touches only its own space: the space is at
                # hand, so it picks the change up without retiring the others.
                try:
                    return JSONResponse(
                        user_settings.save(
                            self.deployment, space, body.target,
                            config=body.config, revision=body.revision,
                        )
                    )
                except KeyError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except (user_settings.UserSettingsError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                expected = getattr(body, "revision", None)
                if expected and self.deployment.config_revision(body.target) != expected:
                    raise RuntimeError("Configuration changed since it was loaded; reload before saving.")
                self.deployment.save_structured_config(body.config, body.target)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse(await self._configs_changed(user, body.target))

        @api.put("/api/settings/yaml")
        async def save_yaml_settings(
            body: SettingsYamlUpdateRequest,
            user: User = Depends(current_user),
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            from web_chat import user_settings

            if not user.is_admin:
                try:
                    return JSONResponse(
                        user_settings.save(
                            self.deployment, space, body.target,
                            yaml_content=body.yaml_content, revision=body.revision,
                        )
                    )
                except KeyError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except (user_settings.UserSettingsError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                if body.revision and self.deployment.config_revision(body.target) != body.revision:
                    raise RuntimeError("Configuration changed since it was loaded; reload before saving.")
                self.deployment.save_yaml_config(body.yaml_content, body.target)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse(await self._configs_changed(user, body.target))

        # Узкий путь редактора цепочек: каталог — общий реестр развертывания,
        # а не models.use системы; запись меняет только цепочку одного агента
        # и только по ревизии, которую отдал GET (устаревшая — 409).
        @api.get("/api/settings/model-chain")
        async def get_model_chain(
            agent_key: str,
            target: Optional[str] = None,
            user: User = Depends(current_user),
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            from web_chat import user_settings

            try:
                if not user.is_admin:
                    return JSONResponse(
                        user_settings.model_chain(self.deployment, space, target, agent_key)
                    )
                return JSONResponse(self.deployment.model_chain(target, agent_key))
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        @api.put("/api/settings/model-chain")
        async def save_model_chain_settings(
            body: SettingsModelChainUpdateRequest,
            user: User = Depends(current_user),
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            from web_chat import user_settings
            from web_chat.deployment import ModelChainConflict

            if not user.is_admin:
                try:
                    result = user_settings.save_model_chain(
                        self.deployment, space, body.target, body.agent_key,
                        body.model_keys, revision=body.revision,
                    )
                    # Как админский путь: инвалидируем пространства, чтобы
                    # каталоги перечитали конфиг, а не жили на кэше.
                    # Settings payload не-админу не строим — ответ прежний.
                    self.spaces.invalidate()
                    await self.spaces.sweep()
                    return JSONResponse(result)
                except ModelChainConflict as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except KeyError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except (user_settings.UserSettingsError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                self.deployment.save_model_chain(
                    body.target, body.agent_key, body.model_keys, revision=body.revision
                )
            except ModelChainConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            # Как обычная админская запись: пространства перечитывают конфиг.
            await self._configs_changed(user, body.target)
            return JSONResponse(self.deployment.model_chain(body.target, body.agent_key))

        @api.post("/api/settings/reset")
        async def reset_settings(
            target: str,
            user: User = Depends(current_user),
            space: UserSpace = Depends(current_space),
        ) -> JSONResponse:
            """Throw this account's version of a preset away; the preset applies again."""
            from web_chat import user_settings

            if user.is_admin:
                raise HTTPException(status_code=400, detail="Admins change a preset where it lives.")
            try:
                return JSONResponse(user_settings.reset(self.deployment, space, target))
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except (user_settings.UserSettingsError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        @api.websocket("/api/chat/ws/{context_id}")
        async def chat_ws(websocket: WebSocket, context_id: str, space: UserSpace = Depends(current_space)) -> None:
            from web_chat.session import chat_session

            authorize = self.auth.revalidator(websocket) if self.auth is not None else None
            await chat_session(space, websocket, context_id, authorize=authorize)


def create_app(
    deployment: Deployment,
    spaces: SpacePool,
    **options: Any,
) -> FastAPI:
    return WebChatServer(deployment, spaces, **options).app
