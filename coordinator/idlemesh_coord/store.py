"""SQLite persistence on coordinator-local disk (spec 6.3, 9.1). Single writer in v1.

Foreign keys and group_id filters enforce group boundaries. Timestamps are UTC ISO 8601.
Prompt and response text is stored only in the messages table and never written to audit or logs.
Prototype gap: content is not yet encrypted at rest with the group data key (spec 8.2).
"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

SCHEMA_VERSION = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS groups (
  id TEXT PRIMARY KEY, display_name TEXT NOT NULL, fingerprint TEXT NOT NULL,
  policy_version INTEGER NOT NULL DEFAULT 1, retention_days INTEGER NOT NULL DEFAULT 30, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members (
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id), login TEXT NOT NULL,
  display_name TEXT NOT NULL, pass_hash TEXT NOT NULL, recovery_verifier TEXT NOT NULL,
  role TEXT NOT NULL, status TEXT NOT NULL, joined_at TEXT NOT NULL, revoked_at TEXT,
  UNIQUE (group_id, login));
CREATE TABLE IF NOT EXISTS invitations (
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id), verifier TEXT NOT NULL, role TEXT NOT NULL,
  issuer_id TEXT NOT NULL, expires_at TEXT NOT NULL, redeemed_at TEXT, redeemed_by TEXT, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS sessions (
  verifier TEXT PRIMARY KEY, member_id TEXT NOT NULL REFERENCES members(id), csrf TEXT NOT NULL,
  created_at TEXT NOT NULL, last_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS credentials (
  id TEXT PRIMARY KEY, member_id TEXT NOT NULL REFERENCES members(id), group_id TEXT NOT NULL,
  name TEXT NOT NULL, verifier TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL, expires_at TEXT NOT NULL,
  revoked_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id), owner_id TEXT NOT NULL REFERENCES members(id),
  name TEXT NOT NULL, public_key TEXT NOT NULL, token_verifier TEXT NOT NULL, capabilities TEXT NOT NULL,
  capabilities_rev INTEGER NOT NULL DEFAULT 1, policy TEXT NOT NULL, policy_rev INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL, enrolled_at TEXT NOT NULL, last_seen TEXT, consent TEXT, log_override TEXT);
CREATE TABLE IF NOT EXISTS enrollment_codes (
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id), member_id TEXT NOT NULL REFERENCES members(id),
  verifier TEXT NOT NULL, expires_at TEXT NOT NULL, used_at TEXT, uses_left INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS deployments (
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id), model TEXT NOT NULL,
  backend_digest TEXT NOT NULL, placement TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS branches (
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL REFERENCES groups(id), owner_id TEXT NOT NULL REFERENCES members(id),
  visibility TEXT NOT NULL, title TEXT NOT NULL, source_branch_id TEXT, created_at TEXT NOT NULL,
  retention_deadline TEXT NOT NULL, deleted_at TEXT, temporary INTEGER NOT NULL DEFAULT 0);
-- Priority levels an administrator gave people (S9.2, D-56); a level's name is one of the site's priority.levels.
CREATE TABLE IF NOT EXISTS priorities (
  member_id TEXT PRIMARY KEY REFERENCES members(id), level TEXT NOT NULL, set_by TEXT, set_at TEXT NOT NULL);
-- People chatting without signing in (S9.5, D-26): a member row that lasts as long as their session.
CREATE TABLE IF NOT EXISTS guests (
  member_id TEXT PRIMARY KEY REFERENCES members(id), created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, branch_id TEXT NOT NULL REFERENCES branches(id), seq INTEGER NOT NULL, author_id TEXT,
  role TEXT NOT NULL, content TEXT NOT NULL, completion_state TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY, attempt INTEGER NOT NULL DEFAULT 1, group_id TEXT NOT NULL, member_id TEXT NOT NULL,
  branch_id TEXT NOT NULL, deployment_id TEXT NOT NULL, visibility TEXT NOT NULL, status TEXT NOT NULL,
  context_message_ids TEXT NOT NULL, max_output_tokens INTEGER NOT NULL, temperature REAL, seed INTEGER,
  client_request_id TEXT, payload_fingerprint TEXT, finish_reason TEXT, prompt_tokens INTEGER,
  completion_tokens INTEGER, error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, model TEXT,
  error_reference TEXT);
-- Models a group added itself (S7.5, D-10): the file, its checks, and who accepted which licence when.
CREATE TABLE IF NOT EXISTS models (
  group_id TEXT NOT NULL, name TEXT NOT NULL, file TEXT NOT NULL, sha256 TEXT NOT NULL, nbytes INTEGER NOT NULL,
  source TEXT NOT NULL, license TEXT NOT NULL, license_url TEXT, spec TEXT NOT NULL, added_by TEXT NOT NULL,
  added_at TEXT NOT NULL, removed_at TEXT, PRIMARY KEY (group_id, name));
-- Requests moved to another deployment mid-reply (S8.3, S8.2), for the recovery metrics (S8.5). No text.
CREATE TABLE IF NOT EXISTS recoveries (
  request_id TEXT NOT NULL, attempt INTEGER NOT NULL, ts TEXT NOT NULL, group_id TEXT NOT NULL, kind TEXT NOT NULL,
  reason TEXT, model TEXT, from_deployment TEXT, to_deployment TEXT, from_nodes TEXT, to_nodes TEXT, wait_ms REAL,
  streamed_tokens INTEGER, outcome TEXT NOT NULL, PRIMARY KEY (request_id, attempt));
CREATE INDEX IF NOT EXISTS recoveries_ts ON recoveries(group_id, ts);
-- Deployments leaving service, by kind (S8.5): lost (node gone), drained (owner pause or worker stop),
-- cap_kill, stopped (a replica's node stopped serving it), yield (released to a returning owner).
CREATE TABLE IF NOT EXISTS departures (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, group_id TEXT NOT NULL, deployment_id TEXT NOT NULL,
  model TEXT, route TEXT, kind TEXT NOT NULL, reason TEXT, nodes TEXT, served_s REAL, running INTEGER, yield_ms REAL);
CREATE INDEX IF NOT EXISTS departures_ts ON departures(group_id, ts);
-- Split deployments replaced after a loss (S8.4): a standby promoted, or the model re-planned and reloaded.
-- Fleet scaling (S8.9): models whose replicas scale with demand, every scale-up and scale-down, and active
-- node-seconds per hour.
CREATE TABLE IF NOT EXISTS autoscale (
  group_id TEXT NOT NULL, model TEXT NOT NULL, slots INTEGER NOT NULL, created_by TEXT, created_at TEXT NOT NULL,
  PRIMARY KEY (group_id, model));
-- Copies of each deployed model to keep (D-43): what the administrator deployed (replicas, or a split and its
-- standby). The fleet pass restores missing copies after a loss, up to the larger of this and the fleet window's
-- min_copies.
CREATE TABLE IF NOT EXISTS kept_copies (
  group_id TEXT NOT NULL, model TEXT NOT NULL, route TEXT NOT NULL, copies INTEGER NOT NULL, slots INTEGER NOT NULL,
  created_by TEXT, created_at TEXT NOT NULL, PRIMARY KEY (group_id, model));
CREATE TABLE IF NOT EXISTS fleet_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, group_id TEXT NOT NULL, model TEXT, action TEXT NOT NULL,
  deployment_id TEXT, node TEXT, demand INTEGER, need INTEGER, window TEXT, active_after INTEGER);
CREATE TABLE IF NOT EXISTS fleet_usage (
  group_id TEXT NOT NULL, hour TEXT NOT NULL, node_seconds REAL NOT NULL, peak_active INTEGER NOT NULL,
  PRIMARY KEY (group_id, hour));
-- Alerts for administrators (S8.7): one active row per (group, kind, subject); resolved rows are history.
CREATE TABLE IF NOT EXISTS alerts (
  id TEXT PRIMARY KEY, group_id TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL, severity TEXT NOT NULL,
  state TEXT NOT NULL, message TEXT NOT NULL, details TEXT, first_ts TEXT NOT NULL, last_ts TEXT NOT NULL,
  count INTEGER NOT NULL, acked_by TEXT, acked_at TEXT, resolved_at TEXT, resolution TEXT);
CREATE INDEX IF NOT EXISTS alerts_active ON alerts (group_id, state, kind, subject);
-- Pushed updates (D-53): published releases (never changed) and rollouts, one active at a time.
CREATE TABLE IF NOT EXISTS releases (
  version TEXT NOT NULL, platform TEXT NOT NULL, sequence INTEGER NOT NULL, manifest TEXT NOT NULL,
  signature TEXT NOT NULL, published_at TEXT NOT NULL, PRIMARY KEY (version, platform));
-- Remote node configuration (S10.8, D-54): one row per version, never changed; the newest is current.
CREATE TABLE IF NOT EXISTS node_configs (
  group_id TEXT NOT NULL, version INTEGER NOT NULL, settings TEXT NOT NULL, created_at TEXT NOT NULL,
  member_id TEXT, note TEXT, PRIMARY KEY (group_id, version));
CREATE TABLE IF NOT EXISTS rollouts (
  id TEXT PRIMARY KEY, version TEXT NOT NULL, stage TEXT NOT NULL, canary TEXT, older INTEGER NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL, stage_at TEXT NOT NULL, confirmed_at TEXT, ended_at TEXT, reason TEXT);
-- Error references shown to people (S9.4): IDs and codes only, never any text they sent.
CREATE TABLE IF NOT EXISTS error_refs (
  reference TEXT PRIMARY KEY, ts TEXT NOT NULL, code TEXT NOT NULL, status INTEGER, path TEXT, trace_id TEXT,
  request_id TEXT, group_id TEXT, member_id TEXT);
CREATE INDEX IF NOT EXISTS error_refs_ts ON error_refs (ts);
-- Scheduled benchmark canaries (S8.6): one row per golden prompt run on a deployment; synthetic prompts only.
CREATE TABLE IF NOT EXISTS canary_runs (
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, group_id TEXT NOT NULL, deployment_id TEXT, model TEXT, route TEXT,
  setup TEXT NOT NULL, prompt_id TEXT NOT NULL, nodes TEXT, outcome TEXT NOT NULL, tokens INTEGER, ttft_ms REAL,
  tokens_per_s REAL, baseline_tokens_per_s REAL, output_hash TEXT, matches INTEGER, output TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS canary_runs_setup ON canary_runs (group_id, setup, prompt_id, ts);
-- The reference output of each canary setup (model, route, backend digest, nodes) and prompt.
CREATE TABLE IF NOT EXISTS canary_refs (
  group_id TEXT NOT NULL, setup TEXT NOT NULL, prompt_id TEXT NOT NULL, model TEXT, output_hash TEXT NOT NULL,
  output TEXT, ts TEXT NOT NULL, PRIMARY KEY (group_id, setup, prompt_id));
CREATE TABLE IF NOT EXISTS reloads (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, group_id TEXT NOT NULL, model TEXT, lost_deployment TEXT,
  new_deployment TEXT, kind TEXT NOT NULL, outcome TEXT NOT NULL, recovery_ms REAL, reason TEXT, excluded TEXT);
-- One performance record per finished request (S7.6). No prompt or reply text; nodes are device IDs.
CREATE TABLE IF NOT EXISTS inference_events (
  request_id TEXT PRIMARY KEY, group_id TEXT NOT NULL, ts TEXT NOT NULL, model TEXT, route TEXT, route_reason TEXT,
  deployment_id TEXT, nodes TEXT, attempt INTEGER, outcome TEXT NOT NULL, error_code TEXT, queue_wait_ms REAL,
  ttft_ms REAL, duration_ms REAL, prompt_tokens INTEGER, completion_tokens INTEGER, tokens_per_s REAL,
  predicted_ms_per_token REAL, actual_ms_per_token REAL, stage_timings TEXT, backend_digest TEXT, versions TEXT);
CREATE INDEX IF NOT EXISTS inference_events_ts ON inference_events(group_id, ts);
CREATE UNIQUE INDEX IF NOT EXISTS requests_idem ON requests(member_id, client_request_id)
  WHERE client_request_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS idle_samples (
  node TEXT NOT NULL, ts TEXT NOT NULL, org_id TEXT, site_id TEXT, seconds_since_input INTEGER,
  session_locked INTEGER, cpu_util REAL NOT NULL, mem_free_gb REAL NOT NULL, on_battery INTEGER NOT NULL,
  battery_pct REAL, state TEXT NOT NULL, received_at TEXT NOT NULL, gpu_util REAL, contribution_level REAL,
  level_reason TEXT, PRIMARY KEY (node, ts));
CREATE TABLE IF NOT EXISTS crash_reports (
  id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id), group_id TEXT NOT NULL, kind TEXT NOT NULL,
  ts TEXT NOT NULL, received_at TEXT NOT NULL, version TEXT, build_hash TEXT, os TEXT, summary TEXT NOT NULL,
  body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS crash_reports_device ON crash_reports(device_id, ts);
CREATE TABLE IF NOT EXISTS diagnostic_bundles (
  id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id), group_id TEXT NOT NULL,
  requested_by TEXT NOT NULL, requested_at TEXT NOT NULL, state TEXT NOT NULL, uploaded_at TEXT,
  size_bytes INTEGER, body TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS node_health (
  node TEXT NOT NULL, ts TEXT NOT NULL, org_id TEXT, site_id TEXT, cpu_util REAL NOT NULL, gpu_util REAL,
  mem_used_gb REAL NOT NULL, gpu_mem_used_gb REAL, temp_c REAL, cache_disk_free_gb REAL,
  agent_uptime_s INTEGER NOT NULL, worker_restarts INTEGER NOT NULL, cap_kills INTEGER NOT NULL,
  tunnel_errors INTEGER NOT NULL, telemetry_buffer_bytes INTEGER NOT NULL, telemetry_dropped INTEGER NOT NULL,
  received_at TEXT NOT NULL, PRIMARY KEY (node, ts));
CREATE INDEX IF NOT EXISTS node_health_ts ON node_health(ts);
CREATE TABLE IF NOT EXISTS error_events (
  node TEXT NOT NULL, ts TEXT NOT NULL, source TEXT NOT NULL, code TEXT NOT NULL, count INTEGER NOT NULL,
  org_id TEXT, site_id TEXT, PRIMARY KEY (node, ts, source, code));
CREATE INDEX IF NOT EXISTS error_events_ts ON error_events(ts);
CREATE TABLE IF NOT EXISTS node_events (
  node TEXT NOT NULL, ts TEXT NOT NULL, kind TEXT NOT NULL, from_state TEXT, to_state TEXT NOT NULL,
  org_id TEXT, site_id TEXT, received_at TEXT NOT NULL, PRIMARY KEY (node, ts, kind, to_state));
CREATE TABLE IF NOT EXISTS net_edges (
  src TEXT NOT NULL, dst TEXT NOT NULL, ts TEXT NOT NULL, method TEXT NOT NULL, rtt_ms_p50 REAL, rtt_ms_p95 REAL,
  bandwidth_mbps REAL, samples INTEGER, org_id TEXT, site_id TEXT, received_at TEXT NOT NULL,
  PRIMARY KEY (src, dst, ts, method));
CREATE INDEX IF NOT EXISTS net_edges_ts ON net_edges(ts);
CREATE TABLE IF NOT EXISTS node_clusters (node TEXT PRIMARY KEY, cluster_id TEXT NOT NULL, since TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS node_networks (node TEXT PRIMARY KEY, subnet TEXT NOT NULL, since TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS telemetry_drops (node TEXT NOT NULL, at TEXT NOT NULL, count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS node_availability (
  node TEXT PRIMARY KEY, counts TEXT NOT NULL, samples INTEGER NOT NULL, window_from TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS predictor_accuracy (
  ts TEXT NOT NULL, node TEXT NOT NULL, horizon_min INTEGER NOT NULL, n INTEGER NOT NULL, mean_p REAL,
  observed REAL, brier REAL, brier_node REAL, PRIMARY KEY (ts, node, horizon_min));
CREATE INDEX IF NOT EXISTS idle_samples_ts ON idle_samples(ts);
CREATE INDEX IF NOT EXISTS node_events_ts ON node_events(ts);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, group_id TEXT, actor_id TEXT, operation TEXT NOT NULL,
  object_id TEXT, result TEXT NOT NULL, at TEXT NOT NULL);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


SYNC_MODES = ("full", "normal")


class Store:
    def __init__(self, path: str, sync: str = "full"):
        if sync not in SYNC_MODES:
            raise ValueError(f"database sync must be one of {', '.join(SYNC_MODES)}, not {sync!r}")
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.execute(f"PRAGMA synchronous = {sync.upper()}")  # checked against SYNC_MODES above
        self.sync = sync
        self._lock = threading.RLock()
        self._db.executescript(SCHEMA)
        with self.tx() as c:
            if c.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 0:
                c.execute("INSERT INTO schema_version VALUES (?)", (SCHEMA_VERSION,))
            self._migrate(c)

    @staticmethod
    def _migrate(c) -> None:
        """Bring a database made by an older coordinator up to SCHEMA_VERSION. New tables come from SCHEMA."""
        version = c.execute("SELECT version FROM schema_version").fetchone()[0]
        def add_column(table: str, column: str, decl: str) -> None:
            if column not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

        if version < 2:  # S2.6: the owner's consent record on each device
            add_column("devices", "consent", "TEXT")
        if version < 3:  # S3.5: GPU use in idle samples (node_health and error_events come from SCHEMA)
            add_column("idle_samples", "gpu_util", "REAL")
        if version < 4:  # S4.5 remote log level; S4.9 contribution level (crash and bundle tables from SCHEMA)
            add_column("devices", "log_override", "TEXT")
            add_column("idle_samples", "contribution_level", "REAL")
            add_column("idle_samples", "level_reason", "TEXT")
        # version 5 (S5.4, S5.1): net_edges, node_clusters and node_networks are new tables, from SCHEMA
        # version 6 (S6.1, S6.4): node_availability and predictor_accuracy are new tables, from SCHEMA
        if version < 7:  # S7.3: the model each request asked for (inference_events is a new table, from SCHEMA)
            add_column("requests", "model", "TEXT")
        if version < 8:  # D-48: a setup code for several machines (an installer carries it)
            add_column("enrollment_codes", "uses_left", "INTEGER NOT NULL DEFAULT 1")
        if version < 9:  # S9.5: a chat that is not kept ("Don't save this chat"); guests come from SCHEMA
            add_column("branches", "temporary", "INTEGER NOT NULL DEFAULT 0")
        if version < 10:  # S9.2, D-56: roles are user, professor and admin (priorities come from SCHEMA)
            for table in ("members", "invitations"):
                c.execute(f"UPDATE {table} SET role = 'admin' WHERE role = 'owner'")
                c.execute(f"UPDATE {table} SET role = 'user' WHERE role = 'member'")
        add_column("inference_events", "versions", "TEXT")  # S7.6, added after the first version-7 databases
        add_column("requests", "error_reference", "TEXT")  # S9.4: the reference shown when the request failed
        if version < SCHEMA_VERSION:
            c.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))

    @contextmanager
    def tx(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def one(self, sql: str, args=()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, args).fetchone()

    def all(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def audit(self, c, group_id, actor_id, operation, object_id=None, result="ok"):
        c.execute("INSERT INTO audit (group_id, actor_id, operation, object_id, result, at) VALUES (?,?,?,?,?,?)",
                  (group_id, actor_id, operation, object_id, result, iso(now())))

    # --- Branches and messages -------------------------------------------------------------
    def create_branch(self, c, branch_id, group_id, owner_id, visibility, title, retention_days, source=None,
                      temporary_hours: float | None = None):
        """A temporary branch (S9.5) is kept `temporary_hours` at most, whatever the retention."""
        keep = timedelta(hours=temporary_hours) if temporary_hours else timedelta(days=retention_days)
        c.execute("INSERT INTO branches (id, group_id, owner_id, visibility, title, source_branch_id, created_at,"
                  " retention_deadline, temporary) VALUES (?,?,?,?,?,?,?,?,?)",
                  (branch_id, group_id, owner_id, visibility, title, source, iso(now()),
                   iso(now() + keep), int(bool(temporary_hours))))

    def purge_branch(self, c, branch_id) -> None:
        """Delete a conversation's text and mark it deleted; its IDs stay for the audit (S9.5)."""
        c.execute("UPDATE branches SET deleted_at = COALESCE(deleted_at, ?) WHERE id = ?", (iso(now()), branch_id))
        c.execute("DELETE FROM messages WHERE branch_id = ?", (branch_id,))

    def add_message(self, c, message_id, branch_id, author_id, role, content, state="complete"):
        seq = c.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE branch_id = ?", (branch_id,)).fetchone()[0]
        c.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?)",
                  (message_id, branch_id, seq, author_id, role, content, state, iso(now())))

    def branch_messages(self, branch_id) -> list[sqlite3.Row]:
        return self.all("SELECT * FROM messages WHERE branch_id = ? ORDER BY seq", (branch_id,))

    # --- Requests ----------------------------------------------------------------------------
    def set_request(self, request_id, **fields):
        fields["updated_at"] = iso(now())
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE requests SET {cols} WHERE id = ?", (*fields.values(), request_id))

    @staticmethod
    def dumps(obj) -> str:
        return json.dumps(obj, sort_keys=True)
