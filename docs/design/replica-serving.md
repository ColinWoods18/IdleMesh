# Replica serving (Sprint 7, D-05, D-31)

Most student traffic uses models that fit on one node. Those run as **replicas**: a whole model in a
`llama-server` on one node (D-05). Only larger models are layer-split over llama.cpp RPC, as in Sprints 1–6.

## Path of one request

```
client ──HTTPS──▶ coordinator ──mTLS tunnel──▶ agent ──loopback──▶ llama-server (whole model)
          /v1, /api        (scheduler picks a       (same tunnel as      --api-key from the
                            ready deployment)        the RPC worker)      coordinator
```

- **One worker port, two modes.** The agent's worker runs `ggml-rpc-server` (mode `rpc`, a split stage) or
  `llama-server` (mode `replica`) on the same loopback port. The mTLS tunnel forwards to that port whatever
  runs there, so nothing about the tunnel, its pinning or its bandwidth test changes. `llama-server` is found
  beside `--worker-bin`, as `llama-bench` is for the decode probe (D-23).
- **The assignment carries the model.** The heartbeat reply's `assignment` gains `route: "replica"` and a
  `replica` block: catalog name, file name, SHA-256, size, download path, context length, slots and an
  API key for that deployment. The agent downloads the whole file once, over the pinned control channel,
  verifies it the way it verifies the probe model (exact size and SHA-256), keeps it in `<cache>/models/`,
  then switches its worker to replica mode.
- **The API key** is new for every deployment. It reaches the agent only over the pinned control channel and
  reaches `llama-server` through an environment variable (`LLAMA_API_KEY`), not the command line, so other
  local users cannot read it from the process list. It stops other programs on the node from using the
  loopback server.
- **The coordinator streams** `POST /v1/chat/completions` from the node's `llama-server` through a loopback
  forwarder of the tunnel (`runtime/replica.py`). The scheduler sees a replica as one more deployment.

## Owner controls still apply

The memory cap, the OS limit (Job Object or `RLIMIT_DATA`), the watchdog, the pause, the lease and the
governor's priority all act on the worker process, whatever its mode. A replica therefore starts and stops
with the node's idle state exactly as an RPC worker does (S7.1 acceptance). When the worker stops, the
coordinator's liveness monitor marks that replica unavailable, and the other replicas keep serving.

## Routing (S7.2)

`POST /api/v1/groups/{id}/deployment` takes `route`: `auto` (default), `replica` or `split`.

- `auto` serves the model as replicas when at least one eligible remote node can hold it whole (placement's
  `single_device_fit`), and otherwise splits it.
- `replicas` (default 1) sets how many nodes get a copy: the best-scored nodes that fit.
- The router's decision and its reason are stored in each deployment's explanation (`route`, `route_reason`)
  and repeated in each request's `started` event and inference record, so a request's trace says how it was
  served.

## Many deployments (S7.3)

A group can have several ready deployments: the replicas of one model, or models side by side
(`replace: false`). Each request names a model, or `group-default`, which means the most recently deployed
model. The scheduler starts a waiting request on any ready deployment of that model with a free slot. A
replica has `slots` slots (llama-server `-np`, 1 by default until S7.7 measures more); a split deployment has
one.

## Loading is asynchronous

A replica is ready only after its node has downloaded the model and started `llama-server`, which can take
minutes. Deploying a replica returns `202` with state `loading`, like a prefetch. The liveness monitor then
advances each one:

1. the node reports the worker in replica mode for that deployment;
2. the coordinator opens the tunnel forwarder and waits for `/health`;
3. the deployment becomes `ready`.

A node that reports a failed download, or does not report readiness within `prefetch_timeout_s`, fails
its deployment with a code.

## Not in this design

- Moving a request between replicas mid-reply is S8.3 (re-run, continuing from streamed text).
- The coordinator's own device as a replica: today that is a one-stage "split" through the local
  `llama-server`, which needs a Metal head.
