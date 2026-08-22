"""Pure JSON and diff representations for local experiment results."""

from __future__ import annotations

import json
from dataclasses import dataclass
from difflib import unified_diff
from typing import TypeAlias

from mdpolish.models import (
    Change,
    ComponentInfo,
    ParameterValue,
    ProposedChange,
    ResidualProposal,
    RunError,
    RunStatus,
    TextEdit,
    TransformResult,
    markdown_sha256,
)

JsonValue: TypeAlias = bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"] | None
JsonObject: TypeAlias = dict[str, JsonValue]


class ReportingError(ValueError):
    """A core result cannot be represented without losing its audit contract."""


@dataclass(frozen=True, slots=True)
class DocumentReport:
    """Rendered artifacts and index facts for one document result."""

    document_id: str
    source_label: str
    status: RunStatus
    input_sha256: str
    current_sha256: str
    change_count: int
    result_json: bytes
    cleaned_markdown: bytes | None
    diff: bytes | None


def _parameter_value_json(value: ParameterValue) -> JsonValue:
    if isinstance(value, tuple):
        return [_parameter_value_json(item) for item in value]
    return value


def component_info_json(component: ComponentInfo) -> JsonObject:
    """Represent validated component metadata without changing tuple order."""
    parameters: list[JsonValue] = []
    for name, value in component.parameters:
        parameters.append([name, _parameter_value_json(value)])
    return {
        "component_id": component.component_id,
        "version": component.version,
        "parameters": parameters,
        "applicability": component.applicability,
    }


def _proposal_reference_json(change: Change) -> JsonObject:
    reference = change.proposal_ref
    return {
        "component_position": reference.component_position,
        "snapshot_sha256": reference.snapshot_sha256,
        "proposal_index": reference.proposal_index,
    }


def _text_edit_json(edit: TextEdit) -> JsonObject:
    return {
        "snapshot_sha256": edit.snapshot_sha256,
        "span": {"start": edit.span.start, "end": edit.span.end},
        "expected_text": edit.expected_text,
        "replacement": edit.replacement,
    }


def _proposed_change_json(proposal: ProposedChange) -> JsonObject:
    edits: list[JsonValue] = [_text_edit_json(edit) for edit in proposal.edits]
    return {
        "snapshot_sha256": proposal.snapshot_sha256,
        "reason": proposal.reason,
        "edits": edits,
    }


def _residual_proposal_json(residual: ResidualProposal) -> JsonObject:
    reference = residual.proposal_ref
    return {
        "component_id": residual.component_id,
        "component_version": residual.component_version,
        "component_position": residual.component_position,
        "proposal_ref": {
            "component_position": reference.component_position,
            "snapshot_sha256": reference.snapshot_sha256,
            "proposal_index": reference.proposal_index,
        },
        "proposal": _proposed_change_json(residual.proposal),
    }


def _run_error_json(error: RunError) -> JsonObject:
    return {
        "component_id": error.component_id,
        "component_version": error.component_version,
        "component_position": error.component_position,
        "stage": error.stage.value,
        "error_type": error.error_type,
        "message": error.message,
    }


def _line_column(markdown: str, offset: int) -> tuple[int, int]:
    if offset < 0 or offset > len(markdown):
        raise ReportingError("a change offset is outside its recorded snapshot")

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


def _validate_change_identity(change: Change, components: tuple[ComponentInfo, ...]) -> None:
    if change.component_position < 0 or change.component_position >= len(components):
        raise ReportingError("a change has no matching component position")
    component = components[change.component_position]
    if change.component_id != component.component_id or change.component_version != component.version:
        raise ReportingError("a change identity does not match the recorded component")
    if change.proposal_ref.component_position != change.component_position:
        raise ReportingError("a change proposal reference has the wrong component position")
    if change.proposal_ref.snapshot_sha256 != change.before_sha256:
        raise ReportingError("a change proposal reference targets the wrong snapshot")


def _replay_changes(input_markdown: str, result: TransformResult) -> tuple[tuple[tuple[int, int], ...], str]:
    if markdown_sha256(input_markdown) != result.input_sha256:
        raise ReportingError("input Markdown does not match the transform result")

    current = input_markdown
    locations: list[tuple[int, int]] = []
    cursor = 0
    while cursor < len(result.changes):
        first = result.changes[cursor]
        batch_key = (first.component_position, first.before_sha256, first.after_sha256)
        batch: list[Change] = []
        while cursor < len(result.changes):
            candidate = result.changes[cursor]
            candidate_key = (candidate.component_position, candidate.before_sha256, candidate.after_sha256)
            if candidate_key != batch_key:
                break
            batch.append(candidate)
            cursor += 1

        if markdown_sha256(current) != first.before_sha256:
            raise ReportingError("a change batch does not follow the recorded snapshot chain")

        for change in batch:
            _validate_change_identity(change, result.components)
            if change.before_sha256 != first.before_sha256 or change.after_sha256 != first.after_sha256:
                raise ReportingError("a change batch contains inconsistent snapshot hashes")
            if change.span.end > len(current):
                raise ReportingError("a change span is outside its recorded snapshot")
            if len(change.before) != change.span.end - change.span.start:
                raise ReportingError("a change before value does not match its span length")
            if current[change.span.start : change.span.end] != change.before:
                raise ReportingError("a change before value does not match its recorded snapshot")
            locations.append(_line_column(current, change.span.start))

        application_order = sorted(
            batch,
            key=lambda change: (
                change.span.start,
                change.span.end,
                change.proposal_ref.proposal_index,
                change.edit_index,
            ),
            reverse=True,
        )
        for change in application_order:
            current = current[: change.span.start] + change.after + current[change.span.end :]
        if markdown_sha256(current) != first.after_sha256:
            raise ReportingError("replayed changes do not produce the recorded batch hash")

    current_markdown = result.output_markdown if result.status is RunStatus.SUCCESS else result.partial_markdown
    if current_markdown is None:
        raise ReportingError("a transform result does not contain its status-specific Markdown")
    if current != current_markdown or markdown_sha256(current) != result.current_sha256:
        raise ReportingError("replayed changes do not produce the transform result's current snapshot")
    return tuple(locations), current


def _change_json(change: Change, location: tuple[int, int]) -> JsonObject:
    line, column = location
    return {
        "component_id": change.component_id,
        "component_version": change.component_version,
        "component_position": change.component_position,
        "proposal_ref": _proposal_reference_json(change),
        "edit_index": change.edit_index,
        "reason": change.reason,
        "span": {"start": change.span.start, "end": change.span.end},
        "location": {"line": line, "column": column},
        "before": change.before,
        "after": change.after,
        "before_sha256": change.before_sha256,
        "after_sha256": change.after_sha256,
    }


def encode_json(payload: JsonObject) -> bytes:
    """Encode a schema object using the approved stable local representation."""
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build_unified_diff(document_id: str, before: str, after: str) -> bytes:
    """Build the human review view using logical document names only."""
    if before == after:
        return b""
    lines = unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{document_id}.md",
        tofile=f"b/{document_id}.md",
        n=3,
        lineterm="\n",
    )
    normalized: list[str] = []
    line_endings = ("\r\n", "\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
    for line in lines:
        for ending in line_endings:
            if line.endswith(ending):
                normalized.append(line[: -len(ending)] + "\n")
                break
        else:
            normalized.append(line + "\n\\ No newline at end of file\n")
    return "".join(normalized).encode("utf-8")


def build_document_report(
    *,
    document_id: str,
    source_label: str,
    input_markdown: str,
    result: TransformResult,
) -> DocumentReport:
    """Render one core result after replaying and verifying every applied batch."""
    locations, current_markdown = _replay_changes(input_markdown, result)
    changes: list[JsonValue] = [
        _change_json(change, location) for change, location in zip(result.changes, locations, strict=True)
    ]
    errors: list[JsonValue] = [_run_error_json(error) for error in result.errors]
    residual_proposals: list[JsonValue] = [
        _residual_proposal_json(residual) for residual in result.residual_proposals
    ]

    if result.status is RunStatus.SUCCESS:
        cleaned_path: JsonValue = "cleaned.md"
        diff_path: JsonValue = "changes.diff"
        cleaned_markdown = current_markdown.encode("utf-8")
        diff = build_unified_diff(document_id, input_markdown, current_markdown)
    else:
        cleaned_path = None
        diff_path = None
        cleaned_markdown = None
        diff = None

    payload: JsonObject = {
        "schema_version": 1,
        "document": {
            "document_id": document_id,
            "source_label": source_label,
        },
        "status": result.status.value,
        "input_sha256": result.input_sha256,
        "current_sha256": result.current_sha256,
        "changes": changes,
        "errors": errors,
        "residual_proposals": residual_proposals,
        "output": {
            "cleaned_path": cleaned_path,
            "diff_path": diff_path,
        },
    }
    return DocumentReport(
        document_id=document_id,
        source_label=source_label,
        status=result.status,
        input_sha256=result.input_sha256,
        current_sha256=result.current_sha256,
        change_count=len(result.changes),
        result_json=encode_json(payload),
        cleaned_markdown=cleaned_markdown,
        diff=diff,
    )
