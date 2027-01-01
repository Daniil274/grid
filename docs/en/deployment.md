# Deployment

[English](../en/deployment.md) · [Русский](../ru/deployment.md) · [简体中文](../zh-CN/deployment.md) · [Contents](README.md)

Deploying Grid: local installation, containers, a multi-user site behind an HTTPS proxy, secrets and isolation boundaries. Maintenance and upgrades are in [maintenance.md](maintenance.md); development and tests are in [development.md](development.md).

## Requirements

- Python 3.11 or newer, Git;
- an API key for at least one model provider;
- Docker — for container deployment and for `--accounts`: each user's agents run in that user's container;
- ripgrep (`rg`) — for file search (`grep_tool`);
- FFmpeg — for the Telegram voice channel and media processing;
- Node.js 22 — only for UI tests during development.

## Local installation

```bash
git clone https://github.com/Daniil274/grid.git
cd grid
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

For development and tests: `python -m pip install -e ".[dev]"`. Optional extras: `.[node]` (Playwright), `.[voice]` (speech recognition), `.[search]` (numpy for dense search).

Create `.env` from the example:

```bash
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
```

Fill in provider keys there. Agent systems live in `examples/<system>/config.yaml`; `routing.yaml` lists the systems the router chooses between and shared settings; `config.yaml.example` is the parameter reference. Secrets are not put into `config.yaml`, images or Git.

Run:

```bash
# multi-user site (sign-in required)
grid-web-chat --accounts --data-dir ~/.grid/web --routing routing.yaml \
  --allowed-origin https://chat.example.com --host 127.0.0.1 --port 8000

# one local user without sign-in (loopback only!)
grid-web-chat --unsafe-single-user --routing routing.yaml --path . --host 127.0.0.1 --port 8000

# a single system without the routing catalog
grid-web-chat --unsafe-single-user --config examples/coder/config.yaml --host 127.0.0.1 --port 8000
```

The server refuses to start unless a mode is chosen explicitly: `--accounts` or `--unsafe-single-user`. `--unsafe-single-user` makes every connection the local administrator; it is acceptable only on a machine nobody else can reach. For other people use `--accounts`.

Default locations:

- multi-user server data: `--data-dir` (default `~/.grid/web`): `accounts.db`, `users/<id>/`, `reviews/`, `shares/`, `systems/`, `devices/`, `lazy.db`, `telegram.db`, `usage.db`, `perf_history.sqlite`, `server_restart.json`;
- operator configuration: `GRID_CONFIG_DIR` (default `~/.grid/config`); on the first start shipped catalogs and system configs are copied there;
- working directory: `--path`, and with `--accounts` each user's space inside `--data-dir`;
- logs: the system logs directory (with `--accounts` inside the space/data), `action_policy.log`, turn logs.

## Docker

The `Dockerfile` image contains Grid, the web UI, Git, FFmpeg and DejaVu fonts. The source tree does not need to be mounted; `.dockerignore` keeps `.env`, logs, traces and local databases out of the build context.

```bash
docker build -t grid-agent-system .
```

By default the image starts the **safe accounts mode**:

```bash
docker run --rm -it \
  --env-file .env \
  -p 127.0.0.1:8000:8000 \
  -v /srv/grid/data:/data \
  grid-agent-system
```

- `--accounts --data-dir /data`: sign-in is required, there is no implicit admin.
- The server runs as uid 1000 (`grid`); a mounted volume must be writable by it: `mkdir -p /srv/grid/data && sudo chown 1000:1000 /srv/grid/data`.
- Agents need a Docker backend: without a reachable daemon the server **does not start** (fail closed). The image never mounts the Docker socket itself. Options: mount `/var/run/docker.sock` (docker group membership is equivalent to root on the host), run a separate daemon (DinD), or start with `--trusted-users` for fully trusted users without containers.
- Per-user agents run in the sandbox image `grid-agent:latest` (`isolation.image`): build it once on the host so the same Docker daemon sees it: `docker build -t grid-agent:latest docker/agent` (from a checkout).
- First admin: `docker run --rm -it -v /srv/grid/data:/data grid-agent-system accounts --data-dir /data create-admin --username admin` (the password is prompted in the console; `--data-dir` belongs to `accounts` and goes before the subcommand).
- `-p 127.0.0.1:8000:8000` publishes the port on loopback only; with accounts it may be published wider, but an HTTPS proxy in front is still required.

### Compose: local mode

`docker-compose.yml` is an explicit single-user local mode: `grid-web-chat --unsafe-single-user --routing /app/routing.yaml --path /workspace`, with the port published on `127.0.0.1:8000` only.

```bash
docker compose up --build
# from a remote machine use a tunnel: ssh -L 8000:127.0.0.1:8000 user@server
```

The working directory is `GRID_WORKSPACE` (default: current directory) at `/workspace`. On Linux as root: `mkdir -p /srv/grid/workspace && chown 1000:1000 /srv/grid/workspace`, then `GRID_WORKSPACE=/srv/grid/workspace docker compose up --build`.

Do not put a public proxy in front of `--unsafe-single-user`: HTTPS does not add authentication.

The `evolution` profile (`docker compose --profile evolution up workshop`) starts the self-improvement workshop; the `grid-control serve` controller must run on the host (see below and [maintenance.md](maintenance.md)).

## Multi-user site

### systemd

`deploy/grid-web-chat.service` assumes code in `/opt/grid` with `.venv` and state in `/var/lib/grid-web`. Install the slices and the unit:

```bash
# code and virtualenv in /opt/grid (readable by the service user)
sudo git clone https://github.com/Daniil274/grid.git /opt/grid
sudo python3 -m venv /opt/grid/.venv
sudo /opt/grid/.venv/bin/python -m pip install /opt/grid
# the service user and its state directory
sudo useradd --system --home-dir /var/lib/grid-web --shell /usr/sbin/nologin grid
sudo usermod -aG docker grid
sudo install -d -o grid -g grid /var/lib/grid-web /var/lib/grid-web/config
# the unit, the slices and the sandbox image for per-user containers
sudo install -m 644 deploy/grid-web-chat.service deploy/grid-server.slice deploy/grid-users.slice /etc/systemd/system/
docker build -t grid-agent:latest docker/agent
sudo systemctl daemon-reload
```

Put the secrets in `/var/lib/grid-web/.env` (owned by `grid`, mode 600; the unit reads it with `EnvironmentFile=-/var/lib/grid-web/.env`) and set the site name in the unit and in the Caddyfile before starting:

```bash
sudo systemctl enable --now grid-web-chat
systemctl status grid-web-chat --no-pager
```

The slices put every container into one shared cgroup (`GRID_CGROUP_PARENT=grid-users.slice`) and give the server its own CPU weight (`Slice=grid-server.slice`). `grid-users.slice` caps total CPU/memory/processes of all containers; size it to the machine. Docker needs the systemd cgroup driver (`docker info --format '{{.CgroupDriver}}'`); with `cgroupfs`, set the matching cgroup path in `GRID_CGROUP_PARENT` and configure limits separately.

The unit runs:

```bash
grid-web-chat --accounts --routing deploy/routing.yaml \
  --data-dir /var/lib/grid-web \
  --allowed-origin https://chat.example.com \
  --host 127.0.0.1 --port 8000 --secure-cookies
```

Environment: `GRID_CONFIG_DIR=/var/lib/grid-web/config`, `EnvironmentFile=-/var/lib/grid-web/.env`, `GRID_CGROUP_PARENT=grid-users.slice`. The server runs as user `grid` and needs Docker access (the unit adds the `docker` group; this is equivalent to root — deploy on a dedicated host or VM).

### HTTPS proxy

`deploy/Caddyfile` serves `chat.example.com` with an automatic certificate, websockets and the Host header passed through; the server listens on `127.0.0.1:8000`.

- The site name must be in both the Caddyfile and the unit's `--allowed-origin`. A name the proxy forwards but the server does not list gets 400 before any page, login or websocket. Change both files together.
- A proxy on another machine must be listed in `--forwarded-allow-ips`; by default only `127.0.0.1` is trusted. This lets the real client address reach the sign-in rate limit and lets the cookie be marked `Secure` (with `--secure-cookies`).
- File and upload paths are excluded from compression in the Caddyfile: compression breaks resumable downloads and `206 Partial Content`.
- Additional host names can be added with `--trusted-host`. Loopback names and the `--host` address are always accepted.
- Example Caddy install: `sudo cp deploy/Caddyfile /etc/caddy/Caddyfile` (replace the domain), `sudo systemctl reload caddy`.

### Users, invites and plans

Registration is invite-only. The commands use the same `--data-dir` as the server and work while it is running:

```bash
grid-web-chat accounts create-admin --username admin      # password is prompted in the console
grid-web-chat accounts invite --days 7 --note "name"      # code for /login#invite=...
grid-web-chat accounts invite --tier friend --role user
grid-web-chat accounts list
grid-web-chat accounts set-tier --username NAME --tier TIER
grid-web-chat accounts import-chats --username admin --routing routing.yaml --path .
```

Pass the same `--data-dir` as the server to these commands, before the subcommand: `grid-web-chat accounts --data-dir /var/lib/grid-web create-admin --username admin`. `import-chats` copies chats and SDK sessions of the former single-user server into a user's space, leaves the source files untouched and writes nothing into a non-empty space.

Plans (`tiers`, `pools`, `pricing` in `routing.yaml`) define whose key pays, which models are available and the `usd_per_turn`/`usd_per_day`/`usd_per_month` limits; `user_limits` caps concurrent turns, turns and tokens per day (UTC) and tokens per turn. A user's own key is stored in `accounts.db` encrypted with `GRID_SECRETS_KEY` and is never returned to the UI. Without `GRID_SECRETS_KEY` the vault is off and the server still runs.

### Network and isolation

With `--accounts`, each user's agents run in that user's container regardless of `isolation.enabled`. Per-container limits: `isolation.memory` (default `2g`), `isolation.cpus` (`2`), `isolation.pids_limit` (`512`); shared limits are the slices in `deploy/`. Each user gets a bridge network of their own (`grid.network.tenant`, `enable_icc=false`). This isolates users from each other, **not** a complete sandbox from the host: the Docker gateway, ports published on the host and `169.254.169.254` (cloud metadata) are reachable from a container. Close them with host firewall rules or an `internal` network with an egress proxy.

Proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and lowercase forms) are passed into containers; a loopback address is rewritten to `host.docker.internal`, so the proxy must listen on the gateway address or `0.0.0.0`.

## Environment variables and secrets

| Variable | Purpose |
|---|---|
| `OPENCODE_API_KEY`, `OPENROUTER_API_KEY`, `KIMI_CODE_API_KEY`, `OPENAI_API_KEY` | model provider keys from `.env.example` |
| `GRID_SECRETS_KEY` | encryption key for user secrets and stores; `python -m web_chat.vault new-key`; comma-separate several for rotation (first encrypts, older ones still read) |
| `GRID_CONFIG_DIR` | operator configuration directory (default `~/.grid/config`) |
| `GRID_CGROUP_PARENT` | shared cgroup for containers (`grid-users.slice`) |
| `GRID_TIMELINE_DB` | timeline DB path (`grid-timeline`), default `.grid/timeline.db` |
| `GRID_DOWNLOAD_ORIGIN` | optional download origin (`https://` only), off by default; see [maintenance.md](maintenance.md#optional-bbr-download-origin) |
| `GRID_CONTROL_URL`, `GRID_CONTROL_TASK_TOKEN`, `GRID_CONTROL_TOKEN` | link to the self-improvement controller; the task token opens task routes only |
| `GRID_TRACING_TYPE`, `GRID_TRACING_LEVEL`, `GRID_TRACING_FILE`, `GRID_TRACING_ENDPOINT` | tracing (`console`, `file`, `http`, `disabled`) |
| `SEARXNG_URL`, `SEARXNG_MAX_CONCURRENCY` | optional SearXNG for `web_search` |
| `GRID_TOOL_THREADS`, `GRID_TOOL_SLOTS_PER_USER` | server tool thread pool (default 32) and per-user slots (4) |
| `GRID_ENCRYPTION_MODE`, `GRID_ENCRYPTION_REQUIRED`, `GRID_ENCRYPTION_LEGACY_READ`, `GRID_ENCRYPTION_KEYRING` | protected (GRC2) storage mode, see [maintenance.md](maintenance.md#encryption-and-keys) |

Rules: `.env` is never committed and never baked into the image; keys are not written into `config.yaml`; `.env` is passed to the server as a whole, so keep unnecessary secrets out of it. Keep `GRID_SECRETS_KEY` and the single-user `secrets.key` separate from data backups.

## Responsibility boundaries

- Action policy (`ACTION_POLICY.md`, `policies/action-policy.yaml`) can run in audit or block mode, but it supplements rather than replaces containers, file permissions, firewall and control of external services.
- `grid-control serve` listens on plain HTTP and sends the token in the `Authorization` header: keep it on loopback or behind TLS/protected transport.
- `/node/pair` is protected by a one-time code with a TTL; `/node/connect` requires the device bearer token.
- Session revocation applies to new commands and live connections (idle check every 30 s); an already running turn is not cancelled automatically.
- Restarts, backups, upgrades and BBR — [maintenance.md](maintenance.md).
