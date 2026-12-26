"""
Structured prompt section types for model context assembly.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional


PromptScope = Literal["static", "dynamic"]


@dataclass(frozen=True)
class PromptSection:
    """A named prompt section that can be assembled into model instructions."""

    key: str
    content: str
    scope: PromptScope = "dynamic"
    #: Текст секции нельзя светить в debug-выгрузках (например, инструкции
    #: проекта владельца): в отладочные данные уходит только её длина.
    redact_in_debug: bool = False

    def to_debug_dict(self) -> Dict[str, Any]:
        debug: Dict[str, Any] = {
            "key": self.key,
            "scope": self.scope,
            "length": len(self.content),
        }
        if not self.redact_in_debug:
            debug["preview"] = self.content[:240]
            # The inspector is a local, read-only debugging surface.  Preserve
            # the source section as well as its compact list preview so opening
            # a section can show what was actually sent to the model.
            debug["content"] = self.content
        return debug


@dataclass(frozen=True)
class ModelContextAssembly:
    """Structured result of assembling prompt context for a model call."""

    instructions: str
    sections: List[PromptSection]
    context_id: Optional[str] = None
    history_strategy: str = "prompt"
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_debug_payload(self) -> Dict[str, Any]:
        return {
            "context_id": self.context_id,
            "history_strategy": self.history_strategy,
            "instruction_length": len(self.instructions),
            "sections": [section.to_debug_dict() for section in self.sections],
            "metadata": dict(self.metadata),
        }
