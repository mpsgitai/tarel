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
from tarel.semantics.compare import compare_semantic_documents
from tarel.semantics.contracts import review_states
from tarel.semantics.errors import SemanticFailure
from tarel.semantics.model import SemanticMetric, model_targets
from tarel.semantics.projection import semantic_search_sources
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


CUBE_LOSSES = """\
cubes:
  - name: orders
    sql_table: analytics.orders
    dimensions:
      - {name: order_id, sql: "{CUBE}.order_id", type: number, primary_key: true}
    measures:
      - {name: visitors, type: count_distinct_approx, sql: "{CUBE}.customer_id"}
      - name: paid
        type: sum
        sql: "{CUBE}.order_total"
        filters: [{sql: "{CUBE}.status = 'paid'"}]
"""

METRICFLOW_AVERAGE = """\
semantic_models:
  - name: orders
    model: ref('orders')
    entities: [{name: order_id, type: primary}]
    measures:
      - {name: basket, agg: average, expr: order_total}
"""


def _two_models(ops_description: str) -> str:
    def model(name: str, description: str) -> dict[str, object]:
        return {
            "name": name,
            "datasets": [
                {
                    "name": "orders",
                    "source": f"{name}.orders",
                    "description": description,
                    "fields": [{"name": "order_id", "expression": {"sql": "order_id"}}],
                }
            ],
        }

    return json.dumps(
        {
            "version": "0.2.0.dev0",
            "semantic_model": [model("sales", "Sales orders"), model("ops", ops_description)],
        }
    )


class SecondReviewTests(_Workspace):
    def test_aggregation_aliases_export_and_unknown_tokens_are_losses(self) -> None:
        source = self.write("orders.yml", METRICFLOW_AVERAGE)
        self.client.semantic.import_file("mf", source=source, format_name="metricflow")
        content = self.client.semantic.export("mf", format_name="apache-ossie").files[0][1]
        self.assertIn("AVG(order_total)", content)

        source = self.write("orders.cube.yaml", CUBE_LOSSES)
        self.client.semantic.import_file("losses", source=source, format_name="cube")
        export = self.client.semantic.export("losses", format_name="apache-ossie")
        codes = {(item.target_id.rsplit(":", 1)[-1], item.code) for item in export.losses}
        self.assertIn(("orders.visitors", "aggregation_not_portable"), codes)

    def test_snowflake_export_reports_dropped_metric_filters(self) -> None:
        source = self.write("orders.cube.yaml", CUBE_LOSSES)
        self.client.semantic.import_file("losses", source=source, format_name="cube")
        export = self.client.semantic.export("losses", format_name="snowflake")
        codes = {(item.target_id.rsplit(":", 1)[-1], item.code) for item in export.losses}
        self.assertIn(("orders.paid", "filters_not_supported"), codes)

    def test_a_touched_metric_over_an_unresolved_field_stays_unknown(self) -> None:
        source = self.write(
            "net.ossie.json",
            json.dumps(
                {
                    "version": "0.3.0.dev0",
                    "name": "net",
                    "datasets": [
                        {
                            "name": "orders",
                            "source": "analytics.orders",
                            "fields": [
                                {"name": "order_total", "expression": {"sql": "order_total"}},
                                {"name": "net", "expression": {"sql": "gross - rebate"}},
                            ],
                            "metrics": [
                                {"name": "net_revenue", "expression": {"sql": "SUM(net)"}}
                            ],
                        }
                    ],
                }
            ),
        )
        self.client.semantic.import_file("net", source=source, graph="retail")
        impact = self.client.semantic.impact(
            graph="retail", fields=["analytics.orders.order_total"], include_lineage=False
        )
        buckets = {item.name: item.bucket for item in impact.items}
        self.assertEqual(buckets["orders.net_revenue"], "unknown")
        self.assertEqual(buckets["net"], "unknown")

    def test_a_metric_over_an_unchanged_bound_column_is_not_affected(self) -> None:
        source = self.write("jaffle.ossie.yaml", FLAT_OSSIE_YAML)
        self.client.semantic.import_file("jaffle", source=source, graph="retail")
        impact = self.client.semantic.impact(
            graph="retail", fields=["analytics.orders.ordered_at"], include_lineage=False
        )
        buckets = {item.name: item.bucket for item in impact.items if item.kind == "metric"}
        self.assertEqual(buckets["orders.total_revenue"], "not_affected")

    def test_rejected_terms_never_feed_retrieval(self) -> None:
        source = self.write("jaffle.ossie.yaml", FLAT_OSSIE_YAML)
        document = self.client.semantic.import_file(
            "jaffle", source=source, graph="retail"
        ).document
        self.client.semantic.review(
            "jaffle",
            _target(document, "order_total"),
            state="rejected",
            reviewer="owner",
            reason="wrong synonyms",
        )
        terms = semantic_search_sources([self.client.semantic.load("jaffle")])
        texts = {text for entries in terms.values() for _reason, text, _weight in entries}
        self.assertFalse(any("brutto_umsatz" in text for text in texts))
        self.assertTrue(any("Total order revenue" in text for text in texts))

    def test_unreviewed_withdraws_a_review(self) -> None:
        source = self.write("jaffle.ossie.yaml", FLAT_OSSIE_YAML)
        document = self.client.semantic.import_file("jaffle", source=source).document
        target = _target(document, "orders")
        self.client.semantic.review(
            "jaffle", target, state="validated", reviewer="owner", reason="checked"
        )
        withdrawn = self.client.semantic.review(
            "jaffle", target, state="unreviewed", reviewer="owner", reason="re-open"
        ).document
        self.assertEqual(withdrawn.reviews, ())
        self.assertEqual(review_states(withdrawn).get(target, "imported"), "imported")
        with self.assertRaises(SemanticFailure) as raised:
            self.client.semantic.review(
                "jaffle", target, state="unreviewed", reviewer="owner", reason="again"
            )
        self.assertEqual(raised.exception.code, "semantic_review_not_found")

    def test_resubmitting_the_local_value_resolves_a_conflict(self) -> None:
        source = self.write("jaffle.ossie.yaml", FLAT_OSSIE_YAML)
        document = self.client.semantic.import_file("jaffle", source=source).document
        target = _target(document, "orders")
        self.client.semantic.edit("jaffle", target, {"description": "Local"}, reason="owner")
        source.write_text(
            FLAT_OSSIE_YAML.replace("Customer orders", "Upstream orders"), encoding="utf-8"
        )
        refreshed = self.client.semantic.import_file("jaffle", source=source, replace=True)
        self.assertEqual(review_states(refreshed.document)[target], "conflict")

        resolved = self.client.semantic.edit(
            "jaffle", target, {"description": "Local"}, reason="keep local"
        ).document
        (edit,) = resolved.edits
        self.assertEqual(edit.status, "active")
        self.assertEqual(edit.base_description, "Upstream orders")
        self.assertEqual(review_states(resolved)[target], "edited")

    def test_compare_keeps_same_named_datasets_of_different_models_apart(self) -> None:
        left = _read("apache-ossie", {"m.json": _two_models("Ops orders")})
        right = _read("apache-ossie", {"m.json": _two_models("Changed ops orders")})
        self.assertEqual(len(left.models), 2)
        comparison = compare_semantic_documents(left, right)
        labels = [item["element"] for item in comparison.differences]
        self.assertEqual(labels, ["ops/orders"])
        self.assertEqual(comparison.matched["datasets"], 2)
        self.assertEqual(comparison.matched["datasets"], 2)


class ThirdReviewTests(_Workspace):
    def _ossie(self, name: str, payload: dict[str, object]) -> Path:
        return self.write(f"{name}.ossie.json", json.dumps({"version": "0.3.0.dev0", **payload}))

    def test_an_object_change_reaches_metrics_that_read_its_columns_directly(self) -> None:
        source = self._ossie(
            "direct",
            {
                "name": "direct",
                "datasets": [
                    {
                        "name": "orders",
                        "source": "analytics.orders",
                        "metrics": [
                            {"name": "revenue", "expression": {"sql": "SUM(order_total)"}}
                        ],
                    }
                ],
            },
        )
        self.client.semantic.import_file("direct", source=source, graph="retail")
        impact = self.client.semantic.impact(
            graph="retail", objects=["analytics.orders"], include_lineage=False
        )
        buckets = {item.name: item.bucket for item in impact.items if item.kind == "metric"}
        self.assertEqual(buckets["orders.revenue"], "unknown")
        unrelated = self.client.semantic.impact(
            graph="retail", objects=["analytics.customers"], include_lineage=False
        )
        self.assertNotIn(
            "unknown", {item.bucket for item in unrelated.items if item.kind == "metric"}
        )

    def test_query_backed_cubes_export_as_sql(self) -> None:
        cube = (
            "cubes:\n  - name: paid\n    sql: SELECT * FROM analytics.orders WHERE paid\n"
            "    measures:\n      - {name: count, type: count}\n"
        )
        source = self.write("paid.cube.yaml", cube)
        self.client.semantic.import_file("paid", source=source, format_name="cube")
        content = self.client.semantic.export("paid", format_name="cube").files[0][1]
        self.assertIn("sql: SELECT * FROM analytics.orders WHERE paid", content)
        self.assertNotIn("sql_table", content)
        snowflake = self.client.semantic.export("paid", format_name="snowflake")
        self.assertIn("base_table_not_portable", {item.code for item in snowflake.losses})
        self.assertNotIn("base_table", snowflake.files[0][1])

    def test_models_with_colliding_file_stems_export_to_distinct_files(self) -> None:
        def model(name: str) -> dict[str, object]:
            return {"name": name, "datasets": [{"name": "orders", "source": "s.orders"}]}

        source = self.write(
            "two.ossie.json",
            json.dumps(
                {
                    "version": "0.2.0.dev0",
                    "semantic_model": [model("sales/a"), model("sales-a")],
                }
            ),
        )
        self.client.semantic.import_file("two", source=source)
        paths = [path for path, _content in self.client.semantic.export(
            "two", format_name="apache-ossie"
        ).files]
        self.assertEqual(paths, ["sales-a.ossie.yaml", "sales-a-2.ossie.yaml"])

    def test_composite_identities_with_slashes_stay_distinct(self) -> None:
        mapping = json.dumps(
            {
                "source_id": "g",
                "input": {"kind": "csv", "file": "terms.csv", "delimiter": ";"},
                "identity": ["site", "code"],
                "fields": {"name": "code"},
            }
        )
        rows = "site;code\na/b;c\na;b/c\n"
        document = _read("declarative", {"mapping.json": mapping, "terms.csv": rows})
        names = sorted(item.name for model in document.models for item in model.metrics)
        self.assertEqual(names, ["a%2Fb/c", "a/b%2Fc"])
        codes = {item.code for item in document.diagnostics}
        self.assertNotIn("mapping_identity_duplicate", codes)


if __name__ == "__main__":
    unittest.main()
