"""
Path resolution utilities for agent tools.

All agent tools that accept file paths from the agent should use
resolve_agent_path() or resolve_agent_path_auto() to convert them to absolute host paths.
"""

import contextvars
from contextlib import contextmanager
import os
import posixpath
import re
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

# Current AgentFactory in the execution context (set by runner when starting agent).
_current_factory: contextvars.ContextVar[Any] = contextvars.ContextVar("current_agent_factory", default=None)


@contextmanager
def factory_path_context(factory: Any):
    """Bind path resolution for one invocation, restoring the caller's context."""
    token = _current_factory.set(factory)
    try:
        yield
    finally:
        _current_factory.reset(token)


def set_current_factory(factory: Any) -> None:
    """Set the factory for path resolution in tools (called from runner)."""
    _current_factory.set(factory)


def reset_current_factory() -> None:
    """Reset the factory (called after agent startup completes)."""
    try:
        _current_factory.set(None)
    except LookupError:
        pass


def get_current_factory() -> Any:
    """Get the current factory from the context (for tools)."""
    return _current_factory.get(None)


def _sandbox_root(factory: Any) -> Path:
    """The directory an agent's paths are confined to.

    The factory's working directory; outside an agent run (no factory bound),
    the process working directory. There is always a root: a path is never
    resolved without one.
    """
    if factory is None:
        return Path.cwd().resolve()
    return Path(factory.config.get_working_directory()).resolve()


#: Where a run's container mounts its workspace (core.managers.container_manager).
#: Commands there run in it, so ``pwd`` shows paths under it: an agent passes
#: them on to the file tools.
CONTAINER_WORKDIR = "/workspace"

#: Буква диска в абсолютном пути устройства Windows (C:/...).
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:/")


def _device_target(factory: Any) -> Optional[Tuple[str, str]]:
    """Цель выполнения устройства и его рабочая папка, если чат идёт на устройстве.

    Читаем метаданные контекста через фабрику (``execution_target_of``), а не
    через подключённый узел: путь должен разрешаться безопасно, даже когда
    устройство сейчас недоступно. Возвращаем ``None`` для облака/сервера.
    """
    if factory is None:
        return None
    reader = getattr(factory, "execution_target_of", None)
    target, workdir = "cloud", ""
    if callable(reader):
        try:
            target, workdir = reader()
        except Exception:
            # Без метаданных контекста считаем цель облачной, как и раньше.
            target = getattr(factory, "execution_target", "cloud")
            workdir = getattr(factory, "execution_workdir", "")
    else:
        target = getattr(factory, "execution_target", "cloud")
        workdir = getattr(factory, "execution_workdir", "")
    if not isinstance(target, str) or not target.startswith("device:"):
        return None
    return target, str(workdir or "")


def _normalize_device_path(path: Any) -> Tuple[bool, str]:
    """Привести путь устройства к единому виду: (windows-стиль, нормаль)."""
    raw = str(path or "").strip()
    if not raw:
        return False, ""
    slashed = raw.replace("\\", "/")
    windows = bool(_WINDOWS_DRIVE.match(slashed) or slashed.startswith("//") or "\\" in raw)
    # posixpath.normpath схлопывает . и .. и сохраняет ведущий / и букву диска.
    return windows, posixpath.normpath(slashed)


def _is_absolute_device_spelling(path: Any) -> bool:
    """Абсолютный путь в понимании агента (в том числе Windows-диск)."""
    raw = str(path or "").strip()
    if not raw:
        return False
    slashed = raw.replace("\\", "/")
    return slashed.startswith("/") or bool(_WINDOWS_DRIVE.match(slashed))


def is_device_workdir_path(path: Any, factory: Any = None) -> bool:
    """Путь равен рабочей папке устройства или лежит внутри неё.

    Агент на устройстве видит свой каталог как абсолютный путь (например
    ``/home/user/project`` или ``C:\\work\\app``). Для серверного трекера это
    не путь хоста: вызывающий код должен сам решить, что такая папка — это
    корень проекта, а не каталог ``<server-workspace>/home/user/...``.
    """
    info = _device_target(factory)
    if info is None:
        return False
    _target, workdir = info
    win_w, base = _normalize_device_path(workdir)
    if not base or not _is_absolute_device_spelling(path):
        return False
    win_p, candidate = _normalize_device_path(path)
    if not _is_absolute_device_spelling(candidate):
        return False
    if win_w or win_p:
        base, candidate = base.casefold(), candidate.casefold()
    if candidate == base:
        return True
    if base == "/":
        return candidate.startswith("/")
    return candidate.startswith(base.rstrip("/") + "/")


def _is_within(base: Path, candidate: Path) -> bool:
    """Check that candidate is base or a child of base."""
    return candidate == base or base in candidate.parents


def extra_roots(factory: Any) -> List[Tuple[str, Path]]:
    """The spaces a run reaches besides its working directory: (agent path, host directory).

    A chat with a space of its own (web_chat.space) works in that space and
    reaches its project's space at ``/project`` and its user's at ``/user``:
    the paths its container mounts them at, and the paths the file tools take.
    A factory without ``extra_roots`` has none - its working directory is all.
    """
    roots = getattr(factory, "extra_roots", None) if factory is not None else None
    if not roots:
        return []
    return [("/" + prefix.strip("/"), Path(host).resolve()) for prefix, host in roots.items()]


def run_roots(factory: Any) -> List[Path]:
    """Every directory a run reaches: its workspace first, then the spaces
    beside it (:func:`extra_roots`), each only while it is there.

    That set is an agent's whole filesystem - what ``init_codegraph`` indexes
    by default and ``workspace_overview`` lists: nothing above it, nothing the
    run was not given.
    """
    working = _sandbox_root(factory)
    roots = [working]
    for _prefix, host in extra_roots(factory):
        if host not in roots and host.is_dir():
            roots.append(host)
    return roots


def server_roots(factory: Any) -> List[str]:
    """The run's roots as a server started for it sees them.

    A server in the run's container is mounted at the agent's own paths
    (``/workspace``, ``/project``, ``/user``); a server on the host opens the
    host directories. Passed to MCP servers as ``GRID_RUN_ROOTS``
    (core.factory.mcp) and read by the code index (core.codeindex.mcp).
    """
    if factory is not None and getattr(factory, "container_id", None):
        return [CONTAINER_WORKDIR] + [prefix for prefix, _host in extra_roots(factory)]
    return [str(root) for root in run_roots(factory)]


def _resolve_inside_working_dir(
    file_path: str,
    working_dir: Path,
    container_id: Any,
    extras: Sequence[Tuple[str, Path]] = (),
    device: Optional[Tuple[str, str]] = None,
) -> Path:
    """
    Resolve an agent-supplied path inside the working directory.

    Agents must never access anything above the configured working directory.
    Absolute paths are interpreted as agent-root paths, except when they already
    point inside the working directory (a leaked host path) or, in a run with a
    container, under CONTAINER_WORKDIR - the path its shell shows. A path under
    one of the run's *extras* (``/project/...``) resolves inside that space,
    never above it.
    """
    normalized = (file_path or ".").replace("\\", "/")
    if normalized in ("", ".", "/"):
        return working_dir

    absolute_input = os.path.isabs(file_path) or _is_absolute_device_spelling(file_path)

    # Accept leaked absolute host paths only if they still point inside working_dir.
    if absolute_input:
        host_candidate = Path(file_path).resolve()
        if os.path.isabs(file_path) and _is_within(working_dir, host_candidate):
            return host_candidate
        if os.path.isabs(file_path):
            for _prefix, root in extras:
                if _is_within(root, host_candidate):
                    return host_candidate
        for prefix, root in extras:
            if normalized == prefix or normalized.startswith(prefix + "/"):
                candidate = (root / normalized[len(prefix):].lstrip("/")).resolve()
                if not _is_within(root, candidate):
                    raise ValueError("Path escapes working directory")
                return candidate

        container_rooted = False
        if container_id and (
            normalized == CONTAINER_WORKDIR or normalized.startswith(CONTAINER_WORKDIR + "/")
        ):
            normalized = normalized[len(CONTAINER_WORKDIR):] or "/"
            container_rooted = True
        # Абсолютный путь устройства (например, его рабочий каталог) не адрес
        # на сервере: не приклеиваем его к серверному workspace как
        # <working_dir>/home/... и не открываем там посторонний трекер.
        if device is not None and not container_rooted:
            raise ValueError(
                f"Path {file_path!r} is on {device[0]} (device folder {device[1]!r}), "
                "not in this server workspace; server-side tools use the project path"
            )
        relative_part = normalized.lstrip("/")
        candidate = (working_dir / relative_part).resolve()
    else:
        candidate = (working_dir / file_path).resolve()

    if not _is_within(working_dir, candidate):
        raise ValueError("Path escapes working directory")

    return candidate


def resolve_agent_path(file_path: str, factory: Any) -> str:
    """
    Resolve a file path supplied by an agent to an absolute host path.

    Agents pass paths relative to their working directory:
    - Without container: working_directory = absolute host path; agents use it directly.
    - With container:    the prompt names the workspace and relative paths. "/" and
                        other absolute paths still resolve relative to the host
                        working_directory, as do paths under CONTAINER_WORKDIR.

    Args:
        file_path: Path as supplied by the agent.
        factory:   AgentFactory instance, or None outside an agent run.

    Returns:
        Absolute host path string.
    """
    working_dir = _sandbox_root(factory)
    container_id = getattr(factory, "container_id", None)
    return str(
        _resolve_inside_working_dir(
            file_path,
            working_dir,
            container_id,
            extra_roots(factory),
            device=_device_target(factory),
        )
    )


def container_path(host_path: str | None, factory: Any) -> str:
    """The path in a run's container of a host path inside its working directory.

    ``host_path`` is a path :func:`resolve_agent_path` returned (None is the
    working directory). Both sides are compared resolved: the configured
    working directory may differ from it in drive-letter case or links.
    """
    working_dir = _sandbox_root(factory)
    candidate = Path(host_path).resolve() if host_path else working_dir
    for prefix, root in [(CONTAINER_WORKDIR, working_dir), *extra_roots(factory)]:
        if _is_within(root, candidate):
            rel = candidate.relative_to(root).as_posix()
            return prefix if rel == "." else f"{prefix}/{rel}"
    raise ValueError("Path escapes working directory")


def resolve_agent_path_from_ctx(file_path: str, ctx: Any) -> str:
    """
    Convenience wrapper: extract factory from RunContextWrapper and resolve path.
    """
    factory = getattr(getattr(ctx, "context", None), "factory", None)
    return resolve_agent_path(file_path, factory)


def resolve_agent_path_auto(file_path: str) -> str:
    """
    Resolve path using the current factory from context (set by runner).
    Use in tools that must not add a context parameter to their schema.
    """
    return resolve_agent_path(file_path, get_current_factory())


def display_agent_path(file_path: str, factory: Any) -> str:
    """
    Convert a host or agent path into a safe, agent-visible workspace-relative path.

    Never reveals directories above the working directory.
    """
    working_dir = _sandbox_root(factory)
    extras = extra_roots(factory)
    try:
        resolved = _resolve_inside_working_dir(
            file_path,
            working_dir,
            getattr(factory, "container_id", None),
            extras,
            device=_device_target(factory),
        )
    except Exception:
        return "."

    # A file of another space reads as the path it has there: /project/docs/a.md.
    for prefix, root in extras:
        if not _is_within(working_dir, resolved) and _is_within(root, resolved):
            rel = resolved.relative_to(root).as_posix()
            return prefix if rel == "." else f"{prefix}/{rel}"
    rel = os.path.relpath(resolved, working_dir)
    if rel == ".":
        return "."
    return rel.replace("\\", "/")


def display_agent_path_from_ctx(file_path: str, ctx: Any) -> str:
    """Context-based wrapper for safe agent-visible paths."""
    factory = getattr(getattr(ctx, "context", None), "factory", None)
    return display_agent_path(file_path, factory)


def display_agent_path_auto(file_path: str) -> str:
    """Current-context wrapper for safe agent-visible paths."""
    return display_agent_path(file_path, get_current_factory())


def sanitize_text_for_agent(text: str, factory: Any) -> str:
    """
    Best-effort scrub absolute workspace paths from human-facing tool output.
    """
    if not text:
        return text

    working_dir = _sandbox_root(factory)

    sanitized = str(text)
    # Each space's host path, longest first, becomes the path the agent knows it by.
    replacements = {}
    for root, shown in [(working_dir, "."), *((root, prefix) for prefix, root in extra_roots(factory))]:
        variants = {str(root), root.as_posix(), root.as_posix().rstrip("/")}
        if os.name == "nt":
            variants.add(str(root).replace("\\", "/"))
            variants.add(str(root).replace("/", "\\"))
        for variant in variants:
            if variant:
                replacements.setdefault(variant, shown)

    for variant in sorted(replacements, key=len, reverse=True):
        shown = replacements[variant]
        sanitized = sanitized.replace(variant + "/", shown + "/")
        sanitized = sanitized.replace(variant, shown)

    return sanitized


def sanitize_text_for_agent_from_ctx(text: str, ctx: Any) -> str:
    """Context-based wrapper for output sanitization."""
    factory = getattr(getattr(ctx, "context", None), "factory", None)
    return sanitize_text_for_agent(text, factory)
