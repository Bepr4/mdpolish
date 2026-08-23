"""Pure replay of recorded artifact changes against an exact Markdown snapshot."""

from __future__ import annotations

from dataclasses import dataclass

from mdpolish.models import markdown_sha256


class ReplayError(ValueError):
    """A recorded change chain cannot be replayed without losing trust."""


@dataclass(frozen=True, slots=True)
class ReplayComponent:
    """The component identity needed to validate recorded changes."""

    component_id: str
    version: str


@dataclass(frozen=True, slots=True)
class ReplayChange:
    """One artifact edit expressed with Python Unicode code-point indexes."""

    component_id: str
    component_version: str
    component_position: int
    proposal_component_position: int
    proposal_snapshot_sha256: str
    proposal_index: int
    edit_index: int
    start: int
    end: int
    before: str
    after: str
    before_sha256: str
    after_sha256: str


@dataclass(frozen=True, slots=True)
class LocatedChange:
    """A replayed edit with human and browser-editor coordinates."""

    change: ReplayChange
    line: int
    column: int
    editor_start: int
    editor_end: int


@dataclass(frozen=True, slots=True)
class ReplayStage:
    """The exact snapshots immediately before and after one component."""

    component_position: int
    before_sha256: str
    after_sha256: str
    before_markdown: str
    after_markdown: str
    changes: tuple[LocatedChange, ...]


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """The verified final snapshot, locations and optional component stages."""

    current_markdown: str
    changes: tuple[LocatedChange, ...]
    stages: tuple[ReplayStage, ...]


def _line_column(markdown: str, offset: int) -> tuple[int, int]:
    if offset < 0 or offset > len(markdown):
        raise ReplayError("a change offset is outside its recorded snapshot")

    line = 1
    column = 1
    position = 0
    while position < offset:
        character = markdown[position]
        if character == "\r":
            line += 1
            column = 1
            if position + 1 < offset and markdown[position + 1] == "\n":
                position += 2
            else:
                position += 1
        elif character == "\n":
            line += 1
            column = 1
            position += 1
        else:
            column += 1
            position += 1
    return line, column


def _utf16_offset(markdown: str, offset: int) -> int:
    return len(markdown[:offset].encode("utf-16-le")) // 2


def _changes_conflict(left: ReplayChange, right: ReplayChange) -> bool:
    if left.start == left.end and right.start == right.end:
        return left.start == right.start
    if left.start == left.end:
        return right.start <= left.start <= right.end
    if right.start == right.end:
        return left.start <= right.start <= left.end
    return max(left.start, right.start) < min(left.end, right.end)


def replay_change_chain(
    *,
    input_markdown: str,
    input_sha256: str,
    components: tuple[ReplayComponent, ...],
    changes: tuple[ReplayChange, ...],
    current_sha256: str,
    current_markdown: str | None,
    include_zero_change_stages: bool,
) -> ReplayResult:
    """Verify and replay a complete recorded chain without file I/O."""
    if markdown_sha256(input_markdown) != input_sha256:
        raise ReplayError("input Markdown does not match the recorded input hash")

    previous_position = -1
    for change in changes:
        if change.component_position < previous_position:
            raise ReplayError("recorded changes are not in component order")
        previous_position = change.component_position

    current = input_markdown
    located_changes: list[LocatedChange] = []
    stages: list[ReplayStage] = []
    cursor = 0

    for component_position, component in enumerate(components):
        before_markdown = current
        batch: list[ReplayChange] = []
        while cursor < len(changes) and changes[cursor].component_position == component_position:
            batch.append(changes[cursor])
            cursor += 1

        batch_locations: list[LocatedChange] = []
        if batch:
            first = batch[0]
            if markdown_sha256(current) != first.before_sha256:
                raise ReplayError("a change batch does not follow the recorded snapshot chain")

            for change in batch:
                if change.component_id != component.component_id or change.component_version != component.version:
                    raise ReplayError("a change identity does not match the recorded component")
                if change.proposal_component_position != component_position:
                    raise ReplayError("a change proposal reference has the wrong component position")
                if change.proposal_snapshot_sha256 != change.before_sha256:
                    raise ReplayError("a change proposal reference targets the wrong snapshot")
                if change.before_sha256 != first.before_sha256 or change.after_sha256 != first.after_sha256:
                    raise ReplayError("a change batch contains inconsistent snapshot hashes")
                if change.start < 0 or change.end < change.start or change.end > len(current):
                    raise ReplayError("a change span is outside its recorded snapshot")
                if len(change.before) != change.end - change.start:
                    raise ReplayError("a change before value does not match its span length")
                if current[change.start : change.end] != change.before:
                    raise ReplayError("a change before value does not match its recorded snapshot")
                line, column = _line_column(current, change.start)
                batch_locations.append(
                    LocatedChange(
                        change=change,
                        line=line,
                        column=column,
                        editor_start=_utf16_offset(current, change.start),
                        editor_end=_utf16_offset(current, change.end),
                    )
                )

            for left_index, left in enumerate(batch):
                for right in batch[left_index + 1 :]:
                    if _changes_conflict(left, right):
                        raise ReplayError("a change batch contains conflicting edit ranges")

            application_order = sorted(
                batch,
                key=lambda change: (
                    change.start,
                    change.end,
                    change.proposal_index,
                    change.edit_index,
                ),
                reverse=True,
            )
            for change in application_order:
                current = current[: change.start] + change.after + current[change.end :]
            if markdown_sha256(current) != first.after_sha256:
                raise ReplayError("replayed changes do not produce the recorded batch hash")

        located_changes.extend(batch_locations)
        if include_zero_change_stages or batch:
            stages.append(
                ReplayStage(
                    component_position=component_position,
                    before_sha256=markdown_sha256(before_markdown),
                    after_sha256=markdown_sha256(current),
                    before_markdown=before_markdown,
                    after_markdown=current,
                    changes=tuple(batch_locations),
                )
            )

    if cursor != len(changes):
        raise ReplayError("a change has no matching component position")
    if markdown_sha256(current) != current_sha256:
        raise ReplayError("replayed changes do not produce the recorded current hash")
    if current_markdown is not None and current != current_markdown:
        raise ReplayError("replayed changes do not produce the recorded current snapshot")

    return ReplayResult(current_markdown=current, changes=tuple(located_changes), stages=tuple(stages))
