# The built-in tracker: tasks without bd, Docker or Go

`core/tracker` keeps a project's tasks in one SQLite file and answers the same
command surface the tools already speak. bd is no longer required to create,
list, close or plan work — and a project that already uses bd keeps doing so
until it is migrated on purpose.

## Why it exists

bd runs as a separate process on an embedded, single-process Dolt database.
Every tool call pays for that process, and the whole of `core/tracker_gateway.py`
(serialization gate, backend/version agreement, quarantine, Docker fallback,
addressable termination) exists to make that safe. On a device without bd, or
without Docker, the tools simply were not there.

Measured on this machine through the tools' own seam (`_run_bd_command`),
40 tasks:

| | init + 40 creates | `ready` | `list` | `create` |
|---|---|---|---|---|
| bd 1.3.0 | 32 977 ms | 344 ms | 481 ms | 693 ms |
| native SQLite | 327 ms | 6.0 ms | 6.9 ms | 6.3 ms |

SQLite in WAL mode also removes the reason for the gate: many readers and one
writer from several processes work on Linux, macOS, Windows and Android alike.
Two processes creating 25 tasks each on one file finish in 150 ms with no loss.

## What is where

```
core/tracker/store.py      schema, paths, WAL, busy timeout
core/tracker/issues.py     tasks, edges, ready, plan, search, history
core/tracker/commands.py   the bd command surface, answered in-process
core/tracker/export.py     JSONL mirror, bd import, verification
core/tracker/selection.py  which executor a project uses
core/tracker/__main__.py   migration and inspection from the shell
```

The file is `.grid/tracker/tracker.sqlite3`; the JSONL mirror is
`.grid/tracker/issues.jsonl`. `.beads` is not touched: it belongs to bd.

## Which executor a project uses

`GRID_TRACKER_BACKEND`:

* `bd` (default) — unchanged: every command goes to bd;
* `native` — every command goes to the built-in tracker;
* `auto` — native where the native tracker already is (or where no tracker
  exists yet), bd where `.beads` is.

The default is `bd` on purpose: turning the new backend on must not change what
an existing project means. A project moves by migrating it, not by upgrading.

## Meaning kept, not approximated

The native backend reproduces bd's semantics where the tools and the UI depend
on them:

* an edge never changes a status: a task with an open blocker stays `open` and
  is merely absent from `ready`; `ready` is `open` and no open blocker
  (`blocks`, `depends_on`, `depends-on`; `relates_to` blocks nothing);
* closing a blocker makes the child ready again, with its status untouched;
* a claim is `in_progress` + assignee + `metadata.grid_run`, exactly what
  `beads_update(claim=True)` records;
* a plan is one transaction: an unknown endpoint means nothing was created;
* `--external-ref` is unique, so the journal's marker (`grid-op:<op>`) still
  proves a write whose answer was lost.

## Migrating a project

```bash
bd export --json > /tmp/beads-export.json
python -m core.tracker import-bd /tmp/beads-export.json --into /path/to/project
python -m core.tracker verify /tmp/beads-export.json --into /path/to/project
GRID_TRACKER_BACKEND=native   # then, in the server's environment
```

Identifiers, timestamps, statuses and edges are kept, so old references in
texts, journals and plans still point at the same task. `verify` compares
counts, ids, statuses and edges and fails loudly on any difference.

## What is not implemented, and is not guessed

`mol`, `wisp`, `pour`, `agent`, `export`, `search` are declared in the tools'
JSON command list but issued nowhere in GRID; asking the native tracker for
them is a refusal, not an invented behaviour. `sync` writes the JSONL mirror and
commits it in a git repository; it does not pull or push a remote.
