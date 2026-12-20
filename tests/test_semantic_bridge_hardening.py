"""Edge cases found while hardening the Semantic Bridge: readers, writeback, runs, retrieval."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tarel.cli import main
from tarel.context.application import compile_context_use_case
from tarel.retrieval.search_application import search_graph_use_case
from tarel.runtime import TarelRuntime
from tarel.sdk import Tarel
from tarel.semantics.errors import SemanticFailure
from tarel.semantics.model import SemanticMetric, model_targets
from tarel.semantics.readers import read_semantic_import
from tarel.semantics.source import SemanticSourceBundle, SemanticSourceFile
from tarel.semantics.writeback import build_proposal
from tests.test_semantic_bridge import FLAT_OSSIE_YAML, _build_retail_graph


def _read(format_name: str, files: dict[str, str]):
    bundle = SemanticSourceBundle(
        files=tuple(SemanticSourceFile(path, text) for path, text in files.items())
    )
    return read_semantic_import("t", graph=None, source=bundle, format_name=format_name)


def _metrics(document) -> dict[str, SemanticMetric]:
    return {item.name: item for model in document.models for item in model.metrics}


def _deps(metric: SemanticMetric) -> list[tuple[str, str, bool]]:
    return [(item.kind, item.reference, item.target_id is not None) for item in metric.dependencies]


METRICFLOW = """\
semantic_models:
  - name: orders
    model: ref('orders')
    defaults: {agg_time_dimension: ordered_at}
    entities: [{name: order_id, type: primary}]
    dimensions:
      - {name: ordered_at, type: time, type_params: {time_granularity: day}}
      - {name: is_food, type: categorical}
    measures:
      - {name: revenue, agg: sum, expr: amount}
      - {name: balance, agg: sum, expr: balance}
      - {name: customers, agg: count_distinct, expr: customer_id}
metrics:
  - {name: revenue, type: simple, type_params: {measure: revenue}}
  - name: food_revenue
    type: simple
    type_params:
      measure: {name: revenue, filter: "{{ Dimension('order_id__is_food') }} = true"}
  - {name: revenue_mtd, type: cumulative, type_params: {measure: revenue, grain_to_date: month}}
  - name: visit_to_buy
    type: conversion
    type_params:
      conversion_type_params: {entity: order_id, base_measure: customers,
                               conversion_measure: customers}
  - {name: odd, type: banana}
"""


class MetricFlowEdgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.document = _read("metricflow", {"orders.yml": METRICFLOW})
        self.metrics = _metrics(self.document)

    def test_measure_inputs_resolve_to_the_measure_not_a_same_named_metric(self) -> None:
        self.assertEqual(_deps(self.metrics["revenue"]), [("metric", "orders.revenue", True)])
        self.assertEqual(
            _deps(self.metrics["revenue_mtd"]), [("metric", "orders.revenue", True)]
        )

    def test_measure_named_like_its_column_keeps_the_column_dependency(self) -> None:
        self.assertEqual(
            _deps(self.metrics["orders.balance"]), [("column", "orders.balance", False)]
        )

    def test_conversion_measures_and_measure_filters_are_dependencies(self) -> None:
        self.assertEqual(
            _deps(self.metrics["visit_to_buy"]), [("metric", "orders.customers", True)]
        )
        food = self.metrics["food_revenue"]
        self.assertIn("is_food", " ".join(food.filters))
        self.assertIn(("field", "orders.is_food", True), _deps(food))

    def test_unknown_metric_type_is_reported(self) -> None:
        codes = [item.code for item in self.document.diagnostics]
        self.assertIn("metricflow_metric_type_unknown", codes)
        self.assertIsNone(self.metrics["odd"].kind)

    def test_non_mapping_file_is_an_error_not_a_crash(self) -> None:
        document = _read("metricflow", {"m.yml": "- just a list\n"})
        self.assertFalse(document.complete)
        self.assertIn("source_file_unreadable", [item.code for item in document.diagnostics])


LOOKML = """\
view: orders {
  sql_table_name: analytics.orders ;;
  dimension: id { primary_key: yes type: number sql: ${TABLE}.id ;; }
  dimension: amount_net {
    type: number
    sql: ${TABLE}.amount
         - ${TABLE}.tax ;;
  }
  measure: total_net { type: sum sql: ${amount_net} ;; filters: [status: "complete"] }
}
view: +orders {
  dimension: extra { sql: ${TABLE}.extra ;; }
  measure: total_net { type: sum sql: ${amount_net} ;; }
}
view: +ghost { dimension: x { sql: ${TABLE}.x ;; } }
"""


class LookMLAndMalloyEdgeTests(unittest.TestCase):
    def test_refinements_fold_into_their_base_view(self) -> None:
        document = _read("lookml", {"orders.view.lkml": LOOKML})
        datasets = [item for model in document.models for item in model.datasets]
        self.assertEqual([item.name for item in datasets], ["orders"])
        self.assertEqual([item.name for item in datasets[0].fields], ["id", "amount_net", "extra"])
        total = _metrics(document)["orders.total_net"]
        self.assertEqual(total.filters, ())  # the refinement's later definition wins
        codes = [item.code for item in document.diagnostics]
        self.assertIn("lookml_refinement_merged", codes)
        self.assertIn("lookml_refinement_without_base", codes)

    def test_multiline_sql_keeps_both_columns(self) -> None:
        document = _read("lookml", {"orders.view.lkml": LOOKML})
        field = next(
            item
            for _kind, item in model_targets(document.models)
            if item.name == "amount_net"
        )
        references = [item.reference for item in field.dependencies]  # type: ignore[union-attr]
        self.assertEqual(references, ["orders.amount", "orders.tax"])

    def test_unclosed_lookml_and_malloy_blocks_fail_loudly(self) -> None:
        with self.assertRaises(SemanticFailure) as lookml:
            _read("lookml", {"bad.lkml": "view: orders {\n  dimension: id { sql: x ;;\n"})
        self.assertEqual(lookml.exception.code, "invalid_lookml")
        with self.assertRaises(SemanticFailure) as malloy:
            _read("malloy", {"bad.malloy": "source: o is duckdb.table('x') extend {\n"})
        self.assertEqual(malloy.exception.code, "invalid_malloy")

    def test_malloy_multiline_definitions_stay_separate(self) -> None:
        source = """\
source: orders is duckdb.table('analytics.orders') extend {
  dimension:
    net is amount - tax
    size_band is
      pick 'small' when amount < 10
      pick 'large' when amount >= 10
  measure:
    total_net is net.sum()
    avg_ticket is total_net / count()
}
"""
        document = _read("malloy", {"orders.malloy": source})
        fields = {
            item.name: item
            for _kind, item in model_targets(document.models)
            if _kind == "field"
        }
        self.assertEqual(sorted(fields), ["net", "size_band"])
        size_band = [item.reference for item in fields["size_band"].dependencies]  # type: ignore[union-attr]
        self.assertEqual(size_band, ["orders.amount"])
        metrics = _metrics(document)
        self.assertEqual(metrics["orders.total_net"].source_aggregation, "sum")
        self.assertEqual(metrics["orders.avg_ticket"].kind, "calculated")


class TmdlEdgeTests(unittest.TestCase):
    def test_object_outside_a_table_is_a_warning(self) -> None:
        document = _read("tmdl", {"tables/x.tmdl": "table X\n\tcolumn a\n  measure m = 1\n"})
        self.assertIn(
            "tmdl_object_outside_table", [item.code for item in document.diagnostics]
        )

    def test_fenced_measure_and_quoted_relationship_columns(self) -> None:
        table = (
            "table 'Internet Sales'\n"
            "\tmeasure 'Total Sales' = SUM('Internet Sales'[SalesAmount])\n"
            "\tmeasure 'Sales YoY' = ```\n"
            "\t\t\tVAR prev = CALCULATE([Total Sales], SAMEPERIODLASTYEAR('Date'[Date]))\n"
            "\t\t\tRETURN DIVIDE([Total Sales] - prev, prev)\n"
            "\t\t\t```\n"
            "\tcolumn SalesAmount\n\t\tdataType: decimal\n\t\tsourceColumn: SalesAmount\n"
            "\tcolumn OrderDateKey\n\t\tdataType: int64\n\t\tsourceColumn: OrderDateKey\n"
        )
        date = "table Date\n\tcolumn DateKey\n\t\tsourceColumn: DateKey\n"
        relationship = (
            "relationship r1\n\tfromColumn: 'Internet Sales'.OrderDateKey\n"
            "\ttoColumn: Date.DateKey\n"
        )
        document = _read(
            "tmdl",
            {
                "tables/sales.tmdl": table,
                "tables/date.tmdl": date,
                "relationships.tmdl": relationship,
            },
        )
        yoy = _metrics(document)["Sales YoY"]
        self.assertIn(("metric", "Total Sales", True), _deps(yoy))
        relationship_target = document.models[0].relationships[0]
        self.assertEqual(
            (relationship_target.from_dataset, relationship_target.from_fields),
            ("Internet Sales", ("OrderDateKey",)),
        )


def _ossie_writeback(text: str, patches: dict[str, dict[str, object]]):
    """Import ``text`` as an Ossie file, overlay ``patches`` by target kind, build a proposal."""
    temporary = tempfile.TemporaryDirectory()
    root = Path(temporary.name)
    source = root / "m.yaml"
    source.write_bytes(text.encode("utf-8"))
    client = Tarel(root / ".tarel")
    document = client.semantic.import_file("t", source=source).document
    for kind, target in model_targets(document.models):
        if kind in patches:
            client.semantic.edit("t", target.id, patches[kind], reason="hardening test")
    return temporary, source, client, build_proposal(client.semantic.load("t"))


class WritebackYamlEdgeTests(unittest.TestCase):
    def test_block_scalars_are_replaced_and_block_lists_stay_block_lists(self) -> None:
        text = (
            'version: "0.3.0.dev0"\nname: m\ndatasets:\n  - name: orders\n'
            "    source: main.orders\n    description: |\n      Multi line\n      text.\n"
            "    ai_context:\n      synonyms:\n        - old one\n        - old two\n"
            "    fields:\n      - name: id\n        expression: {sql: id}\n"
        )
        temporary, _source, _client, proposal = _ossie_writeback(
            text, {"dataset": {"description": "New text", "synonyms": ["a", "b c"]}}
        )
        self.addCleanup(temporary.cleanup)
        diff = proposal.files[0].diff
        self.assertIn("+    description: New text\n", diff)
        self.assertIn("+        - a\n+        - b c\n", diff)
        self.assertNotIn("[a", diff)

    def test_crlf_and_bom_survive_inserted_keys(self) -> None:
        text = (
            '\ufeffversion: "0.3.0.dev0"\r\nname: m\r\ndatasets:\r\n  - name: orders # keep\r\n'
            "    source: main.orders\r\n    fields:\r\n      - name: id\r\n"
            "        expression:\r\n          sql: id\r\n"
        )
        temporary, _source, _client, proposal = _ossie_writeback(
            text, {"dataset": {"description": "Orders: one row per order"}}
        )
        self.addCleanup(temporary.cleanup)
        patched = dict(proposal.patched)["m.yaml"]
        self.assertTrue(patched.startswith("\ufeff"))
        self.assertIn(
            '  - name: orders # keep\r\n    description: "Orders: one row per order"\r\n', patched
        )
        self.assertNotIn("\n", patched.replace("\r\n", ""))

    def test_flow_mappings_get_json_style_pairs(self) -> None:
        text = (
            'version: "0.3.0.dev0"\nname: m\ndatasets:\n'
            "  - {name: orders, source: main.orders, fields: [{name: id, expression: {sql: id}}]}\n"
        )
        temporary, _source, _client, proposal = _ossie_writeback(
            text, {"field": {"description": "Order key"}}
        )
        self.addCleanup(temporary.cleanup)
        self.assertIn('{name: id, "description": "Order key", expression', proposal.files[0].diff)

    def test_anchors_and_aliases_are_never_patched(self) -> None:
        text = (
            'version: "0.3.0.dev0"\nname: m\ndatasets:\n  - name: orders\n'
            '    source: main.orders\n    description: &shared "Shared text"\n'
            "    fields:\n      - name: id\n        description: *shared\n"
            "        expression:\n          sql: id\n"
        )
        temporary, _source, _client, proposal = _ossie_writeback(
            text, {"dataset": {"description": "A"}, "field": {"description": "B"}}
        )
        self.addCleanup(temporary.cleanup)
        self.assertEqual(proposal.changes, ())
        self.assertEqual(
            sorted(item.reason for item in proposal.skipped),
            ["alias_not_writable", "anchor_not_writable"],
        )


class WritebackApplyAndRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "jaffle.ossie.yaml"
        self.source.write_text(FLAT_OSSIE_YAML, encoding="utf-8")
        self.client = Tarel(self.root / ".tarel")
        document = self.client.semantic.import_file("jaffle", source=self.source).document
        self.dataset_id = document.models[0].datasets[0].id
        self.client.semantic.edit(
            "jaffle", self.dataset_id, {"description": "Reviewed orders"}, reason="owner"
        )

    def test_a_tampered_proposal_record_cannot_write_other_content(self) -> None:
        proposal = self.client.semantic.propose("jaffle")
        store = self.client.runtime.semantic_import_store()
        record = store.load_record("jaffle", "proposals", proposal.proposal_id)
        record["patched"] = [{"path": "jaffle.ossie.yaml", "content": "evil: true\n"}]
        store.save_record("jaffle", "proposals", proposal.proposal_id, record)

        self.client.semantic.apply("jaffle", proposal.proposal_id, approval="maintainer")

        written = self.source.read_text(encoding="utf-8")
        self.assertNotIn("evil", written)
        self.assertIn("Reviewed orders", written)
        self.assertTrue(written.startswith("# Keep this header comment intact on writeback"))

    def test_failed_read_back_restores_files_and_import(self) -> None:
        proposal = self.client.semantic.propose("jaffle")
        before = self.source.read_bytes()
        stored = self.client.semantic.load("jaffle")
        with patch(
            "tarel.semantics.bridge_application._verify_applied",
            side_effect=SemanticFailure("semantic_writeback_unverified", "simulated"),
        ), self.assertRaises(SemanticFailure) as raised:
            self.client.semantic.apply("jaffle", proposal.proposal_id, approval="maintainer")
        self.assertEqual(raised.exception.code, "semantic_writeback_unverified")
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.client.semantic.load("jaffle"), stored)

    def test_run_keeps_a_complete_import_when_the_source_breaks(self) -> None:
        self.source.write_text("version: [unclosed\n", encoding="utf-8")
        result = self.client.semantic.run()
        self.assertEqual(result.items[0]["status"], "failed")
        self.assertEqual(result.items[0]["error"], "invalid_ossie")
        self.assertTrue(self.client.semantic.load("jaffle").complete)

        self.source.write_text('version: "0.3.0"\nname: x\nconcepts: []\n', encoding="utf-8")
        kept = self.client.semantic.run()
        self.assertEqual(kept.items[0]["status"], "incomplete_kept_previous")
        self.assertTrue(self.client.semantic.load("jaffle").complete)

    def test_concurrent_bridge_writer_fails_retryably(self) -> None:
        with patch(
            "tarel.semantics.bridge_application.file_lock",
            side_effect=TimeoutError("busy"),
        ), self.assertRaises(SemanticFailure) as raised:
            self.client.semantic.run()
        self.assertEqual(raised.exception.code, "semantic_bridge_busy")
        self.assertTrue(raised.exception.retryable)


class SemanticRetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.runtime = TarelRuntime(root / ".tarel")
        _build_retail_graph(self.runtime)
        source = root / "jaffle.ossie.yaml"
        source.write_text(FLAT_OSSIE_YAML, encoding="utf-8")
        Tarel(self.runtime.root).semantic.import_file(
            "jaffle", source=source, graph="retail"
        )

    def test_bm25_finds_imported_synonyms_and_marks_their_provenance(self) -> None:
        results = search_graph_use_case(
            "retail", "brutto_umsatz", mode="bm25", runtime=self.runtime
        )
        self.assertEqual([item.label for item in results.hits], ["analytics.orders"])
        reasons = " ".join(reason for hit in results.hits for reason in hit.reasons)
        reasons += " ".join(
            reason for hit in results.hits for field in hit.fields for reason in field.reasons
        )
        self.assertIn("imported_semantics", reasons)

    def test_bm25_respects_validated_only(self) -> None:
        strict = search_graph_use_case(
            "retail",
            "brutto_umsatz",
            mode="bm25",
            annotation_states=frozenset({"validated"}),
            runtime=self.runtime,
        )
        self.assertEqual(strict.hits, ())

    def test_lexical_context_selects_objects_through_imported_terms(self) -> None:
        result = compile_context_use_case("retail", "brutto_umsatz", runtime=self.runtime)
        payload = json.dumps(result.to_dict())
        self.assertIn("analytics.orders", payload)
        self.assertNotIn("brutto_umsatz", payload.replace('"query": "brutto_umsatz"', ""))


class FormatsTextTests(unittest.TestCase):
    def test_text_listing_shows_writeback_and_export_capabilities(self) -> None:
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["semantic", "formats"]), 0)
        lines = output.getvalue().splitlines()
        rows = {line.split("\t")[0]: line.split("\t")[1:3] for line in lines}
        self.assertEqual(rows["apache-ossie"], ["description,synonyms", "export"])
        self.assertEqual(rows["lookml"], ["no-writeback", "no-export"])


class SemanticTextOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        runtime = TarelRuntime(self.root / ".tarel")
        _build_retail_graph(runtime)
        source = self.root / "jaffle.ossie.yaml"
        source.write_text(FLAT_OSSIE_YAML, encoding="utf-8")
        client = Tarel(runtime.root)
        client.semantic.import_file("jaffle", source=source, graph="retail")
        client.semantic.import_file("jaffle-copy", source=source, graph="retail")
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def _text(self, *arguments: str) -> str:
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["semantic", *arguments]), 0)
        return output.getvalue()

    def test_show_prints_a_summary_not_the_json_payload(self) -> None:
        text = self._text("show", "jaffle")
        self.assertTrue(text.startswith("Semantic import: jaffle\nGraph: retail\n"))
        self.assertIn("  dataset orders -> ", text)
        self.assertIn("Review states: imported ", text)
        self.assertNotIn('"contract_version"', text)
        self.assertNotIn("Keep this header comment", text)
        self.assertIn("Keep this header comment", self._text("show", "jaffle", "--include-source"))

    def test_compare_export_and_run_have_text_layouts(self) -> None:
        compare = self._text("compare", "jaffle", "jaffle-copy")
        self.assertTrue(compare.startswith("Compare jaffle <-> jaffle-copy: equivalent\n"))
        export = self._text("export", "jaffle", "--target-format", "cube")
        self.assertTrue(export.startswith("Export jaffle -> cube\n"))
        self.assertIn("Losses: ", export)
        run = self._text("run")
        self.assertIn("  jaffle\tunchanged", run)
        for text in (compare, export, run):
            self.assertFalse(text.lstrip().startswith("{"))


if __name__ == "__main__":
    unittest.main()
