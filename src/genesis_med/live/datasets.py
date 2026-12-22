"""Real user gene-expression CSV/TSV dataset parser, auditor, and local store."""

from __future__ import annotations

import io
import json
import math
import re
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal
from uuid import uuid4

import numpy as np
import pandas as pd  # type: ignore[import-untyped]
from numpy.typing import NDArray
from pydantic import Field

from genesis_med.data_audit.geo import batch_phenotype_table, perfect_batch_separation
from genesis_med.data_audit.synthetic import load_discovery
from genesis_med.schemas import DomainModel, SampleRecord
from genesis_med.stat_engine.protocol import DROP_ORDER
from genesis_med.validator.policy import Policy

type Orientation = Literal["auto", "samples_x_genes", "genes_x_samples"]

MAX_UPLOAD_BYTES: Final = 64 * 1024 * 1024
MAX_ANALYSIS_GENES: Final = 4000
_LABEL_CANDIDATES: Final = (
    "label",
    "group",
    "phenotype",
    "condition",
    "disease",
    "status",
    "class",
    "target",
    "diagnosis",
    "subtype",
)
_SAMPLE_ID_CANDIDATES: Final = ("sample_id", "sample", "accession", "run", "id", "gsm", "srr")
_DONOR_CANDIDATES: Final = ("donor_id", "donor", "subject_id", "subject", "patient_id", "pair_id")
_ANNOTATION_ROW_NAMES: Final = frozenset(
    {"chr", "chrom", "chromosome", "start", "end", "strand", "length", "gene_name", "symbol"}
)
_PII_HEADER_RE: Final = re.compile(
    r"(?:patient[_\s-]?name|full[_\s-]?name|first[_\s-]?name|last[_\s-]?name|"
    r"date[_\s-]?of[_\s-]?birth|\bdob\b|\bssn\b|social[_\s-]?security|"
    r"national[_\s-]?id|phone|address|e-?mail|mrn|medical[_\s-]?record|ehr)",
    re.IGNORECASE,
)
_EMAIL_VALUE_RE: Final = re.compile(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", re.IGNORECASE)
_SSN_VALUE_RE: Final = re.compile(r"\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b")


class DatasetError(ValueError):
    """Typed user-facing validation failure for uploaded gene datasets."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class CohortPreview(DomainModel):
    role: Literal["discovery", "holdout"]
    n_samples: int
    n_case: int
    n_control: int
    case_label: str
    control_label: str
    n_genes_raw: int
    n_genes_used: int
    ensembl_versions_collapsed: int = 0
    duplicate_genes_aggregated: int
    nonfinite_values_imputed: int
    zero_variance_genes_dropped: int
    variance_filtered_genes: int
    transform_applied: Literal["none", "log2(x+1)"]
    orientation_used: Literal["samples_x_genes", "genes_x_samples"]
    gene_id_style: Literal["hgnc_symbol", "ensembl", "synthetic", "other"]
    detected_covariates: tuple[str, ...]
    dropped_unmatched_samples: int
    donor_duplicate_count: int
    batch_confounded: bool | None
    sample_genes: tuple[str, ...]
    warnings: tuple[str, ...]


class DatasetAudit(DomainModel):
    dataset_id: str
    name: str
    source_kind: Literal["upload", "synthetic_demo"]
    created_at: str
    discovery_sha256: str
    holdout_sha256: str | None = None
    discovery_filename: str
    labels_filename: str | None = None
    holdout_filename: str | None = None
    holdout_labels_filename: str | None = None
    discovery: CohortPreview
    holdout: CohortPreview | None = None
    pii_check_passed: bool = True


class DatasetSummary(DomainModel):
    dataset_id: str
    name: str
    source_kind: Literal["upload", "synthetic_demo"]
    created_at: str
    n_samples: int
    n_case: int
    n_control: int
    n_genes_used: int
    has_holdout: bool
    case_label: str
    control_label: str
    gene_id_style: Literal["hgnc_symbol", "ensembl", "synthetic", "other"]


@dataclass(frozen=True, slots=True)
class LoadedCohort:
    """In-memory numeric gene expression cohort aligned for stat.v1."""

    sample_ids: tuple[str, ...]
    gene_ids: tuple[str, ...]
    expression: NDArray[np.float64]  # shape: (n_genes, n_samples)
    disease: tuple[float, ...]  # 1.0 = case, 0.0 = control
    subject_ids: tuple[str, ...]
    covariates: dict[str, tuple[float, ...]]
    batch_labels: tuple[str, ...] | None
    preview: CohortPreview


@dataclass(frozen=True, slots=True)
class LoadedBundle:
    audit: DatasetAudit
    discovery: LoadedCohort
    holdout: LoadedCohort | None


class ParseOptions(DomainModel):
    name: str = Field(default="Uploaded gene cohort", min_length=1, max_length=120)
    orientation: Orientation = "auto"
    label_column: str | None = None
    case_label: str | None = None
    control_label: str | None = None
    subject_column: str | None = None
    auto_log2: bool = True
    collapse_ensembl_version: bool = True
    max_genes: int = Field(default=MAX_ANALYSIS_GENES, ge=10, le=10000)


def _detect_delimiter(filename: str, text: str) -> str:
    lower = filename.lower()
    if lower.endswith(".tsv"):
        return "\t"
    first_line = text.splitlines()[0] if text.splitlines() else ""
    if "\t" in first_line and first_line.count("\t") >= first_line.count(","):
        return "\t"
    return ","


def _read_table(filename: str, payload: bytes) -> pd.DataFrame:
    if not payload:
        raise DatasetError("empty-file", f"{filename} is empty")
    if len(payload) > MAX_UPLOAD_BYTES:
        raise DatasetError("file-too-large", f"{filename} exceeds 64 MB limit")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DatasetError("invalid-encoding", f"{filename} must be UTF-8 text") from exc
    sep = _detect_delimiter(filename, text)
    try:
        frame = pd.read_csv(io.StringIO(text), sep=sep, low_memory=False)
    except Exception as exc:
        raise DatasetError("malformed-table", f"Could not parse {filename}: {exc}") from exc
    if frame.empty or frame.shape[1] < 2:
        raise DatasetError("insufficient-columns", f"{filename} needs at least 2 columns")
    return frame


def _check_no_pii_headers_and_ids(
    columns: Sequence[object], values: Sequence[object], policy: Policy
) -> None:
    for raw_col in columns:
        col = str(raw_col).strip()
        if _PII_HEADER_RE.search(col):
            raise DatasetError(
                "pii-column-refused",
                f"Column '{col}' appears to contain clinical/PII identifiers and is not allowed.",
            )
    sample_vals = [str(v).strip() for v in values[:500] if v is not None]
    joined = "\n".join(sample_vals)
    if _EMAIL_VALUE_RE.search(joined) or _SSN_VALUE_RE.search(joined):
        raise DatasetError(
            "pii-value-refused",
            "Detected email or SSN pattern in uploaded metadata/IDs. Remove PII before upload.",
        )
    reasons = policy.check_request(" ".join(str(c) for c in columns[:100]))
    if any(r.code in {"ehr", "pii"} for r in reasons):
        raise DatasetError(
            "policy-refused",
            "Uploaded headers triggered EHR/PII research boundary refusal.",
        )


def _infer_gene_style(
    gene_ids: Sequence[str],
) -> Literal["hgnc_symbol", "ensembl", "synthetic", "other"]:
    if not gene_ids:
        return "other"
    sample = list(gene_ids[:200])
    ens = sum(1 for g in sample if re.match(r"^ENS[A-Z]*G\d+", g))
    syn = sum(1 for g in sample if re.match(r"^GENE\d+$", g))
    hgnc = sum(1 for g in sample if re.fullmatch(r"[A-Z][A-Z0-9-]{1,14}", g))
    n = len(sample)
    if ens >= n * 0.5:
        return "ensembl"
    if syn >= n * 0.5:
        return "synthetic"
    if hgnc >= n * 0.5:
        return "hgnc_symbol"
    return "other"


def _clean_id(raw: object) -> str:
    return str(raw).strip()


def _dedupe_gene_column_names(names: Sequence[object]) -> list[str]:
    # Strip pandas ".1", ".2" auto-suffixes added for duplicate CSV headers when base matches.
    cleaned = [_clean_id(n) for n in names]
    base_counts: dict[str, int] = {}
    out: list[str] = []
    for name in cleaned:
        match = re.fullmatch(r"(.+)\.(\d+)", name)
        if match and match.group(1) in base_counts:
            out.append(match.group(1))
        else:
            out.append(name)
            base_counts[name] = base_counts.get(name, 0) + 1
    return out


def _pick_column(
    columns: Sequence[str], preferred: str | None, candidates: Sequence[str]
) -> str | None:
    if preferred:
        for c in columns:
            if c.lower() == preferred.strip().lower():
                return c
    lower_map = {c.lower(): c for c in columns}
    for cand in candidates:
        if cand in lower_map:
            return lower_map[cand]
    return None


def _parse_labels_frame(
    frame: pd.DataFrame,
    options: ParseOptions,
    policy: Policy,
) -> tuple[list[str], dict[str, str], dict[str, str], dict[str, str]]:
    """Return (ordered_ids, label_map, donor_map, covariate_raw_maps)."""
    cols = [_clean_id(c) for c in frame.columns]
    frame = frame.copy()
    frame.columns = cols
    _check_no_pii_headers_and_ids(cols, frame.iloc[:, 0].tolist(), policy)

    id_col = _pick_column(cols, None, _SAMPLE_ID_CANDIDATES)
    if id_col is None:
        id_col = cols[0]
    remaining = [c for c in cols if c != id_col]
    label_col = _pick_column(remaining, options.label_column, _LABEL_CANDIDATES)
    if label_col is None:
        if len(remaining) == 1:
            label_col = remaining[0]
        else:
            raise DatasetError(
                "label-column-missing",
                f"Could not identify label column in {remaining}. Specify label_column explicitly.",
            )
    donor_col = _pick_column(
        [c for c in remaining if c != label_col], options.subject_column, _DONOR_CANDIDATES
    )
    sample_ids: list[str] = []
    labels: dict[str, str] = {}
    donors: dict[str, str] = {}
    cov_raw: dict[str, dict[str, str]] = {}
    for cov_name in DROP_ORDER:
        matched = _pick_column([c for c in remaining if c != label_col], cov_name, (cov_name,))
        if matched is not None:
            cov_raw[cov_name] = {}

    for _, row in frame.iterrows():
        sid = _clean_id(row[id_col])
        lbl = _clean_id(row[label_col])
        if not sid or sid.lower() == "nan" or not lbl or lbl.lower() == "nan":
            continue
        sample_ids.append(sid)
        labels[sid] = lbl
        if donor_col is not None:
            dval = _clean_id(row[donor_col])
            donors[sid] = dval if dval and dval.lower() != "nan" else sid
        else:
            donors[sid] = sid
        for cov_name in cov_raw:
            matched = _pick_column([c for c in remaining if c != label_col], cov_name, (cov_name,))
            if matched is not None:
                val = _clean_id(row[matched])
                cov_raw[cov_name][sid] = val

    if not sample_ids:
        raise DatasetError("no-valid-labels", "No valid sample label rows found.")
    return sample_ids, labels, donors, {k: json.dumps(v) for k, v in cov_raw.items()}


def _encode_binary_classes(
    values: Sequence[str],
    case_override: str | None,
    control_override: str | None,
) -> tuple[str, str, tuple[float, ...]]:
    unique = sorted(set(values))
    if case_override and control_override:
        case_lbl, ctrl_lbl = case_override.strip(), control_override.strip()
        if case_lbl == ctrl_lbl:
            raise DatasetError("invalid-classes", "Case and control labels must differ.")
        if case_lbl not in unique or ctrl_lbl not in unique:
            raise DatasetError(
                "class-not-found",
                f"Specified labels ({case_lbl}, {ctrl_lbl}) not present in {unique}.",
            )
    else:
        if len(unique) < 2:
            raise DatasetError(
                "single-class",
                f"Need at least 2 group labels for differential expression; found {unique}.",
            )
        if len(unique) > 2:
            raise DatasetError(
                "multiple-classes",
                f"Found {len(unique)} labels ({unique[:6]}). Specify case_label and control_label.",
            )
        lower_set = {u.lower(): u for u in unique}
        positive_hints = (
            "asthma",
            "tumor",
            "tumour",
            "luad",
            "cancer",
            "case",
            "disease",
            "1",
            "true",
            "yes",
        )
        negative_hints = ("control", "healthy", "normal", "ctrl", "benign", "0", "false", "no")
        pos = next((lower_map for h in positive_hints if (lower_map := lower_set.get(h))), None)
        neg = next((lower_map for h in negative_hints if (lower_map := lower_set.get(h))), None)
        if pos is not None and neg is not None and pos != neg:
            case_lbl, ctrl_lbl = pos, neg
        else:
            ctrl_lbl, case_lbl = unique[0], unique[1]
    encoded = tuple(1.0 if v == case_lbl else 0.0 for v in values)
    return case_lbl, ctrl_lbl, encoded


def _encode_covariate(
    name: str, values: Sequence[str]
) -> tuple[tuple[float, ...] | None, str | None]:
    if not values or any(not v or v.lower() == "nan" for v in values):
        return None, f"Skipped covariate '{name}' (missing values)."
    numeric: list[float] = []
    all_num = True
    for v in values:
        try:
            f = float(v)
            if not math.isfinite(f):
                all_num = False
                break
            numeric.append(f)
        except ValueError:
            all_num = False
            break
    if all_num:
        if len(set(numeric)) < 2:
            return None, f"Skipped constant covariate '{name}'."
        return tuple(numeric), None
    unique = sorted(set(values))
    if len(unique) == 2:
        mapping = {unique[0]: 0.0, unique[1]: 1.0}
        return tuple(mapping[v] for v in values), None
    return None, f"Skipped multi-level categorical covariate '{name}' ({len(unique)} levels)."


def _infer_orientation(
    frame: pd.DataFrame,
    requested: Orientation,
    label_ids: set[str] | None,
) -> Literal["samples_x_genes", "genes_x_samples"]:
    if requested != "auto":
        return requested
    if label_ids:
        row_hits = sum(1 for v in frame.iloc[:, 0].astype(str).str.strip() if v in label_ids)
        col_hits = sum(1 for v in frame.columns[1:] if str(v).strip() in label_ids)
        if col_hits > row_hits and col_hits >= 2:
            return "genes_x_samples"
        if row_hits >= 2:
            return "samples_x_genes"
    first_col_name = str(frame.columns[0]).strip().lower()
    if first_col_name in {"gene", "gene_id", "geneid", "symbol", "probe", "probe_id", "feature"}:
        # Distinguish "samples x genes" exported with pandas index named Geneid (e.g. SRR rows!)
        first_vals = [str(v).strip() for v in frame.iloc[:10, 0]]
        if any(
            re.match(r"^(?:SRR|ERR|GSM|SAMPLE)[A-Za-z0-9_-]*", v, re.IGNORECASE)
            for v in first_vals
        ):
            return "samples_x_genes"
        return "genes_x_samples"
    return "samples_x_genes"


def _parse_single_cohort(
    role: Literal["discovery", "holdout"],
    expr_filename: str,
    expr_bytes: bytes,
    labels_filename: str | None,
    labels_bytes: bytes | None,
    options: ParseOptions,
    policy: Policy,
) -> LoadedCohort:
    warnings: list[str] = []
    expr_frame = _read_table(expr_filename, expr_bytes)
    _check_no_pii_headers_and_ids(
        expr_frame.columns[:100].tolist(), expr_frame.iloc[:200, 0].tolist(), policy
    )

    label_map: dict[str, str] = {}
    donor_map: dict[str, str] = {}
    cov_raw_maps: dict[str, dict[str, str]] = {}

    if labels_bytes is not None and labels_filename is not None:
        lbl_frame = _read_table(labels_filename, labels_bytes)
        _, label_map, donor_map, cov_raw_maps_json = _parse_labels_frame(lbl_frame, options, policy)
        cov_raw_maps = {k: json.loads(v) for k, v in cov_raw_maps_json.items()}
        orientation = _infer_orientation(expr_frame, options.orientation, set(label_map))
    else:
        cols = [_clean_id(c) for c in expr_frame.columns]
        expr_frame = expr_frame.copy()
        expr_frame.columns = cols
        id_col = _pick_column(cols, None, _SAMPLE_ID_CANDIDATES) or cols[0]
        non_id = [c for c in cols if c != id_col]
        lbl_col = _pick_column(non_id, options.label_column, _LABEL_CANDIDATES)
        if lbl_col is None:
            raise DatasetError(
                "labels-required",
                "Upload a separate labels CSV/TSV or include a label/group/phenotype column.",
            )
        donor_col = _pick_column(
            [c for c in non_id if c != lbl_col], options.subject_column, _DONOR_CANDIDATES
        )
        drop_cols = {lbl_col}
        if donor_col is not None:
            drop_cols.add(donor_col)
        for cov_name in DROP_ORDER:
            matched = _pick_column([c for c in non_id if c != lbl_col], cov_name, (cov_name,))
            if matched is not None:
                drop_cols.add(matched)
                cov_raw_maps[cov_name] = {}
        for _, row in expr_frame.iterrows():
            sid = _clean_id(row[id_col])
            lbl = _clean_id(row[lbl_col])
            if not sid or not lbl or lbl.lower() == "nan":
                continue
            label_map[sid] = lbl
            if donor_col is not None:
                dval = _clean_id(row[donor_col])
                donors_val = dval if dval and dval.lower() != "nan" else sid
            else:
                donors_val = sid
            donor_map[sid] = donors_val
            for cov_name in cov_raw_maps:
                matched = _pick_column([c for c in non_id if c != lbl_col], cov_name, (cov_name,))
                if matched is not None:
                    cov_raw_maps[cov_name][sid] = _clean_id(row[matched])
        expr_frame = expr_frame[[id_col, *[c for c in non_id if c not in drop_cols]]]
        orientation = "samples_x_genes"

    # Build numeric matrix as DataFrame indexed by sample_id, columns = gene_ids.
    if orientation == "samples_x_genes":
        raw_sample_ids = [_clean_id(v) for v in expr_frame.iloc[:, 0]]
        raw_genes = _dedupe_gene_column_names(expr_frame.columns[1:])
        numeric_df = expr_frame.iloc[:, 1:].apply(pd.to_numeric, errors="coerce")
        numeric_df.columns = raw_genes
        numeric_df.index = pd.Index(raw_sample_ids, name="sample_id")
    else:
        # genes_x_samples: drop annotation rows like Chr/Start/End/Strand/Length
        first_vals = [_clean_id(v) for v in expr_frame.iloc[:, 0]]
        keep_mask = [v.lower() not in _ANNOTATION_ROW_NAMES and bool(v) for v in first_vals]
        dropped_rows = len(keep_mask) - sum(keep_mask)
        if dropped_rows:
            warnings.append(
                f"Skipped {dropped_rows} non-expression metadata row(s) (e.g. Chr/Start/End)."
            )
        filtered = expr_frame.loc[keep_mask]
        raw_genes = [_clean_id(v) for v in filtered.iloc[:, 0]]
        raw_sample_ids = [_clean_id(c) for c in filtered.columns[1:]]
        numeric_t = filtered.iloc[:, 1:].apply(pd.to_numeric, errors="coerce")
        numeric_df = numeric_t.T
        numeric_df.columns = raw_genes
        numeric_df.index = pd.Index(raw_sample_ids, name="sample_id")

    n_genes_raw = int(numeric_df.shape[1])
    ensembl_collapsed = 0
    if options.collapse_ensembl_version:
        ens_re = re.compile(r"^(ENS[A-Z]*G\d+)\.\d+$")
        new_cols: list[str] = []
        for g in numeric_df.columns:
            match = ens_re.match(str(g))
            if match is not None:
                new_cols.append(match.group(1))
                ensembl_collapsed += 1
            else:
                new_cols.append(str(g))
        if ensembl_collapsed > 0:
            numeric_df.columns = new_cols
            warnings.append(
                f"Collapsed {ensembl_collapsed} versioned Ensembl ID(s) to base gene IDs."
            )
    dup_genes = n_genes_raw - len(set(numeric_df.columns))
    if dup_genes > 0:
        warnings.append(f"Aggregated {dup_genes} duplicate gene column(s)/row(s) by mean.")
        numeric_df = numeric_df.T.groupby(level=0, sort=False).mean().T

    # Align duplicate sample IDs if any
    if numeric_df.index.duplicated().any():
        warnings.append("Aggregated duplicate sample IDs in expression matrix by mean.")
        numeric_df = numeric_df.groupby(level=0, sort=False).mean()

    matched_ids = [sid for sid in numeric_df.index if sid in label_map]
    dropped_unmatched = int(len(numeric_df.index) - len(matched_ids))
    if dropped_unmatched > 0:
        warnings.append(f"Dropped {dropped_unmatched} sample(s) missing labels.")
    if len(matched_ids) < 6:
        raise DatasetError(
            "insufficient-samples",
            f"Only {len(matched_ids)} overlapping labeled samples in {role} cohort (need >= 6).",
        )
    numeric_df = numeric_df.loc[matched_ids]
    raw_labels = [label_map[sid] for sid in matched_ids]

    # Filter to selected binary contrast if overrides given.
    if options.case_label and options.control_label:
        allowed_set = {options.case_label.strip(), options.control_label.strip()}
        keep_sids = [
            sid for sid, lbl in zip(matched_ids, raw_labels, strict=True) if lbl in allowed_set
        ]
        if len(keep_sids) < 6:
            raise DatasetError(
                "insufficient-samples",
                f"Only {len(keep_sids)} samples match selected classes.",
            )
        numeric_df = numeric_df.loc[keep_sids]
        matched_ids = keep_sids
        raw_labels = [label_map[sid] for sid in matched_ids]

    case_lbl, ctrl_lbl, disease = _encode_binary_classes(
        raw_labels, options.case_label, options.control_label
    )
    n_case = sum(1 for d in disease if d == 1.0)
    n_control = len(disease) - n_case
    if min(n_case, n_control) < 3:
        raise DatasetError(
            "insufficient-group-size",
            f"Need >= 3 samples per group; found {n_case} {case_lbl} vs {n_control} {ctrl_lbl}.",
        )

    # Convert to numpy (genes x samples), handle nonfinite values cleanly.
    arr = numeric_df.to_numpy(dtype=np.float64).T  # shape: (n_genes, n_samples)
    gene_ids = [str(g) for g in numeric_df.columns]
    nonfinite_mask = ~np.isfinite(arr)
    nonfinite_count = int(nonfinite_mask.sum())
    if nonfinite_count > 0:
        row_medians = np.nanmedian(np.where(nonfinite_mask, np.nan, arr), axis=1)
        row_medians = np.where(np.isfinite(row_medians), row_medians, 0.0)
        for gi in range(arr.shape[0]):
            bad = nonfinite_mask[gi]
            if bad.any():
                arr[gi, bad] = row_medians[gi]
        warnings.append(f"Imputed {nonfinite_count} NaN/Inf value(s) using per-gene median.")

    # Auto log2(x+1) for raw non-negative count matrices (max > 50).
    transform: Literal["none", "log2(x+1)"] = "none"
    if options.auto_log2 and float(np.min(arr)) >= 0.0 and float(np.max(arr)) > 50.0:
        arr = np.log2(arr + 1.0)
        transform = "log2(x+1)"
        warnings.append("Detected large non-negative counts (max > 50); applied log2(x+1).")

    # Drop zero-variance genes.
    variances = np.var(arr, axis=1)
    nonzero_mask = variances > 1e-12
    zero_var_dropped = int(arr.shape[0] - nonzero_mask.sum())
    if zero_var_dropped > 0:
        arr = arr[nonzero_mask]
        gene_ids = [g for g, keep in zip(gene_ids, nonzero_mask, strict=True) if keep]
        variances = variances[nonzero_mask]
        warnings.append(f"Dropped {zero_var_dropped} zero-variance gene(s).")

    if len(gene_ids) < 5:
        raise DatasetError(
            "insufficient-genes",
            f"Only {len(gene_ids)} variable genes remain after filtering (need >= 5).",
        )

    # Cap interactive genes by top variance for responsive Smyth2004 + bootstrap.
    variance_filtered = 0
    if len(gene_ids) > options.max_genes:
        top_idx = np.argsort(variances)[::-1][: options.max_genes]
        top_idx = np.sort(top_idx)
        variance_filtered = len(gene_ids) - options.max_genes
        arr = arr[top_idx]
        gene_ids = [gene_ids[int(i)] for i in top_idx]
        warnings.append(
            f"Kept top {options.max_genes} most-variable genes (filtered {variance_filtered})."
        )

    subject_ids = tuple(donor_map.get(sid, sid) for sid in matched_ids)
    donor_dup = len(subject_ids) - len(set(subject_ids))
    if donor_dup > 0:
        warnings.append(f"Detected {donor_dup} repeated sample(s) sharing donor/subject IDs.")

    # Encode supported covariates.
    covariates: dict[str, tuple[float, ...]] = {}
    batch_labels: tuple[str, ...] | None = None
    for cov_name in DROP_ORDER:
        cmap = cov_raw_maps.get(cov_name)
        if cmap is None:
            continue
        raw_cov = [cmap.get(sid, "") for sid in matched_ids]
        if cov_name == "batch":
            batch_labels = tuple(raw_cov)
        encoded_cov, warn = _encode_covariate(cov_name, raw_cov)
        if encoded_cov is not None:
            covariates[cov_name] = encoded_cov
        elif warn is not None:
            warnings.append(warn)

    batch_confounded: bool | None = None
    if batch_labels is not None and all(b and b.lower() != "nan" for b in batch_labels):
        sample_records = tuple(
            SampleRecord(
                sample_id=sid,
                subject_id=subj,
                group=case_lbl if d == 1.0 else ctrl_lbl,
                batch=b,
            )
            for sid, subj, d, b in zip(matched_ids, subject_ids, disease, batch_labels, strict=True)
        )
        table = batch_phenotype_table(sample_records)
        batch_confounded = perfect_batch_separation(table)
        if batch_confounded:
            warnings.append("WARNING: Batch is perfectly confounded with phenotype group!")

    preview = CohortPreview(
        role=role,
        n_samples=len(matched_ids),
        n_case=n_case,
        n_control=n_control,
        case_label=case_lbl,
        control_label=ctrl_lbl,
        n_genes_raw=n_genes_raw,
        n_genes_used=len(gene_ids),
        ensembl_versions_collapsed=ensembl_collapsed,
        duplicate_genes_aggregated=dup_genes,
        nonfinite_values_imputed=nonfinite_count,
        zero_variance_genes_dropped=zero_var_dropped,
        variance_filtered_genes=variance_filtered,
        transform_applied=transform,
        orientation_used=orientation,
        gene_id_style=_infer_gene_style(gene_ids),
        detected_covariates=tuple(covariates.keys()),
        dropped_unmatched_samples=dropped_unmatched,
        donor_duplicate_count=donor_dup,
        batch_confounded=batch_confounded,
        sample_genes=tuple(gene_ids[:10]),
        warnings=tuple(warnings),
    )
    return LoadedCohort(
        sample_ids=tuple(matched_ids),
        gene_ids=tuple(gene_ids),
        expression=np.ascontiguousarray(arr, dtype=np.float64),
        disease=disease,
        subject_ids=subject_ids,
        covariates=covariates,
        batch_labels=batch_labels,
        preview=preview,
    )


def parse_gene_files(
    *,
    discovery_filename: str,
    discovery_bytes: bytes,
    labels_filename: str | None = None,
    labels_bytes: bytes | None = None,
    holdout_filename: str | None = None,
    holdout_bytes: bytes | None = None,
    holdout_labels_filename: str | None = None,
    holdout_labels_bytes: bytes | None = None,
    options: ParseOptions,
    policy: Policy,
    dataset_id: str | None = None,
    source_kind: Literal["upload", "synthetic_demo"] = "upload",
) -> LoadedBundle:
    disc = _parse_single_cohort(
        "discovery",
        discovery_filename,
        discovery_bytes,
        labels_filename,
        labels_bytes,
        options,
        policy,
    )
    holdout: LoadedCohort | None = None
    holdout_sha: str | None = None
    if holdout_bytes is not None and holdout_filename is not None:
        hold_opts = options.model_copy(
            update={
                "case_label": disc.preview.case_label,
                "control_label": disc.preview.control_label,
            }
        )
        holdout = _parse_single_cohort(
            "holdout",
            holdout_filename,
            holdout_bytes,
            holdout_labels_filename,
            holdout_labels_bytes,
            hold_opts,
            policy,
        )
        holdout_sha = sha256(holdout_bytes + (holdout_labels_bytes or b"")).hexdigest()

    disc_sha = sha256(discovery_bytes + (labels_bytes or b"")).hexdigest()
    audit = DatasetAudit(
        dataset_id=dataset_id or uuid4().hex[:12],
        name=options.name.strip(),
        source_kind=source_kind,
        created_at=datetime.now(UTC).isoformat(),
        discovery_sha256=disc_sha,
        holdout_sha256=holdout_sha,
        discovery_filename=discovery_filename,
        labels_filename=labels_filename,
        holdout_filename=holdout_filename,
        holdout_labels_filename=holdout_labels_filename,
        discovery=disc.preview,
        holdout=holdout.preview if holdout is not None else None,
        pii_check_passed=True,
    )
    return LoadedBundle(audit=audit, discovery=disc, holdout=holdout)


def _save_cohort(directory: Path, stem: str, cohort: LoadedCohort) -> None:
    np.savez_compressed(directory / f"{stem}.npz", expression=cohort.expression)
    meta = {
        "sample_ids": list(cohort.sample_ids),
        "gene_ids": list(cohort.gene_ids),
        "disease": list(cohort.disease),
        "subject_ids": list(cohort.subject_ids),
        "covariates": {k: list(v) for k, v in cohort.covariates.items()},
        "batch_labels": list(cohort.batch_labels) if cohort.batch_labels is not None else None,
        "preview": cohort.preview.model_dump(mode="json"),
    }
    (directory / f"{stem}.meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


def _load_cohort(directory: Path, stem: str) -> LoadedCohort:
    meta = json.loads((directory / f"{stem}.meta.json").read_text(encoding="utf-8"))
    with np.load(directory / f"{stem}.npz") as data:
        expr = np.asarray(data["expression"], dtype=np.float64)
    batch_raw = meta["batch_labels"]
    return LoadedCohort(
        sample_ids=tuple(meta["sample_ids"]),
        gene_ids=tuple(meta["gene_ids"]),
        expression=expr,
        disease=tuple(float(x) for x in meta["disease"]),
        subject_ids=tuple(meta["subject_ids"]),
        covariates={k: tuple(float(v) for v in vals) for k, vals in meta["covariates"].items()},
        batch_labels=tuple(str(x) for x in batch_raw) if batch_raw is not None else None,
        preview=CohortPreview.model_validate_json(json.dumps(meta["preview"])),
    )


def load_cohort_bundle(root: Path, dataset_id: str) -> LoadedBundle:
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", dataset_id):
        raise DatasetError("invalid-dataset-id", "Malformed dataset identifier.")
    folder = root / dataset_id
    audit_path = folder / "audit.json"
    if not audit_path.is_file():
        raise DatasetError("dataset-not-found", f"Dataset '{dataset_id}' not found.")
    audit = DatasetAudit.model_validate_json(audit_path.read_bytes())
    disc = _load_cohort(folder, "discovery")
    holdout = _load_cohort(folder, "holdout") if (folder / "holdout.meta.json").is_file() else None
    return LoadedBundle(audit=audit, discovery=disc, holdout=holdout)


class DatasetRegistry:
    """SQLite-indexed local store for uploaded user gene expression cohorts."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.db_path = root / "datasets.sqlite"
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS datasets ("
                "dataset_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, audit_json TEXT NOT NULL)"
            )

    def save(self, bundle: LoadedBundle) -> DatasetAudit:
        folder = self.root / bundle.audit.dataset_id
        folder.mkdir(parents=True, exist_ok=True)
        _save_cohort(folder, "discovery", bundle.discovery)
        if bundle.holdout is not None:
            _save_cohort(folder, "holdout", bundle.holdout)
        (folder / "audit.json").write_text(bundle.audit.model_dump_json(indent=2), encoding="utf-8")
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO datasets(dataset_id, created_at, audit_json) "
                "VALUES (?, ?, ?)",
                (
                    bundle.audit.dataset_id,
                    bundle.audit.created_at,
                    bundle.audit.model_dump_json(),
                ),
            )
        return bundle.audit

    def list(self) -> tuple[DatasetSummary, ...]:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db:
            rows = db.execute(
                "SELECT audit_json FROM datasets ORDER BY created_at DESC"
            ).fetchall()
        summaries: list[DatasetSummary] = []
        for (raw,) in rows:
            audit = DatasetAudit.model_validate_json(raw)
            d = audit.discovery
            summaries.append(
                DatasetSummary(
                    dataset_id=audit.dataset_id,
                    name=audit.name,
                    source_kind=audit.source_kind,
                    created_at=audit.created_at,
                    n_samples=d.n_samples,
                    n_case=d.n_case,
                    n_control=d.n_control,
                    n_genes_used=d.n_genes_used,
                    has_holdout=audit.holdout is not None,
                    case_label=d.case_label,
                    control_label=d.control_label,
                    gene_id_style=d.gene_id_style,
                )
            )
        return tuple(summaries)

    def get_audit(self, dataset_id: str) -> DatasetAudit:
        return load_cohort_bundle(self.root, dataset_id).audit

    def load(self, dataset_id: str) -> LoadedBundle:
        return load_cohort_bundle(self.root, dataset_id)

    def ensure_synthetic_demo(self, repo_root: Path) -> DatasetAudit:
        """Seed one clearly labeled synthetic demo cohort (dev-01) for quick trial."""
        demo_id = "demo-synthetic-dev01"
        if (self.root / demo_id / "audit.json").is_file():
            raw_audit = (self.root / demo_id / "audit.json").read_bytes()
            return DatasetAudit.model_validate_json(raw_audit)
        cohort = load_discovery(repo_root, "dev-01")
        sample_ids = tuple(cohort.matrix.sample_ids)
        gene_ids = tuple(cohort.matrix.gene_ids)
        expr = np.asarray(cohort.matrix.values, dtype=np.float64).T
        disease = tuple(1.0 if s.group == "asthma" else 0.0 for s in cohort.manifest.samples)
        subject_ids = tuple(s.subject_id for s in cohort.manifest.samples)
        batch_labels = tuple(str(s.batch) for s in cohort.manifest.samples)
        batch_codes = {b: float(i) for i, b in enumerate(sorted(set(batch_labels)))}
        covariates = {"batch": tuple(batch_codes[b] for b in batch_labels)}
        preview = CohortPreview(
            role="discovery",
            n_samples=len(sample_ids),
            n_case=sum(1 for d in disease if d == 1.0),
            n_control=sum(1 for d in disease if d == 0.0),
            case_label="asthma",
            control_label="control",
            n_genes_raw=len(gene_ids),
            n_genes_used=len(gene_ids),
            duplicate_genes_aggregated=0,
            nonfinite_values_imputed=0,
            zero_variance_genes_dropped=0,
            variance_filtered_genes=0,
            transform_applied="none",
            orientation_used="samples_x_genes",
            gene_id_style="synthetic",
            detected_covariates=("batch",),
            dropped_unmatched_samples=0,
            donor_duplicate_count=len(subject_ids) - len(set(subject_ids)),
            batch_confounded=False,
            sample_genes=gene_ids[:10],
            warnings=("Synthetic demo dataset (dev-01). Upload your own CSV/TSV for real data.",),
        )
        loaded = LoadedCohort(
            sample_ids=sample_ids,
            gene_ids=gene_ids,
            expression=expr,
            disease=disease,
            subject_ids=subject_ids,
            covariates=covariates,
            batch_labels=batch_labels,
            preview=preview,
        )
        digest = sha256(cohort.manifest.model_dump_json().encode("utf-8")).hexdigest()
        audit = DatasetAudit(
            dataset_id=demo_id,
            name="Synthetic demo (dev-01 asthma vs control)",
            source_kind="synthetic_demo",
            created_at=datetime.now(UTC).isoformat(),
            discovery_sha256=digest,
            discovery_filename="data/synthetic/dev/dev-01",
            discovery=preview,
            holdout=None,
            pii_check_passed=True,
        )
        return self.save(LoadedBundle(audit=audit, discovery=loaded, holdout=None))
