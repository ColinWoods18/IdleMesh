#!/bin/sh
# One simulated node: shape its link, then run the agent with its worker behind the mTLS tunnel.
#
# Environment (set by sim.py in the generated compose file):
#   IDLEMESH_NODE     node name; its node.yaml is /sim/nodes/$IDLEMESH_NODE/node.yaml
#   NETEM             tc netem arguments for this node's upload ("" for none), e.g. "delay 6ms 2ms rate 80mbit";
#                     the download gets the same rate (sim-link)
#   NETEM_IN          if set, netem arguments for the download instead ("" leaves it unshaped)
#   WORKER_THREADS    llama.cpp threads
#   ASSUME_IDLE       1: idle whatever happens (containers have no keyboard); 0: the agent's headless idle path
#   HOST_NODE         1: the coordinator's own machine (D-42). It shares the coordinator's network, so its worker
#                     stays on loopback: no shaping, no tunnel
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

# The owner's cap is kept in state.json from enrollment on, and the agent has no command to change it, so a cap
# edited in fleet.yaml is applied here (the simulated owner changing their setting).
if [ -f "$NODE_DIR/state.json" ] && [ -f "$SRC" ]; then
    CAP=$(awk '/^memory_cap_gb:/ {printf "%d", $2 * 1000000000}' "$SRC")
    [ -n "$CAP" ] && sed -i "s/\"memory_cap_bytes\": [0-9]*/\"memory_cap_bytes\": $CAP/" "$NODE_DIR/state.json"
fi

# The interface that reaches the coordinator, and this node's address on it (the tunnel's advertised address).
IFACE=$(ip route show default | awk '{print $5; exit}')
ADDR=$(ip -4 -o addr show dev "$IFACE" | awk '{print $4}' | cut -d/ -f1 | head -n1)

# Both directions: the upload takes the whole netem line, the download its rate (or NETEM_IN).
if [ "${HOST_NODE:-0}" = "1" ]; then
    :   # the coordinator's interfaces: never shaped from here
elif [ -n "${NETEM_IN+set}" ]; then
    sim-link "${NETEM:-}" "$NETEM_IN"
else
    sim-link "${NETEM:-}"
fi

set -- run --config "$NODE_DIR/node.yaml" \
    --worker-bin /opt/llama/bin/ggml-rpc-server \
    --worker-threads "${WORKER_THREADS:-2}" \
    --cache-dir "$NODE_DIR/cache" --log-dir "$NODE_DIR/logs" \
    --accept-license apache-2.0
# Other nodes put their worker behind the mTLS tunnel; the host node's worker is on the coordinator's loopback.
[ "${HOST_NODE:-0}" = "1" ] || set -- "$@" --tunnel-listen 0.0.0.0:50100 --tunnel-advertise "$ADDR:50100"
[ "${ASSUME_IDLE:-1}" = "1" ] && set -- "$@" --assume-idle

echo "sim: node $IDLEMESH_NODE at $ADDR on $IFACE"
exec idlemesh-agent "$@"
