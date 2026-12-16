"use client";

import type { Evidence, Remote, Run } from "../lib/contracts";
import { assertNever, evidenceSchema, resultsSchema, runPath, runSchema } from "../lib/contracts";
import { useResource } from "../lib/use-resource";
import { EvidenceGraph } from "./evidence-graph";
import { ReleasePanel } from "./release-panel";
import { Results } from "./results";

function sameSource(value: Run, source: Run): boolean {
  return (
    value.run_id === source.run_id &&
    value.namespace === source.namespace &&
    value.plan.plan_sha256 === source.plan.plan_sha256 &&
    value.state.version === source.state.version
  );
}

function Publication({
  run,
  evidence,
  eventHash,
}: {
  readonly run: Run;
  readonly evidence: Remote<Evidence>;
  readonly eventHash: string | null;
}) {
  const results = useResource(runPath(run.run_id, "results"), resultsSchema);
  const publication = useResource(runPath(run.run_id, "release"), runSchema);
  function refresh(): void {
    results.refresh();
    publication.refresh();
  }
  const sourceMatches = results.remote.kind !== "ready" || sameSource(results.remote.value, run);
  const releaseMatches =
    publication.remote.kind !== "ready" || sameSource(publication.remote.value, run);
  return (
    <>
      {(() => {
        switch (results.remote.kind) {
          case "pending":
            return (
              <section>
                <h2>Research results</h2>
                <p>
                  <output>Reading released scientific artifacts…</output>
                </p>
              </section>
            );
          case "error":
            return (
              <section>
                <h2>Research results</h2>
                <p className="notice" role="alert">
                  Results unavailable: {results.remote.error.code}. Execution completion does not
                  establish publication approval.
                </p>
                <button onClick={refresh}>Retry result and release reads</button>
              </section>
            );
          case "ready":
            return sourceMatches ? (
              <Results results={results.remote.value} />
            ) : (
              <p className="notice" role="alert">
                Results do not match this run, plan and durable version. Scientific values are
                withheld.
              </p>
            );
          default:
            return assertNever(results.remote);
        }
      })()}
      {(() => {
        switch (publication.remote.kind) {
          case "pending":
            return (
              <p className="notice">
                <output>Reading the persisted release decision…</output>
              </p>
            );
          case "error":
            return (
              <section>
                <h2>Reproducibility and release</h2>
                <p className="notice" role="alert">
                  Release unknown: {publication.remote.error.code}
                </p>
                <button onClick={refresh}>Retry result and release reads</button>
              </section>
            );
          case "ready": {
            const release = publication.remote.value.release;
            if (!releaseMatches || release === null || release.decision.run_id !== run.run_id)
              return (
                <p className="notice" role="alert">
                  The release response does not contain a decision bound to this run and durable
                  version.
                </p>
              );
            return (
              <ReleasePanel
                id={run.run_id}
                release={release}
                hashes={[
                  {
                    source: "Durable run state",
                    hash: run.release?.decision.release_sha256 ?? null,
                  },
                  {
                    source: "Results",
                    hash:
                      sourceMatches && results.remote.kind === "ready"
                        ? (results.remote.value.release?.decision.release_sha256 ?? null)
                        : null,
                  },
                  {
                    source: "Evidence",
                    hash:
                      evidence.kind === "ready" && sameSource(evidence.value, run)
                        ? (evidence.value.release?.decision.release_sha256 ?? null)
                        : null,
                  },
                  { source: "Release event", hash: eventHash },
                ]}
              />
            );
          }
          default:
            return assertNever(publication.remote);
        }
      })()}
    </>
  );
}

export function RunArtifacts({
  run,
  eventHash,
}: {
  readonly run: Run;
  readonly eventHash: string | null;
}) {
  const evidence = useResource(runPath(run.run_id, "evidence"), evidenceSchema);
  return (
    <>
      {(run.state.status === "completed" || run.release !== null) && (
        <Publication run={run} evidence={evidence.remote} eventHash={eventHash} />
      )}
      {(() => {
        switch (evidence.remote.kind) {
          case "pending":
            return (
              <section>
                <h2>Evidence graph</h2>
                <p>
                  <output>Reading committed evidence…</output>
                </p>
              </section>
            );
          case "error":
            return (
              <section>
                <h2>Evidence graph</h2>
                <p className="notice" role="alert">
                  Evidence unknown: {evidence.remote.error.code}
                </p>
                <button onClick={evidence.refresh}>Retry evidence read</button>
              </section>
            );
          case "ready":
            return sameSource(evidence.remote.value, run) ? (
              <EvidenceGraph evidence={evidence.remote.value} />
            ) : (
              <p className="notice" role="alert">
                Evidence does not match this run, plan and durable version. Reconnect to the current
                state.
              </p>
            );
          default:
            return assertNever(evidence.remote);
        }
      })()}
    </>
  );
}
