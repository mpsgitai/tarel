"""Scoped-metric use cases: the only entry points for the CLI, SDK, MCP server and browser."""

from __future__ import annotations

from dataclasses import replace

from tarel.errors import unknown_name_error
from tarel.graph.contracts import GraphDocument, GraphNode
from tarel.graph.revision import object_schema_revision
from tarel.metric_semantics import AggregationRule, MetricSemanticsFailure
from tarel.metrics.candidates import measure_candidates
from tarel.metrics.check import check_metrics
from tarel.metrics.contracts import (
    METRIC_ID,
    MetricBinding,
    MetricFailure,
    MetricReview,
    MetricScope,
    ScopedMetric,
    ScopedMetricDocument,
)
from tarel.metrics.guardrails import metric_guardrails
from tarel.metrics.match import in_scope, match_term, slugify
from tarel.metrics.reports import (
    MetricCandidates,
    MetricChange,
    MetricCheckReport,
    MetricListing,
    MetricMatch,
    MetricResolution,
)
from tarel.metrics.resolve import (
    object_fields,
    parse_object_reference,
    resolve_field,
    resolve_object,
    resolve_scope,
    scope_extent,
)
from tarel.runtime import TarelRuntime, resolve_runtime


def pin_metric_use_case(
    workspace: str,
    *,
    name: str,
    object_ref: str,
    fields: tuple[str, ...],
    default_aggregation: str,
    additivity: str,
    system: str | None = None,
    zone: str | None = None,
    time_aggregation: str | None = None,
    time_field: str | None = None,
    currency_field: str | None = None,
    weight_field: str | None = None,
    unit: str | None = None,
    ratio_hint: str | None = None,
    sign_convention: str | None = None,
    authority: str = "operational",
    grain: str | None = None,
    description: str = "",
    synonyms: tuple[str, ...] = (),
    caveats: tuple[str, ...] = (),
    fanout_warnings: tuple[str, ...] = (),
    concept_key: str | None = None,
    metric_id: str | None = None,
    state: str = "draft",
    provenance: str = "human",
    replace_existing: bool = False,
    expected_revision: str | None = None,
    runtime: TarelRuntime | None = None,
) -> MetricChange:
    """Describe an existing measure as a scoped metric; nothing is computed or executed."""
    if state not in ("draft", "validated"):
        raise MetricFailure("invalid_metric", "A pin starts as draft or validated.")
    active = resolve_runtime(runtime)
    workspace_doc = active.workspace_store().load(workspace)
    scope = resolve_scope(workspace_doc, system=system, zone=zone)
    graph_name, label = parse_object_reference(object_ref)
    graph = active.graph_store().load(graph_name)
    node = resolve_object(graph, label)
    extent = scope_extent(workspace_doc, scope)
    if extent is None or not extent.allows(graph_name, node.id):
        raise MetricFailure(
            "metric_object_outside_scope",
            f"{node.label} in {graph_name} is not part of {scope.label}.",
            hint="Add the object to the zone, or pin it to a scope that contains it.",
            retryable=True,
        )
    binding = MetricBinding(
        graph=graph_name,
        object_id=node.id,
        object_label=node.label,
        fields=tuple(resolve_field(graph, node, item) for item in fields),
        time_field=_optional_field(graph, node, time_field),
        currency_field=_optional_field(graph, node, currency_field),
        weight_field=_optional_field(graph, node, weight_field),
        object_schema_hash=object_schema_revision(object_fields(graph, node.id)),
    )
    try:
        rule = AggregationRule(
            default_aggregation=default_aggregation,
            additivity=additivity,
            time_aggregation=time_aggregation,
            unit=unit,
            ratio_hint=ratio_hint,
            sign_convention=sign_convention,
        )
    except MetricSemanticsFailure as exc:
        raise MetricFailure("invalid_metric", str(exc), retryable=True) from exc
    identifier = metric_id or _default_id(scope, name)
    metric = ScopedMetric(
        id=identifier,
        name=name,
        concept_key=concept_key or slugify(name),
        scope=scope,
        binding=binding,
        aggregation=rule,
        authority=authority,
        grain=grain,
        description=description,
        synonyms=synonyms,
        caveats=caveats,
        fanout_warnings=fanout_warnings,
        state=state,
        provenance=provenance,
    )
    store = active.metric_store()
    with store.write_lock(workspace):
        document = store.load(workspace)
        _require_revision(document, expected_revision)
        if document.get(identifier) is not None and not replace_existing:
            raise MetricFailure(
                "metric_exists",
                f"Metric already exists: {identifier}",
                hint="Pass --replace to describe it again, or --id for a separate metric.",
                retryable=True,
            )
        others = tuple(item for item in document.metrics if item.id != identifier)
        updated = replace(document, metrics=(*others, metric))
        store.save(updated)
    return MetricChange(workspace=workspace, revision=updated.revision, metric=metric)


def unpin_metric_use_case(
    workspace: str,
    metric_id: str,
    *,
    expected_revision: str | None = None,
    runtime: TarelRuntime | None = None,
) -> MetricChange:
    store = resolve_runtime(runtime).metric_store()
    with store.write_lock(workspace):
        document = store.load(workspace)
        _require_revision(document, expected_revision)
        _require_metric(document, metric_id)
        updated = replace(
            document, metrics=tuple(item for item in document.metrics if item.id != metric_id)
        )
        store.save(updated)
    return MetricChange(workspace=workspace, revision=updated.revision, removed=metric_id)


def review_metric_use_case(
    workspace: str,
    metric_id: str,
    *,
    decision: str,
    reason: str,
    expected_revision: str,
    runtime: TarelRuntime | None = None,
) -> MetricChange:
    """Record one explicit human decision against the revision the reviewer saw."""
    store = resolve_runtime(runtime).metric_store()
    with store.write_lock(workspace):
        document = store.load(workspace)
        if expected_revision != document.revision:
            raise _stale(document)
        metric = _require_metric(document, metric_id)
        review = MetricReview(decision=decision, reason=reason)
        reviewed = replace(
            metric, review=review, state="validated" if decision == "approve" else "rejected"
        )
        updated = replace(
            document,
            metrics=tuple(reviewed if item.id == metric_id else item for item in document.metrics),
        )
        store.save(updated)
    return MetricChange(workspace=workspace, revision=updated.revision, metric=reviewed)


def list_metrics_use_case(
    workspace: str,
    *,
    system: str | None = None,
    zone: str | None = None,
    concept_key: str | None = None,
    authority: str | None = None,
    states: frozenset[str] | None = None,
    runtime: TarelRuntime | None = None,
) -> MetricListing:
    """Metrics of a workspace; a system filter includes the zones of that system."""
    active = resolve_runtime(runtime)
    scope = _filter_scope(active, workspace, system, zone)
    document = active.metric_store().load(workspace)
    metrics = tuple(
        item
        for item in sorted(document.metrics, key=lambda metric: metric.id)
        if in_scope(item, scope)
        and (concept_key is None or item.concept_key == concept_key)
        and (authority is None or item.authority == authority)
        and (states is None or item.state in states)
    )
    return MetricListing(workspace=workspace, revision=document.revision, metrics=metrics)


def show_metric_use_case(
    workspace: str,
    term: str,
    *,
    system: str | None = None,
    zone: str | None = None,
    runtime: TarelRuntime | None = None,
) -> MetricResolution:
    """Every metric a term names, with its guardrails; competing scopes are all shown."""
    active = resolve_runtime(runtime)
    scope = _filter_scope(active, workspace, system, zone)
    document = active.metric_store().load(workspace)
    matches = match_term(document.metrics, term, scope=scope)
    return MetricResolution(
        workspace=workspace,
        term=term,
        matches=describe_metrics(matches, runtime=active),
    )


def describe_metrics(
    metrics: tuple[ScopedMetric, ...],
    *,
    runtime: TarelRuntime | None = None,
) -> tuple[MetricMatch, ...]:
    """Guardrails and effective grain; a metric without its own grain uses the object's."""
    graphs = _existing_graphs(resolve_runtime(runtime), {item.binding.graph for item in metrics})
    described = []
    for metric in metrics:
        grain, source = metric.grain, "metric" if metric.grain else None
        if grain is None:
            graph = graphs.get(metric.binding.graph)
            node = graph.node_by_id().get(metric.binding.object_id) if graph else None
            value = node.metadata.get("grain") if node is not None else None
            if isinstance(value, str) and value.strip():
                grain, source = value, "object"
        described.append(MetricMatch(metric, metric_guardrails(metric), grain, source))
    return tuple(described)


def check_metrics_use_case(
    workspace: str,
    *,
    runtime: TarelRuntime | None = None,
) -> MetricCheckReport:
    active = resolve_runtime(runtime)
    workspace_doc = active.workspace_store().load(workspace)
    document = active.metric_store().load(workspace)
    graphs = _existing_graphs(active, {item.binding.graph for item in document.metrics})
    return check_metrics(document, workspace_doc, graphs)


def list_metric_candidates_use_case(
    workspace: str,
    *,
    system: str | None = None,
    zone: str | None = None,
    limit: int = 20,
    runtime: TarelRuntime | None = None,
) -> MetricCandidates:
    if not 1 <= limit <= 500:
        raise MetricFailure("invalid_metric_limit", "Limit must be between 1 and 500.")
    active = resolve_runtime(runtime)
    workspace_doc = active.workspace_store().load(workspace)
    scope = resolve_scope(workspace_doc, system=system, zone=zone)
    extent = scope_extent(workspace_doc, scope)
    if extent is None:
        raise MetricFailure("metric_scope_not_found", f"{scope.label} does not exist.")
    document = active.metric_store().load(workspace)
    graphs = _existing_graphs(active, set(extent.graphs))
    candidates, omitted = measure_candidates(document, extent, graphs, limit=limit)
    return MetricCandidates(workspace, scope, candidates, omitted)


def load_metrics_use_case(
    workspace: str,
    *,
    runtime: TarelRuntime | None = None,
) -> ScopedMetricDocument:
    """The workspace's metric document; empty when none are defined."""
    return resolve_runtime(runtime).metric_store().load(workspace)


def _filter_scope(
    runtime: TarelRuntime, workspace: str, system: str | None, zone: str | None
) -> MetricScope | None:
    """The optional filter scope; loading the workspace also rejects an unknown workspace."""
    workspace_doc = runtime.workspace_store().load(workspace)
    if system is None and zone is None:
        return None
    return resolve_scope(workspace_doc, system=system, zone=zone)


def _optional_field(graph: GraphDocument, node: GraphNode, name: str | None) -> str | None:
    return None if name is None else resolve_field(graph, node, name)


def _default_id(scope: MetricScope, name: str) -> str:
    parts = [slugify(item, "-") for item in (scope.system, scope.zone) if item]
    identifier = ".".join([*parts, slugify(name)])
    if not METRIC_ID.fullmatch(identifier):
        raise MetricFailure(
            "invalid_metric",
            f"Cannot derive a metric ID from {name!r}.",
            hint="Pass --id with lowercase letters, digits, '.', '_' or '-'.",
            retryable=True,
        )
    return identifier


def _existing_graphs(runtime: TarelRuntime, names: set[str]) -> dict[str, GraphDocument]:
    store = runtime.graph_store()
    available = set(store.list())
    return {name: store.load(name) for name in sorted(names & available)}


def _require_metric(document: ScopedMetricDocument, metric_id: str) -> ScopedMetric:
    metric = document.get(metric_id)
    if metric is None:
        raise unknown_name_error(
            MetricFailure,
            "metric_not_found",
            f"Metric not found in workspace {document.workspace}: {metric_id}",
            param="metric_id",
            value=metric_id,
            accepted=(item.id for item in document.metrics),
            noun="metric",
        )
    return metric


def _require_revision(document: ScopedMetricDocument, expected: str | None) -> None:
    if expected is not None and expected != document.revision:
        raise _stale(document)


def _stale(document: ScopedMetricDocument) -> MetricFailure:
    return MetricFailure(
        "stale_metrics",
        "The workspace metrics changed since that revision.",
        hint="Reload with 'tarel metric list' and retry with the current revision.",
        retryable=True,
        details={"revision": document.revision},
    )
