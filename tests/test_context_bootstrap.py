"""Tests for raised prefix defaults and adaptive Context Bootstrap (CLI/SDK/MCP)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from tarel.cli import main
from tarel.context.compiler import (
    DEFAULT_PREFIX_MAX_CHARACTERS,
    DEFAULT_PREFIX_MAX_FIELDS_PER_OBJECT,
    DEFAULT_PREFIX_MAX_JOINS,
    DEFAULT_PREFIX_MAX_OBJECTS,
    compile_context_prefix,
)
from tarel.graph.contracts import GraphDocument, GraphEdge, GraphNode
from tarel.mcp.contracts import McpServerConfig
from tarel.mcp.tools import TarelMcpDispatcher
from tarel.sdk import Tarel


def _make_graph(name: str, object_count: int, fields_per_object: int = 4) -> GraphDocument:
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    for idx in range(object_count):
        ns = "sales" if idx % 2 == 0 else "finance"
        table_name = f"orders_{idx}" if idx % 2 == 0 else f"ledger_{idx}"
        table_id = f"table:{ns}.{table_name}"
        nodes.append(
            GraphNode(
                id=table_id,
                type="table",
                label=f"{ns}.{table_name}",
                metadata={"namespace": ns, "name": table_name},
            )
        )
        for f_idx in range(fields_per_object):
            fname = "order_id" if f_idx == 0 else f"col_{f_idx}"
            nodes.append(
                GraphNode(
                    id=f"field:{ns}.{table_name}.{fname}",
                    type="field",
                    label=fname,
                    metadata={
                        "object_id": table_id,
                        "data_type": "int" if f_idx == 0 else "varchar(64)",
                        "nullable": f_idx > 0,
                        "position": f_idx + 1,
                        "is_primary_key": f_idx == 0,
                    },
                )
            )
    if object_count >= 2:
        edges.append(
            GraphEdge(
                id="fk:0_to_1",
                source_id="table:sales.orders_0",
                target_id="table:finance.ledger_1",
                type="foreign_key",
                metadata={"from_fields": ["order_id"], "to_fields": ["order_id"]},
            )
        )
    return GraphDocument(
        name=name,
        connector="sqlite",
        source_type="sqlite",
        catalog=name,
        dialect="sqlite",
        nodes=tuple(nodes),
        edges=tuple(edges),
    )


class ContextBootstrapTests(unittest.TestCase):
    def test_prefix_defaults_are_raised_above_old_250_50_caps(self) -> None:
        self.assertGreaterEqual(DEFAULT_PREFIX_MAX_OBJECTS, 2_000)
        self.assertGreaterEqual(DEFAULT_PREFIX_MAX_FIELDS_PER_OBJECT, 200)
        self.assertGreaterEqual(DEFAULT_PREFIX_MAX_JOINS, 5_000)
        self.assertGreaterEqual(DEFAULT_PREFIX_MAX_CHARACTERS, 2_000_000)

        wide_graph = _make_graph("wide", object_count=2, fields_per_object=80)
        packet = compile_context_prefix(wide_graph)
        self.assertEqual(len(packet.objects), 2)
        self.assertEqual(len(packet.objects[0].fields), 80)
        self.assertEqual(packet.omissions.fields, 0)

    def test_bootstrap_picks_full_when_small_graph_fits_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Tarel(Path(tmp) / ".tarel")
            sdk.runtime.graph_store().save(_make_graph("small", object_count=4))

            result = sdk.context.bootstrap(
                graph="small",
                task="Analyze order revenue",
                budget_tokens=8_000,
            )
            self.assertEqual(result.strategy, "full")
            self.assertTrue(result.coverage.complete)
            self.assertEqual(result.coverage.included_objects, 4)
            self.assertEqual(result.coverage.total_objects, 4)
            self.assertEqual(result.coverage.omitted_objects, 0)

    def test_bootstrap_picks_retrieval_when_graph_exceeds_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Tarel(Path(tmp) / ".tarel")
            sdk.runtime.graph_store().save(
                _make_graph("large", object_count=30, fields_per_object=12)
            )

            result = sdk.context.bootstrap(
                graph="large",
                task="orders_0 order_id",
                budget_tokens=1_200,
                mode="bm25",
            )
            self.assertEqual(result.strategy, "retrieval")
            self.assertFalse(result.coverage.complete)
            self.assertLess(result.coverage.included_objects, 30)
            self.assertEqual(result.coverage.total_objects, 30)
            self.assertTrue(any(item.action == "increase_budget" for item in result.next_actions))

    def test_bootstrap_picks_workspace_scope_when_narrowed_workspace_fits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Tarel(Path(tmp) / ".tarel")
            sdk.runtime.graph_store().save(_make_graph("sales_db", object_count=3))
            sdk.runtime.graph_store().save(
                _make_graph("hr_db", object_count=20, fields_per_object=10)
            )
            sdk.workspace.create("corp")
            sdk.workspace.define_system("corp", "sales", graphs=("sales_db",))
            sdk.workspace.define_system("corp", "hr", graphs=("hr_db",))

            result = sdk.context.bootstrap(
                workspace="corp",
                systems=("sales",),
                task="monthly orders",
                budget_tokens=6_000,
            )
            self.assertEqual(result.strategy, "workspace_scope")
            self.assertTrue(result.coverage.complete)
            self.assertEqual(result.coverage.included_objects, 3)

    def test_cli_and_mcp_bootstrap_payload_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path.cwd()
            root = Path(tmp) / ".tarel"
            sdk = Tarel(root)
            sdk.runtime.graph_store().save(_make_graph("demo", object_count=4))

            buf = io.StringIO()
            try:
                os.chdir(tmp)
                with contextlib.redirect_stdout(buf):
                    code = main(
                        [
                            "context",
                            "bootstrap",
                            "demo",
                            "--task",
                            "orders",
                            "--budget-tokens",
                            "8000",
                            "--format",
                            "json",
                        ]
                    )
            finally:
                os.chdir(cwd)
            self.assertEqual(code, 0)
            cli_payload = json.loads(buf.getvalue())

            dispatcher = TarelMcpDispatcher(McpServerConfig(state_root=root))
            mcp_payload = dispatcher.context_bootstrap(
                graph="demo",
                task="orders",
                budget_tokens=8000,
            )
            self.assertEqual(mcp_payload["status"], "ok")
            mcp_body = {k: v for k, v in mcp_payload.items() if k != "status"}
            self.assertEqual(cli_payload, mcp_body)


if __name__ == "__main__":
    unittest.main()
