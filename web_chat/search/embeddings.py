"""Dense-канал поиска: Embedder поверх OpenAI-совместимого локального API.

Используется существующий :class:`core.memory.embeddings.Embedder`, но клиент
строится только для loopback-провайдера, пока админ явно не разрешит внешний
(``allow_external``): текст чатов по умолчанию не покидает сервер.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import time
import weakref
from array import array
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from core.memory.embeddings import Embedder
from schemas.config import SearchEmbeddingConfig

logger = logging.getLogger("grid.web_chat.search.embeddings")

try:  # numpy — ускорение; без него точный cosine считается на Python
    import numpy as _np  # type: ignore
except Exception:  # noqa: BLE001
    _np = None


def is_loopback_url(url: str) -> bool:
    """Только localhost/127.0.0.1/::1 — без DNS-запросов и внешних адресов."""
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        return False
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def pack_vector(values: Sequence[float]) -> Tuple[bytes, float, int]:
    """float32-вектор в BLOB + его норма + размерность."""
    floats = [float(value) for value in values]
    norm = math.sqrt(math.fsum(value * value for value in floats))
    return array("f", floats).tobytes(), norm, len(floats)


def unpack_vector(blob: bytes) -> List[float]:
    values = array("f")
    values.frombytes(bytes(blob))
    return list(values)


def cosine(blob: bytes, norm: float, query: Sequence[float], query_norm: float) -> float:
    if not norm or not query_norm:
        return 0.0
    vector = array("f")
    vector.frombytes(bytes(blob))
    if len(vector) != len(query):
        return 0.0
    if _np is not None:
        return float(_np.dot(_np.asarray(vector, dtype=_np.float32), _np.asarray(query, dtype=_np.float32)) / (norm * query_norm))
    dot = math.fsum(a * b for a, b in zip(vector, query))
    return float(dot / (norm * query_norm))


def has_numpy() -> bool:
    """Доступно ли numpy-ускорение dense-скана в этом окружении."""
    return _np is not None


def batch_cosine(
    vectors: Sequence[Tuple[bytes, float]],
    query: Sequence[float],
    query_norm: float,
) -> List[float]:
    """Cosine для батча ``(blob, norm)`` одной матричной операцией numpy.

    Батч уже ограничен вызывающим кодом (``dense_batch_size``), поэтому
    матрица ``len(vectors) × dims`` и результат живут только на время батча.
    Без numpy считается построчно (вызывающий код допускает это лишь для
    малого числа кандидатов ``dense_pure_max``).
    """
    if not vectors:
        return []
    if not query_norm:
        return [0.0] * len(vectors)
    if _np is not None:
        q = _np.asarray(query, dtype=_np.float32)
        dims = int(q.size)
        scores = [0.0] * len(vectors)
        valid: List[int] = []
        rows: List[Any] = []
        for index, (blob, norm) in enumerate(vectors):
            if not norm:
                continue
            raw = bytes(blob)
            if len(raw) != dims * 4:
                continue
            rows.append(_np.frombuffer(raw, dtype=_np.float32))
            valid.append(index)
        if not rows:
            return scores
        matrix = _np.stack(rows)
        norms = _np.asarray([float(vectors[i][1]) for i in valid], dtype=_np.float32)
        dots = matrix @ q
        values = dots / (norms * float(query_norm))
        for position, index in enumerate(valid):
            scores[index] = float(values[position])
        return scores
    return [cosine(blob, float(norm or 0.0), query, query_norm) for blob, norm in vectors]


class SearchEmbeddings:
    """Обёртка Embedder с кэшем запросов и ленивым клиентом на event loop."""

    def __init__(
        self,
        settings: SearchEmbeddingConfig,
        *,
        client_factory: Optional[Callable[[], Any]] = None,
        embedder: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.model = settings.model
        self._client_factory = client_factory
        self._embedder = embedder
        # Клиент AsyncOpenAI привязан к event loop: держим отдельный Embedder
        # на каждый живой loop. WeakKeyDictionary сам забывает закрытые loop,
        # поэтому id() не переиспользуется под мёртвый клиент.
        self._loop_embedders: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any]" = (
            weakref.WeakKeyDictionary()
        )
        self._cache: "OrderedDict[Tuple[str, str], Tuple[float, List[float], float]]" = OrderedDict()
        self._cache_size = 256
        self._cache_ttl = 300.0

    @property
    def available(self) -> bool:
        return bool(self.model and (self._embedder is not None or self._client_factory is not None))

    def configure_cache(self, size: int, ttl_seconds: float) -> None:
        self._cache_size = max(0, int(size))
        self._cache_ttl = float(ttl_seconds)
        self._trim_cache()

    def _trim_cache(self) -> None:
        while self._cache_size >= 0 and len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

    def _active_embedder(self) -> Any:
        if self._embedder is not None:
            return self._embedder
        if self._client_factory is None:
            raise RuntimeError("embedding provider is not configured")
        loop = asyncio.get_running_loop()
        cached = self._loop_embedders.get(loop)
        if cached is not None:
            return cached
        client = self._client_factory()
        embedder = Embedder(
            client,
            self.model,
            query_instruction=self.settings.query_instruction or "",
            batch_size=self.settings.batch_size,
            max_chars=self.settings.max_chars,
        )
        # Один клиент на event loop: запросы идут в loop сервера, индексация — в loop воркера.
        self._loop_embedders[loop] = embedder
        return embedder

    async def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        if not texts:
            return []
        return await self._active_embedder().embed_documents(list(texts))

    async def embed_query(self, text: str) -> Tuple[List[float], float]:
        """Вектор запроса с LRU-кэшем по (модель, нормализованный запрос)."""
        key = (self.model, " ".join(text.casefold().split()))
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and now - cached[0] <= self._cache_ttl:
            self._cache.move_to_end(key)
            return cached[1], cached[2]
        vector = list(await self._active_embedder().embed_query(text))
        norm = math.sqrt(math.fsum(value * value for value in vector))
        if self._cache_size > 0:
            self._cache[key] = (now, vector, norm)
            self._trim_cache()
        return vector, norm


def build_client_factory(config: Any, settings: SearchEmbeddingConfig) -> Optional[Callable[[], Any]]:
    """Фабрика AsyncOpenAI-клиента для настроенного провайдера (только loopback).

    ``config`` — объект core.config.Config с ``get_provider`` и ``get_api_key``.
    """
    if not settings.provider or config is None:
        return None
    provider = config.get_provider(settings.provider)
    if not settings.allow_external and not is_loopback_url(provider.base_url):
        raise ValueError(
            f"Search embedding provider '{settings.provider}' is not loopback; "
            "chat text may only be sent externally with allow_external=true"
        )

    def factory() -> Any:
        from openai import AsyncOpenAI

        try:
            key = config.get_api_key(settings.provider) or "local"
        except Exception:  # noqa: BLE001 - локальный сервис может жить без ключа
            key = "local"
        return AsyncOpenAI(
            api_key=key,
            base_url=provider.base_url,
            timeout=max(float(provider.timeout or 30), float(settings.timeout_seconds)),
            max_retries=0,
        )

    return factory


def build_embeddings(
    config: Any,
    settings: SearchEmbeddingConfig,
    *,
    embedder: Optional[Any] = None,
) -> Optional[SearchEmbeddings]:
    """SearchEmbeddings или None, если dense выключен/недоступен (деградация lexical)."""
    if embedder is not None:
        return SearchEmbeddings(settings, embedder=embedder)
    if not settings.provider:
        return None
    try:
        factory = build_client_factory(config, settings)
    except Exception as exc:  # noqa: BLE001 - неверная конфигурация не должна ронять space
        logger.warning("Search embeddings are unavailable: %s", exc)
        return None
    if factory is None:
        return None
    return SearchEmbeddings(settings, client_factory=factory)
