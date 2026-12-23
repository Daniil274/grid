"""Токенизация, нормализация, FTS-запрос и сниппеты для поиска по чатам.

Никакого HTML наружу: наружу отдаётся чистый текст и диапазоны подсветки,
UI строит узлы DOM сам. Регулярки фиксированные, пользовательский ввод в них
не подставляется без re.escape.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import Dict, Iterable, List, Sequence, Set, Tuple

#: Слова из букв/цифр/подчёркивания в Unicode (кириллица и латиница).
_TOKEN_RE = re.compile(r"[0-9A-Za-z\u0400-\u04FF_]+", re.UNICODE)
#: Управляющие символы, которые нельзя держать в тексте сниппета.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

#: Частые служебные слова RU/EN: не индексируются и не считаются совпадением
#: (иначе OR-запрос «космический корабль на Марсе» находил бы «на» везде).
_STOPWORDS = frozenset({
    # RU
    "и", "в", "во", "на", "с", "со", "по", "для", "что", "как", "это", "не",
    "а", "но", "или", "у", "к", "от", "до", "за", "из", "о", "об", "при",
    "же", "бы", "то", "так", "его", "ее", "её", "их", "мы", "вы", "они",
    "он", "она", "оно", "я", "ты", "все", "весь", "уже", "еще", "ещё",
    "когда", "где", "почему", "какой", "какая", "какие", "какое", "чем",
    "тем", "чтобы", "если", "только", "можно", "нужно", "ли", "был",
    "была", "были", "будет", "есть", "нет", "да", "тебя", "меня", "нас",
    # EN
    "the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "is",
    "are", "was", "were", "be", "been", "being", "do", "does", "did",
    "how", "what", "why", "when", "where", "who", "which", "with", "by",
    "it", "its", "this", "that", "these", "those", "from", "at", "as",
    "can", "could", "should", "would", "will", "my", "your", "i", "you",
    "we", "they", "he", "she", "them", "our", "their", "has", "have", "had",
})

#: Окончания для очень лёгкого стемминга (только чтобы RU-морфология находила
#: формы слова; это не полноценный Snowball и eval проверяет его пользу).
_RU_ENDINGS: Sequence[str] = (
    "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими",
    "ился", "илась", "ились", "ются", "ется", "ить", "ать", "ять", "ться",
    "ая", "яя", "ое", "ее", "ые", "ие", "ия", "ии", "ей", "ой", "ый", "ий",
    "ов", "ев", "ам", "ям", "ах", "ях", "ом", "ем", "ую", "юю",
    "а", "я", "о", "е", "и", "ы", "у", "ю", "ь",
)


def clean_text(text: str) -> str:
    """Убрать управляющие символы и нормализовать пробелы, сохранив абзацы."""
    if not isinstance(text, str):
        text = str(text or "")
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub("", text)
    return text


def normalize_for_token(text: str) -> str:
    """Текст для токенизации: NFKC, без управляющих, casefold."""
    return clean_text(text).casefold()


#: Символы, характерные для путей, идентификаторов и кодов ошибок.
_EXACT_MARKERS = frozenset("/\\._:-@#")
#: Код из заглавных букв/цифр (EACCES, HTTP2, PG-13) без пробелов.
_EXACT_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,}$")


def is_exact_query(query: str) -> bool:
    """Похож ли запрос на точный идентификатор, путь или код ошибки.

    Для таких запросов лексический канал точнее и дешевле: эмбеддинг пути
    или кода ошибки шумный и легко поднимает соседние сообщения с общими
    словами («лог», «файл») выше точного совпадения. Запрос с пробелами
    считается обычным текстом, если он не заключён в кавычки.
    """
    cleaned = clean_text(query).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in "\"'":
        return True
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    if any(ch in _EXACT_MARKERS for ch in cleaned):
        return True
    return bool(_EXACT_CODE_RE.match(cleaned))


def tokenize(text: str) -> List[str]:
    """Токены текста в нижнем регистре в порядке появления, без стоп-слов."""
    tokens = _TOKEN_RE.findall(normalize_for_token(text))
    return [token for token in tokens if token not in _STOPWORDS and len(token) > 1]


@lru_cache(maxsize=65536)
def stem_token(token: str) -> str:
    """Очень лёгкая основа токена для BM25/FTS (RU-окончания и EN-плюрал)."""
    token = token.casefold()
    if not token:
        return token
    if any("\u0400" <= ch <= "\u04ff" for ch in token) and len(token) >= 5:
        for ending in _RU_ENDINGS:
            if token.endswith(ending) and len(token) - len(ending) >= 4:
                return token[: -len(ending)]
        return token
    if token.isascii() and token.isalpha() and len(token) > 4:
        if token.endswith("ies") and len(token) > 5:
            return token[:-3] + "y"
        if token.endswith("ing") and len(token) > 6:
            return token[:-3]
        if token.endswith("es") and len(token) > 5:
            return token[:-2]
        if token.endswith("s") and not token.endswith("ss"):
            return token[:-1]
    return token


def token_spans(text: str) -> List[Tuple[str, str, int, int]]:
    """``(оригинал, основа, start, end)`` токенов очищенного текста."""
    cleaned = clean_text(text)
    found: List[Tuple[str, str, int, int]] = []
    for match in _TOKEN_RE.finditer(cleaned):
        raw = match.group(0)
        token = raw.casefold()
        found.append((token, stem_token(token), match.start(), match.end()))
    return found


def index_tokens(text: str) -> str:
    """Строка токенов (основ), которую кладём в FTS5."""
    return " ".join(stem_token(token) for token in tokenize(text))


def query_terms(query: str, max_terms: int = 32) -> List[Tuple[str, str]]:
    """``(токен, основа)`` запроса без повторов основ, не длиннее *max_terms*."""
    seen: Set[str] = set()
    terms: List[Tuple[str, str]] = []
    for token in tokenize(query):
        stem = stem_token(token)
        if not stem or stem in seen:
            continue
        seen.add(stem)
        terms.append((token, stem))
        if len(terms) >= max_terms:
            break
    return terms


def _quote_fts(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def fts_query(query: str, max_terms: int = 32) -> str:
    """Безопасный FTS5 MATCH-запрос: только кавычки/префиксы, никаких операторов.

    Термины соединяются через OR: BM25 сам поднимет документы, где совпало
    больше слов; при пустом запросе возвращается пустая строка.
    """
    terms = query_terms(query, max_terms=max_terms)
    if not terms:
        return ""
    parts = []
    for _token, stem in terms:
        # Префикс помогает и морфологии, и началу длинных идентификаторов.
        parts.append(_quote_fts(stem) + "*")
    return " OR ".join(parts)


def query_stems(query: str, max_terms: int = 32) -> Set[str]:
    return {stem for _token, stem in query_terms(query, max_terms=max_terms)}


def _merge_ranges(ranges: Iterable[Tuple[int, int]]) -> List[List[int]]:
    ordered = sorted((int(a), int(b)) for a, b in ranges if b > a)
    merged: List[List[int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def make_snippet(text: str, query: str, max_chars: int = 320, max_terms: int = 32) -> Dict[str, object]:
    """Сниппет 240–320 символов вокруг первого совпадения и диапазоны подсветки.

    Возвращает только текст и пары ``[start, end]`` относительно этого текста;
    HTML не генерируется, поэтому XSS через содержимое чата невозможен.
    """
    cleaned = clean_text(text)
    if len(cleaned) > 8000:
        cleaned = cleaned[:8000]
    if not cleaned:
        return {"text": "", "highlights": []}
    stems = query_stems(query, max_terms=max_terms)
    matches: List[Tuple[int, int]] = []
    if stems:
        for _token, stem, start, end in token_spans(cleaned):
            if stem in stems:
                matches.append((start, end))
    if not matches:
        snippet = " ".join(cleaned.split())
        return {"text": snippet[:max_chars], "highlights": []}
    first_start = matches[0][0]
    start = max(0, first_start - max_chars // 3)
    if start > 0:
        space = cleaned.find(" ", start)
        if 0 <= space < first_start:
            start = space + 1
    end = min(len(cleaned), start + max_chars)
    if end < len(cleaned):
        space = cleaned.rfind(" ", start, end)
        if space > first_start:
            end = space
    snippet = cleaned[start:end]
    highlights: List[Tuple[int, int]] = []
    for match_start, match_end in matches:
        if match_end <= start or match_start >= end:
            continue
        highlights.append((max(match_start, start) - start, min(match_end, end) - start))
    return {"text": snippet, "highlights": _merge_ranges(highlights)}


# ---------------------------------------------------------------------------
# Защищённый (protected) профиль: единый версионируемый точный нормализатор.
#
# Legacy-функции выше (stem_token/index_tokens/fts_query/...) не меняются и
# остаются для незащищённого режима и миграции. Защищённый профиль использует
# только точные токены без стемминга и без префиксов; версия нормализатора
# входит в ключевые HMAC и в meta индекса, поэтому её смена инвалидирует
# производный индекс (он перестраивается).
# ---------------------------------------------------------------------------

#: Версия точного нормализатора. Меняется только вместе с правилами ниже.
NORMALIZER_VERSION = "grid-norm-v1"


def normalize_exact_text(text: str) -> str:
    """Канонический текст для точного индекса: NFKC, без контроля, casefold.

    Пробелы не схлопываются в токенах, но ``clean_text`` уже нормализует
    переводы строк; для токенизации это не важно. Никаких стеммингов и
    удаления диакритики (кроме NFKC-совместимых форм).
    """
    return clean_text(text).casefold()


def exact_tokens(text: str) -> List[str]:
    """Точные токены без стемминга и без префиксов (RU/EN/цифры/подчёркивание).

    Единый нормализатор для индексации и запроса: ``exact_tokens`` вызывается
    в обоих местах. Стоп-слова и однобуквенные токены отбрасываются так же,
    как в legacy-токенизаторе, но формы слов не сливаются.
    """
    tokens = _TOKEN_RE.findall(normalize_exact_text(text))
    return [token for token in tokens if token not in _STOPWORDS and len(token) > 1]


def exact_query_tokens(query: str, max_terms: int = 32) -> List[str]:
    """Уникальные точные токены запроса в порядке появления (без основ)."""
    seen: Set[str] = set()
    result: List[str] = []
    for token in exact_tokens(query):
        if token in seen:
            continue
        seen.add(token)
        result.append(token)
        if len(result) >= max_terms:
            break
    return result


def exact_token_spans(text: str) -> List[Tuple[str, int, int]]:
    """``(точный_токен, start, end)`` по очищенному тексту (для подсветки)."""
    cleaned = clean_text(text)
    return [
        (match.group(0).casefold(), match.start(), match.end())
        for match in _TOKEN_RE.finditer(cleaned)
    ]


def make_snippet_exact(
    text: str, query: str, max_chars: int = 320, max_terms: int = 32
) -> Dict[str, object]:
    """Сниппет для protected-режима: подсветка только точных токенов.

    Никакого стемминга/префиксов: совпадением считается только тот же самый
    нормализованный токен. Формат ответа идентичен ``make_snippet``.
    """
    cleaned = clean_text(text)
    if len(cleaned) > 8000:
        cleaned = cleaned[:8000]
    if not cleaned:
        return {"text": "", "highlights": []}
    wanted = set(exact_query_tokens(query, max_terms=max_terms))
    matches: List[Tuple[int, int]] = []
    if wanted:
        for token, start, end in exact_token_spans(cleaned):
            if token in wanted:
                matches.append((start, end))
    if not matches:
        snippet = " ".join(cleaned.split())
        return {"text": snippet[:max_chars], "highlights": []}
    first_start = matches[0][0]
    start = max(0, first_start - max_chars // 3)
    if start > 0:
        space = cleaned.find(" ", start)
        if 0 <= space < first_start:
            start = space + 1
    end = min(len(cleaned), start + max_chars)
    if end < len(cleaned):
        space = cleaned.rfind(" ", start, end)
        if space > first_start:
            end = space
    snippet = cleaned[start:end]
    highlights: List[Tuple[int, int]] = []
    for match_start, match_end in matches:
        if match_end <= start or match_start >= end:
            continue
        highlights.append((max(match_start, start) - start, min(match_end, end) - start))
    return {"text": snippet, "highlights": _merge_ranges(highlights)}
