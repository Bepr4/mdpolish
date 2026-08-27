"""Safe factory for exact regular-expression replacements."""

from __future__ import annotations

import re

from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan
from mdpolish.modifier import Modifier, ModifierContractError

_DEFAULT_APPLICABILITY = "处理调用方正则表达式明确匹配的文本；不推断文档结构，也不自动启用。"
_REASON = "应用调用方声明的正则表达式替换"


def regex_replace(
    *,
    modifier_id: str,
    version: str,
    pattern: str,
    replacement: str,
    flags: int | re.RegexFlag = 0,
    applicability: str = _DEFAULT_APPLICABILITY,
) -> Modifier:
    """Create a modifier that turns non-empty regex matches into exact edits."""
    if not isinstance(pattern, str):
        raise ModifierContractError("regex pattern must be a string")
    if not isinstance(replacement, str):
        raise ModifierContractError("regex replacement must be a string")
    if type(flags) is not int and not isinstance(flags, re.RegexFlag):
        raise ModifierContractError("regex flags must be an integer or RegexFlag")
    try:
        compiled = re.compile(pattern, flags)
    except (re.error, ValueError) as error:
        raise ModifierContractError("regex pattern and flags must compile successfully") from error

    empty_match = compiled.search("")
    if empty_match is not None and empty_match.start() == empty_match.end():
        raise ModifierContractError("regex patterns that produce zero-length matches are not supported")

    def propose(snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        proposals: list[ProposedChange] = []
        for match in compiled.finditer(snapshot.markdown):
            if match.start() == match.end():
                raise ModifierContractError("regex patterns that produce zero-length matches are not supported")
            expanded = match.expand(replacement)
            expected = match.group()
            if expected == expanded:
                continue
            proposals.append(
                ProposedChange(
                    snapshot_sha256=snapshot.sha256,
                    reason=_REASON,
                    edits=(
                        TextEdit(
                            snapshot_sha256=snapshot.sha256,
                            span=TextSpan(match.start(), match.end()),
                            expected_text=expected,
                            replacement=expanded,
                        ),
                    ),
                )
            )
        return tuple(proposals)

    return Modifier(
        modifier_id=modifier_id,
        version=version,
        parameters={"flags": int(flags), "pattern": pattern, "replacement": replacement},
        applicability=applicability,
        propose=propose,
    )
