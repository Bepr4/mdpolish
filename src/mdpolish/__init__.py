"""Approved public API for the first mdpolish in-memory core."""

from mdpolish.component import Component, ComponentContractError
from mdpolish.edits import AppliedBatch, EditValidationError, apply_component_batch, validate_component_batch
from mdpolish.models import (
    Change,
    ComponentInfo,
    DocumentSnapshot,
    ErrorStage,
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
from mdpolish.pipeline import Pipeline, PipelineContractError

__all__ = [
    "AppliedBatch",
    "Change",
    "Component",
    "ComponentContractError",
    "ComponentInfo",
    "DocumentSnapshot",
    "EditValidationError",
    "ErrorStage",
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
    "apply_component_batch",
    "markdown_sha256",
    "validate_component_batch",
]
