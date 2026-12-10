# Sprint 5 checks that need the real machines

Everything in Sprint 5 that could run on the Windows dev PC alone is built and tested there (see
[changes.md](../../changes.md), "Sprint 5"). The checks below need two or more machines, or Wi-Fi, so they were
left for when the MacBook, the Linux server and the 8 laptops are available again. Do them in order: each one
uses what the previous one set up.

**Without the machines:** [deploy/sim/](../../deploy/sim/README.md) runs a coordinator and three agents in Docker on
two subnets with shaped links. Steps 1 to 4 run against it with `python deploy/sim/sim.py pilot ...` in place of
`python scripts/pilot.py ...`. It checks the logic (clusters, bandwidth figures against known caps, degradation,
network changes), not real Wi-Fi or real hardware, so the steps here still need the machines for sign-off.

Setup is the same as for Sprint 4: one coordinator on the dev PC, SSH reverse tunnels for the agents' control
traffic, and worker tunnels from the coordinator to each agent on port 50100
([test-fleet.md](test-fleet.md)). The bandwidth test runs over the worker tunnels. Those go **coordinator →
agent** directly, not through SSH, so the test measures the real LAN or Wi-Fi path.

## 0. Before you start

- **Agents on every machine must be at this commit or later.** An older agent forwards the test's first byte to
  its worker, which closes the connection. The coordinator then logs `NET_PROBE_FAILED` with "has no built-in
  bandwidth test; update the agent".
- **Consent:** the owner's `diagnostics` consent must be on (it is in the `node.yaml` in test-fleet.md), or the
  sweep skips the node and `pilot.py network` says so.
- **Governor:** like the decode probe, the bandwidth test waits until the governor allows contribution for a
  reason other than user activity. Step away from (or lock) each machine for `idle_after_s` (600 s by default).
  The Linux server is headless and contributes from the start. On machines someone is working at, start the
  agent with `run --assume-idle` instead (testing only: real hardware, idle whatever the person does, no idle
  data recorded). Test the real yield separately, without the flag.
- **Coordinator on the Linux dev server:** its virtual disk syncs slowly (about 160 ms a sync), so start the
  coordinator with `IDLEMESH_DB_SYNC=normal` (D-39). With the default, it manages only a request or two a
  second.

## 1. S5.2: the bandwidth test on real links

1. Start the coordinator and the agents (test-fleet.md). Wait until `python scripts/pilot.py devices` shows every
   worker running.
2. Within a minute or two of each node becoming idle, the sweep tests its link (reason `first`). Watch:
   `python scripts/pilot.py network` shows `link=NN Mbps` per node, `due=-` afterwards, and a reason if a node is
   blocked.
3. To test a node now (skips the off-hours rule, nothing else):
   `python scripts/pilot.py bandwidth-test "Linux server (env-colin)"`.
4. **What to record**, in the table under "Results" below: each machine, how it is connected (Ethernet or Wi-Fi,
   which access point), `up_mbps`, `down_mbps` and `mbps`. Directions are the coordinator's: `up_mbps` is the
   coordinator sending to the node (the node's download), `down_mbps` the node's upload. Repeat each 3 times, a
   few minutes apart, to see the spread on Wi-Fi.
5. **Sanity check (optional):** time an `scp` of a 200 MB file from the dev PC to the same machine. The tunnel
   figure should be the same order of magnitude. Do not install iperf3 on nodes (D-07). If a one-off lab
   comparison is wanted, ask Colin first; the `iperf3_lab` method exists for uploading such a figure.

**Pass:** every node gets a figure, Wi-Fi and Ethernet differ as expected, and nothing shows in
`NET_PROBE_FAILED` except while an agent is stopped.

## 2. S5.3 and S5.6: the prediction with measured links (the acceptance runs)

This re-runs the Sprint 4 three-machine test (S4.7) with link figures. It is the acceptance for both S5.3 ("the
Wi-Fi under-prediction from Rounds 5 and 7 re-checked") and S5.6 ("the three-machine run's speed prediction
within ±30%").

1. Complete step 1, so every remote stage has a stored figure. (If not, the coordinator times the link at load,
   4 MiB each way. That also works, and the stage then shows `link_source: tunnel_test` all the same.)
2. `python scripts/pilot.py deploy`. In the stage lines, check that every remote stage shows `link=NN Mbps` and
   `bw=... (decode_probe)`. The explanation's `latency_budget.links_unmeasured` must be empty.
3. `python scripts/pilot.py bench --n 10 --network "PC=wifi Linux=ethernet Mac=wifi"` (say how each machine is
   connected).
4. Compare `prediction_error_pct` with the S4.7 results: −42.8% on three machines and −34.5% on two (files
   `experiments/llamacpp-feasibility/results/pilot-3machine-20261120T*.json`).
5. Repeat with the two-machine layout (`--allow-subset` and one machine paused) and with the Mac as head on
   Wi-Fi (Rounds 5 and 7 in the legacy runbook).

**Pass:** each run within ±30%. Then mark S5.3 and S5.6 ✅ in Sprints.md, with the numbers.

**If it still under-predicts:** look at which term is short.

- The traffic term is each stage's `traffic_bytes_per_token × 8 / link_mbps` (D-41): about 16 KB for a middle
  stage of Qwen2.5-0.5B and 623 KB for the stage holding the output layer, which returns the logits. It comes
  from the model's sizes, so other models need no refit. To check a figure, count the bytes on a node's interface
  before and after a short and a long request (on the simulated fleet,
  `/sys/class/net/eth0/statistics/{rx,tx}_bytes`; on a real node the OS's interface counters), and divide the
  difference by the difference in tokens.
- If the traffic term is right but tokens are still slower, the link may be latency-bound, not bandwidth-bound.
  Compare the tunnel RTT (`rtt_source: tunnel`) with `round_trips_per_token` (1.02, fitted on loopback). The
  loopback check on 2026-11-27 (`experiments/llamacpp-feasibility/results/s5-link-loopback-20261127.md`) hints
  at more round trips per token over a slow path. Do not refit from that run: its relay is not faithful on
  Windows.

## 3. S5.5: the Grafana network view

1. Start Grafana ([deploy/grafana/README.md](../../deploy/grafana/README.md)). Open "IdleMesh overview" and
   scroll to the **Network (S5)** row.
2. **Network map** (Grafana's node graph panel): the coordinator in grey, each node coloured by its cluster,
   each node joined to the coordinator (RTT, and Mbps once tested), and cluster links between nodes.
   - This panel was built but **never rendered**, because Grafana was not run in Sprint 5. If it is empty, the
     node graph has not recognised the two frames. They come from the queries with refIds `nodes` and `edges`,
     and fields `id`/`title`/`mainstat` and `id`/`source`/`target`. Check the frame names in the panel
     inspector. Fix the panel in `deploy/grafana/build_dashboard.py`, never in the UI.
3. **Nodes and links** table, **Link bandwidth**, **RTT to the coordinator** and **Probe health** panels: check
   they match `pilot.py network`.
4. Stop one agent mid-test, or block port 50100 for a minute. `NET_PROBE_FAILED` should appear in Probe health
   within a minute (the coordinator flushes its error counts each minute).

## 4. S5.1 and S5.5 on real networks: clusters and degradation

1. **Clusters follow subnets (D-24):** machines on the same subnet within 5 ms (relayed: the sum of both RTTs
   to the coordinator) form one cluster; machines on another subnet never join it. Record the subnets
   `pilot.py network` shows.
2. **The Sprint 5 demo:** compare the network map with where the machines physically are. Tune
   `clusters.max_rtt_ms` in the site file if the clusters do not match rooms or buildings (D-22 thresholds are a
   first guess).
3. **Link degradation:** with a laptop on Wi-Fi, run `bandwidth-test`, then move it far from the access point
   (same network) and run it again. Below half the first figure, `LINK_DEGRADED` appears in Probe health and in
   the coordinator log with `metric=bandwidth_mbps`. A heartbeat RTT jump on the same network logs it with
   `metric=rtt_ms`.
4. **Network change:** move a laptop to another network (for example Ethernet → Wi-Fi on another subnet). The
   agent logs the new subnet within a minute; the coordinator tests the link again at once (reason
   `network_changed`), even in working hours.

## 5. The 8 laptops (later sprints)

- They bring batteries, sleep and Wi-Fi roaming. The test never runs on battery unless the owner allows battery
  contribution (the governor reports `power`).
- The weekly refresh runs in off-hours (`probes.off_hours_start`/`off_hours_end`, coordinator local time,
  weekends all day). Check on a laptop left on overnight that it is refreshed then and not during the day.
- Record their OS and GPU mix in [docs/long-lead.md](../long-lead.md) first.

## Not built yet: peer probes (D-25)

Node-to-node tests were left out of Sprint 5 on purpose:

- **Placement does not need them yet.** With llama.cpp RPC the head talks to every worker (hub and spoke). Every
  token crosses node ↔ head links only, and S5.2 measures exactly those. Clusters within a subnet use relayed
  figures, an upper bound.
- **They need two nodes that can reach each other**, and the campus network blocks server → Wi-Fi connections
  (test-fleet.md). That is the very case a test would have to cover.
- **They need trust between nodes:** today each agent's tunnel accepts only the coordinator's certificate.

When they are needed (stage engine S15–17, or clusters that must separate rooms on one subnet):

1. The coordinator gives each agent the pinned certificates of its likely neighbours (same subnet, a few at a
   time), in the heartbeat reply, only when a test is wanted (enrollment, network change, admin request).
2. The agent's tunnel accepts those pins for the bandwidth test only, never for the worker stream.
3. The agent dials the neighbour's tunnel, runs the same protocol (`agent/src/bulk.rs`) and the RPC
   DEVICE_COUNT timing, and uploads `net_edge` records (`method: tunnel_bulk`). The clusterer then prefers them
   over relayed figures, and `clusters.min_mbps` starts to apply.
4. Off by default, rate-limited, governor-gated like the coordinator's test.

## Sprint 7: replicas, Ollama clients, throttle and batching

1. **Replicas across machines.** On each node, put `llama-server` beside `ggml-rpc-server` (the llama.cpp build
   in test-fleet.md builds both). Start the coordinator with `IDLEMESH_MODEL_DIR` pointing at its models.
   `python scripts/pilot.py deploy --route replica --replicas 2`, then `pilot.py bench`. Expected: two nodes
   download the model (watch `replica model ready` in their logs), the deployment's stages each hold all
   layers, and requests spread over both (the Grafana **Requests** row shows `· replica`).
2. **The official Ollama client across machines** (S7.4 acceptance). Already checked in process on the dev PC
   (`test_ollama_client.py`, client 0.6.3). Still to do over the network: `pip install ollama`, then
   `ollama.Client(host="https://<coordinator>:8765", headers={"Authorization": "Bearer <key>"}, verify=<cert>)`
   with `.list()`, `.chat(model=..., messages=[...], stream=True)` and `.pull("qwen2.5-0.5b-q8")`. The bare
   Ollama CLI cannot send the key (D-32).
3. **Throttle on a GPU node** (S7.8 acceptance). On the Linux server (A6000) start a replica, keep a request
   generating, and run `idlemesh-agent throttle --pid <llama-server pid> --duty 0.03 --seconds 60` while
   `nvidia-smi --query-gpu=utilization.gpu --format=csv -l 1` runs. Target: GPU use 2-5% while tokens keep
   arriving. On the Mac, watch `sudo powermetrics --samplers gpu_power`. Then sit at a laptop that serves a
   replica: the governor drops to the yield level within a second, and a video or a scroll should stay smooth.
4. **Batching on GPU nodes** (S7.7). `python experiments/batching/np_throughput.py --model <gguf> --np 1 2 4 8 16`
   on the Linux server and the Mac, then on a 7B-class model. Raise the slot default (D-34) if 8 slots keep
   each reply above about 20 tokens/s.
5. **Grafana:** the **Requests (S7)** row (latency percentiles, by model and route, newest requests).

**Sprint 7 on 2026-12-09** (coordinator on the Windows laptop, Wi-Fi; MacBook Wi-Fi; Linux VM through the tunnel):

- **Step 1, replicas across machines: passes after a fix.** The first `deploy --route replica --replicas 2` never
  settled: each replica was marked lost (`stage connection dropped`, `WORKER_LOST`) about 5 s after `replica
  ready`, and the fleet manager made a new one (`fleet scale-restore`), five deployments in 20 s. Cause: the
  D-43 drop watch on the coordinator's forwarder takes any connection the device closes as a broken stage. True
  for llama.cpp RPC, but llama-server closes idle HTTP keep-alive connections after 5 s. Fixed in 4ae2803:
  replica forwarders do not report drops (a lost replica node is still found by heartbeats and probes). The
  real-agent replica and fleet tests (`test_replica_agent.py`, `test_fleet_agent.py`), which had failed the same
  way on the dev PC, pass with it. After the fix: Mac replica ready in 6.0 s and Linux in 8.2 s, no drops.
  `pilot.py bench --n 10`: 10 of 10 completed, median 65 tokens/s, all on the Mac (requests one at a time go to
  the faster free replica). Four at a time, twice: 8 of 8 completed, 5 on the Mac (153 tokens/s) and 3 on Linux
  (72 tokens/s). `pilot.py status` shows only the first deployment; the API lists both.
- **Step 2, the Ollama client across machines: passes.** `ollama` 0.6.4 on the Linux VM, `https://127.0.0.1:8766`
  (the tunnel) with `verify=` the coordinator's control certificate and a credential made for the test: `list`
  (`qwen2.5-0.5b-q8:latest`), `chat` streamed (20 chunks, first after 0.18 s), `pull` (`success`), and no key
  gives 401. The control certificate names only `difa-coordinator`, `localhost` and 127.0.0.1: a client using
  the coordinator's LAN address (the Mac, at 10.10.128.64) cannot verify it. Follow-up: add the coordinator's
  addresses, or a site name, to the certificate.
- **Step 3, throttle on the A6000: the GPU part passes.** The Linux agent now runs the CUDA build
  (`build-cuda`, `llama-server` and `ggml-rpc-server` built with `-j 4`) under `CUDA_VISIBLE_DEVICES=1 nice -n 10`
  (`start-cuda.sh`); GPU 0 stayed at the other project's 31986 MiB throughout. Mac and laptop paused, one replica
  on Linux (`-ngl 999`, 896 MiB on GPU 1), 400-token requests sent one after another from the laptop.
  `idlemesh-agent throttle --pid <llama-server> --duty 0.03 --seconds 60`, `nvidia-smi -i 1` every 0.5 s:

  | Phase | GPU 1 use (mean, max) | Power | Replies |
  |---|---|---|---|
  | before (15 s) | 59.2%, 87% | 166 W | about 530 tokens/s, 0.8 s each |
  | throttled (60 s) | **2.9%**, 19% | 71 W | **15.3 tokens/s** (two of 400 tokens in 27.8 and 26.8 s) |
  | after (10 s) | 60.9%, 86% | 147 W | back to about 540 tokens/s |

  Tokens kept arriving at 3% duty. Still to do: the Mac with `powermetrics` (needs sudo at the Mac) and a person
  at a laptop that serves a replica. Found on the way: the agent reports both A6000s in its hardware line
  although `CUDA_VISIBLE_DEVICES` gives the worker one; one request's `tokens_per_s` read 5488 (400 tokens,
  0.80 s, TTFT 728 ms), so the rate seems to leave out the first-token wait.
- **Step 4, batching on the A6000 (0.5B q8, 128 tokens each, GPU 1)**
  (`experiments/batching/results/np-20261209T191454Z.md`):

  | Slots | node: aggregate | node: per reply | rpc (loopback): aggregate | rpc: per reply |
  |---|---|---|---|---|
  | 1 | 503 | 512 | 71 | 74 |
  | 2 | 802 | 414 | 74 | 38 |
  | 4 | 1410 | 362 | 101 | 26 |
  | 8 | 1860 | 241 | 149 | 20 |
  | 16 | 2206 | 142 | 158 | 10 |

  With 8 slots each reply is still at 241 tokens/s, far above D-34's 20 tokens/s line, and 16 slots give 4.4x
  the throughput of one. So by D-34's own rule the slot default should rise for GPU replicas; the decision waits
  for the 7B-class run (none is on any machine yet) and the Mac. The rpc rows are llama-server with every layer
  on a loopback rpc-server, the split path's transport.

## Qwen2.5-7B split across the three machines (2026-12-09)

Colin's goal for now: a 7B-class model split across the three workstations, prompted from the command line.

- **Model:** `Qwen2.5-7B-Instruct-Q4_K_M.gguf` (bartowski's single-file conversion; Qwen's own Q4_K_M is two
  split files, which the model manager does not take), 4.68 GB, Apache-2.0, SHA-256 `65b8fcd9…a1423` as
  Hugging Face lists it. Downloaded on the Linux VM, copied to the coordinator laptop, added as
  `qwen2.5-7b-q4km` with `source: local:…`, the licence accepted.
- **Deploy:** `pilot.py deploy --model qwen2.5-7b-q4km --route split --no-prefetch` (prefetch is catalog-only).
  Planner: Linux layer 0, Mac layer 1, laptop layers 2-27 and the output layer (the coordinator's machine);
  ready in 38-41 s. As in S5.6, remote machines get one layer each: a remote stage costs more than it saves.
- **Prompt:** `pilot.py ask --max-tokens 200 "…"` prints the reply when it is done; the Ollama endpoint streams
  (`ollama.Client(host="https://127.0.0.1:8765", headers=…, verify=coordinator-control.crt)`).

| Run | Worker threads (laptop, Mac, Linux) | Reply | Time | Decode (llama-server) | Predicted |
|---|---|---|---|---|---|
| 1 | 1, 1, 3 | 71 tokens | 52.6 s, TTFT 6.0 s | 346 ms/token | 6.46 tokens/s |
| 2 | 12, 6, 3 | 74 tokens | 17.3 s, TTFT 1.3 s | 215 ms/token (4.65 tokens/s) | 4.48 tokens/s |

| 3 (2026-12-10, layers spread, D-45) | 12, 6, 3 | 200 tokens, twice | 39.9 s, 43.6 s | 192 ms/token (5.20 tokens/s) | 8.74 tokens/s |

Run 3: Linux layers 0-4, Mac 5-16, laptop 17-27 and the output layer; ready in 41 s with the weights already on each
machine. Threads for run 3 are those of run 2, not read again.

Every stage runs on CPU: the agent starts `rpc-server` with `-d CPU`, so the laptop's RTX 3500 Ada, the A6000 and
the M1 Pro's GPU take no part in a split. Run 1 was slow because the laptop and Mac workers had one thread each
(see the agent bug below); `--worker-threads 16` and `8` raised them to 12 and 6.

Bugs found and fixed on the way (coordinator):

- A group's own model (S7.5) could not be split: the llama.cpp runtime knew only the built-in catalog
  (`UNSUPPORTED_MODEL`), and after loading it read the catalog again, raised `KeyError` and left `llama-server`
  holding the laptop worker's only RPC connection. Split plans now carry the file and hash (3b041bf, a909922).
- The fleet's copy keeper did not count a split loading through deploy, restored a copy on the laptop alone, and
  that copy took the head's worker (99aea79).

Still open:

- **Agent: worker threads after a pause.** Pausing sets the worker's threads to 1; on resume the worker starts
  before the level is recomputed, and keeps one thread until it restarts. Also, the default ceiling
  (`--worker-threads 4` × `max_cpu_fraction` 0.75 = 3) is low for a 32-thread workstation.
- **GPU stages in splits:** let `rpc-server` use the node's GPU (CUDA, Metal) with VRAM in its budget. This is
  the largest speed-up left; the coordinator laptop could also run its own stage on CUDA (D-42) with a CUDA build.
- `pilot.py ask` uses the group's default deployment and does not stream; `pilot.py status` shows one deployment.

## Sprint 8: federation across two real networks (S8.10)

Needs two coordinators on two subnets, for example the Linux server and the Mac, each with at least one agent.

1. On each coordinator, start it with its control certificate (as `scripts/dev_server.py` does) and read its
   identity: `GET /api/v1/federation` as an administrator (the fingerprint is 16 groups of four hex digits).
2. In each site config, set `federation.name`, `federation.group_id` (the group that serves and forwards) and add
   the other as a peer: its `https://` address and its fingerprint. Restart both.
3. `GET /api/v1/federation` on each: the peer's `state` should be `ok` within a minute, with its models listed.
   A wrong fingerprint shows `unreachable` with "does not match the listed fingerprint".
4. Deploy a model on network B only. From a student on network A, ask for it: the reply streams, the request's
   `started` event says `forwarded to <B>`, and B's database has no message text for it.
5. Deploy the model on both, saturate A (more requests than its slots), and check that requests waiting longer
   than `forward_after_s` run on B, while B's own students are never left waiting for A's (`serve_share`).
6. Kill B's serving agent mid-reply: the reply finishes on A, nothing repeated.
7. Grafana's "Federation" row shows the exchange.

## Results

| Date | Machine | Connection | up Mbps | down Mbps | mbps | Notes |
|---|---|---|---|---|---|---|
| 2026-11-27 | dev PC loopback, relay capped at 60 / 150 Mbps | loopback | — | — | 59.6 / 148.3 | the relay check, not a real link |
| 2026-12-09 09:44 | Linux VM env-colin | laptop Wi-Fi (5 GHz 802.11ax, SKYNET, tx 288 / rx 649 Mbps) → campus → server network | — | — | 266.1 | sweep, reason `first` |
| 2026-12-09 09:56:20 | Linux VM env-colin | same | — | — | 133.0 | `degraded` (half of 266.1) |
| 2026-12-09 09:56:26 | Linux VM env-colin | same | 193.0 | 299.1 | 193.0 | |
| 2026-12-09 10:00:07 | Linux VM env-colin | same | 51.1 | 216.0 | 51.1 | `degraded` |
| 2026-12-09 09:54 | MacBook Pro M1 Pro | Wi-Fi ↔ Wi-Fi (same access point network, 10.10.0.0/16) | — | — | 170.1 | sweep, reason `first` |
| 2026-12-09 09:56:22 | MacBook Pro M1 Pro | same | — | — | 194.9 | |
| 2026-12-09 09:56:28 | MacBook Pro M1 Pro | same | 101.5 | 287.9 | 101.5 | |
| 2026-12-09 10:00:09 | MacBook Pro M1 Pro | same | 42.2 | 247.7 | 42.2 | `degraded` |
| 2026-12-09 | scp of 200 MB from the laptop | as above | — | — | Linux 126, Mac 151 | sanity check: same order as the tunnel test |

**S5.3 and S5.6 acceptance runs, 2026-12-09** (`pilot bench --n 10`, Qwen2.5-0.5B Q8, llama.cpp v0.9.0):

| Layout | Stages | Links at deploy | Predicted (tunnel RTT) | Measured (fit) | Error | Results file |
|---|---|---|---|---|---|---|
| Three machines, laptop as head | Linux 0, Mac 1, laptop 2-23 + output | Linux 51.1, Mac 42.2 Mbps | 45.13 ms/token | 55.19 | **−18.2%** | `pilot-3machine-20261209T170129Z.json` |
| Two machines (Mac paused) | Linux 0, laptop 1-23 + output | Linux 51.1 Mbps | 25.86 | 28.54 | **−9.4%** | `pilot-3machine-20261209T170227Z.json` |
| Mac as head on Wi-Fi (coordinator on the Mac) | laptop 0, Linux 1, Mac 2-23 + output (Metal) | laptop 267.4, Linux 142.9 Mbps | 26.62 | 35.59 | **−25.2%** | `pilot-3machine-20261209T171942Z.json` |
| (laptop alone: `--allow-subset` chose one machine) | laptop 0-23 | — | 15.49 | 20.10 | −22.9% | `pilot-3machine-20261209T170201Z.json` |

All three layouts pass (S4.7: −42.8% on three machines, −34.5% on two). Every remote stage showed
`link=... (tunnel_test)` and `bw=... (decode_probe)`. The planner gives the remote machines one layer each: on
these links a remote stage costs more than it saves. In the Mac-as-head round the plan from heartbeat round trips
said 154 ms/token, because the Linux VM's heartbeats were relayed twice over Wi-Fi (VM → SSH tunnel → laptop →
Mac); the round trips timed through the tunnels at load gave 26.6. With `--allow-subset` the planner prefers one
machine, so the two-machine layout is the Mac paused and no `--allow-subset`.

**The Mac as coordinator needs Local Network permission too.** Its Python got `No route to host` to the laptop's
worker once it had run about 20 s, like the agent. Started in Terminal.app (`open -a Terminal
run-coord.command`), whose permission covers what it runs, it reached both workers.

**S5.5 in Grafana, 2026-12-09** (Grafana 13.2.5 in Docker, the dashboard as committed): the **Network map renders**
(Colin's screenshot): the coordinator in grey, the three nodes coloured by cluster with name, subnet and link
figure, an edge from each to the coordinator (its RTT shows on hover). Every panel of the row returns frames of the
expected shape through Grafana's query API (nodes 4 rows, edges 3; table 3; bandwidth 8; RTT 51; probe health).
Stopping the Mac's agent and asking for a bandwidth test: `NET_PROBE_FAILED` (count 2) in Probe health at the
next minute. Grafana draws its own legend over the bottom-left node (no option hides it). The map shows the
laptop and the Linux VM on `127.0.0.0/8`: see S5.1.

**S5.1 on 2026-12-09** (items 1, 2 and the coordinator half of 4; items 3 and 4 need a laptop moved):

- **Subnets.** The first run showed the laptop and the Linux VM on `127.0.0.0/8`: each reaches the coordinator
  over loopback (the coordinator itself, or the reverse tunnel). Fixed in the agent (a289584): a loopback
  coordinator gives the default route's subnet. Now: laptop `10.10.0.0/16`, Mac `10.10.0.0/16`, Linux VM
  `10.100.0.0/18`, all correct.
- **Network change, coordinator side.** The Linux agent's subnet change (127/8 to 10.100.0.0/18) made the
  coordinator test its link at once: `link bandwidth measured`, `reason=network_changed`, 323.9 Mbps.
- **Clusters.** Three clusters, one per machine. Linux is on another subnet, so it never joins (D-24, as
  designed). The laptop and the Mac share a subnet and a room, but their relayed RTT is 29.4 ms (laptop 2.9 +
  Mac 26.5), far above `max_rtt_ms: 5`. A direct ping from the laptop to the Mac on the same Wi-Fi gave 11 to
  142 ms (average 72, 20 pings, no loss).
- **Finding: on Wi-Fi, RTT cannot place machines in rooms.** Its jitter (tens of ms) swamps any room-to-room
  difference, so no `max_rtt_ms` value gives clusters that match rooms. The default was not changed: 5 ms is
  right for wired LANs (D-22), and keeping Wi-Fi machines apart suits placement, because a split across two
  Wi-Fi radios pays that jitter on every token. If Wi-Fi rooms ever need to be grouped, it needs another signal
  (the access point's BSSID, or an owner-set location), not a larger threshold.
- **Network change, agent side (item 4), 10:56.** Colin plugged the Windows laptop into Ethernet on another
  campus subnet with Wi-Fi left on. Windows identified the network at 10:56:14. The agent logged
  `network changed: 10.10.0.0/16 -> 10.101.192.0/24` and the coordinator logged `node changed network` at
  10:56:11, a few seconds after the cable went in (well inside the minute). There was no retest: this laptop is the
  coordinator's own machine and has no tunnel, so its link is never tested (`due=first`, blocked). The Linux VM's
  change earlier in the day showed the retest (`reason=network_changed`).
- **Found: a second interface can cut the coordinator off from its nodes.** With the Ethernet cable in, Windows
  routed traffic for the Mac (10.10.128.18) out of Ethernet from 10.101.192.223, and the campus network dropped
  it: bandwidth tests failed (`NET_PROBE_FAILED`, empty detail), and so did ping and ssh. The Mac's heartbeats
  carried on, because the Mac opens them over Wi-Fi. So a coordinator with two networks can look healthy in
  heartbeats while it cannot reach a node's tunnel. A site coordinator should have one wired interface; the
  empty error detail should name the timeout (follow-up).
- **Link degradation (item 3), 11:00 to 11:15.** Baseline at Colin's desk (signal 89%, 1201 Mbps): the Mac's link
  280.8 and 313.8 Mbps. Colin then carried the coordinator laptop away from the access point; it roamed to another
  access point (channel 153 to 44, then 48 and 120) and fell to 65%, 34% and 37% signal (216, 72 and 9 Mbps).
  **`LINK_DEGRADED metric=rtt_ms` fired** for the Mac (24.6 to 44.0 to 113.6 ms) and the Linux VM (44.8 to 69.5
  to 395.1 ms); pings to the Mac ran 42 to 699 ms. **No bandwidth figure was taken away from the desk:** the first
  test hung, and the agent, which serves one test at a time, held it for its 120 s limit and closed the next ones
  without answering. The coordinator reported those as "has no built-in bandwidth test; update the agent", and
  the timed-out test with an empty reason; both messages are fixed (they now name a test still running and the
  time limit). The fleet manager then moved the deployment onto the Mac, which blocks link tests. The bandwidth
  form of `LINK_DEGRADED` was seen earlier the same day when the coordinator's upload fell (S5.2 rows: Linux
  193.0 to 51.1, Mac 101.5 to 42.2). The reverse tunnel to the VM dropped while the laptop roamed and could not
  come back while the VM still held the old session's port; the tunnel command now has `ConnectTimeout=15` and
  `ServerAliveCountMax=3` (test-fleet.md).
- **Follow-up for the agent:** answer a second bandwidth test with a "busy" reply instead of closing, so the
  coordinator can say so directly; and end a test early when the coordinator has gone (no bytes for 15 s)
  instead of holding the slot for 120 s.

**S3.1 on the MacBook, 2026-12-09** (agent without `--assume-idle`; `idlemesh-agent idle --watch` once a second):

| Time | Action | Reading | Agent log |
|---|---|---|---|
| 10:46:04 | locked, untouched (auto-lock) | `session_locked: true`, 712 s since input, `idle` | |
| 10:46:45 | Colin unlocks and uses it | `session_locked: false`, 0 s, `active` | `node state: idle -> active`, contribution 0.06 -> 0.02 (`user_activity`) |
| 10:47:21 | Ctrl+Cmd+Q | `session_locked: true`, 0 s, `idle` at once | `node state: active -> idle` |
| 10:47:25 | lid closed | `lid_closed: true` | `lid closed` |
| 10:49:43 | lid opened | `lid_closed: false`, still locked, `idle` | `lid opened` |

A lock makes the node idle at once, without waiting `idle_after_s`. Caffeine was running, so the Mac stayed awake
with the lid closed and heartbeats went on. Without it, a closed lid on power and with no external display puts the
Mac to sleep: the agent stops, and the coordinator sees missing heartbeats (the S2.5 wall-clock gap on waking).

S5.2 on 2026-12-09: every node got a figure, `NET_PROBE_FAILED` 0. The limit is the coordinator laptop's Wi-Fi
**upload** (`up_mbps`, 42 to 266 Mbps within 15 minutes, both links falling together at 10:00), while the nodes'
uploads to it stayed at 216 to 299 Mbps. A coordinator on Wi-Fi makes every link figure follow its own radio:
a real site coordinator belongs on a wired server. Rounds 1 and the sweep store only the final figure (`mbps`,
the slower direction), so their up and down columns are empty.

## When done

Remove the dev PC's temporary firewall rule (test-fleet.md):
`Remove-NetFirewallRule -DisplayName "IdleMesh coordinator (dev)"`.
