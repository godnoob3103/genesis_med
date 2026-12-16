"use client";

import { useRef, useState } from "react";
import type { Run } from "../lib/contracts";
import { runRequestSchema, runSchema } from "../lib/contracts";
import { request } from "../lib/http";

export function ResearchForm({
  onCreated,
  onBusy,
}: {
  readonly onCreated: (run: Run) => void;
  readonly onBusy: (busy: boolean) => void;
}) {
  const [question, setQuestion] = useState("");
  const [cohort, setCohort] = useState("dev-01");
  const [arm, setArm] = useState("C");
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [uncertain, setUncertain] = useState(false);
  const submitting = useRef(false);
  const parsed = runRequestSchema.safeParse({
    question,
    cohort_id: cohort,
    arm,
    provider_mode: "scripted",
  });

  async function create(): Promise<void> {
    if (submitting.current || uncertain || !acknowledged || !parsed.success) return;
    submitting.current = true;
    setBusy(true);
    onBusy(true);
    setError(null);
    try {
      const result = await request("/api/runs", runSchema, {
        method: "POST",
        json: parsed.data,
        signal: AbortSignal.timeout(20_000),
      });
      if (result.ok) {
        onCreated(result.value);
        return;
      }
      setError(result.error.code);
      if (
        result.error.status === 0 ||
        (result.error.status >= 500 &&
          result.error.code !== "backend-not-configured" &&
          result.error.code !== "executor-unavailable" &&
          !result.error.code.includes("exhausted") &&
          !result.error.code.includes("allocation-unavailable"))
      ) {
        setUncertain(true);
      }
    } finally {
      submitting.current = false;
      setBusy(false);
      onBusy(false);
    }
  }

  return (
    <section aria-labelledby="research-heading">
      <h1 id="research-heading">Start with a research question</h1>
      <p className="intro muted">
        Compare approved synthetic discovery groups. Review the frozen analysis plan before
        authorizing any calculation.
      </p>
      <form
        className="research-form"
        onSubmit={(event) => {
          event.preventDefault();
          void create();
        }}
      >
        <div className="field">
          <label htmlFor="question">Research question</label>
          <textarea
            id="question"
            rows={4}
            maxLength={2000}
            required
            value={question}
            disabled={busy || uncertain}
            onChange={(event) => setQuestion(event.target.value)}
            aria-describedby="question-help"
          />
          <span id="question-help" className="small muted">
            Synthetic asthma versus control; no patient information. {question.length}/2000
            characters.
          </span>
        </div>
        <div className="field-pair">
          <div className="field">
            <label htmlFor="cohort">Approved synthetic cohort</label>
            <select
              id="cohort"
              value={cohort}
              disabled={busy || uncertain}
              onChange={(event) => setCohort(event.target.value)}
            >
              <option value="dev-01">dev-01</option>
              <option value="dev-02">dev-02</option>
              <option value="dev-03">dev-03</option>
            </select>
            <span className="small muted">Availability is checked by the research service.</span>
          </div>
          <div className="field">
            <label htmlFor="arm">Research arm</label>
            <select
              id="arm"
              value={arm}
              disabled={busy || uncertain}
              onChange={(event) => setArm(event.target.value)}
            >
              <option value="A">A</option>
              <option value="B">B</option>
              <option value="C">C</option>
              <option value="D">D</option>
            </select>
            <span className="small muted">Only configured, unused allocations can run.</span>
          </div>
        </div>
        <p className="small muted">
          Requested provider: scripted. LIVE starts new local computation with disclosed scripted
          inputs; it does not imply an external model call.
        </p>
        <label className="check">
          <input
            type="checkbox"
            checked={acknowledged}
            disabled={busy || uncertain}
            onChange={(event) => setAcknowledged(event.target.checked)}
          />
          I understand this uses synthetic data only
        </label>
        {error !== null && (
          <div className="notice" role="alert">
            <strong>Request refused or interrupted</strong>
            <p>{error}</p>
            <p>
              {uncertain
                ? "The creation outcome is unknown. Do not resubmit this allocation. Inspect persisted evidence or contact the service operator for its run identifier."
                : "The calculation has not been authorized. Check service configuration or choose an available allocation before retrying."}
            </p>
          </div>
        )}
        <button
          className="primary"
          type="submit"
          disabled={busy || uncertain || !acknowledged || !parsed.success}
        >
          {busy ? "Reviewing request" : "Review frozen plan"}
          <span aria-hidden="true">→</span>
        </button>
      </form>
    </section>
  );
}
