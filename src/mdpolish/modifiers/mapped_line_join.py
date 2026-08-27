"""Build explicit cross-line joins from literals, regexes, or local lexicons.

Pandoc separates soft-break meaning from source reflow, while mature OCR
dehyphenation combines dictionary membership, morphology, frequency, and (when
available) OCR confidence or layout metadata. Markdown linters intentionally
stay on the syntax/style side of that boundary. This modifier therefore guesses
nothing: every executable pattern, block scope, candidate form, ambiguity
choice, and local lexicon backend is supplied by the caller.

``pyspellchecker`` supplies reproducible packaged membership/frequency data;
``wordfreq`` supplies heavier Zipf-frequency evidence; and Pyphen can only
validate a possible hyphenation position. ``wordninja`` solves the opposite
word-splitting problem, while Enchant/Hunspell depend on system dictionaries,
so those libraries are not runtime backends here. No backend is treated as
ground truth or used for edit-distance correction.

The bundled ``pyspellchecker`` language dictionaries do not support
case-sensitive lookup. A lexical rule selecting that backend must explicitly
set ``case_sensitive=False``; the unsupported combination is rejected while
the modifier is built, without switching backend or inspecting source text.

Public rules support exact fragments, named regular expressions, a right-side
condition at a logical line end, explicit keep/veto rules, and local dictionary
candidate selection. A join may preserve the physical boundary, delete it,
replace it with one space, or emit one paragraph break. Consecutive boundaries
are planned as one non-overlapping edit, allowing one join result to participate
in the next join during the same ``propose()`` call.

Matching is case-sensitive and performs no Unicode normalization by default.
Code blocks, tables, damaged or unknown Markdown containers, mixed candidate
line endings, and ambiguous dictionary candidates fail closed. The block
scanner is a conservative Markdown subset, not a CommonMark parser. Optional
lexicons use only resources shipped with explicitly installed packages; this
module never downloads data, opens caller files, calls a model, or silently
switches backend.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from itertools import pairwise
from typing import Protocol, TypeAlias

from mdpolish._text_ranges import PhysicalLine, physical_lines
from mdpolish.models import DocumentSnapshot, ProposedChange, TextEdit, TextSpan
from mdpolish.modifier import Modifier, ModifierContractError

try:
    from spellchecker import SpellChecker as _SpellChecker  # type: ignore[import-not-found]
except ImportError:
    _SpellChecker = None

try:
    from wordfreq import zipf_frequency as _zipf_frequency  # type: ignore[import-not-found]
except ImportError:
    _zipf_frequency = None

try:
    from pyphen import Pyphen as _Pyphen  # type: ignore[import-not-found]
except ImportError:
    _Pyphen = None


LineJoinMapping: TypeAlias = tuple[str, str, str]


class LineJoinBlock(StrEnum):
    """Supported lexical Markdown block scopes."""

    PARAGRAPH = "paragraph"
    HEADING = "heading"
    LIST_ITEM = "list_item"
    BLOCK_QUOTE = "block_quote"


ALL_LINE_JOIN_BLOCKS = frozenset(LineJoinBlock)


class LineBreakPolicy(StrEnum):
    """How a selected rule renders the consumed physical boundary."""

    PRESERVE = "preserve"
    DELETE = "delete"
    SPACE = "space"
    PARAGRAPH = "paragraph"


class LineJoinConflictPolicy(StrEnum):
    """How rules competing at one physical boundary are selected."""

    PRIORITY = "priority"
    FIRST = "first"
    ERROR = "error"


class UnicodeNormalization(StrEnum):
    """Explicit Unicode matching-view normalization forms."""

    NFC = "NFC"
    NFD = "NFD"
    NFKC = "NFKC"
    NFKD = "NFKD"


class LexiconBackend(StrEnum):
    """Supported installed-package lexicon adapters."""

    SPELLCHECKER = "pyspellchecker"
    WORDFREQ = "wordfreq"


class LexicalCandidateForm(StrEnum):
    """Rendered candidates compared by a lexical rule."""

    JOINED = "joined"
    HYPHENATED = "hyphenated"
    SPACED = "spaced"


class LexicalAmbiguityPolicy(StrEnum):
    """How a lexical rule handles candidates it cannot rank uniquely."""

    KEEP = "keep"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ExactLineJoinRule:
    """Replace exact logical-line suffix and prefix fragments."""

    rule_id: str
    left: str
    right: str
    replacement: str
    separator: str = ""
    blocks: frozenset[LineJoinBlock] = ALL_LINE_JOIN_BLOCKS
    line_break: LineBreakPolicy = LineBreakPolicy.DELETE
    priority: int = 0
    case_sensitive: bool = True
    normalization: UnicodeNormalization | None = None
    require_word_boundaries: bool = True


@dataclass(frozen=True, slots=True)
class KeepLineJoinRule:
    """Veto lower-ranked rules at one exact fragment boundary."""

    rule_id: str
    left: str
    right: str
    separator: str = ""
    blocks: frozenset[LineJoinBlock] = ALL_LINE_JOIN_BLOCKS
    priority: int = 0
    case_sensitive: bool = True
    normalization: UnicodeNormalization | None = None
    require_word_boundaries: bool = True


@dataclass(frozen=True, slots=True)
class RegexLineJoinRule:
    """Join named-regex suffix and prefix matches."""

    rule_id: str
    left_pattern: str
    right_pattern: str
    replacement: str
    separator: str = ""
    blocks: frozenset[LineJoinBlock] = ALL_LINE_JOIN_BLOCKS
    line_break: LineBreakPolicy = LineBreakPolicy.DELETE
    priority: int = 0
    case_sensitive: bool = True
    normalization: UnicodeNormalization | None = None


@dataclass(frozen=True, slots=True)
class LineEndRegexRule:
    """Replace a line boundary when the next logical line matches a regex."""

    rule_id: str
    right_pattern: str
    separator: str = ""
    blocks: frozenset[LineJoinBlock] = ALL_LINE_JOIN_BLOCKS
    line_break: LineBreakPolicy = LineBreakPolicy.DELETE
    priority: int = 0
    case_sensitive: bool = True
    normalization: UnicodeNormalization | None = None


@dataclass(frozen=True, slots=True)
class LexicalLineJoinRule:
    """Select an explicitly listed join form using an installed local lexicon."""

    rule_id: str
    left_pattern: str
    right_pattern: str
    separator: str
    backend: LexiconBackend
    language: str
    candidate_forms: tuple[LexicalCandidateForm, ...]
    minimum_score: float
    minimum_score_margin: float = 0.0
    hyphenation_language: str | None = None
    ambiguity: LexicalAmbiguityPolicy = LexicalAmbiguityPolicy.KEEP
    blocks: frozenset[LineJoinBlock] = ALL_LINE_JOIN_BLOCKS
    priority: int = 0
    case_sensitive: bool = True
    normalization: UnicodeNormalization | None = None


LineJoinRule: TypeAlias = (
    ExactLineJoinRule | KeepLineJoinRule | RegexLineJoinRule | LineEndRegexRule | LexicalLineJoinRule
)

_APPLICABILITY = (
    "按调用方显式规则合并段落、标题、列表项或引用中的跨行片段；可选本地词典只比较调用方列出的候选；"
    "代码、表格、未知结构、混合候选行尾和歧义默认保持原文。"
)
_NAMED_REFERENCE = re.compile(r"\\g<(?P<name>[A-Za-z_][A-Za-z0-9_]*)>")
_ATX_HEADING = re.compile(r"^(?P<prefix> {0,3}#{1,6}[ \t]+)(?P<content>.*)$")
_LIST_ITEM = re.compile(r"^(?P<indent> {0,3})(?P<marker>(?:[-+*]|[0-9]{1,9}[.)]))(?P<space>[ \t]{1,4})(?P<content>.*)$")
_FENCE_OPEN = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})")
_HTML_TABLE_OPEN = re.compile(r"<table(?:\s|>)", re.IGNORECASE)
_HTML_TABLE_CLOSE = re.compile(r"</table\s*>", re.IGNORECASE)
_TABLE_DELIMITER_CELL = re.compile(r"^:?-{3,}:?$")
_MARKER_LIKE = re.compile(
    r"^(?: {0,3}(?:#{1,6}(?:\S|$)|[-+*](?:\S|$)|[0-9]{1,9}[.)](?:\S|$)|`{3,}|~{3,}))"
)


@dataclass(frozen=True, slots=True)
class _TextView:
    text: str
    source: str
    source_boundaries: tuple[int | None, ...]

    def source_span(self, start: int, end: int) -> tuple[int, int] | None:
        if start < 0 or end < start or end >= len(self.source_boundaries):
            return None
        source_start = self.source_boundaries[start]
        source_end = self.source_boundaries[end]
        if source_start is None or source_end is None:
            return None
        return source_start, source_end


@dataclass(frozen=True, slots=True)
class _ScannedLine:
    physical_index: int
    physical: PhysicalLine
    logical_start: int
    logical_end: int
    prefix: str
    block: LineJoinBlock | None
    scope: tuple[str, int] | None

    def logical_content(self, markdown: str) -> str:
        return markdown[self.logical_start : self.logical_end]


@dataclass(frozen=True, slots=True)
class _ListContext:
    quote_depth: int
    marker_indent: int
    content_indent: int
    scope_id: int


@dataclass(frozen=True, slots=True)
class _Boundary:
    raw: str
    line_ending: str
    right_prefix: str
    blank_lines: int


@dataclass(frozen=True, slots=True)
class _LexicalEvidence:
    admission_score: float
    comparable_score: float | None


class _LexiconAdapter(Protocol):
    package_version: str

    def evidence(
        self,
        candidate: str,
        form: LexicalCandidateForm,
        left: str,
        right: str,
    ) -> _LexicalEvidence | None: ...


class _Hyphenator(Protocol):
    def positions(self, word: str) -> Sequence[int]: ...


@dataclass(frozen=True, slots=True)
class _PreparedRule:
    rule: LineJoinRule
    order: int
    left_regex: re.Pattern[str] | None = None
    right_regex: re.Pattern[str] | None = None
    lexicon: _LexiconAdapter | None = None
    hyphenator: _Hyphenator | None = None
    package_versions: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _RuleMatch:
    rule_id: str
    order: int
    priority: int
    left_start: int
    right_end: int
    replacement: str
    line_break: LineBreakPolicy
    keep: bool = False


@dataclass(slots=True)
class _ChainState:
    start: int
    end: int
    rendered: str
    tail: str
    last_line: _ScannedLine
    rule_ids: list[str]
    changed: bool = False
    line_ending: str | None = None


class _SpellcheckerAdapter:
    def __init__(self, language: str, case_sensitive: bool) -> None:
        if _SpellChecker is None:
            raise ModifierContractError("pyspellchecker backend requires the 'lexical' extra")
        self.package_version = _installed_version("pyspellchecker")
        try:
            self._checker = _SpellChecker(language=language, case_sensitive=case_sensitive)
        except Exception as error:
            raise ModifierContractError("pyspellchecker could not load the requested language") from error

    def _single_score(self, token: str) -> float | None:
        if token not in self._checker.known([token]):
            return None
        frequency = float(self._checker.word_usage_frequency(token))
        if not math.isfinite(frequency) or frequency <= 0:
            return None
        return math.log10(frequency * 1_000_000_000)

    def evidence(
        self,
        candidate: str,
        form: LexicalCandidateForm,
        left: str,
        right: str,
    ) -> _LexicalEvidence | None:
        if form is not LexicalCandidateForm.SPACED:
            direct_score = self._single_score(candidate)
            if direct_score is not None:
                return _LexicalEvidence(direct_score, direct_score)
        if form is LexicalCandidateForm.JOINED:
            return None
        separator = " " if form is LexicalCandidateForm.SPACED else "-"
        components = tuple(part for part in candidate.split(separator) if part)
        if len(components) < 2:
            components = (left, right)
        component_scores = tuple(self._single_score(component) for component in components)
        if any(score is None for score in component_scores):
            return None
        admission_score = min(score for score in component_scores if score is not None)
        return _LexicalEvidence(admission_score, None)


class _WordfreqAdapter:
    def __init__(self, language: str) -> None:
        if _zipf_frequency is None:
            raise ModifierContractError("wordfreq backend requires the 'frequency' extra")
        self.package_version = _installed_version("wordfreq")
        self._language = language

    def evidence(
        self,
        candidate: str,
        form: LexicalCandidateForm,
        left: str,
        right: str,
    ) -> _LexicalEvidence | None:
        del form, left, right
        assert _zipf_frequency is not None
        try:
            score = float(_zipf_frequency(candidate, self._language))
        except Exception as error:
            raise ModifierContractError("wordfreq could not score the requested language") from error
        if not math.isfinite(score) or score <= 0:
            return None
        return _LexicalEvidence(score, score)


def _installed_version(distribution: str) -> str:
    try:
        return package_version(distribution)
    except PackageNotFoundError as error:
        raise ModifierContractError(f"installed optional package has no version metadata: {distribution}") from error


def _transform_text(text: str, normalization: UnicodeNormalization | None, case_sensitive: bool) -> str:
    transformed = unicodedata.normalize(normalization.value, text) if normalization is not None else text
    return transformed if case_sensitive else transformed.casefold()


def _text_view(text: str, normalization: UnicodeNormalization | None, case_sensitive: bool) -> _TextView:
    transformed = _transform_text(text, normalization, case_sensitive)
    if normalization is None and case_sensitive:
        return _TextView(transformed, text, tuple(range(len(text) + 1)))
    boundary_candidates: list[list[int]] = [[] for _ in range(len(transformed) + 1)]
    for source_index in range(len(text) + 1):
        prefix = _transform_text(text[:source_index], normalization, case_sensitive)
        if not transformed.startswith(prefix):
            continue
        boundary_candidates[len(prefix)].append(source_index)
    boundary_map = tuple(candidates[0] if len(candidates) == 1 else None for candidates in boundary_candidates)
    return _TextView(transformed, text, boundary_map)


def _is_word_character(character: str) -> bool:
    return character == "_" or character.isalnum()


def _word_boundaries_hold(left_text: str, left_start: int, right_text: str, right_end: int) -> bool:
    return not (
        (left_start > 0 and _is_word_character(left_text[left_start - 1]))
        or (right_end < len(right_text) and _is_word_character(right_text[right_end]))
    )


def _quote_prefix(text: str) -> tuple[int, int]:
    position = 0
    depth = 0
    while True:
        marker_start = position
        spaces = 0
        while position < len(text) and text[position] == " " and spaces < 3:
            position += 1
            spaces += 1
        if position >= len(text) or text[position] != ">":
            position = marker_start
            break
        position += 1
        depth += 1
        if position < len(text) and text[position] in " \t":
            position += 1
    return position, depth


def _table_delimiter(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    cells = stripped.strip("|").split("|")
    return bool(cells) and all(_TABLE_DELIMITER_CELL.fullmatch(cell.strip()) is not None for cell in cells)


def _outer_container_content(text: str) -> str:
    quote_end, _ = _quote_prefix(text)
    content = text[quote_end:]
    list_match = _LIST_ITEM.match(content)
    return list_match.group("content") if list_match is not None else content


def _structural_exclusions(lines: tuple[PhysicalLine, ...], markdown: str) -> frozenset[int]:
    excluded: set[int] = set()
    fence_character: str | None = None
    fence_length = 0
    html_table = False
    for index, line in enumerate(lines):
        raw = line.content(markdown)
        content = _outer_container_content(raw)
        if fence_character is not None:
            excluded.add(index)
            closing = re.match(rf"^ {{0,3}}{re.escape(fence_character)}{{{fence_length},}}[ \t]*$", content)
            if closing is not None:
                fence_character = None
                fence_length = 0
            continue
        opening = _FENCE_OPEN.match(content)
        if opening is not None:
            fence = opening.group("fence")
            fence_character = fence[0]
            fence_length = len(fence)
            excluded.add(index)
            continue
        if html_table:
            excluded.add(index)
            if _HTML_TABLE_CLOSE.search(content) is not None:
                html_table = False
            continue
        if _HTML_TABLE_OPEN.search(content) is not None:
            excluded.add(index)
            if _HTML_TABLE_CLOSE.search(content) is None:
                html_table = True

    for index, line in enumerate(lines):
        if index in excluded:
            continue
        raw = line.content(markdown)
        content = _outer_container_content(raw)
        if not _table_delimiter(content) or index == 0:
            continue
        previous = lines[index - 1].content(markdown)
        previous_content = _outer_container_content(previous)
        if "|" not in content and "|" not in previous_content:
            continue
        excluded.update((index - 1, index))
        following = index + 1
        while following < len(lines):
            following_text = lines[following].content(markdown)
            if not following_text.strip() or "|" not in following_text:
                break
            excluded.add(following)
            following += 1
    return frozenset(excluded)


def _unknown_line(index: int, line: PhysicalLine) -> _ScannedLine:
    return _ScannedLine(index, line, line.content_start, line.content_end, "", None, None)


def _scan_lines(markdown: str) -> tuple[_ScannedLine, ...]:
    lines = physical_lines(markdown)
    excluded = _structural_exclusions(lines, markdown)
    scanned: list[_ScannedLine] = []
    list_stack: list[_ListContext] = []
    active_heading: tuple[int, int] | None = None
    next_scope = 0
    blank_run = 0
    for index, line in enumerate(lines):
        raw = line.content(markdown)
        if line.is_blank(markdown):
            blank_run += 1
            active_heading = None
            if blank_run > 1:
                list_stack.clear()
            continue
        if index in excluded:
            scanned.append(_unknown_line(index, line))
            list_stack.clear()
            active_heading = None
            blank_run = 0
            continue

        quote_end, quote_depth = _quote_prefix(raw)
        quote_prefix = raw[:quote_end]
        content = raw[quote_end:]
        list_match = _LIST_ITEM.match(content)
        if list_match is not None:
            marker_indent = len(list_match.group("indent"))
            content_indent = list_match.start("content")
            while list_stack and (
                list_stack[-1].quote_depth != quote_depth or marker_indent <= list_stack[-1].marker_indent
            ):
                list_stack.pop()
            if list_stack and marker_indent < list_stack[-1].content_indent:
                scanned.append(_unknown_line(index, line))
                list_stack.clear()
                active_heading = None
                blank_run = 0
                continue
            next_scope += 1
            context = _ListContext(quote_depth, marker_indent, content_indent, next_scope)
            list_stack.append(context)
            logical_start = line.content_start + quote_end + content_indent
            scanned.append(
                _ScannedLine(
                    index,
                    line,
                    logical_start,
                    line.content_end,
                    markdown[line.content_start:logical_start],
                    LineJoinBlock.LIST_ITEM,
                    (LineJoinBlock.LIST_ITEM.value, context.scope_id),
                )
            )
            active_heading = None
            blank_run = 0
            continue

        leading_spaces = len(content) - len(content.lstrip(" "))
        continuation = next(
            (
                context
                for context in reversed(list_stack)
                if context.quote_depth == quote_depth and leading_spaces >= context.content_indent
            ),
            None,
        )
        if continuation is not None:
            while list_stack and list_stack[-1] != continuation:
                list_stack.pop()
            logical_start = line.content_start + quote_end + leading_spaces
            scanned.append(
                _ScannedLine(
                    index,
                    line,
                    logical_start,
                    line.content_end,
                    markdown[line.content_start:logical_start],
                    LineJoinBlock.LIST_ITEM,
                    (LineJoinBlock.LIST_ITEM.value, continuation.scope_id),
                )
            )
            active_heading = None
            blank_run = 0
            continue
        if list_stack:
            scanned.append(_unknown_line(index, line))
            list_stack.clear()
            active_heading = None
            blank_run = 0
            continue

        if content.startswith("\t") or content.startswith("    "):
            scanned.append(_unknown_line(index, line))
            active_heading = None
            blank_run = 0
            continue

        heading_match = _ATX_HEADING.match(content)
        if heading_match is not None:
            next_scope += 1
            active_heading = (quote_depth, next_scope)
            logical_start = line.content_start + quote_end + heading_match.end("prefix")
            scanned.append(
                _ScannedLine(
                    index,
                    line,
                    logical_start,
                    line.content_end,
                    markdown[line.content_start:logical_start],
                    LineJoinBlock.HEADING,
                    (LineJoinBlock.HEADING.value, next_scope),
                )
            )
            blank_run = 0
            continue
        if (
            active_heading is not None
            and active_heading[0] == quote_depth
            and blank_run == 0
            and not _MARKER_LIKE.match(content)
        ):
            scope_id = active_heading[1]
            logical_start = line.content_start + quote_end
            scanned.append(
                _ScannedLine(
                    index,
                    line,
                    logical_start,
                    line.content_end,
                    quote_prefix,
                    LineJoinBlock.HEADING,
                    (LineJoinBlock.HEADING.value, scope_id),
                )
            )
            blank_run = 0
            continue

        active_heading = None
        if _MARKER_LIKE.match(content):
            scanned.append(_unknown_line(index, line))
        elif quote_depth > 0:
            logical_start = line.content_start + quote_end
            scanned.append(
                _ScannedLine(
                    index,
                    line,
                    logical_start,
                    line.content_end,
                    quote_prefix,
                    LineJoinBlock.BLOCK_QUOTE,
                    (LineJoinBlock.BLOCK_QUOTE.value, quote_depth),
                )
            )
        elif raw.startswith("\t") or raw.startswith("    ") or _MARKER_LIKE.match(raw):
            scanned.append(_unknown_line(index, line))
        else:
            scanned.append(
                _ScannedLine(
                    index,
                    line,
                    line.content_start,
                    line.content_end,
                    "",
                    LineJoinBlock.PARAGRAPH,
                    (LineJoinBlock.PARAGRAPH.value, 0),
                )
            )
        blank_run = 0
    return tuple(scanned)


def _validate_common_rule(rule: LineJoinRule) -> None:
    if not isinstance(rule.rule_id, str) or not rule.rule_id.strip():
        raise ModifierContractError("line join rule_id must be a non-empty string")
    if type(rule.priority) is not int:
        raise ModifierContractError("line join rule priority must be an integer")
    if type(rule.case_sensitive) is not bool:
        raise ModifierContractError("line join case_sensitive must be a boolean")
    if rule.normalization is not None and not isinstance(rule.normalization, UnicodeNormalization):
        raise ModifierContractError("line join normalization must be a UnicodeNormalization value")
    if not isinstance(rule.blocks, frozenset) or any(not isinstance(block, LineJoinBlock) for block in rule.blocks):
        raise ModifierContractError("line join blocks must be a frozenset of LineJoinBlock values")
    if not isinstance(rule.separator, str) or "\r" in rule.separator or "\n" in rule.separator:
        raise ModifierContractError("line join separator must be a string without line endings")


def _validate_literal(value: object, field_name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        qualifier = "a string" if allow_empty else "a non-empty string"
        raise ModifierContractError(f"{field_name} must be {qualifier}")
    if "\r" in value or "\n" in value:
        raise ModifierContractError(f"{field_name} cannot contain line endings")
    return value


def _compile_pattern(pattern: object, field_name: str, *, case_sensitive: bool = True) -> re.Pattern[str]:
    validated = _validate_literal(pattern, field_name)
    try:
        compiled = re.compile(validated, 0 if case_sensitive else re.IGNORECASE)
    except re.error as error:
        raise ModifierContractError(f"{field_name} must be a valid regular expression") from error
    empty_match = compiled.search("")
    if empty_match is not None and empty_match.start() == empty_match.end():
        raise ModifierContractError(f"{field_name} must consume text")
    return compiled


def _validate_replacement(replacement: object, group_names: frozenset[str]) -> str:
    validated = _validate_literal(replacement, "line join regex replacement")
    references = tuple(_NAMED_REFERENCE.finditer(validated))
    without_references = _NAMED_REFERENCE.sub("", validated)
    if "\\" in without_references:
        raise ModifierContractError("line join regex replacement supports only named backreferences")
    if any(match.group("name") not in group_names for match in references):
        raise ModifierContractError("line join regex replacement references an unknown named group")
    return validated


def _validate_rule(rule: LineJoinRule) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
    _validate_common_rule(rule)
    if isinstance(rule, (ExactLineJoinRule, KeepLineJoinRule)):
        _validate_literal(rule.left, "line join left fragment")
        _validate_literal(rule.right, "line join right fragment")
        if isinstance(rule, ExactLineJoinRule):
            _validate_literal(rule.replacement, "line join replacement")
            if not isinstance(rule.line_break, LineBreakPolicy):
                raise ModifierContractError("line join line_break must be a LineBreakPolicy value")
        if type(rule.require_word_boundaries) is not bool:
            raise ModifierContractError("line join require_word_boundaries must be a boolean")
        return None, None
    if isinstance(rule, RegexLineJoinRule):
        if not isinstance(rule.line_break, LineBreakPolicy):
            raise ModifierContractError("line join line_break must be a LineBreakPolicy value")
        left = _compile_pattern(rule.left_pattern, "line join left_pattern", case_sensitive=rule.case_sensitive)
        right = _compile_pattern(rule.right_pattern, "line join right_pattern", case_sensitive=rule.case_sensitive)
        if left.groups != len(left.groupindex) or right.groups != len(right.groupindex):
            raise ModifierContractError("line join regex capture groups must be named")
        left_names = frozenset(left.groupindex)
        right_names = frozenset(right.groupindex)
        if left_names & right_names:
            raise ModifierContractError("line join regex group names must be unique across both sides")
        _validate_replacement(rule.replacement, left_names | right_names)
        return left, right
    if isinstance(rule, LineEndRegexRule):
        if not isinstance(rule.line_break, LineBreakPolicy) or rule.line_break is LineBreakPolicy.PRESERVE:
            raise ModifierContractError("line-end regex line_break must be DELETE, SPACE, or PARAGRAPH")
        right = _compile_pattern(rule.right_pattern, "line join right_pattern", case_sensitive=rule.case_sensitive)
        if right.groups != len(right.groupindex):
            raise ModifierContractError("line join regex capture groups must be named")
        return None, right

    if not isinstance(rule.backend, LexiconBackend):
        raise ModifierContractError("line join backend must be a LexiconBackend value")
    if not isinstance(rule.language, str) or not rule.language.strip():
        raise ModifierContractError("line join lexical language must be a non-empty string")
    if rule.backend is LexiconBackend.SPELLCHECKER and rule.case_sensitive:
        raise ModifierContractError(
            f"line join rule {rule.rule_id!r}: pyspellchecker bundled language dictionaries do not support "
            "case_sensitive=True; set case_sensitive=False explicitly to use this backend"
        )
    if rule.separator not in {"", "-"}:
        raise ModifierContractError("line join lexical separator must be '-' or empty")
    if not isinstance(rule.candidate_forms, tuple) or any(
        not isinstance(form, LexicalCandidateForm) for form in rule.candidate_forms
    ):
        raise ModifierContractError("line join candidate_forms must be a tuple of LexicalCandidateForm values")
    if len(set(rule.candidate_forms)) != len(rule.candidate_forms):
        raise ModifierContractError("line join candidate_forms cannot repeat")
    required_source = LexicalCandidateForm.HYPHENATED if rule.separator == "-" else LexicalCandidateForm.SPACED
    if LexicalCandidateForm.JOINED not in rule.candidate_forms or required_source not in rule.candidate_forms:
        raise ModifierContractError("line join lexical candidates must include JOINED and the source form")
    for value, field_name in (
        (rule.minimum_score, "minimum_score"),
        (rule.minimum_score_margin, "minimum_score_margin"),
    ):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
            raise ModifierContractError(f"line join {field_name} must be a finite non-negative number")
    if rule.hyphenation_language is not None and (
        not isinstance(rule.hyphenation_language, str) or not rule.hyphenation_language.strip()
    ):
        raise ModifierContractError("line join hyphenation_language must be a non-empty string or None")
    if not isinstance(rule.ambiguity, LexicalAmbiguityPolicy):
        raise ModifierContractError("line join ambiguity must be a LexicalAmbiguityPolicy value")
    return (
        _compile_pattern(rule.left_pattern, "line join left_pattern", case_sensitive=rule.case_sensitive),
        _compile_pattern(rule.right_pattern, "line join right_pattern", case_sensitive=rule.case_sensitive),
    )


def _legacy_rule(mapping: object, order: int) -> ExactLineJoinRule:
    if not isinstance(mapping, tuple) or len(mapping) != 3 or any(not isinstance(value, str) for value in mapping):
        raise ModifierContractError("line join mappings must be three-string tuples or rule values")
    left, right, replacement = mapping
    if not left or not right or not replacement:
        raise ModifierContractError("legacy line join mapping fields must be non-empty")
    if any(character.isspace() for value in mapping for character in value):
        raise ModifierContractError("legacy line join mapping fields cannot contain whitespace")
    return ExactLineJoinRule(rule_id=f"legacy.{order:04d}", left=left, right=right, replacement=replacement)


def _build_lexicon(rule: LexicalLineJoinRule) -> _LexiconAdapter:
    if rule.backend is LexiconBackend.SPELLCHECKER:
        return _SpellcheckerAdapter(rule.language, rule.case_sensitive)
    return _WordfreqAdapter(rule.language)


def _build_hyphenator(language: str) -> tuple[_Hyphenator, str]:
    if _Pyphen is None:
        raise ModifierContractError("Pyphen validation requires the 'lexical' extra")
    pyphen_version = _installed_version("pyphen")
    try:
        return _Pyphen(lang=language), pyphen_version
    except Exception as error:
        raise ModifierContractError("Pyphen could not load the requested language") from error


def _prepared_rules(items: Iterable[LineJoinMapping | LineJoinRule]) -> tuple[_PreparedRule, ...]:
    try:
        iterator = iter(items)
    except TypeError as error:
        raise ModifierContractError("line join mappings must be iterable") from error
    prepared: list[_PreparedRule] = []
    seen_ids: set[str] = set()
    seen_legacy_pairs: set[tuple[str, str]] = set()
    for order, item in enumerate(iterator):
        if isinstance(
            item,
            (ExactLineJoinRule, KeepLineJoinRule, RegexLineJoinRule, LineEndRegexRule, LexicalLineJoinRule),
        ):
            rule = item
            is_public_rule = True
        else:
            rule = _legacy_rule(item, order)
            is_public_rule = False
        if rule.rule_id in seen_ids:
            raise ModifierContractError("line join rule_id values must be unique")
        seen_ids.add(rule.rule_id)
        if not is_public_rule:
            assert isinstance(rule, ExactLineJoinRule)
            pair = (rule.left, rule.right)
            if pair in seen_legacy_pairs:
                raise ModifierContractError("legacy line join mappings cannot repeat a fragment pair")
            seen_legacy_pairs.add(pair)
        left_regex, right_regex = _validate_rule(rule)
        lexicon: _LexiconAdapter | None = None
        hyphenator: _Hyphenator | None = None
        versions: list[tuple[str, str]] = []
        if isinstance(rule, LexicalLineJoinRule):
            lexicon = _build_lexicon(rule)
            versions.append((rule.backend.value, lexicon.package_version))
            if rule.hyphenation_language is not None:
                hyphenator, pyphen_version = _build_hyphenator(rule.hyphenation_language)
                versions.append(("pyphen", pyphen_version))
        prepared.append(
            _PreparedRule(
                rule=rule,
                order=order,
                left_regex=left_regex,
                right_regex=right_regex,
                lexicon=lexicon,
                hyphenator=hyphenator,
                package_versions=tuple(versions),
            )
        )
    return tuple(prepared)


def _literal_span(
    text: str,
    literal: str,
    *,
    suffix: bool,
    normalization: UnicodeNormalization | None,
    case_sensitive: bool,
) -> tuple[int, int] | None:
    view = _text_view(text, normalization, case_sensitive)
    expected = _transform_text(literal, normalization, case_sensitive)
    if suffix:
        if not view.text.endswith(expected):
            return None
        view_start, view_end = len(view.text) - len(expected), len(view.text)
    else:
        if not view.text.startswith(expected):
            return None
        view_start, view_end = 0, len(expected)
    return view.source_span(view_start, view_end)


def _regex_match(
    compiled: re.Pattern[str],
    text: str,
    *,
    suffix: bool,
    normalization: UnicodeNormalization | None,
) -> tuple[tuple[int, int], dict[str, str]] | None:
    view = _text_view(text, normalization, True)
    if suffix:
        match = next(
            (
                candidate
                for start in range(len(view.text))
                if (candidate := compiled.match(view.text, start)) is not None
                and candidate.end() == len(view.text)
                and candidate.start() != candidate.end()
            ),
            None,
        )
    else:
        candidate = compiled.match(view.text)
        match = candidate if candidate is not None and candidate.start() != candidate.end() else None
    if match is None or match.start() == match.end():
        return None
    source_span = view.source_span(match.start(), match.end())
    if source_span is None:
        return None
    captures: dict[str, str] = {}
    for name in compiled.groupindex:
        capture_start, capture_end = match.span(name)
        if capture_start < 0:
            captures[name] = ""
            continue
        capture_span = view.source_span(capture_start, capture_end)
        if capture_span is None:
            return None
        captures[name] = text[capture_span[0] : capture_span[1]]
    return source_span, captures


def _expand_replacement(replacement: str, captures: dict[str, str]) -> str:
    return _NAMED_REFERENCE.sub(lambda match: captures[match.group("name")], replacement)


def _lexical_candidate(
    prepared: _PreparedRule,
    rule: LexicalLineJoinRule,
    left: str,
    right: str,
    position: int,
) -> str | None:
    assert prepared.lexicon is not None
    rendered = {
        LexicalCandidateForm.JOINED: left + right,
        LexicalCandidateForm.HYPHENATED: left + "-" + right,
        LexicalCandidateForm.SPACED: left + " " + right,
    }
    survivors: list[tuple[int, str, _LexicalEvidence]] = []
    for order, form in enumerate(rule.candidate_forms):
        candidate = rendered[form]
        query = _transform_text(candidate, rule.normalization, rule.case_sensitive)
        evidence = prepared.lexicon.evidence(query, form, left, right)
        if evidence is None or evidence.admission_score < rule.minimum_score:
            continue
        if form is LexicalCandidateForm.JOINED and prepared.hyphenator is not None:
            joined_query = _transform_text(left + right, rule.normalization, rule.case_sensitive)
            left_query = _transform_text(left, rule.normalization, rule.case_sensitive)
            if len(left_query) not in prepared.hyphenator.positions(joined_query):
                continue
        survivors.append((order, candidate, evidence))
    if not survivors:
        return None
    if len(survivors) == 1:
        return survivors[0][1]
    if all(candidate[2].comparable_score is not None for candidate in survivors):
        def ranking_key(candidate: tuple[int, str, _LexicalEvidence]) -> tuple[float, int]:
            score = candidate[2].comparable_score
            assert score is not None
            return -score, candidate[0]

        ranked = sorted(survivors, key=ranking_key)
        top_score = ranked[0][2].comparable_score
        second_score = ranked[1][2].comparable_score
        assert top_score is not None and second_score is not None
        if top_score > second_score and top_score - second_score >= rule.minimum_score_margin:
            return ranked[0][1]
    if rule.ambiguity is LexicalAmbiguityPolicy.ERROR:
        raise ModifierContractError(f"ambiguous lexical line join at position {position}: {rule.rule_id}")
    return None


def _match_rule(
    prepared: _PreparedRule,
    left_text: str,
    right_text: str,
    block: LineJoinBlock,
    position: int,
) -> _RuleMatch | None:
    rule = prepared.rule
    if block not in rule.blocks or not left_text.endswith(rule.separator):
        return None
    content_without_separator = left_text[: len(left_text) - len(rule.separator)] if rule.separator else left_text
    if isinstance(rule, (ExactLineJoinRule, KeepLineJoinRule)):
        left_span = _literal_span(
            content_without_separator,
            rule.left,
            suffix=True,
            normalization=rule.normalization,
            case_sensitive=rule.case_sensitive,
        )
        right_span = _literal_span(
            right_text,
            rule.right,
            suffix=False,
            normalization=rule.normalization,
            case_sensitive=rule.case_sensitive,
        )
        if left_span is None or right_span is None:
            return None
        if rule.require_word_boundaries and not _word_boundaries_hold(
            content_without_separator, left_span[0], right_text, right_span[1]
        ):
            return None
        return _RuleMatch(
            rule_id=rule.rule_id,
            order=prepared.order,
            priority=rule.priority,
            left_start=left_span[0],
            right_end=right_span[1],
            replacement=rule.replacement if isinstance(rule, ExactLineJoinRule) else "",
            line_break=rule.line_break if isinstance(rule, ExactLineJoinRule) else LineBreakPolicy.PRESERVE,
            keep=isinstance(rule, KeepLineJoinRule),
        )
    if isinstance(rule, RegexLineJoinRule):
        assert prepared.left_regex is not None and prepared.right_regex is not None
        left_match = _regex_match(
            prepared.left_regex,
            content_without_separator,
            suffix=True,
            normalization=rule.normalization,
        )
        right_match = _regex_match(
            prepared.right_regex,
            right_text,
            suffix=False,
            normalization=rule.normalization,
        )
        if left_match is None or right_match is None:
            return None
        captures = left_match[1] | right_match[1]
        return _RuleMatch(
            rule.rule_id,
            prepared.order,
            rule.priority,
            left_match[0][0],
            right_match[0][1],
            _expand_replacement(rule.replacement, captures),
            rule.line_break,
        )
    if isinstance(rule, LineEndRegexRule):
        assert prepared.right_regex is not None
        right_match = _regex_match(
            prepared.right_regex,
            right_text,
            suffix=False,
            normalization=rule.normalization,
        )
        if right_match is None:
            return None
        return _RuleMatch(
            rule.rule_id,
            prepared.order,
            rule.priority,
            len(content_without_separator),
            0,
            "",
            rule.line_break,
        )

    assert prepared.left_regex is not None and prepared.right_regex is not None
    left_match = _regex_match(
        prepared.left_regex,
        content_without_separator,
        suffix=True,
        normalization=rule.normalization,
    )
    right_match = _regex_match(
        prepared.right_regex,
        right_text,
        suffix=False,
        normalization=rule.normalization,
    )
    if left_match is None or right_match is None:
        return None
    left = content_without_separator[left_match[0][0] : left_match[0][1]]
    right = right_text[right_match[0][0] : right_match[0][1]]
    replacement = _lexical_candidate(prepared, rule, left, right, position)
    if replacement is None:
        return None
    return _RuleMatch(
        rule.rule_id,
        prepared.order,
        rule.priority,
        left_match[0][0],
        right_match[0][1],
        replacement,
        LineBreakPolicy.DELETE,
    )


def _boundary_between(
    markdown: str,
    lines: tuple[PhysicalLine, ...],
    left: _ScannedLine,
    right: _ScannedLine,
    max_blank_lines: int,
) -> _Boundary | None:
    if right.physical_index <= left.physical_index:
        raise ModifierContractError("line join scanner produced non-monotonic physical lines")
    intervening = lines[left.physical_index + 1 : right.physical_index]
    if len(intervening) > max_blank_lines or any(not line.is_blank(markdown) for line in intervening):
        return None
    ending = left.physical.line_ending(markdown)
    if not ending or any(line.line_ending(markdown) != ending for line in intervening):
        return None
    return _Boundary(
        markdown[left.physical.content_end : right.logical_start],
        ending,
        right.prefix,
        len(intervening),
    )


def _compatible_blocks(left: _ScannedLine, right: _ScannedLine) -> bool:
    return left.block is not None and left.block is right.block and left.scope == right.scope


def _select_match(
    prepared_rules: tuple[_PreparedRule, ...],
    left_text: str,
    right_text: str,
    block: LineJoinBlock,
    policy: LineJoinConflictPolicy,
    position: int,
) -> _RuleMatch | None:
    matches = tuple(
        match
        for prepared in prepared_rules
        if (match := _match_rule(prepared, left_text, right_text, block, position)) is not None
    )
    if not matches:
        return None
    if policy is LineJoinConflictPolicy.ERROR and len(matches) > 1:
        rule_ids = ", ".join(match.rule_id for match in matches)
        raise ModifierContractError(f"conflicting line join rules at position {position}: {rule_ids}")
    if policy is LineJoinConflictPolicy.FIRST:
        return matches[0]
    return min(matches, key=lambda match: (-match.priority, match.order))


def _paragraph_boundary(block: LineJoinBlock, ending: str, right_prefix: str) -> str:
    quote_end, quote_depth = _quote_prefix(right_prefix)
    if block is LineJoinBlock.BLOCK_QUOTE or quote_depth > 0:
        return ending + right_prefix[:quote_end].rstrip() + ending + right_prefix
    return ending + ending + right_prefix


def _render_boundary(policy: LineBreakPolicy, boundary: _Boundary, block: LineJoinBlock) -> str:
    if policy is LineBreakPolicy.PRESERVE:
        return boundary.raw
    if policy is LineBreakPolicy.DELETE:
        return ""
    if policy is LineBreakPolicy.SPACE:
        return " "
    return _paragraph_boundary(block, boundary.line_ending, boundary.right_prefix)


def _apply_match(
    state: _ChainState,
    match: _RuleMatch,
    boundary: _Boundary,
    right: _ScannedLine,
    right_text: str,
    block: LineJoinBlock,
) -> None:
    rendered_prefix = state.rendered[: -len(state.tail)] if state.tail else state.rendered
    left_before = state.tail[: match.left_start]
    right_after = right_text[match.right_end :]
    rendered_boundary = _render_boundary(match.line_break, boundary, block)
    state.rendered = rendered_prefix + left_before + match.replacement + rendered_boundary + right_after
    if "\r" in rendered_boundary or "\n" in rendered_boundary:
        state.tail = right_after
    else:
        state.tail = left_before + match.replacement + rendered_boundary + right_after
    state.end = right.logical_end
    state.last_line = right
    state.rule_ids.append(match.rule_id)
    state.changed = True
    if state.line_ending is None:
        state.line_ending = boundary.line_ending


def _proposal(snapshot: DocumentSnapshot, state: _ChainState) -> ProposedChange:
    expected = snapshot.markdown[state.start : state.end]
    if expected == state.rendered:
        raise ModifierContractError("line join planning produced an unchanged edit")
    return ProposedChange(
        snapshot_sha256=snapshot.sha256,
        reason=f"按显式跨行规则合并片段：{', '.join(state.rule_ids)}",
        edits=(
            TextEdit(
                snapshot_sha256=snapshot.sha256,
                span=TextSpan(state.start, state.end),
                expected_text=expected,
                replacement=state.rendered,
            ),
        ),
    )


def _rule_record(prepared: _PreparedRule) -> dict[str, object]:
    rule = prepared.rule
    record: dict[str, object] = {
        "blocks": tuple(sorted(block.value for block in rule.blocks)),
        "case_sensitive": rule.case_sensitive,
        "normalization": rule.normalization.value if rule.normalization is not None else None,
        "order": prepared.order,
        "priority": rule.priority,
        "rule_id": rule.rule_id,
        "rule_type": type(rule).__name__,
        "separator": rule.separator,
    }
    if isinstance(rule, (ExactLineJoinRule, KeepLineJoinRule)):
        record.update(
            {
                "left": rule.left,
                "require_word_boundaries": rule.require_word_boundaries,
                "right": rule.right,
            }
        )
        if isinstance(rule, ExactLineJoinRule):
            record.update({"line_break": rule.line_break.value, "replacement": rule.replacement})
    elif isinstance(rule, RegexLineJoinRule):
        record.update(
            {
                "left_pattern": rule.left_pattern,
                "line_break": rule.line_break.value,
                "replacement": rule.replacement,
                "right_pattern": rule.right_pattern,
            }
        )
    elif isinstance(rule, LineEndRegexRule):
        record.update({"line_break": rule.line_break.value, "right_pattern": rule.right_pattern})
    else:
        record.update(
            {
                "ambiguity": rule.ambiguity.value,
                "backend": rule.backend.value,
                "candidate_forms": tuple(form.value for form in rule.candidate_forms),
                "hyphenation_language": rule.hyphenation_language,
                "language": rule.language,
                "left_pattern": rule.left_pattern,
                "minimum_score": float(rule.minimum_score),
                "minimum_score_margin": float(rule.minimum_score_margin),
                "package_versions": prepared.package_versions,
                "right_pattern": rule.right_pattern,
            }
        )
    return record


def mapped_line_join(
    mappings: Iterable[LineJoinMapping | LineJoinRule],
    *,
    conflict_policy: LineJoinConflictPolicy = LineJoinConflictPolicy.PRIORITY,
    max_intervening_blank_lines: int = 1,
) -> Modifier:
    """Create a deterministic modifier from explicit cross-line join rules."""
    if not isinstance(conflict_policy, LineJoinConflictPolicy):
        raise ModifierContractError("conflict_policy must be a LineJoinConflictPolicy value")
    if type(max_intervening_blank_lines) is not int or max_intervening_blank_lines not in {0, 1}:
        raise ModifierContractError("max_intervening_blank_lines must be integer 0 or 1")
    rules = _prepared_rules(mappings)

    def propose(snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        markdown = snapshot.markdown
        physical = physical_lines(markdown)
        scanned = _scan_lines(markdown)
        if len(scanned) < 2 or not rules:
            return ()
        proposals: list[ProposedChange] = []
        first = scanned[0]
        first_content = first.logical_content(markdown)
        state = _ChainState(first.logical_start, first.logical_end, first_content, first_content, first, [])
        for right in scanned[1:]:
            boundary = _boundary_between(
                markdown,
                physical,
                state.last_line,
                right,
                max_intervening_blank_lines,
            )
            selected: _RuleMatch | None = None
            if boundary is not None and _compatible_blocks(state.last_line, right):
                assert right.block is not None
                selected = _select_match(
                    rules,
                    state.tail,
                    right.logical_content(markdown),
                    right.block,
                    conflict_policy,
                    state.last_line.physical.content_end,
                )
            if selected is not None and not selected.keep:
                assert boundary is not None and right.block is not None
                if state.line_ending is not None and state.line_ending != boundary.line_ending:
                    right_content = right.logical_content(markdown)
                    state = _ChainState(
                        right.logical_start,
                        right.logical_end,
                        right_content,
                        right_content,
                        right,
                        [],
                    )
                    continue
                _apply_match(
                    state,
                    selected,
                    boundary,
                    right,
                    right.logical_content(markdown),
                    right.block,
                )
                continue
            if state.changed:
                proposals.append(_proposal(snapshot, state))
            right_content = right.logical_content(markdown)
            state = _ChainState(right.logical_start, right.logical_end, right_content, right_content, right, [])
        if state.changed:
            proposals.append(_proposal(snapshot, state))
        if any(
            previous.edits[0].span.end > current.edits[0].span.start
            for previous, current in pairwise(proposals)
        ):
            raise ModifierContractError("line join planning produced overlapping edits")
        return tuple(proposals)

    return Modifier(
        modifier_id="markdown.mapped_line_join",
        version="2.0.1",
        parameters={
            "conflict_policy": conflict_policy.value,
            "max_intervening_blank_lines": max_intervening_blank_lines,
            "rules": tuple(_rule_record(rule) for rule in rules),
        },
        applicability=_APPLICABILITY,
        propose=propose,
    )
