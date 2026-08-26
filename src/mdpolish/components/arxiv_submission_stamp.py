"""Remove exact arXiv submission stamp lines from converted papers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

from mdpolish._text_ranges import iter_physical_lines
from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_STAMP_PATTERN = re.compile(
    r"^arXiv:[0-9]{4}\.[0-9]+v[0-9]+ \[[A-Za-z0-9_.-]+\] "
    r"(?:[1-9]|[12][0-9]|3[01]) "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4}$"
)
_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "删除完整匹配的 arXiv 提交边栏戳"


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
        for line in iter_physical_lines(snapshot.markdown):
            if _STAMP_PATTERN.fullmatch(line.content(snapshot.markdown)) is None:
                continue
            expected_text = snapshot.markdown[line.content_start : line.full_end]
            edit = TextEdit(
                snapshot_sha256=snapshot.sha256,
                span=TextSpan(line.content_start, line.full_end),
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
