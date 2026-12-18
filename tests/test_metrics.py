from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from metrics_fixture import GRAPH, pin_revenue, shop_graph, shop_runtime

from tarel.metric_semantics import AggregationRule, MetricSemanticsFailure
from tarel.metrics.application import (
    check_metrics_use_case,
    list_metric_candidates_use_case,
    list_metrics_use_case,
    pin_metric_use_case,
    review_metric_use_case,
    show_metric_use_case,
    unpin_metric_use_case,
)
from tarel.metrics.contracts import (
    MetricBinding,
    MetricFailure,
    MetricReview,
    MetricScope,
    ScopedMetric,
    ScopedMetricDocument,
)
from tarel.metrics.guardrails import metric_guardrails
from tarel.metrics.match import match_term, metrics_mentioned, slugify
from tarel.workspaces.application import define_workspace_zone_use_case

_HASH = "a" * 64


def _metric(**changes: object) -> ScopedMetric:
    base = ScopedMetric(
        id="finance.revenue",
        name="Revenue",
        concept_key="revenue",
        scope=MetricScope("zone", system="retail", zone="finance"),
        binding=MetricBinding(
            graph=GRAPH,
            object_id="object:shop/mart/fact_order_lines",
            object_label="mart.fact_order_lines",
            fields=("net_amount",),
            currency_field="currency_code",
            object_schema_hash=_HASH,
        ),
        aggregation=AggregationRule("SUM", "additive"),
        authority="canonical",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


class AggregationRuleTests(TestCase):
    def test_semi_additive_requires_time_aggregation(self) -> None:
        with self.assertRaises(MetricSemanticsFailure):
            AggregationRule("SUM", "semi_additive")
        with self.assertRaises(MetricSemanticsFailure):
            AggregationRule("SUM", "additive", time_aggregation="LAST_NON_EMPTY")
        rule = AggregationRule("SUM", "semi_additive", time_aggregation="LAST_NON_EMPTY")
        self.assertEqual(AggregationRule.from_dict(rule.to_dict()), rule)

    def test_rejects_unknown_values_and_fields(self) -> None:
        with self.assertRaises(MetricSemanticsFailure):
            AggregationRule("MEDIAN", "additive")
        with self.assertRaises(MetricSemanticsFailure):
            AggregationRule.from_dict({"default_aggregation": "SUM", "additivity": "additive",
                                       "formula": "x"})


class ContractTests(TestCase):
    def test_roundtrip_and_strict_fields(self) -> None:
        metric = _metric(synonyms=("net sales",), caveats=("Excludes returns.",))
        self.assertEqual(ScopedMetric.from_dict(metric.to_dict()), metric)
        payload = metric.to_dict()
        payload["formula"] = "SUM(x)"
        with self.assertRaises(MetricFailure):
            ScopedMetric.from_dict(payload)

    def test_scope_labels_and_containment(self) -> None:
        zone = MetricScope("zone", system="retail", zone="finance")
        self.assertEqual(zone.label, "zone retail:finance")
        self.assertTrue(MetricScope("system", system="retail").contains(zone))
        self.assertFalse(MetricScope("system", system="erp").contains(zone))
        self.assertTrue(MetricScope("workspace").contains(zone))
        for kind, system, name in (("zone", "retail", None), ("system", None, None),
                                   ("workspace", "retail", None), ("tenant", None, None)):
            with self.assertRaises(MetricFailure):
                MetricScope(kind, system=system, zone=name)

    def test_semantic_invariants(self) -> None:
        with self.assertRaises(MetricFailure):
            _metric(aggregation=AggregationRule("SUM", "semi_additive", "LAST_NON_EMPTY"))
        with self.assertRaises(MetricFailure):
            _metric(aggregation=AggregationRule("WEIGHTED_AVG", "non_additive"))
        with self.assertRaises(MetricFailure) as raised:
            _metric(aggregation=AggregationRule(
                "SUM", "semi_additive", "WEIGHTED_AVG"
            ), binding=replace(_metric().binding, time_field="order_date"))
        self.assertIn("weight", str(raised.exception))
        weighted = _metric(
            aggregation=AggregationRule("SUM", "semi_additive", "WEIGHTED_AVG"),
            binding=replace(_metric().binding, time_field="order_date", weight_field="qty"),
        )
        self.assertIn(
            "Weighted average over time: weight net_amount by qty.", metric_guardrails(weighted)
        )

    def test_review_invariants(self) -> None:
        approve = MetricReview("approve", "Matches the finance mart.")
        reject = MetricReview("reject", "Wrong table.")
        self.assertEqual(_metric(state="validated").state, "validated")
        with self.assertRaises(MetricFailure):
            _metric(state="draft", review=approve)
        with self.assertRaises(MetricFailure):
            _metric(state="rejected")
        with self.assertRaises(MetricFailure):
            _metric(state="validated", provenance="agent")
        self.assertEqual(_metric(state="validated", provenance="agent", review=approve).state,
                         "validated")
        self.assertEqual(_metric(state="rejected", review=reject).state, "rejected")

    def test_one_canonical_per_scope_and_concept(self) -> None:
        other_zone = _metric(id="ecommerce.revenue",
                             scope=MetricScope("zone", system="retail", zone="ecommerce"))
        ScopedMetricDocument("shop", (_metric(), other_zone))
        with self.assertRaises(MetricFailure) as raised:
            ScopedMetricDocument("shop", (_metric(), _metric(id="finance.revenue2")))
        self.assertEqual(raised.exception.code, "duplicate_canonical_metric")
        rejected = _metric(id="finance.old", state="rejected",
                           review=MetricReview("reject", "Superseded."))
        ScopedMetricDocument("shop", (_metric(), rejected))
        with self.assertRaises(MetricFailure) as raised:
            ScopedMetricDocument("shop", (_metric(), _metric(authority="operational")))
        self.assertEqual(raised.exception.code, "duplicate_metric_id")

    def test_document_revision_is_verified(self) -> None:
        payload = ScopedMetricDocument("shop", (_metric(),)).to_dict()
        payload["revision"] = "0" * 64
        with self.assertRaises(MetricFailure):
            ScopedMetricDocument.from_dict(payload)


class MatchAndGuardrailTests(TestCase):
    def test_match_returns_every_scope_and_never_fuzzy(self) -> None:
        ecommerce = _metric(id="ecommerce.revenue", authority="operational",
                            scope=MetricScope("zone", system="retail", zone="ecommerce"))
        metrics = (_metric(synonyms=("Net sales",)), ecommerce)
        self.assertEqual(len(match_term(metrics, "revenue")), 2)
        self.assertEqual(len(match_term(metrics, "REVENUE ")), 2)
        self.assertEqual([m.id for m in match_term(metrics, "net sales")], ["finance.revenue"])
        self.assertEqual(match_term(metrics, "reven"), ())
        finance = MetricScope("zone", system="retail", zone="finance")
        self.assertEqual(len(match_term(metrics, "revenue", scope=finance)), 1)

    def test_mentions_whole_words_only(self) -> None:
        metrics = (_metric(synonyms=("net sales",)),)
        self.assertEqual(len(metrics_mentioned(metrics, "Net sales by month")), 1)
        self.assertEqual(len(metrics_mentioned(metrics, "monthly revenue trend")), 1)
        self.assertEqual(metrics_mentioned(metrics, "revenues"), ())
        self.assertEqual(slugify("Net Revenue (EUR)"), "net_revenue_eur")

    def test_guardrails_are_deterministic(self) -> None:
        stock = _metric(
            aggregation=AggregationRule("SUM", "semi_additive", "LAST_NON_EMPTY"),
            binding=replace(_metric().binding, fields=("stock_value",), currency_field=None,
                            time_field="snapshot_date"),
            state="draft",
        )
        lines = metric_guardrails(stock)
        self.assertIn("Semi-additive over snapshot_date: use LAST_NON_EMPTY", lines[0])
        self.assertEqual(lines[-1], "Draft: not reviewed by a human yet.")
        ratio = _metric(
            aggregation=AggregationRule("RATIO", "non_additive", ratio_hint="SUM(a) / SUM(b)")
        )
        self.assertIn("recompute from components: SUM(a) / SUM(b).", metric_guardrails(ratio)[0])
        self.assertIn("Group or filter by currency_code", metric_guardrails(_metric())[0])


class UseCaseTests(TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.root = Path(self._temp.name) / ".tarel"
        self.runtime = shop_runtime(self.root)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_empty_workspace_has_no_metrics_and_no_file(self) -> None:
        listing = list_metrics_use_case("shop", runtime=self.runtime)
        self.assertEqual(listing.metrics, ())
        self.assertFalse((self.root / "metrics").exists())
        self.assertEqual(check_metrics_use_case("shop", runtime=self.runtime).outcome, "ok")

    def test_pin_resolves_scope_fields_and_ids(self) -> None:
        pin_revenue(self.runtime)
        listing = list_metrics_use_case("shop", runtime=self.runtime)
        self.assertEqual(
            [item.id for item in listing.metrics],
            ["retail.ecommerce.revenue", "retail.finance.ending_inventory_value",
             "retail.finance.revenue"],
        )
        finance = list_metrics_use_case("shop", system="retail", zone="finance",
                                        runtime=self.runtime)
        self.assertEqual(len(finance.metrics), 2)
        stored = json.loads((self.root / "metrics" / "shop.json").read_text("utf-8"))
        self.assertEqual(stored["revision"], listing.revision)

    def test_pin_rejects_objects_outside_the_zone_and_unknown_fields(self) -> None:
        with self.assertRaises(MetricFailure) as raised:
            pin_metric_use_case(
                "shop", name="Web revenue", object_ref=f"{GRAPH}:mart.fact_web_orders",
                fields=("order_value",), default_aggregation="SUM", additivity="additive",
                zone="finance", runtime=self.runtime,
            )
        self.assertEqual(raised.exception.code, "metric_object_outside_scope")
        with self.assertRaises(MetricFailure) as raised:
            pin_metric_use_case(
                "shop", name="Revenue", object_ref=f"{GRAPH}:mart.fact_order_lines",
                fields=("net_amt",), default_aggregation="SUM", additivity="additive",
                runtime=self.runtime,
            )
        self.assertEqual(raised.exception.code, "metric_field_not_found")
        self.assertTrue(raised.exception.retryable)
        change = pin_metric_use_case(
            "shop", name="Revenue", object_ref=f"{GRAPH}:mart.fact_order_lines",
            fields=("NET_AMOUNT",), default_aggregation="SUM", additivity="additive",
            runtime=self.runtime,
        )
        assert change.metric is not None
        self.assertEqual(change.metric.binding.fields, ("net_amount",))

    def test_pin_requires_replace_and_current_revision(self) -> None:
        pin_revenue(self.runtime)

        def pin_web(**options: object) -> None:
            pin_metric_use_case(
                "shop", name="Revenue", object_ref=f"{GRAPH}:mart.fact_web_orders",
                fields=("order_value",), default_aggregation="SUM", additivity="additive",
                system="retail", zone="ecommerce", runtime=self.runtime,
                replace_existing=bool(options.get("replace")),
                expected_revision=options.get("revision"),  # type: ignore[arg-type]
            )

        with self.assertRaises(MetricFailure) as raised:
            pin_web()
        self.assertEqual(raised.exception.code, "metric_exists")
        with self.assertRaises(MetricFailure) as raised:
            pin_web(replace=True, revision="0" * 64)
        self.assertEqual(raised.exception.code, "stale_metrics")
        pin_web(replace=True)

    def test_concurrent_writers_with_one_revision_cannot_both_win(self) -> None:
        revision = list_metrics_use_case("shop", runtime=self.runtime).revision
        outcomes: list[str] = []

        def pin(name: str, ref: str, field: str) -> None:
            try:
                pin_metric_use_case(
                    "shop", name=name, object_ref=f"{GRAPH}:{ref}", fields=(field,),
                    default_aggregation="SUM", additivity="additive",
                    expected_revision=revision, runtime=self.runtime,
                )
                outcomes.append("saved")
            except MetricFailure as exc:
                outcomes.append(exc.code)

        threads = [
            threading.Thread(target=pin, args=("Net", "mart.fact_order_lines", "net_amount")),
            threading.Thread(target=pin, args=("Web", "mart.fact_web_orders", "order_value")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(sorted(outcomes), ["saved", "stale_metrics"])
        self.assertEqual(len(list_metrics_use_case("shop", runtime=self.runtime).metrics), 1)

    def test_a_held_lock_reports_metrics_busy(self) -> None:
        with (
            patch("tarel.metrics.store.file_lock", side_effect=TimeoutError),
            self.assertRaises(MetricFailure) as raised,
        ):
            pin_revenue(self.runtime)
        self.assertEqual(raised.exception.code, "metrics_busy")
        self.assertTrue(raised.exception.retryable)

    def test_show_lists_competing_scopes_with_grain(self) -> None:
        pin_revenue(self.runtime)
        resolution = show_metric_use_case("shop", "revenue", runtime=self.runtime)
        self.assertTrue(resolution.ambiguous)
        self.assertEqual(
            [item.metric.authority for item in resolution.matches], ["canonical", "operational"]
        )
        scoped = show_metric_use_case("shop", "revenue", zone="finance", runtime=self.runtime)
        self.assertFalse(scoped.ambiguous)
        stock = show_metric_use_case("shop", "ending inventory value", runtime=self.runtime)
        self.assertEqual(stock.matches[0].effective_grain, "one row per sku and day")
        self.assertEqual(stock.matches[0].grain_source, "object")

    def test_review_requires_revision_and_sets_state(self) -> None:
        pin_revenue(self.runtime)
        revision = list_metrics_use_case("shop", runtime=self.runtime).revision
        with self.assertRaises(MetricFailure):
            review_metric_use_case("shop", "retail.ecommerce.revenue", decision="approve",
                                   reason="ok", expected_revision="0" * 64, runtime=self.runtime)
        change = review_metric_use_case(
            "shop", "retail.ecommerce.revenue", decision="reject", reason="Gross, not net.",
            expected_revision=revision, runtime=self.runtime,
        )
        assert change.metric is not None
        self.assertEqual(change.metric.state, "rejected")
        self.assertEqual(show_metric_use_case("shop", "revenue", runtime=self.runtime).ambiguous,
                         False)

    def test_unpin(self) -> None:
        pin_revenue(self.runtime)
        unpin_metric_use_case("shop", "retail.ecommerce.revenue", runtime=self.runtime)
        with self.assertRaises(MetricFailure) as raised:
            unpin_metric_use_case("shop", "retail.ecommerce.revenue", runtime=self.runtime)
        self.assertEqual(raised.exception.code, "metric_not_found")

    def test_check_reports_drift(self) -> None:
        pin_revenue(self.runtime)
        store = self.runtime.graph_store()
        store.save(shop_graph(retype="numeric"))
        report = check_metrics_use_case("shop", runtime=self.runtime)
        self.assertEqual([d.code for d in report.diagnostics], ["metric_object_schema_changed"])
        self.assertEqual(report.outcome, "warnings")
        store.save(shop_graph(drop=("fact_inventory_daily", "snapshot_date")))
        codes = {d.code for d in check_metrics_use_case("shop", runtime=self.runtime).diagnostics}
        self.assertIn("metric_field_missing", codes)
        define_workspace_zone_use_case(
            "shop", "retail", "ecommerce",
            object_references=(f"{GRAPH}:mart.fact_order_lines",), runtime=self.runtime,
        )
        report = check_metrics_use_case("shop", runtime=self.runtime)
        self.assertIn("metric_object_outside_scope", {d.code for d in report.diagnostics})
        self.assertEqual(report.outcome, "errors")

    def test_candidates_skip_bound_fields(self) -> None:
        before = list_metric_candidates_use_case("shop", runtime=self.runtime)
        self.assertEqual(len(before.candidates), 4)
        pin_revenue(self.runtime)
        after = list_metric_candidates_use_case("shop", runtime=self.runtime)
        self.assertEqual([item.field for item in after.candidates], ["gross_amount"])
        limited = list_metric_candidates_use_case("shop", zone="ecommerce", limit=1,
                                                  runtime=self.runtime)
        self.assertEqual((limited.candidates, limited.omitted), ((), 0))

    def test_import_tarel_stays_cheap(self) -> None:
        code = "import sys, tarel; print('tarel.metrics' in sys.modules)"
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                check=True)
        self.assertEqual(result.stdout.strip(), "False")
