"""Безопасный перенос GRC2-пространства на другой сервер/новый absolute path.

Модуль ничего не делает автоматически с production-данными: все операции
выполняются только по явно переданным путям.

Что переносится как данные (data-root пространства):
- ``keys.sqlite`` (keyring с обёрнутыми DEK) — обязательный файл;
- ``conversations/manifest.json`` — обязателен, если есть каталог разговоров;
- ``conversations/*.grc`` (GRC2-конверты) и остальные файлы пространства
  (SQLite-базы, JSON, память, сессии, поисковый индекс, workspace и т.п.).

Что НЕ переносится внутри data-архива:
- ROOT: single-user ``secrets.key`` (переносится отдельным файлом с правами
  0600) и multi-user ``GRID_SECRETS_KEY`` (передаётся отдельно через
  окружение со всеми старыми ключами). Любой файл с именем ``secrets.key``
  исключается из данных; ROOT не попадает в data-manifest.

SQLite: копирование выполняется через стандартный online backup API
(``sqlite3.Connection.backup``), а не ``cp`` основного файла/WAL. Снимок
получается консистентным даже при активном WAL-писателе; побочные файлы
``-wal``/``-shm``/``-journal`` в данные не копируются, а снимок-назначение
переводится в ``journal_mode=DELETE`` и проверяется ``integrity_check``.

Absolute paths: AAD конверта GRC2 не содержит файловых путей (он привязан к
``user_id``/``scope_id``/``record_id``/``field`` и т.п.), поэтому смена
абсолютного пути корня не делает чат нечитаемым. Preflight/verify при этом
аудируют абсолютные пути в метаданных (``workspace``,
``execution_workdir``, ``execution_workdirs``) и показывают их в отчёте.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import urllib.parse
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from core.conversation.conversation_catalog import ContextCatalog
from core.conversation.conversation_store import StoreError, unpack_grc2

from .codec import EnvelopeCodec
from .errors import CryptoError
from .keyprovider import (
    SECRETS_KEY_ENV,
    EnvKeyProvider,
    FileKeyProvider,
    KeyProvider,
    root_fingerprint,
)
from .keyring import STATE_DESTROYED, Keyring

MODE_SINGLE_USER = "single-user"
MODE_MULTI_USER = "multi-user"
VALID_MODES = (MODE_SINGLE_USER, MODE_MULTI_USER)

MANIFEST_FORMAT = "grid-space-transfer"
MANIFEST_VERSION = 1

KEYRING_NAME = "keys.sqlite"
CONVERSATIONS_DIR = "conversations"
CONVERSATIONS_MANIFEST = "manifest.json"
LEGACY_CONVERSATIONS_FILE = "conversations.json"
ROOT_FILE_NAME = "secrets.key"

SQLITE_HEADER = b"SQLite format 3\x00"
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

_CHUNK = 1024 * 1024
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_PATH_KEYS = ("workspace", "execution_workdir", "working_directory", "cwd")


class TransferError(CryptoError):
    """Базовая ошибка preflight/transfer/verify."""

    code = "transfer_error"


class TransferUsageError(TransferError):
    """Некорректные аргументы/пути вызова."""

    code = "transfer_usage_error"


class TransferRootUnavailable(TransferError):
    """Нет ROOT-материала (ключа/файла) — fail-closed."""

    code = "transfer_root_unavailable"


class TransferPreflightError(TransferError):
    """Проверка источника перед переносом не пройдена."""

    code = "transfer_preflight_failed"


class TransferVerifyError(TransferError):
    """Проверка перенесённых данных/ключей не пройдена."""

    code = "transfer_verify_failed"


class TransferBackupError(TransferError):
    """Ошибка консистентного SQLite-снимка/копирования."""

    code = "transfer_backup_error"


@dataclass(frozen=True)
class AbsolutePathRef:
    """Абсолютный путь, найденный в расшифрованных метаданных."""

    context_id: str
    field: str
    value: str
    relative_to_source: Optional[str] = None
    suggested_target: Optional[str] = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class PreflightReport:
    """Результат безопасной проверки источника."""

    source_root: str
    target_root: Optional[str]
    mode: str
    user_id: str
    root_source: str
    root_key_count: int
    root_fingerprints: List[str]
    keyring_entries: int
    keyring_active: int
    keyring_retired: int
    keyring_destroyed: int
    sqlite_databases: List[str] = field(default_factory=list)
    conversation_count: int = 0
    catalog_rows: Optional[int] = None
    absolute_paths: List[dict] = field(default_factory=list)
    excluded_root_files: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return True

    def as_dict(self) -> dict:
        payload = asdict(self)
        payload["ok"] = self.ok
        return payload


@dataclass
class TransferReport:
    """Результат копирования с проверкой до публикации target-каталога."""

    source_root: str
    target_root: str
    mode: str
    user_id: str
    files_copied: int
    sqlite_copied: List[str]
    bytes_copied: int
    root_export: Optional[str]
    manifest_path: str
    excluded: List[str]
    absolute_paths: List[dict] = field(default_factory=list)
    verified: bool = True

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class VerifyReport:
    """Результат проверки перенесённого пространства."""

    target_root: str
    mode: str
    user_id: str
    manifest_path: str
    manifest_verified: int
    sqlite_verified: List[str]
    chats_read: int
    catalog_rows: Optional[int]
    keyring_entries: int
    keyring_active: int
    keyring_retired: int
    keyring_destroyed: int
    root_key_count: int
    absolute_paths: List[dict] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return True

    def as_dict(self) -> dict:
        payload = asdict(self)
        payload["ok"] = self.ok
        return payload


# ---------------------------------------------------------------------------
# Файловые/путевые помощники
# ---------------------------------------------------------------------------
def _resolve_dir(path: Path, *, what: str) -> Path:
    raw = Path(path)
    if raw.is_symlink():
        raise TransferUsageError(f"{what} must not be a symlink")
    if not raw.exists():
        raise TransferUsageError(f"{what} does not exist")
    if not raw.is_dir():
        raise TransferUsageError(f"{what} is not a directory")
    return raw.resolve()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_target_absent(source: Path, target: Path) -> Path:
    raw = Path(target)
    if raw.is_symlink():
        raise TransferUsageError("target must not be a symlink")
    if raw.exists():
        raise TransferUsageError("target already exists; choose a new empty path")
    resolved = raw.resolve()
    if resolved == source or _is_within(resolved, source) or _is_within(source, resolved):
        raise TransferUsageError("source and target must not overlap")
    return resolved


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _copy_regular_file(source: Path, destination: Path) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    mode = stat.S_IMODE(source.stat().st_mode)
    with source.open("rb") as src, destination.open("xb") as dst:
        while True:
            chunk = src.read(_CHUNK)
            if not chunk:
                break
            dst.write(chunk)
            total += len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    os.chmod(destination, mode)
    return total


def _is_sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except OSError:
        return False


def _sqlite_sidecar_base(path: Path) -> Optional[Path]:
    name = path.name
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return path.with_name(name[: -len(suffix)])
    return None


def _walk_data_files(root: Path) -> Tuple[List[Path], List[Path], List[str]]:
    """Обойти дерево без следования symlink.

    Возвращает ``(обычные файлы, sqlite-файлы, исключённые root-файлы)``.
    Symlink где-либо в дереве — ошибка fail-closed (не следуем и не теряем
    данные молча). ROOT-файлы ``secrets.key`` и SQLite-сайдкары не входят в
    набор данных.
    """
    regular: List[Path] = []
    databases: List[Path] = []
    excluded_root: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in list(dirnames):
            candidate = base / name
            if candidate.is_symlink():
                raise TransferPreflightError(f"symlink in source tree: {candidate.relative_to(root)}")
        for name in filenames:
            candidate = base / name
            relative = str(candidate.relative_to(root))
            if candidate.is_symlink():
                raise TransferPreflightError(f"symlink in source tree: {relative}")
            if name == ROOT_FILE_NAME:
                excluded_root.append(relative)
                continue
            sidecar_base = _sqlite_sidecar_base(candidate)
            if sidecar_base is not None and _is_sqlite_file(sidecar_base):
                # WAL/SHM/journal не копируем: для SQLite снимается
                # консистентный online snapshot.
                continue
            if _is_sqlite_file(candidate):
                databases.append(candidate)
            else:
                regular.append(candidate)
    regular.sort()
    databases.sort()
    excluded_root.sort()
    return regular, databases, excluded_root


def _source_state(root: Path) -> Dict[str, Tuple[int, int, str]]:
    """Снять контрольное состояние всех файлов источника, включая WAL.

    Перенос допускает чтение живых SQLite через online backup, но публикует
    target только если за время операции в пространстве не было записей.
    Иначе разные файлы могли бы представлять разные моменты времени.
    """
    state: Dict[str, Tuple[int, int, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in list(dirnames):
            candidate = base / name
            if candidate.is_symlink():
                raise TransferPreflightError(
                    f"symlink in source tree: {candidate.relative_to(root)}"
                )
        for name in filenames:
            candidate = base / name
            if candidate.is_symlink():
                raise TransferPreflightError(
                    f"symlink in source tree: {candidate.relative_to(root)}"
                )
            sidecar_base = _sqlite_sidecar_base(candidate)
            if sidecar_base is not None and _is_sqlite_file(sidecar_base):
                # Физические WAL/SHM могут измениться при checkpoint/read-only
                # соединении без изменения логического содержимого БД.
                continue
            info = candidate.stat()
            if _is_sqlite_file(candidate):
                # Для SQLite сравниваем логические online-снимки, а не байты
                # main/WAL: checkpoint сам по себе не является записью данных.
                with tempfile.TemporaryDirectory(prefix="grid-transfer-state-") as workdir:
                    snapshot = Path(workdir) / "snapshot.sqlite"
                    snapshot_sqlite(candidate, snapshot)
                    state[candidate.relative_to(root).as_posix()] = (
                        snapshot.stat().st_size,
                        0,
                        _sha256_file(snapshot),
                    )
                continue
            state[candidate.relative_to(root).as_posix()] = (
                info.st_size,
                info.st_mtime_ns,
                _sha256_file(candidate),
            )
    return state


# ---------------------------------------------------------------------------
# ROOT-провайдер
# ---------------------------------------------------------------------------
@dataclass
class _RootContext:
    provider: KeyProvider
    source_label: str
    key_count: int
    fingerprints: List[str]
    root_file: Optional[Path] = None


def _root_fingerprints(provider: KeyProvider) -> List[str]:
    try:
        keys = provider.root_keys()
    except CryptoError as exc:
        raise TransferRootUnavailable("root key is unavailable") from exc
    return [root_fingerprint(key).hex() for key in keys]


def _root_provider(
    mode: str,
    *,
    space_root: Path,
    root_file: Optional[Path],
    environ: Optional[Mapping[str, str]],
) -> _RootContext:
    if mode not in VALID_MODES:
        raise TransferUsageError(f"mode must be one of {VALID_MODES}")
    if mode == MODE_SINGLE_USER:
        if root_file is None:
            root_file = space_root / ROOT_FILE_NAME
        path = Path(root_file)
        if path.is_symlink():
            raise TransferPreflightError("root key file must not be a symlink")
        if not path.is_file():
            raise TransferRootUnavailable(f"root key file is missing: {path}")
        if os.name == "posix":
            mode_bits = stat.S_IMODE(path.stat().st_mode)
            if mode_bits & 0o077:
                raise TransferPreflightError(
                    "insecure root key file permissions: group/other bits are forbidden (expected 0600)"
                )
        provider: KeyProvider = FileKeyProvider(path)
        label = f"file:{path}"
    else:
        if root_file is not None:
            raise TransferUsageError("root_file is only valid for single-user mode")
        env = os.environ if environ is None else environ
        if not str(env.get(SECRETS_KEY_ENV, "")).strip():
            raise TransferRootUnavailable(f"{SECRETS_KEY_ENV} is not set")
        provider = EnvKeyProvider(env)
        label = f"env:{SECRETS_KEY_ENV}"
    if not provider.available:
        raise TransferRootUnavailable("root key is unavailable")
    fingerprints = _root_fingerprints(provider)
    return _RootContext(
        provider=provider,
        source_label=label,
        key_count=len(fingerprints),
        fingerprints=fingerprints,
        root_file=Path(root_file) if (mode == MODE_SINGLE_USER and root_file is not None) else None,
    )


# ---------------------------------------------------------------------------
# SQLite online backup
# ---------------------------------------------------------------------------
def _remove_sidecars(path: Path) -> None:
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        with contextlib.suppress(OSError):
            Path(str(path) + suffix).unlink()


def _open_source_connection(source: Path, timeout: float) -> sqlite3.Connection:
    quoted = urllib.parse.quote(str(source.resolve()), safe="/")
    try:
        conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=timeout)
        conn.execute("PRAGMA query_only=ON")
        # Проба чтения: на WAL без доступного -shm часть сборок SQLite
        # откажет уже здесь — тогда откроем обычное соединение только для чтения.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.Error:
        with contextlib.suppress(Exception):
            conn.close()  # type: ignore[possibly-undefined]
        conn = sqlite3.connect(str(source), timeout=timeout)
        conn.execute("PRAGMA query_only=ON")
        return conn


def snapshot_sqlite(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    timeout: float = 30.0,
    integrity: bool = True,
) -> None:
    """Сделать консистентный online-снимок SQLite в *destination*.

    Использует ``sqlite3.Connection.backup`` (включает закоммиченные данные
    из WAL), не копирует ``-wal``/``-shm`` и не изменяет исходную БД
    (соединение с источником работает в режиме только чтения). Снимок
    переводится в ``journal_mode=DELETE``, чтобы он был самодостаточным
    файлом без побочных файлов; при ``integrity=True`` выполняется
    ``PRAGMA integrity_check``.
    """
    src = Path(source)
    dst = Path(destination)
    if src.is_symlink():
        raise TransferBackupError("sqlite source must not be a symlink")
    if not src.is_file():
        raise TransferBackupError(f"sqlite source is missing: {src}")
    if not _is_sqlite_file(src):
        raise TransferBackupError(f"not a sqlite database: {src.name}")
    if dst.exists():
        raise TransferBackupError(f"snapshot destination already exists: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn: Optional[sqlite3.Connection] = None
    dst_conn: Optional[sqlite3.Connection] = None
    try:
        src_conn = _open_source_connection(src, timeout)
        dst_conn = sqlite3.connect(str(dst), isolation_level=None, timeout=timeout)
        src_conn.backup(dst_conn)
        # Снимок самодостаточен и без WAL-сайдкаров.
        dst_conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        dst_conn.close()
        dst_conn = None
        _remove_sidecars(dst)
        os.chmod(dst, 0o600)
        if integrity:
            check = sqlite3.connect(f"file:{urllib.parse.quote(str(dst.resolve()), safe='/')}?mode=ro", uri=True)
            try:
                row = check.execute("PRAGMA integrity_check").fetchone()
            finally:
                check.close()
            if not row or str(row[0]).lower() != "ok":
                raise TransferBackupError(f"sqlite integrity_check failed for {src.name}")
        descriptor = os.open(dst, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except TransferError:
        with contextlib.suppress(OSError):
            dst.unlink()
        _remove_sidecars(dst)
        raise
    except (sqlite3.Error, OSError) as exc:
        with contextlib.suppress(OSError):
            dst.unlink()
        _remove_sidecars(dst)
        raise TransferBackupError(f"sqlite online backup failed for {src.name}") from exc
    finally:
        if dst_conn is not None:
            with contextlib.suppress(Exception):
                dst_conn.close()
        if src_conn is not None:
            with contextlib.suppress(Exception):
                src_conn.close()


# ---------------------------------------------------------------------------
# Расшифровка/проверка содержимого через существующие адаптеры
# ---------------------------------------------------------------------------
def _is_sqlite_database_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and _is_sqlite_file(path)


def _keyring_stats_and_verify(keyring: Keyring) -> Tuple[int, int, int, int]:
    """Проверить, что все неуничтоженные записи keyring разворачиваются ROOT.

    Возвращает ``(всего, active, retired, destroyed)``. Ошибка развёртывания
    любой записи означает отсутствие/неверность старого ROOT или повреждение
    keyring — fail-closed.
    """
    try:
        records = keyring.list_keys()
    except (sqlite3.Error, CryptoError) as exc:
        raise TransferError("keyring cannot be read") from exc
    active = retired = destroyed = 0
    for record in records:
        if record.state == STATE_DESTROYED:
            destroyed += 1
            continue
        try:
            keyring.unwrap(record)
        except CryptoError as exc:
            raise TransferError(
                "root key cannot unwrap a keyring entry (missing old key or wrong ROOT)"
            ) from exc
        if record.state == "active":
            active += 1
        else:
            retired += 1
    return len(records), active, retired, destroyed


@contextlib.contextmanager
def _opened_keyring(
    root: Path,
    provider: KeyProvider,
    user_id: str,
):
    """Открыть временную копию ``keys.sqlite`` (источник не трогаем)."""
    keyring_path = root / KEYRING_NAME
    if not keyring_path.is_file() or keyring_path.is_symlink():
        raise TransferError(f"{KEYRING_NAME} is missing")
    if not _is_sqlite_file(keyring_path):
        raise TransferError(f"{KEYRING_NAME} is not a sqlite database")
    with tempfile.TemporaryDirectory(prefix="grid-transfer-keyring-") as workdir:
        copy_path = Path(workdir) / KEYRING_NAME
        snapshot_sqlite(keyring_path, copy_path)
        keyring = Keyring(copy_path, provider)
        try:
            yield keyring, EnvelopeCodec(keyring, user_id=user_id, scope="chat")
        finally:
            with contextlib.suppress(Exception):
                keyring.close()


def _is_absolute_path_value(value: str) -> bool:
    return value.startswith("/") or bool(_DRIVE_PATH_RE.match(value))


def _collect_metadata_paths(
    metadata: object,
    *,
    context_id: str,
    source_root: Path,
    target_root: Optional[Path],
    prefix: str = "",
) -> List[AbsolutePathRef]:
    found: List[AbsolutePathRef] = []
    if isinstance(metadata, dict):
        for key, value in metadata.items():
            field = f"{prefix}.{key}" if prefix else str(key)
            if key in _PATH_KEYS and isinstance(value, str) and _is_absolute_path_value(value):
                found.append(
                    _path_ref(context_id, field, value, source_root=source_root, target_root=target_root)
                )
            if key == "execution_workdirs" and isinstance(value, dict):
                for target_key, workdir in value.items():
                    if isinstance(workdir, str) and _is_absolute_path_value(workdir):
                        found.append(
                            _path_ref(
                                context_id,
                                f"{field}.{target_key}",
                                workdir,
                                source_root=source_root,
                                target_root=target_root,
                            )
                        )
            if isinstance(value, (dict, list)):
                found.extend(
                    _collect_metadata_paths(
                        value,
                        context_id=context_id,
                        source_root=source_root,
                        target_root=target_root,
                        prefix=field,
                    )
                )
    elif isinstance(metadata, list):
        for index, item in enumerate(metadata):
            if isinstance(item, (dict, list)):
                found.extend(
                    _collect_metadata_paths(
                        item,
                        context_id=context_id,
                        source_root=source_root,
                        target_root=target_root,
                        prefix=f"{prefix}[{index}]",
                    )
                )
    return found


def _path_ref(
    context_id: str,
    field: str,
    value: str,
    *,
    source_root: Path,
    target_root: Optional[Path],
) -> AbsolutePathRef:
    relative: Optional[str] = None
    suggested: Optional[str] = None
    for candidate_root in (source_root, source_root.resolve()):
        try:
            relative_path = Path(value).relative_to(candidate_root)
        except ValueError:
            continue
        relative = relative_path.as_posix()
        if target_root is not None:
            suggested = str(target_root / relative_path)
        break
    return AbsolutePathRef(
        context_id=context_id,
        field=field,
        value=value,
        relative_to_source=relative,
        suggested_target=suggested,
    )


def _read_conversations(
    root: Path,
    codec: EnvelopeCodec,
    *,
    source_root: Path,
    target_root: Optional[Path],
    collect_paths: bool = True,
) -> Tuple[int, List[AbsolutePathRef]]:
    directory = root / CONVERSATIONS_DIR
    if not directory.exists():
        return 0, []
    if directory.is_symlink() or not directory.is_dir():
        raise TransferError(f"{CONVERSATIONS_DIR} is not a directory")
    manifest_path = directory / CONVERSATIONS_MANIFEST
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise TransferError(f"{CONVERSATIONS_DIR}/{CONVERSATIONS_MANIFEST} is missing")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TransferError(f"{CONVERSATIONS_DIR}/{CONVERSATIONS_MANIFEST} is unreadable") from exc
    if not isinstance(manifest, dict):
        raise TransferError(f"{CONVERSATIONS_DIR}/{CONVERSATIONS_MANIFEST} must be a JSON object")
    references: List[AbsolutePathRef] = []
    count = 0
    for path in sorted(directory.glob("*.grc")):
        if path.is_symlink() or not path.is_file():
            raise TransferError(f"invalid conversation file: {path.name}")
        context_id = path.name[: -len(".grc")]
        blob = path.read_bytes()
        if not blob.startswith(b"GRC2"):
            raise TransferError(f"conversation {context_id} is not a GRC2 container")
        try:
            text = unpack_grc2(blob, context_id, codec)
            document = json.loads(text)
        except (CryptoError, StoreError, ValueError, OSError) as exc:
            raise TransferError(f"conversation {context_id} cannot be decrypted") from exc
        count += 1
        if collect_paths and isinstance(document, dict):
            metadata = document.get("metadata")
            if isinstance(metadata, dict):
                references.extend(
                    _collect_metadata_paths(
                        metadata,
                        context_id=context_id,
                        source_root=source_root,
                        target_root=target_root,
                    )
                )
    return count, references


def _read_catalog(
    root: Path,
    codec: EnvelopeCodec,
    *,
    source_root: Path,
    target_root: Optional[Path],
    collect_paths: bool = True,
) -> Tuple[Optional[int], List[AbsolutePathRef]]:
    catalog_path = root / "chat_index.sqlite"
    if not catalog_path.exists():
        return None, []
    if not _is_sqlite_database_file(catalog_path):
        raise TransferError("chat_index.sqlite is not a valid sqlite database")
    with tempfile.TemporaryDirectory(prefix="grid-transfer-catalog-") as workdir:
        copy_path = Path(workdir) / "chat_index.sqlite"
        snapshot_sqlite(catalog_path, copy_path)
        catalog = ContextCatalog(copy_path, codec=codec)
        try:
            rows = catalog.rows()
        except (CryptoError, sqlite3.Error) as exc:
            raise TransferError("chat catalog cannot be decrypted") from exc
        finally:
            with contextlib.suppress(Exception):
                catalog.close()
    references: List[AbsolutePathRef] = []
    if collect_paths:
        for context_id, row in rows.items():
            metadata = row.get("metadata") if isinstance(row, dict) else None
            if isinstance(metadata, dict):
                references.extend(
                    _collect_metadata_paths(
                        metadata,
                        context_id=context_id,
                        source_root=source_root,
                        target_root=target_root,
                    )
                )
    return len(rows), references


def _dedupe_paths(references: Iterable[AbsolutePathRef]) -> List[dict]:
    seen: Dict[Tuple[str, str, str], AbsolutePathRef] = {}
    for ref in references:
        seen.setdefault((ref.context_id, ref.field, ref.value), ref)
    return [ref.as_dict() for ref in seen.values()]


def _inspect_space_content(
    root: Path,
    *,
    provider: KeyProvider,
    user_id: str,
    source_root: Path,
    target_root: Optional[Path],
) -> Tuple[int, Optional[int], List[dict], Tuple[int, int, int, int]]:
    with _opened_keyring(root, provider, user_id) as (keyring, codec):
        stats = _keyring_stats_and_verify(keyring)
        conversation_count, conversation_refs = _read_conversations(
            root,
            codec,
            source_root=source_root,
            target_root=target_root,
        )
        catalog_rows, catalog_refs = _read_catalog(
            root,
            codec,
            source_root=source_root,
            target_root=target_root,
        )
    return (
        conversation_count,
        catalog_rows,
        _dedupe_paths([*conversation_refs, *catalog_refs]),
        stats,
    )


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
def _mandatory_checks(source_root: Path) -> None:
    keyring_path = source_root / KEYRING_NAME
    if not keyring_path.exists():
        raise TransferPreflightError(f"mandatory file is missing: {KEYRING_NAME}")
    if keyring_path.is_symlink() or not keyring_path.is_file():
        raise TransferPreflightError(f"{KEYRING_NAME} must be a regular file")
    if keyring_path.stat().st_size == 0:
        raise TransferPreflightError(f"{KEYRING_NAME} is empty")
    if not _is_sqlite_file(keyring_path):
        raise TransferPreflightError(f"{KEYRING_NAME} is not a sqlite database")
    conversations = source_root / CONVERSATIONS_DIR
    if conversations.exists():
        if conversations.is_symlink() or not conversations.is_dir():
            raise TransferPreflightError(f"{CONVERSATIONS_DIR} must be a directory")
        manifest = conversations / CONVERSATIONS_MANIFEST
        if not manifest.is_file() or manifest.is_symlink():
            raise TransferPreflightError(
                f"mandatory file is missing: {CONVERSATIONS_DIR}/{CONVERSATIONS_MANIFEST}"
            )
    legacy = source_root / LEGACY_CONVERSATIONS_FILE
    if legacy.exists():
        raise TransferPreflightError(
            f"legacy {LEGACY_CONVERSATIONS_FILE} must be migrated to GRC2 before transfer"
        )


def preflight_transfer(
    source_root: str | os.PathLike[str],
    *,
    mode: str,
    user_id: str,
    root_file: Optional[str | os.PathLike[str]] = None,
    target_root: Optional[str | os.PathLike[str]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> PreflightReport:
    """Проверить источник и ROOT до переноса (ничего не копирует).

    Fail-closed: обязательные файлы, права ROOT-файла, развёртывание всех
    записей keyring, расшифровка разговоров/каталога и отсутствие symlink.
    """
    if not isinstance(user_id, str) or not user_id:
        raise TransferUsageError("user_id must be a non-empty string")
    source = _resolve_dir(Path(source_root), what="source")
    destination: Optional[Path] = None
    if target_root is not None:
        destination = _validate_target_absent(source, Path(target_root))
    _mandatory_checks(source)
    root_ctx = _root_provider(
        mode,
        space_root=source,
        root_file=Path(root_file) if root_file is not None else None,
        environ=environ,
    )
    regular, databases, excluded_root = _walk_data_files(source)
    if not excluded_root and root_ctx.root_file is not None and _is_within(root_ctx.root_file.resolve(), source):
        excluded_root = [str(root_ctx.root_file.resolve().relative_to(source))]
    rel_db = [str(path.relative_to(source)) for path in databases]
    if KEYRING_NAME not in rel_db:
        raise TransferPreflightError(f"{KEYRING_NAME} must be a valid sqlite database")
    try:
        conversation_count, catalog_rows, paths, stats = _inspect_space_content(
            source,
            provider=root_ctx.provider,
            user_id=user_id,
            source_root=source,
            target_root=destination,
        )
    except TransferError as exc:
        if isinstance(exc, TransferPreflightError):
            raise
        raise TransferPreflightError(str(exc)) from exc
    keyring_entries, active, retired, destroyed = stats
    warnings: List[str] = []
    if mode == MODE_SINGLE_USER and excluded_root:
        warnings.append(
            "ROOT file excluded from data transfer; move it separately with 0600 permissions"
        )
    if mode == MODE_MULTI_USER and excluded_root:
        warnings.append(f"{ROOT_FILE_NAME} excluded from data transfer (multi-user uses {SECRETS_KEY_ENV})")
    # Неиспользуемые здесь regular нужны для единообразия обхода (проверка symlink).
    del regular
    return PreflightReport(
        source_root=str(source),
        target_root=str(destination) if destination is not None else None,
        mode=mode,
        user_id=user_id,
        root_source=root_ctx.source_label,
        root_key_count=root_ctx.key_count,
        root_fingerprints=list(root_ctx.fingerprints),
        keyring_entries=keyring_entries,
        keyring_active=active,
        keyring_retired=retired,
        keyring_destroyed=destroyed,
        sqlite_databases=rel_db,
        conversation_count=conversation_count,
        catalog_rows=catalog_rows,
        absolute_paths=paths,
        excluded_root_files=excluded_root,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Transfer
# ---------------------------------------------------------------------------
def _write_manifest(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".grid-transfer-manifest-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        _fsync_dir(path.parent)
    finally:
        with contextlib.suppress(OSError):
            if Path(temporary).exists():
                Path(temporary).unlink()


def _export_root_file(root_file: Path, root_out: Path, expected_fingerprints: Sequence[str]) -> None:
    if root_out.exists() or root_out.is_symlink():
        raise TransferUsageError("root_out already exists; refusing to overwrite")
    root_out.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".grid-root-export-", dir=root_out.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(root_file.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        exported = FileKeyProvider(Path(temporary))
        if not exported.available:
            raise TransferRootUnavailable("exported root key file is unreadable")
        exported_fp = _root_fingerprints(exported)
        if sorted(exported_fp) != sorted(expected_fingerprints):
            raise TransferError("exported root key does not match source ROOT")
        os.replace(temporary, root_out)
        os.chmod(root_out, 0o600)
        _fsync_dir(root_out.parent)
    finally:
        with contextlib.suppress(OSError):
            if Path(temporary).exists():
                Path(temporary).unlink()


def _verify_target_content(
    root: Path,
    *,
    provider: KeyProvider,
    user_id: str,
    expected_fingerprints: Sequence[str],
    source_root: Path,
) -> Tuple[int, Optional[int], List[dict], Tuple[int, int, int, int]]:
    actual_fingerprints = set(_root_fingerprints(provider))
    missing = [fp for fp in expected_fingerprints if fp not in actual_fingerprints]
    if missing:
        raise TransferVerifyError("target ROOT is missing one or more old/active root keys")
    try:
        conversation_count, catalog_rows, paths, stats = _inspect_space_content(
            root,
            provider=provider,
            user_id=user_id,
            source_root=source_root,
            target_root=root,
        )
    except TransferError as exc:
        if isinstance(exc, TransferVerifyError):
            raise
        raise TransferVerifyError(str(exc)) from exc
    return conversation_count, catalog_rows, paths, stats


def transfer_space(
    source_root: str | os.PathLike[str],
    target_root: str | os.PathLike[str],
    *,
    mode: str,
    user_id: str,
    root_file: Optional[str | os.PathLike[str]] = None,
    root_out: Optional[str | os.PathLike[str]] = None,
    manifest_path: Optional[str | os.PathLike[str]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> TransferReport:
    """Перенести data-root GRC2-пространства в новый *target_root*.

    ROOT в данные не входит. Для single-user требуется явный ``root_out``
    (отдельный файл 0600 вне target); для multi-user ``root_out`` запрещён,
    ключи задаются через ``GRID_SECRETS_KEY`` на целевом сервере.
    Копирование атомарное: данные пишутся в staging-каталог, проверяются и
    только потом переименовываются в *target_root*.
    """
    if mode not in VALID_MODES:
        raise TransferUsageError(f"mode must be one of {VALID_MODES}")
    if mode == MODE_SINGLE_USER and root_out is None:
        raise TransferUsageError("single-user transfer requires root_out (separate ROOT file)")
    if mode == MODE_MULTI_USER and root_out is not None:
        raise TransferUsageError("multi-user transfer must not export a ROOT file")
    source = _resolve_dir(Path(source_root), what="source")
    target = _validate_target_absent(source, Path(target_root))
    preflight = preflight_transfer(
        source,
        mode=mode,
        user_id=user_id,
        root_file=root_file,
        target_root=target,
        environ=environ,
    )
    root_ctx = _root_provider(
        mode,
        space_root=source,
        root_file=Path(root_file) if root_file is not None else None,
        environ=environ,
    )
    if manifest_path is None:
        manifest = target.parent / f"{target.name}.transfer-manifest.json"
    else:
        manifest = Path(manifest_path)
    if manifest.is_symlink() or manifest.exists():
        raise TransferUsageError("manifest path already exists; refusing to overwrite")
    if _is_within(manifest.resolve(), target):
        raise TransferUsageError("transfer manifest must be stored outside target data root")
    export_path: Optional[Path] = None
    if root_out is not None:
        export_path = Path(root_out)
        if export_path.is_symlink() or export_path.exists():
            raise TransferUsageError("root_out already exists; refusing to overwrite")
        resolved_out = export_path.resolve()
        if _is_within(resolved_out, target) or _is_within(resolved_out, source):
            raise TransferUsageError("root_out must be outside source and target data roots")
    if root_ctx.root_file is not None and export_path is not None:
        if root_ctx.root_file.resolve() == export_path.resolve():
            raise TransferUsageError("root_out must differ from source root file")

    regular, databases, excluded_root = _walk_data_files(source)
    source_state = _source_state(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.transfer-", dir=target.parent))
    os.chmod(staging, 0o700)
    entries: List[dict] = []
    bytes_copied = 0
    sqlite_copied: List[str] = []
    moved = False
    try:
        for path in sorted([*regular, *databases], key=lambda item: str(item)):
            relative = path.relative_to(source)
            destination = staging / relative
            if _is_sqlite_file(path):
                snapshot_sqlite(path, destination, integrity=True)
                kind = "sqlite"
                sqlite_copied.append(relative.as_posix())
            else:
                copied = _copy_regular_file(path, destination)
                bytes_copied += copied
                kind = "file"
            size = destination.stat().st_size
            if kind == "sqlite":
                bytes_copied += size
            entries.append(
                {
                    "path": relative.as_posix(),
                    "kind": kind,
                    "size": size,
                    "mode": f"{stat.S_IMODE(destination.stat().st_mode):04o}",
                    "sha256": _sha256_file(destination),
                }
            )
        entries.sort(key=lambda item: item["path"])
        # Проверка staging тем же ROOT до публикации target.
        conversation_count, catalog_rows, paths, stats = _verify_target_content(
            staging,
            provider=root_ctx.provider,
            user_id=user_id,
            expected_fingerprints=root_ctx.fingerprints,
            source_root=source,
        )
        # ROOT отдельным файлом (не входит в data-root и в manifest).
        if export_path is not None and root_ctx.root_file is not None:
            _export_root_file(root_ctx.root_file, export_path, root_ctx.fingerprints)
        manifest_payload = {
            "format": MANIFEST_FORMAT,
            "version": MANIFEST_VERSION,
            "mode": mode,
            "user_id": user_id,
            "root_key_count": root_ctx.key_count,
            "root_fingerprints": list(root_ctx.fingerprints),
            "excluded": sorted({*excluded_root, ROOT_FILE_NAME}),
            "files": entries,
        }
        _write_manifest(manifest, manifest_payload)
        final_source_state = _source_state(source)
        if final_source_state != source_state:
            changed = sorted(
                path for path in set(source_state) | set(final_source_state)
                if source_state.get(path) != final_source_state.get(path)
            )
            raise TransferError(
                "source changed during transfer; target was not published. "
                f"Retry while this user space has no active writes: {changed[:5]}"
            )
        os.replace(staging, target)
        moved = True
        _fsync_dir(target.parent)
    except Exception:
        if not moved:
            shutil.rmtree(staging, ignore_errors=True)
            with contextlib.suppress(OSError):
                manifest.unlink()
            if export_path is not None and export_path.exists():
                with contextlib.suppress(OSError):
                    export_path.unlink()
        raise
    return TransferReport(
        source_root=str(source),
        target_root=str(target),
        mode=mode,
        user_id=user_id,
        files_copied=len(entries),
        sqlite_copied=sqlite_copied,
        bytes_copied=bytes_copied,
        root_export=str(export_path) if export_path is not None else None,
        manifest_path=str(manifest),
        excluded=sorted({*excluded_root, ROOT_FILE_NAME}),
        absolute_paths=preflight.absolute_paths,
        verified=True,
    )


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------
def _load_manifest(path: Path) -> dict:
    if path.is_symlink():
        raise TransferVerifyError("manifest must not be a symlink")
    if not path.is_file():
        raise TransferVerifyError("transfer manifest is missing")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TransferVerifyError("transfer manifest is unreadable") from exc
    if not isinstance(payload, dict):
        raise TransferVerifyError("transfer manifest must be a JSON object")
    if payload.get("format") != MANIFEST_FORMAT or payload.get("version") != MANIFEST_VERSION:
        raise TransferVerifyError("unsupported transfer manifest format")
    if not isinstance(payload.get("files"), list) or not isinstance(
        payload.get("root_fingerprints"), list
    ):
        raise TransferVerifyError("transfer manifest is incomplete")
    return payload


def _verify_sqlite_integrity(path: Path) -> None:
    try:
        conn = sqlite3.connect(
            f"file:{urllib.parse.quote(str(path.resolve()), safe='/')}?mode=ro",
            uri=True,
            timeout=10.0,
        )
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise TransferVerifyError(f"sqlite integrity_check failed for {path.name}") from exc
    if not row or str(row[0]).lower() != "ok":
        raise TransferVerifyError(f"sqlite integrity_check failed for {path.name}")


def verify_transfer(
    target_root: str | os.PathLike[str],
    *,
    mode: str,
    user_id: str,
    manifest_path: str | os.PathLike[str],
    root_file: Optional[str | os.PathLike[str]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> VerifyReport:
    """Проверить перенесённые данные и доступность чатов на новом ROOT-пути.

    Проверяет: состав и SHA-256 файлов по data-manifest, отсутствие ROOT в
    data-наборе, наличие всех старых ROOT (по отпечаткам из manifest),
    развёртывание всех записей keyring, расшифровку всех GRC2-разговоров и
    строк каталога, целостность SQLite-снимков. Ничего не изменяет в target.
    """
    if mode not in VALID_MODES:
        raise TransferUsageError(f"mode must be one of {VALID_MODES}")
    if not isinstance(user_id, str) or not user_id:
        raise TransferUsageError("user_id must be a non-empty string")
    target = _resolve_dir(Path(target_root), what="target")
    manifest = _load_manifest(Path(manifest_path))
    if manifest.get("mode") != mode:
        raise TransferVerifyError("manifest mode does not match requested mode")
    if manifest.get("user_id") != user_id:
        raise TransferVerifyError("manifest user_id does not match requested user")
    expected_files = manifest["files"]
    if not isinstance(expected_files, list):
        raise TransferVerifyError("manifest files list is invalid")
    entries: Dict[str, dict] = {}
    for entry in expected_files:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise TransferVerifyError("invalid manifest file entry")
        relative = entry["path"]
        if relative.startswith("/") or ".." in Path(relative).parts:
            raise TransferVerifyError("manifest contains unsafe path")
        if Path(relative).name == ROOT_FILE_NAME:
            raise TransferVerifyError("ROOT file must not be listed in data manifest")
        if relative in entries:
            raise TransferVerifyError("manifest contains duplicate path")
        entries[relative] = entry

    target_root_ctx = _root_provider(
        mode,
        space_root=target,
        root_file=Path(root_file) if root_file is not None else None,
        environ=environ,
    )
    # Файлы target: только из manifest плюс допустимый single-user secrets.key.
    allowed_root_path: Optional[Path] = None
    if mode == MODE_SINGLE_USER:
        candidate = (
            Path(root_file) if root_file is not None else (target / ROOT_FILE_NAME)
        )
        if candidate.is_file() and _is_within(candidate.resolve(), target):
            allowed_root_path = candidate.resolve()
    actual: Dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        base = Path(dirpath)
        for name in list(dirnames):
            candidate = base / name
            if candidate.is_symlink():
                raise TransferVerifyError(f"symlink in target tree: {candidate.relative_to(target)}")
        for name in filenames:
            candidate = base / name
            if candidate.is_symlink():
                raise TransferVerifyError(f"symlink in target tree: {candidate.relative_to(target)}")
            resolved = candidate.resolve()
            if allowed_root_path is not None and resolved == allowed_root_path:
                continue
            relative = candidate.relative_to(target).as_posix()
            actual[relative] = candidate
    extra = sorted(set(actual) - set(entries))
    missing = sorted(set(entries) - set(actual))
    if missing:
        raise TransferVerifyError(f"target is missing data file(s): {missing[0]}")
    if extra:
        raise TransferVerifyError(f"target has unexpected file(s): {extra[0]}")
    sqlite_verified: List[str] = []
    for relative, entry in sorted(entries.items()):
        path = actual[relative]
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise TransferVerifyError(f"cannot stat target file: {relative}") from exc
        if entry.get("size") != size:
            raise TransferVerifyError(f"size mismatch for {relative}")
        digest = _sha256_file(path)
        if entry.get("sha256") != digest:
            raise TransferVerifyError(f"sha256 mismatch for {relative}")
        if entry.get("kind") == "sqlite":
            if not _is_sqlite_file(path):
                raise TransferVerifyError(f"not a sqlite snapshot: {relative}")
            _verify_sqlite_integrity(path)
            sqlite_verified.append(relative)
    expected_fingerprints = manifest.get("root_fingerprints")
    if not isinstance(expected_fingerprints, list) or not all(
        isinstance(item, str) for item in expected_fingerprints
    ):
        raise TransferVerifyError("manifest root_fingerprints is invalid")
    try:
        conversation_count, catalog_rows, paths, stats = _verify_target_content(
            target,
            provider=target_root_ctx.provider,
            user_id=user_id,
            expected_fingerprints=expected_fingerprints,
            source_root=target,
        )
    except TransferRootUnavailable:
        raise
    keyring_entries, active, retired, destroyed = stats
    return VerifyReport(
        target_root=str(target),
        mode=mode,
        user_id=user_id,
        manifest_path=str(Path(manifest_path)),
        manifest_verified=len(entries),
        sqlite_verified=sqlite_verified,
        chats_read=conversation_count,
        catalog_rows=catalog_rows,
        keyring_entries=keyring_entries,
        keyring_active=active,
        keyring_retired=retired,
        keyring_destroyed=destroyed,
        root_key_count=target_root_ctx.key_count,
        absolute_paths=paths,
    )


__all__ = [
    "AbsolutePathRef",
    "MODE_MULTI_USER",
    "MODE_SINGLE_USER",
    "PreflightReport",
    "TransferBackupError",
    "TransferError",
    "TransferPreflightError",
    "TransferReport",
    "TransferRootUnavailable",
    "TransferUsageError",
    "TransferVerifyError",
    "VALID_MODES",
    "VerifyReport",
    "preflight_transfer",
    "snapshot_sqlite",
    "transfer_space",
    "verify_transfer",
]
