"""A conversation's agent sessions: how full they are, compaction and forks.

An agent's SDK session holds everything it did in a conversation. It is
measured against the model's window (core.context_budget) and, past the
threshold, summarized and replaced by the summary - the chat people see stays
as it is. Every compaction starts a new session epoch, so a fork knows which
steps the summary already covers. A conversation forks before an edited
message: the branch's session is the original's up to that message. A fork
into a new chat cuts the same way after a turn, and deleting a turn cuts that
turn's items out of the session.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Dict, Optional, Tuple

from core.compact import COMPACTED_TYPE, compact_conversation
from core.conversation.context_budget import (
    DIALOGUE_BUDGET_MIN,
    DIALOGUE_BUDGET_SHARE,
    TOOL_TAIL_TOKENS,
    item_tokens,
    preserved_dialogue_items,
    recent_turn_tool_tail,
    request_tokens,
    session_transcript,
)
from core.interruption import CONTINUATION_TYPE
from core.managers.session_manager import fast

logger = logging.getLogger("grid.agent_factory")

#: Stored user messages that start a turn: one the user sent, or a Continue.
TURN_START_TYPES = ("user_input", CONTINUATION_TYPE)


def is_turn_start(message: Any) -> bool:
    metadata = getattr(message, "metadata", None) or {}
    return getattr(message, "role", None) == "user" and metadata.get("type", "user_input") in TURN_START_TYPES


def turn_bounds(messages: list, index: int) -> Tuple[Optional[int], int]:
    """(start, end) of the turn ``messages[index]`` belongs to: its request,
    and the next turn's (or the end). Start is None before the first turn."""
    start = next((i for i in range(index, -1, -1) if is_turn_start(messages[i])), None)
    end = next((i for i in range(index + 1, len(messages)) if is_turn_start(messages[i])), len(messages))
    return start, end


def _is_assistant_message(item: Any) -> bool:
    """An SDK session item that is the model's written message (not a tool call)."""
    return isinstance(item, dict) and item.get("role") == "assistant" and item.get("type", "message") == "message"


def _session_stamp(session: Any) -> Optional[Tuple[int, int]]:
    """``(строк, id последней строки)`` сессии с cursor API, если она умеет это дёшево."""
    stats = getattr(session, "_stats", None)
    if not callable(stats):
        return None
    lock = getattr(session, "_db_lock", None)
    try:
        if lock is not None:
            with lock:
                return stats()
        return stats()
    except Exception:  # noqa: BLE001 - a session that cannot count is read as before
        return None


class _SessionReadCache:
    """Элементы одной SDK-сессии: прочитаны целиком один раз и поддерживаются вровень с записями.

    У обычной SDK ``Session`` нет cursor API: каждый обычный ход (замер токенов,
    чтение истории ходом) снова загружал всю длинную сессию с диска. Кэш привязан
    к одному объекту сессии и повторяет её ``add_items``, ``pop_item`` и
    ``clear_session``: дописывания его продлевают, сброс очищает, а у другой сессии
    (другой агент или чат) свой кэш. Сами элементы не урезаются, tool calls и их
    результаты на месте. Сессия с cursor API (``FileSQLiteSession``) сверяется со
    своей отметкой строк, поэтому запись из другого соединения или переписанный
    файл сбрасывают кэш, а не отдают устаревшую историю.
    """

    _ATTR = "_grid_read_cache"

    def __init__(self, session: Any) -> None:
        self.session = session
        self._lock = threading.RLock()
        self._items: Optional[list] = None
        self._tokens: Optional[int] = None
        self._stamp: Optional[Tuple[int, int]] = None

    def _now(self) -> Optional[Tuple[int, int]]:
        return _session_stamp(self.session)

    def _valid(self) -> bool:
        """Совпадают ли кэшированные элементы с сессией; устаревший кэш сбрасывает."""
        if self._items is None:
            return False
        if self._stamp is None:
            return True  # обычная Session: её записи идут через обёрнутые методы
        current = self._now()
        if current is None or current == self._stamp:
            return True
        self._items = None
        self._tokens = None
        self._stamp = None
        return False

    def remember(self, items: list, before: Optional[Tuple[int, int]] = None) -> list:
        """Запомнить полное чтение; если сессия изменилась во время чтения — не кэшировать."""
        with self._lock:
            after = self._now()
            if before is not None and after is not None and after != before:
                self._items = None
                self._tokens = None
                self._stamp = None
                return list(items)
            self._items = list(items)
            self._tokens = request_tokens(self._items)
            self._stamp = after
            return list(items)

    def invalidate(self) -> None:
        with self._lock:
            self._items = None
            self._tokens = None
            self._stamp = None

    def peek(self) -> Optional[list]:
        with self._lock:
            if not self._valid():
                return None
            return list(self._items or [])

    def tokens_and_count(self) -> Optional[Tuple[int, int]]:
        with self._lock:
            if not self._valid():
                return None
            return int(self._tokens or 0), len(self._items or [])

    def extend(self, items: list, before: Optional[Tuple[int, int]] = None) -> None:
        """Продлить кэш дописанными элементами, если он ещё верен сессии."""
        added = list(items)
        with self._lock:
            if self._items is None:
                return
            if before is not None and self._stamp is not None and before != self._stamp:
                self.invalidate()
                return
            self._items.extend(added)
            self._tokens = int(self._tokens or 0) + request_tokens(added)
            after = self._now()
            if before is not None and after is not None and after[0] != before[0] + len(added):
                self.invalidate()  # кто-то ещё писал в сессию: посчитаем её целиком заново
                return
            self._stamp = after

    def install(self) -> bool:
        session = self.session
        cls = type(session)
        if cls.__module__.startswith("unittest.mock"):
            return False  # тестовые моки ждут собственные вызовы, а не обёртку
        try:
            orig_get = session.get_items
            orig_add = session.add_items
            orig_clear = session.clear_session
            orig_pop = getattr(session, "pop_item", None)
        except AttributeError:
            return False
        if any(type(method).__module__.startswith("unittest.mock")
               for method in (orig_get, orig_add, orig_clear, orig_pop) if method is not None):
            return False
        cache = self

        async def get_items(limit: Optional[int] = None):
            if limit is not None and int(limit) == 0:
                return []
            if limit is not None and int(limit) < 0:
                return await orig_get(limit)
            cached = cache.peek()
            if cached is not None:
                return cached if limit is None else cached[-int(limit):]
            if limit is not None:
                return await orig_get(limit)
            before = cache._now()
            items = await orig_get()
            return cache.remember(items, before)

        async def add_items(items):
            payload = list(items) if items is not None else []
            before = cache._now()
            result = await orig_add(payload)
            cache.extend(payload, before)
            return result

        async def clear_session():
            result = await orig_clear()
            with cache._lock:
                now = cache._now()
                if now is not None and now[0] != 0:
                    cache.invalidate()  # в сессию успели записать помимо сброса
                else:
                    cache._items = []
                    cache._tokens = 0
                    cache._stamp = now
            return result

        async def pop_item():
            before = cache._now()
            item = await orig_pop()
            with cache._lock:
                if cache._items is None:
                    return item
                stale = before is not None and cache._stamp is not None and before != cache._stamp
                now = cache._now()
                expected = before[0] - (1 if item is not None else 0) if before is not None else None
                rows_ok = expected is None or now is None or now[0] == expected
                if not stale and rows_ok and item is not None and cache._items and cache._items[-1] == item:
                    removed = cache._items.pop()
                    cache._tokens = max(0, int(cache._tokens or 0) - item_tokens(removed))
                    cache._stamp = now
                elif not stale and rows_ok and item is None and not cache._items:
                    cache._stamp = now
                else:
                    cache.invalidate()
            return item

        try:
            setattr(session, "get_items", get_items)
            setattr(session, "add_items", add_items)
            setattr(session, "clear_session", clear_session)
            if orig_pop is not None:
                setattr(session, "pop_item", pop_item)
            setattr(session, self._ATTR, self)
        except (AttributeError, TypeError):
            return False
        return True


def _install_read_cache(session: Any) -> Optional[_SessionReadCache]:
    """The read cache of *session*, installed once per session object."""
    if session is None:
        return None
    cache = getattr(session, _SessionReadCache._ATTR, None)
    if isinstance(cache, _SessionReadCache) and cache.session is session:
        return cache
    new_cache = _SessionReadCache(session)
    return new_cache if new_cache.install() else None


async def _session_tokens_and_count(session: Any) -> Optional[Tuple[int, int]]:
    """``(токены, строки)`` сессии: её cursor API, иначе счёт из кэша чтения."""
    counted = await fast(session, "atoken_estimate_and_count")
    if counted is not None:
        return counted
    cache = _install_read_cache(session)
    cached = cache.tokens_and_count() if cache is not None else None
    if cached is not None:
        return cached
    items = await session.get_items()
    return request_tokens(items), len(items)


async def _replace_session_items(session: Any, items: list, original: list) -> None:
    """Заменить содержимое сессии, вернув *original* при сбое записи *items*.

    В протоколе SDK Session нет атомарной замены: clear_session + add_items
    при сбое add_items оставляет сессию пустой и теряет историю. Прежние
    элементы возвращаются best-effort, а ошибка пробрасывается вызывающему.
    """
    await session.clear_session()
    try:
        if items:
            await session.add_items(items)
    except Exception:
        logger.warning(
            "Writing a session replacement failed; restoring the previous items",
            exc_info=True,
        )
        try:
            if original:
                await session.clear_session()
                await session.add_items(original)
        except Exception:
            logger.error("Could not restore the previous session items", exc_info=True)
        raise


class SessionUpkeep:
    """Measures, compacts and forks the agents' sessions of a conversation.

    Mixed into AgentFactory (core.agent_factory); relies on
    self.context_manager, self._get_agent_session, self.models,
    self.compact_config and self._compact_tracking.
    """

    def sync_memory_from_context(self, messages, context_id=None) -> list:
        """Best-effort distillation of messages about to leave the SDK session.

        Skipped when a model already reads every answered turn (``extract_on_turn``
        with ``extract_with_model``): those turns are in memory, and the heuristic
        here would only add sentence fragments beside the model's records.
        With *context_id* (compaction), each distilled record goes to its level
        of that chat (core.factory.memory.store_distilled_records) - a project
        chat's facts never land in the shared user memory from compaction.
        """
        try:
            config = getattr(self, "config", None)
            if config is None or not hasattr(config, "get_memory_config"):
                return []
            settings = config.get_memory_config()
            if not settings.enabled or not settings.extract_on_compact:
                return []
            if settings.extract_on_turn and settings.extract_with_model:
                return []
            manager = self.get_memory_manager()
            if manager is None:
                return []
            normalized = []
            for message in messages:
                if not isinstance(message, dict):
                    continue
                item = dict(message)
                content = item.get("content", "")
                if isinstance(content, list):
                    item["content"] = "\n".join(
                        part.get("text", "") for part in content
                        if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text")
                    )
                normalized.append(item)
            levels_of = getattr(self, "memory_levels", None)
            if context_id and levels_of is not None:
                levels = levels_of(context_id)
                if levels:
                    from core.factory.memory import store_distilled_records

                    records = levels[-1][1].extract_records_from_messages(normalized)
                    return store_distilled_records(
                        levels, records, source_ref=f"chat:{context_id}")
            return manager.extract_and_store_from_messages(normalized)
        except Exception:
            logger.warning("Memory extraction failed; compaction continues", exc_info=True)
            return []

    def _session_epoch(self, context_id: str, agent_key: str) -> int:
        """How many times *agent_key*'s session in *context_id* was replaced by a summary."""
        epochs = self.context_manager.get_context_metadata(context_id).get("session_epochs") or {}
        return int(epochs.get(agent_key, 0))

    def _bump_session_epoch(self, context_id: str, agent_key: str) -> None:
        epochs = dict(self.context_manager.get_context_metadata(context_id).get("session_epochs") or {})
        epochs[agent_key] = int(epochs.get(agent_key, 0)) + 1
        self.context_manager.update_context_metadata(context_id, {"session_epochs": epochs})

    async def _strip_legacy_context_footers(self, session: Any) -> None:
        """Retain legacy history until a provenance-aware atomic migration exists.

        The footer's text is not evidence of service ownership: file reads and
        assistant quotations can contain the exact same suffix. The SDK Session
        protocol also has no atomic compare-and-replace; clear/add loses history
        on failure or concurrent append. Never rewrite persistent data here.
        Kept as a safe hook for the pending footer-free turn/tool contract.
        """
        return

    async def fork_conversation(self, context_id: str, message_id: str) -> str:
        """Branch *context_id* at user message *message_id*, for an edited version of it.

        The branch holds the messages before it (ContextManager.fork_context)
        and, for each agent that worked in the conversation, its session up to
        the point where the turn of that message started - so the agent in the
        branch remembers every step before the edit, tool calls included, and
        nothing after. The cut is the turn's ``session_mark``. When the session
        was summarized since that mark, no exact cut exists: that agent's
        session in the branch starts empty and it reads the copied messages as a
        transcript instead. Returns the branch id.
        """
        branch_id, _ = self.context_manager.fork_context(context_id, message_id)
        messages = self.context_manager.conversation_view(context_id)["messages"]
        index = next(i for i, m in enumerate(messages) if (m.metadata or {}).get("message_id") == message_id)
        await self._copy_sessions(context_id, branch_id, messages, index)
        return branch_id

    async def fork_to_new(self, context_id: str, message_id: str) -> str:
        """A new conversation that is *context_id* up to the end of *message_id*'s turn.

        The fork holds every message through that turn and, like a branch, each
        agent's session up to the same point; the original is left as it is.
        Returns the new conversation's id.
        """
        messages = self._messages(context_id)
        index = self._message_index(messages, message_id)
        _, end = turn_bounds(messages, index)
        fork_id = self.context_manager.copy_context(context_id, end)
        await self._copy_sessions(context_id, fork_id, messages, end)
        return fork_id

    async def delete_message(self, context_id: str, message_id: str) -> Dict[str, Any]:
        """Delete a message from the chat and from what the agent remembers.

        A message the user sent as a turn takes its whole turn with it: the
        answer, the interruption, the messages added mid-turn, and the part of
        the agent's session the turn wrote - its request, tool calls and
        results. Any other message (an answer, say) goes alone; an answer also
        leaves the session as the turn's last assistant message. When the
        session was summarized since that turn, there is nothing exact to cut:
        only the chat changes. Returns ``{"removed": [ids], "context": bool}``,
        ``context`` telling whether the agent's session changed.
        """
        messages = self._messages(context_id)
        index = self._message_index(messages, message_id)
        start, end = turn_bounds(messages, index)
        whole_turn = index == start
        doomed = messages[start:end] if whole_turn else [messages[index]]
        target = messages[index]
        answer = target.role == "assistant" and (target.metadata or {}).get("type") == "agent_response"

        context = False
        span = await self._turn_span(context_id, messages, start, end) if start is not None else None
        if span is not None and (whole_turn or answer):
            agent, epoch, session, turn_items, low, high, total = span
            if whole_turn:
                cut = list(range(low, high))
            else:
                # The turn's own items are at [low, high) of the session.
                answers = [i for i in range(low, high) if _is_assistant_message(turn_items[i - low])]
                cut = answers[-1:]
            if cut:
                kept, original = await self._session_without(
                    session, turn_items, low, high, total, set(cut)
                )
                try:
                    await _replace_session_items(session, kept, original)
                    context = True
                except Exception:
                    logger.warning(
                        "Could not remove the turn from the session of %s in %s; its history is kept",
                        agent, context_id, exc_info=True,
                    )

        removed = [(m.metadata or {}).get("message_id") for m in doomed]
        removed = [mid for mid in removed if mid]
        self.context_manager.remove_messages(context_id, removed)
        if context:
            self.context_manager.shift_session_marks(context_id, agent, epoch, high, -len(cut))
        return {"removed": removed, "context": context}

    def _messages(self, context_id: str) -> list:
        view = self.context_manager.conversation_view(context_id)
        if view is None:
            raise KeyError(f"Unknown conversation {context_id}")
        return view["messages"]

    @staticmethod
    def _message_index(messages: list, message_id: str) -> int:
        for index, message in enumerate(messages):
            if (message.metadata or {}).get("message_id") == message_id:
                return index
        raise KeyError(f"No message {message_id}")

    async def _turn_span(self, context_id: str, messages: list, start: int, end: int) -> Optional[tuple]:
        """Where the turn of ``messages[start:end]`` sits in its agent's session:
        (agent, epoch, session, items, first item, end item, total); None when
        unknown - no mark, or the session was summarized since.

        *items* are the session's own items of that turn, at ``[low, high)`` of
        the session's *total*: the history around them is not read here.
        """
        mark = (messages[start].metadata or {}).get("session_mark") or {}
        agent = mark.get("agent")
        if not agent:
            return None
        epoch = int(mark.get("epoch", 0))
        if epoch != self._session_epoch(context_id, agent):
            return None
        session = self._get_agent_session(agent, context_id)
        _install_read_cache(session)
        following = next(
            (
                (m.metadata or {})["session_mark"]
                for m in messages[end:]
                if ((m.metadata or {}).get("session_mark") or {}).get("agent") == agent
            ),
            None,
        )
        low = int(mark.get("items", 0))
        # How far the session grew is a count, not a read of every tool result.
        total = await fast(session, "acount_items")
        if total is None:
            total = len(await session.get_items())
        high = int(following["items"]) if following and int(following.get("epoch", 0)) == epoch else total
        if not 0 <= low <= high <= total:
            return None
        return agent, epoch, session, await self._session_items(session, low, high), low, high, total

    @staticmethod
    async def _session_items(session: Any, start: int, stop: int) -> list:
        """The session's items at ``[start, stop)``, oldest first."""
        sliced = await fast(session, "aitems_slice", start, stop)
        return sliced if sliced is not None else (await session.get_items())[start:stop]

    @staticmethod
    async def _session_without(
        session: Any, items: list, low: int, high: int, total: int, dropped: set
    ) -> tuple[list, list]:
        """The session's items without those at the absolute positions *dropped*, and the whole.

        *items* are the turn's own items, at ``[low, high)`` of the session's
        *total*; the history before and after them is read as two slices, not as
        the whole session (a turn's tool results can be most of it).
        """
        kept_turn = [item for index, item in enumerate(items, start=low) if index not in dropped]
        before = await fast(session, "aitems_slice", 0, low)
        after = await fast(session, "aitems_slice", high, total)
        if before is None or after is None:
            whole = await session.get_items()
            return [item for index, item in enumerate(whole) if index not in dropped], whole
        return [*before, *kept_turn, *after], [*before, *items, *after]

    async def _copy_sessions(self, source_id: str, target_id: str, messages: list, index: int) -> None:
        """Give *target_id* each agent's session of *source_id* as it was when
        ``messages[index]``'s turn started (all of it past the last turn)."""
        epochs = self.context_manager.get_context_metadata(source_id).get("session_epochs") or {}
        target_epochs = dict(epochs)
        agents = {(m.metadata or {}).get("agent") for m in messages} - {None}
        for agent in sorted(agents):
            source = self._get_agent_session(agent, source_id)
            _install_read_cache(source)
            # How much the agent did is a count; its items are read only when the
            # session cannot copy them itself (a session without the cursor API).
            total = await fast(source, "acount_items")
            if total is None:
                total = len(await source.get_items())
            if not total:
                continue
            # The first turn of this agent at or after the cut.
            mark = next(
                (
                    (m.metadata or {})["session_mark"]
                    for m in messages[index:]
                    if ((m.metadata or {}).get("session_mark") or {}).get("agent") == agent
                ),
                None,
            )
            if mark is None:
                cut = total  # the agent did nothing after the cut
            elif int(mark.get("epoch", 0)) == int(epochs.get(agent, 0)) and mark["items"] <= total:
                cut = mark["items"]
            else:
                # Summarized since: the copied marks of this agent no longer apply.
                target_epochs[agent] = int(epochs.get(agent, 0)) + 1
                logger.info("Conversation %s: %s starts from the transcript (session was compacted)", target_id, agent)
                continue
            if cut:
                target = self._get_agent_session(agent, target_id)
                _install_read_cache(target)
                copied = await fast(source, "acopy_prefix_to", target.session_id, cut)
                if copied is None:
                    await target.add_items((await source.get_items())[:cut])
        self.context_manager.update_context_metadata(target_id, {"session_epochs": target_epochs})

    async def context_usage(self, agent_key: str, context_id: Optional[str] = None) -> Dict[str, int]:
        """How full *agent_key*'s context is in a conversation: tokens, window, threshold.

        Measured on the agent's SDK session - what the model reads - not on the
        stored chat, which holds only the visible text.
        """
        context_id = context_id or self.get_active_context_id()
        session = self._get_agent_session(agent_key, context_id)
        _install_read_cache(session)
        counted = await fast(session, "atoken_estimate_and_count")
        if counted is not None:
            tokens = counted[0]
        else:
            cached = await _session_tokens_and_count(session)
            tokens = cached[0] if cached is not None else 0
        return {
            "tokens": tokens,
            "window": self.models.context_window(agent_key),
            "threshold": self.models.compact_threshold(agent_key, self.compact_config),
        }

    async def _summary_of(self, items: list, key: Optional[str], *, auto: bool) -> Optional[list]:
        """Session *items* as summary messages, by the compaction model or
        *key*'s model chain as fallbacks; None when every candidate failed or
        wrote nothing - logged, never raised.

        The summary is measured against the session's real size
        (``request_tokens`` of *items*), never against the clipped transcript
        the summarizer reads (``session_transcript``): a session of huge tool
        outputs clips to a transcript that can be smaller than its own summary,
        and that must not abort compaction as "not smaller than the context".
        """
        raw_tokens_before = request_tokens(items)
        candidates = self._compact_candidates(key)
        if not candidates:
            logger.warning("Compacting the session of %s has no model to write the summary", key)
            return None
        for client, model, responses_api in candidates:
            summary = await self._summary_by(
                items, key, client, model, responses_api, auto, raw_tokens_before
            )
            if summary is not None:
                return summary
        return None

    def _compact_candidates(self, key: Optional[str]) -> list:
        """Every summary-model candidate in fallback order, ready to call.

        ``ModelProvider.compact_requests`` is the list (the configured summary
        model, then the agent's model chain); a models object without it - a
        stand-in offering only the single-candidate ``compact_request`` - gives
        one candidate. A candidate that does not resolve is dropped, never
        raised: the ones after it get their chance.
        """
        requests = getattr(self.models, "compact_requests", None)
        if callable(requests):
            return [tuple(candidate) for candidate in requests(key) if candidate]
        single = getattr(self.models, "compact_request", None)
        if not callable(single):
            return []
        try:
            candidate = tuple(single(key))
        except Exception:
            logger.warning(
                "Compacting the session of %s has no model to write the summary",
                key, exc_info=True,
            )
            return []
        return [candidate] if any(candidate) else []

    async def _summary_by(
        self,
        items: list,
        key: Optional[str],
        client: Any,
        model: Optional[str],
        responses_api: Optional[dict],
        auto: bool,
        raw_tokens_before: int,
    ) -> Optional[list]:
        """Session *items* as summary messages, by one summary-model candidate."""
        compact_cfg = self.compact_config
        try:
            result = await compact_conversation(
                messages=session_transcript(items),
                llm_client=client,
                model=model,
                suppress_followup_questions=True,
                is_auto_compact=auto,
                max_output_tokens=compact_cfg.summary_max_output_tokens,
                compact_cfg=compact_cfg,
                responses_api=responses_api,
                raw_tokens_before=raw_tokens_before,
            )
        except Exception:
            logger.warning(
                "Compacting the session of %s by %s failed; trying the next candidate",
                key, model, exc_info=True,
            )
            return None
        summary = [
            {"role": message.role, "content": message.get_text()}
            for message in result.summary_messages
            if message.get_text().strip()
        ]
        if not result.success() or not summary:
            logger.warning(
                "Compacting the session of %s by %s produced no summary: %s",
                key, model,
                result.user_display_message or result.error_message or result.status.value,
            )
            return None
        return summary

    @staticmethod
    def _summary_text(summary: list) -> str:
        """The summary messages as one text, for the chat marker and the result."""
        return "\n\n".join(
            str(item.get("content", ""))
            for item in summary
            if isinstance(item, dict) and str(item.get("content", "")).strip()
        )

    async def summarize_session(
        self, session: Any, model_key: Optional[str], *, above_tokens: int = 0
    ) -> Optional[Dict[str, int]]:
        """Replace *session* by a summary of it when it holds more than *above_tokens*.

        For a session that belongs to no conversation of the chat - an
        executor's, continued by its context id (tools.orchestrator_tools): the
        chat is not touched and the auto-compact bookkeeping does not apply.
        The summary is written by ``compact.summary_model``, else by
        *model_key*. Returns ``{"tokens_before", "tokens_after"}``, or None
        when nothing was summarized; a failure is logged, never raised.
        """
        _install_read_cache(session)
        items = await session.get_items()
        if not items:
            return None
        tokens_before = request_tokens(items)
        if tokens_before <= above_tokens:
            return None
        logger.info("Summarizing the session of %s: ~%d tokens", model_key, tokens_before)
        summary = await self._summary_of(items, model_key, auto=False)
        if summary is None:
            return None
        try:
            await _replace_session_items(session, summary, items)
        except Exception:
            logger.warning(
                "Summarizing the session of %s failed to write; the previous session is kept",
                model_key, exc_info=True,
            )
            return None
        tokens_after = request_tokens(summary)
        logger.info("Summarized the session of %s: ~%d -> ~%d tokens", model_key, tokens_before, tokens_after)
        return {"tokens_before": tokens_before, "tokens_after": tokens_after}

    async def compact_session(
        self, agent_key: str, context_id: str, *, force: bool = False, in_turn: bool = False,
        overflow: bool = False,
    ) -> Optional[Dict[str, int]]:
        """Summarize *agent_key*'s session in a conversation, keeping the dialogue.

        Without ``force`` only when the session is past the auto-compact
        threshold (core.context_budget) and compaction has not failed
        ``compact.auto.max_consecutive_failures`` times in a row. The compaction
        model reads the session - messages, tool calls and their results - and
        the session is replaced by its summary followed by the clean dialogue
        (``preserved_dialogue_items``): what the user asked and the agent
        answered stays in the session, and the technical work folds into the
        summary. ``in_turn`` - a compaction between the tool steps of a run -
        also keeps the newest tool calls and results of the active turn
        (``recent_turn_tool_tail``), so a run compacted mid-flight keeps the
        results it is working from. Both stay inside budgets that always leave
        the compacted session smaller than both the threshold and what it was.
        The stored chat users see keeps every message; it only gains a
        display-only marker (COMPACTED_TYPE).
        That marker holds the summary text, so a session seeded after it (an
        agent taking the conversation over) reads the compacted part instead of
        the whole pre-compaction history, and the other agents' sessions of the
        conversation are cleared to re-seed the same way. ``force`` - a manual
        compact - resets the lockout the auto path earned by failing in a row.
        Returns ``{"tokens_before", "tokens_after", "summary"}``, or None when
        nothing was compacted; a failure is logged, never raised.
        """
        compact_cfg = self.compact_config
        if not compact_cfg.enabled or not (force or compact_cfg.auto.enabled):
            return None
        failures = self.__dict__.setdefault("_compact_failures_by_session", {})
        key = (context_id, agent_key)
        if force and not overflow:
            # A manual compact is an explicit request: the lockout the auto
            # path earned by failing in a row does not apply to it.
            failures.pop(key, None)
        session = self._get_agent_session(agent_key, context_id)
        _install_read_cache(session)
        if not force:
            # Whether there is anything to do is a token count, and a session
            # counts its own tokens without being read: under the threshold
            # (the common turn) nothing else happens here.
            counted = await fast(session, "atoken_estimate_and_count")
            if counted is not None:
                estimated, rows = counted
                if not rows or estimated <= self.models.compact_threshold(agent_key, compact_cfg):
                    return None
            else:
                cached = await _session_tokens_and_count(session)
                if cached is not None:
                    estimated, rows = cached
                    if not rows or estimated <= self.models.compact_threshold(agent_key, compact_cfg):
                        return None
            if failures.get(key, 0) >= compact_cfg.auto.max_consecutive_failures:
                logger.warning(
                    "Auto-compact of %s skipped after %d failures in a row",
                    agent_key,
                    failures[key],
                )
                return None
        items = await session.get_items()
        if not items:
            return None
        tokens_before = request_tokens(items)
        window = self.models.context_window(agent_key)
        if not force:
            if tokens_before <= self.models.compact_threshold(agent_key, compact_cfg):
                return None
        logger.info("Compacting the session of %s: ~%d/%d tokens", agent_key, tokens_before, window)
        summary = await self._summary_of(items, agent_key, auto=not force)
        if summary is None:
            failures[key] = failures.get(key, 0) + 1
            return None
        threshold = self.models.compact_threshold(agent_key, compact_cfg)
        # The compacted session must stay under the threshold (or the next
        # request would compact it again, forever), and - unless the compact
        # was asked for by hand, which answers an explicit request, not the
        # shrinking guarantee - smaller than what it was (or a mid-turn
        # compaction could loop), so the dialogue and the tool tail share what
        # is left of that ceiling once the summary is paid for.
        strict = not force or overflow or in_turn
        if threshold > 0:
            target_max = min(threshold, tokens_before - 1) if strict else threshold
        else:
            target_max = tokens_before - int(strict)
        summary_tokens = request_tokens(summary)
        # Keep the input the running SDK call is answering, including images,
        # steering and setup outputs. Historical dialogue may be cleaned; this
        # input may not. Reserve its budget before allocating the tool tail.
        active_index = None
        if in_turn:
            active_index = next(
                (i for i in range(len(items) - 1, -1, -1)
                 if isinstance(items[i], dict) and items[i].get("role") == "user"),
                None,
            )
        active = [items[active_index]] if active_index is not None else []
        active_tokens = request_tokens(active)
        remaining = target_max - summary_tokens - active_tokens
        if strict and remaining < 0:
            failures[key] = failures.get(key, 0) + 1
            return None
        tail_items = (
            recent_turn_tool_tail(items, max_tokens=min(TOOL_TAIL_TOKENS, max(0, remaining)))
            if in_turn
            else []
        )
        tail_tokens = request_tokens(tail_items)
        dialogue_budget = (
            max(DIALOGUE_BUDGET_MIN, int(threshold * DIALOGUE_BUDGET_SHARE))
            if threshold > 0
            else DIALOGUE_BUDGET_MIN
        )
        available = remaining - tail_tokens
        budget = min(dialogue_budget, available)
        active_dialogue = []
        if active_index is not None and budget > 0:
            active_dialogue = preserved_dialogue_items(items[active_index + 1:], budget=budget)
            budget -= request_tokens(active_dialogue)
        dialogue_items = preserved_dialogue_items(items[:active_index], budget=budget) if budget > 0 else []
        compacted_items = list(summary) + dialogue_items + active + active_dialogue + list(tail_items)
        tokens_after = request_tokens(compacted_items)
        if strict and tokens_after > target_max:
            # Dialogue and tail helpers may keep one oversized item/pair.
            compacted_items = list(summary) + active + list(tail_items)
            tokens_after = request_tokens(compacted_items)
            if tokens_after > target_max:
                compacted_items = list(summary) + active
                tokens_after = request_tokens(compacted_items)
            if tokens_after > target_max:
                failures[key] = failures.get(key, 0) + 1
                return None
        await asyncio.to_thread(self.sync_memory_from_context, items, context_id)
        try:
            await _replace_session_items(session, compacted_items, items)
        except Exception:
            failures[key] = failures.get(key, 0) + 1
            logger.warning(
                "Compacting the session of %s failed to write; the previous session is kept",
                agent_key, exc_info=True,
            )
            return None
        failures.pop(key, None)
        # Turn marks taken before this point no longer count items of this session.
        self._bump_session_epoch(context_id, agent_key)
        logger.info("Compacted the session of %s: ~%d -> ~%d tokens", agent_key, tokens_before, tokens_after)
        # The chat keeps its own visible log beside the agent session, so a
        # compaction would otherwise leave no trace in the thread. Drop a
        # display-only marker into it: it never reaches the model, but the chat
        # shows where the context was rewritten. ``append_message_to`` returns
        # False for contexts that are not chat conversations, which is fine.
        summary_text = self._summary_text(summary)
        self.context_manager.append_message_to(
            context_id,
            "assistant",
            "",
            metadata={
                "type": COMPACTED_TYPE,
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                "summary": summary_text,
            },
        )
        # The other agents of this conversation hold sessions of their own,
        # each now stale - a full history the summary has replaced.
        await self._clear_stale_sibling_sessions(context_id, agent_key)
        return {
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "summary": summary_text,
        }

    async def _clear_stale_sibling_sessions(self, context_id: str, agent_key: str) -> None:
        """Clear the other agents' sessions of *context_id* after a compaction.

        Every agent of a conversation keeps a session of it; when one agent's
        session is compacted, the others still hold theirs in full - stale,
        uncompacted, free to sit far past every threshold until that agent's
        own turn comes. Each is cleared, so its next turn re-seeds it from the
        compacted conversation (the summary marker and the dialogue after it,
        ``turns._seed_session``) instead of replaying the pre-compaction
        history. Its session epoch is bumped with it: a fork mark taken before
        no longer cuts a session that was rewritten. Best effort - a sibling
        that cannot be cleared keeps its history and is compacted by its own
        turn; never raised.
        """
        sessions = getattr(self, "_agent_sessions", None) or {}
        for (other_key, other_context), other in list(sessions.items()):
            if other_context != context_id or other_key == agent_key:
                continue
            try:
                if not await other.get_items(limit=1):
                    continue  # already empty: it seeds anew on its own
                await other.clear_session()
            except Exception:
                logger.warning(
                    "Clearing the stale session of %s in %s failed",
                    other_key, context_id, exc_info=True,
                )
                continue
            self._bump_session_epoch(context_id, other_key)
            logger.info(
                "Cleared the stale session of %s in %s: it re-seeds from the compacted conversation",
                other_key, context_id,
            )
