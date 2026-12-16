from math import inf, nan

import pytest

from genesis_med.stat_engine import StatisticalInputError, bh_adjust


def test_bh_matches_hand_calculation_over_full_finite_family() -> None:
    result = bh_adjust({"E": 0.2, "D": 0.04, "C": 0.03, "B": 0.01, "A": 0.01,
                        "missing": nan, "overflow": inf})

    assert result.family_size == 5
    assert [(row.gene_id, row.q_value) for row in result.adjusted] == [
        ("A", 0.025), ("B", 0.025), ("C", 0.05), ("D", 0.05), ("E", 0.2)]
    assert result.excluded_gene_ids == ("missing", "overflow")


def test_bh_is_permutation_invariant_with_ties_zero_and_one() -> None:
    values = {"Z": 1.0, "B": 0.0, "A": 0.0, "Y": 0.8}

    result = bh_adjust(values)

    assert result == bh_adjust(dict(reversed(tuple(values.items()))))
    assert [(row.gene_id, row.q_value) for row in result.adjusted] == [
        ("A", 0.0), ("B", 0.0), ("Y", 1.0), ("Z", 1.0)]


@pytest.mark.parametrize("values", [{}, {"G": nan, "H": -inf}])
def test_bh_empty_finite_family_is_explicit(values: dict[str, float]) -> None:
    result = bh_adjust(values)

    assert result.adjusted == ()
    assert result.family_size == 0
    assert result.excluded_gene_ids == tuple(sorted(values))


@pytest.mark.parametrize("value", [-0.01, 1.01])
def test_bh_rejects_finite_probabilities_outside_unit_interval(value: float) -> None:
    with pytest.raises(StatisticalInputError) as error:
        bh_adjust({"bad": value})

    assert error.value.code == "invalid-p-value"
