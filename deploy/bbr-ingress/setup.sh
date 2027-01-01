#!/usr/bin/env bash
# Build the opt-in, READ-ONLY BBR download origin.
#
# It creates: a network namespace whose only socket policy difference is
# tcp_congestion_control=bbr, a veth to the host, one DNAT rule for one public
# port, and a rendered nginx config whose only upstream is the live nginx on
# this host. It never edits the live nginx config, Grid's config or any
# host-wide sysctl, and it opens no path to Grid directly.
#
# Idempotent guard: refuses to run twice.
set -euo pipefail

NS=${NS:-grid-bbr}
HOST_VETH=${HOST_VETH:-gb-host}
NS_VETH=${NS_VETH:-gb-ns}
HOST_IP=${HOST_IP:-10.99.0.1}
NS_IP=${NS_IP:-10.99.0.2}
PUBLIC_PORT=${PUBLIC_PORT:-18443}
IFACE=${IFACE:-ens3}
STATE=${STATE:-/run/bbr-ingress}
NFT=${NFT:-bbr-ingress}
# The only upstream: the live nginx of THIS host (authorization stays there).
UPSTREAM=${UPSTREAM:-https://10.99.0.1:443}
# Имя, origin и TLS-пути конкретной инсталляции по умолчанию не заданы:
# скрипт не привязан к какому-либо домену и требует их явно.
SERVER_NAME=${SERVER_NAME:-}
CORS_ORIGINS=${CORS_ORIGINS:-}
TLS_CERT=${TLS_CERT:-}
TLS_KEY=${TLS_KEY:-}
SSL_TRUST=${SSL_TRUST:-/etc/ssl/certs/ca-certificates.crt}
SSL_VERIFY=${SSL_VERIFY:-on}
SSL_VERIFY_DEPTH=${SSL_VERIFY_DEPTH:-5}
HOST_CC_EXPECTED=${HOST_CC_EXPECTED:-cubic}
LIVE_CHECK=${LIVE_CHECK:-1}
LIVE_CONF=${LIVE_CONF:-/etc/nginx}
FORWARD_ACCEPT=${FORWARD_ACCEPT:-1}
HERE=$(cd "$(dirname "$0")" && pwd)

die() { echo "setup: $*" >&2; exit 1; }

# Ранний и безопасный отказ: проверяем обязательную конфигурацию до любых
# привилегированных действий и побочных эффектов.
missing=()
# Имя и origin не должны быть пустыми или состоять из одних пробелов.
[ -n "${SERVER_NAME//[[:space:]]/}" ] || missing+=("SERVER_NAME")
[ -n "${CORS_ORIGINS//[[:space:]]/}" ] || missing+=("CORS_ORIGINS")
[ -n "$TLS_CERT" ] || missing+=("TLS_CERT")
[ -n "$TLS_KEY" ] || missing+=("TLS_KEY")
[ "${#missing[@]}" -eq 0 ] || die "required and nonempty: ${missing[*]} (pass the installation settings via the environment)"
[ "$(id -u)" = 0 ] || die "run as root"
grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control || die "bbr not available in kernel"
[ "$(sysctl -n net.ipv4.ip_forward)" = 1 ] || die "ip_forward=0; enabling it would be a global change - refusing"
[ "$(sysctl -n net.ipv4.tcp_congestion_control)" = "$HOST_CC_EXPECTED" ] || die "host CC is not $HOST_CC_EXPECTED; refusing to mask an existing state"
ip link show "$IFACE" >/dev/null 2>&1 || die "interface $IFACE does not exist"
ip netns list | awk '{print $1}' | grep -qx "$NS" && die "namespace $NS already exists (run teardown.sh)"
nft list table ip "$NFT" >/dev/null 2>&1 && die "nft table $NFT already exists (run teardown.sh)"
ss -ltn | awk '{print $4}' | grep -q ":$PUBLIC_PORT$" && die "port $PUBLIC_PORT already in use"
[ "$PUBLIC_PORT" != 443 ] && [ "$PUBLIC_PORT" != 80 ] || die "PUBLIC_PORT must not be a live port"
case "$UPSTREAM" in https://*) : ;; *) die "UPSTREAM must be https:// (the live nginx)";; esac
UP_AUTHORITY=${UPSTREAM#https://}
UP_AUTHORITY=${UP_AUTHORITY%%/*}
case "$UP_AUTHORITY" in
  127.0.0.1:8000|localhost:8000|*:8000) die "UPSTREAM points at Grid; this origin must go through the live nginx";;
esac
[ -n "$SERVER_NAME" ] || die "SERVER_NAME is empty"
[ -r "$TLS_CERT" ] || die "TLS cert $TLS_CERT not readable"
[ -r "$TLS_KEY" ] || die "TLS key $TLS_KEY not readable"
[ "$SSL_VERIFY" = on ] && { [ -r "$SSL_TRUST" ] || die "SSL_TRUST $SSL_TRUST not readable"; }

# exact origins only (never a scheme-less or wildcard entry)
cors_count=0
for origin in $CORS_ORIGINS; do
  echo "$origin" | grep -Eq '^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$' || die "bad CORS origin: $origin"
  cors_count=$((cors_count + 1))
done
[ "$cors_count" -gt 0 ] || die "CORS_ORIGINS has no valid origin"

if [ "$LIVE_CHECK" = 1 ]; then
  ss -ltn | awk '{print $4}' | grep -q ':443$' || die "live nginx is not listening on :443"
  openssl x509 -in "$TLS_CERT" -noout -checkhost "$SERVER_NAME" >/dev/null 2>&1 \
    || die "certificate $TLS_CERT does not cover $SERVER_NAME"
fi

mkdir -p "$STATE"
# baseline of the live side: verify.sh and verify-off.sh compare against it
{
  echo "cc $(sysctl -n net.ipv4.tcp_congestion_control)"
  if [ -d "$LIVE_CONF" ]; then
    find "$LIVE_CONF" -maxdepth 2 -type f \( -name '*.conf' -o -name 'nginx.conf' \) -exec sha256sum {} + 2>/dev/null | sort
  fi
  if [ "$LIVE_CHECK" = 1 ] && [ -r /run/nginx.pid ]; then
    echo "live-master-started $(ps -o lstart= -p "$(cat /run/nginx.pid)" | sed 's/  */ /g; s/^ //; s/ $//')"
  fi
} > "$STATE/live.before"

ip netns add "$NS"
ip link add "$HOST_VETH" type veth peer name "$NS_VETH"
ip link set "$NS_VETH" netns "$NS"
ip addr add "$HOST_IP/30" dev "$HOST_VETH"
ip link set "$HOST_VETH" up
ip netns exec "$NS" ip addr add "$NS_IP/30" dev "$NS_VETH"
ip netns exec "$NS" ip link set "$NS_VETH" up
ip netns exec "$NS" ip link set lo up
ip netns exec "$NS" ip route add default via "$HOST_IP"

# the ONLY policy difference, scoped to this namespace
ip netns exec "$NS" sysctl -qw net.ipv4.tcp_congestion_control=bbr

# public port -> in-namespace TLS terminator (the client-facing socket is
# created by the in-namespace nginx, hence it is the one that gets BBR)
nft add table ip "$NFT"
nft add chain ip "$NFT" prerouting '{ type nat hook prerouting priority dstnat; }'
nft add rule ip "$NFT" prerouting iifname "$IFACE" tcp dport "$PUBLIC_PORT" dnat to "$NS_IP:443"

# FORWARD policy on this host is DROP (docker), so the DNAT flow needs exactly
# two narrow accepts, for this interface pair and this one TCP flow.
if [ "$FORWARD_ACCEPT" = 1 ]; then
  iptables -I FORWARD 1 -i "$IFACE" -o "$HOST_VETH" -p tcp -d "$NS_IP" --dport 443 -m comment --comment bbr-ingress -j ACCEPT
  iptables -I FORWARD 1 -i "$HOST_VETH" -o "$IFACE" -p tcp -s "$NS_IP" --sport 443 -m comment --comment bbr-ingress -j ACCEPT
fi

cors_allow=""; cors_bad=""
for origin in $CORS_ORIGINS; do
  cors_allow="${cors_allow}        \"${origin}\" \$http_origin;"$'\n'
  cors_bad="${cors_bad}        \"${origin}\" 0;"$'\n'
done
export cors_allow cors_bad

render() {
  CORS_ALLOW=$cors_allow CORS_ALLOW_BAD=$cors_bad \
  perl -pe '
    s{\@HOST_IP\@}{$ENV{HOST_IP}}g;
    s{\@NS_IP\@}{$ENV{NS_IP}}g;
    s{\@STATE\@}{$ENV{STATE}}g;
    s{\@UPSTREAM\@}{$ENV{UPSTREAM}}g;
    s{\@UPSTREAM_AUTHORITY\@}{$ENV{UP_AUTHORITY}}g;
    s{\@SERVER_NAME\@}{$ENV{SERVER_NAME}}g;
    s{\@NS\@}{$ENV{NS}}g;
    s{\@PUBLIC_PORT\@}{$ENV{PUBLIC_PORT}}g;
    s{\@TLS_CERT\@}{$ENV{TLS_CERT}}g;
    s{\@TLS_KEY\@}{$ENV{TLS_KEY}}g;
    s{\@SSL_VERIFY\@}{$ENV{SSL_VERIFY}}g;
    s{\@SSL_VERIFY_DEPTH\@}{$ENV{SSL_VERIFY_DEPTH}}g;
    s{\@SSL_TRUST\@}{$ENV{SSL_TRUST}}g;
    s{\@CORS_ALLOW\@}{$ENV{CORS_ALLOW}}g;
    s{\@CORS_ALLOW_BAD\@}{$ENV{CORS_ALLOW_BAD}}g;
  ' "$1" > "$2"
}
export HOST_IP NS_IP STATE UPSTREAM UP_AUTHORITY SERVER_NAME NS PUBLIC_PORT TLS_CERT TLS_KEY SSL_VERIFY SSL_VERIFY_DEPTH SSL_TRUST
render "$HERE/nginx/download-origin.conf.template" "$STATE/download-origin.conf"

grep -q 'proxy_pass https://' "$STATE/download-origin.conf" || die "rendered config has no https upstream"
grep -q 'return 404;' "$STATE/download-origin.conf" || die "rendered config lost the default 404"
ip netns exec "$NS" nginx -t -c "$STATE/download-origin.conf" >/dev/null
echo "setup: ok (ns=$NS public=$PUBLIC_PORT -> $UPSTREAM as $SERVER_NAME; cors: $CORS_ORIGINS)"
