import { z } from "zod";

export const phases = [
  "01 AUTHORIZE",
  "02 RETRIEVE",
  "03 AUDIT DATA",
  "04 PLAN",
  "05 DISCOVER",
  "06 CHALLENGE",
  "07 LOCK",
  "08 REPLICATE",
  "09 REPORT",
] as const;
export const digest = z
  .string()
  .regex(/^[a-f0-9]{64}$/)
  .brand<"SHA256">();
export const runId = z
  .string()
  .max(256)
  .regex(/^[A-Za-z0-9_-]+(?:\/[A-Za-z0-9_-]+)*$/)
  .brand<"RunId">();
const scalar = z.union([z.string(), z.number(), z.boolean()]);
const probability = z.number().min(0).max(1);
const reference = z.object({ path: z.string(), sha256: digest }).readonly();
const provenance = z
  .object({
    source: z.enum(["pubmed", "doi", "geo", "synthetic", "tool"]),
    identifier: z.string(),
    retrieved_at: z.string(),
    url: z.string().nullable(),
    resource_sha256: digest.nullable(),
  })
  .readonly();
export const planSchema = z
  .strictObject({
    scope_id: digest.nullable(),
    question: z.string(),
    contrast: z.object({ case: z.string(), control: z.string() }).readonly(),
    covariates: z.array(z.string()).readonly(),
    method_version: z.string(),
    q_threshold: probability,
    effect_threshold: z.number().nonnegative(),
    gene_set_version: z.string(),
    plan_sha256: digest,
  })
  .readonly();
export const candidateSchema = z
  .object({
    gene_id: z.string(),
    s: z.number().min(-1).max(1),
    e: probability,
    b: probability,
    r: probability,
    p: probability,
    direction: z.enum(["up", "down"]),
    log2fc: z.number(),
    moderated_t: z.number(),
    p_value: probability,
    q_value: probability,
    ci_low: z.number(),
    ci_high: z.number(),
  })
  .readonly();
export const registrySchema = z
  .object({
    scope_id: digest,
    plan_sha256: digest,
    candidates: z.array(candidateSchema).max(10).readonly(),
    locked: z.boolean(),
    registry_sha256: digest,
  })
  .readonly();
export const stateSchema = z
  .object({
    run_id: runId,
    phase: z.enum(phases),
    status: z.enum(["active", "waiting", "rejected", "halted", "failed", "cancelled", "completed"]),
    version: z.number().int().nonnegative(),
    registry: registrySchema.nullable(),
    reason: z.string().nullable(),
  })
  .readonly();
const reasonSchema = z
  .object({
    code: z.string(),
    message: z.string(),
    artifact_field: z.string().nullable(),
    expected: scalar.nullable(),
    observed: scalar.nullable(),
  })
  .readonly();
export const releaseSchema = z
  .object({
    decision: z
      .object({
        run_id: runId,
        allowed: z.boolean(),
        release_sha256: digest,
        checks: z
          .array(
            z
              .object({
                claim_id: z.string(),
                accepted: z.boolean(),
                evidence_ids: z.array(z.string()).readonly(),
                reasons: z.array(reasonSchema).readonly(),
                check_sha256: digest,
              })
              .readonly(),
          )
          .readonly(),
        reasons: z.array(reasonSchema).readonly(),
      })
      .readonly(),
    policy_sha256: digest,
    snapshot_sha256: digest,
  })
  .readonly();
export const runSchema = z
  .object({
    run_id: runId,
    namespace: z.string(),
    mode: z.enum(["LIVE", "PERSISTED", "REPLAY"]),
    cohort_id: z.enum(["dev-01", "dev-02", "dev-03"]),
    arm: z.enum(["A", "B", "C", "D"]),
    provider_mode: z.enum(["scripted", "live"]),
    state: stateSchema,
    completed_phases: z.array(z.enum(phases)).readonly(),
    plan: planSchema,
    release: releaseSchema.nullable(),
  })
  .readonly();
export const toolSchema = z
  .object({
    tool_run_id: z.string(),
    tool_name: z.string(),
    phase: z.enum(phases),
    output: reference,
    code: reference,
    log: reference,
    resources: z.array(reference).readonly(),
    input_tokens: z.number().nonnegative(),
    output_tokens: z.number().nonnegative(),
    elapsed_seconds: z.number().nonnegative(),
    exit_code: z.number().int(),
    status: z.enum(["success", "failed"]),
    provider: z.string().nullable(),
    model: z.string().nullable(),
  })
  .readonly();
const claimSchema = z
  .object({
    claim_id: z.string(),
    template_id: z.string(),
    gene_ids: z.array(z.string()).readonly(),
    claim_sha256: digest,
    slots: z
      .array(
        z
          .object({
            name: z.string(),
            value: scalar,
            evidence_id: z.string(),
            artifact_field: z.string(),
          })
          .readonly(),
      )
      .readonly(),
  })
  .readonly();
export const resultsSchema = runSchema
  .unwrap()
  .extend({
    tools: z.array(toolSchema).readonly(),
    outputs: z
      .array(
        z
          .object({
            values: z.array(z.object({ field: z.string(), value: scalar }).readonly()).readonly(),
            genes: z.array(z.string()).readonly(),
            citations: z.array(provenance).readonly(),
          })
          .readonly(),
      )
      .readonly(),
    claims: z.array(claimSchema).readonly(),
  })
  .readonly();
export const evidenceSchema = runSchema
  .unwrap()
  .extend({
    tools: z.array(toolSchema).readonly(),
    claims: z.array(claimSchema).readonly(),
    evidence: z
      .array(
        z
          .object({
            evidence_id: z.string(),
            tool_run_id: z.string(),
            provenance,
            content: z.string(),
            verified: z.boolean(),
            flags: z.array(z.string()).readonly(),
            evidence_sha256: digest,
          })
          .readonly(),
      )
      .readonly(),
    edges: z
      .array(
        z
          .object({ from: z.string(), to: z.string(), kind: z.enum(["produced", "grounds"]) })
          .readonly(),
      )
      .readonly(),
  })
  .readonly();
export const replaysSchema = z
  .object({ mode: z.literal("REPLAY"), replays: z.array(runSchema).readonly() })
  .readonly();
export const runRequestSchema = z
  .strictObject({
    question: z.string().min(1).max(2000).regex(/\S/),
    cohort_id: z.enum(["dev-01", "dev-02", "dev-03"]),
    arm: z.enum(["A", "B", "C", "D"]),
    provider_mode: z.enum(["scripted", "live"]),
  })
  .readonly();
export type Run = z.infer<typeof runSchema>;
export type RunId = z.infer<typeof runId>;
export type Candidate = z.infer<typeof candidateSchema>;
export type Results = z.infer<typeof resultsSchema>;
export type Evidence = z.infer<typeof evidenceSchema>;
export type Release = z.infer<typeof releaseSchema>;
export type RunRequest = z.infer<typeof runRequestSchema>;
export type Remote<T> =
  | { readonly kind: "pending" }
  | { readonly kind: "ready"; readonly value: T }
  | { readonly kind: "error"; readonly error: RequestFault };

export class RequestFault extends Error {
  constructor(
    readonly code: string,
    readonly status: number = 0,
  ) {
    super(code);
    this.name = "RequestFault";
  }
}

export function assertNever(value: never): never {
  throw new TypeError(`Unrecognized state: ${String(value)}`);
}
export function runPath(id: RunId, resource: string): string {
  return `/api/runs/${id.split("/").map(encodeURIComponent).join("/")}/${resource}`;
}
