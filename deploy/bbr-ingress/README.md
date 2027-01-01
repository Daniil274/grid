# Opt-in BBR download origin (inactive by default)

A staging-only, read-only download origin that gives the client-facing socket of
one route BBR without touching the live nginx on :80/:443, global sysctls, Grid
or its routes. The ordinary download remains the default and byte-identical.

Docs: [English](../../docs/en/maintenance.md#optional-bbr-download-origin) ·
[Русский](../../docs/ru/maintenance.md#опциональный-bbr-origin-загрузок) ·
[简体中文](../../docs/zh-CN/maintenance.md) · pilot runbook: [PILOT.md](PILOT.md)

## Architecture

```
client --:18443 (DNAT)--> [netns grid-bbr] nginx (TLS, BBR)
                                |  https://10.99.0.1:443, SNI/Host SERVER_NAME
                                v
                          live nginx (host, cubic) -> 127.0.0.1:8000 Grid
```

The in-namespace nginx verifies the live certificate (`proxy_ssl_verify on`,
depth 5) and serves only `GET`/`HEAD /api/workspace/files/<path>`; everything
else is 404, other methods 405, foreign Origins 403. Authorization, cookies,
`Range`/`If-Range`/`ETag`/`Content-Range` and error bodies stay with the live
nginx and Grid. If the hop fails the origin returns a tagged `307` to
`https://<name><uri>` (method and Range survive); the client shim also retries
the original URL on network errors or `421/502/503/504`, never on `401/403/404`.

## Required installation settings (no defaults)

`SERVER_NAME`, `CORS_ORIGINS`, `TLS_CERT`, `TLS_KEY` must be non-empty and come
from outside this directory (environment, deployment secret, or systemd drop-in
with `Environment=`/`EnvironmentFile=`). `CORS_ORIGINS` is an exact list of
`scheme://host[:port]`, never `*`. Without them `setup.sh` (and `live-auth.sh`)
refuse early, before any privileged action, and create nothing.

## Enable (manually, staging only)

```bash
sudo SERVER_NAME=grid.test \
  CORS_ORIGINS="https://grid.test https://grid.test:19443" \
  TLS_CERT=/etc/ssl/grid.test/fullchain.pem \
  TLS_KEY=/etc/ssl/grid.test/privkey.pem \
  IFACE=ens3 ./setup.sh
sudo ./start.sh
sudo ./verify.sh          # every line PASS; live nginx untouched
```

Then opt a staging page in with `GRID_DOWNLOAD_ORIGIN=https://grid.test:18443`
on a separate instance, or import
`enable({ origin: "https://grid.test:18443" })` from
`client/bbr-download.js`. No shipped page imports it.

## Rollback

```bash
sudo ./stop.sh
sudo ./teardown.sh
sudo ./verify-off.sh      # every line PASS; host CC cubic, live untouched
```

Rollback touches only `/run/bbr-ingress` and the `bbr-ingress` nft table.
`TCP_CONGESTION` is inherited by the listening socket: after a CC change recreate
the listener with a full nginx restart, not reload. Do not enable BBR globally
for this channel.

## Tests

```bash
tests/early-refusal.sh       # safe early refusal, no root, no changes
tests/download-origin.sh     # hermetic namespace + stub authorizer
node --experimental-default-type=module --test tests/bbr_download_client.test.mjs
# live-auth.sh: only with live installation settings and anonymous read-only requests
```

`nginx/ingress.conf.template`, `nginx/relay.conf.template` and
`tests/legacy-catchall-smoke.sh` are the earlier measurement rig, not deployable.
