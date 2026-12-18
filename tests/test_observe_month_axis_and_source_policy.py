"""Month-grained time axes, honest digest exit status, and source-wide observe policy."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path

from tarel.anomaly_history import _connect as connect_pulse_store
from tarel.anomaly_history import _latest_buckets
from tarel.cli import main as cli_main
from tarel.connectors.files.connector import _parse_row_date
from tarel.connectors.observe_contracts import (
    bucket_period_end,
    next_month,
    window_bucket_days,
)
from tarel.connectors.sqlserver.observe import (
    build_tsql_bucket_expr,
    build_tsql_range_predicate,
)
from tarel.observe.contracts import ObserveError
from tarel.sdk import Tarel

AS_OF = "2026-12-18"
MONTHS = ("2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12")


def _make_monthly_db(db_path: Path) -> None:
    """A monthly mart rebuilt daily: one text YYYY-MM table and one integer YYYYMM table."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE mart_sales_monthly (
                year_month TEXT NOT NULL,
                region TEXT NOT NULL,
                revenue REAL NOT NULL
            );
            CREATE TABLE fact_budget (
                budget_id INTEGER PRIMARY KEY,
                period_yyyymm INTEGER NOT NULL,
                amount REAL NOT NULL
            );
            """
        )
        bid = 1
        for month in MONTHS:
            for region_idx in range(30):
                conn.execute(
                    "INSERT INTO mart_sales_monthly VALUES (?, ?, ?)",
                    (month, f"R{region_idx:02d}", 1000.0 + region_idx),
                )
                conn.execute(
                    "INSERT INTO fact_budget VALUES (?, ?, ?)",
                    (bid, int(month.replace("-", "")), 500.0 + region_idx),
                )
                bid += 1
        conn.commit()


def _configure(client: Tarel, db_path: Path, *, permissions: tuple[str, ...]) -> None:
    cfg_rel = "configs/mart.toml"
    cfg_path = client.root / cfg_rel
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        f'[sqlite]\nurl = "sqlite:///{db_path.resolve().as_posix()}"\n', encoding="utf-8"
    )
    client.source.configure(
        "mart_src",
        connector="sqlite",
        config_reference=f"state:{cfg_rel}",
        namespace="main",
        enrichment_permissions=permissions,
    )
    client.source.build_graph("mart_src", "mart")


def _cli(argv: list[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
    """Run the CLI; ``cwd`` is the project dir for commands that use ``./.tarel``."""
    out, err = io.StringIO(), io.StringIO()
    previous = Path.cwd()
    if cwd is not None:
        os.chdir(cwd)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cli_main(argv)
            except SystemExit as exc:  # argparse rejects bad values with exit 2
                rc = exc.code if isinstance(exc.code, int) else 2
    finally:
        os.chdir(previous)
    return int(rc or 0), out.getvalue(), err.getvalue()


class MonthHelpersTests(unittest.TestCase):
    def test_month_window_and_period_end(self) -> None:
        self.assertEqual(next_month(date(2026, 12, 5)), date(2027, 1, 1))
        self.assertEqual(
            window_bucket_days(date(2026, 10, 15), date(2026, 12, 18), "yyyy_mm_text"),
            ["2026-10-01", "2026-11-01", "2026-12-01"],
        )
        daily = window_bucket_days(date(2026, 12, 16), date(2026, 12, 18), "native_date")
        self.assertEqual(daily, ["2026-12-16", "2026-12-17", "2026-12-18"])
        # A month bucket is fresh until the month is over (or until as_of, whichever is first).
        self.assertEqual(
            bucket_period_end(date(2026, 12, 1), "yyyymm_int", date(2026, 12, 18)),
            date(2026, 12, 18),
        )
        self.assertEqual(
            bucket_period_end(date(2026, 11, 1), "yyyy_mm_text", date(2026, 12, 18)),
            date(2026, 11, 30),
        )
        self.assertEqual(
            bucket_period_end(date(2026, 11, 1), "native_date", date(2026, 12, 18)),
            date(2026, 11, 1),
        )

    def test_files_and_tsql_month_encodings(self) -> None:
        self.assertEqual(_parse_row_date("2026-11", "yyyy_mm_text"), date(2026, 11, 1))
        self.assertEqual(_parse_row_date("202611", "yyyymm_int"), date(2026, 11, 1))
        self.assertIsNone(_parse_row_date("2026-13", "yyyy_mm_text"))
        self.assertIsNone(_parse_row_date("garbage", "yyyymm_int"))

        pred, params = build_tsql_range_predicate(
            "[ym]", "yyyy_mm_text", date(2026, 10, 1), date(2026, 12, 1)
        )
        self.assertIn(">=", pred)
        self.assertEqual(list(params), ["2026-10", "2027-01"])
        pred, params = build_tsql_range_predicate(
            "[ym]", "yyyymm_int", date(2026, 10, 1), date(2026, 12, 1)
        )
        self.assertEqual(list(params), [202610, 202612])
        self.assertIn("DATEFROMPARTS", build_tsql_bucket_expr("[ym]", "yyyymm_int"))
        self.assertIn("'-01'", build_tsql_bucket_expr("[ym]", "yyyy_mm_text"))


class MonthAxisObserveTests(unittest.TestCase):
    def test_monthly_mart_resolves_month_axis_without_false_stale_or_volume_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            db_path = root / "mart.sqlite"
            _make_monthly_db(db_path)
            client = Tarel(state_root)
            _configure(client, db_path, permissions=("aggregates",))

            doc = client.graph.load("mart")
            ids = {n.label: n.id for n in doc.nodes if n.type in {"table", "view"}}
            client.observe.set_policy("mart", ids["main.mart_sales_monthly"], level="watch")
            client.observe.set_policy("mart", ids["main.fact_budget"], level="watch")

            run = client.observe.run(graphs=("mart",), lookback_days=120, as_of=AS_OF)
            by_label = {e.label: e for e in run.entries}
            mart = by_label["main.mart_sales_monthly"]
            budget = by_label["main.fact_budget"]
            self.assertEqual((mart.time_axis, mart.time_encoding), ("year_month", "yyyy_mm_text"))
            self.assertEqual(
                (budget.time_axis, budget.time_encoding), ("period_yyyymm", "yyyymm_int")
            )
            self.assertEqual(run.coverage.observed, 2)

            with closing(sqlite3.connect(state_root / "anomaly" / "sketches.sqlite")) as conn:
                rows = conn.execute(
                    "SELECT object_id, bucket_date, value FROM observations "
                    "WHERE metric = 'rows' AND bucket_date IS NOT NULL"
                ).fetchall()
            buckets: dict[str, dict[str, float]] = {}
            for object_id, bucket, value in rows:
                buckets.setdefault(object_id, {})[bucket] = value
            for label in ("main.mart_sales_monthly", "main.fact_budget"):
                got = buckets[ids[label]]
                # One bucket per month start, never a daily zero-fill between months.
                self.assertTrue(all(b.endswith("-01") for b in got), got)
                self.assertEqual(got.get("2026-12-01"), 30.0)
                self.assertEqual(got.get("2026-09-01"), 30.0)

            digest = client.observe.digest(graphs=("mart",), as_of=AS_OF)
            self.assertEqual(
                [(a.rule, a.label) for a in digest.anomalies], [], "no false stale/volume alerts"
            )

            # A second run on the unchanged file is skipped by the change gate.
            run2 = client.observe.run(graphs=("mart",), lookback_days=120, as_of=AS_OF)
            self.assertEqual(run2.cost.stage2_objects, 0)
            self.assertEqual(run2.cost.stage2_skipped_unchanged, 2)

    def test_changing_the_time_axis_rebaselines_instead_of_raising_retroactive_changes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            db_path = root / "mart.sqlite"
            _make_monthly_db(db_path)
            client = Tarel(state_root)
            _configure(client, db_path, permissions=("aggregates",))
            mart_id = next(
                n.id
                for n in client.graph.load("mart").nodes
                if n.label == "main.mart_sales_monthly"
            )
            # Before month encodings existed, a YYYY-MM column could only be read as ISO text:
            # every daily bucket was empty. Both runs share one --as-of (one observed_at).
            client.observe.set_policy(
                "mart", mart_id, level="watch", time_field="year_month",
                time_encoding="iso8601_text",
            )  # fmt: skip
            client.observe.run(graphs=("mart",), lookback_days=120, as_of=AS_OF)
            client.observe.set_policy("mart", mart_id, time_encoding="yyyy_mm_text")
            client.observe.run(graphs=("mart",), lookback_days=120, as_of=AS_OF)

            digest = client.observe.digest(graphs=("mart",), as_of=AS_OF)
            self.assertNotIn("retroactive_change", [a.rule for a in digest.anomalies])

            store = state_root / "anomaly" / "sketches.sqlite"
            with closing(connect_pulse_store(store)) as conn:
                rows, _ = _latest_buckets(
                    conn, None, graph="mart", object_id=mart_id, metric="rows", table_level=True
                )
            plotted = {row[5]: row[6] for row in rows}
            self.assertEqual(sorted(plotted), [f"{m}-01" for m in MONTHS[1:]])
            self.assertEqual(plotted["2026-12-01"], 30.0)

    def test_invalid_time_encoding_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "mart.sqlite"
            _make_monthly_db(db_path)
            client = Tarel(root / ".tarel")
            _configure(client, db_path, permissions=("aggregates",))
            object_id = next(n.id for n in client.graph.load("mart").nodes if n.type == "table")
            with self.assertRaises(ObserveError) as ctx:
                client.observe.set_policy(
                    "mart", object_id, time_field="year_month", time_encoding="yyyy-mm"
                )
            self.assertEqual(ctx.exception.code, "invalid_time_encoding")


class DigestExitStatusTests(unittest.TestCase):
    def test_blind_scope_is_not_a_clean_exit_and_min_observed_pct_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            db_path = root / "mart.sqlite"
            _make_monthly_db(db_path)
            client = Tarel(state_root)
            _configure(client, db_path, permissions=())  # no permission -> everything blind
            client.observe.run(graphs=("mart",), as_of=AS_OF)

            base = ["observe", "digest", "--state-root", str(state_root), "--graph", "mart"]
            rc, out, _ = _cli([*base, "--as-of", AS_OF])
            self.assertEqual(rc, 1)
            self.assertIn("not a clean result", out)
            rc, out, _ = _cli([*base, "--as-of", AS_OF, "--format", "json"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)["coverage"]["observed"], 0)

            # Grant metadata stats via the CLI flag -> L0 pulse (degraded on SQLite: no catalog
            # row stats) counts as covered by default; a strict --min-observed-pct still fails.
            rc, _, err = _cli(
                [
                    "source", "configure", "mart_src", "--replace",
                    "--connector", "sqlite", "--config-ref", "state:configs/mart.toml",
                    "--namespace", "main", "--graph", "mart", "--allow-metadata-stats",
                ],
                cwd=root,
            )  # fmt: skip
            self.assertEqual(rc, 0, err)
            permissions = client.source.load("mart_src").enrichment_permissions
            self.assertEqual(permissions, ("metadata_stats",))
            client.observe.run(graphs=("mart",), as_of=AS_OF)
            rc, _, _ = _cli([*base, "--as-of", AS_OF])
            self.assertEqual(rc, 0)
            rc, _, _ = _cli([*base, "--as-of", AS_OF, "--min-observed-pct", "100"])
            self.assertEqual(rc, 1)
            rc, _, _ = _cli([*base, "--as-of", AS_OF, "--min-observed-pct", "0"])
            self.assertEqual(rc, 0)
            rc, _, err = _cli([*base, "--as-of", AS_OF, "--min-observed-pct", "150"])
            self.assertEqual(rc, 2, err)
            self.assertIn("invalid_min_observed_pct", err)


class SourcePolicyTests(unittest.TestCase):
    def test_observe_source_sets_budget_and_survives_reconfigure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            db_path = root / "mart.sqlite"
            _make_monthly_db(db_path)
            client = Tarel(state_root)
            _configure(client, db_path, permissions=("metadata_stats",))

            rc, out, err = _cli(
                [
                    "observe", "source", "mart_src", "--state-root", str(state_root),
                    "--max-level", "pulse", "--cadence", "daily", "--min-cohort-size", "25",
                    "--max-source-seconds", "20", "--max-file-bytes", "1048576",
                    "--format", "json",
                ]
            )  # fmt: skip
            self.assertEqual(rc, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["observe"]["max_level"], "pulse")
            self.assertEqual(payload["observe"]["budget"]["max_source_seconds"], 20)
            self.assertEqual(payload["observe"]["budget"]["max_file_bytes"], 1048576)

            # Merge: a later call changes only the given keys.
            updated = client.observe.set_source_policy("mart_src", budget={"max_stage2_objects": 3})
            self.assertEqual(updated["observe"]["cadence"], "daily")
            self.assertEqual(updated["observe"]["budget"]["max_source_seconds"], 20)
            self.assertEqual(updated["observe"]["budget"]["max_stage2_objects"], 3)

            # The policy never widens permissions.
            profile = client.source.load("mart_src")
            self.assertEqual(profile.enrichment_permissions, ("metadata_stats",))

            # Reconfiguring the source keeps the observe policy.
            client.source.configure(
                "mart_src",
                connector="sqlite",
                config_reference="state:configs/mart.toml",
                namespace="main",
                graphs=("mart",),
                enrichment_permissions=("metadata_stats", "aggregates"),
                replace=True,
            )
            profile = client.source.load("mart_src")
            self.assertEqual((profile.observe or {}).get("min_cohort_size"), 25)
            self.assertIn("aggregates", profile.enrichment_permissions)

            rc, out, _ = _cli(["source", "show", "mart_src"], cwd=root)
            self.assertEqual(rc, 0)
            self.assertIn("Observe policy:", out)

            # The source-wide max_level clamps a deep object annotation down to pulse.
            object_id = next(n.id for n in client.graph.load("mart").nodes if n.type == "table")
            client.observe.set_policy("mart", object_id, level="deep")
            run = client.observe.run(graphs=("mart",), as_of=AS_OF)
            entry = next(e for e in run.entries if e.object_id == object_id)
            self.assertEqual((entry.requested_level, entry.effective_level), ("deep", "pulse"))

            # Invalid values fail loudly; --clear drops the policy.
            rc, _, err = _cli(
                ["observe", "source", "mart_src", "--state-root", str(state_root),
                 "--max-query-seconds", "-1"]
            )  # fmt: skip
            self.assertEqual(rc, 2, err)
            rc, _, err = _cli(["observe", "source", "nosuch", "--state-root", str(state_root)])
            self.assertEqual(rc, 2)
            self.assertIn("source_not_found", err)
            cleared = client.observe.set_source_policy("mart_src", clear=True)
            self.assertEqual(cleared["observe"], {})
            self.assertIsNone(client.source.load("mart_src").observe)


if __name__ == "__main__":
    unittest.main()
