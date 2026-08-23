"""Remove one approved escape layer from strict HTML table cell text."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

from mdpolish._html_table import strict_html_tables
from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_ENTITY_PATTERN = re.compile(r"&amp;(?:lt|gt|amp);")
_REPLACEMENTS = {
    "&amp;lt;": "&lt;",
    "&amp;gt;": "&gt;",
    "&amp;amp;": "&amp;",
}
_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "在严格 HTML 表格单元格文本中解除一层实体转义"


class HtmlTableDoubleEscapeComponent(Component):
    """Unescape only approved double entities inside strict cell text."""

    @property
    def component_id(self) -> str:
        return "markdown.html_table_double_escape"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        return _EMPTY_PARAMETERS

    @property
    def applicability(self) -> str:
        return (
            "处理严格完整 HTML 表格 td/th 文本中的 &amp;lt;、&amp;gt; 和 &amp;amp;，"
            "排除属性、表格外文本和其他实体。"
        )

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        edits: list[tuple[int, int, str]] = []
        for table in strict_html_tables(snapshot.markdown):
            for row in table.rows:
                for cell in row.cells:
                    for match in _ENTITY_PATTERN.finditer(snapshot.markdown, cell.content_start, cell.content_end):
                        edits.append((match.start(), match.end(), _REPLACEMENTS[match.group()]))
        edits.sort(key=lambda item: item[0])
        return tuple(
            ProposedChange(
                snapshot_sha256=snapshot.sha256,
                reason=_REASON,
                edits=(
                    TextEdit(
                        snapshot_sha256=snapshot.sha256,
                        span=TextSpan(start, end),
                        expected_text=snapshot.markdown[start:end],
                        replacement=replacement,
                    ),
                ),
            )
            for start, end, replacement in edits
        )
