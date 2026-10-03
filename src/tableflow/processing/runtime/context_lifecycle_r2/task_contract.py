"""Minimal model-owned task contract for offline lifecycle experiments."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Mapping


_PUBLIC_FIELDS = (
    "explicit_constraints",
    "write_targets",
    "preserve_targets",
    "periods",
    "unresolved",
)


@dataclass(frozen=True)
class ContractProjection:
    contract: dict[str, Any]
    omitted_fields: tuple[str, ...]


def project_minimal_contract(raw: Mapping[str, Any] | None) -> ContractProjection:
    """Keep useful coverage facts without making them a semantic gate.

    The projection intentionally omits formula graphs, hashes, manifests and
    internal diagnostics.  Omitting the contract entirely remains valid; this
    helper only makes a model-supplied contract compact when it exists.
    """

    if not isinstance(raw, Mapping):
        return ContractProjection({}, ())
    contract = {
        key: deepcopy(raw[key])
        for key in _PUBLIC_FIELDS
        if key in raw and raw[key] not in (None, "", [], {})
    }
    omitted = tuple(sorted(str(key) for key in raw if key not in _PUBLIC_FIELDS))
    return ContractProjection(contract, omitted)

