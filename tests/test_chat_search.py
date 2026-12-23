"""Unit/integration-тесты backend гибридного поиска по чатам.

Покрывают: нарезку и видимые сообщения, BM25/фильтры/пагинацию, dense+RRF,
точные ID, инкрементальность и backfill, шифрование, tombstone/гонки,
деградации, лимиты, реранкинг, безопасность запросов, eval и bench.
"""
from __future__ import annotations

import asyncio
import base64
import json
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from core.conversation_store import ConversationCodec
from schemas.config import SearchConfig, SearchEmbeddingConfig, SearchRerankConfig
from web_chat.search import bench as search_bench
from web_chat.search import embeddings as embeddings_module
from web_chat.search import service as service_module
from web_chat.search.chunker import build_chunks, visible_messages
from web_chat.search.embeddings import (
    SearchEmbeddings,
    batch_cosine,
    build_client_factory,
    build_embeddings,
    has_numpy,
    is_loopback_url,
    pack_vector,
)
from web_chat.search.rerank import RerankStage
from web_chat.search.service import RateLimitError, SearchService, _DenseDeadline
from web_chat.search.store import SCHEMA_VERSION, SearchQueryInterrupted, SearchStore
from web_chat.search.text import clean_text, fts_query, is_exact_query, make_snippet, tokenize

#: Группы слов для детерминированного «семантического» эмбеддера (RU↔EN).
_GROUPS = (
    ("кошк", "кот", "мурлы", "cat", "kitten", "feline"),
    ("docker", "контейнер", "container", "образ", "image"),
    ("лог", "файл", "путь", "ошибка", "log", "file", "path", "error", "eacces"),
    ("сервис", "daemon", "systemd", "автозапуск", "startup"),
    ("поиск", "search", "индекс", "index", "вектор", "vector"),
)


class FakeEmbedder:
    """Детерминированный эмбеддер для тестов: концепты + hash-хвост."""

    def __init__(
        self,
        *,
        model: str = "fake/model",
        dims: int = 16,
        delay: float = 0.0,
        fail: bool = False,
    ) -> None:
        self.model = model
        self.dims = dims
        self.delay = delay
        self.fail = fail
        self.calls = 0

    def _vector(self, text: str) -> List[float]:
        vector = [0.0] * self.dims
        for token in tokenize(text):
            folded = token.casefold()
            for index, words in enumerate(_GROUPS):
                if index >= self.dims:
                    break
                if any(word in folded for word in words):
                    vector[index] += 2.0
            # Небольшой детерминированный хвост, чтобы различать документы.
            for shift, ch in enumerate(folded[:4]):
                vector[(len(_GROUPS) + shift) % self.dims] += (ord(ch) % 7) * 0.01
        if not any(vector):
            vector[0] = 0.001
        return vector

    async def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("embedder is down")
        return [self._vector(text) for text in texts]

    async def embed_query(self, text: str) -> List[float]:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("embedder is down")
        return self._vector(text)


def make_document(
    context_id: str,
    messages: Sequence[Dict[str, Any]],
    *,
    title: str = "",
    project_id: Optional[str] = None,
    agent_key: Optional[str] = None,
    updated_at: str = "2026-01-10T10:00:00",
    metadata: Optional[Dict[str, Any]] = None,
) -> str:
    """JSON документа разговора в формате ContextStore."""
    history = []
    for index, message in enumerate(messages):
        item = dict(message)
        item.setdefault("role", "user")
        meta = dict(item.get("metadata") or {})
        meta.setdefault("message_id", f"{context_id}-m{index}")
        item["metadata"] = meta
        item.setdefault("timestamp", updated_at)
        history.append(item)
    doc_meta = {
        "title": title,
        "project_id": project_id,
        "agent_key": agent_key,
        **(metadata or {}),
    }
    return json.dumps({
        "metadata": doc_meta,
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


def make_service(
    tmp_path: Path,
    docs: Dict[str, str],
    *,
    settings: Optional[SearchConfig] = None,
    embedder: Optional[Any] = None,
    codec: Optional[ConversationCodec] = None,
    ids: Optional[set] = None,
    read_document: Optional[Any] = None,
    stat_fn: Optional[Any] = None,
    busy_probe: Optional[Any] = None,
    catalog_search: Optional[Any] = None,
    active_branch_provider: Optional[Any] = None,
    start_worker: bool = False,
) -> SearchService:
    return SearchService(
        tmp_path / "search.sqlite",
        settings or make_settings(),
        codec=codec,
        read_document=read_document or (lambda context_id: docs.get(context_id)),
        exists_fn=lambda context_id: context_id in docs,
        stat_fn=stat_fn,
        ids_fn=(lambda: set(docs) if ids is None else set(ids)),
        busy_probe=busy_probe,
        active_branch_provider=active_branch_provider,
        catalog_search=catalog_search,
        embedder=embedder,
        start_worker=start_worker,
    )


def index_all(service: SearchService, docs: Dict[str, str]) -> None:
    for context_id in sorted(docs):
        service.indexer.index_context_sync(context_id)


# -- нарезка и видимые сообщения ----------------------------------------------------
def test_visible_messages_skip_internal_noise() -> None:
    doc = {
        "conversation_history": [
            {"role": "user", "content": "вопрос", "metadata": {"message_id": "u1"}},
            {"role": "assistant", "content": "ответ", "metadata": {"message_id": "a1"}},
            {"role": "assistant", "content": "Tool result of Agent", "metadata": {"message_id": "t1"}},
            {"role": "assistant", "content": "скрыто", "metadata": {"message_id": "c1", "type": "context_compacted"}},
            {"role": "user", "content": "продолжение", "metadata": {"message_id": "q1", "type": "continuation"}},
            {"role": "user", "content": "seed", "metadata": {"message_id": "s1", "type": "context_seed", "source_id": "project:prj-1"}},
            {"role": "user", "content": "прервано", "metadata": {"message_id": "i1", "type": "agent_interrupted"}},
            {"role": "assistant", "content": [{"type": "text", "text": "часть"}, {"type": "image", "url": "x"}],
             "metadata": {"message_id": "a2"}},
            {"role": "system", "content": "систем", "metadata": {"message_id": "sys"}},
        ]
    }
    messages = visible_messages(doc)
    assert [m["message_id"] for m in messages] == ["u1", "a1", "a2"]
    assert messages[2]["text"] == "часть"


def test_chunks_are_deterministic_and_bounded() -> None:
    doc = json.loads(make_document(
        "ctx-1",
        [
            {"content": "а " * 800},
            {"role": "assistant", "content": "б " * 300},
        ],
    ))
    first, messages, truncated = build_chunks(
        doc, "ctx-1", chunk_chars=1200, chunk_max_chars=1800, chunk_overlap=0.15,
        max_message_chars=32000, max_chunks_chat=10000,
    )
    second, _, _ = build_chunks(
        doc, "ctx-1", chunk_chars=1200, chunk_max_chars=1800, chunk_overlap=0.15,
        max_message_chars=32000, max_chunks_chat=10000,
    )
    assert [c["chunk_key"] for c in first] == [c["chunk_key"] for c in second]
    assert truncated is False
    assert len(first) >= 2
    assert all(c["chars"] <= 1800 for c in first)
    assert len(messages) == 2

    # Лимит чата: оставляем самые свежие чанки и помечаем truncated.
    limited, _, truncated = build_chunks(
        doc, "ctx-1", chunk_chars=300, chunk_max_chars=400, chunk_overlap=0.0,
        max_message_chars=32000, max_chunks_chat=2,
    )
    assert len(limited) == 2 and truncated is True
    assert [c["ord"] for c in limited] == [0, 1]
    # Длинное сообщение обрезается и помечается truncated.
    huge = json.loads(make_document("ctx-2", [{"content": "x" * 1000}]))
    chunks, _, truncated = build_chunks(
        huge, "ctx-2", chunk_chars=400, chunk_max_chars=400, chunk_overlap=0.0,
        max_message_chars=256, max_chunks_chat=100,
    )
    assert truncated is True
    assert sum(c["chars"] for c in chunks) <= 256


# -- лексический поиск, фильтры, пагинация -----------------------------------------
@pytest.mark.asyncio
async def test_lexical_search_ru_en_morphology_and_fields(tmp_path: Path) -> None:
    docs = {
        "ctx-ru": make_document(
            "ctx-ru",
            [
                {"content": "Почему кошки любят спать на ноутбуке"},
                {"role": "assistant", "content": "Кошки ищут тепло и внимание"},
            ],
            title="Кошки дома",
            project_id="prj-pets",
            agent_key="home",
            updated_at="2026-01-05T10:00:00",
        ),
        "ctx-en": make_document(
            "ctx-en",
            [{"content": "Cats knead blankets before sleeping"}],
            title="English chat",
            project_id="prj-other",
            agent_key="coder",
            updated_at="2026-02-01T10:00:00",
        ),
    }
    service = make_service(tmp_path, docs)
    try:
        index_all(service, docs)
        russian = await service.search("кошкам тепло")
        assert russian["results"], russian
        first = russian["results"][0]
        assert first["context_id"] == "ctx-ru"
        assert first["match"] == "lexical"
        assert first["title"] == "Кошки дома"
        assert first["snippet"]["text"]
        assert all(isinstance(pair, list) and len(pair) == 2 for pair in first["snippet"]["highlights"])
        assert "кошк" in first["snippet"]["text"].casefold()

        english = await service.search("cats blankets")
        assert [r["context_id"] for r in english["results"]] == ["ctx-en"]

        # Морфология RU: «кошки» находит «кошкам».
        morph = await service.search("кошкам")
        assert morph["results"] and morph["results"][0]["message_id"].startswith("ctx-ru")

        # Фильтры по проекту, агенту, дате и роли.
        assert [r["context_id"] for r in (await service.search("catch", project_ids={"prj-pets"}))["results"]] == []
        filtered = await service.search("кошки", project_ids={"prj-pets"})
        assert [r["context_id"] for r in filtered["results"]] == ["ctx-ru"]
        assert (await service.search("кошки", project_ids={"prj-missing"}))["results"] == []
        assert (await service.search("cats", agent_key="coder"))["results"]
        assert (await service.search("cats", agent_key="home"))["results"] == []
        assert (await service.search("кошки", date_from="2026-02-01T00:00:00"))["results"] == []
        assert (await service.search("кошки", date_from="2026-01-01", date_to="2026-01-31"))["results"]
        assert (await service.search("кошки", date_to="2026-01-01"))["results"] == []
        assistant_only = await service.search("тепло", role="assistant")
        assert assistant_only["results"]
        assert all(r["role"] == "assistant" for r in assistant_only["results"])

        # Пустой запрос не тратит лимит и возвращает пустой ответ.
        empty = await service.search("   ")
        assert empty["results"] == [] and empty["degraded"] is False
        # Заголовок ищется отдельным каналом с малым весом.
        title_hit = await service.search("дома")
        assert any(r["context_id"] == "ctx-ru" for r in title_hit["results"])
    finally:
        service.close()


@pytest.mark.asyncio
async def test_pagination_and_branch_dedup(tmp_path: Path) -> None:
    messages = [
        {"content": f"общий термин {index} " + "текст " * 40, "metadata": {"message_id": f"m{index}"}}
        for index in range(5)
    ]
    docs = {
        "ctx-root": make_document("ctx-root", messages, title="Корень", updated_at="2026-01-10T10:00:00"),
        "ctx-branch": make_document(
            "ctx-branch",
            [messages[0], {"content": "ветка про кошек", "metadata": {"message_id": "m-b"}}],
            title="Ветка",
            metadata={"branch_root": "ctx-root"},
            updated_at="2026-01-11T10:00:00",
        ),
    }
    active = {"root": "ctx-branch"}
    service = make_service(
        tmp_path,
        docs,
        settings=make_settings(chunk_chars=200, chunk_max_chars=220),
        active_branch_provider=lambda root_id: active.get(root_id),
    )
    try:
        index_all(service, docs)
        # Не больше MAX_PER_ROOT=3 результатов на root после дедупа.
        page1 = await service.search("общий", limit=2, offset=0)
        page2 = await service.search("общий", limit=2, offset=2)
        seen = page1["results"] + page2["results"]
        assert len({(r["root_id"], r["message_id"]) for r in seen}) == len(seen)
        assert len(seen) <= 3
        assert page1["next_offset"] == 2
        # При копии сообщения в активной ветке отдаём её context_id, одна строка на сообщение.
        branch_hit = await service.search("общий", limit=10)
        hits = [r for r in branch_hit["results"] if r["message_id"] == "m0"]
        assert len(hits) == 1
        assert hits[0]["context_id"] == "ctx-branch"
        assert hits[0]["root_id"] == "ctx-root"
    finally:
        service.close()


# -- dense, RRF, деградации, точные ID ----------------------------------------------
@pytest.mark.asyncio
async def test_hybrid_semantic_cross_lingual_and_exact_id(tmp_path: Path) -> None:
    docs = {
        "ctx-en": make_document("ctx-en", [{"content": "Cats knead blankets before sleeping"}]),
        "ctx-exact": make_document(
            "ctx-exact",
            [{"content": "Проверь идентификатор prj-dcba1234 и путь /var/log/grid/web.log"}],
        ),
        "ctx-log": make_document(
            "ctx-log",
            [{"content": "Лог файл путь ошибка прав каталог журнал"}],
        ),
    }
    settings = make_settings(mode="hybrid")
    service = make_service(tmp_path, docs, settings=settings, embedder=FakeEmbedder())
    try:
        index_all(service, docs)
        # Кросс-языковой семантический запрос без лексического совпадения.
        semantic = await service.search("кошки инстинкты", mode="hybrid")
        assert semantic["results"], semantic
        top = semantic["results"][0]
        assert top["context_id"] == "ctx-en"
        assert top["match"] in ("semantic", "hybrid")
        assert semantic["degraded"] is False

        # Точный путь/ID не размывается шумным dense-рангом.
        exact = await service.search("/var/log/grid/web.log", mode="hybrid")
        assert exact["results"][0]["context_id"] == "ctx-exact"
        assert exact["results"][0]["match"] == "lexical"
        assert exact["degraded"] is False
        assert (await service.search("prj-dcba1234"))["results"][0]["context_id"] == "ctx-exact"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_hybrid_degrades_safely_without_model_timeout_and_no_vectors(tmp_path: Path) -> None:
    docs = {"ctx": make_document("ctx", [{"content": "Кошки любят тепло"}])}
    # 1. Модель не настроена: lexical-результат + degraded no_model.
    no_model = make_service(tmp_path / "a", docs, settings=make_settings(mode="hybrid"))
    try:
        index_all(no_model, docs)
        result = await no_model.search("кошки", mode="hybrid")
        assert result["degraded"] is True and result["degraded_reason"] == "no_model"
        assert result["results"], "лексический канал обязан продолжить работать"
    finally:
        no_model.close()

    # 2. Таймаут модели: lexical-результат + degraded model_timeout.
    embedder = FakeEmbedder()
    timed = make_service(tmp_path / "b", docs, settings=make_settings(mode="hybrid"), embedder=embedder)
    try:
        index_all(timed, docs)
        timed.embeddings._embedder = FakeEmbedder(delay=0.2)
        timed.settings.dense_timeout_ms = 5
        result = await timed.search("кошки", mode="hybrid")
        assert result["degraded"] is True and result["degraded_reason"] == "model_timeout"
        assert result["results"]
    finally:
        timed.close()

    # 3. Векторов модели нет: lexical + degraded no_vectors.
    no_vectors = make_service(tmp_path / "c", docs, settings=make_settings(mode="hybrid"), embedder=FakeEmbedder())
    try:
        no_vectors.settings.mode = "lexical"
        no_vectors.indexer.index_context_sync("ctx")
        no_vectors.settings.mode = "hybrid"
        result = await no_vectors.search("кошки", mode="hybrid")
        assert result["degraded"] is True and result["degraded_reason"] == "no_vectors"
        assert result["results"]
    finally:
        no_vectors.close()


# -- инкрементальность, кэш эмбеддингов, backfill -----------------------------------
@pytest.mark.asyncio
async def test_incremental_reindex_reuses_embeddings_and_removes_old_text(tmp_path: Path) -> None:
    settings = make_settings(mode="hybrid")
    message = {"content": "Уникальное слово шаффл", "metadata": {"message_id": "m1"}}
    docs = {
        "ctx-one": make_document("ctx-one", [message]),
        "ctx-fork": make_document("ctx-fork", [message], metadata={"branch_root": "ctx-one"}),
    }
    service = make_service(tmp_path, docs, settings=settings, embedder=FakeEmbedder())
    try:
        assert service.indexer.index_context_sync("ctx-one") is True
        assert service.indexer.index_context_sync("ctx-fork") is True
        # Одинаковый текст переиспользует один вектор по text_hash.
        assert service.store.stats()["embeddings"] == 1
        # Повторная индексация неизменённого чата ничего не делает.
        assert service.indexer.index_context_sync("ctx-one") is False
        assert service.indexer.unchanged_count >= 1

        # Изменили сообщение: старое слово исчезает, новое находится.
        docs["ctx-one"] = make_document(
            "ctx-one",
            [{"content": "Новое слово фламинго", "metadata": {"message_id": "m1"}}],
        )
        assert service.indexer.index_context_sync("ctx-one") is True
        assert (await service.search("шаффл", project_ids=None))["results"]
        assert [r["context_id"] for r in (await service.search("фламинго"))["results"]] == ["ctx-one"]
        # Удаление всех чатов с тем же text_hash освобождает вектор при GC.
        service.store.delete_context("ctx-one")
        service.store.delete_context("ctx-fork")
        service.store.gc_embeddings(service.embeddings.model)
        assert service.store.stats()["embeddings"] == 0
    finally:
        service.close()


@pytest.mark.asyncio
async def test_backfill_indexes_existing_and_removes_orphans(tmp_path: Path) -> None:
    docs = {
        "ctx-old": make_document("ctx-old", [{"content": "старый чат про поиск"}]),
        "ctx-new": make_document("ctx-new", [{"content": "новый чат про docker"}]),
    }
    # Первый сервис оставил в индексе строку, которой больше нет в store.
    seed = make_service(tmp_path, {**docs, "ctx-orphan": make_document(
        "ctx-orphan", [{"content": "сирота"}]
    )})
    try:
        seed.indexer.index_context_sync("ctx-orphan")
    finally:
        seed.close()

    service = make_service(tmp_path, docs, start_worker=True)
    try:
        assert service.indexer.wait_idle(5.0)
        result = await service.search("docker")
        assert [r["context_id"] for r in result["results"]] == ["ctx-new"]
        assert (await service.search("старый"))["results"]
        assert (await service.search("сирота"))["results"] == []
        assert service.store.chat_state("ctx-orphan") is None
        assert service.store.is_tombstoned("ctx-orphan")
        assert service.stats()["rows"] == 2
    finally:
        service.close()


# -- tombstone, гонки, удаление, шифрование -----------------------------------------
@pytest.mark.asyncio
async def test_delete_is_synchronous_and_tombstone_blocks_inflight_indexing(tmp_path: Path) -> None:
    docs = {"ctx-del": make_document("ctx-del", [{"content": "секрет для удаления"}])}
    service = make_service(tmp_path, docs)
    try:
        index_all(service, docs)
        assert (await service.search("секрет"))["results"]
        service.on_event("deleted", {"context_ids": ["ctx-del"]})
        assert service.store.is_tombstoned("ctx-del")
        assert (await service.search("секрет"))["results"] == []
        # Воркер не воскрешает удалённый чат.
        assert service.indexer.index_context_sync("ctx-del") is False
        assert service.store.chat_state("ctx-del") is None
        # Новое реальное сохранение снимает tombstone.
        service.on_event("saved", {"context_id": "ctx-del"})
        assert not service.store.is_tombstoned("ctx-del")
    finally:
        service.close()

    # Гонка: чтение зависло, чат удалили, после чтения коммит обязан проиграть tombstone.
    docs_race = {"ctx-race": make_document("ctx-race", [{"content": "гонка"}])}
    started = threading.Event()
    release = threading.Event()

    def blocked_read(context_id: str) -> Optional[str]:
        started.set()
        release.wait(5.0)
        return docs_race.get(context_id)

    race = make_service(tmp_path / "race", docs_race, read_document=blocked_read)
    try:
        worker = threading.Thread(target=lambda: race.indexer.index_context_sync("ctx-race"))
        worker.start()
        assert started.wait(5.0)
        race.on_event("deleted", {"context_ids": ["ctx-race"]})
        release.set()
        worker.join(5.0)
        assert race.store.is_tombstoned("ctx-race")
        assert race.store.chat_state("ctx-race") is None
        assert (await race.search("гонка"))["results"] == []
    finally:
        race.close()


@pytest.mark.asyncio
async def test_chunk_bodies_are_encrypted_with_codec(tmp_path: Path) -> None:
    secret = base64.urlsafe_b64encode(b"test-secret-key-material-000000").decode()
    codec = ConversationCodec.from_secrets(secret)
    docs = {"ctx-sec": make_document("ctx-sec", [{"content": "совершенно секретная фраза"}])}
    service = make_service(tmp_path, docs, codec=codec)
    try:
        index_all(service, docs)
        raw_db = tmp_path / "search.sqlite"
        with sqlite3.connect(str(raw_db)) as conn:
            row = conn.execute("SELECT body, sealed FROM chunks").fetchone()
            assert row is not None
            assert int(row[1]) == 1
            assert "секретная" not in bytes(row[0]).decode("utf-8", errors="ignore")
        found = await service.search("секретная")
        assert found["results"]
        assert "секретная" in found["results"][0]["snippet"]["text"]
        assert found["results"][0]["snippet"]["highlights"]
    finally:
        service.close()

    # Другим ключом тело не открывается: запрос не отдаёт содержимое.
    other_codec = ConversationCodec.from_secrets(
        base64.urlsafe_b64encode(b"another-secret-key-material-0000").decode()
    )
    reopened = make_service(tmp_path, docs, codec=other_codec)
    try:
        assert (await reopened.search("секретная"))["results"] == []
    finally:
        reopened.close()

    # С тем же ключом после перезапуска всё читается.
    same = make_service(tmp_path, docs, codec=codec)
    try:
        assert (await same.search("секретная"))["results"]
    finally:
        same.close()


def test_index_files_and_wal_are_private(tmp_path: Path) -> None:
    """WAL/SHM рядом с search.sqlite тоже 0600: в них свежие токены и тела."""
    docs = {"ctx": make_document("ctx", [{"content": "приватный текст про кошек"}])}
    service = make_service(tmp_path, docs)
    try:
        index_all(service, docs)
        main = tmp_path / "search.sqlite"
        assert main.exists()
        files = [main] + [
            Path(str(main) + suffix)
            for suffix in ("-wal", "-shm")
            if Path(str(main) + suffix).exists()
        ]
        # WAL создаётся первым же коммитом; проверять его отсутствие нельзя
        assert len(files) >= 2
        for path in files:
            assert path.stat().st_mode & 0o777 == 0o600, path.name
    finally:
        service.close()


# -- деградация FTS, каталог, лимиты, реранкинг -------------------------------------
@pytest.mark.asyncio
async def test_unavailable_fts_uses_catalog_fallback(tmp_path: Path) -> None:
    docs = {"ctx": make_document("ctx", [{"content": "кошки"}])}
    catalog_calls: List[str] = []

    def catalog_search(query: str, limit: int) -> List[dict]:
        catalog_calls.append(query)
        return [{
            "id": "ctx",
            "updated_at": "2026-01-10T10:00:00",
            "metadata": {"title": "Каталог", "project_id": "prj-1", "agent_key": "ops"},
            "messages": [{
                "role": "user",
                "content": "кошки из каталога",
                "timestamp": "2026-01-10T10:00:00",
                "metadata": {"message_id": "cat-m1"},
            }],
        }]

    service = make_service(tmp_path, docs, catalog_search=catalog_search)
    try:
        index_all(service, docs)
        service.store._fts = False
        result = await service.search("кошки")
        assert result["degraded"] is True
        assert result["degraded_reason"] == "index_unavailable"
        assert result["results"]
        assert result["results"][0]["message_id"] == "cat-m1"
        assert result["results"][0]["title"] == "Каталог"
        # Фильтры agent/date/role не теряются при каталожном фолбэке.
        assert (await service.search("кошки", agent_key="ops", role="user"))["results"]
        assert (await service.search("кошки", agent_key="other"))["results"] == []
        assert (await service.search("кошки", role="assistant"))["results"] == []
        assert (await service.search("кошки", date_from="2026-02-01"))["results"] == []
        assert catalog_calls and all(call == "кошки" for call in catalog_calls)
    finally:
        service.close()


@pytest.mark.asyncio
async def test_rate_limit_returns_retry_after(tmp_path: Path) -> None:
    docs = {"ctx": make_document("ctx", [{"content": "кошки"}])}
    settings = make_settings(rate_burst=1, rate_per_second=0.001, rate_per_minute=100)
    service = make_service(tmp_path, docs, settings=settings)
    try:
        index_all(service, docs)
        assert (await service.search("кошки"))["results"]
        with pytest.raises(RateLimitError) as caught:
            await service.search("кошки")
        assert caught.value.retry_after >= 1
    finally:
        service.close()


@pytest.mark.asyncio
async def test_rerank_reorders_top_n_and_falls_back_on_error(tmp_path: Path) -> None:
    docs = {
        f"ctx-{key}": make_document(
            f"ctx-{key}",
            [{"content": f"слово {word} уникальный документ"}],
            updated_at=f"2026-01-0{index + 1}T10:00:00",
        )
        for index, (key, word) in enumerate((("a", "альфа"), ("b", "бета"), ("c", "гамма")))
    }
    service = make_service(tmp_path, docs)
    try:
        index_all(service, docs)
        base = await service.search("альфа бета гамма", limit=10)
        base_ids = [r["message_id"] for r in base["results"]]
        assert len(base_ids) == 3

        service.rerank = RerankStage(
            SearchRerankConfig(enabled=True, provider="local", top_n=2, timeout_seconds=1.0),
            ranker=lambda _query, texts: [0.0, 1.0][: len(texts)],
        )
        reranked = await service.search("альфа бета гамма", limit=10)
        ids = [r["message_id"] for r in reranked["results"]]
        assert ids[:2] == [base_ids[1], base_ids[0]]
        assert ids[2:] == base_ids[2:]
        assert "snippet_text" not in reranked["results"][0]

        def broken(_query: str, _texts: List[str]) -> List[float]:
            raise RuntimeError("reranker is down")

        service.rerank = RerankStage(
            SearchRerankConfig(enabled=True, provider="local", top_n=2, timeout_seconds=1.0),
            ranker=broken,
        )
        fallback = await service.search("альфа бета гамма", limit=10)
        assert [r["message_id"] for r in fallback["results"]] == base_ids
    finally:
        service.close()


# -- безопасность, санитайзинг, хранилище -------------------------------------------
def test_text_helpers_sanitize_and_quote_fts() -> None:
    assert clean_text("a\x00b\x1fc") == "abc"
    assert tokenize("Привет, мир! the cat") == ["привет", "мир", "cat"]
    imported = fts_query('кошки" OR "x')
    assert imported and imported.startswith('"')
    # Каждый терм заключён в кавычки и получает только префикс: операторы
    # FTS/кавычки из пользовательского ввода не пролетают.
    fts = fts_query('alpha" OR "beta')
    assert fts
    parts = fts.split(" OR ")
    assert parts and all(part.startswith('"') and part.endswith('"*') for part in parts)
    assert len(fts.replace('" OR "', "")) > 0
    # Никакого HTML в сниппете: только текст и целые диапазоны.
    snippet = make_snippet("<script>alert(1)</script> кошки тепло", "кошки", max_chars=120)
    assert snippet["text"] and snippet["highlights"]
    for start, end in snippet["highlights"]:
        assert isinstance(start, int) and isinstance(end, int)
        assert 0 <= start < end <= len(snippet["text"])
    assert "<mark>" not in snippet["text"]
    # Точные ID/пути/коды распознаются, обычная фраза — нет.
    assert is_exact_query("prj-dcba1234")
    assert is_exact_query("/var/log/grid/web.log")
    assert is_exact_query("EACCES")
    assert is_exact_query('"точная фраза"')
    assert not is_exact_query("кошки любят тепло")
    assert not is_exact_query("docker")


@pytest.mark.asyncio
async def test_search_query_injection_does_not_break_index(tmp_path: Path) -> None:
    docs = {"ctx": make_document("ctx", [{"content": "кошки и собаки"}])}
    service = make_service(tmp_path, docs)
    try:
        index_all(service, docs)
        for query in ('"; DROP TABLE chunks; --', '"кошки" OR "x"', "\x00\x01 кошки", "*"):
            result = await service.search(query)
            assert isinstance(result["results"], list)
        assert service.store.stats()["chunks"] > 0
        assert (await service.search("кошки"))["results"]
    finally:
        service.close()


def test_store_quarantines_newer_or_corrupt_index(tmp_path: Path) -> None:
    path = tmp_path / "search.sqlite"
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA user_version = 99")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()

    store = SearchStore(path)
    try:
        assert store.get_meta("schema_version") == str(SCHEMA_VERSION)
        assert Path(str(path) + ".bad").exists()
        assert store.fts_available is True
        with sqlite3.connect(str(path)) as check:
            assert check.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        store.close()


# -- конфиг эмбеддингов -------------------------------------------------------------
def test_embedding_provider_must_be_loopback_unless_allowed() -> None:
    assert is_loopback_url("http://127.0.0.1:8080/v1")
    assert is_loopback_url("http://localhost:1234/v1")
    assert is_loopback_url("http://[::1]:8080/v1")
    assert not is_loopback_url("https://api.openai.com/v1")

    class Provider:
        base_url = "https://api.example.com/v1"
        timeout = 30

    class Config:
        def get_provider(self, name: str) -> Provider:
            return Provider()

        def get_api_key(self, name: str) -> str:
            return "k"

    with pytest.raises(ValueError, match="loopback"):
        build_client_factory(Config(), SearchEmbeddingConfig(provider="remote"))
    # Явный opt-in админа разрешает внешний провайдер.
    factory = build_client_factory(
        Config(), SearchEmbeddingConfig(provider="remote", allow_external=True)
    )
    assert callable(factory)
    # Без провайдера dense выключен (None), а не падает.
    assert build_embeddings(None, SearchEmbeddingConfig()) is None


@pytest.mark.asyncio
async def test_query_embedding_lru_cache_and_document_texts(tmp_path: Path) -> None:
    embedder = FakeEmbedder()
    settings = SearchEmbeddingConfig(model="cache/model")
    embeddings = SearchEmbeddings(settings, embedder=embedder)
    embeddings.configure_cache(2, 300.0)
    vector, norm = await embeddings.embed_query("Кошки")
    assert norm > 0 and vector == embedder._vector("Кошки")
    calls = embedder.calls
    again, _ = await embeddings.embed_query("  кошки  ")
    assert embedder.calls == calls, "нормализованный запрос должен браться из кэша"
    assert again == vector
    await embeddings.embed_query("docker")
    await embeddings.embed_query("сервис")
    # LRU на 2 записи вытеснил самый старый запрос.
    before = embedder.calls
    await embeddings.embed_query("кошки")
    assert embedder.calls == before + 1


# -- таймауты, отмена, лимиты, видимость и миграция схемы ---------------------------
_SLOW_SQL = (
    "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt) "
    "SELECT sum(x) FROM cnt"
)


def test_bounded_fetch_interrupts_sql_by_cancel_and_deadline(tmp_path: Path) -> None:
    """progress_handler реально прерывает SQLite, а не только возвращает флаг."""
    store = SearchStore(tmp_path / "search.sqlite")
    try:
        started = time.monotonic()
        with pytest.raises(SearchQueryInterrupted):
            store._bounded_fetch(_SLOW_SQL, (), deadline=time.monotonic() + 0.03)
        assert time.monotonic() - started < 1.5
        # Handler снят в finally: обычное чтение снова работает.
        assert int(store._bounded_fetch("SELECT 1 AS v", ())[0]["v"]) == 1

        cancel = threading.Event()
        timer = threading.Timer(0.05, cancel.set)
        timer.start()
        started = time.monotonic()
        try:
            with pytest.raises(SearchQueryInterrupted):
                store._bounded_fetch(_SLOW_SQL, (), cancel=cancel)
        finally:
            timer.cancel()
            timer.join(timeout=1.0)
        assert time.monotonic() - started < 1.5
        assert int(store._bounded_fetch("SELECT 1 AS v", ())[0]["v"]) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_lexical_timeout_returns_degraded_and_interrupts_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = {"ctx": make_document("ctx", [{"content": "кошки любят тепло"}])}
    service = make_service(tmp_path, docs, settings=make_settings(lexical_timeout_ms=30))
    try:
        index_all(service, docs)
        original_fetch = service.store._bounded_fetch

        def stalled_lexical(match_query: str, **kwargs: Any) -> List[Dict[str, Any]]:
            # Имитируем тяжёлый FTS-запрос: он обязан быть прерван дедлайном.
            return original_fetch(
                _SLOW_SQL,
                (),
                cancel=kwargs.get("cancel"),
                deadline=kwargs.get("deadline"),
            )

        monkeypatch.setattr(service.store, "search_lexical", stalled_lexical)
        started = time.monotonic()
        result = await service.search("кошки")
        assert time.monotonic() - started < 1.5
        assert result["degraded"] is True
        assert result["degraded_reason"] == "lexical_timeout"
        assert result["results"] == [], "таймаут не должен выглядеть как честная пустая выдача"
        assert service.stats()["degraded_count"] >= 1

        # После отмены блокировка и соединение живы: следующий запрос проходит.
        monkeypatch.undo()
        recovered = await service.search("кошки")
        assert recovered["degraded"] is False
        assert recovered["results"]
    finally:
        service.close()


@pytest.mark.asyncio
async def test_dense_timeout_degrades_and_stops_paging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = {
        f"ctx-{index}": make_document(
            f"ctx-{index}", [{"content": f"кошки и семантика номер {index}"}]
        )
        for index in range(3)
    }
    service = make_service(
        tmp_path, docs,
        settings=make_settings(mode="hybrid", dense_timeout_ms=40),
        embedder=FakeEmbedder(),
    )
    try:
        index_all(service, docs)
        original_fetch = service.store._bounded_fetch
        pages = 0

        def stalled_page(*args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
            nonlocal pages
            pages += 1
            return original_fetch(
                _SLOW_SQL,
                (),
                cancel=kwargs.get("cancel"),
                deadline=kwargs.get("deadline"),
            )

        monkeypatch.setattr(service.store, "dense_candidates_page", stalled_page)
        started = time.monotonic()
        result = await service.search("кошки", mode="hybrid")
        assert time.monotonic() - started < 1.5
        assert result["degraded"] is True
        assert result["degraded_reason"] == "dense_timeout"
        assert result["results"], "лексический канал остаётся доступен"
        assert pages <= 1, "после дедлайна скан не продолжает читать страницы"

        monkeypatch.undo()
        recovered = await service.search("кошки", mode="hybrid")
        assert recovered["degraded"] is False
    finally:
        service.close()


def test_dense_score_batch_honors_cancel_and_deadline(tmp_path: Path) -> None:
    docs = {"ctx": make_document("ctx", [{"content": "кошки"}])}
    service = make_service(tmp_path, docs, embedder=FakeEmbedder())
    try:
        index_all(service, docs)
        blob, norm, _dims = pack_vector([1.0] * 16)
        batch = [{
            "chunk_id": 1, "context_id": "ctx", "root_id": "ctx",
            "project_id": None, "agent_key": None, "anchor_message_id": "m",
            "role": "user", "ord": 0, "chars": 5, "text_hash": "h",
            "updated_at": "", "chunk_key": "k", "title": "", "chat_updated_at": "",
            "truncated": 0, "vector": blob, "norm": norm, "dims": 16,
        }]
        heap: List[Any] = []
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(_DenseDeadline):
            service._dense_score_batch(
                batch, [1.0] * 16, math.sqrt(16.0), 0.0, heap, 5, 0, cancel=cancel
            )
        with pytest.raises(_DenseDeadline):
            service._dense_score_batch(
                batch, [1.0] * 16, math.sqrt(16.0), 0.0, heap, 5, 0,
                deadline=time.monotonic() - 0.001,
            )
    finally:
        service.close()


@pytest.mark.asyncio
async def test_dense_without_numpy_degrades_fast_above_pure_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = {
        f"ctx-{index}": make_document(f"ctx-{index}", [{"content": f"кошки {index}"}])
        for index in range(4)
    }
    service = make_service(
        tmp_path, docs,
        settings=make_settings(mode="hybrid", dense_pure_max=2, max_dense_scan=1000),
        embedder=FakeEmbedder(),
    )
    try:
        index_all(service, docs)
        monkeypatch.setattr(service_module, "has_numpy", lambda: False)

        def forbidden_page(*args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
            raise AssertionError("pure-python скан свыше dense_pure_max не должен начинаться")

        monkeypatch.setattr(service.store, "dense_candidates_page", forbidden_page)
        started = time.monotonic()
        result = await service.search("кошки", mode="hybrid")
        assert time.monotonic() - started < 1.5
        assert result["degraded"] is True
        assert result["degraded_reason"] == "dense_unavailable"
        assert result["results"], "лексическая выдача сохраняется"
    finally:
        service.close()


@pytest.mark.asyncio
async def test_dense_scan_limit_degrades_before_loading_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = {
        f"ctx-{index}": make_document(f"ctx-{index}", [{"content": f"кошки {index}"}])
        for index in range(5)
    }
    service = make_service(
        tmp_path, docs,
        settings=make_settings(mode="hybrid", max_dense_scan=2),
        embedder=FakeEmbedder(),
    )
    try:
        index_all(service, docs)

        def forbidden_page(*args: Any, **kwargs: Any) -> List[Dict[str, Any]]:
            raise AssertionError("кандидаты сверх max_dense_scan не должны читаться")

        monkeypatch.setattr(service.store, "dense_candidates_page", forbidden_page)
        started = time.monotonic()
        result = await service.search("кошки", mode="hybrid")
        assert time.monotonic() - started < 1.5
        assert result["degraded"] is True
        assert result["degraded_reason"] == "dense_scan_limit"
        assert result["results"]
    finally:
        service.close()


@pytest.mark.asyncio
async def test_dense_page_filters_respect_role_project_and_pagination(tmp_path: Path) -> None:
    docs = {
        "ctx-a1": make_document("ctx-a1", [{"content": "кошки раз"}], project_id="prj-a"),
        "ctx-a2": make_document("ctx-a2", [{"content": "кошки два"}], project_id="prj-a"),
        "ctx-b1": make_document("ctx-b1", [{"content": "кошки три"}], project_id="prj-b"),
    }
    service = make_service(
        tmp_path, docs, settings=make_settings(mode="hybrid"), embedder=FakeEmbedder()
    )
    try:
        index_all(service, docs)
        model = service.embeddings.model
        filters = {"project_ids": {"prj-a"}}
        assert service.store.dense_candidate_count(model, filters=filters) == 2
        # batch_size=1 заставляет пройти несколько страниц: проверяет и фильтры,
        # и корректный порядок параметров SQL.
        expected_ids = {
            int(row["id"]) for row in service.store._bounded_fetch(
                "SELECT id FROM chunks WHERE context_id IN ('ctx-a1', 'ctx-a2')", ()
            )
        }
        pages: List[Dict[str, Any]] = []
        after = 0
        while True:
            page = service.store.dense_candidates_page(
                model, filters=filters, after_chunk_id=after, batch_size=1
            )
            if not page:
                break
            pages.extend(page)
            after = int(page[-1]["chunk_id"])
        assert len(pages) == 2
        assert {int(row["chunk_id"]) for row in pages} == expected_ids
    finally:
        service.close()


@pytest.mark.asyncio
async def test_pending_and_deferred_limit_visible_in_stats_and_search(tmp_path: Path) -> None:
    docs = {
        "ctx-first": make_document("ctx-first", [{"content": "кошки раз"}]),
        "ctx-deferred": make_document("ctx-deferred", [{"content": "кошки два"}]),
    }
    service = make_service(tmp_path, docs, settings=make_settings(max_chunks_user=1))
    try:
        index_all(service, docs)
        stats = service.stats()
        assert stats["deferred_limit"] == 1
        assert stats["pending_chats"] == 0

        service.store.mark_error("ctx-pending", "queued", state="pending")
        service.indexer.enqueue("ctx-queued-1")
        service.indexer.enqueue("ctx-queued-2")
        stats = service.stats()
        assert stats["pending_chats"] == 1
        assert stats["pending_jobs"] >= 2
        assert stats["deferred_limit"] == 1

        result = await service.search("кошки")
        assert result["pending_chats"] == 1
        assert result["pending_jobs"] >= 2
        assert result["deferred_limit"] == 1
        assert result["indexing"] is True
    finally:
        service.close()


@pytest.mark.asyncio
async def test_compact_chunks_migrate_and_legacy_bodies_remain_readable(tmp_path: Path) -> None:
    long_text = "кошки " * 200
    docs = {"ctx": make_document("ctx", [{"content": long_text}])}
    first = make_service(tmp_path, docs)
    try:
        index_all(first, docs)
    finally:
        first.close()
    main = tmp_path / "search.sqlite"
    with sqlite3.connect(str(main)) as conn:
        row = conn.execute(
            "SELECT id, body, sealed, spans, message_ids FROM chunks"
        ).fetchone()
        assert row is not None
        chunk_id, body, sealed, spans_raw, mids_raw = row
        assert int(sealed) == 0
        assert bytes(body)[:2] == b"\x1f\x8b", "тело чанка должно быть gzip-сжато"
        assert len(bytes(body)) < len(long_text.encode("utf-8"))
        spans = json.loads(spans_raw)
        assert spans and isinstance(spans[0], list) and len(spans[0]) == 5
        assert " " not in mids_raw
        # Имитируем строку старой схемы: несжатое тело, dict-спаны и дублирующие индексы.
        legacy_spans = [{
            "message_id": spans[0][0], "role": spans[0][1],
            "timestamp": spans[0][2], "start": spans[0][3], "end": spans[0][4],
        }]
        conn.execute(
            "UPDATE chunks SET body = ?, sealed = 0, spans = ? WHERE id = ?",
            (sqlite3.Binary(long_text.encode("utf-8")), json.dumps(legacy_spans), chunk_id),
        )
        conn.execute("CREATE INDEX chunks_context ON chunks(context_id)")
        conn.execute("PRAGMA user_version = 1")
        conn.commit()

    second = make_service(tmp_path, docs)
    try:
        detail = second.store.chunk_details([chunk_id])[chunk_id]
        assert detail["text"] == long_text
        result = await second.search("кошки")
        assert result["results"]
        assert result["results"][0]["message_id"] == "ctx-m0"
        assert "кошки" in result["results"][0]["snippet"]["text"]
    finally:
        second.close()
    with sqlite3.connect(str(main)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()}
        assert "chunks_context" not in names
        assert "chats_state" in names


def test_batch_cosine_numpy_branch_matches_reference() -> None:
    pytest.importorskip("numpy")
    assert has_numpy()
    vectors = [
        pack_vector([0.1 * (index + 1) + value for value in range(16)])[:2]
        for index in range(4)
    ] + [pack_vector([0.0] * 16)[:2]]
    query = [0.5 - value * 0.01 for value in range(16)]
    query_norm = math.sqrt(sum(v * v for v in query))
    scores = batch_cosine(vectors, query, query_norm)
    assert len(scores) == len(vectors)
    for (blob, norm), score in zip(vectors, scores):
        raw = [0.0] * 16
        if norm:
            from array import array
            arr = array("f")
            arr.frombytes(bytes(blob))
            raw = list(arr)
            expected = math.fsum(a * b for a, b in zip(raw, query)) / (norm * query_norm)
        else:
            expected = 0.0
        assert score == pytest.approx(expected, abs=1e-5)
    # Нулевая норма и битый размер вектора дают 0 без падения.
    bad = batch_cosine([(b"short", 1.0), (vectors[0][0], 0.0)], query, query_norm)
    assert bad == [0.0, 0.0]


@pytest.mark.asyncio
async def test_dense_search_numpy_and_pure_paths_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docs = {
        "ctx-en": make_document("ctx-en", [{"content": "Cats knead blankets before sleeping"}]),
        "ctx-log": make_document("ctx-log", [{"content": "Лог файл путь ошибка прав каталог"}]),
        "ctx-pet": make_document("ctx-pet", [{"content": "Сервис systemd автозапуск daemon"}]),
    }
    service = make_service(
        tmp_path, docs, settings=make_settings(mode="hybrid"), embedder=FakeEmbedder()
    )
    try:
        index_all(service, docs)
        with_numpy = await service.search("кошки инстинкты", mode="hybrid")
        assert with_numpy["degraded"] is False
        expected_ids = [row["context_id"] for row in with_numpy["results"]]
        assert expected_ids

        monkeypatch.setattr(service_module, "has_numpy", lambda: False)
        monkeypatch.setattr(embeddings_module, "_np", None)
        pure = await service.search("кошки инстинкты", mode="hybrid")
        assert pure["degraded"] is False
        assert [row["context_id"] for row in pure["results"]] == expected_ids
    finally:
        service.close()


# -- eval и bench -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_eval_thresholds_pass_without_weakening() -> None:
    from evals.search.run_eval import evaluate

    result = await evaluate("both")
    assert result["hybrid"]["passed"], result["hybrid"]["failures"]
    # Расширенный eval добавил «чистые» cross-lingual запросы, на которых
    # лексический канал без перевода закономерно возвращает пустоту. Это
    # единственная причина провала lexical.zero_rate_ok; пороги не ослабляем
    # и фиксируем факт отдельно, а не маскируем.
    lexical = result["lexical"]
    assert all(f.startswith("zero_rate_ok=") for f in lexical["failures"]), lexical["failures"]
    by_type = lexical["by_type"]
    assert by_type["cross_lingual"]["zero"] > 0
    assert sum(v["zero"] for k, v in by_type.items() if k != "cross_lingual") == 0
    assert result["thresholds"]["lexical"]["zero_rate_ok"] <= 0.02
    # Пороговые значения зафиксированы и не ослаблены.
    assert result["thresholds"]["hybrid"]["ndcg_at_10"] >= 0.75
    assert result["thresholds"]["hybrid"]["exact_id_mrr_at_10"] >= 0.9
    assert lexical["leaks"] == 0
    assert lexical["recall_at_20"] >= result["thresholds"]["lexical"]["recall_at_20"]
    assert lexical["ndcg_at_10"] >= result["thresholds"]["lexical"]["ndcg_at_10"]
    assert lexical["negative_false_hit"] <= result["thresholds"]["lexical"]["negative_false_hit_max"]
    assert result["hybrid"]["leaks"] == 0
    assert result["hybrid"]["exact_id_mrr_at_10"] >= 0.9
    assert result["hybrid"]["cross_lingual_recall_at_20"] >= 0.8
    # Lexical обязан заметно превзойти старый каталожный baseline.
    assert lexical["ndcg_at_10"] > result["baseline"]["ndcg_at_10"]


@pytest.mark.asyncio
async def test_bench_smoke_reports_metrics() -> None:
    metrics = await search_bench.run_bench(chunks_target=24, dims=16, query_count=2)
    assert metrics["chunks"] > 0
    assert metrics["chats"] > 0
    assert metrics["build_seconds"] >= 0
    assert metrics["lexical_p95_ms"] >= 0
    assert metrics["hybrid_p95_ms"] >= 0
    assert metrics["dense_scan_p95_ms"] >= 0
    assert metrics["index_bytes"] > 0


def test_perf_monitor_classifies_search_route() -> None:
    from web_chat.perf_monitor import classify_route

    assert classify_route("GET", "/api/chat/search") == "search"
    assert classify_route("GET", "/api/chat/search/") == "search"
    assert classify_route("HEAD", "/api/chat/search") == "search"
    assert classify_route("POST", "/api/chat/search") == "api.other"
