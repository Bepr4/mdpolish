"""Remove repeated ATX running headers with paragraph-interruption evidence."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from itertools import pairwise
from types import MappingProxyType

from mdpolish._text_ranges import PhysicalLine, physical_lines
from mdpolish.component import Component
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

_HEADING_PATTERN = re.compile(r"^#{1,6} \S(?:.*\S)?$")
_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})
_REASON = "删除经重复和断句证据确认的跑动页眉"
_TERMINAL_PUNCTUATION = frozenset(".?!:;。！？：；")


def _bridge_span(lines: tuple[PhysicalLine, ...], index: int, markdown: str) -> tuple[int, int] | None:
    if index < 2 or index + 2 >= len(lines):
        return None
    before_blank = lines[index - 1]
    after_blank = lines[index + 1]
    previous = lines[index - 2]
    following = lines[index + 2]
    if not before_blank.is_blank(markdown) or not after_blank.is_blank(markdown):
        return None
    if previous.is_blank(markdown) or following.is_blank(markdown):
        return None

    previous_text = previous.content(markdown).rstrip()
    following_text = following.content(markdown)
    if not previous_text or previous_text[-1] in _TERMINAL_PUNCTUATION:
        return None
    if not following_text or following_text[0] not in "abcdefghijklmnopqrstuvwxyz":
        return None
    return previous.content_end, following.content_start


def _deletion_span(lines: tuple[PhysicalLine, ...], index: int, markdown: str) -> tuple[int, int] | None:
    if index + 1 >= len(lines) or not lines[index + 1].is_blank(markdown):
        return None
    return lines[index].content_start, lines[index + 1].full_end


class RepeatedRunningHeaderComponent(Component):
    """Remove a repeated heading only when one occurrence splits a sentence."""

    @property
    def component_id(self) -> str:
        return "paper.repeated_running_header"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        return _EMPTY_PARAMETERS

    @property
    def applicability(self) -> str:
        return (
            "处理原样重复至少两次、且至少一次由小写续句证据确认切断正文的 ATX 跑动页眉；"
            "任一出现位置不安全时整组保留。"
        )

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        lines = physical_lines(snapshot.markdown)
        groups: defaultdict[str, list[int]] = defaultdict(list)
        for index, line in enumerate(lines):
            content = line.content(snapshot.markdown)
            if _HEADING_PATTERN.fullmatch(content) is not None:
                groups[content].append(index)

        edits: list[tuple[int, int, str]] = []
        for indexes in groups.values():
            if len(indexes) < 2:
                continue
            group_edits: list[tuple[int, int, str]] = []
            bridge_found = False
            for index in indexes:
                bridge = _bridge_span(lines, index, snapshot.markdown)
                if bridge is not None:
                    group_edits.append((*bridge, " "))
                    bridge_found = True
                    continue
                deletion = _deletion_span(lines, index, snapshot.markdown)
                if deletion is None:
                    group_edits = []
                    break
                group_edits.append((*deletion, ""))
            if bridge_found and group_edits:
                edits.extend(group_edits)

        edits.sort(key=lambda item: (item[0], item[1]))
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
