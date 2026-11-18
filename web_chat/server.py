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
import hashlib
import hmac
import os
import logging
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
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
    UiStateRequest,
)
from web_chat.security import OriginGuard, TrustedHostMiddleware, refusal
from web_chat.space import IsolationUnavailable, UserSpace, WorkspaceChoiceError
from web_chat.spaces import SpacePool
from core.interruption import COMPACTED_TYPE
from core import migration
from web_chat.trace import is_tool_result
from core.checkpoints import CheckpointError
from web_chat.session import CHECKPOINTS_KEY
from web_chat.observer import public_message_events
from web_chat import ui_state
from web_chat.views import (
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

#: The only parts of the package a browser may fetch: the client's code and its
#: styles, with the two voice scripts and the favicon assets beside them.
#: Everything else in ``web_chat`` - the server's own modules, its records -
#: is never public.
PUBLIC_STATIC_DIRS = ("js", "styles")
PUBLIC_STATIC_FILES = (
    "voice.js",
    "voice-capture.js",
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


@lru_cache(maxsize=1)
def config_schema() -> dict[str, Any]:
    """The JSON schema of a config file (schemas.GridConfig)."""
    from schemas import GridConfig

    return GridConfig.model_json_schema()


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
        snapshot: Optional[Any] = None,
        local_cli_login: bool = False,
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
        self.reviews = reviews
        # Which code this process runs, read once: a restart that seems to change
        # nothing can then be checked against the commit the server actually loaded.
        self.build_info = read_build_info()
        from web_chat.usage import UsageStore

        self.usage = usage if usage is not None else UsageStore()
        from web_chat.usage_snapshot import UsageSnapshot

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
        # Published chats: a snapshot per link, outside every space. Without a
        # directory the routes say sharing is off rather than publishing nowhere.
        from web_chat.shares import ShareStore

        self.shares = ShareStore(shares_dir) if shares_dir is not None else None
        from web_chat.export import missing_export_dependencies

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
                try:
                    response = await call_next(request)
                finally:
                    self._mutations -= int(mutation)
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

        register_personal_agent_routes(api, self.current_space)
        from web_chat.memory_api import register_memory_routes

        # The memory panel's API: records of the user's own workspace memory.
        register_memory_routes(api, self.current_space)
        from web_chat.uploads import register_upload_routes

        register_upload_routes(api, self.current_space, lambda: self.deployment.uploads_policy)
        from web_chat.explorer_api import register_explorer_routes

        # The files page: browse, edit and arrange the workspace.
        register_explorer_routes(api, self.current_space)
        from web_chat.tasks_api import register_task_routes

        # The tracker page's own API: the user's tasks, live from bd.
        register_task_routes(api, self.current_space)
        from web_chat.projects_api import register_project_routes

        # The projects: the hierarchy over the user's conversations.
        register_project_routes(api, self.current_space)
        from web_chat.map_api import register_map_routes

        # The visual GRID: one project as a map - its place, tasks, chats and results.
        # The commit it shows is the one this process read at startup, not a new read.
        register_map_routes(api, self.current_space, build=lambda: self.build_info)
        from web_chat.export_api import register_export_routes, register_public_share_routes

        # A chat as a file, and a chat as a link anyone may read.
        register_export_routes(api, self.current_user, self.current_space, self.shares)
        register_public_share_routes(self.app, self.shares)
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
                from web_chat.voice import VoiceService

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
        else:
            self._register_voice(api, identified)
        self.app.include_router(api)

    def _register_voice(self, api: APIRouter, identified: list) -> None:
        """Speech, for a server without accounts only.

        It runs on models loaded once for the whole server and no user limit
        counts it, so a server with accounts does not offer it at all: its
        routes are not there. A single-user server offers it when the config
        turns it on (``voice.enabled``).
        """
        from web_chat.voice import register_voice_routes
        from web_chat.voice_turns import register_turn_routes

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
            "files": [
                {"key": item.key, "name": item.name, "kind": item.kind, "path": str(item.path)}
                for item in self.deployment.config_files()
            ],
            "config": raw,
            "model_catalog": {**registry.models, **resolved.get("models", {})},
            "registry_models": registry.models,
            "provider_catalog": {**registry.providers, **resolved.get("providers", {})},
            "revision": hashlib.sha256(file.path.read_bytes()).hexdigest(),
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
                "model_keys": sorted((cfg.models or {}).keys()),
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

        def page(path: Path) -> HTMLResponse:
            if not path.exists():
                return HTMLResponse(f"<h1>web_chat/{path.name} not found</h1>", status_code=503)
            return HTMLResponse(path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})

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
            return page(FILES_HTML)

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
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
            return page(TASKS_HTML)

        @app.get("/map", response_class=HTMLResponse)
        async def grid_page(request: Request) -> Any:
            # A shell: what it shows comes through the API, which checks who asks.
            if auth is not None and auth.user_of(request) is None:
                return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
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
            return JSONResponse(await self.usage_snapshot.snapshot_live(user), headers={"Cache-Control": "no-store"})

        @api.post("/api/usage/refresh")
        async def refresh_usage(body: dict, user: User = Depends(current_user)) -> JSONResponse:
            from web_chat.usage_snapshot import SnapshotError

            try:
                state = await self.usage_snapshot.refresh(
                    user, str(body.get("source") or ""), confirm=bool(body.get("confirm"))
                )
            except SnapshotError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return JSONResponse(state, headers={"Cache-Control": "no-store"})

        @api.get("/api/server/status")
        async def server_status() -> dict:
            # Every signed-in browser can reconnect without seeing other users' work.
            return {"instance_id": self.restart.instance_id, "phase": self.restart.phase}

        @api.get("/api/admin/server", dependencies=[Depends(admin)])
        async def admin_server_status() -> dict:
            return {**self.restart.status(), "build": self.build_info}

        @api.post("/api/admin/server/restart", dependencies=[Depends(admin)])
        async def restart_server() -> JSONResponse:
            try:
                return JSONResponse({**self.restart.request(), "build": self.build_info}, status_code=202)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except OSError as exc:
                logger.exception("Restart checkpoint is not writable")
                raise HTTPException(status_code=503, detail="Cannot save the restart checkpoint; server was not stopped.") from exc

        @api.get("/api/chat/bootstrap")
        async def bootstrap(
            space: UserSpace = Depends(current_space), user: User = Depends(current_user)
        ) -> JSONResponse:
            registry = space.registry
            personal = space.personal_agents
            return JSONResponse(
                {
                    "user": {"id": user.id, "username": user.username, "role": user.role},
                    "accounts": self.auth is not None,
                    "personal_agents": personal is not None and personal.enabled,
                    # The systems page: admins run it, users build systems of their own there.
                    "systems_page": user.is_admin
                    or (space.user_systems is not None and space.user_systems.enabled)
                    or getattr(space, "built_systems", None) is not None,
                    "voice": self.voice is not None and self.deployment.voice_enabled(),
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
        async def list_conversations(space: UserSpace = Depends(current_space)) -> JSONResponse:
            manager = space.context_manager()
            views = {view["id"]: view for view in manager.conversation_views()}
            of_approvals = getattr(space, "awaiting_approval", None)
            awaiting = of_approvals() if of_approvals is not None else {}
            items: list[dict[str, Any]] = []
            for view in views.values():
                metadata = view["metadata"]
                if metadata.get("branch_root") in views:
                    continue  # a branch shows under its conversation's row
                if not view["messages"] and not metadata.get("created_by_web"):
                    continue
                # One row per conversation; it opens the branch last worked on.
                family = [views[key] for key in manager.family(view["id"]) if key in views]
                shown = views.get(manager.open_branch(view["id"]), view)
                # The pinned selection is what the user chose; the routed pair
                # is who actually answered last - the rail shows the latter.
                items.append(
                    {
                        "id": view["id"],
                        "open_id": shown["id"],
                        "branches": len(family),
                        "title": conversation_title(view),
                        "updated_at": max((member["updated_at"] or "") for member in family),
                        "system_key": metadata.get("system_key"),
                        "agent_key": metadata.get("agent_key"),
                        "routed_system": metadata.get("routed_system"),
                        "routed_agent": metadata.get("routed_agent"),
                        "workspace": metadata.get("workspace"),
                        "project": metadata.get("project_id"),
                        "message_count": sum(
                            1 for msg in shown["messages"] if not is_tool_result(msg)
                        ),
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
            if project_id is not None:
                # A project with shared notes seeds the new chat with them.
                from web_chat.projects_api import seed_project_context

                seed_project_context(space, context_id, project_id)
            return JSONResponse({"id": context_id, **selection, "workspace": workspace, "project_id": project_id})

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
            if space.context_manager().conversation_view(context_id) is None:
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
            if manager.conversation_view(context_id) is None:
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
            return JSONResponse({"id": branch_id, "edit_of": slot, "root": manager.branch_root(branch_id)})

        async def holding_factory(space: UserSpace, context_id: str, action: str, work: Callable[[Any], Any]) -> Any:
            """Run *work* on the factory whose agents worked in the conversation,
            holding the conversation the while, so no turn starts mid-change."""
            manager = space.context_manager()
            if manager.conversation_view(context_id) is None:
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
            if manager.conversation_view(context_id) is None:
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
            if manager.conversation_view(context_id) is None:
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
            if manager.conversation_view(context_id) is None:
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
            if manager.conversation_view(context_id) is None:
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
            active = space.turns.running(context_id)
            if active is None:
                # A turn the record says is running died with an earlier
                # process: show it as interrupted, with Continue.
                manager.recover_abandoned_turn(context_id)
            view = manager.conversation_view(context_id)
            if view is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            shown = [msg for msg in view["messages"] if not is_tool_result(msg)]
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
            """One trace step with everything it holds: what a lazy step left out."""
            view = space.context_manager().conversation_view(context_id)
            if view is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            for msg in view["messages"]:
                metadata = msg.metadata or {}
                if metadata.get("message_id") != message_id:
                    continue
                for step in serialize_message(msg)["trace"] or []:
                    if isinstance(step, dict) and step.get("id") == step_id:
                        return JSONResponse(step)
            # A turn still running has not stored its trace yet: its recorder is
            # the source, so a live lazy step opens exactly like a stored one.
            turns = getattr(space, "turns", None)
            active = turns.get(context_id) if turns is not None else None
            if active is not None:
                step = active[0].step_record(step_id)
                if step is not None:
                    return JSONResponse(step)
            raise HTTPException(status_code=404, detail="Step not found")

        # The system configs are shared by every user: only admins see or edit them.
        @api.get("/api/settings", dependencies=[Depends(admin)])
        async def get_settings(target: Optional[str] = None, space: UserSpace = Depends(current_space)) -> JSONResponse:
            try:
                return JSONResponse(self._settings_payload(space, target))
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

        # Saving takes no lease on the user's space: the edit retires spaces,
        # and one held by the request itself could not be rebuilt.
        @api.put("/api/settings/structured")
        async def save_structured_settings(
            body: SettingsStructuredUpdateRequest, user: User = Depends(admin)
        ) -> JSONResponse:
            try:
                current = self.deployment.config_file(body.target).path.read_bytes()
                expected = getattr(body, "revision", None)
                if expected and hashlib.sha256(current).hexdigest() != expected:
                    raise RuntimeError("Configuration changed since it was loaded; reload before saving.")
                self.deployment.save_structured_config(body.config, body.target)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse(await self._configs_changed(user, body.target))

        @api.put("/api/settings/yaml")
        async def save_yaml_settings(
            body: SettingsYamlUpdateRequest, user: User = Depends(admin)
        ) -> JSONResponse:
            try:
                current = self.deployment.config_file(body.target).path.read_bytes()
                if body.revision and hashlib.sha256(current).hexdigest() != body.revision:
                    raise RuntimeError("Configuration changed since it was loaded; reload before saving.")
                self.deployment.save_yaml_config(body.yaml_content, body.target)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return JSONResponse(await self._configs_changed(user, body.target))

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
