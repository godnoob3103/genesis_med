import type { Results as ResearchResults } from "../lib/contracts";
import { assertNever } from "../lib/contracts";
import {
  artifact,
  number,
  pathwaysSchema,
  replicationSchema,
  statisticsSchema,
} from "../lib/science";
import type { Artifact, Replication } from "../lib/science";
import { Volcano } from "./volcano";

function outcome(verdict: Replication["verdict"]): string {
  switch (verdict) {
    case "pass":
      return "Replication pass";
    case "fail":
      return "Replication fail";
    case "inconclusive":
      return "Replication inconclusive";
    case "no_candidates":
      return "No candidates";
    default:
      return assertNever(verdict);
  }
}

function ReplicationSummary({ result }: { readonly result: Artifact<Replication> }) {
  switch (result.kind) {
    case "missing":
      return (
        <p className="notice">
          Scientific classification unavailable: {result.reason} Discovery results do not establish
          replication.
        </p>
      );
    case "invalid":
      return (
        <p className="notice" role="alert">
          Scientific classification unknown: {result.reason}
        </p>
      );
    case "ready": {
      const value = result.value;
      return (
        <>
          <p className="scientific-outcome">
            <strong>{outcome(value.verdict)}</strong>
          </p>
          <p>
            Recorded reason: <span data-testid="scientific-reason">{value.reason}</span>
          </p>
          <dl className="facts">
            <div>
              <dt>Frozen / measurable genes</dt>
              <dd>
                {value.frozen_count} / {value.measurable_count}
              </dd>
            </div>
            <div>
              <dt>Significance/direction evaluated</dt>
              <dd>{value.evaluated ? "Yes" : "No"}</dd>
            </div>
            <div>
              <dt>Holdout opened, as recorded</dt>
              <dd>{value.holdout_opened ? "Yes" : "No"}</dd>
            </div>
            <div>
              <dt>Protected hashes verified, as recorded</dt>
              <dd>{value.protected_hashes_verified ? "Yes" : "No"}</dd>
            </div>
          </dl>
          {value.adequacy === null ? (
            <p>Adequacy was not evaluated.</p>
          ) : (
            <dl className="facts">
              <div>
                <dt>Cases / controls</dt>
                <dd>
                  {value.adequacy.n_case} / {value.adequacy.n_control}
                </dd>
              </div>
              <div>
                <dt>Measurable fraction / platform overlap</dt>
                <dd>
                  {number(value.adequacy.measurable_fraction)} /{" "}
                  {number(value.adequacy.platform_overlap)}
                </dd>
              </div>
              <div>
                <dt>Adequacy flags</dt>
                <dd>{value.adequacy.flags.join(", ") || "None recorded"}</dd>
              </div>
            </dl>
          )}
          <details>
            <summary>Replication reasons and provenance</summary>
            <pre>{JSON.stringify(value, null, 2)}</pre>
          </details>
        </>
      );
    }
    default:
      return assertNever(result);
  }
}

export function Results({ results }: { readonly results: ResearchResults }) {
  const statistics = artifact(results, "statistics", statisticsSchema);
  const pathways = artifact(results, "pathways", pathwaysSchema);
  const parsedReplication = artifact(results, "REPLICATE", replicationSchema);
  const registry = results.state.registry;
  const boundaries = [
    ...new Set(
      results.outputs.flatMap((output) =>
        output.values.flatMap((entry) =>
          entry.field === "component_boundary" && typeof entry.value === "string"
            ? [entry.value]
            : [],
        ),
      ),
    ),
  ];
  const replication: Artifact<Replication> =
    parsedReplication.kind === "ready" &&
    (registry === null ||
      parsedReplication.value.scope_id !== registry.scope_id ||
      parsedReplication.value.registry_sha256 !== registry.registry_sha256)
      ? { kind: "invalid", reason: "Replication does not match the frozen registry." }
      : parsedReplication;
  return (
    <>
      {boundaries.map((boundary) => (
        <p className="notice" key={boundary}>
          {boundary}
        </p>
      ))}
      <section aria-labelledby="science-heading">
        <h2 id="science-heading">Scientific outcome</h2>
        <ReplicationSummary result={replication} />
        <p className="small muted">
          Workflow completion and publication approval are reported separately from this scientific
          outcome.
        </p>
      </section>
      {statistics.kind === "ready" ? (
        <Volcano statistics={statistics.value} />
      ) : (
        <section>
          <h2>Discovery volcano</h2>
          <p className="notice" role={statistics.kind === "invalid" ? "alert" : undefined}>
            {statistics.reason}
          </p>
        </section>
      )}
      <section aria-labelledby="candidates-heading">
        <h2 id="candidates-heading">Frozen candidates</h2>
        {registry === null ? (
          <p>The service did not publish a candidate registry.</p>
        ) : (
          <>
            <p>
              {registry.candidates.length} candidates · {registry.locked ? "Locked" : "Not locked"}.
              Discovery scores are kept separate from replication measurements.
            </p>
            {registry.candidates.length === 0 ? (
              <p>The frozen family is empty. No candidate values are imputed.</p>
            ) : (
              <div
                className="table-scroll"
                role="region"
                aria-label="Candidate scores and replication"
                tabIndex={0}
              >
                <table>
                  <caption>
                    S: signed score; E: effect; B: bootstrap stability; R: risk penalty; P:
                    completeness. Exact discovery values and reported replication outcomes.
                  </caption>
                  <thead>
                    <tr>
                      <th scope="col">Gene / discovery</th>
                      <th scope="col">S / E / B / R / P</th>
                      <th scope="col">log2FC / confidence interval</th>
                      <th scope="col">Discovery p / q</th>
                      <th scope="col">Replication</th>
                    </tr>
                  </thead>
                  <tbody>
                    {registry.candidates.map((candidate) => {
                      const replicated =
                        replication.kind === "ready"
                          ? replication.value.genes.find(
                              (gene) => gene.gene_id === candidate.gene_id,
                            )
                          : undefined;
                      return (
                        <tr key={candidate.gene_id}>
                          <th scope="row">
                            {candidate.gene_id}
                            <br />
                            <span className="small muted">
                              Discovery selected · {candidate.direction}
                            </span>
                          </th>
                          <td>
                            {[candidate.s, candidate.e, candidate.b, candidate.r, candidate.p]
                              .map(number)
                              .join(" / ")}
                          </td>
                          <td>
                            {number(candidate.log2fc)}
                            <br />[{number(candidate.ci_low)}, {number(candidate.ci_high)}]
                          </td>
                          <td>
                            {number(candidate.p_value)} / {number(candidate.q_value)}
                          </td>
                          <td>
                            {replicated === undefined ? (
                              "Not published for this gene"
                            ) : (
                              <>
                                {replicated.missing_reason ??
                                  (replicated.passes === null
                                    ? "Not evaluated"
                                    : replicated.passes
                                      ? "Pass"
                                      : "Fail")}
                                <br />
                                log2FC: {number(replicated.beta)}
                                <br />p / q: {number(replicated.p_value)} /{" "}
                                {number(replicated.q_value)}
                                <br />
                                Direction:{" "}
                                {replicated.direction_match === null
                                  ? "Not evaluated"
                                  : replicated.direction_match
                                    ? "Matches"
                                    : "Differs"}
                              </>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
            <details>
              <summary>Frozen registry SHA256 and exact data</summary>
              <p className="wrap">{registry.registry_sha256}</p>
              <pre>{JSON.stringify(registry, null, 2)}</pre>
            </details>
          </>
        )}
      </section>
      <section aria-labelledby="pathways-heading">
        <h2 id="pathways-heading">GSEA pathways</h2>
        {pathways.kind !== "ready" ? (
          <p className="notice" role={pathways.kind === "invalid" ? "alert" : undefined}>
            {pathways.reason}
          </p>
        ) : (
          <>
            <p>
              {pathways.value.permutations} gene-label permutations · BH family{" "}
              {pathways.value.family_size} · {pathways.value.pathways.length} estimable pathways.
            </p>
            <p className="small wrap">Gene-set SHA256: {pathways.value.gmt_sha256}</p>
            <div className="table-scroll" role="region" aria-label="GSEA enrichment" tabIndex={0}>
              <table>
                <caption>
                  Pathway enrichment on discovery statistics; no replication conclusion is inferred.
                </caption>
                <thead>
                  <tr>
                    <th scope="col">Pathway</th>
                    <th scope="col">ES / NES</th>
                    <th scope="col">p / BH q</th>
                    <th scope="col">Leading edge / missing genes</th>
                  </tr>
                </thead>
                <tbody>
                  {pathways.value.pathways.map((pathway) => (
                    <tr key={pathway.pathway_id}>
                      <th scope="row" className="wrap">
                        {pathway.pathway_id}
                      </th>
                      <td>
                        {number(pathway.es)} / {number(pathway.nes)}
                      </td>
                      <td>
                        {number(pathway.p_value)} / {number(pathway.q_value)}
                      </td>
                      <td>
                        {pathway.leading_edge.join(", ") || "None"}
                        <br />
                        Missing: {pathway.missing_genes.join(", ") || "None"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {pathways.value.pathways.length === 0 && (
              <p>No estimable pathways were returned. Skipped pathways retain their reasons.</p>
            )}
            <details>
              <summary>Skipped pathways and exact enrichment data</summary>
              <ul>
                {pathways.value.skipped.map((pathway) => (
                  <li key={pathway.pathway_id}>
                    {pathway.pathway_id}: {pathway.reason}; missing:{" "}
                    {pathway.missing_genes.join(", ") || "None"}
                  </li>
                ))}
              </ul>
              <pre>{JSON.stringify(pathways.value, null, 2)}</pre>
            </details>
          </>
        )}
      </section>
      <section>
        <h2>Recorded computation</h2>
        <div className="table-scroll" role="region" aria-label="Tool provenance" tabIndex={0}>
          <table>
            <caption>
              Actual provider and model values from persisted tool records. A provider version is
              not included in this API's tool provenance.
            </caption>
            <thead>
              <tr>
                <th scope="col">Tool / phase</th>
                <th scope="col">Provider / model</th>
                <th scope="col">Exit / tokens / seconds</th>
              </tr>
            </thead>
            <tbody>
              {results.tools.map((tool) => (
                <tr key={tool.tool_run_id}>
                  <th scope="row" className="wrap">
                    {tool.tool_name}
                    <br />
                    {tool.phase}
                  </th>
                  <td>
                    {tool.provider ?? "Not recorded"} / {tool.model ?? "No model recorded"}
                  </td>
                  <td>
                    {tool.exit_code} / {tool.input_tokens + tool.output_tokens} /{" "}
                    {number(tool.elapsed_seconds)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <details>
          <summary>Exact published outputs and provenance</summary>
          <pre>{JSON.stringify({ tools: results.tools, outputs: results.outputs }, null, 2)}</pre>
        </details>
      </section>
    </>
  );
}
