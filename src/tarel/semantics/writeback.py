"""Turn active documentation overlays into reviewable patches of the semantic source files.

Writeback touches documentation only (``description``, and ``synonyms`` where the format has
them) and only in formats whose registry entry names the field. Every patch is verified in
memory before it is proposed: the patched files are read again with the same reader, the
patched targets must carry the overlay values, every other target must keep its documentation,
and the definition fingerprint must not move. Anything TAREL cannot locate or write is listed as
skipped with a reason; nothing is dropped silently.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from tarel.semantics.contracts import SemanticImportDocument, SemanticSourceEdit
from tarel.semantics.declarative import Mapping, load_mapping
from tarel.semantics.dependencies import resolve_model_dependencies
from tarel.semantics.errors import SemanticFailure
from tarel.semantics.fingerprints import canonical_sha256, definition_sha256
from tarel.semantics.model import SemanticDiagnostic, SemanticTarget, model_targets
from tarel.semantics.readers import semantic_format
from tarel.semantics.source import SemanticSourceBundle, SemanticSourceFile
from tarel.semantics.spans import (
    ALIAS,
    Insertion,
    Span,
    TextEdit,
    apply_edits,
    csv_header,
    csv_row_spans,
    insertion_point,
    line_column,
    parse_spans,
    render_csv_row,
    render_yaml_list,
    render_yaml_string,
    replace_value,
    resolve_pointer,
)

WRITEBACK_CONTRACT_VERSION = "tarel.semantic_writeback.v0.1"

# Target kinds whose source objects document themselves with ``description`` per format.
_DESCRIBED = {
    "apache-ossie": {"model", "dataset", "field", "metric"},
    "cube": {"dataset", "field", "metric"},
    "declarative": {"metric"},
    "metricflow": {"dataset", "field", "metric"},
    "model-bim": {"dataset", "field", "metric"},
    "sml": {"model", "dataset", "metric"},
    "snowflake": {"model", "dataset", "field", "metric"},
}
_SYNONYMS = {
    "apache-ossie": ({"dataset", "field", "metric", "relationship"}, ("ai_context", "synonyms")),
    "declarative": ({"metric"}, ()),
    "snowflake": ({"dataset", "field", "metric"}, ("synonyms",)),
}


@dataclass(frozen=True, slots=True)
class WritebackChange:
    target_id: str
    kind: str
    field: str
    file: str
    line: int
    before: object
    after: object

    def to_dict(self) -> dict[str, object]:
        return {
            "after": _json(self.after),
            "before": _json(self.before),
            "field": self.field,
            "file": self.file,
            "kind": self.kind,
            "line": self.line,
            "target_id": self.target_id,
        }


@dataclass(frozen=True, slots=True)
class WritebackSkip:
    target_id: str
    field: str
    reason: str
    message: str

    def to_dict(self) -> dict[str, object]:
        return {
            "field": self.field,
            "message": self.message,
            "reason": self.reason,
            "target_id": self.target_id,
        }


@dataclass(frozen=True, slots=True)
class WritebackFile:
    path: str
    sha256_before: str
    sha256_after: str
    diff: str

    def to_dict(self) -> dict[str, object]:
        return {
            "diff": self.diff,
            "path": self.path,
            "sha256_after": self.sha256_after,
            "sha256_before": self.sha256_before,
        }


@dataclass(frozen=True, slots=True)
class WritebackProposal:
    proposal_id: str
    import_name: str
    import_revision: str
    format_name: str
    origin: str | None
    files: tuple[WritebackFile, ...]
    changes: tuple[WritebackChange, ...]
    skipped: tuple[WritebackSkip, ...]
    patched: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "changes": [item.to_dict() for item in self.changes],
            "contract_version": WRITEBACK_CONTRACT_VERSION,
            "files": [item.to_dict() for item in self.files],
            "format_name": self.format_name,
            "import_name": self.import_name,
            "import_revision": self.import_revision,
            "origin": self.origin,
            "proposal_id": self.proposal_id,
            "skipped": [item.to_dict() for item in self.skipped],
        }


def snapshot_files(document: SemanticImportDocument) -> dict[str, str]:
    """The source files exactly as the import read them, keyed by bundle path.

    A one-file snapshot stores no path. For a file origin it is the file name; for a directory
    origin it is the one file the source references cite."""
    snapshot = document.snapshot
    if snapshot.media_type == "application/vnd.tarel.semantic-source-bundle+json":
        payload = json.loads(snapshot.content)
        return {str(item["path"]): str(item["content"]) for item in payload["files"]}
    if document.origin is None:
        raise SemanticFailure(
            "semantic_origin_unknown",
            f"Semantic import {document.name} has no recorded origin.",
        )
    if document.origin.kind == "file":
        return {PurePosixPath(document.origin.path).name: snapshot.content}
    cited = {
        reference.split("#", 1)[0]
        for _kind, target in model_targets(document.models)
        for reference in (target.source_reference,)
        if reference and not reference.startswith("/")
    }
    if len(cited) != 1:
        raise SemanticFailure(
            "semantic_origin_unknown",
            f"Semantic import {document.name} does not name its single source file.",
        )
    return {cited.pop(): snapshot.content}


def origin_file(document: SemanticImportDocument, path: str) -> Path:
    if document.origin is None:
        raise SemanticFailure(
            "semantic_origin_unknown",
            f"Semantic import {document.name} has no recorded origin.",
        )
    origin = Path(document.origin.path)
    return origin.parent / path if document.origin.kind == "file" else origin / path


def build_proposal(document: SemanticImportDocument) -> WritebackProposal:
    files = snapshot_files(document)
    selected = semantic_format(document.format_name)
    targets = {target.id: (kind, target) for kind, target in model_targets(document.models)}
    edits: dict[str, list[TextEdit]] = {}
    changes: list[WritebackChange] = []
    skipped: list[WritebackSkip] = []
    writer = _Writer(document, files)
    for edit in document.edits:
        for field in edit.fields:
            skip = _precheck(edit, field, selected.writeback, targets)
            if skip is not None:
                skipped.append(skip)
                continue
            kind, target = targets[edit.target_id]
            located = writer.locate(kind, target, field, edit.value(field))
            if isinstance(located, WritebackSkip):
                skipped.append(located)
                continue
            path, text_edit = located
            edits.setdefault(path, []).append(text_edit)
            changes.append(
                WritebackChange(
                    target_id=target.id,
                    kind=kind,
                    field=field,
                    file=path,
                    line=files[path].count("\n", 0, text_edit.start) + 1,
                    before=target.description if field == "description" else target.synonyms,
                    after=edit.value(field),
                )
            )
    if document.format_name == "declarative":
        edits = {path: _last_per_row(items) for path, items in edits.items()}
    patched = {path: apply_edits(files[path], items) for path, items in sorted(edits.items())}
    written = tuple(
        WritebackFile(
            path=path,
            sha256_before=_sha256(files[path]),
            sha256_after=_sha256(content),
            diff=_unified_diff(path, files[path], content),
        )
        for path, content in patched.items()
    )
    if changes:
        verify_patch(document, {**files, **patched}, tuple(changes))
    return WritebackProposal(
        proposal_id=canonical_sha256(
            {
                "files": [[item.path, item.sha256_before, item.sha256_after] for item in written],
                "import_revision": document.revision,
            }
        )[:16],
        import_name=document.name,
        import_revision=document.revision,
        format_name=document.format_name,
        origin=document.origin.path if document.origin else None,
        files=written,
        changes=tuple(changes),
        skipped=tuple(skipped),
        patched=tuple(patched.items()),
    )


def verify_patch(
    document: SemanticImportDocument,
    files: dict[str, str],
    changes: tuple[WritebackChange, ...],
) -> None:
    """Read the patched files again and fail unless only the proposed documentation moved."""
    selected = semantic_format(document.format_name)
    original = snapshot_files(document)
    bundle = SemanticSourceBundle(
        files=tuple(SemanticSourceFile(path, files[path]) for path in original)
    )
    diagnostics: list[SemanticDiagnostic] = []
    try:
        parsed = selected.read(document.name, bundle, diagnostics)
    except SemanticFailure as exc:
        raise SemanticFailure(
            "semantic_writeback_unverified",
            f"The patched source no longer parses, so nothing was proposed: {exc}",
        ) from exc
    models = tuple(resolve_model_dependencies(model) for model in parsed.models)
    problems: list[str] = []
    if definition_sha256(models) != definition_sha256(document.models):
        problems.append("the definition fingerprint changed")
    expected = {
        target.id: (target.description, target.synonyms)
        for _kind, target in model_targets(document.models)
    }
    for change in changes:
        description, synonyms = expected[change.target_id]
        if change.field == "description":
            description = change.after if isinstance(change.after, str) else None
        else:
            synonyms = change.after if isinstance(change.after, tuple) else synonyms
        expected[change.target_id] = (description, synonyms)
    found = {
        target.id: (target.description, target.synonyms) for _kind, target in model_targets(models)
    }
    for target_id, values in expected.items():
        if found.get(target_id) != values:
            problems.append(f"{target_id} does not read back as expected")
    if problems:
        raise SemanticFailure(
            "semantic_writeback_unverified",
            "The patched source does not read back as proposed: " + "; ".join(problems[:5]),
            details={"problems": problems},
        )


def write_source_files(document: SemanticImportDocument, contents: dict[str, str]) -> None:
    """Replace each file atomically with exact bytes, keeping its permissions."""
    for path, content in contents.items():
        target = origin_file(document, path)
        descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=".tarel-writeback-")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content.encode("utf-8"))
            if target.exists():
                temporary.chmod(target.stat().st_mode & 0o7777)
            temporary.replace(target)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def file_sha256(document: SemanticImportDocument, path: str) -> str | None:
    target = origin_file(document, path)
    try:
        return hashlib.sha256(target.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def _precheck(
    edit: SemanticSourceEdit,
    field: str,
    writable: tuple[str, ...],
    targets: dict[str, tuple[str, SemanticTarget]],
) -> WritebackSkip | None:
    def skip(reason: str, message: str) -> WritebackSkip:
        return WritebackSkip(edit.target_id, field, reason, message)

    if edit.status == "orphaned":
        return skip("overlay_orphaned", "The target no longer exists in the source.")
    if edit.status == "conflict":
        return skip(
            "overlay_conflict",
            "Source and overlay both changed; resolve with `semantic edit` or `--clear` first.",
        )
    if field not in writable:
        return skip("field_not_writable", "This format does not support writing this field.")
    if edit.target_id not in targets:
        return skip("target_not_found", "The target is not in the current import.")
    value = edit.value(field)
    if value is None or value == ():
        return skip("clear_not_supported", "Writeback never deletes source documentation.")
    return None


class _Writer:
    def __init__(self, document: SemanticImportDocument, files: dict[str, str]) -> None:
        self.document = document
        self.files = files
        self.format_name = document.format_name
        self.spans: dict[str, Span] = {}
        # Cells already rewritten per CSV row, so a second field of the same row adds to them.
        self.rows: dict[tuple[str, int], list[str]] = {}
        self.mapping: Mapping | None = None
        if self.format_name == "declarative":
            self.mapping = load_mapping(
                SemanticSourceBundle(
                    files=tuple(SemanticSourceFile(path, text) for path, text in files.items())
                )
            )

    def locate(
        self,
        kind: str,
        target: SemanticTarget,
        field: str,
        value: object,
    ) -> tuple[str, TextEdit] | WritebackSkip:
        def skip(reason: str, message: str) -> WritebackSkip:
            return WritebackSkip(target.id, field, reason, message)

        if field == "description" and kind not in _DESCRIBED.get(self.format_name, set()):
            return skip("kind_not_writable", f"{self.format_name} {kind}s carry no description.")
        if field == "synonyms" and kind not in _SYNONYMS.get(self.format_name, (set(), ()))[0]:
            return skip("kind_not_writable", f"{self.format_name} {kind}s carry no synonyms.")
        path, pointer = self._split(target.source_reference)
        if path is None:
            return skip("target_not_located", "The source reference names no single file.")
        if self.format_name == "declarative":
            return self._csv(target, field, value, path, pointer) or skip(
                "target_not_located", "The glossary row could not be located."
            )
        text = self.files[path]
        json_source = path.casefold().endswith((".json", ".bim"))
        if path not in self.spans:
            self.spans[path] = parse_spans(text, json_source=json_source)
        node = resolve_pointer(self.spans[path], pointer)
        if node is None or node.kind != "mapping":
            return skip("target_not_located", f"No mapping at {target.source_reference}.")
        if text.startswith("&", node.start):
            return skip("anchor_not_writable", "The object is a YAML anchor shared by aliases.")
        keys = ("description",) if field == "description" else _SYNONYMS[self.format_name][1]
        for depth, key in enumerate(keys):
            child = node.value_of(key)
            if child is ALIAS:
                return skip("alias_not_writable", f"{key} is a YAML alias of a shared anchor.")
            if child is None:
                point = insertion_point(text, node, json_style=json_source)
                if point is None:
                    return skip("target_not_located", "No safe insertion point in the mapping.")
                pair = _pair(keys[depth:], value, point, json_source=json_source)
                return path, TextEdit(
                    point.position, point.position, point.before + pair + point.after
                )
            if depth == len(keys) - 1:
                if child.kind == "mapping":
                    return skip("target_not_located", f"{key} is not a value in the source.")
                rendered = _value_text(text, child, value, json_source=json_source)
                if text.startswith("&", child.start):
                    return skip("anchor_not_writable", f"{key} is a YAML anchor shared by aliases.")
                return path, replace_value(text, child, rendered)
            if child.kind != "mapping":
                return skip("synonyms_not_writable", f"{key} is free text in this source.")
            node = child
        return skip("target_not_located", "No documentation key path for this format.")

    def _split(self, reference: str) -> tuple[str | None, str]:
        if "#" in reference:
            path, pointer = reference.split("#", 1)
            return (path if path in self.files else None), pointer
        if reference.startswith("/"):
            return (next(iter(self.files)) if len(self.files) == 1 else None), reference
        return (reference if reference in self.files else None), ""

    def _csv(
        self,
        target: SemanticTarget,
        field: str,
        value: object,
        path: str,
        pointer: str,
    ) -> tuple[str, TextEdit] | WritebackSkip | None:
        mapping = self.mapping
        if mapping is None or mapping.input.kind != "csv" or path != mapping.input.path:
            return None
        if field not in mapping.write_allow:
            return WritebackSkip(
                target.id, field, "field_not_allowed", "The mapping's write.allow excludes it."
            )
        column = mapping.attributes.get(field)
        segments = [item for item in pointer.split("/") if item]
        if column is None or len(segments) != 2 or not segments[1].isdigit():
            return None
        text = self.files[path]
        content = text[1:] if text.startswith("\ufeff") else text
        offset = len(text) - len(content)
        rows = csv_row_spans(content, delimiter=mapping.input.delimiter)
        header = csv_header(content, delimiter=mapping.input.delimiter)
        index = int(segments[1])
        if index >= len(rows) or column not in header:
            return None
        start, end, cells = rows[index]
        position = header.index(column)
        cells = self.rows.setdefault(
            (path, index), [*cells, *[""] * (len(header) - len(cells))]
        )
        cells[position] = (
            value if isinstance(value, str) else mapping.synonym_separator.join(_strings(value))
        )
        line = content[start:end]
        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        rendered = render_csv_row(cells, delimiter=mapping.input.delimiter, line_ending=ending)
        return path, TextEdit(start + offset, end + offset, rendered)


def _last_per_row(items: list[TextEdit]) -> list[TextEdit]:
    """A CSV row edited for two fields yields two replacements of the same row; the later one
    already carries both cells. Distinct overlapping spans still fail in ``apply_edits``."""
    latest: dict[tuple[int, int], TextEdit] = {}
    for item in items:
        latest[(item.start, item.end)] = item
    return list(latest.values())


def _pair(keys: tuple[str, ...], value: object, point: Insertion, *, json_source: bool) -> str:
    """``key: value`` for a missing key path, in the style of the surrounding mapping."""
    if point.flow or json_source:
        rendered = json.dumps(_json(value), ensure_ascii=False)
        for outer in reversed(keys[1:]):
            rendered = "{" + json.dumps(outer) + ": " + rendered + "}"
        return json.dumps(keys[0]) + ": " + rendered
    lines: list[str] = []
    indent = point.column
    for depth, key in enumerate(keys):
        prefix = "" if depth == 0 else " " * indent
        if depth < len(keys) - 1:
            lines.append(f"{prefix}{key}:")
            indent += 2
        elif isinstance(value, str):
            lines.append(f"{prefix}{key}: {render_yaml_string(value)}")
        else:
            lines.append(f"{prefix}{key}:")
            lines.extend(
                f"{' ' * (indent + 2)}- {render_yaml_string(item)}" for item in _strings(value)
            )
    return point.newline.join(lines)


def _value_text(text: str, span: Span, value: object, *, json_source: bool) -> str:
    """A replacement value; a block sequence stays a block sequence at its own indentation."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False) if json_source else render_yaml_string(value)
    items = _strings(value)
    if json_source:
        return json.dumps(list(items), ensure_ascii=False)
    if span.kind != "sequence" or span.flow:
        return render_yaml_list(items)
    newline = "\r\n" if "\r\n" in text else "\n"
    indent = newline + " " * line_column(text, span.start)
    return indent.join(f"- {render_yaml_string(item)}" for item in items)


def _unified_diff(path: str, before: str, after: str) -> str:
    """A unified diff without difflib's popular-line heuristic, which hides unchanged lines
    such as repeated ``ai_context:`` keys as changes."""
    old = before.splitlines(keepends=True)
    new = after.splitlines(keepends=True)
    lines = [f"--- a/{path}\n", f"+++ b/{path}\n"]
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for group in matcher.get_grouped_opcodes(3):
        first, last = group[0], group[-1]
        lines.append(f"@@ -{_range(first[1], last[2])} +{_range(first[3], last[4])} @@\n")
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines.extend(" " + line for line in old[i1:i2])
                continue
            lines.extend("-" + line for line in old[i1:i2])
            lines.extend("+" + line for line in new[j1:j2])
    return "".join(line if line.endswith("\n") else line + "\n" for line in lines)


def _range(start: int, stop: int) -> str:
    length = stop - start
    beginning = start + 1 if length else start
    return str(beginning) if length == 1 else f"{beginning},{length}"


def _strings(value: object) -> tuple[str, ...]:
    return tuple(str(item) for item in value) if isinstance(value, tuple | list) else ()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json(value: object) -> object:
    return list(value) if isinstance(value, tuple) else value
