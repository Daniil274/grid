# Pilot: BBR origin for the files page Download button

Staging only. The app's default download and the live origin are untouched; the
channel is a network namespace and is off unless a deployment sets it up.
Docs: [English](../../docs/en/maintenance.md#optional-bbr-download-origin) ·
[Русский](../../docs/ru/maintenance.md#опциональный-bbr-origin-загрузок) ·
[简体中文](../../docs/zh-CN/maintenance.md)

## Rules

- Do not restart, reload or edit live nginx, Grid or the live unit; do not edit
  host-wide sysctls, routes or firewall rules.
- Do not run a new synthetic A/B benchmark. The pilot asks one question: does the
  real button deliver the real bytes through the channel, keep them identical,
  and fall back cleanly?
- Use an isolated test account and a synthetic file. Never extract cookies,
  publish the original, or touch someone else's files.
- `git status` before and after: only pilot paths may be added.

## Step 0 — baseline

```bash
git status --porcelain
sysctl -n net.ipv4.tcp_congestion_control     # expect cubic
systemctl is-active nginx && ss -ltn | grep -q ':443 '
ip netns list                                # expect no grid-bbr
```

## Step 1 — bring up the channel

Required installation values (`SERVER_NAME`, `CORS_ORIGINS`, `TLS_CERT`,
`TLS_KEY`) are passed from outside; there are no defaults and `setup.sh`
refuses early without them, creating nothing.

```bash
cd deploy/bbr-ingress
sudo SERVER_NAME=grid.test \
  CORS_ORIGINS="https://grid.test https://grid.test:19443" \
  TLS_CERT=/etc/ssl/grid.test/fullchain.pem \
  TLS_KEY=/etc/ssl/grid.test/privkey.pem \
  IFACE=ens3 ./setup.sh
sudo ./start.sh
sudo ./verify.sh                # every line PASS, live nginx untouched
```

Checks without sign-in: anonymous file request -> the app's own 401; another
path (`/api/workspace/tree?path=/`) -> 404 from this origin.

## Step 2 — client half on staging

Preferred: an isolated test page on another port with the real certificate,
Chromium `--host-resolver-rules="MAP grid.test 10.99.0.2"`, a
`<meta name="grid-download-origin" content="https://grid.test:18443">` tag and
the shipped `transfer.js` + `download-origin.js`, calling the same code path as
the preview Download button. Alternative: a second Grid instance with
`GRID_DOWNLOAD_ORIGIN=https://grid.test:18443` behind a stub nginx; do not
restart the live process or share a writable database with it.

## Step 3 — record evidence

For one download of the synthetic file:

1. **Route**: `HEAD` and every `Range` request go to `https://grid.test:18443/...`
   with the same path and query, status `206`, `If-Range` after the first range.
2. **Bytes**: `sha256sum` of the saved file equals the source file.
3. **Server side**: `/run/bbr-ingress/ingress-access.log` shows `206` GETs and
   local `OPTIONS 204` preflights (never proxied).
4. **Auth unchanged**: without the session cookie the same URL returns the live
   app's 401 body, not a proxy error.
5. **Fallback**: `sudo ./stop.sh` (cookie still valid), click Download again:
   the file arrives complete and identical from the page's own origin; then
   `sudo ./start.sh`.
6. **Off means off**: without the meta tag no request reaches `:18443`.
7. **Validator**: the tag host equals the page host (another port only); a
   strong `ETag` (no `W/`), and each `206` `Content-Range` matches the request.

## Step 4 — verdict

Go only if 1–7 hold and speed is not worse than the ordinary origin in one
informal comparison. No-go if any byte differs, any request bypasses the app's
authorization, fallback needs a reload, or the ordinary page changes. Record
the result in the bead; activation is a separate deployment decision
(`GRID_DOWNLOAD_ORIGIN`), not taken by this pilot.

## Step 5 — rollback (always)

```bash
sudo ./stop.sh
sudo ./teardown.sh          # namespace, veth, nft table, FORWARD rules, state
sudo ./verify-off.sh        # every line PASS; live baseline unchanged
```

Remove the harness/temp pages and synthetic file, kill any pilot processes;
`git status` returns to Step 0 plus pilot paths; host CC is `cubic` and nginx is
still active. Limits: only the preview header Download button for media files
uses the channel; the table anchor download and the player's own button do not.
