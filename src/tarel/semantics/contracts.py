"""Persisted contract of one source-faithful semantic import (``tarel.semantic_import.v0.2``).

A document keeps the exact source snapshot, the normalized models read from it, the reader's
diagnostics, and four kinds of TAREL-side state that never change the snapshot: description and
synonym overlays (``edits``), reviews of the effective documentation, scoped binding overrides,
and the origin path a refresh or an approved write-back reads again.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, NoReturn

from tarel.semantics.errors import SemanticFailure
from tarel.semantics.fingerprints import (
    binding_sha256,
    canonical_sha256,
    definition_sha256,
    source_documentation_sha256,
    target_documentation_sha256,
)
from tarel.semantics.model import (
    DIAGNOSTIC_LEVELS,
    SemanticDataset,
    SemanticDiagnostic,
    SemanticExpression,
    SemanticField,
    SemanticMetric,
    SemanticModel,
    SemanticRelationship,
    SemanticTarget,
    model_targets,
    object_list,
    optional_string,
    required_string,
    string_tuple,
    target_label,
    validate_model_elements,
    validate_strings,
)

__all__ = [
    "EDIT_FIELDS",
    "EDIT_STATUSES",
    "ORIGIN_KINDS",
    "REVIEW_STATES",
    "SEMANTIC_IMPORT_CONTRACT_VERSION",
    "SemanticBindingOverride",
    "SemanticExpression",
    "SemanticFailure",
    "SemanticImportDocument",
    "SemanticMetric",
    "SemanticOrigin",
    "SemanticReview",
    "SemanticSourceEdit",
    "SourceSnapshot",
    "effective_documentation",
    "review_state",
    "review_states",
    "semantic_target_original_values",
    "semantic_target_patch_count",
    "semantic_target_values",
    "validate_semantic_import",
]

SEMANTIC_IMPORT_CONTRACT_VERSION = "tarel.semantic_import.v0.2"
_V01 = "tarel.semantic_import.v0.1"
EDIT_FIELDS = ("description", "synonyms")
EDIT_STATUSES = ("active", "conflict", "orphaned")
REVIEW_STATES = ("validated", "rejected")
ORIGIN_KINDS = ("file", "directory")

_IMPORT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_FORMAT_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    media_type: str
    sha256: str
    content: str

    @classmethod
    def from_content(cls, content: str, *, media_type: str) -> SourceSnapshot:
        return cls(
            media_type=media_type,
            sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            content=content,
        )

    def to_dict(self, *, include_content: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "media_type": self.media_type,
            "sha256": self.sha256,
        }
        if include_content:
            payload["content"] = self.content
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceSnapshot:
        return cls(
            media_type=required_string(data, "media_type"),
            sha256=required_string(data, "sha256"),
            content=required_string(data, "content", strip=False),
        )


@dataclass(frozen=True, slots=True)
class SemanticOrigin:
    """Where the snapshot was read; a refresh or an approved write-back reads it again."""

    path: str
    kind: str

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "path": self.path}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticOrigin:
        return cls(path=required_string(data, "path"), kind=required_string(data, "kind"))


@dataclass(frozen=True, slots=True)
class SemanticSourceEdit:
    """A local overlay of one target's documentation.

    ``fields`` names the overlaid values; the other values always follow the source. The base
    values are the source values the overlay was written against, so a later import can tell a
    converged, conflicting or orphaned overlay apart (three-way comparison)."""

    target_id: str
    fields: tuple[str, ...]
    description: str | None
    synonyms: tuple[str, ...]
    base_description: str | None
    base_synonyms: tuple[str, ...]
    reason: str
    status: str = "active"

    def value(self, field: str) -> object:
        return self.description if field == "description" else self.synonyms

    def base_value(self, field: str) -> object:
        return self.base_description if field == "description" else self.base_synonyms

    def to_dict(self) -> dict[str, object]:
        return {
            "base_description": self.base_description,
            "base_synonyms": list(self.base_synonyms),
            "description": self.description,
            "fields": list(self.fields),
            "reason": self.reason,
            "status": self.status,
            "synonyms": list(self.synonyms),
            "target_id": self.target_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticSourceEdit:
        return cls(
            target_id=required_string(data, "target_id"),
            fields=string_tuple(data.get("fields"), "fields"),
            description=optional_string(data.get("description"), "description"),
            synonyms=string_tuple(data.get("synonyms", []), "synonyms"),
            base_description=optional_string(data.get("base_description"), "base_description"),
            base_synonyms=string_tuple(data.get("base_synonyms", []), "base_synonyms"),
            reason=required_string(data, "reason"),
            status=required_string(data, "status"),
        )


@dataclass(frozen=True, slots=True)
class SemanticReview:
    """A human decision about one target's effective documentation.

    The review holds while the documentation hash still matches; any later change of label,
    description or synonyms makes it stale instead of silently carrying the approval forward."""

    target_id: str
    state: str
    documentation_sha256: str
    reviewer: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "documentation_sha256": self.documentation_sha256,
            "reason": self.reason,
            "reviewer": self.reviewer,
            "state": self.state,
            "target_id": self.target_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticReview:
        return cls(
            target_id=required_string(data, "target_id"),
            state=required_string(data, "state"),
            documentation_sha256=required_string(data, "documentation_sha256"),
            reviewer=required_string(data, "reviewer"),
            reason=required_string(data, "reason"),
        )


@dataclass(frozen=True, slots=True)
class SemanticBindingOverride:
    """A human binding choice valid only for ``graph_name``; ``graph_id`` ``None`` keeps the
    target unbound even when an automatic rule would match."""

    target_id: str
    graph_name: str
    graph_id: str | None
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "graph_id": self.graph_id,
            "graph_name": self.graph_name,
            "reason": self.reason,
            "target_id": self.target_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticBindingOverride:
        return cls(
            target_id=required_string(data, "target_id"),
            graph_name=required_string(data, "graph_name"),
            graph_id=optional_string(data.get("graph_id"), "graph_id"),
            reason=required_string(data, "reason"),
        )


@dataclass(frozen=True, slots=True)
class SemanticImportDocument:
    name: str
    graph_name: str | None
    format_name: str
    format_version: str
    snapshot: SourceSnapshot
    models: tuple[SemanticModel, ...]
    diagnostics: tuple[SemanticDiagnostic, ...] = ()
    edits: tuple[SemanticSourceEdit, ...] = ()
    reviews: tuple[SemanticReview, ...] = ()
    binding_overrides: tuple[SemanticBindingOverride, ...] = ()
    origin: SemanticOrigin | None = None
    contract_version: str = SEMANTIC_IMPORT_CONTRACT_VERSION

    @property
    def complete(self) -> bool:
        return not any(item.level == "error" for item in self.diagnostics)

    @property
    def revision(self) -> str:
        return canonical_sha256(self.to_dict())

    def fingerprints(self) -> dict[str, str]:
        return {
            "binding_sha256": binding_sha256(self.models),
            "definition_sha256": definition_sha256(self.models),
            "documentation_sha256": canonical_sha256(
                sorted(
                    [target_id, list(values[0:2]), list(values[2])]
                    for target_id, values in effective_documentation(self).items()
                )
            ),
            "source_documentation_sha256": source_documentation_sha256(self.models),
            "source_sha256": self.snapshot.sha256,
        }

    def to_dict(self, *, include_source_content: bool = True) -> dict[str, object]:
        return {
            "binding_overrides": [item.to_dict() for item in self.binding_overrides],
            "contract_version": self.contract_version,
            "diagnostics": [item.to_dict() for item in self.diagnostics],
            "edits": [item.to_dict() for item in self.edits],
            "format_name": self.format_name,
            "format_version": self.format_version,
            "graph_name": self.graph_name,
            "models": [item.to_dict() for item in self.models],
            "name": self.name,
            "origin": self.origin.to_dict() if self.origin else None,
            "reviews": [item.to_dict() for item in self.reviews],
            "snapshot": self.snapshot.to_dict(include_content=include_source_content),
        }

    def summary_dict(self) -> dict[str, object]:
        levels = dict.fromkeys(DIAGNOSTIC_LEVELS, 0)
        for item in self.diagnostics:
            levels[item.level] += 1
        return {
            "bindings": binding_coverage(self.models),
            "complete": self.complete,
            "diagnostic_levels": levels,
            "diagnostics": len(self.diagnostics),
            "edits": len(self.edits),
            "edit_statuses": {
                status: sum(item.status == status for item in self.edits)
                for status in EDIT_STATUSES
            },
            "fingerprints": self.fingerprints(),
            "format_name": self.format_name,
            "format_version": self.format_version,
            "graph_name": self.graph_name,
            "metrics": sum(len(model.metrics) for model in self.models),
            "models": len(self.models),
            "name": self.name,
            "origin": self.origin.to_dict() if self.origin else None,
            "reviews": len(self.reviews),
            "revision": self.revision,
            "source_sha256": self.snapshot.sha256,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SemanticImportDocument:
        version = data.get("contract_version")
        if version not in {SEMANTIC_IMPORT_CONTRACT_VERSION, _V01}:
            raise SemanticFailure(
                "unsupported_semantic_import",
                "Unsupported TAREL semantic-import contract.",
            )
        snapshot = data.get("snapshot")
        if not isinstance(snapshot, dict):
            raise SemanticFailure("invalid_semantic_import", "Snapshot must be an object.")
        models = tuple(
            SemanticModel.from_dict(item) for item in object_list(data.get("models", []), "models")
        )
        if version == _V01:
            edits = _edits_from_v01(models, object_list(data.get("edits", []), "edits"))
            reviews: tuple[SemanticReview, ...] = ()
            overrides: tuple[SemanticBindingOverride, ...] = ()
            origin = None
        else:
            edits = tuple(
                SemanticSourceEdit.from_dict(item)
                for item in object_list(data.get("edits", []), "edits")
            )
            reviews = tuple(
                SemanticReview.from_dict(item)
                for item in object_list(data.get("reviews", []), "reviews")
            )
            overrides = tuple(
                SemanticBindingOverride.from_dict(item)
                for item in object_list(data.get("binding_overrides", []), "binding_overrides")
            )
            raw_origin = data.get("origin")
            if raw_origin is not None and not isinstance(raw_origin, dict):
                raise SemanticFailure("invalid_semantic_import", "Origin must be an object.")
            origin = SemanticOrigin.from_dict(raw_origin) if raw_origin else None
        document = cls(
            name=required_string(data, "name"),
            graph_name=optional_string(data.get("graph_name"), "graph_name"),
            format_name=required_string(data, "format_name"),
            format_version=required_string(data, "format_version"),
            snapshot=SourceSnapshot.from_dict(snapshot),
            models=models,
            diagnostics=tuple(
                SemanticDiagnostic.from_dict(item)
                for item in object_list(data.get("diagnostics", []), "diagnostics")
            ),
            edits=edits,
            reviews=reviews,
            binding_overrides=overrides,
            origin=origin,
        )
        validate_semantic_import(document)
        return document


def binding_coverage(models: tuple[SemanticModel, ...]) -> dict[str, dict[str, int]]:
    counts = {
        kind: {"bound": 0, "total": 0} for kind in ("datasets", "fields", "relationships")
    }
    for kind, target in model_targets(models):
        if isinstance(target, SemanticDataset | SemanticField):
            bucket = counts["datasets" if kind == "dataset" else "fields"]
            bucket["total"] += 1
            bucket["bound"] += target.graph_node_id is not None
        elif isinstance(target, SemanticRelationship):
            counts["relationships"]["total"] += 1
            counts["relationships"]["bound"] += target.graph_edge_id is not None
    return counts


def validate_semantic_import(document: SemanticImportDocument) -> None:
    if document.contract_version != SEMANTIC_IMPORT_CONTRACT_VERSION:
        raise SemanticFailure(
            "unsupported_semantic_import",
            "Unsupported TAREL semantic-import contract.",
        )
    if not _IMPORT_NAME.fullmatch(document.name):
        raise SemanticFailure(
            "invalid_semantic_import_name",
            "Semantic import names may contain letters, numbers, dots, underscores, and hyphens.",
        )
    if document.graph_name is not None and not _IMPORT_NAME.fullmatch(document.graph_name):
        raise SemanticFailure("invalid_semantic_import", "Semantic import graph name is invalid.")
    if not _FORMAT_NAME.fullmatch(document.format_name):
        raise SemanticFailure(
            "invalid_semantic_import",
            f"Semantic format name is invalid: {document.format_name}",
        )
    if not document.format_version.strip() or not document.snapshot.media_type.strip():
        raise SemanticFailure(
            "invalid_semantic_import",
            "Semantic format version and snapshot media type must not be empty.",
        )
    expected_hash = hashlib.sha256(document.snapshot.content.encode("utf-8")).hexdigest()
    if expected_hash != document.snapshot.sha256:
        raise SemanticFailure(
            "invalid_semantic_snapshot",
            "Semantic source snapshot does not match its SHA-256 digest.",
        )
    if document.origin is not None and document.origin.kind not in ORIGIN_KINDS:
        raise SemanticFailure("invalid_semantic_import", "Semantic origin kind is invalid.")
    targets = validate_model_elements(document.models)
    for diagnostic in document.diagnostics:
        if diagnostic.level not in DIAGNOSTIC_LEVELS:
            raise SemanticFailure(
                "invalid_semantic_import",
                f"Unsupported semantic diagnostic level: {diagnostic.level}",
            )
    _validate_edits(document.edits, targets)
    _validate_reviews(document.reviews, targets)
    _validate_overrides(document.binding_overrides, targets)


def _validate_edits(
    edits: tuple[SemanticSourceEdit, ...],
    targets: dict[str, SemanticTarget],
) -> None:
    seen: set[str] = set()
    for edit in edits:
        if edit.target_id in seen:
            _invalid(f"Semantic import has two overlays for one target: {edit.target_id}")
        seen.add(edit.target_id)
        if edit.status not in EDIT_STATUSES:
            _invalid(f"Unsupported semantic edit status: {edit.status}")
        if edit.status != "orphaned" and edit.target_id not in targets:
            _invalid(f"Semantic source edit references an unknown target: {edit.target_id}")
        if not edit.fields or any(field not in EDIT_FIELDS for field in edit.fields):
            _invalid(f"Semantic edit fields are invalid: {edit.target_id}")
        if not edit.reason.strip():
            _invalid("Semantic source edits require a non-empty reason.")
        validate_strings(edit.synonyms, "edit synonyms")
        validate_strings(edit.base_synonyms, "edit base synonyms")
        for field in edit.fields:
            if edit.value(field) == edit.base_value(field):
                _invalid(f"Semantic edit does not change {field}: {edit.target_id}")


def _validate_reviews(
    reviews: tuple[SemanticReview, ...],
    targets: dict[str, SemanticTarget],
) -> None:
    seen: set[str] = set()
    for review in reviews:
        if review.target_id in seen or review.target_id not in targets:
            _invalid(f"Semantic review target is unknown or repeated: {review.target_id}")
        seen.add(review.target_id)
        if review.state not in REVIEW_STATES:
            _invalid(f"Unsupported semantic review state: {review.state}")
        if not _SHA256.fullmatch(review.documentation_sha256):
            _invalid("Semantic review documentation hash must be a SHA-256 hex digest.")


def _validate_overrides(
    overrides: tuple[SemanticBindingOverride, ...],
    targets: dict[str, SemanticTarget],
) -> None:
    seen: set[tuple[str, str]] = set()
    for item in overrides:
        key = (item.graph_name, item.target_id)
        if key in seen:
            _invalid(f"Semantic binding override repeats a target: {item.target_id}")
        seen.add(key)
        target = targets.get(item.target_id)
        if not isinstance(target, SemanticDataset | SemanticField | SemanticRelationship):
            _invalid(
                "Binding overrides apply to datasets, fields and relationships only: "
                + item.target_id
            )
        if not _IMPORT_NAME.fullmatch(item.graph_name):
            _invalid("Semantic binding override graph name is invalid.")


def effective_documentation(
    document: SemanticImportDocument,
) -> dict[str, tuple[str | None, str | None, tuple[str, ...]]]:
    """``target_id -> (label, description, synonyms)`` after applying overlays."""
    values = {
        target.id: (target_label(target), target.description, target.synonyms)
        for _kind, target in model_targets(document.models)
    }
    for edit in document.edits:
        if edit.target_id not in values:
            continue
        label, description, synonyms = values[edit.target_id]
        if "description" in edit.fields:
            description = edit.description
        if "synonyms" in edit.fields:
            synonyms = edit.synonyms
        values[edit.target_id] = (label, description, synonyms)
    return values


def review_states(document: SemanticImportDocument) -> dict[str, str]:
    """``target_id -> state``: ``conflict`` (overlay and source both changed), ``validated``,
    ``rejected`` or ``stale_review`` (the reviewed documentation changed since), ``edited``
    or ``imported``."""
    values = effective_documentation(document)
    reviews = {item.target_id: item for item in document.reviews}
    overlays = {item.target_id: item.status for item in document.edits}
    states: dict[str, str] = {}
    for target_id, (label, description, synonyms) in values.items():
        review = reviews.get(target_id)
        status = overlays.get(target_id)
        if status == "conflict":
            states[target_id] = "conflict"
        elif review is not None:
            current = target_documentation_sha256(label, description, synonyms)
            states[target_id] = (
                review.state if review.documentation_sha256 == current else "stale_review"
            )
        elif status == "active":
            states[target_id] = "edited"
        else:
            states[target_id] = "imported"
    return states


def review_state(document: SemanticImportDocument, target_id: str) -> str:
    try:
        return review_states(document)[target_id]
    except KeyError as exc:
        raise SemanticFailure(
            "semantic_target_not_found",
            f"Semantic source target not found: {target_id}",
        ) from exc


def semantic_target_values(
    document: SemanticImportDocument,
    target_id: str,
) -> tuple[str | None, tuple[str, ...]]:
    try:
        _label, description, synonyms = effective_documentation(document)[target_id]
    except KeyError as exc:
        raise SemanticFailure(
            "semantic_target_not_found",
            f"Semantic source target not found: {target_id}",
        ) from exc
    return description, synonyms


def semantic_target_original_values(
    document: SemanticImportDocument,
    target_id: str,
) -> tuple[str | None, tuple[str, ...]]:
    for _kind, target in model_targets(document.models):
        if target.id == target_id:
            return target.description, target.synonyms
    raise SemanticFailure(
        "semantic_target_not_found",
        f"Semantic source target not found: {target_id}",
    )


def semantic_target_patch_count(document: SemanticImportDocument, target_id: str) -> int:
    return sum(item.target_id == target_id for item in document.edits)


def _edits_from_v01(
    models: tuple[SemanticModel, ...],
    raw_edits: tuple[dict[str, Any], ...],
) -> tuple[SemanticSourceEdit, ...]:
    """v0.1 stored an append-only list of full replacements; v0.2 keeps one overlay per target.

    v0.1 models hold the source values, so they are the base of the upgraded overlay. The last
    edit per target wins, as it did when v0.1 projected the edits."""
    sources = {
        target.id: (target.description, target.synonyms)
        for _kind, target in model_targets(models)
    }
    latest: dict[str, dict[str, Any]] = {}
    for item in raw_edits:
        latest[required_string(item, "target_id")] = item
    upgraded: list[SemanticSourceEdit] = []
    for target_id, item in latest.items():
        if target_id not in sources:
            _invalid(f"Semantic source edit references an unknown target: {target_id}")
        base_description, base_synonyms = sources[target_id]
        description = optional_string(item.get("description"), "description")
        synonyms = string_tuple(item.get("synonyms", []), "synonyms")
        fields = tuple(
            field
            for field, changed in (
                ("description", description != base_description),
                ("synonyms", synonyms != base_synonyms),
            )
            if changed
        )
        if fields:
            upgraded.append(
                SemanticSourceEdit(
                    target_id=target_id,
                    fields=fields,
                    description=description,
                    synonyms=synonyms,
                    base_description=base_description,
                    base_synonyms=base_synonyms,
                    reason=required_string(item, "reason"),
                )
            )
    return tuple(upgraded)


def _invalid(message: str) -> NoReturn:
    raise SemanticFailure("invalid_semantic_import", message)

