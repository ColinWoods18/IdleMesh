# Pushed updates (Sprint 10, D-53)

**Rule (Colin, 2026-12-28):** a node is installed by hand once, with the one-click installer. Every later
change (the agent, llama.cpp, the owner's control program, settings) is pushed by the coordinator. No update
may need anyone at the machine.

So the update channel is in the first installer that ships it, and the one piece that cannot update itself, the
**launcher**, is tiny and frozen.

## Layout on a node

```
<root>/app/
  launcher               (Windows: IdleMesh.exe, Linux: idlemesh)  frozen: never changes after install
  current                text file: the version to run, e.g. 2026.12.28-1
  previous               text file: the version to go back to, if any
  next                   text file: written by the agent when a verified version is staged
  versions/<version>/    everything else: agent, ggml-rpc-server, llama-server, llama-bench, libraries,
                         the control program (Windows UI and runner, Linux control script), manifest.json
  versions/<version>/confirmed   written by that version's agent after its first good heartbeat
<root>/data/             enrollment, settings, logs, caches: never touched by an update
```

The service (Linux systemd user unit) and the sign-in entry (Windows Run key) start the launcher with fixed
arguments. The launcher's whole job:

1. If `next` exists: move `current` to `previous`, `next` to `current`.
2. Run `versions/<current>/` (the control program's `run`), and wait.
3. Exit code 42 means "restart into the staged version": go to 1 at once.
4. If a version without `confirmed` stops abnormally 3 times within 10 minutes, it is broken: put `previous`
   back as `current`, mark the bad version `failed`, and go on. A `failed` version is never started again.
5. Any other exit is passed on, so the service manager's restart rules (and exit 2, "removed by an
   administrator") work as today.

Everything else, including the owner's control panel, lives in a version folder and is updated.

As built:

- **Linux:** `app/idlemesh` is `installer/linux/launcher`, a short bash script. `idlemesh run` (the systemd
  unit's ExecStart) loops over steps 1 to 5 and forwards SIGTERM to the agent; any other command goes to
  `versions/<current>/idlemesh`, the control script, which runs the programs beside it. Failures of an
  unconfirmed version are counted in `app/crashes`, because the service manager restarts the launcher between
  them. `installer/linux/test-launcher.sh` checks it.
- **Windows:** `app\IdleMesh.exe` is the launcher: `--run` (the hidden runner), `--start` and `--stop` stay in
  it, and it runs `versions\<current>\idlemesh-agent.exe` with the arguments it has always used. The control
  window and removal are passed to `versions\<current>\IdleMesh.exe` (the same program, built without the
  embedded files). A later version that needs other agent arguments adds `launch.json` to its folder and a
  launcher that reads it ships with the next hand install; until then the agent's arguments stay as they are.
- Exit 42 because 3 was taken (the agent's memory test).

## A release

`scripts/release.py` (on the developer's PC) makes one release per platform from built programs:

- `manifest.json`: `version`, `platform` (`linux-x86_64`, `windows-x86_64`, later `macos-aarch64`),
  `sequence` (rises with every release), `llama_cpp` (commit and build number), and `files`: name, size,
  SHA-256, executable bit.
- `manifest.sig`: an Ed25519 signature of the manifest's exact bytes, made with the **release key**.

The release key's private half stays on the developer's PC (owner-only file, never on the coordinator). Its
public half is compiled into the agent and the launcher. A compromised coordinator can therefore withhold
updates, but cannot make nodes run code that was not released. A manifest may carry a replacement public key,
accepted only when signed by the current key (key rotation without a reinstall; not built yet: until it is,
the first key is the only one).

The release is uploaded to the coordinator (`pilot release publish <dir>`: `PUT
/api/v1/releases/{platform}/{version}/files/{name}` per file, then `POST /api/v1/releases/{platform}/{version}`
with the manifest and signature), which keeps the files and the signed manifest as they are.
`scripts/make_installer.py build` makes the release of what it built: the installer carries it as the first
version, and the same folder is what nodes already installed are sent.

## Rollout

Restarting an agent always breaks the splits its node is in: the agent carries the worker's RPC traffic
(dial tunnels), so llama-server loses the stage and the model loads again (13 minutes for gpt-oss-120b). An
update therefore has two steps, **stage** and **switch**, and nodes in a split switch together, once.

The coordinator keeps releases and one rollout per platform (`pilot release roll <version>`, `POST /api/v1/rollouts`;
`pilot release halt` is `POST /api/v1/rollouts/halt`; `pilot versions` lists what every node runs):

1. **Stage:** every node the rollout covers finds `update` in its heartbeat reply (version, manifest,
   signature, a download URL per file). It downloads and verifies in the background and reports
   `update_staged`. Nothing restarts.
2. **Switch, free nodes:** a node with no deployment restarts into the staged version at once.
3. **Switch, nodes in a deployment:** the coordinator orders `switch` to all of a deployment's nodes together,
   when every one of them has staged and the deployment has no reply running (it holds new requests for that
   moment, as the canaries do). They restart, report the new version, and the deployment loads again once,
   with the new llama.cpp if the release changes it. Optional `update.window` (for example 02:00-05:00) limits
   when this may happen.
4. **Canary:** the first switch goes to the canary nodes only (default: free nodes; if there are none, the
   smallest deployment). The rest switch when the canaries confirmed and stayed healthy for `update.soak_min`
   (default 30 min: no crash report, no launcher rollback, heartbeats on time).
5. **Halt:** a canary that does not confirm within `update.confirm_min` (20 min), reports a crash, or comes back
   on the old version halts the rollout and raises an alert. Staged copies elsewhere are kept, not used.
6. **Rollback:** `pilot release roll <older version> --older` rolls an older signed release out the same way.

## On the agent

- On an `update`: verify the manifest's signature with the compiled-in key, and that its platform matches.
  Download each file (low priority, resumable, over the pinned connection) into `versions/<v>.part/`,
  checking size and SHA-256. Then rename the folder to `versions/<v>/`, write `next`, and report it staged.
- On `switch` (or at once when the node serves nothing): stop the worker, exit with code 42; the launcher starts
  the new version.
- The new version writes `confirmed` after its first heartbeat that the coordinator accepts.
- Disk: keep `current` and `previous`; remove older version folders after a confirm.

## Versions the coordinator can see (S10.6)

Each heartbeat carries `agent_version`, the release `version`, and the llama.cpp version read from
`llama-server --version` beside the worker (not the label written at enrollment, which a reinstall or an update
would leave stale). `backend_digest` becomes `llama.cpp-<commit>` when it can be read. `pilot versions` lists
what each node runs, and a split never mixes llama.cpp versions: placement already requires the same digest on
every stage, and RPC refuses a mismatch ("RPC server version mismatch").

**A llama.cpp upgrade** is a release like any other. The coordinator's own llama-server comes from its platform's
release too: at a deployment's switch it moves to the release's llama-server along with the nodes, so the one
reload uses the new version everywhere.

## Not in this version

- Authenticode and Apple signing (S10.2): needs certificates. The Ed25519 release signature is what nodes
  trust in the meantime.
- Two llama.cpp versions on one node at once (the old one kept running while the new one waits). Would avoid
  the one reload at the switch; not needed while reloads are rare.
- macOS packaging (S10.4).
