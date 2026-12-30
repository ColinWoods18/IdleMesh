# IdleMesh sprint plan

The development map for [PROJECT_PLAN.md](PROJECT_PLAN.md). Decisions (D-xx) are in
[changes.md](changes.md).

Sprints are **numbered, not dated**. Each one ends when its goal is met and demoed. Work at whatever
pace suits the moment.

- **Sprints 1–10** are planned in detail.
- **Sprints 11 and later** are placeholders, to be detailed about two sprints before they start.
- **Phases** of [PROJECT_PLAN.md](PROJECT_PLAN.md) §5: Phase 1 is S1–S6, Phase 2 is S7–S11, Phase 3 is S12–S20;
  Phase 4 is tracked under the long-lead items. PROJECT_PLAN's checklists carry the sprint IDs.
- **Goal (D-45):** a model too large for one machine, spread over about 10 of them, as the first proof.
- **Serving small models (D-44):** replicas first; a split is for a model too large for one node, on wired nodes.

## Working agreement

| | |
|---|---|
| Sprint length | No fixed length. A sprint closes when its goal is met, or when we decide to re-scope it. |
| Team (assumed) | 1–2 developers: Colin, with Michael as reviewer and approver |
| Ceremonies | Planning at the start, a demo and review at the end, and a one-line retro in the sprint log |
| Story IDs | `S<sprint>.<n>`. Carry-overs keep their ID and are marked ↪ in the next sprint. |

**Definition of done**

- Code merged to `main` with tests; `pytest`, `cargo test` and `clippy` green in CI.
- Docs updated, and a `changes.md` entry for any decision or behaviour change.
- **Observability (D-11):**
  - new code emits structured logs that carry the request, node and deployment IDs;
  - every new failure mode has an error code and a metric;
  - no prompt or response text ever appears in logs or telemetry.
- Demoed.

## Roadmap at a glance

```mermaid
flowchart LR
  subgraph P1["Phase 1 · Nodes, profiler, data"]
    S1["S1 Foundations,<br/>logging, CI"] --> S2["S2 Windows idle<br/>+ telemetry pipeline"] --> S3["S3 macOS/Linux idle,<br/>GPU profiler, Grafana"] --> S4["S4 Agent service,<br/>crash reports, test fleet"] --> S5["S5 Network probes<br/>+ graph"] --> S6["S6 Availability predictor<br/>· Phase 1 exit"]
  end
  subgraph P2["Phase 2 · Serving and the student service"]
    S7["S7 Replica serving,<br/>Ollama API, request metrics"] --> S8["S8 Campus queue, yield,<br/>recovery, fleet scaling"] --> S9["S9 Sign-in, roles,<br/>web chat"] --> S10["S10 Signed installers,<br/>update channel"]
  end
  subgraph Later["Placeholders"]
    S11["S11 Splits ·<br/>Phase 2 exit"] --> S12["S12 Security"] --> S13["S13 Pilot 1"] --> S14["S14 Admin and<br/>support dashboard"] --> S15["S15–17 Stage<br/>engine (D-09)"] --> S18["S18 Experiments"] --> S19["S19 Building<br/>pilot"] --> S20["S20 Paper"]
  end
  S6 --> S7
  S10 --> S11
```

| Sprint | Goal | Observability work in this sprint (D-11) | Serves |
|---|---|---|---|
| 1 | Approved, committed, CI green on 3 OSes; long-lead items started | Structured logging foundation, IDs that follow a request across components, error-code catalog | Foundations |
| 2 | Windows idle monitor, telemetry pipeline; **data collection starts** | Telemetry ingest; agent buffers telemetry on disk while offline | P1: idle data |
| 3 | macOS and Linux idle, GPU and backend profiler, Grafana | Node health metrics and dashboards | P1: profiler, ≥2 OSes |
| 4 | Agent runs as a service; 3–5 test machines collecting data | Crash reports, remote diagnostic bundle, log rotation | P1: ≥5 nodes |
| 5 | Network probes, network graph, clusters | Network metrics and probe-failure errors | P1: graph and clusters |
| 6 | Availability predictor in placement; **Phase 1 exit** | Predictor accuracy tracked as a metric | P1 exit |
| 7 | Single-node replica serving, Ollama API, customer-supplied models | Per-request performance events and stage timings | P2: serving |
| 8 | Campus-scale queue, yield-don't-leave, request-level recovery, fleet scaling | Recovery, yield and drain metrics; scheduled benchmark canaries; alerts | P2: fault tolerance |
| 9 | University sign-in, roles, web chat MVP | User-facing error IDs that support can look up | Student service |
| 10 | Signed one-click installers | Version inventory, staged rollout, remote config and rollback | D-07, D-08 |
| 11+ | Placeholders | Support dashboard (S14), opt-in vendor support channel (Phase 4) | P2 exit, P3, P4 |

## Long-lead items (start in sprint 1, track every sprint)

These depend on other people and can take a long time. **On the back burner for now** (Colin's call,
after Sprint 1): engineering goes first, and each item is picked up before the sprint that needs it.

| Item | Needed by | Owner | Status |
|---|---|---|---|
| Michael's approval of the restructure and D-01 to D-12 | S1 | Colin → Michael | **Done** (2026-11-19) |
| Test fleet: 3–5 machines (≥1 Mac, ≥1 NVIDIA PC, ≥1 CPU-only) with owners' consent | S4 | Colin | **Started:** dev machines on all three OSes now (Windows PC, macOS laptop, Linux server over SSH). 8 laptops held back for later sprints; their OS and GPU mix to record in [docs/long-lead.md](docs/long-lead.md) |
| Campus IT: workstation opt-in policy, firewall rule for the tunnel port, and the antivirus/EDR product used | S4 (policy), S10 (antivirus) | Colin | Open |
| University privacy office: student data (FERPA), retention, **and what operational telemetry may be collected** (D-11) | S4 (telemetry), S9 (chat) | Colin | Open |
| Campus single sign-on: an OIDC or SAML app registration with IT | S9 | Colin | Open |
| Code-signing certificates: Windows Authenticode and an Apple Developer ID | S10 | Colin / FAIRlab | Open |
| University IP and tech transfer conversation; written agreement on Michael's code | Before any commercial step | Colin, Michael | Open |

---

## Sprint 1 · Foundations, logging and approval

**Goal:** the reworked repo is approved, committed and green in CI on Windows, macOS and Linux. The
logging foundation is in place before any new feature code, and every long-lead item has started.

| ID | Story | Acceptance |
|---|---|---|
| S1.1 | Michael reviews changes.md, the overview page and the plan | Approval or requested changes recorded in each changes.md entry's Status line |
| S1.2 | Commit and push the restructure | On `main`; history kept (`git log --follow` works on moved files) |
| S1.3 | Fix the Windows key-permission gap: restrict the coordinator's private key to its owner with an ACL | The key test passes on Windows (adapted to check the ACL) |
| S1.4 | Integration tests find `idlemesh-agent.exe` on Windows | They run on Windows when the build exists, instead of being skipped |
| S1.5 | CI with GitHub Actions on a Windows, macOS and Ubuntu matrix: `pytest`, `cargo test`, `cargo clippy` | Green on all three; required before merging |
| S1.6 | **Structured logging, agent:** the `tracing` crate, JSON lines, levels, a size-capped rotating file, and spans carrying `node_id`, `deployment_id`, `request_id` | Existing `eprintln!` and log calls converted; a log line is parseable JSON |
| S1.7 | **Structured logging, coordinator:** JSON logs carrying the same IDs; capture llama-server and rpc-server logs with the IDs attached | One request can be followed from coordinator to agent to worker by its `request_id` |
| S1.8 | **Error-code catalog** (`docs/error-codes.md`): stable codes shared by coordinator and agent (DIFA codes such as `WORKER_LOST` and `PARTITION_MISMATCH` carry over) | Every error path returns or logs a catalogued code |
| S1.9 | **Redaction rules:** no prompt or response text, tokens, keys or usernames in file paths; tests enforce them | A test fails if a known secret or prompt string reaches a log |
| S1.10 | `docs/licenses.md` first pass: Python and Rust dependencies, llama.cpp, and the observability stack (D-11 licence notes) | Every dependency listed with its licence and obligations |
| S1.11 | Draft `proto/` contracts, including telemetry, crash and diagnostic messages; review only | Reviewed; they become the shape of the HTTPS/JSON payloads now (D-06) |
| S1.12 | `config/example.site.yaml`: idle thresholds, probe schedules, caps, log level, telemetry interval, retention, `org_id`/`site_id` | Loaded by the coordinator |
| S1.13 | Start every long-lead item in the table above | Each has a named contact and a first message sent |

**Demo:** CI green on three OSes; one request traced end to end through JSON logs.

**Status at sprint review** (details in [changes.md](changes.md), "Sprint 1"):

| ID | Status |
|---|---|
| S1.1 | ✅ Approved by Michael (2026-11-19); recorded in every changes.md entry |
| S1.2 | ✅ Merged to `main` (PR #1) with history kept |
| S1.3 | ✅ Owner-only ACL on Windows for coordinator keys **and** the agent's state file; tests check the ACL |
| S1.4 | ✅ Agent-driven tests now run on Windows (74 → 102 tests passing, 0 failing) |
| S1.5 | 🟡 CI runs on Ubuntu, Windows and macOS. Still open: make CI required before merging (`main` is not protected yet), and run the real llama.cpp tests in CI: they skip there (no llama.cpp build or model), which is how the replica bug fixed in 4ae2803 reached `main` |
| S1.6 | ✅ Agent JSON log file with rotation, codes and IDs. IDs come from a process-wide context rather than `tracing` spans: one agent serves one node, and the context also covers the tunnel and prefetch threads |
| S1.7 | ✅ Coordinator JSON logs; a request is followed from coordinator to agent by `request_id` (`scripts/trace.py`, tested end to end). Worker output is tagged with the deployment and active requests; checked on hardware once a llama.cpp build is on the dev machines |
| S1.8 | ✅ `contracts/error-codes.json` + generated `docs/error-codes.md`; tests on both sides |
| S1.9 | ✅ Redaction on every line, enforced by tests in both components |
| S1.10 | ✅ `docs/licenses.md` generated; all 219 dependencies permissive; CI checks it |
| S1.11 | ✅ Drafts in `proto/idlemesh/v1/` accepted as the starting shape. A separate review was dropped: Colin has explicit permission to proceed. They change as the code needs |
| S1.12 | ✅ `config/example.site.yaml`, loaded and validated by the coordinator |
| S1.13 | ⏸ Deferred. Approval done and dev machines on all three OSes in hand. Items 3–7 are on the back burner while engineering moves ahead; drafts stay in [docs/long-lead.md](docs/long-lead.md) |

**Demo status:** the end-to-end trace works (`scripts/trace.py`); CI runs on Windows, macOS and
Ubuntu and is required before merging to `main`.

**Sprint 1 is closed.** The long-lead items (S1.13) carry over as deferred, not blocking.

## Sprint 2 · Windows idle monitor and telemetry pipeline

**Goal:** a Windows workstation reports idle samples that the coordinator stores, reliably, even
through outages. Idle-data collection starts and keeps running from here on.

| ID | Story | Acceptance |
|---|---|---|
| S2.1 | Agent `idle` module (Windows): `GetLastInputInfo` → `seconds_since_input`, session active or locked, CPU utilisation | Unit tests; a manual check shows idle seconds reset on input |
| S2.2 | Windows power status probe (replaces "unknown") | AC, battery and percentage correct on a laptop |
| S2.3 | `IdleSample` telemetry (PROJECT_PLAN §6): batched, `schema_version`, pseudonymized `node_id`, `org_id`/`site_id` | Coordinator ingest endpoint and SQLite tables; schema tests |
| S2.4 | **Telemetry pipeline:** one ingest path for samples, events and errors; **on-disk buffering in the agent** when the coordinator is unreachable (bounded size, oldest dropped first, drops counted) | Unplug the network for an hour → no data lost within the buffer limit |
| S2.5 | Node states `idle / active / sleeping / draining / serving` | State machine tests; state changes logged as events |
| S2.6 | Local consent record v0, covering idle data **and** diagnostics (D-11) | Coordinator refuses telemetry without consent |
| S2.7 | Leave the dev machine collecting continuously | Data accumulating for the Phase 1 exit |

**Demo:** the dev machine's idle timeline; an outage test with a full backfill.

**Status** (details in [changes.md](changes.md), "Sprint 2"):

| ID | Status |
|---|---|
| S2.1 | ✅ Idle seconds, lock state and CPU use; unit tests. `idlemesh-agent idle --watch` for the manual check on the dev PC |
| S2.2 | 🟡 Decoding unit-tested; reads AC on the dev laptop. The on-battery check is deferred (Colin, 2026-11-20): most nodes will be plugged in |
| S2.3 | ✅ Ingest endpoint, SQLite tables, schema version, pseudonymous node key (D-16), `org_id`/`site_id`, retention |
| S2.4 | ✅ On-disk buffer, capped, oldest dropped first, drops counted; end-to-end outage test passes with no gap. Error events still travel as log lines; `ErrorEvent` records ↪ S3.5 with node health |
| S2.5 | ✅ State machine and sleep detection with tests; changes logged and sent as events |
| S2.6 | ✅ Consent record v0 (D-15); the coordinator refuses telemetry without it |
| S2.7 | 🟡 Runbook and timeline script ready ([docs/runbooks/dev-collection.md](docs/runbooks/dev-collection.md)); **start collection on the dev PC** |

## Sprint 3 · macOS and Linux idle, GPU profiler, Grafana

**Goal:** idle data, hardware profiles and node health from all three OSes, visible in Grafana.

| ID | Story | Acceptance |
|---|---|---|
| S3.1 | macOS idle: IOKit `HIDIdleTime`; lid and sleep events | Tested on the Mac |
| S3.2 | Linux idle: logind `IdleHint`, with a fallback for headless machines | Tested on Ubuntu |
| S3.3 | Hardware profiler: CPU, RAM, unified memory, GPU model and VRAM (NVML or `nvidia-smi`; Metal on Mac) | Profile in the device registry |
| S3.4 | Backend detection (CUDA, Metal, Vulkan, CPU), plus the existing llama-bench decode probe | Backends listed per node; probe result used by placement |
| S3.5 | **Node health metrics:** CPU, GPU, memory, temperature where available, disk free for the model cache, agent uptime, worker restarts, cap kills, tunnel errors | `NodeHealthSample` stored; counters never reset silently |
| S3.6 | Grafana: node list, idle heatmap by hour of the week, node health panels, error-rate panel by error code | Dashboards committed under `deploy/` |

**Demo:** Grafana showing data from 2 or more OSes, including an induced error appearing by code.

**Status** (details in [changes.md](changes.md), "Sprint 3"):

| ID | Status |
|---|---|
| S3.1 | ✅ IOKit `HIDIdleTime`, CoreGraphics lock state and lid (`AppleClamshellState`) through the C APIs; lid changes sent as events, sleep found as a wall-clock gap (S2.5). Builds and passes on CI's macOS runner. On the MacBook (M1 Pro, macOS 15.5): seconds since input match `ioreg`'s `HIDIdleTime` (173 s and 173.8 s), lid open and unlocked read correctly, and the agent reports Metal. **Lock and lid on the MacBook (runbook §4):** input set `active` at once; Ctrl+Cmd+Q read `session_locked: true` within a second and the node went `idle` straight away, before `idle_after_s` ran out; closing the lid read `lid_closed: true` and logged `lid closed`, opening it `lid opened`. Heartbeats did not stop, because Caffeine kept the Mac awake; a sleeping Mac shows as missing heartbeats, the S2.5 wall-clock gap |
| S3.2 | ✅ logind for local graphical sessions; headless fallback from terminal input and wtmp. Verified on the Linux server (headless: idle time matched its last terminal input) |
| S3.3 | ✅ CPU, RAM, unified memory, GPUs with VRAM (`nvidia-smi`, `system_profiler`, Windows CIM, Linux sysfs) in every heartbeat and the device registry. Verified on the dev PC (RTX 3500 Ada) and the Linux server (2× RTX A6000) |
| S3.4 | ✅ CUDA, Metal, Vulkan and CPU detected per node; the existing decode probe still feeds placement |
| S3.5 | ✅ `NodeHealthSample` and per-code error counts from agents; the coordinator counts its own codes. Counters restart only with `agent_uptime_s`. Diagnostics consent required |
| S3.6 | ✅ [deploy/grafana/](deploy/grafana/): Docker Compose, Infinity data source on a read-only metrics API (D-18), generated dashboard. Demo run with Windows and Linux nodes and an induced error shown by code |

## Sprint 4 · Agent as a service, crash reports, diagnostics; test fleet live

**Goal:** 3–5 real workstations run the agent as a service, and when something breaks on one of them,
we can find out why without visiting it.

| ID | Story | Acceptance |
|---|---|---|
| S4.1 | Run the agent as a service: Windows service, launchd daemon, systemd unit (install scripts for now) | Survives a reboot with no logged-in terminal |
| S4.2 | Enrollment from a config file (groundwork for the installer wizard) | Service starts and enrolls using `config.yaml` |
| S4.3 | **Crash reports:** an agent panic hook records the backtrace, version, build hash, OS and redacted config, and uploads it on the next start; worker crashes (llama.cpp exit codes and the log tail) are reported the same way | A forced panic and a killed worker each appear on the coordinator with their context |
| S4.4 | **Remote diagnostic bundle:** an admin requests diagnostics → the agent packages recent logs, versions, probes, health and redacted config → uploads to the coordinator. Requires the node's consent. | A bundle is retrieved from a test-fleet node without touching it |
| S4.5 | Remote log level: an admin can raise one node's log level for a limited time, after which it reverts automatically | A debug window opens and closes automatically |
| S4.6 | Deploy to the test fleet, following the campus IT guidance | ≥3 nodes reporting; ≥5 by the end of S6 |
| S4.7 | Re-run the legacy three-machine test on current `main` (handoff backlog item 1) | Heartbeat fix confirmed on hardware; drain checks 4a–4f recorded |
| S4.8 | OS memory limits (Windows Job Objects, Linux cgroups) to back up the 250 ms watchdog | The worker can't exceed its cap, even briefly |
| S4.9 | **Contribution governor v0 (D-12):** a level from 0.0 to 1.0, from the idle-duration ramp, time windows (overnight or weekends) and admin and owner settings; applied through CPU priority, thread count and memory cap; reported in heartbeats and `IdleSample` | Level rises with idle time and drops within about 1 s on input; every level change is logged with its reason |

**Demo:** crash a worker on a fleet machine and diagnose it entirely from the coordinator.

**Status** (details in [changes.md](changes.md), "Sprint 4"):

| ID | Status |
|---|---|
| S4.1 | 📐 Design only, by decision (Colin, 2026-11-20: no auto-start until much later): [docs/design/agent-service.md](docs/design/agent-service.md). Service plus a session helper on Windows and macOS |
| S4.2 | ✅ `idlemesh-agent run --config node.yaml` enrolls on first start, then runs; tested end to end |
| S4.3 | ✅ Agent panics and worker crashes become crash reports (backtrace or exit status, last output, version, build hash, redacted config), uploaded when reachable. Forced panic and killed worker both tested; worker restarts back off |
| S4.4 | ✅ Bundle requested by an admin, built and uploaded by the agent. Retrieved from the Linux server without touching it |
| S4.5 | ✅ Debug window opens, writes debug lines, and closes by itself (also on the node if the coordinator is unreachable) |
| S4.6 | ✅ Dev PC, Linux server and MacBook reporting (3 nodes; the Linux server and the Mac through SSH tunnels: see [docs/runbooks/test-fleet.md](docs/runbooks/test-fleet.md)). The Mac enrolled from a node config file |
| S4.7 | ✅ Three-machine run with llama.cpp v0.9.0 (Windows CPU, Linux CPU, Mac Metal as head): ready after 32 s, 10/10 requests, drain checks 4a–4f all pass with the Mac as the target. **Open:** prediction error −42.8% (−34.5% on two machines; target ±30%), because CPU workers have no decode probe and are planned from defaults (moved to S5) |
| S4.8 | ✅ Job Object on Windows (also ends the worker if the agent dies), `RLIMIT_DATA` on Linux; refusal tested on both. macOS keeps the watchdog |
| S4.9 | ✅ Governor v0 with idle ramp, time windows and owner ceiling; applied through priority, threads and the offered memory; logged with reasons; unit-tested. On hardware: input switches the reason to `user_activity` within the 1 s check and holds the yield level, and going on battery drops it to 0 (`power`). A drop from a high level on input is not yet seen, because the dev PC slept before its 30-minute ramp got far |

## Sprint 5 · Network probes and the network graph

**Goal:** a live latency and bandwidth graph with automatic clusters.

| ID | Story | Acceptance |
|---|---|---|
| S5.1 | Net prober: RTT from each node to candidate heads on the real data path, scheduled and rate-limited | `NetEdge` rows with p50/p95 |
| S5.2 | Built-in bandwidth test through the tunnel, instead of iperf3, so nodes need no extra software (D-07) | Mbps per edge; runs off-hours by default |
| S5.3 | Fill `link_mbps` in placement so the per-token traffic term counts (handoff backlog item 2) | The Wi-Fi under-prediction from Rounds 5 and 7 re-checked |
| S5.4 | Coordinator `graph/`: networkx graph; clusterer v0 (threshold → connected components) | Clusters recomputed automatically; unit tests |
| S5.5 | Network metrics and errors: probe failures by code, link degradation events | Grafana edges and clusters view, with probe health |
| S5.6 | Run the decode probe on every worker, CPU ones included, so placement stops planning them from defaults (found in S4.7) | The three-machine run's speed prediction within ±30% |

**Demo:** the cluster map compared with the real building layout.

**Status** (details in [changes.md](changes.md), "Sprint 5"):

| ID | Status |
|---|---|
| S5.1 | ✅ Coordinator-relayed (D-25): agents report their subnet; the coordinator stores each node's heartbeat RTT to itself only on change or daily; same-subnet pairs get relayed links; clusters never span subnets (D-24). Unit and API tests; the agent's subnet checked on the dev PC. Peer probes (event-driven, off by default) follow once two reachable machines are available. **Real networks (runbook §4):** subnets correct on all three machines after the loopback fix; `network_changed` retest seen; one cluster per machine. On Wi-Fi, RTT jitter (11 to 142 ms laptop ↔ Mac) means no threshold maps rooms, so 5 ms stays. Link degradation and a laptop changing networks still need a machine moved |
| S5.2 | ✅ Built-in bandwidth test served by the agent's tunnel (`agent/src/bulk.rs`), so nodes need nothing extra (D-07): the coordinator times 8 MiB each way after a 1 MiB warm-up and keeps the slower direction. Due on events (first worker start, network change) as soon as the governor allows, otherwise weekly in off-hours (D-27); admin trigger `POST .../devices/{id}/bandwidth-test`. Live-tested against a capped relay (50, 60, 150, 200 Mbps, all within 1-2%). **Real links (2026-12-09):** Linux VM 51-266 Mbps, MacBook on Wi-Fi 42-195 Mbps, no probe failures, scp of 200 MB in the same range (126 and 151 Mbps); degradation flagged on real drops; the coordinator laptop's own Wi-Fi upload sets every figure ([results](docs/runbooks/sprint5-hardware-checks.md#results)) |
| S5.3 | ✅ Placement fills `link_mbps` from the tunnel test (the link to the head, as the follow-up asked), adds its per-token traffic to the stage and to the latency score, and times an untested link at load. Loopback: a 60 Mbps link is now predicted at 127 ms/token instead of 19 (measured 166, −23%). **Acceptance (the Wi-Fi rounds re-checked) waits for the machines:** step 2 of the runbook. **Acceptance on the machines (2026-12-09), all within ±30%:** three machines (laptop head, Linux VM and MacBook one layer each) −18.2% (was −42.8% in S4.7); two machines (laptop head + Linux) −9.4% (was −34.5%); MacBook as head on Wi-Fi (Metal, laptop and Linux one layer each) −25.2% ([results](docs/runbooks/sprint5-hardware-checks.md#results)) |
| S5.4 | ✅ `graph/` package: links from measurements (the worse direction counts), threshold rule (median RTT ≤ 5 ms, and ≥ 100 Mbps once bandwidth is measured), connected components, cluster IDs that survive a node joining or leaving. Recomputed every 5 minutes; changes logged. `net_edge` telemetry records and the admin `GET .../network` view. networkx graph (D-22). Unit and API tests; real measurements wait for S5.1 |
| S5.5 | ✅ `NET_PROBE_FAILED`, `NET_PROBE_REFUSED` and `LINK_DEGRADED` (bandwidth below half the last test, or a heartbeat RTT jump on the same network); network metrics endpoints; Grafana **Network** row: node-graph cluster map, nodes-and-links table, bandwidth and RTT over time, probe health by code. Unit and API tests. **Rendered in Grafana 13.2.5 with the three machines (2026-12-09):** the network map draws the coordinator and the three nodes coloured by cluster with their links; all five panels return data; a stopped agent's `NET_PROBE_FAILED` shows in Probe health within a minute |
| S5.6 | ✅ Every worker probes by default: llama-bench beside the worker, the reference model offered by the coordinator and verified by SHA-256, the benchmark only while the governor allows contribution (D-23). Live-tested on the dev PC. S5.2 and S5.3 are now built, so the acceptance is the three-machine re-run in step 2 of the [runbook](docs/runbooks/sprint5-hardware-checks.md). Estimated before S5.3: the two-machine run goes from −34.5% to about −26%; the three-machine gap is the link traffic S5.3 now counts. **Acceptance on the machines (2026-12-09), all within ±30%:** three machines (laptop head, Linux VM and MacBook one layer each) −18.2% (was −42.8% in S4.7); two machines (laptop head + Linux) −9.4% (was −34.5%); MacBook as head on Wi-Fi (Metal, laptop and Linux one layer each) −25.2% ([results](docs/runbooks/sprint5-hardware-checks.md#results)) |

## Sprint 6 · Availability predictor; Phase 1 exit

**Goal:** placement prefers nodes likely to stay idle; Phase 1 exit criteria met.

| ID | Story | Acceptance |
|---|---|---|
| S6.1 | `predictor/`: per-node idle probability by hour of the week | Probability of staying idle for the next N minutes, per node |
| S6.2 | Offline evaluation (Brier score, calibration) | Notebook in `experiments/analysis/` |
| S6.3 | Placement: an availability term in filter-and-score (C1 v0), plus capacity weighted by contribution level (D-12) | Unit tests; both terms appear in the placement explanation |
| S6.4 | **Predictor accuracy as a live metric:** predicted vs. actual idle time per node, tracked over time | A Grafana panel shows drift |
| S6.5 | Dataset export: anonymised samples and edges, with `docs/telemetry-schema.md` | Reproducible export script |
| S6.6 | **Phase 1 exit review** with Michael: ≥5 nodes, ≥2 OSes, graph and clusters auto-update, ≥2 weeks of idle data | Recorded in changes.md |

**Demo:** placement choosing the more-likely-idle node; the predictor accuracy panel.

**Status** (details in [changes.md](changes.md), "Sprint 6"):

| ID | Status |
|---|---|
| S6.1 | ✅ `predictor/`: per node, per hour of the week, the chance of staying idle for 30, 60 and 120 minutes, shrunk towards the node's and the fleet's rates; refitted hourly; admin endpoint `GET .../devices/{id}/availability` (D-28). Unit and API tests |
| S6.2 | 🔧 `predictor/evaluate.py` (Brier, skill, calibration), `experiments/analysis/predictor_eval.py` and `predictor-evaluation.ipynb`. Run on a synthetic fleet only ([results](experiments/analysis/results/predictor-eval-synthetic-seed1.md)): **the real evaluation waits for two weeks of real samples** |
| S6.3 | ✅ Availability score component, and capacity weighted by contribution level (D-28, D-29); both appear in each score's `components` and `inputs` and in each stage. Unit tests, and an API test where the deployment picks the steadier node |
| S6.4 | 🔧 Accuracy scored out of sample every 6 h into `predictor_accuracy`; `GET /api/v1/metrics/predictor-accuracy`; Grafana row with predicted vs. actual, drift and Brier by node. API tests; **the panels have not been rendered in Grafana yet** |
| S6.5 | ✅ `scripts/export_dataset.py` and [docs/telemetry-schema.md](docs/telemetry-schema.md): consent-filtered, seed-aliased, reproducible (D-30). API tests |
| S6.6 | ⏳ Needs ≥5 nodes on ≥2 OSes and two weeks of idle data: waits for the machines |

## Sprint 7 · Replica serving, Ollama API and request metrics

**Goal:** a request is answered by a whole model on one idle node through Ollama- and
OpenAI-compatible endpoints, and every request leaves a performance record.

| ID | Story | Acceptance |
|---|---|---|
| S7.1 | Agent manages a whole-model `llama-server` worker (replica path, D-05) behind the mTLS tunnel | Starts and stops with idle state; memory cap enforced |
| S7.2 | Router v1: model fits one node → replica; otherwise → split | Decision recorded in the request trace |
| S7.3 | Scheduler dispatches across many deployments | Two replicas serve two queued requests in parallel |
| S7.4 | Ollama endpoints `/api/chat`, `/api/generate`, `/api/tags`, `/api/pull` | Works with an unmodified Ollama client |
| S7.5 | Customer-supplied models (D-10): licence shown, accepted and audited when a model is added | Pulling without accepting is refused |
| S7.6 | **`InferenceEvent` for every request:** queue wait, time to first token, tokens per second, tokens in and out, per-stage timings, predicted vs. actual latency, outcome and error code, model, nodes, versions | Grafana panels for p50/p95/p99 by model and route |
| S7.7 | Measure `-np` batching on one node and over RPC (D-04 follow-up) | Throughput against N, recorded in `experiments/` **A6000 (runbook, Sprint 7 step 4):** 0.5B q8 on GPU 1: 1, 8 and 16 slots give 503, 1860 and 2206 tokens/s, each reply still 241 tokens/s at 8 slots, so D-34's rule points to more slots on GPU replicas; 7B-class and Mac runs to come. |
| S7.8 | **Throttle control in the worker (D-12):** change thread count at run time and pause between decode steps (GPU duty-cycling). Check upstream llama.cpp options first; otherwise use a small patch or wrapper, built in CI with the rest. | At the minimal level GPU use is ≈2–5% while the request still progresses; a measured foreground app stays smooth **A6000 (runbook, Sprint 7 step 3):** a CUDA replica on GPU 1 throttled to 3% duty: GPU use 2.9% (59% before), 71 W (166 W), replies kept coming at 15.3 tokens/s. Mac `powermetrics` and a person at a replica laptop still to do. |

**Demo:** an Ollama client chatting through IdleMesh, with its request visible in the metrics.

**Status** (details in [changes.md](changes.md), "Sprint 7"):

| ID | Status |
|---|---|
| S7.1 | ✅ The agent's worker switches from rpc-server to a whole-model `llama-server` (beside the worker binary) on the same port, behind the same tunnel; the model is downloaded once over the pinned channel and checked; the deployment's API key goes in through `LLAMA_API_KEY` ([design](docs/design/replica-serving.md), D-31). Live test with a real agent and llama-server on the dev PC: served through the tunnel, dropped when the owner paused, killed by a 200 MB cap at 647 MB used. **Across machines (runbook, Sprint 7 step 1):** two replicas (MacBook, Linux VM) ready in 6.0 and 8.2 s; 10 requests one at a time all went to the faster Mac (234 tokens/s), 8 at four at a time spread 5 Mac and 3 Linux, all completed. It found a bug, fixed (4ae2803): the D-43 drop watch took llama-server closing an idle HTTP connection as a lost worker, so each replica was replaced about 5 s after it was ready |
| S7.2 | ✅ Router v1: `route` auto/replica/split; auto serves replicas when an eligible node holds the whole model and can run llama-server, else splits; `require_all` and `prefetch` mean a split. The route and its reason are in the explanation, each request's `started` event and its inference record |
| S7.3 | ✅ Many deployments per group (replicas, splits, models side by side with `replace: false`); the scheduler starts the first waiting request, in fair-queue order, whose model has a free slot. API test: two replicas serve two queued requests at once |
| S7.4 | ✅ `/api/chat`, `/api/generate`, `/api/tags`, `/api/pull`, plus `/api/show`, `/api/ps`, `/api/version`, in Ollama's wire format, with an application credential. API tests against the wire format, and the official Ollama Python client (0.6.3, `test_ollama_client.py`, skipped where it is not installed): list, ps, show, chat streamed and not, generate, and a 401 as `ResponseError`. It found two bugs, now fixed: `"tools": []`, which the client sends on every chat, was refused, and `total_duration` could be 0 on Windows. **Across machines (runbook, Sprint 7 step 2):** client 0.6.4 on the Linux VM, HTTPS to the coordinator on the laptop with its certificate verified: list, chat streamed (first chunk 0.18 s), pull, and 401 without the key. The control certificate names only `localhost` and 127.0.0.1, so a client using the coordinator's LAN address cannot verify it yet (follow-up). The Ollama CLI cannot send a credential (D-32) |
| S7.5 | ✅ A group's own models (D-10): add from Hugging Face, an https URL or a file on the coordinator; refused without `accept_license`, acceptance audited, file checked, spec from its GGUF header. `/api/pull` refuses what nobody accepted. API tests with a real download from a local server |
| S7.6 | 🔧 `inference_events`: queue wait, TTFT, duration, tokens, tokens/s, predicted vs. actual ms/token, route, nodes, outcome, llama-server's timings, versions; metrics endpoints; Grafana **Requests** row (p50/p95/p99 by model and route). API and live tests; **panels not rendered in Grafana yet** |
| S7.7 | ✅ `experiments/batching/`: on the dev PC, 4 slots give 1.9x the throughput (48 to 92 tokens/s) at 26 tokens/s per reply; RPC on loopback costs 5-8%. Recommendation: `slots: 4` for CPU replicas of small models. GPU nodes and larger models wait for the machines |
| S7.8 | 🔧 The agent throttles the worker at run time: duty cycling below level 0.5 (suspend and resume, at least 2%) and CPU affinity following the level. Dev PC: 4.7% CPU at 5% duty; a real llama-server at 3.9% of its speed, still progressing, then recovered. **GPU use (target 2-5%) and a foreground app's smoothness wait for a GPU node:** `idlemesh-agent throttle` |

## Sprint 8 · Campus-scale queue, yield, recovery, fleet scaling and canaries

**Goal:**
- The queue serves many users fairly.
- A node whose user returns **yields instead of leaving**, and no request is lost.
- The fleet scales with demand.
- Slowdowns are caught automatically.

| ID | Story | Acceptance |
|---|---|---|
| S8.1 | Scale the fair queue: configurable limits, per-user quotas and rate limits, `-np` slots as capacity | Load test with simulated users stays fair |
| S8.2 | **Yield, don't leave (C2, D-12):** user activity → governor at the minimal level within about 1 s → `yielding` → no new work → the coordinator chooses between finishing slowly and re-running elsewhere (by estimated time) → handoff, then memory release. The memory-pressure kill is the backstop. | A student touching a busy node sees no lag; the in-flight reply completes; yield and handoff timings measured |
| S8.9 | **Fleet scaling (D-12):** minimum and maximum active nodes, scaled with queue demand and time windows, with warm standbys | Overnight scale-up and an idle-queue scale-down observed; active node-hours tracked |
| S8.10 | **Federation (D-24):** one coordinator per network; coordinators find each other, forward work to another network's cluster when theirs is busy or too small, and return the result when that work has finished. Design first: discovery and trust between coordinators, and what is shared (capacity summaries, not node details). Decided (Colin): work goes to another network when the local cluster is **busy or too small for the model**; chats are not kept where the work ran (D-26). Open: where a student's request enters (their network's coordinator, or one campus address) | Two coordinators on two networks: a request entering one is served by the other's cluster and the reply comes back through the first |
| S8.3 | Recovery: re-run on another replica, continuing from streamed text | A scripted kill mid-reply completes elsewhere |
| S8.4 | Standby deployment for split models; prefetch speeds up the reload | Recovery time measured |
| S8.5 | **Recovery and drain metrics:** departures by type, recovery time, lost tokens, re-runs | These double as the E2 baseline dataset |
| S8.6 | **Scheduled benchmark canaries:** fixed synthetic "golden" prompts per model on a schedule, recording speed and greedy-output match | A regression alert fires when speed or output drifts beyond a threshold |
| S8.7 | Alerts: error-rate spikes, nodes silent, crash loops, queue wait above target | Alerts reach the admin: for now on the coordinator, where an administrator signs in to see them and the logs behind them (Colin, D-35); email or chat webhook later |

**Demo:** unplug a node mid-reply; the reply finishes and the recovery shows up on the dashboard.

**Status** (in progress on branch `sprint-8`; details in [changes.md](changes.md), "Sprint 8"):

| ID | Status |
|---|---|
| S8.1 | ✅ `queue.rate_per_minute` and `queue.daily_output_tokens` per user (429 with Retry-After); slots are capacity (a split is planned for `active_generations` sequences and each request holds one share, which fixed a CAPACITY failure on a second concurrent request). `experiments/load/simulate_users.py`; load test: with heavy users saturating four slots, every light request completes, waits no longer than the heavy ones, and the heavy users share evenly (Jain ≥ 0.9) |
| S8.2 | 🔧 The agent reports at once when its owner returns; a yielding node takes no new work, a reply moves when that beats finishing at the throttled speed, and the deployment is released once drained (`departures` kind `yield` with the time to release). API tests. **"A student touching a busy node sees no lag" needs a person at a real node** |
| S8.3 | ✅ A lost or handed-off request moves to another deployment of its model, continuing from the streamed text (assistant prefill; repeated output dropped), at most 3 attempts. **Live with two real agents and llama-servers: killing the serving agent after 14 tokens, the reply finished on the other node with nothing repeated** |
| S8.4 | ✅ A standby split (`standby: true`) is promoted at once on a loss; without one, the model is re-planned and reloaded on the nodes left; requests in flight continue on the replacement; `reloads` rows with recovery time. API tests. **Live with the Linux server as head and coordinator (2026-12-21 to 24):** gpt-oss-120b, split over four or five machines, re-planned and reloaded on the nodes left when the MacBook dropped, and the reply in flight finished on the replacement; reloads took 10 to 16 minutes (changes.md, "Why that reload took 13 minutes"). D-51 then kept a short silence from causing a reload at all |
| S8.5 | ✅ Metrics `departures`, `recovery-summary`, `recoveries`; Grafana "Recovery and drain" row (not rendered yet); `recoveries.csv` and `departures.csv` in the research export (E2 baseline) |
| S8.6 | ✅ Three fixed synthetic prompts hourly on every idle deployment, holding one slot; a reference per setup (model, route, backend digest, nodes); `wrong` when an answer fails its check (D-52: a right answer in other words is `drift`, recorded only), `slow` below 70% of the usual speed; `CANARY_REGRESSION` and an alert. Admin run-now and reference reset; metrics `canaries`, `canary-runs`; Grafana "Canaries" row. **Live: a real llama-server replica gave the same greedy output twice (39 to 44 tokens/s)** (D-37) |
| S8.7 | ✅ Rules every minute over 15 minutes: `error_spike`, `node_silent`, `crash_loop`, `queue_wait`, and `canary_regression` from S8.6. One active alert per subject, acknowledged by an administrator, resolved when the condition clears; each names where to look next (crash reports, diagnostics, the metric). `GET /api/v1/groups/{id}/alerts`; Grafana "Alerts" row. Kept on the coordinator (D-35) |
| S8.9 | ✅ Models deployed with `autoscale: true` (replicas, D-36) follow the queue between `fleet.min_active_nodes` and `fleet.max_active_nodes`, with `warm_standbys`; fleet windows change the bounds (overnight minimum); idle surplus released after `scale_down_after_s`; active node-hours per hour. **Live with two real agents: a second replica was ready 20.8 s after eight requests arrived and released 5.8 s after the queue emptied** |
| S8.10 | ✅ v1 per the reviewed design ([docs/design/federation.md](docs/design/federation.md), D-38): peers listed by administrators with the control certificate's fingerprint; signed calls and pinned TLS; capacity summaries without node details; a request goes to a peer when its model is not served here or after `forward_after_s` waiting; peers get at most `serve_share` of a model's slots and none while local requests wait; the reply streams back through the origin, and the serving side stores no text; a loss on the peer finishes the reply at home (S8.3); one network boundary at most. **Two HTTPS coordinators on this PC**; with real agents behind both, and on two real networks, not yet |

## Sprint 9 · Sign-in, roles and the web chat MVP

**Goal:** a student signs in and chats in a browser, and any error they hit can be traced by support.

| ID | Story | Acceptance |
|---|---|---|
| S9.1 | Campus SSO (OIDC or SAML), with a local-account fallback for the pilot | Sign-in with a university account |
| S9.2 | Replace DIFA groups and invitations with `org_id`/`site_id` and roles; remove the dead code | Tests rewritten; coverage kept |
| S9.3 | `chat/` web UI: conversations, streaming, queue position, cancel | Usable on desktop and phone |
| S9.4 | **User-facing error IDs:** every error the student sees shows a short reference ID that maps to the request's logs and trace | Support can find the full trace from the ID alone |
| S9.5 | Privacy defaults per the privacy office: private history, retention, no-history mode, telemetry retention. **D-26:** without sign-in a chat is ephemeral and disappears when the student leaves; signed-in users get persistent chat storage tied to their account | An anonymous chat is gone after the session ends; a signed-in user's chats come back on the next sign-in; retention jobs tested for chats and telemetry |
| S9.6 | API keys for programmatic use | A key from the UI works with `/v1` and `/api` |

**Demo:** sign in, queue, chat, then trigger an error and trace it from its reference ID.

**Status** (branch `sprint-9`; details in [changes.md](changes.md), "Sprint 9"):

| ID | Status |
|---|---|
| S9.1 | ⛔ Campus sign-in needs IT (the university's identity provider and an app registration). Local accounts are the pilot fallback and work today |
| S9.2 | ✅ D-56: roles user, professor, admin (any admin can make others admins; the last one stays); priority levels (Superintendent, General by default) skip the queue; People panel and invitation sign-up in the chat; `pilot people`. Groups stay the account space, with org and site from the site file |
| S9.3 | ✅ Web chat at `/chat/`: sign-in, model choice, conversations, streaming, queue position, Stop, error references; phone and dark mode. API tests and a headless-browser run on the dev PC; live on the server at the next restart |
| S9.4 | ✅ `error.reference` (`IM-XXXX-XXXX`) on every error a person sees, the same one on every API for a failed reply; `GET /api/v1/support/references/{ref}` and `pilot reference` give the error, its request and its log lines. API tests |
| S9.5 | ✅ D-26: guests (off by default) and "Don't save this chat" are deleted when left; retention deadlines enforced every minute; history kept 30 days unless the site sets `chat.history_days`. The privacy office's numbers go in the `chat` section when they come |
| S9.6 | ✅ "API keys" in the chat: make, copy once, revoke; works with `/v1` and `/api` |

## Sprint 10 · Signed installers and the update channel

**Goal:** a new workstation joins by double-clicking a signed installer (D-07, D-08), and fixes reach
every node safely without a visit.

| ID | Story | Acceptance |
|---|---|---|
| S10.1 | CI release pipeline: agent (`crt-static` on Windows) and pinned llama.cpp per OS and backend | Release artifacts for every platform and backend |
| S10.2 | Sign everything (Authenticode, Apple Developer ID and notarization) | Installs cleanly with Smart App Control on |
| S10.3 | Windows MSI with a wizard: consent (including diagnostics), limits, coordinator address, enrollment code or QR | Fresh machine to enrolled with no other software |
| S10.4 | macOS `.pkg` and Linux `.deb` with the same flow | Same result on each |
| S10.5 | Silent-install properties for IT push | Unattended install with no prompts |
| S10.6 | **Version inventory:** every node reports agent, llama.cpp and config versions; the coordinator shows which nodes run what | Inventory view; mismatched llama.cpp versions blocked from deployments |
| S10.7 | **Staged rollout and rollback:** signed full-installer updates go to a small canary group first, then everyone, with automatic halt and rollback if crash or error rates rise | A deliberately bad build is halted at the canary stage |
| S10.8 | **Remote configuration:** tunables (limits, thresholds, log level, feature flags) pushed from the coordinator, versioned, auditable, reversible; plus the remote kill switch | A config change rolls out and is rolled back |
| S10.9 | Antivirus check against the campus product, and an IT allowlist document | No detections; allowlist doc in `docs/` |
| S10.10 | Clean uninstall | Nothing left behind |

**Demo:** install on a clean machine; push a fix to a canary node, then to everyone, then roll it back.

**Status** (started on branch `sprint-9`; details in [changes.md](changes.md), "Sprint 10"). Colin, 2026-12-28:
one install by hand, every later update pushed (D-53, [docs/design/updates.md](docs/design/updates.md)).

| ID | Status |
|---|---|
| S10.1 | ✅ `release.yml`, started by hand: Linux and Windows programs at a pinned llama.cpp tag, trusting `contracts/release-keys.txt`; signed on the developer PC |
| S10.2 | ⛔ Needs an Authenticode certificate and an Apple Developer ID (long lead). Until then releases are signed with the D-53 release key, which the agent checks; Windows may warn on the first hand install |
| S10.3 | ✅ as D-48: the per-user one-click `IdleMeshSetup.exe` (consent, memory limit, sign-in choice; setup code inside). No MSI unless IT asks (D-54) |
| S10.4 | 🟡 Linux: `IdleMeshSetup.run`, same flow. macOS: not built yet (the MacBook is the only Mac) |
| S10.5 | ✅ `IdleMeshSetup.exe --silent [--memory-gb N] [--at-sign-in]`, `bash IdleMeshSetup.run --yes [...]`; installers can now be made offline, with codes for up to 100 computers for a year |
| S10.6 | ✅ Nodes report their release, agent, llama.cpp digest (read from the build) and node configuration version; `pilot versions`, `pilot config show`. A different llama.cpp is never placed in a split (exact digest match) |
| S10.7 | 🟡 Built and tested on one machine (real agent and coordinator, both launchers). The first fleet rollout and the bad-build halt wait for the office visit ([office-visit.md](docs/runbooks/office-visit.md)) |
| S10.8 | ✅ Node configuration versions with rollback and audit; kill switch (D-54). API tests |
| S10.9 | ⛔ Needs the campus antivirus product and IT's allowlist process |
| S10.10 | ✅ Uninstall removes everything, every version included (checked on a trial folder) |

---

## Sprint 11 · GPUs across the fleet, spread by design (D-57)

**Goal:** every node uses its GPU where it helps, the coordinator's server included, and the server shrinks out of
the way when someone works on it. Placement spreads each model across the fleet by measured speed, with a cap on any
one machine's share, so the server is one node among many, not the workhorse.

| ID | Story | Acceptance |
|---|---|---|
| S11.1 | **GPU builds in every release:** CUDA (Linux, Windows; runtime libraries inside, notices in THIRD-PARTY-NOTICES) and Vulkan (Linux, Windows) of the fleet's one llama.cpp commit, beside the CPU build; Metal later with the Mac installer | `2026.xx-1` carries all builds; a pushed update brings them to every node; nobody reinstalls |
| S11.2 | **The agent picks its backend:** each GPU is a device with its own worker (CUDA, then Vulkan, then CPU); a start test, falling back to CPU on failure; a decode probe and memory budget per device (GPU memory, owner cap) | `pilot devices` shows each GPU as a device with its backend, speed and budget; a broken GPU driver falls back to CPU with an alert |
| S11.3 | **Load from others, per device:** GPU use and GPU memory of processes that are not IdleMesh (NVML on NVIDIA; Windows GPU engine counters for any vendor; DRM or sysfs on Linux), plus CPU, memory and interactive sessions (logind, SSH) | Starting a GPU job on the server shows as foreign load on that GPU within a second, in telemetry |
| S11.4 | **Shrink and grow back:** foreign load throttles that device at once (decode pauses within about 1 s, D-12); if it lasts past a hold time, its layers move to other nodes and the memory is freed; after a quiet period it is offered again | Colin starts work on the server mid-reply: IdleMesh's use of that GPU falls within 1 s, the layers move within the hold time, the reply completes, and his job gets the GPU memory |
| S11.5 | **Spread placement:** a cap on any one node's share of a model (`placement.max_share`, the server included), layers split by measured speed within the cap, and the extra hops checked against a per-token budget; the coordinator keeps only the output layer (D-42) | gpt-oss-120b placed with no node above the cap; `pilot status` shows the shares; tokens/s measured against the cap |
| S11.6 | **GPU yield on workstations:** the owner's own GPU use (games, CAD, video) counts as activity; GPU memory is freed at handoff | A person starting a GPU program on FALCONPUNCH gets the GPU within the yield window |
| S11.7 | **Measured:** tokens/s, time to first token and per-node load share for gpt-oss-120b before and after; mixed CPU, CUDA and Vulkan splits checked by the golden canary prompts; one Iris Xe node measured on Vulkan against its CPU | A results table in changes.md; Iris Xe kept on CPU unless Vulkan is faster there |

**Demo:** gpt-oss-120b answers across the fleet, GPUs included, faster than 0.39 s/token, with no machine holding
more than its cap. Colin starts a GPU job on the server mid-reply, IdleMesh steps aside, and the reply still finishes.

**Status:** planned (Colin, 2026-12-30). Until S11.3 and S11.4 exist, hand-run work on the server stays on GPU 1.

---

## Placeholders (detail about two sprints ahead)

| Sprint | Working goal | Notes to expand |
|---|---|---|
| 12 | **Phase 2 exit** (D-44) | Students served by replicas across several nodes with recovery measured; a 70B-class model split across ≥3 heterogeneous wired nodes as the test of the split path; kill and drain tests with measured recovery. **Two tiers (D-55):** a request names a tier (frontier or fast) or is routed to one; the web chat shows the choice and the expected wait; many users batched into one split (`-np` over RPC, measured) |
| 13 | Security hardening | Certificate rotation, gRPC + mTLS control (D-06), security review, **telemetry and diagnostic channel security**, state-file permissions |
| 14 | Pilot 1 | 3–5 nodes and a small user group; acceptable-use policy; weekly health review using the dashboards |
| 15 | Admin and support dashboard | Node map, cluster health, idle analytics, model catalog, request metrics, **error and crash browser, diagnostic bundle viewer, rollout status** |
| 16 | Stage engine 1 (D-09) | Prior-art review; layer-range patch (Llama family); equivalence test |
| 17 | Stage engine 2 | `idlemesh-stage` and router; per-stage telemetry from day one; Petals-style layer selection and route choice, weighted by availability ([backend-options §5.5](docs/research/backend-options.md#55-borrowed-from-petals-choosing-layers-and-routes)) |
| 18 | Stage engine 3 | Replay to a replica, KV-state migration **during the yield window** (D-12), E2 notice windows, hard leave vs. yield |
| 19 | Experiments E1–E5 | Baselines (Petals, Parallax, llama.cpp RPC); cost and energy, using the telemetry already collected |
| 20 | Building-wide pilot | Manual and push installs; operations runbook; on-call basics. **Scale target (D-55):** 40–60 people at once, ~100 nodes on 2–3 networks (installers per network), the ~1T frontier model as one split per network plus the fast tier |
| 21 | Paper draft | Workshop target; dataset release |
| 22+ | Phase 4: commercialisation | Licence choice, EULA (D-10), patents, IP agreements, **opt-in vendor support channel for customers' telemetry and diagnostics (D-11)** |

## Risks to watch each sprint

| Risk | Signal | Response |
|---|---|---|
| Campus IT or privacy approvals slip | No reply after two sprints | Escalate through FAIRlab; use lab-owned machines meanwhile |
| Privacy office limits telemetry | Restrictions on what may be collected | Collection is configurable by tier (D-11); drop to the minimum tier, which keeps only operational data |
| Not enough test machines | <5 nodes by S6 | Add lab or loaner machines |
| Antivirus flags the agent | S10.9 detections | Submit false-positive reports, adjust behaviour, rely on manual install (D-08) |
| Telemetry volume grows too large | Coordinator disk or ingest lag | Sampling, aggregation and retention limits; move to a time-series store |
| `-np` batching gives a small gain over RPC | S7.7 results | Lean on replicas; consider bringing the stage engine forward |
| Scope creep | Carry-over above 30% | Cut to the MVP; push polish to the placeholders |

## Sprint log

Fill this in at each review.

| Sprint | Done | Carried over | Retro note |
|---|---|---|---|
| 1 | S1.1, S1.3, S1.4, S1.6–S1.10, S1.12 | S1.2 push and merge, S1.5 first green run, S1.11 review, S1.13 messages sent | Write the logging foundation first: it caught an uncatalogued error code (`COORDINATOR_RESTART`) and a flaky Windows test on day one. |
| 2 | S2.1, S2.3–S2.6 | S2.2 battery check (deferred), S2.7 collection | Pytest unit and smoke suites added alongside; they found an empty-hash login flaw. |
| 3 | S3.2–S3.6 | S3.1 check on the MacBook | The campus network blocks servers from reaching Wi-Fi clients: test agents reach a coordinator on a laptop through SSH tunnels. |
| 4 | S4.2–S4.5, S4.8, S4.9 (S4.1 design) | The governor's yield from a high level on hardware; the speed prediction (S5) | Real llama.cpp runs on two and three machines mispredicted speed by 35% and 43%: CPU workers need the decode probe too. |
| 5 | S5.1–S5.6, all checked on the three machines (2026-12-09) | — | Real links found what loopback could not: macOS Local Network permission, a 127.0.0.0/8 subnet from tunnels, misleading bandwidth-test errors. On Wi-Fi, RTT cannot tell rooms apart. |
| 6 | S6.1, S6.3, S6.5 | S6.2 and S6.4 on real data, S6.6 Phase 1 exit: need ≥5 nodes and two weeks of idle data | Phase 2 started before the Phase 1 exit, by choice: only time and machines are missing. |
| 7 | S7.1–S7.5, S7.7 (A6000 run) | S7.6 Grafana row, S7.7 7B-class run, S7.8 Mac and a person at a replica node | A replica on one A6000 served 2206 tokens/s with 16 slots: replicas first (D-44). |
| 8 | S8.1, S8.3–S8.7, S8.9, S8.10 (code) | S8.2 person at a node, S8.10 on two real networks: both wait until Colin is in the office | The D-43 drop watch broke replicas on real machines; CI never ran those tests. |
