# Configuration

[English](../en/configuration.md) · [Русский](../ru/configuration.md) · [简体中文](../zh-CN/configuration.md) · [Contents](README.md)

## Files and precedence

| File | Role |
|---|---|
| `routing.yaml` | Catalog for automatic routing: router model, systems and their descriptions, shared routing settings, action policy, compaction, voice, personal agents, user limits and tiers |
| `catalog/providers.yaml` | Provider endpoints, credential source (`api_key_env`, `api_keys`, `auth: chatgpt`), timeouts, retries, usage mode |
| `catalog/models.yaml` | Model keys: provider, API model name, `max_tokens`, `context_window`, `temperature`, `request_timeout`, optional `price` |
| `examples/<system>/config.yaml` | One system: settings, `models.use`, tools, agents, prompt templates |
| `.env` | Secrets only; see `.env.example` |
| `config.yaml.example` | Reference of all fields; not a ready config (contains placeholder paths) |
| `deploy/routing.yaml` | Catalog of a shared server with accounts; omits systems that act on the host |
| `~/.grid/config/` | Live override layer of the web server; `GRID_CONFIG_DIR` moves it |

The web server adopts shipped files into `~/.grid/config` on first start. A file in that layer replaces the checkout copy as a whole; relative references inside it (`../../catalog/providers.yaml`, policy files) still resolve from the checkout location. Secrets come from the checkout `.env`, then `~/.grid/.env` overrides it. Return a file to the checkout default with `python -m core.user_config reset <file>`; list adopted files with `python -m core.user_config list`.

## Keys and providers

Add a provider to `catalog/providers.yaml` (or to a system config's `providers:` block):

```yaml
providers:
  openrouter:
    name: openrouter
    base_url: https://openrouter.ai/api/v1
    api_key_env: OPENROUTER_API_KEY
    timeout: 300
    max_retries: 3
```

`api_keys` names several keys tried in order, and `auth: chatgpt` uses a ChatGPT subscription sign-in instead of an API key. Keys are read from environment variables named by `api_key_env`; `.env.example` lists the shipped names:

- `OPENROUTER_API_KEY` — router, policy decisions and most catalog models.
- `OPENCODE_API_KEY`, `OPENCODE_RESERVE_API_KEY` — OpenCode Go models, including `deepseek-flash-latest`.
- `KIMI_CODE_API_KEY` — Kimi Code subscription models (`kimi-k3.1-pro`).
- `OPENAI_API_KEY`, `MOONSHOT_API_KEY` — optional examples/provider blocks.
- `GRID_SECRETS_KEY` — encrypts users' stored credentials; make one with `python -m web_chat.vault new-key`.
- Optional services: `SEARXNG_URL`, `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`, tracing variables (`GRID_TRACING_*`, `GRID_TIMELINE_ENABLED`).

Never commit keys or put them in YAML configs. On an `--accounts` server each user may store their own provider key in the interface when the plan allows it; it is sealed with `GRID_SECRETS_KEY` and never shown back. Without `GRID_SECRETS_KEY` stored keys are unavailable.

### ChatGPT subscription

The `chatgpt` provider (`auth: chatgpt`) uses a ChatGPT Plus/Pro plan instead of an API key. Log in, check the plan and log out with:

```bash
python -m web_chat.chatgpt login
python -m web_chat.chatgpt check
python -m web_chat.chatgpt logout
```

Sign-in uses a loopback callback (`http://127.0.0.1:PORT/auth/callback`) and works only when Grid is opened locally at `127.0.0.1`. A remote server needs OpenAI's approval for the app. These models use the Responses API without `max_output_tokens`/`temperature`; compaction needs chat completions, so set `compact.summary_model` to an ordinary provider.

### Claude Code CLI subscription

The `claude` provider (`auth: claude`) uses a Claude subscription through the official Claude Code CLI instead of an API key. Grid stores no Claude credential: the CLI's own login authorizes every call and is checked before each request. Install the CLI and run `claude auth login` on the host; the binary is `claude` on `PATH`, `GRID_CLAUDE_BINARY`, or `claude_binary` in the provider block. Every API-key and cloud-provider variable is removed from the CLI environment, and the CLI's own tools, MCP servers and host settings are disabled; organization-managed Claude Code settings cannot be switched off this way. The bridge takes text and images and function tools only. The login belongs to the machine's operator: such models are available to admins and on the local single-user server, not to ordinary accounts. See `src/grid/core/models/claude_model.py` and `src/grid/core/models/claude_cli.py`.

## Models

Define a model key in `catalog/models.yaml`:

```yaml
models:
  deepseek-flash-latest:
    name: deepseek-v4.1-flash
    provider: opencode
    temperature: 0.2
    max_tokens: 384000
    context_window: 1000000
```

A system lists the model keys it may use under `models: use: [...]`; the model's `provider` must exist in the provider registry. An agent selects one key or an ordered chain:

```yaml
agents:
  engineer:
    model: deepseek-flash-latest
  researcher:
    model: [kimi-k2.6, glm-latest, deepseek-flash-latest]
```

A model whose provider cannot be authenticated is skipped when agents are built. In a server with accounts, models outside the user's plan are skipped as well.

## Routing

`routing.yaml` names the router model and the systems the router may choose:

```yaml
providers: {use: [openrouter]}
models: {use: [router, policy]}

routing:
  model: router          # key from models above
  api: decisions         # decisions model endpoint
  default_system: engineering
  systems_dir: systems   # additionally published systems from the store
  systems:
    engineering:
      config: examples/coder/config.yaml
      description: >-
        Hands-on software engineering in a code repository...
    pipeline:
      config: examples/coordinator-pipeline/config.yaml
      description: >-
        Large multi-stage projects that need planning and delegation...
```

For each message the router reads the message and candidate descriptions, picks a system, then an agent inside that system by the agents' `description` fields. Agents with `routable: false` are never chosen; the system's `default_agent` is the fallback. If the router call fails or returns an unknown choice, routing falls back to the default system/agent. If the catalog has only one candidate, no model call is needed. A system can be restricted to admins with `admins_only: true`.

## Fallback

An agent's `model` may be a list; Grid wraps it in one `FallbackModel` used for every request:

- Switching happens on technical failure or a limit: timeout, connection errors, `408/409/425/429/500/502/503/504`, `RateLimitError`, typed `400/401/402/403/404` from the API, subscription/quota messages, credential errors, or a provider refusing an image/PDF attachment (the request is retried without it).
- It does not switch on policy denial, action decline, content/safety refusal, "not allowed/not authorized" text from a text backend, or an unknown error. The chain stops and returns the error.
- The same request, tools and tenant context are kept; only the model and its settings change. An already-started stream is not replayed.
- Models excluded by missing credentials or plan are named in the final error as `Not tried: ...`. After an `AllModelsFailedError` the chain is not retried.

## Limits

Per system in `settings:` (values in `src/grid/schemas/schemas.py`):

- `max_history` — messages kept in history (default 15, 1–1000).
- `max_turns` — agent steps per run (default 10; `0` removes the limit, max 300). Per-agent `max_turns` overrides it.
- `agent_timeout` — seconds for one agent's own work (default 900; `0` disables, max 7200). Per-agent `timeout` overrides it; time spent in delegates is bounded by their own limits.
- `max_tool_output_tokens` — cap on tool output returned to the model.
- `compact:` — automatic and micro context compaction when context approaches the model window; `buffer_tokens`, summary model/output limits and failure count are set in the catalog or system config.
- `isolation:` — per-user container limits: `enabled`, `image`, `memory`, `cpus`, `pids_limit`, `cgroup_parent`.

Per provider: `timeout` and `max_retries`. Per model: `request_timeout`, `max_tokens`, `context_window`.

On a multi-user server (`apps/web_chat/billing/limits.py`, schema `UserLimitsPolicy`), `user_limits:` caps one user:

```yaml
user_limits:
  running_turns: 2          # parallel turns across the user's chats
  turns_per_day: 200        # per UTC day; omit for no limit
  tokens_per_day: 2000000   # input + output tokens per UTC day
  max_tokens_per_turn: 50000
  usd_per_turn: 0.5         # operator-paid dollars; own keys/subscriptions not counted
  usd_per_day: 5
  usd_per_month: 60
  storage_mb: 5000
```

`tiers:` and `pools:` assign a plan: which key pool pays, which models are allowed (`models`, glob patterns), which own credentials are accepted (`own_credentials`, e.g. `openrouter`, `openai`, `opencode-go`, `chatgpt`) and the plan's limits. `default_tier` applies to users without one. A user's own key wins over the pool only when the plan lists its provider; there is no fallback from a missing user key to the operator's key. Cost is known after a call, so a turn can exceed a dollar budget by one call.

## Access and sign-in

The web server always requires an explicit mode:

```bash
# One local user, no sign-in. Loopback only.
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000

# Users sign in; state lives in --data-dir (default ~/.grid/web).
grid-web-chat --accounts --data-dir ~/.grid/web --routing deploy/routing.yaml --host 127.0.0.1 --port 8000
```

Account commands work on the same `--data-dir`, also while the server runs:

```bash
grid-web-chat accounts create-admin --username admin
grid-web-chat accounts invite --role user --tier new --days 7
grid-web-chat accounts list
grid-web-chat accounts set-tier --username NAME --tier new
grid-web-chat accounts import-chats --username NAME
```

Passwords are prompted for, never passed as arguments. `--accounts` runs each user's agents in a container and refuses to start without a usable Docker unless `--trusted-users` is given (every user then runs on this machine).

The server answers only known `Host` names: loopback names, the `--host` address, every `--trusted-host`, and the hosts of every `--allowed-origin`. Behind an HTTPS proxy add `--allowed-origin https://your.site` and possibly `--trusted-host your.site`; `--forwarded-allow-ips` lists trusted proxies (default `127.0.0.1`).

Provider sign-in is separate from web sign-in: environment keys, per-user stored keys, or ChatGPT subscription login, as described above.

## Common errors

| Error or symptom | Cause and fix |
|---|---|
| `Choose who may use this server` | No mode flag; pass `--unsafe-single-user` or `--accounts` |
| HTTP 400 on every page, proxy or custom domain | Host not allowed: add `--allowed-origin` and `--trusted-host` |
| `--accounts` exits about Docker | Docker daemon unavailable; start it or use `--trusted-users` on a trusted host |
| `No module named ...` | Wrong interpreter or not installed; activate `.venv` and run `python -m pip install -e .` |
| `config.yaml` not found | Root `config.yaml.example` is only a reference; use `--routing routing.yaml` or `--config examples/<system>/config.yaml` |
| `401`/`403`, auth or quota error | Missing or wrong key in `.env`, exhausted key/subscription limit; next model in the agent's chain is tried when allowed |
| Model silently skipped | Its provider has no usable credential or the model is outside the user's plan; the error lists `Not tried: ...` |
| `429`, timeout, `5xx` | Technical failure; the fallback chain continues, or all models failed if one model is configured |
| Config edit in the checkout has no effect | The file was adopted into `~/.grid/config`; edit it there or reset it with `python -m core.user_config reset <file>`; check `GRID_CONFIG_DIR` |
| Key stored in settings does nothing | `GRID_SECRETS_KEY` missing/invalid in `.env`; generate with `python -m web_chat.vault new-key` and restart |
| Port already in use | Choose another `--port` |
| `grep_tool` slow | Optional `rg` (ripgrep) is not installed; Grid falls back to Python search |

See also [Quickstart](quickstart.md) and [Deployment](deployment.md).
