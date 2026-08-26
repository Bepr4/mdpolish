"""Public API for the project-independent mdpolish in-memory core."""

from mdpolish.edits import AppliedBatch, EditValidationError, apply_modifier_batch, validate_modifier_batch
from mdpolish.models import (
    Change,
    DocumentSnapshot,
    ErrorStage,
    ModifierInfo,
    ProposalReference,
    ProposedChange,
    ResidualProposal,
    RunError,
    RunStatus,
    TextEdit,
    TextSpan,
    TransformResult,
    markdown_sha256,
)
from mdpolish.modifier import Modifier, ModifierContractError, ModifierFunction
from mdpolish.pipeline import Pipeline, PipelineContractError
from mdpolish.regex import regex_replace

__all__ = [
    "AppliedBatch",
    "Change",
    "DocumentSnapshot",
    "EditValidationError",
    "ErrorStage",
    "Modifier",
    "ModifierContractError",
    "ModifierFunction",
    "ModifierInfo",
    "Pipeline",
    "PipelineContractError",
    "ProposalReference",
    "ProposedChange",
    "ResidualProposal",
    "RunError",
    "RunStatus",
    "TextEdit",
    "TextSpan",
    "TransformResult",
    "apply_modifier_batch",
    "markdown_sha256",
    "regex_replace",
    "validate_modifier_batch",
]
