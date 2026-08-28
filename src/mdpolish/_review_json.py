"""正式 review JSON 的只读解析与一致性校验。"""

from __future__ import annotations

from hashlib import sha256
from itertools import pairwise
from json import JSONDecodeError, loads
from math import isfinite
from typing import Never, TypeAlias, cast

from mdpolish.edits import _apply_validated_edits, _ordered_indexed_edits, validate_modifier_batch
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]
ReviewProjection: TypeAlias = dict[str, JsonValue]

_SCHEMA_NAME = "mdpolish.review"
_MAX_SAFE_JSON_INTEGER = 2**53 - 1
_DETAILS = frozenset({"summary", "changes", "full"})
_STATUSES = frozenset({"success", "failed", "unstable"})
_CURRENT_KINDS = frozenset({"success_output", "partial_output"})
_BODY_FIELD_NAMES = frozenset(
    {
        "applicability",
        "expected_text",
        "markdown",
        "message",
        "parameters",
        "reason",
        "replacement",
    }
)
_ERROR_CODES = {
    "preflight": "run.preflight_failed",
    "transform": "run.transform_failed",
    "final_review": "run.final_review_failed",
}
_HASH_CONTRACT: dict[str, object] = {
    "algorithm": "sha256",
    "encoding": "utf-8",
    "normalization": "none",
}
_COORDINATE_CONTRACT: dict[str, object] = {
    "offset_unit": "unicode_code_point",
    "span_index_base": 0,
    "span_end": "exclusive",
    "location_index_base": 1,
    "physical_line_endings": ["lf", "crlf", "cr"],
}


class ReviewParseError(ValueError):
    """机器投影 JSON 不能被安全读取。"""


def _fail(path: str, contract: str) -> Never:
    raise ReviewParseError(f"review JSON parsing failed at {path}: {contract}")


def _reject_constant(_value: str) -> Never:
    _fail("root", "non-finite numbers are not valid review JSON")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            _fail("root", "JSON object keys must be unique")
        result[key] = value
    return result


def _json_value(value: object, path: str) -> JsonValue:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            return value.encode("utf-8", errors="strict").decode("utf-8")
        except UnicodeError:
            _fail(path, "string must be valid Unicode encodable as UTF-8")
    if type(value) is int:
        if value < -_MAX_SAFE_JSON_INTEGER or value > _MAX_SAFE_JSON_INTEGER:
            _fail(path, "integer is outside the interoperable JSON range")
        return value
    if isinstance(value, float):
        if not isfinite(value):
            _fail(path, "float must be finite")
        return value
    if isinstance(value, list):
        return [_json_value(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {
            cast(str, key): _json_value(item, f"{path}.{key}")
            for key, item in value.items()
        }
    _fail(path, "value is not a supported JSON value")


def _object(value: object, path: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        _fail(path, "value must be an object")
    return cast(dict[str, object], value)


def _array(value: object, path: str) -> list[object]:
    if not isinstance(value, list):
        _fail(path, "value must be an array")
    return cast(list[object], value)


def _string(value: object, path: str, *, nonempty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(path, "value must be a string")
    try:
        text = value.encode("utf-8", errors="strict").decode("utf-8")
    except UnicodeError:
        _fail(path, "string must be valid Unicode encodable as UTF-8")
    if nonempty and not text:
        _fail(path, "string must not be empty")
    return text


def _integer(value: object, path: str, *, minimum: int = 0) -> int:
    if type(value) is not int:
        _fail(path, "value must be an integer")
    if value < minimum or value > _MAX_SAFE_JSON_INTEGER:
        _fail(path, "integer is outside the interoperable JSON range")
    return value


def _boolean(value: object, path: str) -> bool:
    if type(value) is not bool:
        _fail(path, "value must be a boolean")
    return value


def _sha256(value: object, path: str) -> str:
    digest = _string(value, path)
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        _fail(path, "value must be a lowercase SHA-256 digest")
    return digest


def _schema_version(value: object) -> str:
    version = _string(value, "schema_version", nonempty=True)
    parts = version.split(".")
    if len(parts) != 2 or parts[0] != "1" or not parts[1].isdigit():
        _fail("schema_version", "schema major is not supported")
    return version


def _detail(value: object, path: str = "detail") -> str:
    detail = _string(value, path, nonempty=True)
    if detail not in _DETAILS:
        _fail(path, "value must be summary, changes, or full")
    return detail


def _require_equal_object(value: object, expected: dict[str, object], path: str) -> None:
    item = _object(value, path)
    for name, expected_value in expected.items():
        if item.get(name) != expected_value:
            _fail(path, "contract is not supported")


def _parameter(value: object, path: str) -> JsonValue:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _string(value, path)
    if type(value) is int:
        if value < -_MAX_SAFE_JSON_INTEGER or value > _MAX_SAFE_JSON_INTEGER:
            _fail(path, "integer is outside the interoperable JSON range")
        return value
    if isinstance(value, float):
        if not isfinite(value):
            _fail(path, "float must be finite")
        return value
    if isinstance(value, list):
        return [_parameter(item, f"{path}[{index}]") for index, item in enumerate(value)]
    _fail(path, "parameter contains an unsupported value")


def _parameters(value: object, path: str) -> None:
    seen: set[str] = set()
    for index, pair_value in enumerate(_array(value, path)):
        pair_path = f"{path}[{index}]"
        pair = _array(pair_value, pair_path)
        if len(pair) != 2:
            _fail(pair_path, "parameter entry must contain exactly two values")
        key = _string(pair[0], f"{pair_path}[0]", nonempty=True)
        if key in seen:
            _fail(pair_path, "parameter keys must be unique")
        seen.add(key)
        _parameter(pair[1], f"{pair_path}[1]")


def _text_summary(
    value: object,
    *,
    path: str,
    detail: str,
) -> tuple[str, int, str | None]:
    item = _object(value, path)
    digest = _sha256(item.get("sha256"), f"{path}.sha256")
    length = _integer(item.get("code_point_length"), f"{path}.code_point_length")
    if detail != "full":
        if "markdown" in item:
            _fail(f"{path}.markdown", "field is not allowed at this detail")
        return digest, length, None

    markdown = _string(item.get("markdown"), f"{path}.markdown")
    if len(markdown) != length:
        _fail(path, "code point length does not match markdown")
    if sha256(markdown.encode("utf-8")).hexdigest() != digest:
        _fail(path, "SHA-256 does not match markdown")
    return digest, length, markdown


def _location(markdown: str, offset: int) -> tuple[int, int]:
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
    return line, offset - line_start + 1


def _span(value: object, *, path: str, markdown_length: int | None) -> tuple[int, int]:
    item = _object(value, path)
    start = _integer(item.get("start"), f"{path}.start")
    end = _integer(item.get("end"), f"{path}.end")
    if end < start:
        _fail(path, "span end must not precede start")
    if markdown_length is not None and end > markdown_length:
        _fail(path, "span is outside its snapshot")
    return start, end


def _modifier(value: object, *, position: int, detail: str) -> tuple[str, str]:
    path = f"modifiers[{position}]"
    item = _object(value, path)
    actual_position = _integer(item.get("position"), f"{path}.position")
    if actual_position != position:
        _fail(path, "modifier positions must be contiguous")
    modifier_id = _string(item.get("modifier_id"), f"{path}.modifier_id", nonempty=True)
    version = _string(item.get("version"), f"{path}.version", nonempty=True)
    if detail == "summary":
        if "parameters" in item or "applicability" in item:
            _fail(path, "body-bearing modifier fields are not allowed in summary")
    else:
        _parameters(item.get("parameters"), f"{path}.parameters")
        _string(item.get("applicability"), f"{path}.applicability", nonempty=True)
    return modifier_id, version


def _change(
    value: object,
    *,
    path: str,
    before_sha256: str,
    after_sha256: str,
    before_markdown: str | None,
) -> tuple[int, int, str, TextEdit | None]:
    item = _object(value, path)
    proposal_index = _integer(item.get("proposal_index"), f"{path}.proposal_index")
    edit_index = _integer(item.get("edit_index"), f"{path}.edit_index")
    reason = _string(item.get("reason"), f"{path}.reason", nonempty=True)
    start, end = _span(
        item.get("span"),
        path=f"{path}.span",
        markdown_length=None if before_markdown is None else len(before_markdown),
    )
    before = _string(item.get("before"), f"{path}.before")
    after = _string(item.get("after"), f"{path}.after")
    if len(before) != end - start or before == after:
        _fail(path, "change text does not satisfy its span contract")
    if _sha256(item.get("before_sha256"), f"{path}.before_sha256") != before_sha256:
        _fail(path, "before_sha256 does not match its stage")
    if _sha256(item.get("after_sha256"), f"{path}.after_sha256") != after_sha256:
        _fail(path, "after_sha256 does not match its stage")

    location = _object(item.get("location"), f"{path}.location")
    line = _integer(location.get("line"), f"{path}.location.line", minimum=1)
    column = _integer(location.get("column"), f"{path}.location.column", minimum=1)
    if before_markdown is None:
        return proposal_index, edit_index, reason, None
    if before_markdown[start:end] != before:
        _fail(path, "before text does not match its stage snapshot")
    if (line, column) != _location(before_markdown, start):
        _fail(path, "location does not match span.start")
    try:
        edit = TextEdit(
            snapshot_sha256=before_sha256,
            span=TextSpan(start, end),
            expected_text=before,
            replacement=after,
        )
    except (TypeError, ValueError):
        _fail(path, "change cannot be reconstructed as an exact edit")
    return proposal_index, edit_index, reason, edit


def _validate_stage_changes(
    values: object,
    *,
    path: str,
    before_sha256: str,
    after_sha256: str,
    before_markdown: str | None,
    after_markdown: str | None,
) -> int:
    change_values = _array(values, path)
    records = [
        _change(
            value,
            path=f"{path}[{index}]",
            before_sha256=before_sha256,
            after_sha256=after_sha256,
            before_markdown=before_markdown,
        )
        for index, value in enumerate(change_values)
    ]

    seen_refs: set[tuple[int, int]] = set()
    reasons: dict[int, str] = {}
    edits_by_proposal: dict[int, dict[int, TextEdit]] = {}
    actual_order: list[tuple[int, int]] = []
    for proposal_index, edit_index, reason, edit in records:
        reference = (proposal_index, edit_index)
        if reference in seen_refs:
            _fail(path, "change proposal/edit references must be unique")
        seen_refs.add(reference)
        actual_order.append(reference)
        previous_reason = reasons.setdefault(proposal_index, reason)
        if previous_reason != reason:
            _fail(path, "one proposal must use one reason")
        if edit is not None:
            edits_by_proposal.setdefault(proposal_index, {})[edit_index] = edit

    proposal_indexes = sorted(reasons)
    if proposal_indexes != list(range(len(proposal_indexes))):
        _fail(path, "proposal indexes must be contiguous")
    for proposal_index in proposal_indexes:
        edit_indexes = sorted(edit_index for current, edit_index in seen_refs if current == proposal_index)
        if edit_indexes != list(range(len(edit_indexes))):
            _fail(path, "edit indexes must be contiguous within a proposal")

    if before_markdown is None or after_markdown is None:
        order_keys = []
        for index, value in enumerate(change_values):
            item = _object(value, f"{path}[{index}]")
            span_item = _object(item.get("span"), f"{path}[{index}].span")
            order_keys.append(
                (
                    _integer(span_item.get("start"), f"{path}[{index}].span.start"),
                    _integer(span_item.get("end"), f"{path}[{index}].span.end"),
                    records[index][0],
                    records[index][1],
                )
            )
        if order_keys != sorted(order_keys):
            _fail(path, "changes are not in canonical report order")
        return len(records)

    if not records:
        if before_markdown != after_markdown or before_sha256 != after_sha256:
            _fail(path, "a zero-change stage must preserve its snapshot")
        return 0

    proposals: list[ProposedChange] = []
    for proposal_index in proposal_indexes:
        proposal_edits = edits_by_proposal[proposal_index]
        try:
            proposals.append(
                ProposedChange(
                    snapshot_sha256=before_sha256,
                    reason=reasons[proposal_index],
                    edits=tuple(proposal_edits[index] for index in range(len(proposal_edits))),
                )
            )
        except (TypeError, ValueError):
            _fail(path, "stored proposal metadata is invalid")

    snapshot = DocumentSnapshot(before_markdown)
    try:
        indexed_edits = validate_modifier_batch(snapshot, tuple(proposals))
    except (TypeError, ValueError):
        _fail(path, "stored change batch does not satisfy the edit contract")
    expected_order = [
        (item.proposal_index, item.edit_index)
        for item in _ordered_indexed_edits(indexed_edits)
    ]
    if actual_order != expected_order:
        _fail(path, "changes are not in canonical report order")
    updated = _apply_validated_edits(snapshot, indexed_edits)
    if updated.markdown != after_markdown or updated.sha256 != after_sha256:
        _fail(path, "replayed changes do not produce stage.after")
    return len(records)


def _stage(
    value: object,
    *,
    position: int,
    modifier_count: int,
    detail: str,
) -> tuple[str, int, str | None, str, int, str | None, int]:
    path = f"stages[{position}]"
    item = _object(value, path)
    modifier_position = _integer(item.get("modifier_position"), f"{path}.modifier_position")
    if modifier_position != position or modifier_position >= modifier_count:
        _fail(path, "stage position does not reference the expected modifier")
    before_sha256, before_length, before_markdown = _text_summary(
        item.get("before"),
        path=f"{path}.before",
        detail=detail,
    )
    after_sha256, after_length, after_markdown = _text_summary(
        item.get("after"),
        path=f"{path}.after",
        detail=detail,
    )
    declared_count = _integer(item.get("change_count"), f"{path}.change_count")
    if declared_count == 0 and (
        before_sha256 != after_sha256 or before_length != after_length
    ):
        _fail(path, "a zero-change stage must preserve its snapshot")
    if detail == "summary":
        if "changes" in item:
            _fail(f"{path}.changes", "field is not allowed in summary")
        actual_count = declared_count
    else:
        actual_count = _validate_stage_changes(
            item.get("changes"),
            path=f"{path}.changes",
            before_sha256=before_sha256,
            after_sha256=after_sha256,
            before_markdown=before_markdown,
            after_markdown=after_markdown,
        )
        if declared_count != actual_count:
            _fail(path, "change_count does not match changes")
    return (
        before_sha256,
        before_length,
        before_markdown,
        after_sha256,
        after_length,
        after_markdown,
        actual_count,
    )


def _error(
    value: object,
    *,
    index: int,
    modifiers: list[tuple[str, str]],
    detail: str,
) -> tuple[str, int]:
    path = f"errors[{index}]"
    item = _object(value, path)
    stage = _string(item.get("stage"), f"{path}.stage", nonempty=True)
    expected_code = _ERROR_CODES.get(stage)
    if expected_code is None or _string(item.get("code"), f"{path}.code", nonempty=True) != expected_code:
        _fail(path, "error code and stage are not supported")
    position = _integer(item.get("modifier_position"), f"{path}.modifier_position")
    modifier_id = _string(item.get("modifier_id"), f"{path}.modifier_id", nonempty=True)
    version = _string(item.get("modifier_version"), f"{path}.modifier_version", nonempty=True)
    if position < len(modifiers):
        if (modifier_id, version) != modifiers[position]:
            _fail(path, "error identity does not match its modifier")
    elif position != len(modifiers) or stage != "preflight":
        _fail(path, "error position is outside modifier metadata")
    if detail == "summary":
        if "diagnostic_type" in item or "message" in item:
            _fail(path, "diagnostic fields are not allowed in summary")
    else:
        _string(item.get("diagnostic_type"), f"{path}.diagnostic_type", nonempty=True)
        _string(item.get("message"), f"{path}.message", nonempty=True)
    return stage, position


def _residual(
    value: object,
    *,
    index: int,
    modifiers: list[tuple[str, str]],
    current_sha256: str,
    current_markdown: str | None,
) -> tuple[int, int, ProposedChange | None]:
    path = f"residual_proposals[{index}]"
    item = _object(value, path)
    position = _integer(item.get("modifier_position"), f"{path}.modifier_position")
    if position >= len(modifiers):
        _fail(path, "residual position is outside modifier metadata")
    proposal_index = _integer(item.get("proposal_index"), f"{path}.proposal_index")
    snapshot_sha256 = _sha256(item.get("snapshot_sha256"), f"{path}.snapshot_sha256")
    if snapshot_sha256 != current_sha256:
        _fail(path, "residual proposal does not target current")
    reason = _string(item.get("reason"), f"{path}.reason", nonempty=True)
    edits: list[TextEdit] = []
    edit_values = _array(item.get("edits"), f"{path}.edits")
    if not edit_values:
        _fail(f"{path}.edits", "residual proposal must contain edits")
    for edit_index, value in enumerate(edit_values):
        edit_path = f"{path}.edits[{edit_index}]"
        edit = _object(value, edit_path)
        if _integer(edit.get("edit_index"), f"{edit_path}.edit_index") != edit_index:
            _fail(edit_path, "edit indexes must be contiguous")
        start, end = _span(
            edit.get("span"),
            path=f"{edit_path}.span",
            markdown_length=None if current_markdown is None else len(current_markdown),
        )
        expected_text = _string(edit.get("expected_text"), f"{edit_path}.expected_text")
        replacement = _string(edit.get("replacement"), f"{edit_path}.replacement")
        if len(expected_text) != end - start or expected_text == replacement:
            _fail(edit_path, "residual edit does not satisfy its span contract")
        if current_markdown is not None and current_markdown[start:end] != expected_text:
            _fail(edit_path, "expected_text does not match current")
        try:
            edits.append(
                TextEdit(
                    snapshot_sha256=current_sha256,
                    span=TextSpan(start, end),
                    expected_text=expected_text,
                    replacement=replacement,
                )
            )
        except (TypeError, ValueError):
            _fail(edit_path, "residual edit is malformed")
    if current_markdown is None:
        return position, proposal_index, None
    try:
        proposal = ProposedChange(
            snapshot_sha256=current_sha256,
            reason=reason,
            edits=tuple(edits),
        )
    except (TypeError, ValueError):
        _fail(path, "residual proposal is malformed")
    return position, proposal_index, proposal


def _require_no_body_fields(value: object, path: str = "root") -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in _BODY_FIELD_NAMES:
                _fail(path, "summary contains a body-bearing field")
            _require_no_body_fields(nested, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _require_no_body_fields(nested, f"{path}[{index}]")


def _require_no_markdown_fields(value: object, path: str = "root") -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key == "markdown":
                _fail(path, "changes detail contains a full markdown field")
            _require_no_markdown_fields(nested, f"{path}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _require_no_markdown_fields(nested, f"{path}[{index}]")


def _validate_projection(payload: dict[str, object], expected_detail: str | None) -> None:
    if _string(payload.get("schema_name"), "schema_name", nonempty=True) != _SCHEMA_NAME:
        _fail("schema_name", "schema name is not supported")
    _schema_version(payload.get("schema_version"))
    detail = _detail(payload.get("detail"))
    if expected_detail is not None and detail != expected_detail:
        _fail("detail", "detail does not match the requested value")
    status = _string(payload.get("status"), "status", nonempty=True)
    if status not in _STATUSES:
        _fail("status", "status is not supported")
    current_kind = _string(payload.get("current_kind"), "current_kind", nonempty=True)
    if current_kind not in _CURRENT_KINDS:
        _fail("current_kind", "current kind is not supported")
    if (status == "success") != (current_kind == "success_output"):
        _fail("current_kind", "current kind does not match status")
    stages_complete = _boolean(payload.get("stages_complete"), "stages_complete")
    _require_equal_object(payload.get("hash_contract"), _HASH_CONTRACT, "hash_contract")
    _require_equal_object(
        payload.get("coordinate_contract"),
        _COORDINATE_CONTRACT,
        "coordinate_contract",
    )

    input_sha256, input_length, input_markdown = _text_summary(
        payload.get("input"),
        path="input",
        detail=detail,
    )
    current_sha256, current_length, current_markdown = _text_summary(
        payload.get("current"),
        path="current",
        detail=detail,
    )

    modifiers = [
        _modifier(value, position=position, detail=detail)
        for position, value in enumerate(_array(payload.get("modifiers"), "modifiers"))
    ]
    if len({modifier_id for modifier_id, _version in modifiers}) != len(modifiers):
        _fail("modifiers", "modifier IDs must be unique")

    stage_values = _array(payload.get("stages"), "stages")
    previous_sha256 = input_sha256
    previous_length = input_length
    previous_markdown = input_markdown
    change_count = 0
    for position, value in enumerate(stage_values):
        (
            before_sha256,
            before_length,
            before_markdown,
            after_sha256,
            after_length,
            after_markdown,
            stage_change_count,
        ) = _stage(
            value,
            position=position,
            modifier_count=len(modifiers),
            detail=detail,
        )
        if before_sha256 != previous_sha256 or before_length != previous_length:
            _fail(f"stages[{position}]", "stage does not start at the previous snapshot")
        if detail == "full" and before_markdown != previous_markdown:
            _fail(f"stages[{position}]", "stage markdown does not start at the previous snapshot")
        previous_sha256 = after_sha256
        previous_length = after_length
        previous_markdown = after_markdown
        change_count += stage_change_count

    if previous_sha256 != current_sha256 or previous_length != current_length:
        _fail("stages", "completed stages do not end at current")
    if detail == "full" and previous_markdown != current_markdown:
        _fail("stages", "completed stage markdown does not end at current")
    if len(stage_values) > len(modifiers):
        _fail("stages", "completed stage count exceeds modifier count")
    if stages_complete and len(stage_values) != len(modifiers):
        _fail("stages_complete", "complete stages must cover every modifier")

    errors = [
        _error(value, index=index, modifiers=modifiers, detail=detail)
        for index, value in enumerate(_array(payload.get("errors"), "errors"))
    ]

    residuals: list[tuple[int, int, ProposedChange | None]] = []
    if detail == "summary":
        if "residual_proposals" in payload:
            _fail("residual_proposals", "field is not allowed in summary")
    else:
        residuals = [
            _residual(
                value,
                index=index,
                modifiers=modifiers,
                current_sha256=current_sha256,
                current_markdown=current_markdown,
            )
            for index, value in enumerate(
                _array(payload.get("residual_proposals"), "residual_proposals")
            )
        ]
        orders = [(position, proposal_index) for position, proposal_index, _proposal in residuals]
        if any(left >= right for left, right in pairwise(orders)):
            _fail("residual_proposals", "residual proposals are not in deterministic order")
        for position in {item[0] for item in residuals}:
            indexes = [item[1] for item in residuals if item[0] == position]
            if indexes != list(range(len(indexes))):
                _fail("residual_proposals", "proposal indexes must be contiguous per modifier")
        if current_markdown is not None:
            snapshot = DocumentSnapshot(current_markdown)
            for position in {item[0] for item in residuals}:
                proposals = tuple(
                    cast(ProposedChange, proposal)
                    for current_position, _index, proposal in residuals
                    if current_position == position
                )
                try:
                    validate_modifier_batch(snapshot, proposals)
                except (TypeError, ValueError):
                    _fail("residual_proposals", "residual edits do not satisfy the edit contract")

    counts = _object(payload.get("counts"), "counts")
    residual_count = (
        len(residuals)
        if detail != "summary"
        else _integer(counts.get("residual_proposal_count"), "counts.residual_proposal_count")
    )
    expected_counts = {
        "modifier_count": len(modifiers),
        "completed_stage_count": len(stage_values),
        "change_count": change_count,
        "error_count": len(errors),
        "residual_proposal_count": residual_count,
    }
    for name, expected in expected_counts.items():
        if _integer(counts.get(name), f"counts.{name}") != expected:
            _fail(f"counts.{name}", "count does not match its authoritative array")

    error_stages = {stage for stage, _position in errors}
    error_positions = [position for _stage_name, position in errors]
    residual_positions = {position for position, _index, _proposal in residuals}
    if status == "success":
        if errors or residual_count != 0 or not stages_complete:
            _fail("status", "success fields are inconsistent")
    elif status == "unstable":
        if errors or residual_count == 0 or not stages_complete:
            _fail("status", "unstable fields are inconsistent")
    else:
        if not errors or len(error_stages) != 1:
            _fail("status", "failed result must contain one error stage")
        error_stage = next(iter(error_stages))
        if error_stage == "preflight":
            if len(errors) != 1 or stage_values or residual_count != 0 or stages_complete:
                _fail("errors", "preflight failure fields are inconsistent")
            if input_sha256 != current_sha256 or input_length != current_length:
                _fail("current", "preflight failure must preserve input")
            if detail == "full" and input_markdown != current_markdown:
                _fail("current", "preflight failure must preserve input markdown")
        elif error_stage == "transform":
            if (
                len(errors) != 1
                or errors[0][1] != len(stage_values)
                or errors[0][1] >= len(modifiers)
                or residual_count != 0
                or stages_complete
            ):
                _fail("errors", "transform failure fields are inconsistent")
        else:
            if not stages_complete:
                _fail("errors", "final review failure requires complete transform stages")
            if any(left >= right for left, right in pairwise(error_positions)):
                _fail("errors", "final review errors are not in modifier order")
            if residual_positions.intersection(error_positions):
                _fail("errors", "one modifier cannot have both an error and residual proposals")

    if detail == "summary":
        _require_no_body_fields(payload)
    elif detail == "changes":
        _require_no_markdown_fields(payload)


def parse_json_report(report: object, *, expected_detail: str | None = None) -> ReviewProjection:
    """解析并校验一份正式机器投影, 不恢复内部 ReviewDocument。"""
    if not isinstance(report, str):
        _fail("report", "value must be a string")
    resolved_expected = None if expected_detail is None else _detail(expected_detail, "expected_detail")
    try:
        value = cast(
            object,
            loads(
                report,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            ),
        )
        _json_value(value, "root")
        payload = _object(value, "root")
        _validate_projection(payload, resolved_expected)
        return cast(ReviewProjection, payload)
    except ReviewParseError:
        raise
    except (JSONDecodeError, RecursionError, UnicodeError, ValueError, TypeError):
        raise ReviewParseError("review JSON parsing failed at root: malformed JSON") from None
