"""Опциональный этап реранжирования: по умолчанию выключен и ничего не делает.

Тяжёлые модели не устанавливаются и не скачиваются; этап включается только
явной конфигурацией и инъекцией ранкера (или внешнего клиента). Любая ошибка
или таймаут возвращают None — сервис остаётся на RRF-порядке.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, List, Optional

from schemas.config import SearchRerankConfig

logger = logging.getLogger("grid.web_chat.search.rerank")


class RerankStage:
    """Тонкая обёртка над необязательным ранкером; ошибки безопасно глотаются."""

    def __init__(
        self,
        settings: SearchRerankConfig,
        *,
        ranker: Optional[Callable[[str, List[str]], List[float]]] = None,
    ) -> None:
        self.settings = settings
        self._ranker = ranker

    @property
    def enabled(self) -> bool:
        return bool(self.settings.enabled and self.settings.provider and self._ranker is not None)

    async def rerank(self, query: str, results: List[dict]) -> Optional[List[dict]]:
        """Переставить top-N или вернуть None (тогда сервис оставляет RRF)."""
        if not self.enabled or not results:
            return None
        top = results[: self.settings.top_n]
        texts = [str(item.get("snippet_text") or item.get("text") or "") for item in top]
        try:
            loop = asyncio.get_running_loop()
            scores = await asyncio.wait_for(
                loop.run_in_executor(None, self._ranker, query, texts),
                timeout=self.settings.timeout_seconds,
            )
        except Exception:  # noqa: BLE001 - деградация к RRF
            logger.debug("Rerank failed; keeping RRF order", exc_info=True)
            return None
        if not isinstance(scores, (list, tuple)) or len(scores) != len(top):
            return None
        ranked = sorted(zip(top, scores), key=lambda pair: float(pair[1]), reverse=True)
        tail = results[len(top):]
        return [item for item, _score in ranked] + tail
