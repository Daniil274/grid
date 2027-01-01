"""Эквивалентность поиска памяти: новая реализация против эталона из eddd1f7.

Эталон ниже — дословная копия старого SQLite-поиска (полный проход по слоям,
NFKC/casefold, RRF), независимая от оптимизированных хелперов. Тесты требуют
совпадения выдачи (id, порядок, score, bm25/lexical ранги, rrf, записи) на
случайных данных, граничных запросах, скоупах, слоях, staleness и изоляции.
"""
from __future__ import annotations

import random
import re
import unicodedata

import pytest

from core.crypto import EnvelopeCodec, Keyring, StaticKeyProvider
from core.memory import (
    MemoryCategory,
    MemoryLayer,
    MemoryQuery,
    MemoryRecord,
    MemoryScope,
    SQLiteMemoryBackend,
    StaleStatus,
)


# --- эталонная (до оптимизации) реализация из eddd1f7 -------------------------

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


def legacy_search(backend: SQLiteMemoryBackend, query: MemoryQuery):
    from core.memory.models import MemorySearchHit, reciprocal_rank_fusion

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
            from core.memory.sqlite_backend import _blind_token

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


def _assert_same(backend: SQLiteMemoryBackend, query: MemoryQuery) -> None:
    got = backend.search(query)
    expected = legacy_search(backend, query)
    assert [(h.record.id, h.score, h.bm25_rank, h.lexical_rank, h.rrf_score) for h in got] == \
           [(h.record.id, h.score, h.bm25_rank, h.lexical_rank, h.rrf_score) for h in expected], query
    assert [h.record for h in got] == [h.record for h in expected], query


WORDS = [
    "alpha", "beta", "gamma", "database", "caching", "strategy", "quasar",
    "модульная", "память", "данные", "SQLite", "postgres", "FTS", "Index",
    "search", "проверка", "Café", "naïve", "Straße", "x_y",
]


def _records(seed: int, count: int) -> list[MemoryRecord]:
    rng = random.Random(seed)
    result = []
    layers = [MemoryLayer.L1, MemoryLayer.L1, MemoryLayer.L2, MemoryLayer.L3]
    scopes = [MemoryScope.PROJECT, MemoryScope.PROJECT, MemoryScope.USER, MemoryScope.SYSTEM]
    categories = list(MemoryCategory)
    for i in range(count):
        words = rng.choices(WORDS, k=rng.randint(2, 10))
        content = f"record-{i}: " + " ".join(words)
        if i % 11 == 0:
            # NFKC-совместимые полноширинные символы и лишние пробелы.
            content += "  ＤＡＴＡＢＡＳＥ\tданные\n " + chr(0x2126)
        if i % 17 == 0:
            content += " sub-system_" + str(i % 5)
        title = rng.choice(["", "title " + rng.choice(WORDS), " " + " ".join(rng.choices(WORDS, k=2))])
        key = rng.choice(["", f"key-{i % 7}", " ".join(rng.choices(WORDS, k=1))])
        tags = tuple(rng.sample(WORDS, k=rng.randint(0, 3)))
        result.append(MemoryRecord(
            content=content, title=title, key=key, tags=tags,
            layer=layers[i % len(layers)], scope=scopes[i % len(scopes)],
            category=categories[i % len(categories)],
            confidence=round(0.5 + (i % 5) * 0.1, 2),
        ))
    return result


def _queries() -> list[MemoryQuery]:
    texts = [
        "", "   ", "\n\t", "alpha", "ALPHA beta", "database caching strategy",
        "quasar", "модульная память", "КЭШИРОВАНИЕ", "cafe", "CAFÉ", "strasse",
        "ＤＡＴＡＢＡＳＥ", "database", "subsys", "sub-system_", "search index fts",
        "!!!", "a", "ab", "x_y", "record-7", "нет-такого-слова-zzz",
        "strategy strategy strategy", "title alpha", "key-3", "проверка данные",
    ]
    base = [MemoryQuery(text=t, limit=10) for t in texts]
    base += [
        MemoryQuery(text="alpha beta", limit=1),
        MemoryQuery(text="alpha beta", limit=1000),
        MemoryQuery(text="database", scopes=(MemoryScope.PROJECT,)),
        MemoryQuery(text="database", scopes=(MemoryScope.USER, MemoryScope.SYSTEM)),
        MemoryQuery(text="database", layers=(MemoryLayer.L1,)),
        MemoryQuery(text="database", layers=(MemoryLayer.L2, MemoryLayer.L3)),
        MemoryQuery(text="", scopes=(MemoryScope.USER,)),
        MemoryQuery(text="database", include_stale=True),
        MemoryQuery(text="database", include_superseded=True),
        MemoryQuery(text="database", layers=()),
        MemoryQuery(text="database", scopes=()),
    ]
    return base


@pytest.mark.parametrize("enable_fts", [True, False])
def test_search_equivalence_random_data(tmp_path, enable_fts):
    backend = SQLiteMemoryBackend(tmp_path, enable_fts=enable_fts)
    for record in _records(seed=7, count=90):
        backend.remember(record)
    for query in _queries():
        _assert_same(backend, query)
    backend.close()


def test_search_equivalence_protected_blind_index(tmp_path):
    keyring = Keyring(tmp_path / "keys.sqlite", StaticKeyProvider.generate())
    codec = EnvelopeCodec(keyring, user_id="user-a", scope="store")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    backend = SQLiteMemoryBackend(workspace, tmp_path / "mem.sqlite", codec=codec)
    for record in _records(seed=11, count=45):
        backend.remember(record)
    for query in _queries():
        _assert_same(backend, query)
    backend.close()


def test_search_equivalence_with_staleness_and_superseded(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("ENGINE = 'sqlite'\n", encoding="utf8")
    backend = SQLiteMemoryBackend(tmp_path)
    fresh = backend.remember(MemoryRecord(
        "fresh sqlite engine source", key="file-fact", file_path="source.txt"))
    stale = backend.remember(MemoryRecord(
        "stale sqlite engine source", key="file-fact-2", file_path="source.txt"))
    backend.remember(MemoryRecord("engine replacement strategy", key="file-fact"), supersedes=fresh.id)
    other = backend.remember(MemoryRecord("stable database decision", key="db"))
    source.write_text("ENGINE = 'postgres'\n", encoding="utf8")

    queries = [
        MemoryQuery(text="sqlite engine source", limit=10),
        MemoryQuery(text="sqlite engine source", include_stale=True),
        MemoryQuery(text="sqlite engine source", include_superseded=True),
        MemoryQuery(text="sqlite engine source", include_stale=True, include_superseded=True),
        MemoryQuery(text="engine replacement", limit=10),
        MemoryQuery(text="", include_stale=True, include_superseded=True),
        MemoryQuery(text="database decision"),
    ]
    for query in queries:
        _assert_same(backend, query)
    assert backend.get(stale.id).stale_status == StaleStatus.STALE
    assert all(h.record.id != stale.id for h in backend.search(MemoryQuery("sqlite engine source")))
    assert any(h.record.id == other.id for h in backend.search(MemoryQuery("database decision")))


def test_search_scope_and_namespace_isolation(tmp_path):
    workspace_a, workspace_b = tmp_path / "a", tmp_path / "b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    db_path = tmp_path / "shared.sqlite"
    a = SQLiteMemoryBackend(workspace_a, db_path, tenant_id="tenant-a")
    b = SQLiteMemoryBackend(workspace_b, db_path, tenant_id="tenant-b")
    a.remember(MemoryRecord("shared needle project fact", scope=MemoryScope.PROJECT))
    a.remember(MemoryRecord("shared needle user fact", scope=MemoryScope.USER, layer=MemoryLayer.L3))
    b.remember(MemoryRecord("shared needle tenant-b fact", scope=MemoryScope.PROJECT))

    hits_a = a.search(MemoryQuery("shared needle"))
    hits_b = b.search(MemoryQuery("shared needle"))
    assert {h.record.content for h in hits_a} == {
        "shared needle project fact", "shared needle user fact"}
    assert {h.record.content for h in hits_b} == {"shared needle tenant-b fact"}
    assert all("tenant-b" not in h.record.content for h in hits_a)
    assert all("user fact" not in h.record.content for h in hits_b)
    for query in (MemoryQuery("shared needle"), MemoryQuery("shared needle", scopes=(MemoryScope.USER,)),
                  MemoryQuery("shared needle", scopes=(MemoryScope.PROJECT,)), MemoryQuery("")):
        _assert_same(a, query)
        _assert_same(b, query)
    a.close()
    b.close()


def test_search_deterministic_and_no_pre_scoring_truncation(tmp_path):
    backend = SQLiteMemoryBackend(tmp_path)
    # Топ по лексике (совпадение подстрокой/триграммами) не обязан быть в FTS-топе:
    # ввод произвольного top-k до скоринга его бы потерял.
    target = backend.remember(MemoryRecord(
        "xxxx quasarspecial strategy strategy strategy alpha beta gamma", key="target"))
    for i in range(80):
        backend.remember(MemoryRecord(
            f"filler {i} alpha beta gamma strategy", key=f"filler-{i}"))
    query = MemoryQuery(text="quasarspecial strategy alpha beta gamma", limit=5)
    first = backend.search(query)
    second = backend.search(query)
    assert [h.record.id for h in first] == [h.record.id for h in second]
    assert first[0].record.id == target.id
    _assert_same(backend, query)
    _assert_same(backend, MemoryQuery(text="strategy", limit=100))
    _assert_same(backend, MemoryQuery(text="quasarspecial", limit=1))
    backend.close()
