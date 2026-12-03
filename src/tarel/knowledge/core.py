"""Deterministic scope resolution and budgeting for annotation knowledge."""

from __future__ import annotations

from collections.abc import Iterable

from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.knowledge.contracts import (
    DEFAULT_MAX_KNOWLEDGE_CHARACTERS,
    MAX_KNOWLEDGE_CHARACTERS,
    KnowledgeContext,
    KnowledgeDocument,
    KnowledgeFailure,
    KnowledgeReference,
    ResolvedKnowledgeDocument,
)
from tarel.knowledge.sections import select_knowledge_sections
from tarel.workspaces.contracts import WorkspaceDocument

_SCOPE_RANK = {"global": 0, "system": 1, "graph": 2, "schema": 3, "object": 4}


def resolve_knowledge(
    documents: Iterable[KnowledgeDocument],
    graph: GraphDocument,
    node: GraphNode,
    *,
    workspace: WorkspaceDocument | None = None,
    mode: str = "none",
    document_ids: tuple[str, ...] = (),
    max_characters: int = DEFAULT_MAX_KNOWLEDGE_CHARACTERS,
    query: str = "",
    lineage_matches: frozenset[tuple[str, str, str]] = frozenset(),
    lineage_terms: tuple[str, ...] = (),
) -> KnowledgeContext:
    if mode not in {"none", "scoped"}:
        raise KnowledgeFailure(
            "invalid_knowledge_mode",
            "Knowledge mode must be none or scoped.",
        )
    if not 1 <= max_characters <= MAX_KNOWLEDGE_CHARACTERS:
        raise KnowledgeFailure(
            "invalid_knowledge_budget",
            f"Knowledge budget must be between 1 and {MAX_KNOWLEDGE_CHARACTERS} characters.",
        )
    available = {item.id: item for item in documents}
    missing = sorted(set(document_ids) - set(available))
    if missing:
        raise KnowledgeFailure(
            "knowledge_not_found",
            f"Knowledge document not found: {missing[0]}",
        )
    selected = {item: available[item] for item in document_ids}
    lineage_matched_ids: set[str] = set()
    if mode == "scoped":
        for item in available.values():
            scope_match = knowledge_applies(item, graph, node, workspace=workspace)
            lineage_match = knowledge_matches_lineage(item, lineage_matches)
            if lineage_match:
                lineage_matched_ids.add(item.id)
            if scope_match or lineage_match:
                selected[item.id] = item
    ordered = sorted(
        selected.values(),
        key=lambda item: (_SCOPE_RANK[item.scope.kind], item.id.casefold(), item.id),
    )
    remaining = max_characters
    allocations: dict[str, ResolvedKnowledgeDocument] = {}
    explicit = set(document_ids)
    allocation_order = sorted(
        ordered,
        key=lambda item: (
            0 if item.id in explicit else 1,
            0 if item.id in lineage_matched_ids else 1,
            -_SCOPE_RANK[item.scope.kind],
            item.id.casefold(),
            item.id,
        ),
    )
    retrieval_query = _knowledge_retrieval_query(
        graph, node, query=query, lineage_terms=lineage_terms
    )
    for document in allocation_order:
        if remaining <= 0:
            continue
        content, sections, truncated = select_knowledge_sections(
            document.id,
            document.content,
            query=retrieval_query,
            max_characters=remaining,
        )
        allocations[document.id] = ResolvedKnowledgeDocument(
            reference=KnowledgeReference(
                id=document.id,
                title=document.title,
                scope=document.scope,
                state=document.state,
                revision=document.revision,
                characters=len(content),
                truncated=truncated,
                sections=sections,
                lineage_refs=document.lineage_refs,
            ),
            content=content,
        )
        remaining -= len(content)
    return KnowledgeContext(
        documents=tuple(allocations[item.id] for item in ordered if item.id in allocations),
        omitted=tuple(item.id for item in ordered if item.id not in allocations),
        max_characters=max_characters,
    )


def knowledge_matches_lineage(
    document: KnowledgeDocument,
    lineage_matches: frozenset[tuple[str, str, str]],
) -> bool:
    if not document.lineage_refs or not lineage_matches:
        return False
    for ref in document.lineage_refs:
        if (ref.lineage.casefold(), ref.kind, ref.reference.casefold()) in lineage_matches:
            return True
    return False


def _knowledge_retrieval_query(
    graph: GraphDocument,
    node: GraphNode,
    *,
    query: str,
    lineage_terms: tuple[str, ...],
) -> str:
    parts: list[str] = []
    if query.strip():
        parts.append(query.strip())
    parts.append(node.label)
    name = node.metadata.get("name")
    if isinstance(name, str) and name and name != node.label:
        parts.append(name)
    namespace = node.metadata.get("namespace")
    if isinstance(namespace, str) and namespace:
        parts.append(namespace)
    field_names = [
        item.label
        for item in graph.nodes
        if item.type == "field" and item.metadata.get("object_id") == node.id
    ][:20]
    parts.extend(field_names)
    parts.extend(term for term in lineage_terms if term)
    return " ".join(parts)


def knowledge_applies(
    document: KnowledgeDocument,
    graph: GraphDocument,
    node: GraphNode,
    *,
    workspace: WorkspaceDocument | None,
) -> bool:
    scope = document.scope
    if scope.kind == "global":
        return True
    if scope.kind == "system":
        return (
            workspace is not None
            and scope.workspace is not None
            and workspace.name.casefold() == scope.workspace.casefold()
            and any(
                system.name.casefold() == scope.reference.casefold()
                and graph.name in system.graphs
                for system in workspace.systems
            )
        )
    if scope.kind == "graph":
        return graph.name.casefold() == scope.reference.casefold()
    if scope.graph is None or scope.graph.casefold() != graph.name.casefold():
        return False
    if scope.kind == "schema":
        namespace = str(node.metadata.get("namespace") or "")
        return namespace.casefold() == scope.reference.casefold()
    if scope.kind == "object":
        candidates = {
            node.id.casefold(),
            node.label.casefold(),
            str(node.metadata.get("name") or "").casefold(),
        }
        return scope.reference.casefold() in candidates
    return False
