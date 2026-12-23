"""Тесты защищённого (protected) профиля поискового индекса GRC2.

Покрывают:
- точный поиск RU/EN через HMAC blind-токены, единый версионируемый
  нормализатор и отсутствие обещаний стемминга/префиксов;
- per-user версионируемый K_tok и keyed text_hash (без plaintext-оракула);
- GRC2 для тел чанков, заголовков и векторов эмбеддингов;
- скан WAL/основного файла на отсутствие plaintext;
- явные ограничения protected-режима (semantic/hybrid недоступны, нет
  plaintext-фолбэка), безопасные фильтры и fail-closed без ROOT/профиля;
- сохранность legacy-режима по умолчанию.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from core.crypto import (
    EnvKeyProvider,
    Keyring,
    RootKeyUnavailable,
    StaticKeyProvider,
)
from schemas.config import SearchConfig
from web_chat.search.embeddings import pack_vector
from web_chat.search.protected import (
    PLAINTEXT_BY_DESIGN,
    ProtectedSearchProfile,
    derive_hash_key,
    derive_token_key,
)
from web_chat.search.service import SearchService
from web_chat.search.store import SearchStore, SearchStoreUnavailable
from web_chat.search.text import (
    NORMALIZER_VERSION,
    exact_query_tokens,
    exact_tokens,
    normalize_exact_text,
)


class FakeEmbedder:
    """Минимальный детерминированный эмбеддер для проверки GRC2 векторов."""

    def __init__(self, model: str = "fake/protected", dims: int = 8) -> None:
        self.model = model
        self.dims = dims

    def _vector(self, text: str) -> List[float]:
        vector = [0.0] * self.dims
        for index, token in enumerate(exact_tokens(text)[: self.dims]):
            vector[index] = float((sum(ord(ch) for ch in token) % 11) + 1) * 0.1
        if not any(vector):
            vector[0] = 0.001
        return vector

    async def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        return [self._vector(text) for text in texts]

    async def embed_query(self, text: str) -> List[float]:
        return self._vector(text)


def make_document(
    context_id: str,
    messages: Sequence[Dict[str, Any]],
    *,
    title: str = "",
    project_id: Optional[str] = None,
    agent_key: Optional[str] = None,
    updated_at: str = "2026-01-10T10:00:00",
) -> str:
    history = []
    for index, message in enumerate(messages):
        item = dict(message)
        item.setdefault("role", "user")
        meta = dict(item.get("metadata") or {})
        meta.setdefault("message_id", f"{context_id}-m{index}")
        item["metadata"] = meta
        item.setdefault("timestamp", updated_at)
        history.append(item)
    return json.dumps({
        "metadata": {
            "title": title,
            "project_id": project_id,
            "agent_key": agent_key,
        },
        "conversation_history": history,
        "updated_at": updated_at,
    }, ensure_ascii=False)


def make_settings(**overrides: Any) -> SearchConfig:
    values: Dict[str, Any] = {
        "enabled": True,
        "mode": "lexical",
        "rate_burst": 1000,
        "rate_per_minute": 100000,
        "debounce_seconds": 0.0,
        "backfill_pause_seconds": 0.0,
    }
    values.update(overrides)
    return SearchConfig(**values)


def make_profile(
    tmp_path: Path,
    *,
    user_id: str = "alice",
    root_key: Optional[bytes] = None,
    version: int = 1,
) -> tuple[ProtectedSearchProfile, Keyring, bytes]:
    root = root_key or os.urandom(32)
    provider = StaticKeyProvider(root)
    keyring = Keyring(tmp_path / "keys.sqlite", provider)
    profile = ProtectedSearchProfile(
        provider=provider,
        keyring=keyring,
        user_id=user_id,
        token_key_version=version,
    )
    return profile, keyring, root


def make_service(
    tmp_path: Path,
    docs: Dict[str, str],
    *,
    profile: Optional[ProtectedSearchProfile] = None,
    settings: Optional[SearchConfig] = None,
    embedder: Optional[Any] = None,
    catalog_search: Optional[Any] = None,
) -> SearchService:
    return SearchService(
        tmp_path / "search.sqlite",
        settings or make_settings(),
        protected=profile,
        read_document=lambda context_id: docs.get(context_id),
        exists_fn=lambda context_id: context_id in docs,
        ids_fn=lambda: set(docs),
        catalog_search=catalog_search,
        embedder=embedder,
        start_worker=False,
    )


def index_all(service: SearchService, docs: Dict[str, str]) -> None:
    for context_id in sorted(docs):
        service.indexer.index_context_sync(context_id)


# -- нормализатор и blind-токены ----------------------------------------------------
def test_versioned_normalizer_is_exact_and_casefolded() -> None:
    assert NORMALIZER_VERSION == "grid-norm-v1"
    assert normalize_exact_text("  ＣＡＴ\tКошки ") == "  cat\tкошки "
    # Стоп-слова и однобуквенные токены отбрасываются, формы не сливаются.
    assert exact_tokens("Ёлка, CAT! the и кот") == ["ёлка", "cat", "кот"]
    assert exact_query_tokens("кошки кошки кот", max_terms=2) == ["кошки", "кот"]
    # Стемминга нет: разные формы дают разные токены.
    assert exact_tokens("кошки") != exact_tokens("кошка")
    assert exact_tokens("running") != exact_tokens("run")


def test_per_user_and_versioned_keys_differ(tmp_path: Path) -> None:
    root = os.urandom(32)
    alice, kr_a, _ = make_profile(tmp_path / "a", user_id="alice", root_key=root, version=1)
    bob, kr_b, _ = make_profile(tmp_path / "b", user_id="bob", root_key=root, version=1)
    alice_v2, kr_c, _ = make_profile(
        tmp_path / "c", user_id="alice", root_key=root, version=2
    )
    try:
        # per-user K_tok: одинаковый токен -> разные blind-токены у пользователей.
        assert alice.blind_token("кошки") != bob.blind_token("кошки")
        assert alice.keyed_text_hash("секрет") != bob.keyed_text_hash("секрет")
        # версия ключа меняет и токены, и keyed-хэши.
        assert alice.blind_token("кошки") != alice_v2.blind_token("кошки")
        assert alice.keyed_text_hash("секрет") != alice_v2.keyed_text_hash("секрет")
        assert alice.profile_marker != alice_v2.profile_marker
        # K_tok/K_hash — разные домены.
        assert derive_token_key(root, "alice", 1) != derive_hash_key(root, "alice", 1)
        # blind-токен: 16 байт hex, не содержит plaintext.
        blind = alice.blind_token("кошки")
        assert len(blind) == 32 and all(c in "0123456789abcdef" for c in blind)
        assert "кошки" not in blind
    finally:
        for keyring in (kr_a, kr_b, kr_c):
            keyring.close()


def test_protected_profile_fails_closed_without_root(tmp_path: Path) -> None:
    provider = EnvKeyProvider(environ={})
    with pytest.raises(RootKeyUnavailable):
        ProtectedSearchProfile(provider=provider, user_id="alice", keyring=None)
    # Явный список plaintext-by-design не пуст и перечисляет ключевые поля.
    joined = "\n".join(PLAINTEXT_BY_DESIGN)
    assert "chats.title(GRC2 g2:)" in joined
    assert "chunks.body(GRC2)" in joined
    assert "embeddings.vector(GRC2)" in joined


# -- exact RU/EN поиск без стемминга/префиксов -------------------------------------
@pytest.mark.asyncio
async def test_exact_ru_en_search_without_stemming_or_prefix(tmp_path: Path) -> None:
    profile, keyring, _ = make_profile(tmp_path)
    docs = {
        "ctx-ru": make_document(
            "ctx-ru",
            [{"content": "Кошки спят на подоконнике, котёнок играет."}],
            title="Домашние кошки",
        ),
        "ctx-en": make_document(
            "ctx-en",
            [{"content": "The running service writes errors quickly"}],
            title="Service logs",
        ),
    }
    service = make_service(tmp_path, docs, profile=profile)
    try:
        index_all(service, docs)

        # RU exact (регистр и NFKC нормализуются единым нормализатором).
        ru = await service.search("кошки")
        assert [r["context_id"] for r in ru["results"]] == ["ctx-ru"]
        assert ru["results"][0]["snippet"]["highlights"]
        assert (await service.search("КОШКИ"))["results"]
        # Заголовок ищется через blind-токены.
        title_hit = await service.search("домашние")
        assert [r["context_id"] for r in title_hit["results"]] == ["ctx-ru"]

        # Никакого стемминга: другая форма слова не находится.
        assert (await service.search("кошка"))["results"] == []
        assert (await service.search("котенок"))["results"] == []
        # Никакого префикса: обрезанный токен не находится.
        assert (await service.search("кош"))["results"] == []
        assert (await service.search("кот"))["results"] == []

        # EN exact.
        en = await service.search("running")
        assert [r["context_id"] for r in en["results"]] == ["ctx-en"]
        assert (await service.search("service"))["results"]
        # Нет стемминга/префикса в EN.
        assert (await service.search("run"))["results"] == []
        assert (await service.search("runn"))["results"] == []
        assert (await service.search("logs"))["results"]  # точный токен заголовка
        assert (await service.search("log"))["results"] == []
        # NFKC-совместимая запись находит точный токен.
        assert (await service.search("ＲＵＮＮＩＮＧ"))["results"]
        # Стоп-слова не дают ложных совпадений.
        assert (await service.search("the и"))["results"] == []
    finally:
        service.close()
        keyring.close()


@pytest.mark.asyncio
async def test_protected_index_has_no_plaintext_tokens_or_hashes(tmp_path: Path) -> None:
    profile, keyring, _ = make_profile(tmp_path)
    text = "Уникальныйсекрет secretword"
    docs = {"ctx": make_document("ctx", [{"content": text}], title="Секретный заголовок")}
    service = make_service(tmp_path, docs, profile=profile)
    try:
        index_all(service, docs)
        raw_db = tmp_path / "search.sqlite"
        with sqlite3.connect(str(raw_db)) as conn:
            conn.row_factory = sqlite3.Row
            msg = conn.execute("SELECT text_hash FROM messages").fetchone()
            chunk = conn.execute(
                "SELECT text_hash, chunk_key, body, sealed FROM chunks"
            ).fetchone()
            title_row = conn.execute(
                "SELECT title, title_norm FROM chats"
            ).fetchone()
            tokens_row = conn.execute(
                "SELECT tokens FROM protected_titles"
            ).fetchone()
            # FTS5 contentless: проверяем сам MATCH, а не SELECT tokens.
            blind_hit = conn.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
                ('"' + profile.blind_token("уникальныйсекрет") + '"',),
            ).fetchall()
            plain_hit = conn.execute(
                "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
                ('"уникальныйсекрет"',),
            ).fetchall()

        # Хэши keyed: это не sha256 открытого текста.
        plain_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        assert msg["text_hash"] != plain_sha
        assert chunk["text_hash"] != plain_sha
        assert chunk["chunk_key"] != hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
        assert chunk["text_hash"] == profile.keyed_text_hash(text)

        # FTS-индекс матчится только blind-токеном, plaintext не находится.
        assert blind_hit
        assert plain_hit == []
        # Заголовок: GRC2 g2: и пустой plaintext title_norm.
        assert title_row["title"].startswith("g2:")
        assert "заголовок" not in title_row["title"].lower()
        assert title_row["title_norm"] == ""
        assert tokens_row["tokens"].strip()
        # Тело — GRC2.
        assert bytes(chunk["body"]).startswith(b"GRC2")
        assert int(chunk["sealed"]) == 1
    finally:
        service.close()
        keyring.close()


# -- GRC2 chunks/title/vectors ------------------------------------------------------
@pytest.mark.asyncio
async def test_grc2_chunks_title_and_vectors_roundtrip(tmp_path: Path) -> None:
    profile, keyring, _ = make_profile(tmp_path)
    docs = {
        "ctx": make_document(
            "ctx",
            [{"content": "Защищённое тело про кошек и docker"}],
            title="Защищённый заголовок",
        )
    }
    # mode=hybrid нужен только индексатору, чтобы записать векторы; поиск в
    # protected-режиме всё равно остаётся точным lexical (см. следующий тест).
    service = make_service(
        tmp_path,
        docs,
        profile=profile,
        settings=make_settings(mode="hybrid"),
        embedder=FakeEmbedder(),
    )
    try:
        index_all(service, docs)
        raw_db = tmp_path / "search.sqlite"
        with sqlite3.connect(str(raw_db)) as conn:
            conn.row_factory = sqlite3.Row
            chunk = conn.execute(
                "SELECT context_id, chunk_key, body, sealed FROM chunks"
            ).fetchone()
            chat = conn.execute("SELECT context_id, title FROM chats").fetchone()
            emb = conn.execute(
                "SELECT text_hash, model, dims, vector, norm FROM embeddings"
            ).fetchone()
        assert chunk is not None and chat is not None and emb is not None
        assert bytes(chunk["body"]).startswith(b"GRC2")
        assert chat["title"].startswith("g2:")
        assert bytes(emb["vector"]).startswith(b"GRC2")
        assert float(emb["norm"]) == 0.0  # норма внутри GRC2, не plaintext

        # Штатные методы store расшифровывают и возвращают plaintext в памяти.
        detail = service.store.chunk_details([1])[1]
        assert "Защищённое тело" in detail["text"]
        assert detail["title"] == "Защищённый заголовок"

        page = service.store.dense_candidates_page(
            emb["model"], batch_size=10
        )
        assert page
        row = page[0]
        assert row["vector"] and row["norm"] > 0.0
        assert len(row["vector"]) == int(emb["dims"]) * 4

        # Прямая проверка привязки GRC2: профиль открывает, чужой — нет.
        assert "Защищённое тело" in profile.open_chunk(
            chunk["context_id"], chunk["chunk_key"], bytes(chunk["body"])
        )
        assert profile.open_title(chat["context_id"], chat["title"]) == "Защищённый заголовок"
        bob, kr_b, _ = make_profile(tmp_path / "bob", user_id="bob", root_key=None)
        try:
            with pytest.raises(Exception):
                bob.open_chunk(chunk["context_id"], chunk["chunk_key"], bytes(chunk["body"]))
        finally:
            kr_b.close()

        # Protected-поиск остаётся точным lexical, несмотря на mode=hybrid.
        result = await service.search("кошек")
        assert result["mode"] == "lexical"
        assert result["degraded"] is True
        assert result["degraded_reason"] == "protected_exact_only"
        assert [r["context_id"] for r in result["results"]] == ["ctx"]
    finally:
        service.close()
        keyring.close()


# -- WAL plaintext scan -------------------------------------------------------------
@pytest.mark.asyncio
async def test_wal_and_main_file_have_no_plaintext(tmp_path: Path) -> None:
    profile, keyring, _ = make_profile(tmp_path)
    secrets = ["уникальныйсекрет", "topsecretword", "секретныйзаголовок"]
    docs = {
        "ctx-secret": make_document(
            "ctx-secret",
            [{"content": "уникальныйсекрет topsecretword в теле"}],
            title="секретныйзаголовок",
        )
    }
    service = make_service(tmp_path, docs, profile=profile)
    try:
        index_all(service, docs)
        # Поиск тоже не должен оставлять plaintext запроса в файлах.
        await service.search("уникальныйсекрет")
        main = tmp_path / "search.sqlite"
        candidates = [main] + [
            Path(str(main) + suffix)
            for suffix in ("-wal", "-shm", "-journal")
            if Path(str(main) + suffix).exists()
        ]
        assert any(p.name.endswith("-wal") for p in candidates), "WAL должен существовать"
        for path in candidates:
            blob = path.read_bytes().lower()
            for secret in secrets:
                assert secret.encode("utf-8").lower() not in blob, (
                    f"plaintext {secret!r} найден в {path.name}"
                )
        # Контроль: поиск по секрету всё ещё работает через blind-токены.
        found = await service.search("уникальныйсекрет")
        assert [r["context_id"] for r in found["results"]] == ["ctx-secret"]
        assert "уникальныйсекрет" in found["results"][0]["snippet"]["text"]
    finally:
        service.close()
        keyring.close()


# -- ограничения protected-режима, безопасные фильтры, версии ----------------------
@pytest.mark.asyncio
async def test_protected_capabilities_and_no_plaintext_fallback(tmp_path: Path) -> None:
    profile, keyring, _ = make_profile(tmp_path)
    docs = {"ctx": make_document("ctx", [{"content": "кошки и собаки"}], title="Животные")}
    catalog_calls: List[str] = []

    def catalog_search(query: str, limit: int) -> List[dict]:
        catalog_calls.append(query)
        return [{"id": "ctx", "metadata": {}, "messages": []}]

    service = make_service(
        tmp_path,
        docs,
        profile=profile,
        settings=make_settings(mode="hybrid"),
        embedder=FakeEmbedder(),
        catalog_search=catalog_search,
    )
    try:
        index_all(service, docs)
        result = await service.search("кошки", mode="hybrid")
        assert result["mode"] == "lexical"
        assert result["degraded"] is True
        assert result["degraded_reason"] == "protected_exact_only"
        assert result["protected"] is True
        caps = result["capabilities"]
        assert caps["mode"] == "exact_lexical"
        assert caps["exact_tokens"] is True
        assert caps["stemming"] is False
        assert caps["prefix"] is False
        assert caps["semantic"] is False
        assert caps["hybrid"] is False
        assert caps["plaintext_fallback"] is False
        assert [r["context_id"] for r in result["results"]] == ["ctx"]

        # Индекс недоступен: в protected-режиме нет plaintext-фолбэка в каталог.
        service.store._fts = False
        degraded = await service.search("кошки")
        assert degraded["degraded"] is True
        assert degraded["degraded_reason"] == "index_unavailable"
        assert degraded["results"] == []
        assert catalog_calls == []
    finally:
        service.close()
        keyring.close()


@pytest.mark.asyncio
async def test_protected_safe_filters_and_injection_are_literal(tmp_path: Path) -> None:
    profile, keyring, _ = make_profile(tmp_path)
    docs = {
        "ctx-a": make_document(
            "ctx-a",
            [
                {"role": "user", "content": "маркер альфа"},
                {"role": "assistant", "content": "ответ альфа"},
            ],
            title="А",
            project_id="prj-1",
            agent_key="coder",
            updated_at="2026-01-10T10:00:00",
        ),
        "ctx-b": make_document(
            "ctx-b",
            [{"role": "user", "content": "маркер бета"}],
            title="Б",
            project_id="prj-2",
            agent_key="ops",
            updated_at="2026-02-10T10:00:00",
        ),
    }
    service = make_service(tmp_path, docs, profile=profile)
    try:
        index_all(service, docs)
        assert {
            r["context_id"] for r in (await service.search("маркер"))["results"]
        } == {"ctx-a", "ctx-b"}
        assert [
            r["context_id"]
            for r in (await service.search("маркер", project_ids={"prj-1"}))["results"]
        ] == ["ctx-a"]
        assert [
            r["context_id"]
            for r in (await service.search("маркер", agent_key="ops"))["results"]
        ] == ["ctx-b"]
        assert [
            r["context_id"]
            for r in (await service.search("маркер", date_from="2026-02-01"))["results"]
        ] == ["ctx-b"]
        assert [
            r["context_id"]
            for r in (await service.search("маркер", role="assistant"))["results"]
        ] == ["ctx-a"]
        # SQL-инъекция в значении фильтра — литерал, а не код.
        assert (
            await service.search("маркер", agent_key="' OR 1=1 --")
        )["results"] == []
        # Недопустимая роль в protected-режиме не расширяет выдачу.
        assert (await service.search("маркер", role="system"))["results"] == []
        # sanitize_filters отбрасывает неизвестные ключи и ограничивает типы.
        clean = ProtectedSearchProfile.sanitize_filters({
            "agent_key": "coder",
            "project_ids": ["prj-1", "x" * 300],
            "raw_sql": "DROP TABLE chunks",
            "date_from": "2026-01-01",
        })
        assert set(clean) == {"agent_key", "project_ids", "date_from"}
        assert all(len(pid) <= 256 for pid in clean["project_ids"])
    finally:
        service.close()
        keyring.close()


@pytest.mark.asyncio
async def test_token_key_version_rotation_purges_and_rebuilds(tmp_path: Path) -> None:
    root = os.urandom(32)
    profile_v1, kr1, _ = make_profile(tmp_path, root_key=root, version=1)
    docs = {"ctx": make_document("ctx", [{"content": "кошки на окне"}], title="Кошки")}
    first = make_service(tmp_path, docs, profile=profile_v1)
    try:
        index_all(first, docs)
        assert (await first.search("кошки"))["results"]
    finally:
        first.close()
        kr1.close()

    # Та же ROOT/БД, но новая версия ключа blind-токенов: профиль меняет
    # маркер, производный индекс очищается и требует переиндексации.
    profile_v2, kr2, _ = make_profile(tmp_path, root_key=root, version=2)
    second = make_service(tmp_path, docs, profile=profile_v2)
    try:
        assert second.store.stats()["chunks"] == 0
        assert (await second.search("кошки"))["results"] == []
        index_all(second, docs)
        assert [r["context_id"] for r in (await second.search("кошки"))["results"]] == [
            "ctx"
        ]
    finally:
        second.close()
        kr2.close()


def test_protected_db_refuses_opening_without_profile(tmp_path: Path) -> None:
    profile, keyring, _ = make_profile(tmp_path)
    docs = {"ctx": make_document("ctx", [{"content": "кошки"}])}
    service = make_service(tmp_path, docs, profile=profile)
    try:
        index_all(service, docs)
    finally:
        service.close()
    try:
        with pytest.raises(SearchStoreUnavailable):
            SearchStore(tmp_path / "search.sqlite")
    finally:
        keyring.close()


def test_legacy_mode_remains_default_and_plaintext(tmp_path: Path) -> None:
    docs = {"ctx": make_document("ctx", [{"content": "кошки"}], title="Легаси")}
    service = make_service(tmp_path, docs, profile=None)
    try:
        index_all(service, docs)
        with sqlite3.connect(str(tmp_path / "search.sqlite")) as conn:
            title = conn.execute("SELECT title FROM chats").fetchone()[0]
            body = bytes(conn.execute("SELECT body FROM chunks").fetchone()[0])
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        assert title == "Легаси"
        assert body[:2] == b"\x1f\x8b"  # gzip legacy, без GRC2
        assert "protected_profile" not in meta
        assert service.store.stats()["protected"] is False
    finally:
        service.close()


def test_root_rotation_changes_profile_and_requires_reindex(tmp_path):
    """Смена активного ROOT очищает blind-index до явной переиндексации."""
    import asyncio

    from core.crypto import Keyring, StaticKeyProvider

    old_provider = StaticKeyProvider.generate()
    old_keyring = Keyring(tmp_path / "keys.sqlite", old_provider)
    old_profile = ProtectedSearchProfile(
        provider=old_provider, user_id="user", keyring=old_keyring,
    )
    docs = {"rotation-root": make_document("rotation-root", [{"content": "Уникальный маркер проекта"}])}
    first = make_service(tmp_path, docs, profile=old_profile)
    index_all(first, docs)
    old_marker = old_profile.profile_marker
    first.store.close()
    old_keyring.close()

    new_provider = StaticKeyProvider.generate()
    rotated_provider = StaticKeyProvider(new_provider.root_key, old_provider.root_key)
    rotated_keyring = Keyring(tmp_path / "keys.sqlite", rotated_provider)
    rotated_profile = ProtectedSearchProfile(
        provider=rotated_provider, user_id="user", keyring=rotated_keyring,
    )
    second = make_service(tmp_path, docs, profile=rotated_profile)
    assert rotated_profile.profile_marker != old_marker
    # Производный индекс очищен: старые HMAC-токены не используются с новым ROOT.
    assert asyncio.run(second.search("маркер", mode="lexical"))["results"] == []
    index_all(second, docs)
    assert asyncio.run(second.search("маркер", mode="lexical"))["results"]
    second.store.close()
    rotated_keyring.close()
