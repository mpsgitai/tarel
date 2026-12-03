"""Tests for BM25 section-based knowledge retrieval and typed lineage references."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.knowledge.contracts import KnowledgeFailure
from tarel.knowledge.sections import split_knowledge_sections
from tarel.lineage.contracts import (
    LineageDefinition,
    LineageDocument,
    LineageEvidence,
    LineageReview,
    LineageStep,
    LineageWriteSource,
    LineageWriteUnit,
)
from tarel.sdk import Tarel


def _orders_graph() -> GraphDocument:
    table_id = "table:dwh.fact_orders"
    return GraphDocument(
        name="retail",
        connector="sqlserver",
        source_type="sqlserver",
        catalog="retail",
        dialect="tsql",
        nodes=(
            GraphNode(
                id=table_id,
                type="table",
                label="dwh.fact_orders",
                metadata={"namespace": "dwh", "name": "fact_orders"},
            ),
            GraphNode(
                id="field:dwh.fact_orders.order_id",
                type="field",
                label="order_id",
                metadata={"object_id": table_id, "data_type": "int", "position": 1},
            ),
            GraphNode(
                id="field:dwh.fact_orders.net_revenue_eur",
                type="field",
                label="net_revenue_eur",
                metadata={"object_id": table_id, "data_type": "decimal(18,2)", "position": 2},
            ),
        ),
        edges=(),
    )


def _etl_lineage() -> LineageDocument:
    evidence = LineageEvidence(
        source="sql/usp_load_orders.sql",
        reference="usp_load_orders",
        reason="INSERT INTO dwh.fact_orders from stg.orders",
        line_start=10,
        line_end=25,
    )
    return LineageDocument(
        name="nightly_etl",
        source_kind="sql_folder",
        source_name="etl_scripts",
        source_reference="sql/",
        source_revision="0" * 64,
        workflow_id="wf:nightly",
        workflow_name="Nightly ETL",
        definitions=(
            LineageDefinition(
                id="def:usp_load_orders",
                external_id="usp_load_orders",
                kind="procedure",
                name="usp_load_orders",
                qualified_name="etl.usp_load_orders",
                language="tsql",
                source_reference="sql/usp_load_orders.sql",
                content_hash="a" * 64,
                revision="b" * 64,
            ),
        ),
        steps=(
            LineageStep(
                id="step:load_orders",
                external_id="step_load_orders",
                name="Load Orders Fact",
                definition_id="def:usp_load_orders",
                depends_on=(),
            ),
        ),
        write_units=(
            LineageWriteUnit(
                id="wu:1",
                definition_id="def:usp_load_orders",
                operation="insert",
                target="dwh.fact_orders",
                state="validated",
                evidence=evidence,
                sources=(
                    LineageWriteSource(
                        target="stg.orders",
                        role="business_data",
                        via=(),
                        evidence=evidence,
                    ),
                ),
                reviews=(LineageReview(decision="validate", reason="Verified procedure"),),
            ),
        ),
    )


class KnowledgeSectionsAndLineageTests(unittest.TestCase):
    def test_markdown_splitter_ignores_headings_inside_fenced_code_blocks(self) -> None:
        doc = (
            "# Overview\n"
            "Intro text.\n\n"
            "```sql\n"
            "# Not a heading\n"
            "SELECT 1;\n"
            "```\n\n"
            "## Target Section\n"
            "Important rule.\n"
        )
        sections = split_knowledge_sections(doc)
        self.assertEqual([s.heading for s in sections], ["Overview", "Target Section"])
        self.assertEqual(sections[1].heading_path, ("Overview", "Target Section"))

    def test_bm25_section_retrieval_picks_late_relevant_section_under_tight_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".tarel"
            sdk = Tarel(root)
            sdk.runtime.graph_store().save(_orders_graph())

            long_doc = Path(tmp) / "etl_runbook.md"
            filler = "\n\n".join(
                f"## Module {i}: Legacy Archive\n"
                f"Routine housekeeping for archive_batch_{i}. "
                + ("General operational notes about backup windows. " * 6)
                for i in range(1, 9)
            )
            relevant_tail = (
                "\n\n## Nightly Orders Load (etl.usp_load_orders)\n"
                "Table dwh.fact_orders computes net_revenue_eur after deducting credit memos "
                "and excludes cancelled test orders from stg.orders.\n"
            )
            long_doc.write_text(
                "# Enterprise DWH Runbook\n\n" + filler + relevant_tail,
                encoding="utf-8",
            )

            sdk.knowledge.add("etl-runbook", long_doc, scope="graph:retail", state="validated")
            resolved = sdk.knowledge.resolve("retail", "dwh.fact_orders", max_characters=450)

            self.assertEqual(len(resolved.documents), 1)
            doc = resolved.documents[0]
            self.assertTrue(doc.reference.truncated)
            self.assertIn("net_revenue_eur", doc.content)
            self.assertIn("usp_load_orders", doc.content)
            self.assertLessEqual(len(doc.content), 450)
            self.assertTrue(doc.reference.sections)
            self.assertIn(
                "Nightly Orders Load (etl.usp_load_orders)",
                [section.heading for section in doc.reference.sections],
            )

    def test_lineage_linked_knowledge_resolves_for_touched_object_and_validates_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".tarel"
            sdk = Tarel(root)
            sdk.runtime.graph_store().save(_orders_graph())
            sdk.runtime.lineage_store().save(_etl_lineage())

            proc_doc = Path(tmp) / "usp_load_orders.md"
            proc_doc.write_text(
                "# Procedure Runbook\n\n"
                "## Unrelated Procedure\n"
                + ("Details about usp_cleanup_temp tables. " * 15)
                + "\n\n## etl.usp_load_orders\n"
                "Dedupes incoming orders by order_id before inserting into dwh.fact_orders.\n",
                encoding="utf-8",
            )

            # A doc scoped to another graph still resolves via its typed lineage_ref.
            other_graph = GraphDocument(
                name="etl_meta",
                connector="sqlite",
                source_type="sqlite",
                catalog="etl_meta",
                dialect="sqlite",
                nodes=(),
                edges=(),
            )
            sdk.runtime.graph_store().save(other_graph)

            added = sdk.knowledge.add(
                "proc-orders-doc",
                proc_doc,
                scope="graph:etl_meta",
                lineage_refs=("definition:nightly_etl:etl.usp_load_orders",),
                state="validated",
            )
            self.assertEqual(len(added.document.lineage_refs), 1)
            self.assertEqual(added.document.lineage_refs[0].reference, "def:usp_load_orders")

            # Resolving for dwh.fact_orders in graph 'retail' automatically pulls in the
            # lineage-linked doc even though its scope is 'graph:etl_meta'!
            resolved = sdk.knowledge.resolve("retail", "dwh.fact_orders", max_characters=350)
            self.assertEqual([d.reference.id for d in resolved.documents], ["proc-orders-doc"])
            self.assertIn("Dedupes incoming orders", resolved.documents[0].content)
            self.assertEqual(len(resolved.documents[0].reference.lineage_refs), 1)

            # Unknown lineage definition is rejected cleanly.
            with self.assertRaises(KnowledgeFailure) as err:
                sdk.knowledge.add(
                    "bad-lineage-doc",
                    proc_doc,
                    scope="global",
                    lineage_refs=("definition:nightly_etl:does_not_exist",),
                )
            self.assertEqual(err.exception.code, "knowledge_lineage_not_found")


if __name__ == "__main__":
    unittest.main()
