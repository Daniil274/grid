#!/usr/bin/env bash
# The read-only BBR origin in front of the REAL live nginx.
#
# The upstream here is the live nginx on this host (:443) with its real
# certificate for SERVER_NAME: this test proves that the authorization of the live
# app is what decides every download, that the origin has no way around it,
# and that the live side does not change.
#
# It sends only anonymous, read-only requests (no cookie at all): nothing is
# created, changed or deleted, no live config is touched, no live process is
# signalled. The throw-away namespace is the only thing that appears and goes.
# Run as root on the Grid host.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
PORT=${PORT:-18545}
NS=${NS:-grid-bbr-live-test}; HOST_VETH=${HOST_VETH:-gbl-host}; NS_VETH=${NS_VETH:-gbl-ns}
STATE=${STATE:-/run/bbr-ingress-live-test}; WORK=${WORK:-/tmp/bbr-ingress-live-test}
NODE_IP=${NODE_IP:-10.99.0.1}; NS_IP=${NS_IP:-10.99.0.2}
SERVER_NAME=${SERVER_NAME:-}
ORIGIN=${ORIGIN:-}
TLS_CERT=${TLS_CERT:-}
TLS_KEY=${TLS_KEY:-}
ACCESS_LOG=${ACCESS_LOG:-/var/log/nginx/access.log}
NFT=bbr-ingress-live-test
# Ранний отказ до trap/cleanup и любых действий: параметры живой инсталляции
# задаются снаружи и не имеют встроенного домена.
missing=()
[ -n "$SERVER_NAME" ] || missing+=("SERVER_NAME")
[ -n "$ORIGIN" ] || missing+=("ORIGIN")
[ -n "$TLS_CERT" ] || missing+=("TLS_CERT")
[ -n "$TLS_KEY" ] || missing+=("TLS_KEY")
if [ "${#missing[@]}" -ne 0 ]; then
  echo "live-auth: required and nonempty: ${missing[*]} (pass the installation settings via the environment)" >&2
  exit 1
fi
fail=0
ok(){ echo "PASS $*"; }
bad(){ echo "FAIL $*"; fail=1; }
cleanup(){
  NS=$NS HOST_VETH=$HOST_VETH NFT=$NFT STATE=$STATE "$HERE/teardown.sh" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
mkdir -p "$WORK"

TOKEN="bbr-live-probe-$$"
log_count(){ [ -r "$ACCESS_LOG" ] || { echo 0; return; }; grep -c -- "$1" "$ACCESS_LOG" 2>/dev/null || true; }

NS=$NS HOST_VETH=$HOST_VETH NS_VETH=$NS_VETH PUBLIC_PORT=$PORT STATE=$STATE NFT=$NFT \
  UPSTREAM="https://$NODE_IP:443" SERVER_NAME=$SERVER_NAME CORS_ORIGINS=$ORIGIN \
  TLS_CERT="$TLS_CERT" TLS_KEY="$TLS_KEY" SSL_VERIFY=on LIVE_CHECK=1 \
  "$HERE/setup.sh" >/dev/null
NS=$NS STATE=$STATE "$HERE/start.sh" >/dev/null
sleep 1

NS=$NS HOST_VETH=$HOST_VETH NS_IP=$NS_IP IFACE=${IFACE:-ens3} HOST_IP=$NODE_IP \
  PUBLIC_PORT=$PORT NFT=$NFT STATE=$STATE UPSTREAM="https://$NODE_IP:443" \
  SERVER_NAME=$SERVER_NAME LIVE_CHECK=1 "$HERE/verify.sh" | sed 's/^/  /' \
  && ok "verify.sh (live untouched, BBR only inside)" || bad "verify.sh"

C="curl -sS --http1.1 --resolve $SERVER_NAME:443:$NS_IP"
BASE="https://$SERVER_NAME"
before_all=$(log_count "$TOKEN")

# -- TLS: the real certificate and name, no -k ------------------------------
$C -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/$TOKEN" > "$WORK/code" 2>"$WORK/tls.err" \
  && ok "TLS verified against the real certificate" \
  || bad "TLS failed: $(head -1 "$WORK/tls.err")"
[ "$(cat "$WORK/code")" = 401 ] && ok "anonymous download -> 401 from the live app" || bad "anonymous download -> $(cat "$WORK/code")"
$C -o "$WORK/body" -w '%{http_code}' "$BASE/api/workspace/files/user/$TOKEN" > /dev/null
grep -qi 'not authenticated\|detail' "$WORK/body" && ok "the 401 body is the app's own" || bad "401 body was rewritten"
$C -H 'Cookie: grid_session=not-a-session' -o /dev/null -w '%{http_code}' \
  "$BASE/api/workspace/files/user/$TOKEN" > "$WORK/badcode"
[ "$(cat "$WORK/badcode")" = 401 ] && ok "a forged cookie -> 401" || bad "forged cookie -> $(cat "$WORK/badcode")"

# -- the live side saw exactly the reads, and nothing else ------------------
after_reads=$(log_count "$TOKEN")
[ "$((after_reads - before_all))" -eq 3 ] && ok "the live nginx handled all 3 anonymous reads" || bad "live saw $((after_reads - before_all)) reads, expected 3"

# -- the origin's own refusals never reach the live side --------------------
for path in /grid/ /login /api/auth/session /static/app.js; do
  code=$($C -o /dev/null -w '%{http_code}' "$BASE$path")
  [ "$code" = 404 ] && ok "$path -> 404 at the origin" || bad "$path -> $code"
done
for method in POST PUT DELETE; do
  code=$($C -X "$method" -d x -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/$TOKEN")
  [ "$code" = 405 ] && ok "$method -> 405 at the origin" || bad "$method -> $code"
done
code=$($C -H 'Origin: https://evil.example' -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/$TOKEN")
[ "$code" = 403 ] && ok "foreign Origin -> 403 at the origin" || bad "foreign Origin -> $code"
after_all=$(log_count "$TOKEN")
[ "$after_all" = "$after_reads" ] && ok "refusals never reached the live nginx" || bad "refusals reached the live nginx"

# -- an unknown name on this port is closed, not answered -------------------
curl -sS --http1.1 --max-time 5 --resolve other.test:443:$NS_IP "https://other.test/x" -o /dev/null 2>/dev/null \
  && bad "an unknown name was answered" || ok "an unknown name is refused"

# -- rollback, and the live side still as it was ----------------------------
NS=$NS HOST_VETH=$HOST_VETH PUBLIC_PORT=$PORT NFT=$NFT STATE=$STATE LIVE_CHECK=1 \
  "$HERE/teardown.sh" >/dev/null
NS=$NS HOST_VETH=$HOST_VETH PUBLIC_PORT=$PORT NFT=$NFT STATE=$STATE LIVE_CHECK=1 \
  "$HERE/verify-off.sh" | sed 's/^/  /' && ok "verify-off.sh (live config bytes and master unchanged)" || bad "verify-off.sh"

echo "---"
[ "$fail" = 0 ] && echo "live-auth: all checks passed" || echo "live-auth: FAILURES"
exit "$fail"
