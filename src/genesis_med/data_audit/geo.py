# SIZE_OK: single-owner GEO module - parser, cache, admission audit and CLI share one contract
"""Offline GEO acquisition, admission checklist and QC/batch audit.

No code here opens a network connection. Acquisition is either the verified
offline cache or an injected :class:`GeoBroker` (Task 12 owns the real broker);
the CLI exposes ``--allow-network`` but has no broker configured, so it fails
closed with a typed error. Normalization is always per cohort and platform
(D-25) and probe selection is the fixed max-mean rule (D-26).

Downstream consumers: :func:`fetch_accession`, :func:`parse_series_matrix`,
:func:`parse_soft`, :func:`parse_annotation`, :func:`select_probes`,
:func:`quantile_normalize`, :func:`normalize_cohorts`, :func:`audit_accession`
and the ``GeoBroker`` protocol.
"""

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal, Protocol, Self, assert_never

import numpy as np
from pydantic import ValidationError, model_validator

from genesis_med.schemas import (
    ArtifactRef,
    AuditVerdict,
    CohortManifest,
    DomainModel,
    Exclusion,
    RetrievalProvenance,
    SampleRecord,
    canonical_json,
)
from genesis_med.schemas.models import SHA256, Identifier

GENE_MISSINGNESS_LIMIT: Final = 0.05
SAMPLE_MISSINGNESS_EXCLUDE: Final = 0.5
SAMPLE_MISSINGNESS_FLAG: Final = 0.2
OUTLIER_Z_LIMIT: Final = 3.5
COVARIATE_ORDER: Final = ("age", "sex", "treatment", "smoking", "batch")
CONTROL_GROUPS: Final = frozenset({"control", "healthy", "normal", "unaffected",
                                  "non-asthma", "non asthma"})


# --------------------------------------------------------------------------- errors


class GeoError(Exception):
    """Base typed error for GEO acquisition and admission failures."""

    code: str = "geo-error"


class GeoFormatError(GeoError):
    code = "geo-format"

    def __init__(self, source: str, reason: str) -> None:
        self.source, self.reason = source, reason
        super().__init__(f"{self.code}: {source}: {reason}")


class CacheMissError(GeoError):
    code = "cache-miss"

    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(f"{self.code}: {path}")


class StaleCacheError(GeoError):
    code = "stale-cache"

    def __init__(self, path: Path, expected: str, observed: str) -> None:
        self.path, self.expected, self.observed = path, expected, observed
        super().__init__(
            f"{self.code}: {path.name}: expected {expected}, observed {observed}")


class AnnotationDigestError(StaleCacheError):
    code = "annotation-digest"


class AnnotationPlatformError(GeoError):
    code = "annotation-platform"

    def __init__(self, annotation_platform: str, series_platform: str) -> None:
        self.annotation_platform, self.series_platform = annotation_platform, series_platform
        super().__init__(
            f"{self.code}: annotation {annotation_platform} != series {series_platform}")


class BrokerUnavailableError(GeoError):
    code = "broker-unavailable"

    def __init__(self, accession: str) -> None:
        self.accession = accession
        super().__init__(f"{self.code}: no broker injected for {accession}")


class UnknownAccessionError(GeoError):
    code = "unknown-accession"

    def __init__(self, accession: str) -> None:
        self.accession = accession
        super().__init__(f"{self.code}: {accession}")


class DatasetConfigError(GeoError):
    code = "dataset-config"

    def __init__(self, path: Path, reason: str) -> None:
        self.path, self.reason = path, reason
        super().__init__(f"{self.code}: {path}: {reason}")


class MatrixValueError(GeoError):
    code = "matrix-value"

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"{self.code}: {reason}")


class AdmissionError(GeoError):
    code = "admission-failed"

    def __init__(self, accession: str, reason: str) -> None:
        self.accession, self.reason = accession, reason
        super().__init__(f"{self.code}: {accession}: {reason}")


# --------------------------------------------------------------------------- config


class DatasetRole(StrEnum):
    DISCOVERY = "discovery"
    HOLDOUT = "holdout"
    FUTURE_OPTIONAL = "future-optional"


class DatasetEntry(DomainModel):
    accession: Identifier
    role: DatasetRole
    tissue: Identifier
    phenotype: Identifier


class DatasetCatalog(DomainModel):
    version: Literal["datasets.v1"] = "datasets.v1"
    datasets: tuple[DatasetEntry, ...]

    def entry(self, accession: str) -> DatasetEntry:
        for entry in self.datasets:
            if entry.accession == accession:
                return entry
        raise UnknownAccessionError(accession)


def load_catalog(path: Path) -> DatasetCatalog:
    """Parse the pinned dataset catalog; YAML files in this repo are JSON documents."""
    if not path.is_file():
        raise DatasetConfigError(path, "missing")
    try:
        return DatasetCatalog.model_validate_json(path.read_bytes())
    except ValidationError as error:
        raise DatasetConfigError(path, f"invalid-catalog: {error.error_count()} errors") from error
    except OSError as error:
        raise DatasetConfigError(path, str(error)) from error


# --------------------------------------------------------------------------- cache


class GeoResource(StrEnum):
    SERIES_MATRIX = "series_matrix.txt"
    SOFT = "soft.txt"
    ANNOTATION = "annotation.tsv"


class GeoBroker(Protocol):
    """The only acquisition seam. Task 12 owns the real broker implementation."""

    def fetch(self, accession: str, resource: GeoResource) -> bytes:
        """Return the resource bytes for one accession, or raise a transport error."""


class CacheResource(DomainModel):
    name: Identifier
    sha256: SHA256
    url: Identifier | None = None


class CacheManifest(DomainModel):
    version: Literal["geo-cache.v1"] = "geo-cache.v1"
    accession: Identifier
    platform: Identifier
    retrieved_at: datetime
    resources: tuple[CacheResource, ...]

    @model_validator(mode="after")
    def complete_and_dated(self) -> Self:
        if self.retrieved_at.utcoffset() is None:
            raise ValueError("timezone-required")
        names = tuple(resource.name for resource in self.resources)
        if len(set(names)) != len(names):
            raise ValueError("duplicate-resource")
        if set(names) != {resource.value for resource in GeoResource}:
            raise ValueError(
                "resource-coverage: exactly series-matrix, SOFT and annotation required")
        return self


def _read_manifest(cache_dir: Path, accession: str) -> CacheManifest:
    path = cache_dir / accession / "cache.json"
    if not path.is_file():
        raise CacheMissError(path)
    try:
        manifest = CacheManifest.model_validate_json(path.read_bytes())
    except ValidationError as error:
        raise GeoFormatError(str(path), f"invalid-cache-manifest: {error.error_count()} errors"
                             ) from error
    if manifest.accession != accession:
        raise GeoFormatError(str(path),
                             f"accession-mismatch: {manifest.accession} != {accession}")
    return manifest


def load_cache_manifest(cache_dir: Path, accession: str) -> CacheManifest:
    """Read and hash-verify one offline cache; any drift is a typed rejection."""
    manifest = _read_manifest(cache_dir, accession)
    directory = cache_dir / accession
    for resource in manifest.resources:
        path = directory / resource.name
        if not path.is_file():
            raise CacheMissError(path)
        observed = sha256(path.read_bytes()).hexdigest()
        if observed != resource.sha256:
            error = (AnnotationDigestError
                     if resource.name == GeoResource.ANNOTATION.value else StaleCacheError)
            raise error(path, resource.sha256, observed)
    return manifest


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _decode(payload: bytes, source: str) -> str:
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GeoFormatError(source, "invalid-utf8") from error


def fetch_accession(accession: str, cache_dir: Path, *, offline: bool = True,
                    broker: GeoBroker | None = None,
                    retrieved_at: datetime | None = None) -> CacheManifest:
    """Return the verified cache, or broker-fetch every resource and seal a new cache."""
    if offline:
        return load_cache_manifest(cache_dir, accession)
    if broker is None:
        raise BrokerUnavailableError(accession)
    payloads = tuple((resource, broker.fetch(accession, resource)) for resource in GeoResource)
    contents = {resource: _decode(payload, resource.value) for resource, payload in payloads}
    series = parse_series_matrix(contents[GeoResource.SERIES_MATRIX])
    if series.accession != accession:
        raise GeoFormatError(GeoResource.SERIES_MATRIX.value,
                             f"accession-mismatch: {series.accession} != {accession}")
    parse_soft(contents[GeoResource.SOFT])
    parse_annotation(contents[GeoResource.ANNOTATION])
    directory = cache_dir / accession
    directory.mkdir(parents=True, exist_ok=True)
    resources = tuple(CacheResource(name=resource.value,
                                    sha256=sha256(payload).hexdigest())
                      for resource, payload in payloads)
    for resource, payload in payloads:
        _atomic_write(directory / resource.value, payload)
    manifest = CacheManifest(accession=accession, platform=series.platform,
                             retrieved_at=retrieved_at or datetime.now(UTC),
                             resources=resources)
    _atomic_write(directory / "cache.json", canonical_json(manifest.model_dump(mode="json")))
    return manifest


# --------------------------------------------------------------------------- parsing


def _metadata_line(line: str) -> tuple[str, tuple[str, ...]]:
    """Accept both SOFT ``!Key = value`` and series-matrix ``!Key<TAB>value`` lines."""
    key, separator, raw = line.partition("=")
    if not separator:
        key, separator, raw = line.partition("\t")
    if not separator:
        return key.strip().lstrip("!").strip(), ()
    values = tuple(value.strip().strip('"') for value in raw.strip().split("\t"))
    return key.strip().lstrip("!").strip(), values


def _metadata_values(metadata: Mapping[str, list[tuple[str, ...]]],
                     key: str) -> tuple[str, ...]:
    lines = metadata.get(key, [])
    if not lines:
        return ()
    if len(lines) > 1:
        return tuple(value for line in lines for value in line)
    return lines[0]


def _metadata_single(metadata: Mapping[str, list[tuple[str, ...]]], key: str) -> str:
    values = _metadata_values(metadata, key)
    return values[0] if values else ""


def _metadata_joined(metadata: Mapping[str, list[tuple[str, ...]]], key: str) -> str:
    return " ".join(value for value in _metadata_values(metadata, key) if value)


def _characteristic(pairs: Sequence[tuple[str, str]], *names: str) -> str | None:
    wanted = {name.lower() for name in names}
    for key, value in pairs:
        if key.strip().lower() in wanted:
            return value.strip()
    return None


def _characteristic_pair(cell: str) -> tuple[str, str]:
    key, separator, value = cell.partition(":")
    if separator:
        return key.strip(), value.strip()
    return "characteristics", cell.strip()


def _number(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        digits = "".join(character for character in value
                         if character.isdigit() or character in ".-")
    try:
        return float(digits) if digits else None
    except ValueError:
        return None


def _boolean(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in {"yes", "true", "1", "baseline", "pre"} or "baseline" in lowered:
        return True
    if lowered in {"no", "false", "0", "post", "follow-up", "followup"}:
        return False
    return None


def normalize_group(value: str | None) -> str | None:
    """Collapse only known control synonyms; every other label stays distinct."""
    if value is None or not value.strip():
        return None
    lowered = value.strip().lower()
    return "control" if lowered in CONTROL_GROUPS else lowered


@dataclass(frozen=True, slots=True)
class GeoSample:
    sample_id: str
    title: str
    subject_id: str | None
    group: str | None
    tissue: str | None
    platform: str | None
    age: float | None
    sex: str | None
    treatment: str | None
    smoking: str | None
    batch: str | None
    baseline: bool | None
    characteristics: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class GeoSeries:
    accession: str
    title: str
    summary: str
    platform: str
    samples: tuple[GeoSample, ...]
    probe_ids: tuple[str, ...]
    expression: np.ndarray


def _geo_sample(sample_id: str, title: str, platform: str,
               characteristics: tuple[tuple[str, str], ...],
               source_name: str) -> GeoSample:
    tissue = _characteristic(characteristics, "tissue", "source") or source_name or None
    age = _number(_characteristic(characteristics, "age"))
    if age is not None and (not np.isfinite(age) or age < 0):
        raise GeoFormatError(sample_id, "invalid-age: expected a finite nonnegative age")
    return GeoSample(
        sample_id=sample_id, title=title,
        subject_id=_characteristic(characteristics, "subject id", "subject", "donor id",
                                   "patient id", "individual", "subject_id", "donor"),
        group=_characteristic(characteristics, "disease", "phenotype", "diagnosis", "group",
                              "condition"),
        tissue=tissue,
        platform=_characteristic(characteristics, "platform") or platform or None,
        age=age,
        sex=_characteristic(characteristics, "sex", "gender"),
        treatment=_characteristic(characteristics, "treatment", "therapy"),
        smoking=_characteristic(characteristics, "smoking", "smoking status"),
        batch=_characteristic(characteristics, "batch", "scan date", "processing batch"),
        baseline=_boolean(_characteristic(characteristics, "baseline", "timepoint", "visit")),
        characteristics=characteristics)


def parse_series_matrix(text: str) -> GeoSeries:
    """Parse a GEO series-matrix document into typed sample metadata and a probe matrix."""
    lines = text.splitlines()
    metadata: dict[str, list[tuple[str, ...]]] = {}
    table_start = next((index for index, line in enumerate(lines)
                        if line.strip() == "!series_matrix_table_begin"), None)
    if table_start is None:
        raise GeoFormatError("series-matrix", "missing-table")
    for line in lines[:table_start]:
        stripped = line.strip()
        if stripped.startswith("!"):
            key, values = _metadata_line(stripped)
            metadata.setdefault(key, []).append(values)
    table_end = next((index for index in range(table_start + 1, len(lines))
                      if lines[index].strip() == "!series_matrix_table_end"), None)
    if table_end is None:
        raise GeoFormatError("series-matrix", "missing-table-end")

    accession = _metadata_single(metadata, "Series_geo_accession")
    platform = _metadata_single(metadata, "Series_platform_id")
    if not accession:
        raise GeoFormatError("series-matrix", "missing-series-accession")
    if not platform:
        raise GeoFormatError("series-matrix", "missing-platform")
    sample_ids = _metadata_values(metadata, "Sample_geo_accession")
    if not sample_ids:
        raise GeoFormatError("series-matrix", "missing-sample-accession")
    if len(set(sample_ids)) != len(sample_ids):
        raise GeoFormatError("series-matrix", "duplicate-sample-accession")
    sample_titles = _metadata_values(metadata, "Sample_title")
    sample_sources = _metadata_values(metadata, "Sample_source_name_ch1")
    sample_platforms = _metadata_values(metadata, "Sample_platform_id")

    characteristics: list[list[tuple[str, str]]] = [[] for _ in sample_ids]
    for values in metadata.get("Sample_characteristics_ch1", []):
        if len(values) != len(sample_ids):
            raise GeoFormatError("series-matrix", "characteristics-width")
        for index, cell in enumerate(values):
            characteristics[index].append(_characteristic_pair(cell))

    rows = [line.split("\t") for line in lines[table_start + 1:table_end] if line.strip()]
    if len(rows) < 2:
        raise GeoFormatError("series-matrix", "empty-table")
    header = tuple(cell.strip().strip('"') for cell in rows[0])
    if not header or header[0] != "ID_REF" or len(header) != len(sample_ids) + 1:
        raise GeoFormatError("series-matrix", "invalid-table-header")
    table_samples = header[1:]
    if len(set(table_samples)) != len(table_samples) or set(table_samples) != set(sample_ids):
        raise GeoFormatError("series-matrix", "table-sample-mismatch")
    order = {sample_id: index for index, sample_id in enumerate(sample_ids)}
    expression_rows: list[tuple[float, ...]] = []
    probe_ids: list[str] = []
    for row in rows[1:]:
        if len(row) != len(header):
            raise GeoFormatError("series-matrix", "ragged-row")
        probe = row[0].strip().strip('"')
        if not probe or probe in probe_ids:
            raise GeoFormatError("series-matrix", f"duplicate-or-empty-probe: {probe}")
        probe_ids.append(probe)
        row_values: list[float | None] = [None] * len(sample_ids)
        for cell, sample_id in zip(row[1:], table_samples, strict=True):
            cleaned = cell.strip().strip('"')
            if cleaned in {"", "null", "NA", "NaN"}:
                row_values[order[sample_id]] = None
                continue
            try:
                row_values[order[sample_id]] = float(cleaned)
            except ValueError as error:
                raise GeoFormatError("series-matrix",
                                     f"non-numeric-value: {probe}: {cleaned}") from error
        expression_rows.append(tuple(float("nan") if value is None else value
                                     for value in row_values))
    expression = np.asarray(expression_rows, dtype=float).T
    expression.setflags(write=False)
    samples = tuple(_geo_sample(
        sample_id=sample_id,
        title=(sample_titles[index] if index < len(sample_titles) else sample_id),
        platform=(sample_platforms[index] if index < len(sample_platforms) else platform),
        characteristics=tuple(characteristics[index]),
        source_name=(sample_sources[index] if index < len(sample_sources) else ""))
        for index, sample_id in enumerate(sample_ids))
    return GeoSeries(accession=accession, title=_metadata_joined(metadata, "Series_title"),
                     summary=_metadata_joined(metadata, "Series_summary"),
                     platform=platform, samples=samples, probe_ids=tuple(probe_ids),
                     expression=expression)


@dataclass(frozen=True, slots=True)
class SoftSample:
    sample_id: str
    title: str
    characteristics: tuple[tuple[str, str], ...]
    platform: str = ""
    source_name: str = ""


@dataclass(frozen=True, slots=True)
class SoftSeries:
    accession: str
    title: str
    summary: str
    platform: str
    samples: tuple[SoftSample, ...]


def parse_soft(text: str) -> SoftSeries:
    """Parse SOFT metadata (the sample table payload is deliberately not consumed)."""
    accession = ""
    title = ""
    summary: list[str] = []
    platform = ""
    samples: list[SoftSample] = []
    current_id: str | None = None
    current_title = ""
    current_platform = ""
    current_source = ""
    current_characteristics: list[tuple[str, str]] = []
    in_table = False

    def close_sample() -> None:
        nonlocal current_id
        if current_id is not None:
            parsed = _geo_sample(current_id, current_title or current_id,
                                 current_platform or platform,
                                 tuple(current_characteristics), current_source)
            samples.append(SoftSample(sample_id=parsed.sample_id, title=parsed.title,
                                      characteristics=parsed.characteristics,
                                      platform=current_platform, source_name=current_source))
            current_id = None

    for raw in text.splitlines():
        line = raw.strip()
        if in_table:
            if line.startswith(("!", "^")):
                in_table = False
            else:
                continue
        if line.startswith("^SERIES"):
            close_sample()
            value = line.partition("=")[2].strip()
            accession = accession or value
        elif line.startswith("^SAMPLE"):
            close_sample()
            current_id = line.partition("=")[2].strip()
            current_title = ""
            current_platform = ""
            current_source = ""
            current_characteristics = []
        elif line.startswith("!sample_table_begin"):
            in_table = True
        elif line.startswith("!Series_") or line.startswith("!Series "):
            key, values = _metadata_line(line)
            value = values[0] if values else ""
            if key == "Series_geo_accession":
                accession = accession or value
            elif key == "Series_platform_id":
                platform = platform or value
            elif key == "Series_title":
                title = value
            elif key == "Series_summary":
                summary.append(value)
        elif line.startswith("!Sample_") and current_id is not None:
            key, values = _metadata_line(line)
            if key == "Sample_title":
                current_title = values[0] if values else ""
            elif key == "Sample_platform_id":
                current_platform = values[0] if values else ""
            elif key == "Sample_source_name_ch1":
                current_source = values[0] if values else ""
            elif key == "Sample_characteristics_ch1":
                current_characteristics.extend(_characteristic_pair(value) for value in values)
    close_sample()
    if not accession:
        raise GeoFormatError("soft", "missing-series-accession")
    if not samples:
        raise GeoFormatError("soft", "missing-samples")
    return SoftSeries(accession=accession, title=title, summary=" ".join(summary),
                      platform=platform, samples=tuple(samples))


def cross_check_soft(series: GeoSeries, soft: SoftSeries) -> tuple[str, ...]:
    """Return metadata disagreements; SOFT is a second representation, not truth."""
    issues: list[str] = []
    if series.accession != soft.accession:
        issues.append("accession-mismatch")
    if series.platform != soft.platform:
        issues.append("platform-mismatch")
    if sorted(sample.sample_id for sample in series.samples) != sorted(
            sample.sample_id for sample in soft.samples):
        issues.append("sample-set-mismatch")
    soft_samples = {sample.sample_id: _geo_sample(
        sample.sample_id, sample.title, sample.platform or soft.platform,
        sample.characteristics, sample.source_name) for sample in soft.samples}
    for sample in series.samples:
        counterpart = soft_samples.get(sample.sample_id)
        if counterpart is None:
            continue
        if normalize_group(sample.group) != normalize_group(counterpart.group):
            issues.append(f"{sample.sample_id}:group-mismatch")
        for field in ("subject_id", "tissue", "platform", "age", "sex", "treatment",
                      "smoking", "batch", "baseline"):
            if getattr(sample, field) != getattr(counterpart, field):
                issues.append(f"{sample.sample_id}:{field}-mismatch")
    return tuple(issues)


@dataclass(frozen=True, slots=True)
class ProbeAnnotation:
    entries: tuple[tuple[str, tuple[str, ...]], ...]

    def genes(self, probe: str) -> tuple[str, ...]:
        return next((genes for entry_probe, genes in self.entries if entry_probe == probe), ())

    def probes_for(self, gene: str) -> tuple[str, ...]:
        return tuple(probe for probe, genes in self.entries if gene in genes)


def parse_annotation(text: str) -> ProbeAnnotation:
    """Parse the pinned probe->gene table; a multi-gene cell is ambiguous, never guessed."""
    mapping: dict[str, set[str]] = {}
    for line_number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cells = line.split("\t")
        if len(cells) < 2:
            raise GeoFormatError("annotation", f"row-{line_number}: expected probe and gene")
        probe = cells[0].strip()
        genes = {part.strip() for part in cells[1].replace(",", ";").split(";") if part.strip()}
        if not probe or not genes:
            raise GeoFormatError("annotation", f"row-{line_number}: empty probe or gene")
        if probe == "probe_id":
            continue
        mapping.setdefault(probe, set()).update(genes)
    if not mapping:
        raise GeoFormatError("annotation", "empty-annotation")
    return ProbeAnnotation(entries=tuple(
        (probe, tuple(sorted(genes))) for probe, genes in sorted(mapping.items())))


# --------------------------------------------------------------------------- probe map


@dataclass(frozen=True, slots=True)
class ProbeSelection:
    gene_id: str
    probe_id: str
    mean_expression: float
    candidate_probes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProbeMap:
    selections: tuple[ProbeSelection, ...]
    ambiguous_probes: tuple[str, ...]
    unmapped_probes: tuple[str, ...]
    uncovered_genes: tuple[str, ...]


def select_probes(annotation: ProbeAnnotation, series: GeoSeries) -> ProbeMap:
    """Apply D-26 exactly: unique-gene probes only, max mean expression, probe-id tie-break."""
    probe_index = {probe: index for index, probe in enumerate(series.probe_ids)}
    means: dict[str, float] = {}
    for probe, index in probe_index.items():
        column = series.expression[:, index]
        finite = column[np.isfinite(column)]
        means[probe] = float(finite.mean()) if finite.size else float("nan")
    ambiguous = tuple(sorted(probe for probe, genes in annotation.entries if len(genes) > 1))
    unmapped = tuple(sorted(probe for probe, _genes in annotation.entries
                            if probe not in probe_index))
    candidates: dict[str, list[tuple[str, float]]] = {}
    for probe, genes in annotation.entries:
        if len(genes) != 1 or probe not in probe_index:
            continue
        mean = means[probe]
        if np.isfinite(mean):
            candidates.setdefault(genes[0], []).append((probe, mean))
    selections: list[ProbeSelection] = []
    for gene, probes in sorted(candidates.items()):
        ordered = sorted(probes, key=lambda item: (-item[1], item[0]))
        selections.append(ProbeSelection(gene_id=gene, probe_id=ordered[0][0],
                                         mean_expression=ordered[0][1],
                                         candidate_probes=tuple(
                                             probe for probe, _ in sorted(probes))))
    annotated_genes = {gene for _probe, genes in annotation.entries for gene in genes}
    covered = {selection.gene_id for selection in selections}
    return ProbeMap(selections=tuple(selections), ambiguous_probes=ambiguous,
                    unmapped_probes=unmapped,
                    uncovered_genes=tuple(sorted(annotated_genes - covered)))


# --------------------------------------------------------------------------- matrices


@dataclass(frozen=True, slots=True)
class ExpressionTable:
    sample_ids: tuple[str, ...]
    gene_ids: tuple[str, ...]
    values: np.ndarray

    def to_tsv(self) -> str:
        header = "\t".join(("sample_id", *self.gene_ids))
        rows = [f"{sample_id}\t" + "\t".join(f"{value:.10f}" for value in row)
                for sample_id, row in zip(self.sample_ids, self.values, strict=True)]
        return "\n".join((header, *rows)) + "\n"


@dataclass(frozen=True, slots=True)
class CohortMatrix:
    cohort: str
    platform: str
    sample_ids: tuple[str, ...]
    gene_ids: tuple[str, ...]
    values: np.ndarray


def _matrix(values: np.ndarray) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if array.ndim != 2 or array.size == 0:
        raise MatrixValueError("expected a non-empty two-dimensional matrix")
    if not np.all(np.isfinite(array)):
        raise MatrixValueError("non-finite value")
    return array


def quantile_normalize(values: np.ndarray) -> np.ndarray:
    """Normalize one cohort/platform; ties average all reference ranks they occupy."""
    array = _matrix(values)
    reference = np.sort(array, axis=1).mean(axis=0)
    normalized = np.empty_like(array)
    for row_index, row in enumerate(array):
        order = np.argsort(row, kind="stable")
        sorted_values = row[order]
        start = 0
        while start < len(row):
            end = start + 1
            while end < len(row) and sorted_values[end] == sorted_values[start]:
                end += 1
            normalized[row_index, order[start:end]] = reference[start:end].mean()
            start = end
    normalized.setflags(write=False)
    return normalized


def normalize_cohorts(cohorts: Sequence[CohortMatrix]) -> tuple[CohortMatrix, ...]:
    """Normalize every cohort/platform separately (D-25); never pool their values."""
    keys = tuple((cohort.cohort, cohort.platform) for cohort in cohorts)
    if len(set(keys)) != len(keys):
        raise MatrixValueError("duplicate cohort/platform key")
    return tuple(replace(cohort, values=quantile_normalize(cohort.values))
                 for cohort in cohorts)


# --------------------------------------------------------------------------- QC


@dataclass(frozen=True, slots=True)
class PcaResult:
    explained_variance_ratio: tuple[float, ...]
    scores: np.ndarray


def pca_scores(values: np.ndarray, n_components: int = 3) -> PcaResult:
    """PCA on centered samples x genes values via reduced SVD."""
    array = _matrix(values)
    centered = array - array.mean(axis=0, keepdims=True)
    left, singular, _right = np.linalg.svd(centered, full_matrices=False)
    total = float(np.sum(singular ** 2))
    ratios = ((singular ** 2) / total if total > 0
              else np.zeros_like(singular))
    count = min(n_components, len(singular))
    scores = left[:, :count] * singular[:count]
    scores.setflags(write=False)
    return PcaResult(explained_variance_ratio=tuple(float(value) for value in ratios),
                     scores=scores)


@dataclass(frozen=True, slots=True)
class BatchCell:
    batch: str
    group: str
    count: int


def batch_phenotype_table(samples: Sequence[SampleRecord]) -> tuple[BatchCell, ...]:
    counts = Counter((sample.batch or "unassigned", sample.group) for sample in samples)
    return tuple(BatchCell(batch=batch, group=group, count=count)
                 for (batch, group), count in sorted(counts.items()))


def perfect_batch_separation(table: Sequence[BatchCell]) -> bool:
    batches = {cell.batch for cell in table}
    groups = {cell.group for cell in table}
    if len(batches) < 2 or len(groups) < 2:
        return False
    return all(len({cell.group for cell in table if cell.batch == batch}) == 1
               for batch in batches)


@dataclass(frozen=True, slots=True)
class DesignAudit:
    rank: int
    columns: tuple[str, ...]
    estimable: tuple[str, ...]
    non_estimable: tuple[str, ...]


def _dummy_columns(name: str, values: Sequence[str]) -> tuple[tuple[str, np.ndarray], ...]:
    levels = sorted(set(values))
    if len(levels) == 1:
        return ((f"{name}[{levels[0]}]", np.zeros(len(values))),)
    return tuple((f"{name}[{level}]", np.asarray([value == level for value in values],
                                                dtype=float))
                 for level in levels[1:])


def _binary_column(values: Sequence[str]) -> np.ndarray:
    levels = sorted(set(values))
    if len(levels) < 2:
        return np.zeros(len(values))
    return np.asarray([value == levels[1] for value in values], dtype=float)


def design_rank(samples: Sequence[SampleRecord]) -> DesignAudit:
    """Incremental design rank in the predeclared D-03 drop order."""
    if not samples:
        raise MatrixValueError("design requires at least one sample")
    count = len(samples)
    groups = [sample.group for sample in samples]
    batches = [sample.batch or "unassigned" for sample in samples]
    smoking = [sample.smoking or "unknown" for sample in samples]
    sex = [sample.sex or "unknown" for sample in samples]
    ages = np.asarray([sample.age if sample.age is not None else 0.0
                       for sample in samples], dtype=float)
    columns: list[tuple[str, np.ndarray]] = [("intercept", np.ones(count)),
                                            ("group", _binary_column(groups))]
    columns.extend(_dummy_columns("batch", batches))
    columns.append(("smoking", np.asarray(
        [value != "never" for value in smoking], dtype=float)))
    columns.extend(_dummy_columns("sex", sex))
    columns.append(("age", ages - ages.mean()))
    kept: list[np.ndarray] = []
    estimable: list[str] = []
    non_estimable: list[str] = []
    for name, column in columns:
        candidate = np.column_stack((*kept, column))
        if np.linalg.matrix_rank(candidate) > len(kept):
            kept.append(column)
            estimable.append(name)
        else:
            non_estimable.append(name)
    return DesignAudit(rank=len(kept), columns=tuple(name for name, _ in columns),
                       estimable=tuple(estimable), non_estimable=tuple(non_estimable))


# --------------------------------------------------------------------------- audit result


CheckStatus = Literal["pass", "flag", "fail"]


@dataclass(frozen=True, slots=True)
class AdmissionCheck:
    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True, slots=True)
class GeoAudit:
    accession: str
    manifest: CohortManifest
    verdict: AuditVerdict
    checks: tuple[AdmissionCheck, ...]
    pca: PcaResult
    design: DesignAudit
    batch_table: tuple[BatchCell, ...]
    probe_selections: tuple[ProbeSelection, ...]
    ambiguous_probes: tuple[str, ...]
    outliers: tuple[str, ...]
    dropped_genes: tuple[str, ...]
    imputed_values: int
    normalized: ExpressionTable


def _sample_records(samples: Sequence[GeoSample]) -> tuple[SampleRecord, ...]:
    try:
        return tuple(SampleRecord(
            sample_id=sample.sample_id,
            subject_id=sample.subject_id or sample.sample_id,
            group=normalize_group(sample.group) or "unknown",
            age=sample.age, sex=sample.sex, treatment=sample.treatment,
            smoking=sample.smoking, batch=sample.batch,
            baseline=True if sample.baseline is None else sample.baseline)
            for sample in samples)
    except ValidationError as error:
        raise GeoFormatError("sample-metadata",
                             f"invalid-sample-record: {error.error_count()} errors") from error


def _present_covariates(records: Sequence[SampleRecord]) -> tuple[str, ...]:
    return tuple(name for name in COVARIATE_ORDER
                 if all(getattr(record, name) is not None for record in records))


def _resource(manifest: CacheManifest, resource: GeoResource) -> CacheResource:
    for entry in manifest.resources:
        if entry.name == resource.value:
            return entry
    raise CacheMissError(Path(resource.value))


def _outliers(matrix: np.ndarray, sample_ids: Sequence[str]) -> tuple[str, ...]:
    means = matrix.mean(axis=1)
    median = float(np.median(means))
    deviation = float(np.median(np.abs(means - median)))
    if deviation == 0.0:
        return tuple(sample_id for sample_id, mean in zip(sample_ids, means, strict=True)
                     if mean != median)
    return tuple(sample_id for sample_id, mean in zip(sample_ids, means, strict=True)
                 if abs(mean - median) / (1.4826 * deviation) > OUTLIER_Z_LIMIT)


def audit_accession(accession: str, cache_dir: Path, catalog: DatasetCatalog, *,
                    out_dir: Path | None = None) -> GeoAudit:
    """Run the full admission checklist and QC/batch audit for one cached accession."""
    entry = catalog.entry(accession)
    cache = load_cache_manifest(cache_dir, accession)
    directory = cache_dir / accession
    try:
        contents = {resource: _decode((directory / resource).read_bytes(), resource.value)
                    for resource in GeoResource}
    except OSError as error:
        raise CacheMissError(Path(error.filename or directory)) from error
    series = parse_series_matrix(contents[GeoResource.SERIES_MATRIX])
    annotation = parse_annotation(contents[GeoResource.ANNOTATION])
    if cache.platform != series.platform:
        raise AnnotationPlatformError(cache.platform, series.platform)
    soft_issues = cross_check_soft(series, parse_soft(contents[GeoResource.SOFT]))

    checks: list[AdmissionCheck] = []
    flags: set[str] = set()
    reasons: set[str] = set()
    independence: Literal["verified", "unverified"] = "verified"

    def record(name: str, ok: bool, flag: str, detail: str) -> None:
        checks.append(AdmissionCheck(name=name, status="pass" if ok else "flag",
                                     detail=detail))
        if not ok:
            flags.add(flag)
            reasons.add(flag)

    def unverify(reason: str) -> None:
        nonlocal independence
        independence = "unverified"
        reasons.add(reason)

    record("accession", series.accession == accession == cache.accession,
           "accession-mismatch", f"requested={accession} series={series.accession}")
    record("download-date", cache.retrieved_at.utcoffset() is not None,
           "download-date-missing", f"retrieved_at={cache.retrieved_at.isoformat()}")

    tissues = {sample.tissue for sample in series.samples if sample.tissue}
    tissue = next(iter(tissues)) if len(tissues) == 1 else ("mixed" if tissues else "unknown")
    record("tissue", len(tissues) == 1 and entry.tissue.lower() in tissue.lower(),
           "tissue-mismatch" if tissues else "tissue-missing",
           f"observed={sorted(tissues)} expected={entry.tissue}")

    platforms = {sample.platform for sample in series.samples if sample.platform}
    platform_ok = platforms == {series.platform}
    record("platform", platform_ok, "platform-mismatch",
           f"series={series.platform} samples={sorted(platforms)}")

    normalized_groups = tuple(normalize_group(sample.group) for sample in series.samples)
    group_values = {group for group in normalized_groups if group is not None}
    phenotype_ok = None not in normalized_groups and len(group_values) == 2
    phenotype = next((group for group in sorted(group_values) if group != "control"),
                     "unknown") if phenotype_ok else "unknown"
    record("phenotype", phenotype_ok,
           "phenotype-inconsistent" if group_values else "phenotype-missing",
           f"groups={sorted(group_values)} missing={normalized_groups.count(None)}")
    if phenotype_ok:
        record("phenotype-catalog", entry.phenotype.lower() in group_values,
               "phenotype-mismatch", f"expected={entry.phenotype} observed={sorted(group_values)}")

    for name in ("age", "sex", "treatment", "smoking"):
        missing = sum(getattr(sample, name) is None for sample in series.samples)
        record(name, missing == 0, "covariate-missing", f"missing={missing}")

    explicit_subjects = sum(sample.subject_id is not None for sample in series.samples)
    if explicit_subjects != len(series.samples):
        unverify("subject-id-missing")
        record("subject-id", False, "subject-id-missing",
               f"explicit={explicit_subjects}/{len(series.samples)}")
    else:
        record("subject-id", True, "subject-id-missing", "all samples name a subject")
    subject_ids = tuple(sample.subject_id or sample.sample_id for sample in series.samples)
    duplicates = len(set(subject_ids)) != len(subject_ids)
    record("subject-duplicates", not duplicates, "duplicate-subjects",
           f"subjects={len(set(subject_ids))} samples={len(subject_ids)}")
    if duplicates:
        unverify("duplicate-subjects")
    group_by_subject: dict[str, set[str | None]] = {}
    for subject, group in zip(subject_ids, normalized_groups, strict=True):
        group_by_subject.setdefault(subject, set()).add(group)
    overlapping = tuple(sorted(subject for subject, groups in group_by_subject.items()
                               if len(groups) > 1))
    record("subject-group-overlap", not overlapping, "subject-group-overlap",
           f"subjects={list(overlapping)}")
    if overlapping:
        unverify("subject-group-overlap")

    non_baseline = tuple(sample for sample in series.samples if sample.baseline is False)
    unverified_baseline = tuple(sample for sample in series.samples
                                if sample.baseline is None)
    baseline_selection = "baseline-only" if non_baseline else "all-samples"
    record("baseline", not unverified_baseline, "baseline-unverified",
           f"selected={baseline_selection} non_baseline={len(non_baseline)} "
           f"unverified={len(unverified_baseline)}")
    retained = [sample for sample in series.samples if sample.baseline is not False]
    if not retained:
        raise AdmissionError(accession, "no-samples-after-baseline")
    exclusions: list[Exclusion] = [Exclusion(sample_id=sample.sample_id, reason="non-baseline")
                                   for sample in non_baseline]

    retained_ids = {sample.sample_id for sample in retained}
    retained_index = [index for index, sample in enumerate(series.samples)
                      if sample.sample_id in retained_ids]
    expression = np.asarray(series.expression[retained_index], dtype=float)
    sample_missing = np.isnan(expression).mean(axis=1)
    excluded_missing = [retained[index].sample_id for index, fraction
                        in enumerate(sample_missing)
                        if fraction > SAMPLE_MISSINGNESS_EXCLUDE]
    exclusions.extend(Exclusion(sample_id=sample_id, reason="missing-sample")
                      for sample_id in excluded_missing)
    keep = [index for index, fraction in enumerate(sample_missing)
            if fraction <= SAMPLE_MISSINGNESS_EXCLUDE]
    if not keep:
        raise AdmissionError(accession, "no-samples-after-missingness")
    record("sample-missingness", not excluded_missing
           and max(sample_missing) <= SAMPLE_MISSINGNESS_FLAG, "sample-missingness",
           f"excluded={excluded_missing} max_fraction={max(sample_missing):.3f}")
    retained = [retained[index] for index in keep]
    expression = expression[keep]
    selected_series = replace(series, samples=tuple(retained), expression=expression)
    probe_map = select_probes(annotation, selected_series)
    if not probe_map.selections:
        raise AdmissionError(accession, "no-mapped-genes")
    record("annotation-coverage", not probe_map.uncovered_genes, "annotation-coverage",
           f"uncovered={list(probe_map.uncovered_genes)}")
    record("probe-mapping", not probe_map.ambiguous_probes, "ambiguous-probe-mapping",
           f"ambiguous={list(probe_map.ambiguous_probes)}")
    probe_index = {probe: index for index, probe in enumerate(series.probe_ids)}
    selected_probe_indices = [probe_index[selection.probe_id]
                              for selection in probe_map.selections]
    gene_ids = tuple(selection.gene_id for selection in probe_map.selections)
    selected = np.asarray(expression[:, selected_probe_indices], dtype=float)
    gene_missing = np.isnan(selected).mean(axis=0)
    record("gene-missingness", bool(np.all(gene_missing <= GENE_MISSINGNESS_LIMIT)),
           "gene-missingness",
           f"max_fraction={float(np.max(gene_missing)):.3f} limit={GENE_MISSINGNESS_LIMIT}")
    dropped: list[str] = []
    kept_genes: list[int] = []
    imputed = 0
    for column, gene in enumerate(gene_ids):
        column_values = selected[:, column]
        missing_mask = np.isnan(column_values)
        if bool(np.all(missing_mask)):
            dropped.append(gene)
            continue
        if bool(np.any(missing_mask)):
            column_values[missing_mask] = float(np.nanmean(column_values))
            imputed += int(np.sum(missing_mask))
        kept_genes.append(column)
    selected = selected[:, kept_genes]
    gene_ids = tuple(gene_ids[index] for index in kept_genes)
    if not gene_ids:
        raise AdmissionError(accession, "no-genes-after-missingness")
    outlier_ids = _outliers(selected, tuple(sample.sample_id for sample in retained))
    record("outliers", not outlier_ids, "sample-outlier", f"flagged={list(outlier_ids)}")
    records = _sample_records(retained)
    batch_table = batch_phenotype_table(records)
    confounded = perfect_batch_separation(batch_table)
    record("batch-phenotype", not confounded, "batch-phenotype-confound",
           f"table={[(cell.batch, cell.group, cell.count) for cell in batch_table]}")
    design = design_rank(records)
    record("design-rank", not design.non_estimable, "rank-deficient-design",
           f"rank={design.rank}/{len(design.columns)} "
           f"non_estimable={list(design.non_estimable)}")
    normalized_values = quantile_normalize(selected)
    normalized = ExpressionTable(
        sample_ids=tuple(sample.sample_id for sample in retained), gene_ids=gene_ids,
        values=normalized_values)
    pca = pca_scores(normalized_values)
    sorted_normalized = np.sort(normalized_values, axis=1)
    record("normalization", bool(np.allclose(
        sorted_normalized, np.tile(sorted_normalized[0], (len(sorted_normalized), 1)))),
        "normalization", "quantile-per-cohort")
    record("soft-series", not soft_issues, "soft-series-mismatch",
           f"issues={list(soft_issues)}")
    if soft_issues:
        unverify("soft-series-mismatch")

    limited = bool(flags) or independence == "unverified"
    if limited and not reasons:
        reasons.add("limited-conclusion")
    verdict = AuditVerdict(
        task_id=accession, risk_flags=tuple(sorted(flags)), independence=independence,
        limited_conclusion=limited, reasons=tuple(sorted(reasons)))
    normalized_tsv = normalized.to_tsv().encode("utf-8")
    series_resource = _resource(cache, GeoResource.SERIES_MATRIX)
    annotation_resource = _resource(cache, GeoResource.ANNOTATION)
    manifest = CohortManifest(
        task_id=accession, accession=accession, tissue=tissue, phenotype=phenotype,
        platform=series.platform, samples=records, covariates=_present_covariates(records),
        matrix=ArtifactRef(path="normalized.tsv", sha256=sha256(normalized_tsv).hexdigest()),
        annotation=ArtifactRef(path="annotation.tsv", sha256=annotation_resource.sha256),
        download=RetrievalProvenance(
            source="geo", identifier=accession, retrieved_at=cache.retrieved_at,
            url=series_resource.url, resource_sha256=series_resource.sha256),
        exclusions=tuple(exclusions), normalization="quantile-per-cohort",
        baseline_selection=baseline_selection, audit_sha256=verdict.audit_sha256)
    audit = GeoAudit(
        accession=accession, manifest=manifest, verdict=verdict, checks=tuple(checks),
        pca=pca, design=design, batch_table=batch_table,
        probe_selections=probe_map.selections,
        ambiguous_probes=probe_map.ambiguous_probes, outliers=outlier_ids,
        dropped_genes=tuple(dropped), imputed_values=imputed, normalized=normalized)
    if out_dir is not None:
        write_audit(audit, out_dir)
    return audit


# --------------------------------------------------------------------------- output


def audit_payload(audit: GeoAudit) -> Mapping[str, object]:
    """The audit's machine-readable projection, also written as audit.json."""
    return {
        "accession": audit.accession,
        "manifest_sha256": audit.manifest.manifest_sha256,
        "audit_sha256": audit.verdict.audit_sha256,
        "risk_flags": list(audit.verdict.risk_flags),
        "independence": audit.verdict.independence,
        "limited_conclusion": audit.verdict.limited_conclusion,
        "reasons": list(audit.verdict.reasons),
        "checks": [{"name": check.name, "status": check.status, "detail": check.detail}
                   for check in audit.checks],
        "pca": {"explained_variance_ratio": list(audit.pca.explained_variance_ratio)},
        "design": {"rank": audit.design.rank, "columns": list(audit.design.columns),
                   "estimable": list(audit.design.estimable),
                   "non_estimable": list(audit.design.non_estimable)},
        "batch_phenotype": [{"batch": cell.batch, "group": cell.group, "count": cell.count}
                            for cell in audit.batch_table],
        "probe_selection": [
            {"gene_id": selection.gene_id, "probe_id": selection.probe_id,
             "mean_expression": selection.mean_expression,
             "candidate_probes": list(selection.candidate_probes)}
            for selection in audit.probe_selections],
        "ambiguous_probes": list(audit.ambiguous_probes),
        "outliers": list(audit.outliers),
        "dropped_genes": list(audit.dropped_genes),
        "imputed_values": audit.imputed_values,
        "normalization": "quantile-per-cohort",
        "sample_count": len(audit.manifest.samples),
        "excluded_samples": [{"sample_id": exclusion.sample_id,
                              "reason": exclusion.reason}
                             for exclusion in audit.manifest.exclusions],
    }


def write_audit(audit: GeoAudit, out_dir: Path) -> tuple[Path, ...]:
    """Persist the normalized matrix, manifest, verdict and audit projection."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "normalized": out_dir / "normalized.tsv",
        "manifest": out_dir / "manifest.json",
        "verdict": out_dir / "verdict.json",
        "audit": out_dir / "audit.json",
    }
    paths["normalized"].write_text(audit.normalized.to_tsv(), encoding="utf-8", newline="\n")
    paths["manifest"].write_bytes(canonical_json(audit.manifest.model_dump(mode="json")))
    paths["verdict"].write_bytes(canonical_json(audit.verdict.model_dump(mode="json")))
    paths["audit"].write_text(json.dumps(audit_payload(audit), indent=2, sort_keys=True) + "\n",
                              encoding="utf-8", newline="\n")
    return tuple(paths.values())


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m genesis_med.data_audit.geo",
        description="Offline GEO acquisition, admission checklist and QC/batch audit.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    fetch = subparsers.add_parser("fetch", help="verify the offline cache or broker-fetch it")
    fetch.add_argument("--accession", required=True)
    fetch.add_argument("--cache", required=True, type=Path)
    acquisition = fetch.add_mutually_exclusive_group()
    acquisition.add_argument("--offline", action="store_true",
                             help="use only the verified local cache (default)")
    acquisition.add_argument("--allow-network", action="store_true",
                             help="explicitly opt in to broker-mediated acquisition")
    audit = subparsers.add_parser("audit", help="run the admission and QC/batch audit")
    audit.add_argument("--accession", required=True)
    audit.add_argument("--cache", required=True, type=Path)
    audit.add_argument("--config", type=Path, default=Path("configs/datasets.yaml"))
    audit.add_argument("--out", type=Path, default=None,
                       help="artifact directory (default artifacts/geo/<accession>)")
    return parser


def _error_payload(error: GeoError) -> str:
    return json.dumps({"status": "error", "code": error.code, "message": str(error)})


def main(argv: Sequence[str] | None = None, *, broker: GeoBroker | None = None) -> int:
    """CLI entry point; ``broker`` is the injected acquisition seam (never a live default)."""
    args = _parser().parse_args(argv)
    command: Literal["fetch", "audit"] = args.command
    try:
        match command:
            case "fetch":
                offline = not args.allow_network
                manifest = fetch_accession(args.accession, args.cache, offline=offline,
                                           broker=broker)
                print(json.dumps({
                    "status": "ok", "accession": manifest.accession,
                    "platform": manifest.platform, "offline": offline,
                    "resources": [resource.name for resource in manifest.resources],
                }, sort_keys=True))
                return 0
            case "audit":
                catalog = load_catalog(args.config)
                out_dir = args.out or Path("artifacts/geo") / args.accession
                audit = audit_accession(args.accession, args.cache, catalog,
                                        out_dir=out_dir)
                print(json.dumps({
                    "status": "ok", "accession": audit.accession,
                    "risk_flags": list(audit.verdict.risk_flags),
                    "independence": audit.verdict.independence,
                    "limited_conclusion": audit.verdict.limited_conclusion,
                    "audit_sha256": audit.verdict.audit_sha256,
                    "manifest_sha256": audit.manifest.manifest_sha256,
                }, sort_keys=True))
                return 0
            case unreachable:
                assert_never(unreachable)
    except GeoError as error:
        print(_error_payload(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

