"""Versioned stable and dynamic projections of compiled agent context."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from tarel.annotations.states import DEFAULT_CONTEXT_ANNOTATION_STATES
from tarel.context.hints import LogicalContextHints

DEFAULT_MAX_CONTEXT_CHARACTERS = 24_000
MIN_CONTEXT_CHARACTERS = 1_000
CONTEXT_CONTRACT_VERSION = "tarel.context.v0.2"
SCOPED_CONTEXT_CONTRACT_VERSION = "tarel.context.v0.3"


def canonical_json(value: object) -> str:
    """Serialize a context value identically across CLI and SDK callers."""
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def canonical_hash(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ContextScope:
    """The implemented selection boundary for one context packet."""

    mode: str = "retrieval"
    namespace: str | None = None
    workspace: str | None = None
    scope_hash: str | None = None
    systems: tuple[str, ...] = ()
    graphs: tuple[str, ...] = ()
    areas: tuple[str, ...] = ()
    schemas: tuple[str, ...] = ()
    zones: tuple[str, ...] = ()
    focuses: tuple[str, ...] = ()
    objects: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"mode": self.mode, "namespace": self.namespace}
        if self.workspace is not None:
            payload.update(
                {
                    "areas": list(self.areas),
                    "graphs": list(self.graphs),
                    "scope_hash": self.scope_hash,
                    "schemas": list(self.schemas),
                    "systems": list(self.systems),
                    "workspace": self.workspace,
                    "zones": list(self.zones),
                }
            )
        if self.focuses:
            payload["focuses"] = list(self.focuses)
        if self.objects or self.mode.startswith("graph_scope"):
            payload["objects"] = list(self.objects)
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        return payload


@dataclass(frozen=True, slots=True)
class ContextField:
    id: str
    name: str
    data_type: str
    nullable: bool
    description: str | None
    role: str | None
    semantic_type: str | None
    annotation_state: str | None
    reasons: tuple[str, ...]
    source_change: dict[str, object] | None = None
    tags: tuple[str, ...] = ()

    def stable_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "annotation_state": self.annotation_state,
            "data_type": self.data_type,
            "description": self.description,
            "id": self.id,
            "name": self.name,
            "nullable": self.nullable,
            "role": self.role,
            "semantic_type": self.semantic_type,
        }
        if self.tags:
            payload["tags"] = list(self.tags)
        if self.source_change is not None:
            payload["source_change"] = self.source_change
        return payload

    def selection_dict(self) -> dict[str, object]:
        return {"id": self.id, "reasons": list(self.reasons)}


@dataclass(frozen=True, slots=True)
class ContextObject:
    id: str
    label: str
    type: str
    selection: str
    distance: int
    search_score: int | None
    search_reasons: tuple[str, ...]
    description: str | None
    role: str | None
    grain: str | None
    warnings: tuple[str, ...]
    annotation_state: str | None
    fields: tuple[ContextField, ...]
    omitted_fields: int
    source_change: dict[str, object] | None = None
    tags: tuple[str, ...] = ()

    def stable_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "annotation_state": self.annotation_state,
            "description": self.description,
            "fields": [
                field.stable_dict()
                for field in sorted(self.fields, key=lambda candidate: candidate.id)
            ],
            "grain": self.grain,
            "id": self.id,
            "label": self.label,
            "role": self.role,
            "type": self.type,
            "warnings": list(self.warnings),
        }
        if self.tags:
            payload["tags"] = list(self.tags)
        if self.source_change is not None:
            payload["source_change"] = self.source_change
        return payload

    def selection_dict(self) -> dict[str, object]:
        return {
            "distance": self.distance,
            "fields": [field.selection_dict() for field in self.fields],
            "id": self.id,
            "omitted_fields": self.omitted_fields,
            "search_reasons": list(self.search_reasons),
            "search_score": self.search_score,
            "selection": self.selection,
        }


@dataclass(frozen=True, slots=True)
class ContextJoin:
    id: str
    kind: str
    from_object_id: str
    from_object: str
    from_fields: tuple[str, ...]
    to_object_id: str
    to_object: str
    to_fields: tuple[str, ...]
    state: str
    origin: str
    reason: str | None
    confidence: float | None
    transformation: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "confidence": self.confidence,
            "from_fields": list(self.from_fields),
            "from_object": self.from_object,
            "from_object_id": self.from_object_id,
            "id": self.id,
            "kind": self.kind,
            "origin": self.origin,
            "reason": self.reason,
            "state": self.state,
            "to_fields": list(self.to_fields),
            "to_object": self.to_object,
            "to_object_id": self.to_object_id,
        }
        if self.transformation is not None:
            payload["transformation"] = self.transformation
        return payload


@dataclass(frozen=True, slots=True)
class ContextPath:
    seed: str
    target: str
    objects: tuple[str, ...]
    joins: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "joins": list(self.joins),
            "objects": list(self.objects),
            "seed": self.seed,
            "target": self.target,
        }


@dataclass(frozen=True, slots=True)
class ContextOmissions:
    objects: int = 0
    fields: int = 0
    joins: int = 0
    paths: int = 0
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "fields": self.fields,
            "joins": self.joins,
            "objects": self.objects,
            "paths": self.paths,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class ContextPacket:
    graph: str
    graph_revision: str
    scope: ContextScope
    query: str
    terms: tuple[str, ...]
    objects: tuple[ContextObject, ...]
    joins: tuple[ContextJoin, ...]
    paths: tuple[ContextPath, ...]
    seed_limit: int
    max_objects: int
    max_joins: int
    max_hops: int
    max_fields_per_object: int
    max_characters: int
    stable_characters: int
    context_characters: int
    omissions: ContextOmissions
    retrieval_mode: str = "lexical"
    annotation_states: frozenset[str] = DEFAULT_CONTEXT_ANNOTATION_STATES
    contract_version: str = CONTEXT_CONTRACT_VERSION
    logical_hints: LogicalContextHints | None = None
    # Limits of the vectors behind this selection. They describe this retrieval, not the metadata,
    # so they stay out of the stable part and its reusable hash.
    retrieval_warnings: tuple[str, ...] = ()
    # Opt-in data-pulse and anomaly signals belong strictly to the dynamic part so stable_hash
    # and reusable prompt prefixes never change when signals are attached.
    anomaly_signals: dict[str, object] | None = None
    # Scoped-metric anchors (tarel.metrics.retrieval) are reviewed metadata, so they belong to the
    # stable part; a workspace without metrics leaves the key out and the packet unchanged.
    scoped_metrics: tuple[dict[str, object], ...] = ()

    def stable_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "graph": {"name": self.graph, "revision": self.graph_revision},
            "annotation_states": sorted(self.annotation_states),
            "joins": [
                join.to_dict() for join in sorted(self.joins, key=lambda candidate: candidate.id)
            ],
            "objects": [
                item.stable_dict()
                for item in sorted(self.objects, key=lambda candidate: candidate.id)
            ],
            "scope": self.scope.to_dict(),
        }
        if self.logical_hints is not None:
            payload["logical_hints"] = self.logical_hints.stable_dict()
        if self.scoped_metrics:
            payload["scoped_metrics"] = list(self.scoped_metrics)
        return payload

    def dynamic_dict(self) -> dict[str, object]:
        retrieval: dict[str, object] = {"mode": self.retrieval_mode, "terms": list(self.terms)}
        if self.retrieval_warnings:
            retrieval["warnings"] = list(self.retrieval_warnings)
        payload: dict[str, object] = {
            "budgets": {
                "max_characters": self.max_characters,
                "max_fields_per_object": self.max_fields_per_object,
                "max_hops": self.max_hops,
                "max_joins": self.max_joins,
                "max_objects": self.max_objects,
                "seed_limit": self.seed_limit,
                "context_characters": self.context_characters,
                "stable_characters": self.stable_characters,
            },
            "omissions": self.omissions.to_dict(),
            "paths": [path.to_dict() for path in self.paths],
            "query": self.query,
            "retrieval": retrieval,
            "selection": [item.selection_dict() for item in self.objects],
        }
        if self.logical_hints is not None:
            payload["logical_hints"] = self.logical_hints.dynamic_dict()
        if self.anomaly_signals is not None:
            payload["anomaly_signals"] = self.anomaly_signals
        return payload

    def to_dict(self) -> dict[str, object]:
        stable = self.stable_dict()
        dynamic = self.dynamic_dict()
        return {
            "contract_version": self.contract_version,
            "stable": stable,
            "dynamic": dynamic,
            "identity": self.identity_dict(),
        }

    def identity_dict(self) -> dict[str, str]:
        stable_hash = self.stable_hash
        dynamic_hash = self.dynamic_hash
        return {
            "dynamic_hash": dynamic_hash,
            "packet_hash": canonical_hash(
                {
                    "contract_version": self.contract_version,
                    "dynamic_hash": dynamic_hash,
                    "stable_hash": stable_hash,
                }
            ),
            "stable_hash": stable_hash,
        }

    @property
    def stable_hash(self) -> str:
        return canonical_hash(self.stable_dict())

    @property
    def dynamic_hash(self) -> str:
        return canonical_hash(self.dynamic_dict())

    @property
    def packet_hash(self) -> str:
        return self.identity_dict()["packet_hash"]

    def canonical_json(self) -> str:
        # The contract defines this top-level order for prefix-cache reuse. Nested
        # collections are already constructed deterministically by the packet.
        return json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            separators=(",", ":"),
        )


# The pre-0.2 application name remains import-compatible while callers migrate to
# the more precise public name.
ContextResult = ContextPacket
