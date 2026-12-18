"""Month-grained time axes, honest digest exit status, and source-wide observe policy."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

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
from tarel.observe.application import _record_lineage_ratios
from tarel.observe.contracts import CoverageEntry, ObserveError, StoredObservation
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


def _make_year_db(db_path: Path, *, nov_rows: int = 30) -> None:
    """Twelve months of a monthly mart; November can be made short."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("CREATE TABLE mart_sales_monthly (year_month TEXT, region TEXT, revenue REAL)")
        for month in range(1, 13):
            count = nov_rows if month == 11 else 30
            conn.executemany(
                "INSERT INTO mart_sales_monthly VALUES (?, ?, ?)",
                [(f"2026-{month:02d}", "EU", 100.0) for _ in range(count)],
            )
        conn.commit()


def _make_fact_and_mart(
    db_path: Path, *, nov_mart_sum: float = 30.0, fact_until: date = date(2026, 12, 18)
) -> None:
    """A daily fact (one unit per day) and the monthly mart built from it."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE fact_sale (sale_id INTEGER PRIMARY KEY, sale_date TEXT, units REAL);
            CREATE TABLE mart_units_monthly (year_month TEXT, units REAL);
            """
        )
        day, sale_id = date(2026, 11, 1), 1
        while day <= fact_until:
            conn.execute("INSERT INTO fact_sale VALUES (?, ?, 1.0)", (sale_id, day.isoformat()))
            day, sale_id = day + timedelta(days=1), sale_id + 1
        conn.executemany(
            "INSERT INTO mart_units_monthly VALUES (?, ?)",
            [("2026-11", nov_mart_sum), ("2026-12", float(fact_until.day))],
        )
        conn.commit()


def _object_id(client: Tarel, label: str) -> str:
    return next(n.id for n in client.graph.load("mart").nodes if n.label == label)


class MonthGrainReviewTests(unittest.TestCase):
    """Month grains in freshness, the change gate, the detector, and conservation windows."""

    def _client(self, root: Path, maker, **kwargs) -> Tarel:  # type: ignore[no-untyped-def]
        db_path = root / "mart.sqlite"
        maker(db_path, **kwargs)
        client = Tarel(root / ".tarel")
        _configure(client, db_path, permissions=("aggregates",))
        return client

    def test_unchanged_running_month_is_not_stale_days_later(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(Path(tmp), _make_year_db)
            mart_id = _object_id(client, "main.mart_sales_monthly")
            client.observe.set_policy("mart", mart_id, level="watch", cadence="daily")
            client.observe.run(graphs=("mart",), as_of="2026-12-18")
            run = client.observe.run(graphs=("mart",), as_of="2026-12-20")
            self.assertEqual(run.cost.stage2_skipped_unchanged, 1)
            digest = client.observe.digest(graphs=("mart",), as_of="2026-12-20")
            self.assertNotIn("stale_cadence", [a.rule for a in digest.anomalies])

    def test_budget_capped_axis_change_keeps_bypassing_the_change_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(Path(tmp), _make_year_db)
            mart_id = _object_id(client, "main.mart_sales_monthly")
            client.observe.set_policy(
                "mart", mart_id, level="watch", time_field="year_month",
                time_encoding="iso8601_text",
            )  # fmt: skip
            client.observe.run(graphs=("mart",), as_of=AS_OF)
            client.observe.set_policy("mart", mart_id, time_encoding="yyyy_mm_text")
            client.observe.set_source_policy("mart_src", budget={"max_source_seconds": 1e-9})
            capped = client.observe.run(graphs=("mart",), as_of=AS_OF)
            self.assertEqual(capped.entries[0].reason, "budget_capped")
            client.observe.set_source_policy("mart_src", clear=True)
            retry = client.observe.run(graphs=("mart",), as_of=AS_OF)
            self.assertFalse(retry.entries[0].stage2_skipped)
            self.assertEqual(retry.cost.stage2_objects, 1)
            again = client.observe.run(graphs=("mart",), as_of=AS_OF)
            self.assertTrue(again.entries[0].stage2_skipped)

    def test_detector_judges_the_last_closed_month(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = self._client(root, _make_year_db, nov_rows=5)
            mart_id = _object_id(client, "main.mart_sales_monthly")
            client.observe.set_policy("mart", mart_id, level="watch")
            client.observe.run(graphs=("mart",), lookback_days=330, as_of=AS_OF)
            digest = client.observe.digest(graphs=("mart",), as_of=AS_OF)
            self.assertIn(
                ("volume_shift", "2026-11"),
                [(a.category, a.summary.split(" on ")[-1][:7]) for a in digest.anomalies],
            )

            # A closed month changing later is retroactive; the running month growing is not.
            with closing(sqlite3.connect(root / "mart.sqlite")) as conn:
                conn.execute(
                    "DELETE FROM mart_sales_monthly WHERE rowid = "
                    "(SELECT MIN(rowid) FROM mart_sales_monthly WHERE year_month = '2026-11')"
                )
                conn.execute("INSERT INTO mart_sales_monthly VALUES ('2026-12', 'R99', 1.0)")
                conn.commit()
            client.observe.run(graphs=("mart",), as_of=AS_OF)  # default 7-day lookback
            rules = {
                a.rule: a.summary
                for a in client.observe.digest(graphs=("mart",), as_of=AS_OF).anomalies
            }
            self.assertIn("2026-11-01", rules.get("retroactive_change", ""))
            self.assertNotIn("2026-12-01", rules.get("retroactive_change", ""))

    def test_month_grain_conservation_compares_whole_months(self) -> None:
        # A complete December (backfilled, or an --as-of replay) is compared as a whole month.
        cases = (
            (30.0, date(2026, 12, 18), False),
            (25.0, date(2026, 12, 18), True),
            (30.0, date(2026, 12, 31), False),
        )
        for nov_mart_sum, fact_until, breached in cases:
            with (
                self.subTest(nov_mart_sum=nov_mart_sum, fact_until=fact_until),
                tempfile.TemporaryDirectory() as tmp,
            ):
                client = self._client(
                    Path(tmp), _make_fact_and_mart, nov_mart_sum=nov_mart_sum,
                    fact_until=fact_until,
                )  # fmt: skip
                fact_id = _object_id(client, "main.fact_sale")
                mart_id = _object_id(client, "main.mart_units_monthly")
                client.observe.set_policy("mart", fact_id, level="deep", time_field="sale_date")
                client.observe.set_policy(
                    "mart", mart_id, level="deep", time_field="year_month",
                    time_encoding="yyyy_mm_text",
                )  # fmt: skip
                client.observe.add_conservation(
                    "mart", mart_id, upstream_object_id=fact_id, upstream_field="units",
                    downstream_field="units", grain="month",
                )  # fmt: skip
                # A 30-day lookback starts on 2026-11-19, inside November.
                client.observe.run(graphs=("mart",), lookback_days=30, as_of=AS_OF)
                digest = client.observe.digest(graphs=("mart",), as_of=AS_OF)
                found = [a for a in digest.anomalies if a.category == "conservation"]
                self.assertEqual(bool(found), breached, [a.summary for a in found])

    def test_growth_recorded_while_the_month_was_open_is_not_retroactive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = self._client(root, _make_year_db)
            mart_id = _object_id(client, "main.mart_sales_monthly")
            client.observe.set_policy("mart", mart_id, level="watch")
            client.observe.run(graphs=("mart",), as_of="2026-12-18")  # December: 30 rows
            with closing(sqlite3.connect(root / "mart.sqlite")) as conn:
                conn.executemany(
                    "INSERT INTO mart_sales_monthly VALUES ('2026-12', 'EU', 100.0)",
                    [()] * 20,
                )
                conn.commit()
            client.observe.run(graphs=("mart",), as_of="2027-01-02")  # December closed: 50
            digest = client.observe.digest(graphs=("mart",), as_of="2027-01-02")
            self.assertNotIn("retroactive_change", [a.rule for a in digest.anomalies])

    def test_correction_after_an_observation_on_the_first_is_retroactive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = self._client(root, _make_year_db)
            mart_id = _object_id(client, "main.mart_sales_monthly")
            client.observe.set_policy("mart", mart_id, level="watch")
            client.observe.run(graphs=("mart",), as_of="2027-01-01")  # December just closed
            with closing(sqlite3.connect(root / "mart.sqlite")) as conn:
                conn.execute(
                    "DELETE FROM mart_sales_monthly WHERE rowid = "
                    "(SELECT MIN(rowid) FROM mart_sales_monthly WHERE year_month = '2026-12')"
                )
                conn.commit()
            client.observe.run(graphs=("mart",), as_of="2027-01-02")
            digest = client.observe.digest(graphs=("mart",), as_of="2027-01-02")
            retro = [a.summary for a in digest.anomalies if a.rule == "retroactive_change"]
            self.assertTrue(any("2026-12-01" in summary for summary in retro), retro)

    def test_closed_month_is_reread_once_although_the_data_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = self._client(root, _make_year_db)
            mart_id = _object_id(client, "main.mart_sales_monthly")
            client.observe.set_policy("mart", mart_id, level="watch")
            client.observe.run(graphs=("mart",), as_of="2026-12-18")
            same_month = client.observe.run(graphs=("mart",), as_of="2026-12-28")
            self.assertTrue(same_month.entries[0].stage2_skipped)
            closed = client.observe.run(graphs=("mart",), as_of="2027-01-01")
            self.assertFalse(closed.entries[0].stage2_skipped)  # December just closed
            with closing(sqlite3.connect(root / "mart.sqlite")) as conn:
                conn.execute(
                    "DELETE FROM mart_sales_monthly WHERE rowid = "
                    "(SELECT MIN(rowid) FROM mart_sales_monthly WHERE year_month = '2026-12')"
                )
                conn.commit()
            client.observe.run(graphs=("mart",), as_of="2027-01-02")
            digest = client.observe.digest(graphs=("mart",), as_of="2027-01-02")
            retro = [a.summary for a in digest.anomalies if a.rule == "retroactive_change"]
            self.assertTrue(any("2026-12-01" in summary for summary in retro), retro)

    def test_lineage_ratios_keep_month_annotated_file_snapshots(self) -> None:
        def entry(object_id: str, encoding: str) -> CoverageEntry:
            return CoverageEntry(
                graph="g", object_id=object_id, label=object_id, source="s", connector="files",
                status="observed", depth="L1", requested_level="watch", effective_level="watch",
                time_axis="year_month", time_encoding=encoding,
            )  # fmt: skip

        def rows(object_id: str, day: str, value: float) -> tuple[str, str, StoredObservation]:
            item = StoredObservation(
                object_id=object_id, metric="rows", value=value, origin="file_stream",
                bucket_date=day,
            )  # fmt: skip
            return ("g", f"run_{day.replace('-', '')}_x", item)

        class FakeStore:
            def __init__(self) -> None:
                self.appended: list[StoredObservation] = []

            def load_observations(self, graphs):  # type: ignore[no-untyped-def]
                # File snapshots of a month column land on observation days (one on the 1st);
                # only "monthly" really buckets on month starts.
                return [
                    rows(obj, day, 60.0)
                    for day in ("2026-12-01", "2026-12-17", "2026-12-18")
                    for obj in ("up", "down")
                ] + [rows("monthly", "2026-11-01", 30.0), rows("monthly", "2026-12-01", 30.0)]

            def append_to_run(self, **kwargs):  # type: ignore[no-untyped-def]
                self.appended.extend(kwargs["observations"])

        node = SimpleNamespace(id="down")
        scoped = SimpleNamespace(name="g", objects=(node,))
        store = FakeStore()
        _record_lineage_ratios(
            store, [scoped], [("up", "down"), ("monthly", "down")], "run_x", "2026-12-18",
            date(2026, 12, 18), 18,
            [entry("up", "yyyy_mm_text"), entry("down", "yyyy_mm_text"),
             entry("monthly", "yyyy_mm_text")],
        )  # fmt: skip
        ratios = {(o.upstream_object_id, o.bucket_date) for o in store.appended}
        self.assertEqual(
            ratios, {("up", "2026-12-01"), ("up", "2026-12-17"), ("up", "2026-12-18")}
        )

    def test_deleted_latest_month_outside_the_window_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = self._client(root, _make_year_db)
            mart_id = _object_id(client, "main.mart_sales_monthly")
            client.observe.set_policy("mart", mart_id, level="watch", cadence="monthly")
            client.observe.run(graphs=("mart",), as_of="2026-12-18")
            with closing(sqlite3.connect(root / "mart.sqlite")) as conn:
                conn.execute("DELETE FROM mart_sales_monthly WHERE year_month = '2026-12'")
                conn.commit()
            client.observe.run(graphs=("mart",), as_of="2027-02-02")
            digest = client.observe.digest(graphs=("mart",), as_of="2027-02-02")
            self.assertIn("stale_cadence", [a.rule for a in digest.anomalies])

    def test_month_annotated_file_snapshots_stay_on_the_daily_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            folder = root / "exports"
            folder.mkdir()
            csv_path = folder / "monthly.csv"

            def write(amount: str) -> None:
                rows = [f"2026-{m:02d},{amount}" for m in range(1, 13) for _ in range(5)]
                csv_path.write_text("year_month,amount\n" + "\n".join(rows) + "\n")

            write("100")
            client = Tarel(state_root)
            cfg = state_root / "configs" / "files.toml"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(f'[files]\nurl = "{folder.resolve().as_uri()}"\n', encoding="utf-8")
            client.source.configure(
                "files_src", connector="files", config_reference="state:configs/files.toml",
                enrichment_permissions=("aggregates",),
            )  # fmt: skip
            client.source.build_graph("files_src", "files")
            node = next(n for n in client.graph.load("files").nodes if n.type in {"table", "file"})
            client.observe.set_policy("files", node.id, level="standard")
            for offset in range(7):
                day = date(2026, 12, 11) + timedelta(days=offset)
                client.observe.run(graphs=("files",), as_of=day.isoformat(), force_stage2=True)
            write("")
            run = client.observe.run(graphs=("files",), as_of=AS_OF, force_stage2=True)
            self.assertEqual(run.entries[0].time_encoding, "yyyy_mm_text")
            digest = client.observe.digest(graphs=("files",), as_of=AS_OF)
            self.assertTrue(digest.anomalies, "emptied amount column must be reported")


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
