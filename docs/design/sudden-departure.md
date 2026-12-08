# Sudden departures: a node powered off mid-reply (S9 proposal)

Status: **proposal for Colin's review** (2026-12-08). Nothing below is built yet except the measuring tool
(`deploy/sim/poweroff.py`). Proposed decision: D-43.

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

1. **A replica stopped by its node's memory cap leaves the deployment "loading" for up to 6 hours**
   (`prefetch_timeout_s`): the coordinator never fails it. The agent reports the stop; the coordinator should
   fail the load at once with the reason.
2. **Placement under-counts memory.** The 0.5B replica needs about 788 MB, but placement put it on nodes
   capped at 750 MB. A split put 183 MB of layers on a node capped at 300 MB, and the worker crashed
   (`std::bad_alloc`). Same cause as part B's "safe re-plans".
3. **An owner cannot change the memory cap after enrollment.** It is kept in the agent's state file, and the
   agent has no command to change it (`node.yaml` is read only at enrollment). The simulated fleet works around
   this in its entrypoint; real owners need a setting.
4. `pilot deploy` labels a replica's only node "the coordinator's own machine" (display only).

## Questions for Colin

1. **Two copies of each model in use by default** (`fleet.min_copies: 2`): this halves how many different models
   a small fleet can serve at once. Is that the right trade-off, or should the second copy only be kept in busy
   hours?
2. **How quickly to give up on a silent node.** 1.5 s of silence, then a probe with 500 ms timeout, two tries.
   Quicker is possible, but a node that is only slow (a busy Wi-Fi link) would be abandoned more often. Is about
   2 to 3 s right?
3. **Unplugging a laptop that may not serve on battery**: keep its worker running on battery for the few
   seconds a handoff takes (proposed), or stop at once as today?
