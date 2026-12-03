#!/bin/sh
# One simulated node: shape its link, then run the agent with its worker behind the mTLS tunnel.
#
# Environment (set by sim.py in the generated compose file):
#   IDLEMESH_NODE     node name; its node.yaml is /sim/nodes/$IDLEMESH_NODE/node.yaml
#   NETEM             tc netem arguments for this node's link ("" for none), e.g. "delay 6ms 2ms rate 80mbit"
#   WORKER_THREADS    llama.cpp threads
#   ASSUME_IDLE       1: idle whatever happens (containers have no keyboard); 0: the agent's headless idle path
set -eu

NODE_DIR=/node                      # this node's own volume: state, model cache, logs
SRC=/sim/nodes/${IDLEMESH_NODE}/node.yaml
mkdir -p "$NODE_DIR/cache" "$NODE_DIR/logs"

if [ ! -f "$NODE_DIR/state.json" ]; then
    if [ ! -f "$SRC" ]; then
        echo "sim: $SRC is missing; start the fleet with: python deploy/sim/sim.py up" >&2
        exit 2
    fi
fi
# A copy on the node's own disk: the agent keeps its files owner-only, which a Windows bind mount cannot do.
# Once state.json exists the agent ignores the enrollment fields, so a stale code is harmless.
[ -f "$SRC" ] && cp "$SRC" "$NODE_DIR/node.yaml" && chmod 600 "$NODE_DIR/node.yaml"

# The interface that reaches the coordinator, and this node's address on it (the tunnel's advertised address).
IFACE=$(ip route show default | awk '{print $5; exit}')
ADDR=$(ip -4 -o addr show dev "$IFACE" | awk '{print $4}' | cut -d/ -f1 | head -n1)

if [ -n "${NETEM:-}" ]; then
    # Egress only: this shapes the node's upload and adds the delay to every round trip. The bandwidth test
    # keeps the slower direction, so it reads this cap.
    # shellcheck disable=SC2086
    tc qdisc replace dev "$IFACE" root netem $NETEM
    echo "sim: $IFACE netem $NETEM"
fi

set -- run --config "$NODE_DIR/node.yaml" \
    --worker-bin /opt/llama/bin/ggml-rpc-server \
    --worker-threads "${WORKER_THREADS:-2}" \
    --tunnel-listen 0.0.0.0:50100 --tunnel-advertise "$ADDR:50100" \
    --cache-dir "$NODE_DIR/cache" --log-dir "$NODE_DIR/logs" \
    --accept-license apache-2.0
[ "${ASSUME_IDLE:-1}" = "1" ] && set -- "$@" --assume-idle

echo "sim: node $IDLEMESH_NODE at $ADDR on $IFACE"
exec idlemesh-agent "$@"
