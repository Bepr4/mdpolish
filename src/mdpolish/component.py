"""Component extension contract for the mdpolish core."""

from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import cast, final

from mdpolish.models import ComponentInfo, DocumentSnapshot, Parameters, ParameterValue, ProposedChange

_COMPONENT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_SEMVER_PATTERN = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")


class ComponentContractError(ValueError):
    """A component does not satisfy the approved extension contract."""


def _freeze_parameter(value: object) -> ParameterValue:
    if value is None or isinstance(value, (str, bool)) or type(value) is int:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ComponentContractError("component parameters cannot contain non-finite floats")
        return value
    if isinstance(value, Mapping):
        pairs: list[tuple[str, ParameterValue]] = []
        for key, nested_value in value.items():
            if not isinstance(key, str) or not key:
                raise ComponentContractError("component parameter mapping keys must be non-empty strings")
            pairs.append((key, _freeze_parameter(nested_value)))
        return tuple(sorted(pairs, key=lambda pair: pair[0]))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_parameter(item) for item in value)
    raise ComponentContractError("component parameters must contain only deterministic basic data")


def _freeze_parameters(parameters: object) -> Parameters:
    if not isinstance(parameters, Mapping):
        raise ComponentContractError("component parameters must be a mapping")
    frozen = _freeze_parameter(parameters)
    if not isinstance(frozen, tuple):
        raise AssertionError("a mapping must normalize to a tuple")
    return cast(Parameters, frozen)


class Component(ABC):
    """Base class for deterministic, side-effect-free cleaning components."""

    @property
    @abstractmethod
    def component_id(self) -> str:
        """Return the stable lowercase identity of this component."""

    @property
    @abstractmethod
    def version(self) -> str:
        """Return this component's MAJOR.MINOR.PATCH version."""

    @property
    @abstractmethod
    def parameters(self) -> Mapping[str, object]:
        """Return the current deterministic parameter values."""

    @property
    @abstractmethod
    def applicability(self) -> str:
        """Describe handled structures, strict preconditions, and exclusions."""

    @abstractmethod
    def _propose_changes(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        """Return exact, automatically applicable changes for this snapshot."""

    @final
    def _component_info(self) -> ComponentInfo:
        component_id = self.component_id
        version = self.version
        applicability = self.applicability

        if not isinstance(component_id, str) or _COMPONENT_ID_PATTERN.fullmatch(component_id) is None:
            raise ComponentContractError("component_id must be a stable lowercase identifier")
        if not isinstance(version, str) or _SEMVER_PATTERN.fullmatch(version) is None:
            raise ComponentContractError("component version must use MAJOR.MINOR.PATCH")
        if not isinstance(applicability, str) or not applicability.strip():
            raise ComponentContractError("component applicability must be a non-empty string")

        return ComponentInfo(
            component_id=component_id,
            version=version,
            parameters=_freeze_parameters(self.parameters),
            applicability=applicability,
        )

    @final
    def _collect_proposals(self, snapshot: DocumentSnapshot) -> tuple[ProposedChange, ...]:
        if not isinstance(snapshot, DocumentSnapshot):
            raise ComponentContractError("components require a DocumentSnapshot")
        proposals = self._propose_changes(snapshot)
        if not isinstance(proposals, tuple):
            raise ComponentContractError("_propose_changes must return a tuple")
        if any(not isinstance(proposal, ProposedChange) for proposal in proposals):
            raise ComponentContractError("_propose_changes must return only ProposedChange values")
        return proposals
