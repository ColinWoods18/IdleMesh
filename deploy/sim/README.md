# Simulated fleet (Docker)

One coordinator and several agents, each in its own container, on several subnets with shaped links. Use it
for the Sprint 5 checks ([sprint5-hardware-checks.md](../../docs/runbooks/sprint5-hardware-checks.md)) and
anything else that needs "many machines" while the real ones are unavailable. Everything is real except the
hardware: the real agent, real `ggml-rpc-server`/`llama-server`/`llama-bench` (llama.cpp v0.9.0, CPU), real
mTLS tunnels, real enrollment and the real coordinator in llama.cpp mode.

## What it is good for, and what it is not

| Good for | Not for |
|---|---|
| S5.1 subnets and clusters (2 subnets by default) | Windows and macOS idle, power, sleep (all nodes are Linux) |
| S5.2 bandwidth test against known caps (`tc netem rate`) | Absolute speed: every node shares the laptop's CPU |
| S5.4/S5.5 clustering, `LINK_DEGRADED`, `NET_PROBE_FAILED` | GPU nodes (all CPU) |
| S5.3/S5.6 prediction error: model vs. measured on shaped links | Real Wi-Fi behaviour (netem is a rough stand-in) |
| Churn: pause, kill, move between subnets; replicas, recovery | The hardware profiler: containers see the host's CPUs and RAM |

Two simplifications to keep in mind when reading results:

- **Both directions are shaped, the delay once.** A node's upload takes its whole `netem` line (delay, jitter,
  loss, rate); its download takes the same `rate` only, through an `ifb` device, so the round trip carries the
  delay once. Set `netem_in` on a node for a different download (an asymmetric link), or `""` to leave it at
  Docker speed. Loss and jitter apply to the upload only.
- **Nodes run with `--assume-idle`** (containers have no keyboard). Set `assume_idle: false` on a node to use the
  agent's headless idle path instead (`idle_after_s` is 60 s in [site.yaml](site.yaml)).

## Start

Needs Docker Desktop and the coordinator's Python dependencies on the host (`pip install -e .`).

**The usual way: one command that cleans up after itself.**

```bash
python deploy/sim/sim.py check --no-build   # up, the runbook checks, then down and Docker's VM stopped
```

`check` starts the fleet, waits for every worker, runs `network`, a bandwidth test per node, `deploy` and `bench`,
then always runs `down`, even when a step fails or you press Ctrl+C. Docker Desktop's VM (`vmmemWSL`) is stopped
too, unless other containers are running in Docker: then it names them and leaves Docker running (`--release`
stops it anyway, `--keep-docker` never). `--keep` leaves the fleet up to look around; `--n` sets the bench size.

**By hand:**

```bash
python deploy/sim/sim.py up        # first time: builds llama.cpp and the agent, downloads the 0.5B model
python deploy/sim/sim.py status    # containers, devices, the network view
```

**Nothing outlives its lifetime.** Every container runs under `timeout`: after `--hours` (default 2) it gets a clean
stop signal, then is killed 30 s later, and it does not restart. A fleet forgotten after `up` stops by itself; a
container restarted by `pause`/`restart`/`move` starts a fresh lifetime. `--hours 0` means no limit.

`up` builds both images, starts the coordinator on `https://127.0.0.1:18765`, creates a group (passphrase in
`deploy/sim/.data/owner-passphrase`), writes a `node.yaml` with a fresh enrollment code for each node, and
starts the nodes. Running `up` again is safe: it enrolls only nodes the coordinator does not know yet.

The fleet is described in [fleet.yaml](fleet.yaml): subnets, and per node its subnet, CPU and memory limits,
owner memory cap, and `netem` link. Edit it and run `up` again.

Default fleet (kept within a 4 GB budget; it shares the PC with other work): `lab-a-1`, `lab-a-2` (fast wired,
one cluster; 1 GB each) and `wifi-1` (6 ms with jitter and loss, 80 Mbit: too slow to join a cluster; 0.6 GB). One CPU each.

**The coordinator's machine** (`coordinator_host` in fleet.yaml, D-42): `coord-host` is an agent in the
coordinator's own network namespace, standing for the beefier central machine each network gets (here only 0.6 GB, for the budget). Its worker stays
on loopback (no tunnel, no shaping), and the coordinator runs with `IDLEMESH_LLAMACPP_LOCAL_DEVICE=coord-host` and
`IDLEMESH_LLAMACPP_LOCAL_BACKEND=rpc`, so placement gives it the output layer and the logits never cross a link.
Remove the entry to make every stage remote. `netem` and `move` refuse it.

## Running the runbook against it

Use `sim.py pilot ...` wherever the runbook says `python scripts/pilot.py ...`. It signs in for you and points
pilot at the simulated coordinator.

```bash
python deploy/sim/sim.py pilot devices                 # wait for worker=running everywhere
python deploy/sim/sim.py pilot network                 # subnets, clusters, link=NN Mbps (step 1)
python deploy/sim/sim.py pilot bandwidth-test wifi-1   # expect about 80 Mbps
python deploy/sim/sim.py pilot deploy --allow-subset   # step 2: placement with measured links
python deploy/sim/sim.py pilot bench --n 10 --network "lab=docker wifi=netem"
```

Churn and network events:

```bash
python deploy/sim/sim.py netem wifi-1 delay 6ms 2ms rate 20mbit   # degrade a link (both ways), then test it:
python deploy/sim/sim.py pilot bandwidth-test wifi-1              #   LINK_DEGRADED (below half the last figure)
python deploy/sim/sim.py netem --down "rate 5mbit" wifi-1 delay 6ms rate 20mbit   # a slower download:
                                                                  #   the test's up_mbps (coordinator to node)
python deploy/sim/sim.py netem wifi-1 off                         # remove the shaping
python deploy/sim/sim.py pause lab-a-1                            # a frozen machine; unpause to bring it back
python deploy/sim/sim.py kill lab-a-2                             # a machine powered off mid-reply
python deploy/sim/sim.py move wifi-1 lab-a                        # step 4.4: new subnet, `network_changed` test
python deploy/sim/sim.py logs coordinator -f                      # or a node's name
```

**Power-off test** (a node gone mid-reply, [docs/design/sudden-departure.md](../../docs/design/sudden-departure.md)):

```bash
python deploy/sim/sim.py pilot deploy --route replica --replicas 2   # two copies, so the reply has somewhere to go
python deploy/sim/poweroff.py --mode cut      # power cut: link drops everything, then frozen (also: freeze, kill)
```

It prints how long the reply stopped, when the coordinator noticed, whether the reply finished without repeating
anything and whether the next request works, saves `sim-poweroff-*.json` in the results folder, and brings the node
back. A whole-model replica needs about 0.8 GB, so keep `cap_gb` at 0.9 on the nodes that hold one.

**Grafana** (runbook step 3): in `deploy/grafana/.env` set `IDLEMESH_URL=https://difa-coordinator:18765` and
`IDLEMESH_CONTROL_CERT` to `deploy/sim/.data/pilot/coordinator-control.crt`, and get a key with
`sim.py pilot metrics-key`. Then start Grafana as its README says.

## Stop

```bash
python deploy/sim/sim.py down               # stop, and delete everything the run wrote
python deploy/sim/sim.py down --keep-data   # keep node disks, database and enrollments for the next `up`
python deploy/sim/sim.py down --release     # stop Docker's VM even if other projects' containers are running
python deploy/sim/sim.py clean              # down, plus the fleet's images, build cache and agent test volumes
```

`down` deletes what the run wrote: the containers, every node's disk (its enrollment and its copy of the model),
the coordinator's database, and the enrollments and session in `deploy/sim/.data`. The next `up` enrolls afresh.
It also gives the laptop its memory back: once the fleet is down it stops Docker Desktop's VM, so `vmmemWSL`
exits, unless other projects' containers are running. Start Docker Desktop again before the next `up`.

Nothing starts at boot (D-21). The images (`idlemesh-sim/*`, about 0.4 GB) and the model in
`deploy/sim/.data/models` stay until `clean`.

## Memory guard

Most of what `vmmemWSL` holds during a build or a run is Linux's file cache, which the VM gives back to Windows
only when idle (2026-12-08: 5.5 GB during a build, of which the build itself was capped at 2 GB). Every build runs
under a guard that hands the cache back every 15 s and stops the build if `vmmemWSL` stays over 4.5 GB, other
projects' containers included. Run the same guard beside tests on a running fleet; it takes the fleet down if
memory stays over the limit, and returns once the fleet is down:

```bash
python deploy/sim/sim.py guard            # --limit-gb 4.5 by default
```

The power-off tests use a smaller fleet, `fleet-poweroff.yaml` (3.35 GB of limits, no `wifi-1`).

## Disk

Docker keeps everything in one disk file (`%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx`) that only grows:
deleting images frees space inside it, not on Windows. On 2026-12-08 it reached 237 GB, filled C:, and Docker's VM
died mid-run. So:

- `up` and every build refuse to start with less than 20 GB free.
- Builds run in a builder of the fleet's own (`idlemesh-sim-builder`, 2 GB memory limit), whose cache is trimmed
  to 6 GB after every build; the images a rebuild replaces are deleted; other projects' build cache is never
  touched.
- `down` deletes the run's data; `clean` deletes the rest.

To give space inside the file back to Windows: quit Docker Desktop (`docker desktop stop --force`), run
`wsl --shutdown`, then in an administrator PowerShell run `diskpart` and enter
`select vdisk file="%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx"` and `compact vdisk`. Do not use
`attach vdisk`: it leaves the file attached to Windows and Docker cannot start until it is detached
(`Dismount-DiskImage`, as administrator).

## Sizing

The dev laptop has 16 GB of RAM and 24 threads, shared with Windows and VS Code. Cap Docker's WSL VM in
`%USERPROFILE%\.wslconfig` so a runaway build or fleet hits the VM's limit, not the host's:

```ini
[wsl2]
memory=4GB
processors=8
swap=2GB

[experimental]
autoMemoryReclaim=dropcache
```

then `wsl --shutdown` and start Docker Desktop again. Without it the VM may take half the RAM, and an unbounded
parallel build (24 compile jobs) once used all of it and took VS Code down. `autoMemoryReclaim` hands memory
back to Windows once a build finishes; without it `vmmemWSL` keeps the build's page cache for a long time.

- **Memory budget (hard):** every container has a hard limit (no swap), the coordinator's included, and
  `memory_budget_gb` in fleet.yaml (4 GB) caps their sum: `sim.py` refuses a bigger fleet. `up` also refuses to
  start unless Windows has the fleet's limits plus 1 GB free. Together with tests and builds on Windows this keeps
  testing within 6 GB of the 16 GB dev PC, which also runs other work. A container that reaches its limit is
  killed by Docker (a node "powered off"); the host is never touched.
- **Memory handed back:** `down` drops the VM's file cache (model files, images) even when other projects'
  containers keep Docker running, so `vmmemWSL` shrinks back to what those containers use.
- **Build:** `up` compiles with 1 job (`--jobs N` to change; each job can use about 1 GB of the budget).
- **Fleet:** a split worker of the 0.5B model needs a few hundred MB and a whole-model replica about 0.8 GB, so only
  `lab-a-1` and `lab-a-2` (1 GB, cap 0.9 GB) can hold a replica. Speed figures from this fleet mean little: one
  CPU per node, shared with the PC.
- **Disk:** images and build cache live in `%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx`, which grows
  and does not shrink by itself. `docker system df` shows what is in it; `docker builder prune` frees the cache.
