"""A small shop estate for scoped-metric tests: two zones that both define "revenue"."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from tarel.connectors.contracts import CatalogField, CatalogObject, CatalogResult
from tarel.graph.build import build_graph_from_catalog
from tarel.graph.contracts import GraphAnnotation, GraphDocument
from tarel.runtime import TarelRuntime
from tarel.workspaces.application import (
    create_workspace_use_case,
    define_workspace_area_use_case,
    define_workspace_system_use_case,
    define_workspace_zone_use_case,
)

GRAPH = "shop-dwh"
MEASURES = {
    ("fact_order_lines", "net_amount"),
    ("fact_order_lines", "gross_amount"),
    ("fact_inventory_daily", "stock_value"),
    ("fact_web_orders", "order_value"),
}


def _field(name: str, position: int, data_type: str) -> CatalogField:
    return CatalogField(name, position, data_type, False)


def shop_graph(*, drop: tuple[str, str] | None = None, retype: str | None = None) -> GraphDocument:
    """``drop`` removes ``(object, field)``; ``retype`` changes ``net_amount`` to that type."""
    tables = {
        "fact_order_lines": [
            ("order_id", "integer"),
            ("net_amount", retype or "decimal"),
            ("gross_amount", "decimal"),
            ("currency_code", "text"),
            ("order_date", "date"),
        ],
        "fact_inventory_daily": [
            ("sku", "text"),
            ("stock_value", "decimal"),
            ("snapshot_date", "date"),
        ],
        "fact_web_orders": [
            ("order_id", "integer"),
            ("order_value", "decimal"),
            ("currency_code", "text"),
        ],
    }
    objects = tuple(
        CatalogObject(
            namespace="mart",
            name=name,
            kind="table",
            fields=tuple(
                _field(field, position, data_type)
                for position, (field, data_type) in enumerate(columns, start=1)
                if (name, field) != drop
            ),
        )
        for name, columns in tables.items()
    )
    graph = build_graph_from_catalog(
        GRAPH,
        CatalogResult(
            connector="test", source_type="database", catalog="shop", dialect="ansi",
            objects=objects,
        ),
    )
    labels = {node.id: node.label for node in graph.nodes}
    nodes = []
    for node in graph.nodes:
        owner = labels.get(str(node.metadata.get("object_id")), "")
        if node.type == "field" and (owner.removeprefix("mart."), node.label) in MEASURES:
            node = replace(
                node,
                annotation=GraphAnnotation(description=f"{node.label} amount", role="measure"),
            )
        if node.label == "mart.fact_inventory_daily":
            node = replace(node, metadata={**node.metadata, "grain": "one row per sku and day"})
        nodes.append(node)
    return replace(graph, nodes=tuple(nodes))


def shop_runtime(root: Path) -> TarelRuntime:
    runtime = TarelRuntime.local(root)
    runtime.graph_store().save(shop_graph())
    create_workspace_use_case("shop", runtime=runtime)
    define_workspace_system_use_case("shop", "retail", graph_names=(GRAPH,), runtime=runtime)
    define_workspace_area_use_case(
        "shop", "retail", "mart", schema_references=(f"{GRAPH}:mart",), runtime=runtime
    )
    define_workspace_zone_use_case(
        "shop",
        "retail",
        "finance",
        object_references=(f"{GRAPH}:mart.fact_order_lines", f"{GRAPH}:mart.fact_inventory_daily"),
        runtime=runtime,
    )
    define_workspace_zone_use_case(
        "shop",
        "retail",
        "ecommerce",
        object_references=(f"{GRAPH}:mart.fact_web_orders",),
        runtime=runtime,
    )
    return runtime


def pin_revenue(runtime: TarelRuntime) -> None:
    """Revenue: canonical in finance, operational in ecommerce; plus a semi-additive stock."""
    from tarel.metrics.application import pin_metric_use_case

    pin_metric_use_case(
        "shop", name="Revenue", object_ref=f"{GRAPH}:mart.fact_order_lines",
        fields=("net_amount",), default_aggregation="SUM", additivity="additive",
        system="retail", zone="finance", currency_field="currency_code", authority="canonical",
        state="validated", synonyms=("net sales",), runtime=runtime,
    )
    pin_metric_use_case(
        "shop", name="Revenue", object_ref=f"{GRAPH}:mart.fact_web_orders",
        fields=("order_value",), default_aggregation="SUM", additivity="additive",
        system="retail", zone="ecommerce", currency_field="currency_code",
        caveats=("Gross order value before returns.",), runtime=runtime,
    )
    pin_metric_use_case(
        "shop", name="Ending inventory value", object_ref=f"{GRAPH}:mart.fact_inventory_daily",
        fields=("stock_value",), default_aggregation="SUM", additivity="semi_additive",
        time_aggregation="LAST_NON_EMPTY", time_field="snapshot_date", system="retail",
        zone="finance", authority="canonical", unit="EUR", runtime=runtime,
    )
