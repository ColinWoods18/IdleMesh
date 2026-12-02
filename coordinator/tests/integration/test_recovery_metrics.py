"""Recovery and drain metrics (S8.5), and the same records in the research export (the E2 baseline)."""
import csv
import json
import sys
from pathlib import Path

from conftest import enroll

from idlemesh_coord.store import iso, now

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from export_dataset import export  # noqa: E402

CONSENT = {"idle_data": True, "diagnostics": True, "policy_version": "v0", "recorded_at": "2026-11-19T00:00:00Z"}


def _rows(app, gid, a, b):
    with app.state.store.tx() as c:
        for i, (kind, outcome, wait, streamed) in enumerate([("lost", "moved", 120.0, 14), ("lost", "moved", 300.0, 0),
                                                             ("lost", "gave_up", 5000.0, 9), ("handoff", "moved", 80.0, 30)]):
            c.execute("INSERT INTO recoveries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (f"req_{i}", 1, iso(now()), gid, kind, "test", "m", "dep_a", "dep_b" if outcome == "moved" else None,
                       json.dumps([a]), json.dumps([b]) if outcome == "moved" else None, wait, streamed, outcome))
        for kind in ("lost", "yield", "yield", "cap_kill"):
            c.execute("INSERT INTO departures (ts, group_id, deployment_id, model, route, kind, reason, nodes, served_s,"
                      " running, yield_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (iso(now()), gid, "dep_a", "m", "replica", kind, "test", json.dumps([a]), 60.0, 0,
                       900.0 if kind == "yield" else None))


def test_recovery_and_departure_metrics(client, group, app):
    alice, gid = group["alice"], group["group"]["group_id"]
    a = enroll(client, alice, "Lab A", 8, 8, 50, 2)
    b = enroll(client, alice, "Lab B", 8, 8, 50, 2)
    _rows(app, gid, a["device_id"], b["device_id"])
    summary = {r["kind"]: r for r in alice.get("/api/v1/metrics/recovery-summary").json()}
    lost = summary["lost"]
    assert (lost["moves"], lost["moved"], lost["gave_up"], lost["lost_tokens"], lost["reruns"]) == (3, 2, 1, 9, 1)
    assert (lost["wait_ms_p50"], lost["wait_ms_p95"]) == (120.0, 300.0)
    assert summary["handoff"]["moved"] == 1
    deps = alice.get("/api/v1/metrics/departures").json()
    assert {r["kind"]: r["count"] for r in deps} == {"lost": 1, "yield": 2, "cap_kill": 1}
    newest = alice.get("/api/v1/metrics/recoveries?limit=10").json()
    assert len(newest) == 4 and {r["from"] for r in newest} == {"Lab A"}
    assert group["bob"].get("/api/v1/metrics/recoveries").status_code == 403


def test_the_export_keeps_only_rows_whose_nodes_all_consented(client, group, app, tmp_path):
    alice, gid = group["alice"], group["group"]["group_id"]
    a = enroll(client, alice, "Lab A", 8, 8, 50, 2)
    b = enroll(client, alice, "Lab B", 8, 8, 50, 2)
    for d, consent in ((a, CONSENT), (b, {**CONSENT, "diagnostics": False})):
        client.post(f"/api/v1/devices/{d['device_id']}/heartbeat", json={"capabilities": d["capabilities"],
                                                                         "consent": consent},
                    headers={"Authorization": f"Bearer {d['device_token']}"})
    _rows(app, gid, a["device_id"], b["device_id"])
    m = export(Path(app.state.settings.db_path), tmp_path / "out", seed="s")
    rec = list(csv.DictReader(open(tmp_path / "out" / "recoveries.csv", encoding="utf-8")))
    # Moves to Lab B are left out (its owner gave no diagnostics consent); the move that gave up names only Lab A.
    assert len(rec) == 1 and rec[0]["outcome"] == "gave_up" and rec[0]["from_nodes"].startswith("node_")
    assert a["device_id"] not in open(tmp_path / "out" / "recoveries.csv", encoding="utf-8").read()
    dep = list(csv.DictReader(open(tmp_path / "out" / "departures.csv", encoding="utf-8")))
    assert len(dep) == 4 and {r["kind"] for r in dep} == {"lost", "yield", "cap_kill"}
    assert m["files"]["recoveries.csv"]["rows"] == 1 and "request_id" not in rec[0]
