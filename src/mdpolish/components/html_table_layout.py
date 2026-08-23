"""Expand strict one-line HTML tables to one row per physical line."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from mdpolish._html_table import strict_html_tables
from mdpolish._text_ranges import line_ending_styles
from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "展开严格单行 HTML 表格的行布局"


class HtmlTableLayoutComponent(Component):
    """Preserve strict HTML table bytes while placing each row on its own line."""

    @property
    def component_id(self) -> str:
        return "markdown.html_table_layout"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        return _EMPTY_PARAMETERS

    @property
    def applicability(self) -> str:
        return (
            "处理严格完整且当前为单物理行的 HTML 表格，只规范 table/tr 外层布局；"
            "排除混合行尾、复杂 HTML 和已是多行的表格。"
        )

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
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
