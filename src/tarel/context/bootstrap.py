"""Adaptive context bootstrap: pick full, focus, workspace_scope, or retrieval."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from tarel.context.compiler import (
    DEFAULT_PREFIX_MAX_OBJECTS,
    MAX_PREFIX_CHARACTERS,
    MAX_PREFIX_FIELDS_PER_OBJECT,
    MAX_PREFIX_JOINS,
    MAX_PREFIX_OBJECTS,
    ContextFailure,
    ContextResult,
)
from tarel.context.guidance import ContextBrief, context_brief
from tarel.graph.contracts import GraphDocument
from tarel.relationships.core import usable_relationships
from tarel.runtime import TarelRuntime, resolve_runtime
from tarel.workspaces.application import load_workspace_scope
from tarel.workspaces.projection import project_workspace_scope

CONTEXT_BOOTSTRAP_CONTRACT_VERSION = "tarel.context-bootstrap.v0.1"
DEFAULT_BOOTSTRAP_BUDGET_TOKENS = 12_000
MIN_BOOTSTRAP_BUDGET_TOKENS = 256
MAX_BOOTSTRAP_BUDGET_TOKENS = 500_000
BOOTSTRAP_STRATEGIES = frozenset({"full", "lineage_focus", "workspace_scope", "retrieval"})
_MIN_CHARS_PER_OBJECT_LOWER_BOUND = 96


@dataclass(frozen=True, slots=True)
class BootstrapCoverage:
    """Explicit completeness and budget utilization for one bootstrapped context."""

    complete: bool
    total_objects: int
    included_objects: int
    included_fields: int
    included_joins: int
    estimated_tokens: int
    budget_tokens: int
    omitted_objects: int
    omitted_fields: int
    omitted_joins: int

    def to_dict(self) -> dict[str, object]:
        return {
            "budget_tokens": self.budget_tokens,
            "complete": self.complete,
            "estimated_tokens": self.estimated_tokens,
            "included_fields": self.included_fields,
            "included_joins": self.included_joins,
            "included_objects": self.included_objects,
            "omitted_fields": self.omitted_fields,
            "omitted_joins": self.omitted_joins,
            "omitted_objects": self.omitted_objects,
            "total_objects": self.total_objects,
        }


@dataclass(frozen=True, slots=True)
class BootstrapAction:
    """One allowed, deterministic next expansion action after bootstrap."""

    action: str
    reason: str
    params: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "params": dict(self.params),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ContextBootstrapResult:
    """Top-level result returned by ``bootstrap_context_use_case``."""

    strategy: str
    strategy_reason: str
    task: str
    coverage: BootstrapCoverage
    brief: ContextBrief
    context: ContextResult
    next_actions: tuple[BootstrapAction, ...]
    contract_version: str = CONTEXT_BOOTSTRAP_CONTRACT_VERSION

    def to_dict(self) -> dict[str, object]:
        return {
            "brief": self.brief.to_dict(),
            "context": self.context.to_dict(),
            "contract_version": self.contract_version,
            "coverage": self.coverage.to_dict(),
            "next_actions": [item.to_dict() for item in self.next_actions],
            "strategy": self.strategy,
            "strategy_reason": self.strategy_reason,
            "task": self.task,
        }

    def text(self) -> str:
        cov = self.coverage
        completeness = "complete" if cov.complete else "partial"
        lines = [
            "# TAREL Context Bootstrap",
            f"Contract: {self.contract_version}",
            f"Strategy: {self.strategy} ({completeness})",
            f"Reason: {self.strategy_reason}",
            f"Task: {self.task or '<none; scope-only>'}",
            (
                f"Coverage: {cov.included_objects}/{cov.total_objects} objects · "
                f"{cov.included_fields} fields · {cov.included_joins} joins · "
                f"~{cov.estimated_tokens}/{cov.budget_tokens} tokens"
            ),
            (
                f"Omissions: objects={cov.omitted_objects}, "
                f"fields={cov.omitted_fields}, joins={cov.omitted_joins}"
            ),
            f"Packet: {self.context.packet_hash[:12]} · stable {self.context.stable_hash[:12]}",
        ]
        if self.next_actions:
            lines.append("Next actions:")
            for item in self.next_actions:
                lines.append(f"- {item.action}: {item.reason}")
        return "\n".join(lines)


def bootstrap_context_use_case(
    *,
    graph: str | None = None,
    workspace: str | None = None,
    task: str = "",
    budget_tokens: int = DEFAULT_BOOTSTRAP_BUDGET_TOKENS,
    namespace: str | None = None,
    systems: tuple[str, ...] = (),
    graphs: tuple[str, ...] = (),
    areas: tuple[str, ...] = (),
    schemas: tuple[str, ...] = (),
    zones: tuple[str, ...] = (),
    focuses: tuple[str, ...] = (),
    scope_objects: tuple[str, ...] = (),
    mode: str = "bm25",
    model_path: Path | None = None,
    n_threads: int | None = None,
    bm25_weight: float | None = None,
    annotation_states: frozenset[str] | None = None,
    validated_only: bool = False,
    logical_hints: str | None = None,
    include_anomaly: bool = False,
    anomaly_dir: Path | None = None,
    runtime: TarelRuntime | None = None,
) -> ContextBootstrapResult:
    """Select and compile the initial context strategy for an agent task."""
    from tarel.context.application import (
        compile_context_prefix_use_case,
        compile_context_use_case,
        compile_workspace_context_prefix_use_case,
        compile_workspace_context_use_case,
    )

    if bool(graph) == bool(workspace):
        raise ContextFailure(
            "invalid_bootstrap_target",
            "Context bootstrap requires either graph or workspace, not both.",
        )
    if (
        type(budget_tokens) is not int
        or not MIN_BOOTSTRAP_BUDGET_TOKENS <= budget_tokens <= MAX_BOOTSTRAP_BUDGET_TOKENS
    ):
        raise ContextFailure(
            "invalid_context_budget",
            f"Bootstrap budget_tokens must be an integer between "
            f"{MIN_BOOTSTRAP_BUDGET_TOKENS} and {MAX_BOOTSTRAP_BUDGET_TOKENS}.",
        )

    clean_task = task.strip()
    max_characters = min(budget_tokens * 4, MAX_PREFIX_CHARACTERS)

    stats = _measure_scope(
        graph_name=graph,
        workspace_name=workspace,
        namespace=namespace,
        systems=systems,
        graphs=graphs,
        areas=areas,
        schemas=schemas,
        zones=zones,
        focuses=focuses,
        scope_objects=scope_objects,
        runtime=runtime,
    )
    has_workspace_narrowing = bool(
        workspace and (systems or graphs or areas or schemas or zones or scope_objects)
    )

    def _compile_prefix() -> ContextResult:
        obj_limit = min(max(stats.total_objects, 1), MAX_PREFIX_OBJECTS)
        join_limit = min(max(stats.total_joins, 1), MAX_PREFIX_JOINS)
        field_limit = min(max(stats.max_fields_on_object, 1), MAX_PREFIX_FIELDS_PER_OBJECT)
        if graph is not None:
            return compile_context_prefix_use_case(
                graph,
                namespace=namespace,
                max_objects=obj_limit,
                max_joins=join_limit,
                max_fields_per_object=field_limit,
                max_characters=max_characters,
                annotation_states=annotation_states,
                validated_only=validated_only,
                logical_hints=logical_hints,
                scope_object_ids=scope_objects,
                focuses=focuses,
                runtime=runtime,
            )
        assert workspace is not None
        return compile_workspace_context_prefix_use_case(
            workspace,
            systems=systems,
            graphs=graphs,
            areas=areas,
            schemas=schemas,
            zones=zones,
            focuses=focuses,
            scope_objects=scope_objects,
            max_objects=obj_limit,
            max_joins=join_limit,
            max_fields_per_object=field_limit,
            max_characters=max_characters,
            annotation_states=annotation_states,
            validated_only=validated_only,
            logical_hints=logical_hints,
            runtime=runtime,
        )

    def _compile_retrieval() -> ContextResult:
        retrieval_chars = min(max_characters, 1_000_000)
        max_objects = _clamp(budget_tokens // 800, 4, 30)
        max_joins = _clamp(max_objects * 2, 8, 80)
        max_fields = _clamp(budget_tokens // 400, 8, 60)
        seed_limit = min(4, max_objects)
        if graph is not None:
            return compile_context_use_case(
                graph,
                clean_task,
                namespace=namespace,
                seed_limit=seed_limit,
                max_objects=max_objects,
                max_joins=max_joins,
                max_hops=2,
                max_fields_per_object=max_fields,
                max_characters=retrieval_chars,
                mode=mode,
                model_path=model_path,
                n_threads=n_threads,
                bm25_weight=bm25_weight,
                annotation_states=annotation_states,
                validated_only=validated_only,
                logical_hints=logical_hints,
                scope_object_ids=scope_objects,
                focuses=focuses,
                include_anomaly=include_anomaly,
                anomaly_dir=anomaly_dir,
                runtime=runtime,
            )
        assert workspace is not None
        return compile_workspace_context_use_case(
            workspace,
            clean_task,
            systems=systems,
            graphs=graphs,
            areas=areas,
            schemas=schemas,
            zones=zones,
            focuses=focuses,
            scope_objects=scope_objects,
            seed_limit=seed_limit,
            max_objects=max_objects,
            max_joins=max_joins,
            max_hops=2,
            max_fields_per_object=max_fields,
            max_characters=retrieval_chars,
            mode=mode,
            model_path=model_path,
            n_threads=n_threads,
            bm25_weight=bm25_weight,
            annotation_states=annotation_states,
            validated_only=validated_only,
            logical_hints=logical_hints,
            include_anomaly=include_anomaly,
            anomaly_dir=anomaly_dir,
            runtime=runtime,
        )

    can_attempt_full = (
        stats.total_objects <= DEFAULT_PREFIX_MAX_OBJECTS
        and stats.total_objects * _MIN_CHARS_PER_OBJECT_LOWER_BOUND <= max_characters
    )

    packet: ContextResult | None = None
    strategy = "retrieval"
    strategy_reason = ""

    if focuses:
        if can_attempt_full:
            candidate = _try_compile(_compile_prefix)
            if candidate is not None and _is_complete(candidate, stats.total_objects):
                packet = candidate
                strategy = "lineage_focus"
                strategy_reason = (
                    f"Focus scope ({', '.join(sorted(set(focuses)))}) fits completely "
                    f"within {budget_tokens} tokens ({stats.total_objects} objects)."
                )
        if packet is None and clean_task:
            packet = _compile_retrieval()
            strategy = "lineage_focus"
            strategy_reason = (
                f"Focus scope ({', '.join(sorted(set(focuses)))}) exceeds {budget_tokens} tokens; "
                f"compiled task-focused retrieval ({mode}) inside the focus."
            )
        elif packet is None:
            packet = _compile_prefix()
            strategy = "lineage_focus"
            strategy_reason = (
                f"Focus scope ({', '.join(sorted(set(focuses)))}) exceeds {budget_tokens} tokens "
                "and no task was given; compiled budgeted prefix."
            )
    else:
        if can_attempt_full:
            candidate = _try_compile(_compile_prefix)
            if candidate is not None and _is_complete(candidate, stats.total_objects):
                packet = candidate
                strategy = "workspace_scope" if has_workspace_narrowing else "full"
                scope_label = (
                    "Narrowed workspace scope" if has_workspace_narrowing else "Target scope"
                )
                strategy_reason = (
                    f"{scope_label} ({stats.total_objects} objects) fits completely "
                    f"within {budget_tokens} tokens."
                )
        if packet is None and clean_task:
            packet = _compile_retrieval()
            strategy = "retrieval"
            strategy_reason = (
                f"Target scope ({stats.total_objects} objects) exceeds {budget_tokens} tokens; "
                f"compiled task-focused retrieval ({mode})."
            )
        elif packet is None:
            packet = _compile_prefix()
            strategy = "workspace_scope" if has_workspace_narrowing else "full"
            strategy_reason = (
                f"Target scope ({stats.total_objects} objects) exceeds {budget_tokens} tokens "
                "and no task was given; compiled budgeted prefix."
            )

    coverage = _coverage(packet, total_objects=stats.total_objects, budget_tokens=budget_tokens)
    brief = context_brief(packet)
    next_actions = _next_actions(
        packet=packet,
        coverage=coverage,
        strategy=strategy,
        task=clean_task,
        graph=graph,
        workspace=workspace,
        has_workspace_narrowing=has_workspace_narrowing,
    )
    return ContextBootstrapResult(
        strategy=strategy,
        strategy_reason=strategy_reason,
        task=clean_task,
        coverage=coverage,
        brief=brief,
        context=packet,
        next_actions=next_actions,
    )


@dataclass(frozen=True, slots=True)
class _ScopeStats:
    total_objects: int
    total_joins: int
    max_fields_on_object: int


def _measure_scope(
    *,
    graph_name: str | None,
    workspace_name: str | None,
    namespace: str | None,
    systems: tuple[str, ...],
    graphs: tuple[str, ...],
    areas: tuple[str, ...],
    schemas: tuple[str, ...],
    zones: tuple[str, ...],
    focuses: tuple[str, ...],
    scope_objects: tuple[str, ...],
    runtime: TarelRuntime | None,
) -> _ScopeStats:
    if graph_name is not None:
        from tarel.retrieval.search_application import (
            project_graph_scope,
            resolve_graph_object_scope,
        )

        source_graph = resolve_runtime(runtime).graph_store().load(graph_name)
        effective_scope, scoped, _warnings = resolve_graph_object_scope(
            source=source_graph,
            focuses=focuses,
            object_ids=scope_objects,
            runtime=runtime,
        )
        effective_graph = (
            project_graph_scope(source_graph, effective_scope) if scoped else source_graph
        )
        return _graph_stats(effective_graph, namespace=namespace)

    assert workspace_name is not None
    ws, loaded, scope = load_workspace_scope(
        workspace_name,
        systems=systems,
        graphs=graphs,
        areas=areas,
        schemas=schemas,
        zones=zones,
        focuses=focuses,
        objects=scope_objects,
        runtime=runtime,
    )
    projection = project_workspace_scope(ws, loaded, scope)
    return _graph_stats(projection, namespace=None)


def _graph_stats(graph: GraphDocument, *, namespace: str | None) -> _ScopeStats:
    eligible_ids = {
        node.id
        for node in graph.nodes
        if node.type in {"table", "view"}
        and (
            namespace is None
            or str(node.metadata.get("namespace") or "").casefold() == namespace.casefold()
        )
    }
    field_counts: dict[str, int] = {}
    for node in graph.nodes:
        if node.type == "field":
            parent = node.metadata.get("object_id")
            if isinstance(parent, str) and parent in eligible_ids:
                field_counts[parent] = field_counts.get(parent, 0) + 1
    joins = sum(
        1
        for edge in usable_relationships(graph)
        if edge.source_id in eligible_ids and edge.target_id in eligible_ids
    )
    return _ScopeStats(
        total_objects=len(eligible_ids),
        total_joins=joins,
        max_fields_on_object=max(field_counts.values(), default=1),
    )


def _is_complete(result: ContextResult, total_objects: int) -> bool:
    omissions = result.omissions
    return (
        len(result.objects) == total_objects
        and omissions.objects == 0
        and omissions.fields == 0
        and omissions.joins == 0
        and omissions.paths == 0
    )


def _coverage(
    result: ContextResult, *, total_objects: int, budget_tokens: int
) -> BootstrapCoverage:
    included_objects = len(result.objects)
    included_fields = sum(len(item.fields) for item in result.objects)
    included_joins = len(result.joins)
    estimated_tokens = math.ceil(result.context_characters / 4)
    omitted_objects = max(result.omissions.objects, max(0, total_objects - included_objects))
    complete = _is_complete(result, total_objects)
    return BootstrapCoverage(
        complete=complete,
        total_objects=total_objects,
        included_objects=included_objects,
        included_fields=included_fields,
        included_joins=included_joins,
        estimated_tokens=estimated_tokens,
        budget_tokens=budget_tokens,
        omitted_objects=omitted_objects,
        omitted_fields=result.omissions.fields,
        omitted_joins=result.omissions.joins,
    )


def _next_actions(
    *,
    packet: ContextResult,
    coverage: BootstrapCoverage,
    strategy: str,
    task: str,
    graph: str | None,
    workspace: str | None,
    has_workspace_narrowing: bool,
) -> tuple[BootstrapAction, ...]:
    actions: list[BootstrapAction] = []
    target_params: dict[str, object] = (
        {"graph": graph} if graph is not None else {"workspace": workspace}
    )

    truncated_objects = [item for item in packet.objects if item.omitted_fields > 0]
    if truncated_objects:
        top = truncated_objects[:5]
        actions.append(
            BootstrapAction(
                action="inspect_object_slice",
                reason=(
                    f"{len(truncated_objects)} included object(s) have omitted fields; "
                    "inspect exact object slices when needed."
                ),
                params={
                    **target_params,
                    "object_ids": [item.id for item in top],
                },
            )
        )

    if not coverage.complete and not task:
        actions.append(
            BootstrapAction(
                action="bootstrap_with_task",
                reason="Provide a concrete task or query to switch to task-focused retrieval.",
                params={**target_params, "budget_tokens": coverage.budget_tokens},
            )
        )

    if not coverage.complete and workspace is not None and not has_workspace_narrowing:
        actions.append(
            BootstrapAction(
                action="narrow_workspace_scope",
                reason="Restrict bootstrap to specific systems, areas, schemas, or focuses.",
                params={"workspace": workspace, "budget_tokens": coverage.budget_tokens},
            )
        )

    if not coverage.complete:
        suggested_budget = min(coverage.budget_tokens * 2, MAX_BOOTSTRAP_BUDGET_TOKENS)
        if suggested_budget > coverage.budget_tokens:
            actions.append(
                BootstrapAction(
                    action="increase_budget",
                    reason=(
                        f"{coverage.omitted_objects} object(s) and {coverage.omitted_fields} "
                        "field(s) were omitted under the current token budget."
                    ),
                    params={**target_params, "budget_tokens": suggested_budget},
                )
            )

    if packet.objects and strategy in {"retrieval", "lineage_focus"}:
        actions.append(
            BootstrapAction(
                action="trace_lineage",
                reason="Trace upstream or downstream ETL/procedure lineage for key objects.",
                params={
                    **target_params,
                    "references": [item.label for item in packet.objects[:3]],
                },
            )
        )

    return tuple(actions)


def _try_compile(fn: object) -> ContextResult | None:
    assert callable(fn)
    try:
        result = fn()
        assert isinstance(result, ContextResult)
        return result
    except ContextFailure as exc:
        if exc.code == "context_character_budget_too_small":
            return None
        raise


def _clamp(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, value))
