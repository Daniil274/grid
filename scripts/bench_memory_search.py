"""Воспроизводимый benchmark поиска памяти SQLite: до (eddd1f7) против после.

Текущая версия для legacy-plaintext использует точный n-граммный индекс
кандидатов (триграммы + короткие токены); seed пишет строки напрямую, поэтому
время открытия включает однократное построение индекса для «старой» БД.

Запуск из корня grid/:
    /user/grid/venv/bin/python -m scripts.bench_memory_search
    /user/grid/venv/bin/python -m scripts.bench_memory_search --sizes 1000,10000
    /user/grid/venv/bin/python -m scripts.bench_memory_search --sizes 1000000 --allow-1m --repeats 1

Для каждого размера строится синтетическая база детерминированным seed,
эталонный поиск (дословная копия алгоритма eddd1f7, лежит в этом файле)
и текущий backend.search прогоняются на одних и тех же данных и одних и тех
же запросах; выдача сверяется на полное совпадение (id/порядок/score/ранги).

Ограничения (честно фиксируются в JSON):
* только legacy-plaintext SQLite-бэкенд (enable_fts=True); защищённый
  blind-index путь (без plaintext-индекса, полный проход) покрыт тестами
  эквивалентности, но здесь не измеряется;
* n-граммный индекс увеличивает размер БД и строится при первом открытии
  старой БД; пустой запрос и неиндексируемые края идут прежним полным путём;
* время — локальная диагностика одной машины, а не межмашинное обещание;
* 1M строк включается только явным --allow-1m: это сотни МБ на диске и
  единицы ГБ RSS, а один поиск занимает десятки секунд;
* эталон и оптимизация работают в одном процессе на одной БД; перед замерами
  выполняется общий прогрев страничного кеша, порядок пар чередуется.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import random
import re
import resource
import sqlite3
import statistics
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any

from core.memory.models import (
    MemoryCategory,
    MemoryLayer,
    MemoryQuery,
    MemoryRecord,
    MemoryScope,
    MemorySearchHit,
    record_to_dict,
    reciprocal_rank_fusion,
)
from core.memory.sqlite_backend import SQLiteMemoryBackend

# --- эталонная реализация поиска из eddd1f7 -----------------------------------

def _legacy_tokens(text: str) -> set[str]:
    return set(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def _legacy_trigrams(text: str) -> set[str]:
    text = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    return {text[i:i + 3] for i in range(max(0, len(text) - 2))}


def _legacy_record_from_dict(data):
    """record_from_dict до оптимизации: fields() на каждый вызов."""
    from dataclasses import fields

    from core.memory.models import MemoryCategory, MemoryLayer, MemoryScope, MemoryRecord, StaleStatus

    values = {f.name: data[f.name] for f in fields(MemoryRecord) if f.name in data}
    for name, enum in (("layer", MemoryLayer), ("scope", MemoryScope),
                       ("category", MemoryCategory), ("stale_status", StaleStatus)):
        if name in values:
            values[name] = enum(values[name])
    if "tags" in values:
        values["tags"] = tuple(values["tags"])
    return MemoryRecord(**values)


def _legacy_check_staleness(backend, record):
    """check_staleness до оптимизации, независимо от backend.check_staleness."""
    from dataclasses import replace

    from core.memory.models import StaleStatus

    if not record.file_path:
        return replace(record, stale_status=StaleStatus.UNVERIFIED)
    try:
        path = backend._safe_path(record.file_path)
        mtime = path.stat().st_mtime_ns
        if record.file_sha256 is None:
            status = StaleStatus.UNVERIFIED
        elif mtime == record.file_mtime_ns:
            status = StaleStatus.FRESH
        else:
            status = (StaleStatus.FRESH if backend._fingerprint(path)[1]
                      == record.file_sha256 else StaleStatus.STALE)
    except (OSError, ValueError):
        status = StaleStatus.STALE
    return replace(record, stale_status=status)


def legacy_search(backend: SQLiteMemoryBackend, query: MemoryQuery) -> list[MemorySearchHit]:
    from core.memory.models import StaleStatus
    from core.memory.sqlite_backend import _blind_token

    if not query.layers or not query.scopes:
        return []
    records: dict[str, MemoryRecord] = {}
    bm25: list[str] = []
    with backend._connection() as conn:
        for layer in query.layers:
            table = backend._tables[layer]
            rows = conn.execute(
                f"SELECT id, payload FROM {table} WHERE namespace=?" +
                ("" if query.include_superseded else " AND superseded_by IS NULL"),
                (backend.namespace,),
            )
            for row in rows:
                record = _legacy_check_staleness(
                    backend,
                    _legacy_record_from_dict(backend._decode_payload(row["payload"], row["id"])),
                )
                if record.scope in query.scopes and (
                        query.include_stale or record.stale_status != StaleStatus.STALE):
                    records[record.id] = record
        tokens = sorted(_legacy_tokens(query.text))
        if tokens and backend._protected and backend._blind:
            key = backend._blind_key()
            blind_tokens = sorted({_blind_token(key, token) for token in tokens})
            marks = ",".join("?" for _ in blind_tokens)
            rows = conn.execute(
                "SELECT id, COUNT(*) AS hits FROM memory_blind"
                " WHERE namespace=? AND token IN (" + marks + ")"
                " GROUP BY id ORDER BY hits DESC, id",
                (backend.namespace, *blind_tokens),
            )
            bm25 = list(dict.fromkeys(row["id"] for row in rows if row["id"] in records))
        elif tokens and backend._fts:
            expression = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
            rows = conn.execute(
                "SELECT id FROM memory_fts WHERE memory_fts MATCH ? AND namespace=?"
                " ORDER BY bm25(memory_fts),id", (expression, backend.namespace))
            bm25 = list(dict.fromkeys(row[0] for row in rows if row[0] in records))
    if not query.text.strip():
        ordered = sorted(records.values(), key=lambda r: (r.updated_at, r.id), reverse=True)
        return [MemorySearchHit(r, r.confidence) for r in ordered[:query.limit]]
    query_tokens, query_tri = _legacy_tokens(query.text), _legacy_trigrams(query.text)
    lexical_scores: dict[str, float] = {}
    for record in records.values():
        text = " ".join((record.content, record.title, record.key, *record.tags))
        tokens, tri = _legacy_tokens(text), _legacy_trigrams(text)
        score = len(tokens & query_tokens) / max(1, len(query_tokens))
        score += len(tri & query_tri) / max(1, len(tri | query_tri))
        if score > 0:
            lexical_scores[record.id] = score
    lexical = sorted(lexical_scores, key=lambda rid: (-lexical_scores[rid], rid))
    fused = reciprocal_rank_fusion([bm25, lexical])
    bm_ranks = {rid: i for i, rid in enumerate(bm25, 1)}
    lex_ranks = {rid: i for i, rid in enumerate(lexical, 1)}
    return [MemorySearchHit(records[rid], score, bm_ranks.get(rid), lex_ranks.get(rid), score)
            for rid, score in list(fused.items())[:query.limit]]


# --- синтетические данные и запросы -------------------------------------------

def _rare_token(i: int) -> str:
    """Детерминированный 16-символьный токен без общего префикса у записей."""
    return hashlib.blake2s(f"rare:{i}".encode(), digest_size=8).hexdigest()


QUERIES: list[tuple[str, MemoryQuery]] = [
    ("rare", MemoryQuery(text=_rare_token(37), limit=10)),
    ("common", MemoryQuery(text="memory project decision", limit=10)),
    ("scoped_common", MemoryQuery(text="memory project decision", limit=10,
                                  scopes=(MemoryScope.PROJECT,))),
    ("cyrillic", MemoryQuery(text="память проекта решение", limit=10)),
    ("empty", MemoryQuery(text="", limit=10)),
]

_PHRASES = [
    "database caching strategy", "deploy service pipeline", "memory project decision",
    "память проекта решение", "sqlite search index", "legacy plaintext snapshot",
    "offline benchmark measurement", "vector embedding fallback",
]


def _synthetic_record(i: int, rng: random.Random) -> MemoryRecord:
    layer = MemoryLayer.L1 if i % 20 < 18 else (MemoryLayer.L2 if i % 20 < 19 else MemoryLayer.L3)
    scope = (MemoryScope.PROJECT if i % 10 < 8 else
             MemoryScope.USER if i % 10 < 9 else MemoryScope.SYSTEM)
    category = list(MemoryCategory)[i % len(MemoryCategory)]
    phrase = _PHRASES[i % len(_PHRASES)]
    filler = " ".join(rng.choices(["alpha", "beta", "gamma", "delta", "caching", "search",
                                   "проверка", "данные", "стратегия"], k=4))
    return MemoryRecord(
        id=f"rec-{i:08d}",
        content=f"memory {i}: {phrase} {_rare_token(i)} subsystem-{i % 500} token-{i} {filler}",
        title="" if i % 5 else f"title {phrase}",
        key=f"key-{i}",
        tags=() if i % 4 else (phrase.split()[0], "tag"),
        layer=layer, scope=scope, category=category,
        confidence=1.0,
    )


def _seed_database(db_path: Path, namespace: str, count: int, seed: int) -> float:
    """Быстрая заливка строк в формате remember (legacy plaintext) одной транзакцией."""
    rng = random.Random(seed)
    tables = {MemoryLayer.L0: "l0_refs", MemoryLayer.L1: "l1_facts",
              MemoryLayer.L2: "l2_scenarios", MemoryLayer.L3: "l3_profile"}
    start = time.perf_counter()
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            for i in range(count):
                record = _synthetic_record(i, rng)
                payload = json.dumps(record_to_dict(record))
                normalized = " ".join(unicodedata.normalize("NFKC", record.content).casefold().split())
                digest = hashlib.sha256(normalized.encode()).hexdigest()
                conn.execute(
                    f"INSERT INTO {tables[record.layer]} (namespace,id,scope,category,"
                    "memory_key,content_hash,content,payload,superseded_by,rev)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (namespace, record.id, record.scope, record.category, record.key,
                     digest, record.content, payload, None, 1),
                )
            # Прямая заливка имитирует старую БД без n-граммного индекса:
            # сбрасываем метку версии, чтобы открытие построило индекс заново.
            conn.execute(
                "DELETE FROM memory_meta WHERE namespace=? AND key='ngram_index_version'",
                (namespace,),
            )
    finally:
        conn.close()
    return (time.perf_counter() - start) * 1000


def _summary(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))], 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
        "runs": [round(value, 3) for value in samples],
    }


def _hits_signature(hits: list[MemorySearchHit]) -> list[tuple]:
    return [(h.record.id, h.score, h.bm25_rank, h.lexical_rank, h.rrf_score) for h in hits]


def bench_size(count: int, *, seed: int, repeats: int, query_names: list[str] | None) -> dict[str, Any]:
    queries = [(name, query) for name, query in QUERIES if not query_names or name in query_names]
    with tempfile.TemporaryDirectory(prefix=f"grid-bench-mem-{count}-") as tmp:
        root = Path(tmp)
        backend = SQLiteMemoryBackend(root)  # схема + namespace
        namespace = backend.namespace
        backend.close()
        seed_ms = _seed_database(root / ".grid/memory.sqlite", namespace, count, seed)
        open_start = time.perf_counter()
        backend = SQLiteMemoryBackend(root)  # здесь он перестраивает FTS и n-граммы по таблицам
        open_ms = (time.perf_counter() - open_start) * 1000
        db_bytes = (root / ".grid/memory.sqlite").stat().st_size
        conn = sqlite3.connect(str(root / ".grid/memory.sqlite"))
        try:
            ngram_terms = int(conn.execute(
                "SELECT COUNT(*) FROM memory_terms n"
                " JOIN memory_ns ns ON ns.ns_id = n.ns_id WHERE ns.namespace=?",
                (namespace,),
            ).fetchone()[0])
        finally:
            conn.close()

        # Счётчики декодирования payload — доказательство отсутствия полного
        # декодирования в применимых случаях (без влияния на алгоритм).
        decode_counts = {"legacy": 0, "optimized": 0, "active": ""}
        original_decode = backend._decode_payload

        def counted_decode(payload: str, record_id: str):
            active = decode_counts["active"]
            if active:
                decode_counts[active] += 1
            return original_decode(payload, record_id)

        backend._decode_payload = counted_decode

        # Общий прогрев страничного кеша для обеих реализаций.
        warmup_query = queries[0][1]
        legacy_search(backend, warmup_query)
        backend.search(warmup_query)

        results = []
        for name, query in queries:
            legacy_times: list[float] = []
            optimized_times: list[float] = []
            legacy_hits: list[MemorySearchHit] = []
            optimized_hits: list[MemorySearchHit] = []
            legacy_decodes = optimized_decodes = 0
            for run in range(repeats):
                # Чередуем порядок, чтобы не отдавать прогретый кеш одной стороне.
                if run % 2 == 0:
                    decode_counts["legacy"] = 0; decode_counts["active"] = "legacy"
                    start = time.perf_counter(); legacy_hits = legacy_search(backend, query)
                    legacy_times.append((time.perf_counter() - start) * 1000)
                    decode_counts["active"] = ""; legacy_decodes = decode_counts["legacy"]
                    decode_counts["optimized"] = 0; decode_counts["active"] = "optimized"
                    start = time.perf_counter(); optimized_hits = backend.search(query)
                    optimized_times.append((time.perf_counter() - start) * 1000)
                    decode_counts["active"] = ""; optimized_decodes = decode_counts["optimized"]
                else:
                    decode_counts["optimized"] = 0; decode_counts["active"] = "optimized"
                    start = time.perf_counter(); optimized_hits = backend.search(query)
                    optimized_times.append((time.perf_counter() - start) * 1000)
                    decode_counts["active"] = ""; optimized_decodes = decode_counts["optimized"]
                    decode_counts["legacy"] = 0; decode_counts["active"] = "legacy"
                    start = time.perf_counter(); legacy_hits = legacy_search(backend, query)
                    legacy_times.append((time.perf_counter() - start) * 1000)
                    decode_counts["active"] = ""; legacy_decodes = decode_counts["legacy"]
            equivalent = _hits_signature(legacy_hits) == _hits_signature(optimized_hits)
            if optimized_decodes > legacy_decodes:
                raise RuntimeError(
                    f"декодировано больше эталона: size={count} query={name} "
                    f"{optimized_decodes}>{legacy_decodes}"
                )
            legacy_p50 = statistics.median(legacy_times)
            optimized_p50 = statistics.median(optimized_times)
            results.append({
                "name": name, "text": query.text,
                "scopes": [str(scope) for scope in query.scopes],
                "limit": query.limit, "repeats": repeats,
                "hits": len(optimized_hits),
                "top_ids": [hit.record.id for hit in optimized_hits[:5]],
                "equivalent": equivalent,
                "legacy_decodes": legacy_decodes,
                "optimized_decodes": optimized_decodes,
                "legacy_ms": _summary(legacy_times),
                "optimized_ms": _summary(optimized_times),
                "speedup": round(legacy_p50 / optimized_p50, 3) if optimized_p50 else None,
            })
            if not equivalent:
                raise RuntimeError(f"выдача разошлась: size={count} query={name}")
        backend.close()
        return {
            "records": count,
            "seed_ms": round(seed_ms, 3),
            "index_open_ms": round(open_ms, 3),
            "ngram_terms": ngram_terms,
            "db_bytes": db_bytes,
            "peak_rss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "all_equivalent": all(item["equivalent"] for item in results),
            "queries": results,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SQLite memory search: legacy vs optimized")
    parser.add_argument("--sizes", default="1000,10000,100000",
                        help="размеры синтетического набора через запятую")
    parser.add_argument("--seed", type=int, default=20270101)
    parser.add_argument("--repeats", type=int, default=None,
                        help="повторов на запрос; по умолчанию 3 для <=10k и 1 для >=100k")
    parser.add_argument("--queries", default=None,
                        help="подмножество имён запросов через запятую: rare,common,scoped_common,cyrillic,empty")
    parser.add_argument("--allow-1m", action="store_true",
                        help="разрешить размер 1000000 (сотни МБ диска, ГБ RAM, десятки секунд на поиск)")
    parser.add_argument("--json-out", default=None, help="куда записать JSON, по умолчанию stdout")
    args = parser.parse_args(argv)

    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    query_names = [item.strip() for item in args.queries.split(",")] if args.queries else None
    if query_names:
        known = {name for name, _ in QUERIES}
        unknown = [name for name in query_names if name not in known]
        if unknown:
            parser.error(f"неизвестные запросы: {unknown}; доступны {sorted(known)}")

    results = []
    for count in sizes:
        if count >= 1_000_000 and not args.allow_1m:
            results.append({"records": count, "skipped": "1M только по явному --allow-1m"})
            continue
        repeats = args.repeats if args.repeats is not None else (3 if count <= 10_000 else 1)
        results.append(bench_size(count, seed=args.seed, repeats=max(1, repeats),
                                  query_names=query_names))

    import sqlite3 as _sqlite3

    payload = {
        "config": {
            "sizes": sizes, "seed": args.seed,
            "repeats_policy": "CLI --repeats или 3 (<=10k) / 1 (>=100k)",
            "queries": [name for name, _ in QUERIES if not query_names or name in query_names],
            "allow_1m": args.allow_1m,
        },
        "environment": {
            "python": sys.version.split()[0],
            "sqlite": _sqlite3.sqlite_version,
            "platform": platform.platform(),
            "cpu_count": __import__("os").cpu_count(),
        },
        "limitations": [
            "Только локальный plaintext SQLite-бэкенд (enable_fts=True, без codec); blind-index путь покрыт тестами.",
            "Время — локальная диагностика; не межмашинное обещание производительности.",
            "1M строк не запускается без --allow-1m: сотни МБ диска и ГБ RSS, десятки секунд на поиск.",
            "Синтетика не содержит file-backed записей (проверка staleness через файл измеряется тестами).",
            "До и после работают в одном процессе на одной БД; общий прогрев кеша, порядок чередуется.",
            "index_open_ms включает однократную перестройку FTS и n-граммного индекса для старой БД.",
            "optimized_decodes — число вызовов декодирования payload; для применимых запросов индекс декодирует только кандидатов.",
            "Широкие запросы (ngram-статистика выше порога) безопасно откатываются на полный проход: optimized_decodes == legacy_decodes, результат эквивалентен.",
        ],
        "results": results,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if args.json_out:
        Path(args.json_out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
