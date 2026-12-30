# Changes from the inherited DIFA repository

This file records how this repository moves from **DIFA** (Distributed Inference For All, the prototype
Michael Todd handed off) to **IdleMesh** (working name), the project defined in
[PROJECT_PLAN.md](PROJECT_PLAN.md). It explains what was kept, moved, renamed, changed or dropped,
and why.

- **Baseline:** commit `1dbc8eb` (2026-11-17), the last DIFA commit. Use
  `git checkout 1dbc8eb` to see the repository exactly as handed off. The original repository is also
  kept separately by Michael.
- **Approval:** changes are reworked in this fork. Each change gets Michael's explicit approval
  before it moves forward. The **Status** column records this.
- **Format:** newest entries first. Decisions have IDs (D-xx) that the plan and other docs refer to.
  To add an entry, copy the template at the end.

---

## 2026-12-28 — Sprint 10 (in progress): pushed updates (D-53)

### What changed so far

| ID | Change |
|---|---|
| S10.7 | **Releases and rollouts on the coordinator** (`api/updates.py`): `scripts/release.py` makes a signed release (manifest with each file's size and SHA-256, Ed25519 signature with a release key kept on the developer's PC). Administrators upload its files and publish it (`PUT/POST /api/v1/releases/...`), only when signed by a configured key (`updates.release_keys`), complete and new. `POST /api/v1/rollouts` starts one rollout: canary nodes (free ones by default) stage and switch, the rollout waits for them to confirm and soak (`updates.soak_min`), then everyone. Free nodes switch at once; a deployment's nodes switch together when all have staged and it is idle (inside `updates.window` if set), and the model loads once on the new llama.cpp. A node going back to its old version, a canary not confirming in `updates.confirm_min`, or a crash report halts it (`UPDATE_HALTED`); `POST /api/v1/rollouts/halt` by hand. The coordinator's own llama.cpp follows the release (its own build of that commit from `updates.llama_builds` first). |
| S10.7 | **Agent** (`agent/src/update.rs`): checks an offered release against the keys built into it (`IDLEMESH_RELEASE_KEYS` at build time), its platform and that it is newer; downloads it over the pinned connection into `versions/<v>.part/`, then `versions/<v>/` and `next`; exits 42 on `switch`; writes `confirmed` after its first accepted heartbeat and removes versions no longer needed. `UPDATE_FAILED` when refused or a download fails (tries again after 10 minutes). |
| S10.7 | **Launchers, installed once and never changed:** Linux `app/idlemesh` (`installer/linux/launcher`); Windows `app\IdleMesh.exe` (the runner, which now passes the window and removal to the current version's copy). Both start a staged version on exit 42 and go back to the previous version when a new one fails 3 times in 10 minutes before it confirms, marking it `failed`. `make_installer.py build` makes the signed release it puts in the installer as the first version; the same folder is what `pilot release publish` sends. |
| S10.8 | **Remote configuration and the kill switch** (D-54): `PUT /api/v1/groups/{id}/node-config` (idle time, ramp, yield level, CPU share, telemetry interval, base log level), `POST .../node-config/rollback` (to any version, 0 for the site's defaults), `POST /api/v1/groups/{id}/kill-switch` (`sharing` off pauses every node at its next heartbeat; on restores each node's own policy). Each change is a new version and an audit row. `pilot config show|set|rollback`, `pilot kill-switch off|on`. |
| S10.1 | `.github/workflows/release.yml`, started by hand: builds the Linux (glibc 2.31 container) and Windows programs at a llama.cpp tag with `make_installer.py build --programs-only`, trusting the keys in `contracts/release-keys.txt`, and uploads them. Signing stays on the developer PC (`release.py make`). |
| S10.10 | Uninstall removes the whole install, every version folder included: checked with the built program on a trial folder (`--uninstall --silent`, passed to the version's copy by the launcher). |
| S10.6 | The agent reads its backend digest from `llama-server --version` beside its worker (`llama.cpp-<7 characters of the commit>`; v0.9.0 keeps `llama.cpp-v0.9.0`), not a label written at enrollment. `GET /api/v1/groups/{id}/versions` and `pilot versions`: each node's release, agent, llama.cpp and update state. |

### Verified so far

- `tests/integration/test_updates.py` (6): publish only when signed, complete and once; a free canary, then
  everyone; a deployment's nodes switch together and its model loads once more; going back halts; older needs
  `older`; the coordinator's own build of the commit is preferred.
- `tests/integration/test_updates_live.py`: **a real agent and coordinator over HTTP** (Windows): the agent
  verifies, downloads and stages the release, exits 42, the new version runs, confirms itself and keeps the
  previous one; the rollout moves on. Needs an agent built with a test key (see the file).
- `installer/linux/test-launcher.sh` (10 checks) and the Windows runner's unit test: switch, `next` used up,
  three failures go back, a failed version is never started again, a confirmed one is never rolled back, exit 2
  passed on.
- `tests/integration/test_node_config.py` (3): a change reaches nodes and is rolled back, history and audit kept,
  bad values refused; the kill switch pauses and restores; only administrators. Offline installer codes:
  `test_api.py` (registered once, a year at most).
- Agent 111 tests and clippy clean; coordinator unit 230 pass; 264 across unit, node config, API and updates.

## 2026-12-29 — Sprint 9: the web chat and its privacy rules

| ID | Change |
|---|---|
| S9.2 | **Roles and priority levels (D-56).** `domain/fairqueue.py` serves by rank, then round-robin; `api/people.py`: `PATCH /api/v1/groups/{id}/members/{member}` (role and/or `priority`, admins, audited as `member.role` and `member.priority`) and `GET .../priority-levels`; the member list gives admins logins and levels; the session gives a person's own level. The chat gains **People** for admins (change roles and levels, invite as user, professor or admin, remove) and **Have an invitation code?** on the sign-in page (choose a login and passphrase, see the recovery code once, signed in). `pilot people [role LOGIN ROLE | priority LOGIN LEVEL|none | invite ROLE]`. Old clients that send role `member` get `user`. |
| S9.3 | **Web chat at `/chat/`** (`idlemesh_coord/chat/`: `index.html`, `app.js`, `style.css`; plain JavaScript, no build step, packaged with the coordinator). Sign-in with the existing local accounts (the group is named by the new public `GET /api/v1/chat/config`, so nobody types its ID), a model picker from `/v1/models`, conversations in a side list, streaming over the existing event stream, queue position (a status poll every 10 s, which also keeps the session alive through long waits), Stop (also when pressed before the request is admitted), recovery messages while a reply moves, and errors with their reference (S9.4). Model text is only ever inserted as text; a little Markdown (code blocks, inline code, bold, paragraphs) is built as DOM nodes. The page has a strict Content-Security-Policy (own scripts and styles only, no frames). Works on phones (the list slides over the chat) and in dark mode. `GET /api/v1/auth/session` now returns the session's CSRF token, so the page keeps working after a reload. `api/chat.py`. |
| S9.5 | **Privacy rules (D-26).** *Guests:* with `chat.guests: true` (off by default), "Continue without signing in" makes a guest: a member row listed in the new `guests` table, with a browser-session cookie, private chats only, no API keys, hidden from the member list. Signing out, closing the tab (a keep-alive sign-out) or `chat.guest_idle_min` (30) without a word deletes its chats, sessions and membership, cancelling its replies; at most `chat.guests_per_ip_per_hour` (20) guest sign-ins per address. *Don't save this chat:* a conversation made with `temporary: true` is not listed as history, is deleted when its owner leaves it, and is kept `chat.temporary_hours` (24) at most. *Retention:* every conversation now has its retention deadline enforced: a pass every minute deletes the text of conversations past it (`conversation.expire` in the audit). Signed-in chats are kept `chat.history_days`, or the group's `retention_days` (30) when unset. Telemetry retention was already enforced (S2.3). The privacy office's own numbers go into the `chat` section when they come. New error codes `GUESTS_DISABLED`, `NO_CHAT_GROUP`; schema version 9 (`guests`, `branches.temporary`). |
| S9.3 | **One question at a time, and the FAIR design** (Colin, 2026-12-29: "Once prompted you shouldn't be able to spam prompts like that without having received a response, there should be an in queue loading bar and no ability to enter another question unless a separate chat is opened."). The server refuses a second question in a chat while one waits (`409 REQUEST_IN_PROGRESS`; a retry with the same `client_request_id` still returns the first). `GET /api/v1/conversations/{id}` gives `pending_request`, so a reopened or reloaded chat follows its waiting question to the end, or stops it. The page locks the composer while a question waits (Stop replaces Send; "Start a new chat" asks something else), and shows a progress card: place in the queue with a bar that fills as the queue moves, then "Preparing" and "Writing the answer", with the elapsed time. A waiting question can be taken out of the queue in one click: **Leave the queue** in its progress card (and on the composer button while it waits) cancels it, the people behind move up, and the chat says "You left the queue. This question was cancelled and not answered." with **Ask again** (Colin, 2026-12-29: "if they realize there are 10 people ahead in queue and don't have time to wait they should be able to simply and clearly back out and cancel their query"). Several chats can wait at once; the side list marks them "Waiting" or "Answering", and a notice says when an answer in another chat is ready. Unsaved chats are listed for the tab's lifetime and deleted when it closes or signs out. Redesigned with the FAIR web-ui pattern "agent chat" and "access gate": FAIR tokens (light and dark follow the computer's setting), Arimo/Gelasio/Cousine fonts (OFL, in `chat/brand/fonts/`) and the FAIR marks; answers carry an AI label that explains where they came from; Remove and Revoke ask first in a dialog that says what ends and that it cannot be undone; a failed answer offers Try again. The CSP allows the page's own fonts; the SVG marks get their own strict policy. Checked with the skill's checker at 1440, 390 and 320 px in both themes (accessibility, overflow, focus, tokens); scorecard in `ui-check/critique.md`. |
| D-53 | **Release builds keep the fleet's llama.cpp.** `make_installer.py build` defaults to the old v0.9.0 source (`~/.cache/difa-phase1/llama.cpp`), and the first `2026.12.30-1` build took it (deleted before publishing). `build` now refuses a llama.cpp commit other than the newest release's for that platform unless `--new-llama` is given. |
| D-53 | **The coordinator reads its llama.cpp digest from its build.** It assumed `llama.cpp-v0.9.0` unless a rollout had moved it, so after the hand cutover to b13760 (2026-12-30) every updated node showed `incompatible` and gpt-oss-120b could not be placed ("no eligible devices"). `runtime/llamacpp.py`: `read_digest` asks `llama-server --version` for its commit (the agent's rule, S10.6); the replica runtime uses the same digest. `tests/unit/test_llamacpp_digest.py`. |
| D-52 | **One split load of a model at a time, carried into git.** A fix made on the server in place on 2026-12-23 (`~/idlemesh/patches/2026-12-23-split-copies-one-load.patch`) was never committed; the D-53 cutover would have overwritten it. `api/fleet.py`: the fleet does not restore a split while another split of the same model is loading (deploy, prefetch or reload), and `withdraw_restore` cancels a restore still loading; `api/standby.py`: a reload after a loss withdraws that restore first. Two loads on the same llama.cpp workers waited for each other for ever (sim, 2026-12-21). The patch's `app.py` part was already in git (c05080e). Three tests in `test_standby.py`. |
| CI | **macOS clippy fixed.** `os_limit_bytes` in the agent is used only on Windows and Linux, so clippy on macOS failed it as unused (main's CI on 2026-12-09; the 2026-12-28 run never got a Mac runner). It is now allowed to be unused on macOS; no behaviour change. |
| S9.6 | **API keys page.** "API keys" in the chat (signed-in people, not guests) lists a person's keys, makes one (a name and 1–90 days; the secret is shown once, with a copy button and a `curl` example for `/v1/chat/completions`) and revokes one. The keys are the ones DIFA already had (`/api/v1/credentials`); they work with `/v1` and the Ollama-style `/api`. These are IdleMesh's own keys for people's scripts; nothing in IdleMesh needs an outside service's key (Colin, 2026-12-29: fully local). |
| S9.4 | Every error a person sees carries `error.reference`, a short ID such as `IM-7K3Q-9M2X` (`IM-` and 8 Crockford base32 characters, 40 random bits). It is on every JSON error (`api/errors.py` `respond`: API errors, invalid fields, 404/405, 413 and the last-resort 500, whose message now quotes the reference instead of the trace ID), on a failed reply's `failed` event, in the OpenAI-style and Ollama-style errors (streamed or not), and as `error_reference` on the request. A failed request issues one reference, and every API shows that same one. Each is recorded in the new `error_refs` table (code, status, path without query, trace ID, request ID, group, member; never any text the person sent), logged as "error reference issued", and named on the exchange's access line. `GET /api/v1/support/references/{ref}` (administrators of its group) returns the error, its request and every coordinator log line with its trace or request ID, oldest first (at most 500; rotated files included); a reference may be typed in lower case, without dashes or with O for 0. `pilot reference IM-XXXX-XXXX` prints it. References follow the telemetry retention. |

### Verified

- `tests/integration/test_roles.py` (6): the founder is an admin and invitations default to user (professor and
  the old `member` accepted); only admins change people; roles and levels set one field at a time and audited;
  unknown levels and roles refused; admins see logins and levels, others do not; the last admin can be neither
  demoted nor removed, and a second admin takes over; a Superintendent's and a General's requests are queued
  ahead of a user who waited first; an older database moves owner to admin and member to user; the site file's
  levels. Unit: rank order, turns within a rank, limits across ranks.
- Headless Edge, 16 checks (the 10 above, plus): an admin makes a professor's invitation, the person joins with
  it, saves the recovery code and is signed in without the People panel; the admin sees them as professor and
  gives them the General level, which stays after reopening. `pilot people` tried on a throwaway coordinator.
- `tests/integration/test_chat.py` (12): the page and its content policy; the config names the only group and none
  when there are several; the CSRF token after a reload; guests off by default; a guest chats privately, cannot
  share or make a key, is not listed, and everything goes when it signs out; an idle guest is deleted by the
  retention pass while an active one stays; the per-address guest limit; a temporary chat is not history and
  expires within a day; conversations past their deadline are deleted and audited; `chat.history_days`; the site
  file's `chat` section.
- Headless Edge on the dev PC against a coordinator with the fake model (10 checks, no console errors): the
  sign-in page names the group; a guest chat answers and has no history; sign-in, two turns, Stop (also pressed
  at once), history after a reload; a key made in the page works with `/v1` and `/api` and is refused once revoked;
  the phone layout.
- `tests/integration/test_error_references.py` (7): format and loose typing; an HTTP error leads to its trace and
  log lines; a failed reply has one reference in its event, its row and the lookup, with no prompt text stored; the
  OpenAI and Ollama endpoints show the request's own reference; a crash quotes its reference; only administrators
  of the group look it up; retention. `test_logging.py` updated: the 500 message quotes the reference.
- 2026-12-29: the whole coordinator suite, 486 passed and 7 skipped, apart from `test_prefetch.py::test_unaccepted_license_fails_the_deployment`
  (needs a Mac; fails the same before this change).

## 2026-12-09 — Hardware checks on the three machines (Sprints 5, 7 and 8)

Status: **in progress on branch `sprint-8`**. The checks in
[docs/runbooks/sprint5-hardware-checks.md](docs/runbooks/sprint5-hardware-checks.md), in order, on the Windows
laptop (coordinator and node, Wi-Fi), the MacBook Pro M1 Pro (Wi-Fi) and the Linux VM env-colin (server
network, reached through an SSH reverse tunnel for its heartbeats only). Results are in the runbook's Results
table.

### Found

- **macOS blocks the agent's connections unless it has Local Network permission.** On the MacBook (macOS
  27.2) the agent's first heartbeats worked; about 20 s later macOS cut its connection (`Broken pipe`) and
  refused every new one with `No route to host (os error 65)`, while `curl`, `nc` and a third-party Python on
  the same Mac reached the coordinator. This was the cause of the 2026-12-01 failure, found with the error
  chain the agent now logs. A bare executable cannot be granted the permission: the Local Network settings
  list only takes apps. Fixed for the test fleet by running the agent from a minimal app bundle
  (`~/Applications/IdleMesh Agent.app`: bundle ID `org.fairlab.idlemesh.agent`, `NSLocalNetworkUsageDescription`,
  ad-hoc signed), added by Colin under Privacy & Security, Local Network. Then 0 failures.
  **Follow-up for the installer (Sprint 9 or 10):** the macOS node installer must ship the agent as a signed
  app bundle with that usage string and have the owner approve Local Network access once; an unsigned
  rebuild may count as a new app and need approving again.

- **S5.3 and S5.6 pass on the machines:** three machines −18.2%, two −9.4%, the MacBook as head on Wi-Fi −25.2%
  (S4.7 was −42.8% and −34.5%). The coordinator on the Mac needed the same Local Network permission as the agent:
  its Python was cut off after about 20 s until started from Terminal.app.

- **S5.1 on the machines (in part):** the agent gave `127.0.0.0/8` as its subnet when it reached the coordinator
  over loopback (the coordinator's own machine, or a tunnel). Fixed in `agent/src/netid.rs` (a289584): it then
  uses the default route's subnet. All three subnets are now correct, and a subnet change made the coordinator
  retest the link at once (`network_changed`). On Wi-Fi, RTT jitter (11 to 142 ms between the laptop and the
  Mac in one room) means no RTT threshold maps rooms, so `clusters.max_rtt_ms` stays 5. Link degradation and a
  laptop changing networks: done below.
- **S5.1 network change and link degradation:** Ethernet on another campus subnet: the agent and the coordinator
  saw `10.10.0.0/16 -> 10.101.192.0/24` within seconds. With both interfaces up, Windows sent traffic for the Mac
  out of Ethernet and the campus dropped it, while the Mac's heartbeats carried on: a site coordinator should
  have one wired interface. Carrying the coordinator laptop away from the access point fired
  `LINK_DEGRADED metric=rtt_ms` for both nodes; no bandwidth figure could be taken there (see the next item).
- **Coordinator: bandwidth-test errors fixed** (`transport.py`, cb9ed91). A second test while the agent still
  served a hung one was reported as "has no built-in bandwidth test; update the agent", and a timeout had an
  empty reason. They now name a test still running and the time limit. Two tests against a real agent.
  **Follow-up for the agent:** reply "busy" instead of closing, and end a test when the coordinator has gone.
- **S3.1 passes on the MacBook:** input, a lock (node idle at once) and a lid close and open all change the
  readings and the agent's log.

- **Qwen2.5-7B split across the three machines works**, prompted from the command line (runbook, "Qwen2.5-7B
  split"): Linux layer 0, Mac layer 1, laptop layers 2-27 and the output layer; 4.65 tokens/s, first token in
  1.3 s, 4% off the prediction. Three coordinator fixes on the way: a group's own model can now be split
  (3b041bf, a909922), and the fleet no longer restores a copy beside a split that is still loading (99aea79).
  **Follow-ups:** the agent keeps one worker thread after a pause until the worker restarts, and its default
  thread ceiling (3) is low; split stages run on CPU only (`rpc-server -d CPU`), so GPUs take no part.

- **The layers are now spread over the machines (D-45, 2026-12-10).** Qwen2.5-7B: Linux 5 layers, Mac 12, laptop 11
  and the output layer, in place of 1, 1 and 26. Measured 5.20 tokens/s (192 ms/token), against 4.65 before;
  predicted 114 ms, so the prediction is 40% low. `placement.py` `_assign`; a reload or a restored copy keeps the
  spread (`standby.py`, `fleet.py`).
- **Loading a spread model:** a split of a group's own model can prefetch weights, the load limit grows with the
  weights sent (it was 2 minutes), and loading after a prefetch no longer blocks the liveness monitor or lets the
  fleet start a second copy (927cdcb).
- **Recovery seen on the machines:** the Mac stopped answering and the model was reloaded on the two others in 25 s
  (19 and 9 layers). The request running at the time failed with `WORKER_LOST`.

- **The coordinator runs on the Linux server, and nodes open their own tunnels to it (D-46, 2026-12-10).** The
  MacBook and the campus Windows PC join with nothing listening on them. Qwen2.5-7B over Linux and the Mac: 9.9 to
  11.1 tokens/s. gpt-oss-20b (mixture of experts, 24 layers, 5 of them on the Mac): 10.9 tokens/s.
- **A machine in use gets no layers.** The planner gave this PC a layer while its owner worked; the yield rule took
  the deployment down within a second, and it reloaded for ever. Placement now leaves out nodes whose reason is
  `user_activity` or `leaving`. The fleet could also load a second copy while a deploy hashed its model: a deploy
  now counts as a copy from the start, and withdraws a background load.
- **Recovery:** the Mac's agent frozen during a reply: noticed, reloaded without it in 24 s, and it reconnected when
  resumed. The request failed, because `recovery_wait_s` is 20 s.

- **Long answers (D-47, 2026-12-10), on the machines:** gpt-oss-20b ran past the old 5-minute and 512-token limits
  (one request took 907 s). The Mac's agent was frozen four times: three times during hidden reasoning and once with
  91 tokens of text streamed. Every request finished; the last resumed in mid-sentence. Reloads took 43 to 134 s.
- **Found on the way:** a plan never recorded its model's context, so llama-server always ran with 4096; hidden
  reasoning looked like a stalled reply; a reply over 4096 tokens would have lost its text. A reply interrupted during
  hidden reasoning starts its reasoning again.

- **gpt-oss runs at temperature 1.8 (Colin, 2026-12-10).** Every model ran at 0, where gpt-oss loops in its hidden
  reasoning: "what is pi squared?" took 295 s and 3323 tokens. `model_temperatures` sets it by model; other models
  and the canary checks stay at 0.

- **One-click Windows installer (D-48, 2026-12-10):** one 28 MB `IdleMeshSetup.exe`, built by
  `scripts/make_installer.py` from `installer/windows`. Tried end to end on the dev PC against a throwaway
  coordinator: install, stop, start, restart after a crash, install over, uninstall, a spent code. Not yet tried on
  a laptop. The llama.cpp built for the dev PC was compiled for its own processor and needed Microsoft libraries a
  fresh computer may lack, so the installer has its own build (AVX2, static).
- **The Linux one (D-48, 2026-12-10):** `IdleMeshSetup.run`, made with `make_installer.py --linux` from
  `installer/linux`, because an EliteBook's USB ports only work in Ubuntu. One file, one terminal command, no sudo: a
  user service (not started at sign-in unless the owner asks). Built in a container with glibc 2.31, so it runs on
  Ubuntu 20.04 and later. The same trial passed in Ubuntu 20.04, 22.04 and 24.04 containers; not yet on a laptop,
  nor with a desktop session.
- **A redeploy keeps the machines in their order (2026-12-21):** the planner ordered them by score, which moves with
  every ping, so deploying gpt-oss-120b again gave each EliteBook other layers and they downloaded 22 GB a second time
  (about 8 minutes). The machines of the model's last split now keep their order; new ones go first.
- **Follow-up questions no longer read the whole conversation again (D-50, 2026-12-21):** IdleMesh told llama-server not
  to reuse anything (`cache_prompt: false`, there since the first benchmark), although llama-server kept every
  conversation anyway. The records of requests (`/api/v1/metrics/inference-events`) now carry `timings`: tokens read,
  reused and generated, hidden reasoning included. A test with a real llama-server checks that a follow-up reads only
  what is new.
- **A homework benchmark (2026-12-21):** `scripts/homework_bench.py` asks questions from arithmetic to a graduate
  problem set, and a chat with follow-ups, and records what a student sees: time to the first word, total time, hidden
  and visible tokens, and whether the final answer is right.
  - *gpt-oss-120b on the Linux server and three EliteBooks (2026-12-21), one run each, nobody else asking:* all seven
    final answers right; 18 s for arithmetic, 4.8 to 5.9 minutes for calculus, 9.4 for differential equations, 12.2 for
    a real analysis proof, 14.4 for a graduate problem set. A steady 3.5 tokens a second; most of the wait for the
    first word is hidden reasoning.
  - *Follow-ups on pasted notes, before and after D-50:* the first one read 577 tokens in 41.8 s before (with the
    MacBook in the split), and 91 tokens in 7.1 s after (without it), reusing 515; the second read 79 and reused 607.
- **One missed probe cost 13 minutes (2026-12-21, fixed by D-51):** the reply had been quiet for 10 s while the model
  read the conversation, so its nodes were probed; the MacBook (its log shows a 9 s gap) missed one 1.5 s probe, and
  gpt-oss-120b loaded again without it. A split with nothing beside it now waits up to 45 s for a silent node. Without
  the MacBook's two layers the same model ran at 0.29 s a token rather than 0.42.
- **Why that reload took 13 minutes, not 4 (2026-12-21, not fixed):** 7 of them passed before anything was loaded:
  llama-server reads the whole 63 GB model file into memory first (`MAP_POPULATE`), and another project on the Linux
  server had just loaded its own 122B model, pushing ours out of the file cache, so it came from a disk both share
  (about 400 MB/s). Then the server's own worker read 35 GB of its weight cache from the same disk, when the same bytes
  were in memory in llama-server. Starting that worker without its cache (`-c`) would save about 35 GB of reading.
- **Found while loading gpt-oss-120b, not fixed yet:** raising a node's memory cap does not reach a worker that is
  already running (its operating-system limit is set when it starts), so the load was refused; pausing and resuming
  the node restarted the worker with the new limit, but with one thread, as the thread count is also read at start.

### Decisions (D-xx)

| ID | Decision | Why | Status |
|---|---|---|---|
| D-49 | **A sharing computer does not fall asleep by itself while plugged in, and its worker restarts after a sleep.** The agent holds off automatic sleep only while on mains power and not paused by its owner; the screen still blanks and locks, and choosing Sleep or closing the lid still works. No setting of the owner's is changed: the request ends with the agent. On waking, the agent restarts its worker and reports at once. The Linux installer gains `--always-idle` (kept when installing again), for spare machines nobody uses. | An EliteBook slept on 2026-12-11 and dropped out; after waking, its worker still held the connection the coordinator had given up, so the next load waited behind it for ever. Tested on the EliteBooks on 2026-12-11; agent tests pass. | Done |
| D-57 | **GPUs everywhere, the server an ordinary node, and spread by design.** Every node may use its GPUs (CUDA, Vulkan, Metal), the coordinator's server included, with all of its GPUs. Each GPU is a device with its own governor: work from anything that is not IdleMesh (GPU use, GPU memory, CPU, a signed-in or SSH session) makes IdleMesh shrink on that device at once (pauses between decode steps within about 1 s), then, if it lasts, move its layers to other nodes and free the memory; it grows back after a quiet period. Placement caps any one node's share of a model (the server's too) and splits the rest by measured speed, so no machine becomes the workhorse; the coordinator keeps only the output layer of D-42, not a large share. GPU builds of the fleet's one llama.cpp commit ship in releases as a pushed update (D-53): nobody reinstalls. | Colin, 2026-12-30: "if I'm active on the dev env on the server it should shrink dynamically to allow me space to do my work and compute. Otherwise it can have access to all GPUs"; "not just using server resources as a workhorse". gpt-oss-120b ran at 0.39 s/token with the server's CPU holding 19 of 36 layers while its GPUs sat idle. | Planned: Sprint 11. Until S11.3 and S11.4 exist, hand-run work stays on GPU 1 |
| D-56 | **Three roles, plus priority levels that skip the queue.** Roles are `user`, `professor` and `admin` (`owner` became `admin` and `member` became `user`; schema 10 moves existing databases). Admins manage people, machines, models and settings, and can make anyone an admin; the last admin of a group can be neither removed nor demoted (`LAST_ADMIN`, replacing `OWNER_REMOVAL`). Professors have a user's rights for now. Separately, an admin gives a person one of the site's **priority levels** (`priority.levels`, highest first; default Superintendent, then General): their requests are served before everyone with a lower level, and people at the same level take turns. The level is read when a request is queued; it is not carried to another network's coordinator. Groups stay as each coordinator's account space: the org and site IDs come from the site file, so no `org_id`/`site_id` rewrite of every table (the S9.2 wording); invitations stay as the way to add people until campus sign-in (S9.1). | Colin, 2026-12-29: "Just user instead of student and professor, and then a few different elevated privileges that can be manually assigned to certain people at the academy like a general or superintendent to skip ahead or speed up response in queue. And an admin account for me or anyone I can manually assign." Strict priority suits a handful of senior people; if levels were given widely, lower levels could wait a long time. "Speed up" beyond skipping ahead (reserved capacity for a level) is not built. | Accepted (Colin, 2026-12-29) |
| D-55 | **The target is a ~1T-parameter open-weight frontier model, served in two tiers to 40–60 people at once on ~100 workstations across 2–3 networks.** The **frontier tier** is one split of the ~1T model per network (a Kimi-K2-class mixture of experts, about 550–600 GB at 4 bits, so 30–60 wired nodes at 10–20 GB each), with all its users batched into that one copy; it is for hard questions and may take 30–90 minutes for a homework-length answer. The **fast tier** is copies of smaller models (gpt-oss-120b splits of 3–4 nodes, gpt-oss-20b on one node) on the remaining nodes, for everything else. A student chooses the tier or the coordinator routes the request. Each network has its own coordinator and its own installers (a setup code joins one coordinator). | Colin, 2026-12-29: "Expect 40-60 people to be using this tool concurrently across 100 workstation nodes of 2-3 different networks" and "The goal is a trillion parameter open weight local frontier model", then accepted the two-tier proposal. A 1T model cannot have many copies on 100 nodes, and 50 people sharing one split would wait an hour for every answer; the fast tier keeps most questions in minutes. Estimates from the fleet's 120b split (5.2 tokens/s for one stream) and ~6 times more work per token for a 32B-active model; not measured. Not simulated yet by Colin's choice: far out, but the scope every design is checked against. | Accepted (Colin, 2026-12-29) |
| D-54 | **Remote node configuration is a numbered list of versions per group, and the kill switch is one of them** (`api/node_config.py`). A version overrides some site defaults for every node; changes and rollbacks add versions, never edit them, and are audited. `sharing: false` pauses every node through the policy field each agent already obeys, so it works on agents installed before it. Code signing (S10.2) and the campus antivirus check (S10.9) wait for certificates and the campus product; S10.3 and S10.4 stay the per-user one-click installers of D-48 (no MSI, `.pkg` or `.deb`) unless IT asks for them. | S10.8 asks for tunables "versioned, auditable, reversible" plus a remote kill switch; a version list gives all three with one mechanism, and the policy path means no node needs a new agent for the kill switch. | Done (2026-12-28) |
| D-53 | **One install by hand, then every update is pushed** ([docs/design/updates.md](docs/design/updates.md)). A frozen launcher runs numbered version folders; the coordinator stages a release (Ed25519-signed with a release key kept off the coordinator) on every node, then switches free nodes at once and a deployment's nodes together at a quiet moment, so a split reloads once. Canary first, automatic halt, launcher rollback of a version that crash-loops before it confirms. | Colin, 2026-12-28: "The tool needs a one click install one time only to work. Everything else can be pushed by the coordinator." The installed agents have no way to take new programs, so this must be in the next installer. Restarting an agent breaks its node's splits (it carries the RPC tunnel), hence stage and switch. | Design |
| D-52 | **A canary alerts on a wrong answer, not on changed words.** Each golden prompt has a check of its answer (the twenty number words in order, "Paris", a `def square` with a `return`); a wrong or empty answer is `wrong` and raises CANARY_REGRESSION. A right answer in other words than the reference is `drift`: recorded with its text, logged at INFO, no alert. Budgets 256, 128 and 192 tokens (were 48, 32, 64); the `code` prompt now asks for only the code; canary timeout 300 s (was 120). Only a right answer becomes a reference, and a stored reference that fails its check is replaced. | On gpt-oss-120b the canaries raised 94 alerts in three days with nothing wrong: `code` gave three different right answers on the same four nodes, each greedy, so exact match is not a stable promise on a split model. And `capital` had stored an empty reference: the model spent all 32 tokens thinking (hidden), so it "passed" every hour while testing nothing. gpt-oss-120b used 127, 47 and 59 tokens in all for the three prompts (2026-12-24); a model without hidden thinking stops early, so larger budgets cost it nothing. About 1 minute of one slot an hour on 120b. | Done |
| D-51 | **A split with no other copy of its model waits for a silent node: a tenth of the time the model took to load, at most 45 s.** A heartbeat or a piece of the reply also counts as an answer. A standby, another copy or a replica still means moving at once (D-43). The stage connections and the agent's lease (now 60 s) last longer than the wait. Site settings `recovery.split_wait_s` and `split_wait_share`. | Colin asked to fix the 13-minute reload of 2026-12-21: one missed 1.5 s probe during a 9 s hiccup dropped gpt-oss-120b, whose reload took 13 minutes. D-43 chose 2 to 3 s detection for copies that can take over at once; a split with nothing beside it gains nothing from that speed. A node really gone now costs up to 45 s more before the reload starts. | Built; Michael: pending |
| D-50 | **A reply reuses what the model already read of the same conversation.** On for every chat; the health checks (canaries) always start fresh, because they compare text and speed from run to run. llama-server keeps finished conversations in up to 8 GB of the coordinator machine's memory, outside the node's cap, as it already did. | Reading is about 11 tokens a second on gpt-oss-120b, so each follow-up waited for the whole history (the idea is from arXiv 2612.29160, "log-structured context"). A reply that reuses a conversation can differ slightly in wording from one that does not. The kept text goes when the model is unloaded or newer chats push it out, not when a chat is deleted: to settle before real students use it. | Done, tested; Michael: pending |
| D-48 | **The proof-of-concept installer is one per-user program, not an MSI with a service.** It needs no administrator and opens no port; a hidden runner keeps the agent going while the owner is signed in, and starting at sign-in is a tick box, off by default. An administrator's setup code (several machines, days, revocable) is added to the end of the file. Signing, the MSI, the service and updates stay in Sprint 10. | Colin asked for a simple one-click install for the 8 EliteBooks. Per user, the agent sees the owner's keyboard and lock state, which a service cannot without the helper in docs/design/agent-service.md. | Proposed (2026-12-10) |
| D-47 | **Long answers: a request may wait 12 hours and run for 12; a reply may have 16,384 tokens, 8192 when it does not say; the context is 32,768.** A reply being moved waits up to 30 minutes for a reload, and may be moved 9 times. All are site settings (`queue`, `recovery`). Replies with nowhere to go leave a returning owner's machine after 5 minutes. | D-45: answers may take minutes to 24 hours. The old limits (512 tokens, 5 minutes of work, 20 s of recovery) ended them first. The last rule keeps the old bound on how long an owner waits, which the 5-minute limit used to give. | Proposed (2026-12-10) |
| D-46 | **A node can open its worker tunnel to the coordinator, rather than wait to be called.** `--tunnel-dial HOST:PORT` on the agent, `--node-port` on the coordinator. The agent keeps 3 spare connections; certificates are pinned both ways as before, and only verified connections are kept. A one-byte ping shows that a connection works before it is used. Listening (`--tunnel-listen`) still works. | The campus network drops connections from the server network to Wi-Fi clients, so a coordinator on the Linux server could not reach the Mac or the laptops. Workstations also need no inbound firewall rule. | Accepted (Colin, 2026-12-10) |
| D-45 | **IdleMesh's goal is a model too large for any one machine, spread over many modest ones with a light load on each; speed comes second.** Layers are shared in proportion to what each machine offers (memory budget and contribution level). The coordinator holds the output layer and, having more to offer, may do somewhat more. Answers may take minutes to 24 hours. Narrows D-44: replicas are for small models. | Colin (2026-12-09 and 10): university students and faculty share a large on-premises model through a priority queue. Filling one machine first puts the work on the coordinator. First target: about 10 machines (the Linux server as coordinator, the Mac, the Windows PC, 8 HP EliteBook x360 laptops). | Accepted (Colin, 2026-12-10) |
| D-44 | **Replicas are the main way to serve students; a split is for a model too large for any one node, on wired nodes.** The router already prefers replicas when a node holds the whole model (S7.2); this makes it the plan's intent. PROJECT_PLAN Phase 2's goal and the Sprint 11 exit are reworded to match; the 70B split stays as the test of the split path, not the headline. | The machines on 2026-12-09: the planner gave remote machines one layer each because a remote stage costs more than it saves over campus links, and Wi-Fi RTT jitter (11 to 700 ms) lands on every token of a split. A replica on one A6000 served 503 tokens/s with one slot and 2206 with 16 (0.5B q8). | Accepted (Colin, 2026-12-09) |

### Follow-ups

- **Installer (D-48):** unsigned, so Windows may warn on a downloaded copy; a laptop that sleeps leaves the mesh;
  removing IdleMesh from a laptop leaves its entry on the coordinator. On Linux, GNOME says a computer is idle only
  after its screen blanks, so one set never to blank never helps (the installer says so); lid state is unknown.
- **Model choice by load (Colin's idea, 2026-12-10, not built):** serve a smaller model when the load is high or
  machines are scarce, and the larger one again when resources return.
- **The queue does not survive a coordinator restart:** a request waiting or running then is lost. With answers that
  may take hours this matters more (D-47).
- Hidden reasoning counts toward a reply's limit, but not in the token counts shown or the daily quota.
- A split is not spread again when a machine comes back; it takes a deploy.
- The latency prediction is 40% low for the spread split.
- The macOS installer and Local Network permission (above), for the coordinator as well when it runs on a Mac.

---

## 2026-12-08 — Sudden departures: a node can go at any moment (D-43)

Status: **on branch `sudden-departure`** (from `sim-fleet`; not pushed). D-43 reviewed by Colin (2026-12-08) and
built; needs Michael's approval. Design and results: [docs/design/sudden-departure.md](docs/design/sudden-departure.md).

### What changed

| Area | Change |
|---|---|
| `deploy/sim/poweroff.py` | New: starts a reply, takes its node away mid-reply (`cut`: a power cut, every packet dropped, then frozen; `freeze`; `kill`), and records when every token arrived, when the coordinator noticed, whether the reply finished and repeated nothing, and whether the next request works. Always brings the node back. Results in `sim-poweroff-<route>-<mode>-<utc>.json`. |
| `deploy/sim/sim.py`, `agent-entrypoint.sh` | A `cap_gb` edited in `fleet.yaml` now reaches nodes already enrolled (the agent keeps the owner's cap in its state file from enrollment on). |
| `deploy/sim/fleet.yaml` | `lab-a-1` and `lab-a-2` capped at 0.9 GB (was 0.75): a whole-model replica of the 0.5B model uses about 788 MB, so the default fleet could not hold one. |
| `docs/design/sudden-departure.md` | The design, Colin's decisions, what was built and what it measured. |
| Stall watchdog (`scheduler.py`, new `api/liveness.py`) | Every running reply is read with a deadline (1.5 s, or 5 × the deployment's recent p95 gap between tokens). On silence the coordinator probes the node through its tunnel (one TLS handshake its agent must answer; 0.5 s, two tries). A node that does not answer is **lost**: its deployments go out of service, its replies move, and placement leaves it out until its next heartbeat. A node 7.5 s late with its heartbeat is probed too. A cancel now acts at once, even mid-silence. |
| `transport.py` | TCP keepalive (2 s idle, 1 s interval, 3 probes) on the coordinator's side of every tunnel connection. |
| Copies kept (`api/fleet.py`, table `kept_copies`) | The fleet pass keeps each model's copies at what was deployed, and at least the `min_copies` of the fleet window in force (site config; `busy-waking-hours` in the example: 2 copies on weekdays 08:00 to 22:00, 1 otherwise). A loss runs the pass within a second; a lost replica is restored on another node, a lost split gets a standby. A restore with no room retries after 30 s, doubling to 10 minutes, and at once when a lost node is back. |
| `recovering` event | Sent to the client the moment a reply starts moving, before another copy is found. |
| Leaving for power (new `agent/src/leaving.rs`, `yielding.py`) | A node that must stop for power keeps serving for `recovery.battery_handoff_s` (15 s, at most 20) while its replies move, reporting `leaving`. A battery with under about 10 minutes left at its current drain stops it the same way (`BATTERY_LOW`). |
| Owner first (`yielding.decide`) | A reply on a node whose owner came back moves whenever another copy has room. |
| Operating system notices (new `agent/src/os_notice.rs`) | Windows shutdown, restart, log-off (`WM_QUERYENDSESSION`) and sleep (`PBT_APMSUSPEND`), and the agent itself stopping (Ctrl-C, SIGTERM), send one heartbeat with `leaving_for` (1 s timeout); the coordinator treats the node as lost at once. `scripts/os_notice_check.py` checks it live on Windows: a local coordinator, three agents built for Windows, and the messages Windows sends at shutdown and sleep. |
| `api/replicas.py` | A replica stopped by its node's memory cap while loading fails at once with `MEMORY_CAP_EXCEEDED` and the memory it used. It used to stay "loading" until the 6 h load timeout. |
| `domain/placement.py` | A whole-model replica counts the token table too (`ModelSpec.embed_bytes`, from the GGUF): the 0.5B replica is planned at 787 MB (measured 788 MB; it was 643 MB). A replica's plan no longer says its node is "the coordinator's own machine". |
| Agent worker (`worker.rs`) | After a cap kill the worker starts again once the coordinator changes the node's assignment (it used to wait for the owner to raise the cap, leaving the node out of service). The hard OS memory limit sits a quarter above the cap (`os_limit_bytes`): Linux's limit counts memory reserved, not used, and aborted a 289 MB stage under a 450 MB cap; the watchdog still holds memory in use to the cap. |
| `idlemesh-agent policy` | New command: the owner shows or changes the memory cap, battery use and pause after enrollment; a running agent applies it at its next heartbeat. The simulated fleet applies `fleet.yaml`'s cap with it. |
| Site config | `recovery` section (stall, probe, `wait_s`, `battery_handoff_s`); `min_copies` on the fleet and on fleet windows. |
| `deploy/sim/` | Memory budget: the fleet's limits must total at most `memory_budget_gb` (4 GB), `up` refuses to start without that much free plus 1 GB, and every build and `down` hand Docker's VM cache back to Windows. Compile jobs default to 1. Files the containers read are written with Unix line ends. `poweroff.py` also measures when the lost copy is back. Disk (Docker's disk file filled C: on 2026-12-08 and Docker's VM died): `down` now deletes everything the run wrote (node disks, database, enrollments; `--keep-data` keeps them, and replaces `--wipe`); new `clean` also deletes the images, build cache and agent test volumes; builds run in a builder of the fleet's own (2 GB memory limit) whose cache is trimmed to 6 GB, and the images a rebuild replaces are deleted; `up` and builds refuse to start with under 20 GB free. |

### Decisions (D-xx)

| ID | Decision | Why | Status |
|---|---|---|---|
| D-43 | **A node can go at any moment without a word; the coordinator alone notices and recovers.** Colin (2026-12-08): two copies only in busy waking hours, one after hours and overnight; detection in 2 to 3 s to start with; a battery handoff of at most 10 to 20 s. A stalled reply makes the coordinator probe the node through its tunnel, and a node that does not answer is lost at once. Every model in use keeps somewhere to continue (a second copy, or a standby for splits), and lost copies are restored. Messages from a departing node (shutdown, sleep) only make this sooner. | Measured: a power cut or freeze is noticed only by the 15 s heartbeat timeout (11 to 14 s of frozen reply); a lost copy is never restored, so a second departure loses the reply; a split with no standby lost its reply. | Built; needs Michael |

### How it was verified

Baseline, simulated fleet, 2026-12-08: replicas with two copies completed under cut (11.0 s pause), freeze
(13.7 s) and kill (0.6 s), with nothing repeated. With one copy left, and for a split with no standby, the reply
failed with WORKER_LOST.

After the build: coordinator tests (new `test_sudden_departure.py`: a silent node probed and its reply moved in
under 4 s, a slow node keeps its reply, late heartbeats probed, lost copies restored, busy and after hours, OS
notices; plus tests for the cap kill, the token table and the leaving handoff) and agent tests (`leaving`,
`os_notice`, `policy`). Simulated fleet, 4 GB budget: a power cut mid-reply now pauses the reply **3.2 s** (noticed
after 2.8 s), completed with nothing repeated, next request fine (`sim-poweroff-replica-cut-20261208T202210Z.json`).

Then, once each with 2 or 3 nodes under the 4.5 GB limit on Docker's VM (`sim-poweroff-*-20261208T22*`, `T23*`):
replicas under cut 3.3 s, freeze 3.4 s, kill 1.0 s, all completed; the lost copy back after 12.1 s (42.4 s after a
kill, which boots the node cold). A split with a standby, cut: completed with a 3.1 s pause, the new standby ready 12.0 s later (72 s before the
OS-limit fix: its first load aborted). A split with no other
copy: WORKER_LOST in under 0.5 s with nothing crashed, the split back 14.1 s later. Split stages used less memory
than planned (175 of 229 MB; 419 of 481 MB). The agent built for Windows passed its tests natively (98) and
`scripts/os_notice_check.py`: out of service 0.23 s after a shutdown notice, 0.11 s after sleep.

### Follow-ups

- Five runs of the split with a standby, with the broken-standby fix (needs 4.35 GB free; the machine had 3.6 GB).

### Acceptance runs (2026-12-09)

Replicas, five runs of each: cut 3.6 s, freeze 3.0 s, kill 0.6 s, every reply completed with nothing repeated
and its copy back in 12 s (42 s after a kill); a node slowed to 500 ms each way was never called lost. Two bugs
found and fixed: the probe took a slow node for dead (it now times the connect and the handshake apart), and a
standby whose node was cut while idle stayed "ready" with a dead connection (the tunnel now reports a connection
the device dropped, and the deployment is replaced). `poweroff.py` has a `slow` mode, and no longer counts a
number cut short by the token limit as repeated.
- The OS notices on a real Windows laptop (checked here with the messages sent by a script).
- macOS and Linux sleep notices.

---

## 2026-12-03 — Simulated fleet in Docker; tensor hash cache in the data folder; per-stage traffic; output layer on the coordinator

Status: **on branch `sim-fleet`** (from `main`; not pushed). D-42 is Colin's direction (2026-12-03); D-40 to D-42
need Michael's approval.

### What changed

| Area | Change |
|---|---|
| `deploy/sim/` | A coordinator and agents in Docker containers on two subnets, with netem-shaped links: the real agent, llama.cpp v0.9.0 (CPU), mTLS tunnels and enrollment. `sim.py` builds, enrolls, runs `pilot` against it and drives churn (pause, kill, move, netem). For the Sprint 5 checks while the machines are away; [README](deploy/sim/README.md). |
| `partition.py` | Per-tensor hashes of a model file (FR 30 prefetch manifests) are cached in `tensor-hashes/<file sha256>.json` beside the coordinator's database, written atomically. They used to be kept in a `.difa-tensors.json` file beside the model. |
| `deploy/sim/sim-link.sh` | Links are shaped in both directions: the upload with the node's whole netem line, the download (an `ifb` device) with its rate. |
| Output layer (D-42) | When the device on the coordinator's own machine (`IDLEMESH_LLAMACPP_LOCAL_DEVICE`) is eligible, placement puts it in every split and gives it the output layer; the plan's `output_layer` says where the layer went and why, and `pilot deploy` prints it. `IDLEMESH_LLAMACPP_LOCAL_BACKEND` chooses how that stage runs: `MTL0` (the default, the Mac's Metal) or `rpc` (the device's own agent worker on loopback, for a Linux or Windows coordinator, CPU or GPU). Filtered devices in a plan now carry their name. The simulated fleet gains `coord-host`, an agent in the coordinator's network namespace. |
| `domain/placement.py` | Per-token traffic is figured per stage (D-41): each remote stage moves its hidden state, and only the stage holding the output layer also returns the logits. Each stage records `traffic_bytes_per_token`. `ModelSpec` gains `embedding_length` and `vocab_size` (from the GGUF header for own models; set for the Qwen catalog entry). |

### Why

The first deploy on the simulated fleet failed with a 500: the coordinator could not write the hash cache beside a
read-only model file (the container mounts the model folder `:ro`). The same happens to any coordinator whose model
folder is shared or protected. The cache is keyed by the file's hash, so it does not need to sit beside the file;
the data folder is always writable. A failure to write it there is an error again, not skipped: it would mean
the database's own folder is failing.

The three-node prediction check (runbook step 2) on the simulated fleet read +174%, then +190% with both directions
shaped. Counting bytes on each node's interface over a 72-token and an 8-token request showed where the 0.62 MB
per token comes from: 614.5 KB leaves the stage holding the output layer, 607.7 KB of it the logits (151,936
f32 values); the other stages move 10.5-18.7 KB. The predictor charged 0.62 MB to every remote stage, so a single
layer behind a 72 Mbps link cost 69 ms a token in the plan and almost nothing in fact.

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-42 | **The coordinator's machine holds the output layer of every split it can, and each network or subnet gets a beefier central machine as its coordinator.** The logits (`vocab_size × 4` bytes per token, about 97% of a split's traffic on Qwen2.5-0.5B) then never cross the network, and remote stages move only their hidden state. If that device is not eligible or cannot hold the output layer, the best-ranked device holds it, and the plan says why. Petals keeps the output layer with its client for the same reason. | Measured on the simulated fleet: with `coord-host` holding the output layer, every remote stage moved 10.5-18.6 KB per token (lab-a-1 had moved 626 KB holding it). The three-node prediction check went from +40.9% to +2.7% (45.0 ms predicted, 43.8 ms measured). | Colin, 2026-12-03 (direction); needs Michael's approval |
| D-41 | **Per-token link traffic is per stage: hidden state for every remote stage, plus logits for the stage holding the output layer.** `stage_overhead_bytes` (8.6 KB) + 2 x 4 x `embedding_length` + 4 x `vocab_size` on the output stage. Placement scores a device as if it held the output layer (the best-ranked does), so the output layer still avoids slow links. Models with unknown sizes, and plans stored earlier, keep the flat 0.62 MB. | Measured on the simulated fleet (above). The flat figure over-charged middle stages about 40-fold. | Proposed |
| D-40 | **The coordinator keeps derived data about model files in its own data folder, never beside the model.** First case: the tensor hash cache (`tensor-hashes/`). Old `.difa-tensors.json` files beside models are ignored and can be deleted; the first deployment of each model hashes it once again. | A model folder may be read-only or shared by several coordinators; the data folder is the coordinator's own. | Proposed |

### How it was verified

- `coordinator/tests/unit/test_partition.py` (7 pass): the cache is reused, kept per file hash, rewritten when
  corrupt, nothing is written beside the model, and a hash that cannot name a file is refused.
- `coordinator/tests/unit/test_links.py`: per-stage traffic against the measured figures, a slow middle stage,
  the output layer kept off a slow link, and stored plans keeping the flat figure; `test_models.py`: sizes read
  from the GGUF header. Whole suite on Windows: 347 passed, 23 skipped (live tests: no agent or llama.cpp build
  on this PC yet).
- The simulated fleet: deploy, prefetch and load across three containers with the model folder read-only; the
  cache written on the first deployment and reused on the second.
- Runbook step 2 on the simulated fleet (wifi-1 one layer at 80 Mbit, lab-a-2 one layer, lab-a-1 22 layers and the
  output): predicted 138.9 ms a token before D-41 and 68.8 ms after, against 47.8-48.8 ms measured (+190% to
  +40.9%). With `coord-host` holding the output layer and 21 layers (D-42): 45.0 ms predicted, 43.8 ms measured
  (+2.7%). `experiments/llamacpp-feasibility/results/sim-pilot-docker-20261203T*.json`.
- `test_links.py` (D-42): the coordinator's device takes the output layer even when ranked lower, scores leave the
  logits out when it does, and a paused, missing or too-small coordinator device falls back with the reason;
  `test_llamacpp_local.py`: the local backend setting. Whole suite on Windows: 353 passed, 23 skipped.

### Follow-ups

- One simulated run within 3% is not the acceptance: the compute term read +30% on a single simulated node
  earlier, and containers share the laptop's CPU. Rerun step 2 on the real machines with the coordinator's own
  device holding the output layer.
- `docs/research/backend-options.md` and `PROJECT_PLAN.md` corrected (the 0.6 MB per stage was the output stage's
  logits); Petals' layer selection and route choice noted for the stage engine (backend-options §5.5, Sprint 17).
- D-41 makes predictions lower, so it does not explain the real three-machine runs' under-prediction (-42.8%,
  S4.7): rerun step 2 on the machines.

---

## 2026-11-27 — Sprint 8 (in progress): queue at scale, yield, recovery, standby, canaries, alerts, fleet scaling

Status: **on branch `sprint-8`** (from `sprint-7`; neither pushed). Stories S8.1 to S8.7, S8.9 and S8.10 (v1)
are done. Story status is in [Sprints.md](Sprints.md#sprint-8--campus-scale-queue-yield-recovery-fleet-scaling-and-canaries).

### What changed so far

| Story | Change |
|---|---|
| S8.1 | Per-user `queue.rate_per_minute` (default 30) and `queue.daily_output_tokens` (default 0, none), refused with `REQUEST_RATE_LIMITED` or `QUOTA_EXCEEDED` and a Retry-After. A split deployment is planned for `active_generations` sequences (KV for each, llama-server `-np` to match, context per slot kept) and each request reserves one share. `experiments/load/simulate_users.py`. |
| S8.3 | The scheduler moves a request whose deployment is lost or which is handed off to another deployment of its model: the streamed text goes in as an assistant prefill, and output repeating it is dropped (llama-server v0.9.0 answers a prefill from the beginning). `max_attempts` (3), `recovery_wait_s` (20, only while another deployment exists or a replacement loads). `recovered` event; `recoveries` table. |
| S8.2 | The agent sends a heartbeat at once when it starts yielding. `api/yielding.py`: no new work on a yielding deployment; per running reply, finish at the throttled speed or hand off, whichever is estimated faster; release when drained. `departures` table by kind. |
| S8.4 | `api/standby.py`: `standby: true` loads a second split on disjoint nodes, promoted on a loss; otherwise re-plan and reload (`split_reload`). `reloads` table. |
| S8.5 | Metrics `departures`, `recovery-summary`, `recoveries`; Grafana "Recovery and drain" row; research export `recoveries.csv`, `departures.csv`. |
| S8.6 | `api/canary.py`: three synthetic golden prompts (`count`, `capital`, `code`) every `IDLEMESH_CANARY_EVERY_S` (3600) on each idle deployment; reference and speed baseline per setup; outcomes `reference`, `ok`, `slow`, `drift`, `failed`, `skipped`. Admin `POST .../canaries/run`, `DELETE .../canaries/references`; metrics `canaries`, `canary-runs`. |
| S8.7 | `api/alerts.py`: rules `error_spike`, `node_silent`, `crash_loop`, `queue_wait`, `canary_regression` (settings `alert_*`). `GET /api/v1/groups/{id}/alerts`, `POST .../alerts/{id}/acknowledge`, metrics `alerts`. |
| S8.9 | `api/fleet.py`: `autoscale: true` on a replica deployment; site config `fleet` (now applied) with `windows` and `scale_down_after_s`. `GET /api/v1/groups/{id}/fleet`, `DELETE .../fleet/autoscale/{model}`; metrics `fleet`, `fleet-events`; departures kind `scale_down`. |
| S8.10 | `federation.py` (identity, signing, peers, `PeerRuntime`) and `api/federation.py`: `GET /federation/v1/summary`, `POST /federation/v1/requests` (signed); `GET /api/v1/federation` (identity and peers), metrics `federation`; site config `federation`. The scheduler keeps peers' deployments apart from the group's own, holds a peer's messages in memory only, and never forwards a request a peer sent. |

Schema version 7 still (new tables only: `recoveries`, `departures`, `reloads`, `canary_runs`, `canary_refs`,
`alerts`, `autoscale`, `fleet_events`, `fleet_usage`). Error codes `REQUEST_RATE_LIMITED`, `QUOTA_EXCEEDED`,
`CANARY_REGRESSION`, `CANARY_BUSY`, `ALERT_RAISED`, `FEDERATION_BUSY`, `FEDERATION_UNAVAILABLE`,
`FEDERATION_UNTRUSTED`, `FEDERATION_MODEL_MISMATCH`, `FEDERATION_DISABLED`.

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-35 | **Alerts stay on the coordinator for now.** Administrators see them, and the logs and crash reports behind them, after signing in (API and Grafana). Email and chat webhooks come later. | Colin, 2026-11-30: keep alerts local, somewhere an admin signs in to check alerts and logs, and build delivery out later. | Colin |
| D-36 | **Fleet scaling scales replicas only.** A model deployed with `autoscale: true` must fit one node; a split cannot grow or shrink node by node, and its recovery capacity is a standby split (S8.4). The fleet minimum is shared among autoscaled models, busiest first; a surplus replica is released only when idle and after `scale_down_after_s`. | Adding a node to a split means re-planning and reloading the whole model, which interrupts it; replicas start and stop on their own. | Proposed |
| D-39 | **The coordinator database's disk sync is a setting, `IDLEMESH_DB_SYNC`: `full` (the default, unchanged) or `normal`.** `full` waits for the disk on every commit; `normal` (with the WAL journal already used) syncs at checkpoints, so a power cut can lose the last commits but never corrupts the database. Only the Linux dev coordinator uses `normal` for now; the choice for real deployments is open. | The Linux dev server's virtual disk takes about 160 ms per sync (8 KB/s of synced 4 KB writes, against about 1 ms on an SSD). Each request commits several times, so with `full` that coordinator tops out at roughly 1-2 requests a second and the queue test failed there (2026-12-01). | Colin, 2026-12-01 (dev server only; production default held until he decides) |
| D-38 | **Federation v1 (S8.10).** A student's request enters at their own network's coordinator, which keeps the chat. Peers are connected by administrators only: each lists the other's address and control-certificate fingerprint. One institution, on campus only; use from off campus is a possible later goal. Local students first: peers together get at most `serve_share` (half) of a model's slots, and none while local requests wait. A request goes only to a peer that already serves the model (no remote loading), and crosses one network boundary at most. The serving side holds the text in memory only and stores none. | Colin, 2026-11-30, answering the five questions in docs/design/federation.md. | Colin |
| D-37 | **Canaries run only on an idle deployment, against a reference per setup.** A canary holds one slot and waits up to 30 s for the deployment to be idle, else it is skipped. The reference is per model, route, backend digest and node set, so a deliberate upgrade or a move starts a new reference instead of an alert. | llama.cpp output can change slightly when other sequences share the batch, which would read as drift; a single reference per model would alert on every legitimate change. | Proposed |

### Verified so far

- API tests for each story (`test_queue_load.py`, `test_recovery.py`, `test_yield.py`, `test_standby.py`,
  `test_recovery_metrics.py`); recovery with a runtime that continues a prefill and one that echoes it.
- Live, two real agents: the S8.3 kill mid-reply (`test_recovery_agent.py`); S8.9 scale-up and scale-down
  (`test_fleet_agent.py`).
- Live, one real agent: S8.6 canaries match a real llama-server replica's greedy output twice
  (`test_replica_agent.py`).
- API tests: `test_canary.py`, `test_alerts.py`, `test_fleet.py`.
- Two coordinators over HTTPS on this PC (`test_federation.py`): a model not served at home runs on the peer
  and nothing stays there; a busy network forwards after waiting and uses its own node first; a loss on the
  peer finishes the reply at home with nothing repeated; peers' share; strangers, replays and a wrong
  fingerprint refused.
- Not yet: a person at a real node (S8.2), split reloads with real llama.cpp (Mac head), Grafana rendered, the
  live tests rerun while someone uses the dev PC (to confirm simulated nodes ignore its keyboard and mouse),
  federation with real agents behind both coordinators and across two real networks.

### Fixes found by later test runs

- **A request could be moved back to a node that had just died.** A killed node's deployment stays listed until
  its heartbeat times out (a few seconds). In that window a second move (the surviving node yielding to its owner)
  sent the reply back to the dead deployment, and it failed after three attempts. The scheduler now remembers
  each deployment a request was lost on and never moves it back there. A handoff with nowhere else to go now
  finishes on its own (yielding) deployment at the throttled speed instead of failing: outcome `stayed` in
  `recoveries`, counted on its own in `recovery-summary` and the Grafana table.
- **Simulated nodes yielded to whoever used the test PC.** A node started with `--simulate` stands in for
  another machine but read this machine's keyboard and mouse, so the live tests failed while someone worked at
  the PC. It now reads as a machine left alone (as with the throttle, which already skipped simulated nodes).
- **The queue load test compared timing luck** (found on the Linux server, 2026-12-01). Its two heavy users
  kept exactly as many requests going as there were slots, so no backlog formed: a heavy request landed in the
  slot its predecessor had just freed, while a light one waited for the next free slot, and "light users wait no
  longer than heavy ones" failed. The heavy users now keep eight requests going for four slots
  (`per_member_queue=4`), so the check measures what it claims: light requests go ahead of a real backlog.
- **The coordinator database waited for the disk on every commit**, which a slow virtual disk turns into a
  ceiling of a request or two a second (D-39). `IDLEMESH_DB_SYNC=normal` lifts it; the default is unchanged.
- **A node on Wi-Fi could stop reaching the coordinator until restarted** (the MacBook, 2026-12-01). Every
  heartbeat failed at once, every 5 s, for minutes, while new connections from the same Mac (curl, nc) worked;
  restarting the agent cleared it. The log said only "error sending request", so the cause is unknown. The
  agent now logs every cause of a failed heartbeat (`control::error_chain`), replaces its control client after
  two failures in a row (as the restart did), and uses TCP keep-alive with idle connections dropped after 20 s.
  `test_agent_reconnect.py` freezes a live agent's connection through a relay and checks it heartbeats again;
  that case already recovered after one timeout, so it is a regression test, not a reproduction. If the Mac
  fails again, the log names the cause.
- **`idlemesh-agent run --assume-idle`** (testing only): the machine counts as idle whatever its keyboard and
  mouse do, but keeps its real hardware, links, throttle and subnet, unlike `--simulate`, which stands in for
  another machine. It records no idle samples or state changes, so test sessions do not teach the availability
  predictor a machine that is never used, and it logs a warning at start. For hardware checks on machines people
  are working at.
- **Ollama endpoints and the official client** (S7.4): `"tools": []` and other empty unsupported fields are
  accepted (only a value that asks for the feature is refused), and `total_duration` uses `perf_counter`.
  `test_ollama_client.py` runs the official Python client in process; it is skipped where the client is not
  installed (it is not an IdleMesh dependency).

---

## 2026-11-27 — Sprint 7: replica serving, router, many deployments, Ollama API, own models, request metrics

Status: **on branch `sprint-7`** (branched from `sprint-6`, PR #9, not merged yet). Story-by-story status is in
[Sprints.md](Sprints.md#sprint-7--replica-serving-ollama-api-and-request-metrics).

### What changed

| Story | Change |
|---|---|
| S7.1 | Agent: the worker has two modes on one loopback port, behind one tunnel: `rpc` (ggml-rpc-server, a split stage) and `replica` (llama-server with the whole model). A heartbeat assignment with `route: "replica"` names the model file, its SHA-256 and size, a download path and an API key; the agent fetches it once from `GET /api/v1/devices/{id}/replica-model` into `<cache>/models/`, checks it like the probe model, then switches modes. The key reaches llama-server through `LLAMA_API_KEY`. Agents report `can_replica` (llama-server beside the worker), the worker's `mode` and `deployment_id`, and the download's state. |
| S7.1 | Coordinator: `runtime/replica.py` streams from a node's llama-server through the tunnel's loopback forwarder. Replicas load asynchronously (202, state `loading`); the liveness monitor opens the tunnel and waits for `/health` once the node reports the replica running, and fails it on a reported download error or `prefetch_timeout_s`. A replica whose node stops serving it is dropped alone. Settings: `model_dir` (`IDLEMESH_MODEL_DIR`) for coordinators with no llama.cpp head of their own. |
| S7.2 | Router v1 in `POST .../deployment`: `route` (auto, replica, split), `replicas`, `slots`, `replace`. Auto chooses replicas when an eligible node other than the coordinator's own holds the whole model (placement's `single_device_fit`) and reports `can_replica`; `require_all` and `prefetch` mean a split. A replica's latency budget has no network term (tokens stream back; no round trip sits on the decode path). |
| S7.3 | The scheduler keeps several deployments per group, each with its slots (a replica: `slots`, llama-server `-np`; a split: `active_generations`), its ledger and its running requests. Requests carry their model (`requests.model`); `group-default` is the most recently deployed model. Dispatch takes the first waiting request in fair-queue order whose model has a free slot (`FairQueue.take`, which keeps the round-robin). Device loss fails only the requests on that deployment. `/v1/models` lists every served model; `GET .../deployment` lists every live deployment. |
| S7.4 | `api/ollama.py`: `/api/chat`, `/api/generate`, `/api/tags`, `/api/pull`, `/api/show`, `/api/ps`, `/api/version`. NDJSON streaming by default, done objects with nanosecond durations from the inference record, `:latest` ignored, `options.num_predict`, `temperature` and `seed`; images, tools and JSON format refused. Same admission and credential as `/v1`. |
| S7.5 | `models.py` and `api/models.py`: `GET/POST /api/v1/groups/{id}/models`, `GET/DELETE .../models/{name}`. Sources `hf.co/<org>/<repo>:<file>.gguf`, https URLs, `local:<file>.gguf`. Refused with `LICENSE_NOT_ACCEPTED`, showing the licence, without `accept_license: true`; `model.license_accepted` and `model.add` audited. The SHA-256 given is checked, or the one produced is pinned; a file that declares another licence is refused; the placement spec comes from the GGUF header (layers, bytes per layer, head, KV per token, context). Error codes `MODEL_EXISTS`, `MODEL_PULL_FAILED`, `MODEL_DIR_UNSET`. |
| S7.6 | `inference_events`, one row per finished request, no text: queue wait, TTFT, duration, prompt and completion tokens, tokens/s, predicted and actual ms/token, route and reason, nodes, attempt, outcome, error code, llama-server's timings, coordinator, backend and agent versions (agents now report `agent_version`). Pruned with the telemetry. Metrics `inference`, `inference-summary`, `inference-events`; Grafana **Requests** row. The scheduler times with `perf_counter` (Windows' monotonic clock ticks every 15.6 ms). |
| S7.7 | `experiments/batching/np_throughput.py` and results: throughput against `-np` on one node and over loopback RPC. |
| S7.8 | Agent `throttle.rs`: duty cycling by suspending and resuming the worker (SuspendThread on Windows, SIGSTOP/SIGCONT on Unix), each pause sized from how long the worker really ran; CPU affinity from the level (Windows, Linux). Hidden command `idlemesh-agent throttle --pid N --duty D [--cores C] --seconds S`. |

Database schema version 7: `requests.model`, `inference_events`, `models`. No new dependencies (one more
`windows-sys` feature, `Win32_System_Diagnostics_ToolHelp`).

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-31 | **Replicas run in the agent's existing worker slot.** The worker switches between rpc-server and a whole-model llama-server on the same loopback port, so the mTLS tunnel, its pinning, the bandwidth test and every owner control (cap, OS limit, pause, lease, governor) apply unchanged. The node downloads the model from its own coordinator over the pinned channel and verifies it; the coordinator reaches llama-server only through the tunnel, with a per-deployment key that is never stored or shown. A coordinator needs no llama.cpp head to serve replicas. | One network-facing listener per node, no new trust, nothing more to install (D-07), and owners keep the same controls whatever runs. Replicas are the default path for student traffic (D-05). | Proposed |
| D-32 | **Ollama endpoints require the same application credential as `/v1`.** Ollama libraries and front ends that send headers (the official Python and JavaScript clients, Open WebUI) work; the bare Ollama CLI, which sends no credential, does not. | An unauthenticated endpoint would let anyone on the network use the fleet and bypass the fair queue's per-user limits. | Proposed |
| D-33 | **Run-time throttling from outside llama.cpp.** Below level 0.5 the agent duty-cycles the worker by suspending and resuming it, never below 2%, and limits its cores by CPU affinity; no llama.cpp patch. | Upstream llama.cpp v0.9.0 reads its thread count only at start and cannot pause between decode steps; a patch would have to be rebuilt and shipped for every backend (D-07). Suspension also stops GPU kernel launches, so one mechanism covers CPU and GPU. | Proposed |
| D-34 | **Replica slots default to 1; 4 is the recommendation for CPU replicas of small models.** | S7.7: 4 slots nearly double throughput on the dev PC with each reply still at 26 tokens/s, but each slot reserves its own KV cache, so the default stays safe until GPU nodes and larger models are measured. | Proposed |

### How it was verified

- Rust unit tests: replica assignment parsing and switching with a cached model, a failed download keeps rpc
  mode, the replica command line (key only in the environment), duty and slice rules. By hand
  (`cargo test --release throttle -- --ignored`): a busy process at 5% duty used 4.7% CPU and resumed fully.
- API tests: `test_replicas.py` (router, assignment and download, asynchronous loading, two replicas in
  parallel, a split when the model does not fit, nodes without llama-server, a failed download, a stopped
  replica, models side by side), `test_models.py` (licence refusal before any download, a real download
  from a loopback server, wrong hash and declared licence, audit, deploying an own model, a spec from a
  header), `test_ollama.py` (wire format, streaming and not, refusals, `/api/pull`),
  `test_inference_metrics.py` (records, percentiles, no text in records).
- Live, real agent and llama-server on the dev PC (`test_replica_agent.py`): the agent downloaded and
  verified the 676 MB model, switched modes, and a request through the tunnel completed with
  llama-server's timings recorded; pausing dropped the replica; a 200 MB cap killed it at 647 MB.
- Live throttle: a real llama-server generating ran at 3.9% of its speed under a 5% duty (1.9 tokens/s),
  then recovered to 44.5 tokens/s.
- The spec read from Qwen2.5-0.5B's own header matches the catalog's measured entry to 0.01% on every field.
- The official Ollama Python client (checked during Sprint 8, see there) works with list, ps, show, chat and
  generate.
- Not checked: the Grafana panels rendered, GPU use under
  the throttle, batching on GPU nodes, and replicas across machines. See
  [docs/runbooks/sprint5-hardware-checks.md](docs/runbooks/sprint5-hardware-checks.md), section "Sprint 7".

### Follow-ups

- Recovery across replicas mid-reply is S8.3; yielding with the throttle and handoff is S8.2.
- A CPU head for the coordinator's own stage (the Mac-only `-dev MTL0` path) is still open.
- Raise the replica slot default once GPU nodes are measured (D-34).

---

## 2026-11-27 — Sprint 6: availability predictor, placement terms, accuracy metric, dataset export

Status: **on branch `sprint-6`** (branched from `sprint-5`, which is pushed and not merged yet). Story-by-story
status is in [Sprints.md](Sprints.md#sprint-6--availability-predictor-phase-1-exit).

### What changed

| Story | Change |
|---|---|
| S6.1 | New coordinator package `predictor/`. `model.py` turns a node's idle samples into availability runs (a node is available while its state is `idle` or `serving`; a gap longer than three sample intervals counts as unavailable) and counts, for each hour of the week and each horizon, the available samples and how many stayed available for the next N minutes. Samples whose outcome runs past the end of the data are left out. An hour with few samples leans on the node's weekly rate, and that on the fleet's: p = (stayed + s x prior) / (n + s). |
| S6.1 | `service.py` refits every enrolled, unrevoked node from the last `predictor.window_days` (28) of samples every `predictor.recompute_every_s` (hourly), stores the counts in `node_availability` (a few kB per node) and keeps them in memory. `GET /api/v1/groups/{id}/devices/{device}/availability` (administrators): the estimate now, the placement term in the device's current state, and all 168 hours. Hours of the week use the coordinator's local time, as the off-hours rule does (no `tzdata` on Windows, so no named zones). |
| S6.3 | Placement gains an **availability** score component (weight 0.2): p_stay when the node is idle now, p_available x p_stay when it is not (D-28). The weights become bandwidth 0.35, latency 0.25, availability 0.2, power 0.1, stability 0.1. **Capacity is weighted by the contribution level** (D-29): the bandwidth score and each stage's `est_compute_ms` use measured bandwidth x level. A node at level 0 is filtered out with the governor's reason. Each score carries `inputs` (level, reason, effective bandwidth, availability basis) and each stage `availability`, `contribution_level` and `effective_bandwidth_gbps`. `GET .../devices` shows `availability` and `contribution_level`. |
| S6.2 | `predictor/evaluate.py`: fit before a split, score after it. Brier score, skill against the fleet's rate and each node's own rate, calibration in ten bins, per node. `experiments/analysis/predictor_eval.py` (command line) and `predictor-evaluation.ipynb` (calls it; plots calibration if matplotlib is installed). `predictor/synthetic.py` makes a synthetic office, lab, server and laptop fleet for tests and for the notebook until real data exists. |
| S6.4 | Every `predictor.accuracy_every_h` (6) the coordinator scores the last 24 h against a fit made without them and stores one row per node and horizon, and one for the fleet, in `predictor_accuracy` (pruned with telemetry). `GET /api/v1/metrics/predictor-accuracy`. The Grafana dashboard gains an **Availability predictor (S6)** row: fleet predicted vs. actual, drift by node (predicted minus actual), Brier by node. |
| S6.5 | `scripts/export_dataset.py`: idle samples, state and lid events, and network figures as CSV with a manifest (row counts, SHA-256). Only nodes whose current consent allows it (D-30); nodes renamed by a private seed; no device IDs, names, node keys, org or site IDs or receive times; reads a copy of the database. Columns in [docs/telemetry-schema.md](docs/telemetry-schema.md). |
| — | The live tests that put the coordinator's stage on Metal (`needs_metal_head`) are skipped off macOS, and the flaky crashing-worker test is skipped on Windows (see Sprint 5 follow-ups). `Store.close()`. |

Database schema version 6: `node_availability` and `predictor_accuracy`. Site config section `predictor`
(`window_days`, `horizons_min`, `default_horizon_min`, `prior_strength`, `recompute_every_s`, `accuracy_every_h`).
No new error codes: a failed refit or accuracy run is logged as `INTERNAL` and never stops the liveness monitor.
No new dependencies.

### Decisions

| ID | Decision | Rationale | Status |
|---|---|---|---|
| D-28 | **Availability predictor v0 and its placement term.** Available means the owner is away (`idle` or `serving`). Per node, per hour of the week (coordinator local time), per horizon (30, 60, 120 min): the chance of staying available, shrunk towards the node's weekly rate and then the fleet's. Placement uses the 60-minute figure: p_stay for a node idle now, p_available x p_stay otherwise, with weight 0.2. | PROJECT_PLAN Phase 1 names the hour-of-week histogram. It needs no training, is explainable per node, and is the baseline E1 compares richer predictors with. A node at the keyboard now can still be planned for, but only as likely as it is to become idle and stay. | Proposed |
| D-29 | **Placement scales a node's throughput by its contribution level, not its memory.** Effective bandwidth = measured bandwidth x governor level; a node at level 0 is not placed. | D-20: the level sets the worker's threads at its next start, and memory follows the ceiling, not the momentary level. A node held at 0.5 by a time window decodes about half as fast. | Proposed |
| D-30 | **The research export follows current consent and leaves no identifiers.** Samples only from nodes whose owner's current consent allows them; nodes renamed by a private seed; UTC to the second; reproducible from the same database, seed and range. | An owner who withdraws consent expects their data to stop going out, even if it is still stored for retention. A seed makes exports repeatable for the paper without publishing the coordinator's keys. | Proposed |

### How it was verified

- Unit tests (`test_predictor.py`): hour of the week (Monday 00:00, other zones), runs ending at an unavailable
  sample, a gap or the end of the data; counts per hour and horizon; censored samples left out; the one-pass
  count equal to a brute-force definition on 3,000 random samples; shrinkage; the placement term; outcomes
  equal to counts; the evaluation and the accuracy record on a synthetic three-week fleet.
- Placement unit tests (`test_domain.py`): the more-likely-idle node is chosen between two equal nodes; a node
  at level 0.5 is planned at half its bandwidth and loses to a slower node at full level; level 0 is filtered
  with its reason; without a predictor or a level both terms are neutral.
- API tests (`test_availability.py`, `test_dataset_export.py`): samples uploaded through telemetry, then the
  availability endpoint (a steady node above 0.9, a restless one below 0.2), a deployment that picks the
  steady node, the accuracy metric, admin-only access; the export's consent rules, no identifiers in any file,
  identical bytes from the same seed, the time range.
- Offline evaluation on the synthetic fleet (8 nodes, 28 days fitted, 7 scored):
  [results](experiments/analysis/results/predictor-eval-synthetic-seed1.md). At 60 minutes, Brier 0.049
  against 0.092 for each node's flat rate (skill 0.47) and 0.116 for the fleet rate. Office desks gain most
  (skill 0.80); lab machines and the server gain little or slightly lose, as their idle time does not follow
  the clock. **This is synthetic data and says nothing about real machines.**
- Not checked: real idle data (none on the dev PC), the Grafana panels rendered, the notebook run in Jupyter
  (not installed; its code cell was run with plain Python).

### Follow-ups

- **S6.6 Phase 1 exit** needs at least 5 nodes on at least 2 OSes reporting for 2 weeks, so it waits for the
  machines. Then run the notebook on the real database and compare with the live accuracy panel.
- The predictor ignores the governor's time windows. A window that caps a node at night makes it "available"
  at a low level; the contribution term handles the level, but a later predictor could learn levels too.
- Hour-of-week only: no holidays, no term calendar. E1 compares richer predictors against this baseline.
- A Grafana time-zone note: the heatmap and the predictor use the coordinator's local time; the dashboard uses
  the browser's.

---

## 2026-11-27 — Sprint 5: network graph, clusters by subnet, decode probe, bandwidth test, network view

Status: **on branch `sprint-5`.** Story-by-story status is in
[Sprints.md](Sprints.md#sprint-5--network-probes-and-the-network-graph).

### What changed

| Story | Change |
|---|---|
| S5.4 | New coordinator package `graph/`. `network.py` combines measurements into links (for each direction, the newest value of each field; then the higher RTT and lower bandwidth of the two directions), applies the threshold rule, finds connected components and gives clusters stable IDs (a cluster keeps the ID most of its members had; larger clusters choose first). `service.py` recomputes clusters over enrolled, unrevoked devices every `clusters.recompute_every_s` and logs each node that changes cluster. Edges to the coordinator are stored but do not join nodes. |
| S5.4 | Agents can upload `net_edge` telemetry records (`dst` = peer device ID or `coordinator`, `method`, RTT p50/p95, bandwidth, sample count). They are stored in `net_edges` under pseudonymous node keys, deduplicated on retry, pruned with the other telemetry, and need the owner's **diagnostics** consent. `NetEdge` added to the telemetry proto draft. |
| S5.4 | `GET /api/v1/groups/{id}/network` (group administrators): devices with their cluster, measured links with `joins` (whether the link passes the threshold), and clusters. Node keys never leave the coordinator. |
| S5.4 | Site config section `clusters` (`max_rtt_ms`, `min_mbps`, `max_age_h`, `recompute_every_s`). |
| S5.1 | The agent reports `network.subnet` in its capabilities: the network address and prefix of the interface it uses to reach the coordinator (never its own address), rechecked every minute and logged when it changes. The coordinator records the subnet in `node_networks` and the heartbeat-timed RTT to itself in `net_edges` (method `heartbeat`), **only on change**: the first figure, a new subnet, a change of more than 50% and 1 ms, or the daily refresh (`probes.rtt_refresh_h`). A steady desktop costs about one row a day. Needs diagnostics consent. |
| S5.1 | Clusters never span subnets (D-24). Within a subnet, pairs with no direct measurement get a **relayed** link: the sum of both nodes' RTT to the coordinator, an upper bound on their direct path. The admin network view shows each device's subnet and coordinator RTT, and each link's `source` (`measured` or `relayed`). |
| S5.1 | Site config `probes`: `rtt_every_s` (never used) replaced by `rtt_refresh_h` (24) and `rtt_change_pct` (50); `bandwidth_every_h` default 24 → 168. `clusters.max_age_h` default 48 → 72 (three refreshes). |
| S5.6 | Agent `decode.rs`: llama-bench is found beside `--worker-bin` when `--decode-probe-bench` is not given. Without `--decode-probe-model`, the agent takes the reference model the coordinator offers (`decode_probe_model` in the heartbeat reply, sent only to a worker with no probe result yet), downloads it from `GET /api/v1/devices/{id}/probe-model` into `<cache>/probe/`, verifies size and SHA-256, and reuses it on later starts. The benchmark waits until the governor level is above 0 for a reason other than user activity, and no deployment is assigned (D-23). New error code `PROBE_MODEL_UNAVAILABLE`. |
| S5.2 | Agent `bulk.rs`: the worker tunnel answers a built-in bandwidth test. A connection whose first byte after the TLS handshake is `0xB7` (never a llama.cpp RPC command) is served by the agent and never reaches the worker; any other connection goes to the worker with its first byte intact. Frames: upload n bytes (the agent replies with the bytes and microseconds it timed), download n bytes (the coordinator times them), done. At most 64 MiB per transfer, 256 MiB and 120 s per test, one test at a time. |
| S5.2 | Coordinator `TunnelManager.measure_bandwidth`: 1 MiB each way to open the TCP window, then `probes.bandwidth_test_mb` (8 MiB) up and down; each receiver times from its first byte, and the planning figure is the slower direction. `graph/links.py` decides when a test is due and stores it in `net_edges` (method `tunnel_test`, which agents cannot upload). `api/netprobe.py` runs a sweep once a minute, on its own task, one node at a time (D-27). |
| S5.2 | `POST /api/v1/groups/{id}/devices/{device}/bandwidth-test` (administrators): test a link now, under the same rules except off-hours. `GET /api/v1/groups/{id}/network/probes`: each device's figure, whether a test is due, what blocks one, and the last result. The network view gains `coordinator_mbps` per node. `pilot.py` gains `network` and `bandwidth-test`, and `deploy` shows each stage's link. |
| S5.2 | Site config `probes`: `off_hours_start` (20:00) and `off_hours_end` (07:00), coordinator local time, weekends all day; `bandwidth_test_mb` (8). `bandwidth_every_h` (168) and `bandwidth_off_hours_only` (true) now apply. |
| S5.3 | Placement fills each device's `link_mbps` from its newest tunnel test (newer than 3 x `bandwidth_every_h`). That is the link from the worker to the head (the coordinator's llama-server), as the S5.1 follow-up asked. The per-token traffic term (0.62 MB per remote stage) now counts in the stage's `est_network_ms` and in the latency score. A remote stage with no figure is timed at load (4 MiB each way, kept in memory only without diagnostics consent), and `latency_budget.links_unmeasured` lists any still missing. No test shares a link with a deployment, a load or a prefetch. |
| S5.5 | New error codes `NET_PROBE_FAILED`, `NET_PROBE_REFUSED` and `LINK_DEGRADED`. `LINK_DEGRADED` is logged when a test is below half the last one, or when a heartbeat RTT rises by more than `probes.rtt_change_pct` (and 1 ms) on the same network. The coordinator's counts reach `error_events` as before. |
| S5.5 | Metrics endpoints `network-links` (figures over time, optionally one method), `network-nodes` (subnet, cluster, newest figures) and `network-graph` (node-graph frames); `errors` takes `codes` (a list, or `network`). The Grafana dashboard gains a **Network (S5)** row: cluster map, nodes-and-links table, link bandwidth, RTT, probe health. |

Database schema version 5: `net_edges` and `node_clusters`. New coordinator dependency: networkx (BSD-3-Clause).
No new error codes for S5.4 (a failed recompute is logged as `INTERNAL` and never stops the liveness monitor). No schema change for S5.2 and S5.3: tests are `net_edges` rows.

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-22 | **Clusterer v0: a networkx threshold graph, split into connected components, with first-guess thresholds.** A link joins two nodes when its median RTT is ≤ 5 ms and, once measured, its bandwidth is ≥ 100 Mbps; measurements older than 48 h are ignored. All four values are site settings. | PROJECT_PLAN names networkx, and a later clusterer can switch to community detection on the same graph. networkx is coordinator-only, so nodes are unaffected (D-07). The thresholds are a guess for a campus LAN, to be tuned against the building layout in the S5 demo. | Proposed |
| D-24 | **One dedicated coordinator per network, and clusters follow networks.** Each network (subnet) has its own coordinator machine; nodes on that subnet form its clusters and never join a cluster on another subnet. Coordinators reach the coordinators of other networks to exchange work, for example to hand a request to another network's cluster and return the result when the work there has finished (federation, S8.10). Work leaves a network when the local cluster is busy or too small for the model (Colin). Where a student's request enters is still open. | Colin, 2026-11-27. Within a network the paths are short and stable, so a node's RTT to its own coordinator is a good local figure, and the subnet is a boundary every node can report without new trust between nodes. Work crosses networks only between coordinators. | Colin |
| D-26 | **Chats are ephemeral until sign-in exists, then stored per user.** For now a student's chat disappears when they leave (no history kept). With sign-in (S9.1), chats are stored per user and persist across sessions, under the S9.5 retention rules. In federation (S8.10) chat history stays with the coordinator the student used, never with the network that ran the work. Today's DIFA groups keep branches for `retention_days` (30); that changes with S9.2 and S9.5. | Colin, 2026-11-27. | Colin |
| D-25 | **Network figures are recorded on change, not scanned.** RTT comes from heartbeats the agent already sends, and is stored only on change or once a day. Node-to-node peer probes come later, off by default, run on events (enrollment, a network change, an admin request) and only between likely neighbours on one subnet; their figures replace relayed ones. | Colin, 2026-11-27: most nodes are desktops fixed in one place, so a constant scan wastes node resources (D-12) for figures that rarely change. Relayed figures need no open port or peer trust on nodes (D-07). | Colin |
| D-23 | **Every worker runs the decode probe, with nothing to configure.** The agent uses llama-bench beside its worker binary, and the coordinator offers the catalog reference model (Qwen2.5-0.5B Q8, Apache-2.0) in the heartbeat reply. The agent downloads it once over the pinned channel, checks its SHA-256 and keeps it in its cache. The benchmark runs on its own thread, only while the governor would let the node contribute and no deployment is assigned; this now applies to the command-line flags too. | S4.7: CPU workers were planned from the memory-copy figure (34.1 GB/s on the dev PC against 27.6 GB/s measured by decoding). One-click nodes (D-07) cannot be asked to find a model file. The probe model is chosen by the operator for measurement, not offered to users, so it falls under D-10's exception for models we choose. A benchmark must not compete with the owner (D-12). | Proposed |
| D-27 | **The bandwidth test runs inside the worker tunnel, between each node and its coordinator, on events.** The agent serves it (no extra software, D-07), only the pinned coordinator can start it, and it never touches the worker. A test is due when a worker is first reachable or the node changes network, and then every `probes.bandwidth_every_h` in off-hours; an administrator can ask for one. Every test waits for the governor (level above 0 for a reason other than user activity), needs diagnostics consent to be stored, and never shares a link with a deployment. Node-to-node tests (peer probes) wait. | With llama.cpp RPC every token crosses only node-to-head links, and the head is the coordinator, so this one figure is the one placement needs. Most nodes are fixed desktops, so a weekly figure is enough (D-25), and a new or moved node is tested at once because placement otherwise leaves its traffic out. Peer probes need trust between nodes and two nodes that can reach each other, which the campus network blocks for the current machines. | Proposed |

### How it was verified

- Unit tests (`test_graph.py`): direction combining, newest value per field, the threshold rule, components through
  a third node, ID stability through joins, leaves, merges and splits, and recompute against the store (stale,
  coordinator and revoked-node edges left out).
- API tests (`test_network_graph.py`): uploads become clusters in the admin view, keys are pseudonymous, retries
  are ignored, diagnostics consent is required, bad records are refused, and only admins see the view.
- No real measurements yet: those come from the agent prober (S5.1).
- S5.6: Rust unit tests (exact-length copy with SHA-256, too many or too few bytes refused and cleaned up, offered
  names cannot leave the probe directory, a verified copy is reused, llama-bench found beside the worker). API tests
  (offer only to an unprobed worker, fetch needs that device's token, no offer without the model file). Live test
  with a real agent and llama.cpp on the dev PC: llama-bench found beside the worker, the 530 MB model downloaded
  and verified, and not downloaded again on the next start.
- **What the probe changes, from the S4.7 results.** llama-bench on the dev PC (4 threads) decodes the reference
  model at 52.6 tokens/s, or 27.6 GB/s, against the 34.1 GB/s memory-copy figure the planner used.
  - Two-machine run: the dev PC's stage (509 MB) becomes 18.4 ms instead of 14.9, so the prediction moves from
    −34.5% to about −26%, inside ±30%.
  - Three-machine run: the CPU workers held one layer each, so the probe changes almost nothing (about 0.1 ms).
    The missing ~22 ms/token is mostly the per-token traffic over three remote links (0.62 MB per stage per
    token), which placement leaves out while `link_mbps` is unmeasured. That needs S5.2 and S5.3; S5.6 alone
    cannot meet its ±30% acceptance on this run.
- S5.2: Rust unit tests (upload and download round trip, limits, unknown version, a closed connection). Live tests with the real agent (`test_bandwidth_agent.py`): through a relay capped at 50 and 200 Mbps the figure is within 15% (measured 49.7 and 197.3 by hand); a stranger's certificate is refused; llama.cpp RPC still passes through the tunnel before and after a test (real rpc-server).
- S5.2, S5.3, S5.5: unit tests (`test_links.py`: off-hours across midnight and weekends, when a test is due, storage, degradation by bandwidth and by RTT, old figures ignored, tunnel rows kept out of relayed links, the traffic term in the score and the budget, a link timed at load). API tests (`test_network_probes.py`: the sweep tests a new worker once; skips a node at the keyboard, without consent or without a tunnel; a failure is counted and not retried for an hour; the admin trigger and its refusals; placement with a stored figure and with one timed at load; the network metrics and the `codes=network` filter).
- **End to end on the dev PC:** one agent worker holding the whole model, reached through the capped relay ([results](experiments/llamacpp-feasibility/results/s5-link-loopback-20261127.md)). At 60 Mbps the prediction moves from 19 to 127 ms/token against 166 measured (−23%); at 150 Mbps, 77 against 150 (−49%). The relay adds about 29 ms RTT on Windows (timer resolution), so this run checks the measurement, not the acceptance.
- Not checked: real links, Wi-Fi, and the Grafana panels rendered. See [docs/runbooks/sprint5-hardware-checks.md](docs/runbooks/sprint5-hardware-checks.md).

### Follow-ups

- S5.1: unit tests for relayed links (same subnet only, direct figures win), the subnet rule (no cluster spans
  subnets; no known subnet, no cluster), relayed clusters from the store, and change-only recording (first figure,
  small and large changes, a network change, the daily refresh, two heartbeats in one clock tick). API tests: five
  devices on two subnets give two clusters from one row each; a host address or missing prefix is refused; no
  figures are recorded without diagnostics consent. Rust: subnet masking (IPv4 and IPv6) and the loopback case.
  On the dev PC the agent reports `10.0.0.0/24`.
- Placement now checks the head's own links (S5.3): the head is the coordinator, and each stage's link to it
  is tested.
- **Hardware checks** for S5.2, S5.3, S5.5 and S5.6, in order, in
  [docs/runbooks/sprint5-hardware-checks.md](docs/runbooks/sprint5-hardware-checks.md). The S5.3 and S5.6
  acceptance is the three-machine re-run there.
- Five live tests failed on the Windows dev PC before and after this work (`test_llamacpp` twice, `test_tunnel`,
  `test_prefetch`, `test_agent_worker`): they put the coordinator's own stage on "Mac Studio", and the runtime
  starts llama-server with `-dev MTL0` (Metal), which this PC does not have. They are now skipped unless the
  coordinator runs on macOS (`needs_metal_head` in `tests/integration/live.py`). `test_diagnostics_agent`'s crashing-worker
  test, flaky on Windows, is skipped there. A CPU head needs its own split rule (this llama.cpp build refuses
  `-dev CPU`); set that up later, then remove the skips.
- Peer probes (D-25, D-27): a design sketch is at the end of the hardware-checks runbook. The first
  cross-machine check of relayed clusters is step 4 there.
- Federation between per-network coordinators (D-24) needs a design: see S8.10.
- The probe runs once per agent start. A re-probe after a llama.cpp upgrade comes with the update channel (S10).

---

## 2026-11-20 — Sprint 4: config enrollment, crash reports, diagnostics, OS limits, governor

Status: **on branch `sprint-4` (PR #6, stacked on Sprint 3).** Story-by-story status is in
[Sprints.md](Sprints.md#sprint-4--agent-as-a-service-crash-reports-diagnostics-test-fleet-live).

### What changed

| Story | Change |
|---|---|
| S4.1 | Design only: [docs/design/agent-service.md](docs/design/agent-service.md). The service runs everything; a session helper on Windows and macOS reports input idle time and lock state, which a service cannot see. Nothing is installed or auto-started (D-21). |
| S4.2 | `idlemesh-agent run --config node.yaml` enrolls from the file on first start (coordinator, fingerprint, one-time code, name, cap, consent), then runs. Unknown keys are refused. |
| S4.3 | Crash reports. A panic hook saves message, location, backtrace, version, build hash (from git at build time), OS and a redacted config. A worker that exits on its own is saved with its exit status and last output lines. Reports go to `POST /api/v1/devices/{id}/crash-reports` when the coordinator is reachable, are deduplicated, and are logged on the coordinator as `AGENT_PANIC` or `WORKER_CRASHED`. Worker restarts after a crash back off (1 s doubling to 60 s). |
| S4.4 | Diagnostic bundles. An owner or admin asks with `POST .../devices/{id}/diagnostics`; the next heartbeat reply carries the request. The agent uploads logs (up to about 500 KB), versions, capabilities, health, worker and telemetry status, the governor level, pending crash reports and a redacted config. Bundles are kept 14 days. |
| S4.5 | `POST .../devices/{id}/log-level {level, minutes}` opens a window of up to 4 hours. The agent changes its log level at run time and reverts on its own when the window ends, even if the coordinator is unreachable then. `minutes: 0` closes it. |
| S4.6 | Test fleet: the dev PC and the Linux server report to a coordinator on the dev PC ([docs/runbooks/test-fleet.md](docs/runbooks/test-fleet.md)). |
| S4.7 | Legacy three-machine test re-run on current code with llama.cpp v0.9.0, on two machines so far (see "How it was verified"). |
| S4.8 | The worker starts under an OS memory limit: a Job Object on Windows (which also kills the worker if the agent dies) and `RLIMIT_DATA` on Linux. macOS has no per-process limit, so the 250 ms watchdog remains its only guard. |
| S4.9 | Contribution governor v0 (`governor.rs`). It sets the level and reason every second, from the idle ramp, the site's time windows (local time, past midnight handled), the owner's `max_level` (new policy field; the coordinator can only lower it), and pause or battery state. The level goes in heartbeats (`contribution`) and idle samples (`contribution_level`, `level_reason`), and changes are logged when the reason changes or the level moves by 0.05. |

New error codes: `DIAGNOSTICS_NO_CONSENT`, `AGENT_PANIC`, `CRASH_REPORT_UPLOAD_FAILED`, `DIAGNOSTICS_FAILED`,
`WORKER_CRASHED`, `OS_MEMORY_LIMIT_FAILED`. Database schema version 4: `crash_reports`, `diagnostic_bundles`,
`devices.log_override` and the governor columns on `idle_samples`. New agent dependencies: `chrono`, `serde_yaml`
and `libc` (all MIT or Apache-2.0; [docs/licenses.md](docs/licenses.md)).

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-20 | **Governor v0 applies the level in three ways.** CPU priority changes at once. Worker threads change at the next worker start. The memory offered to the planner follows the ceiling (time window, owner limit), not the momentary yield. On Linux and macOS an ordinary user can lower priority but not raise it again, so it recovers at the next worker start. | D-12: yield compute at once and give memory back at handoff, not on a mouse move. Raising priority needs privileges a service will have (S4.1 design). | Proposed |
| D-21 | **No auto-start or service install until the installers (S10).** Test machines run the agent by hand. The service architecture is written down so the code fits it. | Colin, 2026-11-20: full control of test machines for now; installs that start at boot come much later. | Colin |

### How it was verified

- **Tests:** 70 Rust unit tests plus an integration test that the OS limit refuses an allocation past the cap
  (Windows and Linux). Python: 209 tests, including end to end with the real agent: config enrollment, a forced
  panic reported with its backtrace, a crashing worker reported with exit code and output, a bundle fetched, and
  a debug window opened and closed.
- **On hardware, with llama.cpp v0.9.0** (dev PC: loopback CPU worker and `llama-server`; Linux server: CPU worker
  behind the mTLS tunnel):
  - The deployment over both machines was ready in 13 s.
  - 10 of 10 requests completed: 40.9 ms/token measured against 26.8 predicted.
  - Drain checks 4a–4f all passed. On 4c, killing the agent also killed its worker through the Job Object.
  - The stranger in 4f was refused with `TUNNEL_HANDSHAKE_FAILED`.
  - Demo: a SIGKILLed worker on the Linux server was diagnosed from the coordinator alone, through its crash
    report (signal 9, last output) and a fresh bundle (restart counted, worker running again).

### Known gaps

- The MacBook is not yet in the fleet or the llama.cpp run (it was asleep), so S3.1, S4.6 and S4.7 still need it.
- **Speed prediction error −34.5%** (target ±30%): the CPU workers had no decode probe, so planning used the
  memory-copy bandwidth, which overstates CPU decode speed. Run the decode probe on every worker (S5 or S6).
- The governor's yield on real user input has been unit-tested but not yet watched on hardware.
- Builds outside a git checkout record `build_hash: unknown`.
- The Windows Job Object is attached just after the worker starts, so there is a moment of a few microseconds
  before the limit applies.

---

## 2026-11-20 — Sprint 3: macOS and Linux idle, hardware profiler, node health, Grafana

Status: **on branch `sprint-3` (PR #5).** Story-by-story status is in
[Sprints.md](Sprints.md#sprint-3--macos-and-linux-idle-gpu-profiler-grafana).

### What changed

| Story | Change |
|---|---|
| S3.1 | macOS idle via IOKit `HIDIdleTime` (system-wide), the console session's lock state (CoreGraphics), and the lid (`AppleClamshellState`), all read through the C APIs with no helper processes. Lid changes are sent as `kind: lid` records. |
| S3.2 | Linux idle via logind `IdleHint`, `IdleSinceHint` and `LockedHint` for a local graphical session. Headless fallback: the most recent input on any login terminal (`/dev/pts/*`, user-owned `/dev/tty*`), or the last login or logout from wtmp, or boot. Unknown never counts as idle (D-17). |
| S3.3, S3.4 | Hardware profile: CPU model, cores and threads, RAM, unified memory, and GPUs with VRAM and driver. NVIDIA comes from `nvidia-smi`, Macs from `system_profiler`, Windows from CIM, and Linux from sysfs, which skips virtual displays. Backends detected: CUDA, Metal, Vulkan and CPU. The profile is sent in heartbeats and enrollment and shown in the device list. |
| S3.5 | `kind: health` records (NodeHealthSample) and `kind: errors` (per-code counts of the agent's warnings and errors, codes only). New tables `node_health` and `error_events`; the coordinator also counts its own error codes once a minute. Each record kind needs its own consent: idle data (`idle`, `state`, `lid`) or diagnostics (`health`, `errors`) (D-19). |
| S3.6 | Read-only metrics API (`/api/v1/metrics/{nodes,idle-heatmap,states,health,errors,crashes}`) for **metrics keys**: API keys with the `metrics` scope, which only administrators can create and which work on those paths only. [deploy/grafana/](deploy/grafana/) holds Grafana 13 in Docker with the Infinity data source, verifying the coordinator's own certificate, and a dashboard generated by `build_dashboard.py`. `pilot.py metrics-key` makes the key. |

Database schema version 3 (`gpu_util` on idle samples, `node_health`, `error_events`).

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-18 | **Dashboards read a read-only metrics API, never the database.** Grafana authenticates with an administrator's metrics key, which works only on `/api/v1/metrics/`, and verifies the coordinator's certificate. Pseudonymous node keys (D-16) are mapped to device names inside the coordinator, for the key owner's group only. | A shared SQLite file across Docker's file sharing is unsafe while the coordinator writes it. An API keeps the database private and lets Grafana run anywhere. A key that cannot change anything limits the damage if it leaks. | Proposed |
| D-19 | **Consent is per record kind.** Idle data covers idle samples, state changes and lid events. Diagnostics covers health samples, error counts, crash reports, bundles and remote log levels. | Matches S2.6: what a person does at the machine is a different question from how the node itself is doing. | Proposed |

### Fixes found on the way

- Metrics queries missed rows stamped at the exact end of the range. Windows' clock ticks every ~15.6 ms, so a
  row written and queried in the same tick was dropped. Ranges now include their end.
- API keys authenticate on every endpoint, and most check only the member's role. A metrics key is therefore
  refused outside `/api/v1/metrics/` by the authentication layer itself, and a test checks that it cannot deploy,
  list members or chat.

### Known gaps

- The campus network does not let the server network open connections to Wi-Fi clients. Test agents reach a
  coordinator on the dev laptop through SSH reverse tunnels ([docs/runbooks/test-fleet.md](docs/runbooks/test-fleet.md)).
  A site coordinator belongs on a reachable server.
- Hour-of-week figures use the coordinator's local time zone.
- Grafana updates its bundled plugins at start. The Infinity plugin is pinned.

---

## 2026-11-19 — Sprint 2: Windows idle monitor and telemetry pipeline

Status: **on branch `sprint-2`.** Story-by-story status is in
[Sprints.md](Sprints.md#sprint-2--windows-idle-monitor-and-telemetry-pipeline).

### What changed

| Story | Change |
|---|---|
| S2.1 | Agent `idle` module: seconds since the last keyboard or mouse input (`GetLastInputInfo`), session lock state (Terminal Services session flags) and CPU use. `idlemesh-agent idle --watch` prints them once a second for a manual check. macOS and Linux report "unknown" until S3. |
| S2.2 | Windows power status from `GetSystemPowerStatus`: AC, battery with percentage, or a desktop with no battery. It was "unknown" before, which kept Windows laptops paused unless battery use was allowed. |
| S2.3 | Idle samples (`kind: idle`) and state changes (`kind: state`) uploaded in batches to `POST /api/v1/devices/{id}/telemetry`, with `schema_version`, stored in new SQLite tables `idle_samples`, `node_events` and `telemetry_drops`, stamped with `org_id`/`site_id` and keyed by a pseudonymous node key. Retention from the site config, applied hourly. The heartbeat reply now tells agents the site's sample interval and idle threshold. `GET /api/v1/groups/{gid}/devices/{id}/idle` returns a device's timeline to its owner or an admin. |
| S2.4 | Agent on-disk buffer (`telemetry/` next to the state file): records stay until the coordinator accepts them, are sent oldest first, survive restarts, and are capped (20 MB by default, `--telemetry-buffer-mb`); when full the oldest are dropped and the count is reported with the next batch. Ingest is idempotent, so retries never duplicate. |
| S2.5 | Node states idle, active, sleeping, draining and serving, decided each second; every change is logged and sent as an event. Sleep is detected afterwards as a gap in the wall clock and recorded for the length of the gap. The devices list shows each node's state. |
| S2.6 | Consent record v0 on the device (`--consent-idle-data`, `--consent-diagnostics` at enrollment; `idlemesh-agent consent` to change it), sent at enrollment and with every heartbeat and stored on the coordinator. The agent collects nothing without consent; the coordinator refuses telemetry without it (`TELEMETRY_NO_CONSENT`). |
| S2.7 | [docs/runbooks/dev-collection.md](docs/runbooks/dev-collection.md) and `scripts/idle_timeline.py`, which prints each node's timeline from the database. |

New error codes: `TELEMETRY_NO_CONSENT`, `TELEMETRY_UPLOAD_FAILED`, `TELEMETRY_REJECTED`,
`TELEMETRY_BUFFER_FULL`, `TELEMETRY_BUFFER_IO`. Database schema version 2 (existing databases are
migrated on start). The `proto/` telemetry draft now matches what is sent (`session_locked`,
`battery_pct`, `NodeStateChange`).

**Tests:** Rust 45 passed, clippy clean. Python: 9 coordinator telemetry tests, 2 for the timeline
script, and an end-to-end test where a real agent keeps sampling through a coordinator outage and every
buffered sample arrives afterwards with no gap.

**Test suite additions (pytest, also in VS Code's Testing panel):**
- Unit tests for modules that were only covered through the API: `telemetry` (node keys, salt file,
  consent, ingest, deduplication across time zones, timeline, retention), `security`, `tokens`, `store`
  (schema, rollback, foreign keys, branch messages), `partition` (tensor hashes, side-car cache,
  manifests), the scheduler's event `Channel`, `FakeRuntime` and `Settings`. 130 unit tests in all.
- Smoke tests, `pytest -m smoke` (about 3 s): the main path (sign-in, device enrolment with consent,
  heartbeat, telemetry, deployment, streamed chat, OpenAI-compatible call) run in-process and against
  the coordinator started as a real uvicorn process with a throwaway database. With
  `IDLEMESH_SMOKE_URL` (and `IDLEMESH_SMOKE_CA` for its self-signed certificate) the same walk checks
  a coordinator already running elsewhere. CI runs the smoke tests first, before the agent build.
- **Fix found by the new tests:** `Passwords.verify` accepted an empty stored hash when given the
  dummy passphrase written in the source (the timing-equalisation path). No code path stores an empty
  hash, so it was not reachable, but an empty hash now never verifies.
- Full suite on the dev PC: 171 passed, 8 skipped (7 need the agent or llama.cpp build, 1 needs a
  remote URL).

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-15 | **No collection without consent.** The owner's consent lives on the device; the agent does not record idle data without it, and the coordinator refuses telemetry from a device whose last reported consent lacks it. Devices enrolled before S2.6 count as not consented. | Consent must hold even if one side is wrong or out of date. Matches D-11 and the privacy review still to come. | Colin |
| D-16 | **Telemetry is stored under a pseudonymous node key**, an HMAC-SHA256 of the device ID with a per-site salt kept next to the database (`pseudonymize_nodes`, on by default). The API and scripts map keys back to device names on the coordinator; exported data cannot be. | PROJECT_PLAN §6 asks for pseudonymization at collection; this keeps research exports safe without losing per-device views. | Colin |
| D-17 | **Unknown never counts as idle.** A node is idle only when the OS reports no input for `idle_after_s` or a locked session. The agent must run in the user's own session to see input; as a service (S4.1) it needs a helper in that session. | A wrong "idle" sends work to a machine someone is using; a wrong "active" only loses capacity. | Colin |

### Known gaps
- Lock state needs Windows 8 or later (Windows 7 reports it inverted); campus machines are newer.
- The telemetry upload runs in the agent's main loop, limited to five batches per heartbeat, so a long
  backfill catches up over several heartbeats rather than delaying the memory-cap watchdog.
- `gpu_util`, contribution level and NodeHealthSample come in S3 and S4.9.

---

## 2026-11-19 — Sprint 1: foundations, logging and CI

Status: **merged to `main` (PR #1), awaiting Michael's review.** Story-by-story status is in [Sprints.md](Sprints.md#sprint-1--foundations-logging-and-approval).

### What changed

| Story | Change |
|---|---|
| S1.1 | Michael's approval recorded in every entry below (2026-11-19). |
| S1.2 | The restructure is committed (`0a025e4`) with history kept: `git log --follow agent/src/tunnel.rs` reaches DIFA's commits. |
| S1.3 | **Security fix.** On Windows the coordinator's private keys *and* the agent's state file (device token, tunnel private key) were readable by other accounts, because 0600 does nothing there. Both now remove inherited access and grant only the owner, using Windows' built-in `icacls`, before any secret is written. On macOS and Linux the files are created 0600 instead of being chmodded after the write. New: `coordinator/idlemesh_coord/fsperm.py`, `agent/src/secure_fs.rs`. |
| S1.4 | Integration tests find `.exe` builds and honour `CARGO_TARGET_DIR`, `IDLEMESH_AGENT_BIN` and `IDLEMESH_LLAMACPP_BIN`. A tunnel test that was flaky on Windows now accepts a connection abort as the refusal signal. |
| S1.5 | `.github/workflows/ci.yml`: agent build, `cargo test`, `clippy -D warnings`, `pytest`, and stale-file and licence checks on Windows, macOS and Ubuntu. `.gitattributes` keeps LF line endings on every OS. |
| S1.6 | Agent logs through `tracing`: JSON lines in a size-capped rotating file next to the state file, and the same readable messages on the console as before. New options `--log-level` (or `IDLEMESH_LOG`), `--log-dir`, `--log-max-mb`, `--log-keep`. rpc-server output, previously discarded, is captured, and its last lines are reported when it exits on its own. |
| S1.7 | Coordinator logs are JSON lines (stderr, plus a rotating file from the site config) with `trace_id`, `request_id`, `node_id`, `deployment_id`, `org_id` and `site_id`. Requests log admission, start (with their nodes) and outcome. Unexpected exceptions return a catalogued `INTERNAL` error carrying the trace ID. `scripts/trace.py` prints everything about one request across the coordinator and agent logs. |
| S1.8 | `contracts/error-codes.json` is the single catalog (71 codes); `docs/error-codes.md` is generated from it. Tests fail on an uncatalogued code, in Python and in Rust. The check found `COORDINATOR_RESTART`, which DIFA used but never documented. |
| S1.9 | Every log line in both components passes through the same redaction rules: private keys, bearer tokens, API keys, secret fields, prompt and reply fields, and user names in home paths. llama-server runs verbose and can echo prompts, so only its warning, error and load-summary lines reach the JSON log; its full output stays in the local per-deployment file. An end-to-end test checks that prompts, passphrases, tokens, API keys and cookies never appear in any log. |
| S1.10 | `docs/licenses.md`, generated by `scripts/licenses.py`: 196 Rust crates and 23 Python packages, all permissive, with what each licence asks of us. Hand-written rows cover llama.cpp, models, the CUDA runtime and the observability stack (Grafana, Loki and Tempo are AGPL: run unmodified for our own campus, never ship). CI fails if a non-permissive dependency appears. |
| S1.11 | Draft `proto/idlemesh/v1/control.proto` and `telemetry.proto`, with review questions in `proto/README.md`. |
| S1.12 | `config/example.site.yaml` and `site_config.py`: strict validation, queue limits and logging applied now, the other sections (telemetry, idle and yield, contribution windows, probes, fleet) validated and stored for their sprints. `dev_server.py --site-config`. |
| S1.13 | `docs/long-lead.md`: a tracker and ready-to-send first messages for IT, the privacy office, SSO, code signing and tech transfer, plus a test-fleet inventory table for the 8 laptops. |

**Tests:** Python 102 passed, 7 skipped (they need a llama.cpp build and a model), 0 failed, up from
70/8/1. Rust 32 passed, clippy clean.

### Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-13 | **Logging and correlation design.**<ul><li>One JSON object per line in both components, in the LogEvent shape (PROJECT_PLAN §6).</li><li>`trace_id` per HTTP exchange, sent by agents as `X-Trace-Id`.</li><li>`request_id` for inference requests; heartbeat replies carry the node's active request IDs so agent and worker lines can name them.</li><li>Error codes from one JSON catalog in `contracts/`.</li><li>Redaction applied to the finished line, as a safety net behind never logging content in the first place.</li></ul> | Makes remote diagnosis possible from the first sprint (D-11). With llama.cpp RPC the agent never sees requests, so the heartbeat reply is the cheapest way to tag node-side logs with them. | Proposed |
| D-14 | **Site configuration is YAML**, validated strictly; adds PyYAML (MIT) as a coordinator dependency. | Admins edit it by hand; comments explain each setting; strict validation catches typos. | Proposed |

### Known gaps
- CI: the Windows job failed at first (owner-only ACL checks on GitHub's runners), so `main` was
  merged with CI on Windows only. macOS and Ubuntu, which had passed, are back in the matrix (PR #2),
  and CI is required before merging to `main`.
- S1.11: the proto drafts are accepted as the starting shape without a separate review (Colin has
  explicit permission). S1.13: long-lead items 3–7 are deferred so engineering can move ahead. Dev machines on all three OSes (Windows PC, macOS laptop, Linux server)
  are available to reproduce failures; the 8 laptops are for later sprints.
- Worker-output capture is covered by unit tests and the end-to-end trace test without a worker. It
  needs checking on a laptop with a llama.cpp build (sprint 4, test fleet).
- The error-code catalog file is read from the repository; packaging it with the coordinator comes with
  the installers (sprint 10).

---

## 2026-11-18 — Clearer account of what is reused from DIFA

Status: **documentation only, approved by Michael (2026-11-19).** No code changed.

### What changed
- [PROJECT_PLAN.md](PROJECT_PLAN.md) has a new **§1a "What we reuse from DIFA"**. It covers:
  - a split by size: ≈ 5,000 source lines, of which ≈ 30% are used as is, ≈ 61% used and extended, and ≈ 9% replaced later;
  - a capability table marking each item as working today, a foundation to extend, replaced, or new;
  - the measured findings the project relies on.
- The infographic has a matching **section 2, "What IdleMesh gets from DIFA"**, and a header stat. Later sections are renumbered 3–9.

### Why
Michael and other readers should be able to see at a glance which parts of IdleMesh come from his work and which are new. Until now that was spread across the component table (Restructure entry, §6) and the **[~]** marks in the phase checklists.

### How the numbers were counted
Line counts per file (`wc -l`) for `coordinator/idlemesh_coord/` and `agent/src/`, not counting tests. Each file was assigned to the verdict in the Restructure entry's §6. `api/app.py` is split by route: the group, sign-in, invitation, credential and fork routes count as replaced; the device, deployment, queue, request and conversation routes count as extended. The figures are approximate.

---

## 2026-11-18 — Elastic contribution: yield, don't leave

Status: **requirement from Colin, approved by Michael (2026-11-19).** This change is planning only.

### What changed

- **New decision D-12.** Contribution is elastic, not on or off.
  - **Per node:** a *contribution governor* in the agent sets a level from 0.0 to 1.0, from the
    idle-duration ramp, time windows (for example overnight), admin and owner settings, and live load
    and power.
  - **Fleet-wide:** the coordinator runs anywhere from a minimal fraction of workstations up to every
    idle one, according to demand and settings.
  - **On user activity:** a node **yields instead of leaving**. Within about 1 s it drops to a minimal
    level: lowest CPU priority, fewest threads, and GPU duty-cycled to about 2–5%. It keeps working
    slowly or reaches a handoff point, and only then frees memory.
- **[PROJECT_PLAN.md](PROJECT_PLAN.md):**
  - new §2a (governor, fleet scaling, yield flow, what can shrink);
  - C2 extended;
  - Phase 2 items for yield, the governor and fleet scaling;
  - `IdleSample` gains `contribution_level`, `level_reason` and the `yielding` state;
  - E2 compares hard leave with yield, and a new E6 covers the elastic fleet.
- **[Sprints.md](Sprints.md):**
  - S4.9 governor v0;
  - S6.3 placement weighted by level;
  - S7.8 worker throttle control;
  - S8.2 yield, don't leave, and S8.9 fleet scaling;
  - S17 KV migration during the yield window.

### Why

- On workstations, most "node fell off" events are a user coming back. Yielding turns them from hard
  failures into slow nodes that are still reachable, which stretches the handoff window from seconds
  to minutes. That is a large fault-tolerance gain, and a stronger C2 result for the paper.
- Scaling with demand and time windows uses only as many machines as needed, which saves energy and
  reduces the impact on users.

### Constraints recorded

- **CPU and GPU compute** shrink almost immediately: priority, threads, duty-cycling.
- **CPU-node RAM** shrinks partly by itself, because memory-mapped weights can be dropped by the OS.
- **GPU VRAM** cannot shrink while the node is still computing, so it is freed at handoff.
- **Split deployments:** a throttled stage slows the whole chain, so split stages hand off quickly,
  while a single-node replica can finish slowly.
- **Backstop:** the memory-pressure kill stays in place.
- **Patch needed:** GPU duty-cycling needs a small control hook in the worker (S7.8). Check upstream
  llama.cpp options first.

### Decisions

| ID | Decision | Status |
|---|---|---|
| D-12 | Elastic contribution: per-node governor levels (idle ramp, time windows, settings, load and power), fleet scaling between a minimum and maximum number of active nodes with warm standbys, and yield-don't-leave on user activity (minimal level within about 1 s, finish or hand off, then free memory; memory-pressure kill as the backstop). | Requirement from Colin; approved by Michael (2026-11-19) |

---

## 2026-11-18 — Observability, diagnostics and remote support become a core requirement

Status: **requirement from Colin, approved by Michael (2026-11-19).** This change is planning only.

### What changed

- **New decision D-11.** IdleMesh collects detailed error logs and telemetry from every component, so
  that:
  - nodes can be diagnosed and fixed remotely;
  - fixes and patches can be rolled out safely;
  - the tool's performance is benchmarked and tracked continuously.
- **[PROJECT_PLAN.md](PROJECT_PLAN.md):**
  - a new objective 6;
  - a new **§6a** covering what is collected, the remote support loop (detect, diagnose, fix, roll
    out, verify), privacy rules and tiers, the stack, and a licensing note;
  - new data records: `LogEvent`, `ErrorEvent`, `CrashReport`, `NodeHealthSample`, `DiagnosticBundle`
    and `CanaryResult`, plus a much richer `InferenceEvent`;
  - an "Observability" row in the tech stack;
  - two new architecture hooks.
- **[Sprints.md](Sprints.md):**
  - observability is now part of the definition of done;
  - there is an observability column in the roadmap, and stories in every sprint from 1 to 10:
    - S1: structured logs, error catalog, redaction tests;
    - S2: telemetry pipeline with offline buffering;
    - S3: node health;
    - S4: crash reports, diagnostic bundles, remote log level;
    - S5: network metrics;
    - S6: predictor accuracy;
    - S7: per-request performance events;
    - S8: recovery metrics, benchmark canaries, alerts;
    - S9: user-facing error IDs;
    - S10: version inventory, staged rollout with rollback, remote config;
  - the support dashboard is in S14, and an opt-in vendor support channel in Phase 4.

### Why

- Nodes are spread across buildings, and a sold product would run at customer sites. Remote diagnosis
  and safe remote fixes are the only workable way to support it.
- Request-level metrics and scheduled canaries give continuous benchmarks of the tool's performance.
  They also feed experiments E1–E5.
- Adding structured logging and error codes before new feature code is far cheaper than retrofitting
  them later, so the work starts in sprint 1.

### Decisions

| ID | Decision | Status |
|---|---|---|
| D-11 | Observability is a first-class requirement:<ul><li>structured JSON logs with request, node and deployment IDs, and a shared error-code catalog;</li><li>crash reports, node health, per-request performance events, recovery metrics and scheduled benchmark canaries;</li><li>remote diagnostic bundles and a temporary debug log level;</li><li>version inventory, staged signed rollouts with automatic rollback, and remote configuration.</li></ul>**Never collects prompt or response content.** Consent covers diagnostics, telemetry has retention limits and tiers, and for a sold product it stays on the customer's coordinator unless they opt in to vendor support. Shipped components use permissive licences only (Grafana, Loki and Tempo are AGPL). | Requirement from Colin; approved by Michael (2026-11-19) |

---

## 2026-11-18 — Sprint plan added

Status: **approved by Michael (2026-11-19).**

### What changed

- New [Sprints.md](Sprints.md) breaks PROJECT_PLAN.md into **numbered sprints with no calendar
  dates**. A sprint closes when its goal is met; pace is set as we go (Colin's preference):
  - **sprints 1–10** in detail, each with a goal, stories (`S<sprint>.<n>`), acceptance criteria and
    a demo;
  - **sprints 11–21+** as placeholders, to be detailed about two sprints ahead;
  - a long-lead tracker (approvals, IT, privacy, SSO, signing certificates, IP), a risk table, and a
    sprint log.
- PROJECT_PLAN.md links to it.

### Changes to plan details made while sequencing

- The idle-data clock starts in sprint 2 (Windows dev machine) and runs continuously from then on,
  so the Phase 1 exit (sprint 6) has plenty of data.
- **iperf3 is replaced by a built-in bandwidth test** through the tunnel (S5.2), so nodes need no
  extra software (D-07).
- The agent runs as a background service from sprint 4. The full installer comes in sprint 10.
- Pre-work for the stage engine (D-09) is scheduled for sprints 15–17.

---

## 2026-11-18 — Models are supplied by the customer (licensing posture)

Status: **agreed by Colin, approved by Michael (2026-11-19).** This change is planning only.

### What changed

- **New decision D-10.** IdleMesh ships no models. The people who buy or run it add models themselves
  through the Ollama-style interface, the same way they would in Ollama. When a model is added, its
  licence is shown and must be accepted, and the acceptance is recorded.
- **[PROJECT_PLAN.md](PROJECT_PLAN.md):**
  - the Phase 2 model-manager item now describes customer-supplied models, licence acceptance, and
    which sources are allowed;
  - Phase 4 gains the commercial-readiness items listed below.

### Why

- With customer-supplied models, the product works like Ollama and llama.cpp: a tool, with the
  customer as the party using each model.
- Model licences (Llama's community licence, Gemma's terms, non-commercial Mistral models, and
  others) are the biggest licensing risk in a sellable version. This keeps that risk with the party
  who chooses the model.
- Reusing llama.cpp (MIT) is low risk on its own. The obligation is to keep its copyright and licence
  notices in what we ship.

### Decisions

| ID | Decision | Status |
|---|---|---|
| D-10 | Customers supply their own models (Ollama-style pull, Hugging Face or local GGUF). No bundled, default or preselected models; demos use only permissively licensed models. Licence shown and accepted on add, with an audit record. The EULA makes customers responsible for model licences and acceptable-use policies. Hosted offerings and the university pilot are exceptions, where we or FAIRlab choose the models and must check their licences. | Agreed by Colin; approved by Michael (2026-11-19) |

### Follow-ups added to Phase 4

- University IP policy check, before any commercial step.
- A written assignment or licence for Michael's code (the agent is currently marked `UNLICENSED`).
- `docs/licenses.md` dependency audit, and third-party notices in every installer.
- A customer EULA.
- A patent clearance search.
- A model licence check for the university pilot.
- Check the Ollama registry's terms for pulls by a third-party product.

*This is general information, not legal advice. Review it with the university's tech transfer office
and a lawyer before any sale.*

---

## 2026-11-18 — Custom engine route: a stage server built on patched llama.cpp

Status: **direction agreed by Colin, approved by Michael (2026-11-19).** This change is documentation and
planning only; no engine code exists yet.

### What changed

- **New decision D-09.** If IdleMesh builds its own pipeline engine, it uses **llama.cpp as a library
  with a small layer-range patch** (path B), not an engine written from scratch. Each node runs an
  `idlemesh-stage` binary that executes only layers `[a, b)` and passes hidden states along a chain. A
  router keeps each stage's inputs so it can replay to a replica, and can move a session's KV state
  when a node is about to leave.
- **D-04 updated.** Its direction is now agreed by Colin: llama.cpp RPC for Phases 1–2, and the D-09
  stage engine as the Phase 3 prototype, promoted to production only if Phase 2 data calls for it.
- **[docs/research/backend-options.md](docs/research/backend-options.md):** new section 5 covering
  what is reused from llama.cpp, what is added, the build and runtime diagram, a rough effort estimate
  (about 2–3 months for one person, research grade), risks, and where the code will live.
- **[PROJECT_PLAN.md](PROJECT_PLAN.md):**
  - a "Stage engine" row in the tech stack;
  - an `engine/` folder in the repository layout (`llama.cpp-patch/`, `stage/`);
  - a Phase 3 checklist for the stage-engine prototype;
  - C2 and next step 5 now point to D-04 and D-09.
- **Infographic page:** D-04's status, the new D-09, and a path B build-and-run diagram.

### Why

- llama.cpp already provides the most expensive parts for every node type:
  - GGUF loading and quantized kernels for CUDA, Metal, Vulkan and CPU;
  - the tokenizer, chat templates and sampling;
  - batching;
  - per-sequence KV state save and restore.
- What it lacks is running a layer range and returning hidden states. That is a small, contained
  patch, and it could be proposed upstream to avoid keeping a fork.
- It fits the one-click installer rule (D-07): CI already builds and signs llama.cpp, so
  `idlemesh-stage` is one more signed binary in the same package.

### Decisions

| ID | Decision | Status |
|---|---|---|
| D-09 | The custom engine is built on patched llama.cpp: a layer-range patch, the `idlemesh-stage` binary supervised by the agent behind the mTLS tunnel, and a router in the coordinator. Patch the Llama and Qwen families first, add a greedy-output equivalence test, and propose the feature upstream. Review prior art (prima.cpp and similar) before writing code. | Agreed by Colin; approved by Michael (2026-11-19) |

### Follow-ups

- Check that the llama.cpp state API can export a single layer range.
- Review the status and licences of the prior-art forks.
- Measure `-np` batching over RPC (Phases 1–2), which is still needed whatever happens with the engine.

---

## 2026-11-18 — Restructure the repository for IdleMesh

Status: **approved by Michael (2026-11-19).**

### 1. Change of direction

| | DIFA (inherited) | IdleMesh (going forward) |
|---|---|---|
| Who it serves | Small invitation-only groups of trusted people pooling home computers | **Anyone at the university.** Students open a chat or use the API; requests join a shared fair queue and are served immediately when nobody is waiting. |
| Where compute comes from | Members' own devices, contributed under owner limits | **Idle university workstations** across buildings (opt-in), used only while idle |
| Network | Home LAN and the internet | Campus LAN, within and across buildings |
| Main goal | Run one model too large for any single member's device | Run a fair, reliable LLM service on spare capacity; **availability-aware placement**, **graceful departure**, **cross-backend pipelines** (paper contributions C1–C3) |
| Identity | Group-local accounts, invitations, recovery codes | University SSO, `org_id` / `site_id`, roles |
| Outputs | Product spec v0.3 and gate evidence | Working service, idle and network dataset, paper |

**Why:** PROJECT_PLAN.md is the project going forward. DIFA's inference and agent core does almost
exactly what IdleMesh needs, so it is kept and extended rather than rewritten. Its group product
layer is not needed.

### 2. Decisions

| ID | Decision | Why | Status |
|---|---|---|---|
| D-01 | **Keep the Rust agent.** The plan's Go agent is dropped. | Rust gives the same single cross-platform binary. The existing agent (about 1,700 lines, 24 tests) already enrolls, heartbeats, supervises `rpc-server` under a memory cap, runs the mTLS tunnel and prefetches shards, on macOS, Windows and Linux. A Go rewrite would cost weeks and add nothing. | Agreed with Colin; approved by Michael (2026-11-19) |
| D-02 | **Evolve this repository in place** instead of starting a new one. | Keeps git history, the provenance of the measurements and the test suite. | Agreed with Colin; approved by Michael (2026-11-19) |
| D-03 | **Rename code identifiers to IdleMesh. Leave on-disk and on-the-wire names unchanged for now.** | Names inside the code follow the plan. Changing certificate names, cache file names or API fields would break compatibility for no benefit and can be done later in one pass. "IdleMesh" is still a placeholder. | Approved by Michael (2026-11-19) |
| D-04 | **Inference backend path: llama.cpp RPC with request-level recovery for Phases 1–2. A custom stage-server engine is a Phase 3 research prototype.** | llama.cpp RPC works today on every backend. It cannot hand off mid-request (see [docs/research/backend-options.md](docs/research/backend-options.md)). | **Updated in the D-09 entry above:** direction agreed by Colin, with the engine built on patched llama.cpp; approved by Michael (2026-11-19) |
| D-05 | **Two serving paths.** Models that fit one node run as whole-model replicas on single nodes, which is the default for student traffic. Only larger models are layer-split. | Single-node replicas avoid RPC's network cost and make failures cheap: re-run on another node. | Approved by Michael (2026-11-19) |
| D-06 | **Keep the control channel as HTTPS/JSON with a pinned coordinator certificate for now. gRPC + mTLS stays the target.** | Already works on all three operating systems. Moving to gRPC is planned work, not a blocker. | Approved by Michael (2026-11-19) |
| D-08 | **Two install paths from one installer file: manual per workstation (always supported) and an optional silent push** (Intune, SCCM, Jamf or a script). Plus an antivirus plan: signing, published hashes, an IT allowlist document, and testing against the campus antivirus product. See PROJECT_PLAN §3. | Pushing from a server may be blocked or flagged by antivirus or endpoint tools. Onboarding must never depend on it. | Requirement from Colin; approved by Michael (2026-11-19) |
| D-07 | **One-click, self-contained node installer.** A node needs only "install and wait": the installer bundles the prebuilt agent and the pinned prebuilt llama.cpp binaries, and installs nothing else. Rust and C++ toolchains are needed only on build machines (CI). See PROJECT_PLAN §3, "Node install requirement". | Campus-wide rollout to non-technical machine owners and IT-managed fleets. **This replaces DIFA's test procedure**, where every device built llama.cpp from source with cmake and a compiler (docs/legacy-difa/testing/). | Requirement from Colin; approved by Michael (2026-11-19) |

### 3. Files moved

All moves used `git mv`, so `git log --follow` keeps each file's history.

| Before (DIFA) | After (IdleMesh) |
|---|---|
| `services/coordinator/difa/` | `coordinator/idlemesh_coord/` |
| `tests/` | `coordinator/tests/` |
| `agents/device/` | `agent/` |
| `benchmarks/*.py` | `experiments/llamacpp-feasibility/*.py` |
| `benchmarks/results/` | `experiments/llamacpp-feasibility/results/` |
| `docs/HANDOFF.md`, `docs/DECISIONS.md`, `docs/ENVIRONMENT.md`, `docs/spec/`, `docs/testing/` | `docs/legacy-difa/` (frozen; see its README) |
| `contracts/`, `scripts/`, `pyproject.toml` | unchanged location |

### 4. Renames (D-03)

| What | Before | After |
|---|---|---|
| Python package | `difa` | `idlemesh_coord` |
| Python distribution | `difa-coordinator` | `idlemesh-coordinator` |
| Rust crate and binary | `difa-agent` | `idlemesh-agent` |
| Agent state file default | `difa-agent-state.json` | `idlemesh-agent-state.json` |
| Environment variables | `DIFA_*` (for example `DIFA_DB`, `DIFA_DATA_DIR`) | `IDLEMESH_*` |
| Session cookie | `difa_session` | `idlemesh_session` |
| Default database file | `difa.sqlite3` | `idlemesh.sqlite3` |
| Cargo target dir used by tests and scripts | `~/.cache/difa-target` | `~/.cache/idlemesh-target` |
| CLI description | "DIFA device agent" | "IdleMesh node agent" |

**Kept on purpose** (on-disk or on-the-wire names; to rename together later):

- TLS names: `difa-coordinator` (certificate SAN and the agent's server name), `difa-device`
- Agent cache files: `difa-cache/`, `difa-index.json` (the coordinator's `.difa-tensors.json` sidecar is gone: D-40)
- API extension fields `difa_visibility`, `difa_branch_id`, `difa_client_request_id`, and the `difa_`
  prefix on issued API keys
- Adapter protocol string `difa-adapter/0`, and the `difa: drain` marker in llama-server logs (an
  integration test checks for it)
- Local directories `~/.local/share/difa` (coordinator data) and `~/.cache/difa-phase1` (llama.cpp
  build and models), which existing guides and machines use

Path constants were updated to match: the experiment scripts' `ROOT`, `sys.path` and results paths;
`scripts/dev_server.py`, `export_openapi.py` and `pilot.py`; the test paths to results and scripts;
`pyproject.toml` (`where`, `pythonpath`, `testpaths`); and `.gitignore`.

### 5. Fixes

- `scripts/export_openapi.py` crashed on Windows while deleting its temporary SQLite file, which was
  still open. It now uses `TemporaryDirectory(ignore_cleanup_errors=True)`. The exported contract is
  unchanged.

### 6. What happens to each inherited component

| Component | Verdict | Notes |
|---|---|---|
| `gguf.py`, `partition.py` (GGUF parsing, exact split points, shard manifests) | **Keep** | Model-agnostic; checked against llama.cpp's own rules |
| `runtime/llamacpp.py` | **Keep, extend** | Add whole-model single-node deployments (D-05) and `-np` slots |
| `transport.py`, `agent/src/tunnel.rs`, `agent/src/control.rs` | **Keep** | Secure path around llama.cpp RPC; add certificate rotation |
| `domain/placement.py` (filter-and-score, latency model) | **Keep, extend** | Add the availability term (C1), the link-throughput term and replica placement |
| `domain/fairqueue.py`, `scheduler.py`, `domain/lifecycle.py`, `domain/ledger.py` | **Keep, scale up** | Queue for the student service. Today: 1 active generation, 2 queued per user, 10 in total, one deployment per group. Needs many deployments, batching and per-user quotas. |
| `api/compat.py` (OpenAI `/v1` subset) | **Keep, extend** | Add the Ollama `/api/generate` and `/api/chat` endpoints |
| `agent/src/worker.rs`, `policy.rs` | **Keep, extend** | Becomes the drain and `DRAIN` handler; add OS memory limits (Job Objects, cgroups) |
| `agent/src/probe.rs` | **Extend** | Becomes the hardware profiler: GPU and VRAM, backend detection, Windows power |
| `agent/src/prefetch.rs` | **Keep** | Model manager shard cache |
| `api/app.py` groups, invitations, recovery codes, branch forking, `domain/access.py` | **Replace later** | With SSO, `org_id` / `site_id` and roles. Kept for now because tests and the queue path use them. |
| Private-by-default chat history, retention, audit without prompt text | **Keep the ideas** | Matter for student data (FERPA) |
| `runtime/fake.py` | **Keep** | Useful for testing the queue and API without inference |
| `catalog.py` (synthetic DIFA fixtures) | **Replace** | With a real model catalog (Ollama library or GGUF) |
| `experiments/llamacpp-feasibility/` | **Keep as evidence** | Baseline for E3 and E4; `netem_relay.py` simulates cross-building links |
| `docs/legacy-difa/` | **Frozen** | Reference only. DIFA's spec gates (Test C, the 58 GB download, user reviews) no longer apply. |
| `scripts/pilot.py`, `smoke.py`, `dev_server.py` | **Keep for now** | Rework after the group model is replaced |

### 7. Known issues carried over

- `coordinator/tests/unit/test_transport.py::test_identity_is_created_once_with_a_private_key` **fails
  on Windows.** The coordinator's tunnel private key is not restricted to its owner there, because
  `chmod 0600` has no effect on Windows. This is a real security gap for a Windows coordinator, not
  only a test problem. It failed the same way before this change.
- The integration tests look for the agent binary without `.exe`, so they are skipped on Windows even
  when it is built.
- Windows power status reads "unknown", so Windows nodes need `--allow-battery` to contribute.
- From the DIFA handoff, never verified on hardware: the heartbeat RTT fix (`48cac9a`), the clean
  drain stop, and the owner-control checks 4a–4f.

### 8. How this change was verified

- `pytest`, run in a fresh virtual environment with Python 3.12 on Windows: **70 passed, 8 skipped,
  1 failed**, both before and after the restructure. The failure is the known Windows issue above.
  The skipped tests need the llama.cpp build, the model and an agent build.
- `scripts/export_openapi.py` regenerates `contracts/http/openapi.json` with no diff.
- The experiment scripts and helper scripts parse cleanly. They were not run, because they need
  llama.cpp and a model.
- **Rust agent, after the rename:** `cargo test` gives **24 passed**, `cargo clippy --all-targets` is clean, and the debug and release builds succeed (the release `idlemesh-agent.exe` is 5.3 MB). This was on Windows with rustup stable MSVC (cargo 1.100.0) and VS 2022 Build Tools, both installed on 2026-11-18.
  - Windows 11 **Smart App Control** first blocked Cargo's build scripts (os error 4551). Colin turned it off on this dev machine.
  - The same policy would block an unsigned agent on campus machines, so D-07 requires signing every bundled binary.
- `Cargo.lock` changes only in the renamed package entry, which moved to its new alphabetical position.
- The agent's help text no longer mentions "the DIFA app". The tunnel certificate's common name, "DIFA device …", was kept as a wire identifier (D-03). The crate
  rename changes only `Cargo.toml`, `Cargo.lock`, the CLI name and text, and default file names, so
  the risk is low. Run `cargo test` and `cargo clippy --all-targets` in `agent/` before committing.

### 9. Not done yet (next entries)

- Add `proto/` (gRPC contracts), `config/example.site.yaml` and `docs/architecture.md`.
- D-07 groundwork: run the agent as a service (it is a foreground CLI today); enroll from installer settings instead of `idlemesh-agent enroll` on a command line; locate the bundled llama.cpp binaries automatically instead of `--worker-bin`; add `crt-static` to the Windows build; set up CI release builds.
- Idle detection in the agent (Windows first), `IdleSample` telemetry, Grafana.
- Confirm D-04 and D-09 with Michael (done on Colin's side; see the entry above), and measure `-np` batching over RPC.
- Remove the DIFA-only product code once SSO and roles exist.
- Rename the remaining `difa` wire and disk identifiers in one pass, after the project name is final.

---

## Template

```markdown
## YYYY-MM-DD — <short title>

Status: proposed | approved by Michael (date) | done

### What changed
### Why
### Decisions (D-xx)
### How it was verified
### Follow-ups
```
