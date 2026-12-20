"""Use cases for source-faithful semantic imports: import, bind, edit, review and plan.

A re-import never discards local work silently: overlays go through the three-way merge,
reviews and binding overrides of vanished targets are reported as dropped, and every changed
field is listed in the result.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from tarel.graph.contracts import GraphDocument
from tarel.runtime import TarelRuntime, resolve_runtime
from tarel.semantics.bindings import BINDING_DIAGNOSTIC_CODES, bind_semantic_models
from tarel.semantics.changes import SemanticChangeSet, classify_changes
from tarel.semantics.contracts import (
    REVIEW_STATES,
    SemanticBindingOverride,
    SemanticFailure,
    SemanticImportDocument,
    SemanticOrigin,
    SemanticReview,
    SemanticSourceEdit,
    effective_documentation,
    semantic_target_original_values,
    semantic_target_values,
    validate_semantic_import,
)
from tarel.semantics.fingerprints import target_documentation_sha256
from tarel.semantics.merge import MergeOutcome, merge_edits
from tarel.semantics.model import (
    SemanticDataset,
    SemanticField,
    SemanticRelationship,
    model_targets,
)
from tarel.semantics.readers import (
    FORMATS,
    SemanticFormat,
    read_semantic_import,
    semantic_format,
)
from tarel.semantics.source import read_semantic_source


@dataclass(frozen=True, slots=True)
class SemanticImportResult:
    document: SemanticImportDocument
    path: Path
    changed: bool
    changes: SemanticChangeSet | None = None
    merge: tuple[MergeOutcome, ...] = ()
    dropped: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            **self.document.summary_dict(),
            "changed": self.changed,
            "path": str(self.path),
            "merge": [item.to_dict() for item in self.merge if item.outcome != "noop"],
        }
        if self.changes is not None:
            payload["changes"] = self.changes.to_dict()
        if self.dropped:
            payload["dropped"] = list(self.dropped)
        return payload


def semantic_formats_use_case() -> tuple[SemanticFormat, ...]:
    return FORMATS


def import_semantic_use_case(
    name: str,
    *,
    source_path: Path,
    graph_name: str | None = None,
    format_name: str = "apache-ossie",
    replace_existing: bool = False,
    runtime: TarelRuntime | None = None,
) -> SemanticImportResult:
    """Read ``source_path``, bind it to ``graph_name`` (or the import's graph) and save it.

    An existing import keeps its graph; naming another graph fails, rebinding is a separate
    ``bind``. A changed source needs ``replace_existing``; overlays, reviews and overrides then
    go through the merge instead of blocking the replacement."""
    active = resolve_runtime(runtime)
    store = active.semantic_import_store()
    current = store.load(name) if store.exists(name) else None
    if (
        current is not None
        and graph_name is not None
        and current.graph_name is not None
        and current.graph_name != graph_name
    ):
        raise SemanticFailure(
            "semantic_import_graph_mismatch",
            f"Semantic import {name} already belongs to graph {current.graph_name}.",
            hint=f"Rebind it with `tarel semantic bind {name} --graph {graph_name}`.",
        )
    target_graph = graph_name or (current.graph_name if current is not None else None)
    document = _read(name, source_path, format_name, target_graph, current, runtime=active)
    if current is not None and _source_changed(current, document) and not replace_existing:
        raise SemanticFailure(
            "semantic_import_exists",
            f"Semantic import {name} has different source content or format; use --replace.",
            hint=f"Preview the change first with `tarel semantic plan {name}`.",
        )
    document, outcomes, dropped = carry_local_state(current, document)
    changes = classify_changes(current, document)
    if current is not None and document == current:
        return SemanticImportResult(
            document=current,
            path=store.path(name),
            changed=False,
            changes=changes,
            merge=outcomes,
        )
    path = store.save(document)
    return SemanticImportResult(
        document=document,
        path=path,
        changed=True,
        changes=changes,
        merge=outcomes,
        dropped=dropped,
    )


def plan_semantic_refresh_use_case(
    name: str,
    *,
    source_path: Path | None = None,
    runtime: TarelRuntime | None = None,
) -> SemanticImportResult:
    """What a re-import from the origin (or ``source_path``) would change; nothing is saved."""
    active = resolve_runtime(runtime)
    store = active.semantic_import_store()
    current = store.load(name)
    path = source_path or _origin_path(current)
    document = _read(name, path, current.format_name, current.graph_name, current, runtime=active)
    document, outcomes, dropped = carry_local_state(current, document)
    return SemanticImportResult(
        document=document,
        path=store.path(name),
        changed=document != current,
        changes=classify_changes(current, document),
        merge=outcomes,
        dropped=dropped,
    )


def carry_local_state(
    current: SemanticImportDocument | None,
    document: SemanticImportDocument,
) -> tuple[SemanticImportDocument, tuple[MergeOutcome, ...], tuple[str, ...]]:
    """Merge overlays and keep reviews and overrides whose targets still exist."""
    if current is None:
        return document, (), ()
    edits, outcomes = merge_edits(current.edits, document.models)
    targets = {target.id for _kind, target in model_targets(document.models)}
    reviews = tuple(item for item in current.reviews if item.target_id in targets)
    dropped = tuple(
        [f"review:{item.target_id}" for item in current.reviews if item.target_id not in targets]
        + [
            f"binding_override:{item.target_id}"
            for item in current.binding_overrides
            if item.target_id not in targets
        ]
    )
    merged = replace(document, edits=edits, reviews=reviews)
    validate_semantic_import(merged)
    return merged, outcomes, dropped


def bind_semantic_import_use_case(
    name: str,
    *,
    graph_name: str | None = None,
    unbound: bool = False,
    target_id: str | None = None,
    graph_id: str | None = None,
    keep_unbound: bool = False,
    clear_override: bool = False,
    reason: str | None = None,
    expected_revision: str | None = None,
    runtime: TarelRuntime | None = None,
) -> SemanticImportResult:
    """Rebind an import to a graph, or record one scoped binding override and rebind.

    ``target_id`` with ``graph_id`` pins a dataset, field or relationship; with
    ``keep_unbound`` it keeps the target unbound; with ``clear_override`` it removes the
    override. Overrides apply only to the graph they name."""
    active = resolve_runtime(runtime)
    store = active.semantic_import_store()
    current = store.load(name)
    _check_revision(current, expected_revision)
    if unbound and graph_name is not None:
        raise SemanticFailure("invalid_semantic_binding", "Use either --graph or --unbound.")
    target_graph = None if unbound else graph_name or current.graph_name
    graph = _graph(target_graph, runtime=active)
    overrides = current.binding_overrides
    if target_id is not None:
        if graph is None:
            raise SemanticFailure(
                "semantic_import_unbound",
                "A binding override needs a graph; bind the import first.",
            )
        overrides = _override(
            current, graph, target_id, graph_id, keep_unbound, clear_override, reason,
        )
    elif graph_id is not None or keep_unbound or clear_override:
        raise SemanticFailure(
            "invalid_semantic_binding",
            "--to, --keep-unbound and --clear need --target.",
        )
    diagnostics = [
        item for item in current.diagnostics if item.code not in BINDING_DIAGNOSTIC_CODES
    ]
    models = bind_semantic_models(current.models, graph, diagnostics, overrides)
    document = replace(
        current,
        graph_name=target_graph,
        models=models,
        diagnostics=tuple(diagnostics),
        binding_overrides=overrides,
    )
    validate_semantic_import(document)
    changes = classify_changes(current, document)
    if document == current:
        return SemanticImportResult(current, store.path(name), False, changes)
    return SemanticImportResult(document, store.save(document), True, changes)


def list_semantic_imports_use_case(
    *,
    graph_name: str | None = None,
    runtime: TarelRuntime | None = None,
) -> tuple[SemanticImportDocument, ...]:
    store = resolve_runtime(runtime).semantic_import_store()
    documents = tuple(store.load(name) for name in store.list())
    if graph_name is not None:
        documents = tuple(item for item in documents if item.graph_name == graph_name)
    return documents


def semantic_search_sources_use_case(
    graph_name: str,
    *,
    validated_only: bool = False,
    runtime: TarelRuntime | None = None,
) -> dict[str, tuple[tuple[str, str, int], ...]] | None:
    """Imported search terms by bound graph node ID, or ``None`` when no import is bound.

    Lexical search scores them like annotation text; BM25 and hybrid search append them to the
    in-memory BM25 documents. Vector indexes are not rebuilt, so the vector half of hybrid search
    does not see imported terms."""
    from tarel.semantics.projection import semantic_search_sources

    documents = list_semantic_imports_use_case(graph_name=graph_name, runtime=runtime)
    if not documents:
        return None
    return semantic_search_sources(documents, validated_only=validated_only)


def load_semantic_import_use_case(
    name: str,
    *,
    runtime: TarelRuntime | None = None,
) -> SemanticImportDocument:
    return resolve_runtime(runtime).semantic_import_store().load(name)


def edit_semantic_source_use_case(
    name: str,
    target_id: str,
    patch: dict[str, object],
    *,
    reason: str,
    expected_revision: str | None = None,
    clear: bool = False,
    runtime: TarelRuntime | None = None,
) -> SemanticImportResult:
    """Write or clear the documentation overlay of one target; the snapshot never changes."""
    store = resolve_runtime(runtime).semantic_import_store()
    document = store.load(name)
    _check_revision(document, expected_revision)
    if not reason.strip():
        raise SemanticFailure("semantic_edit_reason_required", "A semantic edit needs a reason.")
    base_description, base_synonyms = semantic_target_original_values(document, target_id)
    others = tuple(item for item in document.edits if item.target_id != target_id)
    if clear:
        if len(others) == len(document.edits):
            raise SemanticFailure(
                "semantic_edit_not_found",
                f"Semantic target has no overlay: {target_id}",
            )
        changed = replace(document, edits=others)
        return SemanticImportResult(changed, store.save(changed), True)
    unknown = set(patch) - {"description", "synonyms"}
    if unknown:
        raise SemanticFailure(
            "invalid_semantic_edit",
            "Unsupported semantic edit fields: " + ", ".join(sorted(unknown)),
        )
    if not patch:
        raise SemanticFailure("invalid_semantic_edit", "Semantic edit patch must not be empty.")
    current_description, current_synonyms = semantic_target_values(document, target_id)
    description = (
        _description(patch["description"]) if "description" in patch else current_description
    )
    synonyms = _synonyms(patch["synonyms"]) if "synonyms" in patch else current_synonyms
    existing = next((item for item in document.edits if item.target_id == target_id), None)
    resolves_conflict = existing is not None and existing.status == "conflict"
    # Re-submitting the local value of a conflicting overlay is a decision: it rebases the overlay
    # onto the current source and clears the conflict.
    if (description, synonyms) == (current_description, current_synonyms) and not resolves_conflict:
        raise SemanticFailure(
            "semantic_edit_no_change",
            "Semantic edit does not change the target.",
        )
    fields = tuple(
        field
        for field, differs in (
            ("description", description != base_description),
            ("synonyms", synonyms != base_synonyms),
        )
        if differs
    )
    edits = others
    if fields:
        edits = (
            *others,
            SemanticSourceEdit(
                target_id=target_id,
                fields=fields,
                description=description,
                synonyms=synonyms,
                base_description=base_description,
                base_synonyms=base_synonyms,
                reason=reason.strip(),
            ),
        )
    changed = replace(document, edits=edits)
    validate_semantic_import(changed)
    return SemanticImportResult(changed, store.save(changed), True)


def review_semantic_target_use_case(
    name: str,
    target_id: str,
    *,
    state: str,
    reviewer: str,
    reason: str,
    expected_revision: str | None = None,
    runtime: TarelRuntime | None = None,
) -> SemanticImportResult:
    """Record a human decision on the target's current effective documentation."""
    store = resolve_runtime(runtime).semantic_import_store()
    document = store.load(name)
    _check_revision(document, expected_revision)
    if state not in (*REVIEW_STATES, "unreviewed"):
        raise SemanticFailure(
            "invalid_semantic_review",
            "Review state must be one of: " + ", ".join((*REVIEW_STATES, "unreviewed")),
        )
    if not reviewer.strip() or not reason.strip():
        raise SemanticFailure(
            "invalid_semantic_review",
            "A semantic review needs a reviewer and a reason.",
        )
    if state == "unreviewed":
        # Withdrawing a decision removes the stored review; the derived state falls back to
        # ``imported`` or ``edited``.
        remaining = tuple(item for item in document.reviews if item.target_id != target_id)
        if len(remaining) == len(document.reviews):
            raise SemanticFailure(
                "semantic_review_not_found",
                f"Semantic target has no review to withdraw: {target_id}",
            )
        changed = replace(document, reviews=remaining)
        validate_semantic_import(changed)
        return SemanticImportResult(changed, store.save(changed), True)
    values = effective_documentation(document)
    if target_id not in values:
        raise SemanticFailure(
            "semantic_target_not_found",
            f"Semantic source target not found: {target_id}",
        )
    label, description, synonyms = values[target_id]
    review = SemanticReview(
        target_id=target_id,
        state=state,
        documentation_sha256=target_documentation_sha256(label, description, synonyms),
        reviewer=reviewer.strip(),
        reason=reason.strip(),
    )
    reviews = (*(item for item in document.reviews if item.target_id != target_id), review)
    changed = replace(document, reviews=reviews)
    validate_semantic_import(changed)
    return SemanticImportResult(changed, store.save(changed), True)


def read_semantic_patch(path_value: str) -> dict[str, object]:
    try:
        raw = (
            sys.stdin.read()
            if path_value == "-"
            else Path(path_value).read_text(encoding="utf-8")
        )
        payload = json.loads(raw)
    except FileNotFoundError as exc:
        raise SemanticFailure(
            "semantic_patch_not_found",
            f"Semantic patch not found: {path_value}",
        ) from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SemanticFailure(
            "invalid_semantic_edit",
            "Could not read semantic patch JSON.",
        ) from exc
    if not isinstance(payload, dict):
        raise SemanticFailure("invalid_semantic_edit", "Semantic patch root must be an object.")
    return payload


def read_import_source(
    name: str,
    source_path: Path,
    format_name: str,
    graph: GraphDocument | None,
    overrides: tuple[SemanticBindingOverride, ...],
) -> SemanticImportDocument:
    selected = semantic_format(format_name)
    source = read_semantic_source(source_path, suffixes=selected.suffixes)
    origin = SemanticOrigin(
        path=str(source_path.resolve()),
        kind="directory" if source_path.is_dir() else "file",
    )
    return read_semantic_import(
        name,
        graph=graph,
        source=source,
        format_name=selected.name,
        overrides=overrides,
        origin=origin,
    )


def _read(
    name: str,
    source_path: Path,
    format_name: str,
    graph_name: str | None,
    current: SemanticImportDocument | None,
    *,
    runtime: TarelRuntime,
) -> SemanticImportDocument:
    return read_import_source(
        name,
        source_path,
        format_name,
        _graph(graph_name, runtime=runtime),
        current.binding_overrides if current is not None else (),
    )


def _graph(name: str | None, *, runtime: TarelRuntime) -> GraphDocument | None:
    return runtime.graph_store().load(name) if name is not None else None


def _origin_path(document: SemanticImportDocument) -> Path:
    if document.origin is None:
        raise SemanticFailure(
            "semantic_origin_unknown",
            f"Semantic import {document.name} has no recorded origin; pass --source.",
        )
    return Path(document.origin.path)


def _source_changed(current: SemanticImportDocument, document: SemanticImportDocument) -> bool:
    return (
        current.snapshot.sha256 != document.snapshot.sha256
        or current.format_name != document.format_name
    )


def _override(
    document: SemanticImportDocument,
    graph: GraphDocument,
    target_id: str,
    graph_id: str | None,
    keep_unbound: bool,
    clear: bool,
    reason: str | None,
) -> tuple[SemanticBindingOverride, ...]:
    others = tuple(
        item
        for item in document.binding_overrides
        if not (item.target_id == target_id and item.graph_name == graph.name)
    )
    if clear:
        if len(others) == len(document.binding_overrides):
            raise SemanticFailure(
                "semantic_override_not_found",
                f"No binding override for {target_id} in graph {graph.name}.",
            )
        return others
    if (graph_id is None) == (not keep_unbound):
        raise SemanticFailure(
            "invalid_semantic_binding",
            "Name the graph ID with --to, or pass --keep-unbound.",
        )
    if not reason or not reason.strip():
        raise SemanticFailure("invalid_semantic_binding", "A binding override needs a reason.")
    target = next(
        (item for _kind, item in model_targets(document.models) if item.id == target_id),
        None,
    )
    if not isinstance(target, SemanticDataset | SemanticField | SemanticRelationship):
        raise SemanticFailure(
            "semantic_target_not_found",
            f"Binding overrides apply to datasets, fields and relationships: {target_id}",
        )
    if graph_id is not None:
        expected = (
            {"table", "view"}
            if isinstance(target, SemanticDataset)
            else {"field"}
            if isinstance(target, SemanticField)
            else None
        )
        nodes = graph.node_by_id()
        valid = (
            graph_id in {edge.id for edge in graph.edges}
            if expected is None
            else graph_id in nodes and nodes[graph_id].type in expected
        )
        if not valid:
            raise SemanticFailure(
                "invalid_semantic_binding",
                f"Graph {graph.name} has no matching {'edge' if expected is None else 'node'}: "
                f"{graph_id}",
            )
    return (
        *others,
        SemanticBindingOverride(
            target_id=target_id,
            graph_name=graph.name,
            graph_id=graph_id,
            reason=reason.strip(),
        ),
    )


def _check_revision(document: SemanticImportDocument, expected: str | None) -> None:
    if expected is not None and expected != document.revision:
        raise SemanticFailure(
            "stale_semantic_import",
            "The semantic import changed after it was loaded. Reload it before editing.",
        )


def _description(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SemanticFailure(
            "invalid_semantic_edit",
            "Semantic description must be a string or null.",
        )
    return value.strip() or None


def _synonyms(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise SemanticFailure(
            "invalid_semantic_edit",
            "Semantic synonyms must be an array of strings.",
        )
    result = tuple(item.strip() for item in value)
    if any(not item for item in result) or len(result) != len(set(result)):
        raise SemanticFailure(
            "invalid_semantic_edit",
            "Semantic synonyms must be unique non-empty strings.",
        )
    return result
