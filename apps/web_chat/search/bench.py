"""Бенчмарк поиска по чатам: индексация, lexical, dense-скан и hybrid.

Синтетический корпус без PII и без сети: детерминированный hash-эмбеддер.
Позволяет на целевом железе (2 vCPU) оценить скорость индексации, задержки
лексического/гибридного запроса и размер индекса до включения модели.

Запуск из корня репозитория::

    python -m web_chat.search.bench --chunks 500 --dims 384
    python -m web_chat.search.bench --chunks 2000 --dims 384 --json
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import resource
import statistics
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

def _project_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "grid").is_dir():
            return parent
    # Установленный wheel: web_chat/search/bench.py -> site-packages.
    return here.parents[2]


ROOT = _project_root()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from schemas.config import SearchConfig  # noqa: E402
from web_chat.search.chunker import build_chunks  # noqa: E402
from web_chat.search.service import SearchService  # noqa: E402
from web_chat.search.text import tokenize  # noqa: E402

#: Словарь для генерации синтетических RU/EN текстов.
_WORDS: Sequence[str] = (
    "поиск", "чат", "индекс", "вектор", "запрос", "ответ", "ошибка", "файл",
    "каталог", "сервис", "модель", "токен", "память", "контекст", "проект",
    "search", "chat", "index", "vector", "query", "answer", "error", "file",
    "directory", "service", "model", "token", "memory", "context", "project",
)


class HashEmbedder:
    """Детерминированный эмбеддер: bag-of-tokens в dims-мерный вектор."""

    model = "bench/hash"
    available = True

    def __init__(self, dims: int) -> None:
        self.dims = max(8, int(dims))

    def _vector(self, text: str) -> List[float]:
        vector = [0.0] * self.dims
        for token in tokenize(text):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest, "big") % self.dims
            vector[index] += 1.0
        return vector

    async def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        return [self._vector(text) for text in texts]

    async def embed_query(self, text: str) -> List[float]:
        return self._vector(text)


def _sentence(seed: int, words: int = 24) -> str:
    """Псевдослучайный, но воспроизводимый текст из словаря."""
    state = seed * 2654435761 + 17
    out: List[str] = []
    for _ in range(words):
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        out.append(_WORDS[state % len(_WORDS)])
    return " ".join(out)


def build_corpus(chats: int, messages_per_chat: int = 4, words: int = 40) -> Dict[str, str]:
    """Синтетические документы вида ``{context_id: json}``."""
    docs: Dict[str, str] = {}
    for chat in range(chats):
        history = []
        for number in range(messages_per_chat):
            message_id = f"bench-{chat}-{number}"
            history.append({
                "role": "user" if number % 2 == 0 else "assistant",
                "content": _sentence(chat * 100 + number, words=words),
                "timestamp": f"2026-01-{1 + chat % 28:02d}T10:{number:02d}:00",
                "metadata": {"message_id": message_id},
            })
        docs[f"ctx-bench-{chat:05d}"] = json.dumps({
            "metadata": {
                "title": f"Чат {chat}",
                "project_id": f"prj-{chat % 5}",
                "agent_key": "coordinator",
            },
            "conversation_history": history,
            "updated_at": f"2026-01-{1 + chat % 28:02d}T12:00:00",
        }, ensure_ascii=False)
    return docs


def _percentile(values: List[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
    return ordered[index]


async def run_bench(
    *,
    chunks_target: int = 200,
    dims: int = 384,
    query_count: int = 20,
    messages_per_chat: Optional[int] = None,
    words: int = 40,
) -> Dict[str, Any]:
    """Построить временный индекс и снять метрики; всё в temp-каталоге."""
    settings = SearchConfig(
        enabled=True,
        mode="hybrid",
        rate_burst=1000,
        rate_per_minute=100000,
        debounce_seconds=0.0,
        backfill_pause_seconds=0.0,
    )
    # Для больших прогонов объединяем больше сообщений в один чат: меньше
    # транзакций/коммитов, а целевое число чанков достигается точнее.
    if messages_per_chat is None:
        if chunks_target <= 2_000:
            messages_per_chat = 4
        elif chunks_target <= 20_000:
            messages_per_chat = 40
        else:
            messages_per_chat = 160
    # Определяем фактическое число чанков на чат по образцу (тот же chunker).
    sample_json = next(iter(build_corpus(1, messages_per_chat=messages_per_chat, words=words).values()))
    sample_chunks, _, _ = build_chunks(
        json.loads(sample_json),
        "ctx-bench-sample",
        chunk_chars=settings.chunk_chars,
        chunk_max_chars=settings.chunk_max_chars,
        chunk_overlap=settings.chunk_overlap,
        max_message_chars=settings.max_message_chars,
        max_chunks_chat=settings.max_chunks_chat,
    )
    chunks_per_chat = max(1, len(sample_chunks))
    chats = max(1, int(math.ceil(chunks_target / chunks_per_chat)))
    # Для целевого 100k с dims=384 индекс весит ~0.5 ГБ, что выше
    # производственного index_max_mb=256 (там сработала бы видимая
    # deferred_limit-деградация). Бенчмарк поднимает границы под цель и
    # печатает их в отчёте, чтобы режим не был скрыт.
    bench_index_max_mb = max(
        int(settings.index_max_mb),
        int(math.ceil(chunks_target * (dims * 4 + 2048) / (1024.0 * 1024.0) * 2.0)),
    )
    bench_max_dense_scan = max(
        int(settings.max_dense_scan), int(chunks_target) + max(1000, int(chunks_target) // 10)
    )
    settings = settings.model_copy(update={
        "index_max_mb": min(4096, bench_index_max_mb),
        "max_dense_scan": min(1_000_000, bench_max_dense_scan),
    })
    docs = build_corpus(chats, messages_per_chat=messages_per_chat, words=words)
    tmp = tempfile.TemporaryDirectory(prefix="search-bench-")
    try:
        service = SearchService(
            Path(tmp.name) / "search.sqlite",
            settings,
            read_document=lambda context_id: docs.get(context_id),
            exists_fn=lambda context_id: context_id in docs,
            ids_fn=lambda: set(docs),
            embedder=HashEmbedder(dims),
            start_worker=False,
        )
        try:
            started = time.perf_counter()
            for context_id in sorted(docs):
                service.indexer.index_context_sync(context_id)
            build_seconds = time.perf_counter() - started
            # Закрываем WAL перед замером размера: иначе байты/чанк зависят
            # от того, успел ли SQLite сделать checkpoint.
            service.store.checkpoint()
            stats = service.store.stats()
            index_bytes = int(stats.get("index_bytes") or 0)
            actual_chunks = int(stats.get("chunks") or 0)

            queries = [_sentence(10000 + number, words=3) for number in range(query_count)]
            lexical_ms: List[float] = []
            hybrid_ms: List[float] = []
            dense_ms: List[float] = []
            lexical_reasons: Counter = Counter()
            hybrid_reasons: Counter = Counter()
            dense_reasons: Counter = Counter()
            for query in queries:
                tick = time.perf_counter()
                lexical = await service.search(query, mode="lexical", limit=20)
                lexical_ms.append((time.perf_counter() - tick) * 1000.0)
                lexical_reasons[str(lexical.get("degraded_reason"))] += 1

                tick = time.perf_counter()
                hybrid = await service.search(query, mode="hybrid", limit=20)
                hybrid_ms.append((time.perf_counter() - tick) * 1000.0)
                hybrid_reasons[str(hybrid.get("degraded_reason"))] += 1

                vector, qnorm = await service.embeddings.embed_query(query)
                tick = time.perf_counter()
                _rows, dense_reason = await service._dense_search_scoped(
                    vector, qnorm, {}, 20, None
                )
                dense_ms.append((time.perf_counter() - tick) * 1000.0)
                dense_reasons[str(dense_reason)] += 1

            from web_chat.search.embeddings import has_numpy
            numpy_enabled = has_numpy()
            rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
            return {
                "chats": len(docs),
                "chunks": actual_chunks,
                "messages_per_chat": messages_per_chat,
                "dims": dims,
                "numpy": numpy_enabled,
                "build_seconds": round(build_seconds, 3),
                "index_chunks_per_second": round(actual_chunks / build_seconds, 1)
                if build_seconds > 0 else 0.0,
                "index_bytes": index_bytes,
                "index_mb": round(index_bytes / (1024.0 * 1024.0), 3),
                "bytes_per_chunk": round(index_bytes / actual_chunks, 1) if actual_chunks else 0.0,
                "lexical_p50_ms": round(statistics.median(lexical_ms), 3) if lexical_ms else 0.0,
                "lexical_p95_ms": round(_percentile(lexical_ms, 0.95), 3),
                "hybrid_p50_ms": round(statistics.median(hybrid_ms), 3) if hybrid_ms else 0.0,
                "hybrid_p95_ms": round(_percentile(hybrid_ms, 0.95), 3),
                "dense_scan_p50_ms": round(statistics.median(dense_ms), 3) if dense_ms else 0.0,
                "dense_scan_p95_ms": round(_percentile(dense_ms, 0.95), 3),
                "lexical_degraded_count": int(sum(n for reason, n in lexical_reasons.items() if reason != "None")),
                "hybrid_degraded_count": int(sum(n for reason, n in hybrid_reasons.items() if reason != "None")),
                "dense_degraded_count": int(sum(n for reason, n in dense_reasons.items() if reason != "None")),
                "dense_degraded_reasons": {
                    reason: n for reason, n in dense_reasons.items() if reason != "None"
                },
                "deferred_limit": int(stats.get("deferred_limit") or 0),
                "pending_chats": int(stats.get("pending_chats") or 0),
                "limits": {
                    "index_max_mb": int(settings.index_max_mb),
                    "max_dense_scan": int(settings.max_dense_scan),
                    "dense_timeout_ms": int(settings.dense_timeout_ms),
                    "lexical_timeout_ms": int(settings.lexical_timeout_ms),
                    "query_timeout_ms": int(settings.query_timeout_ms),
                },
                "max_rss_mb": round(rss_mb, 1),
            }
        finally:
            service.close()
    finally:
        tmp.cleanup()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark chat search index/search")
    parser.add_argument("--chunks", type=int, default=200, help="целевое число чанков")
    parser.add_argument("--dims", type=int, default=384, help="размерность вектора")
    parser.add_argument("--queries", type=int, default=20, help="число запросов")
    parser.add_argument("--messages-per-chat", type=int, default=None, help="auto, если не задано")
    parser.add_argument("--words", type=int, default=40, help="слов в сообщении")
    parser.add_argument("--json", action="store_true", help="печатать JSON")
    args = parser.parse_args(argv)
    result = asyncio.run(run_bench(
        chunks_target=max(1, args.chunks),
        dims=max(8, args.dims),
        query_count=max(1, args.queries),
        messages_per_chat=max(1, args.messages_per_chat) if args.messages_per_chat else None,
        words=max(4, args.words),
    ))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
