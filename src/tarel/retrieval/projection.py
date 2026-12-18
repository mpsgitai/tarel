"""The compact projection of search results: the hits, without the fixed cost around them.

``SearchResults.to_dict()`` lists every graph of a workspace scope, a full inventory and, on
every hit, a metadata block whose empty fields are spelled out as ``null``. On a large estate
that fixed part outweighs the hits. The compact view keeps the same answers:

- ``graphs`` becomes ``graph_count``; the inventory becomes one summary line, and
  ``include_inventory=False`` leaves it out;
- a hit keeps its reference, label, type, score, reasons and matched fields (``{label: score}``)
  and only the metadata it actually has (``desc``, ``role``, ``grain``, ``state``); a field
  equal to the whole result's value (graph, matched terms) is not repeated, while ``matched:
  []`` marks a hit that matched no query term literally (vector retrieval);
- empty values are omitted (``null_policy: "omitted"``).

``limit_reached`` (when the caller passes ``limit``) says that more hits may exist; ``truncated``
is set only by a token budget (``SEARCH_BUDGET``, see :mod:`tarel.budget`). Under budget
pressure, scoped-metric anchors lose their guardrail sentences together with the descriptions
(``guardrails_omitted`` counts them; ``tarel metric show`` returns them in full).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tarel.budget import BudgetShape
from tarel.compact import omit_empty, rows

if TYPE_CHECKING:
    from tarel.search import SearchHit, SearchInventory, SearchResults


def compact_search_dict(
    results: SearchResults,
    *,
    include_inventory: bool = True,
    limit: int | None = None,
) -> dict[str, object]:
    terms = list(results.terms)
    payload: dict[str, object] = {
        "annotation_states": sorted(results.annotation_states),
        "diversity": (
            {"mode": results.diversity, "omitted_by_graph": dict(results.omitted_by_diversity)}
            if results.diversity is not None
            else None
        ),
        "duplicates_collapsed": results.duplicates_collapsed or None,
        "excluded_graphs": list(results.excluded_graphs),
        "filters": omit_empty(results.filters.to_dict()),
        "graph": None if results.workspace is not None else results.graph,
        "graph_count": len(results.graphs) if results.workspace is not None else None,
        "hits": [_hit(item, terms, results) for item in results.hits],
        "inventory": (
            _inventory(results.inventory)
            if include_inventory and results.inventory is not None
            else None
        ),
        "limit": limit,
        "limit_reached": len(results.hits) >= limit if limit is not None else None,
        "mode": results.mode,
        "next": {"full": "view=full"},
        "null_policy": "omitted",
        "query": results.query,
        "scope_hash": results.scope_hash,
        "scoped_metrics": list(results.scoped_metrics),
        "terms": terms,
        "truncated": False,
        "view": "compact",
        "warnings": list(results.warnings),
        "workspace": results.workspace,
    }
    return {
        key: value
        for key, value in sorted(payload.items())
        if key in {"hits", "truncated"} or value not in (None, [], {})
    }


def _hit(hit: SearchHit, terms: list[str], results: SearchResults) -> dict[str, object]:
    in_label = results.workspace is not None and hit.label.startswith(f"{hit.source_graph}:")
    payload = omit_empty(
        {
            "desc": hit.description,
            "duplicates": list(hit.duplicates),
            "family": hit.family.to_dict() if hit.family is not None else None,
            "fields": {item.label: item.score for item in hit.fields},
            "grain": hit.grain,
            "graph": None if in_label or results.workspace is None else hit.source_graph,
            "label": hit.label,
            "ref": hit.reference or hit.id,
            "role": hit.role,
            "score": hit.score,
            "state": hit.annotation_state,
            "type": hit.type,
            "why": list(hit.reasons),
        }
    )
    # Inherited from ``terms`` when equal; an empty list (a vector-only hit) must stay visible.
    if list(hit.matched_terms) != terms:
        payload["matched"] = list(hit.matched_terms)
    return dict(sorted(payload.items()))


def _inventory(inventory: SearchInventory) -> dict[str, object]:
    return omit_empty(
        {
            "after_filters": inventory.objects_after_filters,
            "objects": inventory.objects_in_scope,
            "role_coverage_pct": inventory.role_coverage_pct,
        }
    )


def _strip_match_details(payload: dict[str, object]) -> None:
    """A hit's matched fields and reasons explain its rank; they are the first to go."""
    for hit in rows(payload, "hits"):
        hit.pop("fields", None)
        hit.pop("why", None)


def _strip_descriptions(payload: dict[str, object]) -> None:
    """Descriptions go, and so does the prose of metric guardrails: an anchor keeps its scope,
    measure and aggregation rule and counts its omitted guardrails, so a long caveat list can no
    longer make a search unanswerable within its budget."""
    for hit in rows(payload, "hits"):
        hit.pop("desc", None)
    for anchor in rows(payload, "scoped_metrics"):
        guardrails = anchor.pop("guardrails", None)
        if isinstance(guardrails, list) and guardrails:
            anchor["guardrails_omitted"] = len(guardrails)


def _keep(_payload: dict[str, object]) -> None:
    """Hits reference nothing else in the payload; cutting the last ones leaves no dangling key."""


SEARCH_BUDGET = BudgetShape(
    items="hits",
    strip_evidence=_strip_match_details,
    strip_descriptions=_strip_descriptions,
    prune=_keep,
)
