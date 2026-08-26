"""Join exact caller-mapped fragments across nearby physical lines."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from itertools import pairwise

from mdpolish._text_ranges import physical_lines
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan
from mdpolish.modifier import Modifier, ModifierContractError

LineJoinMapping = tuple[str, str, str]

_APPLICABILITY = (
    "处理调用方显式提供的左右片段映射；片段必须位于相邻物理行或只隔一个空行，并满足 ASCII 词边界；"
    "不猜测未配置词语或段落结构。"
)


def _is_ascii_letter(character: str) -> bool:
    return character in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _validated_mappings(mappings: Iterable[LineJoinMapping]) -> tuple[LineJoinMapping, ...]:
    normalized: list[LineJoinMapping] = []
    seen_pairs: set[tuple[str, str]] = set()
    try:
        iterator = iter(mappings)
    except TypeError as error:
        raise ModifierContractError("line join mappings must be iterable") from error
    for mapping in iterator:
        if not isinstance(mapping, tuple) or len(mapping) != 3 or any(not isinstance(value, str) for value in mapping):
            raise ModifierContractError("line join mappings must be three-string tuples")
        left, right, replacement = mapping
        if not left or not right or not replacement:
            raise ModifierContractError("line join mapping fields must be non-empty")
        if any(character.isspace() for value in mapping for character in value):
            raise ModifierContractError("line join mapping fields cannot contain whitespace")
        pair = (left, right)
        if pair in seen_pairs:
            raise ModifierContractError("line join mappings cannot repeat a fragment pair")
        seen_pairs.add(pair)
        normalized.append(mapping)
    return tuple(sorted(normalized))


def mapped_line_join(mappings: Iterable[LineJoinMapping]) -> Modifier:
    """Create a modifier from exact left-fragment, right-fragment, replacement mappings."""
    normalized_mappings = _validated_mappings(mappings)

    def propose(snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        lines = physical_lines(snapshot.markdown)
        matches: list[tuple[int, int, str, str, str]] = []
        for index, left_line in enumerate(lines[:-1]):
            left_text = left_line.content(snapshot.markdown)
            left_ending = left_line.line_ending(snapshot.markdown)
            if not left_ending:
                continue
            for left, right, replacement in normalized_mappings:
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
                reason=f"按显式映射合并跨行片段：{left} + {right} → {replacement}",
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

    records = tuple(
        {
            "left_fragment": left,
            "replacement": replacement,
            "right_fragment": right,
        }
        for left, right, replacement in normalized_mappings
    )
    return Modifier(
        modifier_id="markdown.mapped_line_join",
        version="1.0.0",
        parameters={"mappings": records},
        applicability=_APPLICABILITY,
        propose=propose,
    )
