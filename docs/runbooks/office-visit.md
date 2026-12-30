# Office visit checklist

Everything that needs someone on campus, in one place. Work from the top. Tick items here as they are done, and
add new ones as they come up. Last updated 2026-12-30 (cutover done that day).

Files: `C:\Users\colin\Documents\IdleMesh\` on the home PC holds `IdleMeshSetup.exe` (Windows),
`IdleMeshSetup.run` (Linux) and `release-key.pem`. Take the two installers on a USB stick. Leave the key at home.

## 1. The one last hand install (D-53)

After this, every update comes from the coordinator. Old and new llama.cpp cannot share a split, so these steps
happen together. gpt-oss-120b is down for about 15 to 30 minutes.

**Claude does this first, from the PC, when you say you are on site:**

- [x] Diff the server's coordinator files against the last installed commit (another session edits them in place).
      Back them up to `~/idlemesh/backups/<date>-before-d53`. *(2026-12-30: one fix existed only on the server,
      the split-loading patch of 2026-12-23; carried into git as cf68062 first.)*
- [x] Install the new coordinator (`sprint-9`, latest). In `site.yaml`, add `updates.release_keys`
      (`3LsOD1Hi9sbJBv14HVz6REa1sCMOvalebAFeCA2VUrk=`) and `updates.llama_builds` (a folder
      `llama.cpp-5f73971` pointing at `~/.cache/idlemesh/llama.cpp-b13760/build/bin`). Point
      `IDLEMESH_LLAMACPP_BIN` in `start-coordinator.sh` at the same b13760 build.
- [x] Move the server's own node (`~/idlemesh/idlemesh-poc-node/start.sh`) to the release's agent and b13760
      worker.
- [x] Restart the coordinator and the node, stopping them by explicit PID.
- [x] Register the installers' setup codes: `python scripts/make_installer.py register`, with the pilot session
      on the server (`pilot_nopass.py . login` signs in again there). **Until this step the new installers cannot add a
      computer.** Codes: `enr_457c8e2253fa6626` (Windows) and `enr_6f8d5553f410cd0a` (Linux), 100 computers each,
      until 2027-12-28.
- [x] Publish the release, so the coordinator holds the version the nodes run:
      `pilot release publish` for both folders under `~/.cache/idlemesh-installer/releases/`.

**You do this at each machine:**

- [x] **FALCON5 (Windows):** double-click `IdleMeshSetup.exe`. It installs over the old one and keeps the
      enrollment. The installer is not code-signed yet (S10.2), so Windows may show "Windows protected your PC":
      click **More info**, then **Run anyway**. If Smart App Control blocks it with no such button, stop and tell
      Claude (that is the S10.2 acceptance failing, and it changes the plan).
- [x] **falcon2 (Ubuntu):** `bash IdleMeshSetup.run --always-idle --at-sign-in`
- [x] **falcon6 (Ubuntu):** the same. *(2026-12-30: also FALCON4, falcon1, falcon3 and a new FALCONPUNCH.)*
- [x] Tell Claude when each one is done.

**Claude then checks:**

- [x] `pilot versions`: every node on `2026.12.28-1` with `llama.cpp-5f73971`. *(The coordinator first called its
      own build v0.9.0 and refused every node; fixed in 9245be1.)*
- [x] gpt-oss-120b deployed again across the same machines; one `pilot ask` answers.
- [ ] **Web chat (S9.3), first live use:** open `https://10.100.10.19:8765/chat/` in a browser on campus or the
      VPN, sign in (Claude makes you a login and passphrase first if you have none you know), ask one homework-style question and watch it stream. The browser warns
      about the certificate (self-signed until S12): accept it for this address. Guests stay off unless you want
      them (`chat.guests` in `site.yaml`).
- [ ] **First real push:** a small test release (`2026.12.30-1`, the S10.8 agent; canaries FALCON5 and
      FALCONPUNCH switched on their own 2026-12-30) rolled out with `pilot release roll`. Free nodes
      switch at once, a split's nodes switch together, and the model loads once. Nobody touches a machine.
- [ ] A deliberately bad build halts at the canary stage (S10.7 acceptance). The canary node's launcher rolls
      itself back to `2026.12.28-1` after three crashes, and the other nodes never receive the bad build.
- [ ] Kill switch live (S10.8): `pilot kill-switch off` stops every node within a heartbeat; `on` brings them
      back. Then a config change and its rollback (`pilot config set yield_level=0.05`, `pilot config rollback 0`)
      shows on every node in `pilot config show`.

## 2. Machines that need hands

- [x] **FALCON4:** silent since 2026-12-22. Check power and network, then run the new installer.
- [x] **falcon1, falcon3:** not on IdleMesh. Install with `IdleMeshSetup.run` (Ubuntu) or `.exe` (Windows).
      Use the silent form on one of them to prove the IT-push install on real hardware (S10.5):
      `bash IdleMeshSetup.run --yes --always-idle --at-sign-in` (or `IdleMeshSetup.exe --silent --at-sign-in`).
      No prompts should appear. Never lock the EliteBooks: nobody has their password.
- [ ] *(Skipped 2026-12-30 at Colin's choice: falcon1 and falcon3 stay installed. Do it on a spare machine some
      day, or leave S10.10 checked on the trial folder only.)* **Clean uninstall on a real machine (S10.10):** so far checked only on a trial folder. On one spare
      machine (falcon1 or falcon3, after the push test), uninstall from Settings > Apps (Windows) or
      `bash ~/.local/share/idlemesh/app/idlemesh remove` (Linux). Claude then checks that no files, autostart
      entry or service are left. Reinstall afterwards with the same installer.
- [ ] **MacBook:** paused in IdleMesh since it slowed 120b. Unpause when wanted:
      `pilot policy "MacBook Pro" --resume`. It has no installer with the update channel yet (macOS comes later).

## 3. Tests that need a person or two networks

- [ ] **S8.2, yield:** while 120b is answering, use the keyboard and mouse on a node. Acceptance: no lag for the
      person, the reply still completes, and the yield and handoff times are recorded (`departures`, kind `yield`).
- [ ] **S8.10, federation:** two coordinators on two real networks with real agents behind both. A request entering
      one is served by the other's cluster. Steps: [sprint5-hardware-checks.md](sprint5-hardware-checks.md),
      "Sprint 8".
- [ ] Older cross-machine checks still open (Sprints 5 to 7: bandwidth test on real links, network view,
      Ollama clients across machines): same runbook, sections 1 to 4 and "Sprint 7".

## 4. Questions for IT (S10.9)

- [ ] Which antivirus product runs on campus machines? Does it flag `IdleMeshSetup.exe` or `IdleMesh.exe`
      on FALCON5 (check its quarantine or history after the install)?
- [ ] How does IT allowlist software? Claude will then write the allowlist document in `docs/`.

## 5. Clean-up when testing is done

- [ ] Remove the two temporary Windows Firewall rules on the dev PC (admin PowerShell):
      `Remove-NetFirewallRule -DisplayName "IdleMesh coordinator (dev)"` and
      `Remove-NetFirewallRule -DisplayName "IdleMesh worker tunnel (dev)"`.
- [ ] Re-run the macOS CI job on `main` (GitHub had no runner for it on 2026-12-28).
