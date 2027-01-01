"""
Timeline server integration — launch dashboard inside the agent system.

Used from agent_chat.py (--timeline) to start timeline in the same event loop.
For normal use, run the dashboard separately: ``python -m timeline`` or ``grid-timeline``.
Pass AgentFactory (or use ``timeline --with-factory``) for rerun support.

Usage:
    handle = TimelineHandle()
    asyncio.create_task(run_timeline_server(handle=handle, port=8789))
    # ... later, after factory is created:
    handle.update_factory(factory)
"""

from __future__ import annotations

import logging
import errno
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.paths import project_root

logger = logging.getLogger("grid.timeline.integration")

_ROOT = project_root(__file__)


@dataclass
class TimelineHandle:
    """Mutable handle for updating the timeline server factory after startup.
    
    Create a handle, pass it to run_timeline_server(), and later call
    update_factory() once the AgentFactory is ready.
    """
    factory_holder: dict[str, Any] | None = None
    
    def update_factory(self, factory: Any) -> None:
        """Update the factory reference in the running timeline server."""
        if self.factory_holder is not None:
            self.factory_holder["factory"] = factory
        else:
            logger.warning("TimelineHandle.update_factory called but factory_holder not set yet")


# Codes that mean "this port is taken" and we should try the next one.
# Windows reports WSAEADDRINUSE (10048) and, for OS-reserved/excluded port
# ranges, WSAEACCES (10013) instead of POSIX EADDRINUSE (98).
_PORT_BUSY_ERRNOS = {
    errno.EADDRINUSE,
    errno.EACCES,
    98,
    10048,
    10013,
}


def _find_free_port(host: str, start_port: int, max_attempts: int = 10) -> int:
    """Find the first free port starting from *start_port*."""
    for port in range(start_port, start_port + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((host, port))
                return port
            except OSError as e:
                if e.errno in _PORT_BUSY_ERRNOS or getattr(e, "winerror", None) in _PORT_BUSY_ERRNOS:
                    continue
                raise
    raise OSError(
        errno.EADDRINUSE,
        f"No free ports in range {start_port}–{start_port + max_attempts - 1}",
    )


async def run_timeline_server(
    handle: TimelineHandle | None = None,
    factory: Any = None,  # deprecated: use handle.update_factory() after start
    port: int | None = None,
    host: str = "127.0.0.1",
    db_path: str | Path | None = None,
) -> None:
    """
    Start timeline server in the background (asyncio task).
    Can be called without await — just asyncio.create_task(run_timeline_server(...)).
    Pass a TimelineHandle to enable late factory binding.

    If *port* is ``None`` or the requested port is already in use, the next free
    port is used automatically (up to 10 attempts).
    """
    try:
        import uvicorn
    except ImportError:
        logger.warning("uvicorn not installed — timeline server disabled. Run: pip install uvicorn")
        return

    from core.tracing.tracer import _DEFAULT_DB
    from timeline.server import create_app

    db = db_path or _DEFAULT_DB
    app = create_app(db_path=db, factory=factory if handle is None else None)

    requested_port = port or 8789
    try:
        actual_port = _find_free_port(host, requested_port)
    except OSError as e:
        logger.warning("Timeline dashboard: %s", e)
        print(f"Timeline dashboard not started: {e}")
        return

    config = uvicorn.Config(
        app,
        host=host,
        port=actual_port,
        log_level="error",
        access_log=False,
    )
    server = uvicorn.Server(config)

    # If a handle was provided, bind the factory holder from the app
    if handle is not None:
        # If a factory was also passed directly, update now
        if factory is not None:
            app.state.timeline_factory_holder["factory"] = factory
        # Set the handle's factory_holder so update_factory() works
        handle.factory_holder = app.state.timeline_factory_holder

    url = f"http://{host}:{actual_port}/"
    print(f"Agent Timeline Dashboard: {url}")

    try:
        await server.serve()
    except Exception as e:
        logger.debug(f"Timeline server stopped: {e}")

    return server
