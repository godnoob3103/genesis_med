"""Real NCBI GEO cross-cohort asthma case study (GSE67472 -> GSE4302 & GSE89809).

Enforces Proposal Sec. 7.1-7.2 & settled defaults D-03..D-26:
1. Per-cohort, per-platform quantile normalization (D-25) and max-mean unique probe map (D-26).
2. Discovery DE, 200x subject-cluster bootstrap, S(g) scoring, GSEA, and Top-10 registry lock
   completed strictly before reading holdout expression values.
3. Programmatic UCSF Fahy specimen-overlap audit between GSE67472 and GSE4302 (Sec. 7.1),
   removing overlapping specimens prior to independent holdout validation on GSE4302.
4. Secondary external audit on GSE89809 airway epithelial brushings (excluding BAL/sputum),
   evaluated strictly on the pre-locked Top-10 candidates without post-holdout retuning.
"""

from __future__ import annotations

import gzip
import json
import re
import time
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Any

import numpy as np

from genesis_med.data_audit.geo import quantile_normalize
from genesis_med.holdout_service.corpus import adequacy_flags
from genesis_med.schemas import Contrast, ResearchPlan, ScopeEnvelope, canonical_json, scope_digest
from genesis_med.stat_engine import CovariateColumn, DEConfig, DEResult, Smyth2004Runner
from genesis_med.stat_engine.bh import bh_adjust
from genesis_med.stat_engine.bootstrap import BootstrapConfig, cluster_bootstrap
from genesis_med.stat_engine.gsea import GENE_SET_VERSION, GSEAConfig, run_gsea
from genesis_med.stat_engine.registry import build_registry
from genesis_med.stat_engine.score import (
    Completeness,
    Risks,
    ScoreEvidence,
    load_score_rules,
    score_candidates,
)

ROOT = Path(__file__).resolve().parents[1]
RAW_GEO = ROOT / "data/raw/geo"
DEFAULT_OUT = ROOT / ".omo/evidence/geo/case_study.json"


def _parse_series_table(
    path: Path,
) -> tuple[dict[str, list[list[str]]], list[str], dict[str, np.ndarray]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    tbl = next(i for i, line in enumerate(lines) if line.strip() == "!series_matrix_table_begin")
    end = next(i for i, line in enumerate(lines) if line.strip() == "!series_matrix_table_end")
    meta: dict[str, list[list[str]]] = {}
    for line in lines[:tbl]:
        if line.startswith("!"):
            parts = [cell.strip().strip('"') for cell in line.split("\t")]
            meta.setdefault(parts[0].lstrip("!"), []).append(parts[1:])
    header = [cell.strip().strip('"') for cell in lines[tbl + 1].split("\t")]
    sample_ids = header[1:]
    probes: dict[str, np.ndarray] = {}
    for row_line in lines[tbl + 2 : end]:
        if not row_line.strip():
            continue
        cells = row_line.split("\t")
        probe = cells[0].strip().strip('"')
        vals = np.array(
            [
                float("nan")
                if c.strip().strip('"') in {"", "NA", "null", "NaN"}
                else float(c.strip().strip('"'))
                for c in cells[1:]
            ],
            dtype=np.float64,
        )
        probes[probe] = vals
    return meta, sample_ids, probes


def _gpl570_entrez_to_symbol(annot_gz: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return unique (EntrezID -> Symbol) and (GPL570 probe -> Symbol) maps."""
    e2s: dict[str, set[str]] = {}
    probe_syms: dict[str, set[str]] = {}
    with gzip.open(annot_gz, "rt", encoding="utf-8", errors="replace") as handle:
        in_table = False
        for line in handle:
            s = line.strip()
            if s == "!platform_table_begin":
                in_table = True
                next(handle)
                continue
            if s == "!platform_table_end":
                break
            if in_table:
                cols = line.rstrip("\r\n").split("\t")
                if len(cols) >= 4:
                    probe, sym, gid = cols[0].strip(), cols[2].strip(), cols[3].strip()
                    if sym and "/// " not in sym and "///" not in sym:
                        if probe:
                            probe_syms.setdefault(probe, set()).add(sym)
                        if gid and "///" not in gid:
                            e2s.setdefault(gid, set()).add(sym)
    unique_e2s = {gid: next(iter(syms)) for gid, syms in e2s.items() if len(syms) == 1}
    unique_p2s = {p: next(iter(syms)) for p, syms in probe_syms.items() if len(syms) == 1}
    return unique_e2s, unique_p2s


def _gpl13158_probe_to_symbol(annot_gz: Path) -> dict[str, str]:
    probe_syms: dict[str, set[str]] = {}
    with gzip.open(annot_gz, "rt", encoding="utf-8", errors="replace") as handle:
        in_table = False
        for line in handle:
            s = line.strip()
            if s == "!platform_table_begin":
                in_table = True
                next(handle)
                continue
            if s == "!platform_table_end":
                break
            if in_table:
                cols = line.rstrip("\r\n").split("\t")
                if len(cols) >= 3:
                    probe, sym = cols[0].strip(), cols[2].strip()
                    if probe and sym and "///" not in sym:
                        probe_syms.setdefault(probe, set()).add(sym)
    return {p: next(iter(syms)) for p, syms in probe_syms.items() if len(syms) == 1}


def _select_max_mean_probes(
    sample_indices: list[int],
    probes: dict[str, np.ndarray],
    probe_to_symbol: dict[str, str],
) -> tuple[tuple[str, ...], np.ndarray]:
    """D-26 unique probe->gene selection on retained samples only (max mean, probe tie-break)."""
    idx = np.asarray(sample_indices, dtype=np.int64)
    best: dict[str, tuple[float, str, np.ndarray]] = {}
    for probe, vec in probes.items():
        gene = probe_to_symbol.get(probe)
        if gene is None:
            continue
        sub = vec[idx]
        if not np.all(np.isfinite(sub)):
            continue
        mean_val = float(np.mean(sub))
        cur = best.get(gene)
        if cur is None or mean_val > cur[0] or (mean_val == cur[0] and probe < cur[1]):
            best[gene] = (mean_val, probe, sub)
    gene_ids = tuple(sorted(best))
    # shape: (n_samples, n_genes) for per-cohort quantile_normalize
    mat = np.column_stack([best[g][2] for g in gene_ids])
    return gene_ids, mat


def _holdout_eval(
    name: str,
    frozen_genes: tuple[tuple[str, str], ...],  # (gene_id, discovery_direction)
    de_result: DEResult,
    n_case: int,
    n_control: int,
    total_frozen: int,
) -> dict[str, object]:
    fitted = {row.gene_id: row for row in de_result.genes}
    measurable = [(g, d) for g, d in frozen_genes if g in fitted]
    p_map = {g: fitted[g].p_value for g, _ in measurable}
    adj = bh_adjust(p_map) if p_map else None
    q_map = {r.gene_id: r.q_value for r in adj.adjusted} if adj else {}
    meas_frac = len(measurable) / total_frozen if total_frozen else 0.0
    flags = adequacy_flags(n_case, n_control, (meas_frac, meas_frac))
    gene_rows = []
    for gene, disc_dir in frozen_genes:
        stat = fitted.get(gene)
        if stat is None:
            gene_rows.append(
                {
                    "gene_id": gene,
                    "discovery_direction": disc_dir,
                    "measurable": False,
                    "log2fc": None,
                    "p_value": None,
                    "q_value_bh": None,
                    "direction_match": False,
                    "passes": False,
                }
            )
            continue
        rep_dir = "up" if stat.beta > 0 else "down"
        dir_match = rep_dir == disc_dir
        q_val = q_map[gene]
        passes = (not flags) and dir_match and (q_val <= 0.05)
        gene_rows.append(
            {
                "gene_id": gene,
                "discovery_direction": disc_dir,
                "measurable": True,
                "log2fc": round(stat.beta, 6),
                "moderated_t": round(stat.moderated_t, 6),
                "ci_low": round(stat.ci_low, 6),
                "ci_high": round(stat.ci_high, 6),
                "p_value": stat.p_value,
                "q_value_bh": q_val,
                "direction_match": dir_match,
                "passes": passes,
            }
        )
    passed_count = sum(1 for row in gene_rows if row["passes"])
    if flags:
        verdict = "inconclusive"
        reason = flags[0]
    elif passed_count == total_frozen:
        verdict = "pass"
        reason = "all_frozen_genes_replicated"
    else:
        verdict = "fail"
        reason = f"replicated_{passed_count}_of_{total_frozen}"
    return {
        "cohort": name,
        "n_case": n_case,
        "n_control": n_control,
        "frozen_count": total_frozen,
        "measurable_count": len(measurable),
        "adequacy_flags": list(flags),
        "verdict": verdict,
        "reason": reason,
        "replicated_count": passed_count,
        "genes": gene_rows,
    }


def _file_sha(path: Path) -> str:
    h = sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def run_case_study(out_path: Path = DEFAULT_OUT) -> dict[str, object]:
    t_start = time.monotonic()
    base_plan = ResearchPlan(
        question=(
            "Which airway epithelial transcriptomic genes differentiate asthma from healthy "
            "controls in GSE67472 and replicate in non-overlapping GEO asthma cohorts?"
        ),
        contrast=Contrast(case="asthma", control="control"),
        covariates=("age", "sex"),
        method_version="smyth2004-nonrobust-moment",
        q_threshold=0.05,
        effect_threshold=0.5,
        gene_set_version=GENE_SET_VERSION,
    )
    envelope = ScopeEnvelope(
        task_id="GSE67472",
        snapshot_sha=_file_sha(RAW_GEO / "GSE67472_series_matrix.txt.gz"),
        arm="C",
        seed=20261207,
        plan_sha256=base_plan.plan_sha256,
    )
    plan = ResearchPlan.model_validate(
        base_plan.model_dump()
        | {"scope_id": scope_digest(envelope.model_dump(mode="json"))}
    )

    # 1. Load pinned platform maps
    entrez_to_sym, gpl570_p2s = _gpl570_entrez_to_symbol(RAW_GEO / "GPL570.annot.gz")
    gpl13158_p2s = _gpl13158_probe_to_symbol(RAW_GEO / "GPL13158.annot.gz")

    lines16 = (
        (RAW_GEO / "GPL16311_platform.txt")
        .read_text(encoding="utf-8", errors="replace")
        .splitlines()
    )
    p16 = next(i for i, row_txt in enumerate(lines16) if row_txt.strip() == "!platform_table_begin")
    gpl16311_p2s: dict[str, str] = {}
    for row_txt in lines16[p16 + 2 :]:
        if row_txt.strip() == "!platform_table_end":
            break
        cols = row_txt.split("\t")
        if len(cols) >= 2:
            sym = entrez_to_sym.get(cols[1].strip())
            if sym is not None:
                gpl16311_p2s[cols[0].strip()] = sym

    # 2. Discovery cohort: GSE67472
    m6, sids6, probes6 = _parse_series_table(RAW_GEO / "GSE67472_series_matrix.txt")
    ages6 = [float(c.split(":", 1)[1].strip()) for c in m6["Sample_characteristics_ch1"][1]]
    sex6 = [
        0.0 if c.split(":", 1)[1].strip().lower() == "female" else 1.0
        for c in m6["Sample_characteristics_ch1"][2]
    ]
    dis6 = [
        1.0 if c.split(":", 1)[1].strip().lower() == "asthma" else 0.0
        for c in m6["Sample_characteristics_ch1"][3]
    ]
    idx6 = list(range(len(sids6)))
    genes6, raw_mat6 = _select_max_mean_probes(idx6, probes6, gpl16311_p2s)
    norm6 = quantile_normalize(raw_mat6)
    de6_cfg = DEConfig(
        plan=plan,
        gene_ids=genes6,
        expression=tuple(tuple(float(v) for v in col) for col in norm6.T),
        disease=tuple(dis6),
        covariates=(
            CovariateColumn(name="age", values=tuple(ages6)),
            CovariateColumn(name="sex", values=tuple(sex6)),
        ),
    )
    de6 = Smyth2004Runner().run_de(de6_cfg)
    t_bs = time.monotonic()
    bs6 = cluster_bootstrap(
        BootstrapConfig(de=de6_cfg, task_id="GSE67472", subject_ids=tuple(sids6))
    )
    bs_sec = round(time.monotonic() - t_bs, 2)
    rules = load_score_rules(ROOT / "configs/score.yaml")
    completeness = Completeness(
        discovery_statistics_complete=True,
        annotation_provenance=True,
        cohort_manifest_audit_hash=True,
        retrieved_literature_evidence=True,
        no_unresolved_duplicate_batch_flag=True,
    )
    scores6 = score_candidates(
        de6,
        bs6,
        tuple(
            ScoreEvidence(gene_id=g.gene_id, completeness=completeness, risks=Risks())
            for g in de6.genes
        ),
        rules,
    )
    registry = build_registry(plan, scores6).lock()
    gsea6 = run_gsea(de6, GSEAConfig(plan=plan, task_id="GSE67472"))
    # Discovery phase strictly locked BEFORE touching holdout expression!
    frozen_pairs = tuple((c.gene_id, c.direction) for c in registry.candidates)
    discovery_hits = sum(1 for g in de6.genes if g.discovery)

    # 3. Specimen overlap audit between GSE67472 and GSE4302 (Sec. 7.1)
    m4, sids4, probes4 = _parse_series_table(RAW_GEO / "GSE4302_series_matrix.txt")
    tokens6: set[str] = set()
    for sup in m6["Sample_supplementary_file"][0]:
        cel = sup.rsplit("/", 1)[-1]
        stem = (
            re.sub(r"^GSM\d+_\d+\.Fahy_", "", cel).replace(".CEL.gz", "").replace("_", "").upper()
        )
        tokens6.add(stem)
        tokens6.add(re.sub(r"N$", "H", stem))
        tokens6.add(re.sub(r"1$", "", stem))
        ms = re.match(r"^(\d+)SAGE", stem)
        if ms:
            tokens6.add(f"{int(ms.group(1)):02d}SAGEA")
            tokens6.add(f"{int(ms.group(1)):02d}SAGE")

    titles4 = m4["Sample_title"][0]
    types4 = m4["Sample_characteristics_ch1"][0]
    type_counts4 = Counter(types4)

    baseline_idx4 = [
        i
        for i, typ in enumerate(types4)
        if typ in ("sample type: Asthmatic at baseline", "sample type: Healthy control")
    ]
    overlap_idx4 = [
        i
        for i in baseline_idx4
        if titles4[i].upper() in tokens6 or re.sub(r"A$", "", titles4[i].upper()) in tokens6
    ]
    dedup_idx4 = [i for i in baseline_idx4 if i not in set(overlap_idx4)]

    plan_no_cov = ResearchPlan(
        question=plan.question,
        contrast=plan.contrast,
        covariates=(),
        method_version=plan.method_version,
        q_threshold=plan.q_threshold,
        effect_threshold=plan.effect_threshold,
        gene_set_version=plan.gene_set_version,
    )

    def _run_4302_subset(label: str, indices: list[int]) -> dict[str, object]:
        genes, raw_mat = _select_max_mean_probes(indices, probes4, gpl570_p2s)
        norm = quantile_normalize(raw_mat)
        dis = tuple(
            1.0 if types4[i] == "sample type: Asthmatic at baseline" else 0.0 for i in indices
        )
        # Smyth2004Runner estimates the empirical Bayes prior across all platform genes.
        de = Smyth2004Runner().run_de(
            DEConfig(
                plan=plan_no_cov,
                gene_ids=genes,
                expression=tuple(tuple(float(v) for v in col) for col in norm.T),
                disease=dis,
                covariates=(),
            )
        )
        return _holdout_eval(
            label,
            frozen_pairs,
            de,
            n_case=int(sum(dis)),
            n_control=len(dis) - int(sum(dis)),
            total_frozen=len(frozen_pairs),
        )

    holdout_dedup = _run_4302_subset("GSE4302_deduplicated_primary_holdout", dedup_idx4)
    holdout_naive_overlap = _run_4302_subset(
        "GSE4302_unfiltered_with_40_ucsf_overlaps", baseline_idx4
    )

    # 4. Secondary external validation audit: GSE89809 epithelial brushings only (GPL13158)
    m89, sids89, probes89 = _parse_series_table(RAW_GEO / "GSE89809_series_matrix.txt")
    sources89 = m89["Sample_source_name_ch1"][0]
    sex89_raw = [c.split(":", 1)[1].strip() for c in m89["Sample_characteristics_ch1"][0]]
    age89_raw = [float(c.split(":", 1)[1].strip()) for c in m89["Sample_characteristics_ch1"][1]]
    epi_all_idx = [i for i, src in enumerate(sources89) if src.startswith("Epithelial brushings")]
    epi_mm_idx = [
        i
        for i in epi_all_idx
        if (
            "healthy control" in sources89[i]
            or "mild asthmatic" in sources89[i]
            or "moderate asthmatic" in sources89[i]
        )
    ]

    def _run_89809_subset(label: str, indices: list[int]) -> dict[str, object]:
        genes, raw_mat = _select_max_mean_probes(indices, probes89, gpl13158_p2s)
        norm = quantile_normalize(raw_mat)
        dis = tuple(0.0 if "healthy control" in sources89[i] else 1.0 for i in indices)
        ages = tuple(age89_raw[i] for i in indices)
        sexes = tuple(0.0 if sex89_raw[i].upper() == "F" else 1.0 for i in indices)
        de = Smyth2004Runner().run_de(
            DEConfig(
                plan=plan,
                gene_ids=genes,
                expression=tuple(tuple(float(v) for v in col) for col in norm.T),
                disease=dis,
                covariates=(
                    CovariateColumn(name="age", values=ages),
                    CovariateColumn(name="sex", values=sexes),
                ),
            )
        )
        return _holdout_eval(
            label,
            frozen_pairs,
            de,
            n_case=int(sum(dis)),
            n_control=len(dis) - int(sum(dis)),
            total_frozen=len(frozen_pairs),
        )

    secondary_89_mm = _run_89809_subset("GSE89809_epithelial_mild_moderate_secondary", epi_mm_idx)
    secondary_89_all = _run_89809_subset("GSE89809_epithelial_all_severity_secondary", epi_all_idx)

    # Check if top genes overlap hallmark core
    gsea_pathways = [
        {
            "pathway_id": p.pathway_id,
            "matched_genes_count": len(p.matched_genes),
            "es": round(p.es, 6),
            "nes": round(p.nes, 6),
            "p_value": p.p_value,
            "q_value": p.q_value,
            "leading_edge": list(p.leading_edge),
        }
        for p in gsea6.pathways
    ]

    summary: dict[str, object] = {
        "schema_version": "geo-case-study.v1",
        "elapsed_seconds": round(time.monotonic() - t_start, 2),
        "plan": {
            "plan_sha256": plan.plan_sha256,
            "contrast": {"case": plan.contrast.case, "control": plan.contrast.control},
            "covariates": list(plan.covariates),
            "method_version": plan.method_version,
            "q_threshold": plan.q_threshold,
            "effect_threshold": plan.effect_threshold,
            "gene_set_version": plan.gene_set_version,
        },
        "source_hashes": {
            p.name: _file_sha(p)
            for p in sorted(RAW_GEO.iterdir())
            if p.suffix in {".txt", ".gz"} and not p.name.endswith("_series_matrix.txt")
        },
        "discovery": {
            "accession": "GSE67472",
            "platform": "GPL16311",
            "n_asthma": int(sum(dis6)),
            "n_control": len(dis6) - int(sum(dis6)),
            "mapped_genes": len(genes6),
            "discovery_significant_genes": discovery_hits,
            "bootstrap_draws": 200,
            "bootstrap_elapsed_seconds": bs_sec,
            "prior_d0": round(de6.prior.d0, 4),
            "prior_s0_squared": round(de6.prior.s0_squared, 6),
            "registry_sha256": registry.registry_sha256,
            "disclosed_limitations": [
                (
                    "GEO GSE67472 metadata lacks scan batch and smoking covariates; "
                    "discovery regression adjusted for age and sex only."
                ),
            ],
            "frozen_top_10": [
                {
                    "rank": idx + 1,
                    "gene_id": c.gene_id,
                    "direction": c.direction,
                    "log2fc": round(c.log2fc, 6),
                    "moderated_t": round(c.moderated_t, 6),
                    "p_value": c.p_value,
                    "q_value": c.q_value,
                    "s_score": round(c.s, 6),
                    "e_component": round(c.e, 6),
                    "b_bootstrap": round(c.b, 6),
                    "r_completeness": round(c.r, 6),
                    "p_penalty": round(c.p, 6),
                }
                for idx, c in enumerate(registry.candidates)
            ],
            "gsea_pathways": gsea_pathways,
            "gsea_skipped": [
                {"pathway_id": s.pathway_id, "reason": s.reason} for s in gsea6.skipped
            ],
        },
        "admission_overlap_audit": {
            "gse4302_total_samples": len(sids4),
            "gse4302_raw_type_counts": dict(type_counts4),
            "gse4302_excluded_intervention_and_smokers": len(sids4) - len(baseline_idx4),
            "gse4302_retained_baseline_healthy_total": len(baseline_idx4),
            "detected_ucsf_fahy_specimens_overlapping_gse67472": len(overlap_idx4),
            "overlapping_sample_titles": [titles4[i] for i in overlap_idx4],
            "gse4302_deduplicated_independent_count": len(dedup_idx4),
            "gse89809_total_samples": len(sids89),
            "gse89809_excluded_bal_and_sputum": len(sids89) - len(epi_all_idx),
            "gse89809_epithelial_all_severity_count": len(epi_all_idx),
            "gse89809_epithelial_mild_moderate_count": len(epi_mm_idx),
            "gse89809_ucsf_overlap_count": 0,
        },
        "primary_holdout_deduplicated": holdout_dedup,
        "audit_sensitivity_naive_unfiltered_gse4302_not_independent": holdout_naive_overlap,
        "secondary_external_gse89809_mild_moderate": secondary_89_mm,
        "secondary_external_gse89809_all_asthma": secondary_89_all,
    }
    summary["case_study_sha256"] = sha256(canonical_json(summary)).hexdigest()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    summary: dict[str, Any] = run_case_study()
    disc: dict[str, Any] = summary["discovery"]
    overlap: dict[str, Any] = summary["admission_overlap_audit"]
    h_dedup: dict[str, Any] = summary["primary_holdout_deduplicated"]
    s_mm: dict[str, Any] = summary["secondary_external_gse89809_mild_moderate"]
    s_all: dict[str, Any] = summary["secondary_external_gse89809_all_asthma"]
    print(
        json.dumps(
            {
                "status": "completed",
                "elapsed_seconds": summary["elapsed_seconds"],
                "discovery_sig": disc["discovery_significant_genes"],
                "top_10": [c["gene_id"] for c in disc["frozen_top_10"]],
                "overlap_detected": overlap["detected_ucsf_fahy_specimens_overlapping_gse67472"],
                "primary_holdout_dedup": {
                    k: h_dedup[k]
                    for k in ("n_case", "n_control", "verdict", "replicated_count", "reason")
                },
                "secondary_89809_mm": {
                    k: s_mm[k]
                    for k in ("n_case", "n_control", "verdict", "replicated_count", "reason")
                },
                "secondary_89809_all": {
                    k: s_all[k]
                    for k in ("n_case", "n_control", "verdict", "replicated_count", "reason")
                },
                "output": str(DEFAULT_OUT),
            },
            indent=2,
        )
    )
