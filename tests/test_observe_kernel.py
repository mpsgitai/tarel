"""Tests for Slice 1: integrated core observe kernel, policy, TimeAxis, and built-in connectors."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, timedelta
from pathlib import Path

from tarel.anomaly_signals import load_anomaly_signals_file
from tarel.cli import main as cli_main
from tarel.connectors.observe_contracts import ObserveMetadataRequest, ObserveObjectRef
from tarel.connectors.sqlserver.observe import (
    build_tsql_bucket_expr,
    build_tsql_range_predicate,
    parse_sqlserver_metadata_rows,
)
from tarel.graph.revision import physical_graph_revision
from tarel.sdk import Tarel


def _make_sales_db(db_path: Path, *, days: int = 12, start: date = date(2026, 12, 1)) -> None:
    """Create a SQLite DB with YYYYMMDD integer date key, ISO text ts, small cohort, and a view."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE fact_orders (
                order_id INTEGER PRIMARY KEY,
                invoice_date_key INTEGER NOT NULL,
                status TEXT NOT NULL,
                net_amount REAL NOT NULL
            );
            CREATE TABLE event_log (
                event_id INTEGER PRIMARY KEY,
                event_time TEXT NOT NULL,
                category TEXT NOT NULL,
                amount REAL NOT NULL
            );
            CREATE TABLE dim_store (
                store_id INTEGER PRIMARY KEY,
                store_name TEXT NOT NULL
            );
            CREATE VIEW v_daily_sales AS
                SELECT invoice_date_key, COUNT(*) AS cnt, SUM(net_amount) AS total_net
                FROM fact_orders GROUP BY invoice_date_key;
            """
        )
        conn.executemany(
            "INSERT INTO dim_store VALUES (?, ?)",
            [(1, "Vienna"), (2, "Graz"), (3, "Linz")],
        )
        oid = 1
        eid = 1
        for offset in range(days):
            d = start + timedelta(days=offset)
            d_key = d.year * 10_000 + d.month * 100 + d.day
            # Last day gets a sharp TVD distribution shift on status (FAILED jumps 5% -> 45%)
            is_last = offset == days - 1
            for i in range(20):
                status = "FAILED" if (is_last and i < 9) or (not is_last and i == 0) else "OK"
                conn.execute(
                    "INSERT INTO fact_orders VALUES (?, ?, ?, ?)",
                    (oid, d_key, status, 100.0 + (i % 5) * 10.0),
                )
                oid += 1
            # Small cohort on event_log (3 rows/day < min_cohort_size=10)
            for i in range(3):
                conn.execute(
                    "INSERT INTO event_log VALUES (?, ?, ?, ?)",
                    (eid, f"{d.isoformat()}T09:0{i}:00Z", "CLICK", 50.0),
                )
                eid += 1
        conn.commit()


def _configure_sqlite_source(
    client: Tarel,
    *,
    source_name: str,
    graph_name: str,
    db_path: Path,
    permissions: tuple[str, ...],
) -> None:
    cfg_rel = f"configs/{source_name}.toml"
    cfg_path = client.root / cfg_rel
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        f'[sqlite]\nurl = "sqlite:///{db_path.resolve().as_posix()}"\n',
        encoding="utf-8",
    )
    client.source.configure(
        source_name,
        connector="sqlite",
        config_reference=f"state:{cfg_rel}",
        namespace="main",
        enrichment_permissions=permissions,
    )
    client.source.build_graph(source_name, graph_name)


class ObserveKernelTests(unittest.TestCase):
    def test_honest_coverage_time_axis_change_gate_tvd_and_k_cohort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            sales_db = root / "sales.sqlite"
            hr_db = root / "hr.sqlite"
            _make_sales_db(sales_db)
            _make_sales_db(hr_db, days=2)

            client = Tarel(state_root)
            _configure_sqlite_source(
                client,
                source_name="sales_src",
                graph_name="sales",
                db_path=sales_db,
                permissions=("aggregates", "small_domains"),
            )
            # Restricted HR source: NO aggregates and NO metadata_stats -> blind: permission_denied
            _configure_sqlite_source(
                client,
                source_name="hr_src",
                graph_name="hr",
                db_path=hr_db,
                permissions=(),
            )

            # Set annotation-driven observe policy:
            # fact_orders -> standard (YYYYMMDD int key auto-resolved!), event_log -> standard
            sales_doc = client.graph.load("sales")
            by_label = {n.label: n.id for n in sales_doc.nodes if n.type in {"table", "view"}}
            client.observe.set_policy("sales", by_label["main.fact_orders"], level="standard")
            client.observe.set_policy("sales", by_label["main.event_log"], level="standard")
            # dim_store stays default pulse; v_daily_sales stays virtual_view_uncounted

            # Run 1 across both graphs
            run1 = client.observe.run(
                graphs=("sales", "hr"),
                lookback_days=12,
                as_of="2026-12-12",
            )
            self.assertEqual(run1.coverage.total, 8)
            # HR has 4 objects -> all 4 blind: permission_denied
            self.assertEqual(run1.coverage.blind, 4)
            self.assertEqual(run1.coverage.blind_reasons.get("permission_denied"), 4)
            # v_daily_sales in sales -> degraded: virtual_view_uncounted (never auto-COUNT(*))
            self.assertEqual(run1.coverage.degraded, 1)
            self.assertEqual(run1.coverage.degraded_reasons.get("virtual_view_uncounted"), 1)
            # fact_orders, event_log, dim_store -> observed (3)
            self.assertEqual(run1.coverage.observed, 3)

            entries_by_label = {
                (e.graph, e.label): e for e in run1.entries
            }
            fact_entry = entries_by_label[("sales", "main.fact_orders")]
            self.assertEqual(fact_entry.time_axis, "invoice_date_key")
            self.assertEqual(fact_entry.time_encoding, "yyyymmdd_int")
            self.assertEqual(fact_entry.depth, "L2")

            ev_entry = entries_by_label[("sales", "main.event_log")]
            self.assertEqual(ev_entry.time_axis, "event_time")
            self.assertEqual(ev_entry.time_encoding, "iso8601_text")

            # Verify k-cohort suppression: event_log has 3 rows/day (<10) -> no sum/quantiles.
            with closing(sqlite3.connect(state_root / "anomaly" / "sketches.sqlite")) as conn:
                ev_sums = conn.execute(
                    "SELECT COUNT(*) FROM observations "
                    "WHERE object_id = ? AND metric IN ('sum', 'p50', 'category_dist')",
                    (by_label["main.event_log"],),
                ).fetchone()[0]
                self.assertEqual(ev_sums, 0)
                fact_p50 = conn.execute(
                    "SELECT COUNT(*) FROM observations "
                    "WHERE object_id = ? AND metric = 'p50'",
                    (by_label["main.fact_orders"],),
                ).fetchone()[0]
                self.assertGreaterEqual(fact_p50, 10)

            # Verify TVD distribution shift fired on fact_orders.status on 2026-12-12
            digest = client.observe.digest(graphs=("sales", "hr"), as_of="2026-12-12")
            self.assertEqual(len(digest.anomalies), 1)
            self.assertEqual(digest.anomalies[0].category, "distribution_shift")
            self.assertEqual(digest.anomalies[0].rule, "tvd_shift")
            self.assertEqual(digest.anomalies[0].field, "status")

            # Verify sidecar v0.2 loads cleanly via anomaly_signals reader
            sidecar_path = state_root / "anomaly" / "sales.signals.json"
            loaded = load_anomaly_signals_file(
                sidecar_path,
                expected_graph="sales",
                current_physical_revision=physical_graph_revision(sales_doc),
            )
            self.assertFalse(loaded.stale)
            self.assertIsNotNone(loaded.coverage)
            self.assertEqual(loaded.objects[by_label["main.fact_orders"]].depth, "L2")
            self.assertEqual(
                loaded.objects[by_label["main.v_daily_sales"]].coverage_reason,
                "virtual_view_uncounted",
            )

            # Run 2 without modifying sales.sqlite -> Change-Gate MUST skip Stage 2!
            run2 = client.observe.run(
                graphs=("sales",),
                lookback_days=7,
                as_of="2026-12-12",
            )
            self.assertEqual(run2.cost.stage2_objects, 0)
            self.assertEqual(run2.cost.stage2_skipped_unchanged, 2)

            # CLI parity check: `tarel observe digest --format json` returns exit code 6 on anomaly
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "observe",
                        "digest",
                        "--state-root",
                        str(state_root),
                        "--graph",
                        "sales",
                        "--as-of",
                        "2026-12-12",
                        "--format",
                        "json",
                    ]
                )
            self.assertEqual(rc, 6)
            cli_payload = json.loads(buf.getvalue())
            self.assertEqual(cli_payload["coverage"]["observed"], 3)
            self.assertEqual(cli_payload["anomalies"][0]["rule"], "tvd_shift")

            # Metadata-only permission lets HR opt into L0 pulse without aggregates!
            from dataclasses import replace as dc_replace

            hr_profile = client.source.load("hr_src")
            client.runtime.source_store().save(
                dc_replace(hr_profile, enrichment_permissions=("metadata_stats",))
            )
            # Without sqlite_stat1, metadata-only NEVER runs COUNT(*) -> honest no_catalog_stats
            run_hr_no_stats = client.observe.run(graphs=("hr",), as_of="2026-12-12")
            self.assertEqual(run_hr_no_stats.coverage.blind, 0)
            self.assertEqual(run_hr_no_stats.coverage.degraded_reasons.get("no_catalog_stats"), 3)
            self.assertEqual(
                run_hr_no_stats.coverage.degraded_reasons.get("virtual_view_uncounted"), 1
            )

            # Once ANALYZE populates sqlite_stat1, metadata-only observes all 3 tables with 0 scans!
            with closing(sqlite3.connect(hr_db)) as conn:
                conn.execute("ANALYZE")
                conn.commit()
            run_hr = client.observe.run(graphs=("hr",), as_of="2026-12-12")
            self.assertEqual(run_hr.coverage.blind, 0)
            self.assertEqual(run_hr.coverage.observed, 3)  # 3 tables at L0 pulse via sqlite_stat1!
            self.assertEqual(run_hr.coverage.degraded, 1)  # 1 virtual view

    def test_sqlserver_stage1_parser_and_sargable_predicates(self) -> None:
        req = ObserveMetadataRequest(
            url="mssql+pymssql://localhost/TestDB",
            database="TestDB",
            objects=(
                ObserveObjectRef("dbo", "FactSales", "table"),
                ObserveObjectRef("dbo", "vw_SalesSummary", "view"),
            ),
        )
        snaps = parse_sqlserver_metadata_rows(
            [
                {
                    "namespace_name": "dbo",
                    "object_name": "FactSales",
                    "object_kind": "table",
                    "row_count": 142_100,
                    "mod_counter": 950,
                    "stats_updated_at": "2026-12-12T06:00:00Z",
                    "last_user_update": "2026-12-12T06:15:00Z",
                },
                {
                    "namespace_name": "dbo",
                    "object_name": "vw_SalesSummary",
                    "object_kind": "view",
                    "row_count": None,
                    "mod_counter": None,
                    "stats_updated_at": None,
                    "last_user_update": None,
                },
            ],
            req,
        )
        self.assertEqual(snaps[0].row_count, 142_100)
        self.assertTrue(snaps[0].is_estimate)
        self.assertIn("142100:950:", snaps[0].version_token or "")
        self.assertIsNone(snaps[1].row_count)
        self.assertEqual(snaps[1].note, "virtual_view")

        sql, params = build_tsql_range_predicate(
            "[invoice_date_key]", "yyyymmdd_int", date(2026, 12, 1), date(2026, 12, 7)
        )
        self.assertEqual(sql, "[invoice_date_key] >= %s AND [invoice_date_key] <= %s")
        self.assertEqual(params, (20261201, 20261207))
        self.assertIn("TRY_CONVERT", build_tsql_bucket_expr("[invoice_date_key]", "yyyymmdd_int"))


if __name__ == "__main__":
    unittest.main()
