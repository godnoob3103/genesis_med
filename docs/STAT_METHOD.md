# Statistical method and independent references

The public protocol is `stat.v1`: `StatisticalRunner.run_de(DEConfig) -> DEResult`.
The implemented method identifier is `smyth2004-nonrobust-moment`. It implements
the project's fixed D-03/D-04 moment convention, motivated by Smyth (2004).
These references establish agreement with that convention on the supplied
inputs. They do not establish external R/limma parity or scientific validity
for arbitrary datasets.

## Model and input contract

`DEConfig` carries a `ResearchPlan`, unique gene IDs, log2 expression in
gene-by-sample order, disease indicators, and pre-encoded numeric covariates.
D=1 means `plan.contrast.case`, D=0 means `plan.contrast.control`; beta is
case minus control on the log2 scale. The plan fixes q <= 0.05 and |beta| >= 0.5.
Sample order must match throughout. No normalization or categorical encoding is
performed by this runner.

For each finite gene, fit y_g = X b_g + epsilon_g with X=[1,D,Z...]. Write
d=n-rank(X), beta_g=b_g[D], RSS_g=||y_g-X b_g||^2, s_g^2=RSS_g/d, and
v_g=[(X'X)^(-1)]_[D,D]. Production solves OLS with QR rather than explicitly
inverting X'X. Numeric covariates are centered/scaled, preserving beta for D.
If the design is deficient, remove only collinear covariates in the fixed order
batch, smoking, sex, age, recording each removal. D is never dropped. Invalid
input and unidentifiable disease raise `StatisticalInputError` with a code.
Nonfinite expression/OLS/statistics produce explicit gene exclusions; the result
records the tested family, input count, exclusions and retained design columns.

## D-03 moment prior and D-04 edges

Only strictly positive residual variances inform log moments. With m such genes,

```text
e_g = log(s_g^2) - digamma(d/2) + log(d/2)
e_bar = sum(e_g)/m
V_e = sum((e_g-e_bar)^2)/(m-1)
target = max(V_e - trigamma(d/2), 1e-8)
d0 = 2 * inverse_trigamma(target)
s0^2 = exp(e_bar)
```

The divisor is m-1. Fewer than two positive variances cannot identify this prior.
The shared prior uses all estimable positive-variance genes, before discovery
filtering. Inversion is monotone bisection in production and Brent root solving
in the independent generator. **There is no Newton refinement, no mean-variance
trend and no robust prior fit.**

`s0^2=exp(e_bar)` is the prescribed project convention. For an inverse-gamma
population with shape a and scale b, its population target is
`b*exp(-digamma(a))`. It is neither b nor the conventional inverse-chi-square
scale b/a. Consequently the document and method label make no limma-identical
claim, even when a finite example agrees numerically.

d0 is capped at 1e7, marked `prior.infinite`. The reported total degrees of
freedom remain d+d0. A zero-residual-variance gene does not enter log moments;
its posterior variance is set fully to s0^2, rather than the ordinary weighted
formula. All-zero panels fail instead of inventing a prior. Numerically exact
OLS fits are recognized using the production residual tolerance.

For positive residual variance, downstream quantities are

```text
posterior_g = (d*s_g^2 + d0*s0^2)/(d+d0)
SE_g = sqrt(posterior_g*v_g)
t_g = beta_g/SE_g
p_g = 2*StudentT_sf(abs(t_g), df=d+d0)
CI95_g = beta_g +/- StudentT_ppf(0.975, df=d+d0)*SE_g
```

For the capped/infinite prior, only the CI critical value switches to the
standard-normal 0.975 quantile; p-values still use Student t at d+d0. These
empirical-Bayes intervals are method outputs. Their nominal 95% label is not
a measured coverage claim.

BH uses the full finite tested-gene family, sorted by (p, gene_id). For ordered
p_(i), q_(i)=min(1,min_{j>=i}(m*p_(j)/j)). Discovery requires both fixed gates.
Pathways form a separate BH family.

## The independent fixture pack

`scripts/generate_reference_fixtures.py` imports only the standard library and
SciPy. It never imports or invokes the implementation under test, including
through subprocesses or test helpers. It writes
`tests/fixtures/stat/reference_vectors.json`. Each fixture includes its
derivation, script path, stable date (2026-12-07), frozen-design SHA-256, source
references and tolerances. The pack also binds the generator bytes and records
the installed SciPy and NumPy versions. Serialization is finite, sorted,
indented UTF-8 JSON with LF and one final newline; there is no clock-dependent
field. Reproduction is byte-for-byte in the recorded environment. Different
library versions may change random draws or final floating-point bits.

The three-gene example has four controls and four cases. In each group,
residuals are (-a,0,0,a), a=(1/4,1,4), control means (2,5,-1), and effects
(3/2,-3/4,1/8). Therefore d=6, v=1/2, RSS=(1/4,4,64), and
s^2=(1/24,2/3,32/3). The log sample variance is exactly log(16)^2 and its
log mean is log(2/3). The independently derived prior is approximately
d0=0.7989500361276449, s0^2=0.794821947724208. Reference moderated t values
are (5.8796286469,-1.2846098217,0.0573339656), and p-values are approximately
(0.0006815533348,0.2409614485,0.9559276491). The JSON retains full posterior,
SE, t, p, full-family q and CI precision. Public-runner comparisons use
rtol=1e-6 and atol=1e-12, fixed before generation.

The separate simulation is one iid 32768-gene variance panel. Latent variance
V~InvGamma(shape=5,scale=10) has known d0=10. Independently U~chi2(20), and
the observed residual variance is V*U/20. Prior and residual integer seeds are
2026120708 and 2026120709, respectively. The distribution APIs use their
`random_state` argument; the generator does not reset global RNG state. The
panel size, streams, tolerance and six downstream indices were frozen in
`.omo/evidence/task-8/design.md` before the first recorded fit. There was no
favorable-seed search, stratification, antithetic pairing, averaging of panels
or calibration against production.

Its theoretical log variance is trigamma(5)+trigamma(10). A prospective
delta-method relative SD of about 1.1% motivated the sample size; no empirical
power or coverage experiment was performed. The independent observed fit is
d0=9.906762551609459, a relative error of about 0.9324% against 10; the recovery
gate remains **relative tolerance 0.05**. The D-03 population scale is
10*exp(-digamma(5))=2.217692907297556; the observed scale is
2.213769534664975. No additional scale-recovery tolerance was tuned.

To drive the real public OLS protocol, each sampled variance is embedded in
22 samples: 11 controls with residuals (+sqrt(10*s^2),-sqrt(10*s^2),0,...,0)
and 11 constant cases with effects cycling (0,0.5,-1,2). This gives RSS=20*s^2,
d=20, v=2/11. It tests sufficient statistics and downstream calculations; the
embedding is not iid expression and supplies no interval-coverage estimate.
All 32768 genes inform the prior and BH family. Full downstream references
are stored for preselected indices (0,1,2,3,8191,32767). Independent sample
equations and downstream results use rtol=1e-6, atol=1e-12.

The generator shares SciPy special/distribution routines with production, so
this is independent equation/fixture code rather than independent numerical
library validation. Task 3's earlier dependent quadrature is not this iid
variance panel and is not reused as Task 8 power or coverage evidence.

In PowerShell, from the project root with the existing environment:

```powershell
$env:UV_NO_SYNC='1'
$env:UV_OFFLINE='1'
uv run python scripts/generate_reference_fixtures.py
uv run python scripts/generate_reference_fixtures.py --check
uv run pytest tests/unit/test_stat_reference.py -q
uv run python .omo/evidence/task-8/probe.py
```

`--check` exits 1 with `STALE_REFERENCE_FIXTURE` when checked-in bytes differ;
it never rewrites the fixture. The tests parse the stored numerical references
and call the real `Smyth2004Runner` through `stat.v1`. They compare numbers,
not source text. The producer evidence separately records literal regeneration,
runtime production-d0 mutation and cleanup. Producer checks do not substitute
for the different independent verifier's acceptance decision.

## Adopted bootstrap B(g) and score contract

D-06 defines B(g) as the fraction of 200 within-group subject-cluster resamples
whose disease-effect direction matches the discovery effect. Each subject's
repeated rows stay together; resampling remains within phenotype group. Failed
draws are non-matches and the denominator stays 200. Phase seed material is
SHA-256(plan_sha256 || task_id || "bootstrap"), independent of experimental
arm; it is not the allocation/slot seed (integration decision I-2).

**This B(g) is bootstrap sign stability, not limma's B-statistic (posterior log
odds of differential expression).** The adopted score is
S(g)=0.5E+0.3B+0.2R-P, E=min(|beta|/1,1), with R the five specified completeness
components and P the capped predeclared risk penalties. The top-at-most-ten
registry and bootstrap/scoring implementation belong to Task 9. This fixture
pack validates DE calculations; it does not certify that sibling implementation.

## Adopted GSEA scheme

D-10/`gsea.v1` specifies a preranked list of moderated t statistics, with gene-ID
tie breaking, and weighted Kolmogorov-Smirnov enrichment with weight exponent
p=1. Use 1000 gene-label permutations with phase seed material
SHA-256(plan_sha256 || task_id || "gsea"), again arm-independent. Normalize
ES by mean absolute null ES to obtain NES, report permutation p-values, apply
BH only across the tested pathway family, and retain leading-edge genes.
Empty families and sets absent from the ranking need explicit records.

The gene sets are a pinned curated GMT subset bound by SHA-256; no current
MSigDB release or phenotype-permutation equivalence is claimed. The permutation
null is a gene-label competitive null, not a subject-label null that preserves
gene correlations. Task 10 owns its implementation and permutation-tail
conventions. This documents the adopted scheme and does not claim an executed
GSEA validation or build that later task.

## Sources

- Smyth GK (2004), Linear Models and Empirical Bayes Methods for Assessing
  Differential Expression in Microarray Experiments,
  <https://doi.org/10.2202/1544-6115.1027>.
- Benjamini Y and Hochberg Y (1995), Controlling the False Discovery Rate,
  <https://doi.org/10.1111/j.2517-6161.1995.tb02031.x>.
- Subramanian A et al. (2005), Gene set enrichment analysis,
  <https://doi.org/10.1073/pnas.0506580102>.
- SciPy documentation for `special.polygamma`, `optimize.brentq`, `stats.invgamma`,
  `stats.chi2` and `stats.t`. Context7 documentation was consulted for SciPy
  1.18.1 before writing the new API calls. There is no network dependency during
  regeneration or tests.
