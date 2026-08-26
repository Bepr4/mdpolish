"""Remove strict single-line Word review comments."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

from mdpolish._text_ranges import physical_lines
from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_COMMENT_PATTERN = re.compile(r"^Commented \[[A-Za-z0-9]+\]: .*\S$")
_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "删除严格单行 Word 审阅批注及其后一个空行"


class WordReviewCommentComponent(Component):
    """Delete approved one-line Word comments followed by a blank line."""

    @property
    def component_id(self) -> str:
        return "paper.word_review_comment"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        return _EMPTY_PARAMETERS

    @property
    def applicability(self) -> str:
        return "处理独占物理行且后接空行的 Word Commented 审阅批注，排除多行正文和所有相似文本。"

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        lines = physical_lines(snapshot.markdown)
        proposals: list[ProposedChange] = []
        for index, line in enumerate(lines[:-1]):
            following = lines[index + 1]
            if _COMMENT_PATTERN.fullmatch(line.content(snapshot.markdown)) is None:
                continue
            if not following.is_blank(snapshot.markdown):
                continue
            start = line.content_start
            end = following.full_end
            proposals.append(
                ProposedChange(
                    snapshot_sha256=snapshot.sha256,
                    reason=_REASON,
                    edits=(
                        TextEdit(
                            snapshot_sha256=snapshot.sha256,
                            span=TextSpan(start, end),
                            expected_text=snapshot.markdown[start:end],
                            replacement="",
                        ),
                    ),
                )
            )
        return tuple(proposals)
