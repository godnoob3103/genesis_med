import { z } from "zod";
import type { Results } from "./contracts";
import { digest } from "./contracts";

const probability = z.number().min(0).max(1);
export const statisticsSchema = z
  .object({
    protocol_version: z.literal("stat.v1"),
    plan_sha256: digest,
    genes: z
      .array(
        z
          .object({
            gene_id: z.string(),
            beta: z.number(),
            moderated_t: z.number(),
            p_value: probability,
            q_value: probability,
            ci_low: z.number(),
            ci_high: z.number(),
          })
          .readonly(),
      )
      .readonly(),
    family_size: z.number().int().nonnegative(),
    exclusions: z
      .array(z.object({ gene_id: z.string(), reason: z.string() }).readonly())
      .readonly(),
    dropped_covariates: z.array(z.string()).readonly(),
  })
  .readonly();
export const pathwaysSchema = z
  .object({
    method_version: z.literal("gsea.v1"),
    plan_sha256: digest,
    gmt_sha256: digest,
    permutations: z.literal(1000),
    family_size: z.number().int().nonnegative(),
    pathways: z
      .array(
        z
          .object({
            pathway_id: z.string(),
            description: z.string(),
            es: z.number(),
            nes: z.number(),
            p_value: probability,
            q_value: probability,
            leading_edge: z.array(z.string()).readonly(),
            matched_genes: z.array(z.string()).readonly(),
            missing_genes: z.array(z.string()).readonly(),
          })
          .readonly(),
      )
      .readonly(),
    skipped: z
      .array(
        z
          .object({
            pathway_id: z.string(),
            reason: z.string(),
            matched_genes: z.array(z.string()).readonly(),
            missing_genes: z.array(z.string()).readonly(),
          })
          .readonly(),
      )
      .readonly(),
  })
  .readonly();
export const replicationSchema = z
  .object({
    protocol_version: z.literal("holdout.v1.1"),
    scope_id: digest,
    plan_sha256: digest,
    registry_sha256: digest,
    verdict: z.enum(["pass", "fail", "inconclusive", "no_candidates"]),
    reason: z.string(),
    frozen_count: z.number().int().nonnegative(),
    measurable_count: z.number().int().nonnegative(),
    evaluated: z.boolean(),
    holdout_opened: z.boolean(),
    protected_hashes_verified: z.boolean(),
    adequacy: z
      .object({
        n_case: z.number().int().nonnegative(),
        n_control: z.number().int().nonnegative(),
        measurable_fraction: probability,
        platform_overlap: probability,
        flags: z.array(z.string()).readonly(),
      })
      .readonly()
      .nullable(),
    genes: z
      .array(
        z
          .object({
            gene_id: z.string(),
            missing_reason: z.string().nullable(),
            beta: z.number().nullable(),
            p_value: probability.nullable(),
            q_value: probability.nullable(),
            direction_match: z.boolean().nullable(),
            passes: z.boolean().nullable(),
          })
          .readonly(),
      )
      .readonly(),
    sample_exclusions: z
      .array(z.object({ sample_id: z.string(), reason: z.string() }).readonly())
      .readonly(),
    dropped_covariates: z.array(z.string()).readonly(),
    result_sha256: digest,
  })
  .readonly();
export type Statistics = z.infer<typeof statisticsSchema>;
export type Replication = z.infer<typeof replicationSchema>;
export type Artifact<T> =
  | { readonly kind: "ready"; readonly value: T }
  | { readonly kind: "missing"; readonly reason: string }
  | { readonly kind: "invalid"; readonly reason: string };

export function artifact<T>(results: Results, name: string, schema: z.ZodType<T>): Artifact<T> {
  const index = results.tools.findIndex((tool) => tool.tool_name === name);
  if (index === -1) return { kind: "missing", reason: `The service did not publish ${name}.` };
  const tool = results.tools[index];
  if (tool?.status !== "success")
    return { kind: "invalid", reason: `${name} did not complete successfully.` };
  const encoded = results.outputs[index]?.values.find((entry) => entry.field === "payload")?.value;
  if (typeof encoded !== "string")
    return { kind: "missing", reason: `${name} has no typed payload in this source.` };
  try {
    const body: unknown = JSON.parse(encoded);
    const parsed = schema.safeParse(body);
    if (!parsed.success)
      return {
        kind: "invalid",
        reason: `${name} does not match its published scientific contract.`,
      };
    const binding = z.object({ plan_sha256: digest }).safeParse(body);
    if (!binding.success || binding.data.plan_sha256 !== results.plan.plan_sha256) {
      return { kind: "invalid", reason: `${name} does not match the frozen plan.` };
    }
    return { kind: "ready", value: parsed.data };
  } catch (error) {
    if (error instanceof SyntaxError)
      return { kind: "invalid", reason: `${name} contains invalid JSON.` };
    throw error;
  }
}

export function number(value: number | null): string {
  return value === null ? "Not evaluated" : String(value);
}
