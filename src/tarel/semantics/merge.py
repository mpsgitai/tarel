"""Three-way merge of local documentation overlays against a newly imported source.

For every overlaid field the base is the source value the overlay was written against:

==========  ==========  ==========  ======================================================
base        source      overlay     outcome
==========  ==========  ==========  ======================================================
A           A           (none)      ``noop``
A           B           (none)      ``accept_source`` - the source change is taken
A           A           C           ``propose`` - the overlay stays and can be proposed
A           B           B           ``converged`` - the source adopted it; overlay closes
A           B           C           ``conflict`` - both values stay visible
A           (deleted)   C           ``orphaned`` - kept, never recreated in the source
==========  ==========  ==========  ======================================================

Empty text and a missing description are the same value (``None``); synonym lists compare in
order, because readers keep the source order.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from tarel.semantics.contracts import EDIT_FIELDS, SemanticSourceEdit
from tarel.semantics.model import SemanticModel, model_targets


@dataclass(frozen=True, slots=True)
class MergeOutcome:
    target_id: str
    field: str
    outcome: str
    base: object
    source: object
    overlay: object

    def to_dict(self) -> dict[str, object]:
        return {
            "base": _json(self.base),
            "field": self.field,
            "outcome": self.outcome,
            "overlay": _json(self.overlay),
            "source": _json(self.source),
            "target_id": self.target_id,
        }


def merge_edits(
    edits: tuple[SemanticSourceEdit, ...],
    models: tuple[SemanticModel, ...],
) -> tuple[tuple[SemanticSourceEdit, ...], tuple[MergeOutcome, ...]]:
    sources = {
        target.id: (target.description, target.synonyms)
        for _kind, target in model_targets(models)
    }
    kept: list[SemanticSourceEdit] = []
    outcomes: list[MergeOutcome] = []
    for edit in edits:
        current = sources.get(edit.target_id)
        if current is None:
            outcomes.extend(
                MergeOutcome(
                    edit.target_id, field, "orphaned", edit.base_value(field), None,
                    edit.value(field),
                )
                for field in edit.fields
            )
            kept.append(replace(edit, status="orphaned"))
            continue
        description, synonyms = current
        fields: list[str] = []
        conflict = False
        for field in EDIT_FIELDS:
            base = edit.base_value(field)
            source: object = description if field == "description" else synonyms
            if field not in edit.fields:
                outcome = "noop" if source == base else "accept_source"
                outcomes.append(MergeOutcome(edit.target_id, field, outcome, base, source, None))
                continue
            desired = edit.value(field)
            if source == base:
                outcome = "propose"
                fields.append(field)
            elif source == desired:
                outcome = "converged"
            else:
                outcome = "conflict"
                conflict = True
                fields.append(field)
            outcomes.append(MergeOutcome(edit.target_id, field, outcome, base, source, desired))
        if not fields:
            continue
        # Untouched fields follow the source; their base moves along so a later overlay on
        # them starts from what the source says now.
        kept.append(
            replace(
                edit,
                fields=tuple(fields),
                status="conflict" if conflict else "active",
                base_description=(
                    edit.base_description if "description" in fields else description
                ),
                base_synonyms=edit.base_synonyms if "synonyms" in fields else synonyms,
                description=edit.description if "description" in fields else description,
                synonyms=edit.synonyms if "synonyms" in fields else synonyms,
            )
        )
    return tuple(kept), tuple(outcomes)


def _json(value: object) -> object:
    return list(value) if isinstance(value, tuple) else value
