# Opt-in BBR download origin for Grid (INACTIVE — nothing here is enabled)

Goal: let the **client-facing** TCP socket of the one download route use BBR's
congestion control, without touching global sysctls, the live nginx on :80/:443,
the Grid app or its routes, user cookies or the user's VPN. The ordinary
download stays the default and stays byte-identical; this channel is a staging
opt-in with an automatic fallback.

This replaces the earlier catch-all experiment (bead prj-85e49ca5-y) with a
**read-only origin that has no path around the live nginx**: the review of that
experiment (bead prj-85e49ca5-z) found that a second public port proxying Grid
directly was a second entrance without parity. Here the only upstream is the
live nginx itself, every request is authorized there, and only one route and
two methods exist at all.

## Architecture

    client --:18443 (DNAT)--> [netns grid-bbr] nginx (TLS for geocrs.ru, BBR)
                                    |
                                    v  https://10.99.0.1:443, SNI/Host geocrs.ru
                              live nginx (host, cubic)
                                    |
                                    v  127.0.0.1:8000
                                  Grid (decides who may read)

* The client-facing socket is created **inside** the namespace, so it is the
  socket that gets BBR. Nothing outside the namespace changes: host CC stays
  cubic, host qdisc untouched, `ip_forward` untouched.
* The in-namespace nginx is not a proxy to Grid. Its only `proxy_pass` is the
  live nginx on this host, over TLS, with the live certificate verified
  (`proxy_ssl_verify on`, depth 5 — the live chain is leaf → YE1 → Root YE → X2
  → X1, so nginx's default depth of 1 cannot build it).
* Authorization, cookies, `Range`/`If-Range`/`ETag`/`Content-Range`,
  `Content-Length`, `Content-Disposition` and even the error body are produced
  by the live nginx and Grid; this origin passes them through untouched.

There is no relay and no second host port: a namespace cannot reach Grid on
127.0.0.1:8000, and it does not need to.

## What is exposed

| | |
|---|---|
| name | the same name (`geocrs.ru`), same certificate, another port |
| port | `PUBLIC_PORT` (default 18443), DNAT to the namespace |
| routes | exactly `GET`/`HEAD /api/workspace/files/<path>`; everything else 404 |
| methods | `GET`, `HEAD`; `OPTIONS` only as a CORS preflight; all others 405 |
| Origin | exact list (`CORS_ORIGINS`, default `https://geocrs.ru`); anything else 403, never `*` |
| bodies | no writes, no uploads; `client_max_body_size` matches the live vhost |

The checked `Origin` is not forwarded upstream (a read passes Grid's origin
guard anyway), so Grid's `--allowed-origin` list — which does not name this port
— stays exactly as it is and is not consulted for anything this origin carries.

## Measured basis (bead prj-85e49ca5-y, real Chrome 158, PC 5.42.35.184)

64 MiB per connection, RTT ~58 ms, per-socket `TCP_CONGESTION` only:

| branch | 1 connection | 4 connections (sum) |
|---|---|---|
| CUBIC, plain HTTP | 6.5 MB/s (median) | 11.4 MB/s |
| BBR, plain HTTP | **14.5 MB/s** (min 12.13 > max CUBIC 8.22) | 12.4 MB/s |
| CUBIC, TLS 1.3 + ALPN http/1.1 | 5.0 MB/s (median) | 10.8 MB/s |
| BBR, TLS 1.3 + ALPN http/1.1 | **14.1 MB/s** (min 13.35 > max CUBIC 8.25) | 11.7 MB/s |

The win is transport-level and survives TLS; parallel connections add nothing
once the single socket is on BBR. **No new A/B was run for this change** (the
task explicitly forbids repeating the synthetic measurement); the numbers above
are the basis, and they were taken through a render of the same transport.

## Invariants (checked by the tests)

* **Auth is the live app's.** Anonymous and forged-cookie downloads get the
  live app's own 401 and its body (`tests/live-auth.sh`, real live nginx).
* **No route, no privilege is added.** `/grid/`, `/login`, `/api/auth/*`,
  `/static/*` are 404 here and never reach the live nginx; POST/PUT/PATCH/
  DELETE and foreign Origins are refused before any proxy (the tests assert the
  authorizer saw none of them).
* **Bytes and resume.** Full body and both halves are byte-identical to the
  source (sha256), `206` carries the right `Content-Range`, `If-Range` match →
  `206`, stale → `200`, `HEAD` promises the same `Content-Length`/`ETag`.
* **CORS.** Exact origin echoed with credentials, `Content-Range`/`ETag`
  exposed, `Vary: Origin`, preflight answered locally without proxying.
* **Fallback.** If the origin's hop to the live nginx fails, the answer is a
  tagged `307` to `https://<name><uri>` (method and Range survive a 307), and
  the staging client shim additionally retries the original URL on a network
  error or `421/502/503/504`.
* **No live change.** The live nginx config bytes and the master start time are
  recorded before setup and compared by `verify.sh`/`verify-off.sh`.

## Known divergences (bounded, not hidden)

* **Client address in the live access log.** The live nginx is reached from the
  veth peer `10.99.0.2`, and Grid trusts `X-Forwarded-For` only from
  `127.0.0.1 --forwarded-allow-ips`, so downloads through this origin appear in
  the live log with `10.99.0.2`. Authorization does not depend on the address
  (session cookie) and login/rate-limited routes are not reachable here; the
  real address is still in `X-Real-IP` on the hop.
* **Origin list.** Grid's `--allowed-origin` does not include this port. That is
  inert here: only GET/HEAD of the download route is proxied, the run's origin
  is checked and stripped at this origin, and GET passes Grid's origin guard by
  design.

## Enable (deliberately manual, only in staging, only after review)

    deploy/bbr-ingress/setup.sh      # namespace, veth, DNAT, rendered config
    deploy/bbr-ingress/start.sh      # in-namespace nginx
    deploy/bbr-ingress/verify.sh     # BBR inside, cubic outside, live untouched

Then, on a staging page only, opt the download in with the shim:

    import { enable } from "/deploy/bbr-ingress/client/bbr-download.js";
    enable({ origin: "https://geocrs.ru:18443" });

`client/bbr-download.js` is not imported by any shipped page; the default
download is the one it was before. It routes only `GET`/`HEAD
/api/workspace/files/...` of the page's own host, asks for credentials (the
cookie is host-only, so it travels to the other port), and falls back to the
original URL on a transport failure — 401/403/404 are passed through, because
an access decision is not a transport failure.

`systemd/grid-bbr-download.service` has no `[Install]` on purpose: it can be
started by hand but not `enable`d by accident.

## Rollback (stateless, ordered)

    deploy/bbr-ingress/teardown.sh   # stop nginx, delete DNAT, veth, namespace
    deploy/bbr-ingress/verify-off.sh # port closed, host CC cubic, live untouched

Nothing is written outside `/run/bbr-ingress*` and the nft table `bbr-ingress`;
the live nginx, Grid and the host sysctls were never changed.

## Operational detail that matters

`TCP_CONGESTION` is inherited from the listening socket, so after a CC change
the listener must be re-created (full nginx restart, not reload).

## Tests

    # hermetic: throw-away namespace + a stub authorizer (cookie, ranges, ETag)
    deploy/bbr-ingress/tests/download-origin.sh

    # the real live nginx, anonymous read-only requests only
    deploy/bbr-ingress/tests/live-auth.sh

    # the staging client shim (no network)
    node --experimental-default-type=module --test tests/bbr_download_client.test.mjs

`download-origin.sh` builds a private CA and a stub authorizer that stands in
for the live nginx, and asserts BBR only inside the namespace, the full
method/path/Origin/CORS matrix, byte-identical full and ranged bodies, ETag and
`If-Range`, the 307 fallback, and a fully clean rollback. `live-auth.sh` points
the same origin at the real live nginx with the real certificate and sends only
anonymous GET/HEAD/POST-to-be-refused requests: it proves the authorization is
the live app's, that refusals never reach it, and that its config and master
process do not change.

## Legacy files (measurement rig, NOT deployable)

`nginx/ingress.conf.template`, `nginx/relay.conf.template` and
`tests/legacy-catchall-smoke.sh` are the earlier catch-all rig (namespace nginx →
relay → Grid 127.0.0.1:8000) used for the measurements above. They are kept for
the record, are **not used by `setup.sh`**, and the legacy smoke test no longer
runs against the current scripts (its catch-all route does not exist here); that design is a second entrance
without parity and must not be deployed.

## Client integration (bead prj-85e49ca5-12, staging, still off)

The channel is reached by the app's **own** downloader, not by a wrapper over
`fetch`:

* `web_chat/download_origin.py` — the administrator's value, `GRID_DOWNLOAD_ORIGIN`.
  Only a bare `https` origin is accepted (no path, query, credentials, other
  scheme); when it is set, and only then, `/files` carries
  `<meta name="grid-download-origin" content="…">`. Every other page, and
  `/files` itself without the variable, is byte-for-byte the page that shipped.
* `web_chat/js/files/download-origin.js` — reads that tag (never a URL, storage
  or a setting a sender could name), and maps **one** route
  (`/api/workspace/files/…`) from the page's own origin to it - and only to
  another **port of the page's own host** (`sameHost`). The session cookie is
  host-only, so a tag naming another host or a subdomain is ignored outright,
  not "corrected": the channel's design is *the same name, another port*.
* `web_chat/js/files/transfer.js` — `downloadFileResumable({ origin })`: the same
  path and query, `Range`/`If-Range` kept, `credentials: "include"`,
  `mode: "cors"`. A network error or `421/502/503/504` from the hop moves the
  *same request* to the standard origin and leaves the hop alone for the rest of
  that download; `401/403/404` is the app's answer about the file and is never
  moved. A body that stops mid-range now resumes at the **last byte written**
  (bead 11 found the old code aborted the whole file there).
* **Strict validators (bead 15).** A range is asked for only with a *strong*
  `ETag` (`"v1"`; `W/"v1"` is not an `If-Range` validator) and a known length.
  Every `206` must then carry a `Content-Range` naming exactly the requested
  start, end and total, and an `ETag` equal to the one that was sent; anything
  else is not written, the hop is dropped and the same range goes to the
  standard origin - a fallback is held to the same rule. An `ETag` that changed
  mid-download throws the bytes away once and re-reads the identity; a second
  change is a refusal. Without a strong validator the file is fetched in one
  full response (no `Range`), and a cut in it is a controlled refusal naming the
  byte where it stopped - two versions of one name are never glued.
* `web_chat/js/files/page.js` — the preview header's `Download` button for a
  media file (the original-file path) passes `origin: downloadOrigin()`. The
  player's own download button and the anchor download of ordinary files are
  deliberately untouched, so the feature is exactly one button.

Tests: `tests/web_chat_download_origin.test.mjs` (23/23 — the value, the same
host rule, the off mode, routed requests, fallback, the strong-`ETag` and
`Content-Range` rules, a cut body, a zero-byte range, the ETag restart,
abort) and `tests/test_web_download_origin.py` (24/24 — the value, the tag, the
page, and that the off page equals the shipped one).
`tests/web_chat_transfer.test.mjs` still passes 20/20. The step-by-step browser
pilot and its rollback are in [PILOT.md](PILOT.md).

`client/bbr-download.js` (the bead-11 `fetch` wrapper) is **superseded** by the
integration above and is kept only as that bead's artifact; nothing imports it.

## Not verified / blockers before any live opt-in

* Nothing is activated in live: `GRID_DOWNLOAD_ORIGIN` is set nowhere, no
  channel runs, and `/files` carries no tag.
* The integration was exercised against fake `fetch` in Node, not in a real
  browser with a signed-in session — [PILOT.md](PILOT.md) is that run, and the
  session it needs is the pilot's, not this repository's.
* No authenticated end-to-end measurement was made through this origin (it
  would need the user's cookie); the speed basis is the earlier measurement,
  and repeating the synthetic A/B was out of scope.
* Turning it on is a deployment decision: set `GRID_DOWNLOAD_ORIGIN` for the app
  instance that serves `/files`, with the channel's `CORS_ORIGINS` naming that
  page's exact origin. No nginx or Grid route changes.
