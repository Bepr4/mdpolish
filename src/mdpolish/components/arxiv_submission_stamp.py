"""Remove exact arXiv submission stamp lines from converted papers."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from types import MappingProxyType

from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_STAMP_PATTERN = re.compile(
    r"^arXiv:[0-9]{4}\.[0-9]+v[0-9]+ \[[A-Za-z0-9_.-]+\] "
    r"(?:[1-9]|[12][0-9]|3[01]) "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4}$"
)
_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "删除完整匹配的 arXiv 提交边栏戳"


def _physical_line_ranges(markdown: str) -> Iterator[tuple[int, int, int]]:
    """Yield content start, content end, and full line end for CR/LF line endings."""
    line_start = 0
    position = 0
    while position < len(markdown):
        character = markdown[position]
        if character == "\n":
            yield line_start, position, position + 1
            position += 1
            line_start = position
        elif character == "\r":
            line_end = position + 2 if position + 1 < len(markdown) and markdown[position + 1] == "\n" else position + 1
            yield line_start, position, line_end
            position = line_end
            line_start = position
        else:
            position += 1

    if line_start < len(markdown):
        yield line_start, len(markdown), len(markdown)


class ArxivSubmissionStampComponent(Component):
    """Delete physical lines that exactly match the approved arXiv stamp format."""

    @property
    def component_id(self) -> str:
        return "paper.arxiv_submission_stamp"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        return _EMPTY_PARAMETERS

    @property
    def applicability(self) -> str:
        return "处理 PDF/arXiv 论文转换产生的独立提交戳行，要求严格整行匹配，排除所有相似文本。"

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        proposals: list[ProposedChange] = []
        for line_start, content_end, line_end in _physical_line_ranges(snapshot.markdown):
            if _STAMP_PATTERN.fullmatch(snapshot.markdown[line_start:content_end]) is None:
                continue
            expected_text = snapshot.markdown[line_start:line_end]
            edit = TextEdit(
                snapshot_sha256=snapshot.sha256,
                span=TextSpan(line_start, line_end),
                expected_text=expected_text,
                replacement="",
            )
            proposals.append(
                ProposedChange(
                    snapshot_sha256=snapshot.sha256,
                    reason=_REASON,
                    edits=(edit,),
                )
            )
        return tuple(proposals)
