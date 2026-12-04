#!/usr/bin/env bash
# Stop the in-namespace origin, keep namespace/DNAT (teardown.sh is the full
# rollback).
set -uo pipefail
NS=${NS:-grid-bbr}
STATE=${STATE:-/run/bbr-ingress}
if ip netns list | awk '{print $1}' | grep -qx "$NS" && [ -s "$STATE/download-origin.conf" ]; then
  ip netns exec "$NS" nginx -c "$STATE/download-origin.conf" -s quit 2>/dev/null || true
fi
sleep 1
echo "stop: download origin stopped"
