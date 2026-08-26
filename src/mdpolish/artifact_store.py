"""Private local storage for complete experiment artifact directories."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import cast

_SAFE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_DIRECTORY_MODE = 0o700
_FILE_MODE = 0o600


class ArtifactStoreError(RuntimeError):
    """A local artifact directory cannot be published safely."""


@dataclass(frozen=True, slots=True)
class StoredDocument:
    """Complete encoded artifacts for one document."""

    document_id: str
    result_json: bytes
    cleaned_markdown: bytes | None
    diff: bytes | None
    output_sha256: str | None


def _validate_identifier(value: str, field_name: str) -> None:
    if not isinstance(value, str) or _SAFE_ID_PATTERN.fullmatch(value) is None or ".." in value:
        raise ArtifactStoreError(f"{field_name} must be a safe lowercase identifier")


def _validate_run_date(run_date: str) -> None:
    if not isinstance(run_date, str):
        raise ArtifactStoreError("run_date must use YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(run_date)
    except ValueError as error:
        raise ArtifactStoreError("run_date must use YYYY-MM-DD") from error
    if parsed.isoformat() != run_date:
        raise ArtifactStoreError("run_date must use YYYY-MM-DD")


def _require_private_directory(path: Path) -> None:
    if path.is_symlink():
        raise ArtifactStoreError(f"artifact directory cannot be a symlink: {path}")
    if not path.exists():
        path.mkdir(mode=_DIRECTORY_MODE, parents=False)
        path.chmod(_DIRECTORY_MODE)
    if not path.is_dir():
        raise ArtifactStoreError(f"artifact path is not a directory: {path}")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != _DIRECTORY_MODE:
        raise ArtifactStoreError(f"artifact directory must have mode 0700: {path}")


def _create_private_directory(path: Path) -> None:
    path.mkdir(mode=_DIRECTORY_MODE)
    path.chmod(_DIRECTORY_MODE)
    _require_private_directory(path)


def _prepare_runs_directory(artifacts_root: Path, run_date: str) -> Path:
    if not artifacts_root.exists():
        artifacts_root.mkdir(mode=_DIRECTORY_MODE, parents=True)
        artifacts_root.chmod(_DIRECTORY_MODE)
    _require_private_directory(artifacts_root)

    date_directory = artifacts_root / run_date
    _require_private_directory(date_directory)
    runs_directory = date_directory / "runs"
    _require_private_directory(runs_directory)
    return runs_directory


def _write_private_file(path: Path, content: bytes) -> None:
    if not isinstance(content, bytes):
        raise ArtifactStoreError("artifact content must be bytes")
    with path.open("xb") as artifact_file:
        artifact_file.write(content)
        artifact_file.flush()
        os.fsync(artifact_file.fileno())
    path.chmod(_FILE_MODE)
    if stat.S_IMODE(path.stat().st_mode) != _FILE_MODE:
        raise ArtifactStoreError(f"artifact file must have mode 0600: {path}")
    if path.read_bytes() != content:
        raise ArtifactStoreError(f"artifact readback verification failed: {path}")


def _validate_document(document: StoredDocument) -> None:
    _validate_identifier(document.document_id, "document_id")
    has_output = document.cleaned_markdown is not None
    if has_output != (document.diff is not None) or has_output != (document.output_sha256 is not None):
        raise ArtifactStoreError("cleaned Markdown, diff, and output hash must be present together")
    if document.cleaned_markdown is not None:
        digest = sha256(document.cleaned_markdown).hexdigest()
        if digest != document.output_sha256:
            raise ArtifactStoreError("cleaned Markdown does not match its output hash")


def _json_object(content: bytes, label: str) -> dict[str, object]:
    if not isinstance(content, bytes) or not content.endswith(b"\n") or content.startswith(b"\xef\xbb\xbf"):
        raise ArtifactStoreError(f"{label} must be BOM-free UTF-8 JSON ending in a newline")
    try:
        decoded = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ArtifactStoreError(f"{label} must contain valid UTF-8 JSON") from error
    if not isinstance(decoded, dict) or not all(isinstance(key, str) for key in decoded):
        raise ArtifactStoreError(f"{label} must contain a JSON object")
    return cast(dict[str, object], decoded)


def _nested_object(payload: dict[str, object], field_name: str, label: str) -> dict[str, object]:
    value = payload.get(field_name)
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ArtifactStoreError(f"{label}.{field_name} must be a JSON object")
    return cast(dict[str, object], value)


def _validate_bundle(
    *,
    run_date: str,
    run_id: str,
    run_directory: Path,
    manifest_json: bytes,
    review_locator_json: bytes,
    documents: tuple[StoredDocument, ...],
) -> None:
    manifest = _json_object(manifest_json, "manifest")
    if manifest.get("schema_version") != 1:
        raise ArtifactStoreError("manifest schema_version must be 1")
    run = _nested_object(manifest, "run", "manifest")
    if run.get("run_date") != run_date or run.get("run_id") != run_id:
        raise ArtifactStoreError("manifest run identity does not match the target path")

    document_indexes = manifest.get("documents")
    if not isinstance(document_indexes, list) or len(document_indexes) != len(documents):
        raise ArtifactStoreError("manifest documents do not match the stored documents")

    success_count = 0
    failed_count = 0
    unstable_count = 0
    change_count = 0
    for position, document in enumerate(documents):
        raw_index = document_indexes[position]
        if not isinstance(raw_index, dict) or not all(isinstance(key, str) for key in raw_index):
            raise ArtifactStoreError("manifest document indexes must be JSON objects")
        index = cast(dict[str, object], raw_index)
        report = _json_object(document.result_json, f"result for {document.document_id}")
        report_document = _nested_object(report, "document", f"result for {document.document_id}")
        report_output = _nested_object(report, "output", f"result for {document.document_id}")
        status = report.get("status")
        changes = report.get("changes")
        if (
            report.get("schema_version") != 1
            or report_document.get("document_id") != document.document_id
            or status not in {"success", "failed", "unstable"}
            or not isinstance(changes, list)
        ):
            raise ArtifactStoreError("a document result does not match its stored identity")

        has_output = document.cleaned_markdown is not None
        expected_cleaned_name = "cleaned.md" if has_output else None
        expected_diff_name = "changes.diff" if has_output else None
        base = f"documents/{document.document_id}"
        expected_cleaned_path = f"{base}/cleaned.md" if has_output else None
        expected_diff_path = f"{base}/changes.diff" if has_output else None
        if has_output != (status == "success"):
            raise ArtifactStoreError("document output presence does not match its result status")
        if report_output != {
            "cleaned_path": expected_cleaned_name,
            "diff_path": expected_diff_name,
        }:
            raise ArtifactStoreError("document result paths do not match its stored files")
        if document.output_sha256 != (report.get("current_sha256") if has_output else None):
            raise ArtifactStoreError("document output hash does not match its result")

        expected_index = {
            "document_id": document.document_id,
            "source_label": report_document.get("source_label"),
            "status": status,
            "input_sha256": report.get("input_sha256"),
            "current_sha256": report.get("current_sha256"),
            "change_count": len(changes),
            "result_path": f"{base}/result.json",
            "cleaned_path": expected_cleaned_path,
            "diff_path": expected_diff_path,
        }
        if index != expected_index:
            raise ArtifactStoreError("a manifest document index does not match its result and files")

        change_count += len(changes)
        if status == "success":
            success_count += 1
        elif status == "failed":
            failed_count += 1
        else:
            unstable_count += 1

    overall_status = "failed" if failed_count else "unstable" if unstable_count else "success"
    expected_summary = {
        "document_count": len(documents),
        "success_count": success_count,
        "failed_count": failed_count,
        "unstable_count": unstable_count,
        "change_count": change_count,
    }
    if run.get("status") != overall_status or manifest.get("summary") != expected_summary:
        raise ArtifactStoreError("manifest status or summary does not match its documents")

    locator = _json_object(review_locator_json, "review locator")
    if locator.get("schema_version") != 1:
        raise ArtifactStoreError("review locator schema_version must be 1")
    locator_run = _nested_object(locator, "run", "review locator")
    expected_run = {
        "run_id": run_id,
        "run_directory": str(run_directory.resolve(strict=False)),
        "manifest_path": "manifest.json",
    }
    if locator_run != expected_run:
        raise ArtifactStoreError("review locator run identity does not match the target path")

    locator_documents = locator.get("documents")
    if not isinstance(locator_documents, list) or len(locator_documents) != len(documents):
        raise ArtifactStoreError("review locator documents do not match the stored documents")
    for position, document in enumerate(documents):
        raw_locator_document = locator_documents[position]
        if not isinstance(raw_locator_document, dict) or not all(
            isinstance(key, str) for key in raw_locator_document
        ):
            raise ArtifactStoreError("review locator documents must be JSON objects")
        locator_document = cast(dict[str, object], raw_locator_document)
        source_path_value = locator_document.get("source_path")
        if not isinstance(source_path_value, str) or "\0" in source_path_value:
            raise ArtifactStoreError("review locator source_path must be an absolute path")
        source_path = Path(source_path_value)
        if not source_path.is_absolute() or source_path.resolve(strict=False) != source_path:
            raise ArtifactStoreError("review locator source_path must be an absolute resolved path")

        manifest_index = cast(dict[str, object], document_indexes[position])
        expected_locator_document = {
            "document_id": document.document_id,
            "source_path": source_path_value,
            "input_sha256": manifest_index.get("input_sha256"),
        }
        if locator_document != expected_locator_document:
            raise ArtifactStoreError("review locator document identity does not match the manifest")
        try:
            source_bytes = source_path.read_bytes()
        except OSError as error:
            raise ArtifactStoreError("review locator source_path must identify a readable regular file") from error
        if not source_path.is_file() or sha256(source_bytes).hexdigest() != manifest_index.get("input_sha256"):
            raise ArtifactStoreError("review locator source file does not match its input hash")


def _rename_no_replace(source: Path, target: Path) -> None:
    directory_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        if target.exists() or target.is_symlink():
            raise ArtifactStoreError("the target run directory already exists")
        os.rename(source, target)
    finally:
        fcntl.flock(directory_fd, fcntl.LOCK_UN)
        os.close(directory_fd)


def publish_run(
    *,
    artifacts_root: Path,
    run_date: str,
    run_id: str,
    manifest_json: bytes,
    review_locator_json: bytes,
    documents: tuple[StoredDocument, ...],
) -> Path:
    """Publish one complete run directory without replacing an existing run."""
    if not isinstance(artifacts_root, Path):
        raise TypeError("artifacts_root must be a Path")
    _validate_run_date(run_date)
    _validate_identifier(run_id, "run_id")
    if not documents:
        raise ArtifactStoreError("an artifact run requires at least one document")

    seen_ids: set[str] = set()
    for document in documents:
        if not isinstance(document, StoredDocument):
            raise ArtifactStoreError("documents must contain only StoredDocument values")
        _validate_document(document)
        if document.document_id in seen_ids:
            raise ArtifactStoreError("document_id values must be unique")
        seen_ids.add(document.document_id)
    _validate_bundle(
        run_date=run_date,
        run_id=run_id,
        run_directory=artifacts_root / run_date / "runs" / run_id,
        manifest_json=manifest_json,
        review_locator_json=review_locator_json,
        documents=documents,
    )

    runs_directory = _prepare_runs_directory(artifacts_root, run_date)
    final_directory = runs_directory / run_id
    if final_directory.exists() or final_directory.is_symlink():
        raise ArtifactStoreError("the target run directory already exists")

    temporary_directory = Path(tempfile.mkdtemp(prefix=f".{run_id}.", dir=runs_directory))
    temporary_directory.chmod(_DIRECTORY_MODE)
    try:
        documents_directory = temporary_directory / "documents"
        _create_private_directory(documents_directory)
        for document in documents:
            document_directory = documents_directory / document.document_id
            _create_private_directory(document_directory)
            _write_private_file(document_directory / "result.json", document.result_json)
            if document.cleaned_markdown is not None and document.diff is not None:
                _write_private_file(document_directory / "cleaned.md", document.cleaned_markdown)
                _write_private_file(document_directory / "changes.diff", document.diff)

        _write_private_file(temporary_directory / "manifest.json", manifest_json)
        _write_private_file(temporary_directory / "review-locator.json", review_locator_json)
        _rename_no_replace(temporary_directory, final_directory)
    except Exception:
        if temporary_directory.exists():
            shutil.rmtree(temporary_directory)
        raise

    if stat.S_IMODE(final_directory.stat().st_mode) != _DIRECTORY_MODE:
        raise ArtifactStoreError("published run directory does not have mode 0700")
    return final_directory
