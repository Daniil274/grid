# Tracker reliability: repeats, lost answers and markers

A tool call asks for a write and only afterwards learns what became of it. This
document states what the tracker tools guarantee, what they deliberately do
**not**, and where the honest gaps are.

Code: `core/tracker_operations.py` (the journal), `core/tracker` (the tracker
itself), `tools/beads_tools.py` (the tools), `web_chat/tasks_api.py` and
`web_chat/plan_board.py` (the page and the plan card). The identity a journal is
named by is `core/tracker/store.py`.

## The journal

Every write (`beads_create`, `beads_update`, `beads_close`, `beads_plan`) is an
*operation* in a SQLite journal at `.grid/tracker-operations/journal.sqlite3`:

* **Beside the project, not inside the tracker file** - the journal outlives a
  damaged or restored database, and the two never share a lock;
* **Named by the project root the store identifies**: a subdirectory, a
  symlinked spelling and the project itself name one journal, so a caller that
  renames its working directory does not become a second owner. A refusal
  (relative path, missing directory) is a refusal to write, because a journal
  named from a guess could sit beside a different project.

An operation carries the caller's `request_id`, a fingerprint of the exact
payload, its state, and its answer. States:

| state | meaning |
|---|---|
| `started` | committed **before** the tracker is asked: a crash here leaves evidence |
| `committed` | the tracker answered, and the answer is recorded |
| `failed` | refused before anything could be written |
| `unknown` | the answer never came; the write may or may not have happened |

Repeating a request id:

| state found | the answer |
|---|---|
| `committed` | the first answer, with `duplicate: true`; the tracker is not touched |
| `failed` | the same typed refusal; the tracker is not touched |
| `started` / `unknown` | the tracker is read for the operation's marker; found → `committed` + `reconciled`; absent → `committed: null` |

A different payload under a used request id is `tracker_request_conflict`, never
a second write.

## Markers

A window remains between the tracker's commit and the journal's result record.
The tool does not guess across it: every write carries
`external_ref = "grid-op:<operation id>"` **in the same transaction as the
data**, so a lost answer is proven by reading the tracker, not by trying again.
`external_ref` is unique in the schema; the lookup is by exact value and by
prefix.

Reads are honest too: a read that fails answers `available: false` with a
reason rather than an empty list, because an empty list reads as "there is no
work".

## Claims and leases

Two runs must not work the same task. `beads_update(claim=true)` and the page's
claim route reserve the task in the journal **before** the tracker is written,
then write `in_progress` with `metadata.grid_run`. The reservation has a lease
and a heartbeat; a lease that runs out lets another run take the task over,
and the takeover is recorded as `takeover_from` on both trails. A release (a
page action, an ending run) is a journal fact as well.

## Known gaps

* **No exactly-once.** The tracker's commit and the journal record are not one
  atomic unit: a process killed between them leaves `unknown`, which is why the
  marker exists. What is guaranteed: no *second* write is issued while the
  first outcome is unknown.
* **A journal on a network share is refused** - SQLite's locking is not
  reliable there, and a lock that lies is worse than a refusal.
* **A partial plan is partial.** A plan is one transaction, so the only visible
  outcomes are "all of it" or "none of it"; a database damaged outside the tool
  can still be inconsistent, and the tools will report what they read.
* **The tracker file is the truth.** A person editing it by hand, or a writer
  that bypasses these tools, is outside every guarantee here.

## How this is tested

`tests/test_tracker_operations.py` (the journal: repeats, conflicts,
reconciliation, spelling of one project), `tests/test_tracker_lifecycle.py`
(claims, leases, takeovers over a real tracker), `tests/test_tracker_native.py`
(the command surface and its semantics), `tests/test_beads_operations.py` and
`tests/test_beads_plan.py` (the tools end to end, including a lost answer that
is reconciled by its marker), `tests/test_tasks_api.py` (the page's receipts),
`tests/test_map_api.py` (reads and refusals), and
`tools/portability_check.py` (the same path with nothing installed).
