"""Application use cases for Semantic Bridge writeback, export, compare, impact, and runs."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from tarel.atomic import write_atomic
from tarel.errors import TarelError
from tarel.file_lock import file_lock
from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.runtime import TarelRuntime, resolve_runtime
from tarel.semantics.application import (
    SemanticImportResult,
    import_semantic_use_case,
    list_semantic_imports_use_case,
    load_semantic_import_use_case,
    plan_semantic_refresh_use_case,
)
from tarel.semantics.bindings import normalized_name
from tarel.semantics.compare import SemanticComparison, compare_semantic_documents
from tarel.semantics.contracts import SemanticImportDocument
from tarel.semantics.errors import SemanticFailure
from tarel.semantics.export import SemanticExport, export_semantic_document
from tarel.semantics.impact import ImpactStart, SemanticImpact, semantic_impact
from tarel.semantics.store import RUNS_SCOPE
from tarel.semantics.writeback import (
    WritebackProposal,
    build_proposal,
    file_sha256,
    snapshot_files,
    write_source_files,
)


@dataclass(frozen=True, slots=True)
class SemanticApplyResult:
    proposal_id: str
    import_result: SemanticImportResult
    files_written: tuple[str, ...]
    approval: str

    def to_dict(self) -> dict[str, object]:
        return {
            "approval": self.approval,
            "changed": self.import_result.changed,
            "files_written": list(self.files_written),
            "import": self.import_result.document.summary_dict(),
            "proposal_id": self.proposal_id,
        }


@dataclass(frozen=True, slots=True)
class SemanticBridgeRunResult:
    run_id: str
    mode: str
    recorded_at: str
    items: tuple[dict[str, object], ...]
    path: Path

    def to_dict(self) -> dict[str, object]:
        return {
            "count": len(self.items),
            "items": list(self.items),
            "mode": self.mode,
            "path": str(self.path),
            "recorded_at": self.recorded_at,
            "run_id": self.run_id,
        }


def propose_semantic_writeback_use_case(
    name: str,
    *,
    runtime: TarelRuntime | None = None,
) -> WritebackProposal:
    rt = resolve_runtime(runtime)
    store = rt.semantic_import_store()
    document = store.load(name)
    proposal = build_proposal(document)  # verified by reading the patch back
    record: dict[str, object] = {
        **proposal.to_dict(),
        "patched": [{"content": content, "path": path} for path, content in proposal.patched],
        "status": "proposed",
    }
    store.save_record(name, "proposals", proposal.proposal_id, record)
    return proposal


def apply_semantic_writeback_use_case(
    name: str,
    proposal_id: str,
    *,
    approval: str,
    runtime: TarelRuntime | None = None,
) -> SemanticApplyResult:
    if not approval.strip():
        raise SemanticFailure(
            "semantic_approval_required",
            "Applying a semantic writeback proposal requires an explicit --approval value.",
        )
    rt = resolve_runtime(runtime)
    store = rt.semantic_import_store()
    with _bridge_lock(rt):
        document = store.load(name)
        record = store.load_record(name, "proposals", proposal_id)
        if record.get("import_revision") != document.revision:
            raise SemanticFailure(
                "stale_semantic_proposal",
                "The semantic import changed after this proposal was created; regenerate it.",
            )
        if document.origin is None:
            raise SemanticFailure("semantic_origin_unknown", f"Import {name} has no origin path.")
        # The stored record is only a pointer: the patch is derived again from the import, so
        # an edited proposal file can never smuggle other content into the source.
        proposal = build_proposal(document)
        if proposal.proposal_id != proposal_id:
            raise SemanticFailure(
                "stale_semantic_proposal",
                f"Proposal {proposal_id} no longer matches the import; regenerate it.",
            )
        if not proposal.patched:
            raise SemanticFailure(
                "empty_semantic_proposal",
                f"Proposal {proposal_id} has no file changes to apply.",
            )
        originals = snapshot_files(document)
        for entry in proposal.files:
            if file_sha256(document, entry.path) != entry.sha256_before:
                raise SemanticFailure(
                    "stale_semantic_source",
                    f"Source file {entry.path} changed on disk since proposal {proposal_id}.",
                    hint=f"Re-import with `tarel semantic import {name} --replace` first.",
                )
        contents = dict(proposal.patched)
        try:
            # Inside the guard: a failure after the first replaced file must restore it too.
            write_source_files(document, contents)
            result = import_semantic_use_case(
                name,
                graph_name=document.graph_name,
                source_path=Path(document.origin.path),
                format_name=document.format_name,
                replace_existing=True,
                runtime=rt,
            )
            _verify_applied(document, proposal, result)
        except Exception:
            write_source_files(document, {path: originals[path] for path in contents})
            store.save(document)
            raise
        record["status"] = "applied"
        record["approval"] = approval.strip()
        record["applied_at"] = datetime.now(UTC).isoformat()
        record["result_revision"] = result.document.revision
        store.save_record(name, "proposals", proposal_id, record)
    return SemanticApplyResult(
        proposal_id=proposal_id,
        import_result=result,
        files_written=tuple(sorted(contents)),
        approval=approval.strip(),
    )


def _verify_applied(
    before: SemanticImportDocument,
    proposal: WritebackProposal,
    result: SemanticImportResult,
) -> None:
    """After writing, every proposed field must have converged and no definition moved."""
    problems: list[str] = []
    after_definition = result.document.fingerprints()["definition_sha256"]
    if after_definition != before.fingerprints()["definition_sha256"]:
        problems.append("the definition fingerprint changed")
    outcomes = {(item.target_id, item.field): item.outcome for item in result.merge}
    for change in proposal.changes:
        if outcomes.get((change.target_id, change.field)) != "converged":
            problems.append(f"{change.target_id} {change.field} did not converge")
    if problems:
        raise SemanticFailure(
            "semantic_writeback_unverified",
            "Writeback was rolled back: " + "; ".join(problems[:5]),
            details={"problems": problems},
        )


def export_semantic_use_case(
    name: str,
    *,
    format_name: str,
    output_dir: Path | None = None,
    runtime: TarelRuntime | None = None,
) -> SemanticExport:
    document = load_semantic_import_use_case(name, runtime=runtime)
    exported = export_semantic_document(document, format_name)
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in exported.files:
            write_atomic(output_dir / rel_path, content, prefix=".semantic-export-")
    return exported


def compare_semantic_use_case(
    left_name: str,
    right_name: str,
    *,
    runtime: TarelRuntime | None = None,
) -> SemanticComparison:
    left = load_semantic_import_use_case(left_name, runtime=runtime)
    right = load_semantic_import_use_case(right_name, runtime=runtime)
    return compare_semantic_documents(left, right)


def impact_semantic_use_case(
    *,
    graph_name: str,
    field_refs: Sequence[str] = (),
    object_refs: Sequence[str] = (),
    from_observe: bool = False,
    as_of: str | None = None,
    include_lineage: bool = True,
    runtime: TarelRuntime | None = None,
) -> SemanticImpact:
    rt = resolve_runtime(runtime)
    graph = rt.graph_store().load(graph_name)
    documents = list_semantic_imports_use_case(graph_name=graph_name, runtime=rt)
    starts: list[ImpactStart] = []
    warnings: list[str] = []

    for ref in field_refs:
        node = _resolve_field_node(graph, ref)
        if node is None:
            raise SemanticFailure(
                "semantic_impact_target_not_found",
                f"No unique field in graph {graph_name} matches: {ref}",
            )
        starts.append(
            ImpactStart(
                node_id=node.id,
                kind="field",
                label=_field_label(graph, node),
                evidence="requested",
                reason="requested field change",
                column_level=True,
            )
        )

    for ref in object_refs:
        node = _resolve_object_node(graph, ref)
        if node is None:
            raise SemanticFailure(
                "semantic_impact_target_not_found",
                f"No unique object in graph {graph_name} matches: {ref}",
            )
        starts.append(
            ImpactStart(
                node_id=node.id,
                kind="object",
                label=node.label,
                evidence="requested",
                reason="requested object change",
                column_level=False,
            )
        )

    if from_observe:
        _append_observe_starts(rt, graph, starts, warnings, as_of=as_of)

    if not starts:
        raise SemanticFailure(
            "semantic_impact_empty",
            "Provide --field, --object, or --from-observe with active findings.",
        )

    if include_lineage:
        _widen_with_lineage(rt, graph, starts, warnings)

    changed_objects = {item.node_id for item in starts if item.kind == "object"}
    column_objects = {
        node.id: owner
        for node in graph.nodes
        if (owner := str(node.metadata.get("object_id") or "")) in changed_objects
    }
    return semantic_impact(
        graph_name,
        documents,
        tuple(starts),
        column_objects=column_objects,
        warnings=tuple(warnings),
    )


def run_semantic_bridge_use_case(
    *,
    workspace: str | None = None,
    graph_name: str | None = None,
    names: Sequence[str] = (),
    mode: str = "observe",
    runtime: TarelRuntime | None = None,
) -> SemanticBridgeRunResult:
    if mode != "observe":
        raise SemanticFailure(
            "unsupported_semantic_run_mode",
            f"Automated bridge runs only support mode 'observe' (got '{mode}').",
        )
    rt = resolve_runtime(runtime)
    documents = list_semantic_imports_use_case(graph_name=graph_name, runtime=rt)
    if workspace is not None:
        ws = rt.workspace_store().load(workspace)
        allowed = {graph for system in ws.systems for graph in system.graphs}
        documents = tuple(
            item for item in documents if item.graph_name is None or item.graph_name in allowed
        )
    if names:
        wanted = set(names)
        documents = tuple(item for item in documents if item.name in wanted)

    items: list[dict[str, object]] = []
    with _bridge_lock(rt):
        for doc in documents:
            items.append(_run_item(doc, rt))

    recorded_at = datetime.now(UTC).isoformat()
    digest = hashlib.sha256(
        json.dumps({"items": items, "recorded_at": recorded_at}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:12]
    run_id = f"run-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{digest}"
    payload: dict[str, object] = {
        "count": len(items),
        "items": items,
        "mode": mode,
        "recorded_at": recorded_at,
        "run_id": run_id,
    }
    path = rt.semantic_import_store().save_record(RUNS_SCOPE, "runs", run_id, payload)
    return SemanticBridgeRunResult(
        run_id=run_id,
        mode=mode,
        recorded_at=recorded_at,
        items=tuple(items),
        path=path,
    )


def _run_item(doc: SemanticImportDocument, rt: TarelRuntime) -> dict[str, object]:
    """Refresh one import's TAREL snapshot from its origin; the source is never written.

    An incomplete re-read never replaces a complete stored import, and a failing import is
    reported with its error code instead of aborting the run."""
    base: dict[str, object] = {"graph_name": doc.graph_name, "name": doc.name}
    if doc.origin is None or not Path(doc.origin.path).exists():
        return {**base, "revision": doc.revision, "status": "origin_missing"}
    try:
        plan = plan_semantic_refresh_use_case(doc.name, runtime=rt)
        conflicts = sum(1 for item in plan.merge if item.outcome == "conflict")
        summary = plan.changes.to_dict() if plan.changes is not None else None
        if not plan.changed:
            return {
                **base,
                "changed": False,
                "conflicts": conflicts,
                "revision": doc.revision,
                "status": "unchanged",
            }
        if doc.complete and not plan.document.complete:
            return {
                **base,
                "change_summary": summary,
                "changed": False,
                "conflicts": conflicts,
                "revision": doc.revision,
                "status": "incomplete_kept_previous",
            }
        result = import_semantic_use_case(
            doc.name,
            graph_name=doc.graph_name,
            source_path=Path(doc.origin.path),
            format_name=doc.format_name,
            replace_existing=True,
            runtime=rt,
        )
    except TarelError as exc:
        return {
            **base,
            "error": exc.code,
            "message": str(exc),
            "revision": doc.revision,
            "status": "failed",
        }
    return {
        **base,
        "change_summary": summary,
        "changed": result.changed,
        "conflicts": conflicts,
        "revision": result.document.revision,
        "status": "updated",
    }


def _bridge_lock(rt: TarelRuntime) -> AbstractContextManager[None]:
    """One writer of semantic sources and snapshots at a time (cron run vs. manual apply)."""
    return _timed_lock(rt.semantic_import_store().root / ".bridge.lock")


@contextmanager
def _timed_lock(path: Path) -> Iterator[None]:
    try:
        with file_lock(path, timeout=30.0):
            yield
    except TimeoutError as exc:
        raise SemanticFailure(
            "semantic_bridge_busy",
            "Another semantic bridge run or writeback holds the lock.",
            retryable=True,
        ) from exc


def _resolve_object_node(graph: GraphDocument, ref: str) -> GraphNode | None:
    nodes = [node for node in graph.nodes if node.type in {"table", "view"}]
    for node in nodes:
        if node.id == ref:
            return node
    key = normalized_name(ref)
    matches = [
        node
        for node in nodes
        if normalized_name(node.label) == key
        or normalized_name(str(node.metadata.get("name") or "")) == key
        or normalized_name(f"{graph.catalog}.{node.label}") == key
    ]
    return matches[0] if len(matches) == 1 else None


def _resolve_field_node(graph: GraphDocument, ref: str) -> GraphNode | None:
    node_by_id = graph.node_by_id()
    fields = [node for node in graph.nodes if node.type == "field"]
    for node in fields:
        if node.id == ref:
            return node
    parts = [part.strip() for part in ref.split(".") if part.strip()]
    if len(parts) < 2:
        return None
    field_key = normalized_name(parts[-1])
    obj_ref = ".".join(parts[:-1])
    obj_node = _resolve_object_node(graph, obj_ref)
    if obj_node is not None:
        matches = [
            node
            for node in fields
            if node.metadata.get("object_id") == obj_node.id
            and normalized_name(node.label) == field_key
        ]
        return matches[0] if len(matches) == 1 else None
    matches = [
        node
        for node in fields
        if normalized_name(node.label) == field_key
        and (parent := node_by_id.get(str(node.metadata.get("object_id") or ""))) is not None
        and normalized_name(parent.label).endswith(normalized_name(obj_ref))
    ]
    return matches[0] if len(matches) == 1 else None


def _field_label(graph: GraphDocument, field_node: GraphNode) -> str:
    parent = graph.node_by_id().get(str(field_node.metadata.get("object_id") or ""))
    return f"{parent.label}.{field_node.label}" if parent is not None else field_node.label


def _append_observe_starts(
    rt: TarelRuntime,
    graph: GraphDocument,
    starts: list[ImpactStart],
    warnings: list[str],
    *,
    as_of: str | None,
) -> None:
    from tarel.observe.application import observe_digest_use_case

    digest = observe_digest_use_case(graphs=(graph.name,), as_of=as_of, runtime=rt)
    node_by_id = graph.node_by_id()
    for finding in digest.anomalies:
        field_added = False
        for signal in finding.signals:
            if signal.field:
                fnode = _resolve_field_node(graph, f"{finding.object_id}.{signal.field}") or next(
                    (
                        n
                        for n in graph.nodes
                        if n.type == "field"
                        and n.metadata.get("object_id") == finding.object_id
                        and normalized_name(n.label) == normalized_name(signal.field)
                    ),
                    None,
                )
                if fnode is not None:
                    starts.append(
                        ImpactStart(
                            node_id=fnode.id,
                            kind="field",
                            label=_field_label(graph, fnode),
                            evidence="observe",
                            reason=signal.summary,
                            finding_id=finding.finding_id,
                            column_level=True,
                        )
                    )
                    field_added = True
        if not field_added and finding.object_id in node_by_id:
            obj = node_by_id[finding.object_id]
            starts.append(
                ImpactStart(
                    node_id=obj.id,
                    kind="object",
                    label=obj.label,
                    evidence="observe",
                    reason=finding.summary,
                    finding_id=finding.finding_id,
                    column_level=False,
                )
            )
    if not digest.anomalies:
        warnings.append("Observe digest has no active anomalies for this graph.")


def _widen_with_lineage(
    rt: TarelRuntime,
    graph: GraphDocument,
    starts: list[ImpactStart],
    warnings: list[str],
) -> None:
    from tarel.lineage.trace_application import trace_lineage_use_case

    lineages = rt.lineage_store().list()
    if not lineages:
        return
    seen = {(item.kind, item.node_id) for item in starts}
    node_by_id = graph.node_by_id()
    for start in list(starts):
        try:
            trace = trace_lineage_use_case(
                start.label,
                lineage_names=tuple(lineages),
                graph_names=(graph.name,),
                direction="down",
                runtime=rt,
            )
        except TarelError as exc:
            # A start without lineage is the normal case; any other failure stays visible.
            if exc.code != "lineage_reference_not_found":
                warnings.append(f"Lineage widening skipped for {start.label}: {exc.code}")
            continue
        prefix = f"graph:{graph.name}:"
        for hop in trace.downstream:
            # The lineage network namespaces graph nodes as ``graph:<graph>:<node id>``.
            target_id = hop.target.id.removeprefix(prefix)
            if target_id not in node_by_id:
                continue
            node = node_by_id[target_id]
            kind = "field" if node.type == "field" else "object"
            if (kind, node.id) in seen:
                continue
            seen.add((kind, node.id))
            starts.append(
                ImpactStart(
                    node_id=node.id,
                    kind=kind,
                    label=_field_label(graph, node) if kind == "field" else node.label,
                    evidence="lineage",
                    reason=f"downstream via {hop.relation}",
                    column_level=(kind == "field"),
                )
            )
