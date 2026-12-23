"""Сервис поиска по чатам: lexical BM25, dense cosine, RRF, фильтры, лимиты.

Сервис живёт в одном ``UserSpace`` и работает только со своим
``search.sqlite``: никаких user_id в запросе и никакого общего индекса.
Hybrid безопасно деградирует до lexical, если модели нет/таймаут/нет векторов.
"""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
import math
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Set, Tuple

from schemas.config import SearchConfig
from web_chat.search.embeddings import (
    SearchEmbeddings,
    batch_cosine,
    build_embeddings,
    cosine,
    has_numpy,
)
from web_chat.search.indexer import SearchIndexer
from web_chat.search.rerank import RerankStage
from web_chat.search.store import SearchQueryInterrupted, SearchStore, SearchStoreUnavailable
from web_chat.search.text import (
    clean_text,
    exact_query_tokens,
    exact_token_spans,
    fts_query,
    is_exact_query,
    make_snippet,
    make_snippet_exact,
    query_terms,
    token_spans,
)

logger = logging.getLogger("grid.web_chat.search")

#: RRF-константа слияния рангов.
RRF_K = 60
#: Веса каналов при слиянии.
WEIGHT_LEXICAL = 0.45
WEIGHT_DENSE = 0.55
#: Сколько кандидатов каждого канала брать до слияния.
CANDIDATE_MULTIPLIER = 6
#: Максимум результатов одного чата (root) после дедупликации.
MAX_PER_ROOT = 3


class RateLimitError(RuntimeError):
    """Слишком частые поисковые запросы пользователя."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("Search rate limit exceeded")
        self.retry_after = max(1, int(retry_after))


class LexicalSearchTimeout(RuntimeError):
    """Лексический запрос не уложился в lexical_timeout_ms."""


class _DenseDeadline(RuntimeError):
    """Dense-скан прерван дедлайном/отменой между батчами."""


class _RateLimiter:
    """Token bucket + минутное окно на пользователя."""

    def __init__(self, settings: SearchConfig) -> None:
        self._capacity = float(settings.rate_burst)
        self._rate = float(settings.rate_per_second)
        self._minute_limit = int(settings.rate_per_minute)
        self._tokens = float(settings.rate_burst)
        self._last = time.monotonic()
        self._minute: Deque[float] = deque()
        self._lock = threading.Lock()

    def check(self) -> None:
        now = time.monotonic()
        with self._lock:
            elapsed = max(0.0, now - self._last)
            self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
            self._last = now
            while self._minute and now - self._minute[0] >= 60.0:
                self._minute.popleft()
            if self._tokens < 1.0:
                retry = math.ceil((1.0 - self._tokens) / max(self._rate, 0.001))
                raise RateLimitError(retry)
            if len(self._minute) >= self._minute_limit:
                retry = math.ceil(60.0 - (now - self._minute[0]))
                raise RateLimitError(retry)
            self._tokens -= 1.0
            self._minute.append(now)


class SearchService:
    def __init__(
        self,
        path: Any,
        settings: SearchConfig,
        *,
        codec: Any = None,
        read_document: Callable[[str], Optional[str]],
        exists_fn: Optional[Callable[[str], bool]] = None,
        stat_fn: Optional[Callable[[str], Optional[tuple]]] = None,
        ids_fn: Optional[Callable[[], Set[str]]] = None,
        busy_probe: Optional[Callable[[], bool]] = None,
        active_branch_provider: Optional[Callable[[str], Optional[str]]] = None,
        catalog_search: Optional[Callable[[str, int], List[dict]]] = None,
        embeddings: Optional[SearchEmbeddings] = None,
        embedder: Optional[Any] = None,
        rerank: Optional[RerankStage] = None,
        config: Any = None,
        start_worker: bool = True,
        protected: Any = None,
    ) -> None:
        self.settings = settings
        self.path = path
        # Protected-профиль включается только явной инъекцией; None = legacy.
        self.protected = protected
        self.store = SearchStore(path, codec=codec, protected=protected)
        self._catalog_search = catalog_search
        self._active_branch_provider = active_branch_provider
        self._rate = _RateLimiter(settings)
        self._degraded_count = 0
        self._lock = threading.Lock()
        if embeddings is None:
            embeddings = build_embeddings(config, settings.embedding, embedder=embedder)
        if embeddings is not None:
            embeddings.configure_cache(settings.query_cache_size, settings.query_cache_seconds)
        self.embeddings = embeddings
        self.rerank = rerank or RerankStage(settings.rerank)
        self.indexer = SearchIndexer(
            self.store,
            settings,
            read_document=read_document,
            exists_fn=exists_fn,
            stat_fn=stat_fn,
            ids_fn=ids_fn,
            busy_probe=busy_probe,
            embeddings=embeddings,
        )
        if embeddings is not None:
            self.store.set_meta("index_model", embeddings.model)
        if start_worker:
            self.indexer.start()

    # -- жизненный цикл --------------------------------------------------------
    def start(self) -> None:
        self.indexer.start()

    def close(self) -> None:
        self.indexer.close()

    def stats(self) -> Dict[str, Any]:
        try:
            base = self.store.stats()
        except Exception:  # noqa: BLE001 - статистика не должна ронять админку
            base = {"rows": 0, "chunks": 0, "messages": 0, "pending_jobs": 0,
                    "pending_chats": 0, "deferred_limit": 0,
                    "embeddings": 0, "index_bytes": 0, "fts": False}
        pending = max(int(base.get("pending_jobs") or 0), self.indexer.pending_jobs)
        return {
            "enabled": bool(self.settings.enabled),
            "mode": self.settings.mode,
            "rows": base.get("rows", 0),
            "chunks": base.get("chunks", 0),
            "messages": base.get("messages", 0),
            "pending_jobs": pending,
            "pending_chats": int(base.get("pending_chats") or 0),
            "deferred_limit": int(base.get("deferred_limit") or 0),
            "degraded_count": self._degraded_count,
            "model": self.embeddings.model if self.embeddings is not None else None,
            "model_ready": bool(self.embeddings is not None and self.embeddings.available),
            "last_error": self.indexer.last_error,
            "index_bytes": base.get("index_bytes", 0),
            "embeddings": base.get("embeddings", 0),
            "fts": base.get("fts", False),
            "protected": self.protected is not None,
            "capabilities": (
                self.protected.capabilities if self.protected is not None else None
            ),
        }

    def visibility_stats(self) -> Dict[str, int]:
        """Видимые в API счётчики pending/deferred_limit (дешёвый GROUP BY)."""
        try:
            counts = self.store.state_counts()
        except Exception:  # noqa: BLE001 - телеметрия не должна ронять поиск
            counts = {}
        pending_chats = int(counts.get("pending", 0))
        pending = pending_chats + int(counts.get("error", 0))
        return {
            "pending_jobs": max(pending, self.indexer.pending_jobs),
            "pending_chats": pending_chats,
            "deferred_limit": int(counts.get("deferred_limit", 0)),
        }

    def on_event(self, event: str, payload: Dict[str, Any]) -> None:
        self.indexer.on_event(event, payload)

    # -- поиск -----------------------------------------------------------------
    async def search(
        self,
        query: str,
        *,
        project_ids: Optional[Set[str]] = None,
        agent_key: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        role: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
        mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Выполнить поиск; исключения индекса превращаются в degraded-ответ."""
        started = time.perf_counter()
        cleaned = clean_text(query).strip()
        requested_mode = mode or self.settings.mode
        effective_mode = requested_mode
        protected_note: Optional[str] = None
        if self.protected is not None:
            # Protected-профиль обещает только точный lexical-поиск; semantic/
            # hybrid явно недоступны (degraded, без dense и без plaintext-
            # фолбэка), чтобы не выдавать ложных обещаний стемминга/векторов.
            if requested_mode != "lexical":
                protected_note = "protected_exact_only"
            effective_mode = "lexical"
        limit = max(1, min(int(limit), self.settings.max_results))
        offset = max(0, min(int(offset), self.settings.max_offset))
        response: Dict[str, Any] = {
            "query": cleaned,
            "mode": effective_mode,
            "degraded": False,
            "degraded_reason": None,
            "indexing": not self.indexer.is_idle,
            "took_ms": 0.0,
            "results": [],
            "next_offset": None,
            **self.visibility_stats(),
        }
        if self.protected is not None:
            response["protected"] = True
            response["capabilities"] = self.protected.capabilities
        if not cleaned:
            return self._finish(response, started)
        self._rate.check()

        filters: Dict[str, Any] = {}
        if project_ids is not None:
            filters["project_ids"] = set(project_ids)
        if agent_key:
            filters["agent_key"] = agent_key
        if date_from:
            filters["date_from"] = date_from
        if date_to:
            filters["date_to"] = date_to
        if self.protected is not None:
            # Безопасные фильтры: только известные plaintext-by-design поля.
            filters = self.protected.sanitize_filters(filters)
            role = self.protected.sanitize_role(role)

        degraded_reason: Optional[str] = protected_note
        lexical_rows: List[Dict[str, Any]] = []
        dense_rows: List[Dict[str, Any]] = []
        bulk_limit = max(50, min(limit * CANDIDATE_MULTIPLIER + offset * 3, 500))

        try:
            lexical_rows = await self._lexical_search(cleaned, filters, bulk_limit, role)
            if not self.store.fts_available:
                degraded_reason = "index_unavailable"
        except LexicalSearchTimeout as exc:
            # Таймаут лексики — явная деградация, а не молча пустая выдача.
            logger.warning("Lexical search timed out: %s", exc)
            response["degraded"] = True
            response["degraded_reason"] = "lexical_timeout"
            self._degraded_count += 1
            return self._finish(response, started)
        except Exception as exc:  # noqa: BLE001 - битый индекс деградирует, не роняет API
            logger.warning("Lexical search failed: %s", exc)
            degraded_reason = "index_unavailable"
            lexical_rows = []

        if degraded_reason == "index_unavailable":
            if self.protected is not None:
                # Fail-closed: в protected-режиме нет plaintext-фолбэка в каталог.
                response["degraded"] = True
                response["degraded_reason"] = degraded_reason
                self._degraded_count += 1
                return self._finish(response, started)
            fallback = self._catalog_fallback(cleaned, filters, limit + offset, role)
            response["degraded"] = True
            response["degraded_reason"] = degraded_reason
            response["results"] = fallback[offset:offset + limit]
            response["next_offset"] = offset + limit if len(fallback) > offset + limit else None
            self._degraded_count += 1
            return self._finish(response, started)

        # Точные пути/ID/коды ошибок уже дали лексические совпадения: не
        # размываем их шумным dense-рангом. Если лексика ничего не нашла,
        # dense всё равно пробуем как обычный fallback.
        exact_lexical = bool(lexical_rows) and is_exact_query(cleaned)
        if self.protected is None and effective_mode == "hybrid" and not exact_lexical:
            if self.embeddings is None or not self.embeddings.available:
                degraded_reason = "no_model"
            else:
                try:
                    timeout = max(0.001, self.settings.dense_timeout_ms / 1000.0)
                    vector, qnorm = await asyncio.wait_for(
                        self.embeddings.embed_query(cleaned), timeout=timeout
                    )
                except asyncio.TimeoutError:
                    degraded_reason = "model_timeout"
                except Exception as exc:  # noqa: BLE001 - безопасная деградация
                    logger.warning("Dense query embedding failed: %s", exc)
                    degraded_reason = "no_model"
                else:
                    # Без лексической опоры (dense-only) требуем более
                    # уверенный cosine, чтобы не подмешивать шум по общим словам.
                    dense_min = float(self.settings.dense_min_similarity)
                    dense_only_min = float(
                        getattr(self.settings, "dense_only_min_similarity", dense_min)
                    )
                    min_similarity = dense_min if lexical_rows else dense_only_min
                    dense_rows, dense_reason = await self._dense_search_scoped(
                        vector, qnorm, filters, bulk_limit, role,
                        min_similarity=min_similarity,
                    )
                    if dense_reason:
                        degraded_reason = dense_reason
                    # Нет векторов модели — это деградация; а вот пустой
                    # результат при существующих векторах (порог similarity
                    # или фильтры) деградацией не является.
                    elif not self.store.has_embeddings(self.embeddings.model):
                        degraded_reason = "no_vectors"

        merged = self._merge_rrf(lexical_rows, dense_rows, effective_mode)
        if degraded_reason:
            response["degraded"] = True
            response["degraded_reason"] = degraded_reason
            self._degraded_count += 1

        results, more = await self._materialize(merged, cleaned, limit, offset, role)
        if self.rerank.enabled and results:
            reranked = await self.rerank.rerank(
                cleaned, [{**item, "snippet_text": item["snippet"]["text"]} for item in results]
            )
            if reranked is not None:
                results = [{k: v for k, v in item.items() if k != "snippet_text"} for item in reranked]

        response["results"] = results
        response["next_offset"] = offset + limit if more else None
        response["indexing"] = not self.indexer.is_idle
        return self._finish(response, started)

    def _finish(self, response: Dict[str, Any], started: float) -> Dict[str, Any]:
        """Обновить видимые счётчики и длительность перед возвратом ответа."""
        response.update(self.visibility_stats())
        response["took_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
        return response

    async def _lexical_search(
        self,
        query: str,
        filters: Dict[str, Any],
        limit: int,
        role: Optional[str],
    ) -> List[Dict[str, Any]]:
        if not self.store.fts_available:
            return []
        if self.protected is not None:
            # Только точные blind-токены: никакого stem/prefix (без ``*``).
            match = self.protected.fts_query(query, max_terms=self.settings.max_terms)
        else:
            match = fts_query(query, max_terms=self.settings.max_terms)
        timeout = max(0.001, self.settings.lexical_timeout_ms / 1000.0)
        deadline = time.monotonic() + timeout
        cancel = threading.Event()

        def work() -> List[Dict[str, Any]]:
            # Вся лексическая работа (FTS + заголовки) делит один дедлайн;
            # role фильтруется по спанам позже, в _materialize.
            rows = self.store.search_lexical(
                match, filters=filters, limit=limit, role=None,
                cancel=cancel, deadline=deadline,
            )
            seen = {int(row["chunk_id"]) for row in rows}
            # Заголовки ищем отдельно и добавляем с малым весом, не дублируя в чанках.
            if self.protected is not None:
                blind = self.protected.blind_tokens(query)[: self.settings.max_terms]
                title_contexts = self.store.title_hits_protected(
                    blind, filters=filters, limit=limit, cancel=cancel, deadline=deadline
                )
            else:
                terms = [
                    token
                    for token, _stem in query_terms(query, max_terms=self.settings.max_terms)
                ]
                title_contexts = self.store.title_hits(
                    terms, filters=filters, limit=limit, cancel=cancel, deadline=deadline
                )
            if title_contexts:
                firsts = self.store.first_chunk_of_contexts(
                    title_contexts, cancel=cancel, deadline=deadline
                )
                for row in firsts:
                    chunk_id = int(row["chunk_id"])
                    if chunk_id in seen:
                        continue
                    seen.add(chunk_id)
                    row = dict(row)
                    row["title_hit"] = True
                    rows.append(row)
            return rows

        try:
            return await asyncio.wait_for(asyncio.to_thread(work), timeout=timeout + 0.05)
        except (asyncio.TimeoutError, SearchQueryInterrupted):
            cancel.set()
            raise LexicalSearchTimeout(
                f"lexical search exceeded {self.settings.lexical_timeout_ms}ms"
            ) from None

    def _dense_search(
        self,
        query: str,
        vector: Sequence[float],
        query_norm: float,
        filters: Dict[str, Any],
        limit: int,
        role: Optional[str],
    ) -> List[Dict[str, Any]]:
        """Синхронный dense-скан (совместимость/бенч): те же батчи и лимиты."""
        if self.embeddings is None or not vector:
            return []
        model = self.embeddings.model
        max_scan = max(1, int(self.settings.max_dense_scan))
        count = self.store.dense_candidate_count(model, filters=filters, role=role)
        if count <= 0 or count > max_scan:
            return []
        if not has_numpy() and count > max(1, int(self.settings.dense_pure_max)):
            return []
        batch_size = max(1, min(int(self.settings.dense_batch_size), max_scan))
        min_similarity = float(getattr(self.settings, "dense_min_similarity", 0.0) or 0.0)
        heap: List[Tuple[float, int, Dict[str, Any]]] = []
        counter = 0
        after = 0
        scanned = 0
        while scanned < count:
            batch = self.store.dense_candidates_page(
                model,
                filters=filters,
                role=role,
                after_chunk_id=after,
                batch_size=batch_size,
            )
            if not batch:
                break
            scanned += len(batch)
            counter = self._dense_score_batch(
                batch, vector, query_norm, min_similarity, heap, limit, counter
            )
            after = int(batch[-1]["chunk_id"])
            if len(batch) < batch_size:
                break
        ordered = sorted(heap, key=lambda item: item[0], reverse=True)
        return [
            {**row, "dense_score": score}
            for score, _order, row in ordered
        ]

    async def _dense_search_scoped(
        self,
        vector: Sequence[float],
        query_norm: float,
        filters: Dict[str, Any],
        limit: int,
        role: Optional[str],
        *,
        min_similarity: Optional[float] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Dense-скан с жёстким дедлайном, батчами и явной деградацией.

        Возвращает ``(rows, degraded_reason)``. Скан идёт страницами по
        ``c.id`` (память ограничена ``dense_batch_size``), numpy считает
        батч одной матричной операцией; без numpy допускается только малый
        ``dense_pure_max``, иначе сразу degraded. При таймауте cancel и
        progress_handler останавливают SQLite и цикл — фонового скана нет.
        """
        if self.embeddings is None or not vector:
            return [], None
        model = self.embeddings.model
        timeout = max(0.001, float(self.settings.dense_timeout_ms) / 1000.0)
        deadline = time.monotonic() + timeout
        cancel = threading.Event()
        max_scan = max(1, int(self.settings.max_dense_scan))
        batch_size = max(1, min(int(self.settings.dense_batch_size), max_scan))

        async def fetch(func: Any, *args: Any, **kwargs: Any) -> Any:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _DenseDeadline()
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(
                        func, *args, cancel=cancel, deadline=deadline, **kwargs
                    ),
                    timeout=remaining + 0.05,
                )
            except asyncio.TimeoutError:
                cancel.set()
                raise _DenseDeadline() from None

        try:
            count = await fetch(
                self.store.dense_candidate_count, model, filters=filters, role=role
            )
        except _DenseDeadline:
            return [], "dense_timeout"
        except SearchQueryInterrupted:
            cancel.set()
            return [], "dense_timeout"
        except Exception as exc:  # noqa: BLE001 - ошибка скана не роняет lexical
            logger.warning("Dense candidate count failed: %s", exc)
            return [], "dense_unavailable"

        if count <= 0:
            return [], None
        if count > max_scan:
            # Кандидатов больше лимита: не читаем их все в память, честно
            # сообщаем о неполноте семантического канала.
            return [], "dense_scan_limit"
        if not has_numpy() and count > max(1, int(self.settings.dense_pure_max)):
            return [], "dense_unavailable"

        if min_similarity is None:
            min_similarity = float(
                getattr(self.settings, "dense_min_similarity", 0.0) or 0.0
            )
        heap: List[Tuple[float, int, Dict[str, Any]]] = []
        counter = 0
        after = 0
        scanned = 0
        while scanned < count:
            if cancel.is_set() or time.monotonic() >= deadline:
                cancel.set()
                return [], "dense_timeout"
            try:
                batch = await fetch(
                    self.store.dense_candidates_page,
                    model,
                    filters=filters,
                    role=role,
                    after_chunk_id=after,
                    batch_size=batch_size,
                )
            except _DenseDeadline:
                return [], "dense_timeout"
            except SearchQueryInterrupted:
                cancel.set()
                return [], "dense_timeout"
            except Exception as exc:  # noqa: BLE001
                logger.warning("Dense scan page failed: %s", exc)
                return [], "dense_unavailable"
            if not batch:
                break
            scanned += len(batch)
            try:
                counter = self._dense_score_batch(
                    batch,
                    vector,
                    query_norm,
                    min_similarity,
                    heap,
                    limit,
                    counter,
                    cancel=cancel,
                    deadline=deadline,
                )
            except _DenseDeadline:
                cancel.set()
                return [], "dense_timeout"
            after = int(batch[-1]["chunk_id"])
            if len(batch) < batch_size:
                break

        ordered = sorted(heap, key=lambda item: item[0], reverse=True)
        return (
            [{**row, "dense_score": score} for score, _order, row in ordered],
            None,
        )

    def _dense_score_batch(
        self,
        batch: Sequence[Dict[str, Any]],
        vector: Sequence[float],
        query_norm: float,
        min_similarity: float,
        heap: List[Tuple[float, int, Dict[str, Any]]],
        limit: int,
        counter: int,
        *,
        cancel: Optional[threading.Event] = None,
        deadline: Optional[float] = None,
    ) -> int:
        """Посчитать cosine батча и обновить bounded top-K heap."""
        vectors = [(row["vector"], float(row.get("norm") or 0.0)) for row in batch]
        if has_numpy():
            if cancel is not None and cancel.is_set():
                raise _DenseDeadline()
            if deadline is not None and time.monotonic() >= deadline:
                raise _DenseDeadline()
            scores = batch_cosine(vectors, vector, query_norm)
        else:
            scores = []
            for blob, norm in vectors:
                if cancel is not None and cancel.is_set():
                    raise _DenseDeadline()
                if deadline is not None and time.monotonic() >= deadline:
                    raise _DenseDeadline()
                scores.append(cosine(blob, norm, vector, query_norm))
        for row, score in zip(batch, scores):
            if min_similarity > 0.0 and score < min_similarity:
                continue
            counter += 1
            # Вектор из heap выкидываем: там только метаданные кандидата.
            clean = {k: v for k, v in row.items() if k not in ("vector", "norm", "dims")}
            item = (float(score), counter, clean)
            if len(heap) < limit:
                heapq.heappush(heap, item)
            elif score > heap[0][0]:
                heapq.heapreplace(heap, item)
        return counter

    def _merge_rrf(
        self,
        lexical: List[Dict[str, Any]],
        dense: List[Dict[str, Any]],
        mode: str,
    ) -> List[Dict[str, Any]]:
        merged: Dict[int, Dict[str, Any]] = {}
        for rank, row in enumerate(lexical, start=1):
            chunk_id = int(row["chunk_id"])
            entry = merged.setdefault(chunk_id, {"row": row, "lex": None, "dense": None})
            if entry["lex"] is None:
                entry["lex"] = rank
        for rank, row in enumerate(dense, start=1):
            chunk_id = int(row["chunk_id"])
            entry = merged.setdefault(chunk_id, {"row": row, "lex": None, "dense": None})
            if entry["dense"] is None:
                entry["dense"] = rank
                if entry.get("row") is row:
                    entry["row"] = row
        ordered: List[Dict[str, Any]] = []
        for entry in merged.values():
            lex_rank, dense_rank = entry["lex"], entry["dense"]
            score = 0.0
            if lex_rank is not None:
                # Заголовочные совпадения идут после чанковых — их ранг уже позже.
                score += WEIGHT_LEXICAL / (RRF_K + lex_rank)
            if dense_rank is not None:
                score += WEIGHT_DENSE / (RRF_K + dense_rank)
            if lex_rank is not None and dense_rank is not None:
                match = "hybrid"
            elif dense_rank is not None:
                match = "semantic"
            else:
                match = "lexical"
            if mode == "lexical":
                match = "lexical"
            row = entry["row"]
            if entry["dense"] is not None and entry["lex"] is None:
                row = entry["row"]
            ordered.append({"row": row, "score": score, "match": match})
        ordered.sort(
            key=lambda item: (item["score"], str(item["row"].get("chat_updated_at") or "")),
            reverse=True,
        )
        return ordered

    async def _materialize(
        self,
        merged: List[Dict[str, Any]],
        query: str,
        limit: int,
        offset: int,
        role: Optional[str],
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """Превратить ранжированные чанки в результаты с дедупом, сниппетом и пагинацией."""
        need = offset + limit + 1
        # Берём детали пачками, пока не наберём достаточно после дедупликации.
        batch_size = max(need * 2, 20)
        position = 0
        chosen: List[Dict[str, Any]] = []
        # (root_id, message_id) -> индекс в chosen: одна строка на сообщение.
        by_key: Dict[Tuple[str, str], int] = {}
        per_root: Dict[str, int] = {}
        while position < len(merged) and len(chosen) < need:
            batch = merged[position:position + batch_size]
            position += batch_size
            ids = [int(item["row"]["chunk_id"]) for item in batch]
            details = await asyncio.to_thread(self.store.chunk_details, ids)
            for item in batch:
                row = item["row"]
                chunk_id = int(row["chunk_id"])
                detail = details.get(chunk_id)
                if detail is None:
                    continue
                text = detail.get("text")
                if text is None:
                    continue
                spans = self._spans(detail)
                if role and detail.get("role") != role and not any(
                    str(span.get("role") or "") == role for span in spans
                ):
                    continue
                if self.protected is not None:
                    # Подсветка только точных токенов (без стемминга/префиксов).
                    snippet = make_snippet_exact(
                        text, query, max_chars=self.settings.snippet_chars,
                        max_terms=self.settings.max_terms,
                    )
                else:
                    snippet = make_snippet(
                        text, query, max_chars=self.settings.snippet_chars,
                        max_terms=self.settings.max_terms,
                    )
                anchor_id, anchor_role, timestamp = self._anchor(
                    detail, snippet, text, query, role=role,
                    exact=self.protected is not None,
                )
                root_id = str(detail.get("root_id") or detail.get("context_id"))
                dedup_key = (root_id, anchor_id)
                result = {
                    "context_id": detail.get("context_id"),
                    "root_id": root_id,
                    "message_id": anchor_id,
                    "role": anchor_role,
                    "title": detail.get("title") or "",
                    "project_id": detail.get("project_id"),
                    "agent_key": detail.get("agent_key"),
                    "updated_at": detail.get("chat_updated_at") or detail.get("updated_at"),
                    "timestamp": timestamp,
                    "score": round(float(item["score"]), 6),
                    "match": item["match"],
                    "snippet": snippet,
                    "truncated": bool(detail.get("truncated")),
                }
                existing_at = by_key.get(dedup_key)
                if existing_at is not None:
                    # Дубль из другой ветки: заменяем, только если новая
                    # ветка активна; число результатов root не меняется.
                    if not self._is_active(detail.get("context_id"), root_id):
                        continue
                    if self._is_active(chosen[existing_at].get("context_id"), root_id):
                        continue
                    chosen[existing_at] = result
                    continue
                if per_root.get(root_id, 0) >= MAX_PER_ROOT:
                    continue
                by_key[dedup_key] = len(chosen)
                per_root[root_id] = per_root.get(root_id, 0) + 1
                chosen.append(result)
                if len(chosen) >= need:
                    break
            if len(chosen) >= need:
                break
        # next_offset только если реально есть следующая страница после дедупа.
        more = len(chosen) > offset + limit
        page = chosen[offset:offset + limit]
        return page, more

    def _is_active(self, context_id: Any, root_id: str) -> bool:
        """Совпадает ли ветка с активной веткой root (если провайдер задан)."""
        if self._active_branch_provider is None or not context_id:
            return False
        try:
            active = self._active_branch_provider(root_id)
        except Exception:  # noqa: BLE001
            return False
        return bool(active) and str(context_id) == str(active)

    @staticmethod
    def _spans(detail: Dict[str, Any]) -> List[Dict[str, Any]]:
        try:
            spans = json.loads(detail.get("spans") or "[]")
        except (TypeError, ValueError):
            return []
        normalized: List[Dict[str, Any]] = []
        for span in spans if isinstance(spans, list) else []:
            if isinstance(span, dict):
                normalized.append(span)
            elif isinstance(span, list) and len(span) >= 5:
                # Компактный формат новых строк: [message_id, role, timestamp, start, end].
                normalized.append({
                    "message_id": span[0],
                    "role": span[1],
                    "timestamp": span[2],
                    "start": span[3],
                    "end": span[4],
                })
        return normalized

    @staticmethod
    def _anchor(
        detail: Dict[str, Any],
        snippet: Dict[str, Any],
        text: str,
        query: str,
        *,
        role: Optional[str] = None,
        exact: bool = False,
    ) -> Tuple[str, str, str]:
        """Сообщение-якорь: где больше совпадений запроса, иначе первое в чанке."""
        spans = SearchService._spans(detail)
        anchor_id = str(detail.get("anchor_message_id") or "")
        anchor_role = str(detail.get("role") or "user")
        timestamp = ""
        candidates = [
            span for span in spans
            if not role or str(span.get("role") or "") == role
        ] or spans
        if role and not candidates:
            return anchor_id, role, timestamp
        if candidates:
            anchor_id = str(candidates[0].get("message_id") or anchor_id)
            anchor_role = str(candidates[0].get("role") or anchor_role)
            timestamp = str(candidates[0].get("timestamp") or "")
        if candidates and query:
            if exact:
                # Protected: сравнение только точных токенов (без основ).
                wanted = set(exact_query_tokens(query))
            else:
                wanted = {stem for _token, stem in query_terms(query)}
            best_score = 0
            for span in candidates:
                start = max(0, int(span.get("start") or 0))
                end = min(len(text), int(span.get("end") or len(text)))
                if exact:
                    score = sum(
                        1 for tok, _s, _e in exact_token_spans(text[start:end])
                        if tok in wanted
                    )
                else:
                    score = sum(
                        1 for _tok, stem, _s, _e in token_spans(text[start:end]) if stem in wanted
                    )
                if score > best_score:
                    best_score = score
                    anchor_id = str(span.get("message_id") or anchor_id)
                    anchor_role = str(span.get("role") or anchor_role)
                    timestamp = str(span.get("timestamp") or "")
        query_terms_present = (
            bool(exact_query_tokens(query)) if exact else any(query_terms(query))
        )
        if not query_terms_present and snippet.get("highlights") and candidates:
            # На случай запроса только из стоп-слов: якорь по первой подсветке.
            text_norm = str(text)
            snippet_text = str(snippet.get("text") or "")
            base = text_norm.find(snippet_text) if snippet_text else 0
            if base < 0:
                base = 0
            first = base + int((snippet["highlights"][0] or [0])[0])
            for span in candidates:
                if int(span.get("start") or 0) <= first < int(span.get("end") or 0):
                    anchor_id = str(span.get("message_id") or anchor_id)
                    anchor_role = str(span.get("role") or anchor_role)
                    timestamp = str(span.get("timestamp") or "")
                    break
        return anchor_id, anchor_role, timestamp

    def _catalog_fallback(
        self, query: str, filters: Dict[str, Any], limit: int, role_filter: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        if self._catalog_search is None:
            return []
        try:
            rows = self._catalog_search(query, min(limit, self.settings.max_results))
        except Exception:  # noqa: BLE001
            return []
        results: List[Dict[str, Any]] = []
        project_ids = filters.get("project_ids")
        agent_key = filters.get("agent_key")
        date_from = filters.get("date_from")
        date_to = filters.get("date_to")
        for row in rows or []:
            metadata = row.get("metadata") or {}
            if project_ids is not None and (metadata.get("project_id") or None) not in project_ids:
                continue
            if agent_key and metadata.get("agent_key") != agent_key:
                continue
            updated = str(row.get("updated_at") or "")
            if date_from and updated and updated < str(date_from):
                continue
            if date_to and updated and updated > str(date_to):
                continue
            first = (row.get("messages") or [None])[0]
            text = ""
            message_id = ""
            role = "user"
            timestamp = ""
            if first is not None:
                if hasattr(first, "content"):
                    text = str(
                        first.get_text_content()
                        if hasattr(first, "get_text_content")
                        else getattr(first, "content", "")
                    )
                    role = str(getattr(first, "role", "user"))
                    timestamp = str(getattr(first, "timestamp", "") or "")
                    marker = getattr(first, "metadata", None) or {}
                    message_id = str(marker.get("message_id") or "")
                elif isinstance(first, dict):
                    content = first.get("content")
                    text = content if isinstance(content, str) else str(content or "")
                    role = str(first.get("role") or "user")
                    timestamp = str(first.get("timestamp") or "")
                    message_id = str((first.get("metadata") or {}).get("message_id") or "")
            if role_filter and role != role_filter:
                continue
            snippet = make_snippet(text, query, max_chars=self.settings.snippet_chars)
            results.append({
                "context_id": row.get("id"),
                "root_id": metadata.get("branch_root") or row.get("id"),
                "message_id": message_id,
                "role": role,
                "title": metadata.get("title") or "",
                "project_id": metadata.get("project_id"),
                "agent_key": metadata.get("agent_key"),
                "updated_at": row.get("updated_at"),
                "timestamp": timestamp,
                "score": 0.0,
                "match": "lexical",
                "snippet": snippet,
                "truncated": False,
            })
        return results
