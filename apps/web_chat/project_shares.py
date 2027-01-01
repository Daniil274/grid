"""A whole project shared by a link: its files, its chats and its guests.

A chat share (:mod:`web_chat.shares`) is a frozen copy of one conversation.
A project share is the project's space itself: whoever holds the link may look
at the project's files and read its live chats, and - in ``contributor`` mode -
upload into the project's own directory. The share never opens the owner's
personal ``/user`` space: a project's public directory is resolved away from
it (see :func:`resolve_project_space_root`), and every link the public page
carries is rewritten to the public prefix, so a path of the owner's private
space cannot be reached from a project link.

Each share is one JSON file named by its token under ``<shares_dir>/projects``
(``ShareStore`` owns ``<shares_dir>`` itself, so the two never meet). The file
is written whole or not at all (``tmp`` + :func:`os.replace`) and guarded by a
lock, like every other store of the server.

Guests are the share's own members, not accounts: a visitor who knows the
invite code (when the owner set one) gets a display name and a bearer token of
their own. Only the token's salted SHA-256 is stored. Nothing is bound to an
address: a guest may reconnect from anywhere with the token they were given.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from web_chat.accounts.limits import AttemptLimiter
from web_chat.shares import (
    ShareError,
    _ProtectedShares,
)

logger = logging.getLogger("grid.web_chat.project_shares")

#: A token as it may appear in a path: URL-safe base64, never a path segment.
TOKEN = re.compile(r"^[A-Za-z0-9_-]{24,64}$")

#: The share file this store owns; anything else in the directory is left alone.
SHARE_FILE = re.compile(r"^[A-Za-z0-9_-]{24,64}\.json$")

#: A project (or user) id as it may name a directory: one segment, no dots.
SPACE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

#: The two ways a project link may be used.
VIEWER = "viewer"
CONTRIBUTOR = "contributor"
MODES = (VIEWER, CONTRIBUTOR)

#: Default bounds of a published project link, adjustable per link via
#: :meth:`publish_or_update` up to the ceilings web_chat.project_share_api
#: takes from :class:`schemas.schemas.UploadsPolicy`.
DEFAULT_MAX_FILE_MB = 32 * 1024
DEFAULT_QUOTA_MB = 1024 * 1024

#: Invite codes are guessed no more than this often per share.
INVITE_ATTEMPTS = 5
INVITE_WINDOW_SECONDS = 300.0

#: The longest a guest's display name may be.
MAX_GUEST_NAME = 60

#: The prefixes a public project page may expose, and the one it must not.
PROJECT_FILE_PREFIX = "/api/workspace/files/project/"
USER_FILE_PREFIX = "/api/workspace/files/user/"


class ProjectShareError(Exception):
    """A project share cannot be made, read or used as asked for."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _as_int(value: Any, default: int, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= minimum else default


def _hash_secret(secret: str, salt: Optional[str] = None) -> str:
    """``sha256$<salt hex>$<digest hex>``: a salted SHA-256, never the secret."""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}{secret}".encode("utf-8")).hexdigest()
    return f"sha256${salt}${digest}"


def _verify_secret(stored: Optional[str], secret: str) -> bool:
    """Whether *secret* is the one *stored* hashes, in constant time."""
    if not stored or not isinstance(secret, str):
        return False
    try:
        scheme, salt, digest = stored.split("$", 2)
    except ValueError:
        return False
    if scheme != "sha256" or not salt or not digest:
        return False
    expected = hashlib.sha256(f"{salt}{secret}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(expected, digest)


def _expired(expires_at: Optional[str]) -> bool:
    if not expires_at:
        return False
    try:
        moment = datetime.fromisoformat(expires_at)
    except (TypeError, ValueError):
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment <= datetime.now(timezone.utc)


@dataclass(frozen=True)
class GuestMember:
    """One invited member of a shared project: a name and a bearer token's hash."""

    guest_id: str
    display_name: str
    guest_token_hash: str
    created_at: str

    def public(self) -> Dict[str, Any]:
        return {
            "guest_id": self.guest_id,
            "display_name": self.display_name,
            "created_at": self.created_at,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "guest_id": self.guest_id,
            "display_name": self.display_name,
            "guest_token_hash": self.guest_token_hash,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GuestMember":
        return cls(
            guest_id=str(data.get("guest_id") or ""),
            display_name=str(data.get("display_name") or ""),
            guest_token_hash=str(data.get("guest_token_hash") or ""),
            created_at=str(data.get("created_at") or ""),
        )


@dataclass(frozen=True)
class ProjectShare:
    """A project opened by a link."""

    token: str
    user_id: str
    project_id: str
    title: str = ""
    description: str = ""
    mode: str = VIEWER
    allow_uploads: bool = False
    allow_guest_chat: bool = False
    include_subprojects: bool = False
    max_file_mb: int = DEFAULT_MAX_FILE_MB
    quota_mb: int = DEFAULT_QUOTA_MB
    invite_code_hash: Optional[str] = None
    guests: Dict[str, GuestMember] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    expires_at: Optional[str] = None

    @property
    def path(self) -> str:
        return f"/p/{self.token}"

    @property
    def files_base(self) -> str:
        return f"/api/public/projects/{self.token}/files"

    @property
    def writable(self) -> bool:
        return self.mode == CONTRIBUTOR and self.allow_uploads

    @property
    def hosts_guests(self) -> bool:
        """Whether a guest may join: a contributor link that lets them do something.

        A guest identity exists to *act* - to read and write a chat, or to put a
        file into the project. A viewer link hosts nobody, and a contributor
        link that neither chats nor uploads has nothing to join either.
        """
        return self.mode == CONTRIBUTOR and (self.allow_guest_chat or self.allow_uploads)

    @property
    def invite_required(self) -> bool:
        return bool(self.invite_code_hash)

    def guest(self, guest_id: str) -> Optional[GuestMember]:
        return self.guests.get(guest_id)

    def public(self) -> Dict[str, Any]:
        """The owner's view of their link: where it is and what it allows."""
        return {
            "shared": True,
            "token": self.token,
            "path": self.path,
            "project_id": self.project_id,
            "title": self.title or "Project",
            "description": self.description,
            "mode": self.mode,
            "allow_uploads": self.allow_uploads,
            "allow_guest_chat": self.allow_guest_chat,
            "include_subprojects": self.include_subprojects,
            "max_file_mb": self.max_file_mb,
            "quota_mb": self.quota_mb,
            "invite_required": self.invite_required,
            "guests": [guest.public() for guest in self.guests.values()],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "token": self.token,
            "user_id": self.user_id,
            "project_id": self.project_id,
            "title": self.title,
            "description": self.description,
            "mode": self.mode,
            "allow_uploads": self.allow_uploads,
            "allow_guest_chat": self.allow_guest_chat,
            "include_subprojects": self.include_subprojects,
            "max_file_mb": self.max_file_mb,
            "quota_mb": self.quota_mb,
            "invite_code_hash": self.invite_code_hash,
            "guests": {guest_id: guest.to_dict() for guest_id, guest in self.guests.items()},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Optional["ProjectShare"]:
        token = str(data.get("token") or "")
        if not TOKEN.match(token):
            return None
        project_id = str(data.get("project_id") or "")
        if not SPACE_ID.match(project_id):
            return None
        mode = str(data.get("mode") or VIEWER)
        if mode not in MODES:
            mode = VIEWER
        guests: Dict[str, GuestMember] = {}
        raw_guests = data.get("guests")
        if isinstance(raw_guests, dict):
            for guest_id, entry in raw_guests.items():
                if isinstance(entry, dict):
                    member = GuestMember.from_dict({**entry, "guest_id": entry.get("guest_id") or guest_id})
                    if member.guest_id:
                        guests[member.guest_id] = member
        invite = data.get("invite_code_hash")
        return cls(
            token=token,
            user_id=str(data.get("user_id") or ""),
            project_id=project_id,
            title=str(data.get("title") or ""),
            description=str(data.get("description") or ""),
            mode=mode,
            allow_uploads=bool(data.get("allow_uploads", False)),
            allow_guest_chat=bool(data.get("allow_guest_chat", False)),
            include_subprojects=bool(data.get("include_subprojects", False)),
            max_file_mb=_as_int(data.get("max_file_mb"), DEFAULT_MAX_FILE_MB),
            quota_mb=_as_int(data.get("quota_mb"), DEFAULT_QUOTA_MB),
            invite_code_hash=str(invite) if invite else None,
            guests=guests,
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            expires_at=str(data.get("expires_at")) if data.get("expires_at") else None,
        )


def _read(path: Path) -> Optional[ProjectShare]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return ProjectShare.from_dict(data)


class ProjectShareStore:
    """The server's shared projects, one JSON file per link."""

    def __init__(
        self,
        directory: Path,
        *,
        attempts: Optional[AttemptLimiter] = None,
        protected: bool = False,
        keyring: Any = None,
        key_provider: Any = None,
        secrets_path: Optional[Path] = None,
    ) -> None:
        # ``directory`` is the shares directory the chat shares also live in:
        # the project shares take a subdirectory of it and never its files.
        self.root = Path(directory)
        self.directory = self.root / "projects"
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProjectShareError("The project shares directory cannot be created") from exc
        self._lock = threading.RLock()
        #: Guessing an invite code is counted per share, never per address.
        self.attempts = attempts or AttemptLimiter(limit=INVITE_ATTEMPTS, window=INVITE_WINDOW_SECONDS)
        self._protected = bool(protected)
        self._crypto: Optional[_ProtectedShares] = None
        if self._protected:
            try:
                self._crypto = _ProtectedShares(
                    index_dir=self.directory / "_index",
                    index_scope="shares-index:projects",
                    fallback_keyring_path=self.root / "keys.sqlite",
                    keyring=keyring,
                    key_provider=key_provider,
                    secrets_path=secrets_path,
                )
            except ShareError as exc:
                raise ProjectShareError(str(exc)) from exc
            self._migrate_legacy()

    def close(self) -> None:
        if self._crypto is not None:
            self._crypto.close()

    # -- защищённый режим ------------------------------------------------
    def _path_for_token(self, token: str) -> Path:
        if self._protected and self._crypto is not None:
            return self._crypto.public_path(self.directory, token)
        return self.directory / f"{token}.json"

    def _read_token(self, token: Any) -> Optional["ProjectShare"]:
        if not isinstance(token, str) or not TOKEN.match(token):
            return None
        if self._protected and self._crypto is not None:
            raw = self._crypto.open_public(token, self._path_for_token(token))
            if raw is None:
                return None
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            if not isinstance(data, dict):
                return None
            # token не хранится в зашифрованном payload: подставляем из запроса.
            return ProjectShare.from_dict({**data, "token": token})
        return _read(self._path_for_token(token))

    def _migrate_legacy(self) -> None:
        """Перенести старые ``<token>.json`` проектов в защищённый формат."""
        if self._crypto is None:
            return
        for path in list(self._files()):
            share = _read(path)
            if share is None:
                continue
            try:
                self._write(share)
            except (ProjectShareError, ShareError):
                logger.warning("Could not migrate a legacy project share: %s", path.name)
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove a migrated legacy project share: %s", path.name)

    # -- reading ---------------------------------------------------------
    def _files(self) -> Iterator[Path]:
        try:
            entries = list(self.directory.iterdir())
        except OSError:
            return iter(())
        return (entry for entry in entries if SHARE_FILE.match(entry.name))

    def shares(self) -> List[ProjectShare]:
        """Every live share, freshest first."""
        if self._protected and self._crypto is not None:
            found: List[ProjectShare] = []
            for _user_id, entry in self._crypto.all_entries():
                share = self._read_token(entry.get("token"))
                if share is not None:
                    found.append(share)
            found.sort(key=lambda share: share.updated_at, reverse=True)
            return found
        found = [share for share in map(_read, self._files()) if share is not None]
        found.sort(key=lambda share: share.updated_at, reverse=True)
        return found

    def get(self, token: str) -> Optional[ProjectShare]:
        """The share a public link names, or None for an unknown, expired or revoked one."""
        if not isinstance(token, str) or not TOKEN.match(token):
            return None
        share = self._read_token(token)
        if share is None or _expired(share.expires_at):
            return None
        return share

    def find(self, user_id: str, project_id: str) -> Optional[ProjectShare]:
        if self._protected and self._crypto is not None:
            try:
                entries = self._crypto.read_index(user_id)
            except ShareError as exc:
                raise ProjectShareError(str(exc)) from exc
            for entry in entries:
                if entry.get("project_id") != project_id:
                    continue
                share = self._read_token(entry.get("token"))
                if share is not None and not _expired(share.expires_at):
                    return share
                return None
            return None
        for share in self.shares():
            if share.user_id == user_id and share.project_id == project_id and not _expired(share.expires_at):
                return share
        return None

    def state_for_project(self, user_id: str, project_id: str) -> Dict[str, Any]:
        """What a project's owner sees about its link, whether or not one exists."""
        share = self.find(user_id, project_id)
        return share.public() if share is not None else {"shared": False}

    # -- writing ---------------------------------------------------------
    def publish_or_update(
        self,
        user_id: str,
        project_id: str,
        *,
        title: str = "",
        description: str = "",
        mode: str = VIEWER,
        allow_uploads: bool = False,
        allow_guest_chat: bool = False,
        include_subprojects: bool = False,
        max_file_mb: int = DEFAULT_MAX_FILE_MB,
        quota_mb: int = DEFAULT_QUOTA_MB,
        invite_code: Optional[str] = None,
        expires_at: Optional[str] = None,
    ) -> ProjectShare:
        """Publish the project, or change the link it already has.

        The token of an existing link never changes here (:meth:`rotate_token`
        replaces it deliberately), so a link handed out keeps working across an
        edit of the settings. ``invite_code`` ``None`` keeps the code that was
        set, ``""`` removes it, and any other value replaces it by its hash.
        """
        user_id = self._checked_user(user_id)
        project_id = self._checked_project(project_id)
        if mode not in MODES:
            raise ProjectShareError("mode must be 'viewer' or 'contributor'")
        if allow_uploads and mode != CONTRIBUTOR:
            raise ProjectShareError("A viewer link cannot allow uploads")
        if allow_guest_chat and mode != CONTRIBUTOR:
            raise ProjectShareError("Only a contributor link can host guests")
        max_file_mb = _as_int(max_file_mb, DEFAULT_MAX_FILE_MB)
        quota_mb = _as_int(quota_mb, DEFAULT_QUOTA_MB)
        if max_file_mb > quota_mb:
            raise ProjectShareError("A file cannot be larger than the project's quota")
        if expires_at is not None:
            expires_at = str(expires_at) or None
            if expires_at is not None and _expired(expires_at):
                raise ProjectShareError("The expiry is already in the past")

        with self._lock:
            existing = self.find(user_id, project_id)
            old_entry: Optional[Dict[str, Any]] = None
            if self._protected and self._crypto is not None:
                try:
                    entries = self._crypto.read_index(user_id)
                except ShareError as exc:
                    raise ProjectShareError(str(exc)) from exc
                old_entry = next(
                    (entry for entry in entries if entry.get("project_id") == project_id), None
                )
            now = _now()
            token = existing.token if existing is not None else secrets.token_urlsafe(24)
            if invite_code is None:
                invite_hash = existing.invite_code_hash if existing is not None else None
            elif str(invite_code).strip():
                invite_hash = _hash_secret(str(invite_code).strip())
            else:
                invite_hash = None
            share = ProjectShare(
                token=token,
                user_id=user_id,
                project_id=project_id,
                title=_clean_text(title, 200),
                description=_clean_text(description, 4000),
                mode=mode,
                allow_uploads=bool(allow_uploads),
                allow_guest_chat=bool(allow_guest_chat),
                include_subprojects=bool(include_subprojects),
                max_file_mb=max_file_mb,
                quota_mb=quota_mb,
                invite_code_hash=invite_hash,
                guests=dict(existing.guests) if existing is not None else {},
                created_at=existing.created_at if existing is not None else now,
                updated_at=now,
                expires_at=expires_at if expires_at is not None else (
                    existing.expires_at if existing is not None else None
                ),
            )
            self._write(share)
            # Просроченная/старая запись могла иметь другой token: убираем файл.
            if (
                self._protected
                and old_entry is not None
                and old_entry.get("token")
                and old_entry.get("token") != token
            ):
                try:
                    self._path_for_token(str(old_entry["token"])).unlink(missing_ok=True)
                except OSError:
                    pass
            return share

    def rotate_token(self, user_id: str, project_id: str) -> ProjectShare:
        """Give the project a new link; the old one stops answering at once."""
        with self._lock:
            share = self.find(user_id, project_id)
            if share is None:
                raise ProjectShareError("The project is not shared")
            rotated = ProjectShare.from_dict(
                {**share.to_dict(), "token": secrets.token_urlsafe(24), "updated_at": _now()}
            )
            if rotated is None:  # a stored share that cannot be rebuilt is not rotated silently
                raise ProjectShareError("The project share cannot be read")
            try:
                self._path_for_token(share.token).unlink(missing_ok=True)
            except OSError as exc:
                raise ProjectShareError("The old project link could not be removed") from exc
            self._write(rotated)
            return rotated

    def revoke_project(self, user_id: str, project_id: str) -> bool:
        """Stop sharing the project. True when a link existed."""
        with self._lock:
            share = self.find(user_id, project_id)
            if share is None:
                return False
            try:
                self._path_for_token(share.token).unlink(missing_ok=True)
            except OSError as exc:
                raise ProjectShareError("The project link could not be removed") from exc
            if self._protected and self._crypto is not None:
                try:
                    self._crypto.remove_entry(user_id, "project_id", project_id)
                except ShareError as exc:
                    raise ProjectShareError(str(exc)) from exc
            return True

    def remove_projects(self, user_id: str, project_ids: Any) -> int:
        """Forget every link of the projects in *project_ids*; deleted projects go too."""
        wanted = set(project_ids)
        removed = 0
        with self._lock:
            if self._protected and self._crypto is not None:
                try:
                    entries = self._crypto.read_index(user_id)
                except ShareError as exc:
                    raise ProjectShareError(str(exc)) from exc
                targets = [entry for entry in entries if entry.get("project_id") in wanted]
                if not targets:
                    return 0
                remaining = [
                    entry for entry in entries if entry.get("project_id") not in wanted
                ]
                failed: List[Dict[str, Any]] = []
                for entry in targets:
                    token = str(entry.get("token") or "")
                    if not token:
                        removed += 1
                        continue
                    try:
                        self._path_for_token(token).unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        failed.append(entry)
                try:
                    self._crypto.write_index(user_id, remaining + failed)
                except ShareError as exc:
                    raise ProjectShareError(str(exc)) from exc
                return removed
            for share in self.shares():
                if share.user_id != user_id or share.project_id not in wanted:
                    continue
                try:
                    self._path_for_token(share.token).unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
        return removed

    def revoke_guest(self, user_id: str, project_id: str, guest_id: str) -> bool:
        """Take one guest's token away; True when the guest existed."""
        with self._lock:
            share = self.find(user_id, project_id)
            if share is None or guest_id not in share.guests:
                return False
            guests = {key: member.to_dict() for key, member in share.guests.items() if key != guest_id}
            updated = ProjectShare.from_dict({**share.to_dict(), "guests": guests})
            if updated is None:
                raise ProjectShareError("The project share cannot be read")
            self._write(updated)
            return True

    # -- guests ----------------------------------------------------------
    def verify_invite_and_mint_guest(
        self, token: str, invite_code: Optional[str] = None, display_name: str = ""
    ) -> Optional[Tuple[ProjectShare, GuestMember, str]]:
        """A new guest session for someone who knows the invite code.

        Returns ``(share, guest, guest_token)``; ``guest_token`` is shown once
        and only its hash is stored. ``None`` for an unknown or expired link, a
        link that hosts no guests, a wrong code, or a code tried too often -
        a caller must not tell those apart.
        """
        share = self.get(token) if isinstance(token, str) else None
        if share is None or not share.hosts_guests:
            return None
        key = f"invite:{share.token}"
        if self.attempts.retry_after(key) > 0:
            return None
        if share.invite_code_hash and not _verify_secret(share.invite_code_hash, str(invite_code or "")):
            self.attempts.fail(key)
            return None
        name = " ".join(str(display_name or "").split())[:MAX_GUEST_NAME] or "Guest"
        guest_token = secrets.token_urlsafe(32)
        now = _now()
        with self._lock:
            # Re-read under the lock: another guest may have joined meanwhile.
            current = self.get(share.token)
            if current is None:
                return None
            guests = dict(current.guests)
            existing = next(
                (member for member in guests.values() if member.display_name.casefold() == name.casefold()),
                None,
            )
            guest = GuestMember(
                guest_id=existing.guest_id if existing is not None else f"gst-{secrets.token_hex(6)}",
                display_name=name,
                guest_token_hash=_hash_secret(guest_token),
                created_at=existing.created_at if existing is not None else now,
            )
            guests[guest.guest_id] = guest
            updated = ProjectShare.from_dict(
                {
                    **current.to_dict(),
                    "guests": {guest_id: member.to_dict() for guest_id, member in guests.items()},
                    "updated_at": now,
                }
            )
            if updated is None:
                return None
            self._write(updated)
            self.attempts.forget(key)
        return updated, guest, guest_token

    def authenticate_guest(self, token: str, guest_token: Optional[str]) -> Optional[GuestMember]:
        """The guest a bearer token belongs to, or None for a wrong token or link."""
        share = self.get(token) if isinstance(token, str) else None
        if share is None or not guest_token:
            return None
        for member in share.guests.values():
            if _verify_secret(member.guest_token_hash, str(guest_token)):
                return member
        return None

    # -- the file --------------------------------------------------------
    def _write(self, share: ProjectShare) -> None:
        if self._protected and self._crypto is not None:
            data = share.to_dict()
            # token не хранится в зашифрованном payload: он остаётся только в
            # адресе ссылки и в владельческом индексе под K_user.
            data.pop("token", None)
            payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
            target = self._path_for_token(share.token)
            existed = target.exists()
            try:
                self._crypto.write_public(share.token, target, payload)
            except ShareError as exc:
                raise ProjectShareError(str(exc)) from exc
            entry = {
                "token": share.token,
                "project_id": share.project_id,
                "created_at": share.created_at,
                "updated_at": share.updated_at,
                "title": share.title,
            }
            try:
                self._crypto.upsert_entry(
                    share.user_id, "project_id", share.project_id, entry
                )
            except ShareError as exc:
                if not existed:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise ProjectShareError(str(exc)) from exc
            return
        target = self.directory / f"{share.token}.json"
        temporary = target.with_name(f".{share.token}.{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps(share.to_dict(), ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, target)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            logger.error("Could not write %s: %s", target.name, type(exc).__name__)
            raise ProjectShareError("The project share could not be saved") from exc

    @staticmethod
    def _checked_user(user_id: str) -> str:
        if not isinstance(user_id, str) or not SPACE_ID.match(user_id):
            raise ProjectShareError("A share needs a valid owner")
        return user_id

    @staticmethod
    def _checked_project(project_id: str) -> str:
        if not isinstance(project_id, str) or not SPACE_ID.match(project_id):
            raise ProjectShareError("A share needs a valid project")
        return project_id


# -- the project's own space --------------------------------------------------


def _user_segment(space: Any) -> str:
    user_id = str(getattr(space, "user_id", "") or "default_user")
    if not SPACE_ID.match(user_id):
        # Never let an id become a path: a hash namespaces anything else.
        user_id = "u-" + hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:16]
    return user_id


def _single_user_root(space: Any, fallback_root: Optional[Path]) -> Path:
    """Where a single-user server keeps its public project spaces: never in ``/user``.

    The space's own data directory is the natural place - but a single-user
    space keeps it *inside* the one workspace (``<workspace>/logs`` by default,
    web_chat.space.single_user_records), and a project's public space may not
    live among the owner's own files. So when that directory lands in the
    personal space, Grid's own home is used (``~/.grid``): one fixed place per
    machine, still outside ``/user``. The check in
    :func:`resolve_project_space_root` still refuses an explicitly given
    ``fallback_root`` that points inside the owner's space.
    """
    if fallback_root is not None:
        return Path(fallback_root)
    personal = _personal_directories(space)
    conversations = getattr(space, "conversations_path", None)
    if conversations:
        candidate = Path(conversations).parent
        if not _inside_any(candidate, personal):
            return candidate
    from utils.grid_paths import get_grid_home

    return get_grid_home()


def _inside_any(path: Path, directories: List[Path]) -> bool:
    """Whether *path* is one of *directories* or lives inside one of them."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    for directory in directories:
        try:
            other = Path(directory).resolve()
        except OSError:
            continue
        if resolved == other or other in resolved.parents:
            return True
    return False


def _personal_directories(space: Any) -> List[Path]:
    """The directories a project's public space must never live inside."""
    found: List[Path] = []
    workspace = getattr(space, "workspace_path", None)
    if workspace:
        found.append(Path(workspace))
    layout = getattr(space, "layout", None)
    layout_workspace = getattr(layout, "workspace", None) if layout is not None else None
    if layout_workspace:
        found.append(Path(layout_workspace))
    return found


def resolve_project_space_root(space: Any, project_id: str, fallback_root: Optional[Path] = None) -> Path:
    """The directory a project's public files live in, created if need be.

    With a space of its own (``space.layout``) it is the layout's
    ``project_spaces`` directory, exactly as the chat's own tools see it. A
    single-user space has no layout, so the project gets an isolated directory
    under the server's data directory - ``<root>/project_spaces/<user>/<project>``
    (or, when that data directory sits inside the one workspace, ``~/.grid``) -
    and the check below refuses any path that lands inside the user's own
    workspace: a project shared by a link never reaches ``/user``.
    """
    if not isinstance(project_id, str) or not SPACE_ID.match(project_id):
        raise ProjectShareError("A project id is a single path segment")
    layout = getattr(space, "layout", None)
    if layout is not None:
        base = getattr(layout, "project_spaces", None)
        if base is None:
            raise ProjectShareError("This space has no project spaces")
        root = Path(base) / project_id
    else:
        base = _single_user_root(space, fallback_root)
        root = base / "project_spaces" / _user_segment(space) / project_id
    try:
        resolved = root.resolve()
        for personal in _personal_directories(space):
            personal_resolved = Path(personal).resolve()
            if resolved == personal_resolved or personal_resolved in resolved.parents:
                raise ProjectShareError("A project's space cannot live inside the user's own space")
    except OSError as exc:
        raise ProjectShareError("The project's space cannot be resolved") from exc
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ProjectShareError("The project's space cannot be created") from exc
    return root


# -- the project's public chats -----------------------------------------------

#: A markdown link: ``[label](target)``.
_MARKDOWN_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\s]+)\)")
#: One project file, as the chat's own tools address it.
_PROJECT_FILE_URL = re.compile(re.escape(PROJECT_FILE_PREFIX) + r"[^\s)\"'<>]+")
#: The personal space, in either of the two ways a chat links it.
_USER_FILE_URL = re.compile(re.escape(USER_FILE_PREFIX) + r"[^\s)\"'<>]*")
_BARE_USER_PATH = re.compile(r"(?<![\w./-])/user(?:/[^\s)\"'<>]*)?")


def _rewrite_links(text: str, share_token: str) -> str:
    """Every project link made public, and every personal one removed."""
    if not text:
        return ""
    base = f"/api/public/projects/{share_token}/files/"

    def link(match: "re.Match[str]") -> str:
        label, target = match.group(1), match.group(2)
        if target.startswith(PROJECT_FILE_PREFIX):
            return f"[{label}]({base}{target[len(PROJECT_FILE_PREFIX):]})"
        if USER_FILE_PREFIX in target or target.startswith("/user") or target.startswith("user/"):
            return label  # the label may stay, the address to /user may not
        return match.group(0)

    text = _MARKDOWN_LINK.sub(link, text)
    text = _PROJECT_FILE_URL.sub(lambda match: base + match.group(0)[len(PROJECT_FILE_PREFIX):], text)
    text = _USER_FILE_URL.sub("", text)
    text = _BARE_USER_PATH.sub("", text)
    return text


def _author_of(stored: Any) -> Optional[str]:
    """Who wrote a guest's message, when the chat recorded it."""
    metadata = getattr(stored, "metadata", None) or {}
    for key in ("guest_name", "author_label", "author"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:MAX_GUEST_NAME]
    return None


def _is_internal(stored: Any) -> bool:
    """A message that must never reach a public project page."""
    metadata = getattr(stored, "metadata", None) or {}
    if metadata.get("kind") in {"tool_result", "system", "service"}:
        return True
    if metadata.get("internal") or metadata.get("hidden"):
        return True
    content = getattr(stored, "content", "")
    return isinstance(content, str) and content.startswith("Tool result of ")


def build_public_project_chat_snapshot(
    space: Any, context_id: str, share_token: str
) -> Optional[Dict[str, Any]]:
    """One chat of a project as the public page may show it, or None.

    Only what a reader of the chat saw: the user's messages (a guest's with
    its author's name) and the assistant's answers. Raw tool results, internal
    system entries, the model's private trace and the interfaces' values stay
    behind. A link to a file of the project is rewritten to this share's public
    path; a link into the owner's personal ``/user`` is cut out.
    """
    if not isinstance(share_token, str) or not TOKEN.match(share_token):
        raise ProjectShareError("A valid share token is required")
    if not isinstance(context_id, str) or not context_id:
        return None
    from web_chat.trace import is_tool_result
    from web_chat.files.views import conversation_title, serialize_message
    from core.interruption import is_legacy_project_context_seed

    conversations = getattr(space, "conversations", None)
    view = conversations.conversation_view(context_id) if conversations is not None else None
    if view is None:
        return None
    messages: List[Dict[str, Any]] = []
    for stored in view.get("messages") or ():
        if is_tool_result(stored) or _is_internal(stored) or is_legacy_project_context_seed(stored):
            continue
        record = serialize_message(stored)
        if record.get("role") not in {"user", "assistant"}:
            continue
        if record.get("kind") == "compaction":
            continue
        text = record.get("content")
        text = _rewrite_links(text if isinstance(text, str) else str(text or ""), share_token)
        images = [
            url
            for url in (record.get("images") or ())
            if isinstance(url, str) and not url.startswith("/user")
        ]
        if not text and not images:
            continue
        public: Dict[str, Any] = {
            "id": record.get("id"),
            "role": record["role"],
            "content": text,
            "timestamp": record.get("timestamp"),
            "kind": record.get("kind"),
            "images": images,
            # A copy is not a branchable conversation: no versions, no restore.
            "versions": None,
            "checkpoint": None,
            "interruption": None,
        }
        author = _author_of(stored) if record["role"] == "user" else None
        if author:
            public["author"] = author
            public["guest"] = True
        messages.append(public)
    metadata = view.get("metadata") or {}
    return {
        "version": 1,
        "context_id": context_id,
        "title": conversation_title(view),
        "project_id": metadata.get("project_id") or None,
        "share_token": share_token,
        "files_base": f"/api/public/projects/{share_token}/files",
        "created_at": view.get("created_at") or (messages[0]["timestamp"] if messages else ""),
        "updated_at": view.get("updated_at") or "",
        "message_count": len(messages),
        "messages": messages,
    }


def project_conversation_ids(
    space: Any, project_id: str, include_subprojects: bool = False
) -> List[str]:
    """The ids of the chats of *project_id*, and of its subprojects if asked.

    Ordered as the rail lists them (newest first), and never including a chat
    of another project.
    """
    wanted = {project_id}
    if include_subprojects:
        store = getattr(space, "project_store", None)
        try:
            projects = store.list() if store is not None else []
        except Exception:  # a damaged store must not take the share down
            projects = []
        children: Dict[Optional[str], List[str]] = {}
        for project in projects:
            children.setdefault(project.parent_id, []).append(project.id)
        queue = [project_id]
        while queue:
            current = queue.pop()
            for child in children.get(current, ()):
                if child not in wanted:
                    wanted.add(child)
                    queue.append(child)
    grouped = _conversations_by_project(space)
    return [context_id for known, ids in grouped.items() if known in wanted for context_id in ids]


def _conversations_by_project(space: Any) -> Dict[Optional[str], List[str]]:
    grouper = getattr(space, "conversations_by_project", None)
    if callable(grouper):
        try:
            return grouper()
        except Exception as exc:  # fall through to the catalog rows
            logger.warning("conversations_by_project failed: %s", type(exc).__name__)
    grouped: Dict[Optional[str], List[str]] = {}
    conversations = getattr(space, "conversations", None)
    rows = conversations.conversation_rows() if conversations is not None else []
    for row in rows:
        project_id = (row.get("metadata") or {}).get("project_id") or None
        grouped.setdefault(project_id, []).append(row["id"])
    return grouped


def build_public_project_snapshot(space: Any, share: ProjectShare) -> Dict[str, Any]:
    """The whole published project: its details and its chats, sanitized.

    The project's own description and notes are the owner's text and may name
    the plan; only the files link and the chats leave here, each chat through
    :func:`build_public_project_chat_snapshot`.
    """
    chats = []
    for context_id in project_conversation_ids(space, share.project_id, share.include_subprojects):
        snapshot = build_public_project_chat_snapshot(space, context_id, share.token)
        if snapshot is not None:
            chats.append(snapshot)
    return {
        "version": 1,
        "token": share.token,
        "project_id": share.project_id,
        "title": share.title or "Project",
        "description": share.description,
        "mode": share.mode,
        "allow_uploads": share.allow_uploads,
        "allow_guest_chat": share.allow_guest_chat,
        "include_subprojects": share.include_subprojects,
        "max_file_mb": share.max_file_mb,
        "quota_mb": share.quota_mb,
        "files_base": share.files_base,
        "guests": [guest.public() for guest in share.guests.values()],
        "chat_count": len(chats),
        "chats": chats,
    }


def open_project_share_store(
    directory: Path,
    *,
    attempts: Optional[AttemptLimiter] = None,
    protected: Optional[bool] = None,
    keyring: Any = None,
    key_provider: Any = None,
    secrets_path: Optional[Path] = None,
) -> ProjectShareStore:
    """Узкий совместимый адаптер для будущей интеграции маршрутов.

    Заменяет ``ProjectShareStore(shares_dir)`` без изменения публичного API:
    режим берётся из аргумента или ``GRID_SHARES_PROTECTED`` (1/true/yes/on),
    по умолчанию остаётся legacy-режим, поэтому живой public project API
    продолжает работать без правок ``server.py``/``project_share_api.py``.
    """
    if protected is None:
        flag = os.environ.get("GRID_SHARES_PROTECTED", "").strip().lower()
        protected = flag in {"1", "true", "yes", "on"}
    return ProjectShareStore(
        directory,
        attempts=attempts,
        protected=protected,
        keyring=keyring,
        key_provider=key_provider,
        secrets_path=secrets_path,
    )
