"""Small typed accessors and diagnostics shared by the semantic-format readers.

Each reader raises its own error code (``invalid_cube``, ``invalid_lookml``, ...) so a failure
names the format that rejected the input."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import quote

from tarel.semantics.errors import SemanticFailure
from tarel.semantics.model import SemanticDiagnostic, SemanticModel
from tarel.semantics.source import SemanticSourceBundle, SemanticSourceFile
from tarel.semantics.structured import load_structured_mapping


@dataclass(frozen=True, slots=True)
class ParsedSemantics:
    """What a reader found, before dependency resolution and graph binding."""

    format_version: str
    models: tuple[SemanticModel, ...]


def target_id(kind: str, name: str) -> str:
    return f"{kind}:{quote(name, safe='')}"


class Strict:
    """Typed access to parsed mappings; every violation raises ``code``."""

    def __init__(self, code: str, label: str) -> None:
        self.code = code
        self.label = label

    def fail(self, message: str) -> NoReturn:
        raise SemanticFailure(self.code, f"{self.label} {message}")

    def string(self, data: dict[str, Any], key: str, reference: str) -> str:
        return self.text(data.get(key), f"{reference}/{key}")

    def text(self, value: object, reference: str) -> str:
        if isinstance(value, int | float) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str) or not value.strip():
            self.fail(f"value must be a non-empty string: {reference}")
        return value.strip()

    def optional_string(self, value: object, reference: str) -> str | None:
        if value is None:
            return None
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            value = "\n".join(value)
        if not isinstance(value, str):
            self.fail(f"value must be a string: {reference}")
        return value.strip() or None

    def object_list(self, value: object, reference: str) -> tuple[dict[str, Any], ...]:
        if value is None:
            return ()
        if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
            self.fail(f"value must be an array of objects: {reference}")
        return tuple(value)

    def string_list(self, value: object, reference: str) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or any(
            not isinstance(item, str | int) or isinstance(item, bool) for item in value
        ):
            self.fail(f"value must be an array of strings: {reference}")
        result = tuple(str(item).strip() for item in value)
        if any(not item for item in result):
            self.fail(f"strings must not be empty: {reference}")
        return tuple(dict.fromkeys(result))

    def mapping(self, value: object, reference: str) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
            self.fail(f"value must be an object: {reference}")
        return value

    def optional_bool(self, value: object, reference: str) -> bool | None:
        if value is None:
            return None
        if isinstance(value, str) and value.casefold() in {"yes", "no", "true", "false"}:
            return value.casefold() in {"yes", "true"}
        if not isinstance(value, bool):
            self.fail(f"value must be a boolean: {reference}")
        return value

    def unique_names(self, items: tuple[dict[str, Any], ...], key: str, reference: str) -> None:
        names = [self.string(item, key, f"{reference}/{index}") for index, item in enumerate(items)]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            self.fail(f"names must be unique at {reference}: {', '.join(duplicates)}")


def unknown_keys(
    value: dict[str, Any],
    supported: set[str] | frozenset[str],
    reference: str,
    diagnostics: list[SemanticDiagnostic],
    label: str,
) -> None:
    for key in sorted(set(value) - supported):
        diagnostics.append(
            SemanticDiagnostic(
                level="warning",
                code="preserved_unknown_construct",
                message=f"Unsupported {label} key remains in the source snapshot: {key}",
                source_reference=f"{reference.rstrip('/')}/{key}",
            )
        )


def preserved(
    reference: str,
    message: str,
    diagnostics: list[SemanticDiagnostic],
    *,
    level: str = "info",
    code: str = "preserved_construct",
) -> None:
    diagnostics.append(
        SemanticDiagnostic(level=level, code=code, message=message, source_reference=reference)
    )


def diagnostic(
    diagnostics: list[SemanticDiagnostic],
    level: str,
    code: str,
    message: str,
    reference: str,
) -> None:
    diagnostics.append(
        SemanticDiagnostic(level=level, code=code, message=message, source_reference=reference)
    )


def load_bundle_files(
    source: SemanticSourceBundle,
    *,
    error_code: str,
    label: str,
    diagnostics: list[SemanticDiagnostic],
) -> list[tuple[dict[str, Any], SemanticSourceFile]]:
    """Parse every file of a bundle; an unreadable file becomes an error diagnostic.

    The import is then incomplete, but the readable files still show what the bundle declares
    instead of one broken file hiding the rest."""
    loaded: list[tuple[dict[str, Any], SemanticSourceFile]] = []
    for item in source.files:
        try:
            root = load_structured_mapping(
                item.content, error_code=error_code, label=f"{label} {item.path}",
            )
        except SemanticFailure as exc:
            if exc.code == "semantic_yaml_unavailable":
                raise
            diagnostics.append(
                SemanticDiagnostic(
                    level="error",
                    code="source_file_unreadable",
                    message=str(exc),
                    source_reference=item.path,
                )
            )
            continue
        loaded.append((root, item))
    return loaded
