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
from tarel.sdk import Tarel


def _run(*arguments: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        code = main(list(arguments))
    return code, output.getvalue(), errors.getvalue()


class MetricCliTests(TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self._previous = Path.cwd()
        os.chdir(self._temp.name)
        self.runtime = shop_runtime(Path(self._temp.name) / ".tarel")
        self.sdk = Tarel(Path(self._temp.name) / ".tarel")

    def tearDown(self) -> None:
        os.chdir(self._previous)
        self._temp.cleanup()

    def _json(self, *arguments: str) -> dict[str, object]:
        code, output, errors = _run(*arguments, "--format", "json")
        self.assertIn(code, (0, 1), errors)
        payload = json.loads(output)
        self.assertIsInstance(payload, dict)
        return payload  # type: ignore[no-any-return]

    def test_empty_state_is_not_an_error(self) -> None:
        code, output, _ = _run("metric", "list", "--workspace", "shop")
        self.assertEqual((code, output), (0, "Metrics for shop: none defined\n"))
        code, output, _ = _run("metric", "show", "revenue", "--workspace", "shop")
        self.assertEqual(code, 0)
        self.assertIn("No metric in shop matches 'revenue'", output)

    def test_pin_from_cli_matches_sdk(self) -> None:
        code, output, errors = _run(
            "metric", "pin", "--workspace", "shop", "--zone", "finance",
            "--object", f"{GRAPH}:mart.fact_inventory_daily", "--field", "stock_value",
            "--name", "Ending inventory value", "--agg", "SUM", "--additivity", "semi_additive",
            "--time-agg", "LAST_NON_EMPTY", "--time-field", "snapshot_date", "--unit", "EUR",
            "--authority", "canonical",
        )
        self.assertEqual(code, 0, errors)
        self.assertIn("Pinned retail.finance.ending_inventory_value (draft)", output)
        metric = self.sdk.metrics.load("shop").metrics[0]
        self.assertEqual(metric.scope.label, "zone retail:finance")
        self.assertEqual(metric.aggregation.time_aggregation, "LAST_NON_EMPTY")

    def test_json_payloads_equal_sdk(self) -> None:
        pin_revenue(self.runtime)
        self.assertEqual(
            self._json("metric", "list", "--workspace", "shop"),
            self.sdk.metrics.list("shop").to_dict(),
        )
        self.assertEqual(
            self._json("metric", "show", "revenue", "--workspace", "shop"),
            self.sdk.metrics.show("shop", "revenue").to_dict(),
        )
        self.assertEqual(
            self._json("metric", "candidates", "--workspace", "shop"),
            self.sdk.metrics.candidates("shop").to_dict(),
        )
        self.assertEqual(
            self._json("metric", "check", "--workspace", "shop"),
            self.sdk.metrics.check("shop").to_dict(),
        )

    def test_show_text_names_every_scope(self) -> None:
        pin_revenue(self.runtime)
        code, output, _ = _run("metric", "show", "revenue", "--workspace", "shop")
        self.assertEqual(code, 0)
        self.assertIn("'revenue' has 2 definitions in 2 scopes", output)
        self.assertIn("zone retail:finance", output)
        self.assertIn("zone retail:ecommerce", output)
        self.assertIn("Caveat: Gross order value before returns.", output)
        stock = _run("metric", "show", "ending inventory value", "--workspace", "shop")[1]
        self.assertIn("SUM, LAST_NON_EMPTY over time (semi_additive) in EUR", stock)

    def test_search_and_context_text_show_the_aggregation_of_each_anchor(self) -> None:
        pin_revenue(self.runtime)
        for command in ("search", "context"):
            with self.subTest(command=command):
                code, output, errors = _run(
                    command, "ending inventory value", "--workspace", "shop"
                )
                self.assertEqual(code, 0, errors)
                self.assertIn(
                    "Aggregation: SUM, LAST_NON_EMPTY over time (semi_additive) in EUR", output
                )

    def test_review_and_unpin(self) -> None:
        pin_revenue(self.runtime)
        revision = self.sdk.metrics.list("shop").revision
        code, output, errors = _run(
            "metric", "review", "retail.ecommerce.revenue", "--workspace", "shop",
            "--decision", "approve", "--reason", "Matches the web shop.", "--revision", revision,
        )
        self.assertEqual(code, 0, errors)
        self.assertIn("Reviewed retail.ecommerce.revenue (validated)", output)
        code, output, _ = _run("metric", "unpin", "retail.ecommerce.revenue", "--workspace", "shop")
        self.assertEqual(code, 0)
        self.assertIn("Removed retail.ecommerce.revenue", output)

    def test_errors_carry_codes(self) -> None:
        code, _, errors = _run(
            "metric", "pin", "--workspace", "shop", "--object", f"{GRAPH}:mart.fact_order_lines",
            "--field", "net_amount", "--name", "Revenue", "--agg", "SUM",
            "--additivity", "additive", "--zone", "nowhere", "--format", "json",
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(errors)["error"]["code"], "metric_scope_not_found")
        code, _, errors = _run("metric", "list", "--workspace", "missing")
        self.assertEqual(code, 2)
        self.assertIn("workspace_not_found", errors)

    def test_check_exits_one_on_errors(self) -> None:
        pin_revenue(self.runtime)
        self.runtime.graph_store().path(GRAPH).unlink()
        code, output, _ = _run("metric", "check", "--workspace", "shop")
        self.assertEqual(code, 1)
        self.assertIn("metric_graph_missing", output)

    def test_pretty_layouts_render(self) -> None:
        pin_revenue(self.runtime)
        os.environ["COLUMNS"] = "100"
        try:
            for arguments in (("list",), ("show", "revenue"), ("candidates",), ("check",)):
                code, output, errors = _run(
                    "metric", *arguments, "--workspace", "shop", "--format", "pretty"
                )
                self.assertEqual(code, 0, errors)
                self.assertTrue(output.strip())
        finally:
            del os.environ["COLUMNS"]
