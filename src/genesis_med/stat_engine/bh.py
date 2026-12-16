"""Benjamini-Hochberg adjustment over the complete finite input family."""

from collections.abc import Mapping
from math import isfinite

from genesis_med.schemas import DomainModel

from .protocol import StatisticalInputError


class AdjustedPValue(DomainModel):
    gene_id: str
    p_value: float
    q_value: float


class BHResult(DomainModel):
    adjusted: tuple[AdjustedPValue, ...]
    excluded_gene_ids: tuple[str, ...]
    family_size: int


def bh_adjust(p_values: Mapping[str, float]) -> BHResult:
    """Return (p, gene_id)-ordered rows and explicit nonfinite exclusions; never prefilter hits."""
    finite = []
    excluded = []
    for gene_id, p_value in p_values.items():
        if not isfinite(p_value):
            excluded.append(gene_id)
        else:
            if not 0. <= p_value <= 1.:
                raise StatisticalInputError("invalid-p-value", gene_id)
            finite.append((p_value, gene_id))
    finite.sort()
    family_size = len(finite)
    adjusted = []
    running = 1.
    for rank in range(family_size, 0, -1):
        p_value, gene_id = finite[rank - 1]
        running = min(running, p_value * (family_size / rank))
        adjusted.append(AdjustedPValue(gene_id=gene_id, p_value=p_value, q_value=running))
    return BHResult(adjusted=tuple(reversed(adjusted)), excluded_gene_ids=tuple(sorted(excluded)),
                    family_size=family_size)
