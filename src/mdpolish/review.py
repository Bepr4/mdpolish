"""可信解释 TransformResult 的内存评审视图与 Markdown 报告。"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import unified_diff
from enum import StrEnum
from itertools import pairwise
from json import dumps
from typing import Never

from mdpolish.edits import _apply_validated_edits, _ordered_indexed_edits, validate_modifier_batch
from mdpolish.models import (
    Change,
    DocumentSnapshot,
    ErrorStage,
    ModifierInfo,
    ProposedChange,
    ResidualProposal,
    RunError,
    RunStatus,
    TextEdit,
    TransformResult,
    markdown_sha256,
)


class ReviewBuildError(ValueError):
    """TransformResult 不能被安全地解释为评审视图。"""


class ReviewCurrentKind(StrEnum):
    """评审视图中当前全文的结果性质。"""

    SUCCESS_OUTPUT = "success_output"
    PARTIAL_OUTPUT = "partial_output"


@dataclass(frozen=True, slots=True)
class ReviewLocation:
    """修改前快照中的 1-based Python 码点位置。"""

    line: int
    column: int


@dataclass(frozen=True, slots=True)
class ReviewChange:
    """一条已应用修改及其修改前快照位置。"""

    change: Change
    location: ReviewLocation


@dataclass(frozen=True, slots=True)
class ReviewStage:
    """一个已完整执行的修改器阶段。"""

    modifier_position: int
    modifier: ModifierInfo
    before_sha256: str
    after_sha256: str
    before_markdown: str
    after_markdown: str
    changes: tuple[ReviewChange, ...]


@dataclass(frozen=True, slots=True)
class ReviewDocument:
    """从一个 TransformResult 可信重放得到的内存评审视图。"""

    status: RunStatus
    current_kind: ReviewCurrentKind
    input_sha256: str
    current_sha256: str
    input_markdown: str
    current_markdown: str
    modifiers: tuple[ModifierInfo, ...]
    stages: tuple[ReviewStage, ...]
    stages_complete: bool
    errors: tuple[RunError, ...]
    residual_proposals: tuple[ResidualProposal, ...]


def _fail(contract: str, modifier_position: int | None = None) -> Never:
    location = "" if modifier_position is None else f" at modifier position {modifier_position}"
    raise ReviewBuildError(f"review build failed{location}: {contract}")


def _validate_modifier_infos(values: object) -> tuple[ModifierInfo, ...]:
    if not isinstance(values, tuple):
        _fail("modifiers must be a tuple")
    for position, modifier in enumerate(values):
        if not isinstance(modifier, ModifierInfo):
            _fail("modifier metadata has an invalid type", position)
        if (
            not isinstance(modifier.modifier_id, str)
            or not modifier.modifier_id
            or not isinstance(modifier.version, str)
            or not modifier.version
            or not isinstance(modifier.parameters, tuple)
            or not isinstance(modifier.applicability, str)
            or not modifier.applicability.strip()
        ):
            _fail("modifier metadata is malformed", position)
    return values


def _validate_error(error: object) -> RunError:
    if not isinstance(error, RunError):
        _fail("errors must contain only RunError values")
    if (
        not isinstance(error.modifier_id, str)
        or not isinstance(error.modifier_version, str)
        or type(error.modifier_position) is not int
        or error.modifier_position < 0
        or not isinstance(error.stage, ErrorStage)
        or not isinstance(error.error_type, str)
        or not error.error_type
        or not isinstance(error.message, str)
        or not error.message
    ):
        _fail("an error entry is malformed")
    return error


def _validate_error_identity(error: RunError, modifiers: tuple[ModifierInfo, ...]) -> None:
    position = error.modifier_position
    if position >= len(modifiers):
        if error.stage is not ErrorStage.PREFLIGHT or position != len(modifiers):
            _fail("error position is outside modifier metadata", position)
        return
    modifier = modifiers[position]
    if error.modifier_id != modifier.modifier_id or error.modifier_version != modifier.version:
        _fail("error identity does not match modifier metadata", position)


def _require_unique_modifier_ids(modifiers: tuple[ModifierInfo, ...], stop: int | None = None) -> None:
    seen: set[str] = set()
    for position, modifier in enumerate(modifiers[:stop]):
        if modifier.modifier_id in seen:
            _fail("completed preflight metadata contains a duplicate modifier_id", position)
        seen.add(modifier.modifier_id)


def _completed_stage_count(
    result: TransformResult,
    modifiers: tuple[ModifierInfo, ...],
    input_markdown: str,
    current_markdown: str,
) -> tuple[int, bool]:
    if not isinstance(result.errors, tuple):
        _fail("errors must be a tuple")
    errors = tuple(_validate_error(error) for error in result.errors)
    for error in errors:
        _validate_error_identity(error, modifiers)

    if result.status is RunStatus.SUCCESS:
        if errors or result.residual_proposals or result.partial_markdown is not None:
            _fail("success result fields are inconsistent")
        _require_unique_modifier_ids(modifiers)
        return len(modifiers), True

    if result.status is RunStatus.UNSTABLE:
        if errors or not result.residual_proposals or result.output_markdown is not None:
            _fail("unstable result fields are inconsistent")
        _require_unique_modifier_ids(modifiers)
        return len(modifiers), True

    if result.status is not RunStatus.FAILED:
        _fail("status is not a RunStatus")
    if not errors or result.output_markdown is not None:
        _fail("failed result fields are inconsistent")

    stages = {error.stage for error in errors}
    if len(stages) != 1:
        _fail("failed result mixes error stages")
    stage = next(iter(stages))

    if stage is ErrorStage.PREFLIGHT:
        if len(errors) != 1:
            _fail("preflight failure must contain exactly one error")
        error_position = errors[0].modifier_position
        _require_unique_modifier_ids(modifiers, stop=min(error_position, len(modifiers)))
        if result.changes or result.residual_proposals or current_markdown != input_markdown:
            _fail("preflight failure contains transform output")
        return 0, False

    _require_unique_modifier_ids(modifiers)
    if stage is ErrorStage.TRANSFORM:
        if len(errors) != 1:
            _fail("transform failure must contain exactly one error")
        error_position = errors[0].modifier_position
        if error_position >= len(modifiers):
            _fail("transform error position is outside modifiers", error_position)
        if result.residual_proposals:
            _fail("transform failure cannot contain residual proposals", error_position)
        return error_position, False

    if stage is not ErrorStage.FINAL_REVIEW:
        _fail("failed result contains an unsupported error stage")
    positions = tuple(error.modifier_position for error in errors)
    if any(position >= len(modifiers) for position in positions):
        _fail("final review error position is outside modifiers")
    if any(left >= right for left, right in pairwise(positions)):
        _fail("final review errors are not in modifier order")
    return len(modifiers), True


def _location(markdown: str, offset: int) -> ReviewLocation:
    line = 1
    line_start = 0
    index = 0
    while index < offset:
        character = markdown[index]
        if character == "\r":
            if index + 1 < len(markdown) and markdown[index + 1] == "\n":
                if index + 2 <= offset:
                    line += 1
                    line_start = index + 2
                    index += 2
                    continue
            else:
                line += 1
                line_start = index + 1
        elif character == "\n":
            line += 1
            line_start = index + 1
        index += 1
    return ReviewLocation(line=line, column=offset - line_start + 1)


def _replay_stage(
    snapshot: DocumentSnapshot,
    modifier: ModifierInfo,
    modifier_position: int,
    changes: tuple[Change, ...],
) -> tuple[DocumentSnapshot, tuple[ReviewChange, ...]]:
    if not changes:
        return snapshot, ()

    edits_by_proposal: dict[int, dict[int, TextEdit]] = {}
    reasons_by_proposal: dict[int, str] = {}
    actual_order: list[tuple[int, int]] = []
    review_changes: list[ReviewChange] = []
    after_sha256: str | None = None

    for change in changes:
        if (
            change.modifier_position != modifier_position
            or change.modifier_id != modifier.modifier_id
            or change.modifier_version != modifier.version
        ):
            _fail("change identity does not match its stage", modifier_position)
        if change.before_sha256 != snapshot.sha256:
            _fail("change before_sha256 does not match the stage snapshot", modifier_position)
        if after_sha256 is None:
            after_sha256 = change.after_sha256
        elif change.after_sha256 != after_sha256:
            _fail("change batch has inconsistent after_sha256 values", modifier_position)

        proposal_ref = change.proposal_ref
        if (
            proposal_ref.modifier_position != modifier_position
            or proposal_ref.snapshot_sha256 != snapshot.sha256
        ):
            _fail("proposal reference does not match the stage snapshot", modifier_position)
        if type(change.edit_index) is not int or change.edit_index < 0:
            _fail("change edit_index is invalid", modifier_position)

        try:
            edit = TextEdit(
                snapshot_sha256=snapshot.sha256,
                span=change.span,
                expected_text=change.before,
                replacement=change.after,
            )
        except (TypeError, ValueError):
            _fail("change cannot be reconstructed as a text edit", modifier_position)

        proposal_index = proposal_ref.proposal_index
        proposal_edits = edits_by_proposal.setdefault(proposal_index, {})
        if change.edit_index in proposal_edits:
            _fail("change batch repeats a proposal edit index", modifier_position)
        proposal_edits[change.edit_index] = edit
        previous_reason = reasons_by_proposal.setdefault(proposal_index, change.reason)
        if previous_reason != change.reason:
            _fail("one proposal has inconsistent reasons", modifier_position)
        actual_order.append((proposal_index, change.edit_index))
        review_changes.append(ReviewChange(change=change, location=_location(snapshot.markdown, change.span.start)))

    proposal_indexes = sorted(edits_by_proposal)
    if proposal_indexes != list(range(len(proposal_indexes))):
        _fail("proposal indexes are not contiguous", modifier_position)

    proposals: list[ProposedChange] = []
    for proposal_index in proposal_indexes:
        proposal_edits = edits_by_proposal[proposal_index]
        edit_indexes = sorted(proposal_edits)
        if edit_indexes != list(range(len(edit_indexes))):
            _fail("edit indexes are not contiguous", modifier_position)
        try:
            proposals.append(
                ProposedChange(
                    snapshot_sha256=snapshot.sha256,
                    reason=reasons_by_proposal[proposal_index],
                    edits=tuple(proposal_edits[index] for index in edit_indexes),
                )
            )
        except (TypeError, ValueError):
            _fail("stored proposal metadata is invalid", modifier_position)

    try:
        indexed_edits = validate_modifier_batch(snapshot, tuple(proposals))
    except (TypeError, ValueError):
        _fail("stored change batch does not satisfy the edit contract", modifier_position)

    expected_order = tuple(
        (item.proposal_index, item.edit_index) for item in _ordered_indexed_edits(indexed_edits)
    )
    if tuple(actual_order) != expected_order:
        _fail("changes are not in canonical report order", modifier_position)

    updated_snapshot = _apply_validated_edits(snapshot, indexed_edits)
    if updated_snapshot.sha256 != after_sha256:
        _fail("replayed stage does not match after_sha256", modifier_position)
    return updated_snapshot, tuple(review_changes)


def _validate_residual_proposals(
    snapshot: DocumentSnapshot,
    modifiers: tuple[ModifierInfo, ...],
    errors: tuple[RunError, ...],
    values: object,
) -> tuple[ResidualProposal, ...]:
    if not isinstance(values, tuple):
        _fail("residual_proposals must be a tuple")

    proposals_by_modifier: dict[int, list[ProposedChange]] = {}
    previous_order: tuple[int, int] | None = None
    error_positions = {error.modifier_position for error in errors if error.stage is ErrorStage.FINAL_REVIEW}
    for residual in values:
        if not isinstance(residual, ResidualProposal):
            _fail("residual_proposals must contain only ResidualProposal values")
        position = residual.modifier_position
        if type(position) is not int or position < 0 or position >= len(modifiers):
            _fail("residual proposal position is outside modifiers")
        modifier = modifiers[position]
        if residual.modifier_id != modifier.modifier_id or residual.modifier_version != modifier.version:
            _fail("residual proposal identity does not match modifier metadata", position)
        if position in error_positions:
            _fail("one modifier has both a final review error and residual proposals", position)

        proposal_ref = residual.proposal_ref
        proposal = residual.proposal
        if not isinstance(proposal, ProposedChange):
            _fail("residual proposal payload has an invalid type", position)
        if (
            proposal_ref.modifier_position != position
            or proposal_ref.snapshot_sha256 != snapshot.sha256
            or proposal.snapshot_sha256 != snapshot.sha256
        ):
            _fail("residual proposal does not target the current snapshot", position)

        order = (position, proposal_ref.proposal_index)
        if previous_order is not None and order <= previous_order:
            _fail("residual proposals are not in deterministic order", position)
        previous_order = order
        proposals_by_modifier.setdefault(position, []).append(proposal)

    for position, proposals in proposals_by_modifier.items():
        proposal_indexes = tuple(
            residual.proposal_ref.proposal_index
            for residual in values
            if residual.modifier_position == position
        )
        if proposal_indexes != tuple(range(len(proposals))):
            _fail("residual proposal indexes are not contiguous", position)
        try:
            validate_modifier_batch(snapshot, tuple(proposals))
        except (TypeError, ValueError):
            _fail("residual proposals do not satisfy the edit contract", position)
    return values


def _build_review_document(input_markdown: str, result: TransformResult) -> ReviewDocument:
    if markdown_sha256(input_markdown) != result.input_sha256:
        _fail("input Markdown does not match input_sha256")

    if result.status is RunStatus.SUCCESS:
        current_markdown = result.output_markdown
        current_kind = ReviewCurrentKind.SUCCESS_OUTPUT
    elif result.status in (RunStatus.FAILED, RunStatus.UNSTABLE):
        current_markdown = result.partial_markdown
        current_kind = ReviewCurrentKind.PARTIAL_OUTPUT
    else:
        _fail("status is not a RunStatus")
    if not isinstance(current_markdown, str) or markdown_sha256(current_markdown) != result.current_sha256:
        _fail("current Markdown does not match current_sha256")

    modifiers = _validate_modifier_infos(result.modifiers)
    if not isinstance(result.changes, tuple):
        _fail("changes must be a tuple")
    if not isinstance(result.residual_proposals, tuple):
        _fail("residual_proposals must be a tuple")
    completed_count, stages_complete = _completed_stage_count(
        result,
        modifiers,
        input_markdown,
        current_markdown,
    )

    changes_by_position: list[list[Change]] = [[] for _ in range(completed_count)]
    previous_position = -1
    for value in result.changes:
        if not isinstance(value, Change):
            _fail("changes must contain only Change values")
        position = value.modifier_position
        if type(position) is not int or position < 0 or position < previous_position:
            _fail("changes are not in modifier order")
        if position >= completed_count:
            _fail("change belongs to an incomplete modifier stage", position)
        previous_position = position
        changes_by_position[position].append(value)

    snapshot = DocumentSnapshot(input_markdown)
    stages: list[ReviewStage] = []
    for position in range(completed_count):
        modifier = modifiers[position]
        before_snapshot = snapshot
        snapshot, stage_changes = _replay_stage(
            snapshot,
            modifier,
            position,
            tuple(changes_by_position[position]),
        )
        stages.append(
            ReviewStage(
                modifier_position=position,
                modifier=modifier,
                before_sha256=before_snapshot.sha256,
                after_sha256=snapshot.sha256,
                before_markdown=before_snapshot.markdown,
                after_markdown=snapshot.markdown,
                changes=stage_changes,
            )
        )

    if snapshot.markdown != current_markdown or snapshot.sha256 != result.current_sha256:
        _fail("replayed transform stages do not match the current result")

    errors = tuple(_validate_error(error) for error in result.errors)
    residual_proposals = _validate_residual_proposals(
        snapshot,
        modifiers,
        errors,
        result.residual_proposals,
    )
    return ReviewDocument(
        status=result.status,
        current_kind=current_kind,
        input_sha256=result.input_sha256,
        current_sha256=result.current_sha256,
        input_markdown=input_markdown,
        current_markdown=current_markdown,
        modifiers=modifiers,
        stages=tuple(stages),
        stages_complete=stages_complete,
        errors=errors,
        residual_proposals=residual_proposals,
    )


def build_review_document(input_markdown: str, result: TransformResult) -> ReviewDocument:
    """验证并重放一个 TransformResult, 不重新运行任何修改器。"""
    if not isinstance(input_markdown, str):
        _fail("input_markdown must be a string")
    if not isinstance(result, TransformResult):
        _fail("result must be a TransformResult")
    try:
        return _build_review_document(input_markdown, result)
    except ReviewBuildError:
        raise
    except Exception:
        raise ReviewBuildError("review build failed: result structure is malformed") from None


def _maximum_run(text: str, character: str) -> int:
    longest = 0
    current = 0
    for value in text:
        if value == character:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _fenced_block(text: str, language: str) -> str:
    fence = "`" * max(3, _maximum_run(text, "`") + 1)
    separator = "" if not text or text.endswith(("\n", "\r")) else "\n"
    return f"{fence}{language}\n{text}{separator}{fence}"


def _inline_code(value: object) -> str:
    text = str(value)
    fence = "`" * max(1, _maximum_run(text, "`") + 1)
    padding = " " if text.startswith(("`", " ")) or text.endswith(("`", " ")) else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def _quoted(value: str) -> str:
    return _inline_code(dumps(value, ensure_ascii=False))


def _ending_name(markdown: str) -> str:
    if not markdown:
        return "empty"
    if markdown.endswith("\r\n"):
        return "CRLF"
    if markdown.endswith("\n"):
        return "LF"
    if markdown.endswith("\r"):
        return "CR"
    return "none"


def _diff_record(record: str, header: bool) -> str:
    if header:
        return record
    if record.endswith("\r\n"):
        return f"{record[:-2]} ⟦CRLF⟧"
    if record.endswith("\n"):
        return f"{record[:-1]} ⟦LF⟧"
    if record.endswith("\r"):
        return f"{record[:-1]} ⟦CR⟧"
    return f"{record} ⟦NO EOL⟧"


def _render_unified_diff(review: ReviewDocument) -> str:
    if review.status is RunStatus.SUCCESS:
        tofile = "b/output.md"
    elif review.status is RunStatus.UNSTABLE:
        tofile = "b/unstable.partial.md"
    else:
        tofile = "b/failed.partial.md"
    records = tuple(
        unified_diff(
            review.input_markdown.splitlines(keepends=True),
            review.current_markdown.splitlines(keepends=True),
            fromfile="a/input.md",
            tofile=tofile,
            lineterm="",
        )
    )
    if not records:
        return f"--- a/input.md\n+++ {tofile}\n(no textual difference)"
    rendered = [
        _diff_record(record, header=index < 2 or record.startswith("@@"))
        for index, record in enumerate(records)
    ]
    return "\n".join(rendered)


def _append_source_section(parts: list[str], heading: str, markdown: str) -> None:
    parts.extend(
        (
            heading,
            "",
            f"- Python code points: {_inline_code(len(markdown))}",
            f"- Final line ending: {_inline_code(_ending_name(markdown))}",
            "",
            _fenced_block(markdown, "markdown"),
            "",
        )
    )


def render_markdown_report(review: ReviewDocument, *, residual_limit: int = 20) -> str:
    """把评审视图确定地编排成 Markdown 源码字符串。"""
    if not isinstance(review, ReviewDocument):
        raise TypeError("review must be a ReviewDocument")
    if type(residual_limit) is not int:
        raise TypeError("residual_limit must be an integer")
    if residual_limit < 0:
        raise ValueError("residual_limit must be non-negative")

    total_changes = sum(len(stage.changes) for stage in review.stages)
    parts = [
        "# mdpolish review report",
        "",
        f"- status: {_inline_code(review.status.value)}",
        f"- current_kind: {_inline_code(review.current_kind.value)}",
        f"- stages_complete: {_inline_code(str(review.stages_complete).lower())}",
        f"- input_sha256: {_inline_code(review.input_sha256)}",
        f"- current_sha256: {_inline_code(review.current_sha256)}",
        f"- completed_stages: {_inline_code(len(review.stages))}",
        f"- actual_changes: {_inline_code(total_changes)}",
        "",
        "## Modifiers",
        "",
    ]

    if review.modifiers:
        parts.extend(
            (
                "| position | modifier | version | transform stage | changes |",
                "| ---: | --- | --- | --- | ---: |",
            )
        )
        stages_by_position = {stage.modifier_position: stage for stage in review.stages}
        for position, modifier in enumerate(review.modifiers):
            stage = stages_by_position.get(position)
            stage_status = "completed" if stage is not None else "not completed"
            change_count = len(stage.changes) if stage is not None else 0
            parts.append(
                f"| {position} | {_inline_code(modifier.modifier_id)} | {_inline_code(modifier.version)} "
                f"| {stage_status} | {change_count} |"
            )
    else:
        parts.append("No modifier metadata was recorded.")
    parts.append("")

    _append_source_section(parts, "## Input Markdown", review.input_markdown)
    current_label = "successful output" if review.current_kind is ReviewCurrentKind.SUCCESS_OUTPUT else "partial output"
    _append_source_section(parts, f"## Current Markdown ({current_label})", review.current_markdown)

    parts.extend(("## Unified diff", "", _fenced_block(_render_unified_diff(review), "diff"), ""))
    parts.extend(("## Completed transform stages", ""))
    if not review.stages:
        parts.extend(("No transform stage can be proven complete.", ""))
    for stage in review.stages:
        parts.extend(
            (
                f"### Stage {stage.modifier_position}: {_inline_code(stage.modifier.modifier_id)}",
                "",
                f"- version: {_inline_code(stage.modifier.version)}",
                f"- before_sha256: {_inline_code(stage.before_sha256)}",
                f"- after_sha256: {_inline_code(stage.after_sha256)}",
                f"- changes: {_inline_code(len(stage.changes))}",
                "",
            )
        )
        if not stage.changes:
            parts.extend(("This modifier completed without applying a change.", ""))
        for change_index, review_change in enumerate(stage.changes, start=1):
            change = review_change.change
            parts.extend(
                (
                    f"#### Change {change_index}",
                    "",
                    f"- proposal_index: {_inline_code(change.proposal_ref.proposal_index)}",
                    f"- edit_index: {_inline_code(change.edit_index)}",
                    f"- reason: {_quoted(change.reason)}",
                    f"- location: line {_inline_code(review_change.location.line)}, "
                    f"column {_inline_code(review_change.location.column)}",
                    f"- span: [{_inline_code(change.span.start)}, {_inline_code(change.span.end)})",
                    "",
                    "##### Before",
                    "",
                    _fenced_block(change.before, "text"),
                    "",
                    "##### After",
                    "",
                    _fenced_block(change.after, "text"),
                    "",
                )
            )

    parts.extend(("## Errors", ""))
    if not review.errors:
        parts.extend(("No errors.", ""))
    else:
        for error in review.errors:
            parts.extend(
                (
                    f"- position {_inline_code(error.modifier_position)}, modifier {_inline_code(error.modifier_id)}, "
                    f"stage {_inline_code(error.stage.value)}, type {_inline_code(error.error_type)}: "
                    f"{_quoted(error.message)}",
                )
            )
        parts.append("")

    residuals = review.residual_proposals
    parts.extend(("## Residual proposals", "", f"- total: {_inline_code(len(residuals))}", ""))
    for residual_index, residual in enumerate(residuals[:residual_limit], start=1):
        proposal = residual.proposal
        parts.extend(
            (
                f"### Residual {residual_index}",
                "",
                f"- modifier: {_inline_code(residual.modifier_id)}",
                f"- version: {_inline_code(residual.modifier_version)}",
                f"- modifier_position: {_inline_code(residual.modifier_position)}",
                f"- proposal_index: {_inline_code(residual.proposal_ref.proposal_index)}",
                f"- reason: {_quoted(proposal.reason)}",
                f"- edits: {_inline_code(len(proposal.edits))}",
                "",
            )
        )
        for edit_index, edit in enumerate(proposal.edits):
            parts.append(
                f"  - edit {_inline_code(edit_index)}: span [{_inline_code(edit.span.start)}, "
                f"{_inline_code(edit.span.end)}), expected length {_inline_code(len(edit.expected_text))}, "
                f"replacement length {_inline_code(len(edit.replacement))}"
            )
        parts.append("")
    omitted = len(residuals) - min(len(residuals), residual_limit)
    if omitted:
        parts.extend((f"Omitted residual proposals: {_inline_code(omitted)}.", ""))

    return "\n".join(parts)


__all__ = [
    "ReviewBuildError",
    "ReviewChange",
    "ReviewCurrentKind",
    "ReviewDocument",
    "ReviewLocation",
    "ReviewStage",
    "build_review_document",
    "render_markdown_report",
]
