"""Tests for Observe SDK hardening: WAL change-gate, active-day ignore, compact bounds."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, timedelta
from pathlib import Path

from tarel.cli import main as cli_main
from tarel.mcp import McpServerConfig, TarelMcpDispatcher
from tarel.sdk import Tarel


def _build_wal_sqlite_estate(root: Path, *, table_count: int = 1) -> tuple[Path, Path, str]:
    state_root = root / ".tarel"
    db_path = root / "wal_retail.sqlite"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            """
            CREATE TABLE fact_orders (
                order_id INTEGER PRIMARY KEY,
                invoice_date_key INTEGER NOT NULL,
                net_amount REAL NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE mart_monthly (
                month_key TEXT NOT NULL,
                net_amount REAL NOT NULL
            );
            """
        )
        for idx in range(1, table_count):
            conn.execute(
                f"CREATE TABLE dim_extra_{idx:03d} (id INTEGER PRIMARY KEY, label TEXT)"
            )
            conn.execute(f"INSERT INTO dim_extra_{idx:03d} VALUES (1, 'ok')")
        start = date(2026, 12, 1)
        oid = 1
        total_net = 0.0
        for offset in range(10):
            d = start + timedelta(days=offset)
            dk = d.year * 10_000 + d.month * 100 + d.day
            # Inject a strong spike on day 10 (2026-12-10)
            rows_today = 80 if offset == 9 else 10
            for _ in range(rows_today):
                conn.execute("INSERT INTO fact_orders VALUES (?, ?, ?)", (oid, dk, 10.0))
                total_net += 10.0
                oid += 1
        # Intentional 15% silent join loss in mart_monthly
        loss_net = round(total_net * 0.85, 2)
        conn.execute("INSERT INTO mart_monthly VALUES ('2026-12', ?)", (loss_net,))
        conn.commit()

    client = Tarel(state_root)
    cfg = state_root / "configs" / "wal.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        f'[sqlite]\nurl = "sqlite:///{db_path.resolve().as_posix()}"\n', encoding="utf-8"
    )
    client.source.configure(
        "wal_src",
        connector="sqlite",
        config_reference="state:configs/wal.toml",
        namespace="main",
        enrichment_permissions=("aggregates", "small_domains"),
    )
    client.source.build_graph("wal_src", "wal_retail")
    return state_root, db_path, "wal_retail"


class ObserveSdkHardeningTests(unittest.TestCase):
    def test_sqlite_wal_readonly_run_preserves_change_gate_and_detects_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root, db_path, graph_name = _build_wal_sqlite_estate(Path(tmp))
            client = Tarel(state_root)
            doc = client.graph.load(graph_name)
            fact_id = next(n.id for n in doc.nodes if n.label == "main.fact_orders")
            client.observe.set_policy(graph_name, fact_id, level="standard")

            # Keep a reader open so -wal and -shm files definitely exist on disk
            with closing(sqlite3.connect(db_path)) as hold_conn:
                hold_conn.execute("SELECT COUNT(*) FROM fact_orders").fetchone()

                run1 = client.observe.run(
                    graphs=(graph_name,), as_of="2026-12-10", lookback_days=10
                )
                self.assertEqual(run1.cost.stage2_objects, 1)
                self.assertEqual(run1.cost.stage2_skipped_unchanged, 0)

                # Run 2 with NO database changes: must hit 100% WAL change-gate skip
                run2 = client.observe.run(
                    graphs=(graph_name,), as_of="2026-12-10", lookback_days=10
                )
                self.assertEqual(run2.cost.stage2_objects, 0)
                self.assertEqual(run2.cost.stage2_skipped_unchanged, 1)

                # Now commit an actual WAL write -> must break token and re-run Stage 2
                hold_conn.execute("INSERT INTO fact_orders VALUES (9999, 20261210, 50.0)")
                hold_conn.commit()

                run3 = client.observe.run(
                    graphs=(graph_name,), as_of="2026-12-10", lookback_days=10
                )
                self.assertEqual(run3.cost.stage2_objects, 1)
                self.assertEqual(run3.cost.stage2_skipped_unchanged, 0)

    def test_ignore_suppresses_active_day_alerts_and_unignore_restores_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root, _, graph_name = _build_wal_sqlite_estate(Path(tmp))
            client = Tarel(state_root)
            doc = client.graph.load(graph_name)
            fact_id = next(n.id for n in doc.nodes if n.label == "main.fact_orders")
            mart_id = next(n.id for n in doc.nodes if n.label == "main.mart_monthly")
            client.observe.set_policy(graph_name, fact_id, level="standard")
            client.observe.set_policy(graph_name, mart_id, level="deep")
            client.observe.add_conservation(
                graph_name,
                mart_id,
                upstream_object_id=fact_id,
                upstream_field="net_amount",
                downstream_field="net_amount",
                grain="total",
                mode="exact",
                tolerance=0.001,
            )
            client.observe.run(graphs=(graph_name,), as_of="2026-12-10", lookback_days=10)

            d_before = client.observe.digest(graphs=(graph_name,), as_of="2026-12-10")
            anomalous_ids = {f.object_id for f in d_before.anomalies}
            self.assertIn(fact_id, anomalous_ids)
            self.assertIn(mart_id, anomalous_ids)
            self.assertEqual(d_before.suppressed_findings, 0)

            # Suppress fact_id by wildcard and mart_id by stored metric="mass_ratio"
            client.observe.ignore(
                object_ids=(fact_id,),
                bucket_date="2026-12-10",
                reason="Known holiday promo",
            )
            client.observe.ignore(
                object_ids=(mart_id,),
                bucket_date="2026-12-10",
                metric="mass_ratio",
                reason="Calendar backfill pending",
            )
            ignores = client.observe.list_ignores(bucket_date="2026-12-10")
            self.assertEqual(len(ignores), 2)

            d_after = client.observe.digest(graphs=(graph_name,), as_of="2026-12-10")
            self.assertEqual(len(d_after.anomalies), 0)
            self.assertGreaterEqual(d_after.suppressed_findings, 2)

            # Unignore fact_id via SDK -> fact alert returns while mart stays suppressed
            removed = client.observe.unignore(object_id=fact_id, bucket_date="2026-12-10")
            self.assertEqual(removed["removed"], 1)
            d_restored = client.observe.digest(graphs=(graph_name,), as_of="2026-12-10")
            self.assertEqual({f.object_id for f in d_restored.anomalies}, {fact_id})
            self.assertGreaterEqual(d_restored.suppressed_findings, 1)

            # CLI ignores & unignore parity
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    ["observe", "ignores", "--state-root", str(state_root), "--format", "json"]
                )
            self.assertEqual(rc, 0)
            cli_ignores = json.loads(buf.getvalue())["ignores"]
            self.assertEqual(len(cli_ignores), 1)
            rem_id = cli_ignores[0]["id"]

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(
                    [
                        "observe",
                        "unignore",
                        "--state-root",
                        str(state_root),
                        "--id",
                        str(rem_id),
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(json.loads(buf2.getvalue())["removed"], 1)
            self.assertEqual(len(client.observe.list_ignores()), 0)

    def test_compact_and_bounded_digest_and_coverage_with_mcp_clamping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root, _, graph_name = _build_wal_sqlite_estate(Path(tmp), table_count=12)
            client = Tarel(state_root)
            doc = client.graph.load(graph_name)
            fact_id = next(n.id for n in doc.nodes if n.label == "main.fact_orders")
            client.observe.set_policy(graph_name, fact_id, level="standard")
            client.observe.run(graphs=(graph_name,), as_of="2026-12-10", lookback_days=10)

            full_digest = client.observe.digest(graphs=(graph_name,), as_of="2026-12-10")
            compact_digest = client.observe.digest(
                graphs=(graph_name,), as_of="2026-12-10", compact=True
            )
            self.assertEqual(len(compact_digest.anomalies), len(full_digest.anomalies))
            self.assertEqual(compact_digest.coverage.total, 13)
            self.assertEqual(len(compact_digest.pulse), 0)
            self.assertTrue(compact_digest.pulse_truncated)
            self.assertEqual(compact_digest.to_dict()["pulse"]["tables_total"], 13)

            capped_digest = client.observe.digest(
                graphs=(graph_name,), as_of="2026-12-10", compact=True, max_entries=3
            )
            self.assertEqual(len(capped_digest.pulse), 3)
            self.assertEqual(capped_digest.pulse[0].object_id, fact_id)

            cov_capped = client.observe.coverage(
                graphs=(graph_name,), compact=True, max_entries=4, status_filter="observed"
            )
            self.assertEqual(cov_capped.total_entries, 13)
            self.assertTrue(cov_capped.truncated)
            self.assertEqual(len(cov_capped.entries), 4)
            self.assertEqual(cov_capped.entries[0].object_id, fact_id)

            # MCP clamps huge max_entries and defaults to compact=True
            dispatcher = TarelMcpDispatcher(McpServerConfig(state_root=state_root))
            mcp_cov = dispatcher.observe(
                action="coverage", graph=graph_name, max_entries=5
            )
            self.assertEqual(len(mcp_cov["entries"]), 5)
            self.assertTrue(mcp_cov["truncated"])
            self.assertEqual(mcp_cov["total_entries"], 13)

    def test_get_policy_and_remove_conservation_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root, _, graph_name = _build_wal_sqlite_estate(Path(tmp))
            client = Tarel(state_root)
            doc = client.graph.load(graph_name)
            fact_id = next(n.id for n in doc.nodes if n.label == "main.fact_orders")
            mart_id = next(n.id for n in doc.nodes if n.label == "main.mart_monthly")

            client.observe.set_policy(graph_name, fact_id, level="deep", cadence="daily")
            client.observe.set_policy(graph_name, mart_id, level="deep", cadence="daily")
            client.observe.add_conservation(
                graph_name,
                mart_id,
                upstream_object_id=fact_id,
                upstream_field="net_amount",
                downstream_field="net_amount",
                grain="total",
                mode="exact",
                tolerance=0.001,
            )

            fact_pol = client.observe.get_policy(graph_name, fact_id)
            self.assertEqual(fact_pol["annotation_state"], "validated")
            self.assertEqual(fact_pol["resolved"]["effective_level"], "deep")  # type: ignore[index]
            self.assertEqual(fact_pol["resolved"]["depth"], "L3")  # type: ignore[index]
            self.assertEqual(fact_pol["resolved"]["time_axis"], "invoice_date_key")  # type: ignore[index]

            pol = client.observe.get_policy(graph_name, mart_id)
            self.assertEqual(pol["annotation_state"], "validated")
            self.assertEqual(pol["resolved"]["requested_level"], "deep")  # type: ignore[index]
            self.assertEqual(pol["resolved"]["effective_level"], "deep")  # type: ignore[index]
            self.assertEqual(pol["resolved"]["time_axis"], "month_key")  # type: ignore[index]
            self.assertEqual(len(pol["conservation"]), 1)  # type: ignore[arg-type]

            # CLI `tarel observe policy GRAPH OBJECT_ID` (read-only without flags)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "observe",
                        "policy",
                        graph_name,
                        fact_id,
                        "--state-root",
                        str(state_root),
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["resolved"]["depth"], "L3")

            # Run observe so conservation_results stores an active breach, then verify
            # remove_conservation retires the persisted breach immediately.
            client.observe.run(graphs=(graph_name,), as_of="2026-12-10", lookback_days=10)
            d_breach = client.observe.digest(graphs=(graph_name,), as_of="2026-12-10")
            self.assertIn(mart_id, {f.object_id for f in d_breach.anomalies})

            rem = client.observe.remove_conservation(
                graph_name,
                mart_id,
                upstream_object_id=fact_id,
                downstream_field="net_amount",
            )
            self.assertEqual(rem["removed"], 1)
            self.assertEqual(rem["remaining"], [])

            d_cleared = client.observe.digest(graphs=(graph_name,), as_of="2026-12-10")
            self.assertNotIn(mart_id, {f.object_id for f in d_cleared.anomalies})

            pol_after = client.observe.get_policy(graph_name, mart_id)
            self.assertEqual(pol_after["conservation"], [])


if __name__ == "__main__":
    unittest.main()
