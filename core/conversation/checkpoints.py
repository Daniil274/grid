"""Checkpoints of a workspace: what it looked like before a turn, to go back to.

Whatever tool changed the files - an edit tool, a shell command, a script the
agent ran - the files themselves are what is compared, so going back works the
same for all of them. A snapshot stages the workspace into a shadow git store
kept outside it (``git add -A`` with a ``GIT_DIR`` of its own, ``write-tree``):
the workspace's own repositories, their history and index are never touched,
and unchanged files cost a stat, not a copy. Each repository found inside the
workspace (a directory with ``.git``) is snapshotted as a root of its own, so
its files are not hidden behind a submodule link. What a root's ``.gitignore``
ignores is not snapshotted, nor are :data:`ALWAYS_EXCLUDED` directories.

A checkpoint is ``{"workspace": path, "roots": {relative root: tree id}}``. Restoring one brings
every file changed since back to how it was and removes files created since.

Граница открытого текста: shadow-git store — рабочий формат для ``git``, он
остаётся plaintext-by-design и не ломается ради шифрования. Зашифрованные
холодные копии создаются только явным opt-in вызовом :meth:`Checkpoints.export_archive`
через адаптер codec (``seal_file(source, destination, *, blob_id)`` /
``open_file(source, destination, *, blob_id)``, например
``web_chat.uploads.ChunkedBlobCodec``); :meth:`Checkpoints.open_archive`
расшифровывает и безопасно распаковывает такую копию.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import subprocess
import tarfile
import tempfile
import threading
from pathlib import Path
from typing import Any, List, Optional

logger = logging.getLogger("grid.checkpoints")

#: Never part of a checkpoint: rebuilt, not authored, or the tools' own state.
ALWAYS_EXCLUDED = (
    "node_modules/", ".venv/", "venv/", "__pycache__/", "*.pyc", ".mypy_cache/", ".pytest_cache/",
    ".codegraph/", ".beads/", ".beads.gate.lock",
)
#: How deep nested repositories are looked for.
MAX_ROOT_DEPTH = 4
#: Directories not searched for nested repositories.
_SKIP_SEARCH = {".git", "node_modules", ".venv", "venv", "__pycache__", ".codegraph", ".beads"}
_TIMEOUT = 300


class CheckpointError(RuntimeError):
    """A snapshot or a restore that could not be made."""


class Checkpoints:
    """Snapshots of workspaces in shadow git stores under one directory."""

    def __init__(self, store: Path) -> None:
        self.store = Path(store)
        # One git index per root: two chats of one workspace take turns.
        self._lock = threading.Lock()

    # -- snapshot --------------------------------------------------------------
    def snapshot(self, workspace: Path) -> dict:
        """The checkpoint of *workspace* now."""
        workspace = Path(workspace).resolve()
        with self._lock:
            roots = self._roots(workspace)
            return {
                "workspace": str(workspace),
                "roots": {self._label(root, workspace): self._tree(root, roots) for root in roots},
            }

    def changes(self, before: dict, after: dict) -> List[dict]:
        """Files that differ between two checkpoints: ``{"path", "status"}``,
        status ``added``, ``modified`` or ``deleted``."""
        found: List[dict] = []
        workspace = Path(before["workspace"])
        with self._lock:
            for label, old in (before.get("roots") or {}).items():
                new = (after.get("roots") or {}).get(label)
                if new is None or new == old:
                    continue
                for status, path in self._diff(self._git_dir(_root_of(workspace, label)), old, new):
                    found.append({"path": _join(label, path), "status": status})
        return found

    # -- restore ---------------------------------------------------------------
    def restore(self, workspace: Path, checkpoint: dict, *, only: Optional[set] = None) -> List[dict]:
        """Bring *workspace* back to *checkpoint*; the files it changed back.

        *only*: the files to bring back - paths as :meth:`changes` names them -
        when the workspace is shared and not every change since is the caller's.
        """
        workspace = Path(workspace).resolve()
        restored: List[dict] = []
        with self._lock:
            roots = self._roots(workspace)
            for label, old in (checkpoint.get("roots") or {}).items():
                root = _root_of(workspace, label)
                if not root.is_dir():
                    logger.warning("Checkpoint root %s is gone; its files are not restored", root)
                    continue
                now = self._tree(root, roots)
                if now == old:
                    continue
                git_dir = self._git_dir(root)
                owner = root.stat()
                for status, path in self._diff(git_dir, old, now):
                    if only is not None and _join(label, path) not in only:
                        continue
                    target = root / path
                    if status == "added":
                        # Created since the checkpoint: it goes.
                        target.unlink(missing_ok=True)
                        _prune_empty(target.parent, root)
                        restored.append({"path": _join(label, path), "status": "removed"})
                    else:
                        self._git(git_dir, root, "checkout", old, "--", path)
                        _own_like(target, owner)
                        restored.append({"path": _join(label, path), "status": "restored"})
                # The shadow index follows the files it put back.
                self._tree(root, roots)
        return restored

    # -- защищённые архивные копии (opt-in) ------------------------------------
    def export_archive(
        self,
        workspace: Path,
        destination: Path,
        *,
        codec: Any,
        blob_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Зашифровать холодную копию текущего checkpoint-снимка *workspace*.

        *codec* — адаптер с ``seal_file(source, destination, *, blob_id)``
        (например ``web_chat.uploads.ChunkedBlobCodec``). Shadow-git store не
        меняется: архив строится через ``git archive`` по tree id снимка,
        упаковывается в tar во временный файл и шифруется chunked AEAD.
        Симлинки/устройства в архив не попадают.
        """
        workspace = Path(workspace).resolve()
        destination = Path(destination)
        snapshot = self.snapshot(workspace)
        if blob_id is None:
            material = json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8")
            blob_id = f"checkpoint/{hashlib.sha256(material).hexdigest()[:32]}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".checkpoint-", suffix=".tar.tmp", dir=str(destination.parent)
        )
        os.close(fd)
        temp_path = Path(temp_name)
        try:
            with tarfile.open(temp_path, "w") as archive:
                for label, tree in sorted((snapshot.get("roots") or {}).items()):
                    root = _root_of(workspace, label)
                    git_dir = self._git_dir(root)
                    data = self._git_bytes(git_dir, "archive", "--format=tar", tree)
                    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as inner:
                        for member in inner.getmembers():
                            if not (member.isfile() or member.isdir()):
                                continue
                            member.name = _join(label, member.name)
                            if member.isdir():
                                archive.addfile(member)
                                continue
                            fileobj = inner.extractfile(member)
                            if fileobj is None:
                                continue
                            archive.addfile(member, fileobj)
            return codec.seal_file(temp_path, destination, blob_id=blob_id)
        finally:
            try:
                temp_path.unlink()
            except OSError:
                pass

    def open_archive(
        self,
        source: Path,
        workspace: Path,
        *,
        codec: Any,
        blob_id: str,
    ) -> List[str]:
        """Расшифровать архив :meth:`export_archive` и распаковать в *workspace*.

        Пути членов tar проверяются: никаких ``..``, абсолютных путей и
        симлинков; существующие файлы перезаписываются атомарно. Возвращает
        список восстановленных относительных путей.
        """
        workspace = Path(workspace).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        source = Path(source)
        fd, temp_name = tempfile.mkstemp(
            prefix=".checkpoint-open-", suffix=".tar.tmp", dir=str(workspace.parent)
        )
        os.close(fd)
        temp_path = Path(temp_name)
        restored: List[str] = []
        try:
            codec.open_file(source, temp_path, blob_id=blob_id)
            with tarfile.open(temp_path, "r:") as archive:
                for member in archive.getmembers():
                    if not (member.isfile() or member.isdir()):
                        continue
                    relative = _safe_member_name(member.name)
                    if relative is None:
                        continue
                    target = workspace / relative
                    if not _inside_workspace(workspace, target):
                        continue
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not _plain_parent(workspace, target):
                        continue
                    fileobj = archive.extractfile(member)
                    if fileobj is None:
                        continue
                    data = fileobj.read()
                    temp_out = target.parent / f".{target.name}.{os.getpid()}.restore.tmp"
                    try:
                        flags = (
                            os.O_WRONLY
                            | os.O_CREAT
                            | os.O_EXCL
                            | getattr(os, "O_NOFOLLOW", 0)
                        )
                        out_fd = os.open(temp_out, flags, 0o600)
                        try:
                            os.write(out_fd, data)
                            os.fsync(out_fd)
                        finally:
                            os.close(out_fd)
                        os.replace(temp_out, target)
                    except BaseException:
                        try:
                            temp_out.unlink()
                        except OSError:
                            pass
                        raise
                    restored.append(relative)
            return restored
        finally:
            try:
                temp_path.unlink()
            except OSError:
                pass

    # -- git -------------------------------------------------------------------
    def _roots(self, workspace: Path) -> List[Path]:
        roots = [workspace]
        for current, dirs, _files in os.walk(workspace):
            depth = len(Path(current).relative_to(workspace).parts)
            dirs[:] = [d for d in dirs if d not in _SKIP_SEARCH and depth < MAX_ROOT_DEPTH]
            for name in list(dirs):
                candidate = Path(current) / name
                if (candidate / ".git").exists():
                    roots.append(candidate)
        return roots

    @staticmethod
    def _label(root: Path, workspace: Path) -> str:
        relative = root.relative_to(workspace).as_posix()
        return relative or "."

    def _git_dir(self, root: Path) -> Path:
        git_dir = self.store / (hashlib.sha256(str(root).encode()).hexdigest()[:20] + ".git")
        if not (git_dir / "HEAD").exists():
            git_dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "--git-dir", str(git_dir), "init", "--quiet"], check=True, timeout=_TIMEOUT)
            (git_dir / "info").mkdir(exist_ok=True)
            (git_dir / "info" / "exclude").write_text("\n".join(ALWAYS_EXCLUDED) + "\n")
        return git_dir

    def _tree(self, root: Path, roots: List[Path]) -> str:
        """Stage *root* and return its tree; the repositories inside it are
        roots of their own, left out here."""
        git_dir = self._git_dir(root)
        inner = [
            f":(exclude){other.relative_to(root).as_posix()}"
            for other in roots
            if other != root and other.is_relative_to(root)
        ]
        self._git(git_dir, root, "add", "--all", "--", ".", *inner)
        return self._git(git_dir, root, "write-tree").strip()

    def _diff(self, git_dir: Path, old: str, new: str) -> List[tuple]:
        out = self._git(git_dir, None, "diff-tree", "-r", "--no-renames", "--name-status", "-z", old, new)
        fields = [field for field in out.split("\0") if field]
        statuses = {"A": "added", "M": "modified", "D": "deleted", "T": "modified"}
        return [(statuses.get(fields[i][0], "modified"), fields[i + 1]) for i in range(0, len(fields) - 1, 2)]

    @staticmethod
    def _git(git_dir: Path, root: Optional[Path], *args: str) -> str:
        command = ["git", "--git-dir", str(git_dir)]
        if root is not None:
            command += ["--work-tree", str(root)]
        # Never the user's hooks, signing, or global config of the workspace.
        environment = {
            **os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "grid", "GIT_AUTHOR_EMAIL": "grid@localhost",
            "GIT_COMMITTER_NAME": "grid", "GIT_COMMITTER_EMAIL": "grid@localhost",
        }
        result = subprocess.run(
            [*command, "-c", "core.safecrlf=false", "-c", "core.autocrlf=false", *args],
            capture_output=True, text=True, env=environment, timeout=_TIMEOUT,
        )
        if result.returncode != 0:
            raise CheckpointError(f"git {args[0]} failed: {result.stderr.strip()[:500]}")
        return result.stdout

    @staticmethod
    def _git_bytes(git_dir: Path, *args: str) -> bytes:
        """Запустить git и вернуть сырой stdout (для ``git archive``)."""
        environment = {
            **os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "grid", "GIT_AUTHOR_EMAIL": "grid@localhost",
            "GIT_COMMITTER_NAME": "grid", "GIT_COMMITTER_EMAIL": "grid@localhost",
        }
        result = subprocess.run(
            ["git", "--git-dir", str(git_dir), "-c", "core.safecrlf=false",
             "-c", "core.autocrlf=false", *args],
            capture_output=True, env=environment, timeout=_TIMEOUT,
        )
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", "replace").strip()[:500]
            raise CheckpointError(f"git {args[0]} failed: {message}")
        return result.stdout


def _root_of(workspace: Path, label: str) -> Path:
    return workspace if label == "." else workspace / label


def _join(label: str, path: str) -> str:
    return path if label == "." else f"{label}/{path}"


def _own_like(path: Path, owner: os.stat_result) -> None:
    """A restored file belongs to the workspace's owner, not to the server."""
    if os.name != "posix" or os.geteuid() != 0:
        return
    try:
        os.chown(path, owner.st_uid, owner.st_gid)
    except OSError:
        logger.warning("Could not give %s back to its owner", path)


def _prune_empty(directory: Path, root: Path) -> None:
    """Remove directories a removed file left empty, up to *root*."""
    while directory != root and directory.is_dir() and not any(directory.iterdir()):
        directory.rmdir()
        directory = directory.parent


def _safe_member_name(name: str) -> Optional[str]:
    """Относительный путь члена tar или None для небезопасного имени."""
    raw = str(name or "").replace("\\", "/")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." or "\0" in part for part in parts):
        return None
    return "/".join(parts)


def _inside_workspace(workspace: Path, target: Path) -> bool:
    """Не выходит ли *target* за пределы *workspace* (с учётом симлинков)."""
    try:
        resolved = target.resolve(strict=False)
        return resolved == workspace or resolved.is_relative_to(workspace)
    except (OSError, RuntimeError):
        return False


def _plain_parent(workspace: Path, target: Path) -> bool:
    """Все родительские каталоги *target* внутри *workspace* — не симлинки."""
    current = workspace
    for part in target.relative_to(workspace).parts[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except OSError:
            return False
        if os.path.islink(current) or not os.path.isdir(current):
            return False
    return True
