"""Remove line-number prefixes from an evidence-backed manuscript sequence."""

from __future__ import annotations

import re
from collections.abc import Mapping
from itertools import pairwise
from types import MappingProxyType

from mdpolish._text_ranges import PhysicalLine, physical_lines
from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_PLAIN_PATTERN = re.compile(r"^([1-9][0-9]{0,2}) (?=\S)")
_HEADING_PATTERN = re.compile(r"^(#{1,6}) ([1-9][0-9]{0,2}) (?=\S)")
_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "删除已确认手稿序列中的行号前缀"
_MINIMUM_CANDIDATES = 20
_MINIMUM_HEADING_CANDIDATES = 2


def _candidate(line: PhysicalLine, markdown: str) -> tuple[int, int, int, bool] | None:
    content = line.content(markdown)
    heading_match = _HEADING_PATTERN.match(content)
    if heading_match is not None:
        number_start = line.content_start + len(heading_match.group(1)) + 1
        return int(heading_match.group(2)), number_start, line.content_start + heading_match.end(), True

    plain_match = _PLAIN_PATTERN.match(content)
    if plain_match is None:
        return None
    return int(plain_match.group(1)), line.content_start, line.content_start + plain_match.end(), False


class ManuscriptLineNumberComponent(Component):
    """Strip prefixes only from one long, monotonic post-Abstract sequence."""

    @property
    def component_id(self) -> str:
        return "paper.manuscript_line_number"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        return _EMPTY_PARAMETERS

    @property
    def applicability(self) -> str:
        return (
            "处理唯一 ## Abstract 后至少 20 个严格递增且含至少 2 个标题证据的手稿行号序列，"
            "排除作者单位、列表和短数字片段。"
        )

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        lines = physical_lines(snapshot.markdown)
        abstract_indexes = [
            index for index, line in enumerate(lines) if line.content(snapshot.markdown) == "## Abstract"
        ]
        if len(abstract_indexes) != 1:
            return ()

        candidates = [
            candidate
            for line in lines[abstract_indexes[0] + 1 :]
            if (candidate := _candidate(line, snapshot.markdown)) is not None
        ]
        if len(candidates) < _MINIMUM_CANDIDATES:
            return ()
        if sum(is_heading for _, _, _, is_heading in candidates) < _MINIMUM_HEADING_CANDIDATES:
            return ()

        numbers = [number for number, _, _, _ in candidates]
        if any(previous >= current for previous, current in pairwise(numbers)):
            return ()

        return tuple(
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
            for _, start, end, _ in candidates
        )
