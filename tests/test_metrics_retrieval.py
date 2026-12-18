from __future__ import annotations

import json
import os
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from metrics_fixture import GRAPH, pin_revenue, shop_runtime

from tarel.cli import main
from tarel.context.application import (
    compile_workspace_context_prefix_use_case,
    compile_workspace_context_use_case,
)
from tarel.context.compiler import ContextFailure
from tarel.mcp import McpServerConfig, TarelMcpDispatcher
from tarel.metrics.application import (
    list_metrics_use_case,
    pin_metric_use_case,
    review_metric_use_case,
)
from tarel.retrieval.search_application import search_workspace_use_case
from tarel.workspaces.application import define_workspace_zone_use_case


class MetricRetrievalTests(TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.root = Path(self._temp.name) / ".tarel"
        self.runtime = shop_runtime(self.root)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _search(self, query: str, **options: object) -> dict[str, object]:
        return search_workspace_use_case(
            "shop", query, runtime=self.runtime, **options  # type: ignore[arg-type]
        ).to_dict()

    def _context(self, query: str, **options: object) -> dict[str, object]:
        return compile_workspace_context_use_case(
            "shop", query, runtime=self.runtime, **options  # type: ignore[arg-type]
        ).to_dict()

    def test_payloads_without_metrics_have_no_metric_keys(self) -> None:
        search = self._search("revenue by currency")
        context = self._context("revenue by currency")
        self.assertNotIn("scoped_metrics", search)
        self.assertNotIn("scoped_metrics", context["stable"])  # type: ignore[operator]
        compact = search_workspace_use_case(
            "shop", "revenue", runtime=self.runtime
        ).to_compact_dict()
        self.assertNotIn("scoped_metrics", compact)

    def test_unrelated_query_is_byte_identical_after_pinning(self) -> None:
        before_search = self._search("order date")
        before_context = self._context("order date", max_objects=1, seed_limit=1)
        pin_revenue(self.runtime)
        self.assertEqual(self._search("order date"), before_search)
        # The selected order-lines table carries a revenue metric: it is added, nothing else moves.
        after = self._context("order date", max_objects=1, seed_limit=1)
        stable = after["stable"]
        assert isinstance(stable, dict)
        anchors = stable.pop("scoped_metrics")
        self.assertEqual([item["id"] for item in anchors], ["retail.finance.revenue"])
        self.assertEqual(stable["objects"], before_context["stable"]["objects"])  # type: ignore[index]

    def test_competing_definitions_are_all_returned(self) -> None:
        pin_revenue(self.runtime)
        anchors = self._search("revenue by month")["scoped_metrics"]
        assert isinstance(anchors, list)
        self.assertEqual(
            [(item["id"], item["alternatives"]) for item in anchors],
            [
                ("retail.finance.revenue", ["retail.ecommerce.revenue"]),
                ("retail.ecommerce.revenue", ["retail.finance.revenue"]),
            ],
        )
        self.assertIn("Group or filter by currency_code", anchors[0]["guardrails"][0])
        zone_only = self._search("revenue", zones=("ecommerce",))["scoped_metrics"]
        self.assertEqual([item["id"] for item in zone_only], ["retail.ecommerce.revenue"])

    def test_zone_selection_hides_definitions_from_other_zones_on_shared_objects(self) -> None:
        pin_revenue(self.runtime)
        define_workspace_zone_use_case(
            "shop", "retail", "ecommerce",
            object_references=(f"{GRAPH}:mart.fact_web_orders", f"{GRAPH}:mart.fact_order_lines"),
            runtime=self.runtime,
        )
        anchors = self._search("revenue", zones=("ecommerce",))["scoped_metrics"]
        self.assertEqual([item["id"] for item in anchors], ["retail.ecommerce.revenue"])
        stable = self._context("revenue", zones=("ecommerce",))["stable"]
        self.assertEqual(
            [item["id"] for item in stable["scoped_metrics"]],  # type: ignore[index]
            ["retail.ecommerce.revenue"],
        )

    def test_compact_budget_drops_metric_guardrails_with_descriptions(self) -> None:
        pin_metric_use_case(
            "shop", name="Revenue", object_ref=f"{GRAPH}:mart.fact_order_lines",
            fields=("net_amount",), default_aggregation="SUM", additivity="additive",
            caveats=tuple(f"Caveat {index}: " + "long explanation " * 12 for index in range(32)),
            runtime=self.runtime,
        )
        result = search_workspace_use_case("shop", "revenue", runtime=self.runtime)
        self.assertIn("guardrails", result.to_compact_dict()["scoped_metrics"][0])
        compact = result.to_compact_dict(budget_tokens=1000)
        self.assertIn("descriptions", compact["budget"]["dropped"])
        self.assertLessEqual(compact["budget"]["estimated"], 1000)
        anchors = compact["scoped_metrics"]
        self.assertEqual([item["id"] for item in anchors], ["revenue"])
        self.assertNotIn("guardrails", anchors[0])
        self.assertGreater(anchors[0]["guardrails_omitted"], 30)

    def test_an_alias_of_one_definition_still_lists_the_competing_ones(self) -> None:
        pin_revenue(self.runtime)
        anchors = self._search("net sales")["scoped_metrics"]
        self.assertEqual(
            [(item["id"], item["alternatives"]) for item in anchors],
            [("retail.finance.revenue", ["retail.ecommerce.revenue"])],
        )
        zone_only = self._search("net sales", zones=("finance",))["scoped_metrics"]
        self.assertNotIn("alternatives", zone_only[0])

    def test_validated_only_hides_drafts(self) -> None:
        pin_revenue(self.runtime)
        anchors = self._search("revenue", validated_only=True)["scoped_metrics"]
        self.assertEqual([item["id"] for item in anchors], ["retail.finance.revenue"])

    def test_rejected_metrics_never_anchor(self) -> None:
        pin_revenue(self.runtime)
        review_metric_use_case(
            "shop", "retail.ecommerce.revenue", decision="reject", reason="Gross value.",
            expected_revision=list_metrics_use_case("shop", runtime=self.runtime).revision,
            runtime=self.runtime,
        )
        anchors = self._search("revenue")["scoped_metrics"]
        self.assertEqual([item["id"] for item in anchors], ["retail.finance.revenue"])

    def test_context_carries_semi_additive_guardrail_within_budget(self) -> None:
        pin_revenue(self.runtime)
        packet = self._context("ending inventory value by sku")
        anchors = packet["stable"]["scoped_metrics"]  # type: ignore[index]
        self.assertEqual(anchors[0]["id"], "retail.finance.ending_inventory_value")
        self.assertIn("use LAST_NON_EMPTY across time", anchors[0]["guardrails"][0])
        budgets = packet["dynamic"]["budgets"]  # type: ignore[index]
        self.assertLessEqual(budgets["context_characters"], budgets["max_characters"])

    def test_workspace_prefix_and_bootstrap_carry_anchors(self) -> None:
        pin_revenue(self.runtime)
        prefix = compile_workspace_context_prefix_use_case("shop", runtime=self.runtime).to_dict()
        anchors = prefix["stable"]["scoped_metrics"]  # type: ignore[index]
        stock = next(
            item for item in anchors if item["id"] == "retail.finance.ending_inventory_value"
        )
        self.assertIn("use LAST_NON_EMPTY across time", stock["guardrails"][0])

    def test_anchors_that_do_not_fit_are_reported(self) -> None:
        pin_revenue(self.runtime)
        for max_characters, shown, warning in (
            (2400, 2, None),
            (2000, 1, "1 scoped metric anchor(s) omitted by max_characters."),
            (1600, 0, "2 scoped metric anchor(s) omitted by max_characters."),
        ):
            with self.subTest(max_characters=max_characters):
                packet = self._context(
                    "revenue", max_characters=max_characters, max_objects=1, seed_limit=1
                )
                budgets = packet["dynamic"]["budgets"]  # type: ignore[index]
                warnings = packet["dynamic"]["retrieval"].get("warnings", [])  # type: ignore[index]
                self.assertLessEqual(budgets["context_characters"], max_characters)
                self.assertEqual(
                    len(packet["stable"].get("scoped_metrics", [])), shown  # type: ignore[attr-defined]
                )
                self.assertEqual([item for item in warnings if "scoped metric" in item],
                                 [warning] if warning else [])

    def test_budget_without_room_for_the_omission_notice_fails_visibly(self) -> None:
        self._context("revenue", max_characters=1100, max_objects=1, seed_limit=1)
        pin_revenue(self.runtime)
        with self.assertRaises(ContextFailure) as raised:
            self._context("revenue", max_characters=1100, max_objects=1, seed_limit=1)
        self.assertEqual(raised.exception.code, "context_character_budget_too_small")
        self.assertIn("scoped metric", str(raised.exception))


class MetricMcpParityTests(TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self._previous = Path.cwd()
        os.chdir(self._temp.name)
        self.root = Path(self._temp.name) / ".tarel"
        pin_revenue(shop_runtime(self.root))
        self.dispatcher = TarelMcpDispatcher(McpServerConfig(state_root=self.root, profile="meta"))

    def tearDown(self) -> None:
        os.chdir(self._previous)
        self._temp.cleanup()

    def _cli(self, *arguments: str) -> dict[str, object]:
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            main([*arguments, "--format", "json"])
        payload = json.loads(output.getvalue())
        assert isinstance(payload, dict)
        return payload

    def test_metrics_tool_matches_cli(self) -> None:
        cases = (
            ({"action": "list"}, ("metric", "list", "--workspace", "shop")),
            ({"action": "show", "term": "revenue"},
             ("metric", "show", "revenue", "--workspace", "shop")),
            ({"action": "check"}, ("metric", "check", "--workspace", "shop")),
            ({"action": "candidates", "zone": "finance"},
             ("metric", "candidates", "--workspace", "shop", "--zone", "finance")),
        )
        for options, arguments in cases:
            with self.subTest(action=options["action"]):
                payload = self.dispatcher.metrics(workspace="shop", **options)  # type: ignore[arg-type]
                self.assertEqual(payload.pop("status"), "ok")
                self.assertEqual(payload.pop("action"), options["action"])
                self.assertEqual(payload, self._cli(*arguments))

    def test_metrics_tool_errors_are_structured(self) -> None:
        payload = self.dispatcher.metrics(action="show", workspace="shop")
        self.assertEqual((payload["status"], payload["code"]), ("error", "invalid_argument"))
        payload = self.dispatcher.metrics(action="list", workspace="missing")
        self.assertEqual(payload["code"], "workspace_not_found")

    def test_search_tool_carries_anchors(self) -> None:
        payload = self.dispatcher.search("revenue", workspace="shop")
        anchors = payload["scoped_metrics"]
        self.assertEqual(len(anchors), 2)
        self.assertTrue(all(GRAPH in item["measure"] for item in anchors))
