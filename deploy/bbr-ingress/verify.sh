#!/usr/bin/env bash
# Assert the scoped policy of the read-only download origin:
#   BBR only inside the namespace, host untouched, live nginx untouched,
#   the rendered config can only reach the live nginx and only read.
set -uo pipefail
NS=${NS:-grid-bbr}
HOST_IP=${HOST_IP:-10.99.0.1}
NS_IP=${NS_IP:-10.99.0.2}
HOST_VETH=${HOST_VETH:-gb-host}
IFACE=${IFACE:-ens3}
PUBLIC_PORT=${PUBLIC_PORT:-18443}
NFT=${NFT:-bbr-ingress}
STATE=${STATE:-/run/bbr-ingress}
UPSTREAM=${UPSTREAM:-https://10.99.0.1:443}
HOST_CC_EXPECTED=${HOST_CC_EXPECTED:-cubic}
LIVE_CONF=${LIVE_CONF:-/etc/nginx}
LIVE_CHECK=${LIVE_CHECK:-1}
fail=0
ck() { local n=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $n"; else echo "FAIL $n"; fail=1; fi; }
ck "host CC is $HOST_CC_EXPECTED" bash -c "[ \"\$(sysctl -n net.ipv4.tcp_congestion_control)\" = $HOST_CC_EXPECTED ]"
ck "namespace CC is bbr" bash -c "[ \"\$(ip netns exec $NS sysctl -n net.ipv4.tcp_congestion_control)\" = bbr ]"
ck "in-namespace nginx listens on 443" bash -c "ip netns exec $NS ss -ltn | grep -q ':443 '"
ck "narrow FORWARD accept (in)" bash -c "iptables -S FORWARD | grep -q -- '-d $NS_IP/32 -i $IFACE -o $HOST_VETH'"
ck "narrow FORWARD accept (out)" bash -c "iptables -S FORWARD | grep -q -- '-s $NS_IP/32 -i $HOST_VETH -o $IFACE'"
ck "DNAT rule for :$PUBLIC_PORT present" bash -c "nft list table ip $NFT | grep -q 'dnat to'"
ck "live nginx :443 still listening" bash -c "ss -ltn | grep -q '0.0.0.0:443 '"

# -- rendered config: what this origin can reach and do ----------------------
CFG="$STATE/download-origin.conf"
ck "config only proxies to the live nginx" bash -c "! grep -Eq 'proxy_pass[^;]*(127\\.0\\.0\\.1:8000|:8000)' '$CFG' && grep -qF 'proxy_pass $UPSTREAM;' '$CFG'"
ck "config verifies the live certificate" grep -q 'proxy_ssl_verify on;' "$CFG"
ck "config refuses every other route" grep -q 'location / { return 404; }' "$CFG"
ck "config only serves the download route" grep -q 'location \^~ /api/workspace/files/' "$CFG"
ck "config refuses non-GET/HEAD" grep -q 'if (\$bbr_read_method = 0) { return 405; }' "$CFG"
ck "config refuses foreign Origins" grep -q 'if (\$bbr_origin_bad) { return 403; }' "$CFG"
ck "config echoes an exact origin, never *" bash -c "! grep -q 'Access-Control-Allow-Origin \\*' '$CFG' && grep -Eq 'Access-Control-Allow-Origin[[:space:]]+\\\$bbr_cors_origin' '$CFG'"
ck "config falls back to the ordinary origin" grep -q 'error_page 502 504 = @bbr_fallback;' "$CFG"
# Домен здесь не нужен: он не проверяется, только форма редиректа.
ck "fallback is a 307 to https://<server_name>" grep -q 'return 307 https://' "$CFG"
ck "no direct Grid upstream in the namespace" bash -c "! ip netns exec $NS ss -tn state established '( dport = :8000 )' | grep -q 8000"

# -- the live side did not change -------------------------------------------
if [ "$LIVE_CHECK" = 1 ] && [ -s "$STATE/live.before" ]; then
  ck "live nginx master did not restart" bash -c "[ \"\$(ps -o lstart= -p \"\$(cat /run/nginx.pid)\" | sed 's/  */ /g; s/^ //; s/ $//')\" = \"\$(sed -n 's/^live-master-started //p' '$STATE/live.before')\" ]"
  now=$(mktemp); { find "$LIVE_CONF" -maxdepth 2 -type f \( -name '*.conf' -o -name 'nginx.conf' \) -exec sha256sum {} + 2>/dev/null | sort; } > "$now"
  grep -v -e '^cc ' -e '^live-master-started ' "$STATE/live.before" > "$now.before"
  ck "live nginx config bytes unchanged" cmp -s "$now" "$now.before"
  rm -f "$now" "$now.before"
fi
echo "---"
[ "$fail" = 0 ] && echo "verify: all checks passed" || echo "verify: FAILURES present"
exit "$fail"
