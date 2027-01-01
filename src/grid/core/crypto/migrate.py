"""Безопасный миграционный раннер legacy-хранилищ в GRC2.

Правила:
- по умолчанию ``apply=False`` — dry-run, ничего не меняется;
- ``apply=True`` переводит поддерживаемые хранилища идемпотентно и возобновляемо
  (повторный запуск пропускает уже зашифрованное, чистит stale ``*.tmp``);
- исходники не удаляются до успешной roundtrip-проверки (это делает
  ``core.conversation_store.migrate_legacy`` и ``ContextCatalog.put``);
- отчёт по каждому хранилищу содержит статус, включая явный ``unsupported``
  для хранилищ, чья legacy-миграция не автоматизирована (memory/trace/sessions/
  timeline/search/shares/uploads). Для них legacy читается адаптерами явно, а
  новые записи пишутся в GRC2; перешифровка существующих строк — отдельный
  ручной проход/переиндексация.

Миграция не запускается автоматически на живых данных: только явный CLI/вызов.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence

from core.conversation.conversation_catalog import ContextCatalog, catalog_path
from core.conversation.conversation_store import (
    ConversationCodec,
    ConversationStore,
    MANIFEST as CONVERSATION_MANIFEST,
    MigrationReport as ConversationMigrationReport,
    StoreError,
    migrate_legacy as migrate_conversation_store,
)

from .codec import EnvelopeCodec
from .errors import CryptoError

SUPPORTED_STORES = ("conversations", "catalog")
KNOWN_STORES = (
    "conversations",
    "catalog",
    "memory",
    "trace_steps",
    "sessions",
    "timeline",
    "search",
    "shares",
    "uploads",
    "checkpoints",
    "trash",
    "exports",
    "agents",
    "systems",
    "projects",
    "logs",
)

_UNSUPPORTED_DETAIL = {
    "memory": "legacy rows are read explicitly; re-encrypt via re-remember (manual)",
    "trace_steps": "legacy rows are read explicitly; new steps are GRC2 (manual)",
    "sessions": "legacy rows are read explicitly; new messages are GRC2 (manual)",
    "timeline": "timeline runtime path is not owner-bound by default; see docs/en/maintenance.md#encryption-and-keys",
    "search": "protected profile rebuilds the index (purge + reindex), no in-place migration",
    "shares": "protected ShareStore migrates legacy token files on open",
    "uploads": "live workspace/uploads stay plaintext-by-design; cold blobs are opt-in",
    "checkpoints": "shadow-git snapshots stay plaintext-by-design; encrypted archives are opt-in only",
    "trash": "deleted chat/project spaces are kept in the trash as plaintext until TRASH_SECONDS",
    "exports": "explicit chat/project export is a plaintext download by design",
    "agents": "agents.json (personal agents config) is plaintext-by-design",
    "systems": "systems.json and built_systems are plaintext-by-design",
    "projects": "projects.json and tracker data are plaintext-by-design",
    "logs": "logs/ turn logs and unencrypted columns of agent_sessions.db stay plaintext-by-design",
}


@dataclass
class StoreMigrationReport:
    store: str
    status: str  # migrated | dry_run | skipped | unsupported | error
    pending: int = 0
    migrated: int = 0
    skipped: int = 0
    removed_temp: int = 0
    detail: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class MigrationReport:
    root: str
    user_id: str
    apply: bool
    stores: List[StoreMigrationReport] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(s.status != "error" for s in self.stores)

    def store(self, name: str) -> Optional[StoreMigrationReport]:
        for item in self.stores:
            if item.store == name:
                return item
        return None

    def as_dict(self) -> dict:
        return {
            "root": self.root,
            "user_id": self.user_id,
            "apply": self.apply,
            "ok": self.ok,
            "stores": [s.as_dict() for s in self.stores],
        }


def _is_grc2_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            head = handle.read(4)
    except OSError:
        return False
    return head == b"GRC2"


def _conversation_legacy_files(conv_dir: Path) -> List[Path]:
    if not conv_dir.is_dir():
        return []
    return sorted(
        path
        for path in conv_dir.glob("*.grc")
        if path.is_file() and not _is_grc2_file(path)
    )


def _legacy_single_files(conv_dir: Path) -> List[tuple]:
    """Plaintext single-file артефакты (conversations.json и его хвосты)."""
    persist = conv_dir.parent / "conversations.json"
    found: List[tuple] = []
    if persist.is_file() and not persist.is_symlink():
        found.append((persist, True))
    for pattern in (persist.name + ".migrated-*", persist.name + ".migrating"):
        for path in sorted(persist.parent.glob(pattern)):
            if path.is_file() and not path.is_symlink():
                found.append((path, False))
    return found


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


def _migrate_single_files(
    conv_dir: Path, *, envelope_codec: EnvelopeCodec
) -> tuple[int, int]:
    """Перевести plaintext conversations.json/.migrated-* в GRC2-стор.

    Возвращает ``(migrated_contexts, retired_files)``. Исходник удаляется
    только после проверенной записи и контрольного чтения из store; обрыв
    между переименованием в ``*.migrating`` и удалением подчищается повторным
    запуском. Уже лежащие в store чаты не перезаписываются.
    """
    candidates = _legacy_single_files(conv_dir)
    if not candidates:
        return 0, 0
    conv_dir.mkdir(parents=True, exist_ok=True)
    store = ConversationStore(conv_dir, envelope_codec=envelope_codec)
    migrated = 0
    retired = 0
    try:
        stored_ids = store.ids()
        manifest_file = conv_dir / CONVERSATION_MANIFEST
        manifest = None
        if manifest_file.exists():
            try:
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                manifest = None
        for path, _is_primary in candidates:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                raise StoreError(
                    f"cannot parse legacy plaintext file {path.name}"
                ) from exc
            contexts = data.get("contexts") if isinstance(data, dict) else None
            if isinstance(contexts, dict):
                items = {str(key): value for key, value in contexts.items()}
            elif (
                isinstance(data, dict)
                and isinstance(data.get("context_id"), str)
                and data["context_id"]
            ):
                items = {data["context_id"]: data}
            else:
                items = {}
            active = data.get("active_context_id") if isinstance(data, dict) else None
            if manifest is None:
                manifest = {
                    "version": 1,
                    "active_context_id": active if isinstance(active, str) else None,
                }
                store.set_manifest(manifest)
            for context_id, bucket in items.items():
                if context_id in stored_ids:
                    continue
                text = json.dumps(bucket, ensure_ascii=False, separators=(",", ":"))
                store.put(context_id, text)
                stored_ids.add(context_id)
                migrated += 1
            if not store.flush(durable=True, timeout=60.0):
                raise StoreError(f"could not flush GRC2 store for {path.name}")
            for context_id in items:
                try:
                    stored_text = store.read(context_id)
                except Exception as exc:  # noqa: BLE001 - ошибка миграции на файл
                    raise StoreError(
                        f"GRC2 store cannot read back {context_id} while retiring {path.name}"
                    ) from exc
                if stored_text is None:
                    raise StoreError(
                        f"GRC2 store is missing {context_id} while retiring {path.name}"
                    )
            # Crash-safe уборка: сначала rename в *.migrating, затем проверка и
            # только потом unlink; исходное имя больше не указывает на plaintext.
            staged = (
                path
                if path.name.endswith(".migrating")
                else path.with_name(path.name + ".migrating")
            )
            if staged != path:
                os.replace(path, staged)
                _fsync_dir(staged.parent)
            for context_id in items:
                if store.read(context_id) is None:
                    raise StoreError(
                        f"GRC2 store lost {context_id} during retirement of {path.name}"
                    )
            staged.unlink()
            _fsync_dir(staged.parent)
            retired += 1
    finally:
        store.close()
    return migrated, retired


def _catalog_legacy_ids(path: Path) -> List[str]:
    if not path.is_file():
        return []
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        try:
            rows = connection.execute(
                "SELECT context_id FROM chats WHERE metadata NOT LIKE 'g2:%'"
                " OR (first_user IS NOT NULL AND first_user NOT LIKE 'g2:%')"
            ).fetchall()
        except sqlite3.Error:
            return []
        return [row[0] for row in rows if isinstance(row[0], str)]
    finally:
        connection.close()


def _migrate_conversations(
    conv_dir: Path,
    *,
    apply: bool,
    envelope_codec: EnvelopeCodec,
    legacy_codec: Optional[ConversationCodec],
) -> StoreMigrationReport:
    legacy_grc = _conversation_legacy_files(conv_dir)
    single_files = _legacy_single_files(conv_dir)
    pending = len(legacy_grc) + len(single_files)
    if not apply:
        return StoreMigrationReport(
            store="conversations",
            status="dry_run" if pending else "skipped",
            pending=pending,
            detail=(
                f"{len(legacy_grc)} legacy conversation file(s) and "
                f"{len(single_files)} single-file plaintext artifact(s) would be migrated"
                if pending
                else "no legacy conversation files"
            ),
        )
    try:
        report: ConversationMigrationReport = migrate_conversation_store(
            conv_dir,
            envelope_codec=envelope_codec,
            codec=legacy_codec,
            legacy_read=True,
        )
        single_migrated, single_retired = _migrate_single_files(
            conv_dir, envelope_codec=envelope_codec
        )
    except (CryptoError, StoreError, OSError, ValueError, sqlite3.Error) as exc:
        remaining = len(_conversation_legacy_files(conv_dir)) + len(
            _legacy_single_files(conv_dir)
        )
        return StoreMigrationReport(
            store="conversations",
            status="error",
            pending=remaining,
            detail=f"{type(exc).__name__}: {exc}",
        )
    remaining = len(_conversation_legacy_files(conv_dir)) + len(
        _legacy_single_files(conv_dir)
    )
    migrated_total = len(report.migrated) + single_migrated
    removed_total = len(report.removed_temp) + single_retired
    status = "migrated" if (migrated_total or single_retired) else ("skipped" if not remaining else "error")
    detail = (
        f"migrated={migrated_total} skipped={len(report.skipped)}"
        f" removed_temp={removed_total} remaining_legacy={remaining}"
    )
    if remaining:
        return StoreMigrationReport(
            store="conversations",
            status="error",
            pending=remaining,
            migrated=migrated_total,
            skipped=len(report.skipped),
            removed_temp=removed_total,
            detail=detail,
        )
    return StoreMigrationReport(
        store="conversations",
        status=status,
        pending=0,
        migrated=migrated_total,
        skipped=len(report.skipped),
        removed_temp=removed_total,
        detail=detail,
    )


def _migrate_catalog(
    catalog_file: Path,
    *,
    apply: bool,
    chat_codec: EnvelopeCodec,
) -> StoreMigrationReport:
    legacy_ids = _catalog_legacy_ids(catalog_file)
    pending = len(legacy_ids)
    if not apply:
        return StoreMigrationReport(
            store="catalog",
            status="dry_run" if pending else "skipped",
            pending=pending,
            detail=(
                f"{pending} legacy catalog row(s) would be re-encrypted"
                if pending
                else "no legacy catalog rows"
            ),
        )
    if not pending:
        return StoreMigrationReport(
            store="catalog", status="skipped", detail="no legacy catalog rows"
        )
    catalog = None
    try:
        catalog = ContextCatalog(catalog_file, codec=chat_codec)
        rows = catalog.rows()
        migrated = 0
        for context_id in legacy_ids:
            row = rows.get(context_id)
            if row is None:
                continue
            catalog.put(row)
            migrated += 1
    except (CryptoError, OSError, ValueError, sqlite3.Error) as exc:
        return StoreMigrationReport(
            store="catalog", status="error", pending=pending, detail=str(exc)
        )
    finally:
        if catalog is not None:
            try:
                catalog.close()
            except Exception:  # noqa: BLE001
                pass
    # Старые plaintext-строки остаются в свободных страницах SQLite и в WAL
    # после UPDATE: пересобираем файл и усекаем WAL, иначе контрольный
    # plaintext находился бы в main DB/WAL уже после «успешной» миграции.
    try:
        _compact_sqlite(catalog_file)
    except sqlite3.Error as exc:
        return StoreMigrationReport(
            store="catalog", status="error", pending=pending, migrated=migrated,
            detail=f"compaction failed: {exc}",
        )
    remaining = len(_catalog_legacy_ids(catalog_file))
    return StoreMigrationReport(
        store="catalog",
        status="migrated" if remaining == 0 else "error",
        pending=remaining,
        migrated=migrated,
        detail=f"migrated={migrated} remaining_legacy={remaining}",
    )


def _compact_sqlite(path: Path) -> None:
    """Rebuild a SQLite file without free-page remnants and truncate its WAL."""
    if not path.is_file():
        return
    connection = sqlite3.connect(str(path), isolation_level=None)
    try:
        connection.execute("PRAGMA secure_delete=ON")
        # FTS5 держит удалённые термы в сегментных блоках до merge/optimize:
        # без optimize старый plaintext остаётся в chats_fts_data даже после
        # VACUUM. В protected-режиме FTS пуст (новые строки идут в blind-index).
        has_fts = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chats_fts'"
        ).fetchone()
        if has_fts:
            try:
                connection.execute("INSERT INTO chats_fts(chats_fts) VALUES('optimize')")
            except sqlite3.Error:
                pass
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def migrate_space(
    root: Path,
    *,
    user_id: str,
    chat_codec: EnvelopeCodec,
    apply: bool = False,
    stores: Optional[Sequence[str]] = None,
    legacy_codec: Optional[ConversationCodec] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> MigrationReport:
    """Мигрировать legacy-данные пространства *root* в GRC2.

    ``chat_codec`` — общий chat-scope ``EnvelopeCodec`` пользователя *user_id*
    (создаётся вызывающим: ``web_chat.encryption.build_space_encryption`` или
    ``core.crypto.cli``). ``apply=False`` — только отчёт.
    """
    root = Path(root)
    env = os.environ if environ is None else environ
    if legacy_codec is None and apply:
        legacy_secret = env.get("GRID_SECRETS_KEY")
        if not legacy_secret:
            # Single-user ROOT/GRC2 берётся из secrets.key; sealed GRC1
            # использует тот же исходный secret material, но другое HKDF-info.
            secrets_path = root / "secrets.key"
            if secrets_path.is_file() and not secrets_path.is_symlink():
                try:
                    legacy_secret = secrets_path.read_text(encoding="utf-8")
                except OSError:
                    legacy_secret = None
        legacy_codec = ConversationCodec.from_secrets(legacy_secret)
    requested: Iterable[str] = tuple(stores) if stores else KNOWN_STORES
    report = MigrationReport(root=str(root), user_id=user_id, apply=apply)
    conv_dir = root / "conversations"
    catalog_file = catalog_path(conv_dir)
    for store in requested:
        try:
            if store == "conversations":
                report.stores.append(
                    _migrate_conversations(
                        conv_dir,
                        apply=apply,
                        envelope_codec=chat_codec,
                        legacy_codec=legacy_codec,
                    )
                )
            elif store == "catalog":
                report.stores.append(
                    _migrate_catalog(catalog_file, apply=apply, chat_codec=chat_codec)
                )
            elif store in _UNSUPPORTED_DETAIL:
                report.stores.append(
                    StoreMigrationReport(
                        store=store,
                        status="unsupported",
                        detail=_UNSUPPORTED_DETAIL[store],
                    )
                )
            else:
                report.stores.append(
                    StoreMigrationReport(
                        store=store, status="unsupported", detail="unknown store"
                    )
                )
        except Exception as exc:  # noqa: BLE001 - ошибка одного store не рвёт отчёт
            report.stores.append(
                StoreMigrationReport(
                    store=store,
                    status="error",
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )
    return report
