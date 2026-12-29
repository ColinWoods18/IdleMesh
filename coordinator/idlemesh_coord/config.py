"""Proposed defaults from spec v0.3. Every value here is a baseline to be revised in the decision log."""
import math
import os
from dataclasses import dataclass, field
from fnmatch import fnmatchcase


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))



def _env_temperatures(name: str) -> dict:
    """"gpt-oss-*=1.8,other=0.7" as {"gpt-oss-*": 1.8, "other": 0.7}."""
    pairs = (p.split("=", 1) for p in os.environ.get(name, "").split(",") if p.strip())
    return {k.strip(): float(v) for k, v in pairs}


# Seconds an idle control connection stays open. Must exceed the agents' heartbeat interval (5 s) so
# heartbeats reuse one TLS connection instead of handshaking each time.
CONTROL_KEEP_ALIVE_S = 30


@dataclass
class Settings:
    db_path: str = field(default_factory=lambda: os.environ.get("IDLEMESH_DB", "idlemesh.sqlite3"))
    # SQLite `synchronous` (D-39): "full" waits for the disk on every commit (the default); "normal" syncs at
    # WAL checkpoints, which a slow virtual disk needs (about 160 ms per sync on the Linux dev server). With
    # "normal" a power cut can lose the last commits, never corrupt the database.
    db_sync: str = field(default_factory=lambda: os.environ.get("IDLEMESH_DB_SYNC", "full"))
    # Coordinator tunnel key and certificate; defaults to the database's directory.
    tunnel_dir: str | None = field(default_factory=lambda: os.environ.get("IDLEMESH_TUNNEL_DIR"))
    # host:port where nodes that dial out open their worker tunnels (D-46); None: every node must be reachable.
    node_listen: str | None = field(default_factory=lambda: os.environ.get("IDLEMESH_NODE_LISTEN") or None)
    # Certificate the control API is served with over HTTPS (set by scripts/dev_server.py). Its fingerprint
    # is returned with every enrollment code so agents can pin it before sending the code.
    control_cert: str | None = field(default_factory=lambda: os.environ.get("IDLEMESH_CONTROL_CERT"))
    # Sessions (spec 6.5)
    session_idle_s: int = 30 * 60
    session_absolute_s: int = 12 * 3600
    # Web chat (S9.3, S9.5, D-26; site config section `chat`). chat_group_id: the group people sign in to from
    # /chat/; None picks the only group, if there is one. Guests chat without signing in; their chats are deleted
    # when they sign out or after guest_idle_s without a word. A chat kept "temporary" lasts temporary_hours at most.
    chat_group_id: str | None = None
    # Priority levels an administrator can give people, highest first (S9.2, D-56; site config `priority.levels`).
    # A level's requests are served before every lower one; people at one level take turns.
    priority_levels: tuple = ("Superintendent", "General")
    chat_guests: bool = False
    guest_idle_s: int = 30 * 60
    guests_per_ip_hour: int = 20
    chat_history_days: int | None = None  # signed-in chats; None: the group's own retention_days (30)
    temporary_hours: float = 24
    min_passphrase_len: int = 15
    login_attempts_per_window: int = 10
    login_window_s: int = 15 * 60
    # Invitations and credentials (FR 02, FR 23)
    invite_ttl_hours_default: int = 24
    invite_ttl_hours_max: int = 168
    credential_days_default: int = 30
    credential_days_max: int = 90
    # Queue and deadlines (FR 24, Section 7)
    per_member_queue: int = 2
    group_queue: int = 10
    active_generations: int = 1
    # Per-user limits at admission (S8.1): requests per rolling minute, and output tokens per UTC day (0: none).
    rate_per_minute: int = 30
    # Recovery (S8.3): attempts per request in all, and how long a moved request waits for another deployment.
    max_attempts: int = 10
    # Replace a lost split deployment automatically: promote its standby, or re-plan and reload (S8.4).
    split_reload: bool = True
    # A node gone without a word (D-43; site config section `recovery`): a silent reply makes the coordinator
    # probe the node, and a node that does not answer is lost at once.
    stall_after_s: float = 1.5
    stall_factor: float = 5.0
    probe_timeout_s: float = 0.5
    probe_tries: int = 2
    # A split with nothing to take over (D-51): its silent node gets this share of the time the model took to load,
    # at most `split_wait_s`, to answer again before the model is loaded again without it. 0: none.
    split_wait_s: float = 45
    split_wait_share: float = 0.1
    # Pushed updates (D-53): the release public keys nodes and this coordinator trust (base64 Ed25519), where
    # releases are kept (default: beside the database), and the rollout's pace.
    release_keys: list = field(default_factory=lambda: [k for k in os.environ.get("IDLEMESH_RELEASE_KEYS", "")
                                                          .split(",") if k])
    release_dir: str | None = field(default_factory=lambda: os.environ.get("IDLEMESH_RELEASE_DIR") or None)
    update_soak_min: float = 30
    update_confirm_min: float = 20
    update_window: str | None = None  # "HH:MM-HH:MM" local time when a deployment's nodes may switch; None: any
    # This coordinator's own llama.cpp builds, one folder per backend digest (`<dir>/llama.cpp-<commit>/llama-server`):
    # preferred over the release's portable build when a rollout moves to that digest.
    llama_builds: str | None = field(default_factory=lambda: os.environ.get("IDLEMESH_LLAMA_BUILDS") or None)
    battery_handoff_s: float = 15
    fleet_min_copies: int = 1             # copies of each model in use; fleet windows may raise it (D-43)
    # Scheduled benchmark canaries (S8.6): how often (0: never), how long to wait for an idle deployment, and
    # when a run counts as slow (below this share of the median of the setup's last good runs).
    canary_every_s: float = field(default_factory=lambda: _env_float("IDLEMESH_CANARY_EVERY_S", 3600))
    canary_wait_s: float = 30
    canary_timeout_s: float = 300  # 256 tokens at about 1 s each, on a slow split
    canary_slow_ratio: float = 0.7
    canary_baseline_runs: int = 5
    canary_min_runs: int = 3
    # Alerts (S8.7): checked every alert_every_s over the last alert_window_min minutes.
    alert_every_s: float = 60
    alert_window_min: int = 15
    alert_error_min: int = 5            # failed or expired requests, and
    alert_error_rate: float = 0.2       # at least this share of those that finished
    alert_silent_min: int = 30          # an active node not heard from for this long
    alert_crash_count: int = 3          # worker down this many times in the window
    alert_queue_p95_s: float = 60       # 95th percentile queue wait above this
    # Fleet scaling (S8.9; site config section `fleet`).
    fleet_min_active_nodes: int = 1
    fleet_max_active_nodes: int = 50
    fleet_warm_standbys: int = 1
    fleet_windows: list = field(default_factory=list)  # [{"name", "days", "start", "end", "min/max_active_nodes"}]
    fleet_every_s: float = 15
    fleet_scale_down_s: float = 300
    # Federation (S8.10; site config section `federation`). Identity: the control certificate and its key.
    control_key: str | None = field(default_factory=lambda: os.environ.get("IDLEMESH_CONTROL_KEY"))
    federation_name: str = "coordinator"
    federation_group: str | None = None
    federation_peers: list = field(default_factory=list)  # [{"name", "url", "fingerprint"}]
    forward_after_s: float = 20
    serve_share: float = 0.5
    federation_summary_s: float = 30
    federation_stale_s: float = 90
    federation_allow_http: bool = False  # tests only: never in a deployment
    recovery_wait_s: float = 1800  # only while a replacement is loading, or the other copies are busy (D-47)
    # How long replies with nowhere to go may keep running, throttled, on a node whose owner is back (D-47).
    yield_finish_s: float = 300
    daily_output_tokens: int = 0
    wait_deadline_s: float = field(default_factory=lambda: _env_float("IDLEMESH_WAIT_DEADLINE_S", 12 * 3600))
    active_deadline_s: float = field(default_factory=lambda: _env_float("IDLEMESH_ACTIVE_DEADLINE_S", 12 * 3600))
    # Request limits (spec 9.2)
    max_body_bytes: int = 1 << 20
    # Long answers (D-47). A model added keeps the context set when it was added (its KV memory is planned for it).
    max_context_tokens: int = 32_768
    max_output_tokens: int = 16_384    # the most a request may ask for
    default_output_tokens: int = 8192  # when it does not say; less if the context has no room for it
    # Sampling temperature per model name or pattern; any other model runs at 0 (the same prompt, the same reply).
    # gpt-oss loops in its hidden reasoning at 0.
    model_temperatures: dict = field(default_factory=lambda: _env_temperatures("IDLEMESH_MODEL_TEMPERATURES"))
    # Device liveness (spec 9.4)
    heartbeat_interval_s: float = 5
    heartbeat_unassign_s: float = 15

    @property
    def lease_s(self) -> int:
        """How long an agent keeps its worker without hearing from the coordinator: longer than a split waits for
        a silent node (D-51), or the node would drop the layers it is being waited for."""
        return max(30, math.ceil(self.split_wait_s) + 15)
    # Partition prefetch (FR 30): devices fetch their ranges from the model's origin URL, or from this
    # coordinator ("coordinator"), which suits a LAN or a test.
    # Where model files live when the runtime has no model directory of its own (replicas, S7.1).
    model_dir: str | None = field(default_factory=lambda: os.environ.get("IDLEMESH_MODEL_DIR"))
    model_source: str = field(default_factory=lambda: os.environ.get("IDLEMESH_MODEL_SOURCE", "origin"))
    prefetch_timeout_s: float = field(default_factory=lambda: _env_float("IDLEMESH_PREFETCH_TIMEOUT_S", 6 * 3600))
    # Prototype-only knobs
    fake_token_delay_s: float = field(default_factory=lambda: _env_float("IDLEMESH_FAKE_TOKEN_DELAY", 0.02))
    argon2_fast: bool = field(default_factory=lambda: os.environ.get("IDLEMESH_ARGON2_FAST") == "1")
    cookie_secure: bool = field(default_factory=lambda: os.environ.get("IDLEMESH_COOKIE_SECURE", "0") == "1")
    # Site identity from the site config file (S1.12); None when the coordinator runs without one.
    org_id: str | None = None
    site_id: str | None = None
    # Telemetry and idle detection (S2; site config sections `telemetry` and `idle`).
    telemetry_interval_s: int = 60
    telemetry_retention_days: int = 90
    pseudonymize_nodes: bool = True
    idle_after_s: int = 600
    # Contribution governor (S4.9, D-12; site config sections `idle` and `contribution`), sent to agents.
    ramp_s: int = 1800
    yield_level: float = 0.02
    max_cpu_fraction: float = 0.75
    contribution_windows: list = field(default_factory=list)  # [{"name", "days", "start", "end", "max_level"}]
    # Network figures from heartbeats (S5.1; site config section `probes`).
    rtt_refresh_h: float = 24
    rtt_change_pct: float = 50
    # Bandwidth test through each node's tunnel (S5.2; site config section `probes`).
    bandwidth_every_h: float = 168
    bandwidth_off_hours_only: bool = True
    off_hours_start: str = "20:00"
    off_hours_end: str = "07:00"
    bandwidth_test_mb: int = 8
    # Network clusters (S5.4; site config section `clusters`).
    cluster_max_rtt_ms: float = 5.0
    cluster_min_mbps: float = 100.0
    cluster_max_age_h: float = 72
    cluster_every_s: int = 300
    # Availability predictor (S6.1; site config section `predictor`).
    predictor_window_days: float = 28
    predictor_horizons_min: tuple = (30, 60, 120)
    predictor_default_horizon_min: int = 60
    predictor_prior_strength: float = 10.0
    predictor_every_s: int = 3600
    predictor_accuracy_every_h: float = 6

    def temperature_of(self, model: str) -> float:
        return next((t for pattern, t in self.model_temperatures.items() if fnmatchcase(model, pattern)), 0.0)

    @classmethod
    def from_site(cls, site, **overrides) -> "Settings":
        """Settings with the site file's values applied (see config/example.site.yaml)."""
        q, t = site.queue, site.telemetry
        return cls(**{"org_id": site.site.org_id, "site_id": site.site.site_id, "per_member_queue": q.per_user,
                      "group_queue": q.total, "active_generations": q.active_generations,
                      "rate_per_minute": q.rate_per_minute, "daily_output_tokens": q.daily_output_tokens,
                      "wait_deadline_s": q.wait_deadline_s, "active_deadline_s": q.active_deadline_s,
                      "telemetry_interval_s": t.interval_s, "telemetry_retention_days": t.retention_days,
                      "pseudonymize_nodes": t.pseudonymize_nodes, "idle_after_s": site.idle.idle_after_s,
                      "ramp_s": site.idle.ramp_s, "yield_level": site.idle.yield_level,
                      "max_cpu_fraction": site.contribution.max_cpu_fraction,
                      "contribution_windows": [w.model_dump() for w in site.contribution.windows],
                      "fleet_min_active_nodes": site.fleet.min_active_nodes,
                      "fleet_max_active_nodes": site.fleet.max_active_nodes,
                      "fleet_warm_standbys": site.fleet.warm_standbys,
                      "fleet_windows": [w.model_dump() for w in site.fleet.windows],
                      "fleet_scale_down_s": site.fleet.scale_down_after_s,
                      "fleet_min_copies": site.fleet.min_copies,
                      "stall_after_s": site.recovery.stall_after_s, "stall_factor": site.recovery.stall_factor,
                      "probe_timeout_s": site.recovery.probe_timeout_s, "probe_tries": site.recovery.probe_tries,
                      "split_wait_s": site.recovery.split_wait_s,
                      "split_wait_share": site.recovery.split_wait_share,
                      **({"release_keys": list(site.updates.release_keys)} if site.updates.release_keys else {}),
                      "update_soak_min": site.updates.soak_min, "update_confirm_min": site.updates.confirm_min,
                      "update_window": site.updates.window,
                      **({"llama_builds": site.updates.llama_builds} if site.updates.llama_builds else {}),
                      "recovery_wait_s": site.recovery.wait_s, "yield_finish_s": site.recovery.yield_finish_s,
                      "max_context_tokens": q.max_context_tokens, "max_output_tokens": q.max_output_tokens,
                      "default_output_tokens": q.default_output_tokens,
                      "model_temperatures": dict(site.model_temperatures),
                      "battery_handoff_s": site.recovery.battery_handoff_s,
                      "federation_name": site.federation.name, "federation_group": site.federation.group_id,
                      "federation_peers": [p.model_dump() for p in site.federation.peers],
                      "forward_after_s": site.federation.forward_after_s,
                      "serve_share": site.federation.serve_share,
                      "federation_summary_s": site.federation.summary_every_s,
                      "federation_stale_s": 3 * site.federation.summary_every_s,
                      "cluster_max_rtt_ms": site.clusters.max_rtt_ms, "cluster_min_mbps": site.clusters.min_mbps,
                      "rtt_refresh_h": site.probes.rtt_refresh_h, "rtt_change_pct": site.probes.rtt_change_pct,
                      "bandwidth_every_h": site.probes.bandwidth_every_h,
                      "bandwidth_off_hours_only": site.probes.bandwidth_off_hours_only,
                      "off_hours_start": site.probes.off_hours_start, "off_hours_end": site.probes.off_hours_end,
                      "bandwidth_test_mb": site.probes.bandwidth_test_mb,
                      "cluster_max_age_h": site.clusters.max_age_h, "cluster_every_s": site.clusters.recompute_every_s,
                      "predictor_window_days": site.predictor.window_days,
                      "predictor_horizons_min": tuple(site.predictor.horizons_min),
                      "predictor_default_horizon_min": site.predictor.default_horizon_min,
                      "predictor_prior_strength": site.predictor.prior_strength,
                      "predictor_every_s": site.predictor.recompute_every_s,
                      "predictor_accuracy_every_h": site.predictor.accuracy_every_h,
                      "priority_levels": tuple(site.priority.levels),
                      "chat_group_id": site.chat.group_id, "chat_guests": site.chat.guests,
                      "guest_idle_s": int(site.chat.guest_idle_min * 60),
                      "guests_per_ip_hour": site.chat.guests_per_ip_per_hour,
                      "chat_history_days": site.chat.history_days, "temporary_hours": site.chat.temporary_hours,
                      **overrides})
