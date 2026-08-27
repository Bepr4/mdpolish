"""Expand strict one-line HTML tables to one row per physical line."""

from __future__ import annotations

from mdpolish._html_table import strict_html_tables
from mdpolish._text_ranges import line_ending_styles
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan
from mdpolish.modifier import Modifier

_REASON = "展开严格单行 HTML 表格的行布局"
_APPLICABILITY = (
    "处理严格完整且当前为单物理行的 HTML 表格，只规范 table/tr 外层布局；"
    "不处理混合行尾、复杂 HTML 或已经换行的表格。"
)


def html_table_layout() -> Modifier:
    """Create the strict one-line HTML table layout modifier."""

    def propose(snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        styles = line_ending_styles(snapshot.markdown)
        if len(styles) > 1:
            return ()
        newline = next(iter(styles), "\n")

        proposals: list[ProposedChange] = []
        for table in strict_html_tables(snapshot.markdown):
            expected = snapshot.markdown[table.start : table.end]
            if "\r" in expected or "\n" in expected:
                continue
            opening = snapshot.markdown[table.start : table.opening_end]
            rows = [snapshot.markdown[row.start : row.end] for row in table.rows]
            closing = snapshot.markdown[table.closing_start : table.end]
            replacement = opening + newline + newline.join(f"  {row}" for row in rows) + newline + closing
            proposals.append(
                ProposedChange(
                    snapshot_sha256=snapshot.sha256,
                    reason=_REASON,
                    edits=(
                        TextEdit(
                            snapshot_sha256=snapshot.sha256,
                            span=TextSpan(table.start, table.end),
                            expected_text=expected,
                            replacement=replacement,
                        ),
                    ),
                )
            )
        return tuple(proposals)

    return Modifier(
        modifier_id="markdown.html_table_layout",
        version="1.0.0",
        parameters=(),
        applicability=_APPLICABILITY,
        propose=propose,
    )
