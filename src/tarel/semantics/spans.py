"""Character spans of mappings, sequences and scalars in YAML, JSON and CSV sources.

Writeback replaces or inserts single values in place. Everything outside the touched spans keeps
its exact text: comments, key order, quoting, indentation and line endings.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from itertools import pairwise
from typing import Any, NoReturn

from tarel.semantics.errors import SemanticFailure


@dataclass(frozen=True, slots=True)
class Span:
    kind: str
    start: int
    end: int
    flow: bool = False
    entries: tuple[tuple[str, Span, Span], ...] = ()
    items: tuple[Span, ...] = ()

    def value_of(self, key: str) -> Span | None:
        """The value written under ``key`` here; ``ALIAS`` when it is a YAML alias, whose span
        belongs to the anchor elsewhere and must never be patched from this place."""
        for name, key_span, value in self.entries:
            if name == key:
                return value if self._owns(value, after=key_span.end) else ALIAS
        return None

    def child(self, segment: str) -> Span | None:
        if self.kind == "mapping":
            value = self.value_of(segment)
            return None if value is ALIAS else value
        if self.kind == "sequence" and segment.isdigit() and int(segment) < len(self.items):
            item = self.items[int(segment)]
            return item if self._owns(item, after=self.start) else None
        return None

    @staticmethod
    def _owns(child: Span, *, after: int) -> bool:
        # An alias resolves to its anchor, which YAML requires to appear earlier in the text.
        return child.start >= after


ALIAS = Span("alias", -1, -1)


@dataclass(frozen=True, slots=True)
class TextEdit:
    start: int
    end: int
    text: str


def parse_spans(text: str, *, json_source: bool) -> Span:
    if json_source:
        return _JsonSpans(text).document()
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - depends on the installed extra
        raise SemanticFailure(
            "semantic_yaml_unavailable",
            "YAML writeback requires the semantic extra.",
            hint="Install with `pip install 'tarel[semantic]'`.",
        ) from exc
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError as exc:
        raise SemanticFailure(
            "semantic_writeback_unparsable",
            f"Source file cannot be parsed for writeback: {exc}",
        ) from exc
    if node is None:
        raise SemanticFailure("semantic_writeback_unparsable", "Source file is empty.")
    return _yaml_span(node)


def resolve_pointer(root: Span, pointer: str) -> Span | None:
    node: Span | None = root
    for segment in (item for item in pointer.split("/") if item):
        if node is None:
            return None
        node = node.child(segment.replace("~1", "/").replace("~0", "~"))
    return node


def replace_value(text: str, span: Span, rendered: str) -> TextEdit:
    """Replace a scalar or collection value; trailing line breaks of block values stay."""
    end = span.end
    while end > span.start and text[end - 1] in " \t\r\n":
        end -= 1
    return TextEdit(span.start, end, rendered)


@dataclass(frozen=True, slots=True)
class Insertion:
    """Where a new ``key: value`` pair goes and the text around it."""

    position: int
    column: int
    flow: bool
    before: str
    after: str
    newline: str


def insertion_point(text: str, mapping: Span, *, json_style: bool) -> Insertion | None:
    """After the mapping's ``name`` entry (or its first scalar entry), in the mapping's style."""
    if not mapping.entries:
        return None
    newline = "\r\n" if "\r\n" in text else "\n"
    anchor = next(
        (entry for entry in mapping.entries if entry[0] == "name" and entry[2].kind == "scalar"),
        None,
    ) or next((entry for entry in mapping.entries if entry[2].kind == "scalar"), None)
    first_key = mapping.entries[0][1]
    column = first_key.start - (text.rfind("\n", 0, first_key.start) + 1)
    if mapping.flow or json_style:
        if anchor is None:
            return None
        multiline = "\n" in text[mapping.start : first_key.start]
        separator = "," + newline + " " * column if multiline else ", "
        return Insertion(anchor[2].end, column, True, separator, "", newline)
    if anchor is not None:
        line_end = text.find("\n", anchor[2].end)
        position = len(text) if line_end < 0 else line_end
        if line_end > 0 and text[line_end - 1] == "\r":
            position = line_end - 1
        return Insertion(position, column, False, newline + " " * column, "", newline)
    line_start = text.rfind("\n", 0, first_key.start) + 1
    if text[line_start : first_key.start].strip():
        return None
    return Insertion(line_start, column, False, " " * column, newline, newline)


def line_column(text: str, index: int) -> int:
    return index - (text.rfind("\n", 0, index) + 1)


def apply_edits(text: str, edits: list[TextEdit]) -> str:
    ordered = sorted(edits, key=lambda item: (item.start, item.end))
    for earlier, later in pairwise(ordered):
        if later.start < earlier.end:
            raise SemanticFailure(
                "semantic_writeback_overlap",
                "Two writeback changes touch the same source span.",
            )
    for edit in reversed(ordered):
        text = text[: edit.start] + edit.text + text[edit.end :]
    return text


_PLAIN = re.compile(r"[A-Za-z0-9(][^\n#:]*")
_YAML_WORDS = frozenset({"null", "true", "false", "yes", "no", "on", "off", "~"})


def render_yaml_string(value: str) -> str:
    if (
        _PLAIN.fullmatch(value)
        and value == value.strip()
        and value.casefold() not in _YAML_WORDS
        and not re.fullmatch(r"[-+0-9.eE_:]+", value)
    ):
        return value
    return json.dumps(value, ensure_ascii=False)


def render_yaml_list(values: tuple[str, ...]) -> str:
    return (
        "["
        + ", ".join(
            item
            if render_yaml_string(item) == item and "," not in item and "]" not in item
            else json.dumps(item, ensure_ascii=False)
            for item in values
        )
        + "]"
    )


def csv_row_spans(text: str, *, delimiter: str) -> list[tuple[int, int, list[str]]]:
    """``(start, end, cells)`` of every data row; quoted line breaks stay inside one row."""
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows: list[tuple[int, int, list[str]]] = []
    previous = 0
    for cells in reader:
        rows.append((offsets[previous], offsets[reader.line_num], cells))
        previous = reader.line_num
    return rows[1:]


def csv_header(text: str, *, delimiter: str) -> list[str]:
    return next(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter), [])


def render_csv_row(cells: list[str], *, delimiter: str, line_ending: str) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, delimiter=delimiter, lineterminator=line_ending).writerow(cells)
    return buffer.getvalue()


def _yaml_span(node: Any) -> Span:
    import yaml

    if isinstance(node, yaml.MappingNode):
        return Span(
            "mapping",
            node.start_mark.index,
            node.end_mark.index,
            flow=bool(node.flow_style),
            entries=tuple(
                (str(key.value), _yaml_span(key), _yaml_span(value)) for key, value in node.value
            ),
        )
    if isinstance(node, yaml.SequenceNode):
        return Span(
            "sequence",
            node.start_mark.index,
            node.end_mark.index,
            flow=bool(node.flow_style),
            items=tuple(_yaml_span(item) for item in node.value),
        )
    return Span("scalar", node.start_mark.index, node.end_mark.index)


class _JsonSpans:
    _STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')
    _LITERAL = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?|true|false|null")

    def __init__(self, text: str) -> None:
        self.text = text
        self.index = 1 if text.startswith("\ufeff") else 0

    def document(self) -> Span:
        span = self.value()
        self.space()
        if self.index != len(self.text):
            self.fail("Trailing content after the JSON document.")
        return span

    def value(self) -> Span:
        self.space()
        if self.index >= len(self.text):
            self.fail("Unexpected end of JSON.")
        char = self.text[self.index]
        if char == "{":
            return self.mapping()
        if char == "[":
            return self.sequence()
        pattern = self._STRING if char == '"' else self._LITERAL
        match = pattern.match(self.text, self.index)
        if match is None:
            self.fail("Invalid JSON value.")
        self.index = match.end()
        return Span("scalar", match.start(), match.end())

    def mapping(self) -> Span:
        start = self.index
        self.index += 1
        entries: list[tuple[str, Span, Span]] = []
        self.space()
        if self.peek() == "}":
            self.index += 1
            return Span("mapping", start, self.index, flow=True)
        while True:
            self.space()
            match = self._STRING.match(self.text, self.index)
            if match is None:
                self.fail("JSON object keys must be strings.")
            key = Span("scalar", match.start(), match.end())
            self.index = match.end()
            self.space()
            self.expect(":")
            entries.append((json.loads(match.group()), key, self.value()))
            self.space()
            if self.peek() == ",":
                self.index += 1
                continue
            self.expect("}")
            return Span("mapping", start, self.index, flow=True, entries=tuple(entries))

    def sequence(self) -> Span:
        start = self.index
        self.index += 1
        items: list[Span] = []
        self.space()
        if self.peek() == "]":
            self.index += 1
            return Span("sequence", start, self.index, flow=True)
        while True:
            items.append(self.value())
            self.space()
            if self.peek() == ",":
                self.index += 1
                continue
            self.expect("]")
            return Span("sequence", start, self.index, flow=True, items=tuple(items))

    def space(self) -> None:
        while self.index < len(self.text) and self.text[self.index] in " \t\r\n":
            self.index += 1

    def peek(self) -> str:
        return self.text[self.index] if self.index < len(self.text) else ""

    def expect(self, char: str) -> None:
        if self.peek() != char:
            self.fail(f"Expected {char!r} in JSON.")
        self.index += 1

    def fail(self, message: str) -> NoReturn:
        raise SemanticFailure(
            "semantic_writeback_unparsable",
            f"{message} (offset {self.index})",
        )
