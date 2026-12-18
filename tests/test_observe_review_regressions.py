"""Regression tests covering edge cases in observation, WAL tokens, OOXML rels, and conservation."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

from tarel.connectors.files.connector import _read_xlsx_rows
from tarel.connectors.observe_contracts import ObserveMetadataRequest, ObserveObjectRef
from tarel.connectors.sqlite.observe import sqlite_observe_metadata
from tarel.sdk import Tarel

_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"


def _write_reordered_xlsx(path: Path) -> None:
    """Write a workbook where sheet order in workbook.xml (B, A) differs from sheet1/sheet2.xml."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/worksheets/sheet2.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            "<sheets>"
            '<sheet name="B" sheetId="2" r:id="rId2"/>'
            '<sheet name="A" sheetId="1" r:id="rId1"/>'
            "</sheets></workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_REL_NS}" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{_REL_NS}" Target="worksheets/sheet2.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>col_a</t></is></c></row>'
            '<row r="2"><c r="A2"><v>111</v></c></row>'
            "</sheetData></worksheet>",
        )
        zf.writestr(
            "xl/worksheets/sheet2.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>col_b</t></is></c></row>'
            '<row r="2"><c r="A2"><v>222</v></c></row>'
            "</sheetData></worksheet>",
        )


class ObserveReviewRegressionTests(unittest.TestCase):
    def test_reordered_xlsx_resolves_via_workbook_rels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wb = Path(tmp) / "reordered.xlsx"
            _write_reordered_xlsx(wb)
            rows_b = _read_xlsx_rows(wb, "B")
            rows_a = _read_xlsx_rows(wb, "A")
            self.assertEqual(rows_b, [["col_b"], ["222"]])
            self.assertEqual(rows_a, [["col_a"], ["111"]])

    def test_sqlite_wal_update_changes_version_token_and_metadata_only_skips_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "wal.sqlite"
            writer = sqlite3.connect(db)
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, amount REAL)")
                writer.execute("INSERT INTO items VALUES (1, 10.0), (2, 20.0)")
                writer.commit()

                req = ObserveMetadataRequest(
                    url=f"sqlite:///{db.resolve().as_posix()}",
                    database=None,
                    objects=(ObserveObjectRef("main", "items", "table"),),
                    allow_aggregate_fallback=False,
                )
                # Metadata-only (allow_aggregate_fallback=False) must NOT run COUNT(*) without stat1
                res1 = sqlite_observe_metadata("sqlite", db, req)
                self.assertEqual(len(res1.snapshots), 1)
                self.assertIsNone(res1.snapshots[0].row_count)
                self.assertEqual(res1.snapshots[0].note, "no_catalog_stats")
                tok1 = res1.snapshots[0].version_token

                # Commit an in-place update in WAL mode without checkpointing
                writer.execute("UPDATE items SET amount = 99.0")
                writer.commit()

                res2 = sqlite_observe_metadata("sqlite", db, req)
                tok2 = res2.snapshots[0].version_token
                self.assertNotEqual(tok1, tok2)
            finally:
                writer.close()

    def test_sqlite_wal_read_only_reader_keeps_version_token(self) -> None:
        # Readers refresh the -shm mtime and their read marks; neither is a data change, so the
        # change gate must still skip the object (TAREL's own Stage 2 reads included).
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "wal.sqlite"
            writer = sqlite3.connect(db)
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, amount REAL)")
                writer.execute("INSERT INTO items VALUES (1, 10.0), (2, 20.0)")
                writer.commit()
                req = ObserveMetadataRequest(
                    url=f"sqlite:///{db.resolve().as_posix()}",
                    database=None,
                    objects=(ObserveObjectRef("main", "items", "table"),),
                    allow_aggregate_fallback=False,
                )
                tok1 = sqlite_observe_metadata("sqlite", db, req).snapshots[0].version_token
                with closing(
                    sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
                ) as reader:
                    reader.execute("SELECT SUM(amount) FROM items").fetchone()
                # A reader's lock/read-mark traffic bumps the -shm mtime (mmap writes do so lazily).
                shm = Path(f"{db}-shm")
                later = shm.stat().st_mtime_ns + 5_000_000_000
                os.utime(shm, ns=(later, later))

                tok2 = sqlite_observe_metadata("sqlite", db, req).snapshots[0].version_token
                self.assertEqual(tok1, tok2)
            finally:
                writer.close()

    def test_freshness_recomputed_on_change_gate_skip_and_deleted_source_is_blind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            db = root / "sales.sqlite"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute(
                    "CREATE TABLE fact_orders ("
                    "id INTEGER PRIMARY KEY, order_date TEXT NOT NULL, amount REAL)"
                )
                conn.execute("CREATE TABLE dim_item (id INTEGER PRIMARY KEY, name TEXT)")
                conn.execute("INSERT INTO fact_orders VALUES (1, '2026-12-12', 50.0)")
                conn.execute("INSERT INTO dim_item VALUES (1, 'Widget')")
                conn.commit()

            client = Tarel(state_root)
            cfg_dir = state_root / "configs"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "s.toml").write_text(
                f'[sqlite]\nurl = "sqlite:///{db.resolve().as_posix()}"\n', encoding="utf-8"
            )
            client.source.configure(
                "s",
                connector="sqlite",
                config_reference="state:configs/s.toml",
                namespace="main",
                enrichment_permissions=("aggregates",),
            )
            client.source.build_graph("s", "sales")
            doc = client.graph.load("sales")
            by_label = {n.label: n.id for n in doc.nodes if n.type == "table"}
            fact_id = by_label["main.fact_orders"]
            dim_id = by_label["main.dim_item"]

            client.observe.set_policy("sales", fact_id, level="standard", cadence="daily")
            client.observe.set_policy("sales", dim_id, level="pulse")

            # Run 1 on Dec 12 -> fresh (0h)
            client.observe.run(graphs=("sales",), as_of="2026-12-12", lookback_days=7)
            d1 = client.observe.digest(graphs=("sales",), as_of="2026-12-12")
            self.assertFalse(any(f.rule == "stale_cadence" for f in d1.anomalies))

            # Run 2 on Dec 18 (unchanged): change-gate skips Stage 2, yet staleness fires!
            run2 = client.observe.run(graphs=("sales",), as_of="2026-12-18", lookback_days=7)
            self.assertEqual(run2.cost.stage2_skipped_unchanged, 1)
            d2 = client.observe.digest(graphs=("sales",), as_of="2026-12-18")
            self.assertTrue(any(f.rule == "stale_cadence" for f in d2.anomalies))

            # Now delete SQLite file -> pulse object MUST become blind (not observed!)
            db.unlink()
            run3 = client.observe.run(graphs=("sales",), as_of="2026-12-19", lookback_days=7)
            by_entry = {e.object_id: e for e in run3.entries}
            self.assertEqual(by_entry[dim_id].status, "blind")
            self.assertEqual(by_entry[dim_id].reason, "metadata_query_failed")

    def test_conservation_zero_upstream_policy_preserve_and_retroactive_change_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            db = root / "dwh.sqlite"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute(
                    "CREATE TABLE up_tbl (id INTEGER PRIMARY KEY, dt TEXT, amt REAL)"
                )
                conn.execute(
                    "CREATE TABLE dn_tbl (id INTEGER PRIMARY KEY, dt TEXT, amt REAL)"
                )
                # Upstream sums to 0.0 while downstream has 100.0!
                conn.execute("INSERT INTO up_tbl VALUES (1, '2026-12-10', 0.0)")
                conn.execute("INSERT INTO dn_tbl VALUES (1, '2026-12-10', 100.0)")
                conn.commit()

            client = Tarel(state_root)
            cfg_dir = state_root / "configs"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "d.toml").write_text(
                f'[sqlite]\nurl = "sqlite:///{db.resolve().as_posix()}"\n', encoding="utf-8"
            )
            client.source.configure(
                "d",
                connector="sqlite",
                config_reference="state:configs/d.toml",
                namespace="main",
                enrichment_permissions=("aggregates",),
            )
            client.source.build_graph("d", "dwh")
            doc = client.graph.load("dwh")
            by_label = {n.label: n.id for n in doc.nodes if n.type == "table"}
            up_id, dn_id = by_label["main.up_tbl"], by_label["main.dn_tbl"]

            client.observe.add_conservation(
                "dwh",
                dn_id,
                upstream_object_id=up_id,
                upstream_field="amt",
                downstream_field="amt",
                grain="total",
                mode="exact",
            )
            # Updating cadence via set_policy MUST NOT delete the conservation rule!
            updated = client.observe.set_policy("dwh", dn_id, cadence="daily")
            self.assertIn("conservation", updated["observe"])

            # Run 1: Upstream=0 vs Downstream=100 MUST breach conservation!
            client.observe.run(graphs=("dwh",), as_of="2026-12-12", lookback_days=7)
            dig1 = client.observe.digest(graphs=("dwh",), as_of="2026-12-12")
            self.assertTrue(any(f.rule == "mass_balance_breach" for f in dig1.anomalies))
            # Cost summary must retain real Stage 1/2 counts (not overwritten by auxiliary run)
            assert dig1.cost is not None
            self.assertGreater(dig1.cost.stage1_objects, 0)
            self.assertGreater(dig1.cost.stage3_checks, 0)

            # Mutate closed bucket 2026-12-10 in up_tbl -> retroactive change MUST still fire!
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("INSERT INTO up_tbl VALUES (2, '2026-12-10', 100.0)")
                conn.commit()
            client.observe.set_policy("dwh", up_id, level="standard")
            client.observe.run(
                graphs=("dwh",), as_of="2026-12-12", lookback_days=7, force_stage2=True
            )
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("INSERT INTO up_tbl VALUES (3, '2026-12-10', 50.0)")
                conn.commit()
            client.observe.run(
                graphs=("dwh",), as_of="2026-12-12", lookback_days=7, force_stage2=True
            )
            dig_retro = client.observe.digest(graphs=("dwh",), as_of="2026-12-12")
            self.assertTrue(
                any(
                    f.rule == "retroactive_change" and f.object_id == up_id
                    for f in dig_retro.anomalies
                )
            )

    def test_wide_csv_no_false_header_drift_and_day_grained_file_conservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            share = root / "share"
            share.mkdir()
            # 30-column CSV exceeding default 24-column budget
            headers = ["event_date", "amount", *[f"c{i}" for i in range(1, 29)]]
            row = ["2026-12-18", "100.0", *[str(i) for i in range(1, 29)]]
            (share / "wide.csv").write_text(
                ",".join(headers) + "\n" + ",".join(row) + "\n", encoding="utf-8"
            )
            db = root / "target.sqlite"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE fact_t (event_date TEXT, amount REAL)")
                conn.execute("INSERT INTO fact_t VALUES ('2026-12-18', 100.0)")
                conn.commit()

            client = Tarel(state_root)
            cfg_dir = state_root / "configs"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "f.toml").write_text(
                f'[files]\nurl = "{share.resolve().as_uri()}"\n', encoding="utf-8"
            )
            (cfg_dir / "d.toml").write_text(
                f'[sqlite]\nurl = "sqlite:///{db.resolve().as_posix()}"\n', encoding="utf-8"
            )
            client.source.configure(
                "f_src",
                connector="files",
                config_reference="state:configs/f.toml",
                namespace="files",
                enrichment_permissions=("aggregates",),
            )
            client.source.configure(
                "d_src",
                connector="sqlite",
                config_reference="state:configs/d.toml",
                namespace="main",
                enrichment_permissions=("aggregates",),
            )
            client.source.build_graph("f_src", "fg")
            client.source.build_graph("d_src", "dg")

            fg_doc = client.graph.load("fg")
            dg_doc = client.graph.load("dg")
            csv_id = next(n.id for n in fg_doc.nodes if n.type == "table")
            tbl_id = next(n.id for n in dg_doc.nodes if n.type == "table")

            client.observe.set_policy(
                "fg",
                csv_id,
                level="standard",
                time_field="event_date",
                time_encoding="iso8601_text",
            )
            client.observe.add_conservation(
                "dg",
                tbl_id,
                upstream_object_id=csv_id,
                upstream_field="amount",
                downstream_field="amount",
                grain="day",
                mode="exact",
            )
            client.observe.run(graphs=("fg", "dg"), as_of="2026-12-18", lookback_days=7)
            dig = client.observe.digest(graphs=("fg", "dg"), as_of="2026-12-18")
            self.assertFalse(any(f.rule == "header_drift" for f in dig.anomalies))
            self.assertFalse(any(f.rule == "mass_balance_breach" for f in dig.anomalies))


if __name__ == "__main__":
    unittest.main()
