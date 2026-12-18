"""Descriptive aggregation vocabulary shared by every metric description in TAREL.

The values describe how an existing measure may be aggregated; TAREL never evaluates them. They
carry no graph references, so pinned scoped metrics and imported semantic-layer metrics can use
the same record before either is bound to a field.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NoReturn

from tarel.errors import TarelError

AGGREGATIONS = (
    "SUM",
    "AVG",
    "COUNT",
    "COUNT_DISTINCT",
    "MIN",
    "MAX",
    "LAST_NON_EMPTY",
    "FIRST_NON_EMPTY",
    "RATIO",
    "WEIGHTED_AVG",
    "NONE",
)
ADDITIVITY = ("additive", "semi_additive", "non_additive")
_FIELDS = frozenset(
    {
        "default_aggregation",
        "additivity",
        "time_aggregation",
        "unit",
        "ratio_hint",
        "sign_convention",
    }
)


class MetricSemanticsFailure(TarelError):
    """Raised when an aggregation description is not valid."""


@dataclass(frozen=True, slots=True)
class AggregationRule:
    """How a measure may be aggregated; ``ratio_hint`` is text for the SQL author, never parsed."""

    default_aggregation: str
    additivity: str
    time_aggregation: str | None = None
    unit: str | None = None
    ratio_hint: str | None = None
    sign_convention: str | None = None

    def __post_init__(self) -> None:
        if self.default_aggregation not in AGGREGATIONS:
            _invalid(f"Unknown aggregation: {self.default_aggregation!r}.")
        if self.additivity not in ADDITIVITY:
            _invalid(f"Unknown additivity: {self.additivity!r}.")
        if self.additivity == "semi_additive":
            if self.time_aggregation is None:
                _invalid("A semi-additive metric requires a time aggregation.")
        elif self.time_aggregation is not None:
            _invalid("Only a semi-additive metric has a separate time aggregation.")
        if self.time_aggregation is not None and self.time_aggregation not in AGGREGATIONS:
            _invalid(f"Unknown time aggregation: {self.time_aggregation!r}.")
        _optional_text(self.unit, 32, "unit")
        _optional_text(self.ratio_hint, 500, "ratio_hint")
        _optional_text(self.sign_convention, 200, "sign_convention")

    def to_dict(self) -> dict[str, object]:
        return {
            "default_aggregation": self.default_aggregation,
            "additivity": self.additivity,
            "time_aggregation": self.time_aggregation,
            "unit": self.unit,
            "ratio_hint": self.ratio_hint,
            "sign_convention": self.sign_convention,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AggregationRule:
        if not isinstance(data, dict) or not {"default_aggregation", "additivity"} <= data.keys():
            _invalid("An aggregation rule requires default_aggregation and additivity.")
        unknown = set(data) - _FIELDS
        if unknown:
            _invalid(f"Unsupported aggregation fields: {', '.join(sorted(unknown))}.")
        return cls(
            default_aggregation=data["default_aggregation"],
            additivity=data["additivity"],
            time_aggregation=data.get("time_aggregation"),
            unit=data.get("unit"),
            ratio_hint=data.get("ratio_hint"),
            sign_convention=data.get("sign_convention"),
        )


def _optional_text(value: object, maximum: int, name: str) -> None:
    if value is None:
        return
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 for character in value)
    ):
        _invalid(f"{name} must be nonempty single-line text of at most {maximum} characters.")


def _invalid(message: str) -> NoReturn:
    raise MetricSemanticsFailure("invalid_metric_semantics", message)
