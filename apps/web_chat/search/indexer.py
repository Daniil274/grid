"""Фоновый индексатор чатов: очередь с коалесценцией, backfill, дифф, удаление.

Один daemon-поток на пользователя. События из ``core.context`` только ставят
``context_id`` в очередь (coalescing + debounce); сам чат читается и
индексируется в воркере. Удаление индекса синхронное (через listener) с
tombstone, чтобы гонка «удалили, пока воркер индексировал» не воскресила чат.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set

from schemas.config import SearchConfig
from web_chat.search.chunker import build_chunks, visible_messages
from web_chat.search.embeddings import SearchEmbeddings, pack_vector
from web_chat.search.store import SearchStore

logger = logging.getLogger("grid.web_chat.search.indexer")

#: Версия алгоритма нарезки/индексации; попадает в meta файла.
INDEX_ENCODER_VERSION = "1"


class SearchIndexer:
    def __init__(
        self,
        store: SearchStore,
        settings: SearchConfig,
        *,
        read_document: Callable[[str], Optional[str]],
        exists_fn: Optional[Callable[[str], bool]] = None,
        stat_fn: Optional[Callable[[str], Optional[tuple]]] = None,
        ids_fn: Optional[Callable[[], Set[str]]] = None,
        busy_probe: Optional[Callable[[], bool]] = None,
        embeddings: Optional[SearchEmbeddings] = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.read_document = read_document
        self.exists_fn = exists_fn
        self.stat_fn = stat_fn
        self.ids_fn = ids_fn
        self.busy_probe = busy_probe
        self.embeddings = embeddings
        # Protected-профиль живёт в store (opt-in инъекция); None = legacy.
        self.protected = getattr(store, "protected", None)
        self._condition = threading.Condition()
        self._pending: Dict[str, float] = {}
        self._backfill_needed = ids_fn is not None
        self._processing: Optional[str] = None
        self._closed = False
        self._thread: Optional[threading.Thread] = None
        self._worker_loop: Optional[asyncio.AbstractEventLoop] = None
        self.indexed_count = 0
        self.unchanged_count = 0
        self.error_count = 0
        self.last_error: Optional[str] = None
        self.embed_error: Optional[str] = None
        self.store.set_meta("index_encoder_version", INDEX_ENCODER_VERSION)

    # -- события ---------------------------------------------------------------
    def enqueue(self, context_id: str, *, delay: Optional[float] = None) -> None:
        if not context_id:
            return
        wait = self.settings.debounce_seconds if delay is None else delay
        due = time.monotonic() + max(0.0, float(wait))
        with self._condition:
            if self._closed:
                return
            existing = self._pending.get(context_id)
            if existing is None or due < existing:
                self._pending[context_id] = due
            self._condition.notify_all()

    def on_event(self, event: str, payload: Dict[str, Any]) -> None:
        """Listener из ``core.context.ContextManager`` (без импорта web_chat там)."""
        if event == "deleted":
            for context_id in payload.get("context_ids") or []:
                self.delete_context(str(context_id))
            return
        context_id = payload.get("context_id")
        if not context_id:
            return
        if event in ("saved", "metadata_changed", "history_replaced"):
            # Новое реальное сохранение (например, чат пересоздан с тем же id)
            # снимает tombstone; удаление же ставит его атомарно с чисткой.
            if event == "saved":
                try:
                    self.store.clear_tombstone(str(context_id))
                except Exception:  # noqa: BLE001
                    logger.debug("Could not clear tombstone for %s", context_id, exc_info=True)
            self.enqueue(str(context_id))
        elif event == "renamed":
            self.enqueue(str(context_id), delay=0.0)

    def delete_context(self, context_id: str) -> None:
        """Синхронное удаление из индекса до ответа API."""
        try:
            self.store.delete_context(context_id, tombstone=True)
            with self._condition:
                self._pending.pop(context_id, None)
        except Exception:  # noqa: BLE001 - удаление чата не должно падать из-за индекса
            logger.warning("Could not delete %s from search index", context_id, exc_info=True)

    # -- воркер ----------------------------------------------------------------
    def start(self) -> None:
        with self._condition:
            if self._closed or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(
                target=self._run, name="search-indexer", daemon=True
            )
            self._thread.start()

    def close(self, timeout: float = 5.0) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
        self.store.close()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._worker_loop = loop
        try:
            while True:
                job: Optional[str] = None
                with self._condition:
                    while True:
                        if self._closed:
                            return
                        if self._backfill_needed:
                            self._backfill_needed = False
                            break
                        now = time.monotonic()
                        if self.busy_probe is not None:
                            try:
                                busy = bool(self.busy_probe())
                            except Exception:  # noqa: BLE001
                                busy = False
                            if busy:
                                self._condition.wait(timeout=0.5)
                                continue
                        if self._pending:
                            earliest_id, earliest_due = min(
                                self._pending.items(), key=lambda item: item[1]
                            )
                            if earliest_due <= now:
                                job = earliest_id
                                self._pending.pop(job, None)
                                self._processing = job
                                break
                            self._condition.wait(timeout=min(0.5, earliest_due - now))
                            continue
                        self._condition.wait(timeout=0.5)
                if job is None:
                    # Backfill: сверяем store.ids() с chats и ставим задачи.
                    try:
                        self._run_backfill()
                    except Exception as exc:  # noqa: BLE001
                        self.last_error = str(exc)[:500]
                        logger.warning("Search backfill scan failed", exc_info=True)
                    continue
                try:
                    self._process(job, loop)
                except Exception as exc:  # noqa: BLE001 - один чат не должен останавливать воркер
                    self.error_count += 1
                    self.last_error = str(exc)[:500]
                    logger.warning("Search indexing failed for %s: %s", job, exc)
                    try:
                        self.store.mark_error(job, str(exc))
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    with self._condition:
                        self._processing = None
                        self._condition.notify_all()
                    if self.settings.backfill_pause_seconds > 0:
                        time.sleep(self.settings.backfill_pause_seconds)
        finally:
            try:
                loop.close()
            finally:
                self._worker_loop = None

    def _run_backfill(self) -> None:
        if self.ids_fn is None:
            return
        ids = set(self.ids_fn())
        states = self.store.chat_states()
        for context_id in sorted(ids):
            state = states.get(context_id)
            changed = state is None or state.get("state") != "indexed"
            if not changed and self.stat_fn is not None:
                current = self.stat_fn(context_id)
                if current is not None:
                    stored = (state.get("file_size"), state.get("file_mtime_ns"))
                    changed = tuple(current) != stored
            if changed:
                self.enqueue(context_id, delay=0.0)
        for context_id, state in states.items():
            if context_id not in ids and state.get("state") in ("indexed", "error", "pending"):
                try:
                    self.store.delete_context(context_id, tombstone=True)
                except Exception:  # noqa: BLE001
                    logger.debug("Could not remove orphan %s", context_id, exc_info=True)
        try:
            self.store.gc_embeddings(
                self.embeddings.model if self.embeddings is not None else None
            )
        except Exception:  # noqa: BLE001
            logger.debug("Embedding GC after backfill failed", exc_info=True)

    # -- индексация ------------------------------------------------------------
    def _process(self, context_id: str, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        if self.store.is_tombstoned(context_id):
            return
        if self.exists_fn is not None and not self.exists_fn(context_id):
            self.store.delete_context(context_id, tombstone=True)
            return
        text = self.read_document(context_id)
        if text is None:
            self.store.delete_context(context_id, tombstone=True)
            return
        self.index_document(context_id, text, loop=loop)

    def index_context_sync(self, context_id: str) -> bool:
        """Индекс одного чата синхронно (для тестов и ручного вызова)."""
        if self.store.is_tombstoned(context_id):
            return False
        text = self.read_document(context_id)
        if text is None:
            self.store.delete_context(context_id, tombstone=True)
            return False
        return self.index_document(context_id, text, loop=None)

    def index_document(
        self,
        context_id: str,
        text: str,
        *,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> bool:
        document = json.loads(text)
        if not isinstance(document, dict):
            raise ValueError("conversation document must be a JSON object")
        metadata = document.get("metadata") if isinstance(document.get("metadata"), dict) else {}
        root_id = str(metadata.get("branch_root") or context_id)
        project_id = metadata.get("project_id") or None
        if project_id is None and root_id != context_id:
            root_state = self.store.chat_state(root_id)
            if root_state:
                project_id = root_state.get("project_id")
        agent_key = metadata.get("agent_key") or metadata.get("routed_agent")
        title = str(metadata.get("title") or "")
        updated_at = str(document.get("updated_at") or metadata.get("updated_at") or "")
        stat = self.stat_fn(context_id) if self.stat_fn is not None else None
        file_size, file_mtime_ns = (int(stat[0]), int(stat[1])) if stat else (None, None)
        if self.protected is not None:
            # Keyed подпись содержимого: sha256 plaintext дал бы оракул.
            content_sig = self.protected.content_sig(text)
        else:
            content_sig = hashlib.sha256(text.encode("utf-8")).hexdigest()

        messages = visible_messages(document)
        if self.protected is not None:
            # Сравнение диффа идёт по keyed-хэшам (как хранятся в messages).
            for message in messages:
                message["text_hash"] = self.protected.message_hash(
                    str(message["role"]), str(message["text"])
                )
        existing = self.store.existing_messages(context_id)
        same_messages = (
            len(existing) == len(messages)
            and all(
                existing.get(message["message_id"], {}).get("text_hash") == message["text_hash"]
                and existing.get(message["message_id"], {}).get("role") == message["role"]
                and int(existing.get(message["message_id"], {}).get("ord", -1)) == int(message["ord"])
                for message in messages
            )
        )
        state = self.store.chat_state(context_id)
        if state and same_messages and state.get("state") == "indexed":
            columns = {
                "root_id": root_id,
                "project_id": project_id,
                "agent_key": agent_key,
                "title": title,
                "title_norm": title.casefold(),
                "updated_at": updated_at,
                "file_size": file_size,
                "file_mtime_ns": file_mtime_ns,
                "content_sig": content_sig,
            }
            self.store.update_chat_columns(context_id, columns)
            if root_id == context_id:
                self.store.update_family_columns(
                    root_id, {"project_id": project_id, "agent_key": agent_key}
                )
            self.unchanged_count += 1
            return False

        chunks, messages, truncated = build_chunks(
            document,
            context_id,
            chunk_chars=self.settings.chunk_chars,
            chunk_max_chars=self.settings.chunk_max_chars,
            chunk_overlap=self.settings.chunk_overlap,
            max_message_chars=self.settings.max_message_chars,
            max_chunks_chat=self.settings.max_chunks_chat,
        )
        if self.protected is not None:
            # Заменяем plaintext-хэши/ключи чанков на keyed (HMAC K_hash) до
            # эмбеддингов и записи в store: ни sha256, ни chunk_key открытого
            # текста на диск не попадают.
            for message in messages:
                message["text_hash"] = self.protected.message_hash(
                    str(message["role"]), str(message["text"])
                )
            for chunk in chunks:
                keyed_hash = self.protected.keyed_text_hash(str(chunk["text"]))
                chunk["text_hash"] = keyed_hash
                chunk["chunk_key"] = self.protected.chunk_key(
                    context_id,
                    int(chunk.get("ord") or 0),
                    chunk.get("message_ids") or [],
                    keyed_hash,
                )
        if self.store.chunk_count() - self.store.chunk_count(context_id) + len(chunks) > self.settings.max_chunks_user:
            self.store.mark_error(context_id, "user chunk limit reached", state="deferred_limit")
            return False

        max_bytes = int(self.settings.index_max_mb) * 1024 * 1024
        bytes_now = self.store.index_bytes()
        if bytes_now > max_bytes and not (state and state.get("state") == "indexed"):
            # Индекс пользователя уже за жёстким лимитом: новые чаты не пишем,
            # lexical по уже проиндексированному остаётся доступен.
            self.store.mark_error(context_id, "index size limit reached", state="deferred_limit")
            return False

        # При приближении к лимиту перестаём тратить диск на векторы; lexical идёт.
        if (
            self.embeddings is not None
            and self.embeddings.available
            and self.settings.mode == "hybrid"
            and bytes_now < int(max_bytes * 0.9)
        ):
            self._embed_chunks(chunks, loop=loop)

        committed = self.store.replace_context(
            context_id,
            chat={
                "root_id": root_id,
                "project_id": project_id,
                "agent_key": agent_key,
                "title": title,
                "updated_at": updated_at,
                "file_size": file_size,
                "file_mtime_ns": file_mtime_ns,
                "content_sig": content_sig,
                "truncated": truncated,
            },
            messages=messages,
            chunks=chunks,
            model=self.embeddings.model if self.embeddings is not None and self.settings.mode == "hybrid" else None,
        )
        if not committed:
            # Чат удалили, пока мы читали/эмбеддили: tombstone победил.
            return False
        if root_id == context_id:
            self.store.update_family_columns(
                root_id, {"project_id": project_id, "agent_key": agent_key}
            )
        self.indexed_count += 1
        if self.indexed_count % 100 == 0:
            try:
                self.store.gc_embeddings(
                    self.embeddings.model if self.embeddings is not None else None
                )
            except Exception:  # noqa: BLE001 - GC не должен ронять индексацию
                logger.debug("Embedding GC failed", exc_info=True)
        return True

    def _embed_chunks(self, chunks: List[Dict[str, Any]], *, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        assert self.embeddings is not None
        by_hash: Dict[str, str] = {}
        for chunk in chunks:
            by_hash.setdefault(chunk["text_hash"], chunk["text"])
        missing = self.store.missing_text_hashes(by_hash.keys(), self.embeddings.model)
        if not missing:
            return
        hashes = list(missing)
        batch_size = max(1, int(self.settings.embedding.batch_size))
        try:
            arrays = self._embed_in_batches(hashes, by_hash, batch_size, loop)
            items = []
            for text_hash, vector in zip(hashes, arrays):
                blob, norm, dims = pack_vector(vector)
                items.append((text_hash, dims, blob, norm))
            self.store.put_embeddings(self.embeddings.model, items)
            self.embed_error = None
        except Exception as exc:  # noqa: BLE001 - lexical остаётся рабочим
            self.embed_error = str(exc)[:300]
            logger.warning("Embedding of chunks failed; lexical search continues: %s", exc)

    def _embed_in_batches(
        self,
        hashes: List[str],
        by_hash: Dict[str, str],
        batch_size: int,
        loop: Optional[asyncio.AbstractEventLoop],
    ) -> List[List[float]]:
        """Эмбеддинги всех батчей в одном event loop (клиент не пересоздаётся)."""
        assert self.embeddings is not None
        timeout = max(5.0, float(self.settings.dense_timeout_ms) / 1000.0 * 10)

        async def run_all() -> List[List[float]]:
            vectors: List[List[float]] = []
            for start in range(0, len(hashes), batch_size):
                texts = [by_hash[text_hash] for text_hash in hashes[start:start + batch_size]]
                vectors.extend(
                    await asyncio.wait_for(
                        self.embeddings.embed_documents(texts), timeout=timeout
                    )
                )
            return vectors

        if loop is not None:
            return loop.run_until_complete(run_all())
        # Синхронный путь (тесты/backfill вне воркера): один asyncio.run на все
        # батчи, чтобы не открывать новый loop и клиент на каждый батч.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(run_all())
        # Метод вызван из async-кода (например, eval): гоняем отдельный loop
        # в рабочем потоке, чтобы не упасть на «asyncio.run() in running loop».
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(lambda: asyncio.run(run_all())).result()

    # -- синхронизация для тестов ---------------------------------------------
    @property
    def pending_jobs(self) -> int:
        with self._condition:
            return len(self._pending) + (1 if self._processing else 0)

    @property
    def is_idle(self) -> bool:
        with self._condition:
            return not self._pending and self._processing is None and not self._backfill_needed

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._pending or self._processing or self._backfill_needed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=min(0.1, remaining))
            return True

    def drain_sync(self, context_id: Optional[str] = None) -> None:
        """Синхронно проиндексировать один чат или все ожидающие (тесты/eval)."""
        if context_id is not None:
            self.index_context_sync(context_id)
            return
        with self._condition:
            pending = list(self._pending)
            self._pending.clear()
        for item in pending:
            self.index_context_sync(item)
