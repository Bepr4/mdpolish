"""Explicit local file experiments built around the in-memory pipeline."""

from __future__ import annotations

import platform as platform_module
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from mdpolish.artifact_store import StoredDocument, publish_run
from mdpolish.models import ComponentInfo, RunStatus, markdown_sha256
from mdpolish.pipeline import Pipeline
from mdpolish.reporting import (
    DocumentReport,
    JsonObject,
    JsonValue,
    build_document_report,
    component_info_json,
    encode_json,
)

_SAFE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_UTC_OFFSET_PATTERN = re.compile(r"^[+-][0-9]{2}:[0-9]{2}$")


class ExperimentError(RuntimeError):
    """A local experiment cannot be completed without violating its contract."""


@dataclass(frozen=True, slots=True)
class InputDocument:
    """One explicitly selected local Markdown input."""

    document_id: str
    source_path: Path
    source_label: str


@dataclass(frozen=True, slots=True)
class ToolMetadata:
    """Source-safe tool and environment facts for a run manifest."""

    name: str
    package_version: str
    python_version: str
    platform: str
    git_commit: str | None
    git_dirty: bool | None


@dataclass(frozen=True, slots=True)
class ExperimentResult:
    """Non-sensitive terminal summary of one published local run."""

    run_directory: Path
    status: RunStatus
    document_count: int
    success_count: int
    failed_count: int
    unstable_count: int
    change_count: int


@dataclass(frozen=True, slots=True)
class _PreparedDocument:
    input: InputDocument
    resolved_path: Path
    source_bytes: bytes
    markdown: str
    input_sha256: str


def _safe_identifier(value: str, field_name: str) -> None:
    if not isinstance(value, str) or _SAFE_ID_PATTERN.fullmatch(value) is None or ".." in value:
        raise ExperimentError(f"{field_name} must be a safe lowercase identifier")


def _run_git(repository_root: Path, *arguments: str) -> str | None:
    try:
        completed = subprocess.run(
            ("git", *arguments),
            cwd=repository_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def collect_tool_metadata(repository_root: Path) -> ToolMetadata:
    """Collect only the reproducibility facts approved for the manifest."""
    if not isinstance(repository_root, Path):
        raise TypeError("repository_root must be a Path")
    try:
        package_version = version("mdpolish")
    except PackageNotFoundError:
        package_version = "uninstalled"

    git_commit = _run_git(repository_root, "rev-parse", "HEAD")
    git_status = _run_git(repository_root, "status", "--porcelain")
    return ToolMetadata(
        name="mdpolish",
        package_version=package_version,
        python_version=platform_module.python_version(),
        platform=f"{sys.platform}-{platform_module.machine()}",
        git_commit=git_commit,
        git_dirty=None if git_status is None else bool(git_status),
    )


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ExperimentError("experiment timestamps must be timezone-aware")
    utc_value = value.astimezone(UTC)
    return utc_value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _utc_offset_text(value: datetime) -> str:
    offset = value.utcoffset()
    if offset is None:
        raise ExperimentError("experiment timestamps must be timezone-aware")
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    absolute_minutes = abs(total_minutes)
    hours, minutes = divmod(absolute_minutes, 60)
    text = f"{sign}{hours:02d}:{minutes:02d}"
    if _UTC_OFFSET_PATTERN.fullmatch(text) is None or hours > 23 or minutes > 59:
        raise ExperimentError("the experiment UTC offset cannot be represented safely")
    return text


def _prepare_documents(
    documents: tuple[InputDocument, ...],
    *,
    final_directory: Path,
) -> tuple[_PreparedDocument, ...]:
    if not isinstance(documents, tuple) or not documents:
        raise ExperimentError("documents must be a non-empty tuple")

    seen_ids: set[str] = set()
    seen_paths: set[Path] = set()
    prepared: list[_PreparedDocument] = []
    final_resolved = final_directory.resolve(strict=False)
    for document in documents:
        if not isinstance(document, InputDocument):
            raise ExperimentError("documents must contain only InputDocument values")
        _safe_identifier(document.document_id, "document_id")
        if document.document_id in seen_ids:
            raise ExperimentError("document_id values must be unique")
        seen_ids.add(document.document_id)
        if not isinstance(document.source_path, Path):
            raise ExperimentError("source_path must be a Path")
        if (
            not isinstance(document.source_label, str)
            or not document.source_label.strip()
            or "\0" in document.source_label
        ):
            raise ExperimentError("source_label must be a non-empty display string")

        try:
            resolved_path = document.source_path.resolve(strict=True)
        except OSError as error:
            raise ExperimentError(f"input file cannot be resolved: {document.source_label}") from error
        if not resolved_path.is_file():
            raise ExperimentError(f"input path is not a regular file: {document.source_label}")
        if resolved_path in seen_paths:
            raise ExperimentError("source_path values must be unique")
        seen_paths.add(resolved_path)
        if (
            resolved_path == final_resolved
            or final_resolved in resolved_path.parents
            or resolved_path in final_resolved.parents
        ):
            raise ExperimentError("an input file and target run directory cannot overlap")

        try:
            source_bytes = resolved_path.read_bytes()
            markdown = source_bytes.decode("utf-8", errors="strict")
        except (OSError, UnicodeDecodeError) as error:
            raise ExperimentError(f"input file must be readable strict UTF-8: {document.source_label}") from error
        input_sha256 = sha256(source_bytes).hexdigest()
        if markdown_sha256(markdown) != input_sha256:
            raise ExperimentError("decoded Markdown does not reproduce the input byte hash")
        prepared.append(
            _PreparedDocument(
                input=document,
                resolved_path=resolved_path,
                source_bytes=source_bytes,
                markdown=markdown,
                input_sha256=input_sha256,
            )
        )
    return tuple(prepared)


def _overall_status(reports: tuple[DocumentReport, ...]) -> RunStatus:
    if any(report.status is RunStatus.FAILED for report in reports):
        return RunStatus.FAILED
    if any(report.status is RunStatus.UNSTABLE for report in reports):
        return RunStatus.UNSTABLE
    return RunStatus.SUCCESS


def _document_index(report: DocumentReport) -> JsonObject:
    base = f"documents/{report.document_id}"
    return {
        "document_id": report.document_id,
        "source_label": report.source_label,
        "status": report.status.value,
        "input_sha256": report.input_sha256,
        "current_sha256": report.current_sha256,
        "change_count": report.change_count,
        "result_path": f"{base}/result.json",
        "cleaned_path": f"{base}/cleaned.md" if report.status is RunStatus.SUCCESS else None,
        "diff_path": f"{base}/changes.diff" if report.status is RunStatus.SUCCESS else None,
    }


def _manifest_payload(
    *,
    run_id: str,
    run_date: str,
    utc_offset: str,
    started_at: datetime,
    completed_at: datetime,
    tool: ToolMetadata,
    components: tuple[ComponentInfo, ...],
    reports: tuple[DocumentReport, ...],
) -> JsonObject:
    status = _overall_status(reports)
    component_values: list[JsonValue] = [component_info_json(component) for component in components]
    document_values: list[JsonValue] = [_document_index(report) for report in reports]
    success_count = sum(report.status is RunStatus.SUCCESS for report in reports)
    failed_count = sum(report.status is RunStatus.FAILED for report in reports)
    unstable_count = sum(report.status is RunStatus.UNSTABLE for report in reports)
    change_count = sum(report.change_count for report in reports)
    retention_until = completed_at.astimezone(UTC) + timedelta(days=30)
    return {
        "schema_version": 1,
        "run": {
            "run_id": run_id,
            "run_date": run_date,
            "utc_offset": utc_offset,
            "status": status.value,
            "started_at_utc": _utc_text(started_at),
            "completed_at_utc": _utc_text(completed_at),
            "retention_until": _utc_text(retention_until),
        },
        "tool": {
            "name": tool.name,
            "package_version": tool.package_version,
            "python_version": tool.python_version,
            "platform": tool.platform,
            "git_commit": tool.git_commit,
            "git_dirty": tool.git_dirty,
        },
        "pipeline": {"components": component_values},
        "documents": document_values,
        "summary": {
            "document_count": len(reports),
            "success_count": success_count,
            "failed_count": failed_count,
            "unstable_count": unstable_count,
            "change_count": change_count,
        },
    }


def _review_locator_payload(
    *,
    run_id: str,
    run_directory: Path,
    documents: tuple[_PreparedDocument, ...],
) -> JsonObject:
    document_values: list[JsonValue] = [
        {
            "document_id": document.input.document_id,
            "source_path": str(document.resolved_path),
            "input_sha256": document.input_sha256,
        }
        for document in documents
    ]
    return {
        "schema_version": 1,
        "run": {
            "run_id": run_id,
            "run_directory": str(run_directory.resolve(strict=False)),
            "manifest_path": "manifest.json",
        },
        "documents": document_values,
    }


def run_experiment(
    *,
    pipeline: Pipeline,
    documents: tuple[InputDocument, ...],
    run_id: str,
    artifacts_root: Path,
    started_at: datetime,
    tool: ToolMetadata,
    completed_at: datetime | None = None,
) -> ExperimentResult:
    """Run explicit inputs and publish one complete private artifact directory."""
    if not isinstance(pipeline, Pipeline):
        raise TypeError("pipeline must be a Pipeline")
    _safe_identifier(run_id, "run_id")
    if not isinstance(artifacts_root, Path):
        raise TypeError("artifacts_root must be a Path")
    if not isinstance(tool, ToolMetadata):
        raise TypeError("tool must be ToolMetadata")
    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ExperimentError("started_at must be timezone-aware")

    run_date = started_at.date().isoformat()
    utc_offset = _utc_offset_text(started_at)
    final_directory = artifacts_root / run_date / "runs" / run_id
    if final_directory.exists() or final_directory.is_symlink():
        raise ExperimentError("the target run directory already exists")
    prepared = _prepare_documents(documents, final_directory=final_directory)

    reports: list[DocumentReport] = []
    expected_components: tuple[ComponentInfo, ...] | None = None
    for document in prepared:
        result = pipeline.transform(document.markdown)
        if expected_components is None:
            expected_components = result.components
        elif result.components != expected_components:
            raise ExperimentError("pipeline component metadata changed between documents")
        reports.append(
            build_document_report(
                document_id=document.input.document_id,
                source_label=document.input.source_label,
                input_markdown=document.markdown,
                result=result,
            )
        )

    for document in prepared:
        try:
            current_bytes = document.resolved_path.read_bytes()
        except OSError as error:
            raise ExperimentError(
                f"input file cannot be verified after the run: {document.input.source_label}"
            ) from error
        if current_bytes != document.source_bytes or sha256(current_bytes).hexdigest() != document.input_sha256:
            raise ExperimentError(f"input file changed during the run: {document.input.source_label}")

    report_tuple = tuple(reports)
    if expected_components is None:
        raise ExperimentError("a non-empty experiment produced no component metadata")
    completion = datetime.now(UTC) if completed_at is None else completed_at
    if completion.tzinfo is None or completion.utcoffset() is None:
        raise ExperimentError("completed_at must be timezone-aware")
    if completion.astimezone(UTC) < started_at.astimezone(UTC):
        raise ExperimentError("completed_at cannot be earlier than started_at")

    manifest = _manifest_payload(
        run_id=run_id,
        run_date=run_date,
        utc_offset=utc_offset,
        started_at=started_at,
        completed_at=completion,
        tool=tool,
        components=expected_components,
        reports=report_tuple,
    )
    stored_documents = tuple(
        StoredDocument(
            document_id=report.document_id,
            result_json=report.result_json,
            cleaned_markdown=report.cleaned_markdown,
            diff=report.diff,
            output_sha256=report.current_sha256 if report.status is RunStatus.SUCCESS else None,
        )
        for report in report_tuple
    )
    run_directory = publish_run(
        artifacts_root=artifacts_root,
        run_date=run_date,
        run_id=run_id,
        manifest_json=encode_json(manifest),
        review_locator_json=encode_json(
            _review_locator_payload(
                run_id=run_id,
                run_directory=final_directory,
                documents=prepared,
            )
        ),
        documents=stored_documents,
    )

    status = _overall_status(report_tuple)
    return ExperimentResult(
        run_directory=run_directory,
        status=status,
        document_count=len(report_tuple),
        success_count=sum(report.status is RunStatus.SUCCESS for report in report_tuple),
        failed_count=sum(report.status is RunStatus.FAILED for report in report_tuple),
        unstable_count=sum(report.status is RunStatus.UNSTABLE for report in report_tuple),
        change_count=sum(report.change_count for report in report_tuple),
    )
