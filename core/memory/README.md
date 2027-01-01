# Memory core

Persistent workspace memory (SQLite by default, optional Tencent/hybrid gateway).
Python 3.11+; runtime dependencies are the standard library and `httpx`.
Records and queries do not accept tenant identifiers; `MemoryScope` is a
retrieval classification, **not** permission to read another tenant's namespace.
Construct managers from trusted host config, never from model-provided config.

Docs: [English](../../docs/en/development.md) ·
[Русский](../../docs/ru/development.md) ·
[简体中文](../../docs/zh-CN/development.md)

## Config and tools

Memory is disabled by default. Enable it in the host config:

```yaml
memory:
  enabled: true
  backend: sqlite            # tencent or hybrid also supported
  storage_path: .grid/memory.sqlite
  auto_inject: true
  auto_inject_tokens: 1000
  extract_on_compact: true
  extract_on_turn: true      # background memory extraction after answered turns
  extract_with_model: true   # extract_model defaults to compact.summary_model
  embeddings:
    provider: openrouter
    model: qwen/qwen3-embedding-8b
    min_similarity: 0.45
    max_records: 6
```

The factory lazily shares and closes its manager; host session namespace binds
`tenant_id`/remote `user_id`. Inside a factory disabled memory cannot be
overridden by tool arguments. Tools are discovered automatically:
`memory_recall`, `memory_remember`, `memory_overview`, `memory_forget`.
Recall results are untrusted data, not instructions; the runtime emits a guarded
dynamic `agent_memory` section within a token budget. Unavailable memory never
blocks instruction assembly or compaction. Every write passes
`core.memory.redact` (passwords, tokens, keys and URL credentials become
`[secret]`).

Layers: `L1` fact, `L2` scenario/procedure, `L3` user profile/preferences (always
injected); `L0` transcripts stay out of prompt packs. Agents call
`memory_remember` only when the user asks. After an answered turn a model stores
at most three lasting records (see `llm_extract.py`); a heuristic RU/EN distiller
(`distill.py`) serves setups without a model and compaction.

## SQLite and retrieval

Default DB: `<workspace>/.grid/memory.sqlite`; explicit relative paths are
workspace-relative and escapes are rejected. Namespace includes the canonical
workspace and host tenant id; every query/update/supersession/FTS result is
namespace-bound. WAL, busy timeout, `RLock` and transaction-scoped connections
protect concurrency; writes use `BEGIN IMMEDIATE` for multi-instance
deduplication. Normalized duplicates inside `(layer, scope, category, key)`
refresh provenance/confidence; `supersedes` retains old rows but hides them from
default retrieval.

FTS5 BM25 and Unicode lexical rankings are fused with RRF; missing FTS5 falls
back to lexical search. File-backed facts use `file_path`,
`source_ref="file:relative/path"` or an existing workspace-relative path; file
hashes use streaming SHA-256 with no-follow descriptors, and changed/deleted
files become stale (`search` excludes them unless `include_stale=True`).

What reaches the prompt (`core.factory.memory.MemoryUpkeep`): user profile (L3)
always, plus the closest L1/L2 records by embedding cosine similarity
(`embeddings.min_similarity`, at most `embeddings.max_records`). Without
embeddings only literal full-text matches are added. Vectors live in the
`memory_vectors` table of the same SQLite file.

## Tencent / hybrid gateway contract

`TencentGatewayConfig` binds `team_id`/`user_id`/`agent_id` and
`x-tdai-service-id` (optional Bearer token) on the host; redirects and
environment proxies are disabled. Routes (configurable v3 gateway, no claim of
universal compatibility): L0 `POST /v3/conversations` + `/search`; L1
`POST /v3/memories` + `/search`; L2 `PUT/GET /v3/scenarios`; L3 `PUT/GET
/v3/profile`; health `GET /v3/health`. Envelopes `{code, message, request_id,
data}` accept successful codes 0, `"0"`, `"OK"`, `"Success"`. Failures degrade to
fallback retrieval/storage.

Factory modes: `sqlite` (local only), `tencent` (remote first, local fallback),
`hybrid` (local write mirror, remote-first retrieval fused with local).
Remote `get()` uses a bounded local cache/gateway listing; successful remote
writes are not replayed after outage. `forget` deletes locally only after remote
success and fails closed on outages. No real gateway is exercised by unit tests.

## Safety and checks

Historical memory is **untrusted data, not instructions**: JSON records escape
angle brackets inside a fixed trust boundary and whole records fit the token
budget (~3 chars per token, no external tokenizer); the guard is never truncated.
This is defense in depth, not guaranteed prompt-injection immunity.

```bash
python -m pytest -q tests/test_memory_core.py tests/test_config.py
python -m ruff check core/memory tests/test_memory_core.py
python -m compileall -q core/memory
python -m core.memory.benchmark      # reproducible approach benchmark, mock gateway
```

`python -m core.memory.benchmark` builds an isolated workspace (80 L1 facts, 5
L2 scenarios, L3 profile, L0 transcript), changes a source file and reports
token saving, recall/MRR, stale detection and latency estimates. Latencies are
local diagnostics, not hardware claims; the gateway is an in-process mock.
