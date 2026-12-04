#!/usr/bin/env bash
# Start the in-namespace read-only download origin. Nothing outside the
# namespace is started; no host port is opened besides the DNAT rule setup.sh
# already added.
set -euo pipefail
NS=${NS:-grid-bbr}
STATE=${STATE:-/run/bbr-ingress}
[ -s "$STATE/download-origin.conf" ] || { echo "start: run setup.sh first" >&2; exit 1; }
ip netns exec "$NS" nginx -c "$STATE/download-origin.conf"
echo "start: read-only download origin is up inside $NS"
