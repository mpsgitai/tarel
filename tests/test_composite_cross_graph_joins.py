"""Tests for composite (multi-field) cross-graph workspace relationships."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from tarel.cli import main
from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.sdk import Tarel
from tarel.workspaces.contracts import (
    WorkspaceDocument,
    WorkspaceFailure,
    WorkspaceRelationship,
    WorkspaceRelationshipEndpoint,
    WorkspaceSystem,
    validate_workspace,
)
from tarel.workspaces.projection import project_workspace_scope


def _sap_graph(name: str, table: str, fields: tuple[str, ...]) -> GraphDocument:
    table_id = f"table:sap.{table}"
    nodes = [
        GraphNode(
            id=table_id,
            type="table",
            label=f"sap.{table}",
            metadata={"namespace": "sap", "name": table},
        )
    ]
    for pos, field_name in enumerate(fields, start=1):
        nodes.append(
            GraphNode(
                id=f"field:sap.{table}.{field_name}",
                type="field",
                label=field_name,
                metadata={
                    "object_id": table_id,
                    "data_type": "nvarchar(10)",
                    "nullable": False,
                    "position": pos,
                    "is_primary_key": pos <= 2,
                },
            )
        )
    return GraphDocument(
        name=name,
        connector="sqlserver",
        source_type="sqlserver",
        catalog=name,
        dialect="tsql",
        nodes=tuple(nodes),
        edges=(),
    )


class CompositeCrossGraphJoinTests(unittest.TestCase):
    def test_composite_cross_graph_join_projects_and_compiles_into_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".tarel"
            sdk = Tarel(root)
            erp = _sap_graph("erp", "bkpf", ("MANDT", "BUKRS", "BELNR", "AMOUNT"))
            dwh = _sap_graph("dwh", "fact_gl", ("MANDT", "BUKRS", "DOC_NO", "NET_EUR"))
            sdk.runtime.graph_store().save(erp)
            sdk.runtime.graph_store().save(dwh)

            sdk.workspace.create("finance", description="SAP ERP to DWH")
            sdk.workspace.define_system("finance", "sap_erp", graphs=("erp",))
            sdk.workspace.define_system("finance", "dwh_core", graphs=("dwh",))

            added = sdk.workspace.add_relationship(
                "finance",
                source=("erp:sap.bkpf.MANDT", "erp:sap.bkpf.BUKRS"),
                target=("dwh:sap.fact_gl.MANDT", "dwh:sap.fact_gl.BUKRS"),
                reason="Composite SAP client + company code join.",
                validated=True,
            )
            rel = added.relationship
            self.assertEqual(rel.source.fields, ("MANDT", "BUKRS"))
            self.assertEqual(rel.target.fields, ("MANDT", "BUKRS"))

            ws = sdk.workspace.load("finance")
            scope = sdk.workspace.scope("finance")
            projection = project_workspace_scope(ws, {"erp": erp, "dwh": dwh}, scope)
            cross_edges = [
                edge
                for edge in projection.edges
                if edge.metadata.get("candidate_kind") == "cross_graph_join"
            ]
            self.assertEqual(len(cross_edges), 1)
            self.assertEqual(cross_edges[0].metadata["from_fields"], ["MANDT", "BUKRS"])
            self.assertEqual(cross_edges[0].metadata["to_fields"], ["MANDT", "BUKRS"])
            self.assertNotIn("from_field", cross_edges[0].metadata)

            ctx = sdk.context.workspace("finance", "bkpf fact_gl", max_objects=10)
            self.assertEqual(len(ctx.joins), 1)
            self.assertEqual(ctx.joins[0].from_fields, ("MANDT", "BUKRS"))
            self.assertEqual(ctx.joins[0].to_fields, ("MANDT", "BUKRS"))

    def test_cli_adds_composite_workspace_relationship_with_repeated_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path.cwd()
            root = Path(tmp) / ".tarel"
            sdk = Tarel(root)
            sdk.runtime.graph_store().save(_sap_graph("erp", "bkpf", ("MANDT", "BUKRS")))
            sdk.runtime.graph_store().save(_sap_graph("dwh", "fact_gl", ("MANDT", "BUKRS")))
            sdk.workspace.create("finance")
            sdk.workspace.define_system("finance", "sap_erp", graphs=("erp",))
            sdk.workspace.define_system("finance", "dwh_core", graphs=("dwh",))

            buf = io.StringIO()
            try:
                os.chdir(tmp)
                with contextlib.redirect_stdout(buf):
                    code = main(
                        [
                            "workspace",
                            "relationship",
                            "add",
                            "finance",
                            "--from",
                            "erp:sap.bkpf.MANDT",
                            "--from",
                            "erp:sap.bkpf.BUKRS",
                            "--to",
                            "dwh:sap.fact_gl.MANDT",
                            "--to",
                            "dwh:sap.fact_gl.BUKRS",
                            "--reason",
                            "Composite SAP key",
                            "--validated",
                            "--format",
                            "json",
                        ]
                    )
            finally:
                os.chdir(cwd)
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            rel = payload["relationships"][0]
            self.assertEqual(rel["source"]["fields"], ["MANDT", "BUKRS"])
            self.assertEqual(rel["target"]["fields"], ["MANDT", "BUKRS"])

    def test_validation_rejects_mismatched_and_duplicate_field_pairs(self) -> None:
        bad_ws = WorkspaceDocument(
            name="finance",
            systems=(WorkspaceSystem(name="s", graphs=("erp", "dwh")),),
            relationships=(
                WorkspaceRelationship(
                    id="rel-bad",
                    source=WorkspaceRelationshipEndpoint(
                        "erp", "table:sap.bkpf", ("MANDT", "BUKRS")
                    ),
                    target=WorkspaceRelationshipEndpoint("dwh", "table:sap.fact_gl", ("MANDT",)),
                    state="draft",
                    origin="human",
                    reason="Mismatched count",
                ),
            ),
        )
        with self.assertRaises(WorkspaceFailure) as ctx:
            validate_workspace(bad_ws)
        self.assertEqual(ctx.exception.code, "invalid_workspace")

        with tempfile.TemporaryDirectory() as tmp:
            sdk = Tarel(Path(tmp) / ".tarel")
            sdk.runtime.graph_store().save(_sap_graph("erp", "bkpf", ("MANDT", "BUKRS")))
            sdk.runtime.graph_store().save(_sap_graph("dwh", "fact_gl", ("MANDT", "BUKRS")))
            sdk.workspace.create("finance")
            sdk.workspace.define_system("finance", "s", graphs=("erp", "dwh"))

            with self.assertRaises(WorkspaceFailure) as dup_ctx:
                sdk.workspace.add_relationship(
                    "finance",
                    source=("erp:sap.bkpf.MANDT", "erp:sap.bkpf.MANDT"),
                    target=("dwh:sap.fact_gl.MANDT", "dwh:sap.fact_gl.BUKRS"),
                    reason="Duplicate source field",
                )
            self.assertEqual(dup_ctx.exception.code, "invalid_relationship_fields")


if __name__ == "__main__":
    unittest.main()
