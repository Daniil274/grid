# Development

[English](../en/development.md) · [Русский](../ru/development.md) · [简体中文](../zh-CN/development.md) · [Contents](README.md)

Local setup, source map, tests and checks, CI/CD, release process and evals. Deployment and operations are in [deployment.md](deployment.md) and [maintenance.md](maintenance.md).

## Local setup

```bash
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
cp .env.example .env
```

Requirements: Python 3.11+ (CI tests 3.11 and 3.12), Git, ripgrep for `grep_tool`, Node.js 22 for JS tests. `pytest.ini` stops at the first failures locally (`-x --maxfail=2`); CI overrides it with `-o addopts=""`.

Run from sources:

```bash
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000
agent-chat --config examples/coder/config.yaml
grid --help
grid-timeline --help
python -m context_inspector --help
```

Do not point test or debug runs at live data or the production `.env`; live checks (Docker containers, real nginx, production server) are not part of ordinary changes.

## Source map

| Path | Purpose |
|---|---|
| `agent_chat.py` | conversational CLI (`agent-chat`), one-shot `--message` |
| `grid.py` | `grid` utility commands, including `grid serve-mcp` |
| `grid_mcp.py` | MCP server for launching Grid workers from a compatible client |
| `web_chat/` | web chat: FastAPI/uvicorn server (`server.py`, `__main__.py`), spaces (`space.py`, `spaces.py`), accounts (`accounts/`), chats and store, uploads, export, search (`search/`), review, Telegram (`telegram/`), devices, voice, push, UI JS/CSS/HTML |
| `core/` | agent core: config (`config/`), factories and turns (`factory/`), context/checkpoints (`context.py`, `checkpoints.py`), actions and policy (`action_policy.py`, `factory/policy.py`), models (`model_*`, `fallback_model.py`, `metering.py`, `pricing.py`), memory (`memory/`), tracker (`tracker/`), code index (`codeindex/`), tools (`tool_backends/`, `tool_packages/`), isolation (`managers/container_manager.py`), compaction (`compact/`), lazy mode (`lazy/`), tracing (`tracing/`), devices (`devices/`), crypto (`crypto/`), revisions (`revisions.py`) |
| `core/application/` | application runtime support assembly |
| `utils/` | shared utilities: paths (`grid_paths.py`), confined files (`confined_fs.py`), process limits (`process_limits.py`), tool threads (`tool_threads.py`), tool isolation (`tool_isolation.py`), logger, text patching |
| `tools/` | agent tools (files, git, search, memory, tracker, devices, code map, UI, vision) and checks (`release_check.py`, `portability_check.py`) |
| `schemas/` | Pydantic schemas for configuration and contracts |
| `grid_control/` | self-improvement controller: service, policy, verifier, experiment Docker containers, store |
| `grid_node/`, `grid_node_go/` | device node (Python side with browser driver; Go node) |
| `timeline/`, `context_inspector/` | run timeline viewer and saved-context inspector |
| `examples/`, `systems/` | example agent systems with `config.yaml`, skills and eval; user/published systems |
| `deploy/` | systemd unit and slices, Caddyfile, routing, optional BBR ingress |
| `docker/` | sandbox image (`agent/Dockerfile`) and browser machine image |
| `policies/`, `ACTION_POLICY.md` | action policy (audit/block) |
| `evals/` | chat search evaluation and self-improvement evaluation (`evals/search`, `evals/self_improvement`) |
| `tests/` | pytest tests, JS tests (`.test.mjs`, `.test.cjs`, `tests/js/`) |
| `releases/manifest.json`, `core/__init__.py` | machine release manifest and `__version__` |
| `CHANGELOG.md`, `AGENTS.md`, `CODEX_WORKERS.md`, `CLAUDE.md` | change history and agent instructions (not removed by doc edits) |

Key entry points: `web_chat/__main__.py` (server arguments and modes), `web_chat/accounts/cli.py` (operator commands), `core/factory/turns.py` (revision gate before external operations), `core/revisions.py` (contracts and revision manifest), `core/conversation/conversation_store.py` (chat store), `core/crypto/` (GRC2, transfer, PQ backup), `utils/process_limits.py` (cgroup), `web_chat/files/download_origin.py` and `deploy/bbr-ingress/` (opt-in BBR).

## Tests and checks

Locally:

```bash
pytest -q
node --test tests/*.test.mjs tests/*.test.cjs tests/js/*.test.mjs
ruff check . --select E9,F63,F7,F82 --output-format github
python scripts/portability_check.py
python scripts/release_check.py --json
```

Full run as in CI (report all failures, strict markers, timeout):

```bash
python -m pytest -o addopts="" -ra --strict-markers --timeout=300
```

Focused sets:

```bash
python -m pytest -q tests/test_revision_compatibility.py tests/test_context_migration.py
python -m pytest -q tests/test_memory_core.py tests/test_config.py
node --test tests/web_chat_reference.test.mjs
deploy/bbr-ingress/tests/early-refusal.sh
deploy/bbr-ingress/tests/download-origin.sh
node --experimental-default-type=module --test tests/bbr_download_client.test.mjs
python evals/search/run_eval.py --validate-only
```

Check boundaries:

- CI `ruff` checks runtime-breaking errors only (`E9,F63,F7,F82`); style is not gated;
- pytest in CI runs on Python 3.11 and 3.12; the `portable` job checks Ubuntu/macOS/Windows with external programs deliberately hidden (no bd, Docker, Node, Git) via `scripts/portability_check.py` and focused tracker/backend/portability tests;
- JS tests run on Node 22, including `tests/js/`;
- images are built in CI; for `grid-agent` the job checks running as `agent`, `rg` and `git` in `/workspace` without capabilities;
- `scripts/release_check.py` is offline and dependency-free, so CI runs it before installing packages;
- `early-refusal.sh` and `download-origin.sh` are safe without root/live nginx; `live-auth.sh` requires live installation settings and sends anonymous read-only requests only; real Docker/Playwright/browser checks are not part of CI — do not claim they passed;
- no live runs, production restarts, production config or secret edits in ordinary changes.

## CI/CD and releases

`.github/workflows/ci.yml` (pull requests, pushes to `feature/**`, `fix/**`, `refactor/**`, `workflow_dispatch`, called by CD):

- `lint` — ruff errors only;
- `release` — clean checkout (`test ! -e .env`, `test ! -e config.yaml`), offline `python scripts/release_check.py --json` before installing dependencies, then focused revision tests;
- `test` — pytest on 3.11 and 3.12;
- `portable` — Ubuntu/macOS/Windows check with no external tools;
- `js` — Node 22 UI tests;
- `images` — builds `grid-agent-system` (`.`) and `grid-agent` (`docker/agent`) and checks sandbox tools.

`.github/workflows/cd.yml` (push to `main`/`master`, `v*` tags, `workflow_dispatch`): runs CI first, then builds packages (`python -m build`) and images to GHCR (`ghcr.io/<owner>/grid-agent-system`, `ghcr.io/<owner>/grid-agent`). For tag `v1.2.3`, image tags are `1.2.3`, `1.2`, `latest`, `sha-<commit>`; the tag is checked against `releases/manifest.json` (`current`) and `core.__version__`; a GitHub Release is created with the package and generated notes.

Releasing a version:

1. Update `core/__init__.py` and the `releases/manifest.json` entry (version, date, changes, tests, revision contracts); make `status`/`activation` honestly describe the state (0.2.0 is `prepared`, not activated).
2. `python scripts/release_check.py --json` — `ok: true`, `failed: []`; it checks schema, no secrets, unique versions, `current == core.__version__`, contract digests, `permissions_authority=action_policy`, `legacy_conversations=read-only`, `repin=never`, no replay/exactly-once claims, and existence of listed test files.
3. Run full checks and a clean checkout without the production `.env`.
4. `git tag v1.2.3 && git push <remote> v1.2.3` — CD publishes the package, images and release. Push only when the owner asks.
5. Activation on the server is manual per [maintenance.md](maintenance.md#upgrade-and-rollback): backup → review → restart → verify. There is no automatic activation.

Non-negotiable rules: never bypass or edit digests/manifest to make publication pass; a mismatch is a signal; never commit `.env`, `config.yaml` with secrets, logs, databases or keys; retire old unsafe builds after verifying the new one.

## Evals

### Chat search

`evals/search/` is a reproducible RU/EN eval (`corpus.jsonl`, `queries.jsonl`, `thresholds.json`, `RESULTS.md`). Hybrid uses a deterministic concept embedder by default (no network or models); the eval checks user isolation, branches, deleted chats, tool noise and prevents weakening thresholds.

```bash
python evals/search/run_eval.py --validate-only
python evals/search/run_eval.py --mode both
```

### Administrator self-improvement

`evals/self_improvement/` measures how well the administrator improves Grid (outcome, diff quality, process, cost); there is no LLM judge, metrics come from recorded run facts. Requires Docker, `grid-agent-system:local` and `python:3.11-slim` images, and `OPENROUTER_API_KEY` (from environment or `.env`).

```bash
python -m evals.self_improvement.probe --reps 3
python -m evals.self_improvement.harness validate
python -m evals.self_improvement.harness run --runs 3
python -m evals.self_improvement.harness report ~/.grid/evals/<stamp>
```

Results go to `~/.grid/evals/<stamp>/<case>/<run>/` (`result.json`, `run.json`, `experiments.db`, logs, `scorecard.json`). Case and metric details are in `evals/self_improvement/README.md` and `RESULTS.md`.

## Change boundaries

- Do not change revision contracts and digests without an intentional release: it breaks compatibility of saved conversations.
- Changes to isolation, policy and crypto need matching tests and honest boundary descriptions (a container is not a complete host sandbox; policy supplements isolation).
- Documentation is maintained in three languages: `docs/{en,ru,zh-CN}/{deployment,maintenance,development}.md`; component READMEs are brief entry points linking to the languages.
- Secrets, live state and production data never go into tests or examples.
