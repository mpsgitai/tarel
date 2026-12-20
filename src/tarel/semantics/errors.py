"""The failure type every semantic-import operation raises."""

from __future__ import annotations

from tarel.errors import TarelError


class SemanticFailure(TarelError):
    """Raised when a semantic operation is rejected."""
