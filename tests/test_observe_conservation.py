"""Tests for Slice 2: L3 Cross-Layer Measure Conservation & Key Referential Coverage."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from tarel.sdk import Tarel


def _build_bi_lab_join_loss_db(db_path: Path, *, fix_calendar: bool = False) -> None:
    """Reproduce the exact BI Lab silent join-loss incident.

    fact_sale: 174 rows across 3 months (YYYYMMDD invoice_date_key), total net_amount = 13,042.50.
    dim_calendar: missing 3 calendar dates (dropping 17 fact rows = 1,278.17 net) unless fixed.
    mart_sales_monthly: 73 aggregated monthly rows (grain change!), total = 11,764.33 when broken.
    """
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            PRAGMA foreign_keys = OFF;
            DROP TABLE IF EXISTS mart_sales_monthly;
            DROP TABLE IF EXISTS fact_sale;
            DROP TABLE IF EXISTS dim_calendar;

            CREATE TABLE dim_calendar (
                date_key INTEGER PRIMARY KEY,
                month_start TEXT NOT NULL
            );
            CREATE TABLE fact_sale (
                sale_id INTEGER PRIMARY KEY,
                invoice_date_key INTEGER NOT NULL REFERENCES dim_calendar(date_key),
                store_id INTEGER NOT NULL,
                net_amount REAL NOT NULL
            );
            CREATE TABLE mart_sales_monthly (
                mart_id INTEGER PRIMARY KEY AUTOINCREMENT,
                month_start TEXT NOT NULL,
                store_id INTEGER NOT NULL,
                total_net_amount REAL NOT NULL
            );
            """
        )
        start = date(2026, 9, 1)
        all_days = [start + timedelta(days=i) for i in range(90)]
        missing_dates = set() if fix_calendar else {all_days[80], all_days[81], all_days[82]}

        for d in all_days:
            if d in missing_dates:
                continue
            dk = d.year * 10_000 + d.month * 100 + d.day
            conn.execute(
                "INSERT INTO dim_calendar VALUES (?, ?)",
                (dk, f"{d.year:04d}-{d.month:02d}-01"),
            )

        # Insert 174 fact rows: 157 matched (sum=11,764.33) + 17 unmatched (sum=1,278.17)
        matched_days = [d for d in all_days if d not in missing_dates]
        missing_list = sorted(missing_dates) or [all_days[80], all_days[81], all_days[82]]
        sid = 1
        # 157 matched rows totalling exactly 11,764.33
        base_m = round(11_764.33 / 157, 2)
        rem_m = round(11_764.33 - base_m * 156, 2)
        for i in range(157):
            d = matched_days[i % len(matched_days)]
            dk = d.year * 10_000 + d.month * 100 + d.day
            amt = rem_m if i == 156 else base_m
            store_id = (i % 25) + 1
            conn.execute("INSERT INTO fact_sale VALUES (?, ?, ?, ?)", (sid, dk, store_id, amt))
            sid += 1

        # 17 orphan rows totalling exactly 1,278.17
        base_o = round(1_278.17 / 17, 2)
        rem_o = round(1_278.17 - base_o * 16, 2)
        for i in range(17):
            d = missing_list[i % len(missing_list)]
            dk = d.year * 10_000 + d.month * 100 + d.day
            amt = rem_o if i == 16 else base_o
            store_id = (i % 5) + 1
            conn.execute("INSERT INTO fact_sale VALUES (?, ?, ?, ?)", (sid, dk, store_id, amt))
            sid += 1

        # Build mart_sales_monthly via INNER JOIN (silently dropping unmatched calendar dates!)
        conn.execute(
            """
            INSERT INTO mart_sales_monthly (month_start, store_id, total_net_amount)
            SELECT c.month_start, f.store_id, ROUND(SUM(f.net_amount), 2)
            FROM fact_sale AS f
            INNER JOIN dim_calendar AS c ON f.invoice_date_key = c.date_key
            GROUP BY c.month_start, f.store_id
            """
        )
        conn.commit()


class ObserveConservationTests(unittest.TestCase):
    def test_catches_bi_lab_silent_join_loss_on_run_1_with_orphan_correlation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            db_path = root / "dwh.sqlite"
            _build_bi_lab_join_loss_db(db_path, fix_calendar=False)

            client = Tarel(state_root)
            cfg_path = state_root / "configs" / "dwh.toml"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                f'[sqlite]\nurl = "sqlite:///{db_path.resolve().as_posix()}"\n',
                encoding="utf-8",
            )
            client.source.configure(
                "dwh_src",
                connector="sqlite",
                config_reference="state:configs/dwh.toml",
                namespace="main",
                enrichment_permissions=("aggregates", "small_domains"),
            )
            client.source.build_graph("dwh_src", "dwh")

            doc = client.graph.load("dwh")
            by_label = {n.label: n.id for n in doc.nodes if n.type == "table"}
            fact_id = by_label["main.fact_sale"]
            mart_id = by_label["main.mart_sales_monthly"]

            # Attach Measure Conservation rule (sets level=deep automatically)
            client.observe.add_conservation(
                "dwh",
                mart_id,
                upstream_object_id=fact_id,
                upstream_field="net_amount",
                downstream_field="total_net_amount",
                grain="total",
                mode="exact",
                tolerance=0.001,
            )

            # Run 1 (ZERO historical baseline — catches stationary Day-1 structural bug!)
            run1 = client.observe.run(graphs=("dwh",), as_of="2026-11-30", lookback_days=30)
            self.assertGreaterEqual(run1.cost.stage3_checks, 3)

            digest = client.observe.digest(graphs=("dwh",), as_of="2026-11-30")
            self.assertEqual(len(digest.anomalies), 1)
            finding = digest.anomalies[0]
            self.assertEqual(finding.category, "conservation")
            self.assertEqual(finding.rule, "mass_balance_breach")
            self.assertEqual(finding.severity, "high")
            self.assertEqual(finding.object_id, mart_id)
            assert finding.details is not None
            self.assertAlmostEqual(float(finding.details["mass_ratio"]), 0.902, places=3)  # type: ignore[arg-type]
            self.assertAlmostEqual(float(finding.details["mass_delta"]), -1278.17, places=1)  # type: ignore[arg-type]

            # Verify correlated FK orphan check pinpointed dim_calendar (17/174 = 9.77%)!
            orphans = finding.details.get("orphan_checks")
            self.assertIsInstance(orphans, list)
            assert isinstance(orphans, list) and orphans
            top_orphan = orphans[0]
            self.assertEqual(top_orphan["fact_key_field"], "invoice_date_key")
            self.assertEqual(top_orphan["orphan_rows"], 17)
            self.assertEqual(top_orphan["total_rows"], 174)
            self.assertAlmostEqual(float(top_orphan["orphan_rate"]), 17 / 174, places=4)
            self.assertIn("17/174 rows unmatched", finding.summary)

            # Edge shift emitted for lineage highlighting!
            self.assertEqual(len(digest.edge_shifts), 1)
            self.assertEqual(digest.edge_shifts[0]["upstream_object_id"], fact_id)
            self.assertEqual(digest.edge_shifts[0]["downstream_object_id"], mart_id)

            # Now fix dim_calendar and rebuild mart -> conservation passes cleanly!
            _build_bi_lab_join_loss_db(db_path, fix_calendar=True)
            client.observe.run(
                graphs=("dwh",), as_of="2026-11-30", lookback_days=30, force_stage2=True
            )
            digest_clean = client.observe.digest(graphs=("dwh",), as_of="2026-11-30")
            self.assertEqual(len(digest_clean.anomalies), 0)


if __name__ == "__main__":
    unittest.main()
