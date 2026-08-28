"""Fail-closed lexical ranges for the approved raw HTML table subset."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HtmlCell:
    """The text-content range of one strict table cell."""

    content_start: int
    content_end: int


@dataclass(frozen=True, slots=True)
class HtmlRow:
    """The full source range of one strict table row."""

    start: int
    end: int
    cells: tuple[HtmlCell, ...]


@dataclass(frozen=True, slots=True)
class HtmlTable:
    """Exact source ranges needed by table cleaning modifiers."""

    start: int
    end: int
    opening_end: int
    closing_start: int
    rows: tuple[HtmlRow, ...]


@dataclass(frozen=True, slots=True)
class _Tag:
    name: str
    closing: bool
    start: int
    end: int


def _parse_tag(markdown: str, start: int) -> _Tag | None:
    if start >= len(markdown) or markdown[start] != "<":
        return None

    position = start + 1
    closing = position < len(markdown) and markdown[position] == "/"
    if closing:
        position += 1

    name_start = position
    while position < len(markdown) and markdown[position].isascii() and markdown[position].isalnum():
        position += 1
    if position == name_start:
        return None
    name = markdown[name_start:position]
    if position >= len(markdown) or (not markdown[position].isspace() and markdown[position] != ">"):
        return None

    body_start = position
    quote: str | None = None
    while position < len(markdown):
        character = markdown[position]
        if quote is not None:
            if character == quote:
                quote = None
        elif character in {'"', "'"}:
            quote = character
        elif character == "<":
            return None
        elif character == ">":
            body = markdown[body_start:position]
            if closing and body.strip():
                return None
            if not closing and body.rstrip().endswith("/"):
                return None
            return _Tag(name=name, closing=closing, start=start, end=position + 1)
        position += 1
    return None


def _skip_whitespace(markdown: str, position: int, limit: int) -> int:
    while position < limit and markdown[position].isspace():
        position += 1
    return position


def _balanced_table_end(markdown: str, opening: _Tag) -> int | None:
    depth = 1
    position = opening.end
    while position < len(markdown):
        tag_start = markdown.find("<", position)
        if tag_start < 0:
            return None
        tag = _parse_tag(markdown, tag_start)
        if tag is None:
            position = tag_start + 1
            continue
        if tag.name == "table":
            depth += -1 if tag.closing else 1
            if depth == 0:
                return tag.end
        position = tag.end
    return None


def _strict_table_at(markdown: str, start: int, balanced_end: int) -> HtmlTable | None:
    opening = _parse_tag(markdown, start)
    if opening is None or opening.closing or opening.name != "table":
        return None

    rows: list[HtmlRow] = []
    position = _skip_whitespace(markdown, opening.end, balanced_end)
    closing_start = -1
    while position < balanced_end:
        tag = _parse_tag(markdown, position)
        if tag is None:
            return None
        if tag.closing and tag.name == "table":
            closing_start = tag.start
            position = tag.end
            break
        if tag.closing or tag.name != "tr":
            return None

        row_start = tag.start
        position = _skip_whitespace(markdown, tag.end, balanced_end)
        cells: list[HtmlCell] = []
        row_end = -1
        while position < balanced_end:
            child = _parse_tag(markdown, position)
            if child is None:
                return None
            if child.closing and child.name == "tr":
                row_end = child.end
                position = child.end
                break
            if child.closing or child.name not in {"td", "th"}:
                return None

            content_start = child.end
            close_start = markdown.find("<", content_start, balanced_end)
            if close_start < 0:
                return None
            close = _parse_tag(markdown, close_start)
            if close is None or not close.closing or close.name != child.name:
                return None
            cells.append(HtmlCell(content_start=content_start, content_end=close_start))
            position = _skip_whitespace(markdown, close.end, balanced_end)

        if not cells or row_end < 0:
            return None
        rows.append(HtmlRow(start=row_start, end=row_end, cells=tuple(cells)))
        position = _skip_whitespace(markdown, position, balanced_end)

    if not rows or closing_start < 0 or position != balanced_end:
        return None
    return HtmlTable(
        start=start,
        end=balanced_end,
        opening_end=opening.end,
        closing_start=closing_start,
        rows=tuple(rows),
    )


def strict_html_tables(markdown: str) -> tuple[HtmlTable, ...]:
    """Return non-overlapping complete tables from the approved strict subset."""
    tables: list[HtmlTable] = []
    position = 0
    while position < len(markdown):
        start = markdown.find("<table", position)
        if start < 0:
            break
        opening = _parse_tag(markdown, start)
        name_end = start + len("<table")
        if opening is None and (
            name_end == len(markdown) or markdown[name_end].isspace() or markdown[name_end] in "/>"
        ):
            # 无法解析的 table 形开头同样会使后续嵌套关系不可信。
            break
        if opening is None or opening.closing or opening.name != "table":
            position = start + 1
            continue
        balanced_end = _balanced_table_end(markdown, opening)
        if balanced_end is None:
            # 未闭合外层之后无法证明后续 table 是否位于它内部, 停止发现以失败关闭。
            break
        table = _strict_table_at(markdown, start, balanced_end)
        if table is not None:
            tables.append(table)
        position = balanced_end
    return tuple(tables)
