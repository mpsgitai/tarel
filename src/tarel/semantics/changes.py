"""Classify what changed between two imports of the same semantic source.

Classes: ``structure`` (targets added or removed), ``definition`` (expressions, aggregations,
filters, keys, joins), ``documentation`` (labels, descriptions, synonyms in the source),
``binding`` (graph IDs), and ``unclassified`` when the source bytes changed but nothing TAREL
normalizes did, for example inside a preserved construct such as roles or pre-aggregations.
"""

from __future__ import annotations

from dataclasses import dataclass

from tarel.semantics.contracts import SemanticImportDocument
from tarel.semantics.fingerprints import (
    target_binding,
    target_definition,
    target_documentation,
)
from tarel.semantics.model import model_targets, target_label


@dataclass(frozen=True, slots=True)
class SemanticChangeSet:
    classes: tuple[str, ...]
    source_changed: bool
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    definition: tuple[str, ...] = ()
    documentation: tuple[str, ...] = ()
    binding: tuple[str, ...] = ()

    def to_dict(self, *, limit: int = 50) -> dict[str, object]:
        def listed(values: tuple[str, ...]) -> dict[str, object]:
            return {"count": len(values), "targets": list(values[:limit])}

        return {
            "added": listed(self.added),
            "binding": listed(self.binding),
            "classes": list(self.classes),
            "definition": listed(self.definition),
            "documentation": listed(self.documentation),
            "removed": listed(self.removed),
            "source_changed": self.source_changed,
        }


def classify_changes(
    previous: SemanticImportDocument | None,
    current: SemanticImportDocument,
) -> SemanticChangeSet:
    if previous is None:
        return SemanticChangeSet(
            classes=("new",),
            source_changed=True,
            added=tuple(target.id for _kind, target in model_targets(current.models)),
        )
    old = {target.id: target for _kind, target in model_targets(previous.models)}
    new = {target.id: target for _kind, target in model_targets(current.models)}
    added = tuple(sorted(set(new) - set(old)))
    removed = tuple(sorted(set(old) - set(new)))
    common = sorted(set(old) & set(new))
    definition = tuple(
        item for item in common if target_definition(old[item]) != target_definition(new[item])
    )
    documentation = tuple(
        item
        for item in common
        if target_documentation(target_label(old[item]), old[item].description, old[item].synonyms)
        != target_documentation(target_label(new[item]), new[item].description, new[item].synonyms)
    )
    binding = tuple(
        item for item in common if target_binding(old[item]) != target_binding(new[item])
    )
    source_changed = (
        previous.snapshot.sha256 != current.snapshot.sha256
        or previous.format_name != current.format_name
    )
    classes = [
        name
        for name, values in (
            ("structure", added + removed),
            ("definition", definition),
            ("documentation", documentation),
            ("binding", binding),
        )
        if values
    ]
    if source_changed and not classes:
        classes.append("unclassified")
    return SemanticChangeSet(
        classes=tuple(classes) or ("unchanged",),
        source_changed=source_changed,
        added=added,
        removed=removed,
        definition=definition,
        documentation=documentation,
        binding=binding,
    )
