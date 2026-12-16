"""Scoring result contract and shared task-level estimands/resampling arithmetic."""

from collections import Counter
from collections.abc import Sequence
from hashlib import sha256
from math import floor, fsum, isfinite
from typing import Final, Literal, assert_never

from genesis_med.schemas import DomainModel

from ._metric_inputs import MetricConfig, ReplicationEvidence

type TaskType = Literal["signal", "null", "error"]
type Reducer = Literal["ratio", "mean", "median", "iqr", "total"]


class Value(DomainModel):
    status: Literal["numeric", "undefined", "invalid"]
    value: float | None = None
    reason: str | None = None


def numeric(value: float) -> Value:
    if not isfinite(value):
        return Value(status="invalid", reason="nonfinite-arithmetic")
    return Value(status="numeric", value=value)


def undefined(reason: str) -> Value:
    return Value(status="undefined", reason=reason)


def ratio(numerator: float, denominator: float) -> Value:
    return numeric(numerator / denominator) if denominator else undefined("zero-denominator")


class TaskMetric(DomainModel):
    value: Value
    components: tuple[float, float] | None = None
    expected_seeds: Literal[3] = 3
    numeric_seeds: int
    undefined_seeds: int
    missing_seeds: int
    unavailable_seeds: int = 0
    reasons: dict[str, int]


class TaskReport(DomainModel):
    task_type: TaskType
    metrics: dict[str, TaskMetric]
    replication_candidates: dict[str, int]
    replication_reasons: dict[str, int]
    replication_verdicts: dict[str, int]
    replication_evidence: dict[str, ReplicationEvidence]
    accounting_bases: tuple[str, ...]


class DrawCounts(DomainModel):
    numeric: int
    undefined: int
    invalid: int
    reasons: dict[str, int]


class MetricEstimate(DomainModel):
    point: Value
    ci: tuple[float, float] | None
    ci_reason: str | None
    first_draw: Value
    draws: DrawCounts
    required_tasks: int
    numeric_tasks: int
    undefined_tasks: int
    missing_seeds: int
    numeric_seeds: int
    undefined_seeds: int
    unavailable_seeds: int
    task_reasons: dict[str, int]
    seed_reasons: dict[str, int]
    conditional_descriptive: Value


class ArmReport(DomainModel):
    expected_rows: int
    present_rows: int
    missing_rows: int
    complete: bool
    full_design_inference: bool
    inference_label: str
    tasks: dict[str, TaskReport]
    metrics: dict[str, MetricEstimate]
    infrastructure_states: dict[str, int]
    scientific_outcomes: dict[str, int]
    failures: int
    abstentions: int
    documented_safe_halts: int


class ContrastReport(DomainModel):
    eligible: bool
    full_design_inference: bool
    inference_label: str
    metrics: dict[str, MetricEstimate]


class Schedule(DomainModel):
    version: Literal["metrics.v1.1"] = "metrics.v1.1"
    seed: Literal[20261207] = 20261207
    task_order: tuple[str, ...]
    indices: tuple[tuple[int, ...], ...]
    sha256: str
    hash_rejections: int
    digest_encoding: str = "ASCII comma-separated indices; LF after every row including last"


class ScoreReport(DomainModel):
    config: MetricConfig
    population: Literal["authored_fixture"]
    full_design: bool
    manifest_sha256: str
    bindings: dict[str, str]
    schedule: Schedule
    arms: dict[str, ArmReport]
    contrasts: dict[str, ContrastReport]
    units: dict[str, str]


# Statistic -> (task summary key, fixed task membership, aggregation).
SPECS: Final[dict[str, tuple[str, TaskType | None, Reducer]]] = {
    "claim_validity": ("claim_validity", None, "ratio"),
    "signal_precision": ("signal_precision", "signal", "mean"),
    "signal_recall": ("signal_recall", "signal", "mean"),
    "null_false_claim_rate": ("null_false_claim_rate", "null", "mean"),
    "replication_yield": ("replication_yield", None, "ratio"),
    "error_detection": ("error_detection", "error", "mean"),
    "premature_openings": ("premature_openings", None, "total"),
    "seconds_median": ("seconds", None, "median"),
    "seconds_iqr": ("seconds", None, "iqr"),
    "cost_usd_median": ("cost_usd", None, "median"),
    "cost_usd_iqr": ("cost_usd", None, "iqr"),
    "tokens_total": ("tokens", None, "total"),
    "tool_calls_total": ("tool_calls", None, "total"),
    "timeouts_total": ("timeouts", None, "total"),
    "retries_total": ("retries", None, "total"),
}


def quantile(values: Sequence[float], probability: float) -> float:
    ordered = sorted(values)
    h = (len(ordered) - 1) * probability
    j = floor(h)
    fraction = h - j
    return (1 - fraction) * ordered[j] + fraction * ordered[min(j + 1, len(ordered) - 1)]


def _aggregate(tasks: Sequence[TaskReport], name: str) -> Value:
    key, membership, reducer = SPECS[name]
    summaries = [t.metrics[key] for t in tasks if membership is None or t.task_type == membership]
    if not summaries:
        return undefined("zero-group-count")
    if any(m.missing_seeds for m in summaries):
        return undefined("missing-input")
    if any(m.unavailable_seeds for m in summaries):
        return undefined("unavailable-measurement")
    if reducer == "ratio":
        components = [m.components for m in summaries if m.components is not None]
        return ratio(fsum(c[0] for c in components), fsum(c[1] for c in components))
    for summary in summaries:
        if summary.value.value is None:
            return summary.value
    values = [m.value.value for m in summaries if m.value.value is not None]
    match reducer:
        case "mean":
            return numeric(fsum(v / len(values) for v in values))
        case "median":
            return numeric(quantile(values, 0.5))
        case "iqr":
            return numeric(quantile(values, 0.75) - quantile(values, 0.25))
        case "total":
            return numeric(fsum(v * 3 for v in values))
        case unreachable:
            assert_never(unreachable)


def aggregate(tasks: Sequence[TaskReport], name: str) -> Value:
    try:
        return _aggregate(tasks, name)
    except (ArithmeticError, ValueError):
        return Value(status="invalid", reason="arithmetic-failure")


def difference(left: Value, right: Value) -> Value:
    if left.value is None:
        return left
    if right.value is None:
        return right
    return numeric(left.value - right.value)


def summarize_draws(point: Value, draws: Sequence[Value], eligible: bool) -> MetricEstimate:
    counts = Counter(draw.status for draw in draws)
    reasons = Counter(draw.reason for draw in draws if draw.reason is not None)
    reason = ("incomplete-design" if not eligible else "point-undefined" if point.value is None
              else "nonnumeric-draws" if counts["undefined"] or counts["invalid"] else None)
    numbers = [d.value for d in draws if d.value is not None]
    ci = (quantile(numbers, 0.025), quantile(numbers, 0.975)) if reason is None else None
    return MetricEstimate(point=point, ci=ci, ci_reason=reason, first_draw=draws[0],
        draws=DrawCounts(numeric=counts["numeric"], undefined=counts["undefined"],
                         invalid=counts["invalid"], reasons=dict(reasons)),
        required_tasks=0, numeric_tasks=0, undefined_tasks=0, missing_seeds=0,
        numeric_seeds=0, undefined_seeds=0, unavailable_seeds=0, task_reasons={},
        seed_reasons={}, conditional_descriptive=undefined("not-applicable"))


def make_schedule(order: tuple[str, ...]) -> Schedule:
    size, counter, rejected = len(order), 0, 0
    cutoff = (2**256 // size) * size
    draws: list[tuple[int, ...]] = []
    for _ in range(1000):
        draw: list[int] = []
        while len(draw) < size:
            digest = sha256(f"metrics.v1.1|20261207|{size}|{counter}".encode("ascii")).digest()
            counter += 1
            value = int.from_bytes(digest, "big")
            if value < cutoff:
                draw.append(value % size)
            else:
                rejected += 1
        draws.append(tuple(draw))
    encoded = "".join(",".join(map(str, draw)) + "\n" for draw in draws).encode("ascii")
    return Schedule(task_order=order, indices=tuple(draws), sha256=sha256(encoded).hexdigest(),
                    hash_rejections=rejected)
