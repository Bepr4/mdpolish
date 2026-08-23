"""Exact physical-line ranges shared by text cleaning components."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PhysicalLine:
    """A content range and its optional line ending in one source string."""

    content_start: int
    content_end: int
    full_end: int

    def content(self, markdown: str) -> str:
        return markdown[self.content_start : self.content_end]

    def line_ending(self, markdown: str) -> str:
        return markdown[self.content_end : self.full_end]

    def is_blank(self, markdown: str) -> bool:
        return self.content_start == self.content_end


def iter_physical_lines(markdown: str) -> Iterator[PhysicalLine]:
    """Yield exact physical lines without normalizing CR or LF endings."""
    line_start = 0
    position = 0
    while position < len(markdown):
        character = markdown[position]
        if character == "\n":
            yield PhysicalLine(line_start, position, position + 1)
            position += 1
            line_start = position
        elif character == "\r":
            line_end = position + 2 if position + 1 < len(markdown) and markdown[position + 1] == "\n" else position + 1
            yield PhysicalLine(line_start, position, line_end)
            position = line_end
            line_start = position
        else:
            position += 1

    if line_start < len(markdown):
        yield PhysicalLine(line_start, len(markdown), len(markdown))


def physical_lines(markdown: str) -> tuple[PhysicalLine, ...]:
    """Return all physical-line ranges as an immutable sequence."""
    return tuple(iter_physical_lines(markdown))


def line_ending_styles(markdown: str) -> frozenset[str]:
    """Return the distinct non-empty physical line endings in a string."""
    return frozenset(
        line.line_ending(markdown)
        for line in iter_physical_lines(markdown)
        if line.full_end > line.content_end
    )
