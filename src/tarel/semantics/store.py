"""Atomic local persistence for semantic source snapshots and mappings."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Protocol

from tarel.atomic import write_atomic
from tarel.semantics.contracts import (
    SemanticFailure,
    SemanticImportDocument,
    SourceSnapshot,
    validate_semantic_import,
)

# Bridge runs span several imports; they live beside the imports under a name no import can
# take, because import names must start with a letter or digit.
RUNS_SCOPE = "_runs"
_RECORD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class SemanticImportStore(Protocol):
    def save(self, document: SemanticImportDocument) -> Path | str | None: ...

    def load(self, name: str) -> SemanticImportDocument: ...

    def list(self) -> tuple[str, ...]: ...

    def exists(self, name: str) -> bool: ...


class FileSemanticImportStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path.cwd() / ".tarel" / "semantic-imports"

    def save(self, document: SemanticImportDocument) -> Path:
        validate_semantic_import(document)
        path = self.path(document.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            document.to_dict(),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        try:
            write_atomic(path, payload + "\n", prefix=".semantic-import-")
        except OSError as exc:
            raise SemanticFailure(
                "semantic_import_save_failed",
                f"Could not save semantic import: {document.name}",
            ) from exc
        return path

    def load(self, name: str) -> SemanticImportDocument:
        try:
            payload = json.loads(self.path(name).read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SemanticFailure(
                "semantic_import_not_found",
                f"Semantic import not found: {name}",
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise SemanticFailure(
                "invalid_semantic_import",
                f"Could not read semantic import: {name}",
            ) from exc
        if not isinstance(payload, dict):
            raise SemanticFailure(
                "invalid_semantic_import",
                f"Semantic import root must be an object: {name}",
            )
        document = SemanticImportDocument.from_dict(payload)
        if document.name != name:
            raise SemanticFailure(
                "invalid_semantic_import",
                "Stored semantic import name does not match its directory.",
            )
        return document

    def list(self) -> tuple[str, ...]:
        if not self.root.exists():
            return ()
        return tuple(
            sorted(
                path.parent.name
                for path in self.root.glob("*/semantic-import.json")
                if path.is_file()
            )
        )

    def exists(self, name: str) -> bool:
        return self.path(name).is_file()

    def save_record(self, name: str, kind: str, record_id: str, payload: dict[str, object]) -> Path:
        """Persist a writeback proposal (``kind`` ``proposals``) or bridge run (``runs``)."""
        path = self.record_path(name, kind, record_id)
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        try:
            write_atomic(path, text, prefix=f".semantic-{kind}-")
        except OSError as exc:
            raise SemanticFailure(
                "semantic_record_save_failed",
                f"Could not save semantic {kind[:-1]}: {record_id}",
            ) from exc
        return path

    def load_record(self, name: str, kind: str, record_id: str) -> dict[str, object]:
        path = self.record_path(name, kind, record_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise SemanticFailure(
                f"semantic_{kind[:-1]}_not_found",
                f"Semantic {kind[:-1]} not found: {record_id}",
            ) from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise SemanticFailure(
                f"invalid_semantic_{kind[:-1]}",
                f"Could not read semantic {kind[:-1]}: {record_id}",
            ) from exc
        if not isinstance(payload, dict):
            raise SemanticFailure(
                f"invalid_semantic_{kind[:-1]}",
                f"Semantic {kind[:-1]} root must be an object: {record_id}",
            )
        return payload

    def list_records(self, name: str, kind: str) -> tuple[str, ...]:
        directory = self.record_path(name, kind, "probe").parent
        if not directory.is_dir():
            return ()
        return tuple(sorted(item.stem for item in directory.glob("*.json") if item.is_file()))

    def record_path(self, name: str, kind: str, record_id: str) -> Path:
        if kind not in {"proposals", "runs"} or not _RECORD_ID.fullmatch(record_id):
            raise SemanticFailure("invalid_semantic_record", f"Invalid record: {kind}/{record_id}")
        if name == RUNS_SCOPE:
            return self.root / RUNS_SCOPE / f"{record_id}.json"
        return self.path(name).parent / kind / f"{record_id}.json"

    def path(self, name: str) -> Path:
        probe = SemanticImportDocument(
            name=name,
            graph_name="probe",
            format_name="apache-ossie",
            format_version="probe",
            snapshot=_empty_snapshot(),
            models=(),
        )
        validate_semantic_import(probe)
        return self.root / name / "semantic-import.json"


def _empty_snapshot() -> SourceSnapshot:
    return SourceSnapshot.from_content("{}", media_type="application/json")
