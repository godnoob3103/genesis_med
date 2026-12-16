"use client";

import { useEffect, useState } from "react";
import { z } from "zod";
import type { Run, RunId } from "../lib/contracts";
import { runId } from "../lib/contracts";
import { ResearchForm } from "./research-form";
import { ReplayCatalogue } from "./replay-catalogue";
import { RunMonitor } from "./run-monitor";

type View =
  | { readonly kind: "research" }
  | { readonly kind: "replay" }
  | {
      readonly kind: "run";
      readonly id: RunId;
      readonly mode: Run["mode"];
      readonly initial: Run | null;
    };
const themeSchema = z.enum(["system", "light", "dark"]);

export function Workbench({ source }: { readonly source: string }) {
  const [view, setView] = useState<View>({ kind: "research" });
  const [busy, setBusy] = useState(false);
  const [theme, setTheme] = useState<z.infer<typeof themeSchema>>("system");
  const [linkError, setLinkError] = useState<string | null>(null);
  useEffect(() => {
    function readLocation(): void {
      const url = new URL(window.location.href);
      const id = url.searchParams.get("run");
      if (id === null) {
        setView({ kind: url.searchParams.get("mode") === "REPLAY" ? "replay" : "research" });
        setLinkError(null);
        return;
      }
      const parsed = runId.safeParse(id);
      if (!parsed.success) {
        setLinkError(
          "Invalid persisted run identifier. Return to LIVE or REPLAY to select evidence.",
        );
        return;
      }
      setLinkError(null);
      setView({
        kind: "run",
        id: parsed.data,
        mode: url.searchParams.get("mode") === "REPLAY" ? "REPLAY" : "PERSISTED",
        initial: null,
      });
    }
    readLocation();
    window.addEventListener("popstate", readLocation);
    return () => window.removeEventListener("popstate", readLocation);
  }, []);

  function choose(next: View): void {
    if (busy) return;
    const url = new URL(window.location.href);
    url.search = "";
    switch (next.kind) {
      case "research":
        break;
      case "replay":
        url.searchParams.set("mode", "REPLAY");
        break;
      case "run":
        url.searchParams.set("run", next.id);
        url.searchParams.set("mode", next.mode === "REPLAY" ? "REPLAY" : "PERSISTED");
        break;
    }
    window.history.pushState(null, "", url);
    setLinkError(null);
    setView(next);
  }

  return (
    <>
      <a className="skip" href="#main">
        Skip to research
      </a>
      <header className="masthead">
        <a href="/" className="wordmark">
          GENESIS <strong>MED</strong>
        </a>
        <span className="small">Synthetic research workbench</span>
        <label className="theme">
          Appearance
          <select
            aria-label="Appearance"
            value={theme}
            onChange={(event) => {
              const next = themeSchema.parse(event.target.value);
              setTheme(next);
              if (next === "system") document.documentElement.removeAttribute("data-theme");
              else document.documentElement.setAttribute("data-theme", next);
            }}
          >
            <option value="system">System</option>
            <option value="light">Light</option>
            <option value="dark">Dark</option>
          </select>
        </label>
      </header>
      <div className="safety">
        <p>
          Synthetic data only. Research demonstration, not medical advice. No patient or clinical
          data.
        </p>
      </div>
      <div className="workbench">
        <aside className="context" aria-label="Research context">
          <nav className="mode-nav" aria-label="Research mode">
            <button
              aria-pressed={
                view.kind === "research" || (view.kind === "run" && view.mode !== "REPLAY")
              }
              disabled={busy}
              onClick={() => choose({ kind: "research" })}
            >
              LIVE
            </button>
            <button
              aria-pressed={
                view.kind === "replay" || (view.kind === "run" && view.mode === "REPLAY")
              }
              disabled={busy}
              onClick={() => choose({ kind: "replay" })}
            >
              REPLAY
            </button>
          </nav>
          <dl className="source">
            <div>
              <dt>Current view</dt>
              <dd>
                {view.kind === "run"
                  ? view.mode
                  : view.kind === "replay"
                    ? "REPLAY catalogue"
                    : "LIVE setup"}
              </dd>
            </div>
            <div>
              <dt>Source</dt>
              <dd className="wrap">{source}</dd>
            </div>
            <div>
              <dt>Provider</dt>
              <dd>
                {view.kind === "run"
                  ? (view.initial?.provider_mode ?? "See recorded provider in Workflow")
                  : "Scripted input requested"}
              </dd>
            </div>
          </dl>
          <p className="small muted">
            A scientific finding, a completed workflow and approval to release evidence are separate
            decisions.
          </p>
        </aside>
        <main id="main" tabIndex={-1}>
          {linkError !== null && (
            <div className="notice" role="alert">
              {linkError}
            </div>
          )}
          <div hidden={view.kind !== "research"}>
            <ResearchForm
              onBusy={setBusy}
              onCreated={(run) =>
                choose({ kind: "run", id: run.run_id, mode: "LIVE", initial: run })
              }
            />
          </div>
          {view.kind === "replay" && (
            <ReplayCatalogue
              onSelect={(run) =>
                choose({ kind: "run", id: run.run_id, mode: "REPLAY", initial: run })
              }
            />
          )}
          {view.kind === "run" && (
            <RunMonitor
              key={view.id + view.mode}
              id={view.id}
              mode={view.mode}
              initial={view.initial}
            />
          )}
        </main>
      </div>
      <footer className="page-footer">
        GENESIS MED · Synthetic evidence for research evaluation
      </footer>
    </>
  );
}
