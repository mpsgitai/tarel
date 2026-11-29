"""Token budgets and stateless cursors over compact payloads, compact search, repair candidates."""

import json
import os
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from test_focus import _fixture, _run_cli
from test_lineage_compact import _evidence, _hop, _ref, _trace

from tarel.budget import BudgetFailure, apply_budget, encode_cursor, estimate_tokens
from tarel.graph.contracts import GraphFailure
from tarel.graph.reads import graph_slice_use_case
from tarel.lineage.contracts import LineageFailure
from tarel.lineage.projection import LINEAGE_BUDGET
from tarel.lineage.traversal import UpstreamTrace, trace_upstream
from tarel.runtime import TarelRuntime
from tarel.sdk import Tarel
from tarel.workspaces.core import create_workspace, define_system


def _wide_trace(width: int = 12) -> UpstreamTrace:
    """A start fed by ``width`` tables, each with its own evidence file and description."""
    start = _ref("DW.mart.Sales", "table")
    job = _ref("etl.load_sales", "procedure", source="lineage:etl")
    sources = [
        _ref(
            f"DW.raw.Source{index:02d}", "table",
            description=f"Raw feed number {index} with a long explanation of its meaning.",
            description_kind="semantic_annotation",
        )
        for index in range(width)
    ]
    hops = (
        _hop("m", 1, job, start, "materializes_as",
             evidence=_evidence("/repo/models/manifest.json#proc", 1, 1)),
        *(
            _hop(f"c{index}", 2, item, job, "reads_from",
                 evidence=_evidence(f"/repo/models/source_{index:02d}.sql", 1, 9))
            for index, item in enumerate(sources)
        ),
    )
    return UpstreamTrace(
        query="DW.mart.Sales", start=start, hops=hops, origins=tuple(sources), warnings=(),
        truncated=False,
    )


class BudgetTests(TestCase):
    def test_estimate_is_four_characters_of_minified_json_per_token(self) -> None:
        self.assertEqual(estimate_tokens({"a": "xxxxxxxx"}), len('{"a":"xxxxxxxx"}') // 4)

    def test_without_budget_or_cursor_the_payload_is_unchanged(self) -> None:
        compact = _trace().to_compact_dict()

        self.assertEqual(_trace().to_compact_dict(budget_tokens=None, cursor=None), compact)

    def test_a_fitting_payload_only_reports_its_estimate(self) -> None:
        page = _trace().to_compact_dict(budget_tokens=10_000)

        self.assertFalse(page["truncated"])
        self.assertNotIn("truncated_reason", page)
        self.assertEqual(page["budget"]["dropped"], [])
        self.assertEqual(page["budget"]["estimated"], estimate_tokens(page))
        self.assertNotIn("cursor", page["next"])

    def test_evidence_goes_first_then_descriptions_then_rows(self) -> None:
        full = _wide_trace().to_compact_dict()
        size = estimate_tokens(full)
        without_evidence = _wide_trace().to_compact_dict(budget_tokens=size - 80)

        self.assertEqual(without_evidence["budget"]["dropped"], ["evidence"])
        self.assertNotIn("files", without_evidence)
        self.assertTrue(all("ev" not in edge for edge in without_evidence["edges"]))
        self.assertTrue(any("desc" in node for node in without_evidence["nodes"].values()))
        self.assertEqual(without_evidence["truncated_reason"], "budget")

        tight = _wide_trace().to_compact_dict(budget_tokens=200)
        self.assertEqual(tight["budget"]["dropped"], ["evidence", "descriptions", "items"])
        self.assertTrue(all("desc" not in node for node in tight["nodes"].values()))
        self.assertLessEqual(estimate_tokens(tight), 200)

    def test_cursor_pages_return_every_edge_once_in_order(self) -> None:
        full = _wide_trace().to_compact_dict()
        seen: list[tuple[str, str]] = []
        cursor = None
        for _page in range(20):
            page = _wide_trace().to_compact_dict(budget_tokens=260, cursor=cursor)
            seen.extend((edge["from"], edge["to"]) for edge in page["edges"])
            cursor = page["next"].get("cursor")
            if cursor is None:
                break

        self.assertIsNone(cursor)
        self.assertEqual(seen, [(edge["from"], edge["to"]) for edge in full["edges"]])

    def test_a_cut_page_names_only_the_nodes_and_files_it_still_uses(self) -> None:
        page = _wide_trace().to_compact_dict(budget_tokens=200)

        named = {page["start"], *(edge[key] for edge in page["edges"] for key in ("from", "to"))}
        self.assertEqual(set(page["nodes"]), named)
        self.assertLessEqual(set(page["origins"]), named)
        self.assertEqual(page["summary"]["nodes"], 14)

    def test_cursor_paging_is_deterministic(self) -> None:
        first = json.dumps(_wide_trace().to_compact_dict(budget_tokens=200), sort_keys=True)

        self.assertEqual(json.dumps(_wide_trace().to_compact_dict(budget_tokens=200),
                                    sort_keys=True), first)

    def test_a_cursor_from_a_changed_answer_is_stale(self) -> None:
        cursor = _wide_trace().to_compact_dict(budget_tokens=200)["next"]["cursor"]

        with self.assertRaises(BudgetFailure) as raised:
            _wide_trace(width=11).to_compact_dict(budget_tokens=200, cursor=cursor)

        self.assertEqual(raised.exception.code, "stale_cursor")
        self.assertTrue(raised.exception.retryable)

    def test_a_foreign_cursor_is_rejected(self) -> None:
        payload = _wide_trace().to_compact_dict()
        for cursor in ("not-base64!", encode_cursor(10_000, "x"), "e30"):
            with self.subTest(cursor=cursor), self.assertRaises(BudgetFailure) as raised:
                apply_budget(payload, LINEAGE_BUDGET, cursor=cursor)
            self.assertIn(raised.exception.code, {"invalid_cursor", "stale_cursor"})

    def test_a_budget_below_one_row_names_the_minimum(self) -> None:
        with self.assertRaises(BudgetFailure) as raised:
            _wide_trace().to_compact_dict(budget_tokens=64)

        minimum = raised.exception.details["minimum_tokens"]
        self.assertEqual(raised.exception.code, "budget_too_small")
        page = _wide_trace().to_compact_dict(budget_tokens=minimum)
        self.assertEqual(page["budget"]["kept"], 1)

    def test_tiny_or_non_integer_budgets_are_retryable_errors(self) -> None:
        for value in (10, 1.5, True):
            with self.subTest(value=value), self.assertRaises(BudgetFailure) as raised:
                apply_budget(_trace().to_compact_dict(), LINEAGE_BUDGET, budget_tokens=value)  # type: ignore[arg-type]
            self.assertEqual(raised.exception.code, "invalid_budget")


class LosslessCompactTests(TestCase):
    def test_shared_directories_are_named_once(self) -> None:
        compact = _wide_trace().to_compact_dict()

        self.assertEqual(compact["files_root"], "/repo/models/")
        self.assertEqual(compact["files"]["r1"], "manifest.json")

    def test_the_most_common_source_is_named_once(self) -> None:
        compact = _wide_trace().to_compact_dict()

        self.assertEqual(compact["default_src"], "graph:dw")
        self.assertEqual(compact["nodes"]["etl.load_sales"]["src"], "lineage:etl")
        self.assertNotIn("src", compact["nodes"]["DW.mart.Sales"])


class _State(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runtime = TarelRuntime(self.root / ".tarel")
        self.graph, self.lineage = _fixture()
        self.runtime.graph_store().save(self.graph)
        self.runtime.lineage_store().save(self.lineage)

    def cli(self, *arguments: str) -> tuple[int, str, str]:
        previous = Path.cwd()
        os.chdir(self.root)
        try:
            return _run_cli(list(arguments))
        finally:
            os.chdir(previous)


class CompactSearchTests(_State):
    def setUp(self) -> None:
        super().setUp()
        self.runtime.graph_store().save(replace(self.graph, name="copy"))
        self.runtime.workspace_store().save(
            define_system(create_workspace("estate"), "sales", graph_names=("demo", "copy"),
                          graphs={"demo": self.graph, "copy": replace(self.graph, name="copy")})
        )
        self.sdk = Tarel(self.root / ".tarel")

    def test_compact_hits_keep_answers_and_drop_fixed_cost(self) -> None:
        results = self.sdk.search.workspace("estate", "sales")

        compact = results.to_compact_dict(limit=20)
        full = results.to_dict()

        self.assertEqual(compact["graph_count"], 2)
        self.assertNotIn("graphs", compact)
        self.assertEqual(
            set(compact["inventory"]), {"after_filters", "objects", "role_coverage_pct"},
        )
        self.assertEqual([hit["ref"] for hit in compact["hits"]],
                         [hit["metadata"]["reference"] for hit in full["hits"]])
        for hit in compact["hits"]:
            self.assertNotIn(None, hit.values())
            self.assertNotIn("graph", hit)  # the label already starts with the graph
        self.assertFalse(compact["limit_reached"])
        self.assertLess(len(json.dumps(compact)), 0.6 * len(json.dumps(full, indent=2)))

    def test_a_hit_without_literal_matches_says_so(self) -> None:
        results = self.sdk.search.workspace("estate", "sales")
        semantic = replace(results.hits[0], matched_terms=())
        results = replace(results, hits=(semantic, *results.hits[1:]))

        hits = results.to_compact_dict()["hits"]

        self.assertEqual(hits[0]["matched"], [])
        self.assertNotIn("matched", hits[1])

    def test_inventory_can_be_left_out_in_either_view(self) -> None:
        results = self.sdk.search.workspace("estate", "sales")

        self.assertNotIn("inventory", results.to_compact_dict(include_inventory=False))
        self.assertNotIn("inventory", results.to_dict(include_inventory=False))
        self.assertIn("inventory", results.to_dict())

    def test_search_pages_by_hits(self) -> None:
        results = self.sdk.search.workspace("estate", "sales")
        everything = results.to_compact_dict()
        size = estimate_tokens({**everything, "hits": everything["hits"][:1]})

        page = results.to_compact_dict(budget_tokens=size + 40)

        self.assertLess(page["budget"]["kept"], len(everything["hits"]))
        self.assertIn("cursor", page["next"])

    def test_cli_compact_search_is_one_json_line(self) -> None:
        code, output, _errors = self.cli(
            "search", "--workspace", "estate", "sales", "--view", "compact", "--format", "json",
        )

        self.assertEqual(code, 0)
        self.assertEqual(output.count("\n"), 1)
        self.assertEqual(json.loads(output)["view"], "compact")


class BudgetCliTests(_State):
    def test_budget_needs_the_compact_json_view(self) -> None:
        for arguments in (
            ("lineage", "upstream", "Demo.mart.Sales", "--budget-tokens", "500"),
            ("lineage", "trace", "Demo.mart.Sales", "--budget-tokens", "500", "--format",
             "pretty"),
            ("lineage", "trace", "Demo.mart.Sales", "--budget-tokens", "500", "--format", "text"),
            ("search", "demo", "sales", "--view", "compact", "--budget-tokens", "500"),
        ):
            with self.subTest(arguments=arguments):
                code, _output, errors = self.cli(*arguments)
                self.assertEqual(code, 2)
                self.assertIn("invalid_budget_option", errors)

    def test_trace_and_focus_and_slice_accept_a_budget(self) -> None:
        self.cli("focus", "build", "sales", "--seed", "Demo.mart.Sales", "--lineage", "dbt-sales",
                 "--graph", "demo", "--format", "json")
        for arguments in (
            ("lineage", "trace", "Demo.mart.Sales"),
            ("focus", "show", "sales", "--view", "compact"),
            ("graph", "slice", "demo", "--object", "raw.Sales", "--view", "compact"),
            ("search", "demo", "sales", "--view", "compact"),
        ):
            with self.subTest(arguments=arguments):
                code, output, errors = self.cli(*arguments, "--budget-tokens", "5000",
                                                "--format", "json")
                self.assertEqual(code, 0, errors)
                self.assertEqual(json.loads(output)["budget"]["tokens"], 5000)


class SliceEdgeTests(TestCase):
    def test_edges_to_objects_on_other_pages_are_kept(self) -> None:
        from tarel.graph.projection import SLICE_BUDGET

        payload = {
            "edges": [{"from": "f:a.id", "rel": "references", "to": "f:b.a_id"}],
            "objects": [
                {"id": "o:a", "fields": [{"id": "f:a.id", "label": "id"}], "label": "x.a"},
                {"id": "o:b", "fields": [{"id": "f:b.a_id", "label": "a_id"}], "label": "x.b"},
            ],
            "truncated": False,
        }
        payload["objects"][0]["label"] = "x." + "a" * 300
        payload["objects"][1]["label"] = "x." + "b" * 300
        one = 200  # one object with its page overhead fits, two do not

        pages = [apply_budget(payload, SLICE_BUDGET, budget_tokens=one)]
        pages.append(apply_budget(payload, SLICE_BUDGET, budget_tokens=one,
                                  cursor=pages[0]["next"]["cursor"]))

        self.assertEqual([page["budget"]["kept"] for page in pages], [1, 1])
        self.assertTrue(all(page["edges"] == payload["edges"] for page in pages))


class CandidateTests(_State):
    def test_a_short_lineage_name_lists_the_qualified_ones(self) -> None:
        with self.assertRaises(LineageFailure) as raised:
            trace_upstream((self.lineage,), (self.graph,), "UnusedSales")

        details = raised.exception.details
        self.assertEqual(details.get("match"), "suffix")
        self.assertEqual([item["reference"] for item in details["candidates"]],
                         ["Demo.archive.UnusedSales"])
        self.assertIn("Demo.archive.UnusedSales", raised.exception.hint or "")

    def test_a_slice_object_without_namespace_lists_its_namespaces(self) -> None:
        with self.assertRaises(GraphFailure) as raised:
            graph_slice_use_case("demo", ("Sales",), runtime=self.runtime)

        self.assertEqual(raised.exception.code, "invalid_object_reference")
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(sorted(item["label"] for item in raised.exception.details["candidates"]),
                         ["mart.Sales", "raw.Sales"])

    def test_a_missing_slice_object_names_itself_and_its_namesakes(self) -> None:
        with self.assertRaises(GraphFailure) as raised:
            graph_slice_use_case("demo", ("raw.Sales", "gold.Sales"), runtime=self.runtime)

        self.assertEqual(raised.exception.code, "graph_object_not_found")
        self.assertEqual(raised.exception.details["missing"], ["gold.Sales"])
        self.assertIn("mart.Sales", str(raised.exception))
