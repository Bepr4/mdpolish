"""Sequential modifier orchestration and final stability review."""

from __future__ import annotations

from collections.abc import Iterable

from mdpolish.edits import apply_modifier_batch, validate_modifier_batch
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
    TransformResult,
)
from mdpolish.modifier import Modifier, ModifierContractError, collect_proposals


class PipelineContractError(ValueError):
    """A pipeline composition does not satisfy the approved contract."""


class Pipeline:
    """Run selected modifiers once, then review the final snapshot for stability."""

    def __init__(self, modifiers: Iterable[Modifier]) -> None:
        self._modifiers = tuple(modifiers)

    @property
    def modifiers(self) -> tuple[Modifier, ...]:
        return self._modifiers

    def transform(self, markdown: str) -> TransformResult:
        input_snapshot = DocumentSnapshot(markdown)
        modifier_infos, preflight_error = self._preflight_modifiers()
        if preflight_error is not None:
            return self._failed_result(
                input_snapshot=input_snapshot,
                current_snapshot=input_snapshot,
                modifier_infos=modifier_infos,
                changes=(),
                errors=(preflight_error,),
            )

        current_snapshot = input_snapshot
        changes: list[Change] = []
        for position, (modifier, expected_info) in enumerate(zip(self._modifiers, modifier_infos, strict=True)):
            current_info, metadata_error = self._current_modifier_info(
                modifier=modifier,
                expected_info=expected_info,
                position=position,
                stage=ErrorStage.TRANSFORM,
            )
            if metadata_error is not None:
                return self._failed_result(
                    input_snapshot=input_snapshot,
                    current_snapshot=current_snapshot,
                    modifier_infos=modifier_infos,
                    changes=tuple(changes),
                    errors=(metadata_error,),
                )

            proposals, proposal_error = self._proposals(
                modifier=modifier,
                modifier_info=current_info,
                position=position,
                stage=ErrorStage.TRANSFORM,
                snapshot=current_snapshot,
            )
            if proposal_error is not None:
                return self._failed_result(
                    input_snapshot=input_snapshot,
                    current_snapshot=current_snapshot,
                    modifier_infos=modifier_infos,
                    changes=tuple(changes),
                    errors=(proposal_error,),
                )

            _, metadata_error = self._current_modifier_info(
                modifier=modifier,
                expected_info=expected_info,
                position=position,
                stage=ErrorStage.TRANSFORM,
            )
            if metadata_error is not None:
                return self._failed_result(
                    input_snapshot=input_snapshot,
                    current_snapshot=current_snapshot,
                    modifier_infos=modifier_infos,
                    changes=tuple(changes),
                    errors=(metadata_error,),
                )

            try:
                applied_batch = apply_modifier_batch(
                    snapshot=current_snapshot,
                    proposals=proposals,
                    modifier=current_info,
                    modifier_position=position,
                )
            except Exception as error:
                return self._failed_result(
                    input_snapshot=input_snapshot,
                    current_snapshot=current_snapshot,
                    modifier_infos=modifier_infos,
                    changes=tuple(changes),
                    errors=(
                        self._run_error(
                            modifier_info=current_info,
                            position=position,
                            stage=ErrorStage.TRANSFORM,
                            error=error,
                            unexpected_message="modifier edit batch does not satisfy the edit contract",
                        ),
                    ),
                )

            current_snapshot = applied_batch.snapshot
            changes.extend(applied_batch.changes)

        review_errors: list[RunError] = []
        residual_proposals: list[ResidualProposal] = []
        for position, (modifier, expected_info) in enumerate(zip(self._modifiers, modifier_infos, strict=True)):
            current_info, metadata_error = self._current_modifier_info(
                modifier=modifier,
                expected_info=expected_info,
                position=position,
                stage=ErrorStage.FINAL_REVIEW,
            )
            if metadata_error is not None:
                review_errors.append(metadata_error)
                continue

            proposals, proposal_error = self._proposals(
                modifier=modifier,
                modifier_info=current_info,
                position=position,
                stage=ErrorStage.FINAL_REVIEW,
                snapshot=current_snapshot,
            )
            if proposal_error is not None:
                review_errors.append(proposal_error)
                continue

            _, metadata_error = self._current_modifier_info(
                modifier=modifier,
                expected_info=expected_info,
                position=position,
                stage=ErrorStage.FINAL_REVIEW,
            )
            if metadata_error is not None:
                review_errors.append(metadata_error)
                continue

            try:
                validate_modifier_batch(current_snapshot, proposals)
            except Exception as error:
                review_errors.append(
                    self._run_error(
                        modifier_info=current_info,
                        position=position,
                        stage=ErrorStage.FINAL_REVIEW,
                        error=error,
                        unexpected_message="modifier edit batch does not satisfy the edit contract",
                    )
                )
                continue

            residual_proposals.extend(
                ResidualProposal(
                    modifier_id=current_info.modifier_id,
                    modifier_version=current_info.version,
                    modifier_position=position,
                    proposal_ref=ProposalReference(
                        modifier_position=position,
                        snapshot_sha256=current_snapshot.sha256,
                        proposal_index=proposal_index,
                    ),
                    proposal=proposal,
                )
                for proposal_index, proposal in enumerate(proposals)
            )

        if review_errors:
            return self._failed_result(
                input_snapshot=input_snapshot,
                current_snapshot=current_snapshot,
                modifier_infos=modifier_infos,
                changes=tuple(changes),
                errors=tuple(review_errors),
                residual_proposals=tuple(residual_proposals),
            )
        if residual_proposals:
            return TransformResult(
                status=RunStatus.UNSTABLE,
                input_sha256=input_snapshot.sha256,
                current_sha256=current_snapshot.sha256,
                modifiers=modifier_infos,
                changes=tuple(changes),
                residual_proposals=tuple(residual_proposals),
                partial_markdown=current_snapshot.markdown,
            )
        return TransformResult(
            status=RunStatus.SUCCESS,
            input_sha256=input_snapshot.sha256,
            current_sha256=current_snapshot.sha256,
            modifiers=modifier_infos,
            changes=tuple(changes),
            output_markdown=current_snapshot.markdown,
        )

    def _preflight_modifiers(self) -> tuple[tuple[ModifierInfo, ...], RunError | None]:
        modifier_infos: list[ModifierInfo] = []
        seen_ids: set[str] = set()
        for position, modifier in enumerate(self._modifiers):
            if not isinstance(modifier, Modifier):
                error = ModifierContractError("pipeline entries must be Modifier instances")
                return tuple(modifier_infos), self._run_error(
                    modifier_info=None,
                    position=position,
                    stage=ErrorStage.TRANSFORM,
                    error=error,
                    unexpected_message="a pipeline entry is not a Modifier instance",
                )
            try:
                modifier_info = modifier._info()
            except Exception as error:
                return tuple(modifier_infos), self._run_error(
                    modifier_info=None,
                    position=position,
                    stage=ErrorStage.TRANSFORM,
                    error=error,
                    unexpected_message="modifier metadata does not satisfy the modifier contract",
                )
            modifier_infos.append(modifier_info)
            if modifier_info.modifier_id in seen_ids:
                duplicate_error = PipelineContractError("pipeline modifier_id values must be unique")
                return tuple(modifier_infos), self._run_error(
                    modifier_info=modifier_info,
                    position=position,
                    stage=ErrorStage.TRANSFORM,
                    error=duplicate_error,
                    unexpected_message="pipeline modifier_id values must be unique",
                )
            seen_ids.add(modifier_info.modifier_id)
        return tuple(modifier_infos), None

    def _current_modifier_info(
        self,
        modifier: Modifier,
        expected_info: ModifierInfo,
        position: int,
        stage: ErrorStage,
    ) -> tuple[ModifierInfo, RunError | None]:
        try:
            current_info = modifier._info()
            if current_info != expected_info:
                raise ModifierContractError("modifier metadata changed during pipeline execution")
        except Exception as error:
            return expected_info, self._run_error(
                modifier_info=expected_info,
                position=position,
                stage=stage,
                error=error,
                unexpected_message="modifier metadata does not satisfy the modifier contract",
            )
        return current_info, None

    def _proposals(
        self,
        modifier: Modifier,
        modifier_info: ModifierInfo,
        position: int,
        stage: ErrorStage,
        snapshot: DocumentSnapshot,
    ) -> tuple[tuple[ProposedChange, ...], RunError | None]:
        try:
            proposals = collect_proposals(modifier, snapshot)
        except Exception as error:
            return (), self._run_error(
                modifier_info=modifier_info,
                position=position,
                stage=stage,
                error=error,
                unexpected_message="modifier could not produce contract-valid proposals",
            )
        return proposals, None

    @staticmethod
    def _run_error(
        modifier_info: ModifierInfo | None,
        position: int,
        stage: ErrorStage,
        error: Exception,
        unexpected_message: str,
    ) -> RunError:
        return RunError(
            modifier_id=modifier_info.modifier_id if modifier_info is not None else "<invalid>",
            modifier_version=modifier_info.version if modifier_info is not None else "<invalid>",
            modifier_position=position,
            stage=stage,
            error_type=type(error).__name__,
            message=unexpected_message,
        )

    @staticmethod
    def _failed_result(
        input_snapshot: DocumentSnapshot,
        current_snapshot: DocumentSnapshot,
        modifier_infos: tuple[ModifierInfo, ...],
        changes: tuple[Change, ...],
        errors: tuple[RunError, ...],
        residual_proposals: tuple[ResidualProposal, ...] = (),
    ) -> TransformResult:
        return TransformResult(
            status=RunStatus.FAILED,
            input_sha256=input_snapshot.sha256,
            current_sha256=current_snapshot.sha256,
            modifiers=modifier_infos,
            changes=changes,
            errors=errors,
            residual_proposals=residual_proposals,
            partial_markdown=current_snapshot.markdown,
        )
