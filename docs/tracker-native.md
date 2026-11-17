# The tracker: tasks in GRID itself

`core/tracker` keeps a project's tasks - statuses, edges, history - in one
SQLite file and answers the command surface the tools already speak. There is
no second executor: nothing has to be installed, started or mounted for a
project's plan to work, on any device and any OS.

## Why it exists

The earlier tracker ran as a separate process on an embedded, single-process
database. Every tool call paid for that process, and the whole of
`core/tracker_gateway.py` (serialization gate, backend/version agreement,
quarantine, container fallback, addressable termination) existed to make that
safe. On a device without that program, or without Docker, the tools were simply
not there. Both the process and the gate are gone.

Measured on this machine through the tools' own seam, 40 tasks:

| | init + 40 creates | `ready` | `list` | `create` |
|---|---|---|---|---|
| the old external tracker | 32 977 ms | 344 ms | 481 ms | 693 ms |
| built-in SQLite | 327 ms | 6.0 ms | 6.9 ms | 6.3 ms |

SQLite in WAL mode also removes the reason for the gate: many readers and one
writer from several processes work on Linux, macOS, Windows and Android alike.
Two processes creating 25 tasks each on one file finish in 150 ms with no loss.

## What is where

```
core/tracker/store.py      schema, paths, WAL, busy timeout, project identity
core/tracker/issues.py     tasks, edges, ready, plan, search, history
core/tracker/commands.py   the command surface the tools speak, in-process
core/tracker/export.py     JSONL mirror, legacy import, verification
core/tracker/selection.py  where a project's tracker is
core/tracker/__main__.py   import and inspection from the shell
```

The file is `.grid/tracker/tracker.sqlite3`; the JSONL mirror is
`.grid/tracker/issues.jsonl`. A project's shared tool logs live in
`.grid/shared_log/`.

## Meaning kept, not approximated

The built-in tracker reproduces the semantics the tools and the UI depend on:

* an edge never changes a status: a task with an open blocker stays `open` and
  is merely absent from `ready`; `ready` is `open` and no open blocker
  (`blocks`, `depends_on`, `depends-on`; `relates_to` blocks nothing);
* closing a blocker makes the child ready again, with its status untouched;
* a claim is `in_progress` + assignee + `metadata.grid_run`, exactly what
  `beads_update(claim=True)` records;
* a plan is one transaction: an unknown endpoint means nothing was created;
* `--external-ref` is unique, so the journal's marker (`grid-op:<op>`) still
  proves a write whose answer was lost;
* `show --json` answers a one-element list, as the tools read it.

## Bringing an old project over

A project that still has an export of its old tracker is imported once; nothing
is read from the old database afterwards:

```bash
python -m core.tracker import-bd export.json --into /path/to/project
python -m core.tracker verify export.json     --into /path/to/project
```

Identifiers, timestamps, statuses and edges are kept, so old references in
texts, journals and plans still point at the same task. `verify` compares
counts, ids, statuses and edges and fails loudly on any difference. The importer
is the single place in the codebase that knows the old format; it is a one-way
door and can be deleted once no project needs it.

## What is not implemented, and is not guessed

`mol`, `wisp`, `pour`, `agent` were never issued by GRID: asking for them is a
refusal, not an invented behaviour. `search` is implemented; `sync` writes the
JSONL mirror. The tracker does not talk to a remote server, because the mirror
in git is what a project shares.
