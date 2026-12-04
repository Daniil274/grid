#!/usr/bin/env bash
# Full, stateless rollback. Safe to run twice.
# The live nginx, Grid and the host sysctls are never touched, so there is
# nothing to restore there - only the objects this ingress created.
set -uo pipefail
NS=${NS:-grid-bbr}
HOST_VETH=${HOST_VETH:-gb-host}
IFACE=${IFACE:-ens3}
NS_IP=${NS_IP:-10.99.0.2}
NFT=${NFT:-bbr-ingress}
STATE=${STATE:-/run/bbr-ingress}
HERE=$(cd "$(dirname "$0")" && pwd)
"$HERE/stop.sh" || true
nft delete table ip "$NFT" 2>/dev/null && echo "teardown: nft table $NFT removed" || true
# remove the narrow forward accepts (idempotent, matches only our comments)
while iptables -D FORWARD -i "$IFACE" -o "$HOST_VETH" -p tcp -d "$NS_IP" --dport 443 -m comment --comment bbr-ingress -j ACCEPT 2>/dev/null; do :; done
while iptables -D FORWARD -i "$HOST_VETH" -o "$IFACE" -p tcp -s "$NS_IP" --sport 443 -m comment --comment bbr-ingress -j ACCEPT 2>/dev/null; do :; done
if ip netns list | awk '{print $1}' | grep -qx "$NS"; then
  ip netns del "$NS" && echo "teardown: namespace $NS removed"
fi
ip link show "$HOST_VETH" >/dev/null 2>&1 && ip link del "$HOST_VETH" && echo "teardown: host veth removed"
if [ -s "$STATE/live.before" ]; then
  echo "teardown: host CC before this ingress: $(awk '$1=="cc"{print $2}' "$STATE/live.before")"
  # keep only the live baseline so verify-off.sh can still compare the live
  # side; verify-off.sh deletes it
  keep=$(mktemp); cp "$STATE/live.before" "$keep"; rm -rf "$STATE"
  mkdir -p "$STATE"; mv "$keep" "$STATE/live.before"
else
  rm -rf "$STATE"
fi
echo "teardown: done"
