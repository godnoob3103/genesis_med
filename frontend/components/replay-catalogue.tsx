"use client";

import type { Run } from "../lib/contracts";
import { assertNever, replaysSchema } from "../lib/contracts";
import { useResource } from "../lib/use-resource";

export function ReplayCatalogue({ onSelect }: { readonly onSelect: (run: Run) => void }) {
  const { remote: catalogue, refresh } = useResource("/api/replays", replaysSchema);

  let content;
  switch (catalogue.kind) {
    case "pending":
      content = (
        <p>
          <output>Reading released synthetic evidence…</output>
        </p>
      );
      break;
    case "error":
      content = (
        <div className="notice">
          <div role="alert">
            <strong>Replay catalogue unavailable</strong>
            <p>{catalogue.error.code}</p>
            <p>The current catalogue is unknown.</p>
          </div>
          <button onClick={refresh}>Retry replay catalogue</button>
        </div>
      );
      break;
    case "ready":
      content =
        catalogue.value.replays.length === 0 ? (
          <p>No released runs yet.</p>
        ) : (
          <ul className="replay-list">
            {catalogue.value.replays.map((run) => (
              <li key={run.run_id}>
                <div>
                  <h2>{run.plan.question}</h2>
                  <p className="small muted wrap">{run.run_id}</p>
                  <p>
                    REPLAY · {run.cohort_id} · Arm {run.arm} · {run.provider_mode} provider
                  </p>
                  <p>
                    Execution: {run.state.status}. Release:{" "}
                    {run.release === null
                      ? "pending"
                      : run.release.decision.allowed
                        ? "allowed"
                        : "denied"}
                    .
                  </p>
                </div>
                <button onClick={() => onSelect(run)}>Open recorded evidence</button>
              </li>
            ))}
          </ul>
        );
      break;
    default:
      return assertNever(catalogue);
  }
  return (
    <section aria-labelledby="replay-heading">
      <h1 id="replay-heading">Recorded synthetic evidence</h1>
      <p className="intro muted">
        REPLAY reads immutable results. It creates no run and performs no new calculation.
      </p>
      {content}
    </section>
  );
}
