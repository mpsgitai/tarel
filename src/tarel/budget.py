"""Token budgets for compact payloads, with a stateless cursor for the rest.

An agent that can afford ``N`` tokens asks for at most ``N``; TAREL then gives up detail in a
fixed order until the payload fits, and says what it gave up:

1. ``evidence``: evidence citations and the files they point to;
2. ``descriptions``: free-text descriptions;
3. ``items``: the last rows of the main list (the deepest edges, the lowest-ranked hits), which
   the cursor in ``next.cursor`` returns on the next call.

Tokens are estimated, never counted: ``len(minified JSON) // 4``. The cursor is URL-safe base64
of ``{"offset", "revision"}``, where ``revision`` hashes the unbudgeted payload; a cursor from a
payload that has changed since is rejected as ``stale_cursor`` instead of returning a page of a
different answer. Nothing is stored between calls.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from tarel.errors import TarelError

MIN_BUDGET_TOKENS = 64
_LEVELS = ("evidence", "descriptions")

Payload = dict[str, object]


class BudgetFailure(TarelError):
    """Raised when a budget or cursor cannot be applied."""


@dataclass(frozen=True, slots=True)
class BudgetShape:
    """Where one kind of compact payload keeps its rows and its optional detail.

    ``strip_evidence`` and ``strip_descriptions`` remove detail in place; ``prune`` drops what
    the kept rows no longer reference (nodes, files) after rows were cut.
    """

    items: str
    strip_evidence: Callable[[Payload], None]
    strip_descriptions: Callable[[Payload], None]
    prune: Callable[[Payload], None]


def estimate_tokens(payload: object) -> int:
    """A deterministic estimate: four characters of minified JSON per token."""
    return len(_minified(payload)) // 4


def apply_budget(
    payload: Mapping[str, object],
    shape: BudgetShape,
    *,
    budget_tokens: int | None = None,
    cursor: str | None = None,
) -> Payload:
    """Fit ``payload`` into ``budget_tokens`` and/or continue at ``cursor`` (see module doc)."""
    if budget_tokens is None and cursor is None:
        return dict(payload)
    if budget_tokens is not None and (
        type(budget_tokens) is not int or budget_tokens < MIN_BUDGET_TOKENS
    ):
        raise BudgetFailure(
            "invalid_budget",
            f"budget_tokens must be an integer of at least {MIN_BUDGET_TOKENS}.",
            hint=f"Retry with --budget-tokens {MIN_BUDGET_TOKENS} or more.",
            retryable=True,
            details={"param": "budget_tokens", "value": budget_tokens},
        )
    revision = _revision(payload)
    items = payload.get(shape.items)
    if not isinstance(items, list):
        raise BudgetFailure(
            "invalid_budget", f"This payload has no {shape.items!r} list to page through.",
        )
    offset = _offset(cursor, revision, len(items)) if cursor is not None else 0
    remaining = len(items) - offset
    if budget_tokens is None:
        return _page(payload, shape, offset, remaining, 0, budget_tokens, revision)
    for level in range(len(_LEVELS) + 1):
        page = _page(payload, shape, offset, remaining, level, budget_tokens, revision)
        if estimate_tokens(page) <= budget_tokens:
            return page
    level = len(_LEVELS)
    low, high, best = 1, remaining - 1, None
    while low <= high:
        middle = (low + high) // 2
        page = _page(payload, shape, offset, middle, level, budget_tokens, revision)
        if estimate_tokens(page) <= budget_tokens:
            best, low = page, middle + 1
        else:
            high = middle - 1
    if best is not None:
        return best
    smallest = _page(payload, shape, offset, min(1, remaining), level, budget_tokens, revision)
    needed = estimate_tokens(smallest)
    raise BudgetFailure(
        "budget_too_small",
        f"budget_tokens={budget_tokens} cannot hold even one {shape.items} row "
        f"(about {needed} tokens needed).",
        hint=f"Retry with --budget-tokens {needed} or more.",
        retryable=True,
        details={"minimum_tokens": needed, "param": "budget_tokens", "value": budget_tokens},
    )


def encode_cursor(offset: int, revision: str) -> str:
    raw = _minified({"offset": offset, "revision": revision}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _offset(cursor: str, revision: str, total: int) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        value = None
    fields = value if isinstance(value, dict) else {}
    offset, issued = fields.get("offset"), fields.get("revision")
    if type(offset) is not int or not isinstance(issued, str):
        raise BudgetFailure(
            "invalid_cursor",
            "The cursor is not one TAREL returned.",
            hint="Pass next.cursor from the previous response unchanged, or drop --cursor.",
            retryable=True,
            details={"param": "cursor"},
        )
    if issued != revision:
        raise BudgetFailure(
            "stale_cursor",
            "The answer changed since this cursor was issued.",
            hint="Repeat the call without --cursor to start again from the first page.",
            retryable=True,
            details={"param": "cursor"},
        )
    if not 0 <= offset <= total:
        raise BudgetFailure(
            "invalid_cursor", "The cursor points past the end of the answer.",
            hint="Drop --cursor to start again from the first page.", retryable=True,
            details={"param": "cursor"},
        )
    return offset


def _page(
    payload: Mapping[str, object],
    shape: BudgetShape,
    offset: int,
    count: int,
    level: int,
    budget_tokens: int | None,
    revision: str,
) -> Payload:
    page: Payload = json.loads(_minified(payload))
    items = page[shape.items]
    assert isinstance(items, list)
    total = len(items)
    page[shape.items] = items[offset:offset + count]
    if level >= 1:
        shape.strip_evidence(page)
    if level >= 2:
        shape.strip_descriptions(page)
    cut = offset > 0 or offset + count < total
    if cut:
        shape.prune(page)
    dropped = list(_LEVELS[:level])
    if cut:
        dropped.append("items")
    budget: Payload = {
        "dropped": dropped,
        "kept": count,
        "offset": offset,
        "total": total,
    }
    if budget_tokens is not None:
        budget["tokens"] = budget_tokens
    page["budget"] = budget
    if dropped:
        page["truncated"] = True
        page["truncated_reason"] = "budget"
    if offset + count < total:
        following = page.get("next")
        page["next"] = {
            **(following if isinstance(following, dict) else {}),
            "cursor": encode_cursor(offset + count, revision),
        }
    budget["estimated"] = 0
    budget["estimated"] = estimate_tokens(page)
    # The estimate is part of the page; one more pass covers a change in its digit count.
    budget["estimated"] = estimate_tokens(page)
    return dict(sorted(page.items()))


def _revision(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(_minified(payload).encode()).hexdigest()[:16]


def _minified(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
