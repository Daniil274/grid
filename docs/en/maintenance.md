# Maintenance

[English](../en/maintenance.md) · [Русский](../ru/maintenance.md) · [简体中文](../zh-CN/maintenance.md) · [Contents](README.md)

Daily checks, backup and restore, encryption, upgrades and rollback, managed restart, diagnostics and the optional BBR download origin. Installation and modes are in [deployment.md](deployment.md); tests and releases are in [development.md](development.md). Nothing below runs automatically.

## Daily checks

```bash
systemctl status grid-web-chat
journalctl -u grid-web-chat -n 200 --no-pager
curl -fsS http://127.0.0.1:8000/ -o /dev/null -w '%{http_code}\n'
# for the container:
docker ps --filter name=grid-agent
docker info --format '{{.CgroupDriver}}'
# slices (after installing them):
systemctl status grid-server.slice grid-users.slice
```

- The server answers on `/` only after startup; the image healthcheck does the same every 30 s.
- `grid-web-chat accounts list` lists users and open invites; the admin sees spend and limits in the Accounts panel.
- Disk: server data and the workspace grow with chats, uploads, checkpoints, `trash/`, `reviews/`, `shares/` and SQLite databases. Watch free space before the disk fills.
- Startup failures are visible in `journalctl`: missing Docker backend (fail closed), missing/wrong storage key (`KeyMissing`), busy port, wrong Host/Origin.

## Data and backup

### What lives where

- `--data-dir` (multi-user server, default `~/.grid/web`; in Docker `/data`; in systemd `/var/lib/grid-web`): `accounts.db` (SQLite WAL), `users/<id>/` (spaces: chats, projects, uploads, logs, memory), `reviews/`, `shares/`, `systems/activity.json` and `systems/submissions/`, `devices/`, `lazy.db`, `telegram.db`, `usage.db`, `perf_history.sqlite`, `server_restart.json`.
- In `deploy/grid-web-chat.service`, operator configuration lives separately: `GRID_CONFIG_DIR=/var/lib/grid-web/config`; `.env` is `/var/lib/grid-web/.env`. Code in `/opt/grid` holds no state.
- Single-user server: chats in the directory next to `logs/context.json` (or in `logs/`), `secrets.key` (0600) there or in the logs directory, memory in `.grid/memory.sqlite` in the workspace, timeline in `GRID_TIMELINE_DB` (default `.grid/timeline.db`).
- Protected (GRC2) storage: `keys.sqlite` (default next to conversations or `GRID_ENCRYPTION_KEYRING`) and the store files.

### Snapshot

1. Stop writes gracefully (for a consistent copy stop the service; while the server is running, back up SQLite with `.backup`, not by copying the WAL file):

```bash
sudo systemctl stop grid-web-chat
# or for a single-user/manual process: stop it gracefully
```

2. Copy data and configuration preserving permissions:

```bash
sudo tar -C /var/lib/grid-web -czf /backup/grid-web-$(date +%F-%H%M).tar.gz accounts.db users reviews shares systems devices config .env
# example: server data only
sudo tar -C /var/lib/grid-web -czf /backup/grid-data-$(date +%F-%H%M).tar.gz accounts.db users reviews shares systems devices
```

`/var/lib/grid-web` is itself the server's data directory in the systemd layout, so the archive lists its entries directly (there is no `data` subdirectory); optional stores such as `lazy.db`, `telegram.db`, `usage.db` and `perf_history.sqlite` are added when present.

For a live SQLite database `sqlite3 accounts.db ".backup '/backup/accounts.db'"` is acceptable; still snapshot `users/` and `shares/` consistently.

3. **Keys go separately from the data copy.** Put `GRID_SECRETS_KEY` from `.env`, the single-user `secrets.key` and the protected-mode `keys.sqlite` into a separate protected vault. Without the key, encrypted conversations, user keys and protected stores cannot be read; keeping `GRID_SECRETS_KEY` in the same archive as `accounts.db` defeats encryption.

4. Start the service again and verify sign-in.

### Restore

```bash
sudo systemctl stop grid-web-chat
sudo tar -C /var/lib/grid-web -xzf /backup/grid-web-YYYY-MM-DD-HHMM.tar.gz
sudo chown -R grid:grid /var/lib/grid-web
# put GRID_SECRETS_KEY / secrets.key / keys.sqlite back with mode 0600
sudo systemctl start grid-web-chat
```

Verify: the server starts, old chats open, encrypted chats decrypt, a new turn works. If a store file is sealed with an unknown key, the space fails to start with `KeyMissing` — restore the right key, do not touch the files. A corrupt chat is moved to `<id>.grc.unreadable`, a corrupt `projects.json` to `projects.json.unreadable-<date>`; both can be repaired from the copy.

## Encryption and keys

- **Conversation store**: one file per chat `<data>/conversations/<id>.grc` (gzip); with `GRID_SECRETS_KEY` set it is additionally encrypted with AES-GCM (key derived via HKDF). The directory is complete only with `manifest.json`. Losing the key means losing encrypted chats.
- **User secrets**: provider keys are encrypted with Fernet using `GRID_SECRETS_KEY` and stored in `accounts.db`; they are never returned to the UI. `python -m web_chat.vault new-key` prints a new key. Rotation: new key first, old ones after it separated by commas; all are readable, the first encrypts.
- **Protected GRC2 mode** (`apps/web_chat/encryption.py`): `GRID_ENCRYPTION_MODE=protected` enables GRC2; `GRID_ENCRYPTION_REQUIRED=1` requires it (fail closed without ROOT or in legacy); `GRID_ENCRYPTION_LEGACY_READ=1` opens an explicit legacy-read window during migration; `GRID_ENCRYPTION_KEYRING` sets the `keys.sqlite` path. Root key: multi-user — `GRID_SECRETS_KEY`, single-user — `secrets.key` (0600).
- **Migration/status** (with ROOT in the environment or `secrets.key`; otherwise exit code 3):

```bash
python -m core.crypto.cli status  --root <space_root> --user <user_id>
python -m core.crypto.cli migrate --root <space_root> --user <user_id>          # dry-run
python -m core.crypto.cli migrate --root <space_root> --user <user_id> --apply
```

- **Moving a space** to another path/server: `preflight`, `transfer`, `verify` from `core.crypto.cli`; ROOT is not included in the data archive. Some artifacts stay plaintext by design (timeline, checkpoints, trash, exports, uploads, agent/system configs, logs, legacy rows, shares/search during migration) — they are not presented as protected; see `PLAINTEXT_BY_DESIGN` in `apps/web_chat/encryption.py`. In protected+required mode the timeline is not connected without `GRID_ENCRYPTION_ALLOW_PLAINTEXT_TIMELINE=1`.
- **PQ backups** (`python -m core.crypto.backup_cli`, CMS AuthEnvelopedData + ML-KEM-768): requires OpenSSL >= 3.6.5 with ML-KEM-768; without capability the operations are refused (fail closed, no fallback). The private recovery key (`--key`) is offline, mode 0600/0400, outside data-dir and backups:

```bash
python -m core.crypto.backup_cli capability
python -m core.crypto.backup_cli seal --in archive.tar --out backup.cms --recipient recovery.crt --openssl-bin /path/to/openssl
python -m core.crypto.backup_cli open --in backup.cms --out archive.tar --key /offline/recovery.key --openssl-bin /path/to/openssl
```

- **Rollback to a version without the chat directory store**: stop the server, run `python -m core.conversation.conversation_store export <data>/conversations <data>/conversations.json` (with the same `GRID_SECRETS_KEY`; it never overwrites an existing file), move `<data>/conversations` aside, start the older version.

## Upgrade and rollback

Version 0.2.0 is prepared (`releases/manifest.json`: `current=0.2.0`, `status=prepared`) but not activated. The manifest is the machine-readable record of implemented behaviour; activation is a controlled operator action.

Safe upgrade order:

1. **Back up** as above, keys separately.
2. **Review changes**: `CHANGELOG.md`, `releases/manifest.json`, config diff; assess which conversations will no longer continue.
3. **Check the release** (details in [development.md](development.md#tests-and-checks)):

```bash
python scripts/release_check.py --json
python -m pytest -q tests/test_revision_compatibility.py tests/test_context_migration.py
```

4. **Stop writes** gracefully and update code/image. For systemd: replace `/opt/grid`, update `.venv` (`python -m pip install -e .`), `sudo systemctl restart grid-web-chat`. For Docker: build a new image or use a published tag, recreate the container with the same `/data` volume and `.env`. After code updates reinstall the environment (e.g. PDF/Word export needs `reportlab` and `python-docx`).
5. **Verify after start**: server is up, old conversations open read-only, a new conversation is pinned and continues, no unexpected refusal `code`, logs contain no secrets.

Revision behaviour: since 0.2.0 a new conversation is pinned to an immutable revision manifest on its first turn (exact Grid version, history/checkpoint/runtime/tools contract digests, Python minor series, config digest). Changing config/prompt/skill/local tool package causes a refusal instead of silently running in another environment. Conversations from before 0.2.0 are legacy: readable, not continuable, no migration. Reference-only bootstrap creates a new empty pinned conversation linking to the old one (GET dry-run, POST with `plan_token` and `confirm: true`); the old conversation is not rewritten. No replay or exactly-once claims; authority remains with action policy.

**Rollback**:

- code returns to the previous version with a copy of the data; 0.2.0 does not rewrite old conversations;
- external actions (push, deploy, sending messages) are not rolled back blindly — handle them separately;
- do not delete or rewrite the conversation directory/manifests to "match" versions; copy and test on the copy first;
- after the rollback window older builds are retired; long-term coexistence of different contracts is unsupported.

## Server restart

The **Accounts → Server → Restart server** button is available to the admin when running via `grid-web-chat` or `python -m web_chat`. Embedded ASGI apps without a restart handler show the button disabled. The API checks role and Origin and accepts no command or service name from the client.

Sequence: the server stops accepting new work; current requests stop **after the step** (model answer and called tools finish, results are saved in the SDK session; there is no forced timeout); `<data-dir>/server_restart.json` (without accounts — in the logs directory) atomically records user, chat, `run_id` and continuation mode; a write failure cancels shutdown; the process restarts with the same Python via `-m web_chat` and the same arguments; on startup saved requests continue with the same agent and session even if the browser is closed. Continuing does not consume another daily limit; the message queue then runs normally.

Limits: this covers the button, not `kill -9`, power loss, OS reboot or a direct `systemctl restart`. A gap between an external action and saving its result leaves an unknown outcome — such tool calls are never retried automatically. Recovery errors show in the server panel and logs; failed records are kept for the next start.

## Diagnostics

| Symptom | Where to look / what to check |
|---|---|
| Server does not start | `journalctl -u grid-web-chat -n 200 --no-pager`; the log names the cause: no Docker backend, `KeyMissing`, busy port, bad `GRID_SECRETS_KEY` |
| 400 before login | Host not listed: a domain change requires updating `deploy/Caddyfile` and `--allowed-origin` (and/or `--trusted-host`) together |
| API 401/403 | Origin not in `--allowed-origin`; session revoked/expired; proxy on another machine missing from `--forwarded-allow-ips` |
| TLS/proxy errors | `nginx -t`/`caddy validate --config ...`, proxy logs; compression must be off for large files |
| User container does not start | `docker ps -a`, `docker logs`, `docker info`; check cgroup driver, `isolation.*` limits, sandbox image availability |
| Slow chat under load | `systemctl status grid-server.slice grid-users.slice`; check `CPUQuota`/`MemoryHigh` in `grid-users.slice`, `GRID_TOOL_THREADS`, `GRID_TOOL_SLOTS_PER_USER` |
| Requests "stuck" after a stop | server panel/logs; `server_restart.json`; do not retry unfinished tool calls with unknown outcome |
| Policy blocks actions | `action_policy.log` in the logs directory; audit/block mode in the policy |
| Traces and turns | `grid-timeline` (DB `GRID_TIMELINE_DB`), Usage panel, space logs |

Before troubleshooting: `grid-web-chat --help`, `grid-web-chat accounts --help`. Do not run diagnostic commands against live data without a copy.

## Optional BBR download origin

This is an **off-by-default staging opt-in**: the ordinary download stays the default and stays byte-identical. BBR applies only to the client-facing socket inside a separate network namespace; global sysctls, the live nginx on :80/:443, Grid and its routes are untouched. The origin only proxies to the live nginx over TLS (verifying the certificate) and serves only `GET`/`HEAD /api/workspace/files/<path>`; authorization, cookies, `Range`/`If-Range`/`ETag`/`Content-Range` and errors stay with the live nginx and Grid. Details and measurement results are in `deploy/bbr-ingress/README.md` and `deploy/bbr-ingress/PILOT.md`.

### Required parameters (no built-in defaults)

`setup.sh` requires non-empty `SERVER_NAME`, `CORS_ORIGINS`, `TLS_CERT`, `TLS_KEY` for the concrete installation. `CORS_ORIGINS` is an exact list of `scheme://host[:port]` (never `*`), usually the origin of the page doing the download. Values come from outside — the command environment, a deployment secret or a systemd drop-in (`Environment=`/`EnvironmentFile=`), without editing live nginx/Grid configs. If any is missing, `setup.sh` exits **before** any privileged action and creates nothing; `live-auth.sh` checks the same parameters (plus `ORIGIN`) equally early; `verify.sh` needs no domain.

### Enable (manually, staging only)

```bash
cd deploy/bbr-ingress
sudo SERVER_NAME=grid.test \
  CORS_ORIGINS="https://grid.test https://grid.test:19443" \
  TLS_CERT=/etc/ssl/grid.test/fullchain.pem \
  TLS_KEY=/etc/ssl/grid.test/privkey.pem \
  IFACE=ens3 ./setup.sh
sudo ./start.sh
sudo ./verify.sh        # every line PASS, live nginx untouched
```

`setup.sh` checks: BBR is available in the kernel, `ip_forward=1` (it never enables it), host CC is `cubic`, the interface exists, namespace/nft/port are free, the certificate covers `SERVER_NAME`, live nginx listens on :443; it records the baseline of live configs and the nginx master start time in `/run/bbr-ingress`.

Check the channel without sign-in: an anonymous file request must return the live app's 401, another path — 404. The client half is enabled only on staging: `GRID_DOWNLOAD_ORIGIN=https://grid.test:18443` for a staged instance, or importing `enable({origin})` from `deploy/bbr-ingress/client/bbr-download.js` on a test page. The client accepts only an `https` origin of the same host (another port) and on a network error/`421/502/503/504` retries the original URL; `401/403/404` are passed through. `stop.sh` stops the origin while keeping namespace/DNAT and verifies fallback.

Tests without a live installation:

```bash
deploy/bbr-ingress/tests/early-refusal.sh     # safe early refusal without settings
deploy/bbr-ingress/tests/download-origin.sh   # hermetic namespace + stub authorizer
node --experimental-default-type=module --test tests/bbr_download_client.test.mjs
# live-auth.sh only with live installation settings and anonymous read-only requests
```

### Rollback

```bash
cd deploy/bbr-ingress
sudo ./stop.sh
sudo ./teardown.sh          # namespace, veth, nft table, FORWARD rules, state
sudo ./verify-off.sh        # every line PASS: port closed, host CC cubic, live nginx untouched
```

Rollback touches only `/run/bbr-ingress` objects and the `bbr-ingress` nft table; the live nginx, Grid and host sysctls were never changed. `TCP_CONGESTION` is inherited from the listening socket, so after a CC change the listener must be re-created by a full nginx restart, not a reload. Do not enable BBR globally for this channel — it is not needed.
