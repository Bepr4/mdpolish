"""Normalize blank lines between numbered entries in References sections."""

from __future__ import annotations

import re
from collections.abc import Mapping
from itertools import pairwise
from types import MappingProxyType

from mdpolish._text_ranges import PhysicalLine, physical_lines
from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_ATX_HEADING_PATTERN = re.compile(r"^(#{1,6}) (\S(?:.*\S)?)$")
_ENTRY_PATTERN = re.compile(r"^([1-9][0-9]*)\. \S")
_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "统一 References 章节中相邻编号条目之间的一个空行"


def _heading(line: PhysicalLine, markdown: str) -> tuple[int, str] | None:
    match = _ATX_HEADING_PATTERN.fullmatch(line.content(markdown))
    if match is None:
        return None
    return len(match.group(1)), match.group(2)


class ReferenceSpacingComponent(Component):
    """Normalize only complete, consecutive numbered reference sections."""

    @property
    def component_id(self) -> str:
        return "paper.reference_spacing"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        return _EMPTY_PARAMETERS

    @property
    def applicability(self) -> str:
        return (
            "处理准确 References ATX 章节内从 1 开始逐项递增的编号条目，统一为一个空行；"
            "排除章节外列表、缺号和混合行尾边界。"
        )

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        lines = physical_lines(snapshot.markdown)
        edits: list[tuple[int, int, str]] = []
        for heading_index, line in enumerate(lines):
            heading = _heading(line, snapshot.markdown)
            if heading is None or heading[1].lower() != "references":
                continue
            heading_level = heading[0]
            section_end = len(lines)
            for index in range(heading_index + 1, len(lines)):
                following_heading = _heading(lines[index], snapshot.markdown)
                if following_heading is not None and following_heading[0] <= heading_level:
                    section_end = index
                    break

            entries: list[tuple[int, int]] = []
            section_is_safe = True
            for index in range(heading_index + 1, section_end):
                content = lines[index].content(snapshot.markdown)
                match = _ENTRY_PATTERN.match(content)
                if match is not None:
                    entries.append((index, int(match.group(1))))
                elif _heading(lines[index], snapshot.markdown) is not None:
                    section_is_safe = False
            if not section_is_safe or len(entries) < 2:
                continue
            if [number for _, number in entries] != list(range(1, len(entries) + 1)):
                continue

            section_edits: list[tuple[int, int, str]] = []
            for previous, following in pairwise(entries):
                previous_index = previous[0]
                next_index = following[0]
                last_nonblank_index = next(
                    index
                    for index in range(next_index - 1, previous_index - 1, -1)
                    if not lines[index].is_blank(snapshot.markdown)
                )
                between = lines[last_nonblank_index + 1 : next_index]
                if any(not blank.is_blank(snapshot.markdown) for blank in between):
                    section_is_safe = False
                    break
                line_ending = lines[last_nonblank_index].line_ending(snapshot.markdown)
                if not line_ending or any(blank.line_ending(snapshot.markdown) != line_ending for blank in between):
                    section_is_safe = False
                    break
                start = lines[last_nonblank_index].content_end
                end = lines[next_index].content_start
                replacement = line_ending * 2
                if snapshot.markdown[start:end] != replacement:
                    section_edits.append((start, end, replacement))
            if section_is_safe:
                edits.extend(section_edits)

        edits.sort(key=lambda item: item[0])
        if any(previous[1] > current[0] for previous, current in pairwise(edits)):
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
                        replacement=replacement,
                    ),
                ),
            )
            for start, end, replacement in edits
        )
