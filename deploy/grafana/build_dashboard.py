"""Build the IdleMesh Grafana dashboard (S3.6) from readable panel definitions.

    python deploy/grafana/build_dashboard.py           # write dashboards/idlemesh.json
    python deploy/grafana/build_dashboard.py --check   # exit 1 if the committed file is out of date (tests)

Every panel reads one coordinator metrics endpoint (/api/v1/metrics/...) through the Infinity data source
provisioned as "idlemesh". Edit this file rather than the dashboard in Grafana's UI.
"""
import json
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "dashboards" / "idlemesh.json"
DS = {"type": "yesoreyeram-infinity-datasource", "uid": "idlemesh"}
RANGE = [{"key": "from_ms", "value": "${__from}"}, {"key": "to_ms", "value": "${__to}"}]

STATE_COLORS = {"idle": "green", "active": "blue", "sleeping": "#8f8f8f", "serving": "purple", "draining": "orange"}


def query(path: str, columns: list[tuple[str, str, str]], params=RANGE) -> dict:
    """An Infinity JSON query of one metrics endpoint. columns: (selector, title, type)."""
    return {
        "refId": "A", "datasource": DS, "type": "json", "source": "url", "parser": "backend", "format": "table",
        "url": path, "url_options": {"method": "GET", "data": "", "params": list(params)},
        "root_selector": "", "filters": [],
        "columns": [{"selector": s, "text": t, "type": ty} for s, t, ty in columns],
    }


def by_node(field: str = "node") -> dict:
    """Split rows into one series per node, labelled with the node's name."""
    return {"id": "partitionByValues", "options": {"fields": [field], "keepFields": False,
                                                   "naming": {"asLabels": True}}}


PANEL_ID = iter(range(1, 1000))


def panel(kind: str, title: str, grid: tuple[int, int, int, int], targets: list[dict], *, description: str = "",
          transformations=None, defaults=None, overrides=None, options=None) -> dict:
    x, y, w, h = grid
    return {
        "id": next(PANEL_ID), "type": kind, "title": title, "description": description, "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
        "transformations": transformations or [],
        "fieldConfig": {"defaults": defaults or {}, "overrides": overrides or []},
        "options": options or {},
    }


def health_series(title: str, field: str, label: str, grid, unit: str, *, description: str, **kw) -> dict:
    defaults = {"unit": unit, "displayName": "${__field.labels.node}",
                "custom": {"lineWidth": 2, "fillOpacity": 8, "spanNulls": 180000, "showPoints": "never"}}
    defaults.update(kw)
    return panel("timeseries", title, grid,
                 [query("/api/v1/metrics/health", [("ts", "Time", "timestamp"), ("node", "node", "string"),
                                                   (field, label, "number")])],
                 description=description, transformations=[by_node()], defaults=defaults,
                 options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}})


def row(title: str, y: int) -> dict:
    return {"id": next(PANEL_ID), "type": "row", "title": title, "collapsed": False,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": [], "targets": []}


def network_panels(y: int) -> list[dict]:
    """The network view (S5.5): the cluster map, each node's link, figures over time and probe health."""
    graph_q = [dict(query("/api/v1/metrics/network-graph", [
        ("id", "id", "string"), ("title", "title", "string"), ("subtitle", "subtitle", "string"),
        ("mainstat", "mainstat", "string"), ("secondarystat", "secondarystat", "string"),
        ("color", "color", "string")], params=[{"key": "part", "value": "nodes"}]), refId="nodes"),
        dict(query("/api/v1/metrics/network-graph", [
            ("id", "id", "string"), ("source", "source", "string"), ("target", "target", "string"),
            ("mainstat", "mainstat", "string"), ("secondarystat", "secondarystat", "string")],
            params=[{"key": "part", "value": "edges"}]), refId="edges")]
    return [
        row("Network (S5)", y),
        panel("nodeGraph", "Network map", (0, y + 1, 14, 12), graph_q,
              description="Nodes coloured by cluster (D-22, D-24; clusters never span subnets), each joined to the "
                          "coordinator by its own link (RTT, and bandwidth once tested, S5.2), and to other nodes by "
                          "links that join a cluster. Compare it with the building layout (Sprint 5 demo).",
              options={"nodes": {"mainStatUnit": "", "secondaryStatUnit": ""}, "edges": {}}),
        panel("table", "Nodes and links", (14, y + 1, 10, 12), [query("/api/v1/metrics/network-nodes", [
            ("name", "Node", "string"), ("subnet", "Subnet", "string"), ("cluster", "Cluster", "string"),
            ("cluster_size", "Size", "number"), ("coordinator_rtt_ms", "RTT (ms)", "number"),
            ("link_mbps", "Link (Mbps)", "number"), ("link_measured_at", "Tested", "timestamp")], params=[])],
            description="Each node's subnet and cluster, its RTT to the coordinator from heartbeats (S5.1) and its "
                        "link bandwidth from the latest tunnel test (S5.2). An empty Link cell means never tested: "
                        "placement then leaves that link's traffic out (S5.3)."),
        panel("timeseries", "Link bandwidth to the coordinator", (0, y + 13, 8, 8), [query(
            "/api/v1/metrics/network-links", [("ts", "Time", "timestamp"), ("node", "node", "string"),
                                              ("bandwidth_mbps", "Mbps", "number")],
            params=RANGE + [{"key": "method", "value": "tunnel_test"}])],
            description="Tunnel bandwidth tests (S5.2): the slower of the two directions. Weekly in off-hours, and "
                        "at once on a node's first worker start or a network change.",
            transformations=[by_node()],
            defaults={"unit": "Mbits", "min": 0, "displayName": "${__field.labels.node}",
                      "custom": {"drawStyle": "points", "pointSize": 6, "showPoints": "always"}},
            options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}),
        panel("timeseries", "RTT to the coordinator", (8, y + 13, 8, 8), [query(
            "/api/v1/metrics/network-links", [("ts", "Time", "timestamp"), ("node", "node", "string"),
                                              ("rtt_ms_p50", "RTT", "number")],
            params=RANGE + [{"key": "method", "value": "heartbeat"}])],
            description="Heartbeat RTT, recorded only when it changes or once a day (S5.1, D-25), so points are "
                        "sparse on a steady network and step at a change.",
            transformations=[by_node()],
            defaults={"unit": "ms", "min": 0, "displayName": "${__field.labels.node}",
                      "custom": {"lineInterpolation": "stepAfter", "showPoints": "always", "pointSize": 5,
                                 "spanNulls": True}},
            options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}),
        panel("timeseries", "Probe health", (16, y + 13, 8, 8), [query(
            "/api/v1/metrics/errors", [("ts", "Time", "timestamp"), ("code", "code", "string"),
                                       ("count", "count", "number")],
            params=RANGE + [{"key": "codes", "value": "network"}])],
            description="Failed and refused bandwidth tests, degraded links and tunnel faults, by error code "
                        "(docs/error-codes.md). LINK_DEGRADED: bandwidth below half the last test, or RTT up by "
                        "more than probes.rtt_change_pct.",
            transformations=[{"id": "groupBy", "options": {"fields": {
                "Time": {"aggregations": [], "operation": "groupby"}, "code": {"aggregations": [], "operation": "groupby"},
                "count": {"aggregations": ["sum"], "operation": "aggregate"}}}},
                by_node("code")],
            defaults={"displayName": "${__field.labels.code}", "unit": "short", "min": 0, "decimals": 0,
                      "custom": {"drawStyle": "bars", "fillOpacity": 70, "stacking": {"mode": "normal"}}},
            options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}),
    ]


def predictor_panels(y: int) -> list[dict]:
    """The availability predictor's live accuracy (S6.4): predicted against actual staying idle, and drift."""
    acc = [("ts", "Time", "timestamp"), ("node", "node", "string")]
    legend = {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}
    line = {"lineWidth": 2, "showPoints": "always", "pointSize": 4, "spanNulls": True}
    return [
        row("Availability predictor (S6)", y),
        panel("timeseries", "Fleet: predicted vs. actual staying idle (60 min)", (0, y + 1, 8, 8), [
            dict(query("/api/v1/metrics/predictor-accuracy", [("ts", "Time", "timestamp"),
                                                             ("mean_p", "Predicted", "number"),
                                                             ("observed", "Actual", "number"),
                                                             ("node", "node", "string")]))],
            description="Every accuracy run (predictor.accuracy_every_h) scores the last 24 hours against a fit "
                        "made without them. Predicted: the mean chance the model gave each idle minute of staying "
                        "idle for the next hour. Actual: how often it did. The lines should stay together.",
            transformations=[{"id": "filterByValue", "options": {"type": "include", "match": "any", "filters": [
                {"fieldName": "node", "config": {"id": "equal", "options": {"value": "fleet"}}}]}}],
            defaults={"unit": "percentunit", "min": 0, "max": 1, "custom": line}, options=legend),
        panel("timeseries", "Drift by node: predicted minus actual", (8, y + 1, 8, 8), [
            query("/api/v1/metrics/predictor-accuracy", acc + [("gap", "gap", "number")])],
            description="Above 0: the model was too hopeful about that node; below 0: too gloomy. A node whose line "
                        "moves away from 0 and stays there has changed its routine (S6.4).",
            transformations=[by_node()],
            defaults={"unit": "percentunit", "min": -1, "max": 1, "displayName": "${__field.labels.node}",
                      "custom": line}, options=legend),
        panel("timeseries", "Brier score by node", (16, y + 1, 8, 8), [
            query("/api/v1/metrics/predictor-accuracy", acc + [("brier", "Brier", "number")])],
            description="Mean squared error of the predictions (0 is perfect, 0.25 is a coin toss). Compare with "
                        "the evaluation notebook, experiments/analysis/predictor-evaluation.ipynb (S6.2).",
            transformations=[by_node()],
            defaults={"min": 0, "decimals": 3, "displayName": "${__field.labels.node}", "custom": line},
            options=legend),
    ]


def percentile_series(title: str, prefix: str, grid, unit: str, description: str) -> dict:
    """p50, p95 and p99 of one figure, one line per model and route."""
    cols = [("ts", "Time", "timestamp"), ("series", "series", "string")] + [
        (f"{prefix}_p{q}", f"p{q}", "number") for q in (50, 95, 99)]
    return panel("timeseries", title, grid, [query("/api/v1/metrics/inference", cols)],
                 description=description, transformations=[by_node("series")],
                 defaults={"unit": unit, "min": 0, "displayName": "${__field.labels.series} ${__field.name}",
                           "custom": {"lineWidth": 2, "showPoints": "always", "pointSize": 4, "spanNulls": False}},
                 overrides=[{"matcher": {"id": "byRegexp", "options": ".*p50"},
                             "properties": [{"id": "custom.lineStyle", "value": {"fill": "solid"}}]},
                            {"matcher": {"id": "byRegexp", "options": ".*p99"},
                             "properties": [{"id": "custom.lineStyle", "value": {"fill": "dot"}}]}],
                 options={"legend": {"displayMode": "table", "placement": "right", "calcs": ["lastNotNull"]},
                          "tooltip": {"mode": "multi"}})


def request_panels(y: int) -> list[dict]:
    """Every request's performance record (S7.6): latency percentiles by model and route, outcomes, and the
    newest requests."""
    return [
        row("Requests (S7)", y),
        percentile_series("Time to first token", "ttft", (0, y + 1, 12, 8), "ms",
                          "From the start of generation to the first token: prompt processing plus one decode step. "
                          "Solid p50, dashed p95, dotted p99; one colour per model and route (replica or split)."),
        percentile_series("Time per output token", "token_ms", (12, y + 1, 12, 8), "ms",
                          "Decode time per token as the client saw it, after the first token."),
        panel("table", "By model and route", (0, y + 9, 16, 8), [query("/api/v1/metrics/inference-summary", [
            ("model", "Model", "string"), ("route", "Route", "string"), ("requests", "Requests", "number"),
            ("failed", "Failed", "number"), ("ttft_ms_p50", "TTFT p50", "number"),
            ("ttft_ms_p95", "TTFT p95", "number"), ("ttft_ms_p99", "TTFT p99", "number"),
            ("actual_ms_per_token_p50", "ms/token p50", "number"), ("actual_ms_per_token_p95", "ms/token p95", "number"),
            ("queue_wait_ms_p95", "Queue p95 (ms)", "number"), ("tokens_per_s_p50", "tokens/s p50", "number"),
            ("prediction_error_pct_median", "Prediction error % (median)", "number")])],
            description="Over the dashboard's range. The prediction error compares placement's per-token estimate "
                        "with what requests saw (negative: placement predicted faster than real)."),
        panel("timeseries", "Requests and failures", (16, y + 9, 8, 8), [query("/api/v1/metrics/inference", [
            ("ts", "Time", "timestamp"), ("series", "series", "string"), ("requests", "requests", "number"),
            ("failed", "failed", "number")])],
            description="Requests finished per 15-minute bucket, and how many did not complete.",
            transformations=[by_node("series")],
            defaults={"unit": "short", "min": 0, "decimals": 0,
                      "displayName": "${__field.labels.series} ${__field.name}",
                      "custom": {"drawStyle": "bars", "fillOpacity": 60, "stacking": {"mode": "none"}}},
            options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}),
        panel("table", "Newest requests", (0, y + 17, 24, 8), [query("/api/v1/metrics/inference-events", [
            ("ts", "Finished", "timestamp"), ("model", "Model", "string"), ("route", "Route", "string"),
            ("nodes", "Nodes", "string"), ("outcome", "Outcome", "string"), ("error_code", "Error", "string"),
            ("queue_wait_ms", "Queue (ms)", "number"), ("ttft_ms", "TTFT (ms)", "number"),
            ("completion_tokens", "Tokens", "number"), ("tokens_per_s", "tokens/s", "number"),
            ("predicted_ms_per_token", "Predicted ms/token", "number"),
            ("actual_ms_per_token", "Actual ms/token", "number"), ("request_id", "Request", "string")])],
            description="One row per request, newest first, with no prompt or reply text. Search the coordinator "
                        "and agent logs by Request to see the whole trace (D-11)."),
    ]


def recovery_panels(y: int) -> list[dict]:
    """Recovery and drain (S8.5): deployments leaving service by kind, and requests moved between deployments."""
    return [
        row("Recovery and drain (S8)", y),
        panel("timeseries", "Departures by kind", (0, y + 1, 10, 8), [query(
            "/api/v1/metrics/departures", [("ts", "Time", "timestamp"), ("kind", "kind", "string"),
                                           ("count", "count", "number")])],
            description="Deployments leaving service per hour: lost (node gone), drained (owner pause or worker "
                        "stop), cap_kill, stopped (a node stopped serving its replica), yield (released to a "
                        "returning owner, S8.2).",
            transformations=[by_node("kind")],
            defaults={"displayName": "${__field.labels.kind}", "unit": "short", "min": 0, "decimals": 0,
                      "custom": {"drawStyle": "bars", "fillOpacity": 70, "stacking": {"mode": "normal"}}},
            options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}),
        panel("table", "Requests moved", (10, y + 1, 14, 8), [query("/api/v1/metrics/recovery-summary", [
            ("kind", "Kind", "string"), ("moves", "Moves", "number"), ("moved", "Moved", "number"),
            ("stayed", "Stayed", "number"), ("gave_up", "Gave up", "number"), ("wait_ms_p50", "Wait p50 (ms)", "number"),
            ("wait_ms_p95", "Wait p95 (ms)", "number"), ("streamed_tokens_median", "Streamed (median)", "number"),
            ("lost_tokens", "Lost tokens", "number"), ("reruns", "Re-runs", "number")])],
            description="lost: the deployment went away mid-reply (S8.3); handoff: moved off a yielding node (S8.2). "
                        "Wait is the time until another deployment took the request. Lost tokens were streamed by "
                        "requests that could not move. These records are the E2 baseline dataset."),
        panel("table", "Newest moves", (0, y + 9, 24, 7), [query("/api/v1/metrics/recoveries", [
            ("ts", "Time", "timestamp"), ("kind", "Kind", "string"), ("outcome", "Outcome", "string"),
            ("from", "From", "string"), ("to", "To", "string"), ("wait_ms", "Wait (ms)", "number"),
            ("streamed_tokens", "Streamed", "number"), ("reason", "Reason", "string"),
            ("request_id", "Request", "string")])],
            description="Each move of a request between deployments, newest first."),
    ]


def canary_panels(y: int) -> list[dict]:
    """Scheduled benchmark canaries (S8.6): the newest result per deployment and prompt, and speed over time."""
    outcome_colors = {"ok": "green", "reference": "blue", "skipped": "#8f8f8f", "slow": "orange", "drift": "yellow",
                      "wrong": "red", "failed": "dark-red"}
    return [
        row("Canaries (S8.6)", y),
        panel("table", "Newest canary per deployment", (0, y + 1, 12, 8), [query("/api/v1/metrics/canaries", [
            ("model", "Model", "string"), ("route", "Route", "string"), ("nodes", "Nodes", "string"),
            ("prompt_id", "Prompt", "string"), ("outcome", "Outcome", "string"),
            ("tokens_per_s", "Tokens/s", "number"), ("baseline_tokens_per_s", "Usual tokens/s", "number"),
            ("ts", "Time", "timestamp"), ("error", "Error", "string")], params=[])],
            description="Fixed synthetic prompts run hourly on idle deployments, each with a check of its answer. "
                        "wrong: the answer fails its check (or is empty); slow: below 70% of the usual speed; "
                        "drift: right, in other words than the reference (recorded, not alerted); reference: the "
                        "first right answer on a new setup (model, route, backend build, nodes).",
            overrides=[{"matcher": {"id": "byName", "options": "Outcome"}, "properties": [
                {"id": "mappings", "value": [{"type": "value", "options": {
                    k: {"color": c, "index": i} for i, (k, c) in enumerate(outcome_colors.items())}}]},
                {"id": "custom.cellOptions", "value": {"type": "color-background"}}]}]),
        panel("timeseries", "Canary speed", (12, y + 1, 12, 8), [query("/api/v1/metrics/canary-runs", [
            ("ts", "Time", "timestamp"), ("model", "model", "string"), ("tokens_per_s", "tokens/s", "number")])],
            description="Decode speed of each canary run, per model.",
            transformations=[by_node("model")],
            defaults={"displayName": "${__field.labels.model}", "unit": "short", "min": 0,
                      "custom": {"drawStyle": "points", "pointSize": 6}}),
    ]


def alert_panels(y: int) -> list[dict]:
    """Alerts (S8.7): what is wrong now, kept on the coordinator for administrators."""
    return [
        row("Alerts (S8.7)", y),
        panel("table", "Alerts", (0, y + 1, 24, 8), [query("/api/v1/metrics/alerts", [
            ("state", "State", "string"), ("severity", "Severity", "string"), ("kind", "Kind", "string"),
            ("message", "Message", "string"), ("count", "Times", "number"), ("first_ts", "First", "timestamp"),
            ("last_ts", "Last", "timestamp"), ("resolved_at", "Resolved", "string"), ("see", "Look at", "string")])],
            description="Active alerts first, then those resolved in the range. Rules: error_spike, node_silent, "
                        "crash_loop, queue_wait (checked every minute over 15 minutes) and canary_regression. "
                        "Acknowledge with POST /api/v1/groups/{group}/alerts/{id}/acknowledge; a node's logs are "
                        "under its diagnostics and crash-reports endpoints (Look at).",
            overrides=[{"matcher": {"id": "byName", "options": "Severity"}, "properties": [
                {"id": "mappings", "value": [{"type": "value", "options": {
                    "critical": {"color": "red", "index": 0}, "warning": {"color": "orange", "index": 1}}}]},
                {"id": "custom.cellOptions", "value": {"type": "color-background"}}]}]),
    ]


def fleet_panels(y: int) -> list[dict]:
    """Fleet scaling (S8.9): active node-hours per hour, and each scale-up and scale-down."""
    return [
        row("Fleet (S8.9)", y),
        panel("timeseries", "Active node-hours", (0, y + 1, 12, 8), [query("/api/v1/metrics/fleet", [
            ("ts", "Time", "timestamp"), ("node_hours", "node-hours", "number"),
            ("peak_active", "peak active nodes", "number")])],
            description="Node-hours the fleet cost its owners each hour (nodes serving a deployment), and the most "
                        "nodes active at once. Autoscaled replicas follow the queue between fleet.min_active_nodes "
                        "and fleet.max_active_nodes; fleet windows (such as overnight) change the bounds.",
            defaults={"unit": "short", "min": 0, "custom": {"drawStyle": "bars", "fillOpacity": 60}}),
        panel("table", "Scale-ups and scale-downs", (12, y + 1, 12, 8), [query("/api/v1/metrics/fleet-events", [
            ("ts", "Time", "timestamp"), ("action", "Action", "string"), ("model", "Model", "string"),
            ("node", "Node", "string"), ("demand", "Requests", "number"), ("need", "Replicas needed", "number"),
            ("active_after", "Active after", "number"), ("window", "Window", "string")])],
            description="Newest first. A scale-down releases an idle replica only after demand stayed lower for "
                        "fleet.scale_down_after_s."),
    ]


def federation_panels(y: int) -> list[dict]:
    """Federation (S8.10): requests and tokens exchanged with other campus networks' coordinators."""
    return [
        row("Federation (S8.10)", y),
        panel("table", "Work exchanged with other networks", (0, y + 1, 24, 6), [query("/api/v1/metrics/federation", [
            ("peer", "Network", "string"), ("forwarded", "Sent there", "number"),
            ("forwarded_tokens", "Tokens from there", "number"), ("forwarded_failed", "Sent, failed", "number"),
            ("served", "Served here for it", "number"), ("served_tokens", "Tokens for it", "number")], params=[])],
            description="Requests this network sent to each peer (busy here, or a model not served here) and "
                        "requests served here for it, over the last week. A peer's state and fingerprint: "
                        "GET /api/v1/federation."),
    ]


def build() -> dict:
    hours = [f"{h:02d}" for h in range(24)]
    panels = [
        panel("table", "Nodes", (0, 0, 24, 7), [query("/api/v1/metrics/nodes", [
            ("name", "Node", "string"), ("status", "Status", "string"), ("node_state", "State", "string"),
            ("os", "OS", "string"), ("cpu", "CPU", "string"), ("cpu_threads", "Threads", "number"),
            ("ram_gb", "RAM (GB)", "number"), ("unified_memory", "Unified", "boolean"), ("gpus", "GPUs", "string"),
            ("vram_gb", "VRAM (GB)", "number"), ("backends", "Backends", "string"),
            ("idle_source", "Idle from", "string"), ("power", "Power", "string"),
            ("last_seen", "Last heartbeat", "timestamp")], params=[])],
            description="Every enrolled node with its hardware profile (S3.3) and inference backends (S3.4).",
            overrides=[{"matcher": {"id": "byName", "options": "Status"}, "properties": [
                {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                {"id": "mappings", "value": [{"type": "value", "options": {
                    "online": {"color": "green", "index": 0}, "offline": {"color": "red", "index": 1},
                    "disabled": {"color": "#8f8f8f", "index": 2}}}]}]},
                {"matcher": {"id": "byName", "options": "State"}, "properties": [
                    {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                    {"id": "mappings", "value": [{"type": "value", "options": {
                        k: {"color": c, "index": i} for i, (k, c) in enumerate(STATE_COLORS.items())}}]}]}]),

        panel("table", "Idle share by hour of the week", (0, 7, 12, 9), [query(
            "/api/v1/metrics/idle-heatmap", [("day", "Day", "string")] + [(h, h, "number") for h in hours])],
            description="Share of idle samples (no input for idle_after_s, or locked) by local day and hour, across "
                        "all nodes, over the dashboard's time range. Empty cells had no samples.",
            defaults={"unit": "percentunit", "min": 0, "max": 1, "decimals": 0,
                      "color": {"mode": "continuous-RdYlGr"},
                      "custom": {"cellOptions": {"type": "color-background", "mode": "gradient"}, "width": 44,
                                 "align": "center"}},
            overrides=[{"matcher": {"id": "byName", "options": "Day"}, "properties": [
                {"id": "custom.cellOptions", "value": {"type": "auto"}}, {"id": "custom.width", "value": 60}]}],
            options={"showHeader": True, "cellHeight": "sm"}),

        panel("state-timeline", "Node states", (12, 7, 12, 9), [query(
            "/api/v1/metrics/states", [("ts", "Time", "timestamp"), ("node", "node", "string"),
                                       ("state", "state", "string")])],
            description="Each node's state from its idle samples (S2.5). Gaps are sleep or no data.",
            transformations=[by_node()],
            defaults={"displayName": "${__field.labels.node}", "color": {"mode": "thresholds"},
                      "mappings": [{"type": "value", "options": {
                          k: {"color": c, "index": i, "text": k} for i, (k, c) in enumerate(STATE_COLORS.items())}}],
                      "custom": {"fillOpacity": 80, "lineWidth": 0}},
            options={"mergeValues": True, "showValue": "never", "rowHeight": 0.8,
                     "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True}}),

        health_series("CPU use", "cpu_util", "CPU", (0, 16, 8, 8), "percentunit", min=0, max=1,
                      description="Whole-machine CPU use per node (S3.5)."),
        health_series("GPU use", "gpu_util", "GPU", (8, 16, 8, 8), "percentunit", min=0, max=1,
                      description="Mean NVIDIA GPU use per node. Nodes without an NVIDIA GPU report none."),
        health_series("Memory used", "mem_used_gb", "Memory", (16, 16, 8, 8), "decgbytes", min=0,
                      description="System RAM in use per node."),
        health_series("Temperature", "temp_c", "Temperature", (0, 24, 8, 8), "celsius",
                      description="Hottest CPU or GPU sensor the OS exposes; absent where it exposes none."),
        health_series("Model cache disk free", "cache_disk_free_gb", "Free", (8, 24, 8, 8), "decgbytes", min=0,
                      description="Free space on the disk holding each node's model cache."),
        health_series("Tunnel errors (since agent start)", "tunnel_errors", "Tunnel errors", (16, 24, 8, 8),
                      "short", min=0, decimals=0,
                      description="Counters count from the agent's start; a drop means the agent restarted "
                                  "(see agent uptime), never a silent reset."),

        panel("timeseries", "Errors by code", (0, 32, 16, 9), [query(
            "/api/v1/metrics/errors", [("ts", "Time", "timestamp"), ("code", "code", "string"),
                                       ("count", "count", "number")])],
            description="Warnings and errors per error code (contracts/error-codes.json) from all nodes and the "
                        "coordinator, in 5-minute buckets.",
            transformations=[{"id": "groupBy", "options": {"fields": {
                "Time": {"aggregations": [], "operation": "groupby"}, "code": {"aggregations": [], "operation": "groupby"},
                "count": {"aggregations": ["sum"], "operation": "aggregate"}}}},
                by_node("code")],
            defaults={"displayName": "${__field.labels.code}", "unit": "short", "min": 0, "decimals": 0,
                      "custom": {"drawStyle": "bars", "fillOpacity": 70, "stacking": {"mode": "normal"},
                                 "lineWidth": 1}},
            options={"legend": {"displayMode": "table", "placement": "right", "calcs": ["sum"]},
                     "tooltip": {"mode": "multi"}}),

        panel("table", "Errors by code and source", (16, 32, 8, 9), [query(
            "/api/v1/metrics/errors", [("code", "Code", "string"), ("source", "Source", "string"),
                                       ("count", "Count", "number")])],
            description="Totals over the dashboard's time range. Look a code up in docs/error-codes.md.",
            transformations=[{"id": "groupBy", "options": {"fields": {
                "Code": {"aggregations": [], "operation": "groupby"}, "Source": {"aggregations": [], "operation": "groupby"},
                "Count": {"aggregations": ["sum"], "operation": "aggregate"}}}},
                {"id": "sortBy", "options": {"sort": [{"field": "Count (sum)", "desc": True}]}}]),

        panel("timeseries", "Contribution level", (0, 41, 12, 8), [query(
            "/api/v1/metrics/states", [("ts", "Time", "timestamp"), ("node", "node", "string"),
                                       ("contribution_level", "Level", "number")])],
            description="The contribution governor's level per node (S4.9, D-12): it ramps up with idle time, is "
                        "capped by time windows and owner settings, and drops to the yield level within about a "
                        "second of user input.",
            transformations=[by_node()],
            defaults={"unit": "percentunit", "min": 0, "max": 1, "displayName": "${__field.labels.node}",
                      "custom": {"lineWidth": 2, "fillOpacity": 10, "lineInterpolation": "stepAfter",
                                 "showPoints": "never"}},
            options={"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}}),

        panel("table", "Crash reports", (12, 41, 12, 8), [query(
            "/api/v1/metrics/crashes", [("ts", "Time", "timestamp"), ("node", "Node", "string"),
                                        ("kind", "Kind", "string"), ("summary", "Summary", "string"),
                                        ("version", "Version", "string"), ("build_hash", "Build", "string"),
                                        ("crash_id", "Crash ID", "string")])],
            description="Agent panics and worker crashes (S4.3), newest first. The full report (backtrace, last "
                        "worker output, redacted config) is at /api/v1/groups/{group}/devices/{device}/crash-reports/"
                        "{crash_id}."),
    ]
    panels += network_panels(49)
    panels += predictor_panels(70)
    panels += request_panels(79)
    panels += recovery_panels(104)
    panels += canary_panels(120)
    panels += alert_panels(129)
    panels += fleet_panels(138)
    panels += federation_panels(147)
    return {
        "uid": "idlemesh-overview", "title": "IdleMesh overview", "tags": ["idlemesh"], "timezone": "browser",
        "schemaVersion": 39, "version": 1, "editable": False, "graphTooltip": 1, "refresh": "1m",
        "time": {"from": "now-24h", "to": "now"}, "panels": panels,
        "templating": {"list": []}, "annotations": {"list": []},
        "description": "Generated by deploy/grafana/build_dashboard.py (S3.6). Do not edit in the UI.",
    }


def render() -> str:
    return json.dumps(build(), indent=2) + "\n"


if __name__ == "__main__":
    text = render()
    if "--check" in sys.argv:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            sys.exit(f"{OUT} is out of date: run python deploy/grafana/build_dashboard.py")
    else:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {OUT}")
