"""Инструкции проекта: приватное SQLite-хранилище с ревизиями и предложениями.

У проекта два текстовых блока, и у них разные авторы и разный порядок правок:

- ``user_text`` — блок владельца: он правится напрямую (действие ``save``);
- ``agent_text`` — блок агента: агент не пишет его сам, а предлагает целиком
  (:func:`propose`), и блок меняется только когда владелец утверждает
  предложение (действие ``accept``).

Каждая правка создаёт новую неизменяемую ревизию обеих текстовых частей;
восстановление (``restore``) не переписывает прошлое, а добавляет ещё одну
ревизию с текстами откатываемой. Записи о ревизиях никогда не обновляются и
не удаляются. Все изменения идут с CAS: вызывающий называет ``base_revision``
и получает :class:`InstructionsConflict`, если состояние успело уйти вперёд;
при конфликте ничего не пишется.

База лежит рядом с ``projects.json`` пространства (см. ``_db_path``) — вне
рабочих каталогов агента, с правами 0600. В защищённом режиме (``protected``)
тексты строк шифруются конвертом GRC2 и открытого текста в файле нет; если
шифрование требуется, но кодека нет, хранилище не работает вовсе
(:class:`InstructionsUnavailable`, :func:`is_available` — ``False``), а не
сохраняет внезапно plaintext.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from core.crypto import StoreType
from web_chat.encryption import EncryptionSettings
from web_chat.projects import ProjectError

logger = logging.getLogger("grid.web_chat.project_instructions")

#: Файл базы инструкций пространства (рядом с ``projects.json``).
DB_NAME = "project_instructions.sqlite"

#: Потолок одного текстового блока инструкций.
MAX_BLOCK_CHARS = 4000
MAX_USER_TEXT = MAX_BLOCK_CHARS
MAX_AGENT_TEXT = MAX_BLOCK_CHARS

_FORMAT_PLAIN = "plain"
_FORMAT_GRC2 = "grc2"
#: Поле конверта одной строки (входит в AAD).
_CRYPTO_FIELD = "payload"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS revisions (
        project_id TEXT NOT NULL,
        revision INTEGER NOT NULL,
        payload BLOB NOT NULL,
        format TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (project_id, revision)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS proposals (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        base_revision INTEGER NOT NULL,
        payload BLOB NOT NULL,
        format TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS proposals_by_project ON proposals (project_id, status)",
)


# Ошибки — ProjectError: тулы проекта (tools/project_tools) ловят именно их
# и отдают наружу ``code``; API маппит те же коды в HTTP-статусы.
class InstructionsError(ProjectError):
    """Инструкции проекта нельзя выполнить как запрошено (``code`` — stable kind)."""

    code = "invalid"


class InstructionsValidationError(InstructionsError):
    """Недопустимое содержимое: длиннее лимита, нет обязательного поля и т. п."""

    code = "validation"


class InstructionsNotFound(InstructionsError, KeyError):
    """Проекта (или ревизии) в этом пространстве нет."""

    code = "not_found"

    def __str__(self) -> str:  # KeyError.__str__ оборачивает сообщение в кавычки
        return str(self.args[0]) if self.args else "Project not found"


class ProposalNotFound(InstructionsNotFound):
    """Предложения среди ожидающих утверждения нет.

    Уже утверждённое или отклонённое предложение сюда же попадает: в состоянии
    его больше нет, и повторно применить его нельзя.
    """

    code = "proposal_not_found"

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else "Proposal not found"


class InstructionsConflict(InstructionsError):
    """CAS-конфликт: состояние уже не то, на которое опирался вызывающий."""

    code = "conflict"


class InstructionsArchived(InstructionsConflict):
    """Проект в архиве: инструкции читаются, но не меняются."""

    code = "archived"


class InstructionsUnavailable(InstructionsError):
    """Хранилище недоступно (в protected-режиме нет шифрования или не прочитать)."""

    code = "unavailable"


# -- пространство: где база и каким кодеком --------------------------------------


def _get(space: Any, name: str) -> Any:
    """``getattr`` пространства, не падающий на его свойствах/заглушках."""
    try:
        return getattr(space, name, None)
    except Exception:  # noqa: BLE001 - пространство обязано отвечать, а не падать
        return None


def _path_from(value: Any) -> Optional[Path]:
    if value is None or value == "":
        return None
    path = Path(value)
    if path.suffix:
        return path
    return path / DB_NAME


def db_path(space: Any) -> Optional[Path]:
    """Куда класть SQLite инструкций этого пространства (``None`` — некуда).

    База — приватная запись пространства рядом с ``projects.json``, вне
    рабочих каталогов. Порядок источников рассчитан на настоящие
    ``UserSpace`` (``layout``/``project_store``) и на лёгкие заглушки
    пространств в тестах, где есть лишь один из путей.
    """
    candidate: Optional[Path] = None
    for name in (
        "project_instructions_path",
        "project_instructions_db",
        "instructions_path",
        "instructions_db",
    ):
        candidate = _path_from(_get(space, name))
        if candidate is not None:
            break
    layout = _get(space, "layout")
    if candidate is None and layout is not None:
        for name in ("project_instructions", "instructions", "project_instructions_db"):
            candidate = _path_from(_get(layout, name))
            if candidate is not None:
                break
    if candidate is None and layout is not None:
        projects = _path_from(_get(layout, "projects"))
        # projects.json -> каталог пространства рядом с ним.
        candidate = (projects.parent / DB_NAME) if projects is not None else None
    if candidate is None:
        store_path = _path_from(_get(_get(space, "project_store"), "path"))
        candidate = (store_path.parent / DB_NAME) if store_path is not None else None
    if candidate is None:
        conversations = _path_from(_get(space, "conversations_path"))
        candidate = (conversations.parent / DB_NAME) if conversations is not None else None
    if candidate is None:
        root_value = _get(space, "root")
        if root_value:
            root_path = Path(root_value)
            candidate = root_path.parent / DB_NAME if root_path.suffix else root_path / DB_NAME
    if candidate is None:
        workspace = _path_from(_get(space, "workspace_path")) or _path_from(_get(space, "workspace"))
        if workspace is not None:
            candidate = workspace.parent / DB_NAME
    if candidate is None:
        return None
    # Страховка «вне рабочих каталогов»: база не должна оказаться внутри
    # рабочей папки пространства (layout.workspace / workspace_path).
    workspace_raw = None
    if layout is not None:
        workspace_raw = _get(layout, "workspace")
    if workspace_raw is None:
        workspace_raw = _get(space, "workspace_path") or _get(space, "workspace")
    workspace = None
    if workspace_raw:
        workspace_path = Path(workspace_raw)
        workspace = workspace_path if not workspace_path.suffix else workspace_path.parent
    if workspace is not None:
        try:
            inside = candidate.resolve().relative_to(workspace.resolve())
        except (OSError, RuntimeError, ValueError):
            inside = None
        if inside is not None:
            candidate = workspace.resolve().parent / DB_NAME
    return candidate


#: Внутреннее имя для читателей, которым нужен путь, а не фабрика пространств.
_db_path = db_path


def _codec(space: Any) -> Optional[Any]:
    """Кодек пространства: ``None`` — legacy (plaintext разрешён), иначе GRC2.

    В protected-режиме без кодека — :class:`InstructionsUnavailable`: хранить
    инструкции открытым текстом там, где остальное зашифровано, нельзя, и
    молча деградировать тоже нельзя.
    """
    encryption = _get(space, "encryption")
    if encryption is None:
        if EncryptionSettings.from_env().protected:
            raise InstructionsUnavailable(
                "Project instructions are unavailable: protected mode requires encryption"
            )
        return None
    for name in ("store_codec", "chat_codec", "codec"):
        codec = _get(encryption, name)
        if codec is not None and callable(getattr(codec, "seal", None)):
            return codec
    if callable(getattr(encryption, "seal", None)):
        return encryption
    raise InstructionsUnavailable(
        "Project instructions are unavailable: protected mode requires encryption"
    )


def is_available(space: Any) -> bool:
    """Можно ли этому пространству хранить инструкции проекта.

    Согласованная точка для экспорта и UI: ``True`` — есть куда писать
    приватную базу и (в protected-режиме) чем шифровать. Экспорт/показ
    инструкций при ``False`` обязан явно отключаться, а не уходить в
    plaintext.
    """
    try:
        if db_path(space) is None:
            return False
        _codec(space)
    except Exception:  # noqa: BLE001 - это проверка доступности, не операция
        return False
    return True


def _owner_id(space: Any) -> str:
    user_id = _get(space, "user_id")
    return str(user_id) if user_id else "owner"


def _project(space: Any, project_id: str) -> Any:
    """Проект пространства или :class:`InstructionsNotFound` (чужой id не виден)."""
    if not project_id or not isinstance(project_id, str):
        raise InstructionsValidationError("A project id is required")
    store = _get(space, "project_store")
    getter = getattr(store, "get", None) if store is not None else None
    if getter is None:
        raise InstructionsUnavailable("Project instructions are unavailable: no project store")
    try:
        project = getter(project_id)
    except Exception as exc:  # noqa: BLE001 - магазин проектов недоступен
        raise InstructionsUnavailable("Project instructions are unavailable: no project store") from exc
    if project is None:
        raise InstructionsNotFound("Project not found")
    return project


def _is_archived(project: Any) -> bool:
    if isinstance(project, dict):
        return bool(project.get("archived"))
    return bool(getattr(project, "archived", False))


# -- валидация ---------------------------------------------------------------------


def _check_block(name: str, value: Any, *, allow_none: bool = False) -> str:
    if value is None:
        if allow_none:
            return ""
        raise InstructionsValidationError(f"{name} is required")
    text = value if isinstance(value, str) else str(value)
    if len(text) > MAX_BLOCK_CHARS:
        raise InstructionsValidationError(f"{name} exceeds {MAX_BLOCK_CHARS} characters")
    return text


def _check_base_revision(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or -value > 0:
        raise InstructionsValidationError("base_revision must be a non-negative integer")
    return value


# -- SQLite ------------------------------------------------------------------------

_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    """Один lock на путь базы внутри процесса (между процессами — BEGIN IMMEDIATE)."""
    key = str(path)
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _connect(path: Path, *, create: bool) -> Iterator[sqlite3.Connection]:
    parent_existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None, check_same_thread=False)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA busy_timeout = 5000")
        if create:
            for statement in _SCHEMA:
                conn.execute(statement)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        yield conn
    finally:
        conn.close()


def _seal(codec: Optional[Any], project_id: str, record_id: str, payload: Dict[str, Any], rev: int) -> tuple[bytes, str]:
    """Одна строка целиком: JSON в конверт GRC2 (protected) или байты JSON (legacy)."""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if codec is None:
        return raw, _FORMAT_PLAIN
    blob = codec.seal(
        store_type=StoreType.OTHER,
        scope_id=project_id,
        record_id=record_id,
        field=_CRYPTO_FIELD,
        plaintext=raw,
        rev=rev,
    )
    return bytes(blob), _FORMAT_GRC2


def _unseal(
    codec: Optional[Any], project_id: str, record_id: str, blob: Any, fmt: Any
) -> Dict[str, Any]:
    """Прочитать строку; plaintext в protected-режиме — отказ (fail-closed)."""
    raw = bytes(blob) if isinstance(blob, (bytearray, memoryview)) else blob
    sealed = fmt == _FORMAT_GRC2 or (isinstance(raw, (bytes, bytearray)) and bytes(raw).startswith(b"GRC2"))
    try:
        if sealed:
            if codec is None:
                raise InstructionsUnavailable(
                    "Project instructions are unavailable: protected mode requires encryption"
                )
            data = codec.open(
                bytes(raw),
                store_type=StoreType.OTHER,
                scope_id=project_id,
                record_id=record_id,
                field=_CRYPTO_FIELD,
            )
        else:
            if codec is not None:
                raise InstructionsUnavailable(
                    "Project instructions are unavailable: protected mode requires encryption"
                )
            data = bytes(raw)
        payload = json.loads(data.decode("utf-8"))
    except InstructionsUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - повреждённая строка = хранилище недоступно
        raise InstructionsUnavailable("Project instructions could not be read") from exc
    if not isinstance(payload, dict):
        raise InstructionsUnavailable("Project instructions could not be read")
    return payload


def _empty_revision() -> Dict[str, Any]:
    return {"user_text": "", "agent_text": "", "author": ""}


def _load_state(conn: sqlite3.Connection, project_id: str, codec: Optional[Any]) -> Dict[str, Any]:
    """Состояние проекта из открытого соединения (вызывающий держит транзакцию/lock)."""
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
    }
    history: list[Dict[str, Any]] = []
    current = _empty_revision()
    if "revisions" in tables:
        rows = conn.execute(
            "SELECT revision, payload, format FROM revisions WHERE project_id = ? ORDER BY revision",
            (project_id,),
        ).fetchall()
        for revision, blob, fmt in rows:
            payload = _unseal(codec, project_id, f"revision:{revision}", blob, fmt)
            entry = {
                "revision": int(revision),
                "user_text": str(payload.get("user_text") or ""),
                "agent_text": str(payload.get("agent_text") or ""),
                "author": str(payload.get("author") or ""),
            }
            history.append(entry)
            current = entry
    proposals: list[Dict[str, Any]] = []
    if "proposals" in tables:
        rows = conn.execute(
            "SELECT id, base_revision, payload, format FROM proposals"
            " WHERE project_id = ? AND status = 'pending' ORDER BY created_at, rowid",
            (project_id,),
        ).fetchall()
        for proposal_id, base_revision, blob, fmt in rows:
            payload = _unseal(codec, project_id, f"proposal:{proposal_id}", blob, fmt)
            proposals.append(
                {
                    "id": str(proposal_id),
                    "content": str(payload.get("content") or ""),
                    "reason": str(payload.get("reason") or ""),
                    "author": str(payload.get("author") or ""),
                    "base_revision": int(base_revision),
                }
            )
    return {
        "revision": int(current.get("revision") or 0),
        "user_text": str(current.get("user_text") or ""),
        "agent_text": str(current.get("agent_text") or ""),
        "proposals": proposals,
        "history": [
            {
                "revision": entry["revision"],
                "user_text": entry["user_text"],
                "agent_text": entry["agent_text"],
                "author": entry["author"],
            }
            for entry in history
        ],
    }


def _current_revision(conn: sqlite3.Connection, project_id: str) -> int:
    row = conn.execute(
        "SELECT MAX(revision) FROM revisions WHERE project_id = ?", (project_id,)
    ).fetchone()
    return int(row[0]) if row is not None and row[0] is not None else 0


def _texts_at(conn: sqlite3.Connection, project_id: str, codec: Optional[Any], revision: int) -> Dict[str, Any]:
    """Тексты ревизии (ревизия 0 — начальное пустое состояние)."""
    if revision == 0:
        return _empty_revision()
    row = conn.execute(
        "SELECT payload, format FROM revisions WHERE project_id = ? AND revision = ?",
        (project_id, revision),
    ).fetchone()
    if row is None:
        raise InstructionsNotFound("Revision not found")
    payload = _unseal(codec, project_id, f"revision:{revision}", row[0], row[1])
    return {
        "user_text": str(payload.get("user_text") or ""),
        "agent_text": str(payload.get("agent_text") or ""),
        "author": str(payload.get("author") or ""),
    }


def _insert_revision(
    conn: sqlite3.Connection,
    project_id: str,
    codec: Optional[Any],
    *,
    user_text: str,
    agent_text: str,
    author: str,
) -> int:
    """Добавить неизменяемую ревизию; существующие не трогаются никогда."""
    revision = _current_revision(conn, project_id) + 1
    created_at = _now()
    blob, fmt = _seal(
        codec,
        project_id,
        f"revision:{revision}",
        {"user_text": user_text, "agent_text": agent_text, "author": author, "created_at": created_at},
        revision,
    )
    conn.execute(
        "INSERT INTO revisions (project_id, revision, payload, format, created_at) VALUES (?, ?, ?, ?, ?)",
        (project_id, revision, blob, fmt, created_at),
    )
    return revision


def _check_cas(conn: sqlite3.Connection, project_id: str, base_revision: int) -> int:
    current = _current_revision(conn, project_id)
    if base_revision != current:
        raise InstructionsConflict(
            f"Instructions are at revision {current}, not {base_revision}"
        )
    return current


@contextmanager
def _write_txn(space: Any, project_id: str) -> Iterator[tuple[sqlite3.Connection, Optional[Any], Path]]:
    """Атомарная запись: процессный lock, затем ``BEGIN IMMEDIATE`` между процессами."""
    path = db_path(space)
    if path is None:
        raise InstructionsUnavailable("Project instructions are unavailable: no private storage")
    codec = _codec(space)
    with _lock_for(path):
        with _connect(path, create=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn, codec, path
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")


# -- публичные операции --------------------------------------------------------------


def read_state(space: Any, project_id: str) -> Dict[str, Any]:
    """Состояние инструкций проекта: текущие тексты, предложения и история.

    Архивный проект читается как обычно. Проект, которого в пространстве нет
    (включая чужой), — :class:`InstructionsNotFound`.
    """
    _project(space, project_id)
    path = db_path(space)
    if path is None:
        raise InstructionsUnavailable("Project instructions are unavailable: no private storage")
    codec = _codec(space)
    if not path.is_file():
        return {
            "revision": 0,
            "user_text": "",
            "agent_text": "",
            "proposals": [],
            "history": [],
        }
    with _lock_for(path):
        with _connect(path, create=False) as conn:
            return _load_state(conn, project_id, codec)


def propose(
    space: Any,
    project_id: str,
    *,
    base_revision: int,
    content: str,
    reason: str,
    author: str,
) -> Dict[str, Any]:
    """Агент предлагает новый агентский блок целиком; возвращает состояние.

    Предложение не меняет ``agent_text``: оно появится в списке ожидающих и
    станет текстом только после утверждения владельцем. ``base_revision``
    обязан совпадать с текущей ревизией (CAS).
    """
    base = _check_base_revision(base_revision)
    text = _check_block("content", content)
    author_text = "" if author is None else str(author).strip()
    if not author_text:
        raise InstructionsValidationError("author is required")
    reason_text = "" if reason is None else str(reason)
    project = _project(space, project_id)
    if _is_archived(project):
        raise InstructionsArchived("Project instructions are archived: nothing was proposed")
    proposal_id = f"prop_{uuid.uuid4().hex[:24]}"
    created_at = _now()
    with _write_txn(space, project_id) as (conn, codec, _path):
        _check_cas(conn, project_id, base)
        blob, fmt = _seal(
            codec,
            project_id,
            f"proposal:{proposal_id}",
            {"content": text, "reason": reason_text, "author": author_text, "created_at": created_at},
            1,
        )
        conn.execute(
            "INSERT INTO proposals (id, project_id, base_revision, payload, format, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (proposal_id, project_id, base, blob, fmt, created_at),
        )
        return _load_state(conn, project_id, codec)


def apply_action(
    space: Any,
    project_id: str,
    *,
    action: str,
    base_revision: int,
    user_text: Optional[str] = None,
    proposal_id: Optional[str] = None,
    target_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """Одно действие владельца над инструкциями; возвращает новое состояние.

    ``save`` меняет только ``user_text``; ``accept`` меняет ``agent_text`` —
    и только текстом ранее предложенного предложения целиком; ``reject``
    снимает предложение без новой ревизии; ``restore`` добавляет ревизию с
    текстами ``target_revision``. У всех действий ``base_revision`` — CAS.
    """
    if action not in ("save", "accept", "reject", "restore"):
        raise InstructionsValidationError(f"Unknown instructions action: {action!r}")
    base = _check_base_revision(base_revision)
    new_user_text: Optional[str] = None
    if action == "save":
        new_user_text = _check_block("user_text", user_text)
    if action in ("accept", "reject") and not proposal_id:
        raise InstructionsValidationError("proposal_id is required")
    target: Optional[int] = None
    if action == "restore":
        if target_revision is None:
            raise InstructionsValidationError("target_revision is required")
        target = _check_base_revision(target_revision)
    project = _project(space, project_id)
    if _is_archived(project):
        raise InstructionsArchived("Project instructions are archived: nothing was changed")
    owner = _owner_id(space)
    with _write_txn(space, project_id) as (conn, codec, _path):
        _check_cas(conn, project_id, base)
        state = _load_state(conn, project_id, codec)
        if action == "save":
            assert new_user_text is not None
            if new_user_text != state["user_text"]:
                _insert_revision(
                    conn, project_id, codec,
                    user_text=new_user_text, agent_text=state["agent_text"], author=owner,
                )
        elif action == "restore":
            assert target is not None
            texts = _texts_at(conn, project_id, codec, target)
            if texts["user_text"] != state["user_text"] or texts["agent_text"] != state["agent_text"]:
                _insert_revision(
                    conn, project_id, codec,
                    user_text=texts["user_text"], agent_text=texts["agent_text"], author=owner,
                )
        elif action == "accept":
            row = conn.execute(
                "SELECT base_revision, payload, format FROM proposals"
                " WHERE id = ? AND project_id = ? AND status = 'pending'",
                (proposal_id, project_id),
            ).fetchone()
            if row is None:
                raise ProposalNotFound("Proposal not found")
            payload = _unseal(codec, project_id, f"proposal:{proposal_id}", row[1], row[2])
            proposed_base = _texts_at(conn, project_id, codec, int(row[0]))
            if proposed_base["agent_text"] != state["agent_text"]:
                raise InstructionsConflict("The proposal is based on an agent block that has changed")
            new_agent_text = str(payload.get("content") or "")
            author = str(payload.get("author") or owner)
            conn.execute(
                "UPDATE proposals SET status = 'accepted' WHERE id = ? AND project_id = ?",
                (proposal_id, project_id),
            )
            if new_agent_text != state["agent_text"]:
                _insert_revision(
                    conn, project_id, codec,
                    user_text=state["user_text"], agent_text=new_agent_text, author=author,
                )
        else:  # reject
            row = conn.execute(
                "SELECT id FROM proposals WHERE id = ? AND project_id = ? AND status = 'pending'",
                (proposal_id, project_id),
            ).fetchone()
            if row is None:
                raise ProposalNotFound("Proposal not found")
            conn.execute(
                "UPDATE proposals SET status = 'rejected' WHERE id = ? AND project_id = ?",
                (proposal_id, project_id),
            )
        return _load_state(conn, project_id, codec)


__all__ = [
    "DB_NAME",
    "MAX_BLOCK_CHARS",
    "MAX_USER_TEXT",
    "MAX_AGENT_TEXT",
    "InstructionsError",
    "InstructionsValidationError",
    "InstructionsNotFound",
    "ProposalNotFound",
    "InstructionsConflict",
    "InstructionsArchived",
    "InstructionsUnavailable",
    "db_path",
    "is_available",
    "read_state",
    "propose",
    "apply_action",
]
