"""Optional selective graph reads shared by CLI, SDK and bounded context expansion."""

from __future__ import annotations

from tarel.graph.build import object_node_id
from tarel.graph.contracts import GraphFailure
from tarel.graph.freshness import freshness_block
from tarel.graph.selective import GraphHeader, GraphObjectPage, GraphSlice
from tarel.graph.store import FileGraphStore
from tarel.runtime import TarelRuntime, resolve_runtime


def graph_freshness_use_case(
    names: tuple[str, ...], *, runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """The compact freshness block for the graphs behind one answer; reads no source."""
    store = resolve_runtime(runtime).graph_store()
    return freshness_block({name: store.observation(name) for name in names})


def graph_header_use_case(name: str, *, runtime: TarelRuntime | None = None) -> GraphHeader:
    return resolve_runtime(runtime).graph_store().header(name)


def graph_objects_use_case(
    name: str,
    *,
    object_ids: tuple[str, ...] | None = None,
    namespace: str | None = None,
    offset: int = 0,
    limit: int = 100,
    expected_revision: str | None = None,
    runtime: TarelRuntime | None = None,
) -> GraphObjectPage:
    store = resolve_runtime(runtime).graph_store()
    return store.list_objects(
        name,
        object_ids=_object_ids(store, name, object_ids) if object_ids else object_ids,
        namespace=namespace,
        offset=offset,
        limit=limit,
        expected_revision=expected_revision,
    )


def graph_slice_use_case(
    name: str,
    object_ids: tuple[str, ...],
    *,
    namespace: str | None = None,
    expected_revision: str | None = None,
    include_containment: bool = True,
    runtime: TarelRuntime | None = None,
) -> GraphSlice:
    store = resolve_runtime(runtime).graph_store()
    resolved = _object_ids(store, name, object_ids)
    try:
        return store.read_slice(
            name,
            resolved,
            namespace=namespace,
            expected_revision=expected_revision,
            include_containment=include_containment,
        )
    except GraphFailure as error:
        if error.code != "graph_object_not_found":
            raise
        raise _missing_objects(store, name, object_ids, resolved, namespace) from error


def compact_slice_use_case(
    name: str,
    object_ids: tuple[str, ...],
    *,
    namespace: str | None = None,
    expected_revision: str | None = None,
    budget_tokens: int | None = None,
    cursor: str | None = None,
    runtime: TarelRuntime | None = None,
) -> dict[str, object]:
    """The compact view of a slice (labels or ids) with the freshness of its graph."""
    graph_slice = graph_slice_use_case(
        name, object_ids, namespace=namespace, expected_revision=expected_revision,
        runtime=runtime,
    )
    return graph_slice.to_compact_dict(
        freshness=graph_freshness_use_case((name,), runtime=runtime),
        budget_tokens=budget_tokens,
        cursor=cursor,
    )


def rebuild_graph_index_use_case(
    name: str,
    *,
    runtime: TarelRuntime | None = None,
) -> GraphHeader:
    return resolve_runtime(runtime).graph_store().rebuild_index(name)


def _object_ids(store: FileGraphStore, name: str, references: tuple[str, ...]) -> tuple[str, ...]:
    """Accept stable IDs (``object:catalog/main/orders``) and labels (``main.orders``)."""
    if all(reference.startswith("object:") for reference in references):
        return references
    catalog = store.header(name).catalog
    object_ids = []
    for reference in references:
        if reference.startswith("object:"):
            object_ids.append(reference)
            continue
        namespace, separator, object_name = reference.partition(".")
        if not separator or not namespace or not object_name:
            candidates = store.object_name_candidates(name, reference)
            raise GraphFailure(
                "invalid_object_reference",
                f"Use an object label such as main.orders or a stable object ID: {reference}"
                + (f". Objects with that name: {_labels(candidates)}" if candidates else ""),
                hint="Retry with one candidate label." if candidates else None,
                retryable=bool(candidates),
                details=_candidate_details(reference, candidates),
            )
        object_ids.append(object_node_id(catalog, namespace, object_name))
    return tuple(object_ids)


def _missing_objects(
    store: FileGraphStore,
    name: str,
    references: tuple[str, ...],
    resolved: tuple[str, ...],
    namespace: str | None,
) -> GraphFailure:
    """Name the references that did not resolve and the objects they may have meant."""
    found = {item.id for item in store.list_objects(
        name, object_ids=resolved, namespace=namespace, limit=max(1, min(len(resolved), 1000)),
    ).objects}
    missing = [ref for ref, item in zip(references, resolved, strict=True) if item not in found]
    first = missing[0] if missing else references[0]
    candidates = store.object_name_candidates(name, first.rsplit("/", 1)[-1].rsplit(".", 1)[-1])
    return GraphFailure(
        "graph_object_not_found",
        f"Not a table or view in {name}"
        + (f" (namespace {namespace})" if namespace else "")
        + f": {', '.join(missing) or first}"
        + (f". Objects with that name: {_labels(candidates)}" if candidates else ""),
        hint=(
            "Retry with one candidate label." if candidates
            else "List objects with `tarel graph objects NAME` or search for the name."
        ),
        retryable=True,
        details={**_candidate_details(first, candidates), "missing": missing},
    )


def _labels(candidates: tuple[tuple[str, str], ...]) -> str:
    return ", ".join(label for _id, label in candidates[:5])


def _candidate_details(
    reference: str, candidates: tuple[tuple[str, str], ...],
) -> dict[str, object]:
    details: dict[str, object] = {"param": "object_ids", "value": reference}
    if candidates:
        details["candidates"] = [{"id": item, "label": label} for item, label in candidates]
    return details

