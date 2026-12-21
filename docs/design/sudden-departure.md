# Sudden departures: a node powered off mid-reply (S9 proposal)

Status: **reviewed by Colin (2026-12-08); being built on branch `sudden-departure`.** Decision D-43. Colin's
answers to the three questions are under "Decided" at the end. Part D (operating system notices) is built with
the Windows work that follows.

## The requirement

A student's reply must survive a node that goes away **with no warning at all**: a laptop's power button held
down, a battery reaching 0%, a cable pulled, a lid closed on a laptop set to sleep. Nothing may crash, and the
reply must finish on another node from where it stopped. A power-off can take under a second, so the design
cannot rely on the node saying anything as it goes (Colin, 2026-12-08).

So the design starts from a node that just goes silent. Advance notice, when the operating system gives it
(shutdown, sleep, log-off), is used to act sooner, but nothing depends on it.

## What happens today (measured)

On the simulated fleet (`deploy/sim`, two replicas of Qwen2.5-0.5B on `lab-a-1` and `lab-a-2`), a reply was
started and its node taken away after 15 tokens. Three ways of going:

- **cut**: a power cut. The node's link drops every packet, then the node freezes: nothing answers at all.
- **freeze**: the node hangs. Its kernel still answers TCP, so connections look alive.
- **kill**: the node's processes die and its network goes; the coordinator's connection is refused at once.

| Route | Mode | Reply | Reply stopped for | Noticed after | Then |
|---|---|---|---|---|---|
| 2 replicas | cut | completed, nothing repeated | **11.0 s** | 10.7 s (heartbeat timeout) | the node came back; its copy did not |
| 2 replicas | freeze | completed, nothing repeated | **13.7 s** | 13.2 s (heartbeat timeout) | the same |
| 2 replicas | kill | completed, nothing repeated | 0.6 s | 0.16 s (connection refused) | the same |
| 1 replica left | freeze | **failed** (WORKER_LOST) after 14.8 s | n/a | about 14 s | the student lost the reply (from the coordinator's log; this run's file was not saved) |
| 1 replica left | kill | **failed** (WORKER_LOST) after 1.0 s | n/a | under 1 s | the next request went to the dead node and failed 10 s later |
| split (lab-a-2 + coordinator's machine), no standby | cut | **failed** (WORKER_LOST) after 34 s | n/a | about 13 s | the re-plan onto the nodes left crashed (out of memory) |

Results: `experiments/llamacpp-feasibility/results/sim-poweroff-*-20261208*.json`.

What this shows:

1. **A silent node is noticed only by the heartbeat timeout** (`heartbeat_unassign_s` = 15 s, heartbeats every
   5 s). A power cut or a freeze leaves no error to react to: the coordinator's stream just waits (its read
   timeout is 300 s). A clean kill is noticed in a fraction of a second.
2. **Recovery itself works**: the reply moved and continued from the streamed text with nothing repeated
   (S8.3), in every run where another copy existed.
3. **A lost copy is never restored.** After each test the node came back healthy, but the fleet stayed at one
   copy until a person deployed again. A second departure then lost the reply.
4. **A split model has nowhere to go.** Without a standby, the reply waits for a re-plan and reload
   (`recovery_wait_s` = 20 s). Here the reload failed: the planner gave the coordinator's machine more than it
   could hold (see "Other bugs found" below).

## The design

Five parts. Parts A to C do not need the departing node to do anything.

### A. Notice silence in about 2 seconds, from the coordinator's side (1b)

- **Stall watchdog on every running reply.** The coordinator already times every token. During decoding, a
  reply silent for longer than `max(stall_floor_s, stall_factor × the deployment's recent p95 gap between
  tokens)` is suspect: by default `max(1.5 s, 5 × p95)`, about 1.5 s at the speeds we see. While the prompt is
  still being read (before the first token), the limit is the predicted prompt time × 3, with a floor of 5 s,
  so long prompts are not mistaken for a dead node.
- **A suspect node is checked, not condemned.** The coordinator sends a probe straight to the node through its
  existing tunnel (a TLS ping on the tunnel connection, 500 ms timeout, two tries). A node that answers is
  alive and only slow: the reply keeps waiting, and the slow-down is logged. A node that does not answer is
  **lost** at once: all its deployments go out of service, and every reply on them moves (S8.3). This is the
  same path a heartbeat timeout takes today, just sooner.
- **Overdue heartbeats trigger the same probe**, even with no reply running. A node one and a half intervals
  late (7.5 s) is probed, so the fleet's view is fresh before the next request is placed. The 15 s timeout
  stays as the backstop.
- **No new work to a suspect node.** A node with a probe in progress or an overdue heartbeat gets no new
  requests. In the kill test, the next request went to the dead node and failed 10 s later.
- **Timeouts everywhere, so nothing hangs.** TCP keepalive on the coordinator's side of every tunnel (idle 2 s,
  interval 1 s, 3 probes). A split's head llama-server can block forever on a silent RPC peer; when a stage is
  lost, the coordinator stops that llama-server (it does this today on unload) and never waits on it.

Expected: a power cut mid-reply noticed in about 2 to 3 s instead of 11 to 14 s, and the reply continuing on
another copy within about 3 to 4 s.

### B. Always somewhere to continue (3)

Noticing quickly only helps if there is another place to go.

- **Restore copies after a loss.** When a deployment is lost, the coordinator plans a replacement as soon as a
  node can hold it, including the node that went away once it is back. Today this only happens for split models
  (S8.4) and for models deployed with `autoscale` (S8.9).
- **A minimum number of copies for each model in use**: `fleet.min_copies`, 2 by default, plus a free slot when
  the queue is busy. A model with one copy is shown as at risk in `pilot status` and Grafana.
- **Split models get a warm standby by default** when the fleet has room (S8.4 is opt-in today), and the
  coordinator's own machine, which stays on, holds the output stage (D-42 already does this).
- **Safe re-plans.** A reload must not crash its nodes: placement counts each node's working memory (llama.cpp's
  compute buffers), not only its share of the weights. A reload that fails tries again without the node that
  failed.
- **When there is truly nowhere to go**, the reply does not just disappear. The text already streamed is
  kept, the student sees "the model is being restored" (a `recovering` event), and the reply continues if a copy
  is ready within `recovery_wait_s`. Otherwise it ends with WORKER_LOST, with the partial text saved and a retry
  button.

### C. Batteries

- **Today:** by default a node on battery does not contribute at all. With `--allow-battery` it stops at 30%
  and resumes at 40%.
- **Add:** a laptop on battery that is serving and drops below its stop level, or whose battery is falling
  fast (estimated under 10 minutes left), **hands its replies off** the way a node whose owner comes back does
  (S8.2), instead of stopping its worker. Unplugging a laptop that may not serve on battery does the same: the
  worker keeps going for the few seconds the handoff takes, then stops.
- A battery that dies anyway is just a power cut, and part A handles it.

### D. Advance notice when the operating system gives it (1a, best effort)

The agent listens for the operating system saying it is about to shut down, restart, sleep or log off, and for
the lid closing, and at once sends the coordinator a `leaving` message (one HTTPS call with a 1 s timeout). The
coordinator moves the node's replies at once, without waiting for the watchdog.

- Windows: `WM_QUERYENDSESSION` / `WM_ENDSESSION`, `WM_POWERBROADCAST` (`PBT_APMSUSPEND`).
- macOS: `NSWorkspaceWillPowerOffNotification`, `NSWorkspaceWillSleepNotification` (IOKit sleep notices).
- Linux: systemd-logind's `PrepareForShutdown` and `PrepareForSleep`, with a short delay lock so the message
  gets out.

If the message never arrives, part A notices the silence. No part of this depends on it.

### E. A returning owner (2)

When the owner comes back to a busy node, a reply moves at once if another copy has room, and finishes slowly
on the throttled node only when there is nowhere else. Today (S8.2) the coordinator picks whichever it estimates
is faster. The owner's machine should be freed as soon as possible, and a node with its owner back is also more
likely to be switched off soon.

### Not now (4)

Sending long replies to nodes likely to stay idle, and draining nodes likely to leave a few minutes early,
need real idle data from campus machines. Left for later.

## As built (branch `sudden-departure`)

| Part | Where | Notes |
|---|---|---|
| A. Stall watchdog | `scheduler.py` (`_consume`, `Served.stall_limit`), `api/liveness.py` | Tokens are read with a deadline; on silence the scheduler calls the watchdog, which probes every remote node of the deployment (`TunnelManager.alive`: one TLS handshake, which the agent's own process must answer). A deployment being probed takes no new work (`Served.suspect`). A cancel now acts at once, mid-silence. |
| A. Lost node | `liveness.device_gone` | Every deployment on the node goes out of service (`departures` kind `lost`, reason "did not answer a probe"); placement leaves the node out until its next heartbeat (`app.state.lost_devices`). |
| A. Late heartbeats | `liveness.maybe_probe_late` | From the liveness monitor: a node serving work whose heartbeat is 7.5 s late is probed. |
| A. Keepalive | `transport.keepalive` | On the coordinator's side of every tunnel connection: idle 2 s, interval 1 s, 3 probes. A split's stage connections: idle 2 s, interval 5 s, 9 probes, and the same 47 s for data never acknowledged (D-51). |
| A. A split waits a little (D-51, 2026-12-21) | `liveness.patience`, `liveness._unanswered` | A split with no other copy of its model must load again without a lost node: 13 minutes for gpt-oss-120b, after one missed probe during a 9 s hiccup. So its silent node is probed about every second for a share of the load time (`split_wait_share`, 0.1), at most `split_wait_s` (45 s); a heartbeat, or a piece of the reply, also counts as an answer. A deployment with a standby or another copy, and every replica, still moves at once. The check runs beside the reply, which goes on the moment tokens come again. The heartbeat timeout grows by the same wait, and the lease an agent gets grows to 60 s, so the node keeps its worker meanwhile. |
| B. Copies kept | `fleet._keep_copies`, table `kept_copies` | The copies deployed, raised to `min_copies` of the fleet window in force. A loss brings the fleet pass forward (`fleet.soon`). Replicas are restored on another eligible node; splits get a standby (or, with none left, a new split). A restore with no room retries after 30 s, doubling up to 10 minutes, and at once when a lost node sends a heartbeat again (`fleet.retry_now`). Extra copies are released when idle after `fleet_scale_down_s`. |
| B. `recovering` event | `scheduler._execute` | Sent the moment a reply starts moving, before another copy is found. |
| C. Leaving for power | `agent/src/leaving.rs`, `yielding.py` | The agent keeps its worker up to `battery_handoff_s` (15 s, at most 20; sent with the governor settings), reporting contribution reason `leaving`; the coordinator moves every reply at once and releases the deployment. A battery with under about 10 minutes left at its current drain counts as low (`BATTERY_LOW`). |
| E. The owner first | `yielding.decide` | A reply moves whenever another deployment of the model has room. |
| D. Operating system notices | `agent/src/os_notice.rs`, heartbeat handler | Windows: a hidden window gets `WM_QUERYENDSESSION` (shutdown, restart, log-off) and `PBT_APMSUSPEND` (sleep), and holds Windows for up to 1.5 s while the agent sends one heartbeat (1 s timeout) with `leaving_for` `shutdown`, `sleep` or `logoff`; then the worker stops. The agent stopping (Ctrl-C, SIGTERM: systemd's shutdown on Linux) sends `stopped` the same way. The coordinator treats the node as lost at once (`liveness.device_gone`); its next heartbeat brings it back. Checked live on Windows (`scripts/os_notice_check.py`, the agent built for Windows): the deployment was out of service 0.23 s after a shutdown notice and 0.11 s after a sleep notice, against the 15 s heartbeat timeout. macOS and Linux sleep notices: not yet. |

Bugs found while measuring (below) are fixed too: a replica stopped by its memory cap fails at once
(`MEMORY_CAP_EXCEEDED`); placement counts a replica's token table (`ModelSpec.embed_bytes`): the 0.5B replica is
now planned at 787 MB against 788 MB measured; owners change their cap with `idlemesh-agent policy --cap-gb`,
and a running agent applies it at its next heartbeat. Two more found in the runs below are fixed too (bugs 5 and 6).

### Measured after the build (simulated fleet, 2026-12-08)

| Case | Before | After |
|---|---|---|
| 2 replicas, power cut mid-reply | 11.0 s pause | **3.2 s** pause (noticed after 2.8 s); completed, nothing repeated, next request fine |
| Lost copy restored | never | 62 s at first, waiting for the cut node: the only other node with room. With the retry when the node is back: **12.1 s** |
| 2 replicas, freeze | 13.7 s pause | **3.4 s** pause (noticed after 3.0 s); completed, nothing repeated; copy back after 12.1 s |
| 2 replicas, kill | 0.6 s pause | 1.0 s pause (noticed after 0.5 s); completed; copy back after 42.4 s (the killed node boots and loads the model from cold, as after a real reboot) |
| Split with a standby (lab-a-1 + coordinator's machine; standby on lab-a-2), cut | no standby could be tested | completed, nothing repeated, **3.2 s** pause; next request fine. The new standby took 72 s: its first load crashed (bug 6), then waited out the 30 s retry. With bug 6 fixed: **3.1 s** pause, completed, new standby ready after **12.0 s** |
| Split, no other copy (lab-a-1 + lab-a-2), cut | failed after 34 s; the re-plan crashed the coordinator's machine | **failed in under 0.5 s** (WORKER_LOST), nothing crashed, the next request refused at once (MODEL_UNAVAILABLE); the split was back 14.1 s later |

Each case above ran once. Then the acceptance runs, five of each (2026-12-09, results `sim-poweroff-*-20261209T*`),
with bugs 7 and 8 fixed:

| Case (2 replicas) | Must | Five runs |
|---|---|---|
| cut | completes, nothing repeated, pause ≤ 4 s | all completed, nothing repeated; pause 3.55 to 3.59 s; copy back after 12.0 to 12.1 s |
| freeze | the same | all completed, nothing repeated; pause 3.01 to 3.07 s; copy back after 12.1 s |
| kill | completes, pause ≤ 1 s | all completed; pause 0.53 to 0.58 s; copy back after 42.2 s (cold boot and model load) |
| slowed, 500 ms each way | no false "lost" | never called lost; all completed on the slowed node; the next request completed |

A cut now pauses 3.6 s, not 3.3 s: the probe waits up to 1.5 s for a connect (bug 7), still under the 4 s target.

Split with a standby, five cuts: three valid runs completed with a 3.6 to 3.7 s pause and the standby back in 14 s.
One failed: an earlier cut of the node holding only the standby had broken the standby's stage connection, and
the reply moved onto it (bug 8, fixed since). The split runs are to be repeated with that fix: the three-node fleet
needs 4.35 GB free on this machine, and it had 3.6 GB.

Stage memory of a split, measured against the plan (bug 2): layers 0-8 planned at 229 MB, peaked at 175 MB; layers
9-23 with the output layer planned at 481 MB, peaked at 419 MB. Placement no longer under-counts.

## How we will know it works (acceptance, on the simulated fleet)

Run `deploy/sim/poweroff.py` five times for each mode:

| Case | Must |
|---|---|
| 2 replicas, cut and freeze | every reply completes, nothing repeated; longest pause **≤ 4 s** |
| 2 replicas, kill | every reply completes; longest pause ≤ 1 s |
| After any of these | the next request never goes to the lost node; the lost copy is back within 60 s of a node with room being ready |
| Split with a standby, cut | the reply completes; longest pause ≤ 6 s |
| Split, no other copy and no room | the reply ends within `recovery_wait_s` with WORKER_LOST and its partial text saved; nothing hangs and no process crashes |
| A node slowed (not dead) by `netem delay 500ms` | no false "lost": its replies finish there |

What the simulated fleet cannot show: real operating system shutdown and sleep events, batteries, and Wi-Fi
dropping. These wait for the real machines.

## Other bugs found while measuring

1. *(Fixed.)* **A replica stopped by its node's memory cap leaves the deployment "loading" for up to 6 hours**
   (`prefetch_timeout_s`): the coordinator never fails it. The agent reports the stop; the coordinator should
   fail the load at once with the reason.
2. *(Fixed.)* **Placement under-counts memory.** The 0.5B replica needs about 788 MB, but placement put it on nodes
   capped at 750 MB. A split put 183 MB of layers on a node capped at 300 MB, and the worker crashed
   (`std::bad_alloc`). The replica part was the token table; the split crash was bug 6.
3. *(Fixed: `idlemesh-agent policy`.)* **An owner cannot change the memory cap after enrollment.** It is kept in the agent's state file, and the
   agent has no command to change it (`node.yaml` is read only at enrollment). The simulated fleet works around
   this in its entrypoint; real owners need a setting.
4. *(Fixed.)* `pilot deploy` labels a replica's only node "the coordinator's own machine" (display only).
5. *(Fixed.)* **A node stopped at its memory cap stayed out of service until its owner raised the cap.** After a cap
   kill the agent would not restart its worker below the size it had reached, even when the coordinator then took
   the work away: an empty stage is tiny. Seen when an owner lowered a cap under a running model. The agent now lifts
   the block when its assignment changes (`Worker::new_assignment`); the node was back about 10 s after the kill
   and the coordinator re-planned the model around it.
6. *(Fixed.)* **The agent's hard memory limit was stricter than the cap.** On Linux it is `RLIMIT_DATA`, which counts
   memory reserved, not used: an rpc-server holding a 289 MB stage reserved 446 MB and used 328 MB, against a
   450 MB cap. A third load in the same process went over and the worker aborted (`std::bad_alloc`), so the
   standby's first restore failed. With the fix the same stage reserved 450.6 MB and loaded. The OS limit now sits a quarter above the cap (`worker::os_limit_bytes`); the
   watchdog still holds memory in use to the cap. Windows' job limit counts committed memory and gets the same margin.
7. *(Fixed.)* **A node behind a slow link was declared lost.** With 500 ms of delay each way, a reply's first token
   took over 1.5 s, the watchdog probed, and the probe (a TLS handshake: two round trips, 2 s) gave up after 1 s.
   The probe now times the TCP connect and the handshake apart (`TunnelManager.alive`): the connect may take
   1.5 s, since a powered-off node never connects, and the handshake then gets three times what the connect took.
   A frozen node connects at once and never answers, so it still fails in about 1 s.
8. *(Fixed.)* **A standby broken while idle stayed "ready".** A node cut while it held only a standby came back,
   but the coordinator's TCP keepalive had already closed the standby's stage connection, and llama.cpp never
   reconnects one. Nothing noticed until a reply moved onto it and failed. The tunnel forwarder now reports a
   connection the device's side ended (`liveness.tunnel_dropped`): the deployment goes out of service at once and
   a broken standby is replaced by a standby.

## Decided (Colin, 2026-12-08)

1. **Two copies only in busy waking hours.** One copy is enough overnight and after hours. The busy hours are
   fleet windows in the site config for now; the software learns each node's behaviour over time and will set
   them later. So `min_copies` is a window setting: 2 in the daytime window, 1 otherwise.
2. **About 2 to 3 s before giving up on a silent node** (1.5 s of silence, then a probe of 500 ms, two tries),
   adjustable in the site config if it causes trouble.
3. **A laptop unplugged when it may not serve on battery keeps its worker running for at most 10 to 20 s** while
   its replies move: `battery_handoff_s`, 15 s by default, never more than 20.
## The questions as asked

1. **Two copies of each model in use by default** (`fleet.min_copies: 2`): this halves how many different models
   a small fleet can serve at once. Is that the right trade-off, or should the second copy only be kept in busy
   hours?
2. **How quickly to give up on a silent node.** 1.5 s of silence, then a probe with 500 ms timeout, two tries.
   Quicker is possible, but a node that is only slow (a busy Wi-Fi link) would be abandoned more often. Is about
   2 to 3 s right?
3. **Unplugging a laptop that may not serve on battery**: keep its worker running on battery for the few
   seconds a handoff takes (proposed), or stop at once as today?
