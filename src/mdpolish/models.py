"""Immutable values shared by the mdpolish core."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from string import hexdigits
from typing import TypeAlias

ParameterValue: TypeAlias = (
    str
    | int
    | float
    | bool
    | tuple["ParameterValue", ...]
    | tuple[tuple[str, "ParameterValue"], ...]
    | None
)
Parameters: TypeAlias = tuple[tuple[str, ParameterValue], ...]


def markdown_sha256(markdown: str) -> str:
    """Return the authoritative digest for a Markdown string."""
    if not isinstance(markdown, str):
        raise TypeError("markdown must be a string")
    return sha256(markdown.encode("utf-8")).hexdigest()


def _require_sha256(value: str, field_name: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in hexdigits for character in value)
        or value.lower() != value
    ):
        raise ValueError(f"{field_name} must be a lowercase SHA-256 digest")


def _require_nonempty(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")


@dataclass(frozen=True, slots=True)
class DocumentSnapshot:
    """An exact Markdown string and its library-computed digest."""

    markdown: str
    sha256: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "sha256", markdown_sha256(self.markdown))


@dataclass(frozen=True, slots=True, order=True)
class TextSpan:
    """A half-open range using Python string indexes."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if type(self.start) is not int or type(self.end) is not int:
            raise TypeError("span indexes must be integers")
        if self.start < 0 or self.end < self.start:
            raise ValueError("span must satisfy 0 <= start <= end")

    @property
    def is_empty(self) -> bool:
        return self.start == self.end


@dataclass(frozen=True, slots=True)
class TextEdit:
    """An exact replacement bound to one document snapshot."""

    snapshot_sha256: str
    span: TextSpan
    expected_text: str
    replacement: str

    def __post_init__(self) -> None:
        _require_sha256(self.snapshot_sha256, "snapshot_sha256")
        if not isinstance(self.span, TextSpan):
            raise TypeError("span must be a TextSpan")
        if not isinstance(self.expected_text, str) or not isinstance(self.replacement, str):
            raise TypeError("expected_text and replacement must be strings")
        if len(self.expected_text) != self.span.end - self.span.start:
            raise ValueError("expected_text length must equal the span length")
        if self.expected_text == self.replacement:
            raise ValueError("a text edit must change the content")


@dataclass(frozen=True, slots=True)
class ProposedChange:
    """One atomic, automatically applicable action proposed by a modifier."""

    snapshot_sha256: str
    reason: str
    edits: tuple[TextEdit, ...]

    def __post_init__(self) -> None:
        _require_sha256(self.snapshot_sha256, "snapshot_sha256")
        _require_nonempty(self.reason, "reason")
        if not isinstance(self.edits, tuple) or not self.edits:
            raise ValueError("edits must be a non-empty tuple")
        for edit in self.edits:
            if not isinstance(edit, TextEdit):
                raise TypeError("edits must contain only TextEdit values")
            if edit.snapshot_sha256 != self.snapshot_sha256:
                raise ValueError("an edit digest must match its proposal digest")


@dataclass(frozen=True, slots=True)
class ModifierInfo:
    """Validated, immutable modifier metadata recorded in a run."""

    modifier_id: str
    version: str
    parameters: Parameters
    applicability: str


@dataclass(frozen=True, slots=True)
class ProposalReference:
    """A deterministic reference scoped to one transform result."""

    modifier_position: int
    snapshot_sha256: str
    proposal_index: int

    def __post_init__(self) -> None:
        if type(self.modifier_position) is not int or self.modifier_position < 0:
            raise ValueError("modifier_position must be a non-negative integer")
        if type(self.proposal_index) is not int or self.proposal_index < 0:
            raise ValueError("proposal_index must be a non-negative integer")
        _require_sha256(self.snapshot_sha256, "snapshot_sha256")


@dataclass(frozen=True, slots=True)
class Change:
    """One text edit that was actually applied."""

    modifier_id: str
    modifier_version: str
    modifier_position: int
    proposal_ref: ProposalReference
    edit_index: int
    reason: str
    span: TextSpan
    before: str
    after: str
    before_sha256: str
    after_sha256: str


@dataclass(frozen=True, slots=True)
class ResidualProposal:
    """A valid proposal found by the final read-only stability review."""

    modifier_id: str
    modifier_version: str
    modifier_position: int
    proposal_ref: ProposalReference
    proposal: ProposedChange


class RunStatus(StrEnum):
    """The terminal status of a pipeline transform."""

    SUCCESS = "success"
    FAILED = "failed"
    UNSTABLE = "unstable"


class ErrorStage(StrEnum):
    """The pipeline phase in which an error occurred."""

    PREFLIGHT = "preflight"
    TRANSFORM = "transform"
    FINAL_REVIEW = "final_review"


@dataclass(frozen=True, slots=True)
class RunError:
    """A source-safe modifier, contract, or edit error."""

    modifier_id: str
    modifier_version: str
    modifier_position: int
    stage: ErrorStage
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class TransformResult:
    """The immutable result of one transform and its final review."""

    status: RunStatus
    input_sha256: str
    current_sha256: str
    modifiers: tuple[ModifierInfo, ...] = ()
    changes: tuple[Change, ...] = ()
    errors: tuple[RunError, ...] = ()
    residual_proposals: tuple[ResidualProposal, ...] = ()
    output_markdown: str | None = None
    partial_markdown: str | None = None

    def __post_init__(self) -> None:
        _require_sha256(self.input_sha256, "input_sha256")
        _require_sha256(self.current_sha256, "current_sha256")
        if not isinstance(self.status, RunStatus):
            raise TypeError("status must be a RunStatus")
        for field_name in ("modifiers", "changes", "errors", "residual_proposals"):
            if not isinstance(getattr(self, field_name), tuple):
                raise TypeError(f"{field_name} must be a tuple")

        current_markdown = self.output_markdown if self.status is RunStatus.SUCCESS else self.partial_markdown
        if current_markdown is None or markdown_sha256(current_markdown) != self.current_sha256:
            raise ValueError("the current Markdown must match current_sha256")

        if self.status is RunStatus.SUCCESS:
            if self.partial_markdown is not None or self.errors or self.residual_proposals:
                raise ValueError("a successful result cannot contain partial output, errors, or residual proposals")
        elif self.status is RunStatus.FAILED:
            if self.output_markdown is not None or not self.errors:
                raise ValueError("a failed result requires errors and cannot contain successful output")
        elif self.status is RunStatus.UNSTABLE:
            if self.output_markdown is not None or self.errors or not self.residual_proposals:
                raise ValueError("an unstable result requires residual proposals and cannot contain output or errors")
