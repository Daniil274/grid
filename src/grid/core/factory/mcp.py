"""The MCP servers agents use, started once and shared.

McpServers starts each configured MCP server on first use and keeps it. A
server is keyed by its tool, and by the working directory and container it
was started for: one started for another workspace or container is never
handed out. With a container the server runs inside it (``docker exec``),
confined like the agent's own commands.

Each server lives in a task of its own, which connects it, keeps it open and
closes it. The MCP client's streams belong to the task that opened them
(anyio cancel scopes): a server connected in the task of a web request died
with that request, and the next turn got it from the cache closed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.interruption import cancelled_from_outside
from core.managers.mcp_manager import ResilientMCPServerStdio
from core.paths import project_root
from utils.exceptions import ConfigError
from utils.path_utils import server_roots

logger = logging.getLogger("grid.agent_factory")


#: What a config calls the interpreter: ``python``, ``python3``, ``python3.12``.
_INTERPRETER = re.compile(r"python(3(\.\d+)?)?(\.exe)?", re.IGNORECASE)


def host_interpreter(command: str) -> Optional[str]:
    """The interpreter to run *command* with, when the config only says "python".

    A config names the interpreter by its bare name, and on PATH that is usually
    another installation - the system one - which has no ``core`` module and
    dies with ``ModuleNotFoundError: No module named 'core'`` before the server
    answers anything. Grid's own interpreter is the one that certainly has
    Grid's code. An absolute path is a decision of the operator's: kept as is.
    """
    if os.path.dirname(command):
        return None
    return sys.executable if _INTERPRETER.fullmatch(command) else None


def _source_root() -> str:
    """The checkout this Grid runs from, for a child that has to import ``core``."""
    return str(project_root(__file__))


def _run_target(factory: Any) -> Tuple[str, str]:
    """(target, working folder) of the conversation these servers serve.

    ``cloud`` when the chat works here; ``device:<id>`` when it works on a
    device (core.devices.execution), whose files are not the server's.
    """
    reader = getattr(factory, "execution_target_of", None)
    if callable(reader):
        try:
            target, workdir = reader()
        except Exception:  # noqa: BLE001 - a factory without a context manager
            return "cloud", ""
    else:
        target, workdir = getattr(factory, "execution_target", "cloud"), getattr(factory, "execution_workdir", "")
    return (
        target if isinstance(target, str) and target else "cloud",
        workdir if isinstance(workdir, str) else "",
    )


def _tool_of(cache_key: str) -> str:
    """The tool a cache key belongs to (``tool::cwd[::container][::target]``)."""
    return cache_key.split("::", 1)[0]


class MCPStartError(RuntimeError):
    """An MCP server did not start.

    The reason reaches the agent as an unavailable tool, never the caller's task
    as a cancellation: a bare ``CancelledError`` there ends a whole turn, and
    the turn's record can only call that the user's Stop.
    """


class McpServers:
    """The MCP servers of one factory: its config, workspace and container."""

    def __init__(self, config: Any, context_manager: Any, container_id: Optional[str], container_workdir: str) -> None:
        self.config = config
        self.context_manager = context_manager
        self.container_id = container_id
        self._container_workdir = container_workdir
        # The factory whose spaces these servers reach, bound by the run
        # (web_chat.space) after the factory is built. Its roots reach the
        # servers as GRID_RUN_ROOTS below (utils.path_utils.server_roots).
        self.roots_factory: Any = None
        self._servers: Dict[str, Any] = {}
        # The filesystem each server was started for: "cloud" or "device:<id>".
        self._targets: Dict[str, str] = {}
        # The task that owns each server, and the event that tells it to close.
        self._owners: Dict[str, Tuple["asyncio.Task[None]", asyncio.Event]] = {}
        # One start per server: the agents of one parallel batch ask for the same
        # server at the same moment, and a second connect under the first one
        # ends with a cancellation that belongs to neither of them.
        self._locks: Dict[str, asyncio.Lock] = {}

    def __len__(self) -> int:
        return len(self._servers)

    def _served_in_process(self, tool_name: str, tool_config: Any = None) -> bool:
        """Whether *tool_name* is answered by tools of this process, not a server.

        An old config declares the built-in code index as an MCP server
        (``codegraph``, ``server_command: [... core.codeindex.mcp ...]``). Its
        tools are function tools of this process (tools.codegraph_tools), and
        starting the command would only fail: inside the agent's container there
        is no ``core`` module to run, and on the host it would ask the same
        questions in a second process.
        """
        from core.codeindex import native

        if tool_config is None:
            try:
                tool_config = self.config.get_tool(tool_name)
            except ConfigError:
                return False
        return native.serves_codeindex(tool_config)

    async def for_tools(self, mcp_tool_names: List[str]) -> List[Any]:
        """Create and connect MCP servers using the Agents SDK.

        A name served in this process (``_served_in_process``) is not a server
        and is passed over: its tools arrive as function tools of the agent.
        """
        logger.info(f"Creating MCP servers for tools: {mcp_tool_names}")
        servers: list[Any] = []
        unavailable: list[str] = []
        for name in mcp_tool_names:
            if self._served_in_process(name):
                logger.info("'%s' is served in this process; no server is started for it", name)
                continue
            try:
                logger.debug(f"Attempting to create MCP server: {name}")
                server = await self.get(name)
                if server is not None:
                    servers.append(server)
                    logger.info(f"✅ MCP server created successfully: {name}")
                else:
                    unavailable.append(name)
                    logger.warning(f"❌ MCP server creation returned None: {name}")
            except Exception as e:
                unavailable.append(name)
                logger.error(
                    f"❌ MCP server creation failed: {name} - {e}", exc_info=True
                )

        if unavailable:
            logger.warning(f"Unavailable MCP servers: {unavailable}")
            try:
                self.context_manager.set_metadata("mcp_unavailable", unavailable)
            except Exception as exc:
                logger.warning(
                    "Failed to store MCP availability metadata: %s", exc, exc_info=exc
                )

        logger.info(
            f"Created {len(servers)} MCP servers out of {len(mcp_tool_names)} requested"
        )
        return servers

    async def get(self, tool_name: str) -> Optional[Any]:
        """Get or create an SDK-based MCP server (MCPServerStdio)."""
        tool_config = self.config.get_tool(tool_name)
        if tool_config.type != "mcp":
            logger.warning(
                f"Tool '{tool_name}' is not of type 'mcp' (type={tool_config.type})"
            )
            return None
        if self._served_in_process(tool_name, tool_config):
            logger.info(
                "Tool '%s' is the built-in code index, served in this process: "
                "no MCP server is started for it", tool_name)
            return None

        cwd = self.config.get_working_directory()

        # IMPORTANT:
        # MCP tools like terminal/filesystem are started with cwd and/or a cwd argument.
        # If we cache only by tool_name, then per-user TG runs can reuse a server created
        # for a different cwd, breaking the "cwd is always user workspace" invariant.
        # Also include container_id in cache key
        cache_key = (
            f"{tool_name}::{cwd}"
            if getattr(tool_config, "add_working_directory", False)
            else tool_name
        )
        if self.container_id:
            cache_key += f"::{self.container_id}"
        # A server serves one filesystem: one started for the server's spaces must
        # never answer a chat that works on a device, nor the other way round.
        target, _workdir = _run_target(self.roots_factory)
        if target != "cloud":
            cache_key += f"::{target}"

        # One caller starts it; the others wait and take the same server.
        lock = self._locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            server = await self._started(cache_key, tool_name, tool_config, cwd)
            if server is not None:
                self._targets[cache_key] = target
                # The servers of the target this chat left behind reach a
                # filesystem nobody will ask about again.
                await self._retire(tool_name, target)
            return server

    async def _retire(self, tool_name: str, target: str) -> None:
        """Close the servers of *tool_name* started for another target."""
        for key in list(self._servers):
            if _tool_of(key) != tool_name or self._targets.get(key, "cloud") == target:
                continue
            logger.info("MCP server %s served another target; closing it", key)
            await self._close_key(key)

    async def _close_key(self, cache_key: str) -> None:
        """Close the server of one cache key, whichever task is running it."""
        server = self._servers.pop(cache_key, None)
        self._targets.pop(cache_key, None)
        owner = self._owners.pop(cache_key, None)
        if owner is not None:
            owner[1].set()
            try:
                await owner[0]
            except asyncio.CancelledError:
                logger.debug("MCP cleanup cancelled", exc_info=True)
            except Exception as exc:  # noqa: BLE001 - closing is best effort
                logger.warning("Failed to clean up MCP server %s: %s", cache_key, exc)
        elif server is not None:
            try:
                await server.cleanup()
            except Exception as exc:  # noqa: BLE001 - closing is best effort
                logger.warning("Failed to clean up MCP server %s: %s", cache_key, exc)

    async def _started(
        self, cache_key: str, tool_name: str, tool_config: Any, cwd: str
    ) -> Optional[Any]:
        """The cached server of *cache_key*, or one started now (the caller holds its lock)."""
        owner = self._owners.get(cache_key)
        if owner is not None and owner[0].done():
            logger.warning("MCP server %s has stopped; starting it again", cache_key)
            self._servers.pop(cache_key, None)
            self._owners.pop(cache_key, None)
        if cache_key in self._servers:
            logger.debug("Reusing cached MCP server: %s", cache_key)
            return self._servers[cache_key]

        package = getattr(tool_config, "tool_package", None)
        if package:
            # A tool package (core.tool_packages): deployed where the tools run
            # - into the container, or a host cache without one - and served there.
            server_command, package_env = await self._package_command(tool_name, package)
            if not server_command:
                return None
        else:
            server_command, package_env = tool_config.server_command or [], {}
        if not server_command:
            logger.error(f"MCP tool '{tool_name}' has no server_command configured")
            return None

        command = server_command[0]
        args = list(server_command[1:])
        # Make npx non-interactive
        if command.lower() in ("npx", "npx.cmd") and "-y" not in args:
            args.insert(0, "-y")

        env = {**package_env, **dict(tool_config.env_vars or {})}

        # A config that says `python` means "the interpreter Grid runs in"; a
        # package names its own interpreter and keeps it. On the host the bare
        # name on PATH is often the system installation, which cannot import
        # `core`: the code graph server, and every other `python -m ...` one,
        # died with `No module named 'core'` before answering a thing.
        interpreter = host_interpreter(command) if not self.container_id and not package else None
        if interpreter is not None:
            logger.debug("MCP tool '%s' runs on Grid's own interpreter %s", tool_name, interpreter)
            command = interpreter
            inherited = env.get("PYTHONPATH") or os.environ.get("PYTHONPATH") or ""
            env["PYTHONPATH"] = os.pathsep.join(
                [part for part in (_source_root(), inherited) if part]
            )

        # Tell the server which filesystem it serves, in its own coordinates
        # (container paths in a container, host paths without one): every space
        # its run reaches - the workspace and the spaces beside it. A server that
        # does not read the variable is unaffected by it.
        #
        # A chat that works on a device reaches none of those spaces: the files
        # are the device's, and a server started here never sees them. The code
        # graph does answer for a device, but it is no server of this kind - the
        # nine tools are asked in this process, over the device's folder as
        # ``init_codegraph`` mirrored it (tools.codegraph_tools), and a config
        # that still declares ``codegraph`` as MCP starts nothing at all.
        target, _workdir = _run_target(self.roots_factory)
        if target != "cloud":
            env.pop("GRID_RUN_ROOTS", None)
        else:
            env.setdefault("GRID_RUN_ROOTS", os.pathsep.join(server_roots(self.roots_factory)))

        # Add working directory to args if configured (CRITICAL FIX for filesystem MCP)
        if getattr(tool_config, "add_working_directory", False):
            # Agent sees root as "/". In container pass "/" as the allowed root so MCP
            # filesystem accepts any absolute agent path (e.g. /docs, /sub/file).
            # The docker exec still runs with -w /workspace so relative ops work correctly.
            target_cwd = "/" if self.container_id else cwd
            args.append(target_cwd)
            logger.debug(f"Added working directory to MCP server args: {target_cwd}")

            # CRITICAL SAFETY (TG invariant):
            # Prevent `git` from walking up from the per-user workspace into the main repo.
            # project root when executed from host workspace.
            target_ceiling = self._container_workdir if self.container_id else cwd
            env.setdefault("GIT_CEILING_DIRECTORIES", target_ceiling)
            env.setdefault("GIT_DISCOVERY_ACROSS_FILESYSTEM", "0")
            # For beads, ensure it doesn't try to use a host daemon
            env.setdefault("BEADS_DAEMON", "0")

        # Wrap command for Docker execution if container_id is provided
        if self.container_id:
            # Construct docker exec command
            # docker exec -i -w <container workdir> [ENV] <container_id> <command> <args>

            # Forward proxy env vars from host so npm/npx can download packages inside container
            for _proxy_var in (
                "HTTP_PROXY",
                "HTTPS_PROXY",
                "NO_PROXY",
                "ALL_PROXY",
                "http_proxy",
                "https_proxy",
                "no_proxy",
                "all_proxy",
            ):
                _proxy_val = os.environ.get(_proxy_var)
                if _proxy_val:
                    env.setdefault(_proxy_var, _proxy_val)

            # Save original command/args for logging/debug
            orig_cmd = command
            orig_args = args

            # Build docker exec args
            args = ["exec", "-i", "-w", self._container_workdir]

            # Pass environment variables
            for k, v in env.items():
                args.extend(["-e", f"{k}={v}"])

            args.extend([self.container_id, orig_cmd])
            args.extend(orig_args)

            command = "docker"

            logger.info(
                f"Wrapping MCP server in container {self.container_id}",
                extra={
                    "tool_name": tool_name,
                    "mcp_command": command,
                    "mcp_args": args,
                },
            )

        logger.info(
            f"Creating MCP server: {tool_name} | command={command} | args={args} | cwd={cwd}"
        )

        max_output_tokens = getattr(
            self.config.config.settings, "max_tool_output_tokens", None
        )
        server = ResilientMCPServerStdio(
            params={
                "command": command,
                "args": args,
                "env": env,
                "cwd": cwd,
            },
            cache_tools_list=True,
            name=tool_name,
            client_session_timeout_seconds=300,  # 5 minutes timeout (increased from default 5s)
            max_output_tokens=max_output_tokens,
        )

        self._owners[cache_key] = await self._start(server)
        logger.info(f"MCP server connected successfully: {tool_name}")
        self._servers[cache_key] = server
        return server

    async def _package_command(self, tool_name: str, relative: str) -> Tuple[List[str], Dict[str, str]]:
        """The command and environment of a tool package's server; empty when it cannot run."""
        from pathlib import Path

        from core.tool_packages import PackageError, ensure_in_container, ensure_on_host, package_dir

        try:
            package = package_dir(Path(self.config.config_path).parent, relative)
            deployment = (
                await ensure_in_container(self.container_id, package)
                if self.container_id
                else await ensure_on_host(package)
            )
        except PackageError as exc:
            logger.error("Tool package of MCP tool '%s' cannot run: %s", tool_name, exc)
            return [], {}
        return deployment.command("serve"), deployment.env()

    async def _start(self, server: Any) -> Tuple["asyncio.Task[None]", asyncio.Event]:
        """Connect *server* in a task of its own; it stays open until the
        returned event is set, and the same task then closes it."""
        connected: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        stop = asyncio.Event()

        async def own() -> None:
            try:
                try:
                    await server.connect()
                    connected.set_result(None)
                    await stop.wait()
                finally:
                    try:
                        await server.cleanup()
                    except Exception as exc:
                        logger.warning(
                            "Failed to clean up MCP server %s: %s", getattr(server, "name", "unknown"), exc, exc_info=exc
                        )
            except asyncio.CancelledError:
                if not connected.done():
                    connected.cancel()
                raise
            except Exception as exc:
                if not connected.done():
                    connected.set_exception(exc)
                else:
                    raise

        task = asyncio.create_task(own(), name=f"mcp-server:{getattr(server, 'name', 'unknown')}")
        try:
            await asyncio.shield(connected)
        except asyncio.CancelledError:
            stop.set()
            if not cancelled_from_outside():
                # Nobody cancelled this caller: ``own()`` was cancelled while it
                # connected (its own ``raise`` cancels ``connected``). Shielding
                # the connection keeps the caller alive, but the cancellation
                # still arrived here one line later - and passed on as it is, it
                # ends the turn above and is recorded as the user's Stop, which
                # the user never pressed. The caller gets the real reason and
                # goes on without this server (see for_tools).
                raise MCPStartError(
                    f"MCP server '{getattr(server, 'name', 'unknown')}' was cancelled while starting"
                ) from None
            # The caller gave up: the server is never handed out, so close it.
            # Don't release the per-server lock while this owner is still alive.
            if not connected.done():
                task.cancel()
            cleanup = asyncio.gather(task, return_exceptions=True)
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    # Further cancellation must not cancel the owner's cleanup.
                    continue
            if connected.done() and not connected.cancelled():
                connected.exception()
            raise
        return task, stop

    async def close(self) -> None:
        """Disconnect every server; a failure is logged, the rest still close."""
        owners = self._owners
        self._owners = {}
        for _, stop in owners.values():
            stop.set()
        for key, server in self._servers.items():
            try:
                if key in owners:
                    await owners[key][0]  # its own task closes it
                else:
                    await server.cleanup()
            except asyncio.CancelledError:
                logger.debug("MCP cleanup cancelled", exc_info=True)
            except Exception as exc:
                logger.warning(
                    "Failed to clean up MCP server %s: %s", getattr(server, "name", "unknown"), exc, exc_info=exc
                )
        self._servers.clear()
        self._targets.clear()
