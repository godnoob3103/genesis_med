"use client";

import { useState } from "react";
import type { Run } from "../lib/contracts";

export function PlanReview({
  run,
  busy,
  available,
  onAuthorize,
}: {
  readonly run: Run;
  readonly busy: boolean;
  readonly available: boolean;
  readonly onAuthorize: () => void;
}) {
  const [consent, setConsent] = useState(false);
  const plan = run.plan;
  return (
    <section aria-labelledby="plan-heading">
      <h2 id="plan-heading">Review the frozen analysis plan</h2>
      <p>{plan.question}</p>
      <dl className="facts">
        <div>
          <dt>Contrast</dt>
          <dd>
            {plan.contrast.case} versus {plan.contrast.control}
          </dd>
        </div>
        <div>
          <dt>Covariates</dt>
          <dd>{plan.covariates.length === 0 ? "None" : plan.covariates.join(", ")}</dd>
        </div>
        <div>
          <dt>Method version</dt>
          <dd>{plan.method_version}</dd>
        </div>
        <div>
          <dt>False discovery threshold</dt>
          <dd>q ≤ {plan.q_threshold}</dd>
        </div>
        <div>
          <dt>Absolute effect threshold</dt>
          <dd>|log₂ fold change| ≥ {plan.effect_threshold}</dd>
        </div>
        <div>
          <dt>Gene set version</dt>
          <dd>{plan.gene_set_version}</dd>
        </div>
        <div>
          <dt>Plan SHA256</dt>
          <dd className="wrap">{plan.plan_sha256}</dd>
        </div>
        <div>
          <dt>Scope SHA256</dt>
          <dd className="wrap">{plan.scope_id ?? "Not supplied by this source"}</dd>
        </div>
        <div>
          <dt>Candidate selection</dt>
          <dd>
            At most ten, ordered by S, q, absolute effect, then gene identifier. Frozen registry is
            inspected before replication.
          </dd>
        </div>
        <div>
          <dt>Authorization version</dt>
          <dd>{run.state.version}</dd>
        </div>
      </dl>
      <details>
        <summary>Exact frozen plan</summary>
        <pre>{JSON.stringify(plan, null, 2)}</pre>
      </details>
      {available && (
        <div className="consent">
          <p>
            This authorizes one calculation in this allocation. Leaving the page disconnects the
            client; it does not cancel the server calculation.
          </p>
          <label className="check">
            <input
              type="checkbox"
              checked={consent}
              disabled={busy}
              onChange={(event) => setConsent(event.target.checked)}
            />
            I authorize this frozen plan
          </label>
          <button className="primary" disabled={!consent || busy} onClick={onAuthorize}>
            {busy ? "Calculation requested" : "Authorize calculation"}
            <span aria-hidden="true">→</span>
          </button>
        </div>
      )}
    </section>
  );
}
