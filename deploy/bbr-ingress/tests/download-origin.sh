#!/usr/bin/env bash
# Self-contained test of the read-only BBR download origin.
#
# Builds a throw-away namespace and a stub authorizer (a stand-in for the live
# nginx: it needs a session cookie, serves bytes with Range/If-Range/ETag and
# records every request it sees), then checks:
#   1. BBR on the client-facing socket inside the namespace, cubic outside
#   2. the only served route is GET/HEAD /api/workspace/files/... (every other
#      path 404, every other method 405, nothing reaches the authorizer)
#   3. access decisions come from the upstream: no/bad cookie -> 401, passed
#      through with its body; Host/X-Forwarded-Proto reach it unchanged
#   4. bytes and resume: 200, strong ETag, 206 + Content-Range, If-Range
#      match -> 206, stale -> 200, sha256 of the full body and both halves
#   5. strict CORS: the exact origin is echoed with credentials, a foreign
#      origin is refused before any proxying, preflight is local, never "*"
#   6. a dead upstream -> 307 back to the ordinary origin, tagged
#   7. rollback leaves nothing behind and the host is still cubic
#
# Nothing here touches the live nginx, Grid, :80/:443 or a host-wide sysctl.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
PORT=${PORT:-18543}
STUB_PORT=${STUB_PORT:-18143}
SIZE=${SIZE:-8388608}
NS=${NS:-grid-bbr-dl-test}; HOST_VETH=${HOST_VETH:-gbdl-host}; NS_VETH=${NS_VETH:-gbdl-ns}
STATE=${STATE:-/run/bbr-ingress-dl-test}; WORK=${WORK:-/tmp/bbr-ingress-dl-test}
NODE_IP=${NODE_IP:-10.99.0.1}; NS_IP=${NS_IP:-10.99.0.2}
SERVER_NAME=${SERVER_NAME:-bbr.test}
ORIGIN=${ORIGIN:-https://bbr.test}
COOKIE=${COOKIE:-s3cret}
HOST_CC_EXPECTED=${HOST_CC_EXPECTED:-cubic}
fail=0
ok(){ echo "PASS $*"; }
bad(){ echo "FAIL $*"; fail=1; }
contains(){ grep -qiE "$2" "$1" && ok "$3" || bad "$3"; }
absent(){ grep -qiE "$2" "$1" && bad "$3" || ok "$3"; }
cleanup(){
  NS=$NS HOST_VETH=$HOST_VETH NFT=$NFT STATE=$STATE "$HERE/teardown.sh" >/dev/null 2>&1 || true
  [ -n "${STUB_PID:-}" ] && kill "$STUB_PID" 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT
mkdir -p "$WORK"
NFT=bbr-ingress-dl-test

# -- a private CA, so the ingress's upstream verification is real ------------
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=BBR test CA" \
  -keyout "$WORK/ca.key" -out "$WORK/ca.pem" >/dev/null 2>&1
openssl req -newkey rsa:2048 -nodes -subj "/CN=$SERVER_NAME" \
  -keyout "$WORK/srv.key" -out "$WORK/srv.csr" >/dev/null 2>&1
printf 'subjectAltName=DNS:%s\n' "$SERVER_NAME" > "$WORK/srv.ext"
openssl x509 -req -in "$WORK/srv.csr" -CA "$WORK/ca.pem" -CAkey "$WORK/ca.key" \
  -CAcreateserial -days 2 -extfile "$WORK/srv.ext" -out "$WORK/srv.pem" >/dev/null 2>&1
cat "$WORK/srv.pem" "$WORK/ca.pem" > "$WORK/srv-chain.pem"

head -c "$SIZE" /dev/urandom > "$WORK/obj.bin"
sha256sum "$WORK/obj.bin" | cut -d' ' -f1 > "$WORK/sha.full"
head -c $((SIZE/2)) "$WORK/obj.bin" | sha256sum | cut -d' ' -f1 > "$WORK/sha.h1"
tail -c $((SIZE/2)) "$WORK/obj.bin" | sha256sum | cut -d' ' -f1 > "$WORK/sha.h2"

# -- the stub authorizer (stand-in for the live nginx) -----------------------
cat > "$WORK/stub.py" <<'PY'
import http.server, json, os, ssl, sys
data_path, cert, key, bind_host, port, log_path, cookie = sys.argv[1:8]
DATA = open(data_path, 'rb').read()
TOTAL = len(DATA)
ETAG = '"stub-%d"' % TOTAL

class H(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    def log_message(self, *a): pass
    def record(self):
        with open(log_path, 'a') as fh:
            fh.write(json.dumps({
                'method': self.command,
                'path': self.path,
                'host': self.headers.get('Host'),
                'proto': self.headers.get('X-Forwarded-Proto'),
                'real': self.headers.get('X-Real-IP'),
                'xff': self.headers.get('X-Forwarded-For'),
                'origin': self.headers.get('Origin'),
                'cookie': bool(self.headers.get('Cookie')),
                'range': self.headers.get('Range'),
            }) + '\n')
    def do_HEAD(self): self.answer(False)
    def do_GET(self): self.answer(True)
    def do_POST(self): self.record(); self.refuse(405)
    def do_PUT(self): self.record(); self.refuse(405)
    def do_DELETE(self): self.record(); self.refuse(405)
    def refuse(self, code):
        body = b'{"detail":"not here"}'
        self.send_response(code); self.send_header('Content-Length', str(len(body)))
        self.send_header('Content-Type', 'application/json'); self.end_headers()
        self.wfile.write(body)
    def answer(self, send):
        self.record()
        if ('grid_session=' + cookie) not in (self.headers.get('Cookie') or ''):
            body = b'{"detail":"Not authenticated"}'
            self.send_response(401); self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store'); self.end_headers()
            if send: self.wfile.write(body)
            return
        rng = self.headers.get('Range'); ifr = self.headers.get('If-Range')
        start, end, code = 0, TOTAL - 1, 200
        if rng and rng.startswith('bytes=') and not (ifr and ifr.strip() != ETAG):
            a, _, b = rng[6:].partition('-')
            try:
                start = TOTAL - int(b) if a == '' else int(a)
                end = TOTAL - 1 if b == '' else min(int(b), TOTAL - 1)
                code = 206
            except Exception:
                code = 416
        if code == 416:
            self.send_response(416); self.send_header('Content-Range', 'bytes */%d' % TOTAL)
            self.send_header('Content-Length', '0'); self.end_headers(); return
        chunk = DATA[start:end + 1]
        self.send_response(code)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('ETag', ETAG)
        self.send_header('Content-Disposition', 'attachment; filename*=UTF-8\'\'obj.bin')
        if code == 206: self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, TOTAL))
        self.send_header('Content-Length', str(len(chunk))); self.end_headers()
        if send:
            try: self.wfile.write(chunk)
            except Exception: pass

srv = http.server.ThreadingHTTPServer((bind_host, int(port)), H)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(cert, key)
srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
srv.serve_forever()
PY

# -- build the ingress --------------------------------------------------------
export HOST_IP=$NODE_IP NS_IP=$NS_IP
NS=$NS HOST_VETH=$HOST_VETH NS_VETH=$NS_VETH PUBLIC_PORT=$PORT STATE=$STATE \
  NFT=$NFT UPSTREAM="https://$NODE_IP:$STUB_PORT" SERVER_NAME=$SERVER_NAME \
  CORS_ORIGINS=$ORIGIN TLS_CERT="$WORK/srv-chain.pem" TLS_KEY="$WORK/srv.key" \
  SSL_TRUST="$WORK/ca.pem" SSL_VERIFY=on LIVE_CHECK=0 HOST_CC_EXPECTED=$HOST_CC_EXPECTED \
  "$HERE/setup.sh"

# the stub binds the host end of the veth, as the live nginx does on :443
python3 "$WORK/stub.py" "$WORK/obj.bin" "$WORK/srv-chain.pem" "$WORK/srv.key" "$NODE_IP" "$STUB_PORT" "$WORK/requests.jsonl" "$COOKIE" >/dev/null 2>&1 &
STUB_PID=$!
sleep 1

NS=$NS STATE=$STATE "$HERE/start.sh" >/dev/null
sleep 1

NS=$NS HOST_VETH=$HOST_VETH NS_IP=$NS_IP IFACE=${IFACE:-ens3} HOST_IP=$NODE_IP \
  PUBLIC_PORT=$PORT NFT=$NFT STATE=$STATE UPSTREAM="https://$NODE_IP:$STUB_PORT" \
  SERVER_NAME=$SERVER_NAME LIVE_CHECK=0 HOST_CC_EXPECTED=$HOST_CC_EXPECTED \
  "$HERE/verify.sh" | sed 's/^/  /' && ok "verify.sh" || bad "verify.sh"

C="curl -sS --http1.1 --cacert $WORK/ca.pem --resolve $SERVER_NAME:443:$NS_IP"
AUTH=(-H "Cookie: grid_session=$COOKIE")
BASE="https://$SERVER_NAME"
seen() { wc -l < "$WORK/requests.jsonl" 2>/dev/null | tr -d ' ' || echo 0; }
stub_saw() { grep -qE "$1" "$WORK/requests.jsonl" 2>/dev/null; }

# -- 1. bytes ---------------------------------------------------------------
$C "${AUTH[@]}" -o "$WORK/full.bin" "$BASE/api/workspace/files/user/obj.bin"
[ "$(sha256sum "$WORK/full.bin" | cut -d' ' -f1)" = "$(cat "$WORK/sha.full")" ] && ok "full body byte-identical" || bad "full body differs"
$C "${AUTH[@]}" -r 0-$((SIZE/2-1)) -o "$WORK/p1.bin" "$BASE/api/workspace/files/user/obj.bin"
$C "${AUTH[@]}" -r $((SIZE/2))- -o "$WORK/p2.bin" "$BASE/api/workspace/files/user/obj.bin"
[ "$(sha256sum "$WORK/p1.bin" | cut -d' ' -f1)" = "$(cat "$WORK/sha.h1")" ] && ok "range 1 byte-identical" || bad "range 1 differs"
[ "$(sha256sum "$WORK/p2.bin" | cut -d' ' -f1)" = "$(cat "$WORK/sha.h2")" ] && ok "range 2 byte-identical" || bad "range 2 differs"

# -- 2. HEAD / ETag / If-Range ---------------------------------------------
$C "${AUTH[@]}" -I "$BASE/api/workspace/files/user/obj.bin" > "$WORK/head.txt"
contains "$WORK/head.txt" "Content-Length: $SIZE" "HEAD announces the full length"
contains "$WORK/head.txt" 'ETag: "stub-' "HEAD exposes the strong ETag"
contains "$WORK/head.txt" "Accept-Ranges: bytes" "HEAD says Range is accepted"
$C "${AUTH[@]}" -D "$WORK/h0" -o /dev/null -r 0-0 "$BASE/api/workspace/files/user/obj.bin"
contains "$WORK/h0" "Content-Range: bytes 0-0/$SIZE" "Content-Range on 0-0"
ETAG=$(awk -F': ' 'tolower($1)=="etag"{v=$2} END{gsub(/[^ -~]/,"",v); print v}' "$WORK/h0")
$C "${AUTH[@]}" -D "$WORK/h1" -o /dev/null -r 0-99 -H "If-Range: $ETAG" "$BASE/api/workspace/files/user/obj.bin"
contains "$WORK/h1" '^HTTP/1.1 206' "If-Range match -> 206"
contains "$WORK/h1" 'Content-Range: bytes 0-99/' "Content-Range on the matched range"
$C "${AUTH[@]}" -D "$WORK/h2" -o /dev/null -r 0-99 -H 'If-Range: "stale"' "$BASE/api/workspace/files/user/obj.bin"
contains "$WORK/h2" '^HTTP/1.1 200' "If-Range mismatch -> 200"

# -- 3. what the authorizer saw (parity of the upstream request) ------------
stub_saw '"host": "bbr.test"' && ok "upstream saw the plain Host name" || bad "upstream Host wrong"
stub_saw '"proto": "https"' && ok "upstream saw X-Forwarded-Proto https" || bad "X-Forwarded-Proto missing"
stub_saw '"origin": null' && ok "the checked Origin is not forwarded" || bad "Origin leaked to the authorizer"
stub_saw '"range": "bytes=0-99"' && ok "Range reached the authorizer unchanged" || bad "Range not forwarded"

# -- 4. access decisions come from upstream ---------------------------------
$C -o "$WORK/na.bin" -w '%{http_code}' "$BASE/api/workspace/files/user/obj.bin" > "$WORK/na.code"
[ "$(cat "$WORK/na.code")" = 401 ] && ok "no cookie -> 401 from the authorizer" || bad "no cookie not 401 ($(cat "$WORK/na.code"))"
grep -q 'Not authenticated' "$WORK/na.bin" && ok "the 401 body is the authorizer's" || bad "401 body was rewritten"
$C -H 'Cookie: grid_session=wrong' -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/obj.bin" > "$WORK/wa.code"
[ "$(cat "$WORK/wa.code")" = 401 ] && ok "wrong cookie -> 401" || bad "wrong cookie not 401"

# -- 5. nothing but the download route, nothing but GET/HEAD ---------------
before=$(seen)
for path in /grid/ /login /api/auth/session /api/workspace/files "/api/workspace/files/../etc/passwd" /static/app.js; do
  code=$($C "${AUTH[@]}" -o /dev/null -w '%{http_code}' "$BASE$path")
  case "$path" in
    *..*) [ "$code" = 400 ] || [ "$code" = 404 ] && ok "traversal $path -> $code" || bad "traversal $path -> $code";;
    *) [ "$code" = 404 ] && ok "$path -> 404" || bad "$path -> $code";;
  esac
done
[ "$(seen)" = "$before" ] && ok "no off-route request reached the authorizer" || bad "an off-route request was proxied"

for method in POST PUT PATCH DELETE; do
  code=$($C "${AUTH[@]}" -X "$method" -d 'x' -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/obj.bin")
  [ "$code" = 405 ] && ok "$method -> 405" || bad "$method -> $code"
done
stub_saw '"method": "POST"' && bad "a POST reached the authorizer" || ok "no write method reached the authorizer"

# -- 6. strict CORS ---------------------------------------------------------
$C "${AUTH[@]}" -H "Origin: $ORIGIN" -D "$WORK/c1" -o /dev/null "$BASE/api/workspace/files/user/obj.bin"
contains "$WORK/c1" "Access-Control-Allow-Origin: $ORIGIN" "allowed Origin is echoed"
contains "$WORK/c1" "Access-Control-Allow-Credentials: true" "credentials are allowed for that Origin"
contains "$WORK/c1" "Access-Control-Expose-Headers:.*Content-Range" "Content-Range is exposed"
contains "$WORK/c1" "Vary: Origin" "Vary: Origin present"
$C "${AUTH[@]}" -D "$WORK/c0" -o /dev/null "$BASE/api/workspace/files/user/obj.bin"
absent "$WORK/c0" "Access-Control-Allow-Origin" "no CORS header without an Origin"
before=$(seen)
code=$($C "${AUTH[@]}" -H 'Origin: https://evil.example' -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/obj.bin")
[ "$code" = 403 ] && ok "foreign Origin -> 403" || bad "foreign Origin -> $code"
[ "$(seen)" = "$before" ] && ok "foreign Origin never reached the authorizer" || bad "foreign Origin was proxied"
$C "${AUTH[@]}" -H "Origin: $ORIGIN" -X OPTIONS \
  -H 'Access-Control-Request-Method: GET' -H 'Access-Control-Request-Headers: Range' \
  -D "$WORK/c2" -o /dev/null "$BASE/api/workspace/files/user/obj.bin"
contains "$WORK/c2" '^HTTP/1.1 204' "preflight answered locally"
contains "$WORK/c2" "Access-Control-Allow-Methods: GET, HEAD" "preflight allows GET/HEAD only"
contains "$WORK/c2" "Access-Control-Allow-Headers: Range, If-Range" "preflight allows Range/If-Range"
code=$($C -H "Origin: $ORIGIN" -X OPTIONS -H 'Access-Control-Request-Method: POST' -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/obj.bin")
[ "$code" = 405 ] && ok "preflight from a write method -> 405" || bad "preflight POST -> $code"
code=$($C -H 'Origin: https://evil.example' -X OPTIONS -H 'Access-Control-Request-Method: GET' -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/obj.bin")
[ "$code" = 403 ] && ok "preflight from a foreign origin -> 403" || bad "preflight foreign -> $code"
code=$($C -X OPTIONS -o /dev/null -w '%{http_code}' "$BASE/api/workspace/files/user/obj.bin")
[ "$code" = 405 ] && ok "a plain OPTIONS (not a preflight) -> 405" || bad "plain OPTIONS -> $code"
absent "$WORK/c2" "Access-Control-Allow-Origin: \*" "never a wildcard origin"

# -- 7. BBR only inside the namespace --------------------------------------
$C "${AUTH[@]}" --limit-rate 4M -o /dev/null "$BASE/api/workspace/files/user/obj.bin" &
DL_PID=$!
sleep 1
ip netns exec "$NS" ss -tin state established '( sport = :443 )' 2>/dev/null | grep -q bbr \
  && ok "client-facing socket inside the namespace uses bbr" || bad "client-facing socket is not bbr"
wait "$DL_PID" || true
[ "$(sysctl -n net.ipv4.tcp_congestion_control)" = "$HOST_CC_EXPECTED" ] && ok "host CC untouched ($HOST_CC_EXPECTED)" || bad "host CC changed"
ip netns exec "$NS" curl -s -m 2 --max-time 2 "http://$NODE_IP:8000/" >/dev/null 2>&1 \
  && bad "the namespace can reach Grid directly" || ok "the namespace has no path to Grid"

# -- 8. dead upstream -> 307 back to the ordinary origin -------------------
kill "$STUB_PID" 2>/dev/null || true; wait "$STUB_PID" 2>/dev/null || true; STUB_PID=
$C "${AUTH[@]}" -r 0-99 -D "$WORK/f1" -o /dev/null "$BASE/api/workspace/files/user/obj.bin?context=abc"
contains "$WORK/f1" '^HTTP/1.1 307' "dead upstream -> 307 fallback"
contains "$WORK/f1" "Location: https://$SERVER_NAME/api/workspace/files/user/obj.bin\\?context=abc" "fallback points at the ordinary origin, query kept"
contains "$WORK/f1" "X-BBR-Fallback: live" "fallback is tagged"

# -- 9. rollback ------------------------------------------------------------
NS=$NS HOST_VETH=$HOST_VETH PUBLIC_PORT=$PORT NFT=$NFT STATE=$STATE LIVE_CHECK=0 HOST_CC_EXPECTED=$HOST_CC_EXPECTED "$HERE/teardown.sh" >/dev/null
NS=$NS HOST_VETH=$HOST_VETH PUBLIC_PORT=$PORT NFT=$NFT STATE=$STATE LIVE_CHECK=0 HOST_CC_EXPECTED=$HOST_CC_EXPECTED "$HERE/verify-off.sh" | sed 's/^/  /' && ok "verify-off.sh" || bad "verify-off.sh"

echo "---"
[ "$fail" = 0 ] && echo "download-origin: all checks passed" || echo "download-origin: FAILURES"
exit "$fail"
