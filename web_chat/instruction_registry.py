"""Реестр инструкций проекта: отдельные правила, разделы и точечные предложения.

Поверх legacy-хранилища блоков (:mod:`web_chat.project_instructions`) этот
модуль держит правила как отдельные сущности: у правила есть
``section_id`` (``None`` — раздел «Общие»), ``enabled`` и ``origin``
(``user``/``agent``). Legacy-тексты переносятся без изменения их текста:
каждый непустой блок (весь user_text / agent_text) становится одним
многострочным правилом - без разрезания по пустым строкам.

Ревизия одна на проект и общая с legacy: каждая мутация реестра вставляет
новую блоковую ревизию с пересчитанными из правил текстами, поэтому прежний
API и снимок для runtime остаются корректными без их изменения. GET до
первой записи выводит правила из legacy в памяти и ничего не материализует.

Экспорт для runtime-агента:

- :func:`read_registry`
- :func:`apply_registry_action`
- :func:`propose_rule`
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from web_chat.project_instructions import (
    MAX_BLOCK_CHARS,
    InstructionsArchived,
    InstructionsConflict,
    InstructionsNotFound,
    InstructionsUnavailable,
    InstructionsValidationError,
    ProposalNotFound,
    _check_base_revision,
    _check_block,
    _check_cas,
    _codec,
    _connect,
    _current_revision,
    _insert_revision,
    _is_archived,
    _load_state,
    _lock_for,
    _now,
    _owner_id,
    _project,
    _seal,
    _texts_at,
    _unseal,
    db_path,
)

#: Предел заголовка правила/раздела (как у проекта).
MAX_TITLE_CHARS = 120

_REGISTRY_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS registry_meta (
        project_id TEXT PRIMARY KEY,
        base_revision INTEGER NOT NULL,
        user_hash TEXT NOT NULL,
        agent_hash TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_sections (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        payload BLOB NOT NULL,
        format TEXT NOT NULL,
        crypto_rev INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_rules (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        removed INTEGER NOT NULL DEFAULT 0,
        seq INTEGER NOT NULL,
        payload BLOB NOT NULL,
        format TEXT NOT NULL,
        crypto_rev INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_proposals (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        operation TEXT NOT NULL,
        rule_id TEXT,
        payload BLOB NOT NULL,
        format TEXT NOT NULL,
        crypto_rev INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL,
        base_revision INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_history (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        rule_id TEXT,
        action TEXT NOT NULL,
        payload BLOB NOT NULL,
        format TEXT NOT NULL,
        crypto_rev INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_rules_by_project ON registry_rules (project_id, removed, seq)",
    "CREATE INDEX IF NOT EXISTS registry_sections_by_project ON registry_sections (project_id)",
    "CREATE INDEX IF NOT EXISTS registry_history_by_project ON registry_history (project_id)",
)


class _UnsetType:
    """Сентинел «поле не передано» (в отличие от явного ``None``)."""

    def __repr__(self) -> str:
        return "UNSET"

    def __bool__(self) -> bool:
        return False


#: Значение по умолчанию для ``section_id``: не менять (update) / «Общие» (create).
UNSET = _UnsetType()


# -- мелкие помощники ---------------------------------------------------------------


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def _det_rule_id(project_id: str, origin: str, index: int, content: str) -> str:
    digest = hashlib.sha256(
        "\0".join([project_id, origin, str(index), content]).encode("utf-8")
    ).hexdigest()
    return f"rule_{digest[:24]}"


def _det_history_id(rule_id: str, action: str, revision: Optional[int] = None) -> str:
    parts = ["hist", rule_id, action] + ([] if revision is None else [str(revision)])
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()
    return f"hist_{digest[:24]}"


def _clean_title(value: Any) -> str:
    return " ".join(str(value).split())[:MAX_TITLE_CHARS]


def _derive_title(content: str) -> str:
    for line in content.splitlines():
        title = _clean_title(line)
        if title:
            return title
    return "Правило"


def _check_content(value: Any) -> str:
    text = _check_block("content", value)
    if not text.strip():
        raise InstructionsValidationError("content is required")
    return text


def _check_enabled(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if type(value) is not bool:
        raise InstructionsValidationError("enabled must be a boolean")
    return value


#: Токены «все системы» запрещены: для межсистемной передачи нужны конкретные ключи; пустой список — передачи ни в одну другую систему нет.
_DELIVERY_WILDCARDS = frozenset({"*", "all"})


def _clean_delivery_systems(value: Any) -> List[str]:
    """Системы межсистемной передачи из хранилища: только строки-ключи,
    без дублей и wildcard.

    Битое значение сужаем до пустого списка, а не расширяем: такое правило
    не передаётся ни в одну другую систему; внутренние исполнители получают
    его как обычное опубликованное активное правило. Прежнее поле
    ``apply_to_children`` сознательно не читается — boolean нельзя честно
    развернуть в список систем.
    """
    if not isinstance(value, (list, tuple)):
        return []
    cleaned: List[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        key = item.strip()
        if not key or key.casefold() in _DELIVERY_WILDCARDS:
            continue
        if key not in cleaned:
            cleaned.append(key)
    return cleaned


def _check_delivery_systems(
    value: Any, known_keys: Optional[set] = None
) -> Optional[List[str]]:
    """Проверка владельческого списка систем межсистемной передачи: явные конкретные системы.

    ``None`` — поле не передано (правило не менять / при создании — пустой
    список, то есть без передачи в другие системы). Wildcard и
    пустые/нестроковые элементы отклоняются; если известны ключи систем
    пространства, неизвестный ключ — ошибка.
    """
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise InstructionsValidationError(
            "delivery_systems must be a list of system keys"
        )
    cleaned: List[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise InstructionsValidationError(
                "delivery_systems entries must be non-empty system keys"
            )
        key = item.strip()
        if key.casefold() in _DELIVERY_WILDCARDS:
            raise InstructionsValidationError(
                "delivery_systems cannot contain wildcards: name concrete systems"
            )
        if known_keys is not None and key not in known_keys:
            raise InstructionsValidationError(f"Unknown delivery system: {key}")
        if key not in cleaned:
            cleaned.append(key)
    return cleaned


def _space_systems(space: Any) -> List[Dict[str, str]]:
    """Системы пространства владельца для редактора: ``[{key, name}]``.

    Источник — доверенный реестр систем хоста (``space.registry``); у
    пространств без него (тестовые стабы) список пуст, и редактор просто
    не предлагает вариантов. Ошибка реестра систем состояние не ломает.
    """
    try:
        registry = getattr(space, "registry", None)
    except Exception:  # noqa: BLE001 - стаб пространства мог не иметь атрибута
        return []
    if registry is None:
        return []
    systems_fn = getattr(registry, "systems", None)
    if callable(systems_fn):
        try:
            items = systems_fn()
        except Exception:  # noqa: BLE001 - список для UI не должен ломать чтение
            items = []
        result: List[Dict[str, str]] = []
        for item in items or []:
            if isinstance(item, dict):
                key, name = item.get("key"), item.get("name")
            else:
                key, name = getattr(item, "key", None), getattr(item, "name", None)
            if isinstance(key, str) and key:
                result.append({"key": key, "name": str(name or key)})
        if result:
            return result
    keys_fn = getattr(registry, "keys", None)
    if callable(keys_fn):
        try:
            keys = keys_fn()
        except Exception:  # noqa: BLE001
            return []
        return [
            {"key": str(key), "name": str(key)}
            for key in keys or []
            if isinstance(key, str) and key
        ]
    return []


def _legacy_block_rules(project_id: str, origin: str, text: str) -> List[Dict[str, Any]]:
    """Legacy-блок целиком - одно многострочное правило, текст как есть.

    Блоком является весь user_text / agent_text: контракт P0 требует
    сохранять каждый непустой блок единым правилом, без автоматического
    разрезания по пустым строкам и без изменения текста (внутренние
    пустые строки и многострочность остаются). Пустым считаем только
    блок без непробельных символов.
    """
    if not text or not text.strip():
        return []
    return [
        {
            "id": _det_rule_id(project_id, origin, 0, text),
            "section_id": None,
            "title": _derive_title(text),
            "content": text,
            "enabled": True,
            "origin": origin,
            # Происхождение legacy-правила неизвестно: имени не выдумываем.
            "created_by": None,
            # Старое правило: без межсистемной передачи, выбор не расширяем.
            "delivery_systems": [],
        }
    ]


def _block_for(rules: List[Dict[str, Any]], origin: str) -> str:
    return "\n\n".join(
        rule["content"]
        for rule in sorted(rules, key=lambda r: (r["origin"] != "user", r.get("_seq", 0)))
        if rule["origin"] == origin and rule["enabled"] and not rule.get("_removed")
    )


def _validate_pools(rules: List[Dict[str, Any]]) -> None:
    for origin in ("user", "agent"):
        if len(_block_for(rules, origin)) > MAX_BLOCK_CHARS:
            raise InstructionsValidationError(
                f"{origin} rules exceed {MAX_BLOCK_CHARS} characters"
            )


def _agent_created_by(author: str) -> str:
    """Доверенный автор создания правила агентом (с префиксом agent:)."""
    clean = str(author).strip()
    return clean if clean.startswith("agent:") else f"agent:{clean}"


def _view(rule: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": rule["id"],
        "section_id": rule.get("section_id"),
        "title": rule["title"],
        "content": rule["content"],
        "enabled": bool(rule["enabled"]),
        "origin": rule["origin"],
        "created_by": rule.get("created_by"),
        "delivery_systems": _clean_delivery_systems(rule.get("delivery_systems")),
    }


def _normalize_snapshot(snapshot: Any) -> Any:
    """Снимок правила из хранилища к полному виду (старым данным created_by=None)."""
    if not isinstance(snapshot, dict):
        return snapshot
    return {
        "id": snapshot.get("id"),
        "section_id": snapshot.get("section_id"),
        "title": snapshot.get("title"),
        "content": snapshot.get("content"),
        "enabled": bool(snapshot.get("enabled", True)),
        "origin": snapshot.get("origin"),
        "created_by": snapshot.get("created_by"),
        # Снимки, записанные до поля, межсистемную передачу не получают задним числом.
        "delivery_systems": _clean_delivery_systems(snapshot.get("delivery_systems")),
    }


def _synthetic_rule(content: str) -> Dict[str, Any]:
    return {
        "id": None,
        "section_id": None,
        "title": _derive_title(content),
        "content": content,
        "enabled": True,
        "origin": "agent",
        "created_by": None,
        "delivery_systems": [],
    }


# -- таблицы реестра -----------------------------------------------------------------


@contextmanager
def _registry_write(space: Any, project_id: str) -> Iterator[tuple[sqlite3.Connection, Optional[Any]]]:
    """Пишущая транзакция реестра поверх той же базы и того же lock."""
    path = db_path(space)
    if path is None:
        raise InstructionsUnavailable("Project instructions are unavailable: no private storage")
    codec = _codec(space)
    with _lock_for(path):
        with _connect(path, create=True) as conn:
            for statement in _REGISTRY_SCHEMA:
                conn.execute(statement)
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn, codec
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")


def _tables(conn: sqlite3.Connection) -> set:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
    }


def _meta_row(conn: sqlite3.Connection, project_id: str) -> Optional[Dict[str, Any]]:
    if "registry_meta" not in _tables(conn):
        return None
    row = conn.execute(
        "SELECT base_revision, user_hash, agent_hash FROM registry_meta WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    if row is None:
        return None
    return {"base_revision": int(row[0]), "user_hash": row[1], "agent_hash": row[2]}


def _load_sections(conn: sqlite3.Connection, codec: Optional[Any], project_id: str) -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = []
    for section_id, blob, fmt in conn.execute(
        "SELECT id, payload, format FROM registry_sections WHERE project_id = ? ORDER BY rowid",
        (project_id,),
    ).fetchall():
        payload = _unseal(codec, project_id, f"section:{section_id}", blob, fmt)
        sections.append({"id": section_id, "title": str(payload.get("title") or "")})
    return sections


def _load_rules(conn: sqlite3.Connection, codec: Optional[Any], project_id: str) -> List[Dict[str, Any]]:
    rules: List[Dict[str, Any]] = []
    for rule_id, removed, seq, blob, fmt, crypto_rev in conn.execute(
        "SELECT id, removed, seq, payload, format, crypto_rev FROM registry_rules"
        " WHERE project_id = ? ORDER BY seq, rowid",
        (project_id,),
    ).fetchall():
        payload = _unseal(codec, project_id, f"rule:{rule_id}", blob, fmt)
        rules.append(
            {
                "id": rule_id,
                "section_id": payload.get("section_id"),
                "title": str(payload.get("title") or ""),
                "content": str(payload.get("content") or ""),
                "enabled": bool(payload.get("enabled", True)),
                "origin": str(payload.get("origin") or "user"),
                "created_by": payload.get("created_by"),
                "delivery_systems": _clean_delivery_systems(payload.get("delivery_systems")),
                "_removed": bool(removed),
                "_seq": int(seq),
                "_crypto_rev": int(crypto_rev),
            }
        )
    return rules


def _load_registry_proposals(
    conn: sqlite3.Connection, codec: Optional[Any], project_id: str
) -> List[Dict[str, Any]]:
    proposals: List[Dict[str, Any]] = []
    for pid, operation, rule_id, base_revision, blob, fmt, created_at in conn.execute(
        "SELECT id, operation, rule_id, base_revision, payload, format, created_at"
        " FROM registry_proposals WHERE project_id = ? AND status = 'pending' ORDER BY created_at, rowid",
        (project_id,),
    ).fetchall():
        payload = _unseal(codec, project_id, f"proposal:{pid}", blob, fmt)
        proposals.append(
            {
                "id": pid,
                "operation": operation,
                "rule_id": rule_id,
                "before": _normalize_snapshot(payload.get("before")),
                "after": _normalize_snapshot(payload.get("after")),
                "reason": str(payload.get("reason") or ""),
                "author": str(payload.get("author") or ""),
                "_created_at": created_at,
                "_base_revision": int(base_revision),
            }
        )
    return proposals


def _load_history(conn: sqlite3.Connection, codec: Optional[Any], project_id: str) -> List[Dict[str, Any]]:
    history: List[Dict[str, Any]] = []
    for hid, rule_id, action, blob, fmt in conn.execute(
        "SELECT id, rule_id, action, payload, format FROM registry_history"
        " WHERE project_id = ? ORDER BY rowid",
        (project_id,),
    ).fetchall():
        payload = _unseal(codec, project_id, f"history:{hid}", blob, fmt)
        history.append(
            {
                "id": hid,
                "rule_id": rule_id,
                "action": action,
                "author": str(payload.get("author") or ""),
                "before": _normalize_snapshot(payload.get("before")),
                "after": _normalize_snapshot(payload.get("after")),
            }
        )
    return history


def _legacy_proposals_view(
    conn: sqlite3.Connection, codec: Optional[Any], project_id: str, agent_text: str
) -> List[Dict[str, Any]]:
    """Legacy (блочные) предложения как реестр: цельный блок, честно помеченный."""
    state = _load_state(conn, project_id, codec)
    created = {}
    if "proposals" in _tables(conn):
        created = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT id, created_at FROM proposals WHERE project_id = ?", (project_id,)
            ).fetchall()
        }
    proposals: List[Dict[str, Any]] = []
    for item in state["proposals"]:
        proposals.append(
            {
                "id": item["id"],
                "operation": "replace_block",
                "rule_id": None,
                "before": _synthetic_rule(agent_text) if agent_text else None,
                "after": _synthetic_rule(item["content"]) if item["content"] else None,
                "reason": item["reason"],
                "author": item["author"],
                "_created_at": created.get(item["id"], ""),
                "_base_revision": int(item["base_revision"]),
                "_legacy": True,
            }
        )
    return proposals


def _assemble(
    *,
    revision: int,
    archived: bool,
    sections: List[Dict[str, Any]],
    rules: List[Dict[str, Any]],
    proposals: List[Dict[str, Any]],
    history: List[Dict[str, Any]],
) -> Dict[str, Any]:
    active = [rule for rule in rules if not rule.get("_removed")]
    active.sort(key=lambda r: (r["origin"] != "user", r.get("_seq", 0)))
    merged = sorted(proposals, key=lambda p: (str(p.get("_created_at") or ""), str(p["id"])))
    return {
        "revision": int(revision),
        "archived": bool(archived),
        "sections": [{"id": s["id"], "title": s["title"]} for s in sections],
        "rules": [_view(rule) for rule in active],
        "proposals": [
            {
                "id": p["id"],
                "operation": p["operation"],
                "rule_id": p["rule_id"],
                "before": p["before"],
                "after": p["after"],
                "reason": p["reason"],
                "author": p["author"],
            }
            for p in merged
        ],
        "history": [
            {
                "id": h["id"],
                "rule_id": h["rule_id"],
                "action": h["action"],
                "author": h["author"],
                "before": h["before"],
                "after": h["after"],
            }
            for h in history
        ],
    }


def _legacy_snapshot(rule_id: str, origin: str, text: str) -> Optional[Dict[str, Any]]:
    """Снимок legacy-блока как вида правила; пустой блок — ``None``."""
    if not text or not text.strip():
        return None
    return {
        "id": rule_id,
        "section_id": None,
        "title": _derive_title(text),
        "content": text,
        "enabled": True,
        "origin": origin,
        "created_by": None,
        "delivery_systems": [],
    }


def _derived(project_id: str, block_state: Dict[str, Any], owner: str):
    """Правила и миграционная история из legacy-блоков (без записи).

    История синтезируется по ревизиям legacy-блоков: каждая смена текста
    блока даёт одну запись на выведенное из него правило (legacy-блок
    целиком — одно правило, поэтому его прежние версии откатываются
    ``restore_rule`` по ``before``). Реестры, материализованные до этого
    синтеза, прежние legacy-ревизии в ``history`` не показывают — они
    по-прежнему доступны через прежний API ``/instructions``.
    """
    rules: List[Dict[str, Any]] = []
    seq = 0
    rule_id_by_origin: Dict[str, str] = {}
    for origin, key in (("user", "user_text"), ("agent", "agent_text")):
        for rule in _legacy_block_rules(project_id, origin, block_state[key]):
            rule["_seq"] = seq
            rule["_removed"] = False
            rule["_crypto_rev"] = 1
            rules.append(rule)
            rule_id_by_origin[origin] = rule["id"]
            seq += 1
    history: List[Dict[str, Any]] = []
    prev_texts = {"user": "", "agent": ""}
    for entry in block_state["history"]:
        for origin, key in (("user", "user_text"), ("agent", "agent_text")):
            text = entry[key]
            if text == prev_texts[origin]:
                continue
            rule_id = rule_id_by_origin.get(origin)
            if rule_id is not None:
                before = _legacy_snapshot(rule_id, origin, prev_texts[origin])
                after = _legacy_snapshot(rule_id, origin, text)
                action = "create_rule" if before is None else "update_rule"
                history.append(
                    {
                        "id": _det_history_id(rule_id, action, int(entry["revision"])),
                        "rule_id": rule_id,
                        "action": action,
                        "author": entry["author"] or (owner if origin == "user" else "agent"),
                        "before": before,
                        "after": after,
                    }
                )
            prev_texts[origin] = text
    return rules, history


def _seal_rule(codec: Optional[Any], project_id: str, rule: Dict[str, Any], rev: int):
    return _seal(
        codec,
        project_id,
        f"rule:{rule['id']}",
        {
            "title": rule["title"],
            "content": rule["content"],
            "section_id": rule.get("section_id"),
            "enabled": bool(rule["enabled"]),
            "origin": rule["origin"],
            "created_by": rule.get("created_by"),
            "delivery_systems": _clean_delivery_systems(rule.get("delivery_systems")),
            "created_at": _now(),
        },
        rev,
    )


def _insert_rule_row(
    conn: sqlite3.Connection, codec: Optional[Any], project_id: str, rule: Dict[str, Any]
) -> None:
    blob, fmt = _seal_rule(codec, project_id, rule, 1)
    conn.execute(
        "INSERT INTO registry_rules (id, project_id, removed, seq, payload, format, crypto_rev, created_at)"
        " VALUES (?, ?, 0, ?, ?, ?, 1, ?)",
        (rule["id"], project_id, int(rule.get("_seq", 0)), blob, fmt, _now()),
    )


def _update_rule_row(
    conn: sqlite3.Connection,
    codec: Optional[Any],
    project_id: str,
    rule: Dict[str, Any],
    *,
    removed: bool,
) -> None:
    rev = int(rule.get("_crypto_rev", 1)) + 1
    blob, fmt = _seal_rule(codec, project_id, rule, rev)
    conn.execute(
        "UPDATE registry_rules SET removed = ?, seq = ?, payload = ?, format = ?, crypto_rev = ? WHERE id = ? AND project_id = ?",
        (1 if removed else 0, int(rule.get("_seq", 0)), blob, fmt, rev, rule["id"], project_id),
    )
    rule["_crypto_rev"] = rev
    rule["_removed"] = removed


def _insert_history_row(
    conn: sqlite3.Connection,
    codec: Optional[Any],
    project_id: str,
    *,
    hid: str,
    rule_id: Optional[str],
    action: str,
    author: str,
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
) -> None:
    blob, fmt = _seal(
        codec,
        project_id,
        f"history:{hid}",
        {"author": author, "before": before, "after": after},
        1,
    )
    conn.execute(
        "INSERT INTO registry_history (id, project_id, rule_id, action, payload, format, crypto_rev, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
        (hid, project_id, rule_id, action, blob, fmt, _now()),
    )


def _next_seq(rules: List[Dict[str, Any]]) -> int:
    return max([int(r.get("_seq", 0)) for r in rules], default=-1) + 1


def _ensure_initialized(
    conn: sqlite3.Connection, codec: Optional[Any], project_id: str, owner: str
) -> Dict[str, Any]:
    """Материализовать реестр из legacy (идемпотентно) внутри транзакции."""
    meta = _meta_row(conn, project_id)
    if meta is not None:
        return meta
    block_state = _load_state(conn, project_id, codec)
    rules, history = _derived(project_id, block_state, owner)
    for rule in rules:
        _insert_rule_row(conn, codec, project_id, rule)
    for entry in history:
        _insert_history_row(
            conn, codec, project_id,
            hid=entry["id"], rule_id=entry["rule_id"], action=entry["action"],
            author=entry["author"], before=entry["before"], after=entry["after"],
        )
    meta = {
        "base_revision": int(block_state["revision"]),
        "user_hash": _hash(block_state["user_text"]),
        "agent_hash": _hash(block_state["agent_text"]),
    }
    conn.execute(
        "INSERT INTO registry_meta (project_id, base_revision, user_hash, agent_hash) VALUES (?, ?, ?, ?)",
        (project_id, meta["base_revision"], meta["user_hash"], meta["agent_hash"]),
    )
    return meta


def _reconcile(
    conn: sqlite3.Connection,
    codec: Optional[Any],
    project_id: str,
    meta: Dict[str, Any],
    block_state: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Внешнее legacy-изменение одного блока -> переderived правила этого origin."""
    changed = {
        "user": _hash(block_state["user_text"]) != meta["user_hash"],
        "agent": _hash(block_state["agent_text"]) != meta["agent_hash"],
    }
    rules = _load_rules(conn, codec, project_id)
    if not any(changed.values()):
        return rules
    for origin, key in (("user", "user_text"), ("agent", "agent_text")):
        if not changed[origin]:
            continue
        for rule in rules:
            if rule["origin"] == origin and not rule["_removed"]:
                _update_rule_row(conn, codec, project_id, rule, removed=True)
        seq = _next_seq(rules)
        for derived in _legacy_block_rules(project_id, origin, block_state[key]):
            derived["_seq"] = seq
            seq += 1
            existing = next((r for r in rules if r["id"] == derived["id"]), None)
            if existing is not None:
                preserved_created_by = existing.get("created_by")
                existing.update(derived)
                existing["created_by"] = preserved_created_by
                _update_rule_row(conn, codec, project_id, existing, removed=False)
            else:
                _insert_rule_row(conn, codec, project_id, derived)
                derived["_crypto_rev"] = 1
                derived["_removed"] = False
                rules.append(derived)
    return _load_rules(conn, codec, project_id)


def _sync_meta(conn: sqlite3.Connection, project_id: str, revision: int, rules: List[Dict[str, Any]]) -> None:
    conn.execute(
        "UPDATE registry_meta SET base_revision = ?, user_hash = ?, agent_hash = ? WHERE project_id = ?",
        (
            revision,
            _hash(_block_for(rules, "user")),
            _hash(_block_for(rules, "agent")),
            project_id,
        ),
    )


def _state_in_conn(
    conn: sqlite3.Connection, codec: Optional[Any], project_id: str, archived: bool
) -> Dict[str, Any]:
    rules = _load_rules(conn, codec, project_id)
    proposals = _legacy_proposals_view(
        conn, codec, project_id, _block_for(rules, "agent")
    ) + _load_registry_proposals(conn, codec, project_id)
    return _assemble(
        revision=_current_revision(conn, project_id),
        archived=archived,
        sections=_load_sections(conn, codec, project_id),
        rules=rules,
        proposals=proposals,
        history=_load_history(conn, codec, project_id),
    )


def _bump(
    conn: sqlite3.Connection,
    codec: Optional[Any],
    project_id: str,
    rules: List[Dict[str, Any]],
    author: str,
) -> int:
    revision = _insert_revision(
        conn, project_id, codec,
        user_text=_block_for(rules, "user"), agent_text=_block_for(rules, "agent"), author=author,
    )
    _sync_meta(conn, project_id, revision, rules)
    return revision


# -- публичные операции ---------------------------------------------------------------


def _read_registry(space: Any, project_id: str) -> Dict[str, Any]:
    """Состояние реестра проекта для чтения (legacy данные не меняет)."""
    project = _project(space, project_id)
    archived = _is_archived(project)
    path = db_path(space)
    if path is None:
        raise InstructionsUnavailable("Project instructions are unavailable: no private storage")
    codec = _codec(space)
    empty = {"revision": 0, "archived": archived, "sections": [], "rules": [], "proposals": [], "history": []}
    if not path.is_file():
        return empty
    with _lock_for(path):
        with _connect(path, create=False) as conn:
            block_state = _load_state(conn, project_id, codec)
            meta = _meta_row(conn, project_id)
            if meta is None:
                rules, history = _derived(project_id, block_state, _owner_id(space))
                return _assemble(
                    revision=int(block_state["revision"]),
                    archived=archived,
                    sections=[],
                    rules=rules,
                    proposals=_legacy_proposals_view(conn, codec, project_id, block_state["agent_text"]),
                    history=history,
                )
            rules = _load_rules(conn, codec, project_id)
            for origin, key, hash_key in (
                ("user", "user_text", "user_hash"),
                ("agent", "agent_text", "agent_hash"),
            ):
                if _hash(block_state[key]) != meta[hash_key]:
                    preserved = {
                        r["id"]: r.get("created_by") for r in rules if r["origin"] == origin
                    }
                    rules = [r for r in rules if r["origin"] != origin]
                    seq = _next_seq(rules)
                    for derived_rule in _legacy_block_rules(project_id, origin, block_state[key]):
                        derived_rule["_seq"] = seq
                        seq += 1
                        derived_rule["_removed"] = False
                        derived_rule["_crypto_rev"] = 1
                        if derived_rule["id"] in preserved:
                            derived_rule["created_by"] = preserved[derived_rule["id"]]
                        rules.append(derived_rule)
            proposals = _legacy_proposals_view(
                conn, codec, project_id, _block_for(rules, "agent")
            ) + _load_registry_proposals(conn, codec, project_id)
            return _assemble(
                revision=int(block_state["revision"]),
                archived=archived,
                sections=_load_sections(conn, codec, project_id),
                rules=rules,
                proposals=proposals,
                history=_load_history(conn, codec, project_id),
            )


def read_registry(space: Any, project_id: str) -> Dict[str, Any]:
    """Состояние реестра + системы пространства для редактора владельца."""
    state = _read_registry(space, project_id)
    state["systems"] = _space_systems(space)
    return state


def _resolve_section(section_id: Any, sections: List[Dict[str, Any]]) -> Optional[str]:
    if section_id is None or section_id is UNSET:
        return None
    if not isinstance(section_id, str) or section_id not in {s["id"] for s in sections}:
        raise InstructionsNotFound("Section not found")
    return section_id


def _find_rule(rules: List[Dict[str, Any]], rule_id: str) -> Optional[Dict[str, Any]]:
    return next((r for r in rules if r["id"] == rule_id), None)


def _apply_registry_action(
    space: Any,
    project_id: str,
    *,
    action: str,
    base_revision: int,
    rule_id: Optional[str] = None,
    section_id: Any = UNSET,
    title: Optional[str] = None,
    content: Optional[str] = None,
    enabled: Optional[bool] = None,
    delivery_systems: Optional[List[str]] = None,
    proposal_id: Optional[str] = None,
    history_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Одно действие владельца над реестром; возвращает полное состояние реестра.

    Действия: ``create_rule`` (origin ``user``), ``update_rule`` (поля по
    выбору; ``section_id=None`` — «Общие», не переданный — без изменения),
    ``create_section``, ``accept``/``reject`` (реестровое или legacy
    предложение), ``restore_rule`` (по ``history_id``). У всех — CAS по
    ``base_revision``; архивный проект мутации отклоняет.
    """
    if action not in ("create_rule", "update_rule", "create_section", "accept", "reject", "restore_rule"):
        raise InstructionsValidationError(f"Unknown registry action: {action!r}")
    base = _check_base_revision(base_revision)
    checked_enabled = _check_enabled(enabled)
    _known_systems = {s["key"] for s in _space_systems(space)}
    checked_delivery = _check_delivery_systems(delivery_systems, _known_systems or None)
    clean_title = _clean_title(title) if title is not None else None
    new_content: Optional[str] = None
    if action == "create_rule" or (action == "update_rule" and content is not None):
        new_content = _check_content(content)
    if action == "update_rule" and not rule_id:
        raise InstructionsValidationError("rule_id is required")
    if action in ("accept", "reject") and not proposal_id:
        raise InstructionsValidationError("proposal_id is required")
    if action == "restore_rule" and not history_id:
        raise InstructionsValidationError("history_id is required")
    project = _project(space, project_id)
    if _is_archived(project):
        raise InstructionsArchived("Project instructions are archived: nothing was changed")
    owner = _owner_id(space)
    with _registry_write(space, project_id) as (conn, codec):
        meta = _ensure_initialized(conn, codec, project_id, owner)
        block_state = _load_state(conn, project_id, codec)
        rules = _reconcile(conn, codec, project_id, meta, block_state)
        sections = _load_sections(conn, codec, project_id)
        _check_cas(conn, project_id, base)

        if action == "create_section":
            if not clean_title:
                raise InstructionsValidationError("title is required")
            if any(s["title"].casefold() == clean_title.casefold() for s in sections):
                raise InstructionsValidationError("A section with this title already exists")
            section_id_new = _new_id("sec")
            blob, fmt = _seal(
                codec, project_id, f"section:{section_id_new}",
                {"title": clean_title, "created_at": _now()}, 1,
            )
            conn.execute(
                "INSERT INTO registry_sections (id, project_id, payload, format, crypto_rev, created_at)"
                " VALUES (?, ?, ?, ?, 1, ?)",
                (section_id_new, project_id, blob, fmt, _now()),
            )
            _bump(conn, codec, project_id, rules, owner)
            return _state_in_conn(conn, codec, project_id, False)

        if action == "create_rule":
            assert new_content is not None
            rule = {
                "id": _new_id("rule"),
                "section_id": _resolve_section(section_id, sections),
                "title": clean_title or _derive_title(new_content),
                "content": new_content,
                "enabled": True if checked_enabled is None else checked_enabled,
                "origin": "user",
                "created_by": "owner",
                # Межсистемную передачу ставит только владелец явным выбором;
                # по умолчанию правило ни в одну другую систему не передаётся.
                "delivery_systems": list(checked_delivery or []),
                "_seq": _next_seq(rules),
                "_removed": False,
                "_crypto_rev": 1,
            }
            _validate_pools(rules + [rule])
            _insert_rule_row(conn, codec, project_id, rule)
            rules.append(rule)
            _insert_history_row(
                conn, codec, project_id,
                hid=_new_id("hist"), rule_id=rule["id"], action="create_rule",
                author=owner, before=None, after=_view(rule),
            )
            _bump(conn, codec, project_id, rules, owner)
            return _state_in_conn(conn, codec, project_id, False)

        if action == "update_rule":
            rule = _find_rule(rules, str(rule_id))
            if rule is None or rule["_removed"]:
                raise InstructionsNotFound("Rule not found")
            if title is not None and not clean_title:
                raise InstructionsValidationError("title is required")
            if (
                title is None and content is None and section_id is UNSET
                and checked_enabled is None and checked_delivery is None
            ):
                raise InstructionsValidationError("Nothing to update")
            merged = dict(rule)
            if clean_title:
                merged["title"] = clean_title
            if new_content is not None:
                merged["content"] = new_content
            if section_id is not UNSET:
                merged["section_id"] = _resolve_section(section_id, sections)
            if checked_enabled is not None:
                merged["enabled"] = checked_enabled
            if checked_delivery is not None:
                merged["delivery_systems"] = list(checked_delivery)
            if _view(merged) == _view(rule):
                return _state_in_conn(conn, codec, project_id, False)
            candidate = [merged if r["id"] == rule["id"] else r for r in rules]
            _validate_pools(candidate)
            before = _view(rule)
            rule.update(merged)
            _update_rule_row(conn, codec, project_id, rule, removed=False)
            _insert_history_row(
                conn, codec, project_id,
                hid=_new_id("hist"), rule_id=rule["id"], action="update_rule",
                author=owner, before=before, after=_view(rule),
            )
            _bump(conn, codec, project_id, candidate, owner)
            return _state_in_conn(conn, codec, project_id, False)

        if action == "reject":
            row = conn.execute(
                "SELECT id FROM registry_proposals WHERE id = ? AND project_id = ? AND status = 'pending'",
                (proposal_id, project_id),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE registry_proposals SET status = 'rejected' WHERE id = ? AND project_id = ?",
                    (proposal_id, project_id),
                )
                return _state_in_conn(conn, codec, project_id, False)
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
            return _state_in_conn(conn, codec, project_id, False)

        if action == "accept":
            return _accept(conn, codec, project_id, str(proposal_id), rules)

        # restore_rule
        history = _load_history(conn, codec, project_id)
        entry = next((h for h in history if h["id"] == history_id), None)
        if entry is None:
            raise InstructionsNotFound("History entry not found")
        target = entry["before"]
        rule = _find_rule(rules, str(entry["rule_id"])) if entry["rule_id"] else None
        current_view = _view(rule) if rule is not None and not rule["_removed"] else None
        if current_view == target:
            return _state_in_conn(conn, codec, project_id, False)
        if target is None:
            assert rule is not None and current_view is not None
            _update_rule_row(conn, codec, project_id, rule, removed=True)
            _insert_history_row(
                conn, codec, project_id,
                hid=_new_id("hist"), rule_id=rule["id"], action="restore_rule",
                author=owner, before=current_view, after=None,
            )
            _bump(conn, codec, project_id, rules, owner)
            return _state_in_conn(conn, codec, project_id, False)
        restored = {
            "id": str(target["id"]),
            "section_id": target.get("section_id"),
            "title": str(target.get("title") or ""),
            "content": str(target.get("content") or ""),
            "enabled": bool(target.get("enabled", True)),
            "origin": str(target.get("origin") or "user"),
            "created_by": target.get("created_by"),
            "delivery_systems": _clean_delivery_systems(target.get("delivery_systems")),
        }
        _validate_pools([r for r in rules if r["id"] != restored["id"]] + [{**restored, "_removed": False}])
        if rule is None:
            new_rule = {**restored, "_seq": _next_seq(rules), "_removed": False, "_crypto_rev": 1}
            _insert_rule_row(conn, codec, project_id, new_rule)
            rules.append(new_rule)
        else:
            rule.update(restored)
            _update_rule_row(conn, codec, project_id, rule, removed=False)
        _insert_history_row(
            conn, codec, project_id,
            hid=_new_id("hist"), rule_id=restored["id"], action="restore_rule",
            author=owner, before=current_view, after=_view(restored),
        )
        _bump(conn, codec, project_id, rules, owner)
        return _state_in_conn(conn, codec, project_id, False)


def apply_registry_action(space: Any, project_id: str, **kwargs: Any) -> Dict[str, Any]:
    """Действие владельца; в ответе — полное состояние и системы для UI."""
    state = _apply_registry_action(space, project_id, **kwargs)
    state["systems"] = _space_systems(space)
    return state


def _accept(
    conn: sqlite3.Connection,
    codec: Optional[Any],
    project_id: str,
    proposal_id: str,
    rules: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Принять реестровое или legacy-предложение (внутри транзакции apply)."""
    row = conn.execute(
        "SELECT operation, rule_id, payload, format FROM registry_proposals"
        " WHERE id = ? AND project_id = ? AND status = 'pending'",
        (proposal_id, project_id),
    ).fetchone()
    if row is not None:
        payload = _unseal(codec, project_id, f"proposal:{proposal_id}", row[2], row[3])
        before = _normalize_snapshot(payload.get("before"))
        after = _normalize_snapshot(payload.get("after"))
        author = str(payload.get("author") or "")
        current = None
        current_rule = None
        if row[0] == "update_rule":
            current_rule = _find_rule(rules, str(row[1]))
            current = _view(current_rule) if current_rule is not None and not current_rule["_removed"] else None
            if current is None or current != before:
                raise InstructionsConflict("The proposal is based on a rule that has changed")
        elif row[0] == "archive_rule":
            # Точечная архивация: правило уходит в removed, снимок after пуст.
            # Та же stale-проверка, что у update: база предложения обязана
            # совпадать с текущим правилом, иначе конфликт, а не молчаливый архив.
            current_rule = _find_rule(rules, str(row[1]))
            current = _view(current_rule) if current_rule is not None and not current_rule["_removed"] else None
            if current is None or current != before:
                raise InstructionsConflict("The proposal is based on a rule that has changed")
            conn.execute(
                "UPDATE registry_proposals SET status = 'accepted' WHERE id = ? AND project_id = ?",
                (proposal_id, project_id),
            )
            _update_rule_row(conn, codec, project_id, current_rule, removed=True)
            _insert_history_row(
                conn, codec, project_id,
                hid=_new_id("hist"), rule_id=str(row[1]), action="accept",
                author=author, before=current, after=None,
            )
            _bump(conn, codec, project_id, rules, author)
            return _state_in_conn(conn, codec, project_id, False)
        else:
            current_rule = _find_rule(rules, str(after["id"])) if after else None
            if current_rule is not None and not current_rule["_removed"]:
                raise InstructionsConflict("A rule with this id already exists")
            if after and not after.get("created_by"):
                # Создание сейчас: источник — автор принятого предложения.
                after["created_by"] = _agent_created_by(author)
            if after:
                # Агентское предложение межсистемную передачу не расширяет:
                # созданное по нему правило ни в одну другую систему не передаётся,
                # что бы ни было в payload.
                after["delivery_systems"] = []
        _validate_pools([r for r in rules if r["id"] != after["id"]] + [{**after, "_removed": False}])
        conn.execute(
            "UPDATE registry_proposals SET status = 'accepted' WHERE id = ? AND project_id = ?",
            (proposal_id, project_id),
        )
        if current != after:
            if current_rule is None:
                new_rule = {**after, "_seq": _next_seq(rules), "_removed": False, "_crypto_rev": 1}
                _insert_rule_row(conn, codec, project_id, new_rule)
                rules.append(new_rule)
            else:
                current_rule.update({k: after[k] for k in ("section_id", "title", "content", "enabled", "origin")})
                _update_rule_row(conn, codec, project_id, current_rule, removed=False)
            _insert_history_row(
                conn, codec, project_id,
                hid=_new_id("hist"), rule_id=str(after["id"]), action="accept",
                author=author, before=current, after=_view(after),
            )
            _bump(conn, codec, project_id, rules, author)
        return _state_in_conn(conn, codec, project_id, False)

    # Legacy: предложение целого агентского блока.
    legacy = conn.execute(
        "SELECT base_revision, payload, format FROM proposals"
        " WHERE id = ? AND project_id = ? AND status = 'pending'",
        (proposal_id, project_id),
    ).fetchone()
    if legacy is None:
        raise ProposalNotFound("Proposal not found")
    payload = _unseal(codec, project_id, f"proposal:{proposal_id}", legacy[1], legacy[2])
    content = str(payload.get("content") or "")
    author = str(payload.get("author") or "")
    proposed_base = _texts_at(conn, project_id, codec, int(legacy[0]))
    if proposed_base["agent_text"] != _block_for(rules, "agent"):
        raise InstructionsConflict("The proposal is based on an agent block that has changed")
    conn.execute(
        "UPDATE proposals SET status = 'accepted' WHERE id = ? AND project_id = ?",
        (proposal_id, project_id),
    )
    if content == _block_for(rules, "agent"):
        return _state_in_conn(conn, codec, project_id, False)
    agent_rules = [r for r in rules if r["origin"] == "agent" and not r["_removed"]]
    if not content:
        for rule in agent_rules:
            before = _view(rule)
            _update_rule_row(conn, codec, project_id, rule, removed=True)
            _insert_history_row(
                conn, codec, project_id,
                hid=_new_id("hist"), rule_id=rule["id"], action="accept",
                author=author, before=before, after=None,
            )
        _bump(conn, codec, project_id, rules, author)
        return _state_in_conn(conn, codec, project_id, False)
    if len(agent_rules) == 1:
        rule = agent_rules[0]
        before = _view(rule)
        rule["content"] = content
        rule["title"] = _derive_title(content)
        rule["enabled"] = True
        _update_rule_row(conn, codec, project_id, rule, removed=False)
        _insert_history_row(
            conn, codec, project_id,
            hid=_new_id("hist"), rule_id=rule["id"], action="accept",
            author=author, before=before, after=_view(rule),
        )
        _bump(conn, codec, project_id, rules, author)
        return _state_in_conn(conn, codec, project_id, False)
    for rule in agent_rules:
        before = _view(rule)
        _update_rule_row(conn, codec, project_id, rule, removed=True)
        _insert_history_row(
            conn, codec, project_id,
            hid=_new_id("hist"), rule_id=rule["id"], action="accept",
            author=author, before=before, after=None,
        )
    new_rule = {
        "id": _new_id("rule"),
        "section_id": None,
        "title": _derive_title(content),
        "content": content,
        "enabled": True,
        "origin": "agent",
        "created_by": _agent_created_by(author),
        # Агентское предложение межсистемную передачу не расширяет: её ставит владелец.
        "delivery_systems": [],
        "_seq": _next_seq(rules),
        "_removed": False,
        "_crypto_rev": 1,
    }
    _insert_rule_row(conn, codec, project_id, new_rule)
    rules.append(new_rule)
    _insert_history_row(
        conn, codec, project_id,
        hid=_new_id("hist"), rule_id=new_rule["id"], action="accept",
        author=author, before=None, after=_view(new_rule),
    )
    _bump(conn, codec, project_id, rules, author)
    return _state_in_conn(conn, codec, project_id, False)


def propose_rule(
    space: Any,
    project_id: str,
    *,
    base_revision: int,
    operation: str,
    rule_id: Optional[str] = None,
    title: Optional[str] = None,
    content: Optional[str] = None,
    section_id: Any = UNSET,
    enabled: Optional[bool] = None,
    reason: str = "",
    author: str,
) -> Dict[str, Any]:
    """Агент предлагает создать, изменить или архивировать одно правило.

    Предложение не меняет правил: ``before`` — текущий снимок правила (или
    ``None`` при создании), ``after`` — предлагаемое правило целиком, а при
    ``archive_rule`` — ``None`` (правило после принятия уходит в архив).
    ``base_revision`` обязан совпадать с текущей ревизией (CAS).
    """
    if operation not in ("create_rule", "update_rule", "archive_rule"):
        raise InstructionsValidationError(f"Unknown rule proposal operation: {operation!r}")
    base = _check_base_revision(base_revision)
    checked_enabled = _check_enabled(enabled)
    clean_title = _clean_title(title) if title is not None else None
    new_content: Optional[str] = None
    if operation == "create_rule" or (operation == "update_rule" and content is not None):
        new_content = _check_content(content)
    if operation in ("update_rule", "archive_rule") and not rule_id:
        raise InstructionsValidationError("rule_id is required")
    if (
        operation == "update_rule"
        and title is None
        and content is None
        and section_id is UNSET
        and checked_enabled is None
    ):
        raise InstructionsValidationError("Nothing to propose")
    author_text = "" if author is None else str(author).strip()
    if not author_text:
        raise InstructionsValidationError("author is required")
    reason_text = "" if reason is None else str(reason)
    project = _project(space, project_id)
    if _is_archived(project):
        raise InstructionsArchived("Project instructions are archived: nothing was proposed")
    with _registry_write(space, project_id) as (conn, codec):
        meta = _ensure_initialized(conn, codec, project_id, _owner_id(space))
        rules = _reconcile(conn, codec, project_id, meta, _load_state(conn, project_id, codec))
        sections = _load_sections(conn, codec, project_id)
        _check_cas(conn, project_id, base)
        if operation == "create_rule":
            assert new_content is not None
            before = None
            after = {
                "id": _new_id("rule"),
                "section_id": _resolve_section(section_id, sections),
                "title": clean_title or _derive_title(new_content),
                "content": new_content,
                "enabled": True if checked_enabled is None else checked_enabled,
                "origin": "agent",
                "created_by": _agent_created_by(author_text),
                # Параметра межсистемной передачи у предложения агента нет в принципе.
                "delivery_systems": [],
            }
            target_id = after["id"]
            _validate_pools(rules + [{**after, "_removed": False}])
        elif operation == "archive_rule":
            rule = _find_rule(rules, str(rule_id))
            if rule is None or rule["_removed"]:
                raise InstructionsNotFound("Rule not found")
            before = _view(rule)
            after = None
            target_id = str(rule_id)
        else:
            rule = _find_rule(rules, str(rule_id))
            if rule is None or rule["_removed"]:
                raise InstructionsNotFound("Rule not found")
            if title is not None and not clean_title:
                raise InstructionsValidationError("title is required")
            before = _view(rule)
            after = dict(before)
            if clean_title:
                after["title"] = clean_title
            if new_content is not None:
                after["content"] = new_content
            if section_id is not UNSET:
                after["section_id"] = _resolve_section(section_id, sections)
            if checked_enabled is not None:
                after["enabled"] = checked_enabled
            target_id = str(rule_id)
            _validate_pools([after if r["id"] == target_id else r for r in rules])
        proposal_id = _new_id("prop")
        created_at = _now()
        blob, fmt = _seal(
            codec, project_id, f"proposal:{proposal_id}",
            {"before": before, "after": after, "reason": reason_text, "author": author_text},
            1,
        )
        conn.execute(
            "INSERT INTO registry_proposals (id, project_id, kind, operation, rule_id, payload, format, crypto_rev, status, base_revision, created_at)"
            " VALUES (?, ?, 'rule', ?, ?, ?, ?, 1, 'pending', ?, ?)",
            (proposal_id, project_id, operation, target_id, blob, fmt, base, created_at),
        )
        return _state_in_conn(conn, codec, project_id, False)


__all__ = [
    "UNSET",
    "MAX_TITLE_CHARS",
    "read_registry",
    "apply_registry_action",
    "propose_rule",
]
