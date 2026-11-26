"""The message a caller hands to an agent: plain text or SDK input items.

Callers pass either text or, when the message carries images, a JSON-encoded
SDK message: ``{"role": "user", "content": [{"type": "input_text", ...},
{"type": "input_image", ...}]}``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, List, Union

from schemas import ImageContent, ImageUrl, TextContent

IMAGE_PART_TYPES = ("input_image", "image_url")

# Parts that carry a file rather than text or an image. ContextMessage keeps
# text and images only, so these become a short text placeholder instead of an
# invalid part that would fail ContextMessage validation.
FILE_PART_TYPES = ("input_file", "input_audio", "audio", "file", "video_url")

# What stands in for a file part that carried no file name.
FILE_PLACEHOLDER = "[Audio message]"


@dataclass(frozen=True)
class AgentInput:
    """A parsed agent message: what the SDK receives, and whether it has images."""

    items: Union[str, List[Any]]
    multimodal: bool

    @property
    def is_text(self) -> bool:
        return isinstance(self.items, str)


def _has_image(message: Any) -> bool:
    content = message.get("content") if isinstance(message, dict) else None
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") in (*IMAGE_PART_TYPES, "input_file", "input_audio")
        for part in content
    )


def parse_agent_input(message: str) -> AgentInput:
    """Text stays text; a JSON SDK message becomes a one-item input list."""
    if not message.lstrip().startswith("{"):
        return AgentInput(message, multimodal=False)
    try:
        parsed = json.loads(message)
    except ValueError:
        return AgentInput(message, multimodal=False)
    if isinstance(parsed, dict) and "role" in parsed:
        return AgentInput([parsed], multimodal=_has_image(parsed))
    # Any other JSON is what the user typed.
    return AgentInput(message, multimodal=False)


def context_content(sdk_message: dict) -> List[Any]:
    """The content of an SDK message as ContextMessage parts (text and images).

    Audio, video and document parts cannot be stored in ``ContextMessage``:
    they become a text placeholder (their file name, or ``[Audio message]``)
    so that the stored conversation always validates.
    """
    parts: List[Any] = []
    placeholder: str = FILE_PLACEHOLDER
    for part in sdk_message.get("content") or []:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "input_text":
            parts.append(TextContent(type="text", text=part.get("text", "")))
        elif kind == "input_image":
            parts.append(
                ImageContent(
                    type="image_url",
                    image_url=ImageUrl(
                        url=part.get("image_url", ""), detail=part.get("detail", "auto")
                    ),
                )
            )
        elif kind in FILE_PART_TYPES:
            filename = part.get("filename") if isinstance(part, dict) else None
            if filename:
                placeholder = str(filename)
            continue
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            # Any other text-bearing part (e.g. ``output_text``).
            parts.append(TextContent(type="text", text=part["text"]))
        # Anything else cannot be stored in a ContextMessage and is dropped.
    if not parts:
        parts.append(TextContent(type="text", text=placeholder))
    return parts
