"""Knowledge use cases: add, list, load and resolve scoped business documents."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tarel.annotations.contracts import AnnotationTask
from tarel.annotations.review import resolve_annotation_target
from tarel.graph.contracts import GraphDocument
from tarel.knowledge.contracts import (
    DEFAULT_MAX_KNOWLEDGE_CHARACTERS,
    KnowledgeContext,
    KnowledgeDocument,
    KnowledgeFailure,
    KnowledgeLineageRef,
    KnowledgeReference,
    KnowledgeScope,
)
from tarel.knowledge.core import resolve_knowledge
from tarel.lineage.contracts import LineageDocument, LineageFailure
from tarel.runtime import TarelRuntime, resolve_runtime
from tarel.workspaces.contracts import WorkspaceDocument


@dataclass(frozen=True, slots=True)
class KnowledgeChangeResult:
    document: KnowledgeDocument
    path: Path


def add_knowledge_document_use_case(
    document_id: str,
    source_path: Path,
    *,
    scope_reference: str,
    title: str | None = None,
    state: str = "draft",
    workspace_name: str | None = None,
    lineage_references: tuple[str, ...] = (),
    replace_existing: bool = False,
    runtime: TarelRuntime | None = None,
) -> KnowledgeChangeResult:
    store = resolve_runtime(runtime).knowledge_store()
    if document_id in store.list() and not replace_existing:
        raise KnowledgeFailure(
            "knowledge_exists",
            f"Knowledge document already exists: {document_id}",
        )
    path = source_path.expanduser()
    if path.suffix.casefold() not in {".md", ".txt"}:
        raise KnowledgeFailure(
            "unsupported_knowledge_format",
            "Knowledge documents must be UTF-8 Markdown or text files.",
        )
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise KnowledgeFailure(
            "knowledge_source_not_found",
            f"Knowledge source file not found: {source_path}",
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise KnowledgeFailure(
            "invalid_knowledge_source",
            f"Could not read UTF-8 knowledge source: {source_path}",
        ) from exc
    scope = _validated_knowledge_scope(
        KnowledgeScope.parse(scope_reference),
        workspace_name=workspace_name,
        runtime=runtime,
    )
    lineage_refs = tuple(
        _validated_lineage_ref(KnowledgeLineageRef.parse(item), runtime=runtime)
        for item in lineage_references
    )
    document = KnowledgeDocument(
        id=document_id,
        title=(title or path.stem.replace("-", " ").replace("_", " ")).strip(),
        scope=scope,
        content=content,
        source_name=path.name,
        state=state,
        lineage_refs=lineage_refs,
    )
    return KnowledgeChangeResult(document=document, path=store.save(document))


def list_knowledge_documents_use_case(
    *,
    runtime: TarelRuntime | None = None,
) -> tuple[KnowledgeDocument, ...]:
    store = resolve_runtime(runtime).knowledge_store()
    return tuple(store.load(document_id) for document_id in store.list())


def load_knowledge_document_use_case(
    document_id: str,
    *,
    runtime: TarelRuntime | None = None,
) -> KnowledgeDocument:
    return resolve_runtime(runtime).knowledge_store().load(document_id)


def resolve_knowledge_use_case(
    graph_name: str,
    object_reference: str,
    *,
    mode: str = "scoped",
    document_ids: tuple[str, ...] = (),
    workspace_name: str | None = None,
    max_characters: int = DEFAULT_MAX_KNOWLEDGE_CHARACTERS,
    query: str = "",
    runtime: TarelRuntime | None = None,
) -> KnowledgeContext:
    graph = resolve_runtime(runtime).graph_store().load(graph_name)
    node, _reference = resolve_annotation_target(graph, object_reference)
    workspace = (
        resolve_runtime(runtime).workspace_store().load(workspace_name)
        if workspace_name is not None
        else None
    )
    _require_graph_in_knowledge_workspace(graph_name, workspace)
    lineages = _load_all_lineages(runtime=runtime)
    lineage_matches, lineage_terms = _node_lineage_context(node, lineages)
    return resolve_knowledge(
        list_knowledge_documents_use_case(runtime=runtime),
        graph,
        node,
        workspace=workspace,
        mode=mode,
        document_ids=document_ids,
        max_characters=max_characters,
        query=query,
        lineage_matches=lineage_matches,
        lineage_terms=lineage_terms,
    )


def knowledge_contexts_for_tasks(
    graph: GraphDocument,
    tasks: tuple[AnnotationTask, ...],
    *,
    mode: str,
    document_ids: tuple[str, ...],
    workspace_name: str | None,
    max_characters: int,
    runtime: TarelRuntime | None,
) -> dict[str, KnowledgeContext]:
    if mode == "none" and not document_ids:
        return {}
    workspace = (
        resolve_runtime(runtime).workspace_store().load(workspace_name)
        if workspace_name is not None
        else None
    )
    _require_graph_in_knowledge_workspace(graph.name, workspace)
    documents = list_knowledge_documents_use_case(runtime=runtime)
    lineages = _load_all_lineages(runtime=runtime)
    node_by_id = graph.node_by_id()
    result: dict[str, KnowledgeContext] = {}
    for task in tasks:
        node = node_by_id[task.target_id]
        lineage_matches, lineage_terms = _node_lineage_context(node, lineages)
        result[task.target_id] = resolve_knowledge(
            documents,
            graph,
            node,
            workspace=workspace,
            mode=mode,
            document_ids=document_ids,
            max_characters=max_characters,
            lineage_matches=lineage_matches,
            lineage_terms=lineage_terms,
        )
    return result


def _validated_knowledge_scope(
    scope: KnowledgeScope,
    *,
    workspace_name: str | None,
    runtime: TarelRuntime | None,
) -> KnowledgeScope:
    if scope.kind == "global":
        return scope
    if scope.kind == "system":
        if workspace_name is None:
            raise KnowledgeFailure(
                "knowledge_workspace_required",
                "Registering system knowledge requires --workspace for validation.",
            )
        workspace = resolve_runtime(runtime).workspace_store().load(workspace_name)
        if not any(
            item.name.casefold() == scope.reference.casefold() for item in workspace.systems
        ):
            raise KnowledgeFailure(
                "knowledge_scope_not_found",
                f"Workspace system not found: {scope.reference}",
            )
        system = next(
            item for item in workspace.systems if item.name.casefold() == scope.reference.casefold()
        )
        return KnowledgeScope(
            kind="system",
            reference=system.name,
            workspace=workspace.name,
        )
    graph_name = scope.reference if scope.kind == "graph" else scope.graph
    assert graph_name is not None
    graph = resolve_runtime(runtime).graph_store().load(graph_name)
    if scope.kind == "graph":
        return KnowledgeScope(kind="graph", reference=graph.name)
    if scope.kind == "schema":
        namespaces = {
            str(item.metadata.get("namespace") or "")
            for item in graph.nodes
            if item.type in {"table", "view"}
        }
        matches = [item for item in namespaces if item.casefold() == scope.reference.casefold()]
        if len(matches) != 1:
            raise KnowledgeFailure(
                "knowledge_scope_not_found",
                f"Graph schema not found: {graph.name}:{scope.reference}",
            )
        return KnowledgeScope(kind="schema", graph=graph.name, reference=matches[0])
    node, reference = resolve_annotation_target(graph, scope.reference)
    if node.type not in {"table", "view"}:
        raise KnowledgeFailure(
            "invalid_knowledge_scope",
            "Object knowledge must target a table or view.",
        )
    return KnowledgeScope(kind="object", graph=graph.name, reference=reference)


def _validated_lineage_ref(
    ref: KnowledgeLineageRef,
    *,
    runtime: TarelRuntime | None,
) -> KnowledgeLineageRef:
    store = resolve_runtime(runtime).lineage_store()
    try:
        lineage = store.load(ref.lineage)
    except LineageFailure as exc:
        raise KnowledgeFailure(
            "knowledge_lineage_not_found",
            f"Lineage not found for knowledge reference: {ref.lineage}",
        ) from exc
    if ref.kind == "lineage":
        return KnowledgeLineageRef(lineage=lineage.name, kind="lineage", reference="*")
    target = ref.reference.casefold()
    if ref.kind == "definition":
        matches = [
            item
            for item in lineage.definitions
            if target in {item.id.casefold(), item.qualified_name.casefold(), item.name.casefold()}
        ]
        if len(matches) != 1:
            raise KnowledgeFailure(
                "knowledge_lineage_not_found",
                f"Lineage definition not found in {lineage.name}: {ref.reference}",
            )
        return KnowledgeLineageRef(
            lineage=lineage.name, kind="definition", reference=matches[0].id
        )
    step_matches = [
        item
        for item in lineage.steps
        if target in {item.id.casefold(), item.name.casefold()}
    ]
    if len(step_matches) != 1:
        raise KnowledgeFailure(
            "knowledge_lineage_not_found",
            f"Lineage step not found in {lineage.name}: {ref.reference}",
        )
    return KnowledgeLineageRef(
        lineage=lineage.name, kind="step", reference=step_matches[0].id
    )


def _load_all_lineages(*, runtime: TarelRuntime | None) -> tuple[LineageDocument, ...]:
    store = resolve_runtime(runtime).lineage_store()
    return tuple(store.load(name) for name in store.list())


def _node_lineage_context(
    node: object,
    lineages: tuple[LineageDocument, ...],
) -> tuple[frozenset[tuple[str, str, str]], tuple[str, ...]]:
    from tarel.graph.contracts import GraphNode

    if not isinstance(node, GraphNode) or not lineages:
        return frozenset(), ()
    candidates = {
        node.id.casefold(),
        node.label.casefold(),
        str(node.metadata.get("name") or "").casefold(),
    } - {""}
    matches: set[tuple[str, str, str]] = set()
    terms: list[str] = []
    for lineage in lineages:
        def_by_id = {item.id: item for item in lineage.definitions}
        touching_def_ids: set[str] = set()
        for unit in lineage.write_units:
            if unit.state == "rejected":
                continue
            if unit.target.casefold() in candidates or any(
                src.target.casefold() in candidates for src in unit.sources
            ):
                touching_def_ids.add(unit.definition_id)
        for claim in lineage.claims:
            if claim.state == "rejected":
                continue
            if claim.target.casefold() in candidates:
                touching_def_ids.add(claim.definition_id)
        for mat in lineage.materializations:
            if mat.state == "rejected":
                continue
            if mat.target.casefold() in candidates:
                touching_def_ids.add(mat.definition_id)
        if not touching_def_ids:
            continue
        lineage_key = lineage.name.casefold()
        matches.add((lineage_key, "lineage", "*"))
        for def_id in sorted(touching_def_ids):
            matches.add((lineage_key, "definition", def_id.casefold()))
            definition = def_by_id.get(def_id)
            if definition is not None:
                terms.append(definition.qualified_name)
                if definition.name != definition.qualified_name:
                    terms.append(definition.name)
        for step in lineage.steps:
            if step.definition_id in touching_def_ids:
                matches.add((lineage_key, "step", step.id.casefold()))
                terms.append(step.name)
    return frozenset(matches), tuple(dict.fromkeys(terms))


def _require_graph_in_knowledge_workspace(
    graph_name: str,
    workspace: WorkspaceDocument | None,
) -> None:
    if workspace is not None and not any(
        graph_name in system.graphs for system in workspace.systems
    ):
        raise KnowledgeFailure(
            "knowledge_graph_outside_workspace",
            f"Graph {graph_name} is outside workspace {workspace.name}.",
        )


def validate_knowledge_references(
    references: tuple[KnowledgeReference, ...],
    *,
    runtime: TarelRuntime | None,
) -> None:
    store = resolve_runtime(runtime).knowledge_store()
    for reference in references:
        document = store.load(reference.id)
        valid_length = 0 < reference.characters <= len(document.content)
        expected_truncation = reference.characters < len(document.content)
        if (
            reference.title != document.title
            or reference.scope != document.scope
            or reference.state != document.state
            or reference.revision != document.revision
            or not valid_length
            or reference.truncated != expected_truncation
        ):
            raise KnowledgeFailure(
                "stale_knowledge_reference",
                f"Knowledge reference is stale or inconsistent: {reference.id}",
            )
