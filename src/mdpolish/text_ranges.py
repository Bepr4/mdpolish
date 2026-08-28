"""Exact physical-line ranges for project and library modifiers.

This module scans only CR, LF, and CRLF boundaries. It preserves the source
string and reports Python Unicode code point offsets; it does not parse
Markdown blocks, normalize line endings, read files, or propose edits.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

__all__ = [
    "PhysicalLine",
    "iter_physical_lines",
    "line_ending_styles",
    "physical_lines",
]

_LINE_ENDINGS = frozenset(("", "\n", "\r", "\r\n"))


def _require_source(source: object) -> str:
    if not isinstance(source, str):
        raise TypeError("source must be a string")
    return source


@dataclass(frozen=True, slots=True)
class PhysicalLine:
    """A source string's exact content range and optional line-ending range."""

    content_start: int
    content_end: int
    full_end: int

    def __post_init__(self) -> None:
        for field_name in ("content_start", "content_end", "full_end"):
            if type(getattr(self, field_name)) is not int:
                raise TypeError(f"{field_name} must be an integer")
        if self.content_start < 0 or self.content_end < 0 or self.full_end < 0:
            raise ValueError("physical line offsets must be non-negative")
        if not self.content_start <= self.content_end <= self.full_end:
            raise ValueError("physical line offsets must be ordered")
        if self.full_end - self.content_end > 2:
            raise ValueError("physical line ending range must contain at most two code points")

    def _validated_source(self, source: object) -> str:
        validated = _require_source(source)
        if self.full_end > len(validated):
            raise ValueError("physical line range exceeds source length")
        return validated

    def content(self, source: str) -> str:
        """Return this line's content without its physical line ending."""
        validated = self._validated_source(source)
        return validated[self.content_start : self.content_end]

    def line_ending(self, source: str) -> str:
        """Return this line's exact CR, LF, CRLF, or absent line ending."""
        validated = self._validated_source(source)
        ending = validated[self.content_end : self.full_end]
        if ending not in _LINE_ENDINGS:
            raise ValueError("physical line ending must be empty, LF, CR, or CRLF")
        return ending

    @property
    def is_empty(self) -> bool:
        """Return whether the content range has zero length."""
        return self.content_start == self.content_end


def _iter_physical_lines(source: str) -> Iterator[PhysicalLine]:
    line_start = 0
    position = 0
    while position < len(source):
        character = source[position]
        if character == "\n":
            yield PhysicalLine(line_start, position, position + 1)
            position += 1
            line_start = position
        elif character == "\r":
            line_end = position + 2 if position + 1 < len(source) and source[position + 1] == "\n" else position + 1
            yield PhysicalLine(line_start, position, line_end)
            position = line_end
            line_start = position
        else:
            position += 1

    if line_start < len(source):
        yield PhysicalLine(line_start, len(source), len(source))


def iter_physical_lines(source: str) -> Iterator[PhysicalLine]:
    """Return a lazy iterator over exact physical lines in ``source``."""
    return _iter_physical_lines(_require_source(source))


def physical_lines(source: str) -> tuple[PhysicalLine, ...]:
    """Return all exact physical-line ranges as an immutable sequence."""
    return tuple(iter_physical_lines(source))


def line_ending_styles(source: str) -> frozenset[str]:
    """Return the distinct non-empty physical line endings in ``source``."""
    validated = _require_source(source)
    return frozenset(
        line.line_ending(validated)
        for line in iter_physical_lines(validated)
        if line.full_end > line.content_end
    )
