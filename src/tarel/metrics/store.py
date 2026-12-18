"""One atomic JSON document of scoped metrics per workspace under ``.tarel/metrics``."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tarel.atomic import write_atomic
from tarel.file_lock import file_lock
from tarel.metrics.contracts import MetricFailure, ScopedMetricDocument

_WORKSPACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class FileScopedMetricStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path.cwd() / ".tarel" / "metrics"

    def path(self, workspace: str) -> Path:
        if not isinstance(workspace, str) or not _WORKSPACE.fullmatch(workspace):
            raise MetricFailure("invalid_metrics_document", "Invalid workspace name.")
        path = self.root / f"{workspace}.json"
        if not path.resolve().is_relative_to(self.root.resolve()):
            raise MetricFailure("invalid_metrics_document", "Metrics path escaped its store.")
        return path

    @contextmanager
    def write_lock(self, workspace: str) -> Iterator[None]:
        """Hold across load, revision check and save so concurrent writers cannot lose edits."""
        path = self.path(workspace)
        try:
            with file_lock(path.with_name(f".{workspace}.lock")):
                yield
        except TimeoutError as exc:
            raise MetricFailure(
                "metrics_busy", "Another process is changing these metrics; retry.",
                retryable=True,
            ) from exc

    def load(self, workspace: str) -> ScopedMetricDocument:
        """The stored document, or an empty one: a workspace without metrics is a valid state."""
        path = self.path(workspace)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ScopedMetricDocument(workspace=workspace)
        except OSError as exc:
            raise MetricFailure("invalid_metrics_document", "Cannot read scoped metrics.") from exc
        try:
            payload = json.loads(raw, object_pairs_hook=_unique_object)
        except ValueError as exc:
            raise MetricFailure("invalid_metrics_document", "Invalid scoped-metric JSON.") from exc
        if not isinstance(payload, dict) or "revision" not in payload:
            raise MetricFailure(
                "invalid_metrics_document", "Stored scoped metrics require a content revision."
            )
        document = ScopedMetricDocument.from_dict(payload)
        if document.workspace != workspace:
            raise MetricFailure("invalid_metrics_document", "Metrics workspace mismatch.")
        return document

    def save(self, document: ScopedMetricDocument) -> Path:
        checked = ScopedMetricDocument.from_dict(document.to_dict())
        path = self.path(checked.workspace)
        payload = json.dumps(checked.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
        try:
            write_atomic(path, payload + "\n", prefix=".metrics-", durable=True)
        except OSError as exc:
            raise MetricFailure("metrics_save_failed", "Cannot save scoped metrics.") from exc
        return path


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field in scoped metrics.")
        result[key] = value
    return result
