"""Which imported semantics a physical change may touch, with the evidence for every step.

Start points are graph nodes (a field or an object), optionally widened by stored lineage, or the
findings of an observe digest. The walk follows recorded facts only: graph bindings of datasets
and fields, declared or parsed dependencies of fields and metrics, and lineage hops. Every
reached semantic target lands in one bucket:

- ``affected``: an unbroken chain of column-level evidence connects it to a start point;
- ``unknown``: the chain contains a step without column-level evidence - table-level lineage,
  an unresolved dependency, or a metric name matched across imports;
- ``not_affected``: a metric on a touched dataset whose dependencies all resolve and none of
  them reaches a start point.

TAREL never recomputes a metric. The digest says so; values stay in the source system.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tarel.semantics.bindings import normalized_name
from tarel.semantics.contracts import SemanticImportDocument, review_states
from tarel.semantics.dependencies import metric_local_name
from tarel.semantics.model import SemanticDependency, SemanticField, SemanticMetric

BUCKETS = ("affected", "unknown", "not_affected")
_RANK = {"affected": 0, "unknown": 1}


@dataclass(frozen=True, slots=True)
class ImpactStart:
    """A changed graph node: ``kind`` is ``field`` or ``object``; ``evidence`` is ``requested``,
    ``observe`` (a digest finding) or ``lineage`` (reached through stored lineage)."""

    node_id: str
    kind: str
    label: str
    evidence: str
    reason: str
    finding_id: str | None = None
    column_level: bool = True

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "column_level": self.column_level,
            "evidence": self.evidence,
            "kind": self.kind,
            "label": self.label,
            "node_id": self.node_id,
            "reason": self.reason,
        }
        if self.finding_id is not None:
            payload["finding_id"] = self.finding_id
        return payload


@dataclass(frozen=True, slots=True)
class ImpactItem:
    import_name: str
    target_id: str
    kind: str
    name: str
    label: str | None
    bucket: str
    path: tuple[str, ...]
    review_state: str

    def to_dict(self) -> dict[str, object]:
        return {
            "bucket": self.bucket,
            "import_name": self.import_name,
            "kind": self.kind,
            "label": self.label,
            "name": self.name,
            "path": list(self.path),
            "review_state": self.review_state,
            "target_id": self.target_id,
        }


@dataclass(frozen=True, slots=True)
class SemanticImpact:
    graph_name: str
    starts: tuple[ImpactStart, ...]
    items: tuple[ImpactItem, ...]
    imports: tuple[str, ...]
    warnings: tuple[str, ...] = ()

    def bucket(self, name: str) -> tuple[ImpactItem, ...]:
        return tuple(item for item in self.items if item.bucket == name)

    def to_dict(self) -> dict[str, object]:
        return {
            "buckets": {name: [item.to_dict() for item in self.bucket(name)] for name in BUCKETS},
            "counts": {name: len(self.bucket(name)) for name in BUCKETS},
            "digest": self.digest(),
            "graph_name": self.graph_name,
            "imports": list(self.imports),
            "recomputed": False,
            "starts": [item.to_dict() for item in self.starts],
            "warnings": list(self.warnings),
        }

    def digest(self) -> str:
        """A short deterministic English text for chat or a ticket."""
        lines = [f"Semantic impact in graph {self.graph_name} ({len(self.imports)} imports)"]
        for start in self.starts:
            lines.append(f"Change: {start.kind} {start.label} - {start.reason}")
        titles = {
            "affected": "Potentially affected (column-level evidence)",
            "unknown": "Unknown (a step lacks column-level evidence)",
            "not_affected": "Not affected (dependencies resolve; none reaches the change)",
        }
        for name in BUCKETS:
            entries = [item for item in self.bucket(name) if item.kind == "metric"]
            if not entries:
                continue
            lines.append(f"{titles[name]}:")
            lines.extend(
                f"  - {item.label or item.name} [{item.import_name}]"
                + (f": {' -> '.join(item.path)}" if item.path and name != "not_affected" else "")
                for item in entries
            )
        if not any(item.kind == "metric" for item in self.items):
            lines.append("No imported metric is bound to the changed objects.")
        lines.append("TAREL recomputed nothing; metric values stay in the source system.")
        return "\n".join(lines)


@dataclass(slots=True)
class _Mark:
    bucket: str
    path: tuple[str, ...]


@dataclass(slots=True)
class _Walk:
    documents: tuple[SemanticImportDocument, ...]
    fields: dict[str, ImpactStart]
    objects: dict[str, ImpactStart]
    column_objects: dict[str, str] = field(default_factory=dict)
    marks: dict[tuple[str, str], _Mark] = field(default_factory=dict)
    touched: set[tuple[str, str]] = field(default_factory=set)


def semantic_impact(
    graph_name: str,
    documents: tuple[SemanticImportDocument, ...],
    starts: tuple[ImpactStart, ...],
    *,
    column_objects: dict[str, str] | None = None,
    warnings: tuple[str, ...] = (),
) -> SemanticImpact:
    """``column_objects`` maps graph column node IDs to their object node ID, so a column read
    directly by a metric counts as changed (at table level) when its object is a start."""
    walk = _Walk(
        documents=documents,
        fields={item.node_id: item for item in starts if item.kind == "field"},
        objects={item.node_id: item for item in starts if item.kind == "object"},
        column_objects=dict(column_objects or {}),
    )
    _seed(walk)
    for _ in range(64):
        if not _propagate(walk):
            break
    items: list[ImpactItem] = []
    for document in documents:
        states = review_states(document)
        for model in document.models:
            for dataset in model.datasets:
                for item in dataset.fields:
                    mark = walk.marks.get((document.name, item.id))
                    if mark is not None:
                        items.append(_item(document.name, item, "field", mark, states))
            for metric in model.metrics:
                key = (document.name, metric.id)
                mark = walk.marks.get(key)
                if mark is None and key in walk.touched:
                    mark = _Mark("not_affected", ())
                if mark is not None:
                    items.append(_item(document.name, metric, "metric", mark, states))
    items.sort(key=lambda item: (BUCKETS.index(item.bucket), item.kind != "metric", item.name))
    return SemanticImpact(
        graph_name=graph_name,
        starts=starts,
        items=tuple(items),
        imports=tuple(item.name for item in documents),
        warnings=warnings,
    )


def _seed(walk: _Walk) -> None:
    for document in walk.documents:
        for model in document.models:
            touched_datasets: set[str] = set()
            object_datasets: dict[str, ImpactStart] = {}
            for dataset in model.datasets:
                object_start = walk.objects.get(dataset.graph_node_id or "")
                for item in dataset.fields:
                    start = walk.fields.get(item.graph_node_id or "")
                    if start is not None:
                        touched_datasets.add(dataset.name)
                        bucket = "affected" if start.column_level else "unknown"
                        _mark(walk, document.name, item.id, bucket, (start.label, item.name))
                    elif object_start is not None:
                        bucket = "affected" if object_start.column_level else "unknown"
                        via = (object_start.label, f"dataset {dataset.name}", item.name)
                        _mark(walk, document.name, item.id, bucket, via)
                if object_start is not None:
                    touched_datasets.add(dataset.name)
                    object_datasets[dataset.name] = object_start
            for metric in model.metrics:
                if metric.dataset in touched_datasets or _uses_dataset(metric, touched_datasets):
                    walk.touched.add((document.name, metric.id))
                object_start = object_datasets.get(metric.dataset or "")
                if object_start is not None and not metric.dependencies:
                    # No parsed input (e.g. COUNT(*)): a change of the whole object may still
                    # invalidate it, and the absence of dependencies proves nothing.
                    via = (object_start.label, f"dataset {metric.dataset}", metric.name)
                    _mark(walk, document.name, metric.id, "unknown", via)


def _propagate(walk: _Walk) -> bool:
    changed = False
    by_name = _metrics_by_local_name(walk)
    for document in walk.documents:
        for model in document.models:
            for dataset in model.datasets:
                for item in dataset.fields:
                    for dependency in item.dependencies:
                        changed |= _follow(walk, document.name, item, dependency, by_name)
            for metric in model.metrics:
                for dependency in metric.dependencies:
                    changed |= _follow(walk, document.name, metric, dependency, by_name)
    return changed


def _follow(
    walk: _Walk,
    import_name: str,
    target: SemanticField | SemanticMetric,
    dependency: SemanticDependency,
    by_name: dict[str, list[tuple[str, SemanticMetric]]],
) -> bool:
    key = (import_name, target.id)
    if dependency.graph_node_id is not None:
        start = walk.fields.get(dependency.graph_node_id) or walk.objects.get(
            walk.column_objects.get(dependency.graph_node_id, "")
        )
        if start is None:
            return False  # resolved to an unchanged graph node
        walk.touched.add(key)
        bucket = "affected" if start.column_level else "unknown"
        return _mark(walk, import_name, target.id, bucket, (start.label, target.name))
    if dependency.target_id is not None:
        upstream_key = (import_name, dependency.target_id)
        upstream = walk.marks.get(upstream_key)
        if upstream is None:
            # A touched target hands the question upstream: an unresolved input of the field it
            # reads then marks that field unknown, and the next round carries it back here.
            if key in walk.touched and upstream_key not in walk.touched:
                walk.touched.add(upstream_key)
                return True
            return False
        walk.touched.add(key)
        return _mark(walk, import_name, target.id, upstream.bucket, (*upstream.path, target.name))
    if key not in walk.touched:
        return False
    if dependency.kind == "metric":
        for other_import, other in by_name.get(normalized_name(dependency.reference), []):
            upstream = walk.marks.get((other_import, other.id))
            if other_import != import_name and upstream is not None:
                via = (*upstream.path, f"{target.name} (name match in {other_import})")
                return _mark(walk, import_name, target.id, "unknown", via)
    return _mark(
        walk,
        import_name,
        target.id,
        "unknown",
        (f"unresolved {dependency.kind} {dependency.reference}", target.name),
    )


def _mark(
    walk: _Walk, import_name: str, target_id: str, bucket: str, path: tuple[str, ...]
) -> bool:
    key = (import_name, target_id)
    current = walk.marks.get(key)
    if current is not None and _RANK[current.bucket] <= _RANK[bucket]:
        return False
    walk.marks[key] = _Mark(bucket, path)
    walk.touched.add(key)
    return True


def _metrics_by_local_name(walk: _Walk) -> dict[str, list[tuple[str, SemanticMetric]]]:
    names: dict[str, list[tuple[str, SemanticMetric]]] = {}
    for document in walk.documents:
        for model in document.models:
            for metric in model.metrics:
                for name in {metric.name, metric_local_name(metric)}:
                    names.setdefault(normalized_name(name), []).append((document.name, metric))
    return names


def _uses_dataset(metric: SemanticMetric, datasets: set[str]) -> bool:
    for dependency in metric.dependencies:
        qualifier = dependency.reference.rsplit(".", 1)[0] if "." in dependency.reference else ""
        if qualifier and qualifier in datasets:
            return True
    return False


def _item(
    import_name: str,
    target: SemanticField | SemanticMetric,
    kind: str,
    mark: _Mark,
    states: dict[str, str],
) -> ImpactItem:
    return ImpactItem(
        import_name=import_name,
        target_id=target.id,
        kind=kind,
        name=target.name,
        label=target.label,
        bucket=mark.bucket,
        path=mark.path,
        review_state=states.get(target.id, "imported"),
    )
