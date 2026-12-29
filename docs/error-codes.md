# Error codes

<!-- Generated from contracts/error-codes.json by scripts/gen_error_codes.py. Do not edit by hand. -->

Every error that IdleMesh returns or logs carries one of these stable codes (D-11). The same codes
are used by the coordinator (API responses and JSON logs) and the agent (JSON logs and reports), so
one code can be followed across components and counted in metrics.

- **HTTP** is the status the coordinator's API returns with that code; `—` means the code appears
  only in logs, events or agent reports.
- **Retry** says whether trying again later can succeed without anything changing.
- To add a code: edit `contracts/error-codes.json`, then run `python scripts/gen_error_codes.py`.
  Tests fail if code uses a code that is not in the catalog, or if this file is out of date.
  Never reuse or change the meaning of a released code; retire it instead.

## Request handling

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `BODY_TOO_LARGE` | 413 | no | The request body exceeds the size limit (1 MiB). |
| `HTTP_ERROR` | — | no | A generic HTTP error with no more specific code. |
| `IDEMPOTENCY_CONFLICT` | 409 | no | A client_request_id was reused with different content. |
| `INTERNAL` | 500 | yes | An unexpected internal error. The response carries a request_id that finds the full log entry. |
| `INVALID_FIELDS` | 400 | no | The request body has missing, unknown or invalid fields. |
| `INVALID_JSON` | 400 | no | The request body is not valid JSON. |
| `METHOD_NOT_ALLOWED` | 405 | no | The HTTP method is not supported on this path. |
| `NOT_FOUND` | 404 | no | The resource does not exist or is not visible to this caller. |
| `UNSUPPORTED_FIELD` | 400 | no | The request uses an OpenAI field or content type that IdleMesh does not support yet. |

## Sign-in and permissions

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `BOOTSTRAP_LOCAL_ONLY` | 403 | no | Groups can only be created from the coordinator computer itself. |
| `CSRF` | 403 | no | A browser request is missing a valid CSRF token. |
| `FORBIDDEN` | 403 | no | The caller is authenticated but not allowed to do this. |
| `GUESTS_DISABLED` | 403 | no | Chatting without signing in is off on this coordinator (site config chat.guests, S9.5). |
| `INVALID_LOGIN` | 401 | no | The group, login or passphrase is incorrect. |
| `INVALID_RECOVERY` | 401 | no | The account recovery details are incorrect. |
| `INVITATION_INVALID` | 404 | no | The invitation is invalid, expired or already used. (DIFA groups; replaced in sprint 9.) |
| `LAST_ADMIN` | 409 | no | The group's last administrator cannot be removed or given another role; make someone else an administrator first (S9.2). |
| `LOGIN_TAKEN` | 409 | no | That login is already used in this group. (DIFA groups; replaced in sprint 9.) |
| `NO_CHAT_GROUP` | 404 | no | The web chat has no group to sign in to: set chat.group_id, or the coordinator has none or several groups (S9.3). |
| `RATE_LIMITED` | 429 | yes | Too many sign-in attempts; try again later. |
| `UNAUTHENTICATED` | 401 | no | No valid session, credential or device token. |

## Nodes and the agent

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `AGENT_PANIC` | — | yes | Agent: the agent crashed; a crash report was saved and is uploaded on its next start. |
| `CONFIG_INVALID` | — | no | A command-line option or configuration value is invalid. |
| `CONTROL_UNREACHABLE` | — | yes | Agent: the coordinator could not be reached, or its certificate did not match the pinned fingerprint. |
| `CRASH_REPORT_UPLOAD_FAILED` | — | yes | Agent: a saved crash report could not be uploaded; it stays on disk and is retried. |
| `DEVICE_REVOKED` | 403 | no | The node is no longer authorized; the agent stops all local work. |
| `DIAGNOSTICS_FAILED` | — | yes | Agent: a requested diagnostic bundle could not be built or uploaded. |
| `DIAGNOSTICS_NO_CONSENT` | 409 | no | The device's owner has not consented to diagnostics, so crash reports, diagnostic bundles and remote log levels are refused. |
| `ENROLLMENT_INVALID` | 404 | no | The enrollment code is invalid, expired or already used. |
| `ENROLL_FAILED` | — | yes | Agent: enrollment did not complete (the coordinator refused or the reply was invalid). |
| `HEARTBEAT_REJECTED` | — | yes | Agent: the coordinator answered a heartbeat with an unexpected error status. |
| `INVALID_DEVICE_KEY` | 400 | no | The device certificate sent at enrollment could not be parsed. |
| `LEASE_EXPIRED` | — | yes | Agent: no heartbeat succeeded within the lease, so assigned work was released. |
| `LINK_DEGRADED` | — | no | A node's link to its coordinator got much slower on the same network: bandwidth below half the last test, or RTT up by more than probes.rtt_change_pct. |
| `NET_PROBE_FAILED` | 503 | yes | A bandwidth test through a node's worker tunnel failed or timed out (S5.2); placement leaves that link's traffic out until a test succeeds. |
| `NET_PROBE_REFUSED` | 409 | yes | A bandwidth test cannot run now: the node is in use, busy with another test, not idle, or its owner has not consented to diagnostics. |
| `PROBE_FAILED` | — | yes | Agent: a hardware or decode probe failed; the node reports without that measurement. |
| `PROBE_MODEL_UNAVAILABLE` | 404 | no | The coordinator has no decode-probe reference model to serve, so workers keep the memory-copy figure. |
| `STATE_UNREADABLE` | — | no | Agent: the state file is missing or corrupt; enroll the node again. |
| `STATE_WRITE_FAILED` | — | no | Agent: the state file could not be written or restricted to its owner. |
| `TELEMETRY_BUFFER_FULL` | — | no | Agent: the telemetry buffer reached its size limit and dropped its oldest records; the count is reported. |
| `TELEMETRY_BUFFER_IO` | — | yes | Agent: the on-disk telemetry buffer could not be read or written. |
| `TELEMETRY_NO_CONSENT` | 403 | no | The device's owner has not consented to idle-data collection, so the coordinator refuses its telemetry. |
| `TELEMETRY_REJECTED` | — | no | Agent: the coordinator refused a telemetry batch as invalid; the batch was dropped and counted as lost. |
| `TELEMETRY_UPLOAD_FAILED` | — | yes | Agent: buffered telemetry could not be delivered; it stays on disk and is retried. |
| `UPDATE_FAILED` | — | yes | Agent: a pushed release was refused (bad signature, wrong platform, not newer) or its download failed; it tries again later (D-53). |

## Workers and the tunnel

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `BATTERY_LOW` | — | yes | Agent: the battery is running out fast (empty within about 10 minutes at the current drain), so the node hands off its replies and stops contributing until it is plugged in (D-43). |
| `ENDPOINT_REFUSED` | — | no | A non-loopback llama.cpp worker would be used without the tunnel, so it was refused. |
| `MEMORY_CAP_EXCEEDED` | — | no | Agent: the worker used more memory than the owner's cap and was killed. It stays stopped until the cap is raised. |
| `NO_ENDPOINT` | — | no | No llama.cpp endpoint is configured for a node in the placement. |
| `OS_MEMORY_LIMIT_FAILED` | — | no | Agent: the operating-system memory limit for the worker could not be applied; the 250 ms watchdog still enforces the cap. |
| `TUNNEL_DIAL_FAILED` | — | yes | Agent: it could not open its worker tunnel to the coordinator; it keeps trying. |
| `TUNNEL_FAILED` | 503 | yes | Coordinator: the tunnel to a node's worker could not be opened or verified. |
| `TUNNEL_HANDSHAKE_FAILED` | — | no | Agent: a connection to the worker tunnel failed mutual-TLS verification and was refused. |
| `TUNNEL_HANDSHAKE_TIMEOUT` | — | yes | Agent: a tunnel connection did not finish its TLS handshake in time. |
| `TUNNEL_WORKER_UNREACHABLE` | — | yes | Agent: the tunnel accepted a connection but the local worker was not listening. |
| `WORKER_CRASHED` | — | yes | Agent: the worker exited on its own; a crash report with its exit status and last output was saved. |
| `WORKER_EXITED` | — | yes | Agent: the llama.cpp worker process exited on its own. |
| `WORKER_LOST` | 503 | yes | A worker or the inference server stopped responding during a request. |
| `WORKER_START_FAILED` | — | yes | Agent: the llama.cpp worker process could not be started. |

## Models

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `LICENSE_NOT_ACCEPTED` | 409 | no | A model's licence has not been accepted (D-10): by a node's owner, so the node refused to download it; or by a group administrator, so the coordinator refused to add or pull it. |
| `MODEL_DIR_UNSET` | 409 | no | The coordinator has no model directory to keep models in (set IDLEMESH_MODEL_DIR). |
| `MODEL_EXISTS` | 409 | no | A model with that name already exists in the group, or is being added (S7.5). |
| `MODEL_HASH_MISMATCH` | — | no | The model file failed SHA-256 verification. |
| `MODEL_MISSING` | — | no | The model file is not downloaded on the coordinator. |
| `MODEL_PULL_FAILED` | 502 | yes | Adding a model failed: the source could not be fetched, the SHA-256 did not match, or the file is not a usable GGUF (S7.5). |
| `MODEL_UNAVAILABLE` | 503 | yes | The model's deployment is not loaded or not ready yet. |
| `UNKNOWN_MODEL` | 400 | no | The model is not in the catalog. |
| `UNSUPPORTED_MODEL` | — | no | The model has no pinned model file for this backend. |

## Deployments, placement and prefetch

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `ALERT_RAISED` | — | no | An alert for administrators opened (S8.7): error spike, silent node, crash loop, long queue wait or canary regression. See GET /api/v1/groups/{group_id}/alerts. |
| `CANARY_BUSY` | 409 | yes | A canary pass is already running; try again when it ends. |
| `CANARY_REGRESSION` | — | no | A scheduled canary (S8.6) on a deployment gave a wrong or empty answer, or ran below canary_slow_ratio of its usual speed. A right answer in other words than its reference is recorded as drift, not raised (D-52). |
| `DEPLOYMENT_BUSY` | 409 | yes | The deployment cannot change while requests are queued or running. |
| `FEDERATION_BUSY` | 429 | yes | Another network's coordinator has no share left for this network's requests, or its queue is full (S8.10). The request moves or waits here. |
| `FEDERATION_DISABLED` | 404 | no | Federation is not configured here: no peers, no federation group, or no control certificate (S8.10). |
| `FEDERATION_MODEL_MISMATCH` | 404 | no | A peer asked for a model this network does not serve, or a different file under the same name (S8.10). |
| `FEDERATION_UNAVAILABLE` | — | yes | A peer coordinator stopped answering, or its own deployment of the model was lost, mid-request (S8.10). The request moves as after a loss (S8.3). |
| `FEDERATION_UNTRUSTED` | 401 | no | A federation call was not signed by a coordinator this one lists, its signature or time did not check, it was a replay, or a peer's certificate did not match its listed fingerprint (S8.10). |
| `LOAD_FAILED` | — | yes | The inference server exited while loading the model. |
| `LOAD_TIMEOUT` | — | yes | The inference server did not become ready in time. |
| `NO_PREFETCH` | 404 | no | This node has no partition to download. |
| `PARTITION_MISMATCH` | — | yes | Weights on one or more nodes do not match the placement plan. |
| `PLACEMENT_INFEASIBLE` | 409 | no | No set of available nodes can hold the model under their caps and constraints. |
| `PLACEMENT_UNSUPPORTED` | — | no | The planned split cannot be expressed to llama.cpp. |
| `PREFETCH_ERROR` | — | yes | The coordinator hit an internal error while coordinating prefetch. |
| `PREFETCH_FAILED` | — | yes | A node failed to download its share of the model. |
| `PREFETCH_UNSUPPORTED` | 409 | no | This backend or model cannot prefetch partitions to nodes. |
| `RANGE_NOT_ASSIGNED` | 403 | no | The requested byte range is not part of this node's partition. |
| `RANGE_REQUIRED` | 416 | no | A model-file download must request exactly one assigned byte range. |
| `RELEASE_EXISTS` | 409 | no | A release with this version and platform is already published; releases never change (D-53). |
| `RELEASE_INCOMPLETE` | 409 | no | A file the release manifest lists is missing or does not match its size or SHA-256 (D-53). |
| `RELEASE_OLDER` | 409 | no | The release is older than the last one rolled out; roll it out with older: true (D-53). |
| `RELEASE_UNSIGNED` | 400 | no | A release manifest is not signed by a configured release key, or no key is configured (D-53). |
| `ROLLOUT_ACTIVE` | 409 | yes | Another rollout is in progress; halt it or wait for it to finish (D-53). |
| `UPDATE_HALTED` | — | no | A rollout stopped: a canary did not confirm, crashed, or went back to its old version (D-53). |

## Queue and generation

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `ACTIVE_DEADLINE` | — | yes | Generation ran past its deadline and was stopped. |
| `BACKEND_ERROR` | 503 | yes | The inference server returned an unexpected error status. |
| `CANCELLED` | — | no | The request was cancelled by the caller. |
| `CAPACITY` | — | yes | Not enough reserved memory is available to start the request right now. |
| `CONTEXT_TOO_LONG` | 422 | no | The conversation is longer than the model's context limit. |
| `COORDINATOR_RESTART` | — | yes | The coordinator restarted while the request was queued or running, so the request was ended. |
| `DEADLINE` | 504 | yes | The request did not finish within its overall deadline. |
| `QUEUE_FULL` | 429 | yes | The caller or the deployment has too many queued requests; retry later. |
| `QUOTA_EXCEEDED` | 429 | yes | This user's output tokens today, with what is already queued, would pass queue.daily_output_tokens (S8.1). |
| `REQUEST_IN_PROGRESS` | 409 | yes | The conversation already has a question waiting or being answered; one at a time per conversation. Wait, stop it, or start another conversation. |
| `REQUEST_RATE_LIMITED` | 429 | yes | This user submitted more requests in the last minute than queue.rate_per_minute allows (S8.1). |
| `WAIT_DEADLINE` | — | yes | The request waited in the queue too long and was not started. |

## Conversations

| Code | HTTP | Retry | Meaning |
|---|---|---|---|
| `INVALID_SELECTION` | 409 | no | Messages selected for a fork do not belong to the source conversation. |
| `PREVIEW_REQUIRED` | 409 | no | The fork preview must be confirmed before messages are copied. |
| `SINGLE_WRITER` | 403 | no | Shared conversations have one writer; fork to continue. |
| `VISIBILITY_CONFLICT` | 409 | no | The request's visibility does not match the conversation's. |
