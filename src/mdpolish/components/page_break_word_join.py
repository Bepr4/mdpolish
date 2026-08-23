"""Join approved word fragments split across adjacent physical lines."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from itertools import pairwise
from types import MappingProxyType

from mdpolish._text_ranges import physical_lines
from mdpolish.component import Component, ComponentContractError
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

WordJoinMapping = tuple[str, str, str]


def _is_ascii_letter(character: str) -> bool:
    return character in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _validated_mappings(mappings: Iterable[WordJoinMapping]) -> tuple[WordJoinMapping, ...]:
    normalized: list[WordJoinMapping] = []
    seen_pairs: set[tuple[str, str]] = set()
    for mapping in mappings:
        if not isinstance(mapping, tuple) or len(mapping) != 3 or any(not isinstance(value, str) for value in mapping):
            raise ComponentContractError("word join mappings must be three-string tuples")
        left, right, replacement = mapping
        if not left or not right or not replacement:
            raise ComponentContractError("word join mapping fields must be non-empty")
        if any(character.isspace() for value in mapping for character in value):
            raise ComponentContractError("word join mapping fields cannot contain whitespace")
        pair = (left, right)
        if pair in seen_pairs:
            raise ComponentContractError("word join mappings cannot repeat a fragment pair")
        seen_pairs.add(pair)
        normalized.append(mapping)
    return tuple(sorted(normalized))


class PageBreakWordJoinComponent(Component):
    """Apply only caller-approved exact fragment-to-word mappings."""

    def __init__(self, mappings: Iterable[WordJoinMapping]) -> None:
        self._mappings = _validated_mappings(mappings)

    @property
    def component_id(self) -> str:
        return "paper.page_break_word_join"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def parameters(self) -> Mapping[str, object]:
        records = tuple(
            MappingProxyType(
                {
                    "left_fragment": left,
                    "right_fragment": right,
                    "replacement": replacement,
                }
            )
            for left, right, replacement in self._mappings
        )
        return MappingProxyType({"mappings": records})

    @property
    def applicability(self) -> str:
        return (
            "处理显式批准的左右词片段，片段必须位于相邻物理行或只隔一个空行并满足 ASCII 词边界；"
            "排除未配置词和段落级猜测。"
        )

    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        lines = physical_lines(snapshot.markdown)
        matches: list[tuple[int, int, str, str, str]] = []
        for index, left_line in enumerate(lines[:-1]):
            left_text = left_line.content(snapshot.markdown)
            left_ending = left_line.line_ending(snapshot.markdown)
            if not left_ending:
                continue
            for left, right, replacement in self._mappings:
                if not left_text.endswith(left):
                    continue
                left_start = left_line.content_end - len(left)
                if left_start > left_line.content_start and _is_ascii_letter(snapshot.markdown[left_start - 1]):
                    continue

                right_index = index + 1
                if lines[right_index].is_blank(snapshot.markdown):
                    blank = lines[right_index]
                    if blank.line_ending(snapshot.markdown) != left_ending or right_index + 1 >= len(lines):
                        continue
                    right_index += 1
                    if lines[right_index].is_blank(snapshot.markdown):
                        continue
                right_line = lines[right_index]
                right_text = right_line.content(snapshot.markdown)
                if not right_text.startswith(right):
                    continue
                if len(right_text) > len(right) and _is_ascii_letter(right_text[len(right)]):
                    continue
                end = right_line.content_start + len(right)
                matches.append((left_start, end, replacement, left, right))

        matches.sort(key=lambda item: (item[0], item[1], item[2]))
        span_counts = Counter(match[:2] for match in matches)
        unique_matches = [match for match in matches if span_counts[match[:2]] == 1]
        if any(previous[1] > current[0] for previous, current in pairwise(unique_matches)):
            return ()

        return tuple(
            ProposedChange(
                snapshot_sha256=snapshot.sha256,
                reason=f"按已批准映射修复跨页断词：{left} + {right} → {replacement}",
                edits=(
                    TextEdit(
                        snapshot_sha256=snapshot.sha256,
                        span=TextSpan(start, end),
                        expected_text=snapshot.markdown[start:end],
                        replacement=replacement,
                    ),
                ),
            )
            for start, end, replacement, left, right in unique_matches
        )
