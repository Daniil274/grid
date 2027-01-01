"""Служебные назначения аккаунта tester.

Четыре назначения выдаёт только админ в форме инвайта; они дают доступ
исключительно к соответствующим сервисным моделям на ресурсах оператора:
embeddings, policy decisions, STT и TTS. Обычные ключи оператора, агенты,
субагенты и роутер сюда не входят.
"""

from __future__ import annotations

from typing import Iterable

TESTER = "tester"

SERVICE_EMBEDDINGS = "embeddings"
SERVICE_POLICY_DECISIONS = "policy_decisions"
SERVICE_STT = "stt"
SERVICE_TTS = "tts"

SERVICES: tuple[str, ...] = (
    SERVICE_EMBEDDINGS,
    SERVICE_POLICY_DECISIONS,
    SERVICE_STT,
    SERVICE_TTS,
)

SERVICE_LABELS: dict[str, str] = {
    SERVICE_EMBEDDINGS: "Embeddings",
    SERVICE_POLICY_DECISIONS: "Policy decisions",
    SERVICE_STT: "Speech to text (STT)",
    SERVICE_TTS: "Text to speech (TTS)",
}

SERVICE_DESCRIPTIONS: dict[str, str] = {
    SERVICE_EMBEDDINGS: "Векторный поиск по памяти на ресурсе оператора.",
    SERVICE_POLICY_DECISIONS: "Модель решений для проверки действий политики.",
    SERVICE_STT: "Голосовой ввод на ресурсе оператора.",
    SERVICE_TTS: "Озвучка ответов на ресурсе оператора.",
}

_ALIASES = {
    "embedding": SERVICE_EMBEDDINGS,
    "embeddings": SERVICE_EMBEDDINGS,
    "vector": SERVICE_EMBEDDINGS,
    "policy": SERVICE_POLICY_DECISIONS,
    "policy_decision": SERVICE_POLICY_DECISIONS,
    "policy_decisions": SERVICE_POLICY_DECISIONS,
    "policy-decisions": SERVICE_POLICY_DECISIONS,
    "decisions": SERVICE_POLICY_DECISIONS,
    "stt": SERVICE_STT,
    "speech_to_text": SERVICE_STT,
    "transcription": SERVICE_STT,
    "tts": SERVICE_TTS,
    "text_to_speech": SERVICE_TTS,
    "synthesis": SERVICE_TTS,
}


def normalize_service(value: str) -> str | None:
    """Каноническое имя назначения или None, если оно неизвестно."""
    key = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    if key == "policy_decisions" or key == "policy_decision":
        return SERVICE_POLICY_DECISIONS
    return _ALIASES.get(key) or _ALIASES.get(str(value or "").strip().lower())


def normalize_services(values: Iterable[str] | None) -> tuple[str, ...]:
    """Отсортированный уникальный список известных назначений.

    Неизвестные значения отбрасываются; строгую проверку делает
    :func:`parse_services`.
    """
    found: set[str] = set()
    for value in values or ():
        name = normalize_service(value)
        if name is not None:
            found.add(name)
    return tuple(name for name in SERVICES if name in found)


def parse_services(values: Iterable[str] | None) -> tuple[str, ...]:
    """Строгий разбор: неизвестное назначение — ValueError."""
    found: set[str] = set()
    for value in values or ():
        if not str(value or "").strip():
            continue
        name = normalize_service(value)
        if name is None:
            raise ValueError(
                f"Unknown service {value!r}: choose one of {', '.join(SERVICES)}."
            )
        found.add(name)
    return tuple(name for name in SERVICES if name in found)


def encode_services(services: Iterable[str]) -> str:
    """Строка для хранения в SQLite (никогда не секрет)."""
    return ",".join(normalize_services(services))


def decode_services(text: str | None) -> tuple[str, ...]:
    """Обратное чтение строки назначений."""
    return normalize_services((text or "").split(","))


def all_services() -> list[dict[str, str]]:
    return [
        {"id": name, "label": SERVICE_LABELS[name], "description": SERVICE_DESCRIPTIONS[name]}
        for name in SERVICES
    ]
