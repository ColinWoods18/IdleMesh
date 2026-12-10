# Run the test fleet (S4.6, S4.7)

The development machines (the Windows dev PC, the Linux server and the MacBook) act as a small test fleet. They
report to one coordinator on the dev PC. Everything here is started by hand and runs only while testing.
Nothing starts at boot (D-21).

## The network, and why there are SSH tunnels

| From → to | Works? |
|---|---|
| Dev PC (Wi-Fi) → Linux server, MacBook | ✅ SSH, and the worker tunnels (port 50100) |
| Linux server → dev PC | ❌ the campus network drops connections from the server network to Wi-Fi clients |

Agents must reach the coordinator, so each remote machine reaches it through an SSH reverse tunnel opened
**from the dev PC**. The agent then uses `https://127.0.0.1:PORT` on its own machine. It still pins the
coordinator's certificate fingerprint, and everything travels inside SSH. Worker traffic goes the other way
(coordinator → agent, port 50100, mutual TLS), which the network allows.

```bash
# On the dev PC; reconnects by itself, stop it with Ctrl-C
while true; do
  ssh -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes -N -R 8766:127.0.0.1:8766 -R 8767:127.0.0.1:8767 linux
  sleep 3
done
```

If the dev PC loses its network (roaming, sleep), the VM can keep the old session and its port for minutes, and
every retry fails with `remote port forwarding failed for listen port 8766`. End the old session on the VM: the
`sshd: <user>` process not attached to a terminal (`ps -o pid,lstart,cmd -u $USER | grep [s]shd`), started when
the tunnel was opened.

`ssh macbook` and `ssh linux` are set up in `~/.ssh/config` on the dev PC, with key login. A Windows Firewall
rule for ports 8765–8766 from the two machines exists but is not what makes it work. Remove it when testing is
done: `Remove-NetFirewallRule -DisplayName "IdleMesh coordinator (dev)"`.

## Coordinator on the Linux server (D-46)

With this setup nodes open their own tunnels, so no SSH tunnel and no inbound rule on the nodes is needed. It is
what the test fleet uses since 2026-12-10.

- **Coordinator:** `~/idlemesh-poc/start-coordinator.sh` on the Linux server (data in `~/idlemesh-poc-data`):
  `dev_server.py --llamacpp --host 0.0.0.0 --port 8765 --node-port 8770 --model-source coordinator`. CPU only.
- **Nodes:** `idlemesh-agent run --config node.yaml ... --tunnel-dial 10.100.10.19:8770`, with
  `coordinator: https://10.100.10.19:8765` in `node.yaml`. Start scripts: `~/idlemesh-poc-node/start.sh`.
- **The server's own node** needs no tunnel: its worker is on loopback.
- **First account:** groups can only be created on the server itself (`pilot.py setup`).

## Enroll a machine from a config file (S4.2)

```yaml
# node.yaml, next to where the state file should live
coordinator: https://127.0.0.1:8766
coordinator_fingerprint: <first 16+ hex digits from the coordinator's startup line>
enrollment_code: <python scripts/pilot.py code>
name: Linux server (env-colin)
memory_cap_gb: 4
consent: {idle_data: true, diagnostics: true}
```

```bash
idlemesh-agent run --config node.yaml      # enrolls on first start, then runs
```

On the shared Linux server, run the agent at low priority (`nice -n 10`), and build with `-j 4`. GPU work belongs
to other projects there.

## llama.cpp v0.9.0 (S4.7)

- **Build (CPU, RPC):**
  `cmake -B build -DGGML_RPC=ON -DLLAMA_CURL=OFF -DGGML_CUDA=OFF -DLLAMA_USE_PREBUILT_UI=OFF`, then
  `cmake --build build --config Release --target ggml-rpc-server llama-server llama-bench`.
  - `LLAMA_USE_PREBUILT_UI=OFF` stops the build from downloading the web UI, which failed here.
  - If a download already failed, delete `build/tools/ui/dist`.
- **CMake:** the Linux server has CMake 3.31.6 in `~/.local/opt` (no root). On Windows it comes with the
  Visual Studio Build Tools.
- **Coordinator in llama.cpp mode, with the dev PC's own stage as a loopback worker** (no Metal needed):

  ```bash
  IDLEMESH_LLAMACPP_BIN=~/.cache/difa-phase1/llama.cpp/build/bin/Release IDLEMESH_LLAMACPP_LOCAL_DEVICE=none \
    python scripts/dev_server.py --llamacpp --model-source coordinator --host 0.0.0.0 --port 8767
  ```

- **The output layer on the coordinator's machine (D-42):** name the dev PC's own agent instead of `none`, and serve
  its stage through its loopback worker: `IDLEMESH_LLAMACPP_LOCAL_DEVICE="<dev PC device name>"
  IDLEMESH_LLAMACPP_LOCAL_BACKEND=rpc`. Placement then gives that device the output layer, so the logits stay on
  the machine (the `deploy` output says why under `output_layer` if it cannot). On the Mac, the default
  (`MTL0`, its Metal device) does the same.
- **Agents** are enrolled with `--backend-digest llama.cpp-v0.9.0`:
  - dev PC: `--worker-bin ...\ggml-rpc-server.exe --worker-port 50052`, on loopback with no tunnel;
  - Linux: add `--tunnel-listen 0.0.0.0:50100 --tunnel-advertise 10.100.10.19:50100`.
- **Decode probe (S5.6):** nothing to pass. Each agent uses `llama-bench` beside `--worker-bin` and downloads the
  reference model from the coordinator once (about 530 MB, into its cache). It benchmarks when the governor
  allows contribution, so step away from the machine (or lock it) for `idle_after_s` before deploying, and check
  that each stage in the `deploy` output shows `bw=... (decode_probe)`.
- **Then** follow [the legacy runbook](../legacy-difa/testing/three_machine_test.md) from step 1, using
  `pilot devices`, `deploy`, `ask`, `bench` and the 4a–4f checks.

## Results so far

| Run | Machines | Ready after | Measured | Predicted | Drain checks |
|---|---|---|---|---|---|
| 2026-11-20 | Dev PC + Linux server | 13 s | 40.9 ms/token | 26.8 ms/token (−34.5%) | 4a–4f pass |
| 2026-11-20 | Dev PC + Linux server + MacBook (Metal, head) | 32 s | 51.9 ms/token | 29.7 ms/token (−42.8%) | 4a–4f pass, Mac as the target |

Results files: `experiments/llamacpp-feasibility/results/pilot-3machine-20261120T190618Z.json` and
`pilot-3machine-20261120T212314Z.json`.

Two lessons from the checks:

- An agent sees a policy change at its next heartbeat. Wait for its `worker stopped` line before resuming.
- Before `pilot deploy`, wait until `pilot devices` shows `worker=running` for every machine. A deployment
  started earlier leaves out the machine that is still starting.

**macOS Local Network permission.** macOS lets the agent reach a coordinator on the local network only with
the owner's permission, and its settings take only apps. So on the Mac the agent runs from a minimal app bundle,
`~/Applications/IdleMesh Agent.app` (the binary in `Contents/MacOS/`, bundle ID `org.fairlab.idlemesh.agent`,
`NSLocalNetworkUsageDescription` in `Info.plist`, signed with `codesign --force --sign -`), which the owner
switches on under System Settings, Privacy & Security, Local Network (the + button; ⌘⇧G to `~/Applications`).
After a rebuild, copy the new binary into the bundle and sign it again; if macOS treats it as a new app, switch
it on again. Without the permission, heartbeats fail with `No route to host (os error 65)` about 20 s after start.

On the Mac, the agent is built from a `git archive` copy of `main` in `~/idlemesh-main`. llama.cpp is built with
the default Metal backend (`-DGGML_RPC=ON -DLLAMA_CURL=OFF -DLLAMA_USE_PREBUILT_UI=OFF`), and CMake comes from
`uv tool install cmake`.

## Adding a Windows laptop with the installer (D-48)

On the build machine, signed in with `scripts/pilot.py login` as an administrator:

```
python scripts/make_installer.py build
python scripts/make_installer.py make --uses 8 --days 7 --out C:\path\IdleMeshSetup.exe
```

The file holds a setup code: anyone with it can add a computer until it is used up, expires, or is cancelled with
`make_installer.py revoke CODE_ID`. Keep it off shared drives.

On the laptop: plug it in, join the campus network, copy the file from a USB stick, and double-click it. Nothing
else is needed. If Windows says it protected the PC, choose More info, then Run anyway. Check it with
`pilot.py devices`. IdleMesh in the Start menu turns it off or removes it.

For a push from IT: `IdleMeshSetup.exe --silent [--memory-gb N] [--at-sign-in]`, run as the signed-in user; exit
code 0 means it joined. `IdleMesh.exe --uninstall --silent` removes it.

When something fails, look in `%LOCALAPPDATA%\IdleMesh\data`: `setup.log`, `agent-error.txt`, `logs`.

## Adding a Linux laptop with the installer (D-48)

As above, with `--linux` on `build` (which needs Docker) and `make`, and `--out C:\path\IdleMeshSetup.run`. Ubuntu 20.04
or later. On the laptop, signed in to the desktop: copy the file to the home folder, open a terminal, and run
`bash ~/IdleMeshSetup.run` (no sudo). Without questions: `--yes [--memory-gb N] [--at-sign-in]`.

IdleMesh in the applications menu turns it off or removes it. When something fails, look in
`~/.local/share/idlemesh/data` and `systemctl --user status idlemesh`.
