"""Извлечение видимых сообщений из документа разговора и нарезка на чанки.

Чанки детерминированы: тот же документ и настройки дают те же ``chunk_key`` и
тот же текст, поэтому повторная индексация идемпотентна, а кэш эмбеддингов по
``text_hash`` переиспользуется между ветками и повторами.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Tuple

from core.interruption import (
    COMPACTED_TYPE,
    CONTEXT_SEED_TYPE,
    CONTINUATION_TYPE,
    INTERRUPTED_TYPE,
    is_legacy_project_context_seed,
)
from web_chat.search.text import clean_text

#: Типы служебных сообщений, которые не являются диалогом и не индексируются.
_NON_DIALOGUE_TYPES = frozenset({
    COMPACTED_TYPE,
    INTERRUPTED_TYPE,
    CONTINUATION_TYPE,
    CONTEXT_SEED_TYPE,
})


def _content_text(content: Any) -> str:
    """Только текстовые части сообщения; картинки и tool-payload не берём."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
                continue
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind in (None, "text", "input_text", "output_text"):
                value = part.get("text")
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)
    return str(content or "")


def _is_tool_result(entry: Dict[str, Any]) -> bool:
    metadata = entry.get("metadata") or {}
    if metadata.get("kind") == "tool_result":
        return True
    content = entry.get("content")
    return (
        entry.get("role") == "assistant"
        and isinstance(content, str)
        and content.startswith("Tool result of ")
    )


def visible_messages(document: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Видимые сообщения диалога: user/assistant, без tool-результатов и маркеров."""
    result: List[Dict[str, Any]] = []
    conversation = document.get("conversation_history") or []
    if not isinstance(conversation, list):
        return result
    for index, entry in enumerate(conversation):
        if not isinstance(entry, dict):
            continue
        if entry.get("role") not in ("user", "assistant"):
            continue
        if _is_tool_result(entry):
            continue
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        if metadata.get("type") in _NON_DIALOGUE_TYPES:
            continue
        if is_legacy_project_context_seed(metadata):
            continue
        text = clean_text(_content_text(entry.get("content")))
        if not text.strip():
            continue
        message_id = str(metadata.get("message_id") or f"anon-{index}")
        timestamp = str(entry.get("timestamp") or "")
        text_hash = hashlib.sha256(
            (str(entry.get("role")) + "\x00" + text).encode("utf-8")
        ).hexdigest()
        result.append({
            "message_id": message_id,
            "role": str(entry.get("role")),
            "text": text,
            "timestamp": timestamp,
            "ord": len(result),
            "text_hash": text_hash,
        })
    return result


def _window_text(text: str, max_chars: int, overlap: float) -> List[str]:
    """Длинный текст режется окнами с перекрытием (для одного сообщения)."""
    if len(text) <= max_chars:
        return [text]
    step = max(1, int(max_chars * (1.0 - max(0.0, min(0.5, overlap)))))
    windows: List[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        windows.append(text[start:end])
        if end >= len(text):
            break
        start += step
    return windows


def build_chunks(
    document: Dict[str, Any],
    context_id: str,
    *,
    chunk_chars: int = 1200,
    chunk_max_chars: int = 1800,
    chunk_overlap: float = 0.15,
    max_message_chars: int = 32000,
    max_chunks_chat: int = 10000,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """``(чанки, видимые сообщения, truncated)`` для одного документа разговора."""
    messages = visible_messages(document)
    truncated = False
    # Ограничиваем сообщение: больше лимита не индексируем, помечаем truncated.
    units: List[Tuple[Dict[str, Any], str]] = []
    for message in messages:
        text = message["text"]
        if len(text) > max_message_chars:
            text = text[:max_message_chars]
            truncated = True
        for window in _window_text(text, chunk_max_chars, chunk_overlap):
            units.append((message, window))

    chunks: List[Dict[str, Any]] = []
    current_parts: List[str] = []
    current_len = 0
    current_spans: List[Dict[str, Any]] = []
    current_messages: List[str] = []
    current_role = "user"

    def flush() -> None:
        nonlocal current_parts, current_len, current_spans, current_messages, current_role
        if not current_parts:
            return
        body = "\n\n".join(current_parts)
        text_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
        ord_index = len(chunks)
        message_ids: List[str] = []
        for span in current_spans:
            mid = span["message_id"]
            if mid not in message_ids:
                message_ids.append(mid)
        anchor = message_ids[0] if message_ids else ""
        chunk_key = hashlib.sha256(
            f"{context_id}|{ord_index}|{','.join(message_ids)}|{text_hash}".encode("utf-8")
        ).hexdigest()[:32]
        chunks.append({
            "chunk_key": chunk_key,
            "text": body,
            "text_hash": text_hash,
            "message_ids": message_ids,
            "anchor_message_id": anchor,
            "role": current_role,
            "ord": ord_index,
            "spans": current_spans,
        })
        current_parts = []
        current_len = 0
        current_spans = []
        current_messages = []
        current_role = "user"

    for message, text in units:
        separator = 2 if current_parts else 0  # "\n\n"
        if current_parts and (current_len + separator + len(text) > chunk_max_chars or current_len >= chunk_chars):
            flush()
        if not current_parts:
            current_role = message["role"]
        part_start = current_len + separator if current_parts else 0
        current_parts.append(text)
        current_len += separator + len(text)
        current_spans.append({
            "message_id": message["message_id"],
            "role": message["role"],
            "timestamp": message["timestamp"],
            "start": part_start,
            "end": current_len,
        })
        if message["message_id"] not in current_messages:
            current_messages.append(message["message_id"])
    flush()

    if len(chunks) > max_chunks_chat:
        chunks = chunks[-max_chunks_chat:]
        truncated = True
        for index, chunk in enumerate(chunks):
            if chunk["ord"] != index:
                chunk["ord"] = index
                chunk["chunk_key"] = hashlib.sha256(
                    f"{context_id}|{index}|{','.join(chunk['message_ids'])}|{chunk['text_hash']}".encode("utf-8")
                ).hexdigest()[:32]

    for chunk in chunks:
        chunk["chars"] = len(chunk["text"])
        chunk["message_ids_json"] = json.dumps(
            chunk["message_ids"], ensure_ascii=False, separators=(",", ":")
        )
        # Компактные массивы вместо объектов с длинными ключами: на чанк
        # экономится заметная доля JSON, при этом все поля сохраняются.
        chunk["spans_json"] = json.dumps(
            [
                [
                    span["message_id"],
                    span["role"],
                    span["timestamp"],
                    span["start"],
                    span["end"],
                ]
                for span in chunk["spans"]
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return chunks, messages, truncated
