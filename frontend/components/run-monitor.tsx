"use client";

import { useRef, useState } from "react";
import type { Run, RunId } from "../lib/contracts";
import { assertNever, phases, runPath, runSchema } from "../lib/contracts";
import { request } from "../lib/http";
import { useRun } from "../lib/use-run";
import { PlanReview } from "./plan-review";
import { RunArtifacts } from "./run-artifacts";

function statusText(status: Run["state"]["status"]): string {
  switch (status) {
    case "active":
      return "Calculation in progress";
    case "waiting":
      return "Waiting for human authorization";
    case "rejected":
      return "Execution rejected";
    case "halted":
      return "Execution halted";
    case "failed":
      return "Execution failed";
    case "cancelled":
      return "Execution cancelled by the service";
    case "completed":
      return "Execution completed";
    default:
      return assertNever(status);
  }
}

export function RunMonitor({
  id,
  mode,
  initial,
}: {
  readonly id: RunId;
  readonly mode: Run["mode"];
  readonly initial: Run | null;
}) {
  const [authorizing, setAuthorizing] = useState(false);
  const [writeFault, setWriteFault] = useState<string | null>(null);
  const [attempted, setAttempted] = useState(false);
  const writing = useRef(false);
  const monitor = useRun(id, initial, authorizing);
  const run = monitor.remote.kind === "ready" ? monitor.remote.value : monitor.last;

  async function authorize(): Promise<void> {
    if (writing.current || attempted || mode === "REPLAY" || monitor.remote.kind !== "ready")
      return;
    const current = monitor.remote.value;
    if (current.state.status !== "waiting" || current.state.phase !== "01 AUTHORIZE") return;
    writing.current = true;
    setAttempted(true);
    setAuthorizing(true);
    setWriteFault(null);
    const result = await request(runPath(id, "authorize"), runSchema, {
      method: "POST",
      json: { expected_version: current.state.version },
      signal: AbortSignal.timeout(95_000),
      timeout: 95_000,
    });
    writing.current = false;
    setAuthorizing(false);
    if (!result.ok) setWriteFault(result.error.code);
    monitor.refresh();
  }

  return (
    <article>
      <div className="run-title">
        <h1>{run?.plan.question ?? "Read persisted research"}</h1>
        <span className="state-tag">{mode}</span>
      </div>
      <p className="small muted wrap">Source run: {id}</p>
      {mode === "REPLAY" && (
        <p className="intro">Recorded evidence. No new run, authorization or computation.</p>
      )}
      {mode === "PERSISTED" && (
        <p className="intro">
          Persisted result or progress. Reading this page does not calculate again.
        </p>
      )}
      {monitor.remote.kind === "pending" && (
        <p className="notice">
          <output>Reading durable run state…</output>
        </p>
      )}
      {monitor.remote.kind === "error" && (
        <div className="notice" role="alert">
          <strong>Current state unknown</strong>
          <p>{monitor.remote.error.code}</p>
          <p>
            Any state below is the last successful read. It does not establish current progress or
            approval.
          </p>
        </div>
      )}
      {writeFault !== null && (
        <div className="notice" role="alert">
          <strong>Calculation request did not return success</strong>
          <p>{writeFault}</p>
          <p>
            Inspect the durable state below. This request will not be submitted again automatically.
          </p>
        </div>
      )}
      <div className="monitor-actions">
        <button onClick={monitor.refresh}>Reconnect to durable state</button>
        <span className="small muted">
          {monitor.paused
            ? "Automatic monitoring paused at its deadline."
            : "Bounded event reads and durable-state polling"}
        </span>
      </div>
      {monitor.eventFault !== null && (
        <p className="notice">
          <output>
            Event history interrupted: {monitor.eventFault}. The state read is reported separately;
            reconnect to recover the cursor.
          </output>
        </p>
      )}
      {run !== null && (
        <>
          <section aria-labelledby="workflow-heading">
            <h2 id="workflow-heading">Workflow</h2>
            <p>
              <output>
                <strong>{statusText(run.state.status)}</strong>
                {monitor.remote.kind === "error" ? " · Last known state" : ""} · Version{" "}
                {run.state.version}
              </output>
            </p>
            {run.state.reason !== null && <p className="wrap">Reason: {run.state.reason}</p>}
            <ol className="phases">
              {phases.map((phase) => {
                const completed = run.completed_phases.includes(phase);
                const current = run.state.phase === phase;
                return (
                  <li key={phase} aria-current={current ? "step" : undefined}>
                    <span>{phase}</span>
                    <span className="small muted">
                      {completed
                        ? "Completed"
                        : current
                          ? `Current · ${run.state.status}`
                          : "Not completed"}
                    </span>
                  </li>
                );
              })}
            </ol>
            <dl className="facts">
              <div>
                <dt>Namespace</dt>
                <dd className="wrap">{run.namespace}</dd>
              </div>
              <div>
                <dt>Cohort / arm</dt>
                <dd>
                  {run.cohort_id} / {run.arm}
                </dd>
              </div>
              <div>
                <dt>Actual provider mode</dt>
                <dd>
                  {run.provider_mode}
                  {run.provider_mode === "scripted"
                    ? " · Scripted inputs; no external model call implied"
                    : " · Inspect recorded tool provider and model below"}
                </dd>
              </div>
            </dl>
            <details>
              <summary>Observed event history · cursor {monitor.receipt.cursor}</summary>
              <ul>
                {monitor.receipt.phases.map((entry) => (
                  <li key={entry}>{entry}</li>
                ))}
              </ul>
              <p className="wrap">
                Release event SHA256: {monitor.receipt.releaseHash ?? "Not observed"}
              </p>
            </details>
          </section>
          {run.state.status === "halted" && (
            <section className="notice" aria-labelledby="human-heading">
              <h2 id="human-heading">NEMESIS and Tag a Human</h2>
              <p>{run.state.reason}</p>
              <p>
                Inspect the recorded evidence. This interface cannot override a halt or send an
                external notification. If the service did not publish the review artifact, its
                details remain unavailable.
              </p>
            </section>
          )}
          <PlanReview
            run={run}
            busy={authorizing}
            available={
              mode !== "REPLAY" &&
              run.state.status === "waiting" &&
              run.state.phase === "01 AUTHORIZE" &&
              monitor.remote.kind === "ready" &&
              (!attempted || authorizing)
            }
            onAuthorize={() => {
              void authorize();
            }}
          />
          {monitor.remote.kind === "ready" &&
            run.state.status !== "active" &&
            run.state.status !== "waiting" && (
              <RunArtifacts
                key={`${run.run_id}:${run.state.version}:${run.release?.decision.release_sha256 ?? "pending"}`}
                run={run}
                eventHash={monitor.receipt.releaseHash}
              />
            )}
        </>
      )}
    </article>
  );
}
