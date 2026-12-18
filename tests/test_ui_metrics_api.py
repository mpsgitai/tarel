from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from metrics_fixture import GRAPH, pin_revenue, shop_runtime

from tarel.metrics.application import list_metrics_use_case
from tarel.retrieval.search_application import search_workspace_use_case
from tarel.ui.backend import TarelUIBackend
from tarel.ui.contracts import UIConfig
from tarel.ui.server import _Server

_TOKEN = "fixture-token"


class MetricUIApiTests(TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(temporary.name)
        self.runtime = shop_runtime(Path(temporary.name) / ".tarel")

    def _serve(
        self, *, editable: bool = False, workspace: str | None = "shop",
        zones: tuple[str, ...] = (),
    ) -> None:
        config = UIConfig(
            graph=None if workspace else GRAPH, workspace=workspace, editable=editable,
            zones=zones,
        )
        self.server = _Server(
            ("127.0.0.1", 0), TarelUIBackend(config, runtime=self.runtime), _TOKEN
        )
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            self.server.shutdown()
            self.server.server_close()
            thread.join(timeout=3)

        self.addCleanup(stop)

    def _request(self, route: str, payload: dict[str, object] | None = None) -> dict[str, object]:
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}{route}",
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "X-Tarel-Token": _TOKEN},
        )
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def _failure(self, route: str, payload: dict[str, object]) -> tuple[int, str]:
        with self.assertRaises(HTTPError) as raised:
            self._request(route, payload)
        body = json.loads(raised.exception.read())
        raised.exception.close()
        return raised.exception.code, body["error"]["code"]

    def _pin(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "revision": self._request("/api/metrics")["revision"],
            "name": "Web revenue",
            "graph": GRAPH,
            "object_id": self._object_id("mart.fact_web_orders"),
            "fields": ["order_value"],
            "system": "retail",
            "zone": "ecommerce",
            "default_aggregation": "SUM",
            "additivity": "additive",
            "currency_field": "currency_code",
            "caveats": ["Excludes marketplace orders."],
        }
        payload.update(overrides)
        return payload

    def _object_id(self, label: str) -> str:
        graph = self.runtime.graph_store().load(GRAPH)
        return next(node.id for node in graph.nodes if node.label == label)

    def test_no_metrics_and_graph_sessions_return_empty_payloads(self) -> None:
        self._serve()
        payload = self._request("/api/metrics")
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["metrics"], [])
        self.assertFalse(payload["editable"])
        self.assertNotIn("scoped_metrics", self._request("/api/search", {"query": "revenue"})[
            "results"
        ])
        self.server.shutdown()
        self.server.server_close()
        self._serve(workspace=None)
        self.assertEqual(
            self._request("/api/metrics"), {"enabled": False, "editable": False, "metrics": []}
        )

    def test_read_only_session_shows_metrics_and_rejects_writes(self) -> None:
        pin_revenue(self.runtime)
        before = list_metrics_use_case("shop", runtime=self.runtime).to_dict()
        self._serve()
        payload = self._request("/api/metrics")
        metric = next(item for item in payload["metrics"] if item["id"] == "retail.finance.revenue")
        object_id = self._object_id("mart.fact_order_lines")
        self.assertEqual((metric["binding"]["graph"], metric["binding"]["object_id"]),
                         (GRAPH, object_id))
        self.assertEqual(metric["scope_label"], "zone retail:finance")
        self.assertTrue(any("currency" in line for line in metric["guardrails"]))
        self.assertIn("SUM", payload["vocabulary"]["aggregations"])
        self.assertEqual(self._failure("/api/metrics/pin", self._pin()), (403, "read_only"))
        self.assertEqual(
            self._failure("/api/metrics/unpin", {"id": metric["id"], "revision": "x"}),
            (403, "read_only"),
        )
        self.assertEqual(list_metrics_use_case("shop", runtime=self.runtime).to_dict(), before)

    def test_edit_session_pins_and_unpins_through_the_use_cases(self) -> None:
        self._serve(editable=True)
        change = self._request("/api/metrics/pin", self._pin())
        metric = change["metric"]
        self.assertEqual(metric["id"], "retail.ecommerce.web_revenue")
        self.assertEqual(metric["state"], "draft")
        self.assertEqual(metric["provenance"], "human")
        self.assertEqual(metric["authority"], "operational")
        listing = list_metrics_use_case("shop", runtime=self.runtime)
        self.assertEqual([item.id for item in listing.metrics], [metric["id"]])
        self.assertEqual(listing.revision, change["revision"])

        removed = self._request(
            "/api/metrics/unpin", {"id": metric["id"], "revision": change["revision"]}
        )
        self.assertEqual(removed["removed"], metric["id"])
        self.assertEqual(list_metrics_use_case("shop", runtime=self.runtime).metrics, ())

    def test_edit_requests_fail_visibly(self) -> None:
        self._serve(editable=True)
        self.assertEqual(
            self._failure("/api/metrics/pin", self._pin(revision="0" * 64)), (409, "stale_metrics")
        )
        self.assertEqual(
            self._failure("/api/metrics/pin", self._pin(zone="finance")),
            (400, "metric_object_outside_scope"),
        )
        self.assertEqual(
            self._failure("/api/metrics/pin", self._pin(additivity="semi_additive")),
            (400, "invalid_metric"),
        )
        self.assertEqual(
            self._failure("/api/metrics/pin", self._pin(graph="other")),
            (400, "graph_outside_scope"),
        )
        self.assertEqual(
            self._failure("/api/metrics/pin", self._pin(formula="SUM(x)")),
            (400, "invalid_request"),
        )
        self.assertEqual(
            self._failure("/api/metrics/pin", self._pin(fields=["missing"])),
            (404, "metric_field_not_found"),
        )
        self._request("/api/metrics/pin", self._pin())
        self.assertEqual(self._failure("/api/metrics/pin", self._pin()), (409, "metric_exists"))
        self.assertEqual(list_metrics_use_case("shop", runtime=self.runtime).metrics[0].name,
                         "Web revenue")

    def test_zone_session_hides_and_protects_metrics_outside_its_scope(self) -> None:
        pin_revenue(self.runtime)
        self._serve(editable=True, zones=("ecommerce",))
        payload = self._request("/api/metrics")
        self.assertEqual([item["id"] for item in payload["metrics"]], ["retail.ecommerce.revenue"])
        self.assertEqual(
            self._failure("/api/metrics/unpin", {
                "id": "retail.finance.revenue", "revision": payload["revision"],
            }),
            (403, "metric_outside_scope"),
        )
        self.assertEqual(
            self._failure("/api/metrics/pin", self._pin(
                name="Net", object_id=self._object_id("mart.fact_order_lines"),
                fields=["net_amount"], zone="finance", currency_field=None,
            )),
            (403, "metric_outside_scope"),
        )
        self.assertEqual(len(list_metrics_use_case("shop", runtime=self.runtime).metrics), 3)

    def test_search_over_http_carries_the_same_metric_anchors(self) -> None:
        pin_revenue(self.runtime)
        self._serve()
        found = self._request("/api/search", {"query": "revenue"})
        expected = search_workspace_use_case("shop", "revenue", runtime=self.runtime)
        self.assertEqual(found["results"]["scoped_metrics"], list(expected.scoped_metrics))
        self.assertGreaterEqual(len(expected.scoped_metrics), 2)

    def test_static_assets_wire_the_lens_hidden_by_default(self) -> None:
        self._serve()
        port = self.server.server_port
        with urlopen(f"http://127.0.0.1:{port}/metric_semantics.js", timeout=5) as response:
            script = response.read().decode()
        with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
            page = response.read().decode()
        self.assertIn("function loadScopedMetrics", script)
        self.assertIn('class="metric-alternatives"', script)
        self.assertIn('<script src="/metric_semantics.js"></script>', page)
        lens = page[page.index('id="measures-lens-btn"'):]
        self.assertIn("hidden>Σ Measures</button>", lens[: lens.index("</button>") + 9])
