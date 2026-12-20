"""Regressions for the review findings on the Semantic Bridge (PR #78)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tarel.runtime import TarelRuntime
from tarel.sdk import Tarel
from tarel.semantics import bridge_application
from tarel.semantics.errors import SemanticFailure
from tarel.semantics.model import SemanticMetric, model_targets
from tests.test_mcp_server import _build_synthetic_workspace
from tests.test_semantic_bridge import FLAT_OSSIE_YAML, _build_retail_graph
from tests.test_semantic_bridge_hardening import _deps, _metrics, _read


def _target(document, name: str) -> str:
    targets = model_targets(document.models)
    return next(target.id for _kind, target in targets if target.name == name)


class _Workspace(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.runtime = TarelRuntime(self.root / ".tarel")
        _build_retail_graph(self.runtime)
        self.client = Tarel(self.runtime.root)

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path


class WritebackReviewTests(_Workspace):
    def test_a_failing_write_restores_files_already_replaced(self) -> None:
        source = self.write("jaffle.ossie.yaml", FLAT_OSSIE_YAML)
        document = self.client.semantic.import_file("jaffle", source=source).document
        self.client.semantic.edit(
            "jaffle", _target(document, "orders"), {"description": "Reviewed"}, reason="owner"
        )
        proposal = self.client.semantic.propose("jaffle")
        stored = self.client.semantic.load("jaffle")
        real = bridge_application.write_source_files
        calls: list[int] = []

        def write_then_fail(doc, contents):
            calls.append(1)
            real(doc, contents)
            if len(calls) == 1:
                raise OSError("disk full after the first file")

        with (
            patch.object(bridge_application, "write_source_files", side_effect=write_then_fail),
            self.assertRaises(OSError),
        ):
            self.client.semantic.apply("jaffle", proposal.proposal_id, approval="owner")
        self.assertEqual(source.read_text(encoding="utf-8"), FLAT_OSSIE_YAML)
        self.assertEqual(self.client.semantic.load("jaffle"), stored)

    def test_description_and_synonyms_of_one_csv_row_form_one_patch(self) -> None:
        bundle = self.root / "glossary"
        bundle.mkdir()
        (bundle / "mapping.json").write_text(
            json.dumps(
                {
                    "source_id": "glossary",
                    "input": {"kind": "csv", "file": "terms.csv", "delimiter": ";"},
                    "identity": ["id"],
                    "fields": {"name": "id", "description": "definition", "synonyms": "aliases"},
                    "write": {"mode": "propose", "allow": ["description", "synonyms"]},
                }
            ),
            encoding="utf-8",
        )
        (bundle / "terms.csv").write_text(
            "id;definition;aliases\nREV;Old text;old\n", encoding="utf-8"
        )
        document = self.client.semantic.import_file(
            "glossary", source=bundle, format_name="declarative"
        ).document
        self.client.semantic.edit(
            "glossary",
            _target(document, "REV"),
            {"description": "New text", "synonyms": ["sales", "umsatz"]},
            reason="owner",
        )
        proposal = self.client.semantic.propose("glossary")
        self.assertEqual(len(proposal.changes), 2)
        patched = dict(proposal.patched)["terms.csv"]
        self.assertEqual(patched, "id;definition;aliases\nREV;New text;sales|umsatz\n")

    def test_a_refresh_drops_the_override_of_a_vanished_field(self) -> None:
        source = self.write("jaffle.ossie.yaml", FLAT_OSSIE_YAML)
        document = self.client.semantic.import_file(
            "jaffle", source=source, graph="retail"
        ).document
        ordered_at = _target(document, "ordered_at")
        self.client.semantic.bind(
            "jaffle", target_id=ordered_at, keep_unbound=True, reason="not the order date"
        )
        removed = FLAT_OSSIE_YAML.replace(
            "      - name: ordered_at\n        is_time: true\n        expression:\n"
            "          dialects:\n            - dialect: ANSI_SQL\n"
            "              expression: ordered_at\n",
            "",
        )
        self.assertNotEqual(removed, FLAT_OSSIE_YAML)
        source.write_text(removed, encoding="utf-8")

        plan = self.client.semantic.plan("jaffle")
        self.assertIn(f"binding_override:{ordered_at}", plan.dropped)
        refreshed = self.client.semantic.import_file(
            "jaffle", source=source, graph="retail", replace=True
        ).document
        self.assertEqual(refreshed.binding_overrides, ())


CUBE = """\
cubes:
  - name: orders
    sql_table: analytics.orders
    dimensions:
      - {name: order_id, sql: "{CUBE}.order_id", type: number, primary_key: true}
      - {name: order_total, sql: "{CUBE}.order_total", type: number}
    measures:
      - {name: count, type: count}
      - {name: total, type: sum, sql: "${order_total}"}
"""


class ExportAndImpactReviewTests(_Workspace):
    def test_count_is_not_aggregated_twice_and_references_never_become_a_star(self) -> None:
        source = self.write("orders.cube.yaml", CUBE)
        self.client.semantic.import_file("orders", source=source, format_name="cube")
        export = self.client.semantic.export("orders", format_name="apache-ossie")
        content = export.files[0][1]
        self.assertIn("COUNT(*)", content)
        self.assertNotIn("COUNT(COUNT", content)
        self.assertNotIn("SUM(*)", content)
        codes = {(item.target_id.rsplit(":", 1)[-1], item.code) for item in export.losses}
        self.assertIn(("orders.total", "expression_has_references"), codes)

        roundtrip = self.client.semantic.export("orders", format_name="cube").files[0][1]
        self.assertNotIn("COUNT(*)", roundtrip)

    def test_an_object_change_keeps_dependency_free_metrics_unknown(self) -> None:
        source = self.write("orders.cube.yaml", CUBE)
        self.client.semantic.import_file(
            "orders", source=source, graph="retail", format_name="cube"
        )
        impact = self.client.semantic.impact(
            graph="retail", objects=["analytics.orders"], include_lineage=False
        )
        buckets = {item.name: item.bucket for item in impact.items if item.kind == "metric"}
        self.assertEqual(buckets["orders.count"], "unknown")

    def test_lineage_widens_impact_to_downstream_graph_objects(self) -> None:
        _state_root, client = _build_synthetic_workspace(self.root / "lineage")
        source = self.write(
            "view.ossie.json",
            json.dumps(
                {
                    "version": "0.3.0.dev0",
                    "name": "views",
                    "datasets": [
                        {
                            "name": "vw_revenue_by_region",
                            "source": "main.vw_revenue_by_region",
                            "fields": [{"name": "region", "expression": {"sql": "region"}}],
                            "metrics": [
                                {"name": "revenue", "expression": {"sql": "SUM(total_revenue)"}}
                            ],
                        }
                    ],
                }
            ),
        )
        client.semantic.import_file("views", source=source, graph="retail")
        impact = client.semantic.impact(graph="retail", objects=["main.fact_sales"])
        widened = [item.label for item in impact.starts if item.evidence == "lineage"]
        self.assertIn("main.vw_revenue_by_region", widened)
        self.assertTrue(any(item.kind == "metric" for item in impact.items))


class DependencyReviewTests(unittest.TestCase):
    def _ossie(self, fields: list[dict[str, object]], metrics=()) -> dict[str, SemanticMetric]:
        document = _read(
            "apache-ossie",
            {
                "m.json": json.dumps(
                    {
                        "version": "0.3.0.dev0",
                        "name": "m",
                        "datasets": [
                            {
                                "name": "orders",
                                "source": "analytics.orders",
                                "fields": fields,
                                "metrics": list(metrics),
                            }
                        ],
                    }
                )
            },
        )
        return {target.name: target for _kind, target in model_targets(document.models)}

    def test_a_computed_field_keeps_its_same_named_physical_input(self) -> None:
        targets = self._ossie(
            [{"name": "order_total", "expression": {"sql": "COALESCE(order_total, 0)"}}]
        )
        self.assertEqual(
            _deps(targets["order_total"]), [("column", "orders.order_total", False)]
        )

    def test_comment_markers_inside_literals_do_not_hide_columns(self) -> None:
        targets = self._ossie(
            [
                {
                    "name": "flagged",
                    "expression": {
                        "sql": "CASE WHEN customer_id = 'a--b' THEN order_total "
                        "WHEN note = 'http://x' THEN fee ELSE 0 END -- trailing comment"
                    },
                }
            ]
        )
        references = sorted(item.reference for item in targets["flagged"].dependencies)
        self.assertEqual(
            references,
            ["orders.customer_id", "orders.fee", "orders.note", "orders.order_total"],
        )

    def test_unqualified_measure_references_resolve_in_their_own_cube(self) -> None:
        cube = """\
cubes:
  - name: a
    sql_table: s.a
    measures:
      - {name: revenue, type: sum, sql: "{CUBE}.amount"}
      - {name: doubled, type: number, sql: "${revenue} * 2"}
  - name: b
    sql_table: s.b
    measures:
      - {name: revenue, type: sum, sql: "{CUBE}.amount"}
      - {name: doubled, type: number, sql: "${revenue} * 2"}
"""
        metrics = _metrics(_read("cube", {"model.yml": cube}))
        self.assertEqual(_deps(metrics["a.doubled"]), [("metric", "a.revenue", True)])
        self.assertEqual(_deps(metrics["b.doubled"]), [("metric", "b.revenue", True)])


class ReaderReviewTests(unittest.TestCase):
    def test_malformed_glossary_json_is_a_semantic_failure(self) -> None:
        mapping = json.dumps(
            {
                "source_id": "g",
                "input": {"kind": "json", "file": "rows.json"},
                "identity": ["id"],
                "fields": {"name": "id"},
            }
        )
        with self.assertRaises(SemanticFailure) as raised:
            _read("declarative", {"mapping.json": mapping, "rows.json": "{bad"})
        self.assertEqual(raised.exception.code, "invalid_semantic_mapping")

    def test_plain_malloy_sources_stay_separate(self) -> None:
        text = (
            "source: a is duckdb.table('x.a')\n"
            "source: b is duckdb.table('x.b') extend {\n"
            "  dimension: d is c\n"
            "}\n"
        )
        document = _read("malloy", {"m.malloy": text})
        datasets = {item.name: item for model in document.models for item in model.datasets}
        self.assertEqual(sorted(datasets), ["a", "b"])
        self.assertEqual(datasets["a"].source, "x.a")
        self.assertEqual([item.name for item in datasets["b"].fields], ["d"])
        self.assertEqual(datasets["a"].fields, ())


class BindingReviewTests(_Workspace):
    def test_column_dependencies_of_a_qualified_dataset_bind(self) -> None:
        bundle = self.root / "glossary"
        bundle.mkdir()
        (bundle / "mapping.json").write_text(
            json.dumps(
                {
                    "source_id": "glossary",
                    "input": {"kind": "csv", "file": "terms.csv", "delimiter": ";"},
                    "identity": ["id"],
                    "fields": {"name": "id"},
                    "binding": {"object": "table", "field": "column"},
                }
            ),
            encoding="utf-8",
        )
        (bundle / "terms.csv").write_text(
            "id;table;column\nREV;analytics.orders;order_total\n", encoding="utf-8"
        )
        document = self.client.semantic.import_file(
            "glossary", source=bundle, graph="retail", format_name="declarative"
        ).document
        metric = next(item for model in document.models for item in model.metrics)
        self.assertTrue(metric.dependencies)
        self.assertTrue(all(item.graph_node_id for item in metric.dependencies))
        impact = self.client.semantic.impact(
            graph="retail", fields=["analytics.orders.order_total"], include_lineage=False
        )
        buckets = {item.name: item.bucket for item in impact.items if item.kind == "metric"}
        self.assertEqual(buckets[metric.name], "affected")


if __name__ == "__main__":
    unittest.main()
