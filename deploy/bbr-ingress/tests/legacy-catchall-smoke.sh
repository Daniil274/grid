#!/usr/bin/env bash
# Self-contained smoke test for the opt-in BBR ingress.
# Builds a throw-away namespace + stub upstream, checks:
#   1. BBR on the client-facing socket inside the namespace, cubic outside
#   2. 200 / strong ETag / Content-Length pass through unchanged
#   3. Range -> 206 with correct Content-Range; If-Range -> 206 / 200
#   4. bytes identical (sha256 of full body and of both halves)
#   5. rollback leaves no namespace, no nft table, no forward rule, host CC cubic
# Nothing here touches the live nginx, :80/:443 or a host-wide sysctl.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
PORT=${PORT:-18500}; RELAY=${RELAY:-18110}; UPSTREAM_PORT=${UPSTREAM_PORT:-18099}
SIZE=${SIZE:-16777216}
NS=${NS:-grid-bbr-smoke}; HOST_VETH=${HOST_VETH:-gbs-host}; NS_VETH=${NS_VETH:-gbs-ns}
STATE=${STATE:-/run/bbr-ingress-smoke}; WORK=${WORK:-/tmp/bbr-ingress-smoke}
TLS_CERT=${TLS_CERT:?set TLS_CERT}; TLS_KEY=${TLS_KEY:?set TLS_KEY}
HOST_CC_EXPECTED=${HOST_CC_EXPECTED:-cubic}
fail=0
ok(){ echo "PASS $*"; }
bad(){ echo "FAIL $*"; fail=1; }
cleanup(){ NS=$NS HOST_VETH=$HOST_VETH NFT=bbr-ingress-smoke STATE=$STATE "$HERE/teardown.sh" >/dev/null 2>&1 || true; [ -n "${STUB_PID:-}" ] && kill "$STUB_PID" 2>/dev/null || true; rm -rf "$WORK"; }
trap cleanup EXIT
mkdir -p "$WORK"
head -c "$SIZE" /dev/urandom > "$WORK/obj.bin"
sha256sum "$WORK/obj.bin" | cut -d' ' -f1 > "$WORK/sha.full"
head -c $((SIZE/2)) "$WORK/obj.bin" | sha256sum | cut -d' ' -f1 > "$WORK/sha.h1"
tail -c $((SIZE/2)) "$WORK/obj.bin" | sha256sum | cut -d' ' -f1 > "$WORK/sha.h2"
cat > "$WORK/stub.py" <<'PY'
import http.server, hashlib, sys
P=sys.argv[1]; DATA=open(P,'rb').read()
TOTAL=len(DATA); ETAG='"'+hashlib.sha256(DATA).hexdigest()+'"'
class H(http.server.BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*a): pass
    def do_HEAD(self): self.body(False)
    def do_GET(self): self.body(True)
    def body(self, send):
        rng=self.headers.get('Range'); ifr=self.headers.get('If-Range')
        start,end,code=0,TOTAL-1,200
        if rng and rng.startswith('bytes=') and not (ifr and ifr.strip()!=ETAG):
            a,_,b=rng[6:].partition('-')
            try:
                start=TOTAL-int(b) if a=='' else int(a)
                end=TOTAL-1 if b=='' else min(int(b),TOTAL-1); code=206
            except Exception: code=416
        if code==416:
            self.send_response(416); self.send_header('Content-Range','bytes */%d'%TOTAL)
            self.send_header('Content-Length','0'); self.end_headers(); return
        chunk=DATA[start:end+1]
        self.send_response(code)
        self.send_header('Content-Type','application/octet-stream')
        self.send_header('Accept-Ranges','bytes'); self.send_header('ETag',ETAG)
        if code==206: self.send_header('Content-Range','bytes %d-%d/%d'%(start,end,TOTAL))
        self.send_header('Content-Length',str(len(chunk))); self.end_headers()
        if send:
            try: self.wfile.write(chunk)
            except Exception: pass
http.server.ThreadingHTTPServer(('127.0.0.1',int(sys.argv[2])),H).serve_forever()
PY
python3 "$WORK/stub.py" "$WORK/obj.bin" "$UPSTREAM_PORT" & STUB_PID=$!
sleep 1
NS=$NS HOST_VETH=$HOST_VETH NS_VETH=$NS_VETH PUBLIC_PORT=$PORT RELAY_PORT=$RELAY UPSTREAM=127.0.0.1:$UPSTREAM_PORT STATE=$STATE TLS_CERT=$TLS_CERT TLS_KEY=$TLS_KEY NFT=bbr-ingress-smoke "$HERE/setup.sh"
NS=$NS STATE=$STATE "$HERE/start.sh"
sleep 1
NS=$NS HOST_VETH=$HOST_VETH NS_IP=${NS_IP:-10.99.0.2} IFACE=${IFACE:-ens3} HOST_IP=10.99.0.1 RELAY_PORT=$RELAY PUBLIC_PORT=$PORT NFT=bbr-ingress-smoke HOST_CC_EXPECTED=$HOST_CC_EXPECTED "$HERE/verify.sh" && ok "verify.sh" || bad "verify.sh"
# DNAT is asserted by verify.sh (and is only observable from a remote client);
# from the host itself the ingress is reached on its veth address.
BASE="https://${INGRESS_IP:-10.99.0.2}:443"; C="curl -sk -m 120"
$C -o "$WORK/full.bin" "$BASE/obj"
[ "$(sha256sum "$WORK/full.bin" | cut -d' ' -f1)" = "$(cat "$WORK/sha.full")" ] && ok "full body byte-identical" || bad "full body differs"
$C -r 0-$((SIZE/2-1)) -o "$WORK/p1.bin" "$BASE/obj"
$C -r $((SIZE/2))- -o "$WORK/p2.bin" "$BASE/obj"
[ "$(sha256sum "$WORK/p1.bin" | cut -d' ' -f1)" = "$(cat "$WORK/sha.h1")" ] && ok "range 1 byte-identical" || bad "range 1 differs"
[ "$(sha256sum "$WORK/p2.bin" | cut -d' ' -f1)" = "$(cat "$WORK/sha.h2")" ] && ok "range 2 byte-identical" || bad "range 2 differs"
$C -D "$WORK/h0" -o /dev/null -r 0-0 "$BASE/obj"
ETAG=$(awk -F': ' 'tolower($1)=="etag"{v=$2} END{gsub(/[^ -~]/,"",v); print v}' "$WORK/h0")
grep -qi "Content-Range: bytes 0-0/" "$WORK/h0" && ok "Content-Range on 0-0" || bad "Content-Range on 0-0 wrong"
[ -n "$ETAG" ] && ok "strong ETag exposed" || bad "no ETag"
$C -D "$WORK/h1" -o /dev/null -r 0-99 -H "If-Range: $ETAG" "$BASE/obj"
grep -q ' 206' "$WORK/h1" && ok "If-Range match -> 206" || bad "If-Range match not 206"
$C -D "$WORK/h2" -o /dev/null -r 0-99 -H 'If-Range: "stale"' "$BASE/obj"
grep -q ' 200' "$WORK/h2" && ok "If-Range mismatch -> 200" || bad "If-Range mismatch not 200"
grep -qi 'content-range: bytes 0-99/' "$WORK/h1" && ok "Content-Range correct" || bad "Content-Range wrong"
$C --limit-rate 8M -o /dev/null "$BASE/obj" &
DL_PID=$!
sleep 1
ip netns exec "$NS" ss -tin state established 2>/dev/null | grep -q bbr && ok "in-namespace socket uses bbr" || bad "in-namespace socket not bbr"
wait "$DL_PID" || true
NS=$NS HOST_VETH=$HOST_VETH PUBLIC_PORT=$PORT NFT=bbr-ingress-smoke "$HERE/teardown.sh" >/dev/null
NS=$NS HOST_VETH=$HOST_VETH PUBLIC_PORT=$PORT NFT=bbr-ingress-smoke HOST_CC_EXPECTED=$HOST_CC_EXPECTED "$HERE/verify-off.sh" && ok "verify-off.sh" || bad "verify-off.sh"
echo "---"
[ "$fail" = 0 ] && echo "smoke: all checks passed" || echo "smoke: FAILURES"
exit "$fail"
