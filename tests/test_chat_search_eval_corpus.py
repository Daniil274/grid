"""Проверки приёмочного набора evals/search для поиска по чатам.

Тест не меняет исходники поиска и не ослабляет пороги: он проверяет схему
корпуса/запросов, покрытие категорий, неизменность минимальных thresholds и
воспроизводимость прогонов lexical/hybrid с нулевыми утечками.
"""
from __future__ import annotations

import asyncio
import copy
import json
from collections import Counter

from evals.search import run_eval


def _load():
    chats = run_eval.load_jsonl(run_eval.EVAL_DIR / "corpus.jsonl")
    queries = run_eval.load_jsonl(run_eval.EVAL_DIR / "queries.jsonl")
    thresholds = json.loads((run_eval.EVAL_DIR / "thresholds.json").read_text(encoding="utf-8"))
    return chats, queries, thresholds


def test_corpus_queries_and_thresholds_schema_is_valid():
    chats, queries, thresholds = _load()

    # Полная валидация схемы/покрытия/порогов, которую использует раннер.
    assert run_eval.validate_schema(chats, queries, thresholds) == []

    active = [chat for chat in chats if not chat.get("deleted")]
    assert 30 <= len(active) <= 50
    assert len(chats) <= 50
    assert len(queries) >= 80

    # Два пользователя, у каждого — активные и удалённые чаты.
    users = {chat["user"] for chat in active}
    assert len(users) >= 2
    for user in users:
        assert sum(1 for chat in active if chat["user"] == user) >= 10
        assert any(chat.get("deleted") for chat in chats if chat["user"] == user)
        assert sum(1 for query in queries if query["user"] == user) >= 20

    # Ветки содержат копии message_id и ровно одну активную ветку на root.
    branch_roots = Counter(chat.get("branch_root") for chat in chats if chat.get("branch_root"))
    assert len(branch_roots) >= 2
    for root_id in branch_roots:
        group = [chat for chat in chats if chat.get("branch_root") == root_id]
        assert any(chat.get("is_active") for chat in group)
        shared = set.intersection(*(
            {message["message_id"] for message in chat["messages"]} for chat in group
        ))
        root_messages = {message["message_id"] for message in next(
            chat for chat in chats if chat["id"] == root_id
        )["messages"]}
        assert shared & root_messages

    # Tool-шум, compaction-маркер и длинные сообщения присутствуют.
    messages = [message for chat in chats for message in chat["messages"]]
    assert any((message.get("metadata") or {}).get("kind") == "tool_result" for message in messages)
    assert any((message.get("metadata") or {}).get("type") == "context_compacted" for message in messages)
    assert sum(1 for message in messages if len(message["content"]) > 2000) >= 2

    # Обязательные категории запросов покрыты (не только общим количеством).
    by_type = Counter(query["type"] for query in queries)
    for qtype, minimum in run_eval.QUERY_TYPE_FLOORS.items():
        assert by_type[qtype] >= minimum, qtype
    assert Counter(query["lang"] for query in queries)["en"] >= 20
    assert Counter(query["lang"] for query in queries)["ru"] >= 30


def test_validator_rejects_weakened_thresholds_and_thin_corpus():
    chats, queries, thresholds = _load()

    weaker = copy.deepcopy(thresholds)
    weaker["hybrid"]["recall_at_50"] = 0.5
    weaker["lexical"]["recall_at_20"] = 0.5
    weaker["isolation_deleted_leaks"] = 1
    errors = run_eval.validate_thresholds(weaker)
    assert any("recall_at_50" in error for error in errors)
    assert any("recall_at_20" in error for error in errors)
    assert any("isolation_deleted_leaks" in error for error in errors)

    # Слишком малое покрытие и запросы с ожиданием удалённого сообщения ловятся.
    thin_queries = copy.deepcopy(queries[:5])
    thin_errors = run_eval.validate_queries(thin_queries, chats)
    assert any("нужно >= 80" in error for error in thin_errors)

    bad_queries = copy.deepcopy(queries[:80])
    bad_queries[0]["expected_message_ids"] = ["u1-del-a1"]
    bad_errors = run_eval.validate_queries(bad_queries, chats)
    assert any("u1-del-a1" in error for error in bad_errors)


def test_eval_runs_both_modes_without_leaks_and_reports_thresholds():
    chats, queries, thresholds = _load()
    result = asyncio.run(run_eval.evaluate("both", validate=True))

    answerable = sum(1 for query in queries if query.get("expected_message_ids"))
    negatives = len(queries) - answerable
    for mode in ("lexical", "hybrid"):
        metrics = result[mode]
        assert metrics["answerable"] == answerable
        assert metrics["negatives"] == negatives
        assert len(metrics["per_query"]) == len(queries)
        assert metrics["leaks"] == 0
        assert metrics["recall_at_20"] >= thresholds[mode]["recall_at_20"]
        assert metrics["ndcg_at_10"] >= thresholds[mode]["ndcg_at_10"]
        assert metrics["negative_false_hit"] <= thresholds[mode]["negative_false_hit_max"]
        assert metrics["exact_id_mrr_at_10"] >= thresholds[mode].get("exact_id_mrr_at_10", 0.0)

        # Раннер обязан честно показать любое нарушение порога (не скрывая его),
        # а пороги при этом остаются исходными из thresholds.json.
        expected_failures = run_eval.check_thresholds(metrics, thresholds[mode])
        if metrics["leaks"] > thresholds["isolation_deleted_leaks"]:
            expected_failures.append(f"deleted_leaks={metrics['leaks']}")
        assert metrics["failures"] == expected_failures
        assert metrics["passed"] == (not expected_failures)

    # Hybrid проходит все пороги плана (lexical-провал zero_rate из-за
    # намеренно чисто кросс-языковых запросов фиксируется раннером отдельно).
    assert result["hybrid"]["passed"] is True
    assert result["hybrid"]["failures"] == []
    assert result["hybrid"]["zero_rate_ok"] <= thresholds["hybrid"]["zero_rate_ok"]
    assert result["hybrid"]["negative_false_hit"] == 0.0
    assert result["hybrid"]["recall_at_50"] >= thresholds["hybrid"]["recall_at_50"]
    assert result["hybrid"]["cross_lingual_recall_at_20"] >= thresholds["hybrid"]["cross_lingual_recall_at_20"]

    # Ветки/удалённые/шум/фильтры есть в by_type и не дают утечек.
    by_type = result["hybrid"]["by_type"]
    for qtype in ("branch", "negative_deleted", "negative_tool_noise", "negative_other_user",
                  "filter_project", "filter_agent", "filter_date", "cross_lingual"):
        assert by_type[qtype]["queries"] >= 1
