"""Защищённый (protected) профиль поискового индекса.

Профиль включается ТОЛЬКО opt-in инъекцией (``SearchService(..., protected=...)``
/ ``SearchStore(..., protected=...)``); по умолчанию остаётся незащищённый
legacy-режим для текущего кода и миграции.

Что даёт protected-профиль:
- единый версионируемый точный нормализатор (``text.NORMALIZER_VERSION``):
  никакого стемминга и префиксов, только точные токены;
- blind-токены FTS: ``HMAC-SHA256(K_tok, normalizer_version || token)``
  (16 байт hex) — posting-листы не дают plaintext-оракула;
- keyed ``text_hash``/``content_sig``/``chunk_key``: HMAC-SHA256 от K_hash,
  а не sha256 открытого текста;
- ``GRC2`` (``core.crypto``) для тел чанков, заголовков чатов и векторов
  эмбеддингов (``StoreType.SEARCH``);
- явный список plaintext-by-design колонок (см. ``PLAINTEXT_BY_DESIGN``).

Ключи:
    ROOT (из KeyProvider, fail-closed без него)
      ├─ K_tok  = HKDF(ROOT, salt=user_id, info="grid:search-tok:v{version}")
      └─ K_hash = HKDF(ROOT, salt=user_id, info="grid:search-hash:v{version}")

``token_key_version`` входит в вывод ключей и в meta индекса: ротация версии
меняет blind-токены и keyed-хэши, поэтому производный индекс очищается и
перестраивается (сами GRC2-конверты открываются keyring'ом независимо).

Ограничения protected-профиля (честно, без ложных обещаний):
- доступен только точный lexical-поиск; semantic/hybrid явно недоступны и
  помечаются ``degraded_reason="protected_exact_only"``;
- нет обещаний морфологии/стемминга/префиксов — формы слова различаются;
- фильтры работают только по plaintext-by-design метаданным (project/agent/
  date/role), значения всегда параметризованы;
- при недоступном индексе нет plaintext-фолбэка в каталог (fail-closed).
"""
from __future__ import annotations

import hashlib
import hmac
import struct
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.crypto import (
    EnvelopeCodec,
    KeyProvider,
    Keyring,
    SCOPE_STORE,
    StoreType,
    root_fingerprint,
)
from web_chat.search.text import (
    NORMALIZER_VERSION,
    clean_text,
    exact_query_tokens,
    exact_tokens,
)

#: Версия ключа blind-токенов/keyed-хэшей (первая). Ротация = +1.
TOKEN_KEY_VERSION = 1
#: Версия профиля разметки/схемы protected-индекса.
PROFILE_VERSION = "grc2-v1"
#: Размер blind-токена в байтах (hex в FTS — 32 символа).
BLIND_TOKEN_BYTES = 16
#: Пределы безопасных фильтров (защита от раздувания/инъекций).
FILTER_ID_MAX = 256
FILTER_AGENT_MAX = 200
FILTER_DATE_MAX = 64

#: Явный список того, что в protected-индексе остаётся открытым текстом.
#: Всё остальное (тела, заголовки, векторы, токены, хэши) защищено.
PLAINTEXT_BY_DESIGN = (
    # Идентификаторы и метаданные для фильтрации/дедупликации/связей:
    "chats.context_id", "chats.root_id", "chats.project_id", "chats.agent_key",
    "chats.updated_at", "chats.file_size", "chats.file_mtime_ns",
    "chats.state", "chats.indexed_at", "chats.last_error", "chats.truncated",
    "messages.context_id", "messages.message_id", "messages.role",
    "messages.ord", "messages.ts", "messages.indexed_at",
    "chunks.context_id", "chunks.root_id", "chunks.project_id",
    "chunks.agent_key", "chunks.chunk_key(keyed)", "chunks.message_ids",
    "chunks.anchor_message_id", "chunks.role", "chunks.ord", "chunks.chars",
    "chunks.spans(message_id,role,timestamp,start,end)", "chunks.sealed",
    "chunks.updated_at", "chunks.text_hash(keyed)",
    "embeddings.text_hash(keyed)", "embeddings.model", "embeddings.dims",
    "embeddings.created_at",
    "deleted_contexts.context_id", "deleted_contexts.deleted_at",
    "meta(profile markers, versions, counters)",
    # Зашифрованные, но структурно видимые поля:
    "chats.title(GRC2 g2:)", "chunks.body(GRC2)", "embeddings.vector(GRC2)",
    "protected_titles.tokens(blind HMAC hex)",
    "chunks_fts.tokens(blind HMAC hex)",
)


def _hkdf(root_key: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt, info=info
    ).derive(root_key)


def derive_token_key(root_key: bytes, user_id: str, version: int = TOKEN_KEY_VERSION) -> bytes:
    """Per-user версионируемый K_tok (HKDF-SHA256, salt=user_id)."""
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("token key version must be an integer >= 1")
    info = f"grid:search-tok:v{version}".encode("utf-8")
    return _hkdf(bytes(root_key), user_id.encode("utf-8"), info)


def derive_hash_key(root_key: bytes, user_id: str, version: int = TOKEN_KEY_VERSION) -> bytes:
    """Per-user версионируемый K_hash для keyed text_hash/id."""
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id must be a non-empty string")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("token key version must be an integer >= 1")
    info = f"grid:search-hash:v{version}".encode("utf-8")
    return _hkdf(bytes(root_key), user_id.encode("utf-8"), info)


class ProtectedSearchProfile:
    """Инъектируемый профиль защищённого поискового индекса одного пользователя."""

    def __init__(
        self,
        *,
        provider: KeyProvider,
        user_id: str,
        keyring: Optional[Keyring] = None,
        codec: Optional[EnvelopeCodec] = None,
        token_key_version: int = TOKEN_KEY_VERSION,
        normalizer_version: str = NORMALIZER_VERSION,
        scope_id: str = "search-index",
    ) -> None:
        if not isinstance(user_id, str) or not user_id:
            raise ValueError("user_id must be a non-empty string")
        if not isinstance(token_key_version, int) or isinstance(token_key_version, bool) or token_key_version < 1:
            raise ValueError("token_key_version must be an integer >= 1")
        if not isinstance(normalizer_version, str) or not normalizer_version:
            raise ValueError("normalizer_version must be a non-empty string")
        if not isinstance(scope_id, str) or not scope_id:
            raise ValueError("scope_id must be a non-empty string")
        # fail-closed: без ROOT профиль не создаётся (RootKeyUnavailable).
        root_key = provider.root_key
        self._root_marker = root_fingerprint(root_key).hex()
        self.user_id = user_id
        self.token_key_version = int(token_key_version)
        self.normalizer_version = normalizer_version
        self.scope_id = scope_id
        self._k_tok = derive_token_key(root_key, user_id, self.token_key_version)
        self._k_hash = derive_hash_key(root_key, user_id, self.token_key_version)
        if codec is None:
            if keyring is None:
                raise ValueError("protected profile requires keyring or codec")
            codec = EnvelopeCodec(keyring, user_id=user_id, scope=SCOPE_STORE)
        self.codec = codec

    # -- метаданные профиля ----------------------------------------------------
    @property
    def profile_marker(self) -> str:
        root_marker = self._root_marker
        return (
            f"{PROFILE_VERSION}:{self.normalizer_version}:"
            f"v{self.token_key_version}:root-{root_marker}"
        )

    @property
    def capabilities(self) -> Dict[str, Any]:
        """Явный контракт возможностей protected-режима (без ложных обещаний)."""
        return {
            "profile": PROFILE_VERSION,
            "normalizer_version": self.normalizer_version,
            "token_key_version": self.token_key_version,
            "mode": "exact_lexical",
            "exact_tokens": True,
            "stemming": False,
            "prefix": False,
            "semantic": False,
            "hybrid": False,
            "plaintext_fallback": False,
        }

    # -- blind-токены ----------------------------------------------------------
    def blind_token(self, token: str) -> str:
        """HMAC-SHA256(K_tok, normalizer_version || token), 16 байт hex."""
        message = (self.normalizer_version + "\x00" + token).encode("utf-8")
        return hmac.new(self._k_tok, message, hashlib.sha256).hexdigest()[: BLIND_TOKEN_BYTES * 2]

    def blind_tokens(self, text: str) -> List[str]:
        """Уникальные blind-токены точных токенов текста (порядок сохранён)."""
        seen: Set[str] = set()
        result: List[str] = []
        for token in exact_tokens(text):
            blind = self.blind_token(token)
            if blind in seen:
                continue
            seen.add(blind)
            result.append(blind)
        return result

    def tokens_string(self, text: str) -> str:
        """Строка blind-токенов для FTS5 (только точные совпадения)."""
        return " ".join(self.blind_tokens(text))

    @staticmethod
    def _quote(term: str) -> str:
        return '"' + term.replace('"', '""') + '"'

    def fts_query(self, query: str, max_terms: int = 32) -> str:
        """FTS5 MATCH по blind-токенам: только точные термины, БЕЗ префикса ``*``.

        Пустой результат означает, что точных токенов в запросе нет.
        """
        tokens = exact_query_tokens(query, max_terms=max_terms)
        if not tokens:
            return ""
        parts: List[str] = []
        seen: Set[str] = set()
        for token in tokens:
            blind = self.blind_token(token)
            if blind in seen:
                continue
            seen.add(blind)
            parts.append(self._quote(blind))
        return " OR ".join(parts)

    # -- keyed хэши ------------------------------------------------------------
    def _hmac_hex(self, *parts: str) -> str:
        digest = hmac.new(self._k_hash, digestmod=hashlib.sha256)
        for part in parts:
            digest.update(part.encode("utf-8"))
            digest.update(b"\x00")
        return digest.hexdigest()

    def keyed_text_hash(self, text: str) -> str:
        """Keyed text_hash (вместо sha256 открытого текста)."""
        return self._hmac_hex(self.normalizer_version, "text", clean_text(text))

    def message_hash(self, role: str, text: str) -> str:
        """Keyed hash сообщения (role + текст) для диффа индексации."""
        return self._hmac_hex(self.normalizer_version, "message", str(role), clean_text(text))

    def content_sig(self, document_text: str) -> str:
        """Keyed подпись содержимого документа для backfill/stat-диффа."""
        return self._hmac_hex(self.normalizer_version, "content", clean_text(document_text))

    def chunk_key(
        self,
        context_id: str,
        ord_index: int,
        message_ids: Sequence[str],
        text_hash: str,
    ) -> str:
        """Keyed chunk_key (детерминированный, но без plaintext-оракула)."""
        joined = ",".join(str(mid) for mid in message_ids)
        return self._hmac_hex(
            self.normalizer_version,
            "chunk",
            str(context_id),
            str(int(ord_index)),
            joined,
            str(text_hash),
        )[:32]

    # -- GRC2 для chunks/title/vectors ----------------------------------------
    def _record_id_chunk(self, context_id: str, chunk_key: str) -> str:
        return f"chunk:{context_id}:{chunk_key}"

    def _record_id_title(self, context_id: str) -> str:
        return f"title:{context_id}"

    def _record_id_vector(self, text_hash: str, model: str) -> str:
        return f"vector:{text_hash}:{model}"

    def seal_chunk(self, context_id: str, chunk_key: str, text: str, *, rev: int) -> bytes:
        return self.codec.seal(
            store_type=StoreType.SEARCH,
            scope_id=self.scope_id,
            record_id=self._record_id_chunk(context_id, chunk_key),
            field="chunk",
            plaintext=text.encode("utf-8"),
            rev=rev,
        )

    def open_chunk(self, context_id: str, chunk_key: str, blob: bytes) -> str:
        raw = self.codec.open(
            blob,
            store_type=StoreType.SEARCH,
            scope_id=self.scope_id,
            record_id=self._record_id_chunk(context_id, chunk_key),
            field="chunk",
        )
        return raw.decode("utf-8")

    def seal_title(self, context_id: str, title: str, *, rev: int) -> str:
        """Заголовок в текстовом слое GRC2 (``g2:`` + base64url)."""
        if not title:
            return ""
        return self.codec.seal_text(
            store_type=StoreType.SEARCH,
            scope_id=self.scope_id,
            record_id=self._record_id_title(context_id),
            field="title",
            plaintext=title.encode("utf-8"),
            rev=rev,
        )

    def open_title(self, context_id: str, sealed: str) -> str:
        if not sealed:
            return ""
        raw = self.codec.open_text(
            sealed,
            store_type=StoreType.SEARCH,
            scope_id=self.scope_id,
            record_id=self._record_id_title(context_id),
            field="title",
        )
        return raw.decode("utf-8")

    def seal_vector(
        self, text_hash: str, model: str, blob: bytes, norm: float, *, rev: int
    ) -> bytes:
        """Вектор+норма в одном GRC2-конверте (на диске только шифртекст)."""
        packed = struct.pack(">d", float(norm)) + bytes(blob)
        return self.codec.seal(
            store_type=StoreType.SEARCH,
            scope_id=self.scope_id,
            record_id=self._record_id_vector(text_hash, model),
            field="vector",
            plaintext=packed,
            rev=rev,
        )

    def open_vector(self, text_hash: str, model: str, sealed: bytes) -> Tuple[bytes, float]:
        raw = self.codec.open(
            sealed,
            store_type=StoreType.SEARCH,
            scope_id=self.scope_id,
            record_id=self._record_id_vector(text_hash, model),
            field="vector",
        )
        if len(raw) < 8:
            raise ValueError("sealed vector payload is truncated")
        norm = struct.unpack(">d", raw[:8])[0]
        return raw[8:], float(norm)

    # -- безопасные фильтры ----------------------------------------------------
    @staticmethod
    def sanitize_filters(filters: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Пропустить только известные фильтры по plaintext-by-design полям.

        Неизвестные ключи отбрасываются, значения ограничиваются по типу и
        длине; SQL-параметризация выполняется в store (никакой склейки ввода).
        """
        if not isinstance(filters, dict):
            return {}
        clean: Dict[str, Any] = {}
        project_ids = filters.get("project_ids")
        if project_ids is not None:
            if isinstance(project_ids, (set, frozenset, list, tuple)):
                clean["project_ids"] = {
                    str(pid)[:FILTER_ID_MAX]
                    for pid in project_ids
                    if isinstance(pid, str) and pid
                }
            else:
                clean["project_ids"] = set()
        agent_key = filters.get("agent_key")
        if isinstance(agent_key, str) and 0 < len(agent_key) <= FILTER_AGENT_MAX:
            clean["agent_key"] = agent_key
        for key in ("date_from", "date_to"):
            value = filters.get(key)
            if isinstance(value, str) and 0 < len(value) <= FILTER_DATE_MAX:
                clean[key] = value
        return clean

    @staticmethod
    def sanitize_role(role: Optional[str]) -> Optional[str]:
        if role is None:
            return None
        if role in ("user", "assistant"):
            return role
        # Недопустимая роль в protected-режиме не расширяет выдачу.
        return "__invalid_role__"


__all__ = [
    "NORMALIZER_VERSION",
    "TOKEN_KEY_VERSION",
    "PROFILE_VERSION",
    "BLIND_TOKEN_BYTES",
    "PLAINTEXT_BY_DESIGN",
    "ProtectedSearchProfile",
    "derive_token_key",
    "derive_hash_key",
]
