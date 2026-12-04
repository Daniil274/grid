# Pilot: the speed origin on the files page's Download button

Staging only. **Nothing here activates anything on live**: the app's default is
the ordinary download, and the origin is off unless a deployment sets one. This
runbook is for the next agent; every step says what to look at before the next.

## What is already in place (and what it means)

The integration, as of this bead:

| Piece | Where | State |
|---|---|---|
| The origin itself (TLS, BBR, read-only, live nginx as its only upstream) | `deploy/bbr-ingress/` | built and tested (`tests/download-origin.sh` 51/51, `tests/live-auth.sh` 18/18) |
| The administrator's value | `GRID_DOWNLOAD_ORIGIN` env → `<meta name="grid-download-origin">` in `/files` only (`web_chat/download_origin.py`) | off when unset; unset everywhere today |
| Reading it in the page | `web_chat/js/files/download-origin.js` | accepts a bare `https` origin only, and only from the tag |
| Routing one route | `web_chat/js/files/transfer.js` (`origin` option) | same path+query, `Range`/`If-Range` kept, `credentials: "include"`, `mode: "cors"` |
| The button | `web_chat/js/files/page.js`, preview header `Download` for **media** files | passes `origin: downloadOrigin()`; the player's own button and the anchor download of ordinary files are deliberately untouched |
| Fallback | `transfer.js` | network error, 421/502/503/504 → the same request on the standard origin; 401/403/404 are the app's answer and are never moved |
| Resume of a cut body | `transfer.js` | a body that stops mid-range resumes at the **last byte written**, not at the range's start (bead 11's finding) |

Proven by tests, not by a browser: `tests/web_chat_download_origin.test.mjs`
(13/13), `tests/test_web_download_origin.py` (24/24), and the pre-existing
`tests/web_chat_transfer.test.mjs` (20/20) for the ordinary downloader. A real
browser is the point of the pilot: the shim was proven against real Chromium in
bead 11, this integration has not been.

## Rules for the pilot

- Do not restart, reload or edit live nginx, Grid or the live unit; do not edit
  any host-wide sysctl, route or firewall rule. The channel is a namespace.
- Do not measure a new A/B (bead 10 forbids repeating the synthetic benchmark).
  The pilot asks one question: **does the real button deliver the real bytes
  through the channel, keep the right bytes, and fall back cleanly?**
- Use an isolated test account and a synthetic file. Never extract cookies,
  never publish the original, never touch someone else's files.
- `git status` before and after: the only new paths may be ours
  (`deploy/bbr-ingress/`, `web_chat/download_origin.py`,
  `web_chat/js/files/download-origin.js`, the two new tests).

## Step 0 — baseline (before anything)

```bash
cd /user/grid
git status --porcelain          # record it; do not add to it
sysctl -n net.ipv4.tcp_congestion_control    # expect cubic
systemctl is-active nginx && ss -ltn | grep -q ':443 ' && sha256sum -c <(...)  # live up
ip netns list                   # expect no grid-bbr
```

## Step 1 — bring up the channel (no live change)

```bash
cd /user/grid/deploy/bbr-ingress
# defaults are the production ones; override only what the host needs
sudo IFACE=ens3 CORS_ORIGINS="https://geocrs.ru https://geocrs.ru:19443" ./setup.sh
sudo ./start.sh
sudo ./verify.sh                # every line PASS, live nginx untouched
```

`CORS_ORIGINS` must list the exact origin the pilot page is served from (the
real page origin *and* the isolated one). The template refuses anything but an
exact `scheme://host[:port]`.

Check the channel answers and that authorization is still live nginx's:

```bash
# anonymous: the app's own 401, not a proxy error
curl -sS --resolve geocrs.ru:18443:10.99.0.2 -o /dev/null -w '%{http_code}\n' \
  'https://geocrs.ru:18443/api/workspace/files/whatever.mov'
# expect 401
curl -sS --resolve geocrs.ru:18443:10.99.0.2 -o /dev/null -w '%{http_code}\n' \
  'https://geocrs.ru:18443/api/workspace/tree?path=/'
# expect 404 (not this origin's route)
```

## Step 2 — the client half, without touching the live app

The page must carry the tag, and the tag is written only by the server from
`GRID_DOWNLOAD_ORIGIN`. Two ways, in order of preference:

**2a (isolated page, bead 11's rig — recommended).** Serve a tiny harness on
`https://geocrs.ru:19443` (TLS with the real certificate, Chromium
`--host-resolver-rules="MAP geocrs.ru 10.99.0.2"`), whose `<head>` contains

```html
<meta name="grid-download-origin" content="https://geocrs.ru:18443">
```

and which imports the **real** client files (copies are fine, edits are not):

```html
<script type="module">
  import { downloadFileResumable } from "/static/js/files/transfer.js";
  import { downloadOrigin } from "/static/js/files/download-origin.js";
  // what page.js does on the Download button of a media file:
  await downloadFileResumable({
    url: "/api/workspace/files/<your synthetic .mov>?context=<test chat>",
    name: "pilot.mov",
    origin: downloadOrigin(),
  });
</script>
```

`showSaveFilePicker` may be replaced by a stub that records the bytes (as in
bead 11); everything else must be the shipped code. Log in as the test account
first so the `grid_session` cookie goes to `:18443` (same name, any port).

**2b (a staged app instance).** Run a *second* Grid process on a spare port
with `GRID_DOWNLOAD_ORIGIN=https://geocrs.ru:18443`, in front of it a stub
nginx on `:19443` with the real certificate, and the same Chromium mapping.
Do not restart the live process; do not share a writable database with it.

## Step 3 — what to record (evidence)

For the one download of the synthetic file:

1. **Route used.** DevTools → Network: the `HEAD` and every `Range` request must
   be to `https://geocrs.ru:18443/...` with the same path and query as the page
   URL, status `206`, `If-Range` on every range after the first. If the very
   first request already went to the page's own origin, the tag or the value is
   wrong — stop and check `document.querySelector('meta[name="grid-download-origin"]')`.
2. **The bytes.** `sha256sum` of what was written == `sha256sum` of the source
   file. This is the only proof that matters.
3. **Ranges on our side.** `tail -n 50 /run/bbr-ingress/ingress-access.log`:
   the GETs with `206`, and the preflights answered locally (`OPTIONS 204`,
   never proxied).
4. **Authorization is unchanged.** With the session cookie removed (or a fake
   one), the same download must answer `401` with the app's own body — from the
   live nginx, through the channel.
5. **Fallback.** `sudo ./stop.sh` (channel down, cookie still valid), click
   Download again: the file must still arrive complete and identical, through
   `https://geocrs.ru` (DevTools shows the fallback requests on the page's
   origin). Then `sudo ./start.sh` again.
6. **Off means off.** Load the page without the tag (the shipped `/files`):
   no request may reach `:18443` at all.
7. **The validator is real.** The tag's host must be the page's own host
   (another port only); DevTools must show a **strong** `ETag` (no `W/` in the
   `HEAD` answer), and every `206` a `Content-Range: bytes <requested
   start>-<requested end>/<total>` matching the `Range` that was sent. If the
   page is served from another host than the channel, no request may go to
   `:18443` - the client ignores such a tag on purpose.

Optional, if the deployment has one: a network hiccup during a range. The
download must continue from the last written byte (`bytes=<written>-…`), and
`writable.abort` must not be called. If the app answers a weak `ETag`
(`W/...`) instead, the download must be exactly one `GET` without `Range`, and a
cut in it must end in an error naming the byte where it stopped - never a
resume, because two versions must not be glued together.

## Step 4 — verdict

- **Go on, if** all of 3.1–3.7 hold and the speed is not worse than the
  ordinary origin on the same file (one informal comparison, not a benchmark).
- **No-go, if** any byte differs, any request bypasses the app's authorization,
  the fallback needs a reload, or the ordinary page changes in any way.
- Either way, write what you saw into the bead. Do not activate live from this
  pilot: activation is a deployment decision (set `GRID_DOWNLOAD_ORIGIN` for the
  live app, `nginx` config untouched), and the bead that asked for this pilot
  says the decision is recorded, not taken here.

## Step 5 — rollback (always)

```bash
cd /user/grid/deploy/bbr-ingress
sudo ./stop.sh
sudo ./teardown.sh              # namespace, veth, nft table, FORWARD rules, state
sudo ./verify-off.sh            # every line PASS; live baseline unchanged
```

Then: delete the harness/temp pages and the synthetic file, kill any process the
pilot started, `git status` must match Step 0 plus our own paths, and
`sysctl -n net.ipv4.tcp_congestion_control` must be `cubic` again with
`systemctl is-active nginx` still `active`.

## Known limits of this pilot

- The full application is still not activated anywhere: enabling it is one env
  variable on a deployed instance, and no such change is part of this bead.
- The ordinary-file download (the table's anchor download, `page.js:1054`) and
  the player's own download button do not use this channel by design; the pilot
  covers the preview header's Download button for a media file, which is the
  original-file path bead 11 identified as reachable.
- No end-to-end speed claim is made. If the pilot sees a repeatable win, that is
  a data point for the activation decision, not a measurement this bead owns.
