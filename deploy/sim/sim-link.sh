#!/bin/sh
# Shape this node's link in both directions (deploy/sim/README.md).
#
#   sim-link "<netem out>"                 upload: the whole netem line (delay, jitter, loss, rate);
#                                          download: the same rate only, so the round trip keeps its delay once
#   sim-link "<netem out>" "<netem in>"    download shaped with its own netem line ("" leaves it unshaped)
#   sim-link off                           remove all shaping
#
# The download side goes through ifb0: ingress traffic on the node's interface is redirected to it, and netem
# shapes what leaves ifb0. Run as root with NET_ADMIN (the compose file grants it).
set -eu

IFACE=$(ip route show default | awk '{print $5; exit}')
OUT=${1:-}

tc qdisc del dev "$IFACE" root 2>/dev/null || true
tc qdisc del dev "$IFACE" ingress 2>/dev/null || true
ip link del ifb0 2>/dev/null || true

if [ -z "$OUT" ] || [ "$OUT" = off ]; then
    echo "sim: $IFACE unshaped"
    exit 0
fi

if [ $# -ge 2 ]; then
    IN=$2
else
    IN=$(echo "$OUT" | awk '{for (i = 1; i < NF; i++) if ($i == "rate") { print "rate " $(i + 1); exit }}')
fi

# shellcheck disable=SC2086
tc qdisc add dev "$IFACE" root netem $OUT
echo "sim: $IFACE up:   netem $OUT"

if [ -n "$IN" ]; then
    ip link add ifb0 type ifb
    ip link set ifb0 up
    tc qdisc add dev "$IFACE" handle ffff: ingress
    tc filter add dev "$IFACE" parent ffff: matchall action mirred egress redirect dev ifb0
    # shellcheck disable=SC2086
    tc qdisc add dev ifb0 root netem $IN
    echo "sim: $IFACE down: netem $IN (through ifb0)"
else
    echo "sim: $IFACE down: unshaped"
fi
