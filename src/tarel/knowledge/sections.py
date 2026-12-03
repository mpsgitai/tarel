"""Deterministic Markdown/text section splitting and BM25 selection for knowledge docs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from tarel.retrieval.bm25 import rank_bm25
from tarel.retrieval.contracts import RetrievalDocument

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_PLAIN_CHUNK_TARGET_CHARS = 600


@dataclass(frozen=True, slots=True)
class KnowledgeSection:
    """One deterministic structural section of a Markdown or plain-text document."""

    heading: str
    heading_path: tuple[str, ...]
    line_start: int
    line_end: int
    content: str


@dataclass(frozen=True, slots=True)
class SelectedKnowledgeSection:
    """Traceable metadata for one section selected into a bounded knowledge context."""

    heading: str
    heading_path: tuple[str, ...]
    line_start: int
    line_end: int
    score: float
    characters: int

    def to_dict(self) -> dict[str, object]:
        return {
            "characters": self.characters,
            "heading": self.heading,
            "heading_path": list(self.heading_path),
            "line_end": self.line_end,
            "line_start": self.line_start,
            "score": round(self.score, 6),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SelectedKnowledgeSection:
        raw_path = data.get("heading_path")
        heading_path = (
            tuple(str(item) for item in raw_path) if isinstance(raw_path, list) else ()
        )
        return cls(
            heading=str(data.get("heading") or ""),
            heading_path=heading_path,
            line_start=int(data.get("line_start") or 1),
            line_end=int(data.get("line_end") or 1),
            score=float(data.get("score") or 0.0),
            characters=int(data.get("characters") or 0),
        )


def split_knowledge_sections(content: str) -> tuple[KnowledgeSection, ...]:
    """Split Markdown by headings (ignoring fenced code), or plain text by paragraphs."""
    lines = content.splitlines()
    if not lines:
        return ()

    headings: list[tuple[int, int, str]] = []
    in_fence = False
    for index, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            title = match.group(2).strip()
            if title:
                headings.append((index, level, title))

    if not headings:
        return _split_plain_paragraphs(lines)

    sections: list[KnowledgeSection] = []
    first_heading_idx = headings[0][0]
    if first_heading_idx > 0:
        preamble = "\n".join(lines[:first_heading_idx]).strip()
        if preamble:
            sections.append(
                KnowledgeSection(
                    heading="(intro)",
                    heading_path=(),
                    line_start=1,
                    line_end=first_heading_idx,
                    content=preamble,
                )
            )

    stack: list[tuple[int, str]] = []
    for pos, (start_idx, level, title) in enumerate(headings):
        end_idx = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        path = tuple(item[1] for item in stack)
        body = "\n".join(lines[start_idx:end_idx]).strip()
        if body:
            sections.append(
                KnowledgeSection(
                    heading=title,
                    heading_path=path,
                    line_start=start_idx + 1,
                    line_end=end_idx,
                    content=body,
                )
            )
    return tuple(sections)


def select_knowledge_sections(
    document_id: str,
    content: str,
    *,
    query: str,
    max_characters: int,
) -> tuple[str, tuple[SelectedKnowledgeSection, ...], bool]:
    """Select the highest-ranked sections that fit within ``max_characters``.

    Returns ``(assembled_content, selected_sections, truncated)``.
    If the full document fits within ``max_characters``, returns it unchanged.
    """
    if len(content) <= max_characters:
        return content, (), False

    sections = split_knowledge_sections(content)
    if not sections:
        trimmed = content[:max_characters]
        return trimmed, (), len(trimmed) < len(content)

    retrieval_docs = tuple(
        RetrievalDocument(
            id=f"{document_id}#s{idx}",
            object_id=document_id,
            field_id=None,
            namespace="knowledge",
            label=" > ".join(section.heading_path) or section.heading,
            text=section.content,
        )
        for idx, section in enumerate(sections)
    )
    ranked = rank_bm25(retrieval_docs, query, limit=len(sections)) if query.strip() else ()
    scores_by_idx: dict[int, float] = {}
    ordered_indices: list[int] = []
    for item in ranked:
        idx = int(item.document.id.rsplit("#s", 1)[1])
        scores_by_idx[idx] = item.score
        ordered_indices.append(idx)

    seen = set(ordered_indices)
    for idx in range(len(sections)):
        if idx not in seen:
            ordered_indices.append(idx)

    chosen: list[tuple[int, str, float]] = []
    used = 0
    separator_len = 2  # "\n\n"
    for idx in ordered_indices:
        section = sections[idx]
        score = scores_by_idx.get(idx, 0.0)
        # Once we already have BM25-matching sections, do not dilute with zero-score fillers
        # if they would push out nothing useful — only add zero-score sections if nothing matched.
        if chosen and score == 0.0 and any(item[2] > 0.0 for item in chosen):
            break
        extra = separator_len if chosen else 0
        available = max_characters - used - extra
        if available <= 0:
            break
        if len(section.content) <= available:
            chosen.append((idx, section.content, score))
            used += extra + len(section.content)
        elif not chosen:
            # Even the best section exceeds the budget; keep its leading slice so we never
            # return empty content when budget > 0.
            piece = section.content[:available]
            chosen.append((idx, piece, score))
            used += len(piece)
            break

    # Assemble in original document order for coherent reading.
    chosen.sort(key=lambda item: sections[item[0]].line_start)
    assembled = "\n\n".join(piece for _idx, piece, _score in chosen)
    selected_meta = tuple(
        SelectedKnowledgeSection(
            heading=sections[idx].heading,
            heading_path=sections[idx].heading_path,
            line_start=sections[idx].line_start,
            line_end=sections[idx].line_end,
            score=score,
            characters=len(piece),
        )
        for idx, piece, score in chosen
    )
    truncated = len(assembled) < len(content)
    return assembled, selected_meta, truncated


def _split_plain_paragraphs(lines: list[str]) -> tuple[KnowledgeSection, ...]:
    paragraphs: list[tuple[int, int, str]] = []
    start: int | None = None
    buf: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if line.strip():
            if start is None:
                start = idx
            buf.append(line)
        elif buf and start is not None:
            paragraphs.append((start, idx - 1, "\n".join(buf)))
            start = None
            buf = []
    if buf and start is not None:
        paragraphs.append((start, len(lines), "\n".join(buf)))

    if not paragraphs:
        return ()

    sections: list[KnowledgeSection] = []
    chunk_start = paragraphs[0][0]
    chunk_end = paragraphs[0][1]
    chunk_parts: list[str] = [paragraphs[0][2]]
    chunk_len = len(paragraphs[0][2])

    for p_start, p_end, p_text in paragraphs[1:]:
        if chunk_len + 2 + len(p_text) <= _PLAIN_CHUNK_TARGET_CHARS:
            chunk_parts.append(p_text)
            chunk_end = p_end
            chunk_len += 2 + len(p_text)
        else:
            idx_num = len(sections) + 1
            sections.append(
                KnowledgeSection(
                    heading=f"(section {idx_num})",
                    heading_path=(),
                    line_start=chunk_start,
                    line_end=chunk_end,
                    content="\n\n".join(chunk_parts),
                )
            )
            chunk_start = p_start
            chunk_end = p_end
            chunk_parts = [p_text]
            chunk_len = len(p_text)

    idx_num = len(sections) + 1
    sections.append(
        KnowledgeSection(
            heading=f"(section {idx_num})",
            heading_path=(),
            line_start=chunk_start,
            line_end=chunk_end,
            content="\n\n".join(chunk_parts),
        )
    )
    return tuple(sections)
