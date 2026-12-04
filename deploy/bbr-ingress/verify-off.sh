#!/usr/bin/env bash
# Assert the ingress is fully rolled back and the live side is untouched.
set -uo pipefail
NS=${NS:-grid-bbr}
HOST_VETH=${HOST_VETH:-gb-host}
PUBLIC_PORT=${PUBLIC_PORT:-18443}
NFT=${NFT:-bbr-ingress}
STATE=${STATE:-/run/bbr-ingress}
LIVE_CONF=${LIVE_CONF:-/etc/nginx}
LIVE_CHECK=${LIVE_CHECK:-1}
HOST_CC_EXPECTED=${HOST_CC_EXPECTED:-cubic}
fail=0
ck() { local n=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $n"; else echo "FAIL $n"; fail=1; fi; }
ckoff() { local n=$1; shift; if "$@" >/dev/null 2>&1; then echo "FAIL $n"; fail=1; else echo "PASS $n"; fi; }
ck "host CC is $HOST_CC_EXPECTED" bash -c "[ \"\$(sysctl -n net.ipv4.tcp_congestion_control)\" = $HOST_CC_EXPECTED ]"
ckoff "namespace $NS gone" bash -c "ip netns list | awk '{print \$1}' | grep -qx $NS"
ckoff "host veth $HOST_VETH gone" bash -c "ip link show $HOST_VETH"
ckoff "narrow FORWARD accepts gone" bash -c "iptables -S FORWARD | grep -q bbr-ingress"
ckoff "nft table $NFT gone" bash -c "nft list table ip $NFT"
ckoff "public port $PUBLIC_PORT closed" bash -c "ss -ltn | awk '{print \$4}' | grep -q ':$PUBLIC_PORT$'"
ck "live nginx :443 still serving" bash -c "ss -ltn | grep -q '0.0.0.0:443 '"
if [ "$LIVE_CHECK" = 1 ] && [ -s "$STATE/live.before" ]; then
  ck "live nginx master did not restart" bash -c "[ \"\$(ps -o lstart= -p \"\$(cat /run/nginx.pid)\" | sed 's/  */ /g; s/^ //; s/ $//')\" = \"\$(sed -n 's/^live-master-started //p' '$STATE/live.before')\" ]"
  now=$(mktemp); { find "$LIVE_CONF" -maxdepth 2 -type f \( -name '*.conf' -o -name 'nginx.conf' \) -exec sha256sum {} + 2>/dev/null | sort; } > "$now"
  grep -v -e '^cc ' -e '^live-master-started ' "$STATE/live.before" > "$now.before"
  ck "live nginx config bytes unchanged" cmp -s "$now" "$now.before"
  rm -f "$now" "$now.before"
fi
echo "---"
[ "$fail" = 0 ] && echo "verify-off: fully rolled back" || echo "verify-off: leftovers present"
rm -rf "$STATE"
exit "$fail"
