"""Independent SciPy reference derivation; run using the existing project environment.

UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/generate_reference_fixtures.py [--check]
No production module, production output, test fixture helper or subprocess is used.
"""

import hashlib
import importlib.metadata
import json
import math
import statistics
import sys
from dataclasses import asdict, dataclass
from itertools import accumulate
from pathlib import Path
from typing import Final

from scipy.optimize import brentq
from scipy.special import digamma, polygamma
from scipy.stats import chi2, invgamma, t

ROOT: Final = Path(__file__).resolve().parents[1]
OUTPUT: Final = ROOT / "tests/fixtures/stat/reference_vectors.json"
DESIGN: Final = ROOT / ".omo/evidence/task-8/design.md"


@dataclass(frozen=True, slots=True)
class Tolerance:
    rtol: float = 1e-6
    atol: float = 1e-12
    population_d0_rtol: float | None = None


@dataclass(frozen=True, slots=True)
class Provenance:
    derivation: str
    tolerance: Tolerance
    design_sha256: str
    script: str = "scripts/generate_reference_fixtures.py"
    date: str = "2026-12-07"
    references: tuple[str, ...] = (
        "https://doi.org/10.2202/1544-6115.1027",
        "https://docs.scipy.org/doc/scipy/reference/generated/scipy.special.polygamma.html",
        "https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.t.html",
        "https://docs.scipy.org/doc/scipy/reference/generated/scipy.stats.invgamma.html",
    )


@dataclass(frozen=True, slots=True)
class Prior:
    d0: float
    s0_squared: float
    positive_gene_count: int
    zero_gene_count: int = 0
    infinite: bool = False


@dataclass(frozen=True, slots=True)
class Gene:
    gene_id: str
    beta: float
    residual_variance: float
    variance_factor: float
    posterior_variance: float
    standard_error: float
    moderated_t: float
    p_value: float
    q_value: float
    ci_low: float
    ci_high: float


@dataclass(frozen=True, slots=True)
class Panel:
    gene_ids: tuple[str, ...]
    effects: tuple[float, ...]
    variances: tuple[float, ...]
    residual_df: int
    variance_factor: float
    selected_indices: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ClosedForm:
    provenance: Provenance
    gene_ids: tuple[str, ...]
    disease: tuple[float, ...]
    expression: tuple[tuple[float, ...], ...]
    residual_df: int
    total_df: float
    prior: Prior
    genes: tuple[Gene, ...]


@dataclass(frozen=True, slots=True)
class Simulation:
    provenance: Provenance
    count: int
    prior_seed: int
    residual_seed: int
    known_d0: float
    inverse_gamma_shape: float
    inverse_gamma_scale: float
    population_d03_scale: float
    population_log_variance: float
    samples_per_group: int
    beta_cycle: tuple[float, ...]
    selected_indices: tuple[int, ...]
    residual_variances: tuple[float, ...]
    residual_df: int
    total_df: float
    prior: Prior
    genes: tuple[Gene, ...]


@dataclass(frozen=True, slots=True)
class ReferencePack:
    schema_version: str
    generator_sha256: str
    scipy_version: str
    numpy_version: str
    closed_form: ClosedForm
    simulation: Simulation


def invert_trigamma(target: float) -> float:
    return 2. * brentq(lambda shape: float(polygamma(1, shape)) - target,
                       1e-4, 5e6, xtol=1e-12, rtol=1e-12)


def downstream(panel: Panel, prior: Prior) -> tuple[Gene, ...]:
    df = panel.residual_df + prior.d0
    posteriors = tuple((panel.residual_df * value + prior.d0 * prior.s0_squared) / df
                       for value in panel.variances)
    errors = tuple(math.sqrt(value * panel.variance_factor) for value in posteriors)
    statistics_t = tuple(beta / se for beta, se in zip(panel.effects, errors, strict=True))
    p_values = tuple(2. * float(t.sf(abs(value), df)) for value in statistics_t)
    critical = float(t.ppf(0.975, df))
    order = sorted(range(len(p_values)), key=lambda i: (p_values[i], panel.gene_ids[i]))
    rank_scaled = tuple(min(1., len(order) * p_values[i] / rank)
                        for rank, i in enumerate(order, 1))
    # BH's rank-tail minimum, evaluated independently of production bh_adjust.
    tail_minima = tuple(reversed(tuple(accumulate(reversed(rank_scaled), min))))
    q_values = dict(zip(order, tail_minima, strict=True))
    return tuple(Gene(
        gene_id=panel.gene_ids[i], beta=panel.effects[i], residual_variance=panel.variances[i],
        variance_factor=panel.variance_factor, posterior_variance=posteriors[i],
        standard_error=errors[i], moderated_t=statistics_t[i], p_value=p_values[i],
        q_value=q_values[i], ci_low=panel.effects[i] - critical * errors[i],
        ci_high=panel.effects[i] + critical * errors[i]) for i in panel.selected_indices)


def derive() -> ReferencePack:
    design_hash = hashlib.sha256(DESIGN.read_bytes()).hexdigest()
    d0 = invert_trigamma(math.log(16.) ** 2 - float(polygamma(1, 3.)))
    scale = (2. / 3.) * math.exp(math.log(3.) - float(digamma(3.)))
    prior = Prior(d0=d0, s0_squared=scale, positive_gene_count=3)
    small = Panel(("REF_A", "REF_B", "REF_C"), (1.5, -0.75, 0.125),
                  (1. / 24., 2. / 3., 32. / 3.), 6, 0.5, (0, 1, 2))
    closed = ClosedForm(
        provenance=Provenance(
            "Group residuals (-a,0,0,a) twice: a=(1/4,1,4); beta=(3/2,-3/4,1/8); "
            "d=6, v=1/2, RSS=(1/4,4,64). log sample variance=log(16)^2; "
            "log mean=log(2/3). D-03 prior via independent Brent; SciPy t tails/CI; BH.",
            Tolerance(), design_hash),
        gene_ids=small.gene_ids, disease=(0.,) * 4 + (1.,) * 4,
        expression=((1.75, 2., 2., 2.25, 3.25, 3.5, 3.5, 3.75),
                    (4., 5., 5., 6., 3.25, 4.25, 4.25, 5.25),
                    (-5., -1., -1., 3., -4.875, -0.875, -0.875, 3.125)),
        residual_df=6, total_df=6. + d0, prior=prior, genes=downstream(small, prior))
    count, prior_seed, residual_seed = 32768, 2026120708, 2026120709
    latent = invgamma.rvs(a=5., scale=10., size=count, random_state=prior_seed)
    residual = chi2.rvs(df=20., size=count, random_state=residual_seed)
    observed = tuple(float(v * u / 20.) for v, u in zip(latent, residual, strict=True))
    logs = tuple(math.log(value) for value in observed)
    target = max(statistics.variance(logs) - float(polygamma(1, 10.)), 1e-8)
    fitted = Prior(d0=invert_trigamma(target),
                   s0_squared=math.exp(statistics.mean(logs) - float(digamma(10.))
                                       + math.log(10.)), positive_gene_count=count)
    cycle, selected = (0., 0.5, -1., 2.), (0, 1, 2, 3, 8191, 32767)
    large = Panel(tuple(f"SIM{i:05d}" for i in range(count)),
                  tuple(cycle[i % 4] for i in range(count)), observed, 20, 2. / 11., selected)
    simulation = Simulation(
        provenance=Provenance(
            "One iid inverse-gamma(5,scale=10) variance panel times independent chi2(20)/20; "
            "separate fixed integer streams; N=32768 fixed prospectively. Unbiased sample "
            "log variance minus trigamma(10), independent Brent inversion. D-03 scale is "
            "exp(mean(corrected log variance)), not inverse-gamma scale. Downstream uses "
            "22-sample sufficient-statistic embedding, not iid expression or CI coverage.",
            Tolerance(population_d0_rtol=0.05), design_hash),
        count=count, prior_seed=prior_seed, residual_seed=residual_seed, known_d0=10.,
        inverse_gamma_shape=5., inverse_gamma_scale=10.,
        population_d03_scale=10. * math.exp(-float(digamma(5.))),
        population_log_variance=float(polygamma(1, 5.) + polygamma(1, 10.)),
        samples_per_group=11, beta_cycle=cycle, selected_indices=selected,
        residual_variances=observed, residual_df=20, total_df=20. + fitted.d0,
        prior=fitted, genes=downstream(large, fitted))
    script_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return ReferencePack("stat-reference.v1", script_hash,
                         importlib.metadata.version("scipy"), importlib.metadata.version("numpy"),
                         closed, simulation)


def render() -> bytes:
    return (json.dumps(asdict(derive()), sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def main() -> int:
    match sys.argv[1:]:
        case []:
            data = render()
            OUTPUT.parent.mkdir(parents=True, exist_ok=True)
            OUTPUT.write_bytes(data)
            print(f"GENERATED {OUTPUT.relative_to(ROOT)} sha256={hashlib.sha256(data).hexdigest()}")
            return 0
        case ["--check"]:
            data = render()
            if not OUTPUT.exists() or OUTPUT.read_bytes() != data:
                print("STALE_REFERENCE_FIXTURE: regenerate with the documented command")
                return 1
            print(f"CURRENT_REFERENCE_FIXTURE sha256={hashlib.sha256(data).hexdigest()}")
            return 0
        case _:
            raise SystemExit("usage: generate_reference_fixtures.py [--check]")


if __name__ == "__main__":
    raise SystemExit(main())
