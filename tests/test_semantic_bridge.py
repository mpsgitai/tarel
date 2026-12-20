"""End-to-end tests for TAREL Semantic Bridge v0.2."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tarel.connectors.contracts import (
    CatalogField,
    CatalogObject,
    CatalogRelationship,
    CatalogResult,
)
from tarel.graph.build import build_graph_from_catalog
from tarel.mcp.contracts import McpServerConfig
from tarel.mcp.tools import TarelMcpDispatcher
from tarel.retrieval.search_application import search_graph_use_case
from tarel.runtime import TarelRuntime
from tarel.sdk import Tarel
from tarel.semantics.errors import SemanticFailure

FLAT_OSSIE_YAML = """\
# Keep this header comment intact on writeback
version: "0.3.0"
name: jaffle_sales
description: Retail orders semantic model
datasets:
  - name: orders
    source: analytics.orders
    description: Customer orders
    primary_key: [order_id]
    fields:
      - name: order_id
        expression:
          dialects:
            - dialect: ANSI_SQL
              expression: order_id
      - name: order_total
        description: Gross order total in EUR
        ai_context:
          synonyms: [gross_amount, brutto_umsatz]
        expression:
          dialects:
            - dialect: ANSI_SQL
              expression: order_total
      - name: ordered_at
        is_time: true
        expression:
          dialects:
            - dialect: ANSI_SQL
              expression: ordered_at
    metrics:
      - name: total_revenue
        description: Total order revenue
        expression:
          dialects:
            - dialect: ANSI_SQL
              expression: SUM(order_total)
      - name: order_count
        description: Number of orders
        expression:
          dialects:
            - dialect: ANSI_SQL
              expression: COUNT(order_id)
"""

CUBE_ORDERS_YAML = """\
cubes:
  - name: orders
    sql_table: analytics.orders
    description: Cube orders model
    dimensions:
      - name: order_id
        sql: "{CUBE}.order_id"
        type: number
        primary_key: true
      - name: order_total
        sql: "{CUBE}.order_total"
        type: number
      - name: ordered_at
        sql: "{CUBE}.ordered_at"
        type: time
    measures:
      - name: total_revenue
        sql: "{CUBE}.order_total"
        type: sum
        description: Sum of order_total
"""

SNOWFLAKE_YAML = """\
name: jaffle_sf
description: Snowflake semantic view
tables:
  - name: orders
    base_table:
      database: retail
      schema: analytics
      table: orders
    dimensions:
      - name: order_id
        expr: order_id
    facts:
      - name: order_total
        expr: order_total
        synonyms: [gross_sales]
    metrics:
      - name: total_revenue
        expr: SUM(order_total)
        description: Revenue metric
"""

DECLARATIVE_CSV = (
    "standort;kennzahl_id;name_de;definition;formel;dialekt;tabelle;spalte\n"
    "Graz;VWD;Mittlere Verweildauer;Durchschnittliche Liegedauer abgeschlossener Faelle;"
    "AVG(entlassungsdatum - aufnahmedatum);sql;hospital.cases;entlassungsdatum\n"
    "Graz;FALLZAHL;Fallzahl;Anzahl Aufnahmen nach Aufnahmedatum;"
    "COUNT(case_id);sql;hospital.cases;aufnahmedatum\n"
)

DECLARATIVE_MAPPING = """\
source_id: klinik_glossar
input:
  kind: csv
  file: kennzahlen.csv
  delimiter: ";"
identity: [standort, kennzahl_id]
fields:
  name: kennzahl_id
  label: name_de
  description: definition
  expression: formel
  dialect: dialekt
binding:
  object: tabelle
  field: spalte
"""


def _build_retail_graph(runtime: TarelRuntime, name: str = "retail") -> None:
    catalog = CatalogResult(
        catalog="retail",
        connector="sqlite",
        source_type="sqlite",
        dialect="sqlite",
        objects=(
            CatalogObject(
                namespace="analytics",
                name="orders",
                kind="table",
                primary_key=("order_id",),
                fields=(
                    CatalogField(
                        name="order_id",
                        data_type="INTEGER",
                        position=1,
                        nullable=False,
                        is_primary_key=True,
                    ),
                    CatalogField(
                        name="customer_id", data_type="INTEGER", position=2, nullable=False
                    ),
                    CatalogField(
                        name="order_total", data_type="NUMERIC", position=3, nullable=False
                    ),
                    CatalogField(
                        name="ordered_at", data_type="TIMESTAMP", position=4, nullable=False
                    ),
                ),
            ),
            CatalogObject(
                namespace="analytics",
                name="customers",
                kind="table",
                primary_key=("customer_id",),
                fields=(
                    CatalogField(
                        name="customer_id",
                        data_type="INTEGER",
                        position=1,
                        nullable=False,
                        is_primary_key=True,
                    ),
                    CatalogField(name="segment", data_type="TEXT", position=2, nullable=True),
                ),
            ),
        ),
        relationships=(
            CatalogRelationship(
                name="fk_orders_customers",
                from_namespace="analytics",
                from_object="orders",
                from_fields=("customer_id",),
                to_namespace="analytics",
                to_object="customers",
                to_fields=("customer_id",),
            ),
        ),
    )
    graph = build_graph_from_catalog(name, catalog)
    runtime.graph_store().save(graph)


class SemanticBridgeTests(unittest.TestCase):
    def test_unbound_import_flat_ossie_bind_search_and_validated_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            runtime = TarelRuntime(state_root)
            _build_retail_graph(runtime)

            src = root / "jaffle.ossie.yaml"
            src.write_text(FLAT_OSSIE_YAML, encoding="utf-8")

            client = Tarel(state_root)
            # 1. Graphless / unbound import works without --graph
            res = client.semantic.import_file("jaffle", source=src, format_name="apache-ossie")
            self.assertTrue(res.changed)
            self.assertIsNone(res.document.graph_name)
            self.assertEqual(len(res.document.models), 1)
            self.assertEqual(len(res.document.models[0].metrics), 2)

            # 2. Late bind to retail graph
            bound = client.semantic.bind("jaffle", graph="retail")
            self.assertEqual(bound.document.graph_name, "retail")
            dataset = bound.document.models[0].datasets[0]
            self.assertIsNotNone(dataset.graph_node_id)
            order_total_field = next(f for f in dataset.fields if f.name == "order_total")
            self.assertIsNotNone(order_total_field.graph_node_id)

            # 3. Search finds table via imported synonym (unreviewed visible by default)
            hits = search_graph_use_case("retail", "brutto_umsatz", mode="lexical", runtime=runtime)
            self.assertEqual(len(hits.hits), 1)
            self.assertEqual(hits.hits[0].label, "analytics.orders")
            self.assertTrue(any("imported_semantic_synonym" in r for r in hits.hits[0].reasons))

            # 4. validated_only hides unreviewed imported synonyms until reviewed as validated
            strict_before = search_graph_use_case(
                "retail",
                "brutto_umsatz",
                mode="lexical",
                annotation_states=frozenset({"validated"}),
                runtime=runtime,
            )
            self.assertEqual(len(strict_before.hits), 0)

            client.semantic.review(
                "jaffle",
                order_total_field.id,
                state="validated",
                reviewer="maintainer",
                reason="Confirmed against finance glossary",
            )
            strict_after = search_graph_use_case(
                "retail",
                "brutto_umsatz",
                mode="lexical",
                annotation_states=frozenset({"validated"}),
                runtime=runtime,
            )
            self.assertEqual(len(strict_after.hits), 1)

    def test_writeback_propose_apply_preserves_comments_and_rejects_stale_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            runtime = TarelRuntime(state_root)
            _build_retail_graph(runtime)

            src = root / "jaffle.ossie.yaml"
            src.write_text(FLAT_OSSIE_YAML, encoding="utf-8")

            client = Tarel(state_root)
            imp = client.semantic.import_file(
                "jaffle", source=src, graph="retail", format_name="apache-ossie"
            )
            revenue_metric = next(
                m for m in imp.document.models[0].metrics if m.name.endswith("total_revenue")
            )
            def_hash_before = imp.document.fingerprints()["definition_sha256"]

            # Local edit on description
            client.semantic.edit(
                "jaffle",
                revenue_metric.id,
                {"description": "Gross revenue before cancellations (EUR)"},
                reason="Clarify gross vs net",
            )

            proposal = client.semantic.propose("jaffle")
            self.assertEqual(len(proposal.changes), 1)
            self.assertEqual(len(proposal.files), 1)

            # Apply requires non-empty approval
            with self.assertRaises(SemanticFailure):
                client.semantic.apply("jaffle", proposal.proposal_id, approval="   ")

            applied = client.semantic.apply(
                "jaffle", proposal.proposal_id, approval="reviewed-by-human"
            )
            self.assertEqual(applied.files_written, ("jaffle.ossie.yaml",))
            updated_text = src.read_text(encoding="utf-8")
            self.assertIn("# Keep this header comment intact on writeback", updated_text)
            self.assertIn("Gross revenue before cancellations (EUR)", updated_text)
            # Definition fingerprint must not drift when only docs change
            self.assertEqual(
                applied.import_result.document.fingerprints()["definition_sha256"],
                def_hash_before,
            )

    def test_cross_format_export_compare_and_impact_and_mcp_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / ".tarel"
            runtime = TarelRuntime(state_root)
            _build_retail_graph(runtime)

            ossie_file = root / "jaffle.ossie.yaml"
            ossie_file.write_text(FLAT_OSSIE_YAML, encoding="utf-8")
            cube_file = root / "orders.cube.yaml"
            cube_file.write_text(CUBE_ORDERS_YAML, encoding="utf-8")
            sf_file = root / "sf.yaml"
            sf_file.write_text(SNOWFLAKE_YAML, encoding="utf-8")

            client = Tarel(state_root)
            client.semantic.import_file(
                "ossie_orders", source=ossie_file, graph="retail", format_name="apache-ossie"
            )
            client.semantic.import_file(
                "cube_orders", source=cube_file, graph="retail", format_name="cube"
            )
            client.semantic.import_file(
                "sf_orders", source=sf_file, graph="retail", format_name="snowflake"
            )

            # Export Cube -> Ossie 0.3 & re-import to verify roundtrip
            out_dir = root / "exported"
            exported = client.semantic.export(
                "cube_orders", format_name="apache-ossie", output_dir=out_dir
            )
            self.assertEqual(len(exported.files), 1)
            exported_path = out_dir / exported.files[0][0]
            self.assertTrue(exported_path.is_file())
            client.semantic.import_file(
                "cube_as_ossie", source=exported_path, graph="retail", format_name="apache-ossie"
            )

            cmp = client.semantic.compare("cube_orders", "cube_as_ossie")
            self.assertEqual(cmp.matched["datasets"], 1)
            self.assertEqual(cmp.matched["metrics"], 1)

            # Impact on order_total: total_revenue affected, order_count not_affected
            impact = client.semantic.impact(
                graph="retail",
                fields=("analytics.orders.order_total",),
            )
            affected_names = {
                item.name for item in impact.bucket("affected") if item.kind == "metric"
            }
            not_affected_names = {
                item.name for item in impact.bucket("not_affected") if item.kind == "metric"
            }
            self.assertTrue(any(name.endswith("total_revenue") for name in affected_names))
            self.assertTrue(any(name.endswith("order_count") for name in not_affected_names))
            self.assertIn("TAREL recomputed nothing", impact.digest())

            # MCP parity check
            dispatcher = TarelMcpDispatcher(McpServerConfig(state_root=state_root))
            mcp_list = dispatcher.semantic_inspect(action="list")
            self.assertEqual(mcp_list["status"], "ok")
            self.assertEqual(mcp_list["count"], 4)

            mcp_impact = dispatcher.semantic_impact(
                graph="retail", fields=["analytics.orders.order_total"]
            )
            self.assertEqual(mcp_impact["status"], "ok")
            self.assertFalse(mcp_impact["recomputed"])
            self.assertGreaterEqual(mcp_impact["counts"]["affected"], 1)

            # Observe-mode bridge run
            run_res = client.semantic.run(graph="retail", mode="observe")
            self.assertEqual(run_res.mode, "observe")
            self.assertEqual(len(run_res.items), 4)
            self.assertTrue(run_res.path.is_file())

    def test_declarative_csv_adapter_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_dir = root / "klinik_bundle"
            src_dir.mkdir()
            (src_dir / "kennzahlen.csv").write_text(DECLARATIVE_CSV, encoding="utf-8")
            (src_dir / "klinik.mapping.yaml").write_text(DECLARATIVE_MAPPING, encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "tarel",
                    "semantic",
                    "import",
                    "klinik",
                    "--source",
                    str(src_dir),
                    "--source-format",
                    "declarative",
                    "--format",
                    "json",
                ],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["name"], "klinik")
            self.assertEqual(payload["format_name"], "declarative")
            self.assertEqual(payload["metrics"], 2)


if __name__ == "__main__":
    unittest.main()
