"""The operator's own configuration, kept outside the repository.

A Grid checkout ships *defaults*: ``routing.yaml``, ``catalog/models.yaml``,
``catalog/providers.yaml``, the system configs under ``examples/`` and the
policies. Until this module existed those files were also the live
configuration, so every git operation that touched the worktree - a stash, a
checkout of an older commit, a revert - silently rewrote what the running
server used: models disappeared, a reserve provider vanished, and a bad line in
a commit took the whole site down on its next start.

Here the live configuration is a *user layer* that mirrors the repository's
relative paths under ``~/.grid/config`` (``GRID_CONFIG_DIR`` moves it)::

    ~/.grid/config/routing.yaml
    ~/.grid/config/catalog/models.yaml
    ~/.grid/config/catalog/providers.yaml
    ~/.grid/config/examples/coder/config.yaml

A file that exists in the user layer *replaces* its repository counterpart for
reading and is where every edit through the web chat is written back. The
repository copy stays what it is - a default that ``git`` may rewrite freely -
and an absent user file simply means "use the shipped default".

What is protected is a whole document, not a diff: an adopted file is a full
copy, so a shipped default that gains a key does not leak into a file the
operator has taken over. That is deliberate - a config the operator owns must
not change under them. ``discard`` (``python -m core.user_config reset``)
gives the file back to the repository default.

Reads follow the same rule: once a file is adopted the shipped default is not
consulted at all - not for a key the layer lacks, not even for its existence.
The server then runs from the layer alone, and rewriting, reverting or deleting
the checkout's copy changes nothing until the file is discarded. The checkout
stays what it is: the source of defaults for the files nobody has adopted.

Relative paths inside a document (``../../catalog/providers.yaml``,
``action-policy.yaml``) keep resolving against the *repository* location,
because reads always start from the repository path and only the document
content comes from the user layer.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

import yaml

from utils.grid_paths import get_grid_home

from core.paths import project_root

#: The checkout whose files are the shipped defaults.
PROJECT_ROOT = project_root(__file__)

#: What ``GRID_CONFIG_DIR`` names instead of ``~/.grid/config``.
ENV_DIR = "GRID_CONFIG_DIR"

#: The environment file (secrets) that belongs to the operator, beside the layer.
ENV_FILE = ".env"

#: Files an adoption takes over when no explicit list is given. Both routing
#: documents count: the server starts with ``--routing deploy/routing.yaml``,
#: and that one names the systems directory, the voice endpoints and the limits
#: of every account - a git operation must not reach it either.
GLOBAL_FILES = (
    "routing.yaml",
    "deploy/routing.yaml",
    "catalog/models.yaml",
    "catalog/providers.yaml",
)

#: Keys inside a document that name another YAML file to read.
FILE_KEYS = ("providers_file", "models_file", "policy_file", "system_file")

#: The policy file a shipped catalog or system declares.
DEFAULT_POLICY = "policies/action-policy.yaml"


class OverlayError(ValueError):
    """The user layer's file is not a YAML mapping, so the merged document is undefined."""


def user_config_dir() -> Path:
    """Where the operator's own configuration lives (``GRID_CONFIG_DIR`` wins).

    The default is the machine's own home - ``~/.grid/config`` - because that is
    the one place a checkout cannot touch and a container cannot take away with
    it. It is the home of the *process that runs the server*, so a layer written
    from somewhere else (another machine, another container's ``/home``) is not
    the layer the server reads.
    """
    override = os.environ.get(ENV_DIR, "").strip()
    if override:
        return Path(override).expanduser().resolve(strict=False)
    return (get_grid_home() / "config").resolve(strict=False)


def user_env_file() -> Path:
    """``~/.grid/.env``: the secrets of this machine, not of the checkout.

    ``git clean``, ``git stash`` and a fresh clone have no business touching
    them, so the server reads this file over the checkout's own as defaults.
    """
    return user_config_dir().parent / ENV_FILE


def overlay_for(path: Any) -> Optional[Path]:
    """The user-layer file standing in for *path*, or None for a file outside the checkout.

    A config the operator keeps outside the repository (``--config ~/svc.yaml``)
    is already theirs; nothing shadows it.
    """
    candidate = Path(path).expanduser()
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        return None
    try:
        relative = resolved.relative_to(PROJECT_ROOT)
    except ValueError:
        return None
    if not relative.parts or relative.parts[0] in {".git", ".grid", ".venv", "venv"}:
        return None
    return user_config_dir() / relative


def _read_mapping(path: Path) -> Any:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {} if loaded is None else loaded


def live_file(path: Any) -> Path:
    """The file holding *path*'s configuration as it is in force.

    The adopted file when there is one, the shipped default otherwise - the one
    path every reader can stat, hash or open without knowing about the layer.
    """
    overlay = overlay_for(path)
    if overlay is not None and overlay.is_file():
        return overlay
    return Path(path)


def readable(path: Any) -> bool:
    """Whether *path*'s document exists at all: adopted, or shipped as a default."""
    return live_file(path).is_file()


def load_document(path: Any) -> Any:
    """*path*'s YAML document as it is in force: the operator's file, else the default.

    An adopted file *is* the document: nothing of the shipped default is merged
    into it, so a key added to the default does not appear under the operator
    and a missing or unreadable default changes nothing.

    Raises :class:`OverlayError` when the user file is not a mapping: a
    half-readable live config is worse than a refused start.
    """
    target = Path(path)
    overlay = overlay_for(target)
    if overlay is None or not overlay.is_file():
        return _read_mapping(target)
    try:
        layer = _read_mapping(overlay)
    except yaml.YAMLError as exc:
        raise OverlayError(f"Invalid YAML in the user config {overlay}: {exc}") from exc
    if not isinstance(layer, Mapping):
        raise OverlayError(f"The user config {overlay} must contain a YAML mapping")
    return layer


def adopted(path: Any) -> bool:
    """Whether *path* is currently served from the user layer."""
    overlay = overlay_for(path)
    return overlay is not None and overlay.is_file()


def current_text(path: Any) -> str:
    """The text that is in force for *path*: the user file, else the repository one.

    Text, unlike :func:`load_document`, keeps the comments and layout of the
    document an editor is about to change.
    """
    return live_file(path).read_text(encoding="utf-8")


def current_document(path: Any) -> Any:
    """The document in force for *path*, read as one text (user file first)."""
    return yaml.safe_load(current_text(path)) or {}


def stamp(path: Any) -> Tuple[int, int, int, int]:
    """When *path* and its user layer last changed: (mtime, size) of each.

    A missing file contributes zeros, so "adopted for the first time" and
    "adopted file edited" are both a change to a watcher that stored the
    previous tuple.
    """

    def _one(candidate: Optional[Path]) -> Tuple[int, int]:
        if candidate is None:
            return (0, 0)
        try:
            stat = candidate.stat()
        except OSError:
            return (0, 0)
        return (stat.st_mtime_ns, stat.st_size)

    return (*_one(Path(path)), *_one(overlay_for(path)))


def write_text(path: Any, content: str, *, expected: Optional[str] = None) -> Path:
    """Write *content* to the user layer of *path* (atomically), returning the file.

    *expected* refuses a clobbered edit: it is compared with the text in force
    right now, exactly as the repository file used to be compared, and a
    mismatch raises ``RuntimeError``. Files outside the checkout are written in
    place: nothing else can own them.
    """
    target = overlay_for(path) or Path(path)
    if expected is not None and current_text(path) != expected:
        raise RuntimeError("Configuration changed since it was loaded; reload before saving.")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None and current_text(path) != expected:
            raise RuntimeError("Configuration changed since it was loaded; reload before saving.")
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def adopt(path: Any) -> Path:
    """Take *path* over: copy the document in force into the user layer."""
    return write_text(path, current_text(path))


def discard(path: Any) -> bool:
    """Give *path* back to the shipped default; True when a user file was removed."""
    overlay = overlay_for(path)
    if overlay is None or not overlay.is_file():
        return False
    overlay.unlink()
    return True


def adopted_files() -> List[Path]:
    """Every user-layer file, as paths relative to it."""
    root = user_config_dir()
    if not root.is_dir():
        return []
    return sorted(path.relative_to(root) for path in root.rglob("*.yaml") if path.is_file())


def _declared_files(document: Mapping[str, Any], base: Path) -> Iterable[Path]:
    for key in FILE_KEYS:
        value = document.get(key)
        if isinstance(value, str) and value.strip():
            candidate = Path(value.strip()).expanduser()
            yield candidate if candidate.is_absolute() else (base / candidate)
    systems = ((document.get("routing") or {}).get("systems") or {})
    if isinstance(systems, Mapping):
        for spec in systems.values():
            if isinstance(spec, Mapping) and isinstance(spec.get("config"), str):
                candidate = Path(spec["config"]).expanduser()
                yield candidate if candidate.is_absolute() else (base / candidate)
    # Systems created on the web chat's systems page (core.system_store): one
    # directory each, their config in it, named by the catalog's systems_dir.
    systems_dir = (document.get("routing") or {}).get("systems_dir")
    if isinstance(systems_dir, str) and systems_dir.strip():
        root = Path(systems_dir.strip()).expanduser()
        root = root if root.is_absolute() else (base / root)
        if root.is_dir():
            for entry in sorted(root.iterdir()):
                candidate = entry / "config.yaml"
                if entry.is_dir() and candidate.is_file():
                    yield candidate
    settings = document.get("settings") or {}
    policy = settings.get("action_policy") if isinstance(settings, Mapping) else None
    if isinstance(policy, Mapping):
        for key in ("policy_file", "system_file"):
            value = policy.get(key)
            if isinstance(value, str) and value.strip():
                candidate = Path(value.strip()).expanduser()
                yield candidate if candidate.is_absolute() else (base / candidate)


def discover(root: Optional[Path] = None) -> List[Path]:
    """The live configuration files of this checkout, without duplicates.

    The catalog first, then every file those documents name, so adopting the
    result leaves no model, provider, policy or system config behind that a
    git operation could still rewrite under the operator.
    """
    base = (root or PROJECT_ROOT).resolve()
    pending = [base / name for name in GLOBAL_FILES]
    pending.append(base / DEFAULT_POLICY)
    # Every shipped example is a live config as well: an operator starts a
    # system from one and the web chat edits it in the layer. routing.yaml names
    # only some of them, so the directory is walked rather than the list trusted
    # - otherwise an example nobody routes yet stays a file git may rewrite.
    pending.extend(sorted((base / "examples").glob("*/config.yaml")))
    seen: List[Path] = []
    known: set = set()
    while pending:
        path = pending.pop(0)
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            continue
        if resolved in known or not resolved.is_file():
            continue
        if resolved.suffix not in {".yaml", ".yml"}:
            continue
        if overlay_for(resolved) is None:
            continue
        known.add(resolved)
        seen.append(resolved)
        try:
            document = _read_mapping(resolved)
        except yaml.YAMLError:
            continue
        if isinstance(document, Mapping):
            for named in _declared_files(document, resolved.parent):
                pending.append(named)
    return seen


def ensure_layer() -> List[Path]:
    """Take the live configuration over on the first start; the files it adopted.

    A layer nobody ever filled does not protect anything: the server keeps
    reading the checkout, and the next stash rewrites its models and providers -
    the failure this module exists to prevent. So the server copies the shipped
    documents in force into the layer once, at start. After that the layer is
    the operator's, and git may rewrite the defaults freely.

    It runs only while the layer holds no file at all, so a partly adopted layer
    (an operator who took over routing.yaml alone) is never filled up behind
    their back. Files that cannot be written are skipped: a read-only home must
    not stop the server, it only leaves those files on the shipped default.
    """
    if adopted_files():
        return []
    written: List[Path] = []
    for path in discover():
        try:
            written.append(adopt(path))
        except OSError:
            continue
    return written


def _relative(path: Path) -> str:
    try:
        return str(Path(path).resolve(strict=False).relative_to(PROJECT_ROOT))
    except ValueError:
        return str(path)


def main(argv: Optional[List[str]] = None) -> int:
    """``python -m core.user_config``: list, show, adopt and reset the user layer."""
    args = list(sys.argv[1:] if argv is None else argv)
    command = args.pop(0) if args else "list"

    if command == "list":
        files = adopted_files()
        print(f"User config: {user_config_dir()}")
        if not files:
            print("No file is adopted: every config is read from the checkout and git may rewrite it.")
        for relative in files:
            print(f"  adopted  {relative}")
        return 0

    if command == "adopt":
        targets = [Path(item) for item in args] or discover()
        for target in targets:
            overlay = adopt(target)
            print(f"adopted  {_relative(target)}  ->  {overlay}")
        return 0

    if command in ("bootstrap", "ensure"):
        written = ensure_layer()
        if not written:
            print(f"Nothing to take over: {user_config_dir()} already holds the configuration.")
            return 0
        for overlay in written:
            print(f"adopted  {_relative(PROJECT_ROOT / overlay.relative_to(user_config_dir()))}")
        print(f"into  {user_config_dir()}")
        return 0

    if command == "show":
        if not args:
            print("usage: python -m core.user_config show <file>", file=sys.stderr)
            return 2
        print(current_text(Path(args[0])), end="")
        return 0

    if command in ("reset", "discard"):
        if args and args[0] == "--all":
            removed = 0
            root = user_config_dir()
            for relative in adopted_files():
                (root / relative).unlink()
                removed += 1
            print(f"removed {removed} adopted file(s)")
            return 0
        if not args:
            print("usage: python -m core.user_config reset <file>|--all", file=sys.stderr)
            return 2
        removed = discard(Path(args[0]))
        print("removed" if removed else "nothing adopted for that file")
        return 0

    print(__doc__)
    return 2


if __name__ == "__main__":  # pragma: no cover - a command line entry point
    raise SystemExit(main())
