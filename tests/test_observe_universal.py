"""Tests for Slice 3: universal files/Excel observation, cross-source conservation, and budgets."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from dataclasses import replace as dc_replace
from pathlib import Path
from xml.sax.saxutils import escape

from tarel.sdk import Tarel


def _write_minimal_xlsx(path: Path, sheets: dict[str, list[list[object]]]) -> None:
    """Create a valid OOXML .xlsx workbook using Python stdlib zipfile only."""
    wb_sheets: list[str] = []
    rels: list[str] = []
    sheet_xmls: dict[str, str] = {}
    for idx, (name, rows) in enumerate(sheets.items(), 1):
        wb_sheets.append(
            f'<sheet name="{escape(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        )
        rels.append(
            f'<Relationship Id="rId{idx}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{idx}.xml"/>'
        )
        row_xml: list[str] = []
        for r_idx, row in enumerate(rows, 1):
            cells: list[str] = []
            for c_idx, val in enumerate(row):
                col_letter = chr(ord("A") + c_idx)
                ref = f"{col_letter}{r_idx}"
                if isinstance(val, (int, float)):
                    cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                elif isinstance(val, str) and val.startswith("#"):
                    cells.append(f'<c r="{ref}" t="e"><v>{escape(val)}</v></c>')
                else:
                    cells.append(
                        f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>'
                    )
            row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        sheet_xmls[f"xl/worksheets/sheet{idx}.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>'
        )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(wb_sheets)}</sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(rels)}</Relationships>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        for member, xml_body in sheet_xmls.items():
            zf.writestr(member, xml_body)


class ObserveUniversalTests(unittest.TestCase):
    def test_excel_change_gate_formula_errors_header_drift_and_cross_source_conservation(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            share_dir = root / "sharepoint_finance"
            share_dir.mkdir()
            wb_path = share_dir / "Budget_2027.xlsx"
            dwh_db = root / "dwh.sqlite"

            # 1. Clean Excel workbook (12 rows, total amount = 120,000.00)
            clean_rows: list[list[object]] = [["month", "cost_center", "amount"]]
            for i in range(1, 13):
                clean_rows.append([f"2027-{i:02d}", f"CC{i:02d}", 10_000.0])
            _write_minimal_xlsx(wb_path, {"Forecast": clean_rows})

            # 2. SQLite DWH table with truncated import (only 10 of 12 rows -> 100,000 vs 120,000!)
            with closing(sqlite3.connect(dwh_db)) as conn:
                conn.execute(
                    "CREATE TABLE fact_budget ("
                    "month TEXT, cost_center TEXT, budget_amount REAL)"
                )
                for i in range(1, 11):
                    conn.execute(
                        "INSERT INTO fact_budget VALUES (?, ?, ?)",
                        (f"2027-{i:02d}", f"CC{i:02d}", 10_000.0),
                    )
                conn.commit()

            client = Tarel(state_root)
            cfg_dir = state_root / "configs"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "files_src.toml").write_text(
                f'[files]\nurl = "{share_dir.resolve().as_uri()}"\n', encoding="utf-8"
            )
            (cfg_dir / "dwh_src.toml").write_text(
                f'[sqlite]\nurl = "sqlite:///{dwh_db.resolve().as_posix()}"\n', encoding="utf-8"
            )

            client.source.configure(
                "finance_files",
                connector="files",
                config_reference="state:configs/files_src.toml",
                namespace="files",
                enrichment_permissions=("aggregates",),
            )
            client.source.build_graph("finance_files", "sharepoint")

            client.source.configure(
                "dwh_src",
                connector="sqlite",
                config_reference="state:configs/dwh_src.toml",
                namespace="main",
                enrichment_permissions=("aggregates",),
            )
            client.source.build_graph("dwh_src", "dwh")

            sp_doc = client.graph.load("sharepoint")
            dwh_doc = client.graph.load("dwh")
            wb_id = next(n.id for n in sp_doc.nodes if n.type == "table")
            fb_id = next(n.id for n in dwh_doc.nodes if n.type == "table")

            client.observe.set_policy("sharepoint", wb_id, level="standard")
            # Cross-source conservation: Excel Budget_2027.xlsx#Forecast -> SQLite fact_budget!
            client.observe.add_conservation(
                "dwh",
                fb_id,
                upstream_object_id=wb_id,
                upstream_field="amount",
                downstream_field="budget_amount",
                grain="total",
                mode="exact",
                tolerance=0.001,
            )

            # Run 1: observes Excel + catches cross-source -16.67% (-20,000) truncated budget!
            run1 = client.observe.run(graphs=("sharepoint", "dwh"), as_of="2026-12-18")
            self.assertGreater(run1.cost.bytes_scanned, 0)
            digest1 = client.observe.digest(graphs=("sharepoint", "dwh"), as_of="2026-12-18")
            self.assertEqual(len(digest1.anomalies), 1)
            self.assertEqual(digest1.anomalies[0].category, "conservation")
            self.assertIn("-20,000.00", digest1.anomalies[0].summary)

            # Run 2 without modifying workbook -> Change-Gate skips Stage 2 (0 bytes scanned!)
            run2 = client.observe.run(graphs=("sharepoint",), as_of="2026-12-18")
            self.assertEqual(run2.cost.stage2_objects, 0)
            self.assertEqual(run2.cost.stage2_skipped_unchanged, 1)
            self.assertEqual(run2.cost.bytes_scanned, 0)

            # Run 3: corrupt workbook with #REF! & #N/A formula errors (bump mtime cleanly)
            bad_rows = [list(r) for r in clean_rows]
            bad_rows[2][2] = "#REF!"
            bad_rows[4][2] = "#N/A"
            _write_minimal_xlsx(wb_path, {"Forecast": bad_rows})
            st = wb_path.stat()
            os.utime(wb_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

            client.observe.run(graphs=("sharepoint",), as_of="2026-12-18")
            digest3 = client.observe.digest(graphs=("sharepoint",), as_of="2026-12-18")
            rules3 = {f.rule for f in digest3.anomalies}
            self.assertIn("error_cell_rate", rules3)

            # Run 4: rename header column -> header_drift fires!
            drift_rows = [list(r) for r in clean_rows]
            drift_rows[0] = ["month", "dept_code", "amount"]
            _write_minimal_xlsx(wb_path, {"Forecast": drift_rows})
            st = wb_path.stat()
            os.utime(wb_path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))

            client.observe.run(graphs=("sharepoint",), as_of="2026-12-18")
            digest4 = client.observe.digest(graphs=("sharepoint",), as_of="2026-12-18")
            rules4 = {f.rule for f in digest4.anomalies}
            self.assertIn("header_drift", rules4)

    def test_cost_budget_max_file_bytes_and_max_stage2_objects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            share_dir = root / "files_budget"
            share_dir.mkdir()
            (share_dir / "small.csv").write_text(
                "id,amount\n" + "\n".join(f"{i},{i * 10}" for i in range(1, 20)) + "\n",
                encoding="utf-8",
            )
            (share_dir / "large.csv").write_text(
                "id,amount\n" + "\n".join(f"{i},{i * 10}" for i in range(1, 200)) + "\n",
                encoding="utf-8",
            )

            client = Tarel(state_root)
            cfg_dir = state_root / "configs"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "f.toml").write_text(
                f'[files]\nurl = "{share_dir.resolve().as_uri()}"\n', encoding="utf-8"
            )
            client.source.configure(
                "files_b",
                connector="files",
                config_reference="state:configs/f.toml",
                namespace="files",
                enrichment_permissions=("aggregates",),
            )
            client.source.build_graph("files_b", "fb")
            # Enforce tight budget: max_stage2_objects=1, max_file_bytes=500
            prof = client.source.load("files_b")
            client.runtime.source_store().save(
                dc_replace(
                    prof,
                    observe={
                        "budget": {
                            "max_file_bytes": 500,
                            "max_stage2_objects": 1,
                        }
                    },
                )
            )
            doc = client.graph.load("fb")
            by_name = {str(n.metadata["name"]): n.id for n in doc.nodes if n.type == "table"}
            # Give large.csv higher priority (standard) and small.csv lower (watch)
            client.observe.set_policy("fb", by_name["large.csv"], level="standard")
            client.observe.set_policy("fb", by_name["small.csv"], level="watch")

            run = client.observe.run(graphs=("fb",), as_of="2026-12-18")
            by_label = {e.label: e for e in run.entries}
            # large.csv scheduled first, then honestly degraded by max_file_bytes=500 (0 bytes read)
            self.assertEqual(by_label["files.large.csv"].status, "degraded")
            self.assertEqual(by_label["files.large.csv"].reason, "file_too_large_for_stream")
            # small.csv honestly degraded by max_stage2_objects=1 budget cap
            self.assertEqual(by_label["files.small.csv"].status, "degraded")
            self.assertEqual(by_label["files.small.csv"].reason, "budget_capped")
            self.assertEqual(run.cost.bytes_scanned, 0)

            # Run 2 must NOT falsely promote previously degraded files via the change-gate
            run2 = client.observe.run(graphs=("fb",), as_of="2026-12-19")
            by_label2 = {e.label: e for e in run2.entries}
            self.assertEqual(by_label2["files.large.csv"].status, "degraded")
            self.assertEqual(by_label2["files.large.csv"].reason, "file_too_large_for_stream")
            self.assertEqual(by_label2["files.small.csv"].status, "degraded")
            self.assertEqual(by_label2["files.small.csv"].reason, "budget_capped")
            self.assertEqual(run2.cost.bytes_scanned, 0)


if __name__ == "__main__":
    unittest.main()
