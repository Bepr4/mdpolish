"""Functional modifier contract for the mdpolish core."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import cast

from mdpolish.models import DocumentSnapshot, ModifierInfo, Parameters, ParameterValue, ProposedChange

ModifierFunction = Callable[[DocumentSnapshot], tuple[ProposedChange, ...]]

_MODIFIER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_SEMVER_PATTERN = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")


class ModifierContractError(ValueError):
    """A modifier does not satisfy the approved extension contract."""


def _freeze_parameter(value: object) -> ParameterValue:
    if value is None or isinstance(value, (str, bool)) or type(value) is int:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ModifierContractError("modifier parameters cannot contain non-finite floats")
        return value
    if isinstance(value, Mapping):
        pairs: list[tuple[str, ParameterValue]] = []
        for key, nested_value in value.items():
            if not isinstance(key, str) or not key:
                raise ModifierContractError("modifier parameter mapping keys must be non-empty strings")
            pairs.append((key, _freeze_parameter(nested_value)))
        return tuple(sorted(pairs, key=lambda pair: pair[0]))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_parameter(item) for item in value)
    raise ModifierContractError("modifier parameters must contain only deterministic basic data")


def _freeze_parameters(parameters: Mapping[str, object] | Parameters) -> Parameters:
    if isinstance(parameters, Mapping):
        frozen = _freeze_parameter(parameters)
        if not isinstance(frozen, tuple):
            raise AssertionError("a mapping must normalize to a tuple")
        return cast(Parameters, frozen)
    if not isinstance(parameters, tuple):
        raise ModifierContractError("modifier parameters must be a mapping or normalized parameter tuple")

    normalized: dict[str, ParameterValue] = {}
    for pair in parameters:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ModifierContractError("normalized modifier parameters must contain key-value tuples")
        key, value = pair
        if not isinstance(key, str) or not key:
            raise ModifierContractError("modifier parameter keys must be non-empty strings")
        if key in normalized:
            raise ModifierContractError("modifier parameter keys must be unique")
        normalized[key] = _freeze_parameter(value)
    return tuple(sorted(normalized.items(), key=lambda pair: pair[0]))


@dataclass(frozen=True, slots=True, init=False)
class Modifier:
    """Immutable metadata paired with a pure proposal function."""

    modifier_id: str
    version: str
    parameters: Parameters
    applicability: str
    propose: ModifierFunction

    def __init__(
        self,
        *,
        modifier_id: str,
        version: str,
        parameters: Mapping[str, object] | Parameters,
        applicability: str,
        propose: ModifierFunction,
    ) -> None:
        if not isinstance(modifier_id, str) or _MODIFIER_ID_PATTERN.fullmatch(modifier_id) is None:
            raise ModifierContractError("modifier_id must be a stable lowercase identifier")
        if not isinstance(version, str) or _SEMVER_PATTERN.fullmatch(version) is None:
            raise ModifierContractError("modifier version must use MAJOR.MINOR.PATCH")
        if not isinstance(applicability, str) or not applicability.strip():
            raise ModifierContractError("modifier applicability must be a non-empty string")
        if not callable(propose):
            raise ModifierContractError("modifier propose must be callable")

        object.__setattr__(self, "modifier_id", modifier_id)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "parameters", _freeze_parameters(parameters))
        object.__setattr__(self, "applicability", applicability)
        object.__setattr__(self, "propose", propose)

    def _info(self) -> ModifierInfo:
        return ModifierInfo(
            modifier_id=self.modifier_id,
            version=self.version,
            parameters=self.parameters,
            applicability=self.applicability,
        )


def collect_proposals(modifier: Modifier, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
    """Call one modifier and validate the proposal container contract."""
    if not isinstance(modifier, Modifier):
        raise ModifierContractError("pipeline entries must be Modifier instances")
    if not isinstance(snapshot, DocumentSnapshot):
        raise ModifierContractError("modifiers require a DocumentSnapshot")
    proposals = modifier.propose(snapshot)
    if not isinstance(proposals, tuple):
        raise ModifierContractError("modifier propose must return a tuple")
    if any(not isinstance(proposal, ProposedChange) for proposal in proposals):
        raise ModifierContractError("modifier propose must return only ProposedChange values")
    return proposals
