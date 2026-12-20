"""``tarel.semantic``: imported semantic models and Semantic Bridge operations."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from tarel.sdk._base import RuntimeAPI
from tarel.semantics.application import (
    SemanticImportResult,
    bind_semantic_import_use_case,
    edit_semantic_source_use_case,
    import_semantic_use_case,
    list_semantic_imports_use_case,
    load_semantic_import_use_case,
    plan_semantic_refresh_use_case,
    review_semantic_target_use_case,
    semantic_formats_use_case,
)
from tarel.semantics.bridge_application import (
    SemanticApplyResult,
    SemanticBridgeRunResult,
    apply_semantic_writeback_use_case,
    compare_semantic_use_case,
    export_semantic_use_case,
    impact_semantic_use_case,
    propose_semantic_writeback_use_case,
    run_semantic_bridge_use_case,
)
from tarel.semantics.compare import SemanticComparison
from tarel.semantics.contracts import SemanticImportDocument
from tarel.semantics.export import SemanticExport
from tarel.semantics.impact import SemanticImpact
from tarel.semantics.readers import SemanticFormat
from tarel.semantics.writeback import WritebackProposal


class SemanticAPI(RuntimeAPI):
    """Import, bind, review, compare, export, and trace impact over external semantic models."""

    def formats(self) -> tuple[SemanticFormat, ...]:
        return semantic_formats_use_case()

    def list(self, *, graph: str | None = None) -> tuple[SemanticImportDocument, ...]:
        return list_semantic_imports_use_case(graph_name=graph, runtime=self._runtime)

    def load(self, name: str) -> SemanticImportDocument:
        return load_semantic_import_use_case(name, runtime=self._runtime)

    def import_file(
        self,
        name: str,
        *,
        source: str | Path,
        graph: str | None = None,
        format_name: str = "apache-ossie",
        replace: bool = False,
    ) -> SemanticImportResult:
        return import_semantic_use_case(
            name,
            graph_name=graph,
            source_path=Path(source),
            format_name=format_name,
            replace_existing=replace,
            runtime=self._runtime,
        )

    def bind(
        self,
        name: str,
        *,
        graph: str | None = None,
        unbound: bool = False,
        target_id: str | None = None,
        graph_id: str | None = None,
        keep_unbound: bool = False,
        clear_override: bool = False,
        reason: str | None = None,
        revision: str | None = None,
    ) -> SemanticImportResult:
        return bind_semantic_import_use_case(
            name,
            graph_name=graph,
            unbound=unbound,
            target_id=target_id,
            graph_id=graph_id,
            keep_unbound=keep_unbound,
            clear_override=clear_override,
            reason=reason,
            expected_revision=revision,
            runtime=self._runtime,
        )

    def edit(
        self,
        name: str,
        target_id: str,
        patch: dict[str, object],
        *,
        reason: str,
        revision: str | None = None,
    ) -> SemanticImportResult:
        return edit_semantic_source_use_case(
            name,
            target_id,
            patch,
            reason=reason,
            expected_revision=revision,
            runtime=self._runtime,
        )

    def review(
        self,
        name: str,
        target_id: str,
        *,
        state: str,
        reviewer: str,
        reason: str,
        revision: str | None = None,
    ) -> SemanticImportResult:
        return review_semantic_target_use_case(
            name,
            target_id,
            state=state,
            reviewer=reviewer,
            reason=reason,
            expected_revision=revision,
            runtime=self._runtime,
        )

    def plan(
        self,
        name: str,
        *,
        source: str | Path | None = None,
    ) -> SemanticImportResult:
        return plan_semantic_refresh_use_case(
            name,
            source_path=Path(source) if source is not None else None,
            runtime=self._runtime,
        )

    def propose(self, name: str) -> WritebackProposal:
        return propose_semantic_writeback_use_case(name, runtime=self._runtime)

    def apply(self, name: str, proposal_id: str, *, approval: str) -> SemanticApplyResult:
        return apply_semantic_writeback_use_case(
            name,
            proposal_id,
            approval=approval,
            runtime=self._runtime,
        )

    def export(
        self,
        name: str,
        *,
        format_name: str,
        output_dir: str | Path | None = None,
    ) -> SemanticExport:
        return export_semantic_use_case(
            name,
            format_name=format_name,
            output_dir=Path(output_dir) if output_dir is not None else None,
            runtime=self._runtime,
        )

    def compare(self, left_name: str, right_name: str) -> SemanticComparison:
        return compare_semantic_use_case(left_name, right_name, runtime=self._runtime)

    def impact(
        self,
        *,
        graph: str,
        fields: Sequence[str] = (),
        objects: Sequence[str] = (),
        from_observe: bool = False,
        as_of: str | None = None,
        include_lineage: bool = True,
    ) -> SemanticImpact:
        return impact_semantic_use_case(
            graph_name=graph,
            field_refs=fields,
            object_refs=objects,
            from_observe=from_observe,
            as_of=as_of,
            include_lineage=include_lineage,
            runtime=self._runtime,
        )

    def run(
        self,
        *,
        workspace: str | None = None,
        graph: str | None = None,
        names: Sequence[str] = (),
        mode: str = "observe",
    ) -> SemanticBridgeRunResult:
        return run_semantic_bridge_use_case(
            workspace=workspace,
            graph_name=graph,
            names=names,
            mode=mode,
            runtime=self._runtime,
        )
