"""Published chats: a snapshot a link opens, and nothing else.

A shared chat is a copy, made when its owner publishes it. The copy holds the
title and the messages - never the live ``ContextManager`` - so a link cannot
be continued, cannot reach an agent, the workspace or the tools, and shows
exactly what was shared even after the chat goes on. Re-sharing updates the
copy deliberately (``refresh``); stopping the share removes the file, and the
link answers 404 from then on.

Each share is one JSON file named by its token in the server's shares
directory. ``token`` is 32 random bytes in URL-safe base64: long enough that a
link cannot be guessed, and the only thing a public request presents.

Защищённый режим (``protected=True``) — opt-in для последующей интеграции:
- публичный файл называется ``SHA-256(token).json`` и не содержит token
  ни в имени, ни в теле; payload — конверт GRC2 под ключом, выведенном из
  token через HKDF (token остаётся capability-ссылкой);
- владельческий индекс (``_index/<SHA-256(user_id)>.g2``) зашифрован GRC2
  через ``EnvelopeCodec``/``Keyring`` (DEK обёрнут per-user KEK из ROOT),
  поэтому find/state/revoke/remove_contexts не читают открытый текст;
- legacy-файлы ``<token>.json`` мигрируются при открытии хранилища;
- events/tool payloads по умолчанию вырезаются из публикуемого документа.

Легаси-режим (по умолчанию) сохранён без изменений API и формата файлов.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.crypto import (
    CryptoError,
    EnvelopeCodec,
    Keyring,
    KeyProvider,
    SCOPE_STORE,
    StoreType,
    decode_text,
    encode_text,
    open_envelope,
    parse_header,
    resolve_key_provider,
    seal_envelope,
)

logger = logging.getLogger("grid.web_chat.shares")

#: A token as it may appear in a path: URL-safe base64, never a path segment.
TOKEN = re.compile(r"^[A-Za-z0-9_-]{24,64}$")

#: A share file this store owns; anything else in the directory is left alone.
SHARE_FILE = re.compile(r"^[A-Za-z0-9_-]{24,64}\.json$")

#: Имя защищённого публичного файла: SHA-256(token) в hex.
PROTECTED_FILE = re.compile(r"^[0-9a-f]{64}\.json$")
#: Имя зашифрованного владельческого индекса.
INDEX_FILE = re.compile(r"^[0-9a-f]{64}\.g2$")

PROTECTED_VERSION = 2
PROTECTED_FORMAT = "grc2"

#: Привязка публичного конверта GRC2: token нигде не хранится открыто.
_SHARE_BINDING_USER = "share"
_TOKEN_SALT = b"grid:shares:v2"
_TOKEN_INFO = b"share-payload"

#: Ключи, которые не должны попадать в публикацию по умолчанию
#: (события, приватный trace/шаги, tool payloads, значения интерфейсов).
_DROP_KEYS = frozenset(
    {
        "events",
        "trace",
        "trace_events",
        "tool_calls",
        "tool_call",
        "tool_results",
        "tool_result",
        "steps",
        "ui",
        "origin",
    }
)


class ShareError(Exception):
    """A share could not be made or read; the message is for the user."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _token_hash(token: str) -> str:
    """SHA-256(token) в hex: имя публичного файла и scope_id GRC2."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token_dek(token: str) -> bytes:
    """DEK публичного payload из token (capability-ссылка) через HKDF-SHA256."""
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_TOKEN_SALT,
        info=_TOKEN_INFO,
    ).derive(token.encode("ascii"))


def _atomic_write_text(path: Path, text: str, error_message: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise ShareError(error_message) from exc


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key in _DROP_KEYS:
                continue
            cleaned[key] = _sanitize_value(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value


def sanitize_share_document(document: dict[str, Any], *, include_events: bool = False) -> dict[str, Any]:
    """Копия публикуемого документа без events/tool payloads по умолчанию."""
    if not isinstance(document, dict):
        return document
    if include_events:
        return copy.deepcopy(document)
    sanitized = _sanitize_value(document)
    messages = sanitized.get("messages")
    if isinstance(messages, list):
        kept = [
            entry
            for entry in messages
            if not (
                isinstance(entry, dict)
                and (entry.get("role") == "tool" or entry.get("kind") == "tool_result")
            )
        ]
        sanitized["messages"] = kept
        if isinstance(sanitized.get("message_count"), int):
            sanitized["message_count"] = len(kept)
    return sanitized


class _ProtectedShares:
    """Общий защищённый слой: GRC2-payload по token и владельческий индекс.

    Используется и ``ShareStore`` (чаты), и ``ProjectShareStore`` (проекты),
    чтобы оба хранилища применяли одну и ту же схему без нового формата.
    """

    def __init__(
        self,
        *,
        index_dir: Path,
        index_scope: str,
        fallback_keyring_path: Path,
        keyring: Optional[Keyring] = None,
        key_provider: Optional[KeyProvider] = None,
        secrets_path: Optional[Path] = None,
    ) -> None:
        self.index_dir = Path(index_dir)
        self.index_scope = index_scope
        self._owns_keyring = False
        if keyring is not None:
            provider = getattr(keyring, "provider", None)
            if provider is not None and not provider.available:
                raise ShareError("Protected shares need a root key.")
            self.keyring = keyring
        else:
            secrets = Path(secrets_path) if secrets_path is not None else fallback_keyring_path.parent / "secrets.key"
            provider = key_provider or resolve_key_provider(
                environ=os.environ, secrets_path=secrets, create_file=False
            )
            if not provider.available:
                raise ShareError("Protected shares need a root key.")
            self.keyring = Keyring(fallback_keyring_path, provider)
            self._owns_keyring = True
        try:
            self.index_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ShareError("The share index directory cannot be created.") from exc

    def close(self) -> None:
        if self._owns_keyring:
            try:
                self.keyring.close()
            except Exception:  # noqa: BLE001 - закрытие не должно ронять сервер
                pass
            self._owns_keyring = False

    # -- публичный файл по token ----------------------------------------
    @staticmethod
    def public_path(directory: Path, token: str) -> Path:
        return Path(directory) / f"{_token_hash(token)}.json"

    def _next_rev(self, path: Path) -> int:
        """Следующий rev по уже записанному заголовку GRC2 (иначе 1)."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return 1
            blob = decode_text(str(data.get("payload") or ""))
            return parse_header(blob)[0].rev + 1
        except Exception:  # noqa: BLE001 - повреждённый старый файл не мешает перезаписи
            return 1

    def write_public(self, token: str, path: Path, plaintext: bytes) -> None:
        """Зашифровать payload в GRC2 и атомарно записать wrapper JSON."""
        digest = _token_hash(token)
        rev = self._next_rev(path)
        try:
            blob = seal_envelope(
                _token_dek(token),
                store_type=StoreType.SHARES,
                user_id=_SHARE_BINDING_USER,
                scope_id=digest,
                record_id=None,
                field=None,
                epoch=1,
                rev=rev,
                plaintext=plaintext,
            )
            wrapper = json.dumps(
                {
                    "version": PROTECTED_VERSION,
                    "format": PROTECTED_FORMAT,
                    "payload": encode_text(blob),
                },
                ensure_ascii=False,
            )
        except CryptoError as exc:
            raise ShareError("The shared link could not be saved.") from exc
        _atomic_write_text(path, wrapper, "The shared link could not be saved.")

    def open_public(self, token: str, path: Path) -> Optional[bytes]:
        """Расшифровать публичный payload по token; None для чужого/битого файла."""
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(data, dict)
                or data.get("version") != PROTECTED_VERSION
                or data.get("format") != PROTECTED_FORMAT
            ):
                return None
            blob = decode_text(str(data.get("payload") or ""))
            return open_envelope(
                _token_dek(token),
                blob,
                store_type=StoreType.SHARES,
                user_id=_SHARE_BINDING_USER,
                scope_id=_token_hash(token),
                record_id=None,
                field=None,
            )
        except Exception:  # noqa: BLE001 - неизвестный/повреждённый файл = None
            return None

    # -- владельческий индекс под K_user ---------------------------------
    def _index_path(self, user_id: str) -> Path:
        digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
        return self.index_dir / f"{digest}.g2"

    def _index_files(self) -> Iterator[Path]:
        try:
            entries = list(self.index_dir.iterdir())
        except OSError:
            return iter(())
        return (entry for entry in entries if entry.is_file() and INDEX_FILE.match(entry.name))

    def _seal_index(self, user_id: str, entries: list[dict[str, Any]]) -> None:
        path = self._index_path(user_id)
        rev = 1
        if path.exists():
            try:
                rev = parse_header(decode_text(path.read_text(encoding="utf-8")))[0].rev + 1
            except Exception:  # noqa: BLE001 - повреждённый индекс перезапишется с rev=1
                rev = 1
        payload = json.dumps(
            {"version": PROTECTED_VERSION, "entries": entries}, ensure_ascii=False
        ).encode("utf-8")
        try:
            codec = EnvelopeCodec(self.keyring, user_id=user_id, scope=SCOPE_STORE)
            text = codec.seal_text(
                store_type=StoreType.SHARES,
                scope_id=self.index_scope,
                record_id=None,
                field=None,
                plaintext=payload,
                rev=rev,
            )
        except CryptoError as exc:
            raise ShareError("The share index could not be saved.") from exc
        _atomic_write_text(path, text, "The share index could not be saved.")

    def read_index(self, user_id: str) -> list[dict[str, Any]]:
        """Прочитать и расшифровать индекс владельца; ошибка — fail-closed."""
        path = self._index_path(user_id)
        if not path.exists():
            return []
        try:
            text = path.read_text(encoding="utf-8")
            blob = decode_text(text)
            header = parse_header(blob)[0]
            if header.user_id != user_id:
                raise ShareError("The share index does not belong to this owner.")
            codec = EnvelopeCodec(self.keyring, user_id=user_id, scope=SCOPE_STORE)
            raw = codec.open_text(
                text,
                store_type=StoreType.SHARES,
                scope_id=self.index_scope,
                record_id=None,
                field=None,
            )
            data = json.loads(raw.decode("utf-8"))
        except ShareError:
            raise
        except Exception as exc:  # noqa: BLE001 - любое расхождение = отказ
            raise ShareError("The share index could not be read.") from exc
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ShareError("The share index is damaged.")
        return [entry for entry in entries if isinstance(entry, dict)]

    def write_index(self, user_id: str, entries: list[dict[str, Any]]) -> None:
        self._seal_index(user_id, entries)

    def read_index_file(self, path: Path) -> Optional[tuple[str, list[dict[str, Any]]]]:
        """Прочитать индекс по файлу (user_id берётся из заголовка GRC2)."""
        try:
            text = path.read_text(encoding="utf-8")
            blob = decode_text(text)
            header = parse_header(blob)[0]
            user_id = header.user_id
            codec = EnvelopeCodec(self.keyring, user_id=user_id, scope=SCOPE_STORE)
            raw = codec.open_text(
                text,
                store_type=StoreType.SHARES,
                scope_id=self.index_scope,
                record_id=None,
                field=None,
            )
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001 - чужой/битый индекс пропускается при листинге
            return None
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return None
        return user_id, [entry for entry in entries if isinstance(entry, dict)]

    def all_entries(self) -> Iterator[tuple[str, dict[str, Any]]]:
        for path in self._index_files():
            loaded = self.read_index_file(path)
            if loaded is None:
                logger.warning("Skipping an unreadable share index: %s", path.name)
                continue
            user_id, entries = loaded
            for entry in entries:
                yield user_id, entry

    def upsert_entry(self, user_id: str, key_name: str, key_value: Any, entry: dict[str, Any]) -> None:
        entries = self.read_index(user_id)
        replaced = False
        updated: list[dict[str, Any]] = []
        for existing in entries:
            if existing.get(key_name) == key_value:
                if not replaced:
                    updated.append(entry)
                    replaced = True
                continue
            updated.append(existing)
        if not replaced:
            updated.append(entry)
        self.write_index(user_id, updated)

    def remove_entry(self, user_id: str, key_name: str, key_value: Any) -> Optional[dict[str, Any]]:
        entries = self.read_index(user_id)
        removed: Optional[dict[str, Any]] = None
        remaining: list[dict[str, Any]] = []
        for existing in entries:
            if removed is None and existing.get(key_name) == key_value:
                removed = existing
                continue
            remaining.append(existing)
        if removed is None:
            return None
        self.write_index(user_id, remaining)
        return removed


@dataclass(frozen=True)
class Share:
    token: str
    user_id: str
    context_id: str
    created_at: str
    updated_at: str
    document: dict[str, Any]

    @property
    def path(self) -> str:
        return f"/s/{self.token}"

    def public(self) -> dict[str, Any]:
        """The owner's view of their share: where it is and when it was made."""
        return {
            "shared": True,
            "token": self.token,
            "path": self.path,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "title": self.document.get("title") or "Chat",
            "message_count": len(self.document.get("messages") or ()),
        }


def _read(path: Path) -> Optional[Share]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token = str(data.get("token") or path.stem)
    if not TOKEN.match(token):
        return None
    document = data.get("document")
    if not isinstance(document, dict):
        return None
    return Share(
        token=token,
        user_id=str(data.get("user_id") or ""),
        context_id=str(data.get("context_id") or ""),
        created_at=str(data.get("created_at") or ""),
        updated_at=str(data.get("updated_at") or ""),
        document=document,
    )


class ShareStore:
    """The server's published chats, one file per link."""

    def __init__(
        self,
        directory: Path,
        *,
        protected: bool = False,
        keyring: Optional[Keyring] = None,
        key_provider: Optional[KeyProvider] = None,
        secrets_path: Optional[Path] = None,
        include_events: bool = False,
    ) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._protected = bool(protected)
        self._include_events = bool(include_events)
        self._crypto: Optional[_ProtectedShares] = None
        if self._protected:
            self._crypto = _ProtectedShares(
                index_dir=self.directory / "_index",
                index_scope="shares-index:chats",
                fallback_keyring_path=self.directory / "keys.sqlite",
                keyring=keyring,
                key_provider=key_provider,
                secrets_path=secrets_path,
            )
            self._migrate_legacy()

    def close(self) -> None:
        if self._crypto is not None:
            self._crypto.close()

    # -- legacy migration ------------------------------------------------
    def _migrate_legacy(self) -> None:
        """Перенести старые ``<token>.json`` в защищённый формат и индекс."""
        if self._crypto is None:
            return
        for path in list(self._files()):
            share = _read(path)
            if share is None:
                continue
            try:
                self._write(share)
            except ShareError:
                logger.warning("Could not migrate a legacy share: %s", path.name)
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove a migrated legacy share: %s", path.name)

    # -- reading ---------------------------------------------------------
    def _files(self) -> Iterator[Path]:
        try:
            entries = list(self.directory.iterdir())
        except OSError:
            return iter(())
        return (entry for entry in entries if entry.is_file() and SHARE_FILE.match(entry.name))

    def _read_protected_token(self, token: Any) -> Optional[Share]:
        if self._crypto is None or not isinstance(token, str) or not TOKEN.match(token):
            return None
        path = self._crypto.public_path(self.directory, token)
        raw = self._crypto.open_public(token, path)
        if raw is None:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        document = data.get("document")
        if not isinstance(document, dict):
            return None
        return Share(
            token=token,
            user_id=str(data.get("user_id") or ""),
            context_id=str(data.get("context_id") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            document=document,
        )

    def shares(self) -> list[Share]:
        if self._protected and self._crypto is not None:
            found = []
            for _user_id, entry in self._crypto.all_entries():
                share = self._read_protected_token(entry.get("token"))
                if share is not None:
                    found.append(share)
            found.sort(key=lambda share: share.updated_at, reverse=True)
            return found
        found = [share for share in map(_read, self._files()) if share is not None]
        found.sort(key=lambda share: share.updated_at, reverse=True)
        return found

    def get(self, token: str) -> Optional[Share]:
        """The share a public link names, or None for an unknown or revoked one."""
        if not isinstance(token, str) or not TOKEN.match(token):
            return None
        if self._protected:
            return self._read_protected_token(token)
        return _read(self.directory / f"{token}.json")

    def find(self, user_id: str, context_id: str) -> Optional[Share]:
        if self._protected and self._crypto is not None:
            for entry in self._crypto.read_index(user_id):
                if entry.get("context_id") != context_id:
                    continue
                share = self._read_protected_token(entry.get("token"))
                if share is not None:
                    return share
            return None
        for share in self.shares():
            if share.user_id == user_id and share.context_id == context_id:
                return share
        return None

    def state(self, user_id: str, context_id: str) -> dict[str, Any]:
        share = self.find(user_id, context_id)
        return share.public() if share is not None else {"shared": False}

    # -- writing ---------------------------------------------------------
    def publish(
        self, user_id: str, context_id: str, document: dict[str, Any], *, refresh: bool = False
    ) -> Share:
        """Publish *document*, or return the existing link for this chat.

        ``refresh`` rewrites a link the chat already has with the current
        messages; without it a second Publish is the same link, unchanged.
        """
        with self._lock:
            if self._protected and self._crypto is not None:
                entries = self._crypto.read_index(user_id)
                existing_entry = next(
                    (entry for entry in entries if entry.get("context_id") == context_id), None
                )
                existing_share = (
                    self._read_protected_token(existing_entry.get("token"))
                    if existing_entry is not None
                    else None
                )
                if existing_entry is not None and existing_share is not None and not refresh:
                    return existing_share
                token = (
                    str(existing_entry.get("token"))
                    if existing_entry is not None and existing_entry.get("token")
                    else secrets.token_urlsafe(24)
                )
                now = _now()
                created_at = (
                    str(existing_entry.get("created_at") or "")
                    if existing_entry is not None
                    else ""
                ) or (existing_share.created_at if existing_share is not None else "") or now
                share = Share(
                    token=token,
                    user_id=user_id,
                    context_id=context_id,
                    created_at=created_at,
                    updated_at=now,
                    document=sanitize_share_document(
                        document, include_events=self._include_events
                    ),
                )
                self._write(share)
                return share
            existing = self.find(user_id, context_id)
            if existing is not None and not refresh:
                return existing
            token = existing.token if existing is not None else secrets.token_urlsafe(24)
            now = _now()
            share = Share(
                token=token,
                user_id=user_id,
                context_id=context_id,
                created_at=existing.created_at if existing is not None else now,
                updated_at=now,
                document=document,
            )
            self._write(share)
            return share

    def _write(self, share: Share) -> None:
        if self._protected and self._crypto is not None:
            document = sanitize_share_document(share.document, include_events=self._include_events)
            payload = json.dumps(
                {
                    "version": PROTECTED_VERSION,
                    "user_id": share.user_id,
                    "context_id": share.context_id,
                    "created_at": share.created_at,
                    "updated_at": share.updated_at,
                    "document": document,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            path = self._crypto.public_path(self.directory, share.token)
            existed = path.exists()
            self._crypto.write_public(share.token, path, payload)
            entry = {
                "token": share.token,
                "context_id": share.context_id,
                "created_at": share.created_at,
                "updated_at": share.updated_at,
                "title": document.get("title") or "Chat",
                "message_count": len(document.get("messages") or ()),
            }
            try:
                self._crypto.upsert_entry(
                    share.user_id, "context_id", share.context_id, entry
                )
            except ShareError:
                if not existed:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
            return
        payload = {
            "version": 1,
            "token": share.token,
            "user_id": share.user_id,
            "context_id": share.context_id,
            "created_at": share.created_at,
            "updated_at": share.updated_at,
            "document": share.document,
        }
        target = self.directory / f"{share.token}.json"
        temporary = target.with_name(f".{share.token}.{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(temporary, target)
        except OSError as exc:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise ShareError("The shared link could not be saved.") from exc

    def revoke(self, user_id: str, context_id: str) -> bool:
        """Stop sharing this chat. True when a link existed."""
        with self._lock:
            if self._protected and self._crypto is not None:
                entries = self._crypto.read_index(user_id)
                entry = next(
                    (item for item in entries if item.get("context_id") == context_id), None
                )
                if entry is None:
                    return False
                token = str(entry.get("token") or "")
                if token:
                    path = self._crypto.public_path(self.directory, token)
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        raise ShareError("The shared link could not be removed.") from exc
                self._crypto.remove_entry(user_id, "context_id", context_id)
                return True
            share = self.find(user_id, context_id)
            if share is None:
                return False
            try:
                (self.directory / f"{share.token}.json").unlink(missing_ok=True)
            except OSError as exc:
                raise ShareError("The shared link could not be removed.") from exc
            return True

    def remove_contexts(self, user_id: str, context_ids: Any) -> int:
        """Forget every link of the chats in *context_ids*; deleted chats go too."""
        wanted = set(context_ids)
        removed = 0
        with self._lock:
            if self._protected and self._crypto is not None:
                entries = self._crypto.read_index(user_id)
                targets = [
                    item for item in entries if item.get("context_id") in wanted
                ]
                if not targets:
                    return 0
                remaining = [
                    item for item in entries if item.get("context_id") not in wanted
                ]
                failed: list[dict[str, Any]] = []
                for entry in targets:
                    token = str(entry.get("token") or "")
                    if not token:
                        removed += 1
                        continue
                    path = self._crypto.public_path(self.directory, token)
                    try:
                        path.unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        failed.append(entry)
                self._crypto.write_index(user_id, remaining + failed)
                return removed
            for share in self.shares():
                if share.user_id != user_id or share.context_id not in wanted:
                    continue
                try:
                    (self.directory / f"{share.token}.json").unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
        return removed


def open_share_store(
    directory: Path,
    *,
    protected: Optional[bool] = None,
    keyring: Optional[Keyring] = None,
    key_provider: Optional[KeyProvider] = None,
    secrets_path: Optional[Path] = None,
    include_events: bool = False,
) -> ShareStore:
    """Узкий совместимый адаптер для будущей интеграции маршрутов.

    Заменяет ``ShareStore(shares_dir)`` без изменения публичного API: режим
    берётся из аргумента или ``GRID_SHARES_PROTECTED`` (1/true/yes/on),
    по умолчанию остаётся legacy-режим.
    """
    if protected is None:
        flag = os.environ.get("GRID_SHARES_PROTECTED", "").strip().lower()
        protected = flag in {"1", "true", "yes", "on"}
    return ShareStore(
        directory,
        protected=protected,
        keyring=keyring,
        key_provider=key_provider,
        secrets_path=secrets_path,
        include_events=include_events,
    )
