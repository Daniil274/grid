"""Воспроизводимый RU/EN eval поиска по чатам (lexical / hybrid).

Запуск из корня репозитория::

    python evals/search/run_eval.py --mode both

Корпус и запросы — фиксированные JSONL без PII (``corpus.jsonl``,
``queries.jsonl``); пороги — ``thresholds.json``. Hybrid по умолчанию
использует детерминированный concept-эмбеддер (без сети и моделей), чтобы
проверять слияние каналов и деградации в CI; для реального замера можно
передать свой embedder вызывающему коду через :func:`evaluate`.

Корпус содержит двух пользователей: сервис поиска строится отдельно на
каждого (как в проде — своя ``search.sqlite`` в каталоге пользователя), поэтому
eval одновременно проверяет изоляцию пользователей, ветки, удалённые чаты и
tool-шум. Схема корпуса/запросов и то, что пороги не ослаблены относительно
плана, проверяются до прогона (:func:`validate_schema`).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from schemas.config import SearchConfig  # noqa: E402
from web_chat.search.service import SearchService  # noqa: E402
from web_chat.search.text import tokenize  # noqa: E402

EVAL_DIR = Path(__file__).resolve().parent

#: Типы запросов, которые понимает раннер и проверка покрытия.
ALLOWED_QUERY_TYPES = frozenset({
    "ru_lexical", "morphology", "en_lexical", "cross_lingual", "semantic",
    "exact_id", "long_message", "branch",
    "filter_project", "filter_agent", "filter_date", "filter_combined",
    "negative", "negative_filter", "negative_deleted",
    "negative_tool_noise", "negative_other_user",
})

#: Негативные типы: expected_message_ids обязан быть пустым.
NEGATIVE_TYPES = frozenset({
    "negative", "negative_filter", "negative_deleted",
    "negative_tool_noise", "negative_other_user",
})

#: Минимальные значения порогов из плана prj-dcb189f2-3r. Проверка не даёт
#: незаметно ослабить ``thresholds.json`` (нужно >= для quality и <= для
#: доли ошибок/утечек).
THRESHOLD_FLOORS: Dict[str, Dict[str, Tuple[str, float]]] = {
    "lexical": {
        "recall_at_20": (">=", 0.75),
        "ndcg_at_10": (">=", 0.60),
        "zero_rate_ok": ("<=", 0.02),
        "negative_false_hit_max": ("<=", 0.15),
    },
    "hybrid": {
        "recall_at_50": (">=", 0.90),
        "recall_at_20": (">=", 0.75),
        "ndcg_at_10": (">=", 0.75),
        "cross_lingual_recall_at_20": (">=", 0.80),
        "exact_id_mrr_at_10": (">=", 0.90),
        "zero_rate_ok": ("<=", 0.02),
        "negative_false_hit_max": ("<=", 0.10),
    },
}

#: Минимальное покрытие запросов по категориям (независимо от порогов).
QUERY_TYPE_FLOORS: Dict[str, int] = {
    "ru_lexical": 10,
    "morphology": 8,
    "en_lexical": 8,
    "cross_lingual": 10,
    "semantic": 8,
    "exact_id": 8,
    "long_message": 2,
    "branch": 4,
    "filter_project": 4,
    "filter_agent": 2,
    "filter_date": 2,
    "negative_filter": 2,
    "filter_combined": 1,
    "negative": 2,
    "negative_deleted": 2,
    "negative_tool_noise": 2,
    "negative_other_user": 2,
}

#: Минимум чатов/запросов на каждого пользователя (двое пользователей).
MIN_ACTIVE_CHATS_PER_USER = 10
MIN_QUERIES_PER_USER = 20

#: Небольшой двуязычный словарь концептов для офлайн-эмбеддера eval.
_CONCEPTS: Sequence[Sequence[str]] = (
    ("кошк", "котик", "кот", "котят", "мурлыч", "плед", "одеял", "лап", "питом", "спит", "тёпл", "тепл", "хозяин", "корм", "кошач", "cat", "kitten", "feline", "knead", "blanket", "scent", "territory", "gland", "pet", "sleep", "warm", "vet", "ветеринар"),
    ("systemd", "systemctl", "journalctl", "автозапуск", "сервис", "daemon", "unit", "boot", "timer", "расписан", "schedule", "enable"),
    ("docker", "container", "контейнер", "prune", "build", "сборк", "образ", "image", "cache", "кэш", "compose", "network", "сет", "layer", "слои"),
    ("postgres", "postgresql", "vacuum", "sql", "database", "база", "таблиц", "table", "locks", "блокиров", "explain", "analyze", "scan", "индекс"),
    ("pytest", "fixture", "fixtures", "parametrize", "python", "asyncio", "taskgroup", "gather", "decorator", "декоратор", "yield", "test", "тест"),
    ("eacces", "permission", "права", "доступ", "chmod", "chown", "forbidden", "ошибк", "каталог", "запис", "file", "файл", "лог", "log", "path", "путь"),
    ("борщ", "свёкл", "капуст", "рецепт", "бульон", "тыкв", "суп", "блендер", "готов", "cook", "recipe", "soup", "pumpkin", "blender", "food"),
    ("hiking", "trip", "travel", "поход", "горы", "горах", "палатк", "аптечк", "рюкзак", "pack", "mountain", "winter", "зимой", "water", "layers", "термос"),
    ("compact", "компакт", "context", "контекст", "summary", "сводк", "диалог", "истори", "dialog", "history", "переписк", "окно", "window", "model", "модел"),
    ("semantic", "embeddings", "эмбеддинг", "вектор", "vector", "similar", "похож", "retrieval", "поиск", "search", "cache", "кэш", "query", "запрос", "вопрос"),
    ("prj", "identifier", "идентификатор", "ticket", "тикет", "search", "поиск", "лог", "log"),
    ("git", "commit", "коммит", "branch", "ветк", "merge", "слиян", "rebase", "reflog", "конфликт", "conflict", "reset", "rollback", "откат"),
    ("dns", "сеть", "network", "proxy", "прокси", "tls", "сертификат", "resolver", "ttl", "ip", "домен", "firewall", "порт", "port"),
    ("prometheus", "grafana", "histogram_quantile", "alert", "алерт", "метрик", "metrics", "latency", "задержк", "p95", "quantile"),
    ("javascript", "typescript", "css", "react", "dom", "браузер", "browser", "frontend", "верстк", "html", "grid", "сайдбар", "sidebar", "useeffect", "usememo", "overflow", "rerender"),
    ("backup", "бэкап", "резервн", "restore", "восстанов", "диск", "disk", "raid", "snapshot", "архив", "archive", "data", "данные", "удален"),
    ("email", "письм", "smtp", "password", "пароль", "ssh", "key", "ключ", "oauth", "jwt", "токен", "token", "issuer", "signature", "подпис", "authorized_keys", "ed25519", "логин", "login"),
    ("календар", "calendar", "встреч", "meeting", "расписан", "пятниц", "сред", "понедельник", "дедлайн", "релиз", "release", "феврал", "январ"),
    ("миграц", "migration", "схем", "schema", "ноч", "ветк", "branch"),
)


class FakeConceptEmbedder:
    """Детерминированный эмбеддер по концептам (RU↔EN), без сети."""

    model = "eval/concept"
    available = True

    def __init__(self) -> None:
        self.dims = max(8, len(_CONCEPTS))

    def _vector(self, text: str) -> List[float]:
        vector = [0.0] * self.dims
        for token in tokenize(text):
            folded = token.casefold()
            for index, words in enumerate(_CONCEPTS):
                if any(folded.startswith(word) for word in words):
                    vector[index] += 1.0
        return vector

    async def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        return [self._vector(text) for text in texts]

    async def embed_query(self, text: str) -> List[float]:
        return self._vector(text)


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def corpus_document(chat: Dict[str, Any]) -> str:
    """Превратить запись корпуса в сохранённый документ разговора."""
    metadata = {
        "title": chat.get("title") or "",
        "project_id": chat.get("project_id"),
        "agent_key": chat.get("agent_key"),
    }
    if chat.get("branch_root"):
        # Индексатор берёт root_id ветки из metadata.branch_root.
        metadata["branch_root"] = chat["branch_root"]
    history = []
    for message in chat.get("messages") or []:
        history.append({
            "role": message.get("role") or "user",
            "content": message.get("content") or "",
            "timestamp": message.get("timestamp") or chat.get("updated_at") or "",
            "metadata": {
                "message_id": message.get("message_id"),
                **(message.get("metadata") or {}),
            },
        })
    return json.dumps({
        "metadata": metadata,
        "conversation_history": history,
        "updated_at": chat.get("updated_at") or "",
    }, ensure_ascii=False)


def _chats_by_user(chats: Sequence[Dict[str, Any]], *, include_deleted: bool = False) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for chat in chats:
        if chat.get("deleted") and not include_deleted:
            continue
        grouped[str(chat.get("user") or "")].append(chat)
    return grouped


def _active_branch_map(chats_by_user: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Dict[str, str]]:
    """root_id -> активный context_id для каждого пользователя."""
    result: Dict[str, Dict[str, str]] = {}
    for user, user_chats in chats_by_user.items():
        active: Dict[str, str] = {}
        for chat in user_chats:
            root = str(chat.get("branch_root") or chat["id"])
            if chat["id"] == root:
                active.setdefault(root, root)
            if chat.get("is_active"):
                active[root] = chat["id"]
        result[user] = active
    return result


def _make_service(
    mode: str,
    docs: Dict[str, str],
    active_map: Dict[str, str],
    embedder: Optional[Any],
) -> Tuple[SearchService, str, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory(prefix="search-eval-")
    settings = SearchConfig(
        enabled=True,
        mode="hybrid" if mode == "hybrid" else "lexical",
        rate_burst=1000,
        rate_per_minute=100000,
        dense_min_similarity=0.2,
        debounce_seconds=0.0,
        backfill_pause_seconds=0.0,
    )
    service = SearchService(
        Path(tmp.name) / "search.sqlite",
        settings,
        read_document=lambda context_id: docs.get(context_id),
        exists_fn=lambda context_id: context_id in docs,
        ids_fn=lambda: set(docs),
        active_branch_provider=lambda root_id: active_map.get(str(root_id)),
        embedder=embedder if mode == "hybrid" else None,
        start_worker=False,
    )
    for context_id in sorted(docs):
        service.indexer.index_context_sync(context_id)
    return service, tmp.name, tmp


def build_service(
    mode: str,
    chats: Sequence[Dict[str, Any]],
    *,
    embedder: Optional[Any] = None,
) -> tuple[SearchService, str, tempfile.TemporaryDirectory]:
    """Собрать временный индекс для одного набора чатов (без разделения по user)."""
    docs = {
        chat["id"]: corpus_document(chat)
        for chat in chats
        if not chat.get("deleted")
    }
    active: Dict[str, str] = {}
    for chat in chats:
        if chat.get("deleted"):
            continue
        root = str(chat.get("branch_root") or chat["id"])
        if chat["id"] == root:
            active.setdefault(root, root)
        if chat.get("is_active"):
            active[root] = chat["id"]
    return _make_service(mode, docs, active, embedder)


def build_user_services(
    mode: str,
    chats: Sequence[Dict[str, Any]],
    *,
    embedder: Optional[Any] = None,
) -> Tuple[Dict[str, SearchService], List[tempfile.TemporaryDirectory]]:
    """Отдельный ``SearchService`` на каждого пользователя (как в проде)."""
    grouped = _chats_by_user(chats)
    active_maps = _active_branch_map(grouped)
    services: Dict[str, SearchService] = {}
    temps: List[tempfile.TemporaryDirectory] = []
    for user in sorted(grouped):
        docs = {chat["id"]: corpus_document(chat) for chat in grouped[user]}
        service, _dir, tmp = _make_service(
            mode, docs, active_maps.get(user, {}), embedder
        )
        services[user] = service
        temps.append(tmp)
    return services, temps


def _close_services(services: Dict[str, SearchService], temps: Sequence[tempfile.TemporaryDirectory]) -> None:
    for service in services.values():
        try:
            service.close()
        except Exception:  # noqa: BLE001 - очистка не должна маскировать результат
            pass
    for tmp in temps:
        try:
            tmp.cleanup()
        except Exception:  # noqa: BLE001
            pass


def project_ids_for(query: Dict[str, Any]) -> Optional[set]:
    filters = query.get("filters") or {}
    project_id = filters.get("project_id")
    return {project_id} if project_id else None


async def run_queries(
    services: Dict[str, SearchService],
    queries: Sequence[Dict[str, Any]],
    chats: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Прогнать запросы и посчитать метрики качества/скорости/утечек."""
    per_query: List[Dict[str, Any]] = []
    latencies: List[float] = []
    answerable = negatives = 0
    recalls20 = recalls50 = ndcgs = mrrs = 0.0
    zero_answerable = 0
    negative_hits = 0
    cross_total = cross_hit = 0
    exact_total = exact_mrr = 0.0
    leaks = 0

    # Множества для проверки утечек: удалённые и чужие сообщения/контексты.
    allowed_contexts: Dict[str, set] = defaultdict(set)
    allowed_messages: Dict[str, set] = defaultdict(set)
    deleted_contexts: set = set()
    deleted_messages: set = set()
    message_user: Dict[str, str] = {}
    for chat in chats or []:
        user = str(chat.get("user") or "")
        if chat.get("deleted"):
            deleted_contexts.add(chat["id"])
            for message in chat.get("messages") or []:
                deleted_messages.add(message.get("message_id"))
        else:
            allowed_contexts[user].add(chat["id"])
            for message in chat.get("messages") or []:
                mid = message.get("message_id")
                allowed_messages[user].add(mid)
                message_user[mid] = user

    by_type: Dict[str, Dict[str, Any]] = {}

    for query in queries:
        user = str(query.get("user") or "")
        service = services.get(user)
        if service is None:
            raise ValueError(f"Нет сервиса для пользователя {user!r} (запрос {query.get('id')})")
        filters = query.get("filters") or {}
        started = time.perf_counter()
        payload = await service.search(
            query["query"],
            project_ids=project_ids_for(query),
            agent_key=filters.get("agent_key"),
            date_from=filters.get("date_from"),
            date_to=filters.get("date_to"),
            limit=50,
            offset=0,
        )
        latencies.append((time.perf_counter() - started) * 1000.0)
        results = payload.get("results") or []
        result_ids = [item["message_id"] for item in results]
        result_ids = list(dict.fromkeys(result_ids))
        expected = list(query.get("expected_message_ids") or [])
        expected_set = set(expected)
        relevant_at = lambda k: [mid for mid in result_ids[:k] if mid in expected_set]

        for item in results:
            context_id = item.get("context_id")
            message_id = item.get("message_id")
            leaked = (
                context_id in deleted_contexts
                or context_id not in allowed_contexts.get(user, set())
                or message_id in deleted_messages
                or message_user.get(message_id) not in (None, user)
                or (message_id not in allowed_messages.get(user, set()))
            )
            if leaked:
                leaks += 1

        query_type = str(query.get("type") or "unknown")
        type_bucket = by_type.setdefault(
            query_type,
            {"queries": 0, "answerable": 0, "negatives": 0, "recall_at_20": 0.0,
             "ndcg_at_10": 0.0, "mrr_at_10": 0.0, "zero": 0, "negative_hits": 0},
        )
        type_bucket["queries"] += 1

        if expected:
            answerable += 1
            type_bucket["answerable"] += 1
            retrieved20 = relevant_at(20)
            retrieved50 = relevant_at(50)
            recalls20 += len(retrieved20) / len(expected_set)
            recalls50 += len(retrieved50) / len(expected_set)
            if not result_ids:
                zero_answerable += 1
                type_bucket["zero"] += 1
            dcg = sum(1.0 / math.log2(rank + 2) for rank, mid in enumerate(result_ids[:10]) if mid in expected_set)
            ideal = sum(1.0 / math.log2(rank + 2) for rank in range(min(len(expected_set), 10)))
            query_ndcg = dcg / ideal if ideal else 0.0
            ndcgs += query_ndcg
            mrr = 0.0
            for rank, mid in enumerate(result_ids[:10]):
                if mid in expected_set:
                    mrr = 1.0 / (rank + 1)
                    break
            mrrs += mrr
            type_bucket["recall_at_20"] += len(retrieved20) / len(expected_set)
            type_bucket["ndcg_at_10"] += query_ndcg
            type_bucket["mrr_at_10"] += mrr
            if query.get("type") == "cross_lingual":
                cross_total += 1
                if retrieved20:
                    cross_hit += 1
            if query.get("type") == "exact_id":
                exact_total += 1
                exact_mrr += mrr
        else:
            negatives += 1
            type_bucket["negatives"] += 1
            if result_ids:
                negative_hits += 1
                type_bucket["negative_hits"] += 1

        per_query.append({
            "id": query.get("id"),
            "user": user,
            "type": query.get("type"),
            "query": query.get("query"),
            "result_ids": result_ids[:10],
            "expected": expected,
            "degraded": bool(payload.get("degraded")),
        })

    for bucket in by_type.values():
        if bucket["answerable"]:
            n = bucket["answerable"]
            bucket["recall_at_20"] = bucket["recall_at_20"] / n
            bucket["ndcg_at_10"] = bucket["ndcg_at_10"] / n
            bucket["mrr_at_10"] = bucket["mrr_at_10"] / n
        if bucket["negatives"]:
            bucket["negative_hit_rate"] = bucket["negative_hits"] / bucket["negatives"]
        else:
            bucket["negative_hit_rate"] = 0.0

    latencies.sort()
    p50 = latencies[len(latencies) // 2] if latencies else 0.0
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0.0
    return {
        "answerable": answerable,
        "negatives": negatives,
        "recall_at_20": recalls20 / answerable if answerable else 0.0,
        "recall_at_50": recalls50 / answerable if answerable else 0.0,
        "ndcg_at_10": ndcgs / answerable if answerable else 0.0,
        "mrr_at_10": mrrs / answerable if answerable else 0.0,
        "zero_rate_ok": zero_answerable / answerable if answerable else 0.0,
        "negative_false_hit": negative_hits / negatives if negatives else 0.0,
        "cross_lingual_recall_at_20": cross_hit / cross_total if cross_total else 0.0,
        "exact_id_mrr_at_10": exact_mrr / exact_total if exact_total else 0.0,
        "leaks": leaks,
        "p50_ms": round(p50, 3),
        "p95_ms": round(p95, 3),
        "by_type": by_type,
        "per_query": per_query,
    }


def baseline_metrics(chats: Sequence[Dict[str, Any]], queries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Старый каталожный baseline: title + первые 4000 символов первого сообщения."""
    grouped = _chats_by_user(chats)
    rows_by_user: Dict[str, List[Tuple[Dict[str, Any], str, str]]] = {}
    for user, user_chats in grouped.items():
        rows = []
        for chat in user_chats:
            messages = chat.get("messages") or []
            first = next((m for m in messages if m.get("role") in ("user", "assistant")), None)
            first_id = first.get("message_id") if first else ""
            text = ((chat.get("title") or "") + " " + ((first or {}).get("content") or "")[:4000]).casefold()
            rows.append((chat, first_id, text))
        rows_by_user[user] = rows

    recalls20 = ndcgs = 0.0
    answerable = 0
    for query in queries:
        expected = set(query.get("expected_message_ids") or [])
        if not expected:
            continue
        answerable += 1
        tokens = tokenize(query["query"])
        hits = []
        for _chat, first_id, text in rows_by_user.get(str(query.get("user") or ""), []):
            if any(token in text for token in tokens):
                hits.append(first_id)
        recalls20 += len([mid for mid in hits[:20] if mid in expected]) / len(expected)
        dcg = sum(1.0 / math.log2(rank + 2) for rank, mid in enumerate(hits[:10]) if mid in expected)
        ideal = sum(1.0 / math.log2(rank + 2) for rank in range(min(len(expected), 10)))
        ndcgs += dcg / ideal if ideal else 0.0
    return {
        "recall_at_20": recalls20 / answerable if answerable else 0.0,
        "ndcg_at_10": ndcgs / answerable if answerable else 0.0,
    }


def check_thresholds(metrics: Dict[str, Any], limits: Dict[str, Any]) -> List[str]:
    """Вернуть список нарушенных порогов (пусто — всё в норме)."""
    failures: List[str] = []
    if metrics.get("recall_at_20", 0.0) < float(limits.get("recall_at_20", 0.0)):
        failures.append(f"recall_at_20={metrics['recall_at_20']:.3f}")
    if metrics.get("recall_at_50", 1.0) < float(limits.get("recall_at_50", 0.0)):
        failures.append(f"recall_at_50={metrics['recall_at_50']:.3f}")
    if metrics.get("ndcg_at_10", 0.0) < float(limits.get("ndcg_at_10", 0.0)):
        failures.append(f"ndcg_at_10={metrics['ndcg_at_10']:.3f}")
    if "cross_lingual_recall_at_20" in limits and metrics.get("cross_lingual_recall_at_20", 0.0) < float(limits["cross_lingual_recall_at_20"]):
        failures.append(f"cross_lingual_recall_at_20={metrics['cross_lingual_recall_at_20']:.3f}")
    if "exact_id_mrr_at_10" in limits and metrics.get("exact_id_mrr_at_10", 0.0) < float(limits["exact_id_mrr_at_10"]):
        failures.append(f"exact_id_mrr_at_10={metrics['exact_id_mrr_at_10']:.3f}")
    if metrics.get("zero_rate_ok", 0.0) > float(limits.get("zero_rate_ok", 1.0)):
        failures.append(f"zero_rate_ok={metrics['zero_rate_ok']:.3f}")
    if metrics.get("negative_false_hit", 0.0) > float(limits.get("negative_false_hit_max", 1.0)):
        failures.append(f"negative_false_hit={metrics['negative_false_hit']:.3f}")
    return failures


# ---------------------------------------------------------------------------
# Валидация схемы/покрытия корпуса, запросов и порогов
# ---------------------------------------------------------------------------
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2})?$")


def _is_date(value: Any) -> bool:
    return isinstance(value, str) and bool(_DATE_RE.match(value))


def validate_thresholds(thresholds: Any) -> List[str]:
    """Проверить структуру порогов и что они не ослаблены относительно плана."""
    errors: List[str] = []
    if not isinstance(thresholds, dict):
        return ["thresholds.json: ожидается объект"]
    for mode, floors in THRESHOLD_FLOORS.items():
        section = thresholds.get(mode)
        if not isinstance(section, dict):
            errors.append(f"thresholds.json: нет секции {mode}")
            continue
        for key, (op, floor) in floors.items():
            if key not in section:
                errors.append(f"thresholds.json[{mode}]: нет ключа {key}")
                continue
            value = section[key]
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                errors.append(f"thresholds.json[{mode}].{key}: не число")
                continue
            if op == ">=" and float(value) < floor:
                errors.append(
                    f"thresholds.json[{mode}].{key}={value} ослаблен (< {floor})"
                )
            if op == "<=" and float(value) > floor:
                errors.append(
                    f"thresholds.json[{mode}].{key}={value} ослаблен (> {floor})"
                )
    leaks = thresholds.get("isolation_deleted_leaks")
    if not isinstance(leaks, int) or isinstance(leaks, bool) or leaks > 0:
        errors.append("thresholds.json: isolation_deleted_leaks должен быть 0")
    return errors


def validate_corpus(chats: Sequence[Dict[str, Any]]) -> List[str]:
    """Проверить схему, размер и обязательные элементы корпуса."""
    errors: List[str] = []
    if not isinstance(chats, list) or not chats:
        return ["corpus.jsonl: пустой или не список"]
    total = len(chats)
    active = [c for c in chats if not c.get("deleted")]
    if not (30 <= len(active) <= 50):
        errors.append(f"corpus: активных чатов {len(active)}, нужно 30..50")
    if total > 50:
        errors.append(f"corpus: всего записей {total}, нужно <=50")

    seen_ids: set = set()
    users: Counter = Counter()
    message_occurrences: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    branch_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    deleted_users: set = set()
    long_messages = 0
    has_tool_result = False
    has_compacted = False

    for chat in chats:
        cid = chat.get("id")
        if not isinstance(cid, str) or not cid:
            errors.append("chat: отсутствует непустой id")
            continue
        if cid in seen_ids:
            errors.append(f"chat {cid}: дублирующийся id")
        seen_ids.add(cid)
        for field in ("user", "title", "project_id", "agent_key", "updated_at"):
            if not isinstance(chat.get(field), str) or not chat.get(field):
                errors.append(f"chat {cid}: нет строкового поля {field}")
        if not _is_date(chat.get("updated_at")):
            errors.append(f"chat {cid}: updated_at не ISO-дата")
        user = str(chat.get("user") or "")
        deleted = bool(chat.get("deleted"))
        if deleted:
            deleted_users.add(user)
        else:
            users[user] += 1
        messages = chat.get("messages")
        if not isinstance(messages, list) or not messages:
            errors.append(f"chat {cid}: нет сообщений")
            continue
        local_ids = set()
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                errors.append(f"chat {cid}: сообщение {index} не объект")
                continue
            mid = message.get("message_id")
            role = message.get("role")
            content = message.get("content")
            if not isinstance(mid, str) or not mid:
                errors.append(f"chat {cid}: сообщение {index} без message_id")
                continue
            if mid in local_ids:
                errors.append(f"chat {cid}: дублирующийся message_id {mid}")
            local_ids.add(mid)
            if role not in ("user", "assistant"):
                errors.append(f"chat {cid}/{mid}: недопустимая роль {role!r}")
            if not isinstance(content, str) or not content.strip():
                errors.append(f"chat {cid}/{mid}: пустой content")
            else:
                if len(content) > 2000:
                    long_messages += 1
            metadata = message.get("metadata") or {}
            if not isinstance(metadata, dict):
                errors.append(f"chat {cid}/{mid}: metadata не объект")
                metadata = {}
            if metadata.get("kind") == "tool_result":
                has_tool_result = True
            if metadata.get("type") == "context_compacted":
                has_compacted = True
            message_occurrences[mid].append({
                "chat_id": cid,
                "user": user,
                "role": role,
                "content": content,
                "root": str(chat.get("branch_root") or cid),
            })
        if chat.get("branch_root"):
            root = chat.get("branch_root")
            if not isinstance(root, str) or root not in {c.get("id") for c in chats}:
                errors.append(f"chat {cid}: branch_root {root!r} не существует")
            if root == cid:
                errors.append(f"chat {cid}: branch_root не может совпадать с id")
            branch_groups[str(root)].append(chat)
            if chat.get("is_active") is not None and not isinstance(chat.get("is_active"), bool):
                errors.append(f"chat {cid}: is_active должен быть bool")
        else:
            branch_groups[cid].append(chat)

    if len([u for u, n in users.items() if n > 0]) < 2:
        errors.append("corpus: нужно минимум два пользователя с активными чатами")
    for user, count in users.items():
        if count < MIN_ACTIVE_CHATS_PER_USER:
            errors.append(
                f"corpus: у пользователя {user} только {count} активных чатов "
                f"(нужно >= {MIN_ACTIVE_CHATS_PER_USER})"
            )
    nonempty_users = {u for u, n in users.items() if n > 0}
    for user in nonempty_users:
        if user not in deleted_users:
            errors.append(f"corpus: у пользователя {user} нет удалённого чата для проверки утечек")

    # Копии сообщений в ветках допустимы только внутри одного root и с тем же текстом.
    for mid, occ in message_occurrences.items():
        roots = {item["root"] for item in occ}
        if len(occ) > 1:
            if len(roots) > 1:
                errors.append(f"corpus: message_id {mid} повторяется в разных ветках/пользователях")
            if len({item["content"] for item in occ}) > 1 or len({item["role"] for item in occ}) > 1:
                errors.append(f"corpus: скопированный message_id {mid} имеет разный текст/роль")
            if len({item["user"] for item in occ}) > 1:
                errors.append(f"corpus: message_id {mid} общий для разных пользователей")

    branched = 0
    for root, group in branch_groups.items():
        if len(group) < 2:
            continue
        branched += 1
        actives = [c for c in group if c.get("is_active")]
        if len(actives) != 1:
            errors.append(f"corpus: в ветке {root} должен быть ровно один is_active (сейчас {len(actives)})")
        ids = [set(m["message_id"] for m in c.get("messages") or []) for c in group]
        if not set.intersection(*ids):
            errors.append(f"corpus: ветки {root} не содержат скопированного общего message_id")
    if branched < 2:
        errors.append("corpus: нужно минимум две группы веток (по одной на пользователя)")

    if not has_tool_result:
        errors.append("corpus: нет tool-result сообщения (metadata.kind=tool_result)")
    if not has_compacted:
        errors.append("corpus: нет compaction-маркера (metadata.type=context_compacted)")
    if long_messages < 2:
        errors.append("corpus: нужно минимум два длинных сообщения (>2000 символов) для чанкинга")
    return errors


def validate_queries(queries: Sequence[Dict[str, Any]], chats: Sequence[Dict[str, Any]]) -> List[str]:
    """Проверить схему запросов, ссылки на сообщения, фильтры и покрытие категорий."""
    errors: List[str] = []
    if not isinstance(queries, list) or not queries:
        return ["queries.jsonl: пустой или не список"]
    if len(queries) < 80:
        errors.append(f"queries: всего {len(queries)}, нужно >= 80")

    chat_by_id = {c["id"]: c for c in chats if isinstance(c, dict) and c.get("id")}
    msg_chat: Dict[str, Dict[str, Any]] = {}
    user_projects: Dict[str, set] = defaultdict(set)
    user_agents: Dict[str, set] = defaultdict(set)
    for chat in chats:
        user = str(chat.get("user") or "")
        if chat.get("deleted"):
            continue
        user_projects[user].add(chat.get("project_id"))
        user_agents[user].add(chat.get("agent_key"))
        for message in chat.get("messages") or []:
            msg_chat[message["message_id"]] = chat

    seen_ids: set = set()
    by_user: Counter = Counter()
    by_type: Counter = Counter()
    by_lang: Counter = Counter()
    user_types: Dict[str, Counter] = defaultdict(Counter)
    user_langs: Dict[str, Counter] = defaultdict(Counter)

    for query in queries:
        qid = query.get("id")
        if not isinstance(qid, str) or not qid:
            errors.append("query: отсутствует непустой id")
            continue
        if qid in seen_ids:
            errors.append(f"query {qid}: дублирующийся id")
        seen_ids.add(qid)
        user = query.get("user")
        if not isinstance(user, str) or not user:
            errors.append(f"query {qid}: нет user")
            continue
        if user not in user_projects:
            errors.append(f"query {qid}: неизвестный пользователь {user!r}")
        text = query.get("query")
        if not isinstance(text, str) or not text.strip():
            errors.append(f"query {qid}: пустой запрос")
        elif len(text) > 512:
            errors.append(f"query {qid}: запрос длиннее 512 символов")
        lang = query.get("lang")
        if lang not in ("ru", "en"):
            errors.append(f"query {qid}: lang должен быть ru/en")
        qtype = query.get("type")
        if qtype not in ALLOWED_QUERY_TYPES:
            errors.append(f"query {qid}: неизвестный type {qtype!r}")
            qtype = str(qtype)
        expected = query.get("expected_message_ids")
        if not isinstance(expected, list):
            errors.append(f"query {qid}: expected_message_ids должен быть списком")
            expected = []
        if qtype in NEGATIVE_TYPES:
            if expected:
                errors.append(f"query {qid}: у негативного запроса ({qtype}) expected должен быть пуст")
        elif not expected:
            errors.append(f"query {qid}: у позитивного запроса ({qtype}) пустой expected")

        for mid in expected:
            if not isinstance(mid, str) or mid not in msg_chat:
                errors.append(f"query {qid}: ожидаемое сообщение {mid!r} не найдено среди активных")
                continue
            owner = msg_chat[mid]
            if str(owner.get("user")) != user:
                errors.append(f"query {qid}: ожидаемое {mid} принадлежит другому пользователю")
            filters = query.get("filters") or {}
            if qtype in ("filter_project", "filter_combined"):
                project_id = filters.get("project_id")
                if project_id and owner.get("project_id") != project_id:
                    errors.append(f"query {qid}: ожидаемое {mid} вне проекта {project_id}")
            if qtype in ("filter_agent", "filter_combined"):
                agent_key = filters.get("agent_key")
                if agent_key and owner.get("agent_key") != agent_key:
                    errors.append(f"query {qid}: ожидаемое {mid} вне агента {agent_key}")
            if qtype in ("filter_date", "filter_combined"):
                updated = str(owner.get("updated_at") or "")
                if filters.get("date_from") and updated < str(filters["date_from"]):
                    errors.append(f"query {qid}: ожидаемое {mid} раньше date_from")
                if filters.get("date_to") and updated > str(filters["date_to"]):
                    errors.append(f"query {qid}: ожидаемое {mid} позже date_to")

        filters = query.get("filters")
        if filters is not None:
            if not isinstance(filters, dict):
                errors.append(f"query {qid}: filters должен быть объектом")
            else:
                allowed_filter_keys = {"project_id", "agent_key", "date_from", "date_to"}
                extra = set(filters) - allowed_filter_keys
                if extra:
                    errors.append(f"query {qid}: неизвестные фильтры {sorted(extra)}")
                if filters.get("project_id") and filters["project_id"] not in user_projects.get(user, set()):
                    errors.append(f"query {qid}: неизвестный project_id {filters['project_id']}")
                if filters.get("agent_key") and filters["agent_key"] not in user_agents.get(user, set()):
                    errors.append(f"query {qid}: неизвестный agent_key {filters['agent_key']}")
                for key in ("date_from", "date_to"):
                    if filters.get(key) and not _is_date(filters[key]):
                        errors.append(f"query {qid}: {key} не ISO-дата")

        by_user[user] += 1
        by_type[qtype] += 1
        by_lang[lang] += 1
        user_types[user][qtype] += 1
        user_langs[user][lang] += 1

    for qtype, minimum in QUERY_TYPE_FLOORS.items():
        if by_type[qtype] < minimum:
            errors.append(f"queries: тип {qtype} покрыт {by_type[qtype]} раз, нужно >= {minimum}")
    for user in sorted(user_projects):
        if by_user[user] < MIN_QUERIES_PER_USER:
            errors.append(f"queries: у пользователя {user} только {by_user[user]} запросов (нужно >= {MIN_QUERIES_PER_USER})")
    if by_lang["ru"] < 30:
        errors.append(f"queries: RU-запросов {by_lang['ru']}, нужно >= 30")
    if by_lang["en"] < 20:
        errors.append(f"queries: EN-запросов {by_lang['en']}, нужно >= 20")
    if len([u for u, n in by_user.items() if n > 0]) < 2:
        errors.append("queries: нужно покрытие двумя пользователями")

    # Категории, обязательные для каждого пользователя в отдельности.
    per_user_required = {
        "ru_lexical", "morphology", "en_lexical", "cross_lingual", "semantic",
        "exact_id", "branch", "filter_project", "negative_deleted",
        "negative_tool_noise", "negative_other_user",
    }
    for user in sorted(user_projects):
        for qtype in sorted(per_user_required):
            if user_types[user][qtype] < 1:
                errors.append(f"queries: у пользователя {user} нет типа {qtype}")
        for lang in ("ru", "en"):
            if user_langs[user][lang] < 1:
                errors.append(f"queries: у пользователя {user} нет запросов на языке {lang}")
    return errors


def validate_schema(
    chats: Sequence[Dict[str, Any]],
    queries: Sequence[Dict[str, Any]],
    thresholds: Dict[str, Any],
) -> List[str]:
    """Полная проверка корпуса, запросов и порогов; пусто — всё валидно."""
    errors: List[str] = []
    errors.extend(validate_corpus(chats))
    errors.extend(validate_queries(queries, chats))
    errors.extend(validate_thresholds(thresholds))
    return errors


async def evaluate(
    mode: str = "both",
    *,
    corpus_path: Optional[Path] = None,
    queries_path: Optional[Path] = None,
    embedder: Optional[Any] = None,
    validate: bool = True,
) -> Dict[str, Any]:
    """Прогнать lexical и/или hybrid, вернуть метрики и нарушения порогов."""
    chats = load_jsonl(corpus_path or EVAL_DIR / "corpus.jsonl")
    queries = load_jsonl(queries_path or EVAL_DIR / "queries.jsonl")
    thresholds = json.loads((EVAL_DIR / "thresholds.json").read_text(encoding="utf-8"))
    if validate:
        errors = validate_schema(chats, queries, thresholds)
        if errors:
            raise ValueError("Eval schema validation failed:\n" + "\n".join(errors))
    result: Dict[str, Any] = {
        "baseline": baseline_metrics(chats, queries),
        "thresholds": thresholds,
    }
    modes = ["lexical", "hybrid"] if mode == "both" else [mode]
    for current in modes:
        services, temps = build_user_services(
            current, chats, embedder=embedder or FakeConceptEmbedder()
        )
        try:
            metrics = await run_queries(services, queries, chats)
        finally:
            _close_services(services, temps)
        limits = thresholds.get(current) or {}
        failures = check_thresholds(metrics, limits)
        if metrics.get("leaks", 0) > int(thresholds.get("isolation_deleted_leaks", 0)):
            failures.append(f"deleted_leaks={metrics['leaks']}")
        metrics["failures"] = failures
        metrics["passed"] = not failures
        result[current] = metrics
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate chat search (RU/EN)")
    parser.add_argument("--mode", choices=("lexical", "hybrid", "both"), default="both")
    parser.add_argument("--json", action="store_true", help="print full JSON including per-query")
    parser.add_argument("--validate-only", action="store_true", help="проверить схему и покрытие без прогона")
    args = parser.parse_args(argv)

    chats = load_jsonl(EVAL_DIR / "corpus.jsonl")
    queries = load_jsonl(EVAL_DIR / "queries.jsonl")
    thresholds = json.loads((EVAL_DIR / "thresholds.json").read_text(encoding="utf-8"))
    errors = validate_schema(chats, queries, thresholds)
    if args.validate_only:
        print(json.dumps({"valid": not errors, "errors": errors}, ensure_ascii=False, indent=2))
        return 0 if not errors else 2
    if errors:
        print("Eval schema validation failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 2

    import asyncio

    result = asyncio.run(evaluate(args.mode, validate=False))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({
            "baseline": result["baseline"],
            "lexical": {k: v for k, v in result.get("lexical", {}).items() if k != "per_query"},
            "hybrid": {k: v for k, v in result.get("hybrid", {}).items() if k != "per_query"},
        }, ensure_ascii=False, indent=2))
    passed = all(
        item.get("passed", True) for name, item in result.items() if name in ("lexical", "hybrid")
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
