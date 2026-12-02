# Federation between network coordinators (S8.10)

Status: **built (v1) on branch `sprint-8`**, after Colin's review. Decided: one coordinator per network (D-24);
work goes to another network when the local cluster is **busy** or **too small for the model**; chats stay with
the coordinator the student used, never with the network that ran the work (D-26); and Colin's answers to the
five questions at the end (D-38). "As built" below notes where v1 differs in detail from this design.

## What federation does

```
 student ──▶ Coordinator A (network A)                          Coordinator B (network B)
             │ fair queue, chat history (D-26)                   │ its own nodes, queue, recovery
             │                                                   │
             │  capacity summaries every 30 s (no node details) ◀┤
             │                                                   │
             ├── local deployment of the model, if it has one ──▶ nodes on network A
             │
             └── "busy or too small" ─── request (messages, model digest, budget) ──▶ B's scheduler
                  ◀── tokens streamed back ─────────────────────────────────────────── B's nodes
             tokens relayed to the student as A's own reply
```

- A coordinator only ever talks to its own nodes. Tunnels, node addresses and node identities never cross a
  network boundary (D-24). Coordinators talk to coordinators.
- A forwarded request runs through the serving coordinator's own fair queue, slots, recovery (S8.3) and records,
  exactly as a local one does.
- The reply comes back through the coordinator the student used, which keeps the chat. The serving coordinator
  keeps no message text once the request ends: only the performance record it keeps for every request (S7.6).

## Design

### 1. Peers are configured, not discovered

Each coordinator lists its peers in the site config, with each peer's address and certificate fingerprint:

```yaml
federation:
  name: engineering-lab            # how this coordinator appears to its peers
  peers:
    - name: library
      url: https://10.20.0.5:8765
      fingerprint: "sha256:3f9a..."   # the peer's federation certificate, given by its administrator
  forward_after_s: 20              # forward when the local wait is estimated longer than this
  serve_share: 0.5                 # at most this share of our free slots goes to peers' requests
```

Automatic discovery (broadcast, mDNS) does not cross subnets, and a campus has few networks that change rarely.
Two administrators exchange fingerprints once, the same way a node is enrolled. A peer is trusted only when
**both** sides list each other.

### 2. Trust: mutual TLS with pinned certificates

Each coordinator gets a federation key pair (generated on first start, like the node tunnel keys). Calls between
coordinators use mutual TLS, and each side checks the other's certificate against the pinned fingerprint. There
are no shared passwords and no certificate authority to run. Removing a peer from the config revokes it at the
next reload. Every federation call is audited with the peer's name.

### 3. What peers share: capacity summaries

Every 30 seconds each coordinator sends each peer a summary. It contains no node names, IDs, addresses or
hardware:

| Field | Example | Used for |
|---|---|---|
| per model: name, file SHA-256, licence | `qwen2.5-0.5b-q8`, `ca59ca…`, `apache-2.0` | the same model, byte for byte |
| per model: free slots now, queue length, estimated wait | `3`, `0`, `0 s` | the "busy" decision |
| per model: recent decode tokens/s (median) | `42` | estimating the reply time |
| largest model it could load, in GB | `21.5` | the "too small" decision (shown to admins; see question 5) |
| federation API version, coordinator version | `1`, `0.9.0` | compatibility |

A summary older than 90 s means the peer is treated as unavailable. A peer that fails three calls in a row is
skipped for a minute (circuit breaker).

### 4. When a request leaves the network

At admission, for a request for model M:

1. M is served locally and the estimated local wait is at most `forward_after_s`: run it here.
2. M is served locally but busy, and a peer serving the same file has a free slot with a shorter estimated wait
   (including the round trip): forward it.
3. M is not served locally (the local cluster is too small or nobody deployed it), and a peer serves it: forward
   it.
4. Otherwise it waits in the local queue, as today, or is refused as today.

Models match by **file SHA-256**, not by name, so the student gets the same model wherever it runs. The serving
network has already accepted the model's licence for its own deployment (D-10), so forwarding needs no further
licence step.

### 5. How forwarding is built: a peer is a runtime

On the origin coordinator, a peer that serves M appears to the scheduler as one more deployment of M, with a
**remote runtime** (the same adapter contract as llama.cpp and the replica runtime) and as many slots as the
peer advertises free. This reuses what exists:

- The fair queue decides which student's request goes next, local or remote, as it does now.
- **Recovery (S8.3) covers peers:** if the peer stops answering mid-reply, the request moves to a local
  deployment or another peer, continuing from the text already streamed (assistant prefill).
- Every forwarded request gets the usual performance record (S7.6), with the route `peer:<name>`.

On the serving coordinator, a forwarded request enters the queue as coming from a **pseudonymous user**: an HMAC
of the origin's user ID, keyed per peer. Fairness then works per student across networks, and the serving side
never learns who the student is. Its messages are held in memory only, never written to the database, and
dropped when the request ends (D-26).

### 6. Limits that protect each network's own users

- The serving side gives peers at most `serve_share` of its free slots (default half), so local students are
  never crowded out by another network (see question 2).
- Per-user rate limits and daily token quotas (S8.1) apply at the origin, where the student is known. The
  serving side applies a per-peer rate limit.
- Each side counts tokens served for, and used from, each peer (metrics and a Grafana row), so the exchange is
  visible.

### 7. Wire protocol (federation API v1)

All under `/federation/v1`, mutual TLS only:

| Call | Purpose |
|---|---|
| `POST /summary` | push this coordinator's capacity summary to a peer |
| `POST /requests` | submit a request: messages, model SHA-256, output budget, seed, pseudonymous user, origin request ID |
| `GET /requests/{id}/events` | stream its events (server-sent events, as the student API does) |
| `POST /requests/{id}/cancel` | the student cancelled |

The serving side refuses requests for a model file it does not serve (`FEDERATION_MODEL_MISMATCH`), when peers'
share is used up (`FEDERATION_BUSY`, retryable), and from a coordinator it does not list (TLS refused).

### 8. What the student and the administrator see

- The student sees one reply, streamed. The request's trace (its `started` event, S7.2) shows
  `served by: library`, with no detail of that network's nodes.
- Administrators see each peer's state (summary age, circuit breaker), the requests forwarded and served, and
  tokens exchanged per peer.

### 9. What federation does not do (v1)

- No remote deployment: a coordinator does not ask a peer to load a model (see question 5).
- No split across networks: one request runs entirely on one network (D-24).
- No central registry or campus-wide entry point (see question 1).

## How it will be tested

1. **Two coordinators on one PC**, each with its own database, port, federation key and simulated agents. Tests:
   - a busy origin forwards, and the reply comes back through it with nothing stored on the serving side;
   - a model the origin does not serve is forwarded;
   - the serving side's `serve_share` holds back slots for its own users;
   - killing the serving coordinator mid-reply makes the origin finish the reply locally (recovery);
   - an unlisted coordinator, a wrong fingerprint, and a model file mismatch are all refused.
2. **Live:** two coordinators with real agents and real llama-servers on this PC, with the same flows.
3. **Two real networks** when the machines are back (the Linux server and the Mac on different subnets). These go
   in the runbook.

## As built (v1)

- **Identity is the coordinator's HTTPS control certificate**, the one its agents already pin, not a separate
  federation key. An administrator reads it at `GET /api/v1/federation` (16 groups of four hex digits) and gives
  it with the address to the other network's administrator. Calls are signed with the control key; the caller
  checks the peer's certificate against the listed fingerprint and then trusts only it (TLS, pinned). Mutual TLS
  with client certificates was not needed: the signature identifies the caller exactly.
- **Summaries are fetched** (`GET /federation/v1/summary`, every `summary_every_s`), not pushed: one call does
  both the summary and the health check.
- **"Busy" is the time already waited**, not an estimate: a request may go to a peer once it has waited
  `forward_after_s` here, or at once when its model has no deployment here. An estimate can come later.
- **One call per request**: `POST /federation/v1/requests` answers with the event stream; the origin closing it
  cancels the work. There is no separate events or cancel call.
- **One network boundary at most**: a request a peer sent here runs on this network's nodes only. If they fail,
  it fails back to the origin, which recovers it at home or on another peer (S8.3). Found by the tests: without
  this, the serving side's own recovery sent the request back to the origin as a peer.
- **Not yet**: a per-peer request rate limit on the serving side (peers are capped by `serve_share` and the
  queue), and federation with real agents behind both coordinators (the runbook's "Sprint 8" section).

## Questions for Colin (answered, D-38)

| # | Question | Answer |
|---|---|---|
| 1 | Where does a student's request enter: their own network's coordinator, or one campus address? | **Their own network's coordinator** (Colin: agreed). A campus address can come later as a thin router in front, using the same federation API. |
| 2 | On a busy network, do another network's students get an equal share, or do local students come first? | **Local first, with a share for peers** (Colin: agreed): peers together get at most half of a model's slots (`serve_share: 0.5`), none while local requests wait, and within that their students are queued fairly with local ones. |
| 3 | Are peers configured by administrators (address and certificate fingerprint), with no automatic discovery? | **Yes, administrators only** (Colin: "admin only coordinator connections is best"). Each side lists the other once. |
| 4 | A network that runs a forwarded request sees its text in memory while it runs (it never stores it). Is that acceptable between coordinators of the same institution only? | **Yes: one institution, on campus only** (Colin). Federation joins coordinators on the campus networks and nothing else. Use from off campus is a possible later goal, not part of this. Text never goes to disk on the serving side, and logs never contain text. |
| 5 | "Too small for the model": forward only to a peer that already serves the model, or also ask a peer to load it? | **Only to a peer that already serves it** (Colin: agreed). Asking a peer to load a model can be a later story. |
