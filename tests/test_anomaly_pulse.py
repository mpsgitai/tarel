"""Tests for the opt-in pulse page: sketches.sqlite reader, API routes and the /pulse route."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from tarel.anomaly_history import (
    PULSE_CONTRACT_VERSION,
    parse_pulse_days,
    pulse_object,
    pulse_overview,
)
from tarel.anomaly_signals import (
    ANOMALY_SIGNALS_CONTRACT_VERSION,
    AnomalySignalsError,
    load_anomaly_signals_for_graphs,
)
from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.graph.revision import graph_revision, physical_graph_revision
from tarel.runtime import TarelRuntime
from tarel.ui.backend import TarelUIBackend
from tarel.ui.contracts import UIConfig

# The store schema exactly as TAREL Anomaly writes it (tarel_anomaly/store.py).
_SKETCH_SCHEMA = """
CREATE TABLE runs (run_id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, graph_name TEXT NOT NULL,
    graph_revision TEXT NOT NULL, physical_revision TEXT NOT NULL);
CREATE TABLE observations (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
    observed_at TEXT NOT NULL, bucket_date TEXT, graph_name TEXT NOT NULL, object_id TEXT NOT NULL,
    field_name TEXT, upstream_object_id TEXT, metric TEXT NOT NULL, value REAL,
    distribution_json TEXT, origin TEXT NOT NULL, is_estimate INTEGER NOT NULL DEFAULT 0);
CREATE TABLE ignored_windows (id INTEGER PRIMARY KEY AUTOINCREMENT, object_id TEXT NOT NULL,
    metric TEXT, bucket_date TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL);
"""
ORDERS = "table:main.orders"
LINES = "table:main.order_lines"
SECRET = "table:main.payroll"


def _graph() -> GraphDocument:
    def table(name: str) -> GraphNode:
        return GraphNode(id=f"table:main.{name}", type="table", label=f"main.{name}",
                         metadata={"namespace": "main", "name": name})

    return GraphDocument(name="retail", source_type="sqlite", connector="sqlite",
                         catalog="retail", dialect="sqlite",
                         nodes=(table("orders"), table("order_lines"), table("payroll")),
                         edges=())


def _write_store(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(_SKETCH_SCHEMA)
        db.executemany("INSERT INTO runs VALUES (?, ?, 'retail', ?, ?)", [
            ("r1", "2026-11-20T23:00:00+00:00", "g1", "p1"),
            ("r2", "2026-11-21T23:00:00+00:00", "g2", "p2"),
        ])

        def obs(run: str, bucket: str | None, obj: str, metric: str, value: float | None,
                field: str | None = None, upstream: str | None = None,
                dist: dict[str, float] | None = None, origin: str = "window_query") -> None:
            db.execute(
                "INSERT INTO observations (run_id, observed_at, bucket_date, graph_name, "
                "object_id, field_name, upstream_object_id, metric, value, distribution_json, "
                "origin, is_estimate) VALUES (?, '2026-11-21T23:00:00+00:00', ?, 'retail', ?, ?, "
                "?, ?, ?, ?, ?, 0)",
                (run, bucket, obj, field, upstream, metric, value,
                 json.dumps(dist) if dist else None, origin),
            )

        for day, rows in (("2026-11-18", 100), ("2026-11-19", 104), ("2026-11-20", 98)):
            obs("r1", day, ORDERS, "rows", rows)
            obs("r1", day, ORDERS, "null_rate", 0.0, field="status")
            obs("r1", day, ORDERS, "p50", 40.0, field="amount")
            obs("r1", day, ORDERS, "category_dist", None, field="status",
                dist={"OK": 0.9, "FAILED": 0.1})
            obs("r1", day, LINES, "lineage_ratio", 1.0, upstream=ORDERS, origin="derived")
            obs("r1", day, SECRET, "rows", 7)
        obs("r2", "2026-11-20", ORDERS, "rows", 80)  # a later run rewrites a past bucket
        obs("r2", "2026-11-21", ORDERS, "rows", 60)
        obs("r2", None, ORDERS, "rows", 362)  # table-level snapshot
        db.execute("INSERT INTO ignored_windows (object_id, metric, bucket_date, reason, "
                   "created_at) VALUES (?, NULL, '2026-11-19', 'campaign', 'now')", (ORDERS,))


def _sidecar(graph: GraphDocument) -> dict[str, object]:
    return {
        "contract_version": ANOMALY_SIGNALS_CONTRACT_VERSION,
        "graph": graph.name,
        "graph_revision": graph_revision(graph),
        "physical_revision": physical_graph_revision(graph),
        "observed_at": "2026-11-21T23:00:00+00:00",
        "objects": {
            ORDERS: {
                "observed_rows": 362, "state": "anomalous", "origin": "window_query",
                "delta_7d_pct": -20.0, "sparkline_14d": [100, 104, 80, 60],
                "expected_range": [90, 110], "schema_change_report": None,
                "active_findings": [{
                    "finding_id": "f1", "category": "volume_shift", "rule": "drop",
                    "field": None, "summary": "orders dropped", "evidence_sql": "SELECT 1",
                    "distribution_comparison": None, "downstream_affected": [],
                }],
            },
        },
        "edge_shifts": [],
    }


def _scope() -> dict[tuple[str, str], dict[str, object]]:
    return {("retail", oid): {"id": f"retail::{oid}", "label": oid, "type": "table"}
            for oid in (ORDERS, LINES)}


class PulseReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.anomaly_dir = Path(self.tmp.name)
        self.graph = _graph()
        (self.anomaly_dir / "retail.signals.json").write_text(json.dumps(_sidecar(self.graph)))
        self.signals = load_anomaly_signals_for_graphs((self.graph,), anomaly_dir=self.anomaly_dir)

    def test_days_parsing(self) -> None:
        self.assertEqual(parse_pulse_days(None), 90)
        self.assertIsNone(parse_pulse_days("all"))
        self.assertEqual(parse_pulse_days("14"), 14)
        for raw in ("0", "x", "99999"):
            with self.assertRaises(AnomalySignalsError):
                parse_pulse_days(raw)

    def test_overview_reads_latest_bucket_values_only_in_scope_and_read_only(self) -> None:
        store = self.anomaly_dir / "sketches.sqlite"
        _write_store(store)
        before = hashlib.sha256(store.read_bytes()).hexdigest()
        payload = pulse_overview(self.anomaly_dir, _scope(), self.signals, days=None)
        self.assertEqual(hashlib.sha256(store.read_bytes()).hexdigest(), before)
        self.assertEqual(payload["contract_version"], PULSE_CONTRACT_VERSION)
        self.assertEqual(payload["source"], "sketches")
        by_id = {item["object_id"]: item for item in payload["objects"]}
        self.assertNotIn(SECRET, by_id, "objects outside the browser scope never leave the store")
        orders = by_id[ORDERS]
        self.assertEqual(orders["points"], [["2026-11-18", 100.0], ["2026-11-19", 104.0],
                                            ["2026-11-20", 80.0], ["2026-11-21", 60.0]])
        self.assertEqual(orders["snapshots"][0][1], 362.0)
        self.assertEqual((orders["state"], orders["finding_count"]), ("anomalous", 1))
        self.assertGreaterEqual(orders["metrics_tracked"], 4)

    def test_window_limits_buckets(self) -> None:
        _write_store(self.anomaly_dir / "sketches.sqlite")
        payload = pulse_overview(self.anomaly_dir, _scope(), self.signals, days=2)
        self.assertEqual(payload["window"], {"days": 2, "from": "2026-11-20", "to": "2026-11-21"})
        orders = next(item for item in payload["objects"] if item["object_id"] == ORDERS)
        self.assertEqual([point[0] for point in orders["points"]], ["2026-11-20", "2026-11-21"])

    def test_object_detail_aligns_every_metric(self) -> None:
        _write_store(self.anomaly_dir / "sketches.sqlite")
        orders = pulse_object(self.anomaly_dir, ("retail", ORDERS), _scope(), self.signals,
                              days=None)
        self.assertEqual(len(orders["rows"]), 4)
        self.assertEqual(orders["fields"][0]["field"], "amount")
        self.assertEqual(orders["categories"][0]["points"][0][1], {"OK": 0.9, "FAILED": 0.1})
        self.assertEqual(orders["ignored"], [{"bucket_date": "2026-11-19", "metric": None,
                                              "reason": "campaign"}])
        self.assertEqual(orders["schema_changes"][0]["before"], "p1")
        self.assertEqual(orders["findings"][0]["finding_id"], "f1")
        lines = pulse_object(self.anomaly_dir, ("retail", LINES), _scope(), self.signals,
                             days=None)
        self.assertEqual(lines["lineage"][0]["upstream_object_id"], ORDERS)

    def test_annotation_only_revision_change_is_not_a_schema_change(self) -> None:
        store = self.anomaly_dir / "sketches.sqlite"
        _write_store(store)
        with closing(sqlite3.connect(store)) as db, db:
            # graph_revision moves (annotation edit), physical_revision stays p2.
            db.execute("INSERT INTO runs VALUES ('r3', '2026-11-22T23:00:00+00:00', 'retail', "
                       "'g3', 'p2')")
        orders = pulse_object(self.anomaly_dir, ("retail", ORDERS), _scope(), self.signals,
                              days=None)
        self.assertEqual([(c["before"], c["after"]) for c in orders["schema_changes"]],
                         [("p1", "p2")])

    def test_snapshots_follow_the_window(self) -> None:
        store = self.anomaly_dir / "sketches.sqlite"
        _write_store(store)
        with closing(sqlite3.connect(store)) as db, db:
            db.execute(
                "INSERT INTO observations (run_id, observed_at, bucket_date, graph_name, "
                "object_id, metric, value, origin, is_estimate) VALUES ('r1', "
                "'2026-10-01T23:00:00+00:00', NULL, 'retail', ?, 'rows', 300, 'window_query', 0)",
                (ORDERS,),
            )
        recent = pulse_object(self.anomaly_dir, ("retail", ORDERS), _scope(), self.signals,
                              days=7)
        self.assertEqual([row[1] for row in recent["snapshots"]], [362.0])
        everything = pulse_object(self.anomaly_dir, ("retail", ORDERS), _scope(), self.signals,
                                  days=None)
        self.assertEqual([row[1] for row in everything["snapshots"]], [300.0, 362.0])

    def test_window_reaches_a_newer_snapshot_than_the_last_bucket(self) -> None:
        store = self.anomaly_dir / "sketches.sqlite"
        _write_store(store)
        with closing(sqlite3.connect(store)) as db, db:
            db.execute(
                "INSERT INTO observations (run_id, observed_at, bucket_date, graph_name, "
                "object_id, metric, value, origin, is_estimate) VALUES ('r2', "
                "'2026-11-28T08:00:00+00:00', NULL, 'retail', ?, 'rows', 50, 'window_query', 0)",
                (LINES,),
            )
        payload = pulse_overview(self.anomaly_dir, _scope(), self.signals, days=7)
        self.assertEqual(payload["window"]["to"], "2026-11-28")
        lines = next(item for item in payload["objects"] if item["object_id"] == LINES)
        self.assertEqual(lines["snapshots"][-1][1], 50.0)

    def test_truncation_keeps_the_newest_buckets(self) -> None:
        from unittest.mock import patch

        _write_store(self.anomaly_dir / "sketches.sqlite")
        with patch("tarel.anomaly_history.MAX_PULSE_ROWS", 2):
            payload = pulse_overview(self.anomaly_dir, _scope(), self.signals, days=None)
        self.assertTrue(payload["truncated"])
        orders = next(item for item in payload["objects"] if item["object_id"] == ORDERS)
        # The two newest stored buckets survive; the oldest days are dropped.
        self.assertEqual([point[0] for point in orders["points"]], ["2026-11-20", "2026-11-21"])

    def test_scope_applies_before_the_cap(self) -> None:
        from unittest.mock import patch

        store = self.anomaly_dir / "sketches.sqlite"
        _write_store(store)
        with closing(sqlite3.connect(store)) as db, db:
            # Many newer buckets for an out-of-scope object must not crowd out in-scope ones.
            db.executemany(
                "INSERT INTO observations (run_id, observed_at, bucket_date, graph_name, "
                "object_id, metric, value, origin, is_estimate) VALUES ('r2', "
                "'2026-11-21T23:00:00+00:00', ?, 'retail', ?, 'rows', 1, 'window_query', 0)",
                [(f"2026-11-{day:02d}", SECRET) for day in range(22, 30)],
            )
        with patch("tarel.anomaly_history.MAX_PULSE_ROWS", 4):
            payload = pulse_overview(self.anomaly_dir, _scope(), self.signals, days=None)
        self.assertFalse(payload["truncated"])
        orders = next(item for item in payload["objects"] if item["object_id"] == ORDERS)
        self.assertEqual(len(orders["points"]), 4)

    def test_falls_back_to_sidecar_sparkline_without_store(self) -> None:
        payload = pulse_overview(self.anomaly_dir, _scope(), self.signals, days=90)
        self.assertEqual(payload["source"], "signals")
        orders = payload["objects"][0]
        self.assertEqual(orders["points"][-1], ["2026-11-21", 60.0])
        self.assertEqual(len(orders["points"]), 4)

    def test_rejects_store_without_expected_schema(self) -> None:
        with closing(sqlite3.connect(self.anomaly_dir / "sketches.sqlite")) as db, db:
            db.execute("CREATE TABLE runs (run_id TEXT)")
        with self.assertRaises(AnomalySignalsError) as caught:
            pulse_overview(self.anomaly_dir, _scope(), self.signals, days=None)
        self.assertEqual(caught.exception.code, "unsupported_anomaly_sketches")


class PulseRouteTests(unittest.TestCase):
    def backend(self, *, anomaly: bool) -> TarelUIBackend:
        return TarelUIBackend(UIConfig(graph="retail", anomaly=anomaly), runtime=self.runtime)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime = TarelRuntime.local(Path(self.tmp.name) / ".tarel")
        graph = _graph()
        self.runtime.graph_store().save(graph)
        anomaly_dir = self.runtime.root / "anomaly"
        anomaly_dir.mkdir(parents=True)
        (anomaly_dir / "retail.signals.json").write_text(json.dumps(_sidecar(graph)))
        _write_store(anomaly_dir / "sketches.sqlite")

    def test_api_absent_without_flag_and_scoped_with_flag(self) -> None:
        from tarel.ui.contracts import UIFailure

        with self.assertRaises(UIFailure) as caught:
            self.backend(anomaly=False).read("/api/anomaly/pulse", {})
        self.assertEqual(caught.exception.status, 404)
        backend = self.backend(anomaly=True)
        overview = backend.read("/api/anomaly/pulse", {"days": ["all"]})
        self.assertIn(ORDERS, {item["object_id"] for item in overview["objects"]})
        detail = backend.read("/api/anomaly/pulse/object",
                              {"graph": ["retail"], "object_id": [ORDERS], "days": ["all"]})
        self.assertEqual(len(detail["rows"]), 4)
        with self.assertRaises(UIFailure) as caught:
            backend.read("/api/anomaly/pulse/object",
                         {"graph": ["other"], "object_id": [ORDERS]})
        self.assertEqual(caught.exception.status, 404)

    def test_pulse_page_is_served_only_in_an_anomaly_session(self) -> None:
        from tarel.ui.server import _Server

        for anomaly, expected in ((False, 404), (True, 200)):
            server = _Server(("127.0.0.1", 0), self.backend(anomaly=anomaly), "pulse-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for route in ("/pulse", "/pulse.js", "/pulse.css"):
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    connection.request("GET", route, headers={
                        "Host": f"127.0.0.1:{server.server_port}"})
                    response = connection.getresponse()
                    body = response.read()
                    connection.close()
                    with self.subTest(anomaly=anomaly, route=route):
                        self.assertEqual(response.status, expected)
                        if expected == 200 and route == "/pulse":
                            self.assertIn(b'content="pulse-token"', body)
                            self.assertIn("style-src 'self'",
                                          response.getheader("Content-Security-Policy"))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
