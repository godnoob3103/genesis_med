import { z } from "zod";

export const llmPresetSchema = z
  .object({
    id: z.string(),
    label: z.string(),
    base_url: z.string(),
    default_model: z.string(),
    needs_key: z.boolean(),
  })
  .readonly();

export const llmStatusSchema = z
  .object({
    configured: z.boolean(),
    source: z.string(),
    base_url: z.string(),
    model: z.string(),
    api_key_set: z.boolean(),
    api_key_hint: z.string(),
    allow_model_alias: z.boolean(),
    timeout_seconds: z.number(),
    presets: z.array(llmPresetSchema).readonly(),
  })
  .readonly();

export const llmTestSchema = z
  .object({
    ok: z.boolean(),
    requested_model: z.string(),
    returned_model: z.string().nullable(),
    model_matched: z.boolean(),
    latency_ms: z.number(),
    input_tokens: z.number().nullable(),
    output_tokens: z.number().nullable(),
    reply_preview: z.string().nullable(),
    error: z.string().nullable(),
  })
  .readonly();

export const cohortPreviewSchema = z
  .object({
    role: z.enum(["discovery", "holdout"]),
    n_samples: z.number(),
    n_case: z.number(),
    n_control: z.number(),
    case_label: z.string(),
    control_label: z.string(),
    n_genes_raw: z.number(),
    n_genes_used: z.number(),
    ensembl_versions_collapsed: z.number().default(0),
    duplicate_genes_aggregated: z.number(),
    nonfinite_values_imputed: z.number(),
    zero_variance_genes_dropped: z.number(),
    variance_filtered_genes: z.number(),
    transform_applied: z.enum(["none", "log2(x+1)"]),
    orientation_used: z.enum(["samples_x_genes", "genes_x_samples"]),
    gene_id_style: z.enum(["hgnc_symbol", "ensembl", "synthetic", "other"]),
    detected_covariates: z.array(z.string()).readonly(),
    dropped_unmatched_samples: z.number(),
    donor_duplicate_count: z.number(),
    batch_confounded: z.boolean().nullable(),
    sample_genes: z.array(z.string()).readonly(),
    warnings: z.array(z.string()).readonly(),
  })
  .readonly();

export const datasetAuditSchema = z
  .object({
    dataset_id: z.string(),
    name: z.string(),
    source_kind: z.enum(["upload", "synthetic_demo"]),
    created_at: z.string(),
    discovery_sha256: z.string(),
    holdout_sha256: z.string().nullable(),
    discovery_filename: z.string(),
    labels_filename: z.string().nullable(),
    holdout_filename: z.string().nullable(),
    holdout_labels_filename: z.string().nullable(),
    discovery: cohortPreviewSchema,
    holdout: cohortPreviewSchema.nullable(),
    pii_check_passed: z.boolean(),
  })
  .readonly();

export const datasetSummarySchema = z
  .object({
    dataset_id: z.string(),
    name: z.string(),
    source_kind: z.enum(["upload", "synthetic_demo"]),
    created_at: z.string(),
    n_samples: z.number(),
    n_case: z.number(),
    n_control: z.number(),
    n_genes_used: z.number(),
    has_holdout: z.boolean(),
    case_label: z.string(),
    control_label: z.string(),
    gene_id_style: z.enum(["hgnc_symbol", "ensembl", "synthetic", "other"]),
  })
  .readonly();

export const phaseEntrySchema = z
  .object({
    phase: z.string(),
    status: z.enum(["pending", "running", "completed", "skipped", "failed"]),
    detail: z.string(),
    elapsed_ms: z.number(),
  })
  .readonly();

export const llmTraceSchema = z
  .object({
    role: z.string(),
    phase: z.string(),
    requested_model: z.string(),
    returned_model: z.string().nullable(),
    input_tokens: z.number(),
    output_tokens: z.number(),
    latency_ms: z.number(),
    prompt_preview: z.string(),
    response_text: z.string(),
  })
  .readonly();

export const pubmedPaperSchema = z
  .object({
    pmid: z.string(),
    title: z.string(),
    journal: z.string(),
    year: z.string(),
    url: z.string(),
    abstract_snippet: z.string(),
    sha256: z.string(),
  })
  .readonly();

export const genePlotPointSchema = z
  .object({
    gene_id: z.string(),
    log2fc: z.number(),
    moderated_t: z.number(),
    p_value: z.number(),
    q_value: z.number(),
    significant: z.boolean(),
  })
  .readonly();

export const resolvedGeneSymbolSchema = z
  .object({
    base_id: z.string(),
    symbol: z.string(),
  })
  .readonly();

export const liveCandidateSchema = z
  .object({
    gene_id: z.string(),
    gene_symbol: z.string().nullable().default(null),
    direction: z.enum(["up", "down"]),
    log2fc: z.number(),
    moderated_t: z.number(),
    p_value: z.number(),
    q_value: z.number(),
    ci_low: z.number(),
    ci_high: z.number(),
    bootstrap_b: z.number().nullable(),
    effect_e: z.number(),
    completeness_r: z.number(),
    penalty_p: z.number(),
    score_s: z.number(),
  })
  .readonly();

export const holdoutGeneSchema = z
  .object({
    gene_id: z.string(),
    discovery_direction: z.enum(["up", "down"]),
    measurable: z.boolean(),
    log2fc: z.number().nullable(),
    moderated_t: z.number().nullable(),
    p_value: z.number().nullable(),
    q_value_bh: z.number().nullable(),
    direction_match: z.boolean().nullable(),
    passes_stat_only: z.boolean(),
    passes_with_flags: z.boolean(),
  })
  .readonly();

export const holdoutSummarySchema = z
  .object({
    status: z.enum(["unrun_no_holdout", "pass", "fail", "inconclusive", "no_candidates"]),
    detail: z.string(),
    n_case: z.number(),
    n_control: z.number(),
    frozen_count: z.number(),
    measurable_count: z.number(),
    replicated_stat_only: z.number(),
    replicated_with_flags: z.number(),
    adequacy_flags: z.array(z.string()).readonly(),
    genes: z.array(holdoutGeneSchema).readonly(),
  })
  .readonly();

export const gseaPathwaySchema = z
  .object({
    pathway_id: z.string(),
    description: z.string(),
    es: z.number(),
    nes: z.number(),
    p_value: z.number(),
    q_value: z.number(),
    overlap_count: z.number(),
  })
  .readonly();

export const verificationSchema = z
  .object({
    passed: z.boolean(),
    cited_pmids: z.array(z.string()).readonly(),
    verified_pmids: z.array(z.string()).readonly(),
    unverified_pmids: z.array(z.string()).readonly(),
    referenced_top_genes: z.array(z.string()).readonly(),
    policy_clean: z.boolean(),
    notes: z.array(z.string()).readonly(),
  })
  .readonly();

export const liveRunViewSchema = z
  .object({
    run_id: z.string(),
    created_at: z.string(),
    updated_at: z.string(),
    status: z.enum(["running", "completed", "blocked", "failed"]),
    language: z.enum(["th", "en"]),
    question: z.string(),
    dataset_audit: datasetAuditSchema,
    model_requested: z.string(),
    models_returned: z.array(z.string()).readonly(),
    provider_mode: z.literal("live"),
    error: z.string().nullable(),
    phases: z.array(phaseEntrySchema).readonly(),
    pubmed_query_used: z.string().nullable(),
    pubmed_queries_tried: z.array(z.string()).readonly().default([]),
    pubmed_error: z.string().nullable(),
    papers: z.array(pubmedPaperSchema).readonly(),
    resolved_gene_symbols: z.array(resolvedGeneSymbolSchema).readonly().default([]),
    biologist_notes: z.string(),
    hypotheses: z.array(z.string()).readonly(),
    covariates_used: z.array(z.string()).readonly(),
    dropped_covariates: z.array(z.string()).readonly(),
    n_genes_tested: z.number(),
    n_significant_genes: z.number(),
    bootstrap_gene_count: z.number(),
    registry_sha256: z.string().nullable(),
    volcano: z.array(genePlotPointSchema).readonly(),
    candidates: z.array(liveCandidateSchema).readonly(),
    gsea_status: z.string(),
    gsea_pathways: z.array(gseaPathwaySchema).readonly(),
    nemesis_concerns: z.array(z.string()).readonly(),
    holdout: holdoutSummarySchema.nullable(),
    report_markdown: z.string(),
    verification: verificationSchema.nullable(),
    total_input_tokens: z.number(),
    total_output_tokens: z.number(),
    llm_traces: z.array(llmTraceSchema).readonly(),
  })
  .readonly();

export const liveRunSummarySchema = z
  .object({
    run_id: z.string(),
    created_at: z.string(),
    status: z.enum(["running", "completed", "blocked", "failed"]),
    question: z.string(),
    dataset_name: z.string(),
    source_kind: z.enum(["upload", "synthetic_demo"]),
    model_requested: z.string(),
    n_significant_genes: z.number(),
    n_candidates: z.number(),
    holdout_status: z.string(),
    total_tokens: z.number(),
  })
  .readonly();

export type LLMStatus = z.infer<typeof llmStatusSchema>;
export type LLMTestResult = z.infer<typeof llmTestSchema>;
export type DatasetAudit = z.infer<typeof datasetAuditSchema>;
export type DatasetSummary = z.infer<typeof datasetSummarySchema>;
export type LiveRunView = z.infer<typeof liveRunViewSchema>;
export type LiveRunSummary = z.infer<typeof liveRunSummarySchema>;
export type GenePlotPoint = z.infer<typeof genePlotPointSchema>;
