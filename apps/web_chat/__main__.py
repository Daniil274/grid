"""CLI entry point for Grid Web Chat.

    grid-web-chat --accounts [options]         users sign in; each works in a space of their own
    grid-web-chat --unsafe-single-user [opts]  one local user, no sign-in: explicit, unsafe
    grid-web-chat accounts <command>           manage accounts (web_chat.accounts.cli)

One of the first two is required: the server never starts unauthenticated by
default. ``--unsafe-single-user`` is the explicit opt-in for a server of one
local user with no sign-in - every connection then acts as that user and is an
admin. Reachable by anything but this machine, it hands the workspace, the
credentials and the agents to whoever asks; use ``--accounts`` there.

With ``--accounts`` everything the server keeps lives in ``--data-dir``: the
accounts database and, per user, ``users/<id>/`` with the user's conversations,
agent sessions and workspace. Every user's agents then run in a container of
their own, whatever the config's ``isolation.enabled`` says (a one-user server
follows that flag); the server refuses to start without a usable Docker,
unless ``--trusted-users`` says every user may run commands on this machine.

Both modes answer only the Host names they were told about: loopback names and
the ``--host`` address always, plus ``--trusted-host`` and the hosts of
``--allowed-origin``. A request sent to any other name - a DNS record of
another site pointing here, a proxy forwarding the client's Host - is refused
before it reaches a page, a file or a route.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import secrets
import sys
from pathlib import Path

if sys.platform == "win32":
    try:
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    except Exception:
        pass

#: The ids the accounts service gives users: 32 hex digits, safe as a directory name.
USER_ID = re.compile(r"[0-9a-f]{32}")
#: A space nobody used for this long is unloaded; it loads again on the next request.
IDLE_SPACE_SECONDS = 30 * 60
#: Set in a server the first process started on Windows (reexecute).
SUPERVISED = "GRID_WEB_CHAT_SUPERVISED"
#: How such a server asks to be started again (EX_TEMPFAIL).
RESTART_EXIT = 75

#: Addresses that name every interface, not one host: the server is then
#: reachable under a name only --allowed-origin/--trusted-host can tell it.
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]", ""})


def serve_mode(args: argparse.Namespace) -> str:
    """Which server the arguments ask for - ``accounts`` or ``single-user``.

    Without ``--accounts`` or ``--unsafe-single-user`` the server refuses to
    start: serving one user without sign-in is a choice an operator makes, not
    a default they inherit by typing the command.
    """
    if args.accounts:
        return "accounts"
    if args.unsafe_single_user:
        return "single-user"
    raise SystemExit(
        "Choose who may use this server:\n"
        "  grid-web-chat --accounts --data-dir DIR   users sign in; each has a space of their own\n"
        "  grid-web-chat --unsafe-single-user        one local user, no sign-in (explicit, unsafe)\n"
        "Run `grid-web-chat --help` for the rest."
    )


def trusted_hosts_for(args: argparse.Namespace) -> tuple[str, ...]:
    """The Host values this server answers to, from the operator's configuration.

    Loopback names are always accepted (web_chat.security.TrustedHosts); a
    concrete ``--host`` is this deployment's own address; ``--trusted-host``
    names another one, such as the Host a proxy forwards; the public names of
    ``--allowed-origin`` are added by the server itself (web_chat.server).
    """
    hosts = list(args.trusted_host)
    if args.host not in WILDCARD_HOSTS:
        name = f"[{args.host}]" if ":" in args.host and not args.host.startswith("[") else args.host
        hosts.append(f"{name}:{args.port}")
    return tuple(dict.fromkeys(hosts))


def parse_args(argv: list[str]) -> argparse.Namespace:
    from web_chat.accounts.cli import add_data_dir

    parser = argparse.ArgumentParser(
        description="Grid Web Chat",
        epilog="Account management: grid-web-chat accounts --help",
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Run a single system from this config (default: route across --routing)",
    )
    parser.add_argument(
        "--routing",
        default="routing.yaml",
        help="System catalog used when --config is not given",
    )
    parser.add_argument(
        "--path",
        "-p",
        default=None,
        help="Working directory of the single user (default: the directory the server is started in; "
        "overrides the config when allow_path_override is true)",
    )
    parser.add_argument(
        "--user-id",
        "-u",
        default="default_user",
        help="The single user's identifier, naming its container isolation workspace",
    )
    parser.add_argument(
        "--browser-machines",
        type=int,
        default=int(os.environ.get("GRID_BROWSER_MACHINES", "0") or 0),
        help="How many browser machines (a Chromium each, in a container) agents may use at once; "
        "0 starts none. Needs the grid-browser-machine:local image (docker/browser-machine).",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--unsafe-single-user",
        action="store_true",
        help="Serve one local user without sign-in: every connection is that user, an admin. "
        "Explicit and unsafe - anyone who can reach the port acts as them. Use --accounts instead.",
    )
    parser.add_argument(
        "--trusted-host",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help="Another Host header this server answers to, e.g. the name a proxy forwards; "
        "loopback names are always accepted (default: the --host address)",
    )

    multi = parser.add_argument_group("accounts")
    multi.add_argument("--accounts", action="store_true", help="Serve many users who sign in")
    add_data_dir(multi)
    multi.add_argument(
        "--secure-cookies",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Mark the session cookie Secure (default: when the request came over HTTPS)",
    )
    multi.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        metavar="URL",
        help="Another origin whose pages may use the API, e.g. a proxy's https://chat.example.com",
    )
    multi.add_argument(
        "--forwarded-allow-ips",
        default=None,
        metavar="IPS",
        help="Proxies whose X-Forwarded-For/-Proto are trusted, comma-separated "
        "(default: 127.0.0.1). Sign-in limits count the real client address only through them",
    )
    multi.add_argument(
        "--trusted-users",
        action="store_true",
        help="Run users' agents without containers, on this machine (every user is trusted)",
    )
    multi.add_argument(
        "--no-chat-spaces",
        dest="chat_spaces",
        action="store_false",
        help="Let every new chat work in the user's one workspace, as chats made before chat "
        "spaces do, instead of a space and a container of its own beside its project's and the user's",
    )
    return parser.parse_args(argv)


def main() -> None:
    # Windows consoles commonly use cp1251 while Grid logs contain Unicode.
    # Logging must never hide the actual startup error behind an encoding error.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")

    if sys.argv[1:2] == ["accounts"]:
        from web_chat.accounts.cli import main as accounts_main

        raise SystemExit(accounts_main(sys.argv[2:]))

    args = parse_args(sys.argv[1:])
    mode = serve_mode(args)

    try:
        import uvicorn
    except ImportError as exc:
        raise SystemExit("uvicorn is required. Run: pip install 'uvicorn[standard]'") from exc

    from dotenv import load_dotenv

    from core import user_config
    from core.paths import project_root
    from web_chat.deployment import Deployment
    from web_chat.server import create_app

    # Match CLI credentials without requiring a separate shell export. The
    # checkout's .env is what the machine was set up with; ~/.grid/.env is the
    # operator's own and wins, so a clone, a stash or a clean cannot take the
    # keys away from the running server. A .env this process may not read
    # (another owner, mode 600) is skipped: the server runs on the environment
    # it was given, as the CLI does.
    try:
        load_dotenv(project_root(__file__) / ".env")
        load_dotenv(user_config.user_env_file(), override=True)
    except PermissionError as exc:
        logging.getLogger("grid.web_chat").warning(".env is not readable, skipped: %s", exc)

    # The live configuration belongs to this machine, not to the checkout: on the
    # first start the shipped catalogs, policies and system configs are copied
    # into ~/.grid/config (core.user_config). From then on a stash, a checkout of
    # an older commit or a revert rewrites only the defaults - never the models
    # and providers the running server uses. A read-only home leaves the files on
    # the shipped default instead of refusing to start.
    try:
        taken = user_config.ensure_layer()
        if taken:
            print(f"Config layer: {user_config.user_config_dir()} ({len(taken)} file(s) taken over)")
    except OSError as exc:
        logging.getLogger("grid.web_chat").warning("Config layer is not writable: %s", exc)

    deployment = Deployment(
        config_path=args.config,
        routing_path=args.routing,
        # The one user works where they started the server, not in a directory
        # beside the config (examples/coder/workspace/...).
        working_directory=None if args.accounts else (args.path or os.getcwd()),
    )
    print(f"Catalog: {deployment.routing_path if deployment.catalog else 'none'}")
    print(f"Config: {deployment.config_path}")

    record_policy_decisions(Path(deployment.config.get_logs_directory()))
    if mode == "single-user":
        print(
            "WARNING: --unsafe-single-user: no sign-in. Every connection is the local user, an admin, "
            "with their workspace, credentials and agents. A proxy, tunnel or port forward that "
            "reaches this port gives that to others; use --accounts for anything but this machine."
        )
    elif args.host in WILDCARD_HOSTS and not (args.allowed_origin or args.trusted_host):
        print(
            "No public address configured: only loopback Host names are answered, so clients using "
            "another name get 400. Pass --allowed-origin https://chat.example.com (and --trusted-host "
            "if the proxy forwards a different Host)."
        )
    options = multi_user_options(deployment, args) if mode == "accounts" else single_user_options(deployment, args)
    # What the Host check answers besides loopback: a client that opened another
    # name (a proxy's public one) must have it configured here or in --allowed-origin.
    print(f"Hosts: loopback and {', '.join(options['trusted_hosts']) or 'nothing else'}")
    print(f"Open http://{args.host}:{args.port}/")
    proxy = {"forwarded_allow_ips": args.forwarded_allow_ips} if args.forwarded_allow_ips else {}
    restart_requested = False

    def restart() -> None:
        nonlocal restart_requested
        restart_requested = True
        runtime.should_exit = True

    app = create_app(deployment, **options, restart_callback=restart)
    runtime = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, **proxy))
    runtime.run()
    if not runtime.started:
        raise SystemExit(3)  # Preserve uvicorn.run's startup-failure exit status.
    if restart_requested:
        # Lifespan shutdown closed SQLite/MCP/container resources first.
        reexecute()


def reexecute() -> None:
    """Start the server again on the new code: same interpreter, arguments and PID.

    POSIX replaces this process. Windows has no such call - ``os.execv`` starts
    a new process and ends this one, so the console, service or parent that
    started the server loses it. There the first process stays and starts the
    server anew for each restart; a server it started asks it to by exiting
    with RESTART_EXIT.
    """
    command = [sys.executable, "-m", "web_chat", *sys.argv[1:]]
    if os.environ.get(SUPERVISED):
        raise SystemExit(RESTART_EXIT)
    if os.name == "posix":
        os.execv(sys.executable, command)
    import subprocess

    environment = {**os.environ, SUPERVISED: "1"}
    while (code := subprocess.call(command, env=environment)) == RESTART_EXIT:
        pass
    raise SystemExit(code)


def record_policy_decisions(logs_dir: Path) -> None:
    """Keep the action policy's decisions in ``action_policy.log``.

    The server logs to its console only; a call the policy blocked could then
    be explained only while that console was open. The events hold the tool,
    the verdict of each question and the rule - never arguments or output.
    """
    import logging
    from logging.handlers import RotatingFileHandler

    logs_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        logs_dir / "action_policy.log", maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    policy_logger = logging.getLogger("grid.action_policy")
    policy_logger.setLevel(logging.INFO)
    policy_logger.addHandler(handler)


def single_user_options(deployment, args: argparse.Namespace) -> dict:
    from web_chat.identity import single_user
    from web_chat.space import UserSpace
    from web_chat.spaces import SpacePool

    from web_chat.system_activity import SystemActivity
    from web_chat.billing.usage import UsageStore

    action_review_token = secrets.token_urlsafe(32)
    print(f"Working directory: {deployment.config.get_working_directory()}")
    print(f"Action review token: {action_review_token}")
    records = Path(deployment.config.get_logs_directory())
    activity = SystemActivity(records / "system_activity.json")
    usage = UsageStore(records / "usage.db")
    from web_chat.chatgpt import ChatGPTLogin, persistent_host_id
    from web_chat.vault import local_vault

    # The one user's own credentials - above all a ChatGPT sign-in - live beside their records.
    chatgpt = ChatGPTLogin(persistent_host_id(records / "chatgpt_host_id"))
    vault = local_vault(records, oauth={"chatgpt": chatgpt})
    return {
        "vault": vault,
        "chatgpt": chatgpt,
        # The one user owns the server: they test the drafts.
        "spaces": (
            pool := SpacePool(
                lambda user_id: UserSpace(
                    deployment, user_id=user_id, activity=activity, usage=usage, admin=True,
                    entitlement=lambda: deployment.plans.resolve(admin=True), own_credentials=vault,
                    # This is the explicit local, single-user server: the
                    # machine's Claude Code CLI login is that one user's own.
                    local_cli_login=True,
                    # What the system builder makes shows in every space once it is free.
                    on_systems_changed=lambda: pool.invalidate(),
                    # The lazy agents, once the server has made them.
                    lazy=lambda: pool.lazy,
                )
            )
        ),
        "activity": activity,
        "usage": usage,
        # The names this server answers to; loopback names are always accepted.
        "trusted_hosts": trusted_hosts_for(args),
        "submissions_dir": records / "system_submissions",
        "restart_path": records / "server_restart.json",
        "shares_dir": records / "shares",
        "lazy_path": records / "lazy.db",
        "telegram_path": records / "telegram.db",
        "identify": single_user(args.user_id),
        # The Usage page may show and read the machine's Claude Code login here,
        # because this is the explicit local, single-user server (see below).
        "local_cli_login": True,
        "action_review_token": action_review_token,
        "warm_user": args.user_id,
        # Beside the single user's own records (web_chat.space.single_user_records).
        "reviews": open_reviews(deployment, Path(deployment.config.get_logs_directory()) / "reviews"),
        # The devices this one user pairs, and the browser machines the server
        # runs for them: the same two answers a server with accounts gives, so
        # the Devices page works the same way here.
        "devices_dir": records / "devices",
        "browser_machines": args.browser_machines,
    }


def user_entitlement(plans, accounts, user_id: str):
    """Entitlement of *user_id*, read from the account at every use.

    The closure is handed to the user's space, so a role, tier, account type or
    service assignment changed in the accounts database applies on the next
    lookup without rebuilding the space. A missing account stays a plain
    non-admin with no service assignments.
    """

    def current():
        user = accounts.user(user_id)
        if user is None:
            return plans.resolve(admin=False)
        return plans.resolve(
            admin=bool(user.is_admin),
            tier=getattr(user, "tier", "") or "",
            role=getattr(user, "role", "") or "",
            account_type=getattr(user, "account_type", "") or "",
            services=getattr(user, "services", ()) or (),
        )

    return current


def multi_user_options(deployment, args: argparse.Namespace) -> dict:
    from web_chat.accounts.http import SessionAuth
    from web_chat.space import SpaceLayout, UserSpace
    from web_chat.spaces import SpacePool

    if args.path:
        raise SystemExit("--path sets the single user's workspace; with --accounts every user has their own.")
    if not args.trusted_users:
        # With accounts every user's agents run in a container, whatever the
        # config's isolation.enabled says; the config gives image and limits.
        from core.managers.container_manager import ContainerManager

        if not ContainerManager(deployment.config, enabled=True).enabled:
            raise SystemExit(
                "With accounts, every user's agents run in a container, but Docker is not usable here "
                "(the docker SDK is missing or the daemon does not answer). Start Docker, or pass "
                "--trusted-users if every user may run commands on this machine."
            )
    from web_chat.system_activity import SystemActivity
    from web_chat.billing.usage import UsageStore

    data_dir = args.data_dir.expanduser().resolve()
    from web_chat.accounts import DATABASE
    from web_chat.accounts.service import Accounts
    from web_chat.accounts.store import AccountStore
    from web_chat.chatgpt import ChatGPTLogin, persistent_host_id
    from web_chat.vault import Cipher, Vault

    # The vault comes before the accounts: an invite may carry a provider key,
    # and the accounts service seals it as the invite is made (web_chat.vault).
    store = AccountStore(data_dir / DATABASE)

    # Signing in with ChatGPT needs a loopback callback: only a user who opened this
    # server at 127.0.0.1 on its own machine can (web_chat.chatgpt_api).
    chatgpt = ChatGPTLogin(persistent_host_id(data_dir / "chatgpt_host_id"))
    vault = Vault(store, Cipher.from_environment(), oauth={"chatgpt": chatgpt})
    if not vault.enabled:
        print("GRID_SECRETS_KEY is not set: users cannot store their own keys. Make one: python -m web_chat.vault new-key")
    accounts = Accounts(store, vault=vault)
    usage = UsageStore(data_dir / "usage.db")
    # SpaceMeter records tester service calls (embeddings, policy decisions) into
    # the accounts database as well, keyed by the service each call used.
    usage.accounts = accounts
    usage.import_legacy(accounts.usage_history())
    users_dir = data_dir / "users"
    activity = SystemActivity(data_dir / "systems" / "activity.json")

    def entitlement_of(user_id: str):
        """What the user's plan allows, read from their account at every use."""
        return user_entitlement(deployment.plans, accounts, user_id)

    def build(user_id: str) -> UserSpace:
        if not USER_ID.fullmatch(user_id):
            raise ValueError(f"Not a user id: {user_id!r}")
        return UserSpace(
            deployment,
            user_id=user_id,
            layout=SpaceLayout.under(users_dir / user_id),
            require_isolation=not args.trusted_users,
            chat_spaces=args.chat_spaces,
            turn_counter=accounts,
            activity=activity,
            usage=usage,
            entitlement=entitlement_of(user_id),
            own_credentials=vault,
            # Drafts, admins-only systems and the system builder are for admins;
            # a role change applies when the space is next built.
            admin=bool((user := accounts.user(user_id)) and user.is_admin),
            on_systems_changed=lambda: pool.invalidate(),
            # The lazy agents, once the server has made them.
            lazy=lambda: pool.lazy,
        )

    print(f"Data: {data_dir}")
    if not accounts.has_users():
        print("No accounts yet. Create the first admin: grid-web-chat accounts create-admin --username NAME")
    if args.chat_spaces and not args.trusted_users:
        # No chat runs yet: a chat's container still here was left by an earlier run.
        try:
            from core.managers.container_manager import ContainerManager

            ContainerManager(deployment.config, enabled=True).prune_chat_containers(users_dir)
        except Exception as exc:  # pruning is upkeep: the server starts anyway
            print(f"Could not prune chat containers: {exc}")
    pool = SpacePool(build, idle_seconds=IDLE_SPACE_SECONDS)

    from web_chat.credentials_api import verify_key as check_provider_key

    return {
        "spaces": pool,
        "auth": SessionAuth(
            accounts,
            secure_cookies=args.secure_cookies,
            tiers=lambda: deployment.plans.tier_names(),
            # An invite may hand over a provider key: ask the provider before sealing it.
            verify_key=check_provider_key,
        ),
        "allowed_origins": tuple(args.allowed_origin),
        "trusted_hosts": trusted_hosts_for(args),
        "vault": vault,
        "chatgpt": chatgpt,
        "warm_user": None,
        "reviews": open_reviews(deployment, data_dir / "reviews"),
        "activity": activity,
        "usage": usage,
        "submissions_dir": data_dir / "systems" / "submissions",
        "restart_path": data_dir / "server_restart.json",
        "shares_dir": data_dir / "shares",
        "devices_dir": data_dir / "devices",
        "browser_machines": args.browser_machines,
        "lazy_path": data_dir / "lazy.db",
        "telegram_path": data_dir / "telegram.db",
        "perf_path": data_dir / "perf_history.sqlite",
        # The Usage page shows the machine's Claude Code login to admins only
        # (web_chat.usage_snapshot): here, as for models, it is an admin's alone.
        "local_cli_login": True,
    }


def open_reviews(deployment, root: Path):
    """The review desk of this server, keeping its reviews under *root* (web_chat.review)."""
    from web_chat.review.agents import ReviewAgents
    from web_chat.review.desk import ReviewDesk
    from web_chat.review.evolution import EvolutionOutbox
    from web_chat.review.store import ReviewStore

    policy = deployment.review_policy
    store = ReviewStore(root)
    return ReviewDesk(
        store,
        lambda: deployment.review_policy,
        # Nothing about the triage system is hardcoded: the policy names its
        # config and agent, and the agents run on the operator's own key and,
        # where the review config's models do not resolve, the main system's model.
        agents=ReviewAgents(
            store,
            root,
            agent=policy.agent,
            max_running=policy.max_running,
            policy=lambda: deployment.review_policy,
            credentials_factory=deployment.operator_credentials,
            default_config_getter=lambda: deployment.config,
        ),
        evolution=EvolutionOutbox.from_env(),
    )


if __name__ == "__main__":
    main()
